#!/usr/bin/env bash
# Declarative IaC E2E Workload Cleanup Script for Google Distributed Cloud Air-Gapped (GDC-ag)
# Tears down Stage 5 (5-workload-factory) AI-enabled blueprint releases via Helmfile
# while strictly PRESERVING Stage 3 GPU Clusters, Stage 2 Harbor/SAN Model Weights, and Stage 1 Projects.
#
# Required Environment Variables:
#   ENV                        Target Helmfile environment name (e.g., dev, stg, prd)
#   NAMESPACE                  Target inference namespace (used for bucket/release cleanup)
#
# Optional Environment Variables:
#   GDC_DEV_NAMESPACE          If set, strips PVC finalizers and deletes PVCs in this namespace
#   BUCKET_NAME                Required when --empty-bucket or --delete-bucket is passed
#   S3_ENDPOINT                Required when --empty-bucket or --delete-bucket is passed
#
# Optional Flags:
#   --empty-bucket             Deletes all objects inside s3://${BUCKET_NAME} while keeping the Bucket CR
#   --delete-bucket            Empties and completely removes the ${BUCKET_NAME} Bucket CR
#   --include-zonal-resources  Also destroys Stage 2 Zonal Resources (stage=2-resources)
#   -y, --yes                  Skip interactive confirmation prompt (required for non-interactive runs)

set -euo pipefail

usage() {
  cat <<EOF
Usage: ENV=<env> NAMESPACE=<namespace> $0 [OPTIONS]

Required environment variables:
  ENV                        Target Helmfile environment name (e.g., dev, stg, prd)
  NAMESPACE                  Target inference namespace

Optional environment variables:
  GDC_DEV_NAMESPACE          Namespace for dynamic developer workspace PVC cleanup (skipped if unset)
  BUCKET_NAME                Object storage bucket name (required with --empty-bucket / --delete-bucket)
  S3_ENDPOINT                Object storage S3 endpoint URL (required with --empty-bucket / --delete-bucket)

Options:
  --empty-bucket             Deletes all objects inside s3://\${BUCKET_NAME} while keeping the Bucket CR
  --delete-bucket            Empties and completely deletes the \${BUCKET_NAME} Bucket resource
  --include-zonal-resources  Destroys all Stage 2 Zonal Resources (stage=2-resources)
  -y, --yes                  Skip interactive confirmation prompt (required for non-interactive runs)
  -h, --help                 Show this help message
EOF
}

BUCKET_ACTION="${BUCKET_ACTION:-preserve}"
INCLUDE_ZONAL_RESOURCES="false"
AUTO_APPROVE="false"

for arg in "$@"; do
  case "${arg}" in
    --empty-bucket)
      BUCKET_ACTION="empty"
      ;;
    --delete-bucket)
      BUCKET_ACTION="delete"
      ;;
    --include-zonal-resources)
      INCLUDE_ZONAL_RESOURCES="true"
      ;;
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

case "${BUCKET_ACTION}" in
  preserve|empty|delete) ;;
  *)
    echo "Error: Invalid BUCKET_ACTION '${BUCKET_ACTION}' (expected preserve, empty, or delete)." >&2
    exit 1
    ;;
esac

: "${ENV:?ENV is required (e.g., ENV=dev or ENV=prd)}"
: "${NAMESPACE:?NAMESPACE is required (e.g., NAMESPACE=my-inference-ns)}"
GDC_DEV_NAMESPACE="${GDC_DEV_NAMESPACE:-}"
BUCKET_NAME="${BUCKET_NAME:-}"
S3_ENDPOINT="${S3_ENDPOINT:-}"

if [ "${BUCKET_ACTION}" = "empty" ] || [ "${BUCKET_ACTION}" = "delete" ]; then
  : "${BUCKET_NAME:?BUCKET_NAME is required when --empty-bucket or --delete-bucket is set}"
  : "${S3_ENDPOINT:?S3_ENDPOINT is required when --empty-bucket or --delete-bucket is set}"
fi

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${REPO_ROOT}/foundations"

echo "=================================================================="
echo "🧹 Declarative GDC-ag IaC Cleanup Plan"
echo "   Environment (ENV)                                  : ${ENV}"
echo "   Inference Namespace (NAMESPACE)                    : ${NAMESPACE}"
echo "   Dev Workspace PVC Cleanup (GDC_DEV_NAMESPACE)      : ${GDC_DEV_NAMESPACE:-<unset - skipped>}"
echo "   Stage 5 Workloads (stage=5-workload-factory)       : DESTROY"
echo "   Stage 2 Zonal Resources (--include-zonal-resources): $([ "${INCLUDE_ZONAL_RESOURCES}" = "true" ] && echo "DESTROY" || echo "PRESERVED")"
echo "   Object Storage Bucket (${BUCKET_NAME:-<unset>})    : ${BUCKET_ACTION}"
echo "   Stage 3 Shared GPU Cluster (gpu-moe / gpu-dense)   : PRESERVED"
echo "=================================================================="

