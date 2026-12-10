#!/usr/bin/env bash
# Uninstallation script for the GDC-ag Gemma Gateway Standalone deployment
#
# Required Environment Variables:
#   NAMESPACE   Target Kubernetes namespace to delete
#
# Optional Flags:
#   -y, --yes   Skip interactive confirmation prompt (required for non-interactive runs)

set -euo pipefail

usage() {
  cat <<EOF
Usage: NAMESPACE=<namespace> $0 [--yes]

Required environment variables:
  NAMESPACE   Target Kubernetes namespace to delete (removes gateway, Ollama/vLLM, services, and PVCs)

Options:
  -y, --yes   Skip interactive confirmation prompt (required for non-interactive runs)
  -h, --help  Show this help message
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

: "${NAMESPACE:?NAMESPACE is required (e.g., NAMESPACE=my-gemma-ns $0)}"

echo "⚠️  WARNING: This will delete the entire namespace '${NAMESPACE}' (gateway, Ollama/vLLM, services, and PVCs)."
if [ "${AUTO_APPROVE}" != "true" ]; then
  if [ ! -t 0 ]; then
    echo "Error: refusing to delete namespace '${NAMESPACE}' non-interactively without --yes." >&2
    exit 1
  fi
  read -r -p "Type 'yes' to confirm deleting namespace '${NAMESPACE}': " confirm
  if [ "${confirm}" != "yes" ]; then
    echo "Aborted."
    exit 1
  fi
fi

echo "🧹 Tearing down the Gemma Gateway infrastructure in namespace '${NAMESPACE}'..."

# Delete the entire namespace (this removes the gateway, Ollama/vLLM, services, and PVCs)
kubectl delete namespace "${NAMESPACE}"

echo "✅ Cleanup complete. (Note: Persistent Disks provisioned by the PVCs have been released)."
