Copyright 2026 Google. This software is provided as-is, without warranty or representation for any use or purpose. Your use of it is subject to your agreement with Google.

# Air-Gapped Packaging & Sideloading Guide

> **Version:** 1.1

This guide explains how to package the Gemma 4 Inference Gateway assets from an internet-connected bastion (like a Google Cloud Workstation) and transfer them to the GDC air-gapped (GDC-ag) environment using the GDC blueprint standard format.

> For detailed instructions on provisioning multi-GPU nodes, configuring Helm parameters, and scaling vLLM workloads, refer to the [GDC Production Serving Guide: vLLM & Gemma 4](./vllm-serving-guide.md).

---

## GDC Platform Prerequisites

Deploying the full **Gemma 4 Dedicated Inference Gateway** stack in production GDC air-gapped environments requires coordinating several platform resources. The gateway and its companion **Gemma Client Application** rely on these pre-requisites to enable secure multi-tenant, high-capacity serving.

> [!TIP]
> **GCP Staging & Sandbox Emulation Note:**
> If you are testing or validating this entire setup inside a GCP GKE development sandbox rather than a live air-gapped GDC production rack, refer to the **[GCP Quickstart Guide](../tutorials/quickstart_on_GCP.md)**. The guide contains the exact commands to provision the GKE GPU cluster, configure symmetrical node labels (`app=vllm-26b`, `app=vllm-31b`, `app=client`), and deploy PostgreSQL database emulation (`statefulset-postgres.yaml`).

### 1. Target GDC Standard Cluster (Project-Scoped Only)
* **Constraint**: This blueprint targets **project-scoped GDC-ag standard clusters only** (zonal `cluster.gdc.goog/v1` `Cluster` in `<your-project-id>`). Shared clusters (organization-scoped clusters in `platform`) are not supported because standard clusters provide control over custom namespaces, CRDs, `ClusterRole`s, and customer-managed L7 controllers (Envoy Gateway, Envoy Agent Router, `InferencePool`).
* **Minimum Version**: GPU node pools on standard clusters are officially supported starting in **GDC air-gapped `1.16.2-hf1`** (MIG partitioning schemes are not automatically reconciled on standard clusters, and full physical GPUs are allocated).
* **API Configuration**: Declare GPU node pools inline under `spec.nodePools` on your project-scoped `Cluster` resource on the zonal management API server (not a separate `NodePool` CR):

  **Example: GPU Node Pool inside `Cluster` (`standard-cluster.yaml`)**
  ```yaml
  # Excerpt inside apiVersion: cluster.gdc.goog/v1, kind: Cluster, namespace: <your-project-id>
  spec:
    nodePools:
    - name: vllm-gpu-nodepool
      machineTypeName: a3-highgpu-1g-gdc  # GDC H100/A100-enabled hardware type
      nodeCount: 2
      taints:
      - key: nvidia.com/gpu
        value: "present"
        effect: NoSchedule
  ```

### 2. GDC Database Services (PostgreSQL)
* **Why?** To enable persistent multi-tenant workflows, dynamic PostgreSQL services must be pre-provisioned.
* **Usage**:
  - **Session Caching**: Stores multi-user chat history, token analytics, and active session states.
  - **Governance Auditing**: Logs proxy metrics, classification triggers, and admin blocklist registers.
* **API Configuration**: Create the prerequisite admin password `Secret` (`db-pw-gemma-client-db`) and the managed database instance via the `postgresql.dbadmin.gdc.goog/v1` `DBCluster` API in your project namespace on `ZONE_KUBECONFIG`.
  
  **Example: DBCluster Resource (`gemma-db-cluster.yaml`)**
  ```yaml
  apiVersion: v1
  kind: Secret
  metadata:
    name: db-pw-gemma-client-db
    namespace: <your-project-id>
  type: Opaque
  data:
    # Key must match DBCluster metadata.name; replace with base64-encoded dbsadmin password before applying on ZONE_KUBECONFIG
    gemma-client-db: "Q0hBTkdFX01FX0RCX0FETUlOX1BBU1NXT1JE"
  ---
  apiVersion: postgresql.dbadmin.gdc.goog/v1
  kind: DBCluster
  metadata:
    name: gemma-client-db
    namespace: <your-project-id>
  spec:
    availability:
      enableHighAvailability: true
      enableAutoFailover: true
    primarySpec:
      adminUser:
        passwordRef:
          name: db-pw-gemma-client-db
      version: "15"
      resources:
        cpu: 4
        memory: 16Gi
        disks:
          - name: DataDisk
            size: 250Gi
  ```
