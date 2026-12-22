Copyright 2026 Google. This software is provided as-is, without warranty or representation for any use or purpose. Your use of it is subject to your agreement with Google.

# Container Supply Chain Security & Kyverno Policy Enforcement on GDC Air-Gapped

> **Document ID:** `ARCH-CONTAINER-SUPPLY-CHAIN`  
> **Version:** 1.0  
> **Target Platform:** Google Distributed Cloud air-gapped (`GDCag v1.15+` / `v1.16.2`)  
> **Related Blueprints & Foundations:** [Kubernetes Secret Injection Patterns](./secret_injection_patterns.md) · [Application Security Review & Vulnerability Management](./security-vulnerability-management.md) · [GitLab & Vault KMS Installation Guide](../operations/gitlab_vault_kms_installation_guide.md) · [Release Strategy](../../RELEASE_STRATEGY.md) · [Container Image Mirroring (`tools/mirror-images`)](../../tools/mirror-images/README.md) · [Kyverno Policy & Automation Pack (`policy/kyverno`)](../../policy/kyverno/README.md)

This architecture guide defines the end-to-end container supply-chain security model and Kubernetes policy-as-code admission framework for **Google Distributed Cloud air-gapped (`GDCag`)**. It covers cryptographic container signing and key custody without internet egress, layered offline vulnerability scanning and SBOM attestation, policy-engine selection, **Kyverno `v1.13+`** runtime enforcement, CI/CD and low-to-high diode integration, operational blast-radius controls, and a phased `Audit` → `Enforce` adoption roadmap anchored to the executable policy pack in [`policy/kyverno/`](../../policy/kyverno/README.md).

---

## Table of Contents

