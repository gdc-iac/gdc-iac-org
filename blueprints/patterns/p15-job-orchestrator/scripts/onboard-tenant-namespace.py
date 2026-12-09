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
"""Deterministic Air-Gapped Tenant Namespace Onboarding Generator for Pattern 15.

Generates ready-to-commit Argo CD / Flux GitOps YAML manifests (Python stdlib only)
for onboarding a new GDC Air-Gapped project namespace onto Pattern 15:
  - `01-namespace.yaml`                    PSS Restricted + CEL governance labels
  - `02-rbac.yaml`                         Least-privilege `p15-ao-worker-sa` Role/RoleBinding
                                           + read-only quota reader binding for `p15-job-manager-sa`
  - `03-argo-webhook-secret-template.yaml` Placeholder Secret template (hydrate via Vault / ESO)
  - `04-network-policy.yaml`               Default-deny + least-privilege tenant worker egress
  - `05-quota-policy-configmap.yaml`       Option C per-project `ConfigMap/p15-quota-<project-id>`
                                           with deterministic CRC32 `shard-NN`
  - `06-resource-quota.yaml`               PA-locked Plane 1 `ResourceQuota` matching chosen tier
  - `kustomization.yaml`                   Declarative Kustomization listing generated manifests
"""

from __future__ import annotations

import argparse
import importlib.util
import json
from pathlib import Path
import re
import sys
from typing import Any

APACHE_HEADER = """# Copyright 2026 Google LLC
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
"""

_DNS1123_LABEL_RE = re.compile(r"^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$")
_GITOPS_REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{2,250}[A-Za-z0-9]$")

TIER_DEFAULTS: dict[str, dict[str, Any]] = {
    "tier-s": {
        "enforcement_tier": "nonprod-audit",
        "breach_action": "alert-only",
        "plane1_k8s_resource_quota": {
            "requests.cpu": "2",
            "requests.memory": "4Gi",
            "pods": "15",
        },
    },
    "tier-m": {
        "enforcement_tier": "prod-mr-only",
        "breach_action": "gitops-mr-export",
        "plane1_k8s_resource_quota": {
            "requests.cpu": "8",
            "requests.memory": "16Gi",
            "pods": "40",
        },
    },
    "tier-l": {
        "enforcement_tier": "prod-mr-only",
        "breach_action": "block-ci-and-mr",
        "plane1_k8s_resource_quota": {
            "requests.cpu": "16",
            "requests.memory": "64Gi",
            "pods": "80",
        },
    },
}

ALLOWED_ENFORCEMENT_TIERS: tuple[str, ...] = ("prod-mr-only", "nonprod-hitl", "nonprod-audit")


def _load_quota_common() -> Any:
    """Resolve `examples/per-project-resource-quotas/p15_jobs/quota_common.py` depth-safely."""
    mod_name = "_p15_quota_common_onboard"
    if mod_name in sys.modules:
        return sys.modules[mod_name]
    here = Path(__file__).resolve()
    for parent in here.parents:
        candidate = parent / "examples" / "per-project-resource-quotas" / "p15_jobs" / "quota_common.py"
        if candidate.is_file():
            spec = importlib.util.spec_from_file_location(mod_name, candidate)
            if spec and spec.loader:
                mod = importlib.util.module_from_spec(spec)
                sys.modules[mod_name] = mod
                spec.loader.exec_module(mod)
                return mod
    raise FileNotFoundError("Could not locate examples/per-project-resource-quotas/p15_jobs/quota_common.py")


def validate_dns1123_label(value: str, field_name: str, max_length: int = 63) -> str:
    """Validate that `value` is a strict RFC 1123 DNS label."""
    cleaned = str(value or "").strip()
    if not cleaned or len(cleaned) > max_length or not _DNS1123_LABEL_RE.match(cleaned):
        raise ValueError(
            f"Invalid {field_name} {value!r}: must be a lowercase RFC 1123 DNS label "
            f"(1-{max_length} chars, [a-z0-9-], starting and ending with alphanumeric)."
        )
    return cleaned


