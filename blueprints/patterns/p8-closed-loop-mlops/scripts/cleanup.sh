#!/bin/bash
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

set -euo pipefail

usage() {
  cat <<EOF
Usage: NAMESPACE=<namespace> $0 [--yes]

Required environment variables:
  NAMESPACE    Target Kubernetes namespace containing Pattern 8 resources

Optional environment variables:
  PROJECT_ID   Project ID used only to display the optional bucket cleanup reminder
  BUCKET_NAME  Bucket name used only to display the optional bucket cleanup reminder

Options:
  -y, --yes    Skip interactive confirmation prompt (required for non-interactive runs)
  -h, --help   Show this help message
EOF
}

AUTO_APPROVE="false"

for arg in "$@"; do
  case "${arg}" in
    -y|--yes)
      AUTO_APPROVE="true"
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Error: Unknown option: ${arg}" >&2
      usage >&2
      exit 1
      ;;
  esac
done

: "${NAMESPACE:?NAMESPACE is required (e.g., NAMESPACE=my-mlops-ns $0)}"

PROJECT_ID="${PROJECT_ID:-}"
if [ -z "${PROJECT_ID}" ] && [ -z "${BUCKET_NAME:-}" ] && command -v gcloud >/dev/null 2>&1; then
  PROJECT_ID="$(gcloud config get-value project 2>/dev/null || true)"
  if [ "${PROJECT_ID}" = "(unset)" ]; then
    PROJECT_ID=""
  fi
fi
BUCKET_NAME="${BUCKET_NAME:-${PROJECT_ID:+${PROJECT_ID}-mlops-data}}"

echo "⚠️  WARNING: This will delete Pattern 8 jobs, manifests, Postgres PVCs, and secrets in namespace '${NAMESPACE}'."
if [ "${AUTO_APPROVE}" != "true" ]; then
  if [ ! -t 0 ]; then
    echo "Error: refusing to clean up Pattern 8 resources in '${NAMESPACE}' non-interactively without --yes." >&2
    exit 1
  fi
  read -r -p "Type 'yes' to confirm cleanup in namespace '${NAMESPACE}': " confirm
  if [ "${confirm}" != "yes" ]; then
    echo "Aborted."
    exit 1
  fi
fi

echo "Cleaning up Pattern 8 resources in namespace '${NAMESPACE}'..."

# 1. Delete Kubernetes Resources
kubectl delete job training-pipeline -n "${NAMESPACE}" --ignore-not-found=true
if [ -d "p8-closed-loop-mlops/manifests/gcp" ]; then
  kubectl delete -f p8-closed-loop-mlops/manifests/gcp/ -n "${NAMESPACE}" --ignore-not-found=true
fi

# Cleanup Persistent Volumes
kubectl delete pvc -l app=postgres -n "${NAMESPACE}" --ignore-not-found=true

# 2. Delete Secrets
kubectl delete secret mlops-secrets -n "${NAMESPACE}" --ignore-not-found=true

# 3. Bucket Cleanup (Optional)
echo "----------------------------------------------------------------"
if [ -n "${BUCKET_NAME}" ]; then
  echo "NOTE: Object storage bucket '${BUCKET_NAME}' was NOT deleted."
  echo "To delete it, remove the bucket using your environment's S3/storage CLI."
else
  echo "NOTE: Object storage bucket was NOT deleted."
fi
echo "----------------------------------------------------------------"

echo "Cleanup complete!"
