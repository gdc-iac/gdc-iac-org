# Container Web & PostgreSQL Load Test (ApacheBench)

Deploys a containerized web server, PostgreSQL database, and ApacheBench (`ab`) client Job inside a GDC project to benchmark HTTP-to-PostgreSQL query throughput.

## Resources Deployed

Configured via [`tenants.yaml`](./tenants.yaml) and orchestrated by [`helmfile.yaml.gotmpl`](./helmfile.yaml.gotmpl):

1. **Project & IAM (`gdc-projects`, `gdc-iam-role-bindings`)** on `GLOBAL_API_CONTEXT`: Creates `load-test-project-004` and binds `USER_EMAIL` to `project-editor`, `project-networkpolicy-admin`, and `project-viewer`.
2. **Cluster Binding (`gdc-project-bindings`)** on `ADMIN_CLUSTER_CONTEXT`: Attaches the project to the target cluster (`USER_CLUSTER_NAME`).
3. **Workload (`gdc-apache-postgres`)** on `USER_CLUSTER_CONTEXT` (defaults to `ADMIN_CLUSTER_CONTEXT`): Deploys `postgres-db` (port `5432`), `web-server` (port `8080`, running live `SELECT 1` queries), `allow-web-and-db-traffic` `ProjectNetworkPolicy`, and `benchmark-client` Job (`ab` load generator).

## Prerequisites

- `kubectl`, `helm`, and `helmfile` installed with active kubeconfig contexts for your org clusters.
- Helm release state namespace (`helm-root` by default) created with `secret-admin` granted to your user.
- In air-gapped environments, ensure images in `charts/third_party/charts/apache-postgres/values.yaml` (and Python/Alpine packages used by the chart) are mirrored or pre-baked into internal Harbor images.

## Deploy

### Full Stack (IO / PA)

```bash
GLOBAL_API_CONTEXT=<global-api-context> \
ADMIN_CLUSTER_CONTEXT=<admin-cluster-context> \
USER_CLUSTER_CONTEXT=<user-cluster-context> \
USER_CLUSTER_NAME=<user-cluster-name> \
USER_EMAIL=<user@example.com> \
helmfile sync
```

*(Omit `USER_CLUSTER_CONTEXT` if container workloads run on `ADMIN_CLUSTER_CONTEXT`. Adjust `requests` and `concurrency` in [`tenants.yaml`](./tenants.yaml) as needed.)*

### Existing Project Only (AO)

If an IO/PA has already provisioned and bound your project (and granted `project-editor`, `project-networkpolicy-admin`, and `secret-admin` on it), deploy only the benchmark chart:

```bash
USER_CLUSTER_CONTEXT=<user-cluster-context> \
PROJECT_NAME=<existing-project> \
RELEASE_NAMESPACE=<existing-project> \
helmfile --selector tier=apache-postgres sync
```

## Verify & View Results

```bash
PROJECT_NS=load-test-project-004 # Or your PROJECT_NAME override
CLUSTER_CTX=<user-cluster-context>

kubectl --context="$CLUSTER_CTX" get deployment,svc,job,projectnetworkpolicy -n "$PROJECT_NS"

BENCH_POD=$(kubectl --context="$CLUSTER_CTX" get pods -l app=benchmark-client -n "$PROJECT_NS" -o jsonpath='{.items[0].metadata.name}')
kubectl --context="$CLUSTER_CTX" logs "$BENCH_POD" -n "$PROJECT_NS"
```

Example output (`Requests per second * 60` = Requests Per Minute):
```text
Concurrency Level:      20
Time taken for tests:   1.215 seconds
Complete requests:      2000
Failed requests:        0
Requests per second:    1646.09 [#/sec] (mean)
Time per request:       12.150 [ms] (mean)
```

## Teardown

```bash
# Full stack (IO / PA)
GLOBAL_API_CONTEXT=<global-api-context> \
ADMIN_CLUSTER_CONTEXT=<admin-cluster-context> \
USER_CLUSTER_CONTEXT=<user-cluster-context> \
helmfile destroy

# Workload only (AO)
USER_CLUSTER_CONTEXT=<user-cluster-context> \
PROJECT_NAME=<existing-project> \
RELEASE_NAMESPACE=<existing-project> \
helmfile --selector tier=apache-postgres destroy
```
