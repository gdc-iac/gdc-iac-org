# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Read-Only Kubernetes API Discovery & Scalable Per-Project Quota Registry Loader.

Shared helper for Pattern 15's Per-Project Resource Quota Enforcement job
(`--mode enforce-project-quotas`). Supports:
  - Pooled keep-alive HTTPS connections (`urllib3.PoolManager` when available, with
    cached `ssl.SSLContext` stdlib fallback) and full Kubernetes `continue` pagination.
  - Scalable Option C per-project labelled `ConfigMap` registry (`p15.gdc.goog/quota-policy=true`
    + `p15.gdc.goog/shard=...` + `ConfigMap/p15-quota-tiers` T-shirt inheritance),
    per-project GitOps directory loading, and backward-compatible fallback to the legacy
    single `ConfigMap/p15-project-quota-registry`.
  - Per-project fault isolation: a malformed project ConfigMap is reported as a structured
    schema error (`POL-QUOTA-SCHEMA-000`) while all other projects continue auditing cleanly.
  - Dynamic `VirtualMachineType` CRD discovery on GDC-ag.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
from pathlib import Path
import ssl
import sys
import threading
from typing import Any, Callable
import urllib.error
import urllib.parse
import urllib.request

# Depth-safe `common/` import resolution across container (`/app/common`) and source tree
_HERE = Path(__file__).resolve()
for _candidate in (
    *(_p / "common" for _p in _HERE.parents),
    *(_p / "example-app" / "common" for _p in _HERE.parents),
):
    if _candidate.is_dir():
        _parent = str(_candidate.parent)
        if _parent not in sys.path:
            sys.path.insert(0, _parent)
        break

from .quota_common import (
    VM_MACHINE_TYPE_SPECS,
    parse_k8s_bytes_gib,
    parse_registry_directory,
    resolve_project_policy,
)

SA_TOKEN_PATH = Path("/var/run/secrets/kubernetes.io/serviceaccount/token")
SA_CA_PATH = Path("/var/run/secrets/kubernetes.io/serviceaccount/ca.crt")
SA_NS_PATH = Path("/var/run/secrets/kubernetes.io/serviceaccount/namespace")

QUOTA_POLICY_LABEL = "p15.gdc.goog/quota-policy=true"
QUOTA_TIERS_CONFIGMAP = "p15-quota-tiers"

# System & platform namespaces excluded from tenant project quota auditing
EXCLUDED_NS_PREFIXES = (
    "kube-",
    "gdc-",
    "gke-",
    "gmp-",
    "cert-manager",
    "istio-",
    "argocd",
    "flux-",
    "anthos-",
    "platform-",
)

_HTTP_LOCK = threading.Lock()
_SSL_CONTEXT_CACHE: dict[str, ssl.SSLContext] = {}
_URLLIB3_POOLS: dict[str, Any] = {}


def _get_ssl_context(ca_path: str) -> ssl.SSLContext:
    key = ca_path if (ca_path and Path(ca_path).is_file()) else "__system__"
    with _HTTP_LOCK:
        ctx = _SSL_CONTEXT_CACHE.get(key)
        if ctx is None:
            ctx = (
                ssl.create_default_context(cafile=ca_path)
                if key != "__system__"
                else ssl.create_default_context()
            )
            _SSL_CONTEXT_CACHE[key] = ctx
        return ctx


def _get_urllib3_pool(ca_path: str) -> Any | None:
    try:
        import urllib3  # type: ignore
    except ImportError:
        return None
    key = ca_path if (ca_path and Path(ca_path).is_file()) else "__system__"
    with _HTTP_LOCK:
        pool = _URLLIB3_POOLS.get(key)
        if pool is None:
            kwargs: dict[str, Any] = {"maxsize": 16, "retries": False}
            if key != "__system__":
                kwargs["ca_certs"] = ca_path
            pool = urllib3.PoolManager(**kwargs)
            _URLLIB3_POOLS[key] = pool
        return pool


