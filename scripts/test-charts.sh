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

KUBECONFORM_SKIP="ProjectNetworkPolicy,DBCluster,BackupPlan,Failover,VirtualMachine,Network,ProjectPolicy,ProjectServiceAccount,IAMRoleBinding,AEADKey,HarborInstance,HarborInstanceProject,CertificateRequest,GatewayClass,Gateway,HTTPRoute,Certificate,InferencePool,InferenceObjective,ClientTrafficPolicy,AIGatewayRoute,BackendTrafficPolicy,Notebook,ClusterWorkflowTemplate,CronWorkflow"

run_kubeconform() {
  local chart="$1"
  local values_file="${2:-}"
  if [ -n "$values_file" ]; then
    echo "   -> Using CI fixture: ${values_file#"$chart"/}"
    (
      set -o pipefail
      helm template test-release "$chart" -f "$values_file" | kubeconform -strict -summary -skip "$KUBECONFORM_SKIP"
    )
  else
    helm template test-release "$chart" | kubeconform -strict -summary -skip "$KUBECONFORM_SKIP"
  fi
}

run_conftest() {
  local chart="$1"
  local policy_dir="$2"
  local values_file="${3:-}"
  if [ -n "$values_file" ]; then
    echo "   -> Using CI fixture: ${values_file#"$chart"/}"
    (
      set -o pipefail
      helm template test-release "$chart" -f "$values_file" | conftest test -p "$policy_dir" -
    )
  else
    helm template test-release "$chart" | conftest test -p "$policy_dir" -
  fi
}

echo "================================================="
echo "Starting CI/CD pre-deployment checks..."
echo "================================================="

# Loop through all core charts and blueprint pattern wrapper charts
for chart in charts/* blueprints/patterns/*/chart blueprints/gdc_gemma_gw/*/chart blueprints/gdc_gemma_gw/blueprints/*; do
  if [ -d "$chart" ] && [ -f "$chart/Chart.yaml" ]; then
    ci_values_files=("$chart"/ci/*-values.yaml)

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

    echo ""
    echo "3. Structural & Schema Validation (kubeconform)..."
    # Note: Skipping custom GDC, Gateway/Cert-Manager, Argo Workflows, and Envoy AI Gateway / Inference Extension CRDs until OpenAPI schemas are supplied.
    if [ "${#ci_values_files[@]}" -gt 0 ]; then
      for values_file in "${ci_values_files[@]}"; do
        run_kubeconform "$chart" "$values_file"
      done
    else
      run_kubeconform "$chart"
    fi
    echo "✅ Kubeconform structural validation passed."

    echo ""
    echo "4. Policy & Security Compliance (conftest)..."
    # Check if a policy directory exists for this chart, or fall back to a global policy
    if [ -d "$chart/policy" ]; then
      if [ "${#ci_values_files[@]}" -gt 0 ]; then
        for values_file in "${ci_values_files[@]}"; do
          run_conftest "$chart" "$chart/policy/" "$values_file"
        done
      else
        run_conftest "$chart" "$chart/policy/"
      fi
      echo "✅ Local chart security policies passed."
    elif [ -d "policy" ]; then
      if [ "${#ci_values_files[@]}" -gt 0 ]; then
        for values_file in "${ci_values_files[@]}"; do
          run_conftest "$chart" "policy/" "$values_file"
        done
      else
        run_conftest "$chart" "policy/"
      fi
      echo "✅ Global security policies passed."
    else
      echo "⚠️ No conftest policies found to evaluate."
    fi

    echo "================================================="
    echo "✅ ALL CHECKS PASSED FOR $chart"
    echo "================================================="
  fi
done
