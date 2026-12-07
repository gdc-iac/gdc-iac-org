# Pattern 15 Example: Per-Project Resource Quota Enforcement (`p15-project-quota-job`)

**tl;dr:** A standalone, single-purpose Pattern 15 (`p15-job-orchestrator`) Platform Administrator (`PA`) job and OIDC-protected dashboard (`:8088`) implementing org-wide **Per-Project Resource Quota Enforcement** on Google Distributed Cloud Air-Gapped (`GDC-ag`) across **Plane 1** (Kubernetes Standard Cluster `ResourceQuota` and `LimitRange` objects) and **Plane 2** (Zonal Management API `Cluster`, `VirtualMachine`, `VirtualMachineDisk`, PostgreSQL/AlloyDB Omni/Oracle `DBCluster`, `Bucket`, `HarborProject`, plus Global Org API `QuotaValue`). Policies scale past `1,000+` projects via **one small GitOps file per project** (`manifests/quotas-gitops/projects/<id>.yaml` inheriting defaults from `tiers-configmap.yaml`, reconciled into per-project labelled `ConfigMap`s with an optional PostgreSQL read index and per-shard `latest.json` Object Storage pointers).

---

## End-to-End Architecture & Four-Layer Defence

```text
 [PA Platform GitOps Repo]          [Shift-Left CI Gate]           [K8s 1.30+ Native CEL Admission]
  tiers-configmap.yaml        --->   validate_project_quota.py  --> gdc-lock-project-resource-quotas
  projects/<id>.yaml (1/proj)        (blocks MR on cap/-1 breach)   gdc-lock-quota-policy-configmaps
            |                                                                    ^
            v  (Argo CD / Flux reconciles <2 KiB labelled ConfigMaps)            | (Fail-Closed Lock)
 [Per-Project Labelled ConfigMaps]  +  [Plane 1 ResourceQuotas & Plane 2 Zonal/Global GDC APIs]
            |                                                                    |
            +--------------------------> [Pattern 15 Sharded Worker] <-----------+
                                          p15-project-quota-job (shard-00..N)
                                           |                         |
                         (WAL-First 400d)  v                         v (Optional Fast Index)
                               [GDC Object Storage]       [PostgreSQL project_quota_index]
                               wal/.../latest.json        (Sub-50ms Search / Sort / Trends)
                               headroom.csv + MRs                    |
                                           |                         |
                                           +------> [Quotas Dashboard (:8088, 2x HA)] <---- [Keycloak OIDC]
                                                    PA (* + GitOps Planner) | AO (IAM Project Scope)
```

Native GDC-ag controls enforce org-level capacity caps (`Organization.spec.resourceCapacities`), per-project Gemini API rate limits (`quotamanagement.global.gdc.goog/v1alpha1` `QuotaValue` on the **Global Org API**, defaulting to `-1` unlimited), immutable Harbor storage caps (`artifact.private.gdc.goog/v1alpha1` `HarborProject.spec.harborProjectConfig.storageQuotaGB`, also defaulting to `-1`), and Kubernetes namespace `ResourceQuota` objects—leaving a gap for **aggregate per-project IaaS/PaaS budgets** (VM vCPU/RAM, persistent disks, PostgreSQL/AlloyDB Omni/Oracle `DBCluster` counts & vCPUs, Standard Cluster `nodePools[].nodeCount`, and object buckets) plus drift detection on `ResourceQuota` manifests.

This example closes that gap using four non-overlapping layers with **zero modifications** to Pattern 15's control plane (`p15-job-manager`) and **zero external admission webhook pods**:

