<!--
Copyright 2026 Google LLC

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
-->

Copyright 2026 Google. This software is provided as-is, without warranty or representation for any use or purpose. Your use of it is subject to your agreement with Google.

# Pattern 15: Customer Production Customisation Guide — Job Orchestrator & Per-Project Resource Quotas

> **Audience:** Platform Administrators (`PA`), Application Operators (`AO`), and Security / Infrastructure Architects (`IO`)  
> **Target Platform:** Google Distributed Cloud (GDC) Air-Gapped  
> **Scope:** Production readiness customisations for **Part 1 (Job Orchestrator)** and **Part 2 (Per-Project Resource Quota Job)**

---

## tl;dr

Deploying a reference blueprint straight into a regulated air-gapped enclave without tailoring its trust boundaries is an operational failure, yet hand-rolling every orchestration control from scratch delays production for months. Pattern 15 deliberately draws a strict boundary between **reusable platform guardrails** (included out of the box) and **organisation-specific governance decisions** (which every customer must supply). This guide identifies the **15 production customisations**—8 for the Job Orchestrator and 7 for the Per-Project Resource Quota Job—that your `PA`, `AO`, and `IO` teams must complete before promoting Pattern 15 to production, and explains **why each control is intentionally excluded from the base blueprint**.

![Pattern 15 — Base Blueprint vs. Customer Production Customisation Boundary](../diagrams/p15-production-customisation-boundary.svg)

---

## Why the base blueprint stops where it does

An air-gapped blueprint must ship **zero customer-specific secrets, topology assumptions, or commercial policy opinions**. Baking a single enterprise's identity groups, sovereign Certificate Authority, Harbor registry FQDN, ITSM webhook schema, or rack-level VM pricing tiers into the reusable pattern would either break portability across air-gapped organisations or silently encode unsafe defaults into regulated workloads.

Throughout this guide, customisation ownership follows GDC air-gapped shared responsibility:

* **Infrastructure Operator (`IO`):** Physical rack capacity, sovereign root PKI hand-off, hardware SKU availability, and physical/network enclave boundaries (*of* the platform).
* **Platform Administrator (`PA`):** Organisation identity configuration and optional federation, `IdentityProviderConfig`, secret custody, Harbor mirrors, shared cluster policies, CEL admission allowlists, per-project quota tiers, and global break-glass governance (*on* the platform).
* **Application Operator (`AO`):** Project-scoped custom job worker containers, business schedules, safe blast-radius thresholds, and team-level alert routing.

---

## Part 1: Job Orchestrator — Production Customisations

Before promoting the core Pattern 15 Job Orchestrator (`p15-job-manager` on Portal `:8080` and PA Admin Console `:8081`, plus Argo Workflows HA / Kubernetes `CronJob` workers) into production, customers must complete **eight environment- and organisation-specific customisations**.

### 1. Identity Configuration, Group Mapping & Optional External IdP Federation

* **Owner:** `PA` + Identity / IAM Team
* **What to customise:**
  * **If using Keycloak as your sole directory / primary IdP:** Retain Keycloak directly for production, replace the reference demo users/passwords with your real operational accounts and groups, and harden the realm (HA database backing, brute-force protection, and backup/export).
  * **If not using Keycloak as your sole directory (federating with an external enterprise IdP):** Configure upstream federation from Keycloak (or GDC `IdentityProviderConfig`) to your enterprise Active Directory / LDAP / OIDC broker instead of relying on local realm users.
  * In both topologies, map your security groups to the strict per-surface OIDC clients (`p15-job-portal` for `:8080` and `p15-job-admin` for `:8081`) and roles (`pa-job-admin`, `ao-job-operator` / `ao-job-operator-<ns>`, `job-viewer` / `job-viewer-<ns>`), including explicit project/namespace claim bindings (`groups` / `allowed_projects`).
  * Configure RS256 access-token TTLs, refresh-token policies, MFA step-up requirements for `:8081` PA Admin sessions, and session-cookie expiry policies to match corporate accreditation standards.
* **Why not included in the base pattern:** Air-gapped organisations differ in whether they run Keycloak standalone as their primary enclave directory or federate it to an upstream corporate Active Directory / LDAP broker, as well as in their group naming taxonomy and accreditation rules (for example, 15-minute privileged token ceilings or smart-card MFA on administrative consoles). Hard-coding directory schemas or opinionated IdP lifecycles would couple the blueprint to one enterprise identity topology.

