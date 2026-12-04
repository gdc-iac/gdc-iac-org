# Copyright 2026 Google. This software is provided as-is, without warranty or representation for any use or purpose. Your use of it is subject to your agreement with Google.

# Container Supply Chain & Admission Security Policies (Kyverno v1.13+)

Air-gapped **Kyverno (`v1.13.6` / Helm chart `3.3.9`)** `ClusterPolicy`, `PolicyException`, Argo CD deployment configuration, GitLab CI/CD pipeline template, cross-domain mirroring/re-signing script, and offline unit tests for **Google Distributed Cloud air-gapped (`GDCag v1.15+` / `v1.16.2`)**.

Reference stack:
- **Managed Harbor**: `harbor.org-12345.zone1.google.gdch.test` (shared org) and `harbor001-iac-root.org-12345.zone1.google.gdch.test` (project `iac-root`)
- **GitLab CI/CD**: `gitlab.org-12345.zone1.google.gdch.test` (OIDC `id_tokens` with `aud: https://vault.org-12345.zone1.google.gdch.test`, Vault role `cosign-signer-role`, zero static tokens)
- **HashiCorp Vault Transit Engine**: `https://vault.vault.svc.cluster.local:8200` (auto-unsealed via GDCag KMS `AEADKey`; requires TLS `tls_disable = 0` or Istio mTLS enabled on Vault)
- **Trivy**: Offline vulnerability DB (`trivy-db:2`), Java DB (`trivy-java-db:1`), and misconfiguration checks bundle (`trivy-checks:1`) OCI artifacts mirrored into Managed Harbor (`CRITICAL == 0`)
- **Cosign (`v2+`)**: Offline signing and in-toto attestations (`--tlog-upload=false`, `--replace=true`, `maxAge: 168h` / 7 days)
- **SBOM Format**: CycloneDX JSON primary (`https://cyclonedx.org/bom`), with SPDX 2.3 (`https://spdx.dev/Document`) compatibility note for upstream vendor charts
- **Argo CD**: GitOps deployment using internal Harbor OCI Helm charts (scheme-less `repoURL`, matching `foundations-argo/`)

> **Version lifecycle note:** Manifests pin `Kyverno v1.13.6` / Helm chart `3.3.9` (final patch of `v1.13.x`). Upstream community patch support tracks only the latest minor line (`v1.20.0` / chart `3.10.0` as of late 2026), with `v1.14+` moving toward CEL-based `ValidatingPolicy` / `ImageValidatingPolicy`. Likewise, `GoogleContainerTools/kaniko` was archived on `2025-06-03`; for new CI pipelines prefer rootless **Buildah** or **BuildKit** (or a maintained Kaniko fork). If upgrading past Cosign `v2.4.x` to Cosign `v3`, validate `--new-bundle-format` OCI media types against your target Kyverno version.

---

## File Index

