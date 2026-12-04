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

# Offline verification runner for policy/kyverno/:
#   1. Validates YAML syntax across all .yaml/.yml files under policy/kyverno/
#      (when python3 + PyYAML are available).
#   2. Validates bash syntax (bash -n) on shell scripts under policy/kyverno/.
#   3. Runs 'kyverno test' against policy/kyverno/tests/ (all 5 base/ policies).
#   4. Validates policy loading & schema for supply-chain/ policies offline
#      against an excluded system-namespace fixture (no remote Harbor calls).
#   5. Validates PolicyException loading (exceptions/policy-exception-example.yaml)
#      together with base/ policies via 'kyverno apply --exception'.
#
# Environment overrides:
#   KYVERNO_BIN   Path to kyverno CLI binary (default: kyverno from PATH).

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
KYVERNO_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
KYVERNO_BIN="${KYVERNO_BIN:-kyverno}"

echo "================================================="
echo "Kyverno Policy Verification (${KYVERNO_DIR})"
echo "================================================="

echo ""
echo "1. Validating YAML syntax across policy/kyverno/..."
if command -v python3 >/dev/null 2>&1 && python3 -c "import yaml" >/dev/null 2>&1; then
  python3 - "${KYVERNO_DIR}" <<'PY'
import pathlib
import sys
import yaml

root = pathlib.Path(sys.argv[1])
files = sorted(list(root.rglob("*.yaml")) + list(root.rglob("*.yml")))
count = 0
for path in files:
    with path.open("r", encoding="utf-8") as fh:
        docs = list(yaml.safe_load_all(fh))
    if not docs or all(d is None for d in docs):
        raise SystemExit(f"ERROR: Empty YAML file: {path}")
    count += 1
print(f"OK: Parsed {count} YAML files cleanly.")
PY
else
  echo "WARN: python3 with PyYAML not available; skipping PyYAML syntax check."
fi

echo ""
echo "2. Validating shell script syntax (bash -n)..."
bash -n "${KYVERNO_DIR}/ci/airgap-mirror-and-resign.sh"
bash -n "${SCRIPT_DIR}/test-policies.sh"
echo "OK: Shell scripts passed bash -n."

echo ""
echo "3. Checking Kyverno CLI binary (${KYVERNO_BIN})..."
if ! command -v "${KYVERNO_BIN}" >/dev/null 2>&1; then
  echo "ERROR: Kyverno CLI not found (${KYVERNO_BIN})." >&2
  echo "Install Kyverno CLI v1.13+ or pass KYVERNO_BIN=/path/to/kyverno." >&2
  exit 1
fi
"${KYVERNO_BIN}" version

echo ""
echo "4. Running offline unit tests for base/ policies (kyverno test)..."
"${KYVERNO_BIN}" test "${SCRIPT_DIR}" --detailed-results

echo ""
echo "5. Validating supply-chain/ verifyImages policies load cleanly offline..."
# Uses system-namespace-pod.yaml (excluded namespace) so Kyverno parses and
# validates every supply-chain ClusterPolicy schema, PEM key, and JMESPath
# condition without attempting remote OCI calls to Managed Harbor.
"${KYVERNO_BIN}" apply "${KYVERNO_DIR}/supply-chain" \
  --resource "${SCRIPT_DIR}/resources/system-namespace-pod.yaml" \
  --audit-warn

echo ""
echo "6. Validating kyverno.io/v2 PolicyException loads cleanly with base/..."
"${KYVERNO_BIN}" apply "${KYVERNO_DIR}/base" \
  --exception "${KYVERNO_DIR}/exceptions/policy-exception-example.yaml" \
  --resource "${SCRIPT_DIR}/resources/compliant-workloads.yaml" \
  --audit-warn

echo ""
echo "================================================="
echo "ALL KYVERNO POLICY CHECKS PASSED"
echo "================================================="
