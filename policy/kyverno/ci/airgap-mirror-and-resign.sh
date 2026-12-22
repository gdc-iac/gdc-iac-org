#!/usr/bin/env bash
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

# Reference workflow for mirroring upstream container images, Trivy offline DBs
# (trivy-db, trivy-java-db, trivy-checks), and OCI attestations across an
# air-gap boundary into Google Distributed Cloud air-gapped (GDCag) Managed
# Harbor, then re-signing by digest with HashiCorp Vault Transit (backed by
# GDCag KMS AEADKey auto-unseal).
#
# Dual-path offline Trivy DB model:
#   - Path A (GDCag PLATFORM): IO weekly security-signature update bundle
#     (prerequisite for Managed Harbor vulnerability scanning) uploads
#     trivy-db:2 and trivy-java-db:1 to org-infra system Harbor weekly (or ad
#     hoc for urgent updates). It does not include trivy-checks:1.
#   - Path B (gdc-iac-org REC, implemented by this script): tenant ORAS mirror
#     publishes ${HARBOR_HOST}/security/{trivy-db:2,trivy-java-db:1,trivy-checks:1}
#     weekly or faster for CI and high-side quarantine scans. trivy-checks:1 is
#     required offline for 'trivy config' and 'trivy fs --scanners misconfig'.
#     This script does not trigger Managed Harbor's platform DB sync.
#   - Freshness (maxAge): verify-vuln-attestation.yaml defaults to 168h (7 days).
#     On a weekly DB sync, raise maxAge to 8 to 9 days total (for example 192h
#     to 216h) for a transfer and rebuild buffer.
#
# Two-stage execution:
#   1. --mode low-side  (connected staging host):
#        Verify upstream keyless Cosign signatures & optional manifest SHA256SUMS,
#        run Trivy CRITICAL gate, export images + OCI attachments and Trivy DB /
#        Java DB / checks OCI tarballs into --bundle-dir, and generate SHA256SUMS.
#   2. --mode high-side (air-gapped GDCag workstation / bastion):
#        Verify transfer bundle SHA256SUMS, push Trivy DB, Java DB, and checks
#        bundle to Managed Harbor via ORAS (--to-ca-file), load container images
#        into a quarantine/staging Harbor project first, verify the resolved
#        @sha256: digest via 'oras resolve', run offline Trivy scan (CRITICAL == 0),
#        promote passing images into --harbor-project via 'oras cp', re-sign by
#        immutable @sha256: digest via Vault Transit (--tlog-upload=false) with
#        provenance annotations on 'cosign sign', and attach vuln + CycloneDX
#        SBOM attestations via 'cosign attest --replace=true'.

set -euo pipefail

MODE=""
MANIFEST_FILE=""
BUNDLE_DIR="./airgap-bundle"
HARBOR_HOST="${HARBOR_HOST:-}"
STAGING_PROJECT="staging"
HARBOR_PROJECT="platform"
SECURITY_PROJECT="security"
VAULT_ADDR_ARG="${VAULT_ADDR:-https://vault.vault.svc.cluster.local:8200}"
VAULT_KEY="cosign-signing-key"
CA_BUNDLE="${SSL_CERT_FILE:-/etc/ssl/certs/gdc-internal-ca.pem}"
UPSTREAM_CHECKSUMS=""
OIDC_ISSUER_REGEX="^https://token\\.actions\\.githubusercontent\\.com$"
CERT_IDENTITY_REGEX="^https://github\\.com/kyverno/kyverno/\\.github/workflows/.*"
VERIFIED_BY="${USER:-airgap-operator}"
TRIVY_UPSTREAM_DB="ghcr.io/aquasecurity/trivy-db:2"
TRIVY_UPSTREAM_JAVA_DB="ghcr.io/aquasecurity/trivy-java-db:1"
TRIVY_UPSTREAM_CHECKS="ghcr.io/aquasecurity/trivy-checks:1"
SAMPLE_IMAGE="ghcr.io/kyverno/kyverno:v1.13.6@sha256:0000000000000000000000000000000000000000000000000000000000000000"
SKIP_UPSTREAM_VERIFY="false"
DRY_RUN="false"
TEMP_DIR=""

cleanup() {
  if [[ -n "${TEMP_DIR}" && -d "${TEMP_DIR}" ]]; then
    rm -rf "${TEMP_DIR}"
  fi
}
trap cleanup EXIT