def compute_patch_sha256(planned_patch: dict[str, Any], target_resource_version: str) -> str:
    """Compute canonical TOCTOU-bound SHA-256 matching Pattern 15's control-plane contract (`healing.py`)."""
    canonical = json.dumps(
        {"patch": planned_patch, "target_resource_version": str(target_resource_version)},
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


class K8sPermissionError(RuntimeError):
    """Raised when Kubernetes API returns HTTP 401/403 (never silently treated as empty 404)."""


def window_slug(window_start: str, window_end: str) -> str:
    """Return a deterministic WAL object-key slug for a UTC audit window."""
    safe_start = window_start.replace(":", "").replace("-", "").replace("/", "_")
    digest = hashlib.sha256(f"{window_start}|{window_end}".encode("utf-8")).hexdigest()[:12]
    return f"{safe_start}-{digest}"


def resolve_shard_key(cli_shard_key: str) -> str:
    """Resolve Profile B Indexed Job `JOB_COMPLETION_INDEX` against `SHARD_KEYS_JSON` cleanly."""
    raw = (cli_shard_key or "all").strip()
    if raw == "indexed":
        raw_json = os.getenv("SHARD_KEYS_JSON", "").strip()
        raw_csv = os.getenv("P15_SHARD_KEYS", "").strip()
        raw_idx = os.getenv("JOB_COMPLETION_INDEX", "0").strip()
        try:
            idx = int(raw_idx)
        except ValueError as exc:
            raise ValueError(f"Invalid JOB_COMPLETION_INDEX={raw_idx!r}: {exc}") from exc
        if raw_json:
            try:
                shards = json.loads(raw_json)
            except json.JSONDecodeError as exc:
                raise ValueError(f"Invalid SHARD_KEYS_JSON: {exc}") from exc
            if not isinstance(shards, list) or not shards or idx < 0 or idx >= len(shards):
                raise ValueError(
                    f"JOB_COMPLETION_INDEX={raw_idx!r} out of bounds for SHARD_KEYS_JSON={raw_json!r}"
                )
            resolved = str(shards[idx]).strip()
        elif raw_csv:
            shards_csv = [s.strip() for s in raw_csv.split(",") if s.strip()]
            if not shards_csv or idx < 0 or idx >= len(shards_csv):
                raise ValueError(
                    f"JOB_COMPLETION_INDEX={raw_idx!r} out of bounds for P15_SHARD_KEYS={raw_csv!r}"
                )
            resolved = shards_csv[idx]
        else:
            if idx < 0:
                raise ValueError(f"Invalid negative JOB_COMPLETION_INDEX={raw_idx!r}")
            resolved = f"shard-{idx:02d}"
        if not resolved or "," in resolved:
            raise ValueError(f"Resolved shard key {resolved!r} must be a single shard identifier")
        return resolved
    if raw and raw != "all":
        if "," in raw:
            raise ValueError(
                f"Invalid --shard-key {raw!r}: must be a single shard identifier (use Kubernetes Indexed Jobs)"
            )
        return raw
    idx_env = os.getenv("JOB_COMPLETION_INDEX", "").strip()
    if idx_env.isdigit():
        return resolve_shard_key("indexed")
    return raw


def in_cluster_api_server() -> str:
    host = os.getenv("KUBERNETES_SERVICE_HOST", "").strip()
    port = os.getenv("KUBERNETES_SERVICE_PORT", "443").strip()
    if not host:
        return ""
    host_fmt = f"[{host}]" if ":" in host else host
    return f"https://{host_fmt}:{port}"


def k8s_get_object(
    api_server: str,
    path: str,
    token: str,
    ca_path: str,
    timeout: int = 12,
) -> dict[str, Any] | None:
    """Fetch a single Kubernetes JSON object using pooled keep-alive TLS; None on 404, raises on 401/403."""
    url = f"{api_server.rstrip('/')}{path}"
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}

    pool = _get_urllib3_pool(ca_path)
    if pool is not None:
        resp = pool.request("GET", url, headers=headers, timeout=timeout)
        if resp.status == 404:
            return None
        if resp.status in (401, 403):
            raise K8sPermissionError(f"Kubernetes RBAC denied (HTTP {resp.status}) GET {path}")
        if resp.status >= 400:
            raise urllib.error.HTTPError(url, resp.status, f"HTTP {resp.status}", resp.headers, None)
        return json.loads(resp.data.decode("utf-8"))

    ctx = _get_ssl_context(ca_path)
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, context=ctx, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        if exc.code in (401, 403):
            raise K8sPermissionError(f"Kubernetes RBAC denied (HTTP {exc.code}) GET {path}") from exc
        raise


