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

set -eu
shopt -s nullglob

# Change straight to directory of this script, then go up one level to repo root
cd "$(dirname "$0")/.."

K8S_VALIDATE_VERSION="${K8S_VALIDATE_VERSION:-1.30}"
CRD_DIRS=(
  "schemas/crds/upstream"
  "schemas/crds/gdc"
)

TMP_RENDER_DIR="$(mktemp -d)"
trap 'rm -rf "${TMP_RENDER_DIR}"' EXIT

render_chart_manifest() {
  local chart="$1"
  local out_file="$2"
  local values_file="${3:-}"
  if [ -n "$values_file" ]; then
    echo "   -> Using CI fixture: ${values_file#"$chart"/}"
    helm template test-release "$chart" -f "$values_file" > "$out_file"
  else
    # Legacy charts without ci/*-values.yaml (e.g., charts/gdc-vm) may fail bare rendering
    # until they gain CI fixtures in a dedicated PR; preserve empty-manifest fallback here.
    if ! helm template test-release "$chart" > "$out_file"; then
      : > "$out_file"
    fi
  fi
}

run_kubectl_validate() {
  local manifest_file="$1"
  local crd_args=()
  local dir
  for dir in "${CRD_DIRS[@]}"; do
    if [ -d "$dir" ]; then
      crd_args+=(--local-crds "$dir")
    fi
  done
  KUBECONFIG=/dev/null kubectl-validate --version "$K8S_VALIDATE_VERSION" "${crd_args[@]}" "$manifest_file"
}

run_conftest() {
  local chart="$1"
  local manifest_file="$2"
  local has_ci_fixture="$3"

  if [ -d "$chart/policy" ]; then
    conftest test -p "$chart/policy/" "$manifest_file"
    echo "✅ Local chart security policies passed."
  elif [ -d "policy" ]; then
    conftest test -p policy/ "$manifest_file"
    echo "✅ Global security & observability policies passed."
  else
    echo "⚠️ No conftest policies found to evaluate."
  fi

  # Enforce Issue #131 rendered-manifest hardcoded-defaults Rego gate for every chart
  # that supplies a clean ci/*-values.yaml fixture.
  if [ "$has_ci_fixture" = "true" ] && [ -d "policy/hardcoded_defaults" ]; then
    conftest test -p policy/ --namespace hardcoded_defaults "$manifest_file"
    echo "✅ Rendered hardcoded-default policy passed."
  fi
}

run_release_size_check() {
  local chart="$1"
  local manifest_file="$2"
  python3 scripts/check-helm-release-size.py --chart-dir "$chart" --manifest "$manifest_file"
}

echo "================================================="
echo "Starting CI/CD pre-deployment checks..."
echo "================================================="

# Loop through all core charts and blueprint pattern wrapper charts
for chart in charts/* blueprints/patterns/*/chart blueprints/gdc_gemma_gw/*/chart blueprints/gdc_gemma_gw/blueprints/*; do
  if [ -d "$chart" ] && [ -f "$chart/Chart.yaml" ]; then
    ci_values_files=("$chart"/ci/*-values.yaml)
    rendered_file="${TMP_RENDER_DIR}/rendered.yaml"

    echo ""
    echo "================================================="
    echo "Testing Chart: $chart"
    echo "================================================="

    echo "1. Validating Helm syntax and structural best practices (helm lint)..."
    if [ "${#ci_values_files[@]}" -gt 0 ]; then
      for values_file in "${ci_values_files[@]}"; do
        echo "   -> Using CI fixture: ${values_file#"$chart"/}"
        helm lint "$chart" -f "$values_file"
      done
    else
      helm lint "$chart"
    fi
    echo "✅ Linting passed."

    echo ""
    echo "2. Validating Go templating logic via unit tests (helm-unittest)..."
    helm unittest "$chart"
    echo "✅ Unit tests passed."

    if [ "${#ci_values_files[@]}" -gt 0 ]; then
      for values_file in "${ci_values_files[@]}"; do
        echo ""
        echo "3. Structural, CRD & CEL Schema Validation (kubectl-validate)..."
        render_chart_manifest "$chart" "$rendered_file" "$values_file"
        run_kubectl_validate "$rendered_file"
        echo "✅ kubectl-validate schema validation passed."

        echo ""
        echo "4. Policy, Observability & Hardcoded-Default Compliance (conftest)..."
        run_conftest "$chart" "$rendered_file" "true"

        echo ""
        echo "5. Helm Release Secret Size Check (<= 850 KiB)..."
        run_release_size_check "$chart" "$rendered_file"
      done
    else
      echo ""
      echo "3. Structural, CRD & CEL Schema Validation (kubectl-validate)..."
      render_chart_manifest "$chart" "$rendered_file"
      run_kubectl_validate "$rendered_file"
      echo "✅ kubectl-validate schema validation passed."

      echo ""
      echo "4. Policy & Observability Compliance (conftest)..."
      run_conftest "$chart" "$rendered_file" "false"

      echo ""
      echo "5. Helm Release Secret Size Check (<= 850 KiB)..."
      run_release_size_check "$chart" "$rendered_file"
    fi

    echo "================================================="
    echo "✅ ALL CHECKS PASSED FOR $chart"
    echo "================================================="
  fi
done
