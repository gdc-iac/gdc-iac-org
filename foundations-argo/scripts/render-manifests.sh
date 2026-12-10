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

# Renders parameterized foundations-argo manifests using envsubst with an explicit
# variable allowlist (preserving embedded shell variables inside cluster-sync-cronjob.yaml).

set -euo pipefail

usage() {
  cat <<EOF
Usage: $0 [--out-dir DIR] [MANIFEST ...]

Renders foundations-argo manifests (default: argocd-cm.yaml, appproject.yaml,
cluster-sync-cronjob.yaml, root-app.yaml, applicationset.yaml) with required
org/zone/endpoint environment variables.

Required environment variables:
  ENV_NAME                     Target environment name (e.g., dev, stg, prd)
  ZONE_NAME                    Target GDC zone name (e.g., us-east1-a)
  GLOBAL_API_URL               GDC Global API URL (e.g., https://global-api.<org>.<zone>.<domain>)
  ZONAL_API_URL                GDC Zonal Management API URL
  USER_CLUSTER_API_URL         Target User Cluster API URL
  GIT_REPO_URL                 Landing zone Git repository URL
  OCI_CHARTS_REPO_URL          Harbor OCI chart repository URL
  ARGOCD_SYNC_SIGNER_IMAGE     Mirrored image for cluster-sync sign-sts-jwt initContainer
  ARGOCD_SYNC_RECONCILER_IMAGE Mirrored image for cluster-sync reconcile-secrets container

Optional environment variables:
  GIT_TARGET_REVISION          Git branch/tag/SHA (default: main)
  APPS_VALUES_FILE             Environment values file passed to apps/ chart (default: environments/\${ENV_NAME}/values.yaml)
  PROJECTS_APP_NAME            Argo CD projects Application name (default: \${ENV_NAME}-1-projects)
  GLOBAL_CLUSTER_NAME          Argo CD cluster alias (default: gdc-global)
  GLOBAL_PROJECTS_CLUSTER_NAME Argo CD cluster alias (default: gdc-global-projects)
  ZONAL_CLUSTER_NAME           Argo CD cluster alias (default: gdc-\${ZONE_NAME})
  ZONAL_PROJECTS_CLUSTER_NAME  Argo CD cluster alias (default: gdc-\${ZONE_NAME}-projects)
  USER_SHARED_CLUSTER_NAME     Argo CD cluster alias (default: gdc-user-shared)

Options:
  --out-dir DIR                Write rendered manifests to DIR (default: print to stdout separated by ---)
  -h, --help                   Show this help message
EOF
}

OUT_DIR=""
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

if ! command -v envsubst >/dev/null 2>&1; then
  echo "Error: envsubst (gettext) is required to render manifests." >&2
  exit 1
fi

: "${ENV_NAME:?ENV_NAME is required}"
: "${ZONE_NAME:?ZONE_NAME is required}"
: "${GLOBAL_API_URL:?GLOBAL_API_URL is required}"
: "${ZONAL_API_URL:?ZONAL_API_URL is required}"
: "${USER_CLUSTER_API_URL:?USER_CLUSTER_API_URL is required}"
: "${GIT_REPO_URL:?GIT_REPO_URL is required}"
: "${OCI_CHARTS_REPO_URL:?OCI_CHARTS_REPO_URL is required}"
: "${ARGOCD_SYNC_SIGNER_IMAGE:?ARGOCD_SYNC_SIGNER_IMAGE is required}"
: "${ARGOCD_SYNC_RECONCILER_IMAGE:?ARGOCD_SYNC_RECONCILER_IMAGE is required}"

export ENV_NAME ZONE_NAME GLOBAL_API_URL ZONAL_API_URL USER_CLUSTER_API_URL
export GIT_REPO_URL OCI_CHARTS_REPO_URL ARGOCD_SYNC_SIGNER_IMAGE ARGOCD_SYNC_RECONCILER_IMAGE
export GIT_TARGET_REVISION="${GIT_TARGET_REVISION:-main}"
export APPS_VALUES_FILE="${APPS_VALUES_FILE:-environments/${ENV_NAME}/values.yaml}"
export PROJECTS_APP_NAME="${PROJECTS_APP_NAME:-${ENV_NAME}-1-projects}"
export GLOBAL_CLUSTER_NAME="${GLOBAL_CLUSTER_NAME:-gdc-global}"
export GLOBAL_PROJECTS_CLUSTER_NAME="${GLOBAL_PROJECTS_CLUSTER_NAME:-gdc-global-projects}"
export ZONAL_CLUSTER_NAME="${ZONAL_CLUSTER_NAME:-gdc-${ZONE_NAME}}"
export ZONAL_PROJECTS_CLUSTER_NAME="${ZONAL_PROJECTS_CLUSTER_NAME:-gdc-${ZONE_NAME}-projects}"
export USER_SHARED_CLUSTER_NAME="${USER_SHARED_CLUSTER_NAME:-gdc-user-shared}"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ARGO_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"

if [ "${#MANIFESTS[@]}" -eq 0 ]; then
  MANIFESTS=(
    "argocd-cm.yaml"
    "appproject.yaml"
    "cluster-sync-cronjob.yaml"
    "root-app.yaml"
    "applicationset.yaml"
  )
fi

# Explicit allowlist prevents envsubst from expanding embedded bash variables inside cluster-sync-cronjob.yaml.
# shellcheck disable=SC2016
SUBST_VARS='${ENV_NAME} ${ZONE_NAME} ${GLOBAL_API_URL} ${ZONAL_API_URL} ${USER_CLUSTER_API_URL} ${GIT_REPO_URL} ${GIT_TARGET_REVISION} ${OCI_CHARTS_REPO_URL} ${ARGOCD_SYNC_SIGNER_IMAGE} ${ARGOCD_SYNC_RECONCILER_IMAGE} ${APPS_VALUES_FILE} ${PROJECTS_APP_NAME} ${GLOBAL_CLUSTER_NAME} ${GLOBAL_PROJECTS_CLUSTER_NAME} ${ZONAL_CLUSTER_NAME} ${ZONAL_PROJECTS_CLUSTER_NAME} ${USER_SHARED_CLUSTER_NAME}'

if [ -n "${OUT_DIR}" ]; then
  mkdir -p "${OUT_DIR}"
fi

for manifest in "${MANIFESTS[@]}"; do
  src="${ARGO_DIR}/${manifest}"
  if [ ! -f "${src}" ]; then
    echo "Error: Manifest not found: ${src}" >&2
    exit 1
  fi
  if [ -n "${OUT_DIR}" ]; then
    envsubst "${SUBST_VARS}" < "${src}" > "${OUT_DIR}/$(basename "${manifest}")"
    echo "Rendered ${OUT_DIR}/$(basename "${manifest}")"
  else
    echo "---"
    envsubst "${SUBST_VARS}" < "${src}"
  fi
done