### 2. Secret Custody, Encryption Keys & Automated Rotation

* **Owner:** `PA` + Security Engineering
* **What to customise:**
  * Provision high-entropy, cryptographically independent secrets through your internal secret manager (such as HashiCorp Vault or an external KMS synced via External Secrets Operator) rather than static Kubernetes `Secret` manifests: `USER_COOKIE_SECRET`, `ADMIN_COOKIE_SECRET` (mandatory distinct keys for surface isolation), `P15_SINK_WEBHOOK_HMAC_SECRET`, `ARGO_WEBHOOK_SECRET`, PostgreSQL database credentials, and Object Storage S3 access keys.
  * Establish a scheduled key-rotation cadence and dual-key grace-window runbook so rotating `P15_SINK_WEBHOOK_HMAC_SECRET` or `ARGO_WEBHOOK_SECRET` does not drop in-flight notifications or callbacks.
* **Why not included in the base pattern:** The base blueprint enforces distinct signing secrets between `:8080` and `:8081` (generating random per-process fallback keys if unset, which invalidates cookies across HA replicas unless shared high-entropy secrets are injected), and cannot know which KMS or Vault product exists inside a customer's disconnected enclave or what cryptographic rotation intervals their accreditor mandates.

### 3. Sovereign PKI, TLS Termination & Internal Gateway FQDNs

* **Owner:** `PA` + `IO` / Network Engineering
* **What to customise:**
  * Mount your enclave's sovereign root and intermediate CA bundle (`AWS_CA_BUNDLE` and IdP JWKS TLS trust bundle) across `p15-job-manager`, Argo Workflows, and worker pods.
  * Configure `cert-manager` `ClusterIssuer` or pre-minted TLS certificates on the internal GDC Gateway API / `HTTPRoute` endpoints (`jobs.<org>.internal`, `admin.jobs.<org>.internal`), set `COOKIE_SECURE=true`, and lock down `CORS_ALLOWED_ORIGINS`, `OIDC_REDIRECT_URI`, and `OIDC_ADMIN_REDIRECT_URI` to those exact FQDNs.
  * Enforce internal network segmentation so `:8081` (PA Admin Console) is reachable only from the PA bastion or management VLAN—never from general tenant networks.
* **Why not included in the base pattern:** Internal DNS suffixes, sovereign CA hierarchies, VLAN segmentation, and Gateway hostnames are strictly unique to each air-gapped GDC installation.

### 4. Air-Gapped Harbor Image Mirroring, Registry Allowlists & Cryptographic Signing

* **Owner:** `PA` + DevSecOps Team
* **What to customise:**
  * Mirror all runtime images (`p15-job-manager`, worker containers, Argo Workflows controller/executor, and init utilities) across the operational air gap through your quarantine, Trivy CVE scan, and certification pipeline into your internal GDC Harbor registry.
  * Pin all container references by immutable digest (`@sha256:...`), configure `ALLOWED_REGISTRY_PREFIXES` on `p15-job-manager` to permit only your certified Harbor projects (for example, `harbor.<org>.internal/platform-approved/`), attach tenant `imagePullSecrets`, and enforce Cosign / Notary signature verification via admission policy.
* **Why not included in the base pattern:** Registry FQDNs, pull credentials, software-import quarantine workflows, and signing public keys belong exclusively to the customer's operational air-gap supply chain.

### 5. Vendor-Neutral Enterprise Notification Routing & Egress Policies

* **Owner:** `PA` + `AO` + SOC / Service Desk
* **What to customise:**
  * Configure `ALLOWED_NOTIFICATION_HOSTS` and matching Kubernetes egress `NetworkPolicy` rules permitting outbound delivery only to your internal receivers (for example, internal SMTP relay, Mattermost / Rocket.Chat, ServiceNow / Jira Service Management, or SIEM webhook collectors).
  * Register production notification sinks (`POST /api/v1/notifications/sinks`) referencing environment-variable secrets only, configure HMAC-SHA256 (`X-P15-Signature-256`) verification on the receiving adapter, and tune severity routing, quiet hours, and ITSM ticket field mapping.
* **Why not included in the base pattern:** Disconnected enclaves vary widely in their choice of internal chat, ticketing, email, and SIEM platforms. Shipping vendor-specific connectors or permissive outbound network policies would bloat the attack surface and violate least-privilege egress.

