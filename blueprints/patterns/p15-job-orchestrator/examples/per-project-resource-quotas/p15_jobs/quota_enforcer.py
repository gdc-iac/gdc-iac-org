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
"""Org-Wide Per-Project Resource Quota Auditor, Drift Reconciler & Headroom Reporter.

Implements `--mode enforce-project-quotas` on Pattern 15's `gdc-standard-job-runner-v1` contract:
  - Reads canonical per-project quota specs from scalable per-project labelled `ConfigMap`s
    (`p15.gdc.goog/quota-policy=true` + `ConfigMap/p15-quota-tiers`), a GitOps directory, or
    legacy `ConfigMap/p15-project-quota-registry` — isolating malformed entries cleanly
    (`POL-QUOTA-SCHEMA-000`).
  - Polls Plane 1 Kubernetes `ResourceQuota` objects (cluster-wide single list when multi-ns)
    and Plane 2 GDC IaaS/PaaS CRDs across both the Zonal Management API (`Cluster` using
    `nodeCount`, `VirtualMachine` with dynamic `VirtualMachineType` discovery,
    `VirtualMachineDisk`, PostgreSQL/AlloyDB Omni/Oracle `DBCluster`, `Bucket`, immutable
    `HarborProject.spec.harborProjectConfig.storageQuotaGB`) and the Global Org API
    (`quotamanagement.global.gdc.goog/v1alpha1` `QuotaValue`, including absent-override `-1`
    inheritance checks) using bounded parallel workers.
  - Persists WAL-first immutable JSON, a deterministic per-shard `latest.json` pointer (for
    O(shards) Dashboard loading without full-bucket listing), `project-quota-headroom.csv`,
    and an optional post-WAL upsert into `platform_jobs.project_quota_index` (non-blocking
    so PostgreSQL HA failovers never disrupt quota auditing).
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import csv
from datetime import datetime, timezone
import io
import os
from pathlib import Path
from typing import Any, Callable
import urllib.parse

from common.redaction import redact_payload
from common.storage import DualModeStorageAdapter, build_job_artifact_key
from .k8s_registry import (
    EXCLUDED_NS_PREFIXES,
    K8sPermissionError,
    compute_patch_sha256,
    discover_vm_machine_types,
    in_cluster_api_server,
    k8s_get_items,
    load_plane2_stepping_stone_fixture,
    load_project_quota_registry_with_errors,
    window_slug,
)
from .pg_index import ProjectQuotaIndexStore
from .quota_common import (
    ALLOWED_BREACH_ACTIONS,
    VM_MACHINE_TYPE_SPECS,
    extract_cluster_node_count,
    extract_db_vcpu,
    extract_harbor_storage_gb,
    extract_vm_resources,
    parse_k8s_bytes_gib,
    parse_k8s_cpu,
    parse_k8s_quantity_canonical,
    resolve_breach_action,
)

# Plane 2 Zonal Management API (`MANAGEMENT_KUBECONFIG` / `GDC_MGMT_API_SERVER`) endpoints
PLANE2_ZONAL_ENDPOINTS: tuple[tuple[str, str], ...] = (
    ("Cluster", "/apis/cluster.gdc.goog/v1/namespaces/{ns}/clusters"),
    ("VirtualMachine", "/apis/virtualmachine.gdc.goog/v1/namespaces/{ns}/virtualmachines"),
    ("VirtualMachineDisk", "/apis/virtualmachine.gdc.goog/v1/namespaces/{ns}/virtualmachinedisks"),
    ("DBCluster", "/apis/postgresql.dbadmin.gdc.goog/v1/namespaces/{ns}/dbclusters"),
    ("DBCluster", "/apis/alloydbomni.dbadmin.gdc.goog/v1/namespaces/{ns}/dbclusters"),
    ("DBCluster", "/apis/oracle.dbadmin.gdc.goog/v1/namespaces/{ns}/dbclusters"),
    ("Bucket", "/apis/object.gdc.goog/v1/namespaces/{ns}/buckets"),
    ("HarborProject", "/apis/artifact.private.gdc.goog/v1alpha1/namespaces/{ns}/harborprojects"),
)

# Plane 2 Global Org API (`GLOBAL_ORG_KUBECONFIG` / `GDC_GLOBAL_API_SERVER`) endpoints
PLANE2_GLOBAL_ENDPOINTS: tuple[tuple[str, str], ...] = (
    ("QuotaValue", "/apis/quotamanagement.global.gdc.goog/v1alpha1/namespaces/{ns}/quotavalues"),
)

# Combined endpoint tuple kept for backward compatibility
PLANE2_QUOTA_ENDPOINTS: tuple[tuple[str, str], ...] = PLANE2_ZONAL_ENDPOINTS + PLANE2_GLOBAL_ENDPOINTS


# Plane 1 User Cluster credential roots ONLY (never mount or reference Plane 2/3
# org-level `/etc/gdc-mgmt-auth` or `/etc/gdc-global-auth` credentials from a
# per-project Plane 1 cluster definition).
ALLOWED_CLUSTER_AUTH_ROOTS = (
    Path("/var/run/secrets"),
    Path("/etc/gdc-certs"),
    Path("/etc/p15-tls"),
    Path("/etc/p15-cluster-auth"),
)


def _make_plane1_config_error_finding(
    project_id: str,
    cluster_name: str,
    run_ns: str,
    error_msg: str,
) -> dict[str, Any]:
    """Build a fault-isolated finding for an invalid Plane 1 cluster endpoint or auth path."""
    return {
        "project_id": project_id,
        "target_plane": "plane1-user-cluster",
        "target_kind": "ConfigMap",
        "target_namespace": run_ns,
        "target_name": cluster_name or "plane1-cluster-config",
        "target_resource_version": "0",
        "rule_id": "POL-QUOTA-SCHEMA-000",
        "severity": "high",
        "enforcement_tier": "platform",
        "breach_action": "alert-only",
        "reason": f"Invalid Plane 1 cluster configuration: {error_msg}",
        "planned_patch": {},
        "planned_patch_sha256": compute_patch_sha256({}, "0"),
        "remediation_channel": "alert-only",
    }


def _validate_cluster_api_server(api_server: str) -> str:
    """Ensure Plane 1 `api_server` uses strict `https://` with valid host and no userinfo."""
    cleaned = str(api_server or "").strip()
    if not cleaned:
        return ""
    parsed = urllib.parse.urlparse(cleaned)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError(f"Invalid Plane 1 cluster api_server URL (must be https:// without credentials): {cleaned!r}")
    return cleaned


def _validate_cluster_secret_file(path_str: str, field_name: str) -> Path | None:
    """Confine cluster `token_file`/`ca_file` paths strictly to allowlisted secret mount roots."""
    cleaned = str(path_str or "").strip()
    if not cleaned:
        return None
    if "\x00" in cleaned or not cleaned.startswith("/"):
        raise ValueError(f"Disallowed {field_name} path (must be absolute under allowlisted secret mount): {cleaned!r}")
    resolved = Path(cleaned).resolve()
    for root in ALLOWED_CLUSTER_AUTH_ROOTS:
        root_res = root.resolve()
        if resolved == root_res or root_res in resolved.parents:
            return resolved
    raise ValueError(
        f"Disallowed {field_name} path {cleaned!r}; must reside under {[str(r) for r in ALLOWED_CLUSTER_AUTH_ROOTS]}"
    )


def _is_gemini_quotavalue(item: dict[str, Any]) -> bool:
    """Return True if a `QuotaValue` CR belongs to Gemini / Vertex AI rate-limit quotas."""
    spec = item.get("spec") or {}
    q_ref = spec.get("quota") if isinstance(spec.get("quota"), dict) else {}
    group = str(q_ref.get("group") or "").lower()
    q_name = str(q_ref.get("name") or "").lower()
    meta_name = str((item.get("metadata") or {}).get("name") or "").lower()
    if group:
        return any(tok in group for tok in ("gemini", "aiplatform", "vertex"))
    if q_name:
        return any(tok in q_name for tok in ("gemini", "chatcompletion", "generatecontent"))
    return "gemini" in meta_name


def write_latest_shard_pointer(
    storage: DualModeStorageAdapter,
    pointer_key: str,
    pointer_doc: dict[str, Any],
) -> bool:
    """Atomically advance `latest.json` ONLY when `window_end` is >= the currently stored pointer."""
    new_end = str(pointer_doc.get("window_end") or "")
    try:
        existing = storage.get_json(pointer_key)
    except Exception:
        existing = None
    if isinstance(existing, dict):
        old_end = str(existing.get("window_end") or "")
        if old_end and new_end and new_end < old_end:
            return False
    storage.put_json(pointer_key, pointer_doc, redact=False)
    return True


def evaluate_project_quotas(
    proj: dict[str, Any],
    plane1_rqs: list[tuple[str, str, dict[str, Any]]],
    plane2_items: list[tuple[str, dict[str, Any]]],
    machine_type_specs: dict[str, tuple[float, float]] | None = None,
    check_missing_quotavalue: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Evaluate a single project's Plane 1 ResourceQuotas and Plane 2 aggregate capacity against caps."""
    project_id = str(proj["project_id"])
    gitops_repo = str(proj.get("gitops_repo") or f"gitlab.gdc.local/platform/{project_id}-iac")
    qspec = proj.get("quotas") or {}
    warn_pct = float(qspec.get("warn_pct", 80))
    crit_pct = float(qspec.get("critical_pct", 95))
    enforcement_tier = str(qspec.get("enforcement_tier") or "prod-mr-only")
    breach_action, safety_downgraded = resolve_breach_action(qspec)
    expected_p1_hard: dict[str, str] = dict(qspec.get("plane1_k8s_resource_quota") or {})
    plane2_caps: dict[str, float] = {k: float(v) for k, v in (qspec.get("plane2_caps") or {}).items()}
    gemini_rpm_cap = qspec.get("gemini_rpm_cap")
    harbor_storage_gb = qspec.get("harbor_storage_gb")
    vm_specs = machine_type_specs or VM_MACHINE_TYPE_SPECS

    headroom_rows: list[dict[str, Any]] = []
    findings: list[dict[str, Any]] = []
    mr_exports: list[dict[str, Any]] = []

    def _record_mr(
        target_plane: str,
        target_kind: str,
        target_ns: str,
        target_name: str,
        rv: str,
        rule_id: str,
        severity: str,
        reason: str,
        planned_patch: dict[str, Any],
        file_path: str,
        ci_freeze: bool = False,
        extra_meta: dict[str, Any] | None = None,
    ) -> None:
        sha = compute_patch_sha256(planned_patch, rv)
        mr_payload: dict[str, Any] = {
            "project_id": project_id,
            "gitops_repo": gitops_repo,
            "target_branch": "main",
            "source_branch": f"p15/fix-quota-{project_id}-{target_name}",
            "file_path": file_path,
            "commit_message": f"fix(project-quota): remediate {rule_id} on {target_kind}/{target_ns}/{target_name}",
            "patch_json": planned_patch,
            "planned_patch_sha256": sha,
            "target_plane": target_plane,
            "target_kind": target_kind,
            "target_namespace": target_ns,
            "target_name": target_name,
            "rule_id": rule_id,
            "severity": severity,
            "enforcement_tier": enforcement_tier,
            "breach_action": breach_action,
            "ci_freeze_recommended": ci_freeze,
            "reason": reason,
        }
        if extra_meta:
            mr_payload.update(extra_meta)
        mr_exports.append(mr_payload)
        finding_payload: dict[str, Any] = {
            "project_id": project_id,
            "target_plane": target_plane,
            "target_kind": target_kind,
            "target_namespace": target_ns,
            "target_name": target_name,
            "target_resource_version": rv,
            "rule_id": rule_id,
            "severity": severity,
            "enforcement_tier": enforcement_tier,
            "breach_action": breach_action,
            "breach_safety_downgraded": safety_downgraded,
            "ci_freeze_recommended": ci_freeze,
            "reason": reason,
            "planned_patch": planned_patch,
            "planned_patch_sha256": sha,
            "remediation_channel": "gitops-mr-export",
        }
        if extra_meta:
            finding_payload.update(extra_meta)
        findings.append(finding_payload)

    def _record_breach(
        target_plane: str,
        target_kind: str,
        target_ns: str,
        target_name: str,
        rv: str,
        reason: str,
        planned_patch: dict[str, Any],
        file_path: str,
    ) -> None:
        """Route a 100%+ quota breach according to the project's configured `breach_action`."""
        sha = compute_patch_sha256(planned_patch, rv)
        if breach_action == "alert-only":
            findings.append(
                {
                    "project_id": project_id,
                    "target_plane": target_plane,
                    "target_kind": target_kind,
                    "target_namespace": target_ns,
                    "target_name": target_name,
                    "target_resource_version": rv,
                    "rule_id": "POL-QUOTA-BREACH-003",
                    "severity": "critical",
                    "enforcement_tier": enforcement_tier,
                    "breach_action": breach_action,
                    "breach_safety_downgraded": safety_downgraded,
                    "ci_freeze_recommended": False,
                    "reason": reason,
                    "planned_patch": {},
                    "planned_patch_sha256": sha,
                    "remediation_channel": "alert-only",
                }
            )
            return
        if breach_action == "hitl-scale-down":
            findings.append(
                {
                    "project_id": project_id,
                    "target_plane": target_plane,
                    "target_kind": target_kind,
                    "target_namespace": target_ns,
                    "target_name": target_name,
                    "target_resource_version": rv,
                    "rule_id": "POL-QUOTA-BREACH-003",
                    "severity": "critical",
                    "enforcement_tier": enforcement_tier,
                    "breach_action": breach_action,
                    "breach_safety_downgraded": False,
                    "ci_freeze_recommended": True,
                    "requires_four_eyes": True,
                    "reason": f"{reason} (non-prod Four-Eyes HITL scale-down approval required)",
                    "planned_patch": planned_patch,
                    "planned_patch_sha256": sha,
                    "remediation_channel": "hitl-approval-queue",
                }
            )
            return
        _record_mr(
            target_plane=target_plane,
            target_kind=target_kind,
            target_ns=target_ns,
            target_name=target_name,
            rv=rv,
            rule_id="POL-QUOTA-BREACH-003",
            severity="critical",
            reason=reason,
            planned_patch=planned_patch,
            file_path=file_path,
            ci_freeze=(breach_action == "block-ci-and-mr"),
        )

    # --- 1. Plane 1 Kubernetes ResourceQuota Drift & Headroom ---
    if expected_p1_hard and not plane1_rqs:
        _record_mr(
            target_plane="k8s-user-cluster",
            target_kind="ResourceQuota",
            target_ns=project_id,
            target_name=f"{project_id}-quota",
            rv="0",
            rule_id="POL-QUOTA-DRIFT-001",
            severity="high",
            reason=f"Expected PA-managed ResourceQuota missing in namespace '{project_id}'",
            planned_patch={"spec": {"hard": expected_p1_hard}},
            file_path=f"projects/{project_id}/k8s/resourcequota.yaml",
        )
    else:
        for cluster_name, ns, rq in plane1_rqs:
            meta = rq.get("metadata") or {}
            rq_name = str(meta.get("name") or f"{ns}-quota")
            rv = str(meta.get("resourceVersion") or "1")
            actual_hard = dict((rq.get("spec") or {}).get("hard") or {})
            actual_used = dict((rq.get("status") or {}).get("used") or {})

            drifted_keys: dict[str, str] = {}
            for k, exp_val in expected_p1_hard.items():
                act_val = actual_hard.get(k)
                if (
                    act_val is None
                    or abs(parse_k8s_quantity_canonical(k, act_val) - parse_k8s_quantity_canonical(k, exp_val)) > 1e-6
                ):
                    drifted_keys[k] = exp_val
            if drifted_keys:
                _record_mr(
                    target_plane="k8s-user-cluster",
                    target_kind="ResourceQuota",
                    target_ns=ns,
                    target_name=rq_name,
                    rv=rv,
                    rule_id="POL-QUOTA-DRIFT-001",
                    severity="high",
                    reason=(
                        f"ResourceQuota '{ns}/{rq_name}' drifted from PA spec on keys "
                        f"{sorted(drifted_keys.keys())}"
                    ),
                    planned_patch={"spec": {"hard": expected_p1_hard}},
                    file_path=f"projects/{project_id}/k8s/resourcequota-{rq_name}.yaml",
                )

            for k, limit_str in actual_hard.items():
                limit_num = parse_k8s_quantity_canonical(k, limit_str)
                used_num = parse_k8s_quantity_canonical(k, actual_used.get(k, "0"))
                pct = round((used_num / limit_num) * 100.0, 2) if limit_num > 0 else 0.0
                status = "ok"
                if used_num > limit_num:
                    status = "breach"
                elif pct >= crit_pct:
                    status = "critical-warn"
                elif pct >= warn_pct:
                    status = "warn"
                headroom_rows.append(
                    {
                        "project_id": project_id,
                        "plane": "k8s-user-cluster",
                        "scope": f"{cluster_name}/{ns}/{rq_name}",
                        "metric": f"k8s:{k}",
                        "used": round(used_num, 3),
                        "limit": round(limit_num, 3),
                        "utilisation_pct": pct,
                        "status": status,
                    }
                )
                if status == "breach":
                    _record_breach(
                        target_plane="k8s-user-cluster",
                        target_kind="ResourceQuota",
                        target_ns=ns,
                        target_name=rq_name,
                        rv=rv,
                        reason=f"Plane 1 quota '{k}' breached at {pct}% ({used_num}/{limit_num})",
                        planned_patch={"quota_remediation": {"metric": f"k8s:{k}", "used": used_num, "limit": limit_num}},
                        file_path=f"projects/{project_id}/k8s/remediate-{rq_name}.yaml",
                    )
                elif status in ("warn", "critical-warn"):
                    findings.append(
                        {
                            "project_id": project_id,
                            "target_plane": "k8s-user-cluster",
                            "target_kind": "ResourceQuota",
                            "target_namespace": ns,
                            "target_name": rq_name,
                            "target_resource_version": rv,
                            "rule_id": "POL-QUOTA-WARN-002",
                            "severity": "high" if status == "critical-warn" else "medium",
                            "enforcement_tier": enforcement_tier,
                            "breach_action": breach_action,
                            "reason": f"Plane 1 quota '{k}' at {pct}% ({used_num}/{limit_num})",
                            "planned_patch": {},
                            "planned_patch_sha256": compute_patch_sha256({}, rv),
                            "remediation_channel": "alert-only",
                        }
                    )

    # --- 2. Plane 2 Aggregate IaaS / PaaS Quota Summing & Unlimited `-1` Hygiene ---
    totals = {
        "max_vm_vcpu": 0.0,
        "max_vm_ram_gi": 0.0,
        "max_disk_gib": 0.0,
        "max_db_clusters": 0.0,
        "max_db_vcpu": 0.0,
        "max_cluster_nodes": 0.0,
        "max_buckets": 0.0,
    }
    saw_quotavalue = False

    for kind, item in plane2_items:
        meta = item.get("metadata") or {}
        name = str(meta.get("name") or "unknown")
        ns = str(meta.get("namespace") or project_id)
        rv = str(meta.get("resourceVersion") or "1")
        spec = item.get("spec") or {}

        if kind == "VirtualMachine":
            vcpu, ram_gi = extract_vm_resources(item, machine_type_specs=vm_specs)
            totals["max_vm_vcpu"] += vcpu
            totals["max_vm_ram_gi"] += ram_gi
        elif kind == "VirtualMachineDisk":
            totals["max_disk_gib"] += parse_k8s_bytes_gib(spec.get("size") or 0)
        elif kind == "DBCluster":
            totals["max_db_clusters"] += 1.0
            totals["max_db_vcpu"] += extract_db_vcpu(spec)
        elif kind == "Cluster":
            totals["max_cluster_nodes"] += extract_cluster_node_count(spec)
        elif kind == "Bucket":
            totals["max_buckets"] += 1.0
        elif kind == "QuotaValue":
            if not _is_gemini_quotavalue(item):
                continue
            saw_quotavalue = True
            val = item.get("value", spec.get("value"))
            if val is not None and gemini_rpm_cap is not None:
                val_int = int(val)
                cap_int = int(gemini_rpm_cap)
                if val_int == -1:
                    _record_mr(
                        target_plane="org-global-api",
                        target_kind="QuotaValue",
                        target_ns=ns,
                        target_name=name,
                        rv=rv,
                        rule_id="POL-QUOTA-UNLIMITED-004",
                        severity="high",
                        reason=f"Gemini QuotaValue '{name}' is left on unlimited (-1); PA cap is {cap_int}",
                        planned_patch={"value": cap_int},
                        file_path=f"projects/{project_id}/quotas/quotavalue-{name}.yaml",
                    )
                elif val_int > cap_int:
                    _record_breach(
                        target_plane="org-global-api",
                        target_kind="QuotaValue",
                        target_ns=ns,
                        target_name=name,
                        rv=rv,
                        reason=f"Gemini QuotaValue '{name}' value ({val_int}) exceeds PA cap ({cap_int})",
                        planned_patch={"value": cap_int},
                        file_path=f"projects/{project_id}/quotas/quotavalue-{name}.yaml",
                    )
        elif kind == "HarborProject":
            sq = extract_harbor_storage_gb(spec)
            if sq is not None and harbor_storage_gb is not None:
                cap_gb = int(harbor_storage_gb)
                if sq == -1:
                    _record_mr(
                        target_plane="org-mgmt-api",
                        target_kind="HarborProject",
                        target_ns=ns,
                        target_name=name,
                        rv=rv,
                        rule_id="POL-QUOTA-UNLIMITED-004",
                        severity="high",
                        reason=(
                            f"HarborProject '{name}' spec.harborProjectConfig.storageQuotaGB is unlimited (-1); "
                            f"PA cap is {cap_gb} GiB (field is immutable after creation — migrate to a "
                            "capped HarborProject)"
                        ),
                        planned_patch={"spec": {"harborProjectConfig": {"storageQuotaGB": cap_gb}}},
                        file_path=f"projects/{project_id}/quotas/harborproject-{name}.yaml",
                        extra_meta={"immutable_recreate_required": True},
                    )
                elif sq > cap_gb:
                    _record_mr(
                        target_plane="org-mgmt-api",
                        target_kind="HarborProject",
                        target_ns=ns,
                        target_name=name,
                        rv=rv,
                        rule_id="POL-QUOTA-BREACH-003",
                        severity="critical",
                        reason=(
                            f"HarborProject '{name}' spec.harborProjectConfig.storageQuotaGB ({sq} GiB) exceeds "
                            f"PA cap ({cap_gb} GiB; field is immutable after creation — migrate to a capped HarborProject)"
                        ),
                        planned_patch={"spec": {"harborProjectConfig": {"storageQuotaGB": cap_gb}}},
                        file_path=f"projects/{project_id}/quotas/harborproject-{name}.yaml",
                        ci_freeze=(breach_action == "block-ci-and-mr"),
                        extra_meta={"immutable_recreate_required": True},
                    )

    # Detect projects lacking any project-level QuotaValue override (silently inheriting -1 from quota-system)
    if check_missing_quotavalue and gemini_rpm_cap is not None and not saw_quotavalue:
        _record_mr(
            target_plane="org-global-api",
            target_kind="QuotaValue",
            target_ns=project_id,
            target_name="large-gemini-chat-completion-request-per-minute-quota",
            rv="0",
            rule_id="POL-QUOTA-UNLIMITED-004",
            severity="high",
            reason=(
                f"No project-level Gemini QuotaValue override found in '{project_id}' on Global Org API "
                f"(inherits unlimited -1 from quota-system); PA cap is {gemini_rpm_cap}"
            ),
            planned_patch={
                "apiVersion": "quotamanagement.global.gdc.goog/v1alpha1",
                "kind": "QuotaValue",
                "metadata": {
                    "name": "large-gemini-chat-completion-request-per-minute-quota",
                    "namespace": project_id,
                },
                "spec": {"quota": {"group": "large-gemini.gdc.goog", "name": "ChatCompletionsRequestsPerMinute"}},
                "value": int(gemini_rpm_cap),
            },
            file_path=f"projects/{project_id}/quotas/quotavalue-gemini-rpm.yaml",
        )

    for cap_key, limit_num in plane2_caps.items():
        used_num = totals.get(cap_key, 0.0)
        pct = round((used_num / limit_num) * 100.0, 2) if limit_num > 0 else (100.0 if used_num > 0 else 0.0)
        status = "ok"
        if used_num > limit_num:
            status = "breach"
        elif pct >= crit_pct:
            status = "critical-warn"
        elif pct >= warn_pct:
            status = "warn"
        headroom_rows.append(
            {
                "project_id": project_id,
                "plane": "org-mgmt-api",
                "scope": f"project/{project_id}",
                "metric": f"plane2:{cap_key}",
                "used": round(used_num, 3),
                "limit": round(limit_num, 3),
                "utilisation_pct": pct,
                "status": status,
            }
        )
        if status == "breach":
            _record_breach(
                target_plane="org-mgmt-api",
                target_kind="ProjectQuotaSummary",
                target_ns=project_id,
                target_name=f"{project_id}-{cap_key}",
                rv="1",
                reason=f"Project '{project_id}' exceeded Plane 2 cap '{cap_key}': used {used_num} > limit {limit_num} ({pct}%)",
                planned_patch={"quota_remediation": {"metric": cap_key, "used": used_num, "limit": limit_num}},
                file_path=f"projects/{project_id}/quotas/remediate-{cap_key}.yaml",
            )
        elif status in ("warn", "critical-warn"):
            findings.append(
                {
                    "project_id": project_id,
                    "target_plane": "org-mgmt-api",
                    "target_kind": "ProjectQuotaSummary",
                    "target_namespace": project_id,
                    "target_name": f"{project_id}-{cap_key}",
                    "target_resource_version": "1",
                    "rule_id": "POL-QUOTA-WARN-002",
                    "severity": "high" if status == "critical-warn" else "medium",
                    "enforcement_tier": enforcement_tier,
                    "breach_action": breach_action,
                    "reason": f"Project '{project_id}' Plane 2 '{cap_key}' utilisation at {pct}% ({used_num}/{limit_num})",
                    "planned_patch": {},
                    "planned_patch_sha256": compute_patch_sha256({}, "1"),
                    "remediation_channel": "alert-only",
                }
            )

    return headroom_rows, findings, mr_exports


