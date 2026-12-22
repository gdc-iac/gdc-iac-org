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

# Offline verification runner for parameterized policy/kyverno/ manifests:
#   1. Validates YAML syntax across all raw .yaml/.yml files under policy/kyverno/
#      (when python3 + PyYAML are available).
#   2. Validates bash syntax (bash -n) on all .sh scripts under policy/kyverno/.
#   3. Renders all 11 manifests into a temporary directory (removed on EXIT)
#      using scripts/render-manifests.sh and ci/test.env, asserts zero leftover
#      ${...} placeholders (while preserving $values/ in kyverno-application.yaml),
#      and validates YAML syntax on the rendered manifests.
#   4. If conftest is installed, runs the hardcoded_defaults Rego namespace on
#      both the raw and rendered 11 YAML manifests.
#   5. Copies tests/ into the temporary directory and runs 'kyverno test' against
#      the rendered base/ policies (all 5 ClusterPolicies).
#   6. Validates policy loading & schema for rendered supply-chain/ policies
#      offline against an excluded system-namespace fixture (no Harbor calls).
#   7. Validates rendered PolicyException loading together with rendered base/
#      policies via 'kyverno apply --exception'.
#
# Environment overrides:
#   KYVERNO_BIN   Path to kyverno CLI binary (default: kyverno from PATH).

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
KYVERNO_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
POLICY_ROOT="$(cd "${KYVERNO_DIR}/.." && pwd)"
KYVERNO_BIN="${KYVERNO_BIN:-kyverno}"

RENDER_DIR="$(mktemp -d)"
cleanup() {
  rm -rf "${RENDER_DIR}"
}
trap cleanup EXIT

validate_yaml_tree() {
  local target_dir="$1"
  local label="$2"
  if command -v python3 >/dev/null 2>&1 && python3 -c "import yaml" >/dev/null 2>&1; then
    python3 - "${target_dir}" "${label}" <<'PY'
import pathlib
import sys
import yaml

root = pathlib.Path(sys.argv[1])
label = sys.argv[2]
files = sorted(list(root.rglob("*.yaml")) + list(root.rglob("*.yml")))
count = 0
for path in files:
    with path.open("r", encoding="utf-8") as fh:
        docs = list(yaml.safe_load_all(fh))
    if not docs or all(d is None for d in docs):
        raise SystemExit(f"ERROR: Empty YAML file: {path}")
    count += 1
print(f"OK: Parsed {count} {label} YAML files cleanly.")
PY
  else
    echo "WARN: python3 with PyYAML not available; skipping ${label} PyYAML syntax check."
  fi
}

MANIFEST_RELS=(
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

RAW_MANIFESTS=()
RENDERED_MANIFESTS=()
for rel in "${MANIFEST_RELS[@]}"; do
  RAW_MANIFESTS+=("${KYVERNO_DIR}/${rel}")
  RENDERED_MANIFESTS+=("${RENDER_DIR}/${rel}")
done

echo "================================================="
echo "Kyverno Policy Verification (${KYVERNO_DIR})"
echo "================================================="

echo ""
echo "1. Validating raw YAML syntax across policy/kyverno/..."
validate_yaml_tree "${KYVERNO_DIR}" "raw"

echo ""
echo "2. Validating shell script syntax (bash -n)..."
sh_count=0
while IFS= read -r -d '' sh_file; do
  bash -n "${sh_file}"
  sh_count=$((sh_count + 1))
done < <(find "${KYVERNO_DIR}" -type f -name '*.sh' -print0 | LC_ALL=C sort -z)
echo "OK: ${sh_count} shell scripts passed bash -n."

echo ""
echo "3. Rendering all 11 manifests with ci/test.env..."
"${KYVERNO_DIR}/scripts/render-manifests.sh" \
  --env-file "${KYVERNO_DIR}/ci/test.env" \
  --out-dir "${RENDER_DIR}"

for rendered in "${RENDERED_MANIFESTS[@]}"; do
  if [ ! -f "${rendered}" ]; then
    echo "ERROR: Expected rendered manifest missing: ${rendered}" >&2
    exit 1
  fi
done

# Assert zero leftover ${...} placeholders across rendered manifests.
# Argo CD's unbraced $values/ ref in kyverno-application.yaml must remain intact.
# shellcheck disable=SC2016
if grep -rnE '\$\{[^}]*\}' "${RENDERED_MANIFESTS[@]}"; then
  echo 'ERROR: Found unexpanded ${...} placeholder(s) in rendered manifests.' >&2
  exit 1
fi
# shellcheck disable=SC2016
if ! grep -qF '$values/' "${RENDER_DIR}/argocd/kyverno-application.yaml"; then
  echo 'ERROR: Expected Argo CD $values/ reference to be preserved in rendered kyverno-application.yaml.' >&2
  exit 1
fi
# shellcheck disable=SC2016
echo 'OK: 0 leftover ${...} placeholders and $values/ preserved.'
validate_yaml_tree "${RENDER_DIR}" "rendered"

echo ""
echo "4. Checking hardcoded_defaults Rego policy (conftest)..."
if command -v conftest >/dev/null 2>&1 && [ -d "${POLICY_ROOT}/hardcoded_defaults" ]; then
  echo "   -> Raw 11 manifests:"
  conftest test -p "${POLICY_ROOT}" --namespace hardcoded_defaults "${RAW_MANIFESTS[@]}"
  echo "   -> Rendered 11 manifests:"
  conftest test -p "${POLICY_ROOT}" --namespace hardcoded_defaults "${RENDERED_MANIFESTS[@]}"
  echo "OK: conftest hardcoded_defaults passed on raw and rendered manifests."
else
  echo "WARN: conftest or ${POLICY_ROOT}/hardcoded_defaults not found; skipping conftest check."
fi

echo ""
echo "5. Checking Kyverno CLI binary (${KYVERNO_BIN})..."
if ! command -v "${KYVERNO_BIN}" >/dev/null 2>&1; then
  echo "ERROR: Kyverno CLI not found (${KYVERNO_BIN})." >&2
  echo "Install Kyverno CLI v1.13+ or pass KYVERNO_BIN=/path/to/kyverno." >&2
  exit 1
fi
"${KYVERNO_BIN}" version

echo ""
echo "6. Running offline unit tests for rendered base/ policies (kyverno test)..."
cp -R "${SCRIPT_DIR}" "${RENDER_DIR}/tests"
"${KYVERNO_BIN}" test "${RENDER_DIR}/tests" --detailed-results

echo ""
echo "7. Validating rendered supply-chain/ verifyImages policies load cleanly offline..."
# Uses system-namespace-pod.yaml (excluded namespace) so Kyverno parses and
# validates every supply-chain ClusterPolicy schema, PEM key, and JMESPath
# condition without attempting remote OCI calls to Managed Harbor.
"${KYVERNO_BIN}" apply "${RENDER_DIR}/supply-chain" \
  --resource "${RENDER_DIR}/tests/resources/system-namespace-pod.yaml" \
  --audit-warn

echo ""
echo "8. Validating rendered kyverno.io/v2 PolicyException loads cleanly with base/..."
"${KYVERNO_BIN}" apply "${RENDER_DIR}/base" \
  --exception "${RENDER_DIR}/exceptions/policy-exception-example.yaml" \
  --resource "${RENDER_DIR}/tests/resources/compliant-workloads.yaml" \
  --audit-warn

echo ""
echo "================================================="
echo "ALL KYVERNO POLICY CHECKS PASSED"
echo "================================================="