| Layer | Enforcement Point | What It Does | Failure / Remediation Posture |
| :--- | :--- | :--- | :--- |
| **Layer 1 — Shift-Left CI** | [`scripts/validate_project_quota.py`](./scripts/validate_project_quota.py) | Sums VM/Disk/DB/Cluster (`nodeCount`)/Bucket/Harbor/Gemini requests across a project's GitOps repo before Argo CD or Flux reconciles. | Fails MR (`exit 1`) if any Plane 2 cap is exceeded, any `-1` unlimited default remains, or a `ResourceQuota` exceeds PA bounds. |
| **Layer 2 — Real-Time Native CEL Admission** | [`manifests/cel-vap-lock-resource-quotas.yaml`](./manifests/cel-vap-lock-resource-quotas.yaml) | Native Kubernetes `1.30+` CEL `ValidatingAdmissionPolicy` locking both `ResourceQuota`/`LimitRange` (`gdc-lock-project-resource-quotas`) AND per-project policy `ConfigMap`s (`gdc-lock-quota-policy-configmaps`). | Fail-closed (`failurePolicy: Fail`, `parameterNotFoundAction: Deny`) — only allowlisted PA / Argo CD / Flux controller identities can mutate quotas or policy ConfigMaps. |
| **Layer 3 — Scheduled Pattern 15 Audit** | [`p15_jobs/quota_enforcer.py`](./p15_jobs/quota_enforcer.py) (`--mode enforce-project-quotas`) | Polls Plane 1 `ResourceQuota`s (cluster-wide single list) and Plane 2 Zonal + Global GDC KRM APIs in bounded parallel workers with dynamic `VirtualMachineType` discovery. | Writes WAL-first immutable JSON, per-shard `latest.json` pointer, `project-quota-headroom.csv`, optional PostgreSQL index upsert, and deterministic GitOps MRs (`POL-QUOTA-SCHEMA-000`, `POL-QUOTA-DRIFT-001`, `POL-QUOTA-WARN-002`, `POL-QUOTA-BREACH-003`, `POL-QUOTA-UNLIMITED-004`). Never auto-deletes production workloads. |
| **Layer 4 — Observability** | [`manifests/gdc-monitoring-rules.yaml`](./manifests/gdc-monitoring-rules.yaml) | GDC `MonitoringRule` dead-man's switch (`>45m` without success), circuit-breaker alarm, and critical breach alerts. | Alerts PA operations immediately if scheduled quota governance stalls or a project breaches 100%. |

---

## Repository Layout

```text
examples/per-project-resource-quotas/
├── README.md                                  # This GDC-ag architecture, IAM auth & Day-2 operator guide
├── Dockerfile                                 # Hardened multi-stage PSS-Restricted image (USER 65532:65532)
├── requirements.txt                           # Pinned dependencies (boto3/cryptography/urllib3)
├── p15_jobs/
│   ├── __init__.py
│   ├── quota_common.py                        # Shared parsers, tier inheritance, CRC32 sharding & GDC KRM extractors
│   ├── k8s_registry.py                        # Pooled/paginated K8s API, per-project CM loader & VMType discovery
│   ├── pg_index.py                            # Optional fail-open PostgreSQL `platform_jobs.project_quota_index` adapter
│   ├── quota_enforcer.py                      # Plane 1 + Plane 2 (Zonal + Global) evaluator, WAL, latest.json & CSV
│   ├── runner.py                              # gdc-standard-job-runner-v1 CLI (--mode enforce-project-quotas)
│   ├── auth_oidc.py                           # Thread-safe Keycloak RS256 JWKS, PKCE S256 & GDC project IAM scoping
│   ├── aggregator.py                          # O(shards) latest.json + 20s TTL cache + PG index + AO-scoped overview
│   ├── ui_assets.py                           # 100% offline CDN-free, XSS-safe Portfolio Table & GitOps Planner HTML
│   └── dashboard.py                           # Hardened HA HTTP server (:8088) with graceful SIGTERM shutdown
├── scripts/
│   ├── _krm_loader.py                         # Zero-dependency JSON + multi-doc YAML KRM parser
│   ├── validate_project_quota.py              # Shift-left CI quota budget validator (dir or legacy JSON)
│   └── review_project_quotas.py               # Multi-shard operator CLI to review policy vs. headroom & findings
└── manifests/
    ├── quotas-gitops/                         # Scalable Option C per-project GitOps registry (recommended for >10 projects)
    │   ├── tiers-configmap.yaml               # Reusable Tier S / M / L defaults (`ConfigMap/p15-quota-tiers`)
    │   ├── rbac.yaml                          # Strictly read-only ConfigMap get/list + metadata-watcher binding
    │   └── projects/
    │       ├── proj-finance.yaml              # Standalone <2 KiB per-project ConfigMap (inherits tier-m)
    │       └── proj-analytics.yaml            # Standalone <2 KiB per-project ConfigMap (overrides breach_action)
    ├── project-quota-registry-configmap.yaml  # Legacy single-ConfigMap registry (small pilot compatibility)
    ├── cel-vap-lock-resource-quotas.yaml      # Native K8s CEL locks on ResourceQuota, LimitRange & quota policy CMs
    ├── quota-dashboard.yaml                   # HA (2x + PDB) OIDC-protected Quotas Dashboard (:8088) + NetworkPolicy
    └── gdc-monitoring-rules.yaml              # GDC MonitoringRule dead-man's switch & breach alerts
```