def k8s_get_items(
    api_server: str,
    path: str,
    token: str,
    ca_path: str,
    timeout: int = 12,
    page_limit: int = 500,
    max_pages: int = 50,
    get_object_fn: Callable[[str, str, str, str, int], dict[str, Any] | None] | None = None,
) -> list[dict[str, Any]]:
    """Fetch a Kubernetes list endpoint following `metadata.continue` pagination cleanly."""
    fetcher = get_object_fn or k8s_get_object
    items: list[dict[str, Any]] = []
    cont = ""
    for _ in range(max_pages):
        sep = "&" if "?" in path else "?"
        page_path = f"{path}{sep}limit={page_limit}" if page_limit > 0 else path
        if cont:
            page_path = f"{page_path}&continue={urllib.parse.quote(cont, safe='')}"
        payload = fetcher(api_server, page_path, token, ca_path, timeout)
        if not payload or not isinstance(payload, dict):
            break
        items.extend(list(payload.get("items") or []))
        cont = str((payload.get("metadata") or {}).get("continue") or "").strip()
        if not cont:
            break
    return items


def discover_vm_machine_types(
    mgmt_api: str,
    token: str,
    ca_path: str,
    list_fn: Callable[[str, str, str, str], list[dict[str, Any]]] | None = None,
) -> dict[str, tuple[float, float]]:
    """Overlay live GDC-ag `VirtualMachineType` CRDs onto the static fallback map."""
    merged = dict(VM_MACHINE_TYPE_SPECS)
    if not mgmt_api:
        return merged
    fetcher = list_fn or k8s_get_items
    try:
        items = fetcher(
            mgmt_api,
            "/apis/virtualmachine.gdc.goog/v1/virtualmachinetypes",
            token,
            ca_path,
        )
    except Exception:
        return merged
    for item in items:
        if not isinstance(item, dict):
            continue
        name = str((item.get("metadata") or {}).get("name") or "").strip()
        spec = item.get("spec") or {}
        if not name:
            continue
        vcpus = float(spec.get("vcpus") or 0)
        mem_gib = parse_k8s_bytes_gib(spec.get("memory") or 0)
        if vcpus > 0 or mem_gib > 0:
            merged[name] = (vcpus, mem_gib)
    return merged


def _read_configmap_json(
    cm_name: str,
    data_key: str,
    namespace: str,
    get_object_fn: Callable[[str, str, str, str], dict[str, Any] | None] | None = None,
) -> dict[str, Any] | None:
    """Load JSON payload from an in-cluster ConfigMap via the pod's ServiceAccount."""
    api = in_cluster_api_server()
    if get_object_fn is None and (not api or not SA_TOKEN_PATH.is_file()):
        return None
    api = api or "https://kubernetes.default.svc:443"
    token = SA_TOKEN_PATH.read_text(encoding="utf-8").strip() if SA_TOKEN_PATH.is_file() else "mock-token"
    pod_ns = SA_NS_PATH.read_text(encoding="utf-8").strip() if SA_NS_PATH.is_file() else namespace
    ca = str(SA_CA_PATH) if SA_CA_PATH.is_file() else ""
    fetcher = get_object_fn or (lambda a, p, t, c: k8s_get_object(a, p, t, c))
    primary_ns = {n for n in (namespace, pod_ns) if n}
    for candidate_ns in dict.fromkeys([namespace, pod_ns, "platform-jobs", "test-project"]):
        if not candidate_ns:
            continue
        try:
            obj = fetcher(api, f"/api/v1/namespaces/{candidate_ns}/configmaps/{cm_name}", token, ca)
        except K8sPermissionError:
            if candidate_ns in primary_ns:
                raise
            continue
        except Exception as exc:
            sys.stderr.write(f"Warning: ConfigMap/{candidate_ns}/{cm_name} lookup failed ({exc})\n")
            continue
        if obj and isinstance(obj.get("data"), dict) and data_key in obj["data"]:
            return json.loads(obj["data"][data_key])
    return None


