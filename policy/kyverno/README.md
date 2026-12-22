# Copyright 2026 Google. This software is provided as-is, without warranty or representation for any use or purpose. Your use of it is subject to your agreement with Google.

# Container Supply Chain & Admission Security Policies (Kyverno v1.13+)

Parameterized Kyverno (v1.13.6, Helm chart 3.3.9) policies, Argo CD manifests, a GitLab CI/CD template, an air-gap mirroring script, and offline tests for Google Distributed Cloud air-gapped (GDCag v1.15+ / v1.16.2) **Standard clusters** (GDCag Shared clusters do not support customer-installed CRDs, admission webhooks, or custom `kyverno` namespaces).

Reference stack:
- **Managed Harbor**: `${SYSTEM_HARBOR_HOST}` (shared org system Harbor) and `${HARBOR_HOST}` (project or tenant Harbor).
- **GitLab CI/CD**: `https://gitlab.<org>.<zone>.<domain>`, using OIDC `id_tokens` (`aud: ${VAULT_OIDC_AUD}`, Vault role `cosign-signer-role`, no static tokens).
- **HashiCorp Vault Transit Engine**: `https://vault.vault.svc.cluster.local:8200`, auto-unsealed via GDCag KMS AEADKey. Requires TLS (`tls_disable = 0`) or Istio mTLS on Vault.
- **Trivy**: Dual-path offline DB feeds (`CRITICAL == 0` gate). See [Offline Trivy DB Feeds and Freshness](#offline-trivy-db-feeds-and-freshness).
- **Cosign (v2+)**: Offline signing and in-toto attestations (`--tlog-upload=false`, `--replace=true`). Default attestation `maxAge` is `168h` (7 days), or 8 to 9 days total (`192h` to `216h`) on a weekly DB sync.
- **SBOM format**: CycloneDX JSON primary (`https://cyclonedx.org/bom`), with a commented SPDX 2.3 (`https://spdx.dev/Document`) option for upstream vendor charts.
- **Argo CD**: GitOps deployment from a scheme-less Harbor OCI Helm chart URL, rendered with `envsubst` to match `foundations-argo/`.

> **Version lifecycle note:** These manifests pin Kyverno v1.13.6 and Helm chart 3.3.9 (final patch of v1.13.x). Upstream community patch support covers only the latest minor line (v1.20.0 / chart 3.10.0 as of late 2026). Kyverno v1.14+ shifts toward CEL-based ValidatingPolicy and ImageValidatingPolicy CRDs. GoogleContainerTools/kaniko was archived on 2025-06-03, so prefer rootless Buildah, rootless BuildKit, or a maintained Kaniko fork for new CI pipelines. If you upgrade past Cosign v2.4.x to Cosign v3, check `--new-bundle-format` OCI media types against your Kyverno version.

## File Index

| Path | Kind / Type | Default Action | Purpose |
| :--- | :--- | :--- | :--- |
| [README.md](./README.md) | Markdown | N/A | Index, rendering contract, DB feeds, Phases 0-3 rollout, key rotation, and CI wiring |
| [env.example](./env.example) | Env template | N/A | Placeholder template for all rendering, CI, and Vault variables |
| [scripts/render-manifests.sh](./scripts/render-manifests.sh) | Bash script | N/A | Renders parameterized manifests with an explicit `envsubst` allowlist, preserving `$values` and JMESPath |
| [base/restrict-image-registries.yaml](./base/restrict-image-registries.yaml) | `kyverno.io/v1` ClusterPolicy | Enforce | Allows images only from `${SYSTEM_HARBOR_HOST}/*` and `${HARBOR_HOST}/*` |
| [base/disallow-mutable-tags.yaml](./base/disallow-mutable-tags.yaml) | `kyverno.io/v1` ClusterPolicy | Enforce | Blocks missing tags/digests (including `:port` refs without a tag) and `:latest`; includes a commented Audit digest-pinning rule for production |
| [base/pod-security-restricted.yaml](./base/pod-security-restricted.yaml) | `kyverno.io/v1` ClusterPolicy | Enforce | Enforces 17 rules covering Kubernetes PSS restricted and `readOnlyRootFilesystem: true`; pair with namespace label `pod-security.kubernetes.io/enforce: restricted` |
| [base/disallow-secret-subpath.yaml](./base/disallow-secret-subpath.yaml) | `kyverno.io/v1` ClusterPolicy | Enforce | Blocks `subPath` and `subPathExpr` on Secret, projected Secret, and projected `serviceAccountToken` volumes while allowing ConfigMap and emptyDir (see [secret_injection_patterns.md](../../docs/architecture/secret_injection_patterns.md) section 1.3.4) |
| [base/audit-secret-envfrom.yaml](./base/audit-secret-envfrom.yaml) | `kyverno.io/v1` ClusterPolicy | Audit | Audits `envFrom[].secretRef` and `env[].valueFrom.secretKeyRef` to steer workloads toward `0400` read-only tmpfs mounts or the Vault SDK (see [secret_injection_patterns.md](../../docs/architecture/secret_injection_patterns.md) section 1.3) |
| [supply-chain/verify-image-signature.yaml](./supply-chain/verify-image-signature.yaml) | `kyverno.io/v1` ClusterPolicy | Audit | Verifies offline Cosign signatures on all non-excluded workload images (`"*"`, `ignoreTlog: true`, `ignoreSCT: true`, `verifyDigest: false` and `mutateDigest: false` in Audit; mirror/re-sign System Harbor or third-party images into `${HARBOR_HOST}` via Pattern D) |
| [supply-chain/verify-vuln-attestation.yaml](./supply-chain/verify-vuln-attestation.yaml) | `kyverno.io/v1` ClusterPolicy | Audit | Verifies signed Trivy `cosign-vuln` attestations on all non-excluded workload images (`"*"`, `CRITICAL == 0`, default `maxAge` `168h`; raise to `192h`-`216h` total on weekly DB sync) |
| [supply-chain/verify-sbom-attestation.yaml](./supply-chain/verify-sbom-attestation.yaml) | `kyverno.io/v1` ClusterPolicy | Audit | Verifies signed CycloneDX JSON SBOM attestations on all non-excluded workload images (`"*"`, `bomFormat: CycloneDX`, non-empty `components`; SPDX 2.3 note included) |
| [exceptions/policy-exception-example.yaml](./exceptions/policy-exception-example.yaml) | `kyverno.io/v2` PolicyException | Scoped exception | Time-bounded example in namespace `kyverno` for `p13-gdc-dev` (`cleanup.kyverno.io/ttl`, `policy.gdc.goog/{ticket,approver,expires-on}`, `${EXCEPTION_APPROVER}`) |
| [argocd/kyverno-values-airgap.yaml](./argocd/kyverno-values-airgap.yaml) | Helm values | N/A | HA Kyverno chart 3.3.9 values (3/2/2/2 replicas, PDBs, `global.caCertificates.data` CA trust, `global.imagePullSecrets` / `existingImagePullSecrets`, `serviceMonitor.enabled: false`, `policyReportsCleanup.enabled: false`, shell-bearing `kubectl-bash` hook image, `features.policyExceptions`, `credentialHelpers: []`, cleanup RBAC, 21-namespace filters, `MonitoringTarget` note) |
| [argocd/kyverno-application.yaml](./argocd/kyverno-application.yaml) | `argoproj.io/v1alpha1` Application | N/A | Parameterized multi-source Argo CD Application with scheme-less OCI `repoURL` and safe `[]?` `ignoreDifferences` guidance |
| [ci/test.env](./ci/test.env) | Env fixture | N/A | CI and test fixture using `*.ci.internal` hosts matching [test-values.yaml](../../foundations-argo/apps/ci/test-values.yaml) and [ci/test-cosign.pub](./ci/test-cosign.pub) |
| [ci/test-cosign.pub](./ci/test-cosign.pub) | PEM public key | N/A | Non-sensitive test-only ECDSA P-256 public key (private key discarded) used exclusively by `tests/test-policies.sh` |
| [ci/gitlab-ci-supply-chain.yml](./ci/gitlab-ci-supply-chain.yml) | GitLab CI template | N/A | Five-stage POSIX `sh` pipeline: split `trivy fs` (`vuln` at `CRITICAL`, `secret,misconfig` at `HIGH,CRITICAL`), MR no-push tarball scan, optional `BUILDER_STAGE` scan, conditional `--vex`, quarantine `staging/` build/scan before `cosign copy` promotion, lowercase OCI repo names, `curl` Vault OIDC auth (token in `/tmp`), scoped Kaniko registry auth, and rendered shift-left Kyverno checks |
| [ci/airgap-mirror-and-resign.sh](./ci/airgap-mirror-and-resign.sh) | Bash script | N/A | Two-stage `--mode low-side\|high-side` script enforcing `@sha256:` pinned inputs, mirroring images and Path B Trivy OCI artifacts, scanning in `staging`, promoting via `oras cp`, and re-signing with Vault Transit |
| [tests/kyverno-test.yaml](./tests/kyverno-test.yaml) | `cli.kyverno.io/v1alpha1` Test | N/A | Offline unit tests using `<namespace>/<name>` notation for all 5 `base/` policies |
| [tests/resources/](./tests/resources/) | K8s YAML fixtures | N/A | Pass, fail, and excluded-namespace fixtures using `harbor-app.ci.internal` and `harbor-sys.ci.internal` |
| [tests/test-policies.sh](./tests/test-policies.sh) | Bash script | N/A | Test entrypoint: renders all 11 manifests with `ci/test.env`, checks YAML, `bash -n`, leftover placeholders, `conftest`, `kyverno test`, and offline `kyverno apply` |

## Rendering Manifests

No manifest in this directory stores hardcoded org, zone, or lab FQDNs. Render the 11 YAML files under `base/`, `supply-chain/`, `exceptions/`, and `argocd/` with [scripts/render-manifests.sh](./scripts/render-manifests.sh) before applying them or committing them to a downstream GitOps repository. The script mirrors [foundations-argo/scripts/render-manifests.sh](../../foundations-argo/scripts/render-manifests.sh) and uses an explicit `envsubst` allowlist, so it leaves Argo CD's `$values` reference and Kyverno `{{ ... }}` JMESPath expressions untouched.

Copy [env.example](./env.example) outside this repository, replace each `<...>` placeholder, and render:

```bash
./policy/kyverno/scripts/render-manifests.sh \
  --env-file /path/to/kyverno.env \
  --out-dir /path/to/landing-argo/policy/kyverno
```

Commit the rendered `argocd/kyverno-values-airgap.yaml` to your downstream GitOps repository before Argo CD syncs `argocd/kyverno-application.yaml`. To render a subset, pass manifest paths after the flags (for example `policy/kyverno/base/*.yaml`). The script requires only the variables referenced by the selected manifests, so CI jobs rendering `base/*.yaml` need only `HARBOR_HOST` and `SYSTEM_HARBOR_HOST`.

| Variable | Requirement | Default / Example |
| :--- | :--- | :--- |
| `HARBOR_HOST` | Required when referenced | `harbor001-<project>.<org>.<zone>.<domain>` |
| `SYSTEM_HARBOR_HOST` | Required when referenced | `harbor.<org>.<zone>.<domain>` |
| `GIT_REPO_URL` | Required for `kyverno-application.yaml` | `https://gitlab.<org>.<zone>.<domain>/platform/landing-argo.git` |
| `EXCEPTION_APPROVER` | Required for `policy-exception-example.yaml` | `platform-security-review@<org-domain>` |
| `COSIGN_PUBLIC_KEY_FILE` | Required for `supply-chain/*.yaml` | `/path/to/cosign-signing-key.pub` (exported from Vault Transit; `ci/test-cosign.pub` for offline tests only) |
| `OCI_CHARTS_REPO_URL` | Optional (scheme-less, no `oci://`) | `${HARBOR_HOST}/platform-charts` |
| `GIT_TARGET_REVISION` | Optional | `main` |
| `ARGOCD_PROJECT` | Optional | `gdc-foundations` |
| `KYVERNO_VALUES_FILE` | Optional (used as `$values/${KYVERNO_VALUES_FILE}`) | `policy/kyverno/argocd/kyverno-values-airgap.yaml` |

[env.example](./env.example) also lists `VAULT_OIDC_AUD` and `VAULT_ADDR` for the CI template and mirror script. Values loaded via `--env-file` override matching variables already set in the caller's environment. In `ci/gitlab-ci-supply-chain.yml`, set `HARBOR_HOST`, `SYSTEM_HARBOR_HOST`, and `VAULT_OIDC_AUD` as GitLab CI/CD variables, and keep `HARBOR_HOST` and `SYSTEM_HARBOR_HOST` unprotected so MR pipelines can read them.

## Offline Trivy DB Feeds and Freshness

Offline vulnerability data reaches a GDCag partition through two separate paths:

- **Path A (GDCag PLATFORM)**: The Infrastructure Operator (IO) weekly security-signature update bundle (prerequisite for Managed Harbor vulnerability scanning) uploads `trivy-db:2` and `trivy-java-db:1` to org-infra system Harbor weekly, or ad hoc for urgent updates. This bundle does not include `trivy-checks:1`.
- **Path B (gdc-iac-org REC)**: The tenant ORAS mirror in [ci/airgap-mirror-and-resign.sh](./ci/airgap-mirror-and-resign.sh) publishes `${HARBOR_HOST}/security/{trivy-db:2,trivy-java-db:1,trivy-checks:1}` weekly or faster for CI and high-side quarantine scans. `trivy-checks:1` is required offline for `trivy config` and `trivy fs --scanners misconfig`. Path B does not trigger Managed Harbor's platform DB sync.

[supply-chain/verify-vuln-attestation.yaml](./supply-chain/verify-vuln-attestation.yaml) keeps the default `maxAge` at `168h` (7 days). On a weekly DB sync, raise `maxAge` to 8 to 9 days total (for example, `192h` to `216h`) for a transfer and rebuild buffer.

## Excluded System and Bootstrap Namespaces (21)

All 8 ClusterPolicy manifests and `argocd/kyverno-values-airgap.yaml` (`config.resourceFilters` and `config.webhooks.namespaceSelector`, with `config.resourceFiltersExcludeNamespaces: []`) exclude the same 21 namespaces:

- **Core platform namespaces (18)**: `kube-system`, `kube-public`, `kube-node-lease`, `kyverno`, `gke-system`, `gke-connect`, `gke-mcs`, `gdc-system`, `gpc-backup-system`, `anthos-identity-service`, `config-management-system`, `config-management-monitoring`, `resource-group-system`, `istio-system`, `istio-gateways`, `gmp-system`, `gmp-public`, `cert-manager`.
- **Bootstrap-deadlock safety namespaces (3)**: `vault`, `argocd`, `gitlab`. Excluding them keeps cold restarts and upgrades of the signing, GitOps, and CI control planes from deadlocking under Enforce. Remove them or replace them with scoped PolicyExceptions once their images are mirrored and pre-signed in Managed Harbor.

## Prerequisites

- **Kyverno CLI and controller**: v1.13.6+ (chart 3.3.9).
- **envsubst (gettext) and Bash**: Required by `scripts/render-manifests.sh` and `tests/test-policies.sh`, and inside `KYVERNO_CLI_CI_IMAGE` in GitLab CI.
- **Cosign**: v2+ with HashiCorp Vault Transit support (`hashivault://`). GitLab CI needs a shell-bearing wrapper image because upstream `cosign` is distroless.
- **Trivy**: v0.55+ (template references v0.58.2) supporting `--db-repository`, `--java-db-repository`, `--checks-bundle-repository`, `--skip-check-update`, `--input`, `--vex`, `--format cosign-vuln`, and `--format cyclonedx`.
- **ORAS CLI**: v1.2+ supporting `--to-oci-layout`, `--from-oci-layout`, `--from-ca-file`, `--to-ca-file`, and `oras resolve --ca-file`.
- **HashiCorp Vault TLS**: Turn on TLS (`tls_disable = 0`) or Istio mTLS before using `https://` and `VAULT_CACERT`. The base quickstart in [gitlab_vault_kms_installation_guide.md](../../docs/operations/gitlab_vault_kms_installation_guide.md) defaults to `tls_disable = 1`.
- **Optional local checks**: Python 3 with PyYAML (YAML syntax) and Conftest (`hardcoded_defaults` Rego check) inside `tests/test-policies.sh`.

> **Important:** The three `supply-chain/*.yaml` policies parameterize `${COSIGN_PUBLIC_KEY_PEM}` and fail closed during rendering unless `COSIGN_PUBLIC_KEY_FILE` points to a PEM public key file exported from your Vault Transit signing key (`ci/test-cosign.pub` is a discarded test-only key used exclusively by `tests/test-policies.sh`):
> ```bash
> cosign public-key --key hashivault://cosign-signing-key > /path/to/cosign-signing-key.pub
> ```

## Running Offline Policy Tests

Use [tests/test-policies.sh](./tests/test-policies.sh) as the test entrypoint. Because the policies are parameterized, running bare `kyverno test` against the raw `base/` directory fails. The script renders all 11 manifests into a temporary directory with [ci/test.env](./ci/test.env), verifies zero leftover `${...}` placeholders, runs `conftest` when installed, and then executes `kyverno test` and offline `kyverno apply`.

From `policy/kyverno/`:

```bash
./tests/test-policies.sh
```

Pass a Kyverno CLI binary outside `PATH`:

```bash
KYVERNO_BIN=/path/to/kyverno ./tests/test-policies.sh
```

Preview the air-gap mirror and re-sign workflow without network or registry writes (`--dry-run` falls back to a sample image and `harbor-app.ci.internal` when `--manifest` or `HARBOR_HOST` is omitted):

```bash
./ci/airgap-mirror-and-resign.sh --mode low-side --dry-run
./ci/airgap-mirror-and-resign.sh --mode high-side --dry-run
```

For a real `--mode high-side` run, supply `HARBOR_HOST` (or `--harbor-host`) and `VAULT_TOKEN`.

## Phased Rollout Plan (Phases 0-3)

This table matches the rollout roadmap in [container_supply_chain_security.md](../../docs/architecture/container_supply_chain_security.md).

| Phase | Scope | `validationFailureAction` | `failurePolicy` | Exit Criteria |
| :--- | :--- | :--- | :--- | :--- |
| Phase 0: Platform Bootstrap | Render (with `COSIGN_PUBLIC_KEY_FILE`) and deploy HA Kyverno (chart 3.3.9, `serviceMonitor.enabled: false`, `policyReportsCleanup.enabled: false`) on Standard clusters with `global.caCertificates.data` populated, cleanup RBAC on `policyexceptions`, Harbor baseline, and offline Trivy DBs (Path A IO weekly signature bundle plus Path B `trivy-db:2`, `trivy-java-db:1`, `trivy-checks:1`) | N/A | Ignore | All controller replicas Ready (3/2/2/2), PDBs and anti-affinity active, Harbor CA trust verified, zero webhook hits on the 21 excluded namespaces |
| Phase 1: Baseline Hygiene | Apply rendered `base/` policies and label workload namespaces with `pod-security.kubernetes.io/enforce: restricted` | Audit, then Enforce (`audit-secret-envfrom` stays Audit) | Ignore | Zero unexpected PolicyReport violations; approved waivers stored as time-bounded PolicyException PRs in namespace `kyverno` |
| Phase 2: Supply-Chain Shadow | Turn on CI quarantine scanning, `cosign copy` promotion, signing, and attestation (`ci/gitlab-ci-supply-chain.yml`), high-side quarantine mirroring, and rendered `supply-chain/` policies (`verifyDigest: false`, `mutateDigest: false`) | Audit | Ignore | All in-scope workload images in `${HARBOR_HOST}` (including Pattern D mirrors of any needed System Harbor or third-party images) signed by digest with CycloneDX SBOM and Trivy `cosign-vuln` attestation (`CRITICAL == 0`, age within `maxAge`: `168h` default, or `192h`-`216h` total on weekly DB sync) |
| Phase 3: Hardened Enforcement | Promote `supply-chain/` policies to Enforce (`verifyDigest: true` paired with `mutateDigest: true` or Git-pinned `@sha256:` digests via `require-image-digest-prod`), schedule re-scans inside `maxAge`, and tighten `vault`/`argocd`/`gitlab` exclusions once pre-signed | Enforce (`audit-secret-envfrom` stays Audit) | Fail (prod) / Ignore (non-prod) | Argo CD stays in sync (digest-pinned manifests or safe `[]?` `ignoreDifferences`), alerts configured for PolicyReports and webhook latency, break-glass runbook reviewed |

## Zero-Downtime Key Rotation

Rotating a Vault Transit key in place (`vault write -f transit/keys/cosign-signing-key/rotate`) immediately switches signing to version N+1. Under Enforce, Kyverno rejects builds signed before Argo CD syncs the new public key. Use one of the options below to avoid that race.

### Option A: Pre-stage a new named Vault Transit key (recommended)

1. Create a new key in Vault Transit (for example `cosign-signing-key-2027`, type `ecdsa-p256`, `exportable=false`, `allow_plaintext_backup=false`) and grant `cosign-signer-role` read and sign access.
2. Export its public key PEM (`cosign public-key --key hashivault://cosign-signing-key-2027`) and add a second `- keys:` entry under `attestors[].entries[]` (keeping `count: 1`) in all three `supply-chain/*.yaml` policies. See the commented block in [supply-chain/verify-image-signature.yaml](./supply-chain/verify-image-signature.yaml).
3. Render and sync all target clusters via Argo CD until every cluster trusts both keys.
4. Switch `VAULT_TRANSIT_KEY` in CI/CD and `--vault-key` in `airgap-mirror-and-resign.sh` to `cosign-signing-key-2027`.
5. Rebuild or re-sign active images and refresh their `vuln` and `cyclonedx` attestations with `--replace=true`.
6. After no running workload relies on the old key, remove its `- keys:` entry from the three `supply-chain/*.yaml` policies and disable the old key in Vault Transit.

### Option B: Pause CI signing during in-place rotation

Pause protected-ref CI signing pipelines before running `vault write -f transit/keys/cosign-signing-key/rotate`. Export the new public key version, add the dual-key entry to all three `supply-chain/*.yaml` policies, and wait for Argo CD to sync every cluster. Resume CI signing, then run steps 5 and 6 from Option A.

## Wiring Kyverno into `scripts/test-charts.sh`

In [scripts/test-charts.sh](../../scripts/test-charts.sh), step 3 runs `kubectl-validate`, step 4 runs `conftest`, and step 5 runs `check-helm-release-size.py`. Add Kyverno as step 6 so it reuses `"$rendered_file"` (including `ci/*-values.yaml` fixtures) instead of running a bare `helm template`.

The blueprint `ci/test-values.yaml` fixtures pull images from `registry.ci.internal`, while [ci/test.env](./ci/test.env) sets `HARBOR_HOST=harbor-app.ci.internal`. Because `--env-file` overrides caller environment variables, pass `HARBOR_HOST=registry.ci.internal` and `SYSTEM_HARBOR_HOST=harbor-sys.ci.internal` directly when rendering `base/*.yaml` so `restrict-image-registries` matches those fixtures.

```bash
# Run once before the chart loop (reuses TMP_RENDER_DIR and its EXIT trap):
KYVERNO_RENDER_DIR="${TMP_RENDER_DIR}/kyverno"
if [ -x "policy/kyverno/tests/test-policies.sh" ] && command -v kyverno >/dev/null 2>&1; then
  echo "Running Kyverno policy suite..."
  policy/kyverno/tests/test-policies.sh
  HARBOR_HOST=registry.ci.internal \
  SYSTEM_HARBOR_HOST=harbor-sys.ci.internal \
    policy/kyverno/scripts/render-manifests.sh \
      --out-dir "${KYVERNO_RENDER_DIR}" \
      policy/kyverno/base/*.yaml
fi

# Inside both branches of the per-chart loop, right after step 5 (run_release_size_check):
if [ -d "${KYVERNO_RENDER_DIR}/base" ] && [ -s "$rendered_file" ]; then
  echo ""
  echo "6. Kubernetes Admission & Supply-Chain Policy Check (kyverno apply)..."
  kyverno apply "${KYVERNO_RENDER_DIR}/base" --resource "$rendered_file" --audit-warn
  echo "Kyverno base policy check passed."
fi
```