---

## Authentication, GDC Project IAM Mapping & AO Scoping

A common question when exposing the Per-Project Quotas Dashboard (`:8088`) alongside Pattern 15 Portal (`:8080`) is: **how does an Application Operator's authentication scope tie back to the permissions already granted to them on GDC projects?**

### 1. Mapping GDC Project IAM (`ProjectRoleBinding`) to OIDC Claims

On GDC Air-Gapped, Application Operators do **not** receive ad-hoc dashboard credentials. Project scoping in Pattern 15 (`:8080` Portal and `:8088` Quotas Dashboard) **maps directly back to the GDC IAM permissions granted to each AO on their projects** via the shared enterprise Identity Provider (`p12-keycloak` / federated AD or LDAP):

```text
 [GDC Project Onboarding (IAM Admin / Platform GitOps)]
   1. Creates IdP group/role for project `<project_id>` (e.g., `ao-job-operator-proj-finance`)
   2. Binds that group in GDC IAM (`ProjectRoleBinding` in `proj-finance`) -> grants AO cluster/project IAM
   3. Keycloak protocol mapper emits `roles` / `realm_access.roles` / `groups` inside RS256 JWT
            |
            +--> [Pattern 15 Portal (:8080)]       : SQL `WHERE namespace IN (allowed_projects)`
            +--> [PA Admin Console (:8081)]        : `403 Forbidden` (requires `pa-job-admin`)
            +--> [Quotas Dashboard (:8088)]        : Server-side filter on projects[], CSV, KPIs & shard metadata
```

Because **both** GDC Project IAM (`ProjectRoleBinding`) and Pattern 15 consume the **same IdP group/role membership**, revoking an operator's access to `proj-finance` in your IdP immediately revokes their GDC project IAM permissions, their `:8080` schedule access, and their `:8088` quota visibility on next token/session refresh.

### 2. Supported OIDC Flows & Claim Controls (`p15_jobs/auth_oidc.py`)

| Control | Behaviour in Production (`REQUIRE_OIDC_AUTH="true"`) |
| :--- | :--- |
| **Browser SSO (`OIDC_PUBLIC_AUTHORIZE_URL`)** | Supports full **OIDC Authorization Code + PKCE (`S256`)** redirect (`/auth/login` → Keycloak → `/auth/callback`), minting a surface-isolated HMAC-SHA256 `HttpOnly; Secure; SameSite=Lax` cookie (`p15_quota_dash_session`, claiming `"surface": "quota-dashboard"`). |
| **CLI / Reverse-Proxy JWT Exchange** | Supports `Authorization: Bearer <RS256_JWT>` on every API route and `POST /auth/oidc/session` (`{"token": "..."}`), verifying `RS256` against thread-safe cached Keycloak JWKS (`kid` rotation retry), `iss`, `exp`/`nbf`, `aud`, and `azp`. |
| **Roles & Corporate AD/LDAP `groups`** | Parses `roles`, `realm_access.roles`, **and** `groups` (stripping leading `/`, e.g. `/ao-job-operator-proj-finance`). Prefixes are customisable via `OIDC_AO_ROLE_PREFIX` (default `ao-job-operator-`) and `OIDC_VIEWER_ROLE_PREFIX` (default `job-viewer-`). |
| **Fail-Closed Unscoped Role Guard** | `ALLOW_UNSCOPED_DEFAULT_NS_ROLES="false"` by default in `quota-dashboard.yaml`, rejecting bare `ao-job-operator` / `job-viewer` roles without an explicit `-<project_id>` suffix so an IdP misconfiguration can never expose `platform-jobs`. |
| **Zero Cross-Tenant Metadata Leakage** | For non-PA principals (`not principal.is_pa_admin`), `/api/v1/quotas/overview` and `/api/v1/quotas/headroom.csv` filter `projects[]`, findings, MRs, KPIs, **and** `shard_status[]` / `run_history[]` strictly to the AO's authorised projects—never exposing org-wide project or finding counts from other tenants sharing the same shard. |

