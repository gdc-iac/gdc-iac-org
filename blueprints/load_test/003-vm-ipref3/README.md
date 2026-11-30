# VM-to-VM Network Load Test (`iperf3`)

Provisions two Virtual Machines (`iperf3-server-vm` and `iperf3-client-vm`) and a `ProjectNetworkPolicy` inside a GDC project to benchmark VM-to-VM network throughput using `iperf3`.

## Resources Deployed

Configured via [`tenants.yaml`](./tenants.yaml) and orchestrated by [`helmfile.yaml.gotmpl`](./helmfile.yaml.gotmpl):

1. **Project & IAM (`gdc-projects`, `gdc-iam-role-bindings`)** on `GLOBAL_API_CONTEXT`: Creates `load-test-project-003` and binds `USER_EMAIL` to `project-vm-admin`, `project-networkpolicy-admin`, and `project-viewer`.
2. **Cluster Binding (`gdc-project-bindings`)** on `ADMIN_CLUSTER_CONTEXT`: Binds the project to `USER_CLUSTER_NAME` (set `cluster_bindings: []` in `tenants.yaml` if not needed).
3. **Network Policy (`gdc-project-network-policies`)** on `GLOBAL_API_CONTEXT`: Creates `allow-iperf3-traffic` opening TCP/UDP port `5201`.
4. **Virtual Machines (`gdc-vm`)** on `ADMIN_CLUSTER_CONTEXT`: Provisions `iperf3-server-vm` and `iperf3-client-vm` with boot disks and SSH external access enabled.

## Prerequisites

- `kubectl`, `helm`, and `helmfile` installed with active kubeconfig contexts for your org clusters.
- Helm release state namespace (`helm-root` by default) created with `secret-admin` granted to your user.
- Update `image_name` in [`tenants.yaml`](./tenants.yaml) if needed to match an OS image in your org (`kubectl --context=<admin-cluster-context> get virtualmachineimages -n vm-system`).

## Deploy

### Full Stack (IO / PA)

```bash
GLOBAL_API_CONTEXT=<global-api-context> \
ADMIN_CLUSTER_CONTEXT=<admin-cluster-context> \
USER_CLUSTER_NAME=<user-cluster-name> \
USER_EMAIL=<user@example.com> \
helmfile sync
```

### Existing Project Only (AO)

If an IO/PA has already provisioned your project (and granted `project-vm-admin`, `project-networkpolicy-admin`, and `secret-admin` on it), deploy only the network policy and VM charts:

```bash
GLOBAL_API_CONTEXT=<global-api-context> \
ADMIN_CLUSTER_CONTEXT=<admin-cluster-context> \
PROJECT_NAME=<existing-project> \
RELEASE_NAMESPACE=<existing-project> \
helmfile --selector tier=network-policies --selector tier=vm sync
```

## Run the Benchmark & Verify

```bash
PROJECT_NS=load-test-project-003 # Or your PROJECT_NAME override
ADMIN_CTX=<admin-cluster-context>

# 1. Verify VMs and disks are running
kubectl --context="$ADMIN_CTX" get virtualmachine,virtualmachinedisk -n "$PROJECT_NS"

# 2. Retrieve internal server IP and external SSH IPs
SERVER_IP=$(kubectl --context="$ADMIN_CTX" get virtualmachine iperf3-server-vm -n "$PROJECT_NS" -o jsonpath='{.status.network.interfaces[0].ipAddresses[0]}' | cut -d/ -f1)
SERVER_EXT=$(kubectl --context="$ADMIN_CTX" get virtualmachineexternalaccess iperf3-server-vm -n "$PROJECT_NS" -o jsonpath='{.status.ingressIP}')
CLIENT_EXT=$(kubectl --context="$ADMIN_CTX" get virtualmachineexternalaccess iperf3-client-vm -n "$PROJECT_NS" -o jsonpath='{.status.ingressIP}')

# 3. Start iperf3 server daemon on iperf3-server-vm
ssh -i <ssh-private-key> user@"$SERVER_EXT" "sudo apt-get update && sudo apt-get install -y iperf3 && iperf3 -s -D"

# 4. Run 10-second throughput test from iperf3-client-vm
ssh -i <ssh-private-key> user@"$CLIENT_EXT" "sudo apt-get update && sudo apt-get install -y iperf3 && iperf3 -c $SERVER_IP -t 10"
```

## Teardown

```bash
# Full stack (IO / PA)
GLOBAL_API_CONTEXT=<global-api-context> \
ADMIN_CLUSTER_CONTEXT=<admin-cluster-context> \
helmfile destroy

# Existing project workloads only (AO)
GLOBAL_API_CONTEXT=<global-api-context> \
ADMIN_CLUSTER_CONTEXT=<admin-cluster-context> \
PROJECT_NAME=<existing-project> \
RELEASE_NAMESPACE=<existing-project> \
helmfile --selector tier=network-policies --selector tier=vm destroy
```
