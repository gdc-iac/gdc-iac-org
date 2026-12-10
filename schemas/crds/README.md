# Local CRD Schemas for `kubectl-validate`

Offline `apiextensions.k8s.io/v1` CustomResourceDefinition schemas loaded by
`scripts/test-charts.sh` via `sigs.k8s.io/kubectl-validate --local-crds`:

- `upstream/` — Open-source CRDs used by blueprint charts (Gateway API, cert-manager, Argo Workflows, Envoy Gateway / AI Gateway, Gateway API Inference Extension).
- `gdc/` — Publicly documented GDC air-gapped (`*.gdc.goog`) CRDs used across `charts/` and `blueprints/`, including OpenAPI structural constraints and CEL `x-kubernetes-validations` where applicable.

## Refreshing from a Live GDC-ag Cluster

Operators running against a specific GDC-ag release can export live public CRDs directly into a local directory and validate charts against it:

```bash
mkdir -p /tmp/live-gdc-crds
kubectl get crds -o yaml > /tmp/live-gdc-crds/crds.yaml
KUBECONFIG=/dev/null kubectl-validate --version 1.30 --local-crds /tmp/live-gdc-crds <rendered.yaml>
```

Keep `schemas/crds/gdc/` limited strictly to public customer-facing `*.gdc.goog` APIs; never commit internal or `*.private.gdc.goog` CRDs.