### 6. Database Sizing, HA Topology & Object Storage WORM Retention

* **Owner:** `PA` + `IO` / Storage & Compliance
* **What to customise:**
  * Right-size the GDC PostgreSQL `DBCluster` (vCPU, memory, storage, and HA failover replicas) and Backup / RaaS cadence to match your expected job-run volume, outbox throughput, and RPO/RTO targets.
  * Set the GDC Object Storage bucket retention policy (`spec.bucketPolicy.lockingPolicy.defaultObjectRetentionDays`—the blueprint defaults to **30 days** out of the box to stay within the default GDC-ag `restrict-bucket-retention-policy` 30-day cap, and can be raised to 400 days or 1–7 years after an IO cap increase) and lifecycle expiry rules for Write-Ahead Logs (WAL), run transcripts, and pre-action snapshots to satisfy your sector's statutory audit retention period.
* **Why not included in the base pattern:** Hardware sizing and legal audit-retention periods are commercial and regulatory commitments specific to each customer's workload profile and compliance framework.

### 7. Custom Business Worker Logic, Schedules & Blast-Radius Thresholds

* **Owner:** `AO` (authored) + `PA` (image & template review)
* **What to customise:**
  * Author and package your domain-specific Python or containerised worker logic (`python3 -m p15_jobs.runner --mode=<custom-mode>`), adhering to the Pattern 15 contract (non-root `65532:65532`, read-only root filesystem, WAL-first writes, token redaction, and exit code `2` for non-retryable failures).
  * Select **Profile A (Argo Workflows HA)** for DAGs, sharded fan-out, and large portfolios, or **Profile B (Native Kubernetes `CronJob`)** for lightweight single-step scheduled tasks.
  * Calibrate per-schedule blast-radius guardrails (`max_actions_per_run`, `cooldown_seconds`, `concurrencyPolicy`, active deadlines, and `hitl-approval` vs. `dry-run` enforcement modes) according to each workload's risk appetite.
* **Why not included in the base pattern:** The blueprint provides the governed execution chassis and reference workers; business logic, schedules, and operational risk tolerances are inherently customer-owned.

### 8. Organisational Break-Glass & Disaster Recovery Runbooks

* **Owner:** `PA` + `IO` + Incident Management
* **What to customise:**
  * Integrate Pattern 15's technical break-glass primitives (the isolated `:8081` Emergency Pause-All Kill-Switch, 1-Click Pre-Action Snapshot Rollback, and GitOps `git revert` recovery) into your organisation's P1 incident escalation and dual-person approval procedures.
  * Document and regularly test out-of-band procedures for IdP outages (deactivated-by-default local break-glass credentials), PostgreSQL failover recovery, and cluster rebuild from GitOps (`Argo CD` / `Flux`).
* **Why not included in the base pattern:** An untested runbook is not a resilience plan, and real break-glass authority depends on your on-call roster, incident bridge hierarchy, and change-advisory governance—people and processes that no code repository can prescribe.

---

## Part 2: Per-Project Resource Quota Job — Production Customisations

The Per-Project Resource Quota add-on (`examples/per-project-resource-quotas/`) extends Pattern 15 to govern resource consumption across **all three GDC planes**: Plane 1 (User Cluster Kubernetes `ResourceQuota`), Plane 2 (GDC Organisation IaaS/PaaS KRM CRDs such as VMs, disks, DBClusters, buckets, and cluster node pools), and Plane 3 (native GDC service caps such as Gemini RPM and Harbor storage). Before running it in production, customers must complete **seven additional customisations**.

### 9. Zonal & Global GDC Organisation API Endpoints and Read-Only Credentials

* **Owner:** `PA`
* **What to customise:**
  * Configure `GDC_MGMT_API_SERVER` (Zonal Management API for `VirtualMachine`, `VirtualMachineDisk`, `DBCluster`, `Cluster`, and `Bucket` CRDs) and `GDC_GLOBAL_API_SERVER` (Global API for `Project`, `QuotaValue` under `quotamanagement.global.gdc.goog/v1alpha1`, and cross-zone metadata) with your organisation's real endpoints and sovereign CA certificates.
  * Bind a dedicated, **strictly read-only** PA ServiceAccount (`get` / `list` only across Plane 2 KRM resources—never `create`, `update`, or `delete`) to the quota audit worker, storing its kubeconfig or token via your secret manager.