def _load_labelled_per_project_configmaps(
    shard_key: str,
    namespace: str,
    list_fn: Callable[[str, str, str, str], list[dict[str, Any]]] | None = None,
    get_object_fn: Callable[[str, str, str, str], dict[str, Any] | None] | None = None,
) -> tuple[list[dict[str, Any]], str, list[dict[str, Any]]] | None:
    """Load Option C scalable per-project labelled K8s `ConfigMap`s + `p15-quota-tiers`.

    Queries `labelSelector=p15.gdc.goog/quota-policy=true` (narrowed by `,p15.gdc.goog/shard=...`
    when a specific shard is requested) so each project lives in its own <2 KiB ConfigMap
    and malformed entries isolate cleanly without breaking other projects.
    """
    api = in_cluster_api_server()
    if list_fn is None and (not api or not SA_TOKEN_PATH.is_file()):
        return None
    api = api or "https://kubernetes.default.svc:443"
    token = SA_TOKEN_PATH.read_text(encoding="utf-8").strip() if SA_TOKEN_PATH.is_file() else "mock-token"
    pod_ns = SA_NS_PATH.read_text(encoding="utf-8").strip() if SA_NS_PATH.is_file() else namespace
    ca = str(SA_CA_PATH) if SA_CA_PATH.is_file() else ""
    fetcher = list_fn or k8s_get_items

    tiers_cm_name = os.getenv("PROJECT_QUOTA_TIERS_CONFIGMAP", QUOTA_TIERS_CONFIGMAP).strip()
    tiers_doc = _read_configmap_json(tiers_cm_name, "tiers.json", namespace, get_object_fn=get_object_fn) or {}
    tiers: dict[str, dict[str, Any]] = (
        dict(tiers_doc["tiers"]) if isinstance(tiers_doc.get("tiers"), dict) else dict(tiers_doc)
    )

    selector = QUOTA_POLICY_LABEL
    if shard_key not in ("", "all", "all-projects"):
        selector = f"{QUOTA_POLICY_LABEL},p15.gdc.goog/shard={shard_key}"
    encoded_sel = urllib.parse.quote(selector, safe="=,")

    primary_ns = {n for n in (namespace, pod_ns) if n}
    for candidate_ns in dict.fromkeys([namespace, pod_ns, "platform-jobs", "test-project"]):
        if not candidate_ns:
            continue
        try:
            cms = fetcher(
                api,
                f"/api/v1/namespaces/{candidate_ns}/configmaps?labelSelector={encoded_sel}",
                token,
                ca,
            )
        except K8sPermissionError:
            if candidate_ns in primary_ns:
                raise
            continue
        except Exception:
            if candidate_ns in primary_ns and in_cluster_api_server():
                raise
            continue
        if not cms:
            continue

        projects: list[dict[str, Any]] = []
        schema_errors: list[dict[str, Any]] = []
        for cm in cms:
            meta = cm.get("metadata") or {}
            cm_name = str(meta.get("name") or "unknown")
            labels = meta.get("labels") or {}
            data = cm.get("data") or {}
            pid_hint = str(labels.get("p15.gdc.goog/project") or cm_name)
            raw_txt = data.get("policy.json")
            if not raw_txt:
                schema_errors.append(
                    {
                        "source": f"configmap:{candidate_ns}/{cm_name}",
                        "project_id": pid_hint,
                        "error": f"ConfigMap '{cm_name}' carries {QUOTA_POLICY_LABEL} but lacks data['policy.json']",
                    }
                )
                continue
            try:
                raw_obj = json.loads(raw_txt)
                if isinstance(raw_obj, dict) and not raw_obj.get("shard") and labels.get("p15.gdc.goog/shard"):
                    raw_obj["shard"] = str(labels["p15.gdc.goog/shard"])
                projects.append(resolve_project_policy(raw_obj, tiers=tiers))
            except Exception as exc:
                schema_errors.append(
                    {
                        "source": f"configmap:{candidate_ns}/{cm_name}",
                        "project_id": pid_hint,
                        "error": f"Invalid quota policy in ConfigMap '{cm_name}': {exc}",
                    }
                )
        return projects, f"configmaps-labelled:{candidate_ns}", schema_errors

    return None


