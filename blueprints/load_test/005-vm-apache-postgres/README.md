# VM Web & PostgreSQL Load Test (ApacheBench)

Provisions two Virtual Machines (`postgres-vm` and `apache-vm`) and a `ProjectNetworkPolicy` inside a GDC project to benchmark VM-to-VM web and PostgreSQL query throughput using ApacheBench (`ab`).

## Resources Deployed

Configured via [`tenants.yaml`](./tenants.yaml) and orchestrated by [`helmfile.yaml.gotmpl`](./helmfile.yaml.gotmpl):

1. **Project & IAM (`gdc-projects`, `gdc-iam-role-bindings`)** on `GLOBAL_API_CONTEXT`: Creates `load-test-project-005` and binds `USER_EMAIL` to `project-vm-admin`, `project-networkpolicy-admin`, and `project-viewer`.
2. **Cluster Binding (`gdc-project-bindings`)** on `ADMIN_CLUSTER_CONTEXT`: Binds the project to `USER_CLUSTER_NAME` (set `cluster_bindings: []` in `tenants.yaml` if not needed).
3. **Network Policy (`gdc-project-network-policies`)** on `GLOBAL_API_CONTEXT`: Creates `allow-web-db-traffic` opening TCP ports `8080` (HTTP) and `5432` (PostgreSQL).
4. **Virtual Machines (`gdc-vm`)** on `ADMIN_CLUSTER_CONTEXT`: Provisions `postgres-vm` and `apache-vm` with boot disks and SSH external access enabled.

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
PROJECT_NS=load-test-project-005 # Or your PROJECT_NAME override
ADMIN_CTX=<admin-cluster-context>

# 1. Verify VMs and retrieve internal + external SSH IPs
kubectl --context="$ADMIN_CTX" get virtualmachine -n "$PROJECT_NS"

DB_IP=$(kubectl --context="$ADMIN_CTX" get virtualmachine postgres-vm -n "$PROJECT_NS" -o jsonpath='{.status.network.interfaces[0].ipAddresses[0]}' | cut -d/ -f1)
DB_EXT=$(kubectl --context="$ADMIN_CTX" get virtualmachineexternalaccess postgres-vm -n "$PROJECT_NS" -o jsonpath='{.status.ingressIP}')
WEB_EXT=$(kubectl --context="$ADMIN_CTX" get virtualmachineexternalaccess apache-vm -n "$PROJECT_NS" -o jsonpath='{.status.ingressIP}')

# 2. Initialize PostgreSQL on postgres-vm
ssh -i <ssh-private-key> user@"$DB_EXT" "sudo apt-get update && sudo apt-get install -y postgresql && sudo systemctl start postgresql"
ssh -i <ssh-private-key> user@"$DB_EXT" "sudo -u postgres psql -c \"CREATE DATABASE testdb;\" && sudo -u postgres psql -c \"ALTER USER postgres WITH PASSWORD 'dbpassword123';\""
ssh -i <ssh-private-key> user@"$DB_EXT" "echo \"listen_addresses = '*'\" | sudo tee -a /etc/postgresql/*/main/postgresql.conf && echo \"host all all 0.0.0.0/0 md5\" | sudo tee -a /etc/postgresql/*/main/pg_hba.conf && sudo systemctl restart postgresql"

# 3. Start the query web server on apache-vm
ssh -i <ssh-private-key> user@"$WEB_EXT" "sudo apt-get update && sudo apt-get install -y python3-pip apache2-utils && pip3 install pg8000 --break-system-packages"
ssh -i <ssh-private-key> user@"$WEB_EXT" "cat << 'PYEOF' > server.py
import http.server
import pg8000.dbapi

class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        try:
            conn = pg8000.dbapi.connect(database='testdb', user='postgres', password='dbpassword123', host='$DB_IP', port=5432)
            cur = conn.cursor()
            cur.execute('SELECT 1;')
            res = cur.fetchone()
            cur.close()
            conn.close()
            self.send_response(200)
            self.end_headers()
            self.wfile.write(f'OK: {res[0]}'.encode())
        except Exception as exc:
            self.send_response(500)
            self.end_headers()
            self.wfile.write(f'ERR: {exc}'.encode())

http.server.HTTPServer(('0.0.0.0', 8080), Handler).serve_forever()
PYEOF
nohup python3 server.py > server.log 2>&1 &"

# 4. Run ApacheBench (Requests per second * 60 = Requests Per Minute)
ssh -i <ssh-private-key> user@"$WEB_EXT" "ab -n 2000 -c 20 http://localhost:8080/"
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