| Path | Kind / Type | Default Action | Purpose |
| :--- | :--- | :--- | :--- |
| [README.md](./README.md) | Markdown | N/A | Index, prerequisites, Phases 0–3 rollout, key rotation, and CI wiring |
| [base/restrict-image-registries.yaml](./base/restrict-image-registries.yaml) | `kyverno.io/v1` `ClusterPolicy` | `Enforce` | Allows images only from approved internal Managed Harbor registries (`harbor.org-12345...` and `harbor001-iac-root.org-12345...`) |
| [base/disallow-mutable-tags.yaml](./base/disallow-mutable-tags.yaml) | `kyverno.io/v1` `ClusterPolicy` | `Enforce` | Blocks missing tags/digests (including `:port` references without a tag) and `:latest`; includes optional commented `Audit` digest-pinning rule for production |
| [base/pod-security-restricted.yaml](./base/pod-security-restricted.yaml) | `kyverno.io/v1` `ClusterPolicy` | `Enforce` | Enforces full Kubernetes PSS `restricted` checks (`runAsNonRoot`, `runAsUser != 0`, `allowPrivilegeEscalation: false`, drop `ALL`, optional `NET_BIND_SERVICE`, `seccompProfile`, `appArmorProfile`, no host namespaces/`hostPort`/`privileged`/`hostPath`, 8-type volume allowlist, `procMount: Default`, safe `sysctls`, `seLinuxOptions`, no Windows `hostProcess`) plus `readOnlyRootFilesystem: true`. Pair with K8s built-in Pod Security Admission (`pod-security.kubernetes.io/enforce: restricted`) for defense-in-depth. |
| [base/disallow-secret-subpath.yaml](./base/disallow-secret-subpath.yaml) | `kyverno.io/v1` `ClusterPolicy` | `Enforce` | Blocks `subPath` / `subPathExpr` on `Secret`, projected `Secret`, and projected `serviceAccountToken` volumes while allowing `ConfigMap`/`emptyDir` (see [secret_injection_patterns.md](../../docs/architecture/secret_injection_patterns.md) §1.3.4) |
| [base/audit-secret-envfrom.yaml](./base/audit-secret-envfrom.yaml) | `kyverno.io/v1` `ClusterPolicy` | `Audit` | Audits `envFrom[].secretRef` and `env[].valueFrom.secretKeyRef` to nudge workloads toward `0400 ro tmpfs` Secret mounts or Vault SDK (see [secret_injection_patterns.md](../../docs/architecture/secret_injection_patterns.md) §1.3) |
| [supply-chain/verify-image-signature.yaml](./supply-chain/verify-image-signature.yaml) | `kyverno.io/v1` `ClusterPolicy` | `Audit` | Verifies offline Cosign image signatures across both internal Managed Harbor registries using Vault Transit ECDSA P-256 public key (`ignoreTlog: true`, `ignoreSCT: true`, `mutateDigest: false` in `Audit`; flip `mutateDigest: true` optional when promoting to `Enforce`) |
| [supply-chain/verify-vuln-attestation.yaml](./supply-chain/verify-vuln-attestation.yaml) | `kyverno.io/v1` `ClusterPolicy` | `Audit` | Verifies signed Trivy `cosign-vuln` attestation across both internal Harbor registries (`CRITICAL == 0`, freshness `<= 168h`) |
| [supply-chain/verify-sbom-attestation.yaml](./supply-chain/verify-sbom-attestation.yaml) | `kyverno.io/v1` `ClusterPolicy` | `Audit` | Verifies signed CycloneDX JSON SBOM attestation across both internal Harbor registries (`bomFormat: CycloneDX`, non-empty `components`; SPDX 2.3 note included) |
| [exceptions/policy-exception-example.yaml](./exceptions/policy-exception-example.yaml) | `kyverno.io/v2` `PolicyException` | Scoped exception | Time-bounded example exception in namespace `kyverno` for `p13-gdc-dev` dev workspaces (`cleanup.kyverno.io/ttl`, `policy.gdc.goog/{ticket,approver,expires-on}`, commented `time_now_utc()` condition & `ClusterCleanupPolicy`) |
| [argocd/kyverno-values-airgap.yaml](./argocd/kyverno-values-airgap.yaml) | Helm values | N/A | Production HA Kyverno chart `3.3.9` values (3/2/2/2 replicas, PDBs, `priorityClassName`, `podAntiAffinity`, `global.caCertificates.volume` + `SSL_CERT_FILE`, `features.policyExceptions`, `features.registryClient.credentialHelpers: []`, `cleanupController` RBAC on `policyexceptions`, `test.image` & `defaultRegistry` overrides, 20-namespace filters, ServiceMonitors) |
| [argocd/kyverno-application.yaml](./argocd/kyverno-application.yaml) | `argoproj.io/v1alpha1` `Application` | N/A | Argo CD multi-source `Application` deploying Kyverno from Harbor OCI (scheme-less `repoURL`) with safe `[]?` `ignoreDifferences` guidance |
| [ci/gitlab-ci-supply-chain.yml](./ci/gitlab-ci-supply-chain.yml) | GitLab CI template | N/A | Protected branch/tag rules, POSIX `sh`, internal shell-bearing `cosign-ci`/`kyverno-cli-ci` images, offline `trivy-checks:1`, GitLab OIDC -> Vault Transit (`cosign-signer-role`) with mode-`0600` temp token revocation in `after_script`, `cosign attest --replace=true`, and shift-left `kyverno test`/`apply` |
| [ci/airgap-mirror-and-resign.sh](./ci/airgap-mirror-and-resign.sh) | Bash script | N/A | Two-stage `--mode low-side\|high-side` reference script mirroring images + `trivy-db:2`/`trivy-java-db:1`/`trivy-checks:1`, scanning in a high-side `staging` quarantine project before promoting via `oras cp --from-ca-file/--to-ca-file`, verifying digests, and re-signing with Vault Transit + provenance annotations |
| [tests/kyverno-test.yaml](./tests/kyverno-test.yaml) | `cli.kyverno.io/v1alpha1` `Test` | N/A | Offline unit tests using non-deprecated `<namespace>/<name>` resource notation covering all 5 `base/` policies (Pods, Deployments via autogen, `initContainers`, `ephemeralContainers`, PSS `restricted` bypass checks, excluded namespaces) |
| [tests/resources/](./tests/resources/) | K8s YAML fixtures | N/A | Minimal pass, fail, and excluded-namespace fixtures referenced by `kyverno-test.yaml` |
| [tests/test-policies.sh](./tests/test-policies.sh) | Bash script | N/A | Runs YAML syntax check, `bash -n`, `kyverno test`, and offline `kyverno apply` loading checks on `supply-chain/` and `exceptions/` |