* **Why not included in the base pattern:** Organisation API URLs, zone topology (single-zone vs. multi-zone), and PA credential issuance are unique to each deployed GDC organisation.

### 10. Multi-Cluster Plane 1 Inventory & Per-Cluster Read-Only Tokens

* **Owner:** `PA`
* **What to customise:**
  * Populate each project's `plane1_clusters[]` array in its per-project `ConfigMap/p15-quota-proj-<id>` (synced via Argo CD or Flux) with every User Cluster (Shared and Standard clusters) where that project holds namespaces, alongside read-only ServiceAccount credentials mounted from Secrets for cross-cluster `ResourceQuota` inspection.
  * Align the shard count (`shard-00`..`shard-NN`, assigned deterministically via CRC32 hashing) with your total project count so each 15-minute Argo fan-out sweep completes well inside its SLO window.
* **Why not included in the base pattern:** Every GDC organisation runs a different topology of Shared versus Standard user clusters and project-to-cluster mappings.

### 11. Organisation Hardware Economics, T-Shirt Tiers & GPU Caps

* **Owner:** `PA` + `IO` + Capacity Planning
* **What to customise:**
  * Edit the shared `ConfigMap/p15-quota-tiers` T-shirt presets (`tier-s`, `tier-m`, `tier-l`, or custom tiers such as `ai-gpu-heavy`) to reflect your actual physical rack capacity, oversubscription policy, and chargeback/showback allocations across vCPU, RAM, disk GiB, `DBCluster` count/vCPU, node pools, buckets, Gemini RPM (non-`-1`), and immutable Harbor storage caps.
  * Add GPU quota keys (for example, `requests.nvidia.com/gpu`) and verify any custom GDC `VirtualMachineType` SKUs present on your hardware so `discover_vm_machine_types()` and offline CI validation map every SKU accurately.
* **Why not included in the base pattern:** Air-gapped GDC appliances have fixed, finite physical racks. Sensible quota allocations depend entirely on how many racks, GPUs, and tenant projects your organisation actually purchased.

### 12. Per-Project `breach_action` Policy & Enforcement Tier Assignments

* **Owner:** `PA` + `AO` (agreed at project onboarding)
* **What to customise:**
  * Assign each project its appropriate `enforcement_tier` (`prod-mr-only`, `nonprod-hitl`, or `nonprod-audit`) and `breach_action` mode (`alert-only`, `gitops-mr-export`, `block-ci-and-mr`, or `hitl-scale-down`) in its GitOps policy `ConfigMap`.
  * Remember the built-in production guardrail: any project whose `enforcement_tier` starts with `prod` automatically downgrades `hitl-scale-down` to `gitops-mr-export` so production workloads are never auto-scaled or deleted during a quota breach.
  * Calibrate per-project `warn_pct` (default 80%) and `critical_pct` (default 95%) thresholds so fast-growing teams receive early headroom warnings before hitting hard caps.
* **Why not included in the base pattern:** Choosing whether a specific project receives advisory notifications, a strict CI merge freeze, or non-production Four-Eyes scale-down is a business criticality decision per workload, not a universal default.

### 13. Native Kubernetes CEL Admission Allowlist & System Namespace Exclusions

* **Owner:** `PA`
* **What to customise:**
  * Populate `ConfigMap/p15-quota-policy-params` (`privilegedUsers` and `privilegedGroups`) with the exact ServiceAccounts and PA groups used by your air-gapped GitOps reconciler (**Argo CD** or **Flux**) and emergency PA operators before applying the native Kubernetes 1.30+ CEL `ValidatingAdmissionPolicy` locks (`gdc-lock-project-resource-quotas` and `gdc-lock-quota-policy-configmaps`).
  * Review and extend namespace exclusions (`kube-system`, `gpc-system`, platform infrastructure namespaces) so platform operators are never locked out of core system namespaces.
* **Why not included in the base pattern:** Allowing an unverified default ServiceAccount name would either silently lock out your real Argo CD / Flux controller on Day 1 or accidentally create a privilege-escalation bypass for any tenant able to claim a generic name.

### 14. GitLab CI Shift-Left Pipeline Integration & Audited P1 Break-Glass