def _build_index_snapshot(
    proj: dict[str, Any],
    rows: list[dict[str, Any]],
    fnds: list[dict[str, Any]],
    mrs: list[dict[str, Any]],
    run_id: str,
    now_iso: str,
) -> dict[str, Any]:
    q = proj.get("quotas") or {}
    eff_action, _ = resolve_breach_action(q)
    statuses = {str(r.get("status", "ok")).lower() for r in rows}
    rules = {str(f.get("rule_id", "")) for f in fnds}
    if "breach" in statuses or "POL-QUOTA-BREACH-003" in rules:
        health = "breach"
    elif (
        "POL-QUOTA-DRIFT-001" in rules
        or "POL-QUOTA-UNLIMITED-004" in rules
        or "POL-QUOTA-SCHEMA-000" in rules
        or "critical-warn" in statuses
        or "warn" in statuses
    ):
        health = "attention"
    else:
        health = "healthy"
    peak_util = max((float(r.get("utilisation_pct") or 0.0) for r in rows), default=0.0)
    ci_freeze = any(bool(f.get("ci_freeze_recommended")) for f in fnds)
    unlim_count = sum(1 for f in fnds if f.get("rule_id") == "POL-QUOTA-UNLIMITED-004")
    return {
        "project_id": str(proj["project_id"]),
        "shard_key": str(proj.get("shard") or "all"),
        "tier_ref": str(proj.get("tier_ref") or ""),
        "enforcement_tier": str(q.get("enforcement_tier") or "prod-mr-only"),
        "breach_action": eff_action,
        "health": health,
        "peak_util_pct": round(peak_util, 2),
        "ci_freeze_recommended": ci_freeze,
        "unlimited_count": unlim_count,
        "finding_count": len(fnds),
        "last_run_id": run_id,
        "policy": proj,
        "headroom": rows,
        "findings": fnds,
        "mr_exports": mrs,
        "updated_at": now_iso,
    }


