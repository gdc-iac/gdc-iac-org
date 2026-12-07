#!/usr/bin/env python3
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
"""Shift-Left CI Gate: Per-Project Plane 2 & Plane 1 Quota Budget Validator.

Sums requested capacity across a project's GitOps KRM repository (`VirtualMachine`,
`VirtualMachineDisk`, `DBCluster` across PostgreSQL/AlloyDB Omni/Oracle, `Cluster`
using `nodeCount`, `Bucket`, `QuotaValue`, `HarborProject`, and `ResourceQuota`) and
blocks the merge request before Argo CD or Flux reconciles if any Plane 2 cap is
exceeded, any `-1` unlimited default remains, or a Plane 1 `ResourceQuota` exceeds PA bounds.

Supports both the scalable per-project GitOps directory (`--quota-registry-dir`) and the
legacy single-file JSON registry (`--quota-registry-json`).
"""

from __future__ import annotations

import argparse
import importlib.util
import json
from pathlib import Path
import sys
from typing import Any

_SCRIPT_DIR = Path(__file__).resolve().parent
_EXAMPLE_DIR = _SCRIPT_DIR.parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from _krm_loader import load_krm_documents, load_krm_files


def _load_quota_common() -> Any:
    """Load `p15_jobs/quota_common.py` without shadowing `example-app/jobs/p15_jobs`."""
    mod_name = "_p15_quota_common_shared"
    if mod_name in sys.modules:
        return sys.modules[mod_name]
    spec = importlib.util.spec_from_file_location(mod_name, _EXAMPLE_DIR / "p15_jobs" / "quota_common.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


_QC = _load_quota_common()
VM_MACHINE_TYPE_SPECS = _QC.VM_MACHINE_TYPE_SPECS


def validate_quota_budget(
    docs: list[dict[str, Any]],
    quota_spec: dict[str, Any],
) -> tuple[dict[str, float], list[str]]:
    """Sum requested resources across KRM manifests and verify against PA quota caps."""
    totals = {
        "max_vm_vcpu": 0.0,
        "max_vm_ram_gi": 0.0,
        "max_disk_gib": 0.0,
        "max_db_clusters": 0.0,
        "max_db_vcpu": 0.0,
        "max_cluster_nodes": 0.0,
        "max_buckets": 0.0,
    }
    errors: list[str] = []
    expected_p1 = dict(quota_spec.get("plane1_k8s_resource_quota") or {})
    plane2_caps = {k: float(v) for k, v in (quota_spec.get("plane2_caps") or {}).items()}
    gemini_cap = quota_spec.get("gemini_rpm_cap")
    harbor_cap = quota_spec.get("harbor_storage_gb")

    for doc in docs:
        kind = str(doc.get("kind") or "")
        name = str((doc.get("metadata") or {}).get("name") or "unnamed")
        spec = doc.get("spec") or {}
        if kind == "VirtualMachine":
            vcpu, ram = _QC.extract_vm_resources(doc)
            totals["max_vm_vcpu"] += vcpu
            totals["max_vm_ram_gi"] += ram
        elif kind == "VirtualMachineDisk":
            totals["max_disk_gib"] += _QC.parse_k8s_bytes_gib(spec.get("size") or 0)
        elif kind == "DBCluster":
            totals["max_db_clusters"] += 1.0
            totals["max_db_vcpu"] += _QC.extract_db_vcpu(spec)
        elif kind == "Cluster":
            totals["max_cluster_nodes"] += _QC.extract_cluster_node_count(spec)
        elif kind == "Bucket":
            totals["max_buckets"] += 1.0
        elif kind == "QuotaValue":
            val = doc.get("value", spec.get("value"))
            if val is not None and int(val) == -1 and gemini_cap is not None:
                errors.append(f"QuotaValue/{name} sets unlimited (-1); PA cap is {gemini_cap}")
            elif val is not None and gemini_cap is not None and int(val) > int(gemini_cap):
                errors.append(f"QuotaValue/{name} requests {val} > PA cap {gemini_cap}")
        elif kind == "HarborProject":
            sq = _QC.extract_harbor_storage_gb(spec)
            if sq is not None and sq == -1 and harbor_cap is not None:
                errors.append(f"HarborProject/{name} sets unlimited storageQuotaGB (-1); PA cap is {harbor_cap} GiB")
            elif sq is not None and harbor_cap is not None and sq > int(harbor_cap):
                errors.append(f"HarborProject/{name} requests {sq} GiB > PA cap {harbor_cap} GiB")
        elif kind == "ResourceQuota" and expected_p1:
            hard = dict(spec.get("hard") or {})
            for k, exp_v in expected_p1.items():
                if k in hard and _QC.parse_k8s_quantity_canonical(k, hard[k]) > _QC.parse_k8s_quantity_canonical(k, exp_v) + 1e-6:
                    errors.append(
                        f"ResourceQuota/{name} raises '{k}' to {hard[k]!r}, exceeding PA canonical cap {exp_v!r}"
                    )

    for cap_key, limit in plane2_caps.items():
        used = totals.get(cap_key, 0.0)
        if used > limit:
            errors.append(f"Plane 2 quota breach on '{cap_key}': requested {used} > project cap {limit}")

    return totals, errors


def _load_project_spec(
    project_id: str,
    registry_json: str = "",
    registry_dir: str = "",
) -> dict[str, Any] | None:
    if registry_dir:
        projects, _, _ = _QC.parse_registry_directory(Path(registry_dir), krm_loader_fn=load_krm_documents)
        return next((p for p in projects if p.get("project_id") == project_id), None)
    reg = json.loads(Path(registry_json).read_text(encoding="utf-8"))
    tiers = dict(reg.get("tiers") or {})
    raw_proj = next((p for p in reg.get("projects") or [] if p.get("project_id") == project_id), None)
    return _QC.resolve_project_policy(raw_proj, tiers=tiers) if raw_proj else None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Validate KRM manifests against PA per-project quota caps.")
    parser.add_argument("--project-id", required=True)
    src_group = parser.add_mutually_exclusive_group(required=True)
    src_group.add_argument("--quota-registry-dir", default="", help="Path to scalable per-project GitOps quota dir")
    src_group.add_argument("--quota-registry-json", default="", help="Path to legacy project-quotas.json")
    parser.add_argument("paths", nargs="+", help="Manifest files or directories to sum and validate")
    args = parser.parse_args(argv)

    proj = _load_project_spec(
        project_id=args.project_id,
        registry_json=args.quota_registry_json,
        registry_dir=args.quota_registry_dir,
    )
    if proj is None:
        src = args.quota_registry_dir or args.quota_registry_json
        sys.stderr.write(f"ERROR: Project '{args.project_id}' not found in {src}\n")
        return 2

    loaded = load_krm_files([Path(p) for p in args.paths])
    docs = [doc for _, doc in loaded]
    totals, errors = validate_quota_budget(docs, proj.get("quotas") or {})
    print(json.dumps({"project_id": args.project_id, "requested_totals": totals, "error_count": len(errors)}))
    if errors:
        for err in errors:
            sys.stderr.write(f"FAIL: {err}\n")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