---

## Scalable Per-Project Quota Registry (`manifests/quotas-gitops/`)

Putting 100–2,000 projects inside one monolithic `ConfigMap` hits Kubernetes' **1 MiB `etcd` limit**, triggers constant Git merge conflicts, and creates an all-or-nothing parsing blast radius. For production enclaves, Pattern 15 uses the **Hybrid Per-Project Architecture**:

1. **GitOps Authoring (1 Tiny File per Project + T-Shirt Inheritance):**
   - PA defines baseline T-shirt defaults (`tier-s`, `tier-m`, `tier-l`) once in [`manifests/quotas-gitops/tiers-configmap.yaml`](./manifests/quotas-gitops/tiers-configmap.yaml) (`ConfigMap/p15-quota-tiers`).
   - Each onboarded project lives in its own ~15-line file under `manifests/quotas-gitops/projects/<project_id>.yaml` (supports per-team GitLab `CODEOWNERS`, zero merge conflicts), declaring `tier_ref` and only project-specific `overrides`.
2. **Runtime Storage & Per-Project Fault Isolation (Zero CRDs, Zero DB Dependency):**
   - Argo CD / Flux reconciles each project file into its own `<2 KiB` labelled `ConfigMap` (`p15-quota-<project_id>`) in `platform-jobs` carrying `p15.gdc.goog/quota-policy: "true"` and `p15.gdc.goog/shard: "shard-XX"` (auto-assigned via deterministic CRC32 hashing if omitted), protected against edits by `ValidatingAdmissionPolicy/gdc-lock-quota-policy-configmaps`.
   - Worker shards query **only their shard's label selector** (`p15.gdc.goog/quota-policy=true,p15.gdc.goog/shard=shard-04`). If one project ConfigMap is malformed, the worker isolates it as `POL-QUOTA-SCHEMA-000` while continuing to audit all remaining projects cleanly.
3. **Fast Read Plane (`latest.json` Pointers + Optional PostgreSQL Index):**
   - Every shard writes a deterministic `wal/project-quotas/{job_id}/{shard}/latest.json` pointer so the `:8088` Dashboard loads 10 shards in parallel (`O(shards)` with a 20s TTL cache) instead of listing tens of thousands of historical WAL keys.
   - When `DATABASE_URL` is configured, workers also perform a non-blocking post-WAL upsert into `platform_jobs.project_quota_index` (defined in `example-app/job-manager/sql/001_init_schemas.sql`) for sub-50ms Dashboard queries—degrading transparently to `latest.json` Object Storage pointers during PostgreSQL HA failovers.

*(Legacy single-file `ConfigMap/p15-project-quota-registry` remains automatically supported as a fallback for small 2-project pilots.)*

### 1. Per-Project Quota Policy Schema

| Field | Scope | Purpose |
| :--- | :--- | :--- |
| `project_id` | Project | GDC Project ID (Plane 2 namespace on Zonal & Global APIs). |
| `tier_ref` | Inheritance | Optional reusable preset key (`tier-s`, `tier-m`, `tier-l`) resolved from `ConfigMap/p15-quota-tiers`. |
| `shard` | Scaling | Partition key (`shard-00`..`shard-09`, auto-hashed via CRC32 if omitted); `--shard-key all` scans every shard. |
| `gitops_repo` | Remediation | Target GitLab repository addressed in exported deterministic MR payloads. |
| `plane1_clusters[]` | Plane 1 | Attached Kubernetes Standard Clusters (`name`, `api_server`, `token_file`, `ca_file`, `namespaces[]`). |
| `overrides` / `quotas` | Policy | Per-project overrides (`enforcement_tier`, `breach_action`, `warn_pct`, `critical_pct`, `plane1_k8s_resource_quota`, `plane2_caps`, `gemini_rpm_cap`, `harbor_storage_gb`). |

### 2. Configuring Breach Behaviour (`breach_action`) per Project