def _attach_local_cluster_defaults(projects: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Fill `api_server`/`token_file`/`ca_file` for local-cluster entries when running in-cluster."""
    local_api = in_cluster_api_server()
    out: list[dict[str, Any]] = []
    for proj in projects:
        proj_copy = copy.deepcopy(proj)
        for cl in proj_copy.get("plane1_clusters") or []:
            if not cl.get("api_server") and local_api:
                cl["api_server"] = local_api
            if not cl.get("token_file") and SA_TOKEN_PATH.is_file():
                cl["token_file"] = str(SA_TOKEN_PATH)
            if not cl.get("ca_file") and SA_CA_PATH.is_file():
                cl["ca_file"] = str(SA_CA_PATH)
        out.append(proj_copy)
    return out


def _filter_by_shard(projects: list[dict[str, Any]], shard_key: str) -> list[dict[str, Any]]:
    if shard_key in ("", "all", "all-projects"):
        return projects
    return [p for p in projects if p.get("shard") == shard_key]


def load_project_quota_registry_with_errors(
    shard_key: str,
    namespace: str,
    fallback_namespaces: list[str],
    registry_override: dict[str, Any] | None = None,
    k8s_list_fn: Callable[[str, str, str, str], list[dict[str, Any]]] | None = None,
    k8s_get_fn: Callable[[str, str, str, str], dict[str, Any] | None] | None = None,
) -> tuple[list[dict[str, Any]], str, list[dict[str, Any]]]:
    """Load PA-managed per-project quota policies with per-project schema fault isolation.

    Resolution order:
      1. Explicit `registry_override` dict (unit tests; supports optional `tiers` + `projects`)
      2. Per-project GitOps directory `PROJECT_QUOTA_REGISTRY_DIR` (tiers + `projects/*.yaml|json`)
      3. Mounted single file `PROJECT_QUOTA_REGISTRY_FILE` (`/etc/p15-quotas/project-quotas.json`)
      4. Live K8s per-project labelled `ConfigMap`s (`p15.gdc.goog/quota-policy=true`) + `p15-quota-tiers`
      5. Legacy monolithic `ConfigMap/p15-project-quota-registry` (`project-quotas.json`)
      6. Local fallback synthesised from `fallback_namespaces`
    """
    schema_errors: list[dict[str, Any]] = []

    if registry_override is not None:
        tiers = dict(registry_override.get("tiers") or {})
        resolved: list[dict[str, Any]] = []
        for idx, raw_p in enumerate(registry_override.get("projects") or []):
            try:
                resolved.append(resolve_project_policy(raw_p, tiers=tiers))
            except Exception as exc:
                pid = str(raw_p.get("project_id") or f"entry-{idx}") if isinstance(raw_p, dict) else f"entry-{idx}"
                schema_errors.append({"source": "override", "project_id": pid, "error": str(exc)})
        return _filter_by_shard(_attach_local_cluster_defaults(resolved), shard_key), "override", schema_errors

    reg_dir = os.getenv("PROJECT_QUOTA_REGISTRY_DIR", "").strip()
    if reg_dir and Path(reg_dir).is_dir():
        dir_projects, _, dir_errors = parse_registry_directory(Path(reg_dir))
        return (
            _filter_by_shard(_attach_local_cluster_defaults(dir_projects), shard_key),
            f"dir:{reg_dir}",
            dir_errors,
        )

    reg_path = Path(os.getenv("PROJECT_QUOTA_REGISTRY_FILE", "/etc/p15-quotas/project-quotas.json"))
    if reg_path.is_file():
        data = json.loads(reg_path.read_text(encoding="utf-8"))
        tiers = dict(data.get("tiers") or {})
        resolved = []
        for idx, raw_p in enumerate(data.get("projects") or []):
            try:
                resolved.append(resolve_project_policy(raw_p, tiers=tiers))
            except Exception as exc:
                pid = str(raw_p.get("project_id") or f"entry-{idx}") if isinstance(raw_p, dict) else f"entry-{idx}"
                schema_errors.append({"source": f"file:{reg_path}", "project_id": pid, "error": str(exc)})
        return _filter_by_shard(_attach_local_cluster_defaults(resolved), shard_key), f"file:{reg_path}", schema_errors

    # Option C scalable default: per-project labelled K8s ConfigMaps + p15-quota-tiers.
    # If the pod carries legacy single-ConfigMap RBAC only (`resourceNames: [p15-project-quota-registry]`),
    # HTTP 403 on `p15-quota-tiers` or labelled ConfigMap listing triggers a fail-closed check of
    # the legacy single ConfigMap; if that read also fails with 403 or is absent, re-raise the error.
    cm_name = os.getenv("PROJECT_QUOTA_REGISTRY_CONFIGMAP", "p15-project-quota-registry").strip()
    labelled_perm_err: K8sPermissionError | None = None
    labelled = None
    try:
        labelled = _load_labelled_per_project_configmaps(
            shard_key=shard_key,
            namespace=namespace,
            list_fn=k8s_list_fn,
            get_object_fn=k8s_get_fn,
        )
    except K8sPermissionError as exc:
        labelled_perm_err = exc
        sys.stderr.write(
            json.dumps(
                {
                    "event": "p15-quota-labelled-registry-forbidden-fallback",
                    "namespace": namespace,
                    "shard_key": shard_key,
                    "fallback_configmap": cm_name,
                    "error": str(exc),
                },
                sort_keys=True,
            )
            + "\n"
        )
    if labelled is not None:
        l_projects, l_source, l_errors = labelled
        return _filter_by_shard(_attach_local_cluster_defaults(l_projects), shard_key), l_source, l_errors

    # Legacy single-ConfigMap compatibility fallback (strictly fail-closed when Option C returned 403)
    cm_data = _read_configmap_json(cm_name, "project-quotas.json", namespace, get_object_fn=k8s_get_fn)
    if cm_data is not None:
        tiers = dict(cm_data.get("tiers") or {})
        resolved = []
        for idx, raw_p in enumerate(cm_data.get("projects") or []):
            try:
                resolved.append(resolve_project_policy(raw_p, tiers=tiers))
            except Exception as exc:
                pid = str(raw_p.get("project_id") or f"entry-{idx}") if isinstance(raw_p, dict) else f"entry-{idx}"
                schema_errors.append({"source": f"configmap:{cm_name}", "project_id": pid, "error": str(exc)})
        return _filter_by_shard(_attach_local_cluster_defaults(resolved), shard_key), f"configmap:{cm_name}", schema_errors
    if labelled_perm_err is not None:
        raise labelled_perm_err

    local_api = in_cluster_api_server()
    fallback_projects = [
        {
            "project_id": ns,
            "shard": shard_key,
            "gitops_repo": f"gitlab.gdc.local/platform/{ns}-iac",
            "quotas": {},
            "plane1_clusters": [
                {
                    "name": "local-cluster",
                    "api_server": local_api,
                    "token_file": str(SA_TOKEN_PATH),
                    "ca_file": str(SA_CA_PATH),
                    "namespaces": [ns],
                }
            ]
            if local_api and SA_TOKEN_PATH.is_file()
            else [],
        }
        for ns in fallback_namespaces
    ]
    return fallback_projects, "fallback-env", []


def load_project_quota_registry(
    shard_key: str,
    namespace: str,
    fallback_namespaces: list[str],
    registry_override: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], str]:
    """Backward-compatible wrapper returning `(projects, source)`."""
    projects, source, _ = load_project_quota_registry_with_errors(
        shard_key=shard_key,
        namespace=namespace,
        fallback_namespaces=fallback_namespaces,
        registry_override=registry_override,
    )
    return projects, source


def load_plane2_stepping_stone_fixture(namespace: str) -> dict[str, list[dict[str, Any]]] | None:
    """Load optional simulated Plane 2 KRM fixture (for non-GDC cluster E2E validation only).

    Active ONLY when `GDC_MGMT_API_SERVER` is empty. On air-gapped GDC-ag, `GDC_MGMT_API_SERVER`
    is set and live Plane 2 KRM APIs are queried directly.
    """
    fixture_file = os.getenv("P15_PLANE2_FIXTURE_FILE", "").strip()
    if fixture_file and Path(fixture_file).is_file():
        return json.loads(Path(fixture_file).read_text(encoding="utf-8"))
    cm_name = os.getenv("P15_PLANE2_FIXTURE_CONFIGMAP", "p15-quota-plane2-fixture").strip()
    return _read_configmap_json(cm_name, "plane2-resources.json", namespace)
