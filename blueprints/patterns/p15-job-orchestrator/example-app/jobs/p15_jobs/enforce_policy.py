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
"""Starter Worker 3: `enforce-resource-policy` (3-Tier `audit` -> `hitl-approval` -> `enforce`)."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import ssl
import sys
from typing import Any, Callable
import urllib.parse
import urllib.request

_COMMON_PARENT = str(Path(__file__).resolve().parents[2])
if _COMMON_PARENT not in sys.path:
    sys.path.insert(0, _COMMON_PARENT)

from common.storage import DualModeStorageAdapter  # noqa: E402

REQUIRED_LABELS = {
    "p15.gdc.goog/cost-center": "shared-platform",
    "p15.gdc.goog/managed-tier": "standard",
}
SA_TOKEN_PATH = Path("/var/run/secrets/kubernetes.io/serviceaccount/token")
SA_CA_PATH = Path("/var/run/secrets/kubernetes.io/serviceaccount/ca.crt")


def _in_cluster_configmap_mutator(res: dict[str, Any], planned_patch: dict[str, Any]) -> None:
    """Apply an optimistic-locked Kubernetes merge-patch in-cluster when running live."""
    k8s_host = os.getenv("KUBERNETES_SERVICE_HOST", "").strip()
    if not k8s_host or not SA_TOKEN_PATH.is_file():
        raise RuntimeError("No mutator configured and in-cluster Kubernetes API credentials are unavailable")
    k8s_port = os.getenv("KUBERNETES_SERVICE_PORT", "443").strip()
    host_fmt = f"[{k8s_host}]" if ":" in k8s_host else k8s_host
    ns = str(res["namespace"])
    name = str(res["name"])
    kind = str(res.get("kind", "ConfigMap"))
    if kind != "ConfigMap":
        raise RuntimeError(f"Unsupported in-cluster starter worker target kind: {kind!r}")
    rv = str(res.get("resourceVersion") or "")
    patch_body = dict(planned_patch)
    if rv:
        meta_patch = dict(patch_body.get("metadata") or {})
        meta_patch["resourceVersion"] = rv
        patch_body["metadata"] = meta_patch
    url = (
        f"https://{host_fmt}:{k8s_port}/api/v1/namespaces/"
        f"{urllib.parse.quote(ns, safe='')}/configmaps/{urllib.parse.quote(name, safe='')}"
    )
    token = SA_TOKEN_PATH.read_text(encoding="utf-8").strip()
    ctx = ssl.create_default_context(cafile=str(SA_CA_PATH))
    req = urllib.request.Request(
        url,
        data=json.dumps(patch_body).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "Content-Type": "application/merge-patch+json",
        },
        method="PATCH",
    )
    with urllib.request.urlopen(req, context=ctx, timeout=10) as resp:
        if resp.status >= 400:
            raise RuntimeError(f"K8s PATCH ConfigMap/{ns}/{name} failed with HTTP {resp.status}")


def _patch_digest(patch: dict[str, Any], rv: str) -> str:
    raw = json.dumps({"patch": patch, "target_resource_version": rv}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def execute_enforce_resource_policy(
    job_id: str,
    run_id: str,
    window_start: str,
    window_end: str,
    enforcement_mode: str,
    storage: DualModeStorageAdapter,
    resources: list[dict[str, Any]] | None = None,
    max_actions_per_run: int = 5,
    mutator: Callable[[dict[str, Any], dict[str, Any]], None] | None = None,
    namespace: str | None = None,
) -> dict[str, Any]:
    """Detect missing mandatory labels/TTL annotations and execute bounded 3-tier enforcement."""
    if enforcement_mode == "auto-remediate":
        enforcement_mode = "enforce"
    if enforcement_mode not in ("audit", "dry-run", "hitl-approval", "enforce"):
        raise ValueError(f"Invalid enforcement_mode: {enforcement_mode!r}")

    eff_ns = (namespace or os.getenv("NAMESPACE", "platform-jobs")).strip() or "platform-jobs"
    candidates = resources if resources is not None else [
        {
            "kind": "ConfigMap",
            "namespace": eff_ns,
            "name": "sample-unlabelled-cfg",
            "resourceVersion": "101",
            "labels": {},
            "annotations": {},
        }
    ]

    effective_mutator = mutator
    if effective_mutator is None and enforcement_mode == "enforce" and os.getenv("KUBERNETES_SERVICE_HOST"):
        effective_mutator = _in_cluster_configmap_mutator

    violations: list[dict[str, Any]] = []
    actions_taken: list[dict[str, Any]] = []

    for res in candidates:
        cur_labels = dict(res.get("labels") or {})
        missing = {k: default_v for k, default_v in REQUIRED_LABELS.items() if k not in cur_labels}
        if not missing:
            continue

        rv = str(res.get("resourceVersion", "1"))
        planned_patch = {"metadata": {"labels": missing}}
        digest = _patch_digest(planned_patch, rv)
        ns = str(res.get("namespace") or eff_ns)
        kind = str(res.get("kind", "ConfigMap"))
        name = str(res.get("name", "unknown"))

        snap_uri = ""
        if enforcement_mode in ("dry-run", "hitl-approval", "enforce"):
            snap_key = f"snapshots/{ns}/{kind.lower()}-{name}-rv{rv}.json"
            snap_uri = storage.put_json(snap_key, res, redact=True)

        violation_entry = {
            "target_kind": kind,
            "target_namespace": ns,
            "target_name": name,
            "target_resource_version": rv,
            "rule_id": "POL-LABEL-REQUIRED-001",
            "severity": "warning",
            "planned_patch": planned_patch,
            "planned_patch_sha256": digest,
            "snapshot_uri": snap_uri,
        }
        violations.append(violation_entry)

        if enforcement_mode == "enforce" and len(actions_taken) < max_actions_per_run:
            if effective_mutator is None:
                # Never claim an action was executed if no mutator was provided or available
                continue
            effective_mutator(res, planned_patch)
            actions_taken.append(
                {
                    "target": f"{kind}/{ns}/{name}",
                    "applied_patch": planned_patch,
                    "snapshot_uri": snap_uri,
                }
            )

    return {
        "job_id": job_id,
        "run_id": run_id,
        "mode": "enforce-resource-policy",
        "enforcement_mode": enforcement_mode,
        "status": "Succeeded",
        "window_start": window_start,
        "window_end": window_end,
        "items_processed": len(candidates),
        "violations": violations,
        "actions_taken": actions_taken,
        "watermark_end": window_end,
        "metrics": {
            "resources_scanned": len(candidates),
            "violations_detected": len(violations),
            "actions_executed": len(actions_taken),
        },
    }