* **Database Schema Application (Manual)**: Because standard application workloads lack extension installation privileges inside GDC, the database operator must manually initialize the schema as `dbsadmin` before deploying the client application.
  
  1. Retrieve the primary endpoint (`.status.primary.url`, stripping its `:5432` port suffix) and TLS CA certificate (`Secret/dbs-certificates`) from `ZONE_KUBECONFIG`, then connect to your `DBCluster` instance as `dbsadmin` via `psql` and create `Secret/gemma-client-db-credentials` on the User Cluster:
     ```bash
     DB_URL=$(kubectl --kubeconfig="${ZONE_KUBECONFIG}" get dbcluster.postgresql.dbadmin.gdc.goog gemma-client-db \
       -n <your-project-id> -o jsonpath='{.status.primary.url}')
     DB_HOST="${DB_URL%:5432}"
     kubectl --kubeconfig="${ZONE_KUBECONFIG}" get secret dbs-certificates \
       -n <your-project-id> -o jsonpath="{.data['dbs-pg-cert-gemma-client-db']}" | base64 -d > gemma-client-db-ca.crt

     kubectl --kubeconfig="${STANDARD_CLUSTER_KUBECONFIG}" create secret generic gemma-client-db-credentials \
       --namespace=<your-project-id> \
       --from-file=ca.crt=./gemma-client-db-ca.crt \
       --from-literal=connection_string="postgresql://dbsadmin:<DBSADMIN_PASSWORD>@${DB_HOST}:5432/postgres?sslmode=verify-ca&sslrootcert=/etc/db-tls/ca.crt"

     PGPASSWORD="<DBSADMIN_PASSWORD>" PGSSLMODE=verify-ca PGSSLROOTCERT=./gemma-client-db-ca.crt \
       psql -h "${DB_HOST}" -p 5432 -U dbsadmin -d postgres
     ```
  2. Apply the following SQL schema definitions:
     ```sql
     CREATE EXTENSION IF NOT EXISTS "uuid-ossp";

     CREATE TABLE IF NOT EXISTS chats (
         id UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
         user_id VARCHAR(255) NOT NULL,
         title TEXT,
         created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
         updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
     );

     CREATE TABLE IF NOT EXISTS messages (
         id UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
         chat_id UUID REFERENCES chats(id) ON DELETE CASCADE,
         role VARCHAR(50) NOT NULL,
         content TEXT NOT NULL,
         created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
     );

     CREATE TABLE IF NOT EXISTS files (
         id UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
         user_id VARCHAR(255),
         filename VARCHAR(255) NOT NULL,
         gcs_path TEXT NOT NULL,
         file_size_bytes BIGINT,
         content_type VARCHAR(100),
         uploaded_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
         is_shared BOOLEAN DEFAULT FALSE
     );

     CREATE INDEX IF NOT EXISTS idx_chats_user_id ON chats(user_id);
     CREATE INDEX IF NOT EXISTS idx_messages_chat_id ON messages(chat_id);
     CREATE INDEX IF NOT EXISTS idx_files_user_id ON files(user_id);
     ```

### 3. GDC Object Storage Buckets
* **Why?** Vision/Video multimodal workloads dynamically store media uploads and vision token payload files.
* **Usage**: S3/GCS-compatible buckets must be provisioned within the GDC project namespace.
* **CLI Configuration**: Create the storage bucket using the `gdcloud` CLI tool:
  ```bash
  gdcloud storage buckets create gs://gemma-client-files-<your-project-id> \
    --project=<your-project-id> \
    --location=<gdc-location>
  ```
* **Integration**: The client frontend and proxy gateway leverage this bucket for dynamic file caching, bypassing local disk limitations.

