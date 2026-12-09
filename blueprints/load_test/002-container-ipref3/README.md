# Container-to-Container Network Load Test (`iperf3`)

Deploys a containerized `iperf3` server and client inside a GDC project to benchmark container-to-container network throughput.

## Resources Deployed

Configured via [`tenants.yaml`](./tenants.yaml) and orchestrated by [`helmfile.yaml.gotmpl`](./helmfile.yaml.gotmpl):

1. **Project & IAM (`gdc-projects`, `gdc-iam-role-bindings`)** on `GLOBAL_API_CONTEXT`: Creates `load-test-project-002` and binds `USER_EMAIL` to `project-editor`, `project-networkpolicy-admin`, and `project-viewer`.
2. **Cluster Binding (`gdc-project-bindings`)** on `ADMIN_CLUSTER_CONTEXT`: Attaches the project to the target cluster (`USER_CLUSTER_NAME`).
3. **Workload (`gdc-iperf3`)** on `USER_CLUSTER_CONTEXT` (defaults to `ADMIN_CLUSTER_CONTEXT`): Deploys the `iperf3-server` Deployment/Service, `iperf3-server-ingress` `ProjectNetworkPolicy` (TCP/UDP `5201`), and `iperf3-client` Job.

## Prerequisites

- `kubectl`, `helm`, and `helmfile` installed with active kubeconfig contexts for your org clusters.
- Helm release state namespace (`helm-root` by default) created with `secret-admin` granted to your user.
- In air-gapped environments, mirror `networkstatic/iperf3` to your internal registry and update `image` in `charts/third_party/charts/iperf3/values.yaml` if needed.

## Deploy

### Full Stack (IO / PA)

Provisions the project, IAM bindings, cluster binding, and `iperf3` workloads:

```bash
GLOBAL_API_CONTEXT=<global-api-context> \
ADMIN_CLUSTER_CONTEXT=<admin-cluster-context> \
USER_CLUSTER_CONTEXT=<user-cluster-context> \
USER_CLUSTER_NAME=<user-cluster-name> \
USER_EMAIL=<user@example.com> \
helmfile sync
```

*(If container workloads run directly on `ADMIN_CLUSTER_CONTEXT`, omit `USER_CLUSTER_CONTEXT`. You can also set these defaults permanently in [`tenants.yaml`](./tenants.yaml).)*

### Existing Project Only (AO)

If an IO/PA has already provisioned and bound your project (and granted `project-editor`, `project-networkpolicy-admin`, and `secret-admin` on it), deploy only the `iperf3` chart:

```bash
USER_CLUSTER_CONTEXT=<user-cluster-context> \
PROJECT_NAME=<existing-project> \
RELEASE_NAMESPACE=<existing-project> \
helmfile --selector tier=iperf3 sync
```

## Verify & View Results

```bash
PROJECT_NS=load-test-project-002 # Or your PROJECT_NAME override
CLUSTER_CTX=<user-cluster-context>

kubectl --context="$CLUSTER_CTX" get deployment,svc,job,projectnetworkpolicy -n "$PROJECT_NS"

CLIENT_POD=$(kubectl --context="$CLUSTER_CTX" get pods -l app=iperf3-client -n "$PROJECT_NS" -o jsonpath='{.items[0].metadata.name}')
kubectl --context="$CLUSTER_CTX" logs "$CLIENT_POD" -n "$PROJECT_NS"
```

Example output:
```text
[ ID] Interval           Transfer     Bitrate         Retr
[  5]   0.00-10.00  sec  11.5 GBytes  9.88 Gbits/sec    0             sender
[  5]   0.00-10.04  sec  11.5 GBytes  9.84 Gbits/sec                  receiver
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
helmfile --selector tier=iperf3 destroy
```