---

## Excluded System & Bootstrap Namespaces (20)

All 8 `ClusterPolicy` manifests and `argocd/kyverno-values-airgap.yaml` (`config.resourceFilters` and `config.webhooks.namespaceSelector`, with `config.resourceFiltersExcludeNamespaces: []`) consistently exclude the following **20 namespaces**:

- **17 core platform/system namespaces**: `kube-system`, `kube-public`, `kube-node-lease`, `kyverno`, `gke-system`, `gke-connect`, `gke-mcs`, `gdc-system`, `anthos-identity-service`, `config-management-system`, `config-management-monitoring`, `resource-group-system`, `istio-system`, `istio-gateways`, `gmp-system`, `gmp-public`, `cert-manager`
- **3 bootstrap-deadlock safety namespaces**: `vault`, `argocd`, `gitlab` — excluded by default so cold restarts or upgrades of the signing, GitOps, or CI control planes cannot deadlock under `Enforce`. Once those control-plane images are mirrored and pre-signed inside Managed Harbor, remove them (or switch to tightly scoped `PolicyException`s) as part of post-bootstrap hardening.

---

## Prerequisites

- **Kyverno CLI & Controller**: `v1.13.6+` (chart `3.3.9`; targets `kyverno.io/v1` `ClusterPolicy`, `kyverno.io/v2` `PolicyException`, `cli.kyverno.io/v1alpha1` `Test`)
- **Cosign**: `v2+` (with HashiCorp Vault Transit provider `hashivault://`; custom shell-bearing wrapper image required for GitLab CI since upstream `cosign` is distroless)
- **Trivy**: `v0.55+` (supporting `--db-repository`, `--java-db-repository`, `--checks-bundle-repository`, `--skip-check-update`, `--format cosign-vuln`, and `--format cyclonedx`)
- **ORAS CLI**: `v1.2+` (supporting `--to-oci-layout`, `--from-oci-layout`, `--from-ca-file`, `--to-ca-file`, and `oras resolve --ca-file`)
- **HashiCorp Vault TLS**: Production HTTPS listener (`tls_disable = 0`) or Istio mTLS before enabling `https://` + `VAULT_CACERT` (the base quickstart in [gitlab_vault_kms_installation_guide.md](../../docs/operations/gitlab_vault_kms_installation_guide.md) defaults to `tls_disable = 1`)
- **Python 3 + PyYAML** *(optional)*: Used by `tests/test-policies.sh` for fast YAML syntax checks

> **Important:** The three `supply-chain/*.yaml` policies contain a clearly labeled, non-sensitive **example** ECDSA P-256 **public** key PEM (private key discarded). Before deploying to a cluster, replace the PEM block with your HashiCorp Vault Transit public key:
> ```bash
> vault read -field=keys transit/keys/cosign-signing-key
> # or export the clean PEM directly:
> cosign public-key --key hashivault://cosign-signing-key
> ```

---

## Quickstart: Run Offline Policy Tests

From `policy/kyverno/`:

```bash
./tests/test-policies.sh
```

To use a downloaded Kyverno CLI binary that is not on `PATH`:

```bash
KYVERNO_BIN=/path/to/kyverno ./tests/test-policies.sh
```

Preview both sides of the air-gap mirroring and re-signing workflow without executing registry/network mutations (when `--manifest` is omitted under `--dry-run`, a sample image reference is used):

```bash
./ci/airgap-mirror-and-resign.sh --mode low-side --dry-run
./ci/airgap-mirror-and-resign.sh --mode high-side --dry-run
```

---

## Phased Rollout Plan (Phases 0–3: Audit -> Enforce)

Aligned with the architecture roadmap (`docs/architecture/container_supply_chain_security.md`):

