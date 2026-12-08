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
"""In-cluster Kubernetes API client for `CronJob`/`Job`, Argo `CronWorkflow`/`Workflow` & Layer-2 targets."""

from __future__ import annotations

import json
import os
import threading
import time
from typing import Any
from urllib.parse import quote

from .security import TOCTOUConflictError


class InClusterK8sClient:
    """Least-privilege in-cluster K8s REST client using `p15-job-manager-sa` credentials (no extra deps)."""

    SA_TOKEN_PATH = "/var/run/secrets/kubernetes.io/serviceaccount/token"
    SA_CA_PATH = "/var/run/secrets/kubernetes.io/serviceaccount/ca.crt"
    TOKEN_CACHE_TTL_SECONDS = 60.0

    def __init__(self, api_server: str | None = None, timeout: float = 8.0) -> None:
        host = os.getenv("KUBERNETES_SERVICE_HOST", "").strip()
        port = os.getenv("KUBERNETES_SERVICE_PORT", "443").strip()
        self.api_server = (api_server or (f"https://{host}:{port}" if host else "")).rstrip("/")
        self.timeout = timeout
        self._client_lock = threading.Lock()
        self._http_client: Any = None
        self._token_cache: tuple[float, str] | None = None

    @classmethod
    def detect(cls) -> InClusterK8sClient | None:
        """Return an active client only when running inside a Kubernetes pod with ServiceAccount mount."""
        if (
            os.getenv("P15_DISABLE_IN_CLUSTER_K8S", "").strip().lower() in ("1", "true", "yes")
            or not os.getenv("KUBERNETES_SERVICE_HOST")
            or not os.path.exists(cls.SA_TOKEN_PATH)
        ):
            return None
        return cls()

    def _read_sa_token(self) -> str:
        now = time.monotonic()
        with self._client_lock:
            if self._token_cache is not None and (now - self._token_cache[0]) < self.TOKEN_CACHE_TTL_SECONDS:
                return self._token_cache[1]
        token = ""
        if os.path.exists(self.SA_TOKEN_PATH):
            with open(self.SA_TOKEN_PATH, "r", encoding="utf-8") as f:
                token = f.read().strip()
        with self._client_lock:
            self._token_cache = (now, token)
        return token

    def _client(self) -> tuple[Any, dict[str, str]]:
        """Return a persistent thread-safe pooled `httpx.Client` and fresh bearer headers."""
        import httpx

        with self._client_lock:
            if self._http_client is None or getattr(self._http_client, "is_closed", False):
                verify: str | bool = self.SA_CA_PATH if os.path.exists(self.SA_CA_PATH) else True
                self._http_client = httpx.Client(
                    timeout=self.timeout,
                    follow_redirects=False,
                    trust_env=False,
                    verify=verify,
                    limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
                )
            client = self._http_client
        token = self._read_sa_token()
        headers = {"Accept": "application/json", "Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return client, headers

    def close(self) -> None:
        with self._client_lock:
            if self._http_client is not None:
                try:
                    self._http_client.close()
                except Exception:
                    pass
                self._http_client = None

    def _collection_url(self, kind: str, namespace: str) -> str:
        ns = quote(namespace, safe="")
        core_map = {
            "ConfigMap": "configmaps",
            "Service": "services",
            "Pod": "pods",
        }
        if kind in core_map:
            return f"{self.api_server}/api/v1/namespaces/{ns}/{core_map[kind]}"
        apps_map = {
            "Deployment": "deployments",
            "StatefulSet": "statefulsets",
        }
        if kind in apps_map:
            return f"{self.api_server}/apis/apps/v1/namespaces/{ns}/{apps_map[kind]}"
        if kind == "CronJob":
            return f"{self.api_server}/apis/batch/v1/namespaces/{ns}/cronjobs"
        if kind == "Job":
            return f"{self.api_server}/apis/batch/v1/namespaces/{ns}/jobs"
        if kind == "CronWorkflow":
            return f"{self.api_server}/apis/argoproj.io/v1alpha1/namespaces/{ns}/cronworkflows"
        if kind == "Workflow":
            return f"{self.api_server}/apis/argoproj.io/v1alpha1/namespaces/{ns}/workflows"
        raise ValueError(f"Unsupported Kubernetes manifest kind: {kind!r}")

    @staticmethod
    def _raise_for_k8s_error(resp: Any, action: str) -> None:
        if resp.status_code < 400:
            return
        detail = ""
        try:
            body = resp.json()
            if isinstance(body, dict):
                detail = str(body.get("message") or body.get("reason") or "")
        except Exception:
            detail = (resp.text or "")[:240]
        raise RuntimeError(f"K8s {action} HTTP {resp.status_code}: {detail or resp.reason_phrase}")

    def inspect_target(self, kind: str, namespace: str, name: str) -> dict[str, Any]:
        """Fetch live KRM target state (including real `metadata.resourceVersion`) for Layer-2 TOCTOU."""
        url = f"{self._collection_url(kind, namespace)}/{quote(name, safe='')}"
        client, headers = self._client()
        resp = client.get(url, headers=headers)
        if resp.status_code == 404:
            raise KeyError(f"Kubernetes target {kind}/{namespace}/{name} not found")
        self._raise_for_k8s_error(resp, f"GET {kind}/{name}")
        return resp.json()

    def mutate_target(
        self,
        kind: str,
        namespace: str,
        name: str,
        patch: dict[str, Any],
        expected_resource_version: str | None = None,
    ) -> dict[str, Any]:
        """Apply a Layer-2 remediation merge-patch (with optimistic RV lock) or restore a snapshot."""
        url = f"{self._collection_url(kind, namespace)}/{quote(name, safe='')}"
        client, headers = self._client()
        patch_hdrs = {**headers, "Content-Type": "application/merge-patch+json"}

        if "restore_snapshot" in patch:
            snap = patch["restore_snapshot"] or {}
            snap_meta = snap.get("metadata") or {}
            snap_labels = dict(snap_meta.get("labels") or {})
            snap_annos = dict(snap_meta.get("annotations") or {})

            # Inspect current object so merge-patch explicitly nulls keys added after the snapshot
            cur_resp = client.get(url, headers=headers)
            cur_obj = cur_resp.json() if cur_resp.status_code == 200 else {}
            cur_meta = cur_obj.get("metadata") or {}
            cur_labels = dict(cur_meta.get("labels") or {})
            cur_annos = dict(cur_meta.get("annotations") or {})

            merged_labels: dict[str, Any] = {k: None for k in cur_labels if k not in snap_labels}
            merged_labels.update(snap_labels)
            merged_annos: dict[str, Any] = {k: None for k in cur_annos if k not in snap_annos}
            merged_annos.update(snap_annos)

            merge_body: dict[str, Any] = {
                "metadata": {
                    "labels": merged_labels,
                    "annotations": merged_annos,
                }
            }
            if "spec" in snap and isinstance(snap["spec"], dict):
                merge_body["spec"] = snap["spec"]
            if kind == "ConfigMap" and ("data" in snap or "data" in cur_obj):
                snap_data = dict(snap.get("data") or {})
                cur_data = dict(cur_obj.get("data") or {})
                merged_data: dict[str, Any] = {k: None for k in cur_data if k not in snap_data}
                merged_data.update(snap_data)
                merge_body["data"] = merged_data
            p_resp = client.patch(url, headers=patch_hdrs, json=merge_body)
            self._raise_for_k8s_error(p_resp, f"PATCH restore {kind}/{name}")
            return p_resp.json()

        patch_body = dict(patch)
        if expected_resource_version:
            meta_patch = dict(patch_body.get("metadata") or {})
            meta_patch["resourceVersion"] = str(expected_resource_version)
            patch_body["metadata"] = meta_patch

        p_resp = client.patch(url, headers=patch_hdrs, json=patch_body)
        if p_resp.status_code == 409:
            raise TOCTOUConflictError(
                f"Kubernetes 409 Conflict mutating {kind}/{namespace}/{name} "
                f"(expected resourceVersion={expected_resource_version!r})"
            )
        self._raise_for_k8s_error(p_resp, f"PATCH {kind}/{name}")
        return p_resp.json()

    def apply_manifest(self, manifest: dict[str, Any]) -> dict[str, Any]:
        """Create a CronJob/Job/CronWorkflow/Workflow; merge-patch schedules on 409 AlreadyExists."""
        kind = str(manifest["kind"])
        meta = manifest.get("metadata") or {}
        ns = str(meta["namespace"])
        name = str(meta["name"])
        base_url = self._collection_url(kind, ns)
        client, headers = self._client()
        resp = client.post(base_url, headers=headers, json=manifest)
        if resp.status_code in (200, 201):
            return resp.json()
        if resp.status_code == 409 and kind in ("CronJob", "CronWorkflow"):
            patch_hdrs = {**headers, "Content-Type": "application/merge-patch+json"}
            patch_body = {
                "metadata": {
                    "labels": meta.get("labels") or {},
                    "annotations": meta.get("annotations") or {},
                },
                "spec": manifest.get("spec") or {},
            }
            p_resp = client.patch(
                f"{base_url}/{quote(name, safe='')}", headers=patch_hdrs, json=patch_body
            )
            self._raise_for_k8s_error(p_resp, f"PATCH {kind}/{name}")
            return p_resp.json()
        if resp.status_code == 409 and kind in ("Job", "Workflow"):
            g_resp = client.get(f"{base_url}/{quote(name, safe='')}", headers=headers)
            if g_resp.status_code == 200:
                return g_resp.json()
        self._raise_for_k8s_error(resp, f"POST {kind}/{name}")
        return resp.json()

    def delete_resource(self, kind: str, namespace: str, name: str) -> bool:
        """Delete a CronJob/CronWorkflow/Job/Workflow cleanly (returns False on 404)."""
        url = f"{self._collection_url(kind, namespace)}/{quote(name, safe='')}?propagationPolicy=Background"
        client, headers = self._client()
        resp = client.delete(url, headers=headers)
        if resp.status_code == 404:
            return False
        self._raise_for_k8s_error(resp, f"DELETE {kind}/{name}")
        return True

    @staticmethod
    def _extract_workflow_exit_code(status: dict[str, Any]) -> int:
        """Extract real non-zero container exit code from Argo `status.nodes`, preferring exit code `2`."""
        nodes = status.get("nodes") or {}
        found_codes: list[int] = []
        if isinstance(nodes, dict):
            for node in nodes.values():
                if not isinstance(node, dict):
                    continue
                outputs = node.get("outputs") or {}
                raw_ec = outputs.get("exitCode")
                if raw_ec is not None and str(raw_ec).strip() != "":
                    try:
                        code = int(str(raw_ec).strip())
                        if code != 0:
                            found_codes.append(code)
                    except ValueError:
                        continue
        if 2 in found_codes:
            return 2
        return found_codes[-1] if found_codes else 1

    def _extract_job_pod_exit_code(self, client: Any, headers: dict[str, str], namespace: str, run_id: str) -> int:
        """Inspect terminated container exit codes for a failed `batch/v1` Job (preserving non-retryable `2`)."""
        ns = quote(namespace, safe="")
        found_codes: list[int] = []
        for selector in (f"job-name={run_id}", f"p15.gdc.goog/run-id={run_id}"):
            resp = client.get(
                f"{self.api_server}/api/v1/namespaces/{ns}/pods?labelSelector={quote(selector, safe='')}",
                headers=headers,
            )
            if resp.status_code != 200:
                continue
            items = resp.json().get("items") or []
            if not items:
                continue
            for pod in items:
                pod_status = pod.get("status") or {}
                for cs in pod_status.get("containerStatuses") or []:
                    term = (cs.get("state") or {}).get("terminated") or (cs.get("lastState") or {}).get("terminated")
                    if isinstance(term, dict) and term.get("exitCode") is not None:
                        try:
                            code = int(term["exitCode"])
                            if code != 0:
                                found_codes.append(code)
                        except (TypeError, ValueError):
                            continue
            if found_codes:
                break
        if 2 in found_codes:
            return 2
        return found_codes[-1] if found_codes else 1

    def get_run_status(self, engine_mode: str, namespace: str, run_id: str) -> dict[str, Any] | None:
        """Return `{phase: Running|Succeeded|Failed, exit_code: int|None}` or `None` if not found."""
        kind = "Workflow" if engine_mode == "argo" else "Job"
        url = f"{self._collection_url(kind, namespace)}/{quote(run_id, safe='')}"
        client, headers = self._client()
        resp = client.get(url, headers=headers)
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        obj = resp.json()

        status = obj.get("status") or {}
        if kind == "Workflow":
            phase = str(status.get("phase") or "Running")
            if phase == "Succeeded":
                return {"phase": "Succeeded", "exit_code": 0}
            if phase in ("Failed", "Error"):
                return {"phase": "Failed", "exit_code": self._extract_workflow_exit_code(status)}
            return {"phase": "Running", "exit_code": None}

        # batch/v1 Job: honour full `spec.completions` count and inspect real pod exit codes on failure
        desired_completions = max(1, int((obj.get("spec") or {}).get("completions") or 1))
        conditions = status.get("conditions") or []
        for cond in conditions:
            if cond.get("type") == "Complete" and cond.get("status") == "True":
                return {"phase": "Succeeded", "exit_code": 0}
            if cond.get("type") == "Failed" and cond.get("status") == "True":
                exit_code = self._extract_job_pod_exit_code(client, headers, namespace, run_id)
                return {"phase": "Failed", "exit_code": exit_code}
        if int(status.get("succeeded") or 0) >= desired_completions:
            return {"phase": "Succeeded", "exit_code": 0}
        return {"phase": "Running", "exit_code": None}

    def get_run_logs(self, engine_mode: str, namespace: str, run_id: str) -> str:
        """Fetch stdout logs from the worker pod associated with `run_id`."""
        ns = quote(namespace, safe="")
        selector = (
            f"workflows.argoproj.io/workflow={run_id}"
            if engine_mode == "argo"
            else f"p15.gdc.goog/run-id={run_id}"
        )
        client, headers = self._client()
        pods_resp = client.get(
            f"{self.api_server}/api/v1/namespaces/{ns}/pods?labelSelector={quote(selector, safe='')}",
            headers=headers,
        )
        if pods_resp.status_code != 200:
            return ""
        items = pods_resp.json().get("items") or []
        if not items:
            return ""
        pod_name = str(items[-1]["metadata"]["name"])
        containers = [c["name"] for c in (items[-1].get("spec", {}).get("containers") or [])]
        container = "main" if "main" in containers else (containers[0] if containers else "")
        log_url = f"{self.api_server}/api/v1/namespaces/{ns}/pods/{quote(pod_name, safe='')}/log"
        if container:
            log_url = f"{log_url}?container={quote(container, safe='')}"
        log_resp = client.get(log_url, headers=headers)
        if log_resp.status_code != 200:
            return ""
        return log_resp.text


def extract_json_summary_from_logs(log_text: str) -> dict[str, Any]:
    """Parse the final structured JSON summary emitted by `p15_jobs.runner` on stdout."""
    for line in reversed((log_text or "").splitlines()):
        stripped = line.strip()
        if not stripped.startswith("{") or not stripped.endswith("}"):
            continue
        try:
            parsed = json.loads(stripped)
            if isinstance(parsed, dict) and ("status" in parsed or "artifact_uri" in parsed):
                return parsed
        except json.JSONDecodeError:
            continue
    return {}
