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

Operating Kubernetes workloads inside a disconnected GDCag organization (`org-12345`, `zone1`) exposes four primary container supply-chain failure modes that network perimeter controls alone cannot stop:

1. **Mutable Tag Hijacking & Silent Drift**: A manifest referencing `harbor001-iac-root.org-12345.zone1.google.gdch.test/apps/api:1.4.0` or `:latest` relies on a mutable registry pointer. If a compromised CI robot account, misconfigured mirror job, or operator overwrites that tag, newly scheduled Pods silently pull altered layers during an HPA scale-out or node drain with zero Git commit history.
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
> **Tooling Lifecycle & Version Currency:** The bundled manifests in `policy/kyverno/` pin **Kyverno `v1.13.x`** (tested against `v1.13.6` / Helm chart `3.3.9`, final `v1.13` patch; latest upstream stable as of late 2026 is **`v1.20.0`** / chart `3.10.0`). Because upstream community patches apply only to the latest minor release line—and Kyverno `v1.14+` transitions toward CEL-based `ValidatingPolicy` / `ImageValidatingPolicy`—plan periodic upgrades aligned with your GDCag Kubernetes minor version. Likewise, `GoogleContainerTools/kaniko` was archived on `2025-06-03`; prefer rootless **Buildah** or **BuildKit** (or a maintained Kaniko fork) for new CI pipelines, mirror `registry.k8s.io/kubectl` rather than legacy Bitnami kubectl tags for Helm hooks, and review Cosign `v3` bundle-format changes (`--new-bundle-format`) before upgrading past `v2.4.x`.

Locked baseline thresholds across the stack are: **`CRITICAL == 0`** vulnerability gate, **`168h` (7 days)** maximum attestation age (`maxAge`), and **CycloneDX JSON** as the primary container SBOM format (**SPDX 2.3 JSON** supported for upstream Helm charts and macro releases).

| Layer | Existing `gdc-iac-org` Asset | Current Capability | Gap Closed by This Architecture |
| :--- | :--- | :--- | :--- |
| **Registry & Auto-Scan** | [`harborinstance.yaml`](../../charts/gdc-harbors/templates/harborinstance.yaml) & [`harborinstanceproject.yaml`](../../charts/gdc-harbors/templates/harborinstanceproject.yaml) | Provisions `artifactregistry.gdc.goog/v1` `HarborInstance` and `HarborInstanceProject` with configurable `spec.autoScan`. | Adds immutable tag rules, offline Trivy DB lifecycle, OCI `.sig`/`.att` retention, and admission-time verification. |
| **KMS & Secret Custody** | [GitLab & Vault KMS Guide](../operations/gitlab_vault_kms_installation_guide.md) & [Pattern 11](../implementation-guides/Solution-Reference-Implementation-Pattern-11-Resilient-Secret-Management-Vault.md) | Deploys GitLab `17.11.7` OIDC (`auth/jwt`) and Vault `1.15.0` auto-unsealed by GDCag KMS `AEADKey` (`AES_256_GCM`) via `gdc-kms-bridge`. | Extends Vault with a non-exportable `transit/` ECDSA P-256 signing engine (`hashivault://cosign-signing-key`) for Cosign. |
| **Org-Level Policies** | [`charts/gdc-org-policies/templates/org-policy.yaml`](../../charts/gdc-org-policies/templates/org-policy.yaml) | Deploys OPA Gatekeeper `GDCHRestrictedService` constraints restricting REST verbs on GDC managed service APIs. | Complements admin-cluster API restrictions with user-cluster Pod, registry, signature, and attestation admission controls. |
| **Shift-Left CI Checks** | [`policy/security.rego`](../../policy/security.rego), [`scripts/test-charts.sh`](../../scripts/test-charts.sh) & [`.github/workflows/lint.yaml`](../../.github/workflows/lint.yaml) | Runs `helm lint`, `helm unittest`, `kubeconform`, and `conftest` (denying `0.0.0.0/0` in `ProjectNetworkPolicy`). | Adds `kyverno test` offline policy assertions, `trivy config` / `trivy image`, SBOM generation, and Cosign signing/attestation. |
| **Upstream Release & SBOM** | [`.github/workflows/release.yml`](../../.github/workflows/release.yml) & [`RELEASE_STRATEGY.md`](../../RELEASE_STRATEGY.md) | Signs OCI charts on `ghcr.io` by digest with keyless Cosign (`id-token: write`, currently non-blocking on failure); publishes macro `.tar.gz`, `SHA256SUMS`, and an **unsigned** SPDX 2.3 SBOM release asset (`gdc-iac-sbom.spdx.json`). | Defines high-side offline verification, diode transfer, re-scanning, and internal Vault Transit re-signing (Pattern D). |
| **Air-Gap Mirroring** | [`tools/mirror-images/README.md`](../../tools/mirror-images/README.md) & [`gdc_airgap_guide.md`](../operations/gdc_airgap_guide.md) | Two-stage pull/save → `SHA256SUMS` diode transfer → load/push mirroring into Managed Harbor. | Adds digest- and referrer-preserving transfer (`cosign`/`skopeo`/`oras`) plus high-side quarantine-scan & re-signing script [`airgap-mirror-and-resign.sh`](../../policy/kyverno/ci/airgap-mirror-and-resign.sh). |
| **GitOps Delivery** | [`foundations-argo/README.md`](../../foundations-argo/README.md) | Multi-wave Argo CD `3 + 2N` foundation architecture orchestrating Global, Zonal, and User Cluster workloads (integer sync waves `0`–`5`). | Adds air-gapped Kyverno controller & policy pack `Application` sync in dedicated integer waves prior to application workload delivery. |
| **Runtime Pod Guardrails** | [`secret_injection_patterns.md`](./secret_injection_patterns.md) & [`policy/kyverno/`](../../policy/kyverno/README.md) | Documents `0400 ro tmpfs` mounts, avoiding `subPath`, limiting `envFrom`, and Pod Security `restricted`. | Enforces those written standards automatically at admission via executable `ClusterPolicy` manifests and unit tests. |

---

## 2. Container Signing & Key Custody in Disconnected Environments

![Container Image Signing and Key Custody Patterns A–D on GDCag](./images/supply_chain_signing_patterns.png)

### 2.1 Digest Binding, OCI Metadata Storage & Why Public Keyless Fails Offline

Three registry and cryptographic mechanics govern every container signing design on GDCag:

