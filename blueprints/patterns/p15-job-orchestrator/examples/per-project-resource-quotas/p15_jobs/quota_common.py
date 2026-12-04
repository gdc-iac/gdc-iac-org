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
"""Shared Zero-Dependency Quota Parsers, Tier Inheritance & GDC-ag KRM Helpers.

Imported by both the runtime Pattern 15 worker (`p15_jobs.quota_enforcer`,
`p15_jobs.k8s_registry`, `p15_jobs.aggregator`) and the shift-left / operator CLI scripts
(`scripts/validate_project_quota.py`, `scripts/review_project_quotas.py`) so CI gates
and runtime audits share a single canonical source of truth with zero drift.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
import re
from typing import Any
import zlib

# Deterministic GDC-ag / GCE standard VM machine-type (vCPU, RAM GiB) fallback table.
# At runtime on GDC-ag, `discover_vm_machine_types()` overlays live `VirtualMachineType`
# CRDs from `/apis/virtualmachine.gdc.goog/v1/virtualmachinetypes` over this fallback map.
VM_MACHINE_TYPE_SPECS: dict[str, tuple[float, float]] = {
    "n2-standard-2-gdc": (2.0, 8.0),
    "n2-standard-4-gdc": (4.0, 16.0),
    "n2-standard-8-gdc": (8.0, 32.0),
    "n2-standard-16-gdc": (16.0, 64.0),
    "n2-standard-32-gdc": (32.0, 128.0),
    "n2-highmem-4-gdc": (4.0, 32.0),
    "n2-highmem-8-gdc": (8.0, 64.0),
    "n2-highmem-16-gdc": (16.0, 128.0),
    "n2-highmem-32-gdc": (32.0, 256.0),
    "n2-highcpu-8-gdc": (8.0, 8.0),
    "n2-highcpu-16-gdc": (16.0, 16.0),
    "a2-highgpu-1g-gdc": (12.0, 85.0),
    "a2-highgpu-2g-gdc": (24.0, 170.0),
    "e2-standard-4": (4.0, 16.0),
    "e2-standard-8": (8.0, 32.0),
}

ALLOWED_BREACH_ACTIONS: tuple[str, ...] = (
    "alert-only",
    "gitops-mr-export",
    "block-ci-and-mr",
    "hitl-scale-down",
)

_QTY_RE = re.compile(r"^\s*([0-9]+(?:\.[0-9]+)?)\s*([a-zA-Z]*)\s*$")

_BYTE_SCALES_GIB: dict[str, float] = {
    "": 1.0 / (1024**3),
    "Ki": 1.0 / (1024**2),
    "Mi": 1.0 / 1024.0,
    "Gi": 1.0,
    "Ti": 1024.0,
    "Pi": 1024.0**2,
    "k": 1e3 / (1024**3),
    "K": 1e3 / (1024**3),
    "M": 1e6 / (1024**3),
    "G": 1e9 / (1024**3),
    "T": 1e12 / (1024**3),
}


def compute_deterministic_shard(project_id: str, shard_count: int = 10) -> str:
    """Assign a deterministic shard key (`shard-00`..`shard-NN`) via CRC32 hashing."""
    n = max(1, int(shard_count))
    bucket = zlib.crc32(str(project_id).encode("utf-8")) % n
    return f"shard-{bucket:02d}"


def resolve_breach_action(qspec: dict[str, Any]) -> tuple[str, bool]:
    """Validate per-project `breach_action` and enforce the production safety guardrail.

    Returns `(effective_breach_action, safety_downgraded)`.
    """
    raw = str(qspec.get("breach_action") or "gitops-mr-export").strip().lower()
    if raw not in ALLOWED_BREACH_ACTIONS:
        raise ValueError(
            f"Unsupported breach_action {raw!r}; expected one of {list(ALLOWED_BREACH_ACTIONS)}"
        )
    tier = str(qspec.get("enforcement_tier") or "prod-mr-only").strip().lower()
    if tier.startswith("prod") and raw == "hitl-scale-down":
        return "gitops-mr-export", True
    return raw, False


def parse_k8s_cpu(raw: Any) -> float:
    """Parse Kubernetes CPU quantity (e.g. `500m`, `2`, `16`) into vCPU float."""
    if raw is None or raw == "":
        return 0.0
    m = _QTY_RE.match(str(raw))
    if not m:
        return 0.0
    val, unit = float(m.group(1)), m.group(2)
    return val / 1000.0 if unit == "m" else val


def parse_k8s_bytes_gib(raw: Any) -> float:
    """Parse Kubernetes memory/storage quantity (`512Mi`, `16Gi`, `2Ti`, `100G`, `1Pi`) into GiB."""
    if raw is None or raw == "":
        return 0.0
    m = _QTY_RE.match(str(raw))
    if not m:
        return 0.0
    val, unit = float(m.group(1)), m.group(2)
    return round(val * _BYTE_SCALES_GIB.get(unit, 1.0), 4)


def parse_k8s_quantity_canonical(key: str, raw: Any) -> float:
    """Normalise a Kubernetes ResourceQuota value into comparable numeric units."""
    key_l = key.lower()
    if "cpu" in key_l:
        return parse_k8s_cpu(raw)
    if "memory" in key_l or "storage" in key_l:
        return parse_k8s_bytes_gib(raw)
    try:
        return float(str(raw).strip())
    except ValueError:
        return 0.0


def extract_vm_resources(
    item: dict[str, Any],
    machine_type_specs: dict[str, tuple[float, float]] | None = None,
) -> tuple[float, float]:
    """Extract `(vcpus, ram_gib)` from a GDC-ag `VirtualMachine` KRM object."""
    specs = machine_type_specs or VM_MACHINE_TYPE_SPECS
    compute = (item.get("spec") or {}).get("compute") or {}
    mtype = str(compute.get("virtualMachineType") or "").strip()
    if mtype and mtype in specs:
        return specs[mtype]
    vcpus = float(compute.get("vcpus") or 0)
    mem_gib = parse_k8s_bytes_gib(compute.get("memory") or 0)
    return vcpus, mem_gib


def extract_cluster_node_count(spec: dict[str, Any]) -> float:
    """Sum desired nodes across `Cluster.spec.nodePools[]` (`nodeCount` per cluster.gdc.goog/v1).

    Falls back to legacy `numberOfNodes` if present in older fixtures.
    """
    total = 0.0
    for pool in spec.get("nodePools") or []:
        if not isinstance(pool, dict):
            continue
        raw_count = pool.get("nodeCount")
        if raw_count is None:
            raw_count = pool.get("numberOfNodes")
        if raw_count is not None:
            total += float(raw_count)
    return total


def extract_db_vcpu(spec: dict[str, Any]) -> float:
    """Extract primary vCPU allocation from PostgreSQL, AlloyDB Omni, or Oracle `DBCluster`."""
    res = (spec.get("primarySpec") or {}).get("resources") or {}
    return parse_k8s_cpu(res.get("cpu") or 0)


def extract_harbor_storage_gb(spec: dict[str, Any]) -> int | None:
    """Extract `storageQuotaGB` from `artifact.private.gdc.goog/v1alpha1` `HarborProject.spec`."""
    nested = (spec.get("harborProjectConfig") or {}).get("storageQuotaGB")
    raw = nested if nested is not None else spec.get("storageQuotaGB")
    if raw is None:
        return None
    return int(raw)


def deep_merge_quota_spec(base: dict[str, Any], overrides: dict[str, Any]) -> dict[str, Any]:
    """Deep-merge per-project quota overrides on top of a reusable T-shirt tier baseline."""
    merged = copy.deepcopy(base)
    for k, v in (overrides or {}).items():
        if isinstance(v, dict) and isinstance(merged.get(k), dict):
            merged[k] = deep_merge_quota_spec(merged[k], v)
        else:
            merged[k] = copy.deepcopy(v)
    return merged


def resolve_project_policy(
    raw_proj: dict[str, Any],
    tiers: dict[str, dict[str, Any]] | None = None,
    default_shard_count: int = 10,
) -> dict[str, Any]:
    """Normalise a project entry, resolving `tier_ref` + `overrides` into canonical `quotas`.

    Supports both:
      - Scalable per-project schema (`tier_ref` + `overrides` + optional explicit `quotas`), AND
      - Legacy monolithic schema (full `quotas` block inline with no `tier_ref`).
    """
    if not isinstance(raw_proj, dict):
        raise ValueError("Project quota entry must be a JSON/YAML mapping")
    pid = str(raw_proj.get("project_id") or "").strip()
    if not pid:
        raise ValueError("Project quota entry missing required 'project_id'")

    proj = copy.deepcopy(raw_proj)
    tier_map = tiers or {}
    tier_ref = str(proj.get("tier_ref") or "").strip()
    base_quotas: dict[str, Any] = {}
    if tier_ref:
        if tier_ref not in tier_map:
            raise ValueError(f"Project '{pid}' references unknown tier_ref '{tier_ref}'")
        base_quotas = copy.deepcopy(tier_map[tier_ref])

    inline_quotas = proj.get("quotas") if isinstance(proj.get("quotas"), dict) else {}
    overrides = proj.get("overrides") if isinstance(proj.get("overrides"), dict) else {}

    resolved_quotas = deep_merge_quota_spec(base_quotas, inline_quotas)
    resolved_quotas = deep_merge_quota_spec(resolved_quotas, overrides)
    proj["quotas"] = resolved_quotas
    if tier_ref:
        proj["tier_ref"] = tier_ref

    # Validate breach_action early so malformed project entries isolate cleanly
    if resolved_quotas:
        resolve_breach_action(resolved_quotas)

    if not str(proj.get("shard") or "").strip():
        proj["shard"] = compute_deterministic_shard(pid, shard_count=default_shard_count)

    return proj


def parse_registry_directory(
    directory: Path,
    krm_loader_fn: Any | None = None,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]], list[dict[str, Any]]]:
    """Load scalable per-project GitOps directory (`tiers.*` + `projects/*.yaml|json`).

    Accepts both raw JSON/YAML project files AND Kubernetes `ConfigMap` manifests
    (`p15.gdc.goog/quota-policy: "true"` / `p15.gdc.goog/quota-tiers: "true"`).
    Isolates per-file parsing/schema failures into `schema_errors` so one malformed
    project file never breaks auditing of the rest of the portfolio.
    """
    tiers: dict[str, dict[str, Any]] = {}
    raw_projects: list[tuple[str, dict[str, Any]]] = []
    schema_errors: list[dict[str, Any]] = []

    def _load_docs(file_path: Path) -> list[dict[str, Any]]:
        txt = file_path.read_text(encoding="utf-8")
        if krm_loader_fn is not None:
            return list(krm_loader_fn(txt))
        stripped = txt.strip()
        if stripped.startswith("{") or stripped.startswith("["):
            obj = json.loads(stripped)
            return obj if isinstance(obj, list) else [obj]
        try:
            import yaml  # type: ignore

            return [d for d in yaml.safe_load_all(txt) if isinstance(d, dict)]
        except ImportError as exc:
            raise ValueError(
                f"Cannot parse YAML file '{file_path}' without PyYAML or krm_loader_fn"
            ) from exc

    files = sorted(
        p for p in directory.rglob("*") if p.is_file() and p.suffix.lower() in (".json", ".yaml", ".yml")
    )
    for fpath in files:
        try:
            docs = _load_docs(fpath)
        except Exception as exc:
            schema_errors.append(
                {
                    "source": str(fpath),
                    "project_id": fpath.stem,
                    "error": f"Malformed quota file '{fpath.name}': {exc}",
                }
            )
            continue

        for doc in docs:
            kind = str(doc.get("kind") or "")
            if kind == "ConfigMap":
                labels = (doc.get("metadata") or {}).get("labels") or {}
                data = doc.get("data") or {}
                if labels.get("p15.gdc.goog/quota-tiers") == "true" or "tiers.json" in data:
                    try:
                        parsed_t = json.loads(data.get("tiers.json") or "{}")
                        if isinstance(parsed_t.get("tiers"), dict):
                            tiers.update(parsed_t["tiers"])
                        elif isinstance(parsed_t, dict):
                            tiers.update(parsed_t)
                    except Exception as exc:
                        schema_errors.append(
                            {"source": str(fpath), "project_id": "tiers", "error": f"Invalid tiers.json: {exc}"}
                        )
                elif labels.get("p15.gdc.goog/quota-policy") == "true" or "policy.json" in data:
                    try:
                        p_obj = json.loads(data["policy.json"])
                        if isinstance(p_obj, dict):
                            if not p_obj.get("shard") and labels.get("p15.gdc.goog/shard"):
                                p_obj["shard"] = str(labels["p15.gdc.goog/shard"])
                            raw_projects.append((str(fpath), p_obj))
                    except Exception as exc:
                        schema_errors.append(
                            {
                                "source": str(fpath),
                                "project_id": str(labels.get("p15.gdc.goog/project") or fpath.stem),
                                "error": f"Invalid policy.json in ConfigMap: {exc}",
                            }
                        )
                elif "project-quotas.json" in data:
                    try:
                        legacy = json.loads(data["project-quotas.json"])
                        if isinstance(legacy.get("tiers"), dict):
                            tiers.update(legacy["tiers"])
                        for entry in legacy.get("projects") or []:
                            raw_projects.append((str(fpath), entry))
                    except Exception as exc:
                        schema_errors.append(
                            {"source": str(fpath), "project_id": fpath.stem, "error": f"Invalid project-quotas.json: {exc}"}
                        )
            elif kind:
                # Ignore non-quota Kubernetes manifests (e.g. RBAC Role/RoleBinding in the same folder)
                continue
            elif isinstance(doc.get("tiers"), dict) and "project_id" not in doc:
                tiers.update(doc["tiers"])
                for entry in doc.get("projects") or []:
                    raw_projects.append((str(fpath), entry))
            elif "project_id" in doc:
                raw_projects.append((str(fpath), doc))
            elif isinstance(doc.get("projects"), list):
                for entry in doc["projects"]:
                    raw_projects.append((str(fpath), entry))

    resolved: list[dict[str, Any]] = []
    for src, raw_p in raw_projects:
        try:
            resolved.append(resolve_project_policy(raw_p, tiers=tiers))
        except Exception as exc:
            pid = str(raw_p.get("project_id") or Path(src).stem) if isinstance(raw_p, dict) else Path(src).stem
            schema_errors.append({"source": src, "project_id": pid, "error": str(exc)})

    return resolved, tiers, schema_errors