| `breach_action` | Recommended Tier | Runtime Behaviour on 100%+ Breach |
| :--- | :--- | :--- |
| **`alert-only`** | `nonprod-audit` / discovery | Writes WAL + `project-quota-headroom.csv` + fires `MonitoringRule` alert; exports no MR. |
| **`gitops-mr-export`** *(default)* | `prod-mr-only` | Exports a deterministic remediation MR payload (branch, file path, patch JSON, TOCTOU SHA-256) to Object Storage + alerts PA/AO. Never deletes running workloads. |
| **`block-ci-and-mr`** | `prod-mr-only` (strict FinOps) | Same as `gitops-mr-export`, plus sets `ci_freeze_recommended: true` (`CI FREEZE` badge in `:8088`) so shift-left CI blocks further capacity increases until resolved. |
| **`hitl-scale-down`** *(non-prod only)* | `nonprod-hitl` | Routes a Four-Eyes HITL approval proposal (`remediation_channel: hitl-approval-queue`). **Production Safety Guard:** automatically downgraded to `gitops-mr-export` on any `prod*` tier. |

### 3. Onboarding a New Project (`manifests/quotas-gitops/projects/proj-payments.yaml`)

1. **Create one small standalone file in PA Platform GitOps** (inherits `tier-m`, overriding only exceptions):
   ```yaml
   apiVersion: v1
   kind: ConfigMap
   metadata:
     name: p15-quota-proj-payments
     namespace: platform-jobs
     labels:
       app.kubernetes.io/part-of: p15-job-orchestrator
       p15.gdc.goog/quota-policy: "true"
       p15.gdc.goog/project: "proj-payments"
       p15.gdc.goog/tier: "tier-m"
       p15.gdc.goog/shard: "shard-04"
   data:
     policy.json: |
       {
         "project_id": "proj-payments",
         "tier_ref": "tier-m",
         "gitops_repo": "gitlab.gdc.local/payments/proj-payments-iac",
         "plane1_clusters": [{"name": "user-cluster-prod-a", "namespaces": ["proj-payments"]}],
         "overrides": {
           "breach_action": "block-ci-and-mr",
           "plane2_caps": {"max_vm_vcpu": 24, "max_vm_ram_gi": 96}
         }
       }
   ```
2. **Label the project's Plane 1 namespace (`p15.gdc.goog/quota-enforced: "true"`)** and apply the matching `ResourceQuota` + `LimitRange` via Argo CD / Flux.
3. **Wire the project's GitLab CI pipeline** against the scalable directory:
   ```bash
   python3 examples/per-project-resource-quotas/scripts/validate_project_quota.py \
     --project-id proj-payments \
     --quota-registry-dir examples/per-project-resource-quotas/manifests/quotas-gitops \
     projects/proj-payments/
   ```

---

## Reviewing Applied Quotas & Adjusting Caps Safely (Day-2 Workflow)

### 1. Live HA OIDC Quotas Dashboard (`:8088`)

```bash
kubectl apply -f examples/per-project-resource-quotas/manifests/quota-dashboard.yaml
kubectl rollout status deployment/p15-project-quota-dashboard -n platform-jobs --timeout=120s
```

* **Platform Administrators (`pa-job-admin`):** View all projects merged across shards (`Portfolio Table` sorted `BREACH` → `ATTENTION` → `HEALTHY`), inspect Plane 1/2 utilisation bars and deterministic MR patches, and use the **Read-Only GitOps Planner** to preview recalculated `UTIL%` and generate standalone per-project `ConfigMap/p15-quota-<id>` + `ResourceQuota` YAML.
* **Application Operators (`ao-job-operator-<project_id>` / `job-viewer-<project_id>`):** View and download CSV strictly for projects granted via their GDC Project IAM IdP group.

### 2. Multi-Shard Operator Review CLI (`scripts/review_project_quotas.py`)

Review configured caps from the scalable GitOps directory and merge headroom CSVs / `result.json` files across **multiple shards** in a single command (zero pip dependencies):

```bash
# Review all projects from the scalable per-project directory
python3 examples/per-project-resource-quotas/scripts/review_project_quotas.py \
  --registry-dir examples/per-project-resource-quotas/manifests/quotas-gitops

# Overlay multi-shard headroom CSVs & result JSONs (triage attention/breach only)
python3 examples/per-project-resource-quotas/scripts/review_project_quotas.py \
  --registry-dir examples/per-project-resource-quotas/manifests/quotas-gitops \
  --headroom-csv /tmp/shard-00-headroom.csv /tmp/shard-01-headroom.csv \
  --result-json /tmp/shard-00-result.json /tmp/shard-01-result.json \
  --only-attention
```