def validate_gitops_repo(value: str) -> str:
    """Validate an internal GitOps repository path without whitespace or injection characters."""
    cleaned = str(value or "").strip()
    if not cleaned or ".." in cleaned or not _GITOPS_REPO_RE.match(cleaned):
        raise ValueError(
            f"Invalid --gitops-repo {value!r}: expected an internal repository reference "
            "such as 'gitlab.gdc.local/team/project-iac'."
        )
    return cleaned


def render_tenant_manifests(
    *,
    project_id: str,
    namespace: str,
    control_namespace: str = "platform-jobs",
    tier: str = "tier-m",
    breach_action: str | None = None,
    enforcement_tier: str | None = None,
    gitops_repo: str = "",
    cluster_name: str = "local-cluster",
    shard_count: int = 10,
) -> tuple[str, dict[str, str]]:
    """Render deterministic tenant onboarding YAML files as `(shard_key, {filename: content})`."""
    qc = _load_quota_common()
    # Reserve 10 chars for the `p15-quota-` ConfigMap prefix within the 63-char limit.
    pid = validate_dns1123_label(project_id, "--project-id", max_length=53)
    ns = validate_dns1123_label(namespace, "--namespace", max_length=63)
    ctrl_ns = validate_dns1123_label(control_namespace, "--control-namespace", max_length=63)
    cluster = validate_dns1123_label(cluster_name, "--cluster-name", max_length=63)
    repo = validate_gitops_repo(gitops_repo)

    if tier not in TIER_DEFAULTS:
        raise ValueError(f"Unsupported --tier {tier!r}; expected one of {sorted(TIER_DEFAULTS)}")
    if not isinstance(shard_count, int) or isinstance(shard_count, bool) or not (1 <= shard_count <= 1000):
        raise ValueError(f"Invalid --shard-count {shard_count!r}; expected an integer between 1 and 1000.")

    tier_cfg = TIER_DEFAULTS[tier]
    eff_enf_tier = (enforcement_tier or tier_cfg["enforcement_tier"]).strip().lower()
    if eff_enf_tier not in ALLOWED_ENFORCEMENT_TIERS:
        raise ValueError(
            f"Unsupported --enforcement-tier {eff_enf_tier!r}; expected one of {list(ALLOWED_ENFORCEMENT_TIERS)}"
        )
    req_breach = (breach_action or tier_cfg["breach_action"]).strip().lower()
    if req_breach not in qc.ALLOWED_BREACH_ACTIONS:
        raise ValueError(
            f"Unsupported --breach-action {req_breach!r}; expected one of {list(qc.ALLOWED_BREACH_ACTIONS)}"
        )
    resolved_breach, downgraded = qc.resolve_breach_action(
        {"enforcement_tier": eff_enf_tier, "breach_action": req_breach}
    )
    if downgraded:
        raise ValueError(
            f"--breach-action 'hitl-scale-down' is prohibited for production enforcement tier "
            f"{eff_enf_tier!r}; choose 'gitops-mr-export', 'block-ci-and-mr', or 'alert-only' "
            "(or explicitly pass --enforcement-tier nonprod-hitl for non-production projects)."
        )

    shard_key = str(qc.compute_deterministic_shard(pid, shard_count=shard_count))
    p1_quota = tier_cfg["plane1_k8s_resource_quota"]

    policy_doc: dict[str, Any] = {
        "project_id": pid,
        "tier_ref": tier,
        "shard": shard_key,
        "gitops_repo": repo,
        "plane1_clusters": [
            {
                "name": cluster,
                "namespaces": [ns],
            }
        ],
        "overrides": {
            "enforcement_tier": eff_enf_tier,
            "breach_action": resolved_breach,
        },
    }
    policy_json_indented = "\n".join(
        f"    {line}" for line in json.dumps(policy_doc, indent=2).splitlines()
    )

    ns_yaml = f"""{APACHE_HEADER}
# Tenant Namespace with Pod Security Standards (Restricted) & Pattern 15 CEL labels
apiVersion: v1
kind: Namespace
metadata:
  name: {ns}
  labels:
    app.kubernetes.io/part-of: p15-job-orchestrator
    p15.gdc.goog/project: {pid}
    p15.gdc.goog/quota-enforced: "true"
    p15.gdc.goog/security-enforced: "true"
    pod-security.kubernetes.io/enforce: restricted
    pod-security.kubernetes.io/audit: restricted
    pod-security.kubernetes.io/warn: restricted
"""

    rbac_yaml = f"""{APACHE_HEADER}
# Least-Privilege Tenant Worker RBAC & Control-Plane Read-Only Quota Binding
apiVersion: v1
kind: ServiceAccount
metadata:
  name: p15-ao-worker-sa
  namespace: {ns}
  labels:
    app.kubernetes.io/part-of: p15-job-orchestrator
    p15.gdc.goog/project: {pid}
automountServiceAccountToken: true
---
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata:
  name: p15-ao-worker-role
  namespace: {ns}
  labels:
    app.kubernetes.io/part-of: p15-job-orchestrator
    p15.gdc.goog/project: {pid}
rules:
  - apiGroups: [""]
    resources: ["pods", "services", "events", "resourcequotas", "limitranges"]
    verbs: ["get", "list", "watch"]
  - apiGroups: ["apps"]
    resources: ["deployments", "statefulsets"]
    verbs: ["get", "list", "watch"]
  - apiGroups: ["batch"]
    resources: ["jobs", "cronjobs"]
    verbs: ["get", "list", "watch"]
  - apiGroups: ["argoproj.io"]
    resources: ["workflowtaskresults"]
    verbs: ["create", "patch"]
  - apiGroups: ["argoproj.io"]
    resources: ["workflowtasksets"]
    verbs: ["get", "list", "watch"]
  - apiGroups: ["argoproj.io"]
    resources: ["workflowtasksets/status"]
    verbs: ["patch"]
  - apiGroups: [""]
    resources: ["secrets"]
    resourceNames: ["p15-argo-webhook-secret"]
    verbs: ["get"]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata:
  name: p15-ao-worker-rolebinding
  namespace: {ns}
  labels:
    app.kubernetes.io/part-of: p15-job-orchestrator
    p15.gdc.goog/project: {pid}
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: Role
  name: p15-ao-worker-role
subjects:
  - kind: ServiceAccount
    name: p15-ao-worker-sa
    namespace: {ns}
---
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata:
  name: p15-control-plane-quota-reader
  namespace: {ns}
  labels:
    app.kubernetes.io/part-of: p15-job-orchestrator
    p15.gdc.goog/project: {pid}
rules:
  - apiGroups: [""]
    resources: ["resourcequotas", "limitranges"]
    verbs: ["get", "list", "watch"]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata:
  name: p15-control-plane-quota-reader-binding
  namespace: {ns}
  labels:
    app.kubernetes.io/part-of: p15-job-orchestrator
    p15.gdc.goog/project: {pid}
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: Role
  name: p15-control-plane-quota-reader
subjects:
  - kind: ServiceAccount
    name: p15-ao-worker-sa
    namespace: {ctrl_ns}
  - kind: ServiceAccount
    name: p15-job-manager-sa
    namespace: {ctrl_ns}
---
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata:
  name: p15-control-plane-job-dispatcher
  namespace: {ns}
  labels:
    app.kubernetes.io/part-of: p15-job-orchestrator
    p15.gdc.goog/project: {pid}
rules:
  - apiGroups: ["batch"]
    resources: ["jobs", "cronjobs"]
    verbs: ["get", "list", "watch", "create", "update", "patch", "delete"]
  - apiGroups: ["argoproj.io"]
    resources: ["workflows", "cronworkflows"]
    verbs: ["get", "list", "watch", "create", "update", "patch", "delete"]
  - apiGroups: [""]
    resources: ["pods", "pods/log", "events"]
    verbs: ["get", "list", "watch"]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata:
  name: p15-control-plane-job-dispatcher-binding
  namespace: {ns}
  labels:
    app.kubernetes.io/part-of: p15-job-orchestrator
    p15.gdc.goog/project: {pid}
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: Role
  name: p15-control-plane-job-dispatcher
subjects:
  - kind: ServiceAccount
    name: p15-job-manager-sa
    namespace: {ctrl_ns}
"""

    secret_yaml = f"""{APACHE_HEADER}
# Placeholder Argo onExit webhook HMAC secret template.
# Do NOT commit raw secret values to Git; hydrate via Vault / External Secrets Operator
# so the value matches `Secret/p15-argo-webhook-secret` in namespace `{ctrl_ns}`.
apiVersion: v1
kind: Secret
metadata:
  name: p15-argo-webhook-secret
  namespace: {ns}
  labels:
    app.kubernetes.io/part-of: p15-job-orchestrator
    p15.gdc.goog/project: {pid}
  annotations:
    p15.gdc.goog/secret-hydration: "external-secrets-or-vault-required"
type: Opaque
data: {{}}
"""

    netpol_yaml = f"""{APACHE_HEADER}
# Default-Deny & Least-Privilege Tenant Worker Egress Policy
# Scoped to Pattern 15 pods (`app.kubernetes.io/part-of: p15-job-orchestrator`) so onboarding
# does not sever pre-existing tenant workloads in shared namespaces; pair with namespace-wide
# default-deny when dedicating `{ns}` exclusively to Pattern 15 jobs.
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: p15-tenant-default-deny
  namespace: {ns}
  labels:
    app.kubernetes.io/part-of: p15-job-orchestrator
    p15.gdc.goog/project: {pid}
spec:
  podSelector:
    matchLabels:
      app.kubernetes.io/part-of: p15-job-orchestrator
  policyTypes:
    - Ingress
    - Egress
---
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: p15-tenant-worker-egress
  namespace: {ns}
  labels:
    app.kubernetes.io/part-of: p15-job-orchestrator
    p15.gdc.goog/project: {pid}
spec:
  podSelector:
    matchLabels:
      app.kubernetes.io/part-of: p15-job-orchestrator
  policyTypes:
    - Egress
  egress:
    # Cluster DNS resolution
    - to:
        - namespaceSelector:
            matchLabels:
              kubernetes.io/metadata.name: kube-system
      ports:
        - protocol: UDP
          port: 53
        - protocol: TCP
          port: 53
    # Pattern 15 control-plane callback (Argo onExit webhook)
    - to:
        - namespaceSelector:
            matchLabels:
              kubernetes.io/metadata.name: {ctrl_ns}
      ports:
        - protocol: TCP
          port: 8080
        - protocol: TCP
          port: 443
    # Kubernetes API & internal GDC Object Storage S3 endpoint
    - ports:
        - protocol: TCP
          port: 443
        - protocol: TCP
          port: 6443
"""

    quota_cm_yaml = f"""{APACHE_HEADER}
# PA-Governed Per-Project Quota Policy (protected by CEL `gdc-lock-quota-policy-configmaps`)
apiVersion: v1
kind: ConfigMap
metadata:
  name: p15-quota-{pid}
  namespace: {ctrl_ns}
  labels:
    app.kubernetes.io/part-of: p15-job-orchestrator
    p15.gdc.goog/quota-managed: "true"
    p15.gdc.goog/quota-policy: "true"
    p15.gdc.goog/project: "{pid}"
    p15.gdc.goog/tier: "{tier}"
    p15.gdc.goog/shard: "{shard_key}"
data:
  policy.json: |
{policy_json_indented}
"""

    rq_yaml = f"""{APACHE_HEADER}
# PA-Locked Plane 1 ResourceQuota (protected by CEL `gdc-lock-project-resource-quotas`)
apiVersion: v1
kind: ResourceQuota
metadata:
  name: p15-project-default-quota
  namespace: {ns}
  labels:
    app.kubernetes.io/part-of: p15-job-orchestrator
    p15.gdc.goog/project: "{pid}"
    p15.gdc.goog/tier: "{tier}"
spec:
  hard:
    pods: "{p1_quota['pods']}"
    requests.cpu: "{p1_quota['requests.cpu']}"
    requests.memory: "{p1_quota['requests.memory']}"
"""

    # Note: `03-argo-webhook-secret-template.yaml` is emitted as an out-of-band reference
    # template ONLY and intentionally excluded from `kustomization.yaml` `resources:` so
    # Argo CD / Flux syncs never wipe the Vault/ESO-hydrated `ARGO_WEBHOOK_SECRET`.
    ordered_files = [
        "01-namespace.yaml",
        "02-rbac.yaml",
        "04-network-policy.yaml",
        "05-quota-policy-configmap.yaml",
        "06-resource-quota.yaml",
    ]
    resources_block = "\n".join(f"  - {name}" for name in ordered_files)
    kustomization_yaml = f"""{APACHE_HEADER}
# Declarative Argo CD / Flux Kustomization for tenant project `{pid}`
# Hydrate `03-argo-webhook-secret-template.yaml` out of band via Vault / External Secrets Operator
# (intentionally omitted from `resources:` so GitOps never overwrites the live Secret with `data: {{}}`).
apiVersion: kustomize.config.k8s.io/v1beta1
kind: Kustomization
resources:
{resources_block}
"""

    return shard_key, {
        "01-namespace.yaml": ns_yaml,
        "02-rbac.yaml": rbac_yaml,
        "03-argo-webhook-secret-template.yaml": secret_yaml,
        "04-network-policy.yaml": netpol_yaml,
        "05-quota-policy-configmap.yaml": quota_cm_yaml,
        "06-resource-quota.yaml": rq_yaml,
        "kustomization.yaml": kustomization_yaml,
    }