### 4. Gemma Client Application (Core Gateway Consumer)
* **Why?** The gateway itself is a middle-tier routing proxy. The user-facing UI and session backend reside inside **`gemma-client/`**, which is a key component of the architecture.
* **Prerequisites**:
  - **GDC IAM Permission Bindings**: GDC air-gapped environments do **not** support GCP Workload Identity. Instead, all service accounts are native GKE/GDC accounts. Access control to platform resources is authorized by binding local GDC IAM roles to the application `ServiceAccount` (`gemma-client-sa`).
    
    **CLI Method (`gdcloud`):**
    ```bash
    gdcloud iam service-accounts create gemma-client-sa --project=<your-project-id> || true
    gdcloud projects add-iam-policy-binding <your-project-id> \
      --role=roles/project-bucket-object-admin \
      --member="serviceAccount:<your-project-id>:gemma-client-sa"
    ```

    **GitOps Method (`iam-policy-binding.yaml`, applied on `GLOBAL_API_KUBECONFIG`):**
    ```yaml
    apiVersion: iam.global.gdc.goog/v1
    kind: IAMRoleBinding
    metadata:
      name: gemma-client-sa--project-bucket-object-admin
      namespace: <your-project-id>
      labels:
        iam.global.gdc.goog/iam-role-name: project-bucket-object-admin
    spec:
      subjects:
      - kind: ServiceAccount
        name: gemma-client-sa
        namespace: <your-project-id>
      roleRef:
        apiGroup: iam.global.gdc.goog/v1
        kind: IAMRole
        name: project-bucket-object-admin
    ```
  - **Ingress Connectivity**: A dynamic Ingress controller and GDC LoadBalancer IP must expose the client interface to GDC internal user networks.

---

## 1. Overview of Assets to Package
To run the gateway offline, you must bundle:
1. **Complete Transfer Bundle** (`gemma-gateway-gdc-bundle.tar.gz`)
2. **Helm Charts, Manifests & Gemma Client Application**
3. **Baked Images** (Ollama or vLLM baked models and Gateway Proxy)
4. **Integrity Checksums** (`BOM.txt` and `manifest.txt`)

---

## 2. Building and Exporting the Bundle (Internet Connected)

Instead of manually tarring individual files, use the `package-for-gdc.sh` script to automatically produce a complete self-contained transfer bundle mirroring exactly the GDC blueprint structure.

### 2.1. Package for Ollama (Optimsed for testing quick validation)
```bash
export INFERENCE_ENGINE="ollama"
export REGISTRY_HOST="us-central1-docker.pkg.dev/your-gdc-project/gemma-repo"
./scripts/package-for-gdc.sh
```

### 2.2. Package for vLLM (Production/Advanced)
```bash
export INFERENCE_ENGINE="vllm"
export REGISTRY_HOST="us-central1-docker.pkg.dev/your-gdc-project/gemma-repo"
./scripts/package-for-gdc.sh
```

### 2.3. Package Both Simultaneously
```bash
export INFERENCE_ENGINE="all"
export REGISTRY_HOST="us-central1-docker.pkg.dev/your-gdc-project/gemma-repo"
./scripts/package-for-gdc.sh
### 2.4. Package Client Only
```bash
export INFERENCE_ENGINE="client"
export REGISTRY_HOST="us-central1-docker.pkg.dev/your-gdc-project/gemma-repo"
./scripts/package-for-gdc.sh
```

### 2.5. Packaging Gated Model Weights (MoE 26B, Dense 31B, Multimodal 8B)
To serve the model weights offline inside GDC air-gapped rack volumes (bypassing HuggingFace network dependencies entirely), you must download and stage the unquantized model weights before perimeter transfers:

> [!IMPORTANT]
> **Engine Weight Packaging Differences (Ollama vs. vLLM):**
> - **Ollama Serving (Pre-Baked)**: Ollama container images are fully self-contained because our building scripts compile the weights **directly into the baked image filesystem layers**. If you are deploying Ollama for developers/testing, you do **not** need to execute the separate downloading or compression steps in this section!
> - **vLLM Serving (Dynamic Mounts)**: vLLM serving containers are kept lightweight and strictly rootless, meaning **they do not bundle any model weights** internally. Instead, vLLM mounts weights dynamically from dynamic SAN Persistent Volumes. 
> - **Operational Rule**: **This Section (2.5) is strictly and only required if you are deploying the production-grade vLLM serving engine!**

```bash
# 1. Authenticate against the gated HuggingFace Hub on your staging workstation
huggingface-cli login --token <YOUR_HF_TOKEN>

