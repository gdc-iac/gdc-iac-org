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
"""Fast Multi-Shard Quota Aggregator with `latest.json` Pointers, TTL Cache & PG Index.

Optimises the Per-Project Quotas Dashboard (`:8088`) for 100–2,000+ projects:
  1. Optional sub-50ms PostgreSQL read path (`platform_jobs.project_quota_index`) when
     configured and healthy, degrading seamlessly on DB failover.
  2. O(shards) Object Storage fast path: resolves each active shard's deterministic
     `wal/project-quotas/{job_id}/{shard_key}/latest.json` pointer and loads shard
     `result.json` payloads concurrently via `ThreadPoolExecutor` (avoiding redundant
     full-bucket `list_keys()` scans across tens of thousands of historical WALs and
     eliminating duplicate WAL + CSV reads).
  3. Thread-safe in-memory TTL cache (`DASHBOARD_CACHE_TTL_SECONDS`, default `20s`) so
     concurrent operators hit memory (`<5ms`) instead of hammering Object Storage.
  4. Strict server-side AO scoping: filters `projects[]`, `headroom.csv`, KPIs, AND
     redacts org-wide `shard_status[]` / `run_history[]` counts for non-PA principals.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import csv
from datetime import datetime, timezone
import io
import os
import threading
import time
from typing import Any

from common.storage import DualModeStorageAdapter
from .auth_oidc import DashboardPrincipal
from .k8s_registry import load_project_quota_registry_with_errors
from .pg_index import ProjectQuotaIndexStore
from .quota_common import ALLOWED_BREACH_ACTIONS, resolve_breach_action


class QuotaDashboardService:
    """Stateless read-only multi-shard aggregator backing the Per-Project Quotas Dashboard."""

    def __init__(
        self,
        storage: DualModeStorageAdapter | None = None,
        namespace: str | None = None,
        job_id: str | None = None,
        registry_override: dict[str, Any] | None = None,
        index_store: ProjectQuotaIndexStore | None = None,
        cache_ttl_seconds: float | None = None,
    ) -> None:
        self.storage = storage or DualModeStorageAdapter()
        self.namespace = (namespace or os.getenv("NAMESPACE", "test-project")).strip()
        self.job_id = (job_id or os.getenv("QUOTA_JOB_ID", "pa-project-quota-audit-15m")).strip()
        self.registry_override = registry_override
        self.index_store = index_store or ProjectQuotaIndexStore()
        self.cache_ttl_seconds = (
            float(cache_ttl_seconds)
            if cache_ttl_seconds is not None
            else float(os.getenv("DASHBOARD_CACHE_TTL_SECONDS", "20"))
        )
        self._cache_lock = threading.Lock()
        self._refresh_lock = threading.Lock()
        self._cached_bundle: tuple[float, dict[str, Any]] | None = None
        self._cache_hits = 0
        self._cache_misses = 0
        self._shard_captured_epoch: dict[str, float] = {}

    def get_cache_and_shard_stats(self) -> dict[str, Any]:
        """Return a thread-safe snapshot of cache hit/miss counts and shard epoch timestamps."""
        with self._cache_lock:
            return {
                "cache_hits": self._cache_hits,
                "cache_misses": self._cache_misses,
                "shard_captured_epoch": dict(self._shard_captured_epoch),
            }

    @staticmethod
    def _parse_iso_epoch(raw_ts: str) -> float | None:
        cleaned = str(raw_ts or "").strip()
        if not cleaned:
            return None
        try:
            if cleaned.endswith("Z"):
                cleaned = cleaned[:-1] + "+00:00"
            dt = datetime.fromisoformat(cleaned)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            return None

    def invalidate_cache(self) -> None:
        with self._cache_lock:
            self._cached_bundle = None

    def _try_load_via_shard_pointers(
        self,
        known_shards: list[str],
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], dict[str, Any] | None, list[dict[str, Any]]] | None:
        """O(shards) parallel fetch using deterministic `wal/project-quotas/{job}/{shard}/latest.json`."""
        candidate_shards = list(dict.fromkeys([s for s in known_shards if s] + ["all"]))
        if not candidate_shards:
            return None

        def _fetch_one(skey: str) -> tuple[str, dict[str, Any], dict[str, Any] | None] | None:
            ptr_key = f"wal/project-quotas/{self.job_id}/{skey}/latest.json"
            try:
                ptr = self.storage.get_json(ptr_key)
            except Exception:
                return None
            if not isinstance(ptr, dict):
                return None
            res_doc: dict[str, Any] | None = None
            rkey = str(ptr.get("result_key") or "").strip()
            if rkey:
                try:
                    res_doc = self.storage.get_json(rkey)
                except Exception:
                    res_doc = None
            if res_doc is None:
                wkey = str(ptr.get("wal_key") or "").strip()
                if wkey:
                    try:
                        res_doc = self.storage.get_json(wkey)
                    except Exception:
                        res_doc = None
            return skey, ptr, res_doc

        workers = min(8, len(candidate_shards))
        if workers > 1:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                loaded = [item for item in pool.map(_fetch_one, candidate_shards) if item is not None]
        else:
            one = _fetch_one(candidate_shards[0])
            loaded = [one] if one is not None else []

        if not loaded:
            return None

        merged_headroom: list[dict[str, Any]] = []
        merged_findings: list[dict[str, Any]] = []
        merged_mrs: list[dict[str, Any]] = []
        shard_status: list[dict[str, Any]] = []
        run_history: list[dict[str, Any]] = []
        seen_projects: set[str] = set()
        latest_run_summary: dict[str, Any] | None = None
        newest_ts = ""

        # Process named shards first, then `all` only if it covers projects not in named shards
        ordered = sorted(loaded, key=lambda x: (1 if x[0] == "all" else 0, x[0]))
        for skey, ptr, res_doc in ordered:
            rows = list((res_doc or {}).get("headroom") or [])
            if not rows and ptr.get("csv_key"):
                try:
                    csv_txt = self.storage.get_text(str(ptr["csv_key"]))
                    rows = [dict(r) for r in csv.DictReader(io.StringIO(csv_txt))]
                except Exception:
                    rows = []

            shard_projects = {str(r.get("project_id") or "") for r in rows if r.get("project_id")}
            if skey == "all" and len(loaded) > 1 and shard_projects.issubset(seen_projects):
                continue

            seen_projects.update(shard_projects)
            merged_headroom.extend(rows)
            fnds = list((res_doc or {}).get("all_findings") or [])
            mrs = list((res_doc or {}).get("gitops_mr_exports") or [])
            merged_findings.extend(fnds)
            merged_mrs.extend(mrs)

            cap_ts = str(ptr.get("captured_at_utc") or ptr.get("window_end") or "")
            rid = str(ptr.get("run_id") or "")
            ds = str((res_doc or ptr).get("data_source") or "")
            shard_status.append(
                {
                    "shard_key": skey,
                    "run_id": rid,
                    "captured_at_utc": cap_ts,
                    "projects_count": len(shard_projects) or int(ptr.get("projects_count", 0)),
                    "finding_count": len(fnds) if res_doc else int(ptr.get("finding_count", 0)),
                    "data_source": ds,
                    "read_mode": "latest-pointer",
                }
            )
            run_history.append(
                {
                    "shard_key": skey,
                    "run_id": rid,
                    "captured_at_utc": cap_ts,
                    "finding_count": len(fnds) if res_doc else int(ptr.get("finding_count", 0)),
                    "data_source": ds,
                }
            )
            if cap_ts >= newest_ts:
                newest_ts = cap_ts
                latest_run_summary = {
                    "run_id": rid,
                    "shard_key": skey,
                    "status": (res_doc or {}).get("status", "Succeeded"),
                    "data_source": ds,
                    "window_start": (res_doc or ptr).get("window_start", ""),
                    "window_end": (res_doc or ptr).get("window_end", cap_ts),
                    "artifact_uri": (res_doc or {}).get("artifact_uri", ""),
                    "csv_report_uri": (res_doc or ptr).get("csv_report_uri", ""),
                    "wal_uri": (res_doc or ptr).get("wal_uri", ""),
                }

        run_history.sort(key=lambda r: str(r.get("captured_at_utc") or ""), reverse=True)
        return merged_headroom, merged_findings, merged_mrs, shard_status, latest_run_summary, run_history[:12]

    def _find_latest_multi_shard_artifacts(
        self,
        known_shards: list[str] | None = None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], dict[str, Any] | None, list[dict[str, Any]]]:
        """Merge newest audit run per shard (O(shards) `latest.json` fast path with legacy scan fallback)."""
        if known_shards is not None:
            fast = self._try_load_via_shard_pointers(known_shards)
            if fast is not None:
                return fast

        wal_prefix = f"wal/project-quotas/{self.job_id}/"
        wal_keys = [
            k for k in self.storage.list_keys(wal_prefix) if k.endswith(".json") and not k.endswith("/latest.json")
        ]

        wal_by_shard: dict[str, list[str]] = {}
        for wk in wal_keys:
            rel = wk[len(wal_prefix) :]
            parts = rel.split("/", 1)
            shard = parts[0] if len(parts) == 2 else "all"
            wal_by_shard.setdefault(shard, []).append(wk)

        prefix = f"jobs/{self.namespace}/{self.job_id}/"
        job_keys = self.storage.list_keys(prefix)
        if not job_keys:
            all_job_keys = self.storage.list_keys("jobs/")
            job_keys = [k for k in all_job_keys if f"/{self.job_id}/" in k]

        res_by_run: dict[str, str] = {}
        csv_by_run: dict[str, str] = {}
        for k in job_keys:
            segs = k.split("/")
            if len(segs) >= 2:
                run_id = segs[-2]
                if k.endswith("/result.json"):
                    res_by_run[run_id] = k
                elif k.endswith("/project-quota-headroom.csv"):
                    csv_by_run[run_id] = k

        merged_headroom: list[dict[str, Any]] = []
        merged_findings: list[dict[str, Any]] = []
        merged_mrs: list[dict[str, Any]] = []
        shard_status: list[dict[str, Any]] = []
        run_history: list[dict[str, Any]] = []
        seen_projects_in_shards: set[str] = set()
        latest_run_summary: dict[str, Any] | None = None
        newest_ts = ""

        # Process named shards first, reading each WAL key once (no duplicate fetch of skeys[-1])
        ordered_shards = sorted(wal_by_shard.items(), key=lambda kv: (1 if kv[0] == "all" else 0, kv[0]))
        for shard_key, skeys in ordered_shards:
            latest_wk = skeys[-1]
            wdoc: dict[str, Any] | None = None
            for hist_k in skeys[-3:]:
                try:
                    w = self.storage.get_json(hist_k)
                    if hist_k == latest_wk:
                        wdoc = w
                    run_history.append(
                        {
                            "shard_key": shard_key,
                            "run_id": w.get("run_id", ""),
                            "captured_at_utc": w.get("captured_at_utc", ""),
                            "finding_count": w.get("finding_count", 0),
                            "data_source": w.get("data_source", ""),
                        }
                    )
                except Exception:
                    continue

            if wdoc is None:
                continue
            rid = str(wdoc.get("run_id") or "")
            cap_ts = str(wdoc.get("captured_at_utc") or wdoc.get("window_end") or "")

            res_doc: dict[str, Any] | None = None
            if rid and rid in res_by_run:
                try:
                    res_doc = self.storage.get_json(res_by_run[rid])
                except Exception:
                    res_doc = None

            # Prefer headroom already embedded in result.json or WAL before doing an extra CSV GET
            shard_rows: list[dict[str, Any]] = []
            if res_doc and isinstance(res_doc.get("headroom"), list):
                shard_rows = list(res_doc["headroom"])
            elif isinstance(wdoc.get("headroom"), list) and wdoc["headroom"]:
                shard_rows = list(wdoc["headroom"])
            elif rid and rid in csv_by_run:
                try:
                    csv_txt = self.storage.get_text(csv_by_run[rid])
                    shard_rows = [dict(r) for r in csv.DictReader(io.StringIO(csv_txt))]
                except Exception:
                    shard_rows = []

            shard_projects = {str(r.get("project_id") or "") for r in shard_rows if r.get("project_id")}
            if shard_key == "all" and len(wal_by_shard) > 1 and shard_projects.issubset(seen_projects_in_shards):
                continue

            seen_projects_in_shards.update(shard_projects)
            merged_headroom.extend(shard_rows)
            if res_doc:
                merged_findings.extend(res_doc.get("all_findings") or [])
                merged_mrs.extend(res_doc.get("gitops_mr_exports") or [])

            shard_status.append(
                {
                    "shard_key": shard_key,
                    "run_id": rid,
                    "captured_at_utc": cap_ts,
                    "projects_count": len(shard_projects),
                    "finding_count": len(res_doc.get("all_findings") or []) if res_doc else int(wdoc.get("finding_count", 0)),
                    "data_source": str((res_doc or wdoc).get("data_source") or ""),
                    "read_mode": "wal-scan",
                }
            )
            if cap_ts >= newest_ts:
                newest_ts = cap_ts
                latest_run_summary = {
                    "run_id": rid,
                    "shard_key": shard_key,
                    "status": (res_doc or {}).get("status", "Succeeded"),
                    "data_source": (res_doc or wdoc).get("data_source", ""),
                    "window_start": (res_doc or wdoc).get("window_start", ""),
                    "window_end": (res_doc or wdoc).get("window_end", cap_ts),
                    "artifact_uri": (res_doc or {}).get("artifact_uri", ""),
                    "csv_report_uri": (res_doc or {}).get("csv_report_uri", ""),
                    "wal_uri": (res_doc or {}).get("wal_uri", ""),
                }

        if not shard_status and res_by_run:
            best_res: dict[str, Any] | None = None
            best_ts = ""
            for rk in list(res_by_run.values())[-15:]:
                try:
                    cand = self.storage.get_json(rk)
                    ts = str(cand.get("window_end") or "")
                    if ts >= best_ts:
                        best_ts = ts
                        best_res = cand
                except Exception:
                    continue
            if best_res:
                rid = str(best_res.get("run_id") or "")
                if isinstance(best_res.get("headroom"), list):
                    merged_headroom = list(best_res["headroom"])
                elif rid in csv_by_run:
                    merged_headroom = [dict(r) for r in csv.DictReader(io.StringIO(self.storage.get_text(csv_by_run[rid])))]
                merged_findings = list(best_res.get("all_findings") or [])
                merged_mrs = list(best_res.get("gitops_mr_exports") or [])
                latest_run_summary = {
                    "run_id": rid,
                    "shard_key": "all",
                    "status": best_res.get("status", "Succeeded"),
                    "data_source": best_res.get("data_source", ""),
                    "window_start": best_res.get("window_start", ""),
                    "window_end": best_res.get("window_end", ""),
                    "artifact_uri": best_res.get("artifact_uri", ""),
                    "csv_report_uri": best_res.get("csv_report_uri", ""),
                    "wal_uri": best_res.get("wal_uri", ""),
                }

        run_history.sort(key=lambda r: str(r.get("captured_at_utc") or ""), reverse=True)
        return merged_headroom, merged_findings, merged_mrs, shard_status, latest_run_summary, run_history[:12]

    def _load_unscoped_bundle(self, force_refresh: bool = False) -> dict[str, Any]:
        """Load & cache the org-wide raw bundle (policy + multi-shard artifacts) with single-flight TTL."""
        now = time.monotonic()
        if not force_refresh and self.cache_ttl_seconds > 0:
            with self._cache_lock:
                if self._cached_bundle is not None and (now - self._cached_bundle[0]) < self.cache_ttl_seconds:
                    self._cache_hits += 1
                    return self._cached_bundle[1]

        # Single-flight lock prevents cache stampede / thundering herd when TTL expires under concurrency
        with self._refresh_lock:
            now = time.monotonic()
            if not force_refresh and self.cache_ttl_seconds > 0:
                with self._cache_lock:
                    if self._cached_bundle is not None and (now - self._cached_bundle[0]) < self.cache_ttl_seconds:
                        self._cache_hits += 1
                        return self._cached_bundle[1]
            with self._cache_lock:
                self._cache_misses += 1

            projects, registry_source, schema_errors = load_project_quota_registry_with_errors(
                shard_key="all",
                namespace=self.namespace,
                fallback_namespaces=[self.namespace],
                registry_override=self.registry_override,
            )
            known_shards = sorted({str(p.get("shard") or "all") for p in projects})

            # Optional fast PostgreSQL index read when enabled & populated
            pg_rows = self.index_store.query_portfolio(allowed_projects=("*",)) if self.index_store.enabled else None
            if pg_rows:
                headroom_rows: list[dict[str, Any]] = []
                all_findings: list[dict[str, Any]] = []
                all_mrs: list[dict[str, Any]] = []
                shards_map: dict[str, dict[str, Any]] = {}
                newest_ts = ""
                latest_run: dict[str, Any] | None = None
                for row in pg_rows:
                    headroom_rows.extend(row.get("headroom") or [])
                    all_findings.extend(row.get("findings") or [])
                    all_mrs.extend(row.get("mr_exports") or [])
                    sk = str(row.get("shard_key") or "all")
                    st = shards_map.setdefault(
                        sk,
                        {
                            "shard_key": sk,
                            "run_id": str(row.get("last_run_id") or ""),
                            "captured_at_utc": str(row.get("updated_at") or ""),
                            "projects_count": 0,
                            "finding_count": 0,
                            "data_source": "postgresql-index",
                            "read_mode": "postgresql-index",
                        },
                    )
                    st["projects_count"] += 1
                    st["finding_count"] += int(row.get("finding_count") or 0)
                    if str(row.get("updated_at") or "") >= newest_ts:
                        newest_ts = str(row.get("updated_at") or "")
                        latest_run = {
                            "run_id": str(row.get("last_run_id") or ""),
                            "shard_key": sk,
                            "status": "Succeeded",
                            "data_source": "postgresql-index",
                            "window_start": "",
                            "window_end": newest_ts,
                        }
                shard_status = sorted(shards_map.values(), key=lambda s: s["shard_key"])
                run_history = [
                    {
                        "shard_key": s["shard_key"],
                        "run_id": s["run_id"],
                        "captured_at_utc": s["captured_at_utc"],
                        "finding_count": s["finding_count"],
                        "data_source": "postgresql-index",
                    }
                    for s in shard_status
                ]
                read_backend = "postgresql-index"
            else:
                headroom_rows, all_findings, all_mrs, shard_status, latest_run, run_history = (
                    self._find_latest_multi_shard_artifacts(known_shards=known_shards)
                )
                read_backend = (
                    shard_status[0].get("read_mode", "object-storage")
                    if shard_status
                    else "object-storage"
                )

            bundle = {
                "projects": projects,
                "registry_source": registry_source,
                "schema_errors": schema_errors,
                "headroom_rows": headroom_rows,
                "all_findings": all_findings,
                "all_mrs": all_mrs,
                "shard_status": shard_status,
                "latest_run": latest_run,
                "run_history": run_history,
                "read_backend": read_backend,
            }
            shard_epochs: dict[str, float] = {}
            for entry in shard_status:
                sk = str(entry.get("shard_key") or "").strip()
                ep = self._parse_iso_epoch(str(entry.get("captured_at_utc") or ""))
                if sk and ep is not None:
                    prev = shard_epochs.get(sk)
                    if prev is None or ep > prev:
                        shard_epochs[sk] = ep
            with self._cache_lock:
                self._shard_captured_epoch = shard_epochs
                if self.cache_ttl_seconds > 0:
                    self._cached_bundle = (time.monotonic(), bundle)
            return bundle

    def get_latest_csv(self, principal: DashboardPrincipal | None = None, force_refresh: bool = False) -> str:
        bundle = self._load_unscoped_bundle(force_refresh=force_refresh)
        buf = io.StringIO()
        fields = [
            "window_start",
            "window_end",
            "project_id",
            "plane",
            "scope",
            "metric",
            "used",
            "limit",
            "utilisation_pct",
            "status",
        ]
        writer = csv.DictWriter(buf, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        latest_run = bundle.get("latest_run") or {}
        default_ws = str(latest_run.get("window_start") or "")
        default_we = str(latest_run.get("window_end") or "")
        for row in bundle["headroom_rows"]:
            pid = str(row.get("project_id") or "")
            if principal is not None and not principal.can_view_project(pid):
                continue
            enriched = {
                **row,
                "window_start": row.get("window_start") or default_ws,
                "window_end": row.get("window_end") or default_we,
            }
            writer.writerow(enriched)
        return buf.getvalue()

    def build_overview(
        self,
        principal: DashboardPrincipal | None = None,
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        """Build unified live JSON payload combining PA quota registry + merged multi-shard audits."""
        bundle = self._load_unscoped_bundle(force_refresh=force_refresh)
        projects = bundle["projects"]
        registry_source = bundle["registry_source"]
        headroom_rows = bundle["headroom_rows"]
        all_findings = bundle["all_findings"]
        all_mrs = bundle["all_mrs"]
        raw_shard_status = bundle["shard_status"]
        latest_run = bundle["latest_run"]
        raw_run_history = bundle["run_history"]

        dedup_headroom: dict[tuple[str, str, str, str], dict[str, Any]] = {}
        for row in headroom_rows:
            key = (
                str(row.get("project_id") or ""),
                str(row.get("plane") or ""),
                str(row.get("scope") or ""),
                str(row.get("metric") or ""),
            )
            dedup_headroom[key] = row

        rows_by_proj: dict[str, list[dict[str, Any]]] = {}
        for row in dedup_headroom.values():
            rows_by_proj.setdefault(str(row.get("project_id") or ""), []).append(row)

        findings_by_proj: dict[str, list[dict[str, Any]]] = {}
        for fnd in all_findings:
            findings_by_proj.setdefault(str(fnd.get("project_id") or ""), []).append(fnd)

        mrs_by_proj: dict[str, list[dict[str, Any]]] = {}
        for mr in all_mrs:
            mr_pid = str(mr.get("project_id") or mr.get("target_namespace") or "")
            mrs_by_proj.setdefault(mr_pid, []).append(mr)

        project_cards: list[dict[str, Any]] = []
        allowed_shards: set[str] = set()
        kpi = {
            "projects_total": 0,
            "projects_healthy": 0,
            "projects_attention": 0,
            "projects_breach": 0,
            "metrics_ok": 0,
            "metrics_warn": 0,
            "metrics_breach": 0,
            "findings_total": 0,
            "gitops_mrs_total": 0,
            "shards_active": 0,
        }

        for proj in projects:
            pid = str(proj.get("project_id") or "")
            if not pid:
                continue
            if principal is not None and not principal.can_view_project(pid):
                continue

            proj_shard = str(proj.get("shard") or "all")
            allowed_shards.add(proj_shard)
            q = proj.get("quotas") or {}
            try:
                eff_breach_action, safety_downgraded = resolve_breach_action(q)
            except ValueError:
                eff_breach_action, safety_downgraded = "gitops-mr-export", False

            p_rows = rows_by_proj.get(pid, [])
            p_fnds = findings_by_proj.get(pid, [])
            p_mrs = mrs_by_proj.get(pid, [])

            statuses = {str(r.get("status", "ok")).lower() for r in p_rows}
            rules = {str(f.get("rule_id", "")) for f in p_fnds}
            if "breach" in statuses or "POL-QUOTA-BREACH-003" in rules:
                health = "breach"
            elif (
                "POL-QUOTA-DRIFT-001" in rules
                or "POL-QUOTA-UNLIMITED-004" in rules
                or "POL-QUOTA-SCHEMA-000" in rules
                or "critical-warn" in statuses
                or "warn" in statuses
            ):
                health = "attention"
            else:
                health = "healthy"

            peak_util = 0.0
            peak_metric = ""
            for r in p_rows:
                try:
                    u = float(r.get("utilisation_pct", 0) or 0)
                except (TypeError, ValueError):
                    u = 0.0
                if u >= peak_util:
                    peak_util = u
                    peak_metric = str(r.get("metric") or "")

            unlim_count = sum(1 for f in p_fnds if f.get("rule_id") == "POL-QUOTA-UNLIMITED-004")
            ci_freeze = any(bool(f.get("ci_freeze_recommended")) for f in p_fnds)

            kpi["projects_total"] += 1
            if health == "breach":
                kpi["projects_breach"] += 1
            elif health == "attention":
                kpi["projects_attention"] += 1
            else:
                kpi["projects_healthy"] += 1

            for r in p_rows:
                st = str(r.get("status", "ok")).lower()
                if st == "breach":
                    kpi["metrics_breach"] += 1
                elif st in ("warn", "critical-warn"):
                    kpi["metrics_warn"] += 1
                else:
                    kpi["metrics_ok"] += 1

            kpi["findings_total"] += len(p_fnds)
            kpi["gitops_mrs_total"] += len(p_mrs)

            project_cards.append(
                {
                    "project_id": pid,
                    "shard": proj_shard,
                    "tier_ref": str(proj.get("tier_ref") or ""),
                    "gitops_repo": str(proj.get("gitops_repo") or ""),
                    "health": health,
                    "peak_util_pct": round(peak_util, 1),
                    "peak_metric": peak_metric,
                    "unlimited_count": unlim_count,
                    "ci_freeze_recommended": ci_freeze,
                    "plane1_clusters": [
                        {
                            "name": str(c.get("name") or "local-cluster"),
                            "namespaces": list(c.get("namespaces") or [pid]),
                        }
                        for c in (proj.get("plane1_clusters") or [])
                    ],
                    "quotas": {
                        "enforcement_tier": str(q.get("enforcement_tier") or "prod-mr-only"),
                        "breach_action": eff_breach_action,
                        "breach_safety_downgraded": safety_downgraded,
                        "warn_pct": q.get("warn_pct", 80),
                        "critical_pct": q.get("critical_pct", 95),
                        "plane1_k8s_resource_quota": dict(q.get("plane1_k8s_resource_quota") or {}),
                        "plane2_caps": dict(q.get("plane2_caps") or {}),
                        "gemini_rpm_cap": q.get("gemini_rpm_cap"),
                        "harbor_storage_gb": q.get("harbor_storage_gb"),
                    },
                    "headroom": p_rows,
                    "findings": p_fnds,
                    "gitops_mr_exports": p_mrs,
                }
            )

        rank = {"breach": 0, "attention": 1, "healthy": 2}
        project_cards.sort(key=lambda p: (rank.get(p["health"], 3), -float(p["peak_util_pct"]), p["project_id"]))

        # Strictly scope shard_status & run_history for non-PA callers so org-wide counts never leak to AOs
        is_pa = principal is None or principal.is_pa_admin
        if is_pa:
            scoped_shard_status = list(raw_shard_status)
            scoped_run_history = list(raw_run_history)
            scoped_latest_run = latest_run
        else:
            scoped_proj_by_shard: dict[str, int] = {}
            scoped_fnds_by_shard: dict[str, int] = {}
            for pc in project_cards:
                sk = pc["shard"]
                scoped_proj_by_shard[sk] = scoped_proj_by_shard.get(sk, 0) + 1
                scoped_fnds_by_shard[sk] = scoped_fnds_by_shard.get(sk, 0) + len(pc["findings"])
            scoped_shard_status = [
                {
                    "shard_key": s["shard_key"],
                    "run_id": s["run_id"],
                    "captured_at_utc": s["captured_at_utc"],
                    "projects_count": scoped_proj_by_shard.get(s["shard_key"], 0),
                    "finding_count": scoped_fnds_by_shard.get(s["shard_key"], 0),
                    "data_source": s["data_source"],
                }
                for s in raw_shard_status
                if s["shard_key"] in allowed_shards
            ]
            scoped_run_history = [
                {
                    "shard_key": h["shard_key"],
                    "run_id": h["run_id"],
                    "captured_at_utc": h["captured_at_utc"],
                    "data_source": h["data_source"],
                }
                for h in raw_run_history
                if h["shard_key"] in allowed_shards
            ]
            scoped_latest_run = (
                {
                    "run_id": latest_run.get("run_id", ""),
                    "status": latest_run.get("status", "Succeeded"),
                    "window_start": latest_run.get("window_start", ""),
                    "window_end": latest_run.get("window_end", ""),
                }
                if latest_run
                else None
            )

        kpi["shards_active"] = len(scoped_shard_status)

        return {
            "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "namespace": self.namespace,
            "job_id": self.job_id,
            "storage_mode": self.storage.mode,
            "read_backend": bundle["read_backend"],
            "bucket_name": self.storage.bucket_name,
            "registry_source": registry_source,
            "allowed_breach_actions": list(ALLOWED_BREACH_ACTIONS),
            "viewer": (
                {
                    "principal": principal.subject,
                    "email": principal.email,
                    "persona": principal.persona,
                    "is_pa_admin": principal.is_pa_admin,
                    "allowed_projects": list(principal.allowed_projects),
                }
                if principal is not None
                else {"principal": "local-offline", "persona": "PA", "is_pa_admin": True, "allowed_projects": ["*"]}
            ),
            "latest_run": scoped_latest_run,
            "shard_status": scoped_shard_status,
            "run_history": scoped_run_history,
            "kpi": kpi,
            "projects": project_cards,
        }