| Phase | Scope | `validationFailureAction` | `failurePolicy` | Exit Criteria |
| :--- | :--- | :--- | :--- | :--- |
| **Phase 0: Platform Bootstrap** | Deploy HA Kyverno (`argocd/kyverno-application.yaml`, chart `3.3.9`) + `harbor-root-ca` ConfigMap + `cleanupController` RBAC on `policyexceptions` + `trivy-db:2`/`trivy-java-db:1`/`trivy-checks:1` in Harbor | N/A | `Ignore` | All controller replicas Ready (3/2/2/2), PDBs & anti-affinity active, internal CA trust verified against Harbor, zero webhook hits on the 20 excluded namespaces |
| **Phase 1: Baseline Hygiene** | Apply `base/` policies (`restrict-image-registries`, `disallow-mutable-tags`, `pod-security-restricted`, `disallow-secret-subpath`, `audit-secret-envfrom`) + label namespaces for built-in Pod Security Admission | `Audit` initially -> `Enforce` (keep `audit-secret-envfrom` in `Audit`) | `Ignore` | Zero unexpected violations in `PolicyReport` across workload namespaces; approved exceptions captured as time-bounded `PolicyException` PRs in namespace `kyverno` |
| **Phase 2: Supply-Chain Shadow** | Enable protected-ref CI signing/attestation (`ci/gitlab-ci-supply-chain.yml`) + high-side quarantine mirroring (`ci/airgap-mirror-and-resign.sh`) + apply `supply-chain/` policies (`verify-image-signature` with **`mutateDigest: false`**, `verify-vuln-attestation`, `verify-sbom-attestation`) | `Audit` | `Ignore` | 100% of in-scope images across both `harbor001-iac-root` and shared `harbor` signed by digest, carrying CycloneDX SBOM and Trivy `cosign-vuln` attestation (`CRITICAL == 0`, age `<= 168h`) |
| **Phase 3: Hardened Enforcement** | Promote `supply-chain/` policies to `Enforce` (optionally setting `mutateDigest: true` on `verify-image-signature` or pinning `@sha256:` digests in Git via `require-image-digest-prod`); schedule re-scan pipeline (`< 168h` cadence); optionally tighten `vault`/`argocd`/`gitlab` exclusions once pre-signed | `Enforce` (except `audit-secret-envfrom`: `Audit`) | `Fail` (prod) / `Ignore` (non-prod) | Verified Argo CD sync stability (digest-pinned manifests or safe `[]?` `ignoreDifferences`), alert routing for PolicyReports & webhook latency, documented break-glass runbook |

---

## Zero-Downtime Key Rotation (Race-Free Dual-Key Window)

Rotating a Vault Transit key in place (`vault write -f transit/keys/cosign-signing-key/rotate`) causes Vault to immediately sign subsequent CI requests with version `N+1`. Under `Enforce`, any build deployed during the Argo CD sync window before Kyverno trusts `N+1` would be rejected. Avoid that race window with **one of two approaches**:

### Option A (Recommended, zero pause): Pre-stage a new named Vault Transit key

1. Create a new asymmetric key in Vault Transit (e.g., `cosign-signing-key-2027`, type `ecdsa-p256`, `exportable=false`, `allow_plaintext_backup=false`) and grant `cosign-signer-role` access to read/sign with it.
2. Export its public key PEM (`cosign public-key --key hashivault://cosign-signing-key-2027`) and add it as a **second** `- keys:` entry under `attestors[].entries[]` (keeping `count: 1`) in all three `supply-chain/*.yaml` policies (see the commented dual-key block in [supply-chain/verify-image-signature.yaml](./supply-chain/verify-image-signature.yaml)).
3. Sync all target clusters via Argo CD and confirm the updated `ClusterPolicy` manifests are active (clusters now accept signatures from **either** the old or new key).
4. Switch `VAULT_TRANSIT_KEY` in CI/CD and `--vault-key` in `airgap-mirror-and-resign.sh` to `cosign-signing-key-2027`.
5. Rebuild or re-sign all active container images and refresh their `vuln` and `cyclonedx` attestations (`--replace=true`).
6. Confirm zero running workloads rely on the previous key, remove the retired `- keys:` entry from the three `supply-chain/*.yaml` policies, and revoke/disable the old key in Vault Transit.

### Option B (In-place version rotation): Pause CI signing during policy sync

If using `vault write -f transit/keys/cosign-signing-key/rotate`, pause protected-branch CI signing pipelines first, rotate the key, export the new public key version, commit the dual-key update to all three `supply-chain/*.yaml` policies, wait for Argo CD sync to finish across all clusters, then resume CI signing and follow steps 5–6 above.

---

## Wiring `kyverno test` Alongside `conftest` in `scripts/test-charts.sh`

To execute Kyverno unit tests and shift-left chart validation alongside existing `conftest` checks in [scripts/test-charts.sh](../../scripts/test-charts.sh) (without modifying the script automatically here), add:

```bash
# Run once before or after the chart loop to verify policy/kyverno/ unit tests:
if [ -x "policy/kyverno/tests/test-policies.sh" ]; then
  echo "Running Kyverno policy suite..."
  policy/kyverno/tests/test-policies.sh
fi

# Inside the per-chart loop, right after step 4 (conftest):
if [ -d "policy/kyverno/base" ] && command -v kyverno >/dev/null 2>&1; then
  echo "5. Kubernetes Admission & Supply-Chain Policy Check (kyverno apply)..."
  helm template test-release "$chart" --namespace apps | kyverno apply policy/kyverno/base/ --resource - --audit-warn
  echo "Kyverno base policy check passed."
fi
```