* **Owner:** `PA` + DevSecOps / `AO`
* **What to customise:**
  * Wire `scripts/validate_project_quota.py` into your internal GitLab CI / CD pipeline templates as a mandatory merge-request gate on every tenant IaC repository, checking both declarative KRM delta against project caps and the live `ci_freeze_recommended` flag emitted by `block-ci-and-mr` projects.
  * Define a protected, PA-only GitLab CI break-glass mechanism (for example, a time-boxed protected branch approval or signed override variable logged directly to your SIEM) so legitimate P1 incident mitigations can bypass a `block-ci-and-mr` freeze with full audit traceability.
* **Why not included in the base pattern:** Repository layouts, GitLab runner tags, protected-branch governance, and P1 change-control workflows differ across every customer engineering organisation.

### 15. Optional Isolated PA GitLab MR Bot & Monitoring Alert SLO Calibration

* **Owner:** `PA` + SRE / Observability Team
* **What to customise:**
  * If you want `gitops-mr-export` or `block-ci-and-mr` findings to automatically open remediation Merge Requests in internal GitLab (rather than writing deterministic YAML patches to Object Storage for manual review), deploy a **separate, narrowly scoped PA GitLab MR-opening service** that reads signed WAL artifacts—never place GitLab PATs inside the read-only quota worker pod.
  * Tune Alertmanager / GDC Monitoring routes, receivers, and staleness thresholds in `manifests/gdc-monitoring-rules.yaml` (such as `P15QuotaAuditJobDeadManSwitch`, `P15ProjectQuotaBreachDetected`, and `P15QuotaDashboardShardStale`) to match your NOC / on-call escalation tiers.
* **Why not included in the base pattern:** Keeping Git write credentials completely outside the quota worker preserves strict division of duty; customers choose whether automated MR opening fits their change-control posture and which NOC channels receive alerts.

---

## Summary Matrix: Base Pattern vs. Customer Production Ownership

| # | Area | Scope | Primary Owner | Included in Base Blueprint | Must Be Customised Before Production |
| :-: | :--- | :--- | :--- | :--- | :--- |
| 1 | Identity, Group Mapping & Optional Federation | Orchestrator | `PA` / IAM | Keycloak RS256 JWKS verification & strict per-surface `aud` checks | Standalone Keycloak realm hardening (if primary directory) or AD/LDAP federation (if federating), group-to-role bindings, MFA & TTLs |
| 2 | Secret Custody & Rotation | Orchestrator | `PA` / SecOps | Split `:8080`/`:8081` cookie signing keys & Secret/env-var injection hooks | Vault / KMS integration, shared HA high-entropy values, rotation schedule |
| 3 | Sovereign PKI & Gateways | Orchestrator | `PA` / `IO` | TLS/CA mount hooks, `COOKIE_SECURE`, `CORS_ALLOWED_ORIGINS` | Enclave root CA bundle, `cert-manager` issuers, internal FQDNs & VLAN isolation |
| 4 | Harbor Mirror & Signing | Orchestrator | `PA` / DevSecOps | Hardened non-root Dockerfiles, `ALLOWED_REGISTRY_PREFIXES` | Certified Harbor mirrors, `@sha256` digests, `imagePullSecrets`, Cosign keys |
| 5 | Enterprise Notifications | Orchestrator | `PA` / `AO` / SOC | HMAC-SHA256 signing, PostgreSQL outbox, host allowlist | `ALLOWED_NOTIFICATION_HOSTS`, egress `NetworkPolicy`, ITSM/SIEM/SMTP adapters |
| 6 | Database & WORM Sizing | Orchestrator | `PA` / `IO` | PostgreSQL schema, Dual-Mode S3/WAL adapter | `DBCluster` HA sizing, RaaS backup cadence, statutory WORM retention period |
| 7 | Business Workers & Thresholds | Orchestrator | `AO` / `PA` | Reference runners, Profile A/B templates, `podFailurePolicy` | Custom Python/container logic, cron schedules, `max_actions_per_run`, cooldowns |
| 8 | Break-Glass & DR Runbooks | Orchestrator | `PA` / `IO` | `:8081` Kill-Switch, 1-Click Snapshot Rollback, GitOps rebuild | Dual-person P1 procedures, IdP-outage fallback, tested DR drills |
| 9 | Zonal & Global Org APIs | Quota Job | `PA` | Plane 2 KRM aggregator & read-only client contract | Real `GDC_MGMT_API_SERVER` / `GDC_GLOBAL_API_SERVER` endpoints & RO tokens |
| 10 | Multi-Cluster Plane 1 Map | Quota Job | `PA` | Cross-cluster `ResourceQuota` collector & CRC32 sharding | Per-project `plane1_clusters[]` inventory, cluster RO tokens, shard count |
| 11 | Hardware Tiers & GPU Caps | Quota Job | `PA` / `IO` | `p15-quota-tiers` inheritance & `VirtualMachineType` discovery | Rack-aligned S/M/L caps, `requests.nvidia.com/gpu`, custom VM SKUs |
| 12 | Per-Project `breach_action` | Quota Job | `PA` / `AO` | 4 validated breach modes + prod safety downgrade guardrail | Per-project tier (`prod-mr-only` vs. `nonprod-hitl`), `breach_action`, warn/crit % |
| 13 | CEL Admission Allowlist | Quota Job | `PA` | Native K8s CEL `ValidatingAdmissionPolicy` templates | Real Argo CD / Flux SA & PA group allowlist in `p15-quota-policy-params` |
| 14 | GitLab CI Gate & Break-Glass | Quota Job | `PA` / DevSecOps | `validate_project_quota.py` shift-left CLI & `ci_freeze_recommended` | GitLab CI pipeline templates, branch rules, audited P1 override variable |
| 15 | Optional MR Bot & Alert SLOs | Quota Job | `PA` / SRE | Deterministic YAML patches in WAL & `gdc-monitoring-rules.yaml` | Optional isolated PA GitLab MR bot, Alertmanager receivers & SLO thresholds |

