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

# Renders parameterized policy/kyverno manifests using envsubst with an explicit
# variable allowlist. Preserves Argo CD's $values reference in
# argocd/kyverno-application.yaml and all Kyverno {{ ... }} JMESPath expressions.
# Mirrors foundations-argo/scripts/render-manifests.sh.

set -euo pipefail

usage() {
  cat <<EOF
Usage: $0 [--out-dir DIR] [--env-file FILE] [MANIFEST ...]

Renders policy/kyverno manifests (default: all 11 YAML files under base/,
supply-chain/, exceptions/, and argocd/) with an explicit envsubst allowlist.
MANIFEST arguments may be relative to policy/kyverno/ (e.g.,
base/restrict-image-registries.yaml) or paths under policy/kyverno/ relative to
the current working directory (e.g., policy/kyverno/base/*.yaml).

Required environment variables (checked only when referenced by the selected
manifests; all four are required when rendering the full default set):
  HARBOR_HOST           Project/tenant Managed Harbor FQDN
                        (e.g., harbor001-<project>.<org>.<zone>.<domain>).
                        Also required if OCI_CHARTS_REPO_URL is referenced and unset.
  SYSTEM_HARBOR_HOST    Shared/org system Harbor FQDN
                        (e.g., harbor.<org>.<zone>.<domain>).
  GIT_REPO_URL          Downstream GitOps repository URL
                        (e.g., https://gitlab.<org>.<zone>.<domain>/platform/landing-argo.git).
  EXCEPTION_APPROVER    Approver identity for PolicyException metadata
                        (e.g., platform-security-review@<org-domain>).
  COSIGN_PUBLIC_KEY_FILE
                        Path to PEM-encoded Vault Transit ECDSA public key file
                        for supply-chain/verify-*.yaml (exported via
                        'cosign public-key --key hashivault://cosign-signing-key').
                        Relative paths resolve against CWD first, then policy/kyverno/.

Optional environment variables:
  OCI_CHARTS_REPO_URL   Scheme-less Harbor OCI chart repository URL, no oci://
                        (default: \${HARBOR_HOST}/platform-charts).
  GIT_TARGET_REVISION   Git branch, tag, or SHA (default: main).
  ARGOCD_PROJECT        Argo CD AppProject name (default: gdc-foundations).
  KYVERNO_VALUES_FILE   Path to rendered values file inside GIT_REPO_URL, used as
                        \$values/\${KYVERNO_VALUES_FILE}
                        (default: policy/kyverno/argocd/kyverno-values-airgap.yaml).

Options:
  --out-dir DIR         Write rendered manifests to DIR, preserving relative
                        subdirectories (base/, supply-chain/, exceptions/,
                        argocd/). Default: print to stdout separated by ---.
  --env-file FILE       Source KEY=VALUE assignments from FILE before checking
                        required variables, overriding matching variables in the
                        caller environment (see env.example and ci/test.env).
  -h, --help            Show this help message.
EOF
}

OUT_DIR=""
ENV_FILE=""
MANIFESTS=()

while [ $# -gt 0 ]; do
  case "$1" in
    --out-dir)
      if [ $# -lt 2 ]; then
        echo "Error: --out-dir requires a directory path." >&2
        exit 1
      fi
      OUT_DIR="$2"
      shift 2
      ;;
    --out-dir=*)
      OUT_DIR="${1#*=}"
      shift
      ;;
    --env-file)
      if [ $# -lt 2 ]; then
        echo "Error: --env-file requires a file path." >&2
        exit 1
      fi
      ENV_FILE="$2"
      shift 2
      ;;
    --env-file=*)
      ENV_FILE="${1#*=}"
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    -*)
      echo "Error: Unknown option: $1" >&2
      usage >&2
      exit 1
      ;;
    *)
      MANIFESTS+=("$1")
      shift
      ;;
  esac
done

TMP_WORK_DIR="$(mktemp -d)"
cleanup() {
  rm -rf "${TMP_WORK_DIR}"
}
trap cleanup EXIT

if [ -n "${ENV_FILE}" ]; then
  if [ ! -f "${ENV_FILE}" ]; then
    echo "Error: Env file not found: ${ENV_FILE}" >&2
    exit 1
  fi
  # Strip CR (\r) before sourcing so Windows CRLF .env files never inject
  # carriage returns into rendered YAML manifests.
  clean_env_file="${TMP_WORK_DIR}/clean.env"
  tr -d '\r' < "${ENV_FILE}" > "${clean_env_file}"
  set -a
  # shellcheck disable=SC1090
  . "${clean_env_file}"
  set +a
fi

validate_scalar() {
  local name="$1"
  local val="$2"
  if [ -z "${val}" ]; then
    echo "Error: ${name} must not be empty." >&2
    exit 1
  fi
  case "${val}" in
    *'<'*|*'>'*)
      echo "Error: ${name} still contains unedited '<...>' placeholder text: ${val}" >&2
      exit 1
      ;;
    *$'\r'*|*$'\n'*|*[[:space:]]*|*'"'*|*"'"*)
      echo "Error: ${name} contains invalid whitespace, newline, or quote characters: ${val}" >&2
      exit 1
      ;;
  esac
}

validate_registry_host() {
  local name="$1"
  local val="$2"
  validate_scalar "${name}" "${val}"
  case "${val}" in
    *://* | */*)
      echo "Error: ${name} must be a bare host[:port] without scheme or path: ${val}" >&2
      exit 1
      ;;
  esac
  if [[ ! "${val}" =~ ^[A-Za-z0-9.-]+(:[0-9]{1,5})?$ ]]; then
    echo "Error: ${name} is not a valid host[:port]: ${val}" >&2
    exit 1
  fi
}