1. **Always Sign and Verify Immutable `@sha256:` Digests—Never Tags**: An OCI tag (`v1.4.2`, `latest`) is a mutable key-value entry pointing to a manifest JSON blob. An OCI digest (`sha256:9f86d08...`) is the cryptographic SHA-256 hash of that manifest (which transitively hashes the image config and every compressed layer diff). Signing a tag only resolves it at signing time; if the manifest still deploys by tag without digest pinning, an attacker or concurrent pipeline can redirect the tag post-signature. Both CI signing (`cosign sign <repo>@sha256:<digest>`) and Kubernetes admission (`disallow-mutable-tags`—with its optional `require-image-digest-prod` rule enabled for production—paired with `verify-image-signature`) should bind strictly to immutable digests.
2. **OCI 1.1 `referrers` API vs. Tag-Based Fallback Storage (`.sig` / `.att` / `.sbom`)**: Cosign stores signatures and in-toto DSSE attestations directly inside Managed Harbor alongside the subject image using one of two layouts:
   - **Tag-Based Fallback (Universal Default across Cosign v2 & Harbor 2.x)**: Attaches sibling OCI manifests named by replacing `:` with `-` in the digest—`sha256-<hex>.sig` (signature), `sha256-<hex>.att` (DSSE attestation envelope for Trivy vulnerability report or SBOM), and `sha256-<hex>.sbom` (legacy blob). Works reliably on every GDCag Managed Harbor version without special registry feature flags.
   - **OCI 1.1 `referrers` API (`--registry-referrers-mode=oci-1-1`)**: Uses the `subject` field inside the OCI image manifest so `GET /v2/<name>/referrers/<digest>` returns an artifact index with zero extra visible tags in the Harbor UI. Adopt OCI 1.1 referrers only after confirming both the target Managed Harbor release and all mirroring tools (`cosign`, `oras`, `skopeo`) preserve `subject` indexes across the diode; otherwise retain tag-based fallback so Kyverno and Harbor garbage collection behave predictably.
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
> **Cryptographic Layer Separation (GDCag KMS vs. Vault Transit):** GDCag KMS (`kms.org-12345.zone1.google.gdch.test`) hosts a **symmetric** `kms.gdc.goog/v1` `AEADKey` (`AES_256_GCM`, `namespaces/iac-root/aeadKeys/vault-unseal-key`) accessed via the zero-dependency **`gdc-kms-bridge`** native sidecar ([§5.1](../operations/gitlab_vault_kms_installation_guide.md#51-how-the-gdc-kms-bridge-sidecar-bridges-vault-seal-gcpckms-to-gdcag-kms)). That `AEADKey` **auto-unseals and wraps Vault's master barrier key** at rest. **Vault Transit** (`transit/`) then executes **asymmetric ECDSA P-256 (`ecdsa-p256`)** container signing internally inside Vault's encrypted memory boundary. Because the Transit key is created with `exportable=false` and `allow_plaintext_backup=false`, private key material never leaves Vault—Cosign invokes `POST /v1/transit/sign/cosign-signing-key` over TLS using the short-lived GitLab OIDC Vault token. *(TLS prerequisite: the base [`gitlab_vault_kms_installation_guide.md`](../operations/gitlab_vault_kms_installation_guide.md) configures Vault with `tls_disable = 1` over `http://vault.vault.svc.cluster.local:8200`; enable Vault TLS—or strict Istio mTLS—before enforcing `https://` and `VAULT_CACERT` in production pipelines.)*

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

CI/CD signing command (with `VAULT_ADDR` and ephemeral OIDC-exchanged `VAULT_TOKEN`):

```bash
cosign sign --yes \
  --key hashivault://cosign-signing-key \
  --tlog-upload=false \
  "harbor001-iac-root.org-12345.zone1.google.gdch.test/apps/sample-api@sha256:<digest>"
```

#### Pattern C: Self-Hosted Private Sigstore (Fulcio + Rekor + TSA)
For large sovereign organizations requiring an internal append-only transparency log and zero long-lived signing keys, the Sigstore `scaffold` Helm chart stack can be mirrored onto a dedicated management cluster (`fulcio`, `rekor`, `trillian`, `ctlog`, and `timestamp-authority`). GitLab CI's RS256 OIDC `id_tokens` (`https://gitlab.org-12345.zone1.google.gdch.test`) act as the identity issuer to private Fulcio, which mints a short-lived X.509 certificate binding `subject` (`https://gitlab.org-12345.zone1.google.gdch.test/group/repo//.gitlab-ci.yml@refs/heads/main`) and `issuer`. Kyverno is configured with the private TUF root / Rekor URL and `keyless:` subject regexes instead of static PEM blocks. Evaluate this overhead carefully: Pattern C introduces stateful Trillian database backup/HA and TUF root-key ceremonies that most single-organization GDCag landing zones do not need when Pattern B already provides per-signature Vault audit logs bound to GitLab OIDC claims.

#### Pattern D: Low-to-High Air-Gap Diode Re-Signing Bridge *(vs. Upstream Connected Keyless)*
In this repository's upstream internet-connected release workflow ([`.github/workflows/release.yml`](../../.github/workflows/release.yml#L46-L130)), the `publish-charts` job runs with `id-token: write` and signs every new OCI Helm chart digest on `ghcr.io` using **public keyless Sigstore** (`cosign sign --yes "ghcr.io/${GH_REPO}/charts/${chart_name}@${digest}"`; note lines `127–128` currently treat keyless signing errors as non-blocking via `|| echo "::warning::..."`), while `macro-release` bundles charts, policies, and scripts into `gdc-iac-airgap-vX.Y.Z.tar.gz` alongside `SHA256SUMS` and an **unsigned SPDX 2.3 SBOM release asset** (`gdc-iac-sbom.spdx.json` generated by `anchore/sbom-action` in [lines `234–260`](../../.github/workflows/release.yml#L234-L260), not a signed Cosign attestation).

Because a disconnected GDCag cluster cannot contact public Fulcio/Rekor to validate GitHub's keyless signature at Pod admission time, **Pattern D terminates upstream trust at the air-gap boundary and re-establishes internal trust**:

1. **Low-Side Verification**: On the connected staging host, verify upstream Cosign keyless signatures (matching expected `--certificate-identity-regexp` and `--certificate-oidc-issuer`) and bundle `SHA256SUMS` *before* staging the transfer archive.
2. **Diode Transfer**: Move the verified OCI archive, upstream provenance record, `SHA256SUMS`, and offline Trivy DB bundle across the approved one-way diode or scanned removable media.
3. **High-Side Gate & Re-Sign**: On the high-side ingestion bastion/pipeline, verify `SHA256SUMS`, push images into a **quarantine/staging Harbor project** (`harbor001-iac-root.org-12345.zone1.google.gdch.test/staging/`), execute an offline Trivy scan (`CRITICAL == 0`), generate a high-side CycloneDX SBOM, and **only after every check passes** copy to the trusted release project and re-sign with **Pattern B** (`hashivault://cosign-signing-key`).

> [!WARNING]
> **Never deploy a "blind re-signer."** Automatically re-signing any tarball dropped on the high side turns Pattern D into a signature-laundering vulnerability ("garbage in, trusted signature out"). Separate the quarantine Harbor project from the Kyverno-trusted production project, enforce `CRITICAL == 0` re-scanning prior to promotion, and embed the upstream source digest and low-side verification metadata as Cosign annotations (`-a upstream-ref=... -a low-side-verified-by=...`).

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
| **Layer 1: CI/CD Build & Attestation** | GitLab Runner job pod (`prd-iac` cluster) | Every MR & release tag (synchronous to pipeline, *not* cluster admission) | Rootless build + `trivy config` + `trivy image` + `cosign attest` | **Fail pipeline on `CRITICAL > 0`**; emit signed CycloneDX SBOM & in-toto vuln attestation to Harbor. |
| **Layer 2: Managed Harbor Registry** | GDCag Managed Harbor (`harbor001-iac-root...`) | On push (`spec.autoScan: true`) + scheduled daily/weekly re-scan | Harbor built-in Trivy adapter + tag immutability + retention rules | Mark vulnerable artifacts in UI/API; optionally enable Harbor deployment-security block on `Critical`. |
| **Layer 3: Continuous In-Cluster & Re-Attestation** | Workload User Clusters + scheduled CI cron | Continuous watch + periodic refresh inside `168h` (`7d`) window | Trivy Operator (`VulnerabilityReport`) + scheduled CI re-scan/re-attest | Alert SOC/AO on newly disclosed zero-days affecting already-running digests; expire stale attestations at `168h`. |

- **Layer 1 Mechanics (Rootless Multi-Stage Build + Attestation)**: Build images with a rootless builder (**Buildah** or rootless **BuildKit** preferred for new pipelines; Kaniko is shown in the legacy template note, as upstream `GoogleContainerTools/kaniko` was archived on `2025-06-03`) rather than privileged Docker-in-Docker. Run `trivy config` and `trivy fs --scanners secret,misconfig` with `--checks-bundle-repository <harbor>/security/trivy-checks:1` (or `--skip-check-update` with pre-cached checks) against Dockerfiles and rendered Helm templates to prevent egress calls to `ghcr.io` while catching root `USER`, secrets, or overly permissive security contexts before pushing bytes. Scan both **intermediate frontend/builder stages** (preventing build-time vulnerabilities like the `vite` / `node:18-alpine` findings in §1.2) and the **final runtime image** by immutable digest using offline flags (`--offline-scan --skip-db-update --skip-java-db-update --severity CRITICAL --exit-code 1`). On pass, generate a **CycloneDX JSON SBOM** (`trivy image --format cyclonedx`) and a Cosign vulnerability predicate (`trivy image --format cosign-vuln`), then attach both as signed in-toto DSSE attestations (`--tlog-upload=false --replace=true --key hashivault://cosign-signing-key`): `--type vuln` (`https://cosign.sigstore.dev/attestation/vuln/v1`) and `--type cyclonedx` (`https://cyclonedx.org/bom`).
- **Layer 2 Mechanics (Managed Harbor `spec.autoScan` & Immutability)**: Enable `autoscan: true` in `charts/gdc-harbors` so every rendered `HarborInstanceProject` ([`harborinstanceproject.yaml`](../../charts/gdc-harbors/templates/harborinstanceproject.yaml#L24-L25)) activates `spec.autoScan: true` on push. Pair `autoScan` with Harbor **Tag Immutability** rules (matching `**` on release repositories such as `apps/*` and `platform/*`, excluding only `*.sig`/`*.att` if tags are re-written during re-attestation) and **Retention Policies** that explicitly exclude `.sig`, `.att`, and `.sbom` tag patterns from aggressive pruning.
  - *GDC `1.16` GitOps Note*: As documented in [`foundations-argo/README.md`](../../foundations-argo/README.md#L28), `artifactregistry.gdc.goog/HarborInstanceProject` omits the `list` verb on built-in `harbor-instance-admin` / `harbor-project-creator` roles under Zero Breakglass. Provision `HarborInstance` via Argo CD GitOps and configure `HarborInstanceProject` / tag immutability via imperative `gdcloud harbor` + Harbor API/UI automation with audited drift checks until `list` RBAC is granted.
- **Layer 3 Mechanics (Continuous In-Cluster Drift & Freshness Decay)**: A passing CI scan proves only that an image had `CRITICAL == 0` *under the CVE database available on build day*. When a new zero-day lands in the refreshed offline Trivy DB, Layer 3 detects impact across already-running workloads via in-cluster **Trivy Operator** `VulnerabilityReport` CRDs (exported to GDCag Prometheus/alerting) and stops *new* rollouts of stale images via Kyverno's **`168h` (7-day) attestation freshness rule** in [`verify-vuln-attestation.yaml`](../../policy/kyverno/supply-chain/verify-vuln-attestation.yaml). Scheduled weekly GitLab CI re-scan jobs re-evaluate active production digests against the latest offline Trivy DB and issue fresh signed attestations **only if `CRITICAL == 0` still holds**—automatically pausing scale-ups or re-deployments of newly vulnerable images until patched or waived.

> [!WARNING]
> **Never place a live vulnerability scanner in the synchronous Kubernetes admission webhook path.** Calling a scanner inline during `Pod` `CREATE` requires pulling and unpacking multi-hundred-MB (or multi-GB AI/ML) container layers inside the webhook call, taking `5–60+` seconds—exceeding `kube-apiserver`'s webhook timeout (`10–30s`), triggering cascading `FailedCreate` storms during node drains and HPA scale-outs, and creating a massive CPU/disk DoS vector. Always execute scanning **asynchronously in CI/Harbor** and restrict the synchronous Kyverno admission webhook to **millisecond cryptographic verification** of signed, `< 168h`-old attestations.

### 3.2 Offline Trivy Vulnerability DB & Java DB Lifecycle

Trivy requires two OCI-distributed databases in air-gapped environments: the core OS/language vulnerability DB (`ghcr.io/aquasecurity/trivy-db:2`) and, for any image containing JAR/WAR/EAR archives (such as Kafka or Keycloak), the Java index DB (`ghcr.io/aquasecurity/trivy-java-db:1`). Optional IaC checks bundle `ghcr.io/aquasecurity/trivy-checks:1`.

```bash
# Low side (internet-connected staging host): pull OCI DB bundles into an offline layout
oras cp --to-oci-layout ghcr.io/aquasecurity/trivy-db:2 ./trivy-offline/trivy-db:2
oras cp --to-oci-layout ghcr.io/aquasecurity/trivy-java-db:1 ./trivy-offline/trivy-java-db:1
oras cp --to-oci-layout ghcr.io/aquasecurity/trivy-checks:1 ./trivy-offline/trivy-checks:1
tar -czf trivy-dbs-$(date -u +%Y%m%d).tar.gz ./trivy-offline
sha256sum trivy-dbs-$(date -u +%Y%m%d).tar.gz > trivy-dbs-$(date -u +%Y%m%d).tar.gz.sha256

# High side (after diode transfer & sha256sum -c): publish to Managed Harbor
# Note: 'oras cp' uses '--to-ca-file' (not '--ca-file') and omits any 'oci://' prefix.
HARBOR_SEC="harbor001-iac-root.org-12345.zone1.google.gdch.test/security"
CA_BUNDLE="/path/to/gdc-internal-ca.pem"
oras cp --to-ca-file "${CA_BUNDLE}" --from-oci-layout ./trivy-offline/trivy-db:2 "${HARBOR_SEC}/trivy-db:2"
oras cp --to-ca-file "${CA_BUNDLE}" --from-oci-layout ./trivy-offline/trivy-java-db:1 "${HARBOR_SEC}/trivy-java-db:1"
oras cp --to-ca-file "${CA_BUNDLE}" --from-oci-layout ./trivy-offline/trivy-checks:1 "${HARBOR_SEC}/trivy-checks:1"
```

GitLab CI runners and in-cluster Trivy Operator pull solely from `--db-repository ${HARBOR_SEC}/trivy-db:2`, `--java-db-repository ${HARBOR_SEC}/trivy-java-db:1`, and (for `trivy config` / `trivy fs`) `--checks-bundle-repository ${HARBOR_SEC}/trivy-checks:1` (paired with `--skip-db-update` / `--skip-java-db-update` / `--skip-check-update` when using a pre-baked or PVC-cached copy).

| Freshness State | DB Age Since Upstream Build | Operational Action & Alignment with `168h` Attestation `maxAge` |
| :--- | :--- | :--- |
| **Target (Healthy)** | `0–48h` | Automated daily or every-other-day low-to-high diode transfer refreshes Harbor `security/trivy-db:2` and triggers Managed Harbor DB sync. |
| **Warning (Degraded)** | `48–120h` (`2–5d`) | Prometheus alert to Platform (`IO`) & InfoSec to investigate blocked diode batch; pipelines continue operating normally. |
| **Critical SLA Breach** | `> 168h` (`> 7d`) | Exceeds the `168h` attestation freshness envelope; InfoSec incident ticket opened and high-side promotion reviews flagged as stale-DB pending refresh. |
| **Emergency Zero-Day Drop** | Out-of-band (`< 4h`) | Expedited diode transfer triggered on CISA KEV / vendor `CVSS >= 9.0` advisory, immediately followed by Layer 2 Harbor + Layer 3 cluster re-scan. |

### 3.3 SBOM Formats, VEX & Vulnerability Waiver Governance

- **Standardized SBOM Format (CycloneDX Primary, SPDX 2.3 Interop)**:
  - **Container Images (Primary)**: Generate **CycloneDX JSON** (`application/vnd.cyclonedx+json`, Cosign shorthand `--type cyclonedx`, full in-toto predicate URI `https://cyclonedx.org/bom`) during every CI build and diode ingestion, attested by digest alongside the image. CycloneDX offers compact dependency graphs, native VEX embedding, and clean Trivy/Kyverno integration. *(Caveat: for minimal `FROM scratch` single-static-binary images where Trivy emits zero OS/library entries in `components[]`, grant a scoped `PolicyException` or relax the `components | length(@) > 0` check in [`verify-sbom-attestation.yaml`](../../policy/kyverno/supply-chain/verify-sbom-attestation.yaml) to `>= 0` while requiring `metadata.component.name != ""`.)*
  - **Upstream Charts & Release Bundles (Supported)**: Upstream `gdc-iac-org` macro releases publish **SPDX 2.3 JSON** (`gdc-iac-sbom.spdx.json` via `anchore/sbom-action` in [`.github/workflows/release.yml`](../../.github/workflows/release.yml#L234-L260)) as an **unsigned release asset** alongside `SHA256SUMS` (not a signed Cosign attestation). Retain SPDX 2.3 alongside transferred bundles for compliance auditing and upstream provenance mapping.
- **VEX & Time-Bound Vulnerability Waivers (Never Disable the Gate)**: When an upstream Critical CVE has **no vendor patch** or the vulnerable code path is unreachable in the deployed container (for example, an unpatched transitive package while migrating libraries), do *not* switch CI scans to `allow_failure: true`. Instead, commit an **OpenVEX** document (`trivy image --vex openvex.json`) or structured `.trivyignore.yaml` entry in the workload's Git repository containing:
  1. Exact `CVE-YYYY-NNNNN` identifier and affected package PURL / image digest.
  2. Status & justification (`not_affected` with `vulnerable_code_not_in_execute_path`, or `affected` with compensating control).
  3. **Hard expiry date** (`expired_at`, maximum `30` days for Critical findings) and tracking ticket ID.
  4. **CODEOWNERS approval from InfoSec** required to merge any change to `openvex.json` or `.trivyignore.yaml`, ensuring Trivy automatically re-fails the pipeline once the waiver expires.

---

## 4. Policy-as-Code Landscape & Kyverno Admission Architecture

![Policy-as-Code Engine Landscape and Defense-in-Depth Layers on GDCag](./images/supply_chain_policy_landscape.png)

### 4.1 Policy Engine Comparison Matrix

Rather than replacing existing repository tools, GDCag layers **four policy engines** where each excels:

| Dimension | Conftest / OPA (CLI) | OPA Gatekeeper (`GDCHRestrictedService`) | Kyverno (`v1.13+`) *(User Cluster Standard)* | K8s Native `ValidatingAdmissionPolicy` (CEL) |
| :--- | :--- | :--- | :--- | :--- |
| **Execution Phase** | **Shift-left CI/CD & local** (pre-merge static YAML evaluation in `scripts/test-charts.sh`). | **Admission & audit** (built into GDCag Admin Cluster for org policies). | **Admission, background audit & CLI (`kyverno test`)** on GDCag User / Standard Clusters. | **In-process `kube-apiserver` admission** (zero external webhook hop; GA in K8s `1.30+`). |
| **Policy Authoring Language** | Rego (`policy/security.rego`). | Rego inside `ConstraintTemplate` + YAML `Constraint`. | **Declarative Kubernetes YAML** + JMESPath / optional CEL expressions. | **CEL** (Common Expression Language) embedded in native K8s YAML. |
| **Cosign Signature & Attestation Verification** | No (static YAML only; cannot query Harbor OCI registries). | Not native (requires external Ratify webhook + separate operator stack). | **First-class native (`verifyImages`)**: verifies Cosign keys, OCI `.sig`/`.att`, `CRITICAL == 0`, SBOM, and `168h` freshness. | **No** (no outbound network calls or OCI cryptographic verification inside `kube-apiserver`). |
| **Mutate / Generate / Cleanup** | Validate only (`deny` / `warn`). | Validate + limited `Assign`/`AssignMetadata` mutations; no resource generation or TTL cleanup. | **Full suite**: `validate`, `mutate`, `generate` (baseline NetPol/Quota/RBAC), and `ClusterCleanupPolicy`. | Validate only (`MutatingAdmissionPolicy` alpha/emerging; no `generate` or `cleanup`). |
| **GDCag Role & Footprint** | Zero cluster footprint; already active in [`.github/workflows/lint.yaml`](../../.github/workflows/lint.yaml). | Platform-managed via [`charts/gdc-org-policies`](../../charts/gdc-org-policies/templates/org-policy.yaml) (`constraints.gatekeeper.sh/v1beta1`). | Platform-deployed Helm chart in `kyverno` namespace via Argo CD (4 split controllers, HA). | Zero extra pods; lowest latency (`< 1ms`) and immune to webhook outages. |
| **When to Choose** | Pre-merge linting of GDC custom CRDs (`ProjectNetworkPolicy`, Helm templates) before cluster touch. | Organization-wide API restrictions on GDC managed services (`Notebook`, `BackupPlan` `DELETE` protection). | **Primary workload & supply-chain enforcement**: registry allowlists, digest pinning, Cosign/Trivy/SBOM verification, Pod security, secret-mount hygiene, and auto-generated namespace defaults. | Simple, ultra-critical structural invariants that must survive webhook unavailability on clusters running K8s `1.30+`. |

### 4.2 Kyverno Rule Types & Admission Execution Flow

![Kyverno v1.13+ Admission Controller Verification Flow on GDCag](./images/supply_chain_kyverno_admission_flow.png)

Kyverno `v1.13+` operates directly on Kubernetes CRDs with six cohesive capabilities:

1. **`validate`**: Enforces or audits structural Pod/workload invariants (allowed Harbor hosts, immutable `@sha256:` digests, Pod Security Standards `restricted`, secret-mount hygiene). Automatically auto-generates companion rules for `Deployment`, `StatefulSet`, `DaemonSet`, `Job`, and `CronJob` controllers (`pod-policies.kyverno.io/autogen-controllers`).
2. **`mutate`**: Injects defaults or normalizes specs at admission (for example, standard labels, `imagePullPolicy`, or optional tag-to-digest resolution via `mutateDigest`).
3. **`generate`**: Automatically creates and synchronizes companion resources (such as default-deny `NetworkPolicy`, `LimitRange`, or Harbor CA `ConfigMap`) whenever a new application namespace is provisioned.
4. **`verifyImages`**: Performs cryptographic verification of container, initContainer, and ephemeralContainer images against Managed Harbor OCI metadata—validating Cosign signatures (`attestors`), decoding in-toto DSSE attestations (`attestations`), and asserting JMESPath/CEL predicates (`CRITICAL == 0`, CycloneDX predicate present, scan timestamp within `168h`).
5. **Background Scanning & `PolicyReport` (`wgpolicyk8s.io/v1alpha2`)**: The `reportsController` and `backgroundController` continuously re-evaluate existing cluster objects and record non-blocking findings (`pass`, `fail`, `warn`, `skip`) in namespaced `PolicyReport` and cluster-scoped `ClusterPolicyReport` CRDs—providing complete blast-radius visibility before toggling any policy from `Audit` to `Enforce`.
6. **`PolicyException` & `ClusterCleanupPolicy` (`kyverno.io/v2`)**: Decouples narrowly scoped, time-bound, audited exemptions from core `ClusterPolicy` manifests so security teams never weaken cluster-wide rules for one legacy workload, while `cleanupController` automatically deletes expired exemptions.

During a `Pod` `CREATE` or `UPDATE` request, `kube-apiserver` executes webhooks in strict Kubernetes admission phase order: **(1)** Authentication & RBAC → **(2)** `config.webhooks.namespaceSelector` / `config.resourceFilters` check (immediately bypassing the **20 excluded namespaces** such as `kube-system` and `kyverno`) → **(3)** Kyverno **Mutating** webhook (`mutate` rules and `verifyImages` registry resolution / optional `mutateDigest`—note `mutateDigest: true` requires `Enforce` mode in Kyverno `v1.13`) → **(4)** Schema validation → **(5)** Kyverno **Validating** webhook (`validate` rules, `PolicyException` match lookup, and `verifyImages` Cosign signature/attestation enforcement querying Harbor over TLS using the internal CA bundle + cached digest verification results) → **(6)** Decision: **Admit**, **Admit + write `PolicyReport` (`Audit`)**, or **Reject with actionable error (`Enforce`)**.

### 4.3 Reference Policy Catalogue (`policy/kyverno/`)

All executable policies, exception templates, Argo CD manifests, CI/diode scripts, and offline unit tests live in [`policy/kyverno/`](../../policy/kyverno/README.md):

| Artifact / Policy Name | Kind / Type | Default Action | Purpose & Enforcement Scope | Source File |
| :--- | :--- | :--- | :--- | :--- |
| **Pack Overview & Quickstart** | Documentation | — | Layout, prerequisites, rendering, and adoption instructions for the Kyverno pack. | [`policy/kyverno/README.md`](../../policy/kyverno/README.md) |
| **`restrict-image-registries`** | `ClusterPolicy` (`validate`) | **`Enforce`** | Allows images solely from approved internal GDCag Harbor hosts (`harbor.org-12345.zone1.google.gdch.test/*`, `harbor001-iac-root.org-12345.zone1.google.gdch.test/*`). | [`restrict-image-registries.yaml`](../../policy/kyverno/base/restrict-image-registries.yaml) |
| **`disallow-mutable-tags`** | `ClusterPolicy` (`validate`) | **`Enforce`** | Rejects untagged references and `:latest` (`require-image-tag`, `disallow-latest-tag`); includes commented optional `require-image-digest-prod` rule (`Audit` → `Enforce`) to enforce immutable `@sha256:` digest pinning in production namespaces. | [`disallow-mutable-tags.yaml`](../../policy/kyverno/base/disallow-mutable-tags.yaml) |
| **`pod-security-restricted`** | `ClusterPolicy` (`validate`) | **`Enforce`** | Enforces Kubernetes Pod Security Standards (`restricted` profile) + `readOnlyRootFilesystem: true`: non-root & `runAsUser != 0`, `allowPrivilegeEscalation: false`, `capabilities.drop: ["ALL"]`, `seccompProfile`, strict volume allowlist, no `hostPort`/`procMount: Unmasked`/unsafe `sysctls`/privileged/host namespaces. *(Pair with built-in Pod Security Admission `pod-security.kubernetes.io/enforce: restricted` for defense-in-depth.)* | [`pod-security-restricted.yaml`](../../policy/kyverno/base/pod-security-restricted.yaml) |
| **`disallow-secret-subpath`** | `ClusterPolicy` (`validate`) | **`Enforce`** | Blocks `volumeMounts[].subPath` and `subPathExpr` on direct and `projected` Kubernetes `Secret` volumes across `containers`, `initContainers`, and `ephemeralContainers` so kubelet's atomic `..data` symlink swap keeps rotating secrets live. | [`disallow-secret-subpath.yaml`](../../policy/kyverno/base/disallow-secret-subpath.yaml) |
| **`audit-secret-envfrom`** | `ClusterPolicy` (`validate`) | **`Audit`** | Two rules flagging `envFrom[].secretRef` (`audit-secret-envfrom`) and `env[].valueFrom.secretKeyRef` (`audit-secret-env-keyref`) in `PolicyReport` without breaking legacy COTS containers. | [`audit-secret-envfrom.yaml`](../../policy/kyverno/base/audit-secret-envfrom.yaml) |
| **`verify-image-signature`** | `ClusterPolicy` (`verifyImages`) | **`Audit`** → `Enforce` | Verifies Cosign ECDSA P-256 signature (Vault Transit public key) offline (`ignoreTlog: true`, `ignoreSCT: true`, `mutateDigest: false` while in `Audit`) for **both** internal Harbor hosts (`harbor001-iac-root.../*` and `harbor.org-12345.../*`). | [`verify-image-signature.yaml`](../../policy/kyverno/supply-chain/verify-image-signature.yaml) |
| **`verify-vuln-attestation`** | `ClusterPolicy` (`verifyImages`) | **`Audit`** → `Enforce` | Verifies signed Trivy in-toto vulnerability attestation (`https://cosign.sigstore.dev/attestation/vuln/v1`) across **both** internal Harbor hosts asserting **`CRITICAL == 0`** and scan freshness **`<= 168h` (7 days)**. | [`verify-vuln-attestation.yaml`](../../policy/kyverno/supply-chain/verify-vuln-attestation.yaml) |
| **`verify-sbom-attestation`** | `ClusterPolicy` (`verifyImages`) | **`Audit`** → `Enforce` | Verifies signed **CycloneDX JSON** (`https://cyclonedx.org/bom`) SBOM attestation across **both** internal Harbor hosts before scheduling. | [`verify-sbom-attestation.yaml`](../../policy/kyverno/supply-chain/verify-sbom-attestation.yaml) |
| **`allow-dev-workspace-exceptions`** | `PolicyException` (`kyverno.io/v2`) | Scoped Exempt | Time-bound exception in namespace `kyverno` scoping `p13-gdc-dev` dev workspace pods via `cleanup.kyverno.io/ttl` label, `policy.gdc.goog/{ticket,approver,expires-on}` annotations, and commented companion `ClusterCleanupPolicy` (`background: false`). | [`policy-exception-example.yaml`](../../policy/kyverno/exceptions/policy-exception-example.yaml) |
| **Kyverno Air-Gap Helm Values** | Helm Values | Config | HA split-controller sizing, PDBs, Harbor image overrides (incl. hooks & Helm test image), `global.caCertificates.*` CA mount, `config.resourceFilters` & `config.webhooks.namespaceSelector` (20 excluded namespaces), `features.policyExceptions`, `cleanupController` RBAC, and `features.registryClient.credentialHelpers: []`. | [`kyverno-values-airgap.yaml`](../../policy/kyverno/argocd/kyverno-values-airgap.yaml) |
| **Argo CD `Application`** | `Application` (`argoproj.io/v1alpha1`) | GitOps | Multi-source `Application` deploying Kyverno `v1.13.x` from `harbor001-iac-root.org-12345.zone1.google.gdch.test/platform-charts` (`chart: kyverno`, no `oci://` scheme) with `CreateNamespace=true`, `ServerSideApply=true`, `RespectIgnoreDifferences=true`, and commented `ignoreDifferences` guidance. | [`kyverno-application.yaml`](../../policy/kyverno/argocd/kyverno-application.yaml) |
| **GitLab CI Supply-Chain Pipeline** | `.gitlab-ci.yml` | CI Template | End-to-end build, offline Trivy scan (`CRITICAL == 0`, mirrored `trivy-db:2`, `trivy-java-db:1`, `trivy-checks:1`), CycloneDX SBOM, GitLab OIDC → Vault Transit Cosign sign & attest pipeline. | [`gitlab-ci-supply-chain.yml`](../../policy/kyverno/ci/gitlab-ci-supply-chain.yml) |
| **Air-Gap Mirror & Re-Sign Script** | Bash Script | Automation | Two-mode (`--mode low-side\|high-side`) Pattern D workflow: verify upstream sigs & `SHA256SUMS`, load into quarantine `staging/` project, offline Trivy re-scan, verify digest via `oras resolve`, promote to trusted project, and Vault Transit re-sign/attest. | [`airgap-mirror-and-resign.sh`](../../policy/kyverno/ci/airgap-mirror-and-resign.sh) |
| **Kyverno Unit Test Suite** | `cli.kyverno.io/v1alpha1` `Test` | Shift-Left | Declarative pass/fail/skip test assertions covering all `base/` policies (`<namespace>/<name>` resource format) and sample compliant/non-compliant Pod, Deployment, `initContainer`, and `ephemeralContainer` manifests. | [`kyverno-test.yaml`](../../policy/kyverno/tests/kyverno-test.yaml) |
| **Offline Policy Test Runner** | Bash Script | CI Runner | Runs `kyverno test` completely offline alongside existing repository checks in `scripts/test-charts.sh`. | [`test-policies.sh`](../../policy/kyverno/tests/test-policies.sh) |

The illustrative excerpt below demonstrates the air-gapped `verifyImages` structure (see the authoritative full manifests in [`verify-image-signature.yaml`](../../policy/kyverno/supply-chain/verify-image-signature.yaml) and [`verify-vuln-attestation.yaml`](../../policy/kyverno/supply-chain/verify-vuln-attestation.yaml)):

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
            - "harbor001-iac-root.org-12345.zone1.google.gdch.test/*"
            - "harbor.org-12345.zone1.google.gdch.test/*"
          verifyDigest: true
          mutateDigest: false             # MUST be false while in Audit (Kyverno v1.13); flip to true only in Enforce if tags are not pinned in Git
          required: true
          attestors:
            - count: 1                    # Supports zero-downtime rotation by listing v1 + v2 PEM public keys
              entries:
                - keys:
                    publicKeys: |-
                      -----BEGIN PUBLIC KEY-----
                      <VAULT_TRANSIT_ECDSA_P256_PUBLIC_KEY>
                      -----END PUBLIC KEY-----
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
                          -----BEGIN PUBLIC KEY-----
                          <VAULT_TRANSIT_ECDSA_P256_PUBLIC_KEY>
                          -----END PUBLIC KEY-----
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
                      value: 168h         # 7-day attestation freshness window
```

### 4.4 Enforcing Secret Injection Guidelines (`secret_injection_patterns.md` Tie-In)

Documentation alone cannot stop drift in pull requests. Three base policies in `policy/kyverno/base/` convert the runtime credential-delivery architecture in [`secret_injection_patterns.md` §1.2–§1.3](./secret_injection_patterns.md#13-why-volume-mounts-vs-environment-variables-for-rotating-secrets) into automated Kubernetes guardrails:

- **`disallow-secret-subpath` (`Enforce`)** → enforces [§1.3.4 *Avoid `volumeMounts[].subPath`*](./secret_injection_patterns.md#4-avoid-volumemountssubpath): When a container mounts a single `Secret` key via `subPath`, `kubelet` bind-mounts the initial file inode instead of the parent directory carrying the `..data` symlink—permanently breaking live rotation for ESO (Pattern D) and SOPS (Pattern E). This policy rejects any Pod referencing a `volumes[].secret` name inside a `volumeMounts[]` entry that specifies `subPath` (or `subPathExpr`), requiring directory mounts (`mountPath: /etc/secrets/<app>`, `readOnly: true`, `defaultMode: 0400`).
- **`audit-secret-envfrom` (`Audit`)** → enforces [§1.3.2 *Passive Exfiltration*](./secret_injection_patterns.md#2-passive-exfiltration) and [§1.3.5 *Environment Variables Fallback*](./secret_injection_patterns.md#5-environment-variables-fallback): Contains two rules—`audit-secret-envfrom` (wholesale `envFrom[].secretRef`) and `audit-secret-env-keyref` (`env[].valueFrom.secretKeyRef`)—because injecting Secret keys as environment variables pins frozen credentials into `/proc/<PID>/environ`, propagates them across `fork()`/`exec()` child processes, and risks accidental leakage in crash dumps or `pods/log`. Keeping this policy in **`Audit`** surfaces every occurrence in `PolicyReport` so teams migrate to `0400 ro tmpfs` directory mounts (or `*_FILE` hooks) without breaking unmodified COTS Helm charts that strictly require environment variables.
- **`pod-security-restricted` (`Enforce`)** → reinforces [§1.3.3 *Actionable GDCag Defense-in-Depth Controls*](./secret_injection_patterns.md#3-interactive-secret-exfiltration): Dropping `ALL` Linux capabilities strips `CAP_SYS_PTRACE`, blocking cross-process `/proc/1/mem` heap inspection against in-memory Vault SDK workloads (Pattern B), while `runAsNonRoot: true`, `readOnlyRootFilesystem: true`, and `allowPrivilegeEscalation: false` minimize post-compromise blast radius across all five secret patterns.

---

## 5. End-to-End CI/CD, Diode Transfer & GitOps Integration

### 5.1 GitLab CI/CD OIDC Build, Scan & Sign Pipeline

The reference template in [`policy/kyverno/ci/gitlab-ci-supply-chain.yml`](../../policy/kyverno/ci/gitlab-ci-supply-chain.yml) extends **Pattern C (Secretless GitLab CI/CD OIDC)** from [`secret_injection_patterns.md` §3.3](./secret_injection_patterns.md#33-pattern-c-secretless-cicd-pipelines) with **Pattern B (Vault Transit)** signing—eliminating static signing keys and static Vault tokens across every build stage:

1. **Build & Push by Digest (`build`)**: Builds the container rootlessly using pinned base digests and internal dependency mirrors (note: the reference template uses Kaniko syntax; prefer **Buildah** or rootless **BuildKit** for new pipelines because `GoogleContainerTools/kaniko` was archived on `2025-06-03`), pushes to `harbor001-iac-root.org-12345.zone1.google.gdch.test/<project>/<app>:<commit-sha>`, and exports the immutable `IMAGE_DIGEST` (`@sha256:...`) via `dotenv` job artifact so downstream stages never re-resolve a mutable tag.
2. **Offline Config & Vulnerability Gate (`scan`)**: Runs `trivy config` and `trivy fs --scanners secret,misconfig` with `--checks-bundle-repository` / `--skip-check-update` (`harbor001-iac-root.org-12345.zone1.google.gdch.test/security/trivy-checks:1`), and `trivy image --offline-scan --skip-db-update --skip-java-db-update` using the mirrored DB bundles from `harbor001-iac-root.org-12345.zone1.google.gdch.test/security/trivy-db:2` and `trivy-java-db:1`. Produces `trivy-vuln.json` (`--format cosign-vuln` in-toto predicate payload) and `sbom.cdx.json` (`--format cyclonedx` **CycloneDX JSON**), failing the job if **`CRITICAL > 0`** (respecting approved, unexpired `openvex.json` / `.trivyignore.yaml` waivers).
3. **Secretless OIDC → Vault Transit Sign & Attest (`sign-and-attest`)**: Runs **only on protected branches and protected tags** (enforced on *both* GitLab Runner rules—`$CI_COMMIT_REF_PROTECTED == "true"`—and Vault `auth/jwt` `bound_claims: {"ref_protected": "true"}`). Because upstream `cosign` and `kyverno-cli` images are distroless (no shell), run these stages in custom shell-bearing internal CI tooling images mirrored into Harbor, ensure Vault TLS is enabled (see §2.3 Pattern B TLS prerequisite), and revoke the short-lived `VAULT_TOKEN` reliably (persisting via a `chmod 0600` temp file removed in `after_script` or via a `trap ... EXIT` inside `script:`). Exchanges the ephemeral RS256 `VAULT_ID_TOKEN` (`aud: https://vault.org-12345.zone1.google.gdch.test`) at Vault `POST /v1/auth/jwt/login` (`role=cosign-signer-role`), then executes:
   - `cosign sign --yes --key hashivault://cosign-signing-key --tlog-upload=false "${IMAGE_REF}@${IMAGE_DIGEST}"`
   - `cosign attest --yes --replace=true --key hashivault://cosign-signing-key --tlog-upload=false --type vuln --predicate trivy-vuln.json "${IMAGE_REF}@${IMAGE_DIGEST}"`
   - `cosign attest --yes --replace=true --key hashivault://cosign-signing-key --tlog-upload=false --type cyclonedx --predicate sbom.cdx.json "${IMAGE_REF}@${IMAGE_DIGEST}"`
   *(Passing `--replace=true` ensures periodic re-attestations replace stale DSSE layers instead of growing `.att` manifests indefinitely.)*
4. **Local Self-Verification & GitOps Promotion (`promote`)**: Verifies all three artifacts offline using the public PEM (`cosign verify` and `cosign verify-attestation` with `--insecure-ignore-tlog --insecure-ignore-sct`), then opens an automated MR updating the workload's GitOps deployment manifest to the exact `@sha256:` digest.

### 5.2 Low-to-High Air-Gap Diode Transfer & Re-Signing Workflow

For upstream open-source charts, third-party vendor containers, and `gdc-iac-org` releases entering from the internet, combine **Mode 2 (Two-Stage Air-Gapped Mirroring)** in [`tools/mirror-images/README.md`](../../tools/mirror-images/README.md) (and [`docs/operations/gdc_airgap_guide.md`](../operations/gdc_airgap_guide.md)) with [`policy/kyverno/ci/airgap-mirror-and-resign.sh`](../../policy/kyverno/ci/airgap-mirror-and-resign.sh):

| Stage | Environment | Actions & Integrity Controls | Key Output |
| :--- | :--- | :--- | :--- |
| **1. Upstream Verify & Export** | Low-Side Connected Host | Verify upstream keyless Cosign signature (for `ghcr.io/gdc-iac/gdc-iac-org/charts/*`, matching `.github/workflows/release.yml` OIDC identity) or vendor PGP/Cosign key; export via OCI layout (`cosign save` / `skopeo copy --all --preserve-digests` / `oras cp`) or `mirror_images.py --save-dir`; capture upstream `gdc-iac-sbom.spdx.json` release asset and latest `trivy-db:2`, `trivy-java-db:1`, and `trivy-checks:1`. | `bundle.tar.gz`, `images.index`, `upstream-verify.log`, `SHA256SUMS` |
| **2. Cross-Domain Transfer** | Diode / Approved Media | Malware/AV scan + physical/diode transfer under two-person custody log. | Sealed transfer package on high side |
| **3. Quarantine Load & Checksum Verify** | High-Side Ingestion Bastion | Run `sha256sum -c SHA256SUMS` (abort on any mismatch); push `security/trivy-db:2`, `trivy-java-db:1`, and `trivy-checks:1` first (`oras cp --to-ca-file ...`); load images into the **quarantine/staging** Harbor project (`harbor001-iac-root.../staging/`) and verify each resolved digest with `oras resolve --ca-file ...`. | Unpromoted images at verified `@sha256:` digests |
| **4. High-Side Re-Scan & SBOM** | High-Side Ingestion Pipeline | Execute `airgap-mirror-and-resign.sh --mode high-side`: run offline Trivy (`CRITICAL == 0`) inside the quarantine project against the refreshed high-side DB and generate a high-side CycloneDX JSON SBOM for every digest. Hold any failing image in quarantine for InfoSec triage—never promote it to `platform/` or `apps/`. | Verified `trivy-vuln.json` + `sbom.cdx.json` |
| **5. Promote & Re-Sign (Pattern B)** | High-Side Ingestion Pipeline | Copy passing digests from `staging/` → trusted Harbor project (`platform/` or `apps/`) preserving digests (`cosign copy` / `oras cp --from-ca-file ... --to-ca-file ...`), then sign and attach both attestations (`--replace=true`) using `hashivault://cosign-signing-key` (`--tlog-upload=false`) with upstream provenance annotations. | Admission-ready image + `.sig` + `.att` in Managed Harbor |

### 5.3 Shift-Left Policy Testing Alongside Conftest

Do not wait for Argo CD sync failures to discover a rejected `Pod` spec. The offline test suite in [`policy/kyverno/tests/kyverno-test.yaml`](../../policy/kyverno/tests/kyverno-test.yaml) and wrapper [`policy/kyverno/tests/test-policies.sh`](../../policy/kyverno/tests/test-policies.sh) extend the repository's existing 4-stage chart verification pipeline ([`scripts/test-charts.sh`](../../scripts/test-charts.sh) and [`.github/workflows/lint.yaml`](../../.github/workflows/lint.yaml)) with a **5th shift-left gate**:

1. `helm lint` — Helm syntax and chart metadata validation.
2. `helm unittest` — Go template logic assertions.
3. `kubeconform -strict` — OpenAPI structural schema validation.
4. `conftest test -p policy/` — OPA/Rego organizational checks (e.g., [`policy/security.rego`](../../policy/security.rego) blocking `0.0.0.0/0` in `ProjectNetworkPolicy`).
5. **`kyverno test` & `kyverno apply`** — (a) Run `./policy/kyverno/tests/test-policies.sh` to unit-test every `ClusterPolicy` and `PolicyException` against positive/negative fixtures completely offline; and (b) pipe rendered workload Helm charts (`helm template <release> <chart> | kyverno apply policy/kyverno/base/ --resource -`) inside CI merge requests so developers receive immediate feedback on missing `@sha256:` digests, `subPath` secret mounts, or `restricted` Pod Security violations before pushing to Harbor.

### 5.4 Air-Gapped Argo CD Deployment of Kyverno

Deploy Kyverno `v1.13.x` onto every GDCag User and Standard Cluster declaratively from `prd-iac`'s central Argo CD using two cleanly separated GitOps units aligned to [`foundations-argo/README.md`](../../foundations-argo/README.md). *(Argo CD `argocd.argoproj.io/sync-wave` requires **integer** values parsed by `strconv.Atoi`—never floating-point numbers. When inserting platform waves before `5-workload-factory`, shift workloads to integer Wave `7` or adopt `10`-step numbering such as `40` / `45` / `48` / `50`.)*

- **Unit 1 — Kyverno Controllers (e.g., Integer `Sync Wave 5`, shifting workloads to Wave `7` — or `45` under `10`-step waves)**: Managed by the multi-source [`policy/kyverno/argocd/kyverno-application.yaml`](../../policy/kyverno/argocd/kyverno-application.yaml) referencing `repoURL: harbor001-iac-root.org-12345.zone1.google.gdch.test/platform-charts` with `chart: kyverno` (**omitting** the `oci://` scheme prefix, matching `foundations-argo/`'s OCI repository Secret with `type: helm` and `enableOCI: "true"`) and [`policy/kyverno/argocd/kyverno-values-airgap.yaml`](../../policy/kyverno/argocd/kyverno-values-airgap.yaml). All four controller images, hook/kubectl images, and Helm test images point strictly to internal Harbor repositories (zero `ghcr.io` or `docker.io` defaults). Enable `syncOptions: [CreateNamespace=true, ServerSideApply=true, RespectIgnoreDifferences=true]`—`ServerSideApply=true` prevents Kyverno CRDs from exceeding Kubernetes' `262144`-byte `last-applied-configuration` annotation limit, and `RespectIgnoreDifferences=true` keeps Argo CD from overwriting Kyverno-injected webhook CA bundles and rules.
- **Unit 2 — Policy & Exception Bundles (e.g., Integer `Sync Wave 6` — or `48` under `10`-step waves, prior to `5-workload-factory`)**: Reconciled via a separate Argo CD `Application` pointing at `policy/kyverno/base/`, `policy/kyverno/supply-chain/`, and the platform-controlled `kyverno` namespace exceptions directory (`policy/kyverno/exceptions/`). Separating policies from the controller chart ensures routine public-key rotations, `Audit` → `Enforce` promotions, and `PolicyException` approvals never restart admission controller Pods—and prevents CRD-ordering race conditions during fresh cluster bootstrap.

---

## 6. GDCag Air-Gap Operational Gotchas & Blast-Radius Controls

Deploying an admission-time image-verification webhook in a disconnected cluster introduces sharp failure modes if upstream connected defaults are left enabled. Address all eight controls prior to enabling `Enforce`:

1. **Offline Transparency Log & SCT Defaults (`ignoreTlog` / `ignoreSCT`)**:
   - *Trap*: By default, Cosign and Kyverno attempt outbound HTTPS verification against public Rekor (`rekor.sigstore.dev`) and Fulcio CT logs. In an air-gap, every `verifyImages` call stalls until timeout and either blocks Pods (`failurePolicy: Fail`) or floods errors (`failurePolicy: Ignore`).
   - *Control*: Always pass `--tlog-upload=false` during signing/attestation (Patterns A, B, and D) and explicitly configure `rekor: { ignoreTlog: true }` and `ctlog: { ignoreSCT: true }` inside every `attestors[].entries[].keys` block (and in `verify-vuln-attestation` / `verify-sbom-attestation`). Verify zero outbound DNS lookups to `sigstore.dev` during Phase 1 `Audit`.
2. **Internal Harbor TLS CA Bundle & Private Registry `imagePullSecrets`**:
   - *Trap*: Kubelet's `registryMirrors` (`trust-store-root-ext`, see [`gdc_airgap_guide.md`](../operations/gdc_airgap_guide.md#L113)) does **not** automatically inject the internal Harbor CA into the Kyverno admission controller container. Without it, `verifyImages` fails with `x509: certificate signed by unknown authority` or `401 Unauthorized` on private Harbor projects.
   - *Control*: Configure the organization/Harbor root CA via Kyverno chart `v3.3.x`'s native **`global.caCertificates.data`** (or `global.caCertificates.volume` paired with `SSL_CERT_FILE` pointing at the mounted key inside `/etc/ssl/certs/ca-certificates.crt/<key>`, since chart `v3.3.x` mounts `.volume` without `subPath` and silently drops nonexistent per-controller `extraVolumes`/`extraVolumeMounts` keys). This distributes the CA consistently to `admissionController`, `backgroundController`, **and** `reportsController`. Also grant egress `443/TCP` from namespace `kyverno` to Managed Harbor in cluster `NetworkPolicy`, set `features.registryClient.credentialHelpers: []` (disabling cloud credential helpers offline), and attach a **read-only** Harbor Robot Account `kubernetes.io/dockerconfigjson` secret (`imagePullSecrets`) scoped strictly to artifact pull/metadata reads.
3. **Preserving `.sig` / `.att` & Digest Stability During Registry Mirroring**:
   - *Trap*: Standard `docker pull` → `docker save` → `docker load` → `docker push` **discards sibling `.sig`/`.att` OCI artifacts** and can re-compress layers or flatten multi-arch manifest lists into single-arch manifests—changing the `@sha256:` digest and invalidating every attached signature.
   - *Control*: Whenever transferring **already-signed** images between Harbor instances or across a diode, use `cosign copy`, `cosign save` / `cosign load`, `oras cp`, or `skopeo copy --all --preserve-digests`. When using `tools/mirror-images` (`mirror_images.py` `.tar.gz` archives) for unsigned upstream images, always compute the final `@sha256:` digest and execute Pattern D re-signing **after** the image lands in the destination high-side Harbor registry.
4. **Argo CD `OutOfSync` Drift with `mutateDigest: true`**:
   - *Trap*: In Kyverno `v1.13`, `mutateDigest: true` is **forbidden while `validationFailureAction: Audit`** (the policy fails validation with `mutateDigest must be set to false for 'Audit' failure action`). Once enabled under `Enforce`, rewriting `image: harbor.../app:1.2.0` to `harbor.../app:1.2.0@sha256:...` at admission causes Argo CD to compare live mutated Pods/Deployments against tag-only Git manifests and flag perpetual `OutOfSync` drift (or thrashing self-heal loops).
   - *Control*: **Preferred**: Keep `mutateDigest: false` while in `Audit` (and optionally leave `false` permanently under `Enforce`) by pinning immutable `@sha256:` digests directly in Git—enforced via the optional `require-image-digest-prod` rule in [`disallow-mutable-tags.yaml`](../../policy/kyverno/base/disallow-mutable-tags.yaml)—giving full GitOps traceability with zero drift. **Transitional alternative**: When enabling `mutateDigest: true` in `Enforce` while legacy manifests still carry tags, add `ignoreDifferences` (with `syncOptions: [RespectIgnoreDifferences=true]`) on workload Argo CD `Application`s using `jqPathExpressions` `.spec.template.spec.containers[].image` and optional `.spec.template.spec.initContainers[]?.image` across `Deployment`, `StatefulSet`, `DaemonSet`, and `Job` (plus `.spec.jobTemplate.spec.template.spec.containers[].image` and `.spec.jobTemplate.spec.template.spec.initContainers[]?.image` for `CronJob`), as documented in [`kyverno-application.yaml`](../../policy/kyverno/argocd/kyverno-application.yaml).
5. **System Namespace Exclusions & Preventing Upgrade Deadlocks**:
   - *Trap*: Applying `Enforce` webhooks to platform control-plane namespaces or to `kyverno` itself creates a lethal deadlock: during a GDCag cluster upgrade or node reboot, `kube-apiserver` waits on Kyverno to admit Kyverno's own new Pod (or CNI/CoreDNS/Vault/Argo CD/GitLab pods), stalling recovery indefinitely. In addition, Kyverno chart `v3.3.x` implements **`config.resourceFiltersExcludeNamespaces` with inverted semantics**—listing namespaces there *removes* `[*,<ns>,*]` entries from the rendered `ConfigMap/kyverno` `resourceFilters`!
   - *Control*: Exclude critical namespaces at the **Kubernetes webhook configuration layer** using the single-map `config.webhooks.namespaceSelector` and explicit `[*,<ns>,*]` entries in `config.resourceFilters` inside [`kyverno-values-airgap.yaml`](../../policy/kyverno/argocd/kyverno-values-airgap.yaml) (keeping `config.resourceFiltersExcludeNamespaces: []`)—never solely inside `ClusterPolicy.spec.rules[].exclude`—so `kube-apiserver` skips the HTTP webhook call completely for all **20 excluded namespaces**:
     - **17 core Kubernetes / GDCag system namespaces**: `kube-system`, `kube-public`, `kube-node-lease`, `kyverno`, `gke-system`, `gke-connect`, `gke-mcs`, `gdc-system`, `anthos-identity-service`, `config-management-system`, `config-management-monitoring`, `resource-group-system`, `istio-system`, `istio-gateways`, `gmp-system`, `gmp-public`, `cert-manager`.
     - **3 platform bootstrap namespaces**: `vault`, `argocd`, `gitlab` (excluded to avoid cold-start / upgrade deadlocks against the signing/GitOps control plane; optionally tighten with pre-signed images + scoped `PolicyException`s post-bootstrap).
6. **`failurePolicy`, Webhook Timeouts & `kube-apiserver` Latency**:
   - *Trap*: Setting `failurePolicy: Fail` on unhardened single-replica Kyverno or matching noisy cluster events (`Event`, `Lease`, `EndpointSlice`, `TokenReview`) degrades `kube-apiserver` latency and turns any transient Harbor hiccup into a cluster-wide scheduling outage.
   - *Control*: Use `failurePolicy: Ignore` during Phases 1–2 (`Audit`) and on purely advisory policies; promote to `failurePolicy: Fail` strictly on `Enforce` policies in Phase 3 after proving HA resilience and Harbor availability. Set `webhookTimeoutSeconds: 30` on `verifyImages` policies (matching `policy/kyverno/supply-chain/*.yaml` to accommodate cold Harbor metadata/attestation lookups without hitting the `kube-apiserver` `30s` ceiling; keep non-registry `validate` rules at `10s`), enable Kyverno's in-memory image-verification TTL cache (so repeated Pod replicas of the same verified `@sha256:` digest avoid redundant Harbor round-trips), and filter out high-churn non-workload API kinds in `resourceFilters`.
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

Promote policies gradually from shift-left → `Audit` → `Enforce` across `dev-apps` → `stg-appN` → `prd-shared` / `prd-appN` to eliminate unplanned outages:

| Phase | Target Scope & Duration | Active Policies & Modes | Webhook `failurePolicy` | Concrete Exit Gate to Advance |
| :--- | :--- | :--- | :--- | :--- |
| **Phase 0: Foundation & Shift-Left** | CI/CD + Harbor + Vault Transit (`Weeks 1–2`) | Vault `transit/keys/cosign-signing-key` provisioned (with TLS enabled); offline `trivy-db:2`, `trivy-java-db:1` & `trivy-checks:1` mirrored; `gitlab-ci-supply-chain.yml` & `airgap-mirror-and-resign.sh` active; `test-policies.sh` (`policy/kyverno/tests/kyverno-test.yaml`) running in CI alongside `scripts/test-charts.sh`. | N/A (no cluster blocking) | 100% of pilot images built rootlessly, digest-pinned, scanned (`CRITICAL == 0`), and carrying `.sig` + vuln + CycloneDX `.att` in Managed Harbor. |
| **Phase 1: Shadow / `Audit` Mode** | All clusters (`Weeks 3–4`) | Deploy HA Kyverno `v1.13+` via Argo CD with webhook exclusions configured. Load **all 8 `ClusterPolicy` manifests in `Audit`** mode. | `Ignore` | Zero webhook timeouts/errors across 7 consecutive days; internal Harbor CA & `imagePullSecrets` verified; baseline `PolicyReport` backlog triaged with AO teams and time-bound exceptions drafted. |
| **Phase 2: Base Hygiene `Enforce`** | Dev → Staging → Prod (`Weeks 5–6`) | Flip `restrict-image-registries`, `disallow-mutable-tags`, `pod-security-restricted`, and `disallow-secret-subpath` to **`Enforce`**. Keep `audit-secret-envfrom` and the 3 `supply-chain/*` policies in **`Audit`**. | `Ignore` → `Fail` (on base `Enforce` policies after soak) | Zero unexpected workload blocks during a full Dev → Staging → Prod release cycle and a simulated node drain; 100% of `prd` workloads satisfy base policies (or hold approved `PolicyException`s). |
| **Phase 3: Full Supply-Chain `Enforce`** | Dev → Staging → Prod (`Weeks 7–8+`) | Flip `verify-image-signature`, `verify-vuln-attestation` (`CRITICAL == 0`, `maxAge <= 168h`), and `verify-sbom-attestation` (CycloneDX) to **`Enforce`**. Keep `audit-secret-envfrom` in **`Audit`** (with ongoing migration tracking). | `Fail` (on `Enforce` policies; `Ignore` on `Audit` rules) | Full verification of all 4 scenarios below; automated weekly re-attestation cron active; key-rotation drill & break-glass runbook completed and signed off by InfoSec. |

### 7.2 Four-Scenario Verification & Demo Walkthrough

Validate every cluster transitioning to Phase 3 (and demonstrate end-to-end controls to security stakeholders) using four reproducible test scenarios in a dedicated non-system test namespace (`supply-chain-demo`):

1. **Scenario 1 — Untrusted Registry & Mutable Tag Rejection (`Base Hygiene`)**:
   - *Action*: Attempt `kubectl apply` of a Pod referencing `docker.io/library/nginx:latest` and a second Pod referencing an untagged or `:latest` internal Harbor image (`harbor001-iac-root.org-12345.zone1.google.gdch.test/apps/sample-api:latest` or `.../sample-api`). *(Optional digest-pinning extension: uncomment `require-image-digest-prod` in `disallow-mutable-tags.yaml`, promote it to `Enforce` on a namespace labeled `environment: production`, and test a tag-only ref `.../sample-api:v1.0.0` without `@sha256:`.)*
   - *Expected Result*: Both default requests are **immediately rejected** at admission with explicit rule messages from [`restrict-image-registries`](../../policy/kyverno/base/restrict-image-registries.yaml) and [`disallow-mutable-tags`](../../policy/kyverno/base/disallow-mutable-tags.yaml) (`disallow-latest-tag` / `require-image-tag`). With `require-image-digest-prod` enabled in `Enforce`, `sample-api:v1.0.0` is also rejected until pinned to `@sha256:`.
2. **Scenario 2 — Secret Injection Anti-Pattern & Pod Security Enforcement (`Runtime Hardening`)**:
   - *Action*: Submit a digest-pinned Harbor Pod mounting a Kubernetes `Secret` with `volumeMounts[].subPath`, a privileged/root Pod, and a compliant non-root Pod using `envFrom[].secretRef`.
   - *Expected Result*: The `subPath` mount is **rejected** by [`disallow-secret-subpath`](../../policy/kyverno/base/disallow-secret-subpath.yaml); the root Pod is **rejected** by [`pod-security-restricted`](../../policy/kyverno/base/pod-security-restricted.yaml); the `envFrom` Pod is **admitted** and logged as a `fail` entry in `kubectl get policyreport -n supply-chain-demo` by [`audit-secret-envfrom`](../../policy/kyverno/base/audit-secret-envfrom.yaml).
3. **Scenario 3 — Unsigned, Tampered, Vulnerable, or Stale-Scan Image Blocked (`Supply-Chain Gate`)**:
   - *Action*: Submit three digest-pinned Harbor Pods: (a) an image pushed directly without a Cosign signature, (b) a signed image whose Trivy attestation reports `CRITICAL: 1`, and (c) a signed image whose `scanFinishedOn` timestamp is older than `168h` (8 days).
   - *Expected Result*: Each Pod is **rejected** offline with zero internet traffic by [`verify-image-signature`](../../policy/kyverno/supply-chain/verify-image-signature.yaml) and [`verify-vuln-attestation`](../../policy/kyverno/supply-chain/verify-vuln-attestation.yaml), proving cryptographic integrity, `CRITICAL == 0`, and `168h` freshness enforcement.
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
| Offline Trivy DB (`trivy-db:2`) & Java DB (`trivy-java-db:1`) mirroring | **R** | **A** | I |
| Low-to-high diode transfer, upstream verification & Pattern D re-signing | **R** | **C** | **C** |
| Managed Harbor `HarborInstance` / `autoScan` & immutability rules | **R / A** | **C** | I |
| Standardized GitLab CI/CD supply-chain templates & OIDC role bindings | **R / A** | **C** | **C** |
| Kyverno `v1.13+` Argo CD deployment, HA sizing & webhook exclusions | **R / A** | **C** | I |
| `ClusterPolicy` authoring, `kyverno test` suite & `Audit` → `Enforce` promotion | **R** | **A** | **C** |
| `PolicyException` (`kyverno.io/v2`) & OpenVEX / `.trivyignore.yaml` waiver approval | **C** | **A** | **R** *(requester)* |
| Application Dockerfile hardening, CVE patching & `@sha256:` digest pinning | I | **C** | **R / A** |

### 7.4 Key Architecture Decision Checklist

Confirm and record each decision in your landing-zone ADR before starting Phase 1 rollout:

- [ ] **Signing Custody Pattern**: Confirm **Pattern B** (Vault Transit + GDCag KMS `AEADKey`) for internal builds and **Pattern D** (quarantine re-scan + re-sign bridge) for low-to-high imports (or document justification for Pattern A/C).
- [ ] **OCI Attachment Mode**: Standardize on tag-based `.sig`/`.att` fallback (recommended baseline) vs. OCI 1.1 `referrers` API after validating Harbor version and mirroring tooling compatibility.
- [ ] **Vulnerability Threshold & Freshness SLA**: Confirm **`CRITICAL == 0`** blocking threshold (and whether `HIGH` is `Audit`/advisory initially), **`168h` (7-day)** `maxAge`, and maximum waiver TTL (e.g., `30d`).
- [ ] **SBOM Format**: Confirm **CycloneDX JSON** as the mandatory container image attestation format and **SPDX 2.3 JSON** retention for upstream `gdc-iac-org` releases.
- [ ] **Digest Pinning vs. Argo CD Mutation**: Confirm `mutateDigest: false` with Git-pinned `@sha256:` digests (recommended) vs. `mutateDigest: true` paired with Argo CD `ignoreDifferences`.
- [ ] **Webhook Exclusion & `failurePolicy` Plan**: Lock the exact excluded platform namespace list in `kyverno-values-airgap.yaml`, verify HA replica counts (`3` admission, `2` each for background/reports/cleanup), and approve the break-glass recovery runbook.
- [ ] **Offline DB Refresh Cadence**: Agree on daily/48h target Trivy DB transfer cadence, Prometheus alerting thresholds (`48h` warn / `168h` breach), and emergency zero-day diode SLA.
- [ ] **Exception Namespace & RBAC**: Restrict `PolicyException` (`kyverno.io/v2`) writes strictly to namespace `kyverno` (via `features.policyExceptions.namespace`, InfoSec-approved GitOps PRs only), attach `cleanup.kyverno.io/ttl` + `policy.gdc.goog/{ticket,approver,expires-on}` annotations, grant `cleanupController` `get/list/watch/delete` RBAC on `policyexceptions.kyverno.io`, and optionally add a `time_now_utc()` admission condition + companion `ClusterCleanupPolicy`.
