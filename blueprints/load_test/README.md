# GDC Organization Load Testing Blueprints

Self-contained Helmfile blueprints for benchmarking container and virtual machine workloads in a Google Distributed Cloud (GDC) organization.

## Blueprints

| Blueprint | Target | Charts Deployed | Description |
| :--- | :--- | :--- | :--- |
| [`002-container-ipref3`](./002-container-ipref3/README.md) | Containers | `gdc-projects`, `gdc-iam-role-bindings`, `gdc-project-bindings`, `gdc-iperf3` | Container-to-container network throughput test using `iperf3`. |
| [`003-vm-ipref3`](./003-vm-ipref3/README.md) | Virtual Machines | `gdc-projects`, `gdc-iam-role-bindings`, `gdc-project-bindings`, `gdc-project-network-policies`, `gdc-vm` | VM-to-VM network throughput test using `iperf3`. |
| [`004-container-apache-postgres`](./004-container-apache-postgres/README.md) | Containers | `gdc-projects`, `gdc-iam-role-bindings`, `gdc-project-bindings`, `gdc-apache-postgres` | Containerized web server + PostgreSQL query benchmark using ApacheBench (`ab`). |
| [`005-vm-apache-postgres`](./005-vm-apache-postgres/README.md) | Virtual Machines | `gdc-projects`, `gdc-iam-role-bindings`, `gdc-project-bindings`, `gdc-project-network-policies`, `gdc-vm` | VM-to-VM web server + PostgreSQL query benchmark using ApacheBench (`ab`). |

## Prerequisites

- `kubectl`, `helm` (v3.10+), and `helmfile` (v1.2.1+)
- Existing kubeconfig contexts authenticated to your GDC organization's **Global API** and **Org Admin / User** clusters
- A release state project/namespace (`helm-root` by default, configurable via `RELEASE_NAMESPACE` or `release_namespace` in `tenants.yaml`) where the caller holds `secret-admin` to store Helm release secrets

### Persona Permissions

- **Infrastructure Operator (IO) / Platform Admin (PA) — Full Stack**: Requires org-level permissions to create projects, IAM bindings, and cluster bindings (`project-creator`, `organization-iam-admin` or `project-iam-admin`, `user-cluster-admin`), plus `secret-admin` in `helm-root`. Runs `helmfile sync` to provision both the project infrastructure and load test workloads.
- **Application Operator (AO) — Workload Only**: Given an existing, cluster-bound project with workload roles (`project-editor` for containers or `project-vm-admin` for VMs, `project-networkpolicy-admin`, and `secret-admin` in that project), runs only the workload tiers using `--selector` with `PROJECT_NAME` and `RELEASE_NAMESPACE` set to the existing project.

## Common Environment Variables

All parameters can be edited directly in each blueprint's `tenants.yaml` or overridden at runtime:

| Variable | Default | Description |
| :--- | :--- | :--- |
| `GLOBAL_API_CONTEXT` | `global-api` | Kubeconfig context for the GDC Global API server. |
| `ADMIN_CLUSTER_CONTEXT` | `org-admin` | Kubeconfig context for the Org Admin / Zonal API cluster (hosts `ProjectBinding`s and VMs). |
| `USER_CLUSTER_CONTEXT` | `$ADMIN_CLUSTER_CONTEXT` | *(Container blueprints only)* Kubeconfig context for the target User/Shared cluster hosting container workloads. |
| `USER_EMAIL` | `subject_name` in `tenants.yaml` | User (or group) principal granted project IAM roles. |
| `USER_CLUSTER_NAME` | `clusterName` in `tenants.yaml` | Target cluster name referenced in `ProjectBinding`. |
| `PROJECT_NAME` | `projects[].name` in `tenants.yaml` | Overrides the target GDC project / namespace name. |
| `RELEASE_NAMESPACE` | `helm-root` | Namespace where Helm stores release state secrets. |
