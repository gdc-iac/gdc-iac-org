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

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PATTERN_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"

# Auto-detect promoted/staged (`blueprints/patterns/p15-job-orchestrator` -> `../../common-scripts/package-for-gdc.sh`)
# vs development (`p15-job-orchestrator` -> `../scripts/package-for-gdc.sh`) repository layouts.
if [[ -x "${PATTERN_DIR}/../../common-scripts/package-for-gdc.sh" ]]; then
  PROD_ROOT="$(cd "${PATTERN_DIR}/../.." && pwd)"
  PACKAGER_SCRIPT="${PROD_ROOT}/common-scripts/package-for-gdc.sh"
elif [[ -x "${PATTERN_DIR}/../scripts/package-for-gdc.sh" ]]; then
  PROD_ROOT="$(cd "${PATTERN_DIR}/.." && pwd)"
  PACKAGER_SCRIPT="${PROD_ROOT}/scripts/package-for-gdc.sh"
else
  echo "[ERROR] Unable to locate root package-for-gdc.sh (checked ../../common-scripts and ../scripts)." >&2
  exit 1
fi

PACKAGE_DIR="${PROD_ROOT}/packages/p15-job-orchestrator"
BOM_FILE="${PACKAGE_DIR}/p15-job-orchestrator-BOM.txt"
SHA_MANIFEST="${PACKAGE_DIR}/p15-job-orchestrator-manifest.sha256"

echo "================================================================================"
echo " Packaging Pattern 15 (p15-job-orchestrator) for Air-Gapped GDC-ag Transfer"
echo " Packager : ${PACKAGER_SCRIPT}"
echo " Output   : ${PACKAGE_DIR}"
echo "================================================================================"

# 1. Sync shared `example-app/common` modules into all Dockerfile build contexts
if [[ -d "${PATTERN_DIR}/example-app/common" ]]; then
  for ctx in \
    "${PATTERN_DIR}/example-app/job-manager" \
    "${PATTERN_DIR}/example-app/jobs" \
    "${PATTERN_DIR}/examples/custom-job-inventory" \
    "${PATTERN_DIR}/examples/per-project-resource-quotas"; do
    if [[ -d "${ctx}" ]]; then
      rm -rf "${ctx}/common"
      cp -r "${PATTERN_DIR}/example-app/common" "${ctx}/common"
    fi
  done
  echo "[OK] Synchronized example-app/common into all container build contexts."
fi

# 2. Fail closed if GCP Artifact Registry (`pkg.dev`) or simulated OIDC leaked into production manifests
if grep -rn "pkg\.dev" "${PATTERN_DIR}/manifests/gdc/" "${PATTERN_DIR}/manifests/apps/" >/dev/null 2>&1; then
  echo "[ERROR] Found GCP Artifact Registry (pkg.dev) reference in manifests/gdc/ or manifests/apps/." >&2
  echo "        Restore harbor.gdc.local production defaults before packaging for GDC-ag." >&2
  exit 1
fi

if grep -rn 'ALLOW_SIMULATED_OIDC: *"true"' "${PATTERN_DIR}/manifests/gdc/" "${PATTERN_DIR}/manifests/apps/" >/dev/null 2>&1; then
  echo "[ERROR] ALLOW_SIMULATED_OIDC=\"true\" detected in production manifests/gdc/ or manifests/apps/." >&2
  exit 1
fi
echo "[OK] Verified zero pkg.dev and zero ALLOW_SIMULATED_OIDC=\"true\" in manifests/gdc/ & manifests/apps/."

# 3. Delegate bundle creation to the resolved root packager (forwarding any CLI flags such as --skip-images)
cd "${PROD_ROOT}"
mkdir -p "${PACKAGE_DIR}"
"${PACKAGER_SCRIPT}" "$@" "p15-job-orchestrator"

# 4. Generate verifiable relative SHA-256 checksum manifest (`sha256sum -c`) & human-readable BOM
(
  cd "${PACKAGE_DIR}"
  : > "${SHA_MANIFEST}"
  for archive in p15-job-orchestrator-gdc-*.tar p15-job-orchestrator-gdc-*.tar.gz; do
    [[ -f "${archive}" ]] || continue
    sha256sum "${archive}" >> "${SHA_MANIFEST}"
  done
)

{
  echo "# Pattern 15 (p15-job-orchestrator) Air-Gap Bill of Materials (SHA-256)"
  echo "# Generated UTC: $(date -u +"%Y-%m-%dT%H:%M:%SZ")"
  echo "# Production Scope: manifests/gdc/, manifests/apps/, chart/, external_images.txt"
  echo ""
  echo "## Packaged Transfer Archives"
  cat "${SHA_MANIFEST}"
  echo ""
  echo "## Production Manifests, Helm Chart & 3P Image Pin List"
  (
    cd "${PATTERN_DIR}"
    find_paths=("manifests/gdc" "manifests/apps" "external_images.txt")
    if [[ -d "chart" ]]; then
      find_paths+=("chart")
    fi
    if [[ -d "examples/per-project-resource-quotas/manifests" ]]; then
      find_paths+=("examples/per-project-resource-quotas/manifests")
    fi
    find "${find_paths[@]}" -type f 2>/dev/null | sort | xargs -r sha256sum
  )
} > "${BOM_FILE}"

echo "================================================================================"
echo "[OK] Generated SHA-256 checksum manifest: ${SHA_MANIFEST}"
echo "[OK] Generated SHA-256 Bill of Materials: ${BOM_FILE}"
echo "[NOTE] Verify integrity on the air-gapped enclave via ./scripts/unpack-for-gdc.sh"
echo "================================================================================"