def write_tenant_manifests(output_dir: Path, files: dict[str, str]) -> list[Path]:
    """Write rendered YAML files deterministically to `output_dir`."""
    output_dir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    for filename in sorted(files):
        dest = output_dir / filename
        dest.write_text(files[filename], encoding="utf-8")
        written.append(dest)
    return written


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Generate deterministic Argo CD / Flux onboarding YAML for a Pattern 15 tenant namespace."
    )
    parser.add_argument("--project-id", required=True, help="DNS-1123 GDC project identifier (<=53 chars).")
    parser.add_argument("--namespace", default="", help="Target workload namespace (defaults to --project-id).")
    parser.add_argument(
        "--control-namespace",
        default="platform-jobs",
        help="Pattern 15 control-plane namespace hosting per-project quota ConfigMaps (default: platform-jobs).",
    )
    parser.add_argument(
        "--tier",
        choices=sorted(TIER_DEFAULTS),
        default="tier-m",
        help="Shared T-shirt quota tier reference from ConfigMap/p15-quota-tiers (default: tier-m).",
    )
    parser.add_argument(
        "--breach-action",
        default=None,
        choices=["alert-only", "gitops-mr-export", "block-ci-and-mr", "hitl-scale-down"],
        help="Optional breach_action override (defaults to tier policy).",
    )
    parser.add_argument(
        "--enforcement-tier",
        default=None,
        choices=list(ALLOWED_ENFORCEMENT_TIERS),
        help="Optional enforcement_tier override (defaults to tier policy).",
    )
    parser.add_argument(
        "--gitops-repo",
        required=True,
        help="Internal GitOps repository path (e.g. gitlab.gdc.local/team/proj-payments-iac).",
    )
    parser.add_argument(
        "--cluster-name",
        default="local-cluster",
        help="Plane 1 User Cluster identifier (default: local-cluster).",
    )
    parser.add_argument(
        "--shard-count",
        type=int,
        default=10,
        help="Total CRC32 quota shards (1-1000, default: 10).",
    )
    parser.add_argument("--output-dir", required=True, help="Directory to write rendered GitOps YAML files.")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    namespace = args.namespace or args.project_id
    try:
        shard_key, files = render_tenant_manifests(
            project_id=args.project_id,
            namespace=namespace,
            control_namespace=args.control_namespace,
            tier=args.tier,
            breach_action=args.breach_action,
            enforcement_tier=args.enforcement_tier,
            gitops_repo=args.gitops_repo,
            cluster_name=args.cluster_name,
            shard_count=args.shard_count,
        )
    except ValueError as exc:
        sys.stderr.write(f"ERROR: {exc}\n")
        return 2

    out_dir = Path(args.output_dir)
    written = write_tenant_manifests(out_dir, files)
    print(
        json.dumps(
            {
                "status": "ok",
                "project_id": args.project_id,
                "namespace": namespace,
                "control_namespace": args.control_namespace,
                "tier": args.tier,
                "shard": shard_key,
                "output_dir": str(out_dir),
                "files": [p.name for p in written],
            },
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