# 2. Download the desired Gemma 4 variant unquantized weights locally:
# MoE 26B (Production):
huggingface-cli download google/gemma-4-26B-A4B-it --local-dir ./packages/gemma-4-26B-A4B-it-weights
# Dense 31B (Production):
huggingface-cli download google/gemma-4-31B-it --local-dir ./packages/gemma-4-31B-it-weights
# Multimodal 8B (Workstation Sandboxes):
huggingface-cli download google/gemma-4-E4B-it --local-dir ./packages/gemma-4-E4B-it-weights

# 3. Compress all downloaded weight directories into secure transfer archives
tar -czf ./packages/gemma-4-26B-A4B-it-weights.tar.gz -C ./packages gemma-4-26B-A4B-it-weights
tar -czf ./packages/gemma-4-31B-it-weights.tar.gz -C ./packages gemma-4-31B-it-weights
tar -czf ./packages/gemma-4-E4B-it-weights.tar.gz -C ./packages gemma-4-E4B-it-weights
```

### 2.6. Staging & Replicating Production Assets to `GDC-blueprints` and `gdc-iac-org`

Whenever you update Gateway/Client source code, Helm charts (`blueprints/*`, `standalone/chart`, `gemma-client/chart`), or documentation in `gdc_gemma_gw`, run the 3-step production staging pipeline to update `deploy-to-production/` and replicate strictly GDC-ag production-ready assets into `GDC-blueprints` and `gdc-iac-org`:

> [!IMPORTANT]
> **Automatic Stripping of GCP-Only Assets (`GCP_ONLY_IGNORED`):**
> `scripts/stage_production_assets.py` automatically strips all GCP/GKE staging-only manifests, scripts, and tutorials (`gemma-client/manifests/gcp/`, `scripts/verify-e2e-gcp-staging.py`, `scripts/cleanup-e2e-gcp.sh`, `docs/tutorials/ai_enabled_e2e_gcp_staging_guide.md`, `docs/tutorials/quickstart_on_GCP.md`, and `docs/testing/gcp-sandbox-keycloak-testing-strategy.md`) so `deploy-to-production/` and `gdc-iac-org` remain 100% GDC-ag production-only.

```bash
# Step 1: Stage production-only assets in gdc_gemma_gw/deploy-to-production/
# (Use ~/GitHub/... on a Cloud Workstation or ~/src/... on Cloudtop)
cd ~/GitHub/gdc_gemma_gw
python3 scripts/stage_production_assets.py all --skip-images

# Step 2: Stage all patterns + sync external gdc_gemma_gw into GDC-blueprints/deploy-to-production/
cd ~/GitHub/GDC-blueprints
python3 scripts/stage_production_assets.py all --skip-images --sync-external-gemma-gw

# Step 3: Replicate strictly production-only assets into gdc-iac-org/blueprints/
rsync -av --delete --exclude='README.md' \
  ~/GitHub/GDC-blueprints/deploy-to-production/ \
  ~/GitHub/gdc-iac-org/blueprints/
```

---


## 3. Transfer and Ingest (GDC-ag Environment)

This section provides the absolute, step-by-step deployment instructions for new GDC operators receiving the packaged payload files inside the air-gappedRack boundaries.

### 3.1. Step 1: Loading Container Images to GDC Managed Harbor Registry
> [!NOTE]
> **GDC Managed Harbor & Cluster Trust Setup:**
> - **Provision Managed Harbor:** Create a project-scoped Harbor instance via `gdcloud harbor instances create ${HARBOR_INSTANCE} --project=${PROJECT}` and `gdcloud harbor harbor-projects create ${HARBOR_PROJECT} --project=${PROJECT} --instance=${HARBOR_INSTANCE}` (or declaratively via `charts/gdc-harbors`).
> - **Robot Account & Pull Secret:** Create a Harbor Robot Account, run `docker login -u "${HARBOR_USER}" -p "${HARBOR_SECRET}" "${REGISTRY}"`, and create the Kubernetes pull secret (`kubectl create secret docker-registry ${HARBOR_INSTANCE}-creds --from-file=.dockerconfigjson=${HOME}/.docker/config.json -n gemma-inference`).
> - **Standard Cluster TLS Trust:** On a standard cluster, ensure the `registryMirrors` section of the `Cluster` resource includes a `caCertSecretRef` (`trust-store-root-ext` in `anthos-creds`) entry for your Managed Harbor endpoint. (See `tools/mirror-images/README.md` in `gdc-iac-org` for complete details.)

1. Move the generated `packages/gemma-gateway-gdc/` staging folders into your offline rack workstations.
2. Extract the container image targets:
   `docker load -i gateway/ollama/gemma-gateway-gdc-images.tar` (For Ollama serving)
   OR `docker load -i gateway/vllm/gemma-gateway-gdc-images.tar` (For vLLM serving)
3. Tag and push the loaded image slots over to your internal GDC Managed Harbor registry (or use `mirror_images.py --load-dir ... --registry "${REGISTRY}/${HARBOR_PROJECT}"`):
   ```bash
   docker tag <IMAGE_ID> ${REGISTRY:?}/${HARBOR_PROJECT:?}/gemma-proxy:latest
   docker push ${REGISTRY:?}/${HARBOR_PROJECT:?}/gemma-proxy:latest
   ```

---

### 3.2. Step 2: Provisioning Model Weights in dynamic GDC SAN Volumes

#### Pathway A: The Ollama Testing serving setup
Ollama model weights (`26B MoE` or `31B Dense`) are **pre-baked directly inside the container images** staged in Step 3.1. You do **not** need to map separate storage volume downloads! Move straight to Step 3.3.

#### Pathway B: The High-Performance vLLM Production serving setup
vLLM serves unquantized model weights directly from the cluster's Persistent Volumes. Extract the weights payloads staged under Section 2.5 based on your hardware GPU resources:

##### 1. Option 1: Dynamic GKE sandboxes (L4 GPUs, 24GB VRAM)
If validating code logic inside limited sandboxes, leverage the smaller unquantized weights package (`8B Multimodal` variant):
```bash
# Extract the 8B weights payload directly onto the dynamic storage pool
tar -xzf packages/gemma-4-E4B-it-weights.tar.gz -C /models/gemma-4-E4B-it-weights/
```

##### 2. Option 2: GDC Production racks (Multi-GPU nodes, H100/A100 pools)
If launching concurrent unquantized serving under full GDC enterprise rack hardware, leverage the unquantized weights packages (`26B MoE` / `31B Dense`):
```bash
# Extract the unquantized MoE weights payload into the dynamic SAN storage pool
tar -xzf packages/gemma-4-26B-A4B-it-weights.tar.gz -C /models/gemma-4-26B-A4B-it-weights/
```

---

### 3.3. Step 3: Deploying serving blueprints using Helm

Now, finalize your cluster serving deployment by applying the respective Helm templates:

#### Pathway A: Launching Ollama:
Extract the manifest bundles and execute your local installation scripts:
```bash
tar -xzf gateway/ollama/gemma-gateway-gdc-manifests.tar.gz
./standalone/install-all.sh
```

#### Pathway B: Launching vLLM (GDC Production Dual-Model serving on NVIDIA H200 141GB):
Extract the manifests bundle, initialize the namespace, and deploy the dual serving blueprints concurrently. We enforce GDC SAN dynamic persistent volumes (`standard-rwx`), local model paths (`/models/gemma-4-*`), 32768 context length on 141GB H200 GPUs, 96Gi host memory limits, and bare-metal GPU node pool selectors (`cloud.google.com/gke-accelerator: null`) by passing `-f blueprints/vllm-gke/values-gdc.yaml` (see [Section 3.3 of the vLLM Serving Guide](./vllm-serving-guide.md#33-pre-deployment-production-adaptations--deploying-via-helm-nvidia-h200-141gb) for the complete pre-deployment production checklist):

```bash
tar -xzf gateway/vllm/gemma-gateway-gdc-manifests.tar.gz

export REGISTRY_HOST="harbor.gdc.local/gemma-repo" # Map to your local GDC Managed Harbor registry
export TAG="v1.0.0"

# 1. Create target namespace
kubectl apply -f standalone/manifests/00-namespace.yaml

# 2. Deploy GDC Production Release A (26B MoE - Latency Optimized on 1x H200 141GB)
helm upgrade --install vllm-26b ./blueprints/vllm-gke -n gemma-inference \
  -f ./blueprints/vllm-gke/values-gdc.yaml \
  --set image.repository="${REGISTRY_HOST}/vllm-openai" \
  --set image.tag="${TAG}" \
  --set persistence.existingClaim="vllm-26b-weights-pvc" \
  --set model.name="/models/gemma-4-26B-A4B-it-weights" \
  --set model.servedModelName="gemma4:26b" \
  --set model.maxModelLen=32768 \
  --set model.tensorParallelSize=1 \
  --set resources.limits.gpu=1 \
  --set nodeSelector.pool="gpu-moe"

# 3. Deploy GDC Production Release B (31B Dense - Reasoning Optimized on 1x H200 141GB)
helm upgrade --install vllm-31b ./blueprints/vllm-gke -n gemma-inference \
  -f ./blueprints/vllm-gke/values-gdc.yaml \
  --set image.repository="${REGISTRY_HOST}/vllm-openai" \
  --set image.tag="${TAG}" \
  --set persistence.existingClaim="vllm-31b-weights-pvc" \
  --set model.name="/models/gemma-4-31B-it-weights" \
  --set model.servedModelName="gemma4:31b" \
  --set model.maxModelLen=32768 \
  --set model.tensorParallelSize=1 \
  --set resources.limits.gpu=1 \
  --set nodeSelector.pool="gpu-dense"

# 4. Deploy the corresponding production vLLM gateway proxy manifest
export INFERENCE_ENGINE="vllm"
./standalone/install-all.sh
```

---

## 4. Air-Gapped Deployment Verification

Once deployed, verification cannot be done using normal web browsers or `port-forward`. You must test inside the cluster over internal DNS:

1. Refer to the [Testing Methodology](../testing/testing-methodology.md) to start an ephemeral test client pod inside the `gemma-inference` namespace.
2. Use `curl` to test gateway parameters and trigger inference calls directly against `http://gemma-gateway.gemma-inference.svc.cluster.local/v1/chat/completions`.

---

## 5. Cross-Project Gateway Sharing & Enterprise Authentication

In enterprise GDC air-gapped (GDC-ag) organizations, multiple distinct tenant projects often share a central, high-performance **Gemma 4 Dedicated Inference Gateway** to optimize expensive GPU allocation. 

This section explains how applications running in different project namespaces and clusters can securely consume the shared gateway.

### 5.1. Cross-Namespace Network Routing

Depending on whether the client application runs in the **same standard cluster** (different namespaces) or a **separate standard cluster / project** within the GDC organization, configure network connectivity accordingly:

#### Pathway A: Same Standard Cluster (KubeDNS)
Workloads running in different namespaces within the same standard cluster can directly address the Inference Gateway via internal Kubernetes DNS:
`http://gemma-gateway.gemma-inference.svc.cluster.local/v1`

Apply a standard Kubernetes `NetworkPolicy` inside the serving namespace (`gemma-inference`) to authorize incoming traffic from caller namespaces. Note that GDC network policies evaluate additively: `NetworkPolicy` `Allow` rules isolate intra-cluster pods and namespaces only after removing or replacing the default `base-policy-allow-intra-project-traffic` policy, or adding explicit `Deny` `ProjectNetworkPolicy` rules. Apply replacement `Allow` policies and verify they are ready before deleting `base-policy-allow-intra-project-traffic`, because deleting it first immediately blocks all intra-project traffic across every zone:

**Example: Intra-Cluster NetworkPolicy (`gateway-allow-ingress.yaml`)**
```yaml
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: allow-tenant-ingress-to-gateway
  namespace: gemma-inference
spec:
  podSelector:
    matchLabels:
      app: gemma-gateway
  policyTypes:
  - Ingress
  ingress:
  - from:
    - namespaceSelector:
        matchLabels:
          kubernetes.io/metadata.name: <your-caller-namespace>
    ports:
    - protocol: TCP
      port: 8080
```

#### Pathway B: Cross-Cluster / Cross-Project Access (Zonal ILB or Customer-Managed Gateway API)
If the client application resides in a separate standard cluster or project, it cannot use cluster-local DNS. On standard clusters, Kubernetes `Service` (`type: LoadBalancer`) is the only supported GDC load balancer mechanism (zonal only), and no managed L7 Gateway controller is pre-installed.

1. **Zonal Internal Load Balancer (L4, `standalone/manifests/03-gateway-ilb-service.yaml`):**
   ```yaml
   apiVersion: v1
   kind: Service
   metadata:
     name: gemma-gateway-ilb
     namespace: gemma-inference
     annotations:
       networking.gke.io/load-balancer-type: internal
   spec:
     type: LoadBalancer
     ports:
     - port: 80
       protocol: TCP
       targetPort: 8080
     selector:
       app: gemma-gateway
   ```
   Pair this with a `ProjectNetworkPolicy` on the zonal management API server authorizing caller projects (or client `ipBlocks` if exposing via ELB without the `internal` annotation, because ELB uses Direct Server Return). Because GDC `LoadBalancer` Services perform Layer 4 TCP/UDP passthrough without terminating TLS, omitting the optional Gateway API controller requires terminating TLS directly on `gemma-gateway` or an in-namespace TLS proxy using a `cert-manager` certificate so tokens, API keys, and OIDC flows are not sent in cleartext.

2. **Optional Customer-Managed L7 Gateway API (`02-gateway-httproute.yaml`):**
   If you have installed a customer-managed Gateway API controller (such as Envoy Gateway) backed by a standard-cluster `LoadBalancer` Service (add `networking.gke.io/load-balancer-type: internal` when internal ILB exposure is intended; omitting it provisions an external load balancer from the external IP pool), bind an `HTTPRoute` to your `Gateway` (or enable `apps.httpRoute.enabled=true` in `standalone/chart`):

   ```yaml
   apiVersion: gateway.networking.k8s.io/v1
   kind: HTTPRoute
   metadata:
     name: gemma-gateway-route
     namespace: gemma-inference
   spec:
     parentRefs:
     - group: gateway.networking.k8s.io
       kind: Gateway
       name: envoy-gateway # Replace with your customer-managed Gateway name
       namespace: gemma-inference
     hostnames:
     - "gemma-gateway.gdc.local"
     rules:
     - matches:
       - path:
           type: PathPrefix
           value: /
       backendRefs:
       - name: gemma-gateway
         port: 80
   ```
Once applied and registered in private DNS, caller projects can resolve `http://gemma-gateway.gdc.local/v1` (or the ILB VIP) inside the private GDC network.

---

### 5.2. OIDC User Authentication (Keycloak Federation)

In production air-gapped environments, cross-project gateway access must be cryptographically protected to maintain secure user boundaries, auditing, and Role-Based Access Control (RBAC).

*   **Keycloak Integration**: To secure user sessions, transition client applications from "Mock User" modes to federated OpenID Connect (OIDC) authentication using Keycloak running natively on GDC.
*   **Architecture & Claims Validation**: The client frontend triggers the OIDC Authorization Code Flow (with PKCE) directly against Keycloak, obtaining a JWT (Access Token) which is dynamically attached as an `Authorization: Bearer <JWT>` header to downstream requests. The FastAPI backend cryptographically validates this signature using the Keycloak certificates (`/certs`).
*   **Detailed Implementation Guide**: Refer to the complete, step-by-step [Keycloak Integration Guide](./keycloak_integration_guide.md) for instructions on provisioning Keycloak Realms, configuring clients (`rag-frontend`), updating Axios token interceptors in React, and building robust OIDC validation middleware in python/FastAPI.