if [ "${AUTO_APPROVE}" != "true" ]; then
  if [ ! -t 0 ]; then
    echo "Error: refusing to run destructive cleanup non-interactively without --yes." >&2
    exit 1
  fi
  read -r -p "Type 'yes' to confirm destructive cleanup for ENV=${ENV}, NAMESPACE=${NAMESPACE}: " confirm
  if [ "${confirm}" != "yes" ]; then
    echo "Aborted."
    exit 1
  fi
fi

# 1. Destroy all Stage 5 (5-workload-factory) Helmfile releases
echo "[1/5] Running helmfile destroy for stage=5-workload-factory..."
helmfile -e "${ENV}" -l stage=5-workload-factory destroy

# 2. Clean up dynamic per-developer IDE workspace PVCs when GDC_DEV_NAMESPACE is explicitly set
if [ -n "${GDC_DEV_NAMESPACE}" ]; then
  echo "[2/5] Cleaning up dynamic developer workspace PVCs in ${GDC_DEV_NAMESPACE}..."
  while IFS= read -r pvc; do
    [ -n "${pvc}" ] || continue
    kubectl patch pvc "${pvc}" -n "${GDC_DEV_NAMESPACE}" -p '{"metadata":{"finalizers":null}}' --type=merge 2>/dev/null || true
    kubectl delete pvc "${pvc}" -n "${GDC_DEV_NAMESPACE}" --ignore-not-found
  done < <(kubectl get pvc -n "${GDC_DEV_NAMESPACE}" -o jsonpath='{range .items[*]}{.metadata.name}{"\n"}{end}' 2>/dev/null || true)
else
  echo "[2/5] Skipping developer workspace PVC cleanup (GDC_DEV_NAMESPACE not set)."
fi

# 3. Clean up cluster-scoped RBAC & GatewayClass created by p13-gdc-dev
echo "[3/5] Removing cluster-scoped p13-gdc-dev RBAC & GatewayClass..."
kubectl delete clusterrolebinding gdc-dev-operator-binding --ignore-not-found
kubectl delete clusterrole gdc-dev-operator-role --ignore-not-found
kubectl delete gatewayclass gdc-dev-gateway-class --ignore-not-found

# 4. Optional GDC Object Storage bucket cleanup (--empty-bucket or --delete-bucket)
if [ "${BUCKET_ACTION}" = "empty" ]; then
  echo "[4/5] Emptying all objects from s3://${BUCKET_NAME} (keeping Bucket CR)..."
  aws --endpoint-url="${S3_ENDPOINT}" s3 rm "s3://${BUCKET_NAME}" --recursive 2>/dev/null || \
    gcloud storage rm "gs://${BUCKET_NAME}/**" 2>/dev/null || \
    echo "   Bucket ${BUCKET_NAME} is already empty or endpoint unreachable."
elif [ "${BUCKET_ACTION}" = "delete" ]; then
  echo "[4/5] Emptying and completely removing Bucket '${BUCKET_NAME}' in namespace '${NAMESPACE}'..."
  aws --endpoint-url="${S3_ENDPOINT}" s3 rm "s3://${BUCKET_NAME}" --recursive 2>/dev/null || \
    gcloud storage rm --recursive "gs://${BUCKET_NAME}" 2>/dev/null || true
  kubectl delete buckets.object.gdc.goog "${BUCKET_NAME}" -n "${NAMESPACE}" --ignore-not-found 2>/dev/null || true
  helm uninstall "${NAMESPACE}-buckets" -n "${NAMESPACE}" 2>/dev/null || true
else
  echo "[4/5] Preserving GDC Object Storage bucket (pass --empty-bucket or --delete-bucket with BUCKET_NAME & S3_ENDPOINT to clean up)."
fi

# 5. Optional: Tear down Stage 2 Zonal Resources only if '--include-zonal-resources' flag is explicitly passed
if [ "${INCLUDE_ZONAL_RESOURCES}" = "true" ]; then
  echo "[5/5] Flag --include-zonal-resources detected: destroying stage=2-resources..."
  helmfile -e "${ENV}" -l stage=2-resources destroy
else
  echo "[5/5] Skipping Stage 2 (Harbor, DBCluster, Buckets) & Stage 3 (GPU Clusters) to preserve air-gap assets."
fi

echo "=================================================================="
echo "✅ GDC-ag Stage 5 workload cleanup complete!"
echo "   To re-deploy the full AI-enabled E2E stack, run:"
echo "   cd ${REPO_ROOT}/foundations && helmfile -e ${ENV} -l stage=5-workload-factory apply"
echo "=================================================================="