---

## GDC Air-Gapped Security Hardening Checklist (Production Enclaves)

Before promoting Pattern 15 into a regulated multi-tenant GDC air-gapped enclave, validate these nine production hardening controls alongside the fifteen customisation points above:

1. **Port `:8080` server-side project authorisation:** Enforce project-scoped `IAMRoleBinding` (`iam.global.gdc.goog/v1`) checks on all `:8080` portal and OpenAPI REST routes (not authentication alone), separating read-only roles (such as `project-viewer`) from principals permitted to mutate schedules or trigger backfills.
2. **Project isolation for WORM Object Storage buckets & pinned `latest.json` reads:** Because `project-bucket-object-admin` and `project-bucket-object-viewer` grant object access across all buckets in a GDC project rather than per bucket, keep PA audit WAL, remediation snapshot, and quota buckets in a dedicated PA project separate from tenant workload buckets. Configure `spec.bucketPolicy.lockingPolicy` at `Bucket` creation time (cannot be enabled or disabled afterwards), request an IO retention-limit increase if exceeding the default 30-day cap, and have readers consuming `latest.json` on versioned WORM buckets pin `VersionId` or verify signed checksums / immutable timestamped keys rather than relying on unpinned reads of a mutable key.
3. **Short session TTLs, revocation & full OIDC login validation (`:8080`, `:8081`, `:8088`):** Serve each surface on a dedicated hostname with surface-specific OIDC client `aud` verification and `HttpOnly`, `Secure`, `SameSite=Strict` post-authentication session cookies. Pair short session TTLs with server-side session revocation (or Keycloak backchannel logout / token introspection) and periodic re-evaluation of current IdP roles and `IAMRoleBinding` grants so revoked `pa-job-admin` or project permissions take effect promptly across replicas. Validate OIDC callback `state` and `nonce` values plus JWT `exp` and `nbf` claims.
4. **GDC `IdentityProviderConfig` subject mapping & `:8088` CSRF:** Match GDC `IdentityProviderConfig` (`iam.gdc.goog/v1` / `iam.global.gdc.goog/v1`) separate `userPrefix`+`userClaim` and `groupPrefix`+`groupsClaim` settings (requiring `email_verified: true` when email claims map subjects). When filtering global `IAMRoleBinding` resources, verify `roleRef.apiGroup == "iam.global.gdc.goog"`, `roleRef.kind == "IAMRole"`, `roleRef.name` against an explicit allowlist, both `User` and `Group` subjects, and the target project `metadata.namespace`. Enforce server-side CSRF validation on `:8088` if any cookie-authenticated `POST` planning actions are exposed.
5. **Out-of-band GitOps protection & custom Argo CD label keys:** Pair the control-plane GitOps write guard with namespace RBAC and (on Standard clusters) CEL admission guardrails restricting direct `kubectl` mutation of GitOps-managed `CronWorkflow`, `Workflow`, `CronJob`, and `Job` resources (and their tracking labels/annotations). If Argo CD uses a custom `application.instanceLabelKey`, add it to the GitOps marker allowlist.
6. **Kubernetes Restricted Pod Security & per-job `ServiceAccount` isolation:** Enforce full Restricted Pod Security fields (`runAsNonRoot: true`, `allowPrivilegeEscalation: false`, `readOnlyRootFilesystem: true`, `capabilities.drop: ["ALL"]`, `seccompProfile.type: RuntimeDefault`), set `automountServiceAccountToken: false` by default, and bind dedicated per-job-class and per-tenant `ServiceAccount` identities so custom tenant workers never inherit credentials intended for privileged governance jobs.
7. **Remediation mode promotion authority & hardened HITL digests:** Restrict promotion out of `audit` mode (especially enabling `auto-remediate`) and two-person HITL approval strictly to authorised PA/operator roles (never any two unprivileged users). Bind approval SHA-256 digests to cluster identity, GVK, `metadata.namespace`, `metadata.name`, `metadata.uid`, `resourceVersion`, planned patch, and an explicit approval expiry timestamp.
8. **DEP disablement & `ProjectNetworkPolicy` default-deny scope:** Remember that disabling DEP on a project leaves any `UserWorkload` not matched by a global egress `ProjectNetworkPolicy` with unrestricted outbound egress. Pre-stage global egress policies that select all `UserWorkload` pods (omitting `spec.subject.userWorkloadSelector`) before disabling DEP, delete `base-policy-allow-intra-project-traffic` only after replacement policies report `Ready=True` (or separate tiers into distinct projects), and attach explicit static pod labels to Profile B `CronJob` and `Job` pod templates because `ProjectNetworkPolicy` and `NetworkPolicy` selectors ignore automated Kubernetes `Job`/`CronJob` labels (`batch.kubernetes.io/job-name`, `batch.kubernetes.io/job-completion-index`, `batch.kubernetes.io/controller-uid`, `controller-uid`, and `job-name`).
9. **Trust bundle distribution & Python partial-chain TLS verification:** On Standard clusters (Profile A), GDC automatically copies `trust-store-root-ext` as a `ConfigMap` into tenant namespaces; on Shared clusters (Profile B), distribute the CA bundle explicitly per namespace, and note `trust-store-global-root-ext` is not auto-copied to tenant namespaces. When Python `ssl` clients verify internal GDC endpoints or the Kubernetes API server against intermediate CA chains, enable `ssl.VERIFY_X509_PARTIAL_CHAIN` or supply the complete certificate chain to prevent `unable to get issuer certificate` errors.