1. [Executive Overview & Threat Model on GDCag](#1-executive-overview--threat-model-on-gdcag)
   - [1.1 Four Air-Gapped Supply-Chain Threats](#11-four-air-gapped-supply-chain-threats)
   - [1.2 Lessons from the Repository P0 CVE Remediation Pass](#12-lessons-from-the-repository-p0-cve-remediation-pass)
   - [1.3 Reference Stack & Existing `gdc-iac-org` Building Blocks](#13-reference-stack--existing-gdc-iac-org-building-blocks)
2. [Container Signing & Key Custody in Disconnected Environments](#2-container-signing--key-custody-in-disconnected-environments)
   - [2.1 Digest Binding, OCI Metadata Storage & Why Public Keyless Fails Offline](#21-digest-binding-oci-metadata-storage--why-public-keyless-fails-offline)
   - [2.2 Signing & Key Custody Comparison Matrix (Patterns A–D)](#22-signing--key-custody-comparison-matrix-patterns-ad)
   - [2.3 Pattern Deep Dives & Upstream Connected Contrast](#23-pattern-deep-dives--upstream-connected-contrast)
   - [2.4 Zero-Downtime Key Rotation & Compromise Revocation](#24-zero-downtime-key-rotation--compromise-revocation)
3. [Layered Vulnerability Scanning, SBOMs & Offline DB Lifecycle](#3-layered-vulnerability-scanning-sboms--offline-db-lifecycle)
   - [3.1 Three-Layer Defense-in-Depth Scanning Architecture](#31-three-layer-defense-in-depth-scanning-architecture)
   - [3.2 Offline Trivy Vulnerability DB & Java DB Lifecycle](#32-offline-trivy-vulnerability-db--java-db-lifecycle)
   - [3.3 SBOM Formats, VEX & Vulnerability Waiver Governance](#33-sbom-formats-vex--vulnerability-waiver-governance)
4. [Policy-as-Code Landscape & Kyverno Admission Architecture](#4-policy-as-code-landscape--kyverno-admission-architecture)
   - [4.1 Policy Engine Comparison Matrix](#41-policy-engine-comparison-matrix)
   - [4.2 Kyverno Rule Types & Admission Execution Flow](#42-kyverno-rule-types--admission-execution-flow)
   - [4.3 Reference Policy Catalogue (`policy/kyverno/`)](#43-reference-policy-catalogue-policykyverno)
   - [4.4 Enforcing Secret Injection Guidelines (`secret_injection_patterns.md` Tie-In)](#44-enforcing-secret-injection-guidelines-secret_injection_patternsmd-tie-in)
5. [End-to-End CI/CD, Diode Transfer & GitOps Integration](#5-end-to-end-cicd-diode-transfer--gitops-integration)
   - [5.1 GitLab CI/CD OIDC Build, Scan & Sign Pipeline](#51-gitlab-cicd-oidc-build-scan--sign-pipeline)
   - [5.2 Low-to-High Air-Gap Diode Transfer & Re-Signing Workflow](#52-low-to-high-air-gap-diode-transfer--re-signing-workflow)
   - [5.3 Shift-Left Policy Testing Alongside Conftest](#53-shift-left-policy-testing-alongside-conftest)
   - [5.4 Air-Gapped Argo CD Deployment of Kyverno](#54-air-gapped-argo-cd-deployment-of-kyverno)
6. [GDCag Air-Gap Operational Gotchas & Blast-Radius Controls](#6-gdcag-air-gap-operational-gotchas--blast-radius-controls)
7. [Phased Adoption Roadmap, Demo Walkthrough & RACI](#7-phased-adoption-roadmap-demo-walkthrough--raci)
   - [7.1 Phased `Audit` → `Enforce` Rollout Plan (Phases 0–3)](#71-phased-audit--enforce-rollout-plan-phases-03)
   - [7.2 Four-Scenario Verification & Demo Walkthrough](#72-four-scenario-verification--demo-walkthrough)
   - [7.3 Operational RACI Matrix](#73-operational-raci-matrix)
   - [7.4 Key Architecture Decision Checklist](#74-key-architecture-decision-checklist)

---

## 1. Executive Overview & Threat Model on GDCag

![End-to-End Container Supply Chain Security Architecture on GDCag](./images/supply_chain_e2e_architecture.png)

> [!IMPORTANT]
> **Physical isolation does not equal artifact integrity.** An air-gap eliminates opportunistic internet callbacks, but every third-party base image, Helm chart, language dependency, CLI binary, and CVE database still crosses the boundary via removable media or a one-way data diode—and once inside the partition, an unverified Harbor tag or misconfigured Pod can run with lateral network reachability across high-sensitivity workloads.

### 1.1 Four Air-Gapped Supply-Chain Threats

Operating Kubernetes workloads inside a disconnected GDCag organization (`<org>`, `<zone>`) exposes four primary container supply-chain failure modes that network perimeter controls alone cannot stop:

1. **Mutable Tag Hijacking & Silent Drift**: A manifest referencing `harbor001-<project>.<org>.<zone>.<domain>/apps/api:1.4.0` or `:latest` relies on a mutable registry pointer. If a compromised CI robot account, misconfigured mirror job, or operator overwrites that tag, newly scheduled Pods silently pull altered layers during an HPA scale-out or node drain with zero Git commit history.
2. **Unverified Low-to-High Ingress & Shadow Images**: Operators transferring `.tar.gz` bundles across an air-gap diode can inadvertently import tampered upstream images, unapproved registry images, or debug containers built on developer laptops. Without cryptographic provenance verification at cluster admission, any image pushed to Managed Harbor (or referenced from an unauthorized registry host) is treated identically to a CI-certified release.
3. **Unscanned CVEs, Stale Vulnerability Feeds & Dormant Zero-Days**: Disconnected environments suffer from *feed decay*. An image scanned clean three months ago may accumulate Critical OS or language vulnerabilities (`openssl`, `glibc`, Go stdlib, Python wheels) after transfer. Without periodic offline vulnerability DB refreshes and attestation freshness enforcement (`168h` / 7 days), clusters continue admitting known-vulnerable artifacts indefinitely.
4. **Insecure Workload Specifications & Secret-Handling Anti-Patterns**: Even a clean, signed container image becomes a high-impact pivot if deployed as `root`, with `allowPrivilegeEscalation: true`, with `CAP_SYS_PTRACE` intact, or mounting rotating Kubernetes `Secret`s via `volumeMounts[].subPath` (pinning stale inodes) and broad `envFrom[].secretRef` blocks (leaking credentials to `/proc/<PID>/environ` and logs).

### 1.2 Lessons from the Repository P0 CVE Remediation Pass

The repository's own security review ([`security-vulnerability-management.md`](./security-vulnerability-management.md)) and tracking ledger ([`dependabot-remediation-status.md`](./dependabot-remediation-status.md)) illustrate why point-in-time manual audits must be backed by automated CI attestation gates and cluster admission policy. Scanning 17 built blueprint application images with Trivy `0.75.0` uncovered **25 active upstream Dependabot alerts** across 5 dependency groups (`python-multipart`, `Jinja2`, `Flask-Cors`, `kafka-python`, `vite`) alongside Critical/High container findings:

- **Unused & Unmaintained Dependencies Expanding Attack Surface**: Critical `CVE-2026-4810` (`google-adk==1.27.4`) shipped in images that never imported `google.adk`, while Critical `CVE-2026-85394` (`python-jose==3.5.0`) and High `CVE-2024-23342` (`ecdsa==0.19.2`) lacked upstream fixes and required replacing `python-jose` with `PyJWT[crypto]>=2.10.1`. Automated SBOMs and `CRITICAL == 0` CI gates catch these regressions on every pull request.
- **Unverified Binary Downloads & Masked Build Failures**: Developer workspace Dockerfiles previously fetched outdated Go CLI binaries (`kubectl` `v1.30.0`, `helm` `v3.15.2`, `docker` `26.1.4`) containing Critical Go stdlib/gRPC CVEs (`CVE-2024-24790`, `CVE-2025-68121`, `CVE-2026-33186`) without SHA-256 verification and masked errors using `|| echo`. Hardening requires strict checksum verification, `set -euo pipefail`, and post-build binary scanning.
- **EOL Base Images & Unpinned Packages**: Frontend build stages ran EOL `node:18-alpine` with vulnerable `vite` ranges (`^5.2.0`), Python Dockerfiles used inline unpinned `pip install` calls, and mutable tags (`:latest`, `:3.11-slim`) drifted silently between rebuilds. Moving to multi-stage scanning, pinned lockfiles, and immutable `@sha256:` digests eliminates the drift class altogether.

### 1.3 Reference Stack & Existing `gdc-iac-org` Building Blocks

This architecture standardizes on a fully offline reference stack: **Managed Harbor** (`HarborInstance` / `HarborInstanceProject` `spec.autoScan`) + **GitLab CI/CD** (OIDC `id_tokens`) + **HashiCorp Vault Transit** (auto-unsealed by **GDCag KMS** `AEADKey`) + **Trivy** (offline vulnerability DB, Java DB & checks OCI bundles) + **Cosign** (`--tlog-upload=false`) + **Argo CD** + **Kyverno `v1.13+`**.

> [!NOTE]
> **Tooling Lifecycle & Version Currency:** The bundled manifests in `policy/kyverno/` pin **Kyverno `v1.13.x`** (tested against `v1.13.6` / Helm chart `3.3.9`, final `v1.13` patch; latest upstream stable as of late 2026 is **`v1.20.0`** / chart `3.10.0`). Because upstream community patches apply only to the latest minor release line—and Kyverno `v1.14+` transitions toward CEL-based `ValidatingPolicy` / `ImageValidatingPolicy`—plan periodic upgrades aligned with your GDCag Kubernetes minor version. Likewise, `GoogleContainerTools/kaniko` was archived on `2025-06-03`; prefer rootless **Buildah** or **BuildKit** (or a maintained Kaniko fork) for new CI pipelines, build and mirror an internal shell+coreutils-bearing `kubectl` wrapper image (bundling `kubectl`, `bash`, `awk`, `coreutils`, and `findutils` rather than distroless `registry.k8s.io/kubectl` or legacy Bitnami `kubectl` tags) for Kyverno Helm hooks, and review Cosign `v3` bundle-format changes (`--new-bundle-format`) before upgrading past `v2.4.x`.

Baseline thresholds across the stack are a `CRITICAL == 0` vulnerability gate, a default attestation `maxAge` of `168h` (7 days), and CycloneDX JSON as the primary container SBOM format. SPDX 2.3 JSON remains supported for upstream Helm charts and macro releases. On a weekly offline DB sync, raise `maxAge` to 8 to 9 days total (for example, `192h` to `216h`) for a transfer and rebuild buffer, or sync the tenant DB more frequently.

The matrix below separates native, Google-delivered `GDCag PLATFORM` capabilities from reusable, customer-operated `gdc-iac-org REC` blueprints and open-source components:

| Domain | `GDCag PLATFORM` (Native, Google-Delivered) | `gdc-iac-org REC` (Customer-Operated Blueprints & OSS) |
| :--- | :--- | :--- |
| **1. Registry & Base Scanning** | Managed Harbor (`HarborInstance`, `HarborInstanceProject` with `spec.autoScan`), built-in Trivy adapter, scheduled rescans, "Prevent vulnerable images from running", tag immutability, retention rules, and org-infra system Harbor. | `charts/gdc-harbors` Helm wrapper, quarantine `staging/` promotion pattern, CI-side Trivy scanning, and `.sig`/`.att` retention rules. |
| **2. Offline Vuln DB Feed** | Path A Infrastructure Operator (IO) weekly security-signature update bundle (mandatory prerequisite for Harbor-as-a-Service scanning). Uploads `trivy-db:2` and `trivy-java-db:1` to org-infra system Harbor weekly or ad hoc. Excludes `trivy-checks:1`. | Path B tenant ORAS mirror to `${HARBOR_HOST}/security/{trivy-db:2,trivy-java-db:1,trivy-checks:1}`, synced weekly or faster per tenant SLA. Includes `trivy-checks:1` for offline misconfiguration scans. |
| **3. KMS & Identity** | Zonal GDCag KMS symmetric `AEADKey` (`AES_256_GCM`), `etcd` encryption at rest, STS token exchange, GDC IAM, and `gdcloud`. | Pattern 11 HashiCorp Vault with `gdc-kms-bridge` auto-unseal, Vault Transit ECDSA P-256 signing key, and GitLab OIDC `auth/jwt` role bindings. |
| **4. CI/CD & Image Signing** | None native for CI runners or Cosign signing. | GitLab CI/CD with OIDC `id_tokens`, rootless image builders, Trivy CLI, Cosign (`--tlog-upload=false`), and `policy/kyverno/ci/gitlab-ci-supply-chain.yml`. |
| **5. Policy & Admission** | OPA Gatekeeper `GDCHRestrictedService` on the Admin Cluster, native Kubernetes `ValidatingAdmissionPolicy` (CEL), and built-in Pod Security Admission (PSA). | `charts/gdc-org-policies`, Conftest Rego rules (`policy/security.rego`, `policy/observability.rego`, `policy/hardcoded_defaults/hardcoded_defaults.rego`), and Kyverno `v1.13+` with `policy/kyverno/`. |
| **6. Air-Gap Transfer** | `gdcloud artifacts` and the internal PKI/CA trust store (`trust-store-root-ext`). | `tools/mirror-images/` (`mirror_images.py` and OSS tool comparison) and `policy/kyverno/ci/airgap-mirror-and-resign.sh`. |
| **7. GitOps Delivery** | Standard clusters and cluster lifecycle APIs (Kyverno, `ValidatingAdmissionPolicy`, and Trivy Operator apply to Standard clusters only; Shared clusters do not support customer-installed CRDs, admission webhooks, or custom namespaces). | `foundations-argo/` Argo CD `3 + 2N` layout, `kyverno-values-airgap.yaml`, `kyverno-application.yaml`, and `envsubst` manifest renderers. |

Existing `gdc-iac-org` repository assets map to the gaps closed by this guide:

| Layer | Existing `gdc-iac-org` Asset | Current Capability | Gap Closed by This Architecture |
| :--- | :--- | :--- | :--- |
| **Registry & Auto-Scan** | [`harborinstance.yaml`](../../charts/gdc-harbors/templates/harborinstance.yaml) & [`harborinstanceproject.yaml`](../../charts/gdc-harbors/templates/harborinstanceproject.yaml) | Provisions `artifactregistry.gdc.goog/v1` `HarborInstance` and `HarborInstanceProject` with configurable `spec.autoScan`. | Adds immutable tag rules, offline Trivy DB lifecycle, OCI `.sig`/`.att` retention, and admission-time verification. |
| **KMS & Secret Custody** | [GitLab & Vault KMS Guide](../operations/gitlab_vault_kms_installation_guide.md) & [Pattern 11](../implementation-guides/Solution-Reference-Implementation-Pattern-11-Resilient-Secret-Management-Vault.md) | Deploys GitLab `17.11.7` OIDC (`auth/jwt`) and Vault `1.15.0` auto-unsealed by GDCag KMS `AEADKey` (`AES_256_GCM`) via `gdc-kms-bridge`. | Extends Vault with a non-exportable `transit/` ECDSA P-256 signing engine (`hashivault://cosign-signing-key`) for Cosign. |
| **Org-Level Policies** | [`charts/gdc-org-policies/templates/org-policy.yaml`](../../charts/gdc-org-policies/templates/org-policy.yaml) | Deploys OPA Gatekeeper `GDCHRestrictedService` constraints restricting REST verbs on GDC managed service APIs. | Complements admin-cluster API restrictions with user-cluster Pod, registry, signature, and attestation admission controls. |
| **Shift-Left CI Checks** | [`policy/security.rego`](../../policy/security.rego), [`policy/observability.rego`](../../policy/observability.rego), [`policy/hardcoded_defaults/hardcoded_defaults.rego`](../../policy/hardcoded_defaults/hardcoded_defaults.rego), [`scripts/test-charts.sh`](../../scripts/test-charts.sh) & [`.github/workflows/lint.yaml`](../../.github/workflows/lint.yaml) | Runs a 5-stage chart pipeline: `helm lint`, `helm unittest`, `kubectl-validate --version 1.30` (`--local-crds schemas/crds/{upstream,gdc}`), `conftest` (security, observability, and `hardcoded_defaults` for charts with `ci/*-values.yaml`), and `check-helm-release-size.py` (`<= 850 KiB`). `lint.yaml` also runs `conftest verify -p policy/`, `scripts/tests`, and `check-hardcoded-defaults.py`. | Adds optional step 6 Kyverno policy checks, `trivy config` / `trivy fs` / `trivy image`, SBOM generation, and Cosign signing and attestation. |
| **Upstream Release & SBOM** | [`.github/workflows/release.yml`](../../.github/workflows/release.yml) & [`RELEASE_STRATEGY.md`](../../RELEASE_STRATEGY.md) | Signs OCI charts on `ghcr.io` by digest with keyless Cosign (`id-token: write`, currently non-blocking on failure); publishes macro `.tar.gz`, `SHA256SUMS`, and an **unsigned** SPDX 2.3 SBOM release asset (`gdc-iac-sbom.spdx.json`). | Defines high-side offline verification, diode transfer, re-scanning, and internal Vault Transit re-signing (Pattern D). |
| **Air-Gap Mirroring** | [`tools/mirror-images/README.md`](../../tools/mirror-images/README.md) & [`gdc_airgap_guide.md`](../operations/gdc_airgap_guide.md) | Two-stage pull/save, `SHA256SUMS` diode transfer, and load/push mirroring into Managed Harbor, plus an [open-source mirroring comparison table](../../tools/mirror-images/README.md#comparison-with-open-source-mirroring-tools). | Pairs `cosign copy` / `cosign save`+`load` and `regclient` (`regctl` / `regsync`) for OCI 1.1 referrers and legacy `.sig`/`.att` tags (noting `oras cp -r` is referrers-only and `skopeo` is partial) with [`airgap-mirror-and-resign.sh`](../../policy/kyverno/ci/airgap-mirror-and-resign.sh). |
| **GitOps Delivery** | [`foundations-argo/README.md`](../../foundations-argo/README.md) & [`foundations-argo/scripts/render-manifests.sh`](../../foundations-argo/scripts/render-manifests.sh) | Parameterized multi-wave Argo CD `3 + 2N` foundation layout for Global, Zonal, and User Cluster workloads (integer sync waves 0-5). | Adds parameterized, air-gapped Kyverno controller and policy pack `Application` sync in dedicated integer waves before application workload delivery. |
| **Runtime Pod Guardrails** | [`secret_injection_patterns.md`](./secret_injection_patterns.md) & [`policy/kyverno/`](../../policy/kyverno/README.md) | Documents `0400 ro tmpfs` mounts, avoiding `subPath`, limiting `envFrom`, and Pod Security `restricted`. | Enforces those written standards automatically at admission via executable `ClusterPolicy` manifests and unit tests. |

---

## 2. Container Signing & Key Custody in Disconnected Environments

![Container Image Signing and Key Custody Patterns A–D on GDCag](./images/supply_chain_signing_patterns.png)

### 2.1 Digest Binding, OCI Metadata Storage & Why Public Keyless Fails Offline

Three registry and cryptographic mechanics govern every container signing design on GDCag:

1. **Always Sign and Verify Immutable `@sha256:` Digests—Never Tags**: An OCI tag (`v1.4.2`, `latest`) is a mutable key-value entry pointing to a manifest JSON blob. An OCI digest (`sha256:9f86d08...`) is the cryptographic SHA-256 hash of that manifest (which transitively hashes the image config and every compressed layer diff). Signing a tag only resolves it at signing time; if the manifest still deploys by tag without digest pinning, an attacker or concurrent pipeline can redirect the tag post-signature. Both CI signing (`cosign sign <repo>@sha256:<digest>`) and Kubernetes admission (`disallow-mutable-tags`—with its optional `require-image-digest-prod` rule enabled for production—paired with `verify-image-signature`) should bind strictly to immutable digests.
2. **OCI 1.1 `referrers` API vs. Tag-Based Fallback Storage (`.sig` / `.att` / `.sbom`)**: Cosign stores signatures and in-toto DSSE attestations directly inside Managed Harbor alongside the subject image using one of two layouts:
   - **Tag-Based Fallback (Universal Default across Cosign v2 & Harbor 2.x)**: Attaches sibling OCI manifests named by replacing `:` with `-` in the digest—`sha256-<hex>.sig` (signature), `sha256-<hex>.att` (DSSE attestation envelope for Trivy vulnerability report or SBOM), and `sha256-<hex>.sbom` (legacy blob). Works reliably on every GDCag Managed Harbor version without special registry feature flags.
   - **OCI 1.1 `referrers` API (`--registry-referrers-mode=oci-1-1`)**: Uses the `subject` field inside the OCI image manifest so `GET /v2/<name>/referrers/<digest>` returns an artifact index with zero extra visible tags in the Harbor UI. Adopt OCI 1.1 referrers only after confirming both the target Managed Harbor release and your mirroring tools (`cosign`, `regclient`, or `oras cp -r`; `skopeo` support is partial) preserve `subject` indexes across the diode. Otherwise keep tag-based fallback so Kyverno and Harbor garbage collection behave predictably.
3. **Why Public Sigstore Keyless Fails Offline**: Connected Sigstore keyless signing (used upstream in [`.github/workflows/release.yml`](../../.github/workflows/release.yml#L124-L128)) depends on four internet-hosted services at sign and/or verify time: (a) **Fulcio** (`fulcio.sigstore.dev`) to exchange a short-lived OIDC token for a 10-minute X.509 code-signing certificate, (b) a **Certificate Transparency (CT) log** issuing an embedded Signed Certificate Timestamp (`SCT`), (c) **Rekor** (`rekor.sigstore.dev`) to record an immutable inclusion proof proving the signature occurred during that 10-minute certificate window, and (d) the public **Sigstore TUF root** (`tuf-repo-cdn.sigstore.dev`). On GDCag, outbound internet access is physically absent, causing default `cosign sign` and Kyverno `verifyImages` calls to time out or fail verification. Air-gapped clusters therefore either use **long-lived local asymmetric keys with `--tlog-upload=false`** (Patterns A, B, and D, with `rekor.ignoreTlog: true` and `ctlog.ignoreSCT: true` in Kyverno) or operate a **self-hosted private Sigstore stack** (Pattern C).

### 2.2 Signing & Key Custody Comparison Matrix (Patterns A–D)

| Dimension | Pattern A: Static Cosign Keypair in Vault KVv2 | Pattern B: HashiCorp Vault Transit + GDCag KMS *(Recommended)* | Pattern C: Self-Hosted Private Sigstore (`Fulcio` + `Rekor` + `TSA`) | Pattern D: Low-to-High Air-Gap Diode Re-Signing Bridge |
| :--- | :--- | :--- | :--- | :--- |
| **Signing Mechanism & Key Custody** | Static ECDSA P-256 `cosign.key` + passphrase stored as ciphertext secret in Vault KVv2; downloaded into CI job memory to sign. | Non-exportable ECDSA P-256 key inside Vault `transit/` engine; Vault master key wrapped by GDCag KMS `AEADKey` (`AES_256_GCM`) via `gdc-kms-bridge`. | Ephemeral 10-minute X.509 certs issued by private Fulcio from GitLab OIDC JWT; signed entries anchored in private Rekor + RFC 3161 TSA. | Upstream artifact verified on low side → transferred across diode → re-scanned & re-signed on high side using **Pattern B** (`hashivault://`). |
| **Private Key Exposure Surface** | **Medium–High**: Private key bytes enter the CI runner container RAM (risk of exfiltration via compromised build step or debug trace). | **Minimal**: Private key **never leaves Vault**. Cosign sends only the SHA-256 payload digest to `/v1/transit/sign/<key>`. | **Lowest (Ephemeral)**: No long-lived workload signing key exists; short-lived key discarded immediately after signing (CA root remains HSM/KMS-protected). | **Minimal (High Side)**: Separates external upstream trust roots from internal high-side signing keys; high-side key stays inside Vault Transit. |
| **Offline Readiness on GDCag** | **Full** (`--tlog-upload=false`); zero internet dependencies. | **Full** (`--tlog-upload=false`); reuses existing P11 Vault + GDCag KMS enclave with zero internet dependencies. | **Full after bootstrap**, but requires mirroring Sigstore charts, managing internal PKI/CA, TUF root rotation, Trillian DB, and HA storage. | **Purpose-built for diodes**: Bridges connected upstream keyless Sigstore (`release.yml`) into disconnected GDCag partitions. |
| **Auditability & Identity Binding** | Vault KVv2 audit records *key read*, not *which digest* was signed; once fetched, a job could sign arbitrary digests. | **Per-signature Vault audit log** tied to GitLab OIDC JWT claims (`project_id`, `ref`, `user_login`) and exact `transit/sign` call. | **Cryptographic inclusion proof**: Certificate SAN embeds issuer + repo + ref; Rekor Merkle tree provides tamper-evident append-only log. | **Dual-side chain of custody**: Preserves low-side verification manifest + `SHA256SUMS` + high-side Trivy attestation + Vault Transit audit record. |
| **Operational Footprint** | **Lowest**: Single KVv2 path; manual `cosign generate-key-pair` rotation. | **Low**: Reuses existing Pattern 11 Vault HA cluster; built-in `transit/keys/<name>/rotate` versioning. | **High**: 6+ stateful services (Fulcio, Rekor, Trillian log server/signer, MySQL/MariaDB, CT log, TSA, TUF bootstrap). | **Low–Medium**: Adds a dedicated high-side staging Harbor project + automated verification/re-sign gate pipeline. |
| **When to Choose** | Temporary PoC, bootstrap lab, or isolated edge cluster lacking Vault Transit enablement. | **Default production standard** for all internally built GDCag images and high-side attestations. | Regulated multi-org environments strictly mandating internal transparency logs, keyless OIDC cert SAN policies, and RFC 3161 timestamps. | **Mandatory companion to Pattern B** for all third-party, vendor, COTS, and upstream `gdc-iac-org` images crossing the air-gap boundary. |

### 2.3 Pattern Deep Dives & Upstream Connected Contrast

#### Pattern A: Static Cosign Keypair in Vault KVv2
Operators generate a static ECDSA P-256 keypair (`cosign generate-key-pair`) and store `cosign.key` and `COSIGN_PASSWORD` in Vault KVv2 (`secret/data/ci/cosign`). At signing time, the GitLab CI job authenticates via OIDC, retrieves the private key into an ephemeral `tmpfs` path (`/dev/shm`), runs `cosign sign --key /dev/shm/cosign.key --tlog-upload=false`, and deletes the file via a shell `trap ... EXIT` inside `script:` (note that GitLab CI `after_script` runs in an isolated shell context where in-memory variables exported in `before_script`/`script` do not persist). While simple to bootstrap, any pipeline granted `read` on the KVv2 path gains raw possession of the private key bytes—meaning a single leaked runner memory dump or `set -x` accident forces immediate organization-wide key revocation and re-signing. Use Pattern A only for short-lived sandboxes where Vault Transit is not yet enabled.

#### Pattern B: HashiCorp Vault Transit + GDCag KMS *(Recommended)*
Pattern B directly reuses the **Pattern 11 HashiCorp Vault** deployment documented in [`gitlab_vault_kms_installation_guide.md`](../operations/gitlab_vault_kms_installation_guide.md) without standing up any new stateful security service.

> [!NOTE]
> **Cryptographic Layer Separation (GDCag KMS vs. Vault Transit):** GDCag KMS (`kms.<org>.<zone>.<domain>`) hosts a symmetric `kms.gdc.goog/v1` `AEADKey` (`AES_256_GCM`, `namespaces/iac-root/aeadKeys/vault-unseal-key`) accessed via the zero-dependency `gdc-kms-bridge` native sidecar ([§5.1](../operations/gitlab_vault_kms_installation_guide.md#51-how-the-gdc-kms-bridge-sidecar-bridges-vault-seal-gcpckms-to-gdcag-kms)). That `AEADKey` auto-unseals and wraps Vault's master barrier key at rest. Vault Transit (`transit/`) then executes asymmetric ECDSA P-256 (`ecdsa-p256`) container signing inside Vault's encrypted memory boundary. Because the Transit key uses `exportable=false` and `allow_plaintext_backup=false`, private key material never leaves Vault. Cosign calls `POST /v1/transit/sign/cosign-signing-key` over TLS using the short-lived GitLab OIDC Vault token. TLS prerequisite: the base [`gitlab_vault_kms_installation_guide.md`](../operations/gitlab_vault_kms_installation_guide.md) configures Vault with `tls_disable = 1` over `http://vault.vault.svc.cluster.local:8200`, so turn on Vault TLS (or strict Istio mTLS) before enforcing `https://` and `VAULT_CACERT` in production pipelines.

One-time Vault Transit bootstrap (executed by Platform / InfoSec operators on the `prd-iac` Vault instance):

```bash
# 1. Enable the Vault Transit secrets engine and create a non-exportable ECDSA P-256 signing key
vault secrets enable transit
vault write -f transit/keys/cosign-signing-key \
  type=ecdsa-p256 \
  exportable=false \
  allow_plaintext_backup=false

# 2. Export the PEM public key for distribution to Kyverno ClusterPolicies (safe to commit to Git)
cosign public-key --key hashivault://cosign-signing-key > cosign-signing-key.pub

# 3. Grant least-privilege sign/read access ONLY to the protected-branch GitLab OIDC role
vault policy write cosign-signer - <<'EOF'
path "transit/keys/cosign-signing-key" { capabilities = ["read"] }
path "transit/sign/cosign-signing-key" { capabilities = ["update"] }
path "transit/sign/cosign-signing-key/*" { capabilities = ["update"] }
path "transit/verify/cosign-signing-key" { capabilities = ["update"] }
EOF
```

CI/CD signing command (with `HARBOR_HOST`, `VAULT_ADDR`, and ephemeral OIDC-exchanged `VAULT_TOKEN`):

```bash
cosign sign --yes \
  --key hashivault://cosign-signing-key \
  --tlog-upload=false \
  "${HARBOR_HOST}/apps/sample-api@sha256:<digest>"
```

#### Pattern C: Self-Hosted Private Sigstore (Fulcio + Rekor + TSA)
For large sovereign organizations requiring an internal append-only transparency log and zero long-lived signing keys, the Sigstore `scaffold` Helm chart stack can be mirrored onto a dedicated management cluster (`fulcio`, `rekor`, `trillian`, `ctlog`, and `timestamp-authority`). GitLab CI's RS256 OIDC `id_tokens` (`https://gitlab.<org>.<zone>.<domain>`) act as the identity issuer to private Fulcio, which mints a short-lived X.509 certificate binding `subject` (`https://gitlab.<org>.<zone>.<domain>/group/repo//.gitlab-ci.yml@refs/heads/main`) and `issuer`. Kyverno is configured with the private TUF root / Rekor URL and `keyless:` subject regexes instead of static PEM blocks. Evaluate this overhead carefully: Pattern C introduces stateful Trillian database backup/HA and TUF root-key ceremonies that most single-organization GDCag landing zones do not need when Pattern B already provides per-signature Vault audit logs bound to GitLab OIDC claims.

#### Pattern D: Low-to-High Air-Gap Diode Re-Signing Bridge *(vs. Upstream Connected Keyless)*
In this repository's upstream internet-connected release workflow ([`.github/workflows/release.yml`](../../.github/workflows/release.yml#L46-L130)), the `publish-charts` job runs with `id-token: write` and signs every new OCI Helm chart digest on `ghcr.io` using **public keyless Sigstore** (`cosign sign --yes "ghcr.io/${GH_REPO}/charts/${chart_name}@${digest}"`; note lines `127–128` currently treat keyless signing errors as non-blocking via `|| echo "::warning::..."`), while `macro-release` bundles charts, policies, and scripts into `gdc-iac-airgap-vX.Y.Z.tar.gz` alongside `SHA256SUMS` and an **unsigned SPDX 2.3 SBOM release asset** (`gdc-iac-sbom.spdx.json` generated by `anchore/sbom-action` in [lines `234–260`](../../.github/workflows/release.yml#L234-L260), not a signed Cosign attestation).

Because a disconnected GDCag cluster cannot contact public Fulcio/Rekor to validate GitHub's keyless signature at Pod admission time, **Pattern D terminates upstream trust at the air-gap boundary and re-establishes internal trust**:

1. **Low-Side Verification**: On the connected staging host, verify upstream Cosign keyless signatures (matching expected `--certificate-identity-regexp` and `--certificate-oidc-issuer`) and bundle `SHA256SUMS` *before* staging the transfer archive.
2. **Diode Transfer**: Move the verified OCI archive, upstream provenance record, `SHA256SUMS`, and offline Trivy DB bundle across the approved one-way diode or scanned removable media.
3. **High-Side Gate & Re-Sign**: On the high-side ingestion bastion or pipeline, verify `SHA256SUMS` and load images into a quarantine Harbor project (`${HARBOR_HOST}/staging/`). Run an offline Trivy scan (`CRITICAL == 0`) and generate a high-side CycloneDX SBOM. Only after every check passes, promote the image to the trusted release project via `oras cp`, verify the digest with `oras resolve`, and re-sign and attest it with Pattern B (`hashivault://cosign-signing-key`).

> [!WARNING]
> **Never deploy a "blind re-signer."** Automatically re-signing any tarball dropped on the high side turns Pattern D into signature laundering. Separate the quarantine Harbor project from the Kyverno-trusted production project, and enforce `CRITICAL == 0` rescanning before promotion. Attach the upstream source reference and low-side verification metadata as `cosign sign` annotations (`-a upstream-ref=... -a low-side-verified-by=...`); `cosign attest` does not accept `-a`.

### 2.4 Zero-Downtime Key Rotation & Compromise Revocation

Pattern B leverages Vault Transit's native key versioning to rotate signing keys annually (or per compliance cadence) with **zero workload downtime**:

1. **Pre-Stage Dual Public Keys Without a Signing Race Window**: Running `vault write -f transit/keys/cosign-signing-key/rotate` immediately switches subsequent Vault Transit signatures to `v2`. If CI signs an image with `v2` *before* Argo CD syncs the `v2` public key into Kyverno, admission rejects the image under `Enforce`. Avoid that race using one of two approaches:
   - **New Named Key *(Zero-Pause Recommended)***: Create `transit/keys/cosign-signing-key-v2` (`type=ecdsa-p256 exportable=false allow_plaintext_backup=false`), export `cosign-signing-key-v2.pub`, update [`verify-image-signature.yaml`](../../policy/kyverno/supply-chain/verify-image-signature.yaml), [`verify-vuln-attestation.yaml`](../../policy/kyverno/supply-chain/verify-vuln-attestation.yaml), and [`verify-sbom-attestation.yaml`](../../policy/kyverno/supply-chain/verify-sbom-attestation.yaml) via GitOps PR so `attestors` lists **both `v1` and `v2` public keys** with `count: 1` (OR semantics), wait for Argo CD to sync all clusters, and *only then* switch CI pipelines to `hashivault://cosign-signing-key-v2`.
   - **In-Place Key Versioning *(Short CI Pause)***: Briefly pause protected-branch signing jobs, run `vault write -f transit/keys/cosign-signing-key/rotate`, export `v2`'s PEM public key, sync both `v1` and `v2` (`count: 1`) to every cluster via Argo CD, and resume CI signing.
2. **Drain / Re-Sign Active Workloads**: Over the overlap window (for example, 30 days, or aligned with the `168h` attestation refresh cadence), new CI builds sign automatically with `v2`, and a batch re-signing job attaches `v2` signatures to long-lived pinned base/COTS images still running in production.
3. **Retire Previous Key**: Confirm zero running Pods rely exclusively on `v1` using `PolicyReport` telemetry or an offline `cosign verify --key cosign-signing-key-v2.pub` inventory sweep, remove `v1` from the Kyverno `ClusterPolicy` manifests, and raise `min_decryption_version` / disable `v1` in Vault.
4. **Emergency Compromise Revocation**: If a signing key or Vault Transit role is suspected compromised, immediately (a) revoke the GitLab OIDC Vault role and active leases (`vault lease revoke -prefix auth/jwt`), (b) rotate to a fresh key (`v2` or new key path `cosign-signing-key-2026-r2`), (c) audit Vault logs to identify every digest signed within the exposure window, (d) re-verify and re-sign clean digests with the new key, and (e) remove the compromised public key from Kyverno (skipping the overlap period) so tainted digests cannot be scheduled.

---

## 3. Layered Vulnerability Scanning, SBOMs & Offline DB Lifecycle

![Layered Vulnerability Scanning, SBOM Attestation, and Offline Trivy DB Lifecycle](./images/supply_chain_scanning_lifecycle.png)

### 3.1 Three-Layer Defense-in-Depth Scanning Architecture

Effective vulnerability management on GDCag separates **heavy, asynchronous artifact scanning** from **fast, synchronous admission verification** across three complementary layers:

| Layer | Where It Runs | Trigger & Cadence | Primary Tooling | Gate Action |
| :--- | :--- | :--- | :--- | :--- |
| **Layer 1: CI/CD Build & Attestation** | GitLab Runner job pod (`prd-iac` cluster) | MRs (no-push tarball scan) and protected default branches or tags (push, scan, sign); synchronous to pipeline, not admission | Rootless build + `trivy config` + `trivy fs` + `trivy image` + `cosign attest` | Fail on `CRITICAL > 0`. On protected refs, sign and attach CycloneDX SBOM and in-toto vuln attestations only on pass. |
| **Layer 2: Managed Harbor Registry** | GDCag Managed Harbor (`${HARBOR_HOST}`) | On push (`spec.autoScan: true`), plus separate scheduled rescans | Harbor built-in Trivy adapter + tag immutability + retention rules | Mark vulnerable artifacts in UI/API; optionally turn on Harbor's "Prevent vulnerable images from running" for Critical. |
| **Layer 3: Continuous In-Cluster & Re-Attestation** | Workload User Clusters + scheduled CI cron | Continuous watch, plus periodic refresh inside `maxAge` (default `168h` / 7 days; `192h` to `216h` on weekly DB sync) | Trivy Operator (`VulnerabilityReport`) + scheduled CI rescan and re-attest | Alert SOC/AO on newly disclosed CVEs affecting running digests. Expire stale attestations at `maxAge` (default `168h`, or 8 to 9 days total on weekly DB sync). |

- **Layer 1 Mechanics (Rootless Multi-Stage Build & Attestation)**: Build images with a rootless builder rather than privileged Docker-in-Docker. Prefer Buildah or rootless BuildKit for new pipelines; the reference template uses Kaniko, and upstream `GoogleContainerTools/kaniko` was archived on 2025-06-03. On MRs and protected refs, run `trivy config` and split offline `trivy fs` scans (`--scanners vuln` at `TRIVY_SEVERITY_GATE`, default `CRITICAL`, with conditional `--vex`; and `--scanners secret,misconfig` at `TRIVY_FS_SEVERITY`, default `HIGH,CRITICAL`) using `${HARBOR_HOST}/security/trivy-checks:1` (`--checks-bundle-repository` or `--skip-check-update`), `trivy-db:2`, and `trivy-java-db:1` so Trivy makes no egress calls to `ghcr.io`. On MRs, build a tarball without pushing (`--no-push --tar-path`) and scan it with `trivy image --input` using `--offline-scan --skip-db-update --skip-java-db-update --severity CRITICAL --exit-code 1`. When `BUILDER_STAGE` is set, the template also builds and scans that named intermediate Dockerfile stage without pushing, which catches build-stage CVEs like the `vite` and `node:18-alpine` findings in §1.2. On protected default branches and protected tags, build and push the final image by digest, then scan that digest offline. The template passes `--vex` automatically when `TRIVY_VEX_FILE` (default `openvex.json`) exists, and Trivy auto-discovers `.trivyignore.yaml`. It writes the CycloneDX JSON SBOM (`trivy image --format cyclonedx`) and Cosign vulnerability predicate (`trivy image --format cosign-vuln`) before the severity gate, and retains both artifacts with `when: always` for triage. The `CRITICAL == 0` gate blocks signing and attestation, not report generation; on pass, the next stage attaches both files as signed in-toto DSSE attestations (`--tlog-upload=false --replace=true --key hashivault://cosign-signing-key`) using `--type vuln` (`https://cosign.sigstore.dev/attestation/vuln/v1`) and `--type cyclonedx` (`https://cyclonedx.org/bom`).
- **Layer 2 Mechanics (Managed Harbor `spec.autoScan`, Scheduled Rescans & Immutability)**: Set `autoscan: true` in `charts/gdc-harbors` so every rendered `HarborInstanceProject` ([`harborinstanceproject.yaml`](../../charts/gdc-harbors/templates/harborinstanceproject.yaml#L24-L25)) turns on `spec.autoScan: true` for scans on push. Configure scheduled rescans separately in Harbor so stored images are re-checked after each offline DB refresh. Pair both with Harbor tag immutability rules (matching `**` on release repositories such as `apps/*` and `platform/*`, excluding `*.sig` and `*.att` when re-attesting) and retention policies that exclude `.sig`, `.att`, and `.sbom` tags from pruning.
  - *GDC `1.16` GitOps Note*: As documented in [`foundations-argo/README.md`](../../foundations-argo/README.md#L28), `artifactregistry.gdc.goog/HarborInstanceProject` omits the `list` verb on built-in `harbor-instance-admin` / `harbor-project-creator` roles under Zero Breakglass. Provision `HarborInstance` via Argo CD GitOps and configure `HarborInstanceProject` / tag immutability via imperative `gdcloud harbor` + Harbor API/UI automation with audited drift checks until `list` RBAC is granted.
- **Layer 3 Mechanics (Continuous In-Cluster Drift & Freshness Decay)**: A signed CI attestation is a **point-in-time snapshot** of the CVE database available at scan time. A CVE disclosed after signing still passes admission until `maxAge` expires or a rescan replaces the attestation. When a new CVE lands in the refreshed offline Trivy DB, in-cluster Trivy Operator `VulnerabilityReport` CRDs (scraped for GDCag monitoring with `MonitoringTarget`, `monitoring.gdc.goog/v1`) report exposure across running workloads. Kyverno's freshness rule in [`verify-vuln-attestation.yaml`](../../policy/kyverno/supply-chain/verify-vuln-attestation.yaml) blocks new rollouts of stale images past `maxAge`. The default `maxAge` is `168h` (7 days); on a weekly DB sync, raise `maxAge` to 8 to 9 days total (for example, `192h` to `216h`) for a transfer and rebuild buffer, or sync more frequently. Scheduled CI rescan jobs re-check active production digests against the latest offline Trivy DB and issue fresh signed attestations only when `CRITICAL == 0` still holds.

**Harbor Built-In Scanning vs. Adding CI Trivy.** Both Managed Harbor and the CI pipeline run Trivy. Harbor's built-in scanner alone is enough for Phases 0 and 1, or for workloads that only need post-push visibility and pull-time blocking. Add CI Trivy for Phases 2 and 3 when you need pre-push MR gates, signed attestations for Kyverno admission, and Git-reviewed waivers.

| Dimension | Harbor Built-In Scanner Only (`GDCag PLATFORM`) | Harbor + CI Trivy & Kyverno (`gdc-iac-org REC`) |
| :--- | :--- | :--- |
| **Engine & DB Feed** | Trivy adapter fed by the Path A IO weekly signature update bundle (no `trivy-checks:1`). | Same Trivy engine, adding Path B tenant mirror in `${HARBOR_HOST}/security/` (includes `trivy-checks:1`). |
| **When to Use** | Enough for Phases 0 and 1, basic registry visibility, and pull-time gating without CI signing. | Add for Phases 2 and 3, pre-merge blocking, and cryptographic admission checks. |
| **Triggers & Scope** | Final pushed image only. `spec.autoScan` runs on push; scheduled rescans run separately. No IaC, Dockerfile, secret, or discarded builder-stage scan. | MRs scan config, filesystem (`vuln` and `secret,misconfig`), and no-push image tarballs, plus an optional `BUILDER_STAGE` target. Protected refs scan the pushed digest before signing. |
| **Enforcement Point** | Harbor's "Prevent vulnerable images from running" blocks at pull time. `kubectl apply` succeeds, and the Pod fails late in `ImagePullBackOff`. | Fails the MR or pipeline before signing. Kyverno rejects unattested, vulnerable, or stale images at `kubectl apply` and Pod admission. |
| **Node Cache & `imagePullPolicy`** | `imagePullPolicy: IfNotPresent` bypasses Harbor when a node already caches the image. `imagePullPolicy: Always` forces a pull check, but still fails late in `ImagePullBackOff` and requires Harbor to be reachable on every Pod start. | Kyverno checks the signed attestation at admission regardless of the node-local image cache. |
| **CVE Waivers** | Harbor-internal `ProjectAdmin` UI/API waivers. Separate from GDC IAM, with no MR review or Git history. | `.trivyignore.yaml` and OpenVEX (`TRIVY_VEX_FILE`) in Git, with expiry dates and InfoSec `CODEOWNERS` MR review. |
| **Attestations & Snapshot Limit** | No Cosign DSSE attestations for Kyverno. Scheduled rescans refresh Harbor status after a DB update, subject to the `IfNotPresent` cache bypass. | Attaches signed `cosign-vuln` and CycloneDX JSON attestations. A CVE disclosed after signing still passes admission until `maxAge` expires or a rescan replaces the attestation. |

> [!WARNING]
> **Never place a live vulnerability scanner in the synchronous Kubernetes admission webhook path.** Calling a scanner inline during `Pod` `CREATE` pulls and unpacks large container layers inside the webhook call. That takes 5 to 60+ seconds, exceeds `kube-apiserver`'s webhook timeout (10 to 30 seconds), and triggers `FailedCreate` storms during node drains and HPA scale-outs. Run scanning asynchronously in CI and Harbor, and restrict the synchronous Kyverno admission webhook to cryptographic verification of signed attestations within `maxAge` (default `168h`).

### 3.2 Offline Trivy Vulnerability DB & Java DB Lifecycle

Offline Trivy uses three OCI-distributed artifacts in air-gapped environments: the core OS and language vulnerability DB (`ghcr.io/aquasecurity/trivy-db:2`), the Java index DB for JAR/WAR/EAR archives such as Kafka or Keycloak (`ghcr.io/aquasecurity/trivy-java-db:1`), and the misconfiguration checks bundle (`ghcr.io/aquasecurity/trivy-checks:1`). The `trivy-checks:1` bundle is **required** offline for `trivy config` and `trivy fs --scanners misconfig`, and it is absent from the official GDCag IO signature update bundle.

Offline updates follow two independent paths. Pushing to the tenant `${HARBOR_HOST}/security/` project does not trigger or update Managed Harbor's built-in Trivy database.

| Path | Ownership | Mechanism & Source | Artifacts | Destination & Consumers | Cadence |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **Path A: Platform IO Feed** | `GDCag PLATFORM` | Infrastructure Operator (IO) weekly security-signature update bundle (prerequisite for Harbor-as-a-Service scanning). | `trivy-db:2` and `trivy-java-db:1`. Does **not** include `trivy-checks:1`. | Org-infra system Harbor registry; feeds Managed Harbor's built-in Trivy scanner. | Weekly, or ad hoc for urgent out-of-band updates. |
| **Path B: Tenant ORAS Mirror** | `gdc-iac-org REC` | Low-side `oras cp` export, diode transfer with `SHA256SUMS`, and high-side `oras cp` push. | `trivy-db:2`, `trivy-java-db:1`, and `trivy-checks:1`. | `${HARBOR_HOST}/security/`; feeds GitLab CI runners, `airgap-mirror-and-resign.sh`, and optional in-cluster Trivy Operator. | Weekly matching the GDCag baseline, or faster per tenant SLA (plus ad hoc urgent updates). |

Run the commands below to refresh Path B:

```bash
# Low side (internet-connected staging host): pull OCI DB bundles into an offline layout
oras cp --to-oci-layout ghcr.io/aquasecurity/trivy-db:2 ./trivy-offline/trivy-db:2
oras cp --to-oci-layout ghcr.io/aquasecurity/trivy-java-db:1 ./trivy-offline/trivy-java-db:1
oras cp --to-oci-layout ghcr.io/aquasecurity/trivy-checks:1 ./trivy-offline/trivy-checks:1
tar -czf trivy-dbs-$(date -u +%Y%m%d).tar.gz ./trivy-offline
sha256sum trivy-dbs-$(date -u +%Y%m%d).tar.gz > trivy-dbs-$(date -u +%Y%m%d).tar.gz.sha256

# High side (after diode transfer & sha256sum -c): publish Path B to tenant Managed Harbor
# Note: 'oras cp' uses '--to-ca-file' (not '--ca-file') and omits any 'oci://' prefix.
: "${HARBOR_HOST:?Set HARBOR_HOST (e.g., harbor001-<project>.<org>.<zone>.<domain>)}"
HARBOR_SEC="${HARBOR_HOST}/security"
CA_BUNDLE="/path/to/gdc-internal-ca.pem"
oras cp --to-ca-file "${CA_BUNDLE}" --from-oci-layout ./trivy-offline/trivy-db:2 "${HARBOR_SEC}/trivy-db:2"
oras cp --to-ca-file "${CA_BUNDLE}" --from-oci-layout ./trivy-offline/trivy-java-db:1 "${HARBOR_SEC}/trivy-java-db:1"
oras cp --to-ca-file "${CA_BUNDLE}" --from-oci-layout ./trivy-offline/trivy-checks:1 "${HARBOR_SEC}/trivy-checks:1"
```

GitLab CI runners and in-cluster Trivy Operator pull from `--db-repository ${HARBOR_SEC}/trivy-db:2`, `--java-db-repository ${HARBOR_SEC}/trivy-java-db:1`, and (for `trivy config` and `trivy fs`) `--checks-bundle-repository ${HARBOR_SEC}/trivy-checks:1`. Pair those with `--skip-db-update`, `--skip-java-db-update`, and `--skip-check-update` when reading a pre-baked or PVC-cached copy.

Size attestation `maxAge` against your chosen DB sync cadence. The default `maxAge` in `verify-vuln-attestation.yaml` is `168h` (7 days). On a weekly DB sync, raise `maxAge` to **8 to 9 days total** (for example, `192h` to `216h`) for a transfer and rebuild buffer, or sync Path B more frequently. Configure GDCag monitoring alerts (`MonitoringTarget` and `MonitoringRule`, `monitoring.gdc.goog/v1`) when DB age passes your agreed sync cadence and before `maxAge` expires. For urgent out-of-band advisories, run an ad hoc Path A update and Path B transfer, then trigger Harbor and CI rescans.

### 3.3 SBOM Formats, VEX & Vulnerability Waiver Governance

- **Standardized SBOM Format (CycloneDX Primary, SPDX 2.3 Interop)**:
  - **Container Images (Primary)**: Generate **CycloneDX JSON** (`application/vnd.cyclonedx+json`, Cosign shorthand `--type cyclonedx`, full in-toto predicate URI `https://cyclonedx.org/bom`) during every CI build and diode ingestion, attested by digest alongside the image. CycloneDX offers compact dependency graphs, native VEX embedding, and clean Trivy/Kyverno integration. *(Caveat: for minimal `FROM scratch` single-static-binary images where Trivy emits zero OS/library entries in `components[]`, grant a scoped `PolicyException` or relax the `components | length(@) > 0` check in [`verify-sbom-attestation.yaml`](../../policy/kyverno/supply-chain/verify-sbom-attestation.yaml) to `>= 0` while requiring `metadata.component.name != ""`.)*
  - **Upstream Charts & Release Bundles (Supported)**: Upstream `gdc-iac-org` macro releases publish **SPDX 2.3 JSON** (`gdc-iac-sbom.spdx.json` via `anchore/sbom-action` in [`.github/workflows/release.yml`](../../.github/workflows/release.yml#L234-L260)) as an **unsigned release asset** alongside `SHA256SUMS` (not a signed Cosign attestation). Retain SPDX 2.3 alongside transferred bundles for compliance auditing and upstream provenance mapping.
- **VEX & Time-Bound Vulnerability Waivers (Never Disable the Gate)**: When an upstream Critical CVE has no vendor patch or the vulnerable code path is unreachable, do not set CI scans to `allow_failure: true`. Prefer Git-tracked waivers over Harbor-internal `ProjectAdmin` UI/API CVE waivers, which sit outside GDC IAM and lack MR review. Commit an OpenVEX document (passed automatically via `--vex` when `TRIVY_VEX_FILE`, default `openvex.json`, exists) or a structured `.trivyignore.yaml` file (auto-discovered by Trivy) in the workload's Git repository containing:
  1. Exact `CVE-YYYY-NNNNN` identifier and affected package PURL or image digest.
  2. Status and justification (`not_affected` with `vulnerable_code_not_in_execute_path`, or `affected` with a compensating control).
  3. Hard expiry date (`expired_at`, maximum 30 days for Critical findings) and tracking ticket ID.
  4. `CODEOWNERS` approval from InfoSec to merge changes to `openvex.json` or `.trivyignore.yaml`, so Trivy fails the pipeline again once the waiver expires.

---

## 4. Policy-as-Code Landscape & Kyverno Admission Architecture

![Policy-as-Code Engine Landscape and Defense-in-Depth Layers on GDCag](./images/supply_chain_policy_landscape.png)

### 4.1 Policy Engine Comparison Matrix

Rather than replacing existing repository tools, GDCag layers **four policy engines** where each excels:

| Dimension | Conftest / OPA (CLI) | OPA Gatekeeper (`GDCHRestrictedService`) | Kyverno (`v1.13+`) *(User Cluster Standard)* | K8s Native `ValidatingAdmissionPolicy` (CEL) |
| :--- | :--- | :--- | :--- | :--- |
| **Execution Phase** | **Shift-left CI/CD & local** (pre-merge static YAML evaluation in `scripts/test-charts.sh`). | **Admission & audit** (built into GDCag Admin Cluster for org policies). | **Admission, background audit & CLI (`kyverno test`)** on GDCag Standard clusters (Shared clusters do not support customer CRDs or admission webhooks). | **In-process `kube-apiserver` admission** on GDCag Standard clusters (zero external webhook hop; GA in K8s `1.30+`). |
| **Policy Authoring Language** | Rego (`policy/security.rego`, `policy/observability.rego`, `policy/hardcoded_defaults/hardcoded_defaults.rego`). | Rego inside `ConstraintTemplate` + YAML `Constraint`. | **Declarative Kubernetes YAML** + JMESPath / optional CEL expressions. | **CEL** (Common Expression Language) embedded in native K8s YAML. |
| **Cosign Signature & Attestation Verification** | No (static YAML only; cannot query Harbor OCI registries). | Not native (requires external Ratify webhook + separate operator stack). | **First-class native (`verifyImages`)**: verifies Cosign keys, OCI `.sig`/`.att`, `CRITICAL == 0`, SBOM, and `168h` freshness. | **No** (no outbound network calls or OCI cryptographic verification inside `kube-apiserver`). |
| **Mutate / Generate / Cleanup** | Validate only (`deny` / `warn`). | Validate + limited `Assign`/`AssignMetadata` mutations; no resource generation or TTL cleanup. | **Full suite**: `validate`, `mutate`, `generate` (baseline NetPol/Quota/RBAC), and `ClusterCleanupPolicy`. | Validate only (`MutatingAdmissionPolicy` alpha/emerging; no `generate` or `cleanup`). |
| **GDCag Role & Footprint** | Zero cluster footprint (`gdc-iac-org REC`); active in [`.github/workflows/lint.yaml`](../../.github/workflows/lint.yaml). | Platform-managed engine (`GDCag PLATFORM`); constraints applied via [`charts/gdc-org-policies`](../../charts/gdc-org-policies/templates/org-policy.yaml) (`constraints.gatekeeper.sh/v1beta1`). | Customer-operated OSS Helm chart (`gdc-iac-org` recommendation) in `kyverno` namespace via Argo CD (4 split controllers, HA). | Zero extra pods (`GDCag PLATFORM`); lowest latency (`< 1ms`) and immune to webhook outages. |
| **When to Choose** | Pre-merge linting of GDC custom CRDs (`ProjectNetworkPolicy`, Helm templates) before cluster touch. | Organization-wide `CREATE` and `UPDATE` API restrictions on GDC managed services (`DELETE` is controlled via GDC IAM, not `GDCHRestrictedService`). | **Primary workload & supply-chain enforcement**: registry allowlists, digest pinning, Cosign/Trivy/SBOM verification, Pod security, secret-mount hygiene, and auto-generated namespace defaults. | Simple, structural invariants that survive webhook outages on Standard clusters running K8s `1.30+`. |

### 4.2 Kyverno Rule Types & Admission Execution Flow

![Kyverno v1.13+ Admission Controller Verification Flow on GDCag](./images/supply_chain_kyverno_admission_flow.png)

Kyverno `v1.13+` operates directly on Kubernetes CRDs with six cohesive capabilities:

1. **`validate`**: Enforces or audits structural Pod/workload invariants (allowed Harbor hosts, immutable `@sha256:` digests, Pod Security Standards `restricted`, secret-mount hygiene). Automatically auto-generates companion rules for `Deployment`, `StatefulSet`, `DaemonSet`, `Job`, and `CronJob` controllers (`pod-policies.kyverno.io/autogen-controllers`).
2. **`mutate`**: Injects defaults or normalizes specs at admission (for example, standard labels, `imagePullPolicy`, or optional tag-to-digest resolution via `mutateDigest`).
3. **`generate`**: Automatically creates and synchronizes companion resources (such as default-deny `NetworkPolicy`, `LimitRange`, or Harbor CA `ConfigMap`) whenever a new application namespace is provisioned.
4. **`verifyImages`**: Performs cryptographic verification of container, initContainer, and ephemeralContainer images against Managed Harbor OCI metadata—validating Cosign signatures (`attestors`), decoding in-toto DSSE attestations (`attestations`), and asserting JMESPath/CEL predicates (`CRITICAL == 0`, CycloneDX predicate present, scan timestamp within `168h`).
5. **Background Scanning & `PolicyReport` (`wgpolicyk8s.io/v1alpha2`)**: The `reportsController` and `backgroundController` continuously re-evaluate existing cluster objects and record non-blocking findings (`pass`, `fail`, `warn`, `skip`) in namespaced `PolicyReport` and cluster-scoped `ClusterPolicyReport` CRDs—providing complete blast-radius visibility before toggling any policy from `Audit` to `Enforce`.
6. **`PolicyException` & `ClusterCleanupPolicy` (`kyverno.io/v2`)**: Decouples narrowly scoped, time-bound, audited exemptions from core `ClusterPolicy` manifests so security teams never weaken cluster-wide rules for one legacy workload, while `cleanupController` automatically deletes expired exemptions.

During a `Pod` `CREATE` or `UPDATE` request, `kube-apiserver` executes webhooks in Kubernetes admission phase order: **(1)** Authentication & RBAC → **(2)** `config.webhooks.namespaceSelector` / `config.resourceFilters` check (bypassing the **21 excluded namespaces** such as `kube-system`, `gpc-backup-system`, and `kyverno`) → **(3)** Kyverno **Mutating** webhook (`mutate` rules and optional `verifyImages` digest mutation when `mutateDigest: true`, which requires `Enforce` mode in Kyverno `v1.13`) → **(4)** Schema validation → **(5)** Kyverno **Validating** webhook (`validate` rules, `PolicyException` match lookup, and `verifyImages` Cosign signature/attestation verification when `mutateDigest: false`, querying Harbor over TLS using the internal CA bundle + cached digest verification results) → **(6)** Decision: **Admit**, **Admit + write `PolicyReport` (`Audit`)**, or **Reject with actionable error (`Enforce`)**.

### 4.3 Reference Policy Catalogue (`policy/kyverno/`)

All executable policies, exception templates, Argo CD manifests, CI/diode scripts, and offline unit tests live in [`policy/kyverno/`](../../policy/kyverno/README.md):

| Artifact / Policy Name | Kind / Type | Default Action | Purpose & Enforcement Scope | Source File |
| :--- | :--- | :--- | :--- | :--- |
| **Pack Overview & Quickstart** | Documentation | — | Layout, prerequisites, rendering, and adoption instructions for the Kyverno pack. | [`policy/kyverno/README.md`](../../policy/kyverno/README.md) |
| **`restrict-image-registries`** | `ClusterPolicy` (`validate`) | **`Enforce`** | Allows images only from approved internal GDCag Harbor hosts (`${SYSTEM_HARBOR_HOST}/*`, `${HARBOR_HOST}/*`). | [`restrict-image-registries.yaml`](../../policy/kyverno/base/restrict-image-registries.yaml) |
| **`disallow-mutable-tags`** | `ClusterPolicy` (`validate`) | **`Enforce`** | Rejects untagged references and `:latest` (`require-image-tag`, `disallow-latest-tag`); includes commented optional `require-image-digest-prod` rule (`Audit` → `Enforce`) to enforce immutable `@sha256:` digest pinning in production namespaces. | [`disallow-mutable-tags.yaml`](../../policy/kyverno/base/disallow-mutable-tags.yaml) |
| **`pod-security-restricted`** | `ClusterPolicy` (`validate`) | **`Enforce`** | Enforces Kubernetes Pod Security Standards (`restricted` profile) + `readOnlyRootFilesystem: true`: non-root & `runAsUser != 0`, `allowPrivilegeEscalation: false`, `capabilities.drop: ["ALL"]`, `seccompProfile`, strict volume allowlist, no `hostPort`/`procMount: Unmasked`/unsafe `sysctls`/privileged/host namespaces. *(Pair with built-in Pod Security Admission `pod-security.kubernetes.io/enforce: restricted` for defense-in-depth.)* | [`pod-security-restricted.yaml`](../../policy/kyverno/base/pod-security-restricted.yaml) |
| **`disallow-secret-subpath`** | `ClusterPolicy` (`validate`) | **`Enforce`** | Blocks `volumeMounts[].subPath` and `subPathExpr` on direct and `projected` Kubernetes `Secret` volumes across `containers`, `initContainers`, and `ephemeralContainers` so kubelet's atomic `..data` symlink swap keeps rotating secrets live. | [`disallow-secret-subpath.yaml`](../../policy/kyverno/base/disallow-secret-subpath.yaml) |
| **`audit-secret-envfrom`** | `ClusterPolicy` (`validate`) | **`Audit`** | Two rules flagging `envFrom[].secretRef` (`audit-secret-envfrom`) and `env[].valueFrom.secretKeyRef` (`audit-secret-env-keyref`) in `PolicyReport` without breaking legacy COTS containers. | [`audit-secret-envfrom.yaml`](../../policy/kyverno/base/audit-secret-envfrom.yaml) |
| **`verify-image-signature`** | `ClusterPolicy` (`verifyImages`) | **`Audit`** → `Enforce` | Verifies Cosign ECDSA P-256 signature (Vault Transit public key injected from `COSIGN_PUBLIC_KEY_FILE`) offline (`ignoreTlog: true`, `ignoreSCT: true`, `verifyDigest: false`, `mutateDigest: false` while in `Audit`) across all non-excluded workload images (`"*"`). Mirror and re-sign any workload-consumed System Harbor or third-party images into `${HARBOR_HOST}` via Pattern D because customer pipelines cannot push `.sig`/`.att` artifacts to `${SYSTEM_HARBOR_HOST}`. | [`verify-image-signature.yaml`](../../policy/kyverno/supply-chain/verify-image-signature.yaml) |
| **`verify-vuln-attestation`** | `ClusterPolicy` (`verifyImages`) | **`Audit`** → `Enforce` | Verifies signed Trivy in-toto vulnerability attestation (`https://cosign.sigstore.dev/attestation/vuln/v1`) across all non-excluded workload images (`"*"`) for `CRITICAL == 0` and freshness `<= 168h` default (7 days; raise to 8 to 9 days total, `192h` to `216h`, on a weekly DB sync, or sync more frequently). | [`verify-vuln-attestation.yaml`](../../policy/kyverno/supply-chain/verify-vuln-attestation.yaml) |
| **`verify-sbom-attestation`** | `ClusterPolicy` (`verifyImages`) | **`Audit`** → `Enforce` | Verifies signed CycloneDX JSON (`https://cyclonedx.org/bom`) SBOM attestation across all non-excluded workload images (`"*"`) before scheduling. | [`verify-sbom-attestation.yaml`](../../policy/kyverno/supply-chain/verify-sbom-attestation.yaml) |
| **`allow-dev-workspace-exceptions`** | `PolicyException` (`kyverno.io/v2`) | Scoped Exempt | Time-bound exception in namespace `kyverno` scoping `p13-gdc-dev` dev workspace pods via `cleanup.kyverno.io/ttl` label, `policy.gdc.goog/{ticket,approver,expires-on}` annotations (approver set via `${EXCEPTION_APPROVER}`), and commented companion `ClusterCleanupPolicy` (`background: false`). | [`policy-exception-example.yaml`](../../policy/kyverno/exceptions/policy-exception-example.yaml) |
| **Kyverno Air-Gap Helm Values** | Helm Values | Config | Parameterized HA split-controller sizing, PDBs, `${HARBOR_HOST}` image overrides (shell-bearing `kubectl-bash` hook image and Helm test image), `global.caCertificates.data` CA mount, `global.imagePullSecrets` and `existingImagePullSecrets`, `serviceMonitor.enabled: false`, `policyReportsCleanup.enabled: false`, `config.resourceFilters` and `config.webhooks.namespaceSelector` (21 excluded namespaces), `features.policyExceptions`, `cleanupController` RBAC, `features.registryClient.credentialHelpers: []`, and `MonitoringTarget` (`monitoring.gdc.goog/v1`) guidance. | [`kyverno-values-airgap.yaml`](../../policy/kyverno/argocd/kyverno-values-airgap.yaml) |
| **Argo CD `Application`** | `Application` (`argoproj.io/v1alpha1`) | GitOps | Parameterized multi-source `Application` deploying Kyverno `v1.13.x` from `${OCI_CHARTS_REPO_URL}` (default `${HARBOR_HOST}/platform-charts`, `chart: kyverno`, no `oci://` scheme) with `${ARGOCD_PROJECT}`, `${GIT_REPO_URL}`, `${GIT_TARGET_REVISION}`, `$values/${KYVERNO_VALUES_FILE}`, `CreateNamespace=true`, `ServerSideApply=true`, and `RespectIgnoreDifferences=true`. | [`kyverno-application.yaml`](../../policy/kyverno/argocd/kyverno-application.yaml) |
| **Manifest Renderer** | Bash Script | Automation | Renders parameterized `policy/kyverno/` YAML with an explicit `envsubst` allowlist plus indented `COSIGN_PUBLIC_KEY_FILE` injection, CRLF stripping, strict host/placeholder validation, and post-render checks while keeping `$values` and Kyverno `{{ ... }}` JMESPath intact. Mirrors `foundations-argo/scripts/render-manifests.sh`. | [`render-manifests.sh`](../../policy/kyverno/scripts/render-manifests.sh) |
| **Environment Template** | Env File | Config | Sample variable definitions for `render-manifests.sh`, plus `VAULT_OIDC_AUD` and `VAULT_ADDR`, using generic placeholder hostnames. | [`env.example`](../../policy/kyverno/env.example) |
| **CI Render Fixture** | Env File | Shift-Left | Non-lab `*.ci.internal` fixture and test public key ([`test-cosign.pub`](../../policy/kyverno/ci/test-cosign.pub)) used by `test-policies.sh` and CI rendering, matching `foundations-argo/apps/ci/test-values.yaml`. | [`test.env`](../../policy/kyverno/ci/test.env) |
| **GitLab CI Supply-Chain Pipeline** | `.gitlab-ci.yml` | CI Template | Five-stage template ending in `shift-left-verify`: offline `trivy config` and split `trivy fs` (`vuln` and `secret,misconfig`), MR no-push tarball scan, optional `BUILDER_STAGE` scan, conditional `TRIVY_VEX_FILE`, quarantine `staging/` build/scan before `cosign copy` promotion, lowercase OCI repo naming, `curl` OIDC to Vault Transit sign and attest (ephemeral token in `/tmp`), and scoped Kaniko registry auth. | [`gitlab-ci-supply-chain.yml`](../../policy/kyverno/ci/gitlab-ci-supply-chain.yml) |
| **Air-Gap Mirror & Re-Sign Script** | Bash Script | Automation | Two-mode (`--mode low-side\|high-side`) Pattern D script enforcing immutable `@sha256:` input digests: verify upstream sigs and `SHA256SUMS`, load into quarantine `staging/`, run offline Trivy rescan, promote via `oras cp` and verify with `oras resolve`, then run `cosign sign` (with provenance annotations) and `cosign attest` (without `-a`). | [`airgap-mirror-and-resign.sh`](../../policy/kyverno/ci/airgap-mirror-and-resign.sh) |
| **Kyverno Unit Test Suite** | `cli.kyverno.io/v1alpha1` `Test` | Shift-Left | Declarative pass/fail/skip test assertions covering all `base/` policies (`<namespace>/<name>` resource format) and sample compliant/non-compliant Pod, Deployment, `initContainer`, and `ephemeralContainer` manifests. | [`kyverno-test.yaml`](../../policy/kyverno/tests/kyverno-test.yaml) |
| **Offline Policy Test Runner** | Bash Script | CI Runner | Renders parameterized manifests with `render-manifests.sh` and `ci/test.env` into a temp directory, checks for leftover `${...}` variables, and runs `kyverno test`, offline `kyverno apply`, and (when installed) `conftest` `hardcoded_defaults`. | [`test-policies.sh`](../../policy/kyverno/tests/test-policies.sh) |

**Manifest & CI Parameterization Variables.** Manifests under `policy/kyverno/` contain no hardcoded lab FQDNs. Render them with [`render-manifests.sh`](../../policy/kyverno/scripts/render-manifests.sh) using an environment file copied from [`env.example`](../../policy/kyverno/env.example) (or [`ci/test.env`](../../policy/kyverno/ci/test.env) for offline CI). The script mirrors [`foundations-argo/scripts/render-manifests.sh`](../../foundations-argo/scripts/render-manifests.sh) and uses an explicit `envsubst` allowlist so `$values` and Kyverno JMESPath expressions stay untouched.

| Variable | Scope | Default | Example / Purpose |
| :--- | :--- | :--- | :--- |
| `${HARBOR_HOST}` | Required (manifests, CI, high-side script) | None | `harbor001-<project>.<org>.<zone>.<domain>` (tenant Managed Harbor FQDN) |
| `${SYSTEM_HARBOR_HOST}` | Required (manifests, CI) | None | `harbor.<org>.<zone>.<domain>` (shared org system Harbor FQDN) |
| `${GIT_REPO_URL}` | Required (Argo CD `Application`) | None | `https://gitlab.<org>.<zone>.<domain>/platform/landing-argo.git` (downstream GitOps repo) |
| `${EXCEPTION_APPROVER}` | Required (`PolicyException`) | None | `platform-security-review@<org-domain>` (recorded in `policy.gdc.goog/approver`) |
| `${COSIGN_PUBLIC_KEY_FILE}` | Required (`supply-chain/` policies) | None | Path to Vault Transit ECDSA public key PEM exported via `cosign public-key --key hashivault://cosign-signing-key` |
| `${OCI_CHARTS_REPO_URL}` | Optional (Argo CD `Application`) | `${HARBOR_HOST}/platform-charts` | Scheme-less OCI Helm chart repo URL (no `oci://` prefix) |
| `${GIT_TARGET_REVISION}` | Optional (Argo CD `Application`) | `main` | Git branch, tag, or commit SHA in the downstream GitOps repo |
| `${ARGOCD_PROJECT}` | Optional (Argo CD `Application`) | `gdc-foundations` | Argo CD `AppProject` name, matching `foundations-argo/apps/values.yaml` |
| `${KYVERNO_VALUES_FILE}` | Optional (Argo CD `Application`) | `policy/kyverno/argocd/kyverno-values-airgap.yaml` | Path to the rendered values file inside `$values/` |
| `${VAULT_OIDC_AUD}` | Required (GitLab CI/CD) | None | `https://vault.<org>.<zone>.<domain>` (audience for `VAULT_ID_TOKEN`; `VAULT_ADDR` stays `https://vault.vault.svc.cluster.local:8200`) |

The illustrative excerpt below shows the parameterized air-gapped `verifyImages` structure before rendering with `render-manifests.sh` (see the full manifests in [`verify-image-signature.yaml`](../../policy/kyverno/supply-chain/verify-image-signature.yaml) and [`verify-vuln-attestation.yaml`](../../policy/kyverno/supply-chain/verify-vuln-attestation.yaml)):

```yaml
# Illustrative excerpt — offline Cosign verification with dual-key rotation support & 168h / CRITICAL==0 predicate
spec:
  validationFailureAction: Audit          # Promote to Enforce in Phase 3 after PolicyReport cleanup
  failurePolicy: Ignore                   # Promote to Fail in Phase 3 after HA & Harbor SLO validation
  background: false
  webhookTimeoutSeconds: 30
  rules:
    - name: verify-harbor-signature-and-vuln
      match:
        any:
          - resources: { kinds: ["Pod"] }
      verifyImages:
        - imageReferences:
            - "*"                         # Covers all non-excluded workload images; mirror/re-sign System Harbor or 3rd-party images into ${HARBOR_HOST} via Pattern D
          verifyDigest: false             # Keep false while mutateDigest: false in Phase 2 Audit; set true in Phase 3 Enforce with mutateDigest: true or Git @sha256: pinning
          mutateDigest: false             # MUST be false while in Audit (Kyverno v1.13); flip to true only in Enforce if tags are not pinned in Git
          required: true
          attestors:
            - count: 1                    # Supports zero-downtime rotation by listing v1 + v2 PEM public keys
              entries:
                - keys:
                    publicKeys: |-
                      ${COSIGN_PUBLIC_KEY_PEM}
                    rekor: { ignoreTlog: true }   # Mandatory offline (no public rekor.sigstore.dev)
                    ctlog: { ignoreSCT: true }    # Mandatory offline (no public Fulcio CT log)
          attestations:
            - name: trivy-cosign-vuln
              type: https://cosign.sigstore.dev/attestation/vuln/v1   # Kyverno v1.13+ uses 'type' (not deprecated 'predicateType')
              attestors:
                - count: 1
                  entries:
                    - keys:
                        publicKeys: |-
                          ${COSIGN_PUBLIC_KEY_PEM}
                        rekor: { ignoreTlog: true }
                        ctlog: { ignoreSCT: true }
              conditions:
                - all:
                    # Null-safe flattened count across all Trivy Results[] targets (reused from verify-vuln-attestation.yaml)
                    - key: "{{ scanner.result.Results || `[]` | [].Vulnerabilities[] | [?Severity == 'CRITICAL'] || `[]` | length(@) }}"
                      operator: Equals
                      value: 0            # Locked gate: CRITICAL == 0
                    - key: "{{ metadata.scanFinishedOn || '' }}"
                      operator: NotEquals
                      value: ""
                    - key: "{{ time_since('', metadata.scanFinishedOn, '') }}"
                      operator: LessThanOrEquals
                      value: 168h         # Default 7d; raise to 192h-216h (8-9d total) on weekly DB sync, or sync more often
```

### 4.4 Enforcing Secret Injection Guidelines (`secret_injection_patterns.md` Tie-In)

Documentation alone cannot stop drift in pull requests. Three base policies in `policy/kyverno/base/` convert the runtime credential-delivery architecture in [`secret_injection_patterns.md` §1.2–§1.3](./secret_injection_patterns.md#13-why-volume-mounts-vs-environment-variables-for-rotating-secrets) into automated Kubernetes guardrails:

- **`disallow-secret-subpath` (`Enforce`)** → enforces [§1.3.4 *Avoid `volumeMounts[].subPath`*](./secret_injection_patterns.md#4-avoid-volumemountssubpath): When a container mounts a single `Secret` key via `subPath`, `kubelet` bind-mounts the initial file inode instead of the parent directory carrying the `..data` symlink—permanently breaking live rotation for ESO (Pattern D) and SOPS (Pattern E). This policy rejects any Pod referencing a `volumes[].secret` name inside a `volumeMounts[]` entry that specifies `subPath` (or `subPathExpr`), requiring directory mounts (`mountPath: /etc/secrets/<app>`, `readOnly: true`, `defaultMode: 0400`).
- **`audit-secret-envfrom` (`Audit`)** → enforces [§1.3.2 *Passive Exfiltration*](./secret_injection_patterns.md#2-passive-exfiltration) and [§1.3.5 *Environment Variables Fallback*](./secret_injection_patterns.md#5-environment-variables-fallback): Contains two rules—`audit-secret-envfrom` (wholesale `envFrom[].secretRef`) and `audit-secret-env-keyref` (`env[].valueFrom.secretKeyRef`)—because injecting Secret keys as environment variables pins frozen credentials into `/proc/<PID>/environ`, propagates them across `fork()`/`exec()` child processes, and risks accidental leakage in crash dumps or `pods/log`. Keeping this policy in **`Audit`** surfaces every occurrence in `PolicyReport` so teams migrate to `0400 ro tmpfs` directory mounts (or `*_FILE` hooks) without breaking unmodified COTS Helm charts that strictly require environment variables.
- **`pod-security-restricted` (`Enforce`)** → reinforces [§1.3.3 *Actionable GDCag Defense-in-Depth Controls*](./secret_injection_patterns.md#3-interactive-secret-exfiltration): Dropping `ALL` Linux capabilities strips `CAP_SYS_PTRACE`, blocking cross-process `/proc/1/mem` heap inspection against in-memory Vault SDK workloads (Pattern B), while `runAsNonRoot: true`, `readOnlyRootFilesystem: true`, and `allowPrivilegeEscalation: false` minimize post-compromise blast radius across all five secret patterns.

---

## 5. End-to-End CI/CD, Diode Transfer & GitOps Integration

### 5.1 GitLab CI/CD OIDC Build, Scan & Sign Pipeline

The reference template in [`policy/kyverno/ci/gitlab-ci-supply-chain.yml`](../../policy/kyverno/ci/gitlab-ci-supply-chain.yml) extends Pattern C (Secretless GitLab CI/CD OIDC) from [`secret_injection_patterns.md` §3.3](./secret_injection_patterns.md#33-pattern-c-secretless-cicd-pipelines) with Pattern B (Vault Transit) signing, with no static signing keys or static Vault tokens. Supply `HARBOR_HOST`, `SYSTEM_HARBOR_HOST`, and `VAULT_OIDC_AUD` (for example, `https://vault.<org>.<zone>.<domain>`) as GitLab CI/CD variables; `VAULT_ADDR` defaults to `https://vault.vault.svc.cluster.local:8200`. The template runs five stages:

1. **Lint & Policy (`lint-and-policy`)**: `trivy_config_and_fs` runs on MRs and protected default branches and tags, pulling Path B bundles from `${HARBOR_HOST}/security/trivy-checks:1`, `trivy-db:2`, and `trivy-java-db:1`. It runs `trivy config` and splits offline `trivy fs` into `--scanners vuln` (`TRIVY_SEVERITY_GATE`, default `CRITICAL`, with conditional `--vex`) and `--scanners secret,misconfig` (`TRIVY_FS_SEVERITY`, default `HIGH,CRITICAL`). In the same stage, `kyverno_policy_unit_tests` runs `test-policies.sh` on MRs, the default branch, and tags.
2. **Build (`build`)**: Builds the container rootlessly using pinned base digests, internal dependency mirrors, and a lowercased OCI image path derived from `CI_PROJECT_NAME`. The template uses Kaniko syntax; prefer Buildah or rootless BuildKit for new pipelines because `GoogleContainerTools/kaniko` was archived on 2025-06-03. On MRs, it writes a tarball without pushing (`--no-push --tar-path`). On protected default branches and protected tags, it pushes the unscanned image to the quarantine project `${HARBOR_HOST}/${HARBOR_STAGING_PROJECT}/<app>:<tag>` (default `staging`) and exports `STAGING_IMAGE_REF_DIGEST`, `TARGET_IMAGE_NAME`, `TARGET_IMAGE_TAG`, and `IMAGE_REF_DIGEST` via a `dotenv` artifact. When `BUILDER_STAGE` is set, an optional job also builds that intermediate Dockerfile stage with `--target "${BUILDER_STAGE}" --no-push --tar-path` on MRs and protected refs.
3. **Offline Image Scan & SBOM (`scan`)**: Pulls Path B bundles from `${HARBOR_HOST}/security/trivy-db:2` and `trivy-java-db:1` and scans with `--offline-scan --skip-db-update --skip-java-db-update`. On MRs, it scans the image tarball (and any `BUILDER_STAGE` tarball) with `trivy image --input` and fails on `CRITICAL > 0` before any push. The `BUILDER_STAGE` tarball is never pushed; on protected refs, `build_image_kaniko` pushes to `staging/` in parallel, while `cosign_sign_and_attest` waits on `trivy_scan_builder_stage` (`optional: true`) and blocks promotion and signing if either scan fails. On protected default branches and protected tags, `trivy_scan_and_sbom` scans the quarantined `${STAGING_IMAGE_REF_DIGEST}`, writes `sbom.cdx.json` (`--format cyclonedx`) and `trivy-vuln.json` (`--format cosign-vuln`) before running the `CRITICAL == 0` gate, and retains both with `when: always` for triage. It passes `--vex "${TRIVY_VEX_FILE}"` automatically when `TRIVY_VEX_FILE` (default `openvex.json`) exists, and Trivy auto-discovers `.trivyignore.yaml`.
4. **Secretless OIDC to Vault Transit Promote, Sign & Attest (`sign-and-attest`)**: Runs only on protected default branches and protected tags (`$CI_COMMIT_REF_PROTECTED == "true"` and Vault `auth/jwt` `bound_claims: {"ref_protected": "true"}`), and only after the quarantine scan passes. Upstream `cosign` and `kyverno-cli` images are distroless, so run these jobs in custom shell-bearing internal CI wrapper images mirrored into Harbor (`cosign-ci` bundling `curl`, `jq`, and `cosign`; `kyverno-cli-ci`). Turn on Vault TLS first (see §2.3). The job exchanges the ephemeral RS256 `VAULT_ID_TOKEN` (`aud: "${VAULT_OIDC_AUD}"`) over `curl --cacert` (passing the payload on stdin) at Vault `POST /v1/auth/jwt/login` (`role=cosign-signer-role`), stores the token outside `${CI_PROJECT_DIR}` in `/tmp/.vault-token.${CI_JOB_ID}` (`chmod 0600`) for revocation and removal in `after_script`, promotes the verified digest from `staging/` into `${HARBOR_PROJECT}` via `cosign copy "${STAGING_IMAGE_REF_DIGEST}" "${TARGET_IMAGE_NAME}:${TARGET_IMAGE_TAG}"`, and executes:
   - `cosign sign --yes --key hashivault://cosign-signing-key --tlog-upload=false "${IMAGE_REF_DIGEST}"`
   - `cosign attest --yes --replace=true --key hashivault://cosign-signing-key --tlog-upload=false --type vuln --predicate trivy-vuln.json "${IMAGE_REF_DIGEST}"`
   - `cosign attest --yes --replace=true --key hashivault://cosign-signing-key --tlog-upload=false --type cyclonedx --predicate sbom.cdx.json "${IMAGE_REF_DIGEST}"`
   Passing `--replace=true` replaces stale DSSE layers during periodic re-attestation instead of growing `.att` manifests. The same job then runs offline post-sign verification with `cosign verify` and `cosign verify-attestation` (`--insecure-ignore-tlog --insecure-ignore-sct`).
5. **Shift-Left Manifest Verification (`shift-left-verify`)**: Renders the workload Helm chart, renders `policy/kyverno/base/*.yaml` with [`render-manifests.sh`](../../policy/kyverno/scripts/render-manifests.sh) (requiring `bash` and `envsubst` from `gettext` in `kyverno-cli-ci`), and runs `kyverno apply` with `--audit-warn`. The template ends in `shift-left-verify` and has no `promote` MR-creation job. Add automated GitOps digest-bump MR creation as an optional downstream integration.

### 5.2 Low-to-High Air-Gap Diode Transfer & Re-Signing Workflow

For upstream open-source charts, third-party vendor containers, and `gdc-iac-org` releases entering from the internet, combine Mode 2 (Two-Stage Air-Gapped Mirroring) in [`tools/mirror-images/README.md`](../../tools/mirror-images/README.md) and [`docs/operations/gdc_airgap_guide.md`](../operations/gdc_airgap_guide.md) with [`policy/kyverno/ci/airgap-mirror-and-resign.sh`](../../policy/kyverno/ci/airgap-mirror-and-resign.sh). See the [open-source mirroring comparison table](../../tools/mirror-images/README.md#comparison-with-open-source-mirroring-tools) when choosing a transfer CLI. Use `cosign copy`, `cosign save` and `load`, or `regclient` (`regctl` / `regsync`) to preserve both OCI 1.1 referrers and legacy Cosign `.sig`/`.att` tags; `oras cp` copies OCI 1.1 referrers only with `-r` (no legacy `.sig`/`.att` tags), and `skopeo` (`skopeo copy --all --preserve-digests`) has partial support.

| Stage | Environment | Actions & Integrity Controls | Key Output |
| :--- | :--- | :--- | :--- |
| **1. Upstream Verify & Export** | Low-Side Connected Host | Run `airgap-mirror-and-resign.sh --mode low-side` to verify upstream keyless Cosign signatures (matching `.github/workflows/release.yml` OIDC identity for `ghcr.io/gdc-iac/gdc-iac-org/charts/*`), run a low-side Trivy `CRITICAL == 0` gate, and export images with `cosign save`. (Alternatives: `regclient` `ocidir://`, `skopeo copy --all --preserve-digests` with partial signature support, or `mirror_images.py --save-dir` for unsigned images.) Export `trivy-db:2`, `trivy-java-db:1`, and `trivy-checks:1` via `oras cp --to-oci-layout`. Upstream `*.spdx.json` (`gdc-iac-sbom.spdx.json`) is a separate `gdc-iac-org` release asset, not created or hashed by `airgap-mirror-and-resign.sh`; fetch and transfer it separately when needed. | `images/`, `trivy-db/`, `reports/`, `images.manifest`, `SHA256SUMS` (plus separate `gdc-iac-sbom.spdx.json` if fetched) |
| **2. Cross-Domain Transfer** | Diode / Approved Media | Malware/AV scan + physical/diode transfer under two-person custody log. | Sealed transfer package on high side |
| **3. Quarantine Load & Checksum Verify** | High-Side Ingestion Bastion | Set `HARBOR_HOST` (required for real `--mode high-side` runs) and run `sha256sum -c SHA256SUMS`, aborting on any mismatch. Push Path B `${HARBOR_HOST}/security/{trivy-db:2,trivy-java-db:1,trivy-checks:1}` first with `oras cp --to-ca-file ...`. Load images into the quarantine project `${HARBOR_HOST}/staging/` and verify each resolved digest with `oras resolve --ca-file ...`. | Unpromoted images at verified `@sha256:` digests |
| **4. High-Side Re-Scan & SBOM** | High-Side Ingestion Pipeline | Inside `airgap-mirror-and-resign.sh --mode high-side`, run offline Trivy (`CRITICAL == 0`) against the image in `staging/` using the refreshed Path B DB and generate `trivy-vuln.json` and a CycloneDX JSON SBOM. Hold any failing image in quarantine for InfoSec triage; never promote it to `platform/` or `apps/`. | Verified `trivy-vuln.json` + `sbom.cdx.json` |
| **5. Promote, Then Re-Sign (Pattern B)** | High-Side Ingestion Pipeline | Promote passing images from `staging/` to the trusted Harbor project (`platform/` or `apps/`) via `oras cp --from-ca-file ... --to-ca-file ...`, then confirm the promoted digest matches with `oras resolve --ca-file ...`. (Here `oras cp` promotes only the image; legacy `.sig`/`.att` tags are not copied.) Next, run `cosign sign` with provenance annotations (`-a upstream-ref=... -a low-side-verified-by=...`), followed by `cosign attest --replace=true` for `vuln` and `cyclonedx` without `-a` (unsupported by `cosign attest`), both using `hashivault://cosign-signing-key` and `--tlog-upload=false`. | Admission-ready image + `.sig` + `.att` in Managed Harbor |

### 5.3 Shift-Left Policy Testing Alongside Conftest

Do not wait for Argo CD sync failures to discover a rejected Pod spec. Before invoking the chart suite, [`.github/workflows/lint.yaml`](../../.github/workflows/lint.yaml) runs `conftest verify -p policy/`, the Python validator unit tests in `scripts/tests`, and [`scripts/check-hardcoded-defaults.py`](../../scripts/check-hardcoded-defaults.py). The offline test suite in [`policy/kyverno/tests/kyverno-test.yaml`](../../policy/kyverno/tests/kyverno-test.yaml) and runner [`policy/kyverno/tests/test-policies.sh`](../../policy/kyverno/tests/test-policies.sh) then extend the 5-stage chart pipeline in [`scripts/test-charts.sh`](../../scripts/test-charts.sh) with an optional step 6:

1. `helm lint`: Helm syntax and chart metadata checks, passing each chart's `ci/*-values.yaml` fixture when present.
2. `helm unittest`: Go template logic assertions.
3. `kubectl-validate --version 1.30`: structural, CRD, and CEL schema validation on `"$rendered_file"` using `--local-crds schemas/crds/upstream` and `--local-crds schemas/crds/gdc` (rendered with `ci/*-values.yaml` when present).
4. `conftest test -p policy/`: OPA/Rego checks across [`policy/security.rego`](../../policy/security.rego) (blocking `0.0.0.0/0` in `ProjectNetworkPolicy`) and [`policy/observability.rego`](../../policy/observability.rego) (checking GDCag observability CRDs such as `MonitoringTarget` and `MonitoringRule` in `monitoring.gdc.goog/v1`). Charts with `ci/*-values.yaml` also run `--namespace hardcoded_defaults` against [`policy/hardcoded_defaults/hardcoded_defaults.rego`](../../policy/hardcoded_defaults/hardcoded_defaults.rego).
5. [`scripts/check-helm-release-size.py`](../../scripts/check-helm-release-size.py): checks that the rendered Helm release Secret stays `<= 850 KiB`.
6. **Optional Kyverno gate (`test-policies.sh` and `kyverno apply`)**: Once before the per-chart loop, run `./policy/kyverno/tests/test-policies.sh` (which renders all parameterized manifests with [`render-manifests.sh`](../../policy/kyverno/scripts/render-manifests.sh) and [`ci/test.env`](../../policy/kyverno/ci/test.env), then runs `kyverno test` and offline `kyverno apply`) and render `base/*.yaml` into a temporary directory under `TMP_RENDER_DIR`. Override `HARBOR_HOST=registry.ci.internal` when validating blueprint `ci/test-values.yaml` fixtures so `restrict-image-registries` matches their image references; see the [wiring snippet in `policy/kyverno/README.md`](../../policy/kyverno/README.md#wiring-kyverno-into-scriptstest-chartssh). Inside both branches of the per-chart loop, run `kyverno apply <rendered-dir>/base --resource "$rendered_file" --audit-warn`. Reusing `"$rendered_file"` avoids bare `helm template` failures on charts that require `ci/*-values.yaml`. It catches untrusted registries, missing tags or `:latest`, `subPath` secret mounts, and `restricted` Pod Security violations before push, plus missing `@sha256:` digests when the optional `require-image-digest-prod` rule is enabled.

### 5.4 Air-Gapped Argo CD Deployment of Kyverno

Deploy Kyverno `v1.13.x` onto every GDCag **Standard cluster** declaratively from `prd-iac`'s central Argo CD using two separate GitOps units aligned to [`foundations-argo/README.md`](../../foundations-argo/README.md). GDCag Shared clusters do not support customer-installed CRDs, admission webhooks, custom `kyverno` namespaces, or cluster-scoped Argo CD, so exclude Shared clusters from Kyverno deployment. Argo CD `argocd.argoproj.io/sync-wave` requires integer values parsed by `strconv.Atoi`, never floating-point numbers. When inserting platform waves before `5-workload-factory`, shift workloads to integer Wave 7 or use 10-step numbering such as 40, 45, 48, and 50.

Following the `envsubst` pattern in [`foundations-argo/scripts/render-manifests.sh`](../../foundations-argo/scripts/render-manifests.sh), copy [`policy/kyverno/env.example`](../../policy/kyverno/env.example), export your Vault Transit public key PEM (`cosign public-key --key hashivault://cosign-signing-key > /path/to/cosign.pub`), fill in the variables from §4.3 (including `COSIGN_PUBLIC_KEY_FILE`), and run [`policy/kyverno/scripts/render-manifests.sh`](../../policy/kyverno/scripts/render-manifests.sh) with `--out-dir` to render `kyverno-application.yaml`, `kyverno-values-airgap.yaml`, and the policy and exception manifests into your downstream GitOps repository (`${GIT_REPO_URL}`, revision `${GIT_TARGET_REVISION}`) before Argo CD syncs them.

- **Unit 1: Kyverno Controllers (integer Sync Wave 5, shifting workloads to Wave 7, or 45 under 10-step waves)**: Managed by the rendered multi-source [`policy/kyverno/argocd/kyverno-application.yaml`](../../policy/kyverno/argocd/kyverno-application.yaml) under `project: ${ARGOCD_PROJECT}` (default `gdc-foundations`). It sets `repoURL: ${OCI_CHARTS_REPO_URL}` (default `${HARBOR_HOST}/platform-charts`) and `chart: kyverno` without an `oci://` scheme prefix, matching the scheme-less OCI example in [`foundations-argo/apps/ci/test-values.yaml`](../../foundations-argo/apps/ci/test-values.yaml) (`registry.ci.internal/charts`) and an Argo CD repository Secret with `type: helm` and `enableOCI: "true"`. Its second source reads the already-rendered [`kyverno-values-airgap.yaml`](../../policy/kyverno/argocd/kyverno-values-airgap.yaml) at `$values/${KYVERNO_VALUES_FILE}` from the downstream GitOps repo. All four controller images, hook/kubectl images, and Helm test images point to `${HARBOR_HOST}` with no `ghcr.io` or `docker.io` defaults. For GDCag metrics scraping, use `MonitoringTarget` (`monitoring.gdc.goog/v1`). Set `syncOptions: [CreateNamespace=true, ServerSideApply=true, RespectIgnoreDifferences=true]`: `ServerSideApply=true` avoids Kubernetes' 262,144-byte `last-applied-configuration` limit on Kyverno CRDs, and `RespectIgnoreDifferences=true` keeps Argo CD from overwriting Kyverno-injected webhook CA bundles and rules.
- **Unit 2: Policy & Exception Bundles (integer Sync Wave 6, or 48 under 10-step waves, before `5-workload-factory`)**: Reconciled by a separate Argo CD `Application` pointing at the rendered `base/`, `supply-chain/`, and `exceptions/` directories in the downstream GitOps repo (exceptions live in namespace `kyverno`). Separating policies from the controller chart keeps public-key rotations, `Audit` to `Enforce` promotions, and `PolicyException` approvals from restarting admission controller Pods, and avoids CRD-ordering races during cluster bootstrap.

---

## 6. GDCag Air-Gap Operational Gotchas & Blast-Radius Controls

Deploying an admission-time image-verification webhook in a disconnected cluster introduces sharp failure modes if upstream connected defaults are left enabled. Address all eight controls prior to enabling `Enforce`:

1. **Offline Transparency Log & SCT Defaults (`ignoreTlog` / `ignoreSCT`)**:
   - *Trap*: By default, Cosign and Kyverno attempt outbound HTTPS verification against public Rekor (`rekor.sigstore.dev`) and Fulcio CT logs. In an air-gap, every `verifyImages` call stalls until timeout and either blocks Pods (`failurePolicy: Fail`) or floods errors (`failurePolicy: Ignore`).
   - *Control*: Always pass `--tlog-upload=false` during signing and attestation (Patterns A, B, and D), and set `rekor: { ignoreTlog: true }` and `ctlog: { ignoreSCT: true }` inside every `attestors[].entries[].keys` block (including `verify-vuln-attestation` and `verify-sbom-attestation`). Verify zero outbound DNS lookups to `sigstore.dev` during Phase 2 `Audit`.
2. **Internal Harbor TLS CA Bundle & Private Registry `imagePullSecrets`**:
   - *Trap*: Kubelet's `registryMirrors` (`trust-store-root-ext`, see [`gdc_airgap_guide.md`](../operations/gdc_airgap_guide.md#L113)) does **not** automatically inject the internal Harbor CA into the Kyverno admission controller container. Without it, `verifyImages` fails with `x509: certificate signed by unknown authority` or `401 Unauthorized` on private Harbor projects.
   - *Control*: Configure the organization/Harbor root CA via Kyverno chart `v3.3.x`'s native **`global.caCertificates.data`**, which renders a ConfigMap mounted with `subPath: ca-certificates.crt` onto `/etc/ssl/certs/ca-certificates.crt` across `admissionController`, `backgroundController`, **and** `reportsController` (do **not** pass a ConfigMap to `global.caCertificates.volume`, because chart `v3.3.x` mounts `.volume` without `subPath` over the existing `/etc/ssl/certs/ca-certificates.crt` regular file in Kyverno's container rootfs, causing `ENOTDIR` `CreateContainerError`, and silently drops nonexistent per-controller `extraVolumes`/`extraVolumeMounts` keys). Also grant egress `443/TCP` from namespace `kyverno` to Managed Harbor in cluster `NetworkPolicy`, set `features.registryClient.credentialHelpers: []` (disabling cloud credential helpers offline), and for private Harbor projects attach a **read-only** Harbor Robot Account `kubernetes.io/dockerconfigjson` secret via both `global.imagePullSecrets` (for pulling all four controllers, cleanup/CRD hook jobs, and Helm tests) and top-level `existingImagePullSecrets` (passing `--imagePullSecrets` to admission, background, and reports controllers for `verifyImages` lookups, paired with `credentialHelpers: ["default"]`).
3. **Preserving `.sig` / `.att` & Digest Stability During Registry Mirroring**:
   - *Trap*: Standard `docker pull` → `docker save` → `docker load` → `docker push` **discards sibling `.sig`/`.att` OCI artifacts** and can re-compress layers or flatten multi-arch manifest lists into single-arch manifests—changing the `@sha256:` digest and invalidating every attached signature.
   - *Control*: When transferring already-signed images between Harbor instances or across a diode, use `cosign copy`, `cosign save` and `cosign load`, or `regclient` (`regctl` / `regsync`) to preserve both OCI 1.1 referrers and legacy Cosign `.sig`/`.att` tags. `oras cp` copies OCI 1.1 referrers **only with `-r`** and does **not** copy legacy Cosign `.sig`/`.att` tags. `skopeo` (`skopeo copy --all --preserve-digests`) has only partial support for combined referrer and Cosign flows; see the [open-source mirroring comparison table](../../tools/mirror-images/README.md#comparison-with-open-source-mirroring-tools). When using `mirror_images.py` (`.tar.gz` archives) for unsigned upstream images, compute the final `@sha256:` digest and run Pattern D re-signing after the image lands in the destination high-side Harbor registry.
4. **Argo CD `OutOfSync` Drift with `mutateDigest: true`**:
   - *Trap*: In Kyverno `v1.13`, `mutateDigest: true` is **forbidden while `validationFailureAction: Audit`** (the policy fails validation with `mutateDigest must be set to false for 'Audit' failure action`). Once enabled under `Enforce`, rewriting `image: harbor.../app:1.2.0` to `harbor.../app:1.2.0@sha256:...` at admission causes Argo CD to compare live mutated Pods/Deployments against tag-only Git manifests and flag perpetual `OutOfSync` drift (or thrashing self-heal loops).
   - *Control*: **Preferred**: Keep `mutateDigest: false` while in `Audit` (and optionally leave `false` permanently under `Enforce`) by pinning immutable `@sha256:` digests directly in Git—enforced via the optional `require-image-digest-prod` rule in [`disallow-mutable-tags.yaml`](../../policy/kyverno/base/disallow-mutable-tags.yaml)—giving full GitOps traceability with zero drift. **Transitional alternative**: When enabling `mutateDigest: true` in `Enforce` while legacy manifests still carry tags, add `ignoreDifferences` (with `syncOptions: [RespectIgnoreDifferences=true]`) on workload Argo CD `Application`s using `jqPathExpressions` `.spec.template.spec.containers[].image` and optional `.spec.template.spec.initContainers[]?.image` across `Deployment`, `StatefulSet`, `DaemonSet`, and `Job` (plus `.spec.jobTemplate.spec.template.spec.containers[].image` and `.spec.jobTemplate.spec.template.spec.initContainers[]?.image` for `CronJob`), as documented in [`kyverno-application.yaml`](../../policy/kyverno/argocd/kyverno-application.yaml).
5. **System Namespace Exclusions & Preventing Upgrade Deadlocks**:
   - *Trap*: Applying `Enforce` webhooks to platform control-plane namespaces or to `kyverno` itself creates a lethal deadlock: during a GDCag cluster upgrade or node reboot, `kube-apiserver` waits on Kyverno to admit Kyverno's own new Pod (or CNI/CoreDNS/Vault/Argo CD/GitLab pods), stalling recovery indefinitely. In addition, Kyverno chart `v3.3.x` implements **`config.resourceFiltersExcludeNamespaces` with inverted semantics**—listing namespaces there *removes* `[*,<ns>,*]` entries from the rendered `ConfigMap/kyverno` `resourceFilters`!
   - *Control*: Exclude critical namespaces at the **Kubernetes webhook configuration layer** using the single-map `config.webhooks.namespaceSelector` and explicit `[*,<ns>,*]` entries in `config.resourceFilters` inside [`kyverno-values-airgap.yaml`](../../policy/kyverno/argocd/kyverno-values-airgap.yaml) (keeping `config.resourceFiltersExcludeNamespaces: []`)—never solely inside `ClusterPolicy.spec.rules[].exclude`—so `kube-apiserver` skips the HTTP webhook call completely for all **21 excluded namespaces**:
     - **18 core Kubernetes / GDCag system namespaces**: `kube-system`, `kube-public`, `kube-node-lease`, `kyverno`, `gke-system`, `gke-connect`, `gke-mcs`, `gdc-system`, `gpc-backup-system`, `anthos-identity-service`, `config-management-system`, `config-management-monitoring`, `resource-group-system`, `istio-system`, `istio-gateways`, `gmp-system`, `gmp-public`, `cert-manager`.
     - **3 platform bootstrap namespaces**: `vault`, `argocd`, `gitlab` (excluded to avoid cold-start / upgrade deadlocks against the signing/GitOps control plane; optionally tighten with pre-signed images + scoped `PolicyException`s post-bootstrap).
6. **`failurePolicy`, Webhook Timeouts & `kube-apiserver` Latency**:
   - *Trap*: Setting `failurePolicy: Fail` on unhardened single-replica Kyverno or matching noisy cluster events (`Event`, `Lease`, `EndpointSlice`, `TokenReview`) degrades `kube-apiserver` latency and turns any transient Harbor hiccup into a cluster-wide scheduling outage.
   - *Control*: Use `failurePolicy: Ignore` during Phases 0-2 and on non-production or advisory policies. Promote to `failurePolicy: Fail` on production `Enforce` policies in Phase 3 after proving HA resilience and Harbor availability. Set `webhookTimeoutSeconds: 30` on `verifyImages` policies (matching `policy/kyverno/supply-chain/*.yaml` for cold Harbor metadata and attestation lookups within the `kube-apiserver` 30-second ceiling; keep non-registry `validate` rules at 10 seconds). Turn on Kyverno's in-memory image-verification TTL cache so repeated Pod replicas of the same verified `@sha256:` digest skip redundant Harbor round-trips, and filter out high-churn non-workload API kinds in `resourceFilters`.
7. **Kyverno HA Split-Controller Topology, PDBs & `etcd` Report Sizing**:
   - *Trap*: Running Kyverno with `replicaCount: 1` fails during voluntary node drains; unbounded ephemeral `AdmissionReport` / `BackgroundScanReport` objects can bloat cluster `etcd`.
   - *Control*: Kyverno `v1.13+` runs four specialized controllers—size them independently in `kyverno-values-airgap.yaml`:

   | Controller | Minimum Replicas (Prod) | PDB / Scheduling | Notes |
   | :--- | :--- | :--- | :--- |
   | `admissionController` | **`3`** (active-active) | `minAvailable: 2`, `podAntiAffinity`, `system-cluster-critical` | Sits on the synchronous `Pod` admission path; give dedicated CPU/RAM requests (`>= 250m` / `512Mi`, scale up for heavy `verifyImages`). |
   | `backgroundController` | **`2`** (leader-elected) | `minAvailable: 1` | Processes `generate` and `mutateExisting` rules asynchronously. |
   | `reportsController` | **`2`** (leader-elected) | `minAvailable: 1` | Aggregates `PolicyReport` CRDs; enable report chunking/ephemeral cleanup (`--maxQueuedEvents`, short report TTL) to protect `etcd`. |
   | `cleanupController` | **`2`** (leader-elected) | `minAvailable: 1` | Executes scheduled `ClusterCleanupPolicy` jobs (including expired `PolicyException` pruning). |

8. **Time-Bound `PolicyException` Expiry & Automated Cleanup**:
   - *Trap*: Permanent ad-hoc exceptions silently erode enforcement posture over time, and unrestricted `PolicyException` RBAC lets any developer bypass every `ClusterPolicy` in the cluster.
   - *Control*: Gate `PolicyException` (`kyverno.io/v2`) creation inside the platform-controlled **`kyverno` namespace** (configured via chart-native `features.policyExceptions.enabled: true` and `features.policyExceptions.namespace: kyverno` in [`kyverno-values-airgap.yaml`](../../policy/kyverno/argocd/kyverno-values-airgap.yaml); or a dedicated governance namespace if explicitly isolated) writable **only** via Argo CD from an InfoSec-`CODEOWNERS`-protected Git path. Because `kyverno.io/v2` `PolicyException` does **not** define a native `spec.expires` field, enforce time-bounding using the mechanisms in [`policy-exception-example.yaml`](../../policy/kyverno/exceptions/policy-exception-example.yaml):
     - **Native TTL Label & `cleanupController` RBAC**: Set the Kubernetes-label-safe `cleanup.kyverno.io/ttl` label (no `:` characters—e.g., `"2027-03-04"` or a relative duration like `"2160h"`) alongside standardized audit annotations **`policy.gdc.goog/ticket`**, **`policy.gdc.goog/approver`**, and **`policy.gdc.goog/expires-on`** (RFC 3339 UTC timestamp), plus the optional commented companion `kyverno.io/v2` `ClusterCleanupPolicy` that purges past `policy.gdc.goog/expires-on` timestamps on a daily schedule. **Crucial RBAC requirement**: Kyverno's default `cleanupController` `ClusterRole` omits permissions on `policyexceptions.kyverno.io`, so grant `get`, `list`, `watch`, `delete` via `cleanupController.rbac.clusterRole.extraResources` (otherwise TTL cleanup silently skips expired exceptions). When Argo CD manages exceptions with `selfHeal: true`, also remove expired manifests via Git PR so Argo CD does not recreate a pruned exception.
     - **Optional Admission-Time Cutoff Condition (Defense-in-Depth)**: If you want an exception to stop matching at admission the instant its deadline passes—even if `cleanupController` is down—add an optional `spec.conditions` block using Kyverno's **`time_now_utc()`** function (for example, `time_before('{{ time_now_utc() }}', '2027-03-04T00:00:00Z')`), because Kubernetes `AdmissionRequest` objects carry no built-in request timestamp field.

> [!TIP]
> **Break-Glass Recovery Procedure:** Document a tested, audited runbook for Platform (`IO`) emergency bypass if a simultaneous Harbor outage and cache expiry block critical workloads under `failurePolicy: Fail`: temporarily flip the single affected `ValidatingWebhookConfiguration` (or switch the specific `ClusterPolicy` `failurePolicy` via GitOps hotfix / break-glass `kubectl`), record the incident ticket, and restore `Fail` via Argo CD reconciliation as soon as Harbor recovers.

---

## 7. Phased Adoption Roadmap, Demo Walkthrough & RACI

### 7.1 Phased `Audit` → `Enforce` Rollout Plan (Phases 0–3)

Promote policies gradually from shift-left → `Audit` → `Enforce` across `dev-apps` → `stg-appN` → `prd-appN` **Standard clusters** (GDCag Shared clusters do not support customer Kyverno CRDs or admission webhooks):

| Phase | Target Scope & Duration | Active Policies & Modes | Webhook `failurePolicy` | Concrete Exit Gate to Advance |
| :--- | :--- | :--- | :--- | :--- |
| **Phase 0: Platform Bootstrap** | All Standard clusters, Harbor & offline DBs (Weeks 1-2) | Render manifests with `render-manifests.sh` (supplying `COSIGN_PUBLIC_KEY_FILE`), populate `global.caCertificates.data` with the GDCag internal / Harbor root CA PEM, and deploy HA Kyverno (chart `3.3.9`, `kyverno-application.yaml`, `serviceMonitor.enabled: false`, `policyReportsCleanup.enabled: false`) and `cleanupController` RBAC on `policyexceptions`. Confirm the Path A IO weekly DB feed and Harbor baseline (`spec.autoScan: true`, scheduled rescans). Mirror Path B `trivy-db:2`, `trivy-java-db:1`, and `trivy-checks:1` to `${HARBOR_HOST}/security/`. Wire `test-policies.sh` into CI. No `ClusterPolicy` active yet (`validationFailureAction`: N/A). | `Ignore` | All controller replicas Ready (3/2/2/2), PDBs and anti-affinity active, internal CA trust verified against Harbor, and zero webhook hits on the 21 excluded namespaces. |
| **Phase 1: Baseline Hygiene** | Dev to Staging to Prod Standard clusters (Weeks 3-4) | Apply rendered `base/` policies (`restrict-image-registries`, `disallow-mutable-tags`, `pod-security-restricted`, `disallow-secret-subpath`, `audit-secret-envfrom`) in `Audit` initially, then promote to `Enforce` (keep `audit-secret-envfrom` in `Audit`). Label namespaces for built-in Pod Security Admission. Harbor's built-in scanner covers baseline scanning in Phases 0 and 1. | `Ignore` | Zero unexpected violations in `PolicyReport` across workload namespaces through a full release cycle and simulated node drain. Approved exceptions merged as time-bounded `PolicyException` PRs in namespace `kyverno`. |
| **Phase 2: Supply-Chain Shadow** | CI/CD & all Standard clusters (Weeks 5-6) | Provision Vault `transit/keys/cosign-signing-key` with TLS enabled. Turn on protected-ref CI quarantine scanning, `cosign copy` promotion, signing, and attestation (`gitlab-ci-supply-chain.yml`) plus high-side quarantine mirroring (`airgap-mirror-and-resign.sh`) for any third-party or System Harbor images consumed by workloads. Apply rendered `supply-chain/` policies in `Audit` (`verifyDigest: false`, `mutateDigest: false`). | `Ignore` | 100% of in-scope workload images in `${HARBOR_HOST}` (including Pattern D mirrors of any needed System Harbor or third-party images) signed by digest, carrying CycloneDX SBOM and Trivy `cosign-vuln` attestations (`CRITICAL == 0`, within `maxAge`). Zero outbound DNS lookups to `sigstore.dev` and zero webhook timeout errors. |
| **Phase 3: Hardened Enforcement** | Dev to Staging to Prod Standard clusters (Weeks 7-8+) | Promote `supply-chain/` policies to `Enforce` (`CRITICAL == 0`; default `maxAge` `168h` / 7 days, or raise to 8 to 9 days total, `192h` to `216h`, on a weekly DB sync, or sync more frequently). Set `verifyDigest: true` paired with either `mutateDigest: true` on `verify-image-signature` or Git-pinned `@sha256:` digests via `require-image-digest-prod`. Keep `audit-secret-envfrom` in `Audit`. Schedule a rescan pipeline inside `maxAge`, and optionally tighten `vault`, `argocd`, and `gitlab` exclusions once pre-signed. | `Fail` (prod) / `Ignore` (non-prod and `Audit` rules) | All 4 scenarios below pass. Argo CD sync stays stable (digest-pinned manifests or safe `[]?` `ignoreDifferences`). Alert routing for `PolicyReport` and webhook latency is active, and the key-rotation drill and break-glass runbook are signed off by InfoSec. |

### 7.2 Four-Scenario Verification & Demo Walkthrough

Validate every cluster transitioning to Phase 3 (and demonstrate end-to-end controls to security stakeholders) using four reproducible test scenarios in a dedicated non-system test namespace (`supply-chain-demo`):

1. **Scenario 1 — Untrusted Registry & Mutable Tag Rejection (`Base Hygiene`)**:
   - *Action*: Attempt `kubectl apply` of a Pod referencing `docker.io/library/nginx:latest` and a second Pod referencing an untagged or `:latest` internal Harbor image (`${HARBOR_HOST}/apps/sample-api:latest` or `.../sample-api`). *(Optional digest-pinning extension: uncomment `require-image-digest-prod` in `disallow-mutable-tags.yaml`, promote it to `Enforce` on a namespace labeled `environment: production`, and test a tag-only ref `.../sample-api:v1.0.0` without `@sha256:`.)*
   - *Expected Result*: Both default requests are **immediately rejected** at admission with explicit rule messages from [`restrict-image-registries`](../../policy/kyverno/base/restrict-image-registries.yaml) and [`disallow-mutable-tags`](../../policy/kyverno/base/disallow-mutable-tags.yaml) (`disallow-latest-tag` / `require-image-tag`). With `require-image-digest-prod` enabled in `Enforce`, `sample-api:v1.0.0` is also rejected until pinned to `@sha256:`.
2. **Scenario 2 — Secret Injection Anti-Pattern & Pod Security Enforcement (`Runtime Hardening`)**:
   - *Action*: Submit a digest-pinned Harbor Pod mounting a Kubernetes `Secret` with `volumeMounts[].subPath`, a privileged/root Pod, and a compliant non-root Pod using `envFrom[].secretRef`.
   - *Expected Result*: The `subPath` mount is **rejected** by [`disallow-secret-subpath`](../../policy/kyverno/base/disallow-secret-subpath.yaml); the root Pod is **rejected** by [`pod-security-restricted`](../../policy/kyverno/base/pod-security-restricted.yaml); the `envFrom` Pod is **admitted** and logged as a `fail` entry in `kubectl get policyreport -n supply-chain-demo` by [`audit-secret-envfrom`](../../policy/kyverno/base/audit-secret-envfrom.yaml).
3. **Scenario 3 — Unsigned, Tampered, Vulnerable, or Stale-Scan Image Blocked (`Supply-Chain Gate`)**:
   - *Action*: Submit three digest-pinned Harbor Pods: (a) an image pushed directly without a Cosign signature, (b) a signed image whose Trivy attestation reports `CRITICAL: 1`, and (c) a signed image whose `scanFinishedOn` timestamp is 8 days old. Eight days is stale under the default `168h` (7-day) `maxAge`; if you raised `maxAge` to `192h` to `216h` (8 to 9 days total) for a weekly DB sync, pick a timestamp past that limit (for example, 10 days).
   - *Expected Result*: Each Pod is rejected offline with zero internet traffic by [`verify-image-signature`](../../policy/kyverno/supply-chain/verify-image-signature.yaml) and [`verify-vuln-attestation`](../../policy/kyverno/supply-chain/verify-vuln-attestation.yaml), proving cryptographic integrity, `CRITICAL == 0`, and `maxAge` freshness enforcement (default `168h`).
4. **Scenario 4 — Signed, Clean Workload Admitted & Scoped `PolicyException` (`Happy Path + Governance`)**:
   - *Action*: Deploy a digest-pinned image built via [`gitlab-ci-supply-chain.yml`](../../policy/kyverno/ci/gitlab-ci-supply-chain.yml) (signed via Vault Transit `hashivault://cosign-signing-key`, carrying a fresh `< 168h` `CRITICAL == 0` Trivy attestation and CycloneDX JSON SBOM attestation). Then apply [`allow-dev-workspace-exceptions`](../../policy/kyverno/exceptions/policy-exception-example.yaml) in namespace `kyverno` and deploy a matching `p13-gdc-dev` dev workspace Pod (plus a non-matching Pod missing the required label to verify tight scoping).
   - *Expected Result*: The certified workload is **admitted cleanly** (`pass` in `PolicyReport`); the scoped dev workspace Pod is admitted strictly inside its namespace/label scope (tracked with `cleanup.kyverno.io/ttl`, `policy.gdc.goog/{ticket,approver,expires-on}` annotations, and `background: false` audit visibility—plus optional `time_now_utc()` cutoff if enabled) while the non-matching Pod remains blocked.

### 7.3 Operational RACI Matrix

**Legend:** **R** = Responsible · **A** = Accountable · **C** = Consulted · **I** = Informed  
**Teams:** **IO** = Platform / Infrastructure Operators · **InfoSec** = Information Security & Governance · **AO** = Application Operators / Dev Teams

| Lifecycle Activity | Platform / `IO` | `InfoSec` | App / `AO` |
| :--- | :---: | :---: | :---: |
| GDCag KMS `AEADKey`, Vault HA (`P11`) & `transit/` engine lifecycle | **R** | **A** | I |
| Vault Transit signing-key rotation & emergency revocation | **R** | **A** | I |
| Platform IO offline Trivy DB feed (Path A weekly signature update bundle: `trivy-db:2` & `trivy-java-db:1` in system Harbor) | **R** | **A** | I |
| Tenant offline Trivy DB mirror (Path B: `${HARBOR_HOST}/security/` `trivy-db:2`, `trivy-java-db:1` & `trivy-checks:1`) | **R** | **A** | I |
| Low-to-high diode transfer, upstream verification & Pattern D re-signing | **R** | **C** | **C** |
| Managed Harbor `HarborInstance` / `autoScan` & immutability rules | **R / A** | **C** | I |
| Standardized GitLab CI/CD supply-chain templates & OIDC role bindings | **R / A** | **C** | **C** |
| Kyverno `v1.13+` Argo CD deployment, HA sizing & webhook exclusions | **R / A** | **C** | I |
| `ClusterPolicy` authoring, `kyverno test` suite & `Audit` → `Enforce` promotion | **R** | **A** | **C** |
| `PolicyException` (`kyverno.io/v2`) & OpenVEX / `.trivyignore.yaml` waiver approval | **C** | **A** | **R** *(requester)* |
| Application Dockerfile hardening, CVE patching & `@sha256:` digest pinning | I | **C** | **R / A** |

### 7.4 Key Architecture Decision Checklist

Confirm and record each decision in your landing-zone ADR before starting Phase 0 rollout:

- [ ] **Signing Custody Pattern**: Confirm **Pattern B** (Vault Transit + GDCag KMS `AEADKey`) for internal builds and **Pattern D** (quarantine re-scan + re-sign bridge) for low-to-high imports (or document justification for Pattern A/C).
- [ ] **OCI Attachment Mode**: Standardize on tag-based `.sig`/`.att` fallback (recommended baseline) vs. OCI 1.1 `referrers` API after validating Harbor version and mirroring tooling compatibility.
- [ ] **Vulnerability Threshold & Freshness SLA**: Confirm the `CRITICAL == 0` blocking threshold (and whether `HIGH` stays advisory initially), default `168h` (7-day) `maxAge`, and maximum waiver TTL (for example, 30 days). On a weekly DB sync, raise `maxAge` to 8 to 9 days total (for example, `192h` to `216h`) for a transfer and rebuild buffer, or sync more frequently.
- [ ] **SBOM Format**: Confirm **CycloneDX JSON** as the mandatory container image attestation format and **SPDX 2.3 JSON** retention for upstream `gdc-iac-org` releases.
- [ ] **Digest Pinning vs. Argo CD Mutation**: Confirm `mutateDigest: false` with Git-pinned `@sha256:` digests (recommended) vs. `mutateDigest: true` paired with Argo CD `ignoreDifferences`.
- [ ] **Webhook Exclusion & `failurePolicy` Plan**: Lock the exact excluded platform namespace list in `kyverno-values-airgap.yaml`, verify HA replica counts (`3` admission, `2` each for background/reports/cleanup), and approve the break-glass recovery runbook.
- [ ] **Offline DB Refresh Cadence**: Confirm Path A IO weekly signature updates (plus ad hoc urgent updates) and the Path B tenant ORAS mirror cadence for `${HARBOR_HOST}/security/{trivy-db:2,trivy-java-db:1,trivy-checks:1}` (weekly matching the GDCag baseline, or faster per tenant SLA). Set monitoring alert thresholds aligned to that cadence and `maxAge`, plus the ad hoc urgent-update procedure.
- [ ] **Exception Namespace & RBAC**: Restrict `PolicyException` (`kyverno.io/v2`) writes strictly to namespace `kyverno` (via `features.policyExceptions.namespace`, InfoSec-approved GitOps PRs only), attach `cleanup.kyverno.io/ttl` + `policy.gdc.goog/{ticket,approver,expires-on}` annotations, grant `cleanupController` `get/list/watch/delete` RBAC on `policyexceptions.kyverno.io`, and optionally add a `time_now_utc()` admission condition + companion `ClusterCleanupPolicy`.
