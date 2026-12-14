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

YES=false
for arg in "$@"; do
  case "${arg}" in
    --yes|-y) YES=true ;;
    *)
      echo "ERROR: Unknown argument '${arg}'. Usage: $0 [--yes]" >&2
      exit 1
      ;;
  esac
done

NAMESPACE="${NAMESPACE:?Set NAMESPACE to the target Pattern 4 namespace}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PATTERN_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"

if [ "${YES}" != "true" ]; then
  if [ ! -t 0 ]; then
    echo "ERROR: Refusing destructive cleanup in non-interactive shell without --yes." >&2
    exit 1
  fi
  read -r -p "Delete Pattern 4 (p4-event-driven-kafka) resources in namespace '${NAMESPACE}'? Type 'yes' to confirm: " CONFIRM
  if [ "${CONFIRM}" != "yes" ]; then
    echo "Aborted."
    exit 1
  fi
fi

echo "Cleaning up Pattern 4 resources in namespace '${NAMESPACE}'..."

# 1. Delete Kubernetes Resources
kubectl delete -f "${PATTERN_DIR}/manifests/apps/" -n "${NAMESPACE}" --ignore-not-found=true

# Cleanup Persistent Volumes
kubectl delete pvc -l app=postgres -n "${NAMESPACE}" --ignore-not-found=true

# Cleanup temporary test producer pod if it still exists
kubectl delete pod kafka-producer-test -n "${NAMESPACE}" --ignore-not-found=true

# 2. Delete Secrets
kubectl delete secret event-db-credentials -n "${NAMESPACE}" --ignore-not-found=true

echo "Cleanup complete!"