def execute_project_quota_enforcement(
    job_id: str,
    run_id: str,
    window_start: str,
    window_end: str,
    shard_key: str,
    enforcement_mode: str,
    storage: DualModeStorageAdapter,
    target_namespaces: list[str],
    namespace: str | None = None,
    registry_override: dict[str, Any] | None = None,
    k8s_list_fn: Callable[[str, str, str, str], list[dict[str, Any]]] | None = None,
    plane2_fixture_override: dict[str, list[dict[str, Any]]] | None = None,
    index_store: ProjectQuotaIndexStore | None = None,
    k8s_get_fn: Callable[[str, str, str, str], dict[str, Any] | None] | None = None,
    now_utc: datetime | None = None,
    write_latest_pointer: bool = True,
) -> dict[str, Any]:
    """Execute per-project quota audit across Plane 1 ResourceQuotas & Plane 2 IaaS/PaaS resources."""
    if enforcement_mode not in ("audit", "dry-run", "hitl-approval", "enforce"):
        raise ValueError(f"Unsupported enforcement_mode: {enforcement_mode!r}")

    now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    run_ns = namespace or os.getenv("NAMESPACE", "platform-jobs")
    list_fn = k8s_list_fn or k8s_get_items
    projects, registry_source, schema_errors = load_project_quota_registry_with_errors(
        shard_key=shard_key,
        namespace=run_ns,
        fallback_namespaces=target_namespaces,
        registry_override=registry_override,
        k8s_list_fn=k8s_list_fn,
        k8s_get_fn=k8s_get_fn,
    )

    mgmt_api = os.getenv("GDC_MGMT_API_SERVER", "").strip()
    mgmt_token_path = Path(os.getenv("GDC_MGMT_TOKEN_FILE", "/etc/gdc-mgmt-auth/token"))
    mgmt_ca_path = os.getenv("GDC_CA_BUNDLE", "/etc/gdc-certs/ca.crt")
    mgmt_token = (
        mgmt_token_path.read_text(encoding="utf-8").strip()
        if (mgmt_api and mgmt_token_path.is_file())
        else ""
    )

    # Separate Global Org API (`GLOBAL_ORG_KUBECONFIG`) for `quotamanagement.global.gdc.goog/v1alpha1` QuotaValue
    global_api = os.getenv("GDC_GLOBAL_API_SERVER", "").strip()
    global_token_path = Path(os.getenv("GDC_GLOBAL_TOKEN_FILE", "/etc/gdc-global-auth/token"))
    global_token = (
        global_token_path.read_text(encoding="utf-8").strip()
        if (global_api and global_token_path.is_file())
        else (mgmt_token if not global_api else "")
    )
    eff_global_api = global_api or mgmt_api

    plane2_fixture = (
        plane2_fixture_override
        if plane2_fixture_override is not None
        else (None if (mgmt_api or global_api) else load_plane2_stepping_stone_fixture(run_ns))
    )

    # Dynamic GDC-ag VirtualMachineType discovery (falls back cleanly to VM_MACHINE_TYPE_SPECS)
    vm_specs = (
        discover_vm_machine_types(mgmt_api, mgmt_token or "mock-token", str(mgmt_ca_path), list_fn=list_fn)
        if (mgmt_api and (k8s_list_fn is not None or mgmt_token))
        else dict(VM_MACHINE_TYPE_SPECS)
    )

    all_headroom: list[dict[str, Any]] = []
    all_findings: list[dict[str, Any]] = []
    all_mr_exports: list[dict[str, Any]] = []
    index_snapshots: list[dict[str, Any]] = []
    discovered_any_live = False

    # Surface isolated per-project schema errors without aborting the shard
    for serr in schema_errors:
        all_findings.append(
            {
                "project_id": str(serr.get("project_id") or "unknown"),
                "target_plane": "platform-registry",
                "target_kind": "ConfigMap",
                "target_namespace": run_ns,
                "target_name": str(serr.get("source") or "p15-quota-policy"),
                "target_resource_version": "0",
                "rule_id": "POL-QUOTA-SCHEMA-000",
                "severity": "high",
                "enforcement_tier": "platform",
                "breach_action": "alert-only",
                "reason": str(serr.get("error") or "Invalid project quota policy ConfigMap"),
                "planned_patch": {},
                "planned_patch_sha256": compute_patch_sha256({}, "0"),
                "remediation_channel": "alert-only",
            }
        )

    eligible_projects = [
        p
        for p in projects
        if not any(str(p["project_id"]).startswith(pref) for pref in EXCLUDED_NS_PREFIXES) and p.get("quotas")
    ]

    # Pre-fetch Plane 1 ResourceQuotas once per shared multi-namespace cluster (cluster-wide list optimisation)
    cluster_rq_cache: dict[tuple[str, str], dict[str, list[dict[str, Any]]]] = {}
    cluster_ns_counts: dict[tuple[str, str], int] = {}
    cluster_auth: dict[tuple[str, str], tuple[str, str]] = {}
    for proj in eligible_projects:
        pid = str(proj["project_id"])
        for cl in proj.get("plane1_clusters") or []:
            try:
                cl_api = _validate_cluster_api_server(str(cl.get("api_server") or ""))
                cl_ca_raw = str(cl.get("ca_file") or "/var/run/secrets/kubernetes.io/serviceaccount/ca.crt")
                cl_ca_path = _validate_cluster_secret_file(cl_ca_raw, "ca_file")
                cl_ca = str(cl_ca_path) if cl_ca_path is not None else ""
                cl_tok_raw = str(cl.get("token_file") or "")
                cl_tok_path = _validate_cluster_secret_file(cl_tok_raw, "token_file") if cl_tok_raw else None
            except ValueError:
                # Isolate invalid per-project cluster configs during prefetch; surfaced per project below.
                continue
            if not (cl_api and (k8s_list_fn is not None or (cl_tok_path is not None and cl_tok_path.is_file()))):
                continue
            key = (cl_api, cl_ca)
            cluster_ns_counts[key] = cluster_ns_counts.get(key, 0) + len(cl.get("namespaces") or [pid])
            if key not in cluster_auth:
                tok = (
                    cl_tok_path.read_text(encoding="utf-8").strip()
                    if (cl_tok_path is not None and cl_tok_path.is_file())
                    else "mock-token"
                )
                cluster_auth[key] = (tok, cl_ca)

    for (cl_api, cl_ca), ns_count in cluster_ns_counts.items():
        if ns_count > 1:
            tok, _ = cluster_auth[(cl_api, cl_ca)]
            all_rqs = list_fn(cl_api, "/api/v1/resourcequotas", tok, cl_ca)
            if all_rqs:
                by_ns: dict[str, list[dict[str, Any]]] = {}
                for rq in all_rqs:
                    rq_ns = str((rq.get("metadata") or {}).get("namespace") or "")
                    by_ns.setdefault(rq_ns, []).append(rq)
                cluster_rq_cache[(cl_api, cl_ca)] = by_ns
                discovered_any_live = True

    def _audit_single_project(
        proj: dict[str, Any],
    ) -> tuple[bool, list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
        project_id = str(proj["project_id"])
        proj_live = False

        plane1_rqs: list[tuple[str, str, dict[str, Any]]] = []
        config_findings: list[dict[str, Any]] = []
        for cl in proj.get("plane1_clusters") or []:
            cl_name = str(cl.get("name") or "local-cluster")
            try:
                cl_api = _validate_cluster_api_server(str(cl.get("api_server") or ""))
                cl_tok_raw = str(cl.get("token_file") or "")
                cl_tok_path = _validate_cluster_secret_file(cl_tok_raw, "token_file") if cl_tok_raw else None
                cl_ca_raw = str(cl.get("ca_file") or "/var/run/secrets/kubernetes.io/serviceaccount/ca.crt")
                cl_ca_path = _validate_cluster_secret_file(cl_ca_raw, "ca_file")
                cl_ca = str(cl_ca_path) if cl_ca_path is not None else ""
            except ValueError as exc:
                config_findings.append(_make_plane1_config_error_finding(project_id, cl_name, run_ns, str(exc)))
                continue
            if not (cl_api and (k8s_list_fn is not None or (cl_tok_path is not None and cl_tok_path.is_file()))):
                continue
            cached_by_ns = cluster_rq_cache.get((cl_api, cl_ca))
            if cached_by_ns is not None:
                for ns in cl.get("namespaces") or [project_id]:
                    for rq in cached_by_ns.get(ns, []):
                        proj_live = True
                        plane1_rqs.append((cl_name, ns, rq))
            else:
                cl_token = (
                    cl_tok_path.read_text(encoding="utf-8").strip()
                    if (cl_tok_path is not None and cl_tok_path.is_file())
                    else "mock-token"
                )
                for ns in cl.get("namespaces") or [project_id]:
                    for rq in list_fn(cl_api, f"/api/v1/namespaces/{ns}/resourcequotas", cl_token, cl_ca):
                        proj_live = True
                        plane1_rqs.append((cl_name, ns, rq))

        plane2_items: list[tuple[str, dict[str, Any]]] = []
        queried_global_live = False
        if mgmt_api and (k8s_list_fn is not None or mgmt_token):
            for kind, tpl in PLANE2_ZONAL_ENDPOINTS:
                for item in list_fn(mgmt_api, tpl.format(ns=project_id), mgmt_token or "mock-token", str(mgmt_ca_path)):
                    proj_live = True
                    plane2_items.append((kind, item))
        if eff_global_api and (k8s_list_fn is not None or global_token):
            queried_global_live = bool(global_api)
            for kind, tpl in PLANE2_GLOBAL_ENDPOINTS:
                for item in list_fn(
                    eff_global_api,
                    tpl.format(ns=project_id),
                    global_token or "mock-token",
                    str(mgmt_ca_path),
                ):
                    proj_live = True
                    plane2_items.append((kind, item))
        elif not mgmt_api and plane2_fixture and isinstance(plane2_fixture.get(project_id), list):
            for entry in plane2_fixture[project_id]:
                if isinstance(entry, dict) and entry.get("kind"):
                    plane2_items.append((str(entry["kind"]), entry))

        rows, fnds, mrs = evaluate_project_quotas(
            proj,
            plane1_rqs,
            plane2_items,
            machine_type_specs=vm_specs,
            check_missing_quotavalue=queried_global_live,
        )
        if config_findings:
            fnds = config_findings + fnds
        snap = _build_index_snapshot(proj, rows, fnds, mrs, run_id=run_id, now_iso=now_iso)
        return proj_live, rows, fnds, mrs, snap

    # Bounded parallel project auditing (cuts 100-project I/O latency 5-10x)
    max_workers = max(1, min(int(os.getenv("P15_QUOTA_CONCURRENCY", "8")), len(eligible_projects) or 1))
    if max_workers > 1 and len(eligible_projects) > 1:
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            results = list(pool.map(_audit_single_project, eligible_projects))
    else:
        results = [_audit_single_project(p) for p in eligible_projects]

    for proj_live, rows, fnds, mrs, snap in results:
        if proj_live:
            discovered_any_live = True
        all_headroom.extend(rows)
        all_findings.extend(fnds)
        all_mr_exports.extend(mrs)
        index_snapshots.append(snap)

    # Local offline smoke-test fixture (STRICTLY outside Kubernetes when fallback-env registry is active)
    if not discovered_any_live and not all_headroom and registry_source == "fallback-env" and not in_cluster_api_server():
        demo_proj = {
            "project_id": "proj-analytics",
            "shard": shard_key,
            "gitops_repo": "gitlab.gdc.local/platform/proj-analytics-iac",
            "quotas": {
                "warn_pct": 80,
                "critical_pct": 95,
                "enforcement_tier": "prod-mr-only",
                "plane1_k8s_resource_quota": {
                    "requests.cpu": "2",
                    "requests.memory": "2Gi",
                    "pods": "10",
                },
                "plane2_caps": {
                    "max_vm_vcpu": 8,
                    "max_vm_ram_gi": 32,
                    "max_db_clusters": 1,
                    "max_buckets": 2,
                },
                "gemini_rpm_cap": 120,
                "harbor_storage_gb": 50,
            },
        }
        demo_p1 = [
            (
                "local-cluster",
                "proj-analytics",
                {
                    "metadata": {"name": "proj-analytics-quota", "namespace": "proj-analytics", "resourceVersion": "11"},
                    "spec": {"hard": {"requests.cpu": "4", "requests.memory": "2Gi", "pods": "10"}},
                    "status": {"used": {"requests.cpu": "1.7", "requests.memory": "1Gi", "pods": "4"}},
                },
            )
        ]
        demo_p2 = [
            (
                "VirtualMachine",
                {
                    "kind": "VirtualMachine",
                    "metadata": {"name": "vm-analytics-01", "namespace": "proj-analytics", "resourceVersion": "21"},
                    "spec": {"compute": {"virtualMachineType": "n2-standard-16-gdc"}},
                },
            ),
            (
                "QuotaValue",
                {
                    "kind": "QuotaValue",
                    "metadata": {"name": "gemini-rpm-limit", "namespace": "proj-analytics", "resourceVersion": "22"},
                    "value": -1,
                },
            ),
        ]
        rows, fnds, mrs = evaluate_project_quotas(demo_proj, demo_p1, demo_p2, machine_type_specs=vm_specs)
        all_headroom.extend(rows)
        all_findings.extend(fnds)
        all_mr_exports.extend(mrs)
        index_snapshots.append(_build_index_snapshot(demo_proj, rows, fnds, mrs, run_id=run_id, now_iso=now_iso))

    # 1. Persist WAL-First Immutable Capacity Snapshot (single-pass redaction)
    slug = window_slug(window_start, window_end)
    wal_key = f"wal/project-quotas/{job_id}/{shard_key}/{slug}.json"
    wal_doc = redact_payload(
        {
            "idempotency_key": f"{job_id}:{shard_key}:{window_start}:{window_end}",
            "job_id": job_id,
            "run_id": run_id,
            "shard_key": shard_key,
            "registry_source": registry_source,
            "data_source": "kubernetes-api" if discovered_any_live else "local-fixture",
            "window_start": window_start,
            "window_end": window_end,
            "captured_at_utc": now_iso,
            "headroom": all_headroom,
            "finding_count": len(all_findings),
        }
    )
    wal_uri = storage.put_json(wal_key, wal_doc, redact=False)

    # 2. Export Capacity Headroom CSV
    csv_buf = io.StringIO()
    writer = csv.DictWriter(
        csv_buf,
        fieldnames=[
            "window_start",
            "window_end",
            "project_id",
            "plane",
            "scope",
            "metric",
            "used",
            "limit",
            "utilisation_pct",
            "status",
        ],
    )
    writer.writeheader()
    for row in all_headroom:
        writer.writerow({"window_start": window_start, "window_end": window_end, **row})
    csv_key = build_job_artifact_key(run_ns, job_id, run_id, "project-quota-headroom.csv", ts=now)
    csv_uri = storage.put_text(csv_key, csv_buf.getvalue(), content_type="text/csv", redact=True)

    result_key = build_job_artifact_key(run_ns, job_id, run_id, "result.json", ts=now)

    # 3. Deterministic Per-Shard `latest.json` Pointer (O(shards) Dashboard Read Path)
    # When invoked via `runner.py`, `write_latest_pointer=False` defers writing `latest.json`
    # until AFTER `result.json` is durably persisted to Object Storage (preventing 404 races).
    pointer_key = f"wal/project-quotas/{job_id}/{shard_key}/latest.json"
    pointer_doc = redact_payload(
        {
            "job_id": job_id,
            "shard_key": shard_key,
            "run_id": run_id,
            "namespace": run_ns,
            "captured_at_utc": now_iso,
            "window_start": window_start,
            "window_end": window_end,
            "data_source": "kubernetes-api" if discovered_any_live else "local-fixture",
            "registry_source": registry_source,
            "wal_key": wal_key,
            "wal_uri": wal_uri,
            "result_key": result_key,
            "csv_key": csv_key,
            "csv_report_uri": csv_uri,
            "projects_count": len({str(r.get("project_id") or "") for r in all_headroom if r.get("project_id")}),
            "finding_count": len(all_findings),
        }
    )
    if write_latest_pointer:
        write_latest_shard_pointer(storage, pointer_key, pointer_doc)

    # 4. Optional Post-WAL Upsert into PostgreSQL `platform_jobs.project_quota_index` (non-blocking)
    pg_idx = index_store or ProjectQuotaIndexStore()
    pg_upserted = pg_idx.upsert_project_snapshots(index_snapshots) if pg_idx.enabled else 0

    breach_count = sum(1 for f in all_findings if f["rule_id"] == "POL-QUOTA-BREACH-003")
    drift_count = sum(1 for f in all_findings if f["rule_id"] == "POL-QUOTA-DRIFT-001")
    unlimited_count = sum(1 for f in all_findings if f["rule_id"] == "POL-QUOTA-UNLIMITED-004")
    schema_error_count = sum(1 for f in all_findings if f["rule_id"] == "POL-QUOTA-SCHEMA-000")
    hitl_violations = [
        f for f in all_findings if f.get("remediation_channel") == "hitl-approval-queue"
    ]

    return {
        "job_id": job_id,
        "run_id": run_id,
        "mode": "enforce-project-quotas",
        "enforcement_mode": enforcement_mode,
        "status": "Succeeded",
        "data_source": "kubernetes-api" if discovered_any_live else "local-fixture",
        "registry_source": registry_source,
        "window_start": window_start,
        "window_end": window_end,
        "items_processed": len(all_headroom),
        # Prod quota findings export via GitOps MRs; non-prod `hitl-scale-down` findings route to Pattern 15's HITL queue
        "violations": hitl_violations,
        "all_findings": all_findings,
        "gitops_mr_exports": all_mr_exports,
        "headroom": all_headroom,
        "actions_taken": [],
        "watermark_end": window_end,
        "wal_uri": wal_uri,
        "csv_report_uri": csv_uri,
        "latest_pointer_key": pointer_key,
        "latest_pointer_doc": pointer_doc,
        "metrics": {
            "quota_checks_evaluated": len(all_headroom),
            "findings_detected": len(all_findings),
            "breaches_detected": breach_count,
            "resourcequota_drifts_detected": drift_count,
            "unlimited_defaults_detected": unlimited_count,
            "schema_errors_isolated": schema_error_count,
            "gitops_mr_exports_count": len(all_mr_exports),
            "pg_index_rows_upserted": pg_upserted,
        },
    }