usage() {
  cat <<'USAGE'
Usage: airgap-mirror-and-resign.sh --mode <low-side|high-side> [OPTIONS]

Required:
  --mode <low-side|high-side>   Execution side of the air-gap transfer workflow.

Options:
  --manifest <path>             Newline-delimited file of container images pinned
                                by digest (lines starting with '#' are ignored).
                                Optional under --dry-run (uses a sample image).
                                Example entry:
                                  ghcr.io/kyverno/kyverno:v1.13.6@sha256:<64-hex>
                                Note: For multi-vendor manifests with distinct
                                keyless OIDC identities, run one manifest per
                                vendor or extend this script to parse a TSV file
                                (image<TAB>oidc_issuer_regex<TAB>cert_id_regex).
  --bundle-dir <dir>            Transfer bundle directory (default: ./airgap-bundle).
  --harbor-host <host>          Target Managed Harbor hostname (required in
                                high-side mode via --harbor-host or HARBOR_HOST;
                                falls back to harbor-app.ci.internal under --dry-run).
  --staging-project <project>   Quarantine Harbor project used on high-side to
                                load and scan images BEFORE promotion
                                (default: staging).
  --harbor-project <project>    Trusted Harbor project receiving promoted,
                                scanned, and re-signed images (default: platform).
  --security-project <project>  Target Harbor project for Trivy DB/checks OCI
                                artifacts (default: security).
  --vault-addr <url>            HashiCorp Vault URL for high-side Transit signing
                                (default: https://vault.vault.svc.cluster.local:8200).
                                Requires TLS (or Istio mTLS) enabled on Vault.
  --vault-key <name>            Vault Transit signing key name
                                (default: cosign-signing-key).
  --ca-bundle <path>            Internal GDCag/Harbor/Vault root CA PEM bundle
                                (default: $SSL_CERT_FILE or /etc/ssl/certs/gdc-internal-ca.pem).
  --upstream-checksums <path>   Optional SHA256SUMS file to verify before low-side export.
  --oidc-issuer <regex>         Expected upstream Cosign keyless OIDC issuer regex.
  --cert-identity <regex>       Expected upstream Cosign keyless certificate identity regex.
  --verified-by <identity>      Value recorded in the 'low-side-verified-by' Cosign
                                signature annotation (default: $USER or airgap-operator).
  --skip-upstream-verify        Skip upstream keyless Cosign verify (use only for
                                upstream images verified via pinned digest/GPG instead).
  --dry-run                     Print commands without executing network/registry writes.
  -h, --help                    Show this help message and exit.

Environment (high-side):
  HARBOR_HOST                   Target Managed Harbor FQDN (alternative to
                                --harbor-host; required unless --dry-run).
  VAULT_TOKEN                   Short-lived Vault token with transit/sign and
                                transit/keys read permission (never commit to Git).
  SSL_CERT_FILE / VAULT_CACERT  Overridden with --ca-bundle when executing high-side.
USAGE
}

log() {
  printf '[%s] %s\n' "$(date -u +'%Y-%m-%dT%H:%M:%SZ')" "$*"
}

die() {
  printf 'ERROR: %s\n' "$*" >&2
  exit 1
}

run_cmd() {
  if [[ "${DRY_RUN}" == "true" ]]; then
    printf '[DRY-RUN]'
    printf ' %q' "$@"
    printf '\n'
  else
    "$@"
  fi
}

require_tools() {
  local missing=()
  for bin in "$@"; do
    if ! command -v "${bin}" >/dev/null 2>&1; then
      missing+=("${bin}")
    fi
  done
  if (( ${#missing[@]} > 0 )); then
    if [[ "${DRY_RUN}" == "true" ]]; then
      log "WARN: Missing tools in dry-run environment (ignored): ${missing[*]}"
    else
      die "Required tools not found in PATH: ${missing[*]}"
    fi
  fi
}

sanitize_name() {
  # Convert an OCI reference into a safe filesystem directory/tarball name.
  local ref="$1"
  printf '%s' "${ref}" | tr '/:@' '___'
}

read_manifest() {
  local file="$1"
  [[ -f "${file}" ]] || die "Manifest file not found: ${file}"
  local line
  while IFS= read -r line || [[ -n "${line}" ]]; do
    # Strip leading/trailing whitespace
    line="${line#"${line%%[![:space:]]*}"}"
    line="${line%"${line##*[![:space:]]}"}"
    [[ -z "${line}" || "${line}" == \#* ]] && continue
    IMAGES+=("${line}")
  done < "${file}"
  (( ${#IMAGES[@]} > 0 )) || die "No image references found in ${file}"
}

strip_registry_host() {
  # Strip the leading registry hostname ONLY when the first path segment looks
  # like a registry host (contains '.' or ':' or equals 'localhost'). Preserves
  # 2-segment Docker Hub references such as 'bitnami/kubectl:1.31.6@sha256:...'.
  local ref="$1"
  local no_digest="${ref%@sha256:*}"
  if [[ "${no_digest}" == */* ]]; then
    local first_seg="${no_digest%%/*}"
    if [[ "${first_seg}" == *.* || "${first_seg}" == *:* || "${first_seg}" == "localhost" ]]; then
      printf '%s' "${no_digest#*/}"
      return
    fi
  fi
  printf '%s' "${no_digest}"
}

require_pinned_digest() {
  local ref="$1"
  if [[ ! "${ref}" =~ ^.+@sha256:[0-9a-f]{64}$ ]]; then
    die "Image '${ref}' must be pinned by immutable @sha256:<64-hex> digest to prevent TOCTOU drift (resolve once with 'oras resolve' before mirroring)."
  fi
}

extract_digest() {
  local ref="$1"
  if [[ "${ref}" == *@sha256:* ]]; then
    printf 'sha256:%s' "${ref#*@sha256:}"
  else
    printf ''
  fi
}

ensure_tagged_ref() {
  # 'cosign load' requires a tagged target reference; synthesize a deterministic
  # tag for digest-only manifest entries.
  local host_and_path="$1"
  local digest="$2"
  local last_segment="${host_and_path##*/}"
  if [[ "${last_segment}" == *:* ]]; then
    printf '%s' "${host_and_path}"
  else
    local short_sha="${digest#sha256:}"
    short_sha="${short_sha:0:12}"
    printf '%s:sha256-%s' "${host_and_path}" "${short_sha:-imported}"
  fi
}

run_low_side() {
  require_tools cosign trivy oras sha256sum tar

  IMAGES=()
  if [[ -z "${MANIFEST_FILE}" ]]; then
    if [[ "${DRY_RUN}" == "true" ]]; then
      IMAGES=("${SAMPLE_IMAGE}")
      log "DRY-RUN: Using sample image reference because --manifest was omitted."
    else
      die "--manifest is required in low-side mode"
    fi
  else
    read_manifest "${MANIFEST_FILE}"
  fi

  local cache_dir
  if [[ "${DRY_RUN}" == "true" ]]; then
    cache_dir="/tmp/trivy-lowside-cache.dryrun"
  else
    TEMP_DIR="$(mktemp -d)"
    cache_dir="${TEMP_DIR}/trivy-cache"
  fi

  log "Starting LOW-SIDE verification and air-gap bundle export -> ${BUNDLE_DIR}"
  run_cmd mkdir -p "${BUNDLE_DIR}/images" "${BUNDLE_DIR}/trivy-db" "${BUNDLE_DIR}/reports" "${cache_dir}"

  if [[ -n "${UPSTREAM_CHECKSUMS}" ]]; then
    [[ -f "${UPSTREAM_CHECKSUMS}" ]] || die "Upstream checksum file not found: ${UPSTREAM_CHECKSUMS}"
    log "Verifying upstream manifest checksums (${UPSTREAM_CHECKSUMS})..."
    run_cmd sha256sum -c "${UPSTREAM_CHECKSUMS}"
  fi

  if [[ -n "${MANIFEST_FILE}" ]]; then
    run_cmd cp "${MANIFEST_FILE}" "${BUNDLE_DIR}/images.manifest"
  else
    log "DRY-RUN: Would write sample manifest to ${BUNDLE_DIR}/images.manifest"
  fi

  log "Updating low-side Trivy DB and Java DB cache (isolated temp dir)..."
  run_cmd trivy image --cache-dir "${cache_dir}" --download-db-only
  run_cmd trivy image --cache-dir "${cache_dir}" --download-java-db-only

  local img safe_id img_dir
  for img in "${IMAGES[@]}"; do
    require_pinned_digest "${img}"
    safe_id="$(sanitize_name "${img}")"
    img_dir="${BUNDLE_DIR}/images/${safe_id}"
    log "Processing upstream image: ${img}"

    if [[ "${SKIP_UPSTREAM_VERIFY}" != "true" ]]; then
      log "Verifying upstream keyless Cosign signature..."
      run_cmd cosign verify \
        --certificate-identity-regexp "${CERT_IDENTITY_REGEX}" \
        --certificate-oidc-issuer-regexp "${OIDC_ISSUER_REGEX}" \
        "${img}"
    else
      log "Skipping upstream keyless Cosign verification (--skip-upstream-verify set)."
    fi

    log "Saving low-side Trivy JSON report and enforcing CRITICAL == 0 gate..."
    run_cmd trivy image \
      --cache-dir "${cache_dir}" \
      --skip-db-update \
      --skip-java-db-update \
      --offline-scan \
      --format json \
      --output "${BUNDLE_DIR}/reports/${safe_id}.trivy.json" \
      "${img}"

    run_cmd trivy image \
      --cache-dir "${cache_dir}" \
      --skip-db-update \
      --skip-java-db-update \
      --offline-scan \
      --severity CRITICAL \
      --exit-code 1 \
      "${img}"

    log "Saving image + OCI signatures/attestations via cosign save..."
    run_cmd mkdir -p "${img_dir}"
    run_cmd cosign save "${img}" --dir "${img_dir}"
    run_cmd tar -cf "${BUNDLE_DIR}/images/${safe_id}.tar" -C "${BUNDLE_DIR}/images" "${safe_id}"
    run_cmd rm -rf "${img_dir}"
  done

  log "Exporting Trivy vulnerability DB (${TRIVY_UPSTREAM_DB}) as OCI layout archive..."
  run_cmd oras cp --to-oci-layout "${TRIVY_UPSTREAM_DB}" "${BUNDLE_DIR}/trivy-db/trivy-db-oci:2"
  run_cmd tar -cf "${BUNDLE_DIR}/trivy-db/trivy-db-oci.tar" -C "${BUNDLE_DIR}/trivy-db" trivy-db-oci
  run_cmd rm -rf "${BUNDLE_DIR}/trivy-db/trivy-db-oci"

  log "Exporting Trivy Java DB (${TRIVY_UPSTREAM_JAVA_DB}) as OCI layout archive..."
  run_cmd oras cp --to-oci-layout "${TRIVY_UPSTREAM_JAVA_DB}" "${BUNDLE_DIR}/trivy-db/trivy-java-db-oci:1"
  run_cmd tar -cf "${BUNDLE_DIR}/trivy-db/trivy-java-db-oci.tar" -C "${BUNDLE_DIR}/trivy-db" trivy-java-db-oci
  run_cmd rm -rf "${BUNDLE_DIR}/trivy-db/trivy-java-db-oci"

  log "Exporting Trivy misconfiguration checks bundle (${TRIVY_UPSTREAM_CHECKS}) as OCI layout archive..."
  run_cmd oras cp --to-oci-layout "${TRIVY_UPSTREAM_CHECKS}" "${BUNDLE_DIR}/trivy-db/trivy-checks-oci:1"
  run_cmd tar -cf "${BUNDLE_DIR}/trivy-db/trivy-checks-oci.tar" -C "${BUNDLE_DIR}/trivy-db" trivy-checks-oci
  run_cmd rm -rf "${BUNDLE_DIR}/trivy-db/trivy-checks-oci"

  log "Generating transfer bundle SHA256SUMS..."
  if [[ "${DRY_RUN}" == "true" ]]; then
    printf '[DRY-RUN] (cd %q && find images trivy-db reports images.manifest -type f | LC_ALL=C sort | xargs sha256sum > SHA256SUMS)\n' "${BUNDLE_DIR}"
  else
    (
      cd "${BUNDLE_DIR}"
      find images trivy-db reports images.manifest -type f | LC_ALL=C sort | xargs sha256sum > SHA256SUMS
    )
  fi

  log "LOW-SIDE bundle ready for cross-domain transfer: ${BUNDLE_DIR}"
}

run_high_side() {
  if [[ -z "${HARBOR_HOST}" ]]; then
    if [[ "${DRY_RUN}" == "true" ]]; then
      HARBOR_HOST="harbor-app.ci.internal"
      log "DRY-RUN: Using placeholder HARBOR_HOST=${HARBOR_HOST} because --harbor-host / HARBOR_HOST was omitted."
    else
      die "HARBOR_HOST is required in high-side mode (set HARBOR_HOST or pass --harbor-host)."
    fi
  fi

  if [[ "${STAGING_PROJECT}" == "${HARBOR_PROJECT}" ]]; then
    die "--staging-project and --harbor-project must be distinct so unscanned images stay quarantined."
  fi

  require_tools cosign trivy oras sha256sum tar

  export VAULT_ADDR="${VAULT_ADDR_ARG}"
  export SSL_CERT_FILE="${CA_BUNDLE}"
  export VAULT_CACERT="${CA_BUNDLE}"
  export COSIGN_YES="true"

  if [[ "${DRY_RUN}" != "true" ]]; then
    [[ -d "${BUNDLE_DIR}" ]] || die "Bundle directory not found: ${BUNDLE_DIR}"
    [[ -f "${BUNDLE_DIR}/SHA256SUMS" ]] || die "Missing ${BUNDLE_DIR}/SHA256SUMS — refusing unverified bundle."
    [[ -f "${CA_BUNDLE}" ]] || die "Internal CA bundle not found at ${CA_BUNDLE}"
    [[ -n "${VAULT_TOKEN:-}" ]] || die "VAULT_TOKEN must be set for high-side Vault Transit signing."
  fi

  local effective_manifest="${MANIFEST_FILE:-${BUNDLE_DIR}/images.manifest}"
  IMAGES=()
  if [[ "${DRY_RUN}" == "true" && ! -f "${effective_manifest}" ]]; then
    IMAGES=("${SAMPLE_IMAGE}")
    log "DRY-RUN: Using sample image reference because ${effective_manifest} does not exist yet."
  else
    read_manifest "${effective_manifest}"
  fi

  log "Starting HIGH-SIDE verification, quarantine scan, promotion, and Vault Transit re-signing..."
  log "Verifying transfer bundle integrity (SHA256SUMS)..."
  if [[ "${DRY_RUN}" == "true" ]]; then
    printf '[DRY-RUN] (cd %q && sha256sum -c SHA256SUMS)\n' "${BUNDLE_DIR}"
  else
    (cd "${BUNDLE_DIR}" && sha256sum -c SHA256SUMS)
  fi

  local work_dir trivy_cache
  if [[ "${DRY_RUN}" == "true" ]]; then
    work_dir="/tmp/airgap-highside-work.dryrun"
  else
    TEMP_DIR="$(mktemp -d)"
    work_dir="${TEMP_DIR}/work"
  fi
  trivy_cache="${work_dir}/trivy-cache"

  local harbor_trivy_db="${HARBOR_HOST}/${SECURITY_PROJECT}/trivy-db:2"
  local harbor_trivy_java_db="${HARBOR_HOST}/${SECURITY_PROJECT}/trivy-java-db:1"
  local harbor_trivy_checks="${HARBOR_HOST}/${SECURITY_PROJECT}/trivy-checks:1"

  run_cmd mkdir -p "${work_dir}" "${trivy_cache}"

  log "Pushing offline Trivy DB to ${harbor_trivy_db}..."
  run_cmd tar -xf "${BUNDLE_DIR}/trivy-db/trivy-db-oci.tar" -C "${work_dir}"
  run_cmd oras cp --from-oci-layout --to-ca-file "${CA_BUNDLE}" "${work_dir}/trivy-db-oci:2" "${harbor_trivy_db}"

  log "Pushing offline Trivy Java DB to ${harbor_trivy_java_db}..."
  run_cmd tar -xf "${BUNDLE_DIR}/trivy-db/trivy-java-db-oci.tar" -C "${work_dir}"
  run_cmd oras cp --from-oci-layout --to-ca-file "${CA_BUNDLE}" "${work_dir}/trivy-java-db-oci:1" "${harbor_trivy_java_db}"

  log "Pushing offline Trivy checks bundle to ${harbor_trivy_checks}..."
  run_cmd tar -xf "${BUNDLE_DIR}/trivy-db/trivy-checks-oci.tar" -C "${work_dir}"
  run_cmd oras cp --from-oci-layout --to-ca-file "${CA_BUNDLE}" "${work_dir}/trivy-checks-oci:1" "${harbor_trivy_checks}"

  log "Seeding local offline Trivy cache from Managed Harbor..."
  run_cmd trivy image --cache-dir "${trivy_cache}" --db-repository "${harbor_trivy_db}" --download-db-only
  run_cmd trivy image --cache-dir "${trivy_cache}" --java-db-repository "${harbor_trivy_java_db}" --download-java-db-only

  local img safe_id rel_path expected_digest staging_tag_ref staging_repo resolved_digest
  local staging_digest_ref target_tag_ref target_repo promoted_digest target_digest_ref
  local vuln_out sbom_out
  for img in "${IMAGES[@]}"; do
    require_pinned_digest "${img}"
    safe_id="$(sanitize_name "${img}")"
    rel_path="$(strip_registry_host "${img}")"
    expected_digest="$(extract_digest "${img}")"
    [[ -n "${expected_digest}" ]] || die "Could not extract expected @sha256: digest from '${img}'."

    staging_tag_ref="$(ensure_tagged_ref "${HARBOR_HOST}/${STAGING_PROJECT}/${rel_path}" "${expected_digest}")"
    staging_repo="${staging_tag_ref%:*}"
    target_tag_ref="$(ensure_tagged_ref "${HARBOR_HOST}/${HARBOR_PROJECT}/${rel_path}" "${expected_digest}")"
    target_repo="${target_tag_ref%:*}"

    log "Loading unscanned image into quarantine project: ${img} -> ${staging_tag_ref}..."
    run_cmd tar -xf "${BUNDLE_DIR}/images/${safe_id}.tar" -C "${work_dir}"
    run_cmd cosign load --dir "${work_dir}/${safe_id}" "${staging_tag_ref}"

    log "Resolving and verifying staged digest via oras resolve..."
    if [[ "${DRY_RUN}" == "true" ]]; then
      printf '[DRY-RUN] oras resolve --ca-file %q %q\n' "${CA_BUNDLE}" "${staging_tag_ref}"
      resolved_digest="${expected_digest}"
    else
      resolved_digest="$(oras resolve --ca-file "${CA_BUNDLE}" "${staging_tag_ref}")"
      if [[ "${resolved_digest}" != "${expected_digest}" ]]; then
        die "Digest mismatch for ${staging_tag_ref}: expected ${expected_digest}, resolved ${resolved_digest}"
      fi
    fi
    staging_digest_ref="${staging_repo}@${resolved_digest}"

    vuln_out="${work_dir}/${safe_id}.cosign-vuln.json"
    sbom_out="${work_dir}/${safe_id}.sbom.cdx.json"

    log "Running high-side offline Trivy scan in quarantine (${staging_digest_ref})..."
    run_cmd trivy image \
      --cache-dir "${trivy_cache}" \
      --skip-db-update \
      --skip-java-db-update \
      --offline-scan \
      --format cosign-vuln \
      --output "${vuln_out}" \
      "${staging_digest_ref}"

    run_cmd trivy image \
      --cache-dir "${trivy_cache}" \
      --skip-db-update \
      --skip-java-db-update \
      --offline-scan \
      --format cyclonedx \
      --output "${sbom_out}" \
      "${staging_digest_ref}"

    run_cmd trivy image \
      --cache-dir "${trivy_cache}" \
      --skip-db-update \
      --skip-java-db-update \
      --offline-scan \
      --severity CRITICAL \
      --exit-code 1 \
      "${staging_digest_ref}"

    log "Gate passed (CRITICAL == 0). Promoting ${staging_digest_ref} -> ${target_tag_ref}..."
    run_cmd oras cp \
      --from-ca-file "${CA_BUNDLE}" \
      --to-ca-file "${CA_BUNDLE}" \
      "${staging_digest_ref}" \
      "${target_tag_ref}"

    if [[ "${DRY_RUN}" == "true" ]]; then
      printf '[DRY-RUN] oras resolve --ca-file %q %q\n' "${CA_BUNDLE}" "${target_tag_ref}"
      promoted_digest="${resolved_digest}"
    else
      promoted_digest="$(oras resolve --ca-file "${CA_BUNDLE}" "${target_tag_ref}")"
      if [[ "${promoted_digest}" != "${resolved_digest}" ]]; then
        die "Promoted digest mismatch for ${target_tag_ref}: expected ${resolved_digest}, resolved ${promoted_digest}"
      fi
    fi
    target_digest_ref="${target_repo}@${promoted_digest}"

    log "Re-signing ${target_digest_ref} offline with Vault Transit key '${VAULT_KEY}'..."
    run_cmd cosign sign --yes \
      --tlog-upload=false \
      -a "upstream-ref=${img}" \
      -a "low-side-verified-by=${VERIFIED_BY}" \
      --key "hashivault://${VAULT_KEY}" \
      "${target_digest_ref}"

    # Note: 'cosign attest' does not accept '-a' (AnnotationOptions belongs only
    # to 'cosign sign'); provenance annotations stay on the signature above.
    log "Attaching high-side Trivy vulnerability attestation (--replace=true)..."
    run_cmd cosign attest --yes \
      --replace=true \
      --tlog-upload=false \
      --type vuln \
      --predicate "${vuln_out}" \
      --key "hashivault://${VAULT_KEY}" \
      "${target_digest_ref}"

    log "Attaching high-side CycloneDX JSON SBOM attestation (--replace=true)..."
    run_cmd cosign attest --yes \
      --replace=true \
      --tlog-upload=false \
      --type cyclonedx \
      --predicate "${sbom_out}" \
      --key "hashivault://${VAULT_KEY}" \
      "${target_digest_ref}"
  done

  log "HIGH-SIDE quarantine scan, promotion, and Vault Transit re-signing completed successfully."
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --mode)
      [[ $# -ge 2 ]] || die "--mode requires an argument"
      MODE="$2"
      shift 2
      ;;
    --manifest)
      [[ $# -ge 2 ]] || die "--manifest requires an argument"
      MANIFEST_FILE="$2"
      shift 2
      ;;
    --bundle-dir)
      [[ $# -ge 2 ]] || die "--bundle-dir requires an argument"
      BUNDLE_DIR="$2"
      shift 2
      ;;
    --harbor-host)
      [[ $# -ge 2 ]] || die "--harbor-host requires an argument"
      HARBOR_HOST="$2"
      shift 2
      ;;
    --staging-project)
      [[ $# -ge 2 ]] || die "--staging-project requires an argument"
      STAGING_PROJECT="$2"
      shift 2
      ;;
    --harbor-project)
      [[ $# -ge 2 ]] || die "--harbor-project requires an argument"
      HARBOR_PROJECT="$2"
      shift 2
      ;;
    --security-project)
      [[ $# -ge 2 ]] || die "--security-project requires an argument"
      SECURITY_PROJECT="$2"
      shift 2
      ;;
    --vault-addr)
      [[ $# -ge 2 ]] || die "--vault-addr requires an argument"
      VAULT_ADDR_ARG="$2"
      shift 2
      ;;
    --vault-key)
      [[ $# -ge 2 ]] || die "--vault-key requires an argument"
      VAULT_KEY="$2"
      shift 2
      ;;
    --ca-bundle)
      [[ $# -ge 2 ]] || die "--ca-bundle requires an argument"
      CA_BUNDLE="$2"
      shift 2
      ;;
    --upstream-checksums)
      [[ $# -ge 2 ]] || die "--upstream-checksums requires an argument"
      UPSTREAM_CHECKSUMS="$2"
      shift 2
      ;;
    --oidc-issuer)
      [[ $# -ge 2 ]] || die "--oidc-issuer requires an argument"
      OIDC_ISSUER_REGEX="$2"
      shift 2
      ;;
    --cert-identity)
      [[ $# -ge 2 ]] || die "--cert-identity requires an argument"
      CERT_IDENTITY_REGEX="$2"
      shift 2
      ;;
    --verified-by)
      [[ $# -ge 2 ]] || die "--verified-by requires an argument"
      VERIFIED_BY="$2"
      shift 2
      ;;
    --skip-upstream-verify)
      SKIP_UPSTREAM_VERIFY="true"
      shift
      ;;
    --dry-run)
      DRY_RUN="true"
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      die "Unknown argument: $1 (use --help for usage)"
      ;;
  esac
done

case "${MODE}" in
  low-side)
    run_low_side
    ;;
  high-side)
    run_high_side
    ;;
  "")
    usage >&2
    die "Missing required flag: --mode <low-side|high-side>"
    ;;
  *)
    die "Invalid --mode '${MODE}': expected 'low-side' or 'high-side'"
    ;;
esac