validate_git_repo_url() {
  local val="$1"
  validate_scalar "GIT_REPO_URL" "${val}"
  case "${val}" in
    https://* | http://* | ssh://* | git@*:* ) ;;
    *)
      echo "Error: GIT_REPO_URL must start with https://, http://, ssh://, or git@host:path: ${val}" >&2
      exit 1
      ;;
  esac
}

if ! command -v envsubst >/dev/null 2>&1; then
  echo "Error: envsubst (gettext) is required to render manifests." >&2
  exit 1
fi

resolve_physical_file() {
  local target="$1"
  local dir link
  while [ -L "${target}" ]; do
    dir="$(cd "$(dirname "${target}")" && pwd -P)"
    link="$(readlink "${target}")"
    case "${link}" in
      /*) target="${link}" ;;
      *)  target="${dir}/${link}" ;;
    esac
  done
  dir="$(cd "$(dirname "${target}")" && pwd -P)"
  printf '%s/%s\n' "${dir}" "$(basename "${target}")"
}

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
KYVERNO_DIR="$(cd "${SCRIPT_DIR}/.." && pwd -P)"

if [ "${#MANIFESTS[@]}" -eq 0 ]; then
  MANIFESTS=(
    "base/audit-secret-envfrom.yaml"
    "base/disallow-mutable-tags.yaml"
    "base/disallow-secret-subpath.yaml"
    "base/pod-security-restricted.yaml"
    "base/restrict-image-registries.yaml"
    "supply-chain/verify-image-signature.yaml"
    "supply-chain/verify-sbom-attestation.yaml"
    "supply-chain/verify-vuln-attestation.yaml"
    "exceptions/policy-exception-example.yaml"
    "argocd/kyverno-application.yaml"
    "argocd/kyverno-values-airgap.yaml"
  )
fi

RESOLVED_SRCS=()
RESOLVED_RELS=()

for manifest in "${MANIFESTS[@]}"; do
  if [ -f "${KYVERNO_DIR}/${manifest}" ]; then
    candidate="${KYVERNO_DIR}/${manifest}"
  elif [ -f "${manifest}" ]; then
    candidate="${manifest}"
  else
    echo "Error: Manifest not found: ${manifest}" >&2
    exit 1
  fi

  abs_src="$(resolve_physical_file "${candidate}")"
  case "${abs_src}" in
    "${KYVERNO_DIR}/"*)
      rel="${abs_src#"${KYVERNO_DIR}/"}"
      ;;
    *)
      echo "Error: Manifest must reside under ${KYVERNO_DIR}: ${manifest}" >&2
      exit 1
      ;;
  esac

  RESOLVED_SRCS+=("${abs_src}")
  RESOLVED_RELS+=("${rel}")
done

# Require only variables referenced by the selected manifests so callers
# rendering a subset (for example base/*.yaml in CI) do not need dummy values
# for unrelated manifests.
need_harbor="false"
need_sys_harbor="false"
need_git_repo="false"
need_approver="false"
need_oci_charts="false"
need_cosign_key="false"

# shellcheck disable=SC2016
if grep -qF '${HARBOR_HOST}' "${RESOLVED_SRCS[@]}"; then
  need_harbor="true"
fi
# shellcheck disable=SC2016
if grep -qF '${OCI_CHARTS_REPO_URL}' "${RESOLVED_SRCS[@]}"; then
  need_oci_charts="true"
  if [ -z "${OCI_CHARTS_REPO_URL:-}" ]; then
    need_harbor="true"
  fi
fi
# shellcheck disable=SC2016
if grep -qF '${SYSTEM_HARBOR_HOST}' "${RESOLVED_SRCS[@]}"; then
  need_sys_harbor="true"
fi
# shellcheck disable=SC2016
if grep -qF '${GIT_REPO_URL}' "${RESOLVED_SRCS[@]}"; then
  need_git_repo="true"
fi
# shellcheck disable=SC2016
if grep -qF '${EXCEPTION_APPROVER}' "${RESOLVED_SRCS[@]}"; then
  need_approver="true"
fi
# shellcheck disable=SC2016
if grep -qF '${COSIGN_PUBLIC_KEY_PEM}' "${RESOLVED_SRCS[@]}"; then
  need_cosign_key="true"
fi

if [ "${need_harbor}" = "true" ]; then
  : "${HARBOR_HOST:?HARBOR_HOST is required}"
  validate_registry_host "HARBOR_HOST" "${HARBOR_HOST}"
  export HARBOR_HOST
fi
if [ "${need_sys_harbor}" = "true" ]; then
  : "${SYSTEM_HARBOR_HOST:?SYSTEM_HARBOR_HOST is required}"
  validate_registry_host "SYSTEM_HARBOR_HOST" "${SYSTEM_HARBOR_HOST}"
  export SYSTEM_HARBOR_HOST
fi
if [ "${need_git_repo}" = "true" ]; then
  : "${GIT_REPO_URL:?GIT_REPO_URL is required}"
  validate_git_repo_url "${GIT_REPO_URL}"
  export GIT_REPO_URL
fi
if [ "${need_approver}" = "true" ]; then
  : "${EXCEPTION_APPROVER:?EXCEPTION_APPROVER is required}"
  validate_scalar "EXCEPTION_APPROVER" "${EXCEPTION_APPROVER}"
  export EXCEPTION_APPROVER
fi

COSIGN_KEY_LINES=()
if [ "${need_cosign_key}" = "true" ]; then
  : "${COSIGN_PUBLIC_KEY_FILE:?COSIGN_PUBLIC_KEY_FILE is required when rendering supply-chain/ policies}"
  validate_scalar "COSIGN_PUBLIC_KEY_FILE" "${COSIGN_PUBLIC_KEY_FILE}"
  if [ -f "${COSIGN_PUBLIC_KEY_FILE}" ]; then
    cosign_key_path="${COSIGN_PUBLIC_KEY_FILE}"
  elif [ -f "${KYVERNO_DIR}/${COSIGN_PUBLIC_KEY_FILE}" ]; then
    cosign_key_path="${KYVERNO_DIR}/${COSIGN_PUBLIC_KEY_FILE}"
  else
    echo "Error: COSIGN_PUBLIC_KEY_FILE not found: ${COSIGN_PUBLIC_KEY_FILE}" >&2
    exit 1
  fi
  clean_key_file="${TMP_WORK_DIR}/cosign.pub"
  tr -d '\r' < "${cosign_key_path}" > "${clean_key_file}"
  if ! grep -q '^-----BEGIN PUBLIC KEY-----$' "${clean_key_file}" \
    || ! grep -q '^-----END PUBLIC KEY-----$' "${clean_key_file}"; then
    echo "Error: COSIGN_PUBLIC_KEY_FILE must contain a PEM PUBLIC KEY block: ${cosign_key_path}" >&2
    exit 1
  fi
  while IFS= read -r pem_line || [ -n "${pem_line}" ]; do
    [ -z "${pem_line}" ] && continue
    COSIGN_KEY_LINES+=("${pem_line}")
  done < "${clean_key_file}"
fi

if [ "${need_oci_charts}" = "true" ] && [ -z "${OCI_CHARTS_REPO_URL:-}" ]; then
  OCI_CHARTS_REPO_URL="${HARBOR_HOST}/platform-charts"
fi
if [ -n "${OCI_CHARTS_REPO_URL:-}" ]; then
  validate_scalar "OCI_CHARTS_REPO_URL" "${OCI_CHARTS_REPO_URL}"
  case "${OCI_CHARTS_REPO_URL}" in
    *://*)
      echo "Error: OCI_CHARTS_REPO_URL must be scheme-less (omit 'oci://' or 'https://'): ${OCI_CHARTS_REPO_URL}" >&2
      exit 1
      ;;
  esac
fi

GIT_TARGET_REVISION="${GIT_TARGET_REVISION:-main}"
ARGOCD_PROJECT="${ARGOCD_PROJECT:-gdc-foundations}"
KYVERNO_VALUES_FILE="${KYVERNO_VALUES_FILE:-policy/kyverno/argocd/kyverno-values-airgap.yaml}"
validate_scalar "GIT_TARGET_REVISION" "${GIT_TARGET_REVISION}"
validate_scalar "ARGOCD_PROJECT" "${ARGOCD_PROJECT}"
validate_scalar "KYVERNO_VALUES_FILE" "${KYVERNO_VALUES_FILE}"

export OCI_CHARTS_REPO_URL="${OCI_CHARTS_REPO_URL:-}"
export GIT_TARGET_REVISION
export ARGOCD_PROJECT
export KYVERNO_VALUES_FILE

# Explicit allowlist prevents envsubst from expanding Argo CD's $values ref or
# any other dollar-prefixed tokens. COSIGN_PUBLIC_KEY_PEM is injected separately
# below so multiline PEM lines preserve exact YAML block-scalar indentation.
# shellcheck disable=SC2016
SUBST_VARS='${HARBOR_HOST} ${SYSTEM_HARBOR_HOST} ${GIT_REPO_URL} ${EXCEPTION_APPROVER} ${OCI_CHARTS_REPO_URL} ${GIT_TARGET_REVISION} ${ARGOCD_PROJECT} ${KYVERNO_VALUES_FILE}'

render_one() {
  local src_file="$1"
  local tmp_out="$2"
  local tmp_stage="${TMP_WORK_DIR}/stage.yaml"

  envsubst "${SUBST_VARS}" < "${src_file}" > "${tmp_stage}"

  if [ "${need_cosign_key}" = "true" ]; then
    : > "${tmp_out}"
    local line indent pem_line
    while IFS= read -r line || [ -n "${line}" ]; do
      if [[ "${line}" =~ ^([[:space:]]*)\$\{COSIGN_PUBLIC_KEY_PEM\}[[:space:]]*$ ]]; then
        indent="${BASH_REMATCH[1]}"
        for pem_line in "${COSIGN_KEY_LINES[@]}"; do
          printf '%s%s\n' "${indent}" "${pem_line}" >> "${tmp_out}"
        done
      else
        printf '%s\n' "${line}" >> "${tmp_out}"
      fi
    done < "${tmp_stage}"
  else
    cp "${tmp_stage}" "${tmp_out}"
  fi

  # Assert zero leftover ${...} placeholders remain while keeping unbraced $values/.
  # shellcheck disable=SC2016
  if grep -nE '\$\{[^}]*\}' "${tmp_out}" >&2; then
    echo "Error: Unexpanded \${...} placeholder(s) remain after rendering ${src_file}." >&2
    exit 1
  fi
}

if [ -n "${OUT_DIR}" ]; then
  mkdir -p "${OUT_DIR}"
  abs_out_dir="$(cd "${OUT_DIR}" && pwd -P)"
  if [ "${abs_out_dir}" = "${KYVERNO_DIR}" ]; then
    echo "Error: --out-dir must not equal ${KYVERNO_DIR} (refusing to overwrite source manifests in place)." >&2
    exit 1
  fi
fi

for i in "${!RESOLVED_SRCS[@]}"; do
  src="${RESOLVED_SRCS[$i]}"
  rel="${RESOLVED_RELS[$i]}"
  tmp_rendered="${TMP_WORK_DIR}/rendered_${i}.yaml"
  render_one "${src}" "${tmp_rendered}"
  if [ -n "${OUT_DIR}" ]; then
    dest="${OUT_DIR}/${rel}"
    dest_dir="$(dirname "${dest}")"
    mkdir -p "${dest_dir}"
    if [ -e "${dest}" ] || [ -L "${dest}" ]; then
      abs_dest="$(resolve_physical_file "${dest}")"
    else
      abs_dest="$(cd "${dest_dir}" && pwd -P)/$(basename "${dest}")"
    fi
    if [ "${abs_dest}" = "${src}" ]; then
      echo "Error: Refusing to overwrite source manifest in place: ${src}" >&2
      exit 1
    fi
    cp "${tmp_rendered}" "${dest}"
    echo "Rendered ${dest}"
  else
    echo "---"
    cat "${tmp_rendered}"
  fi
done