### 3. Safe Day-2 Quota Adjustment Procedure

1. Edit **only** `manifests/quotas-gitops/projects/<project_id>.yaml` (or `tiers-configmap.yaml` for a tier-wide change) and the matching Plane 1 `ResourceQuota` / Plane 2 `QuotaValue` in a single PA Platform GitOps MR.
   - Note: `HarborProject.spec.harborProjectConfig.storageQuotaGB` is **immutable after creation** in GDC-ag — adjust via a new capped `HarborProject` migration rather than an in-place patch.
   - Note: Tightening a quota below live usage **never evicts running Pods or deletes running VMs/DBs**; Kubernetes blocks new Pod creation on Plane 1 while Pattern 15 emits `POL-QUOTA-BREACH-003` + alert + GitOps MR on Plane 2.
2. Merge via Argo CD / Flux (allowlisted in `ConfigMap/p15-quota-policy-params`).
3. Trigger an immediate verification run (`POST /api/v1/schedules/pa-project-quota-audit-15m/trigger`) and confirm `POL-QUOTA-DRIFT-001` / `POL-QUOTA-BREACH-003` clears on `:8088` or via `review_project_quotas.py`.

---

## Customer Production Customisation Checklist (Before Go-Live)

Review and adapt these **10 environment-specific settings** before deploying into a live GDC-ag enclave:

