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

if [ "${1:-}" = "-h" ] || [ "${1:-}" = "--help" ]; then
  cat <<EOF
Usage: REGISTRY_HOST=<harbor-host/project> $0

Required environment variables:
  REGISTRY_HOST   Target Harbor registry/project prefix (e.g., harbor.<org>.<zone>.<domain>/iac)

Optional environment variables:
  BRIDGE_TAG      Image tag for gdc-kms-bridge (default: 1.0.0)
  VAULT_TAG       Image tag for Vault mirror when PUSH_IMAGES=true (default: 1.15.0)
  BUILDER_IMAGE   Override Dockerfile BUILDER_IMAGE build-arg (for air-gapped mirrors)
  RUNTIME_IMAGE   Override Dockerfile RUNTIME_IMAGE build-arg (default: scratch)
  PUSH_IMAGES     Set to "true" to push images and mirror Vault (default: false)
EOF
  exit 0
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PATTERN_DIR="$(dirname "$SCRIPT_DIR")"
BRIDGE_SRC="${PATTERN_DIR}/src/gdc-kms-bridge"

: "${REGISTRY_HOST:?REGISTRY_HOST is required (e.g., REGISTRY_HOST=harbor.<org>.<zone>.<domain>/iac)}"
BRIDGE_TAG="${BRIDGE_TAG:-1.0.0}"
VAULT_TAG="${VAULT_TAG:-1.15.0}"

BUILD_ARGS=()
if [ -n "${BUILDER_IMAGE:-}" ]; then
  BUILD_ARGS+=(--build-arg "BUILDER_IMAGE=${BUILDER_IMAGE}")
fi
if [ -n "${RUNTIME_IMAGE:-}" ]; then
  BUILD_ARGS+=(--build-arg "RUNTIME_IMAGE=${RUNTIME_IMAGE}")
fi

echo "Building GDCag KMS Auto-Unseal Bridge (${REGISTRY_HOST}/gdc-kms-bridge:${BRIDGE_TAG})..."
docker build ${BUILD_ARGS[@]+"${BUILD_ARGS[@]}"} -t "${REGISTRY_HOST}/gdc-kms-bridge:${BRIDGE_TAG}" "${BRIDGE_SRC}"

if [ "${PUSH_IMAGES:-false}" = "true" ]; then
  echo "Pushing ${REGISTRY_HOST}/gdc-kms-bridge:${BRIDGE_TAG}..."
  docker push "${REGISTRY_HOST}/gdc-kms-bridge:${BRIDGE_TAG}"

  echo "Mirroring OSS hashicorp/vault:${VAULT_TAG} -> ${REGISTRY_HOST}/vault:${VAULT_TAG}..."
  docker pull "hashicorp/vault:${VAULT_TAG}"
  docker tag "hashicorp/vault:${VAULT_TAG}" "${REGISTRY_HOST}/vault:${VAULT_TAG}"
  docker push "${REGISTRY_HOST}/vault:${VAULT_TAG}"
fi

echo "Build complete for p11-vault!"