---

## Pre-Production Go-Live Checklist

Use this sign-off gate across `PA`, `AO`, and `IO` before promoting Pattern 15 from staging into a regulated production enclave:

- [ ] **Identity & Surface Isolation (`PA`):** Production Keycloak realm hardened (or external enterprise IdP federated if not using Keycloak as the sole directory); `:8081` Admin Console restricted to PA management VLAN with distinct `p15-job-admin` audience and independent `ADMIN_COOKIE_SECRET`.
- [ ] **Supply Chain & PKI (`PA` / `IO`):** All container images mirrored into internal Harbor, pinned by `@sha256` digest, signed, scanned (`0 HIGH/CRITICAL`), and restricted via `ALLOWED_REGISTRY_PREFIXES`; sovereign root CA mounted everywhere.
- [ ] **Durability & Compliance (`PA` / `IO`):** PostgreSQL `DBCluster` HA and backup schedule validated; Object Storage WORM lock configured to statutory retention period; disaster-recovery restore drill completed.
- [ ] **Three-Plane Quota Wiring (`PA`):** Zonal/Global Management APIs and all User Cluster `plane1_clusters[]` read-only credentials verified; `p15-quota-tiers` calibrated to physical rack capacity; `p15-quota-policy-params` populated with exact Argo CD / Flux ServiceAccounts before enforcing CEL locks.
- [ ] **Shift-Left & Break-Glass (`PA` / `AO`):** GitLab CI `validate_project_quota.py` gate active on tenant repos; audited P1 break-glass procedure and `:8081` Emergency Kill-Switch drill verified end to end.