1. **Keycloak OIDC & Shared HA Cookie Secret:** Set `OIDC_ISSUER`, `OIDC_JWKS_URL`, `OIDC_PUBLIC_AUTHORIZE_URL` (for 1-click PKCE SSO), `OIDC_CLIENT_ID`, `COOKIE_SECURE="true"`, `ALLOW_UNSCOPED_DEFAULT_NS_ROLES="false"`, and mount a 256-bit `DASHBOARD_COOKIE_SECRET` from Vault/KMS (`Secret/p15-dashboard-cookie-secret`) across `replicas: 2`.
2. **IdP Group Prefix Alignment:** Confirm whether your GDC Project IAM groups match `ao-job-operator-<project_id>` / `job-viewer-<project_id>`, or set `OIDC_AO_ROLE_PREFIX` / `OIDC_VIEWER_ROLE_PREFIX` to match your corporate AD/LDAP naming convention.
3. **Dual GDC API Endpoints (Zonal + Global):** Configure **both** `GDC_MGMT_API_SERVER` (`MANAGEMENT_KUBECONFIG`, for `Cluster`, `VirtualMachine`, `VirtualMachineDisk`, PostgreSQL/AlloyDB Omni/Oracle `DBCluster`, `Bucket`, `HarborProject`) **and** `GDC_GLOBAL_API_SERVER` (`GLOBAL_ORG_KUBECONFIG`, for `quotamanagement.global.gdc.goog/v1alpha1` `QuotaValue` + absent-override `-1` detection) with read-only PA tokens and `GDC_CA_BUNDLE=/etc/gdc-certs/ca.crt`.
4. **Multi-Cluster Plane 1 Credentials:** Populate `plane1_clusters[]` (`api_server`, `token_file`, `ca_file`) with read-only `ResourceQuota` viewer tokens mounted via Vault Agent / CSI for each attached Standard Cluster.
5. **CEL Admission Allowlist (`ConfigMap/p15-quota-policy-params`):** Replace example `privilegedUsers` and `privilegedGroups` with your exact Argo CD / Flux controller ServiceAccounts and PA OIDC admin group.
6. **Namespace, Gateway API & `ProjectNetworkPolicy`:** Run `./configure-blueprints.sh` to target your PA namespace (`platform-jobs`), bind `:8088` behind an internal TLS `HTTPRoute` (e.g. `quotas.jobs.gdc.local`), and verify `ProjectNetworkPolicy` allows egress to Keycloak, Object Storage, and Zonal/Global APIs.
7. **T-Shirt Tiers & Machine-Type / GPU Coverage:** Tailor `tiers-configmap.yaml`, `warn_pct`/`critical_pct`, `breach_action` defaults, and Plane 1 GPU keys (`requests.nvidia.com/gpu`) to rack capacity. Live GDC-ag `VirtualMachineType` CRDs are discovered dynamically at runtime (`discover_vm_machine_types()`).
8. **GitLab Live MR Automation Bridge:** Workers remain strictly read-only (`0` Git write tokens). Connect Pattern 15's signed webhook outbox to an isolated GitLab bot if you want exported `gitops_mr_exports[]` payloads opened automatically as Merge Requests.
9. **CI Freeze Hook (`block-ci-and-mr`):** Wire your GitLab CI pipeline to inspect `ci_freeze_recommended` alongside `validate_project_quota.py` (with an audited PA break-glass variable for P1 incidents).
10. **Object Storage Retention & Monitoring Rules:** Align `gdc-monitoring-rules.yaml` alert thresholds (`>45m` dead-man's switch) to your schedule cadence, and consider lifecycle policies on high-frequency `wal/project-quotas/` snapshots vs. 400-day compliance retention on `jobs/.../result.json` + `project-quota-headroom.csv`.

---

## Local Offline Smoke Test (No Cluster Required)

```bash
TMP_STORE=$(mktemp -d)
P15_LOCAL_OBJECT_STORE="${TMP_STORE}" \
PYTHONPATH="examples/per-project-resource-quotas:example-app" \
  python3 -m p15_jobs.runner \
    --mode enforce-project-quotas \
    --job-id pa-project-quota-audit-15m \
    --run-id run-smoke-01 \
    --shard-key all \
    --output-file "${TMP_STORE}/quota-result.json"

# Confirm non-retryable exit code 2 on invalid mode
PYTHONPATH="examples/per-project-resource-quotas:example-app" \
  python3 -m p15_jobs.runner \
    --mode invalid-mode \
    --job-id pa-project-quota-audit-15m \
    --run-id run-smoke-02 ; echo "exit=$?"
```

---

## Air-Gapped GDC-ag Build, Scan & Deployment

1. **Stage `common/` (if building from dev repo) and Build + Trivy Scan for Harbor** *(or run `p15-job-orchestrator/scripts/package-for-gdc.sh`, which syncs `common/` and packages `p15-project-quota-job` automatically)*:
   ```bash
   [[ -d examples/per-project-resource-quotas/common ]] || cp -r example-app/common examples/per-project-resource-quotas/common
   docker build -t harbor.gdc.local/blueprint-images/p15-project-quota-job:v1.0.0 \
     examples/per-project-resource-quotas
   trivy image --severity HIGH,CRITICAL --ignore-unfixed \
     harbor.gdc.local/blueprint-images/p15-project-quota-job:v1.0.0
   docker push harbor.gdc.local/blueprint-images/p15-project-quota-job:v1.0.0
   ```
2. **Apply Scalable Per-Project Policy ConfigMaps, Read-Only RBAC, HA Dashboard, Native CEL Locks & Alerts (Platform GitOps / Argo CD / Flux):**
   ```bash
   kubectl apply -f examples/per-project-resource-quotas/manifests/quotas-gitops/tiers-configmap.yaml
   kubectl apply -f examples/per-project-resource-quotas/manifests/quotas-gitops/projects/
   kubectl apply -f examples/per-project-resource-quotas/manifests/quotas-gitops/rbac.yaml
   kubectl apply -f examples/per-project-resource-quotas/manifests/quota-dashboard.yaml
   kubectl apply -f examples/per-project-resource-quotas/manifests/cel-vap-lock-resource-quotas.yaml
   kubectl apply -f examples/per-project-resource-quotas/manifests/gdc-monitoring-rules.yaml
   ```
3. **Register `pa-project-quota-audit-15m` in Pattern 15 (`POST /api/v1/schedules` on `:8080`):**
   - `worker_image`: `harbor.gdc.local/blueprint-images/p15-project-quota-job:v1.0.0`
   - `worker_mode`: `enforce-project-quotas`
   - `schedule_cron`: `*/15 * * * *`
   - `enforcement_mode`: `audit` (all quota drift/breach/unlimited remediations are exported as deterministic GitOps MR payloads to Object Storage; production workloads are never auto-deleted)
   - Mount `GDC_MGMT_API_SERVER` + `/etc/gdc-mgmt-auth/token` (Zonal Management API), `GDC_GLOBAL_API_SERVER` + `/etc/gdc-global-auth/token` (Global Org API for `QuotaValue`), `GDC_CA_BUNDLE=/etc/gdc-certs/ca.crt`, and optionally `DATABASE_URL` for sub-50ms `project_quota_index` updates.
