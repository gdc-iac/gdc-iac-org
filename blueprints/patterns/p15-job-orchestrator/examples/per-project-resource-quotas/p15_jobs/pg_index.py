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
"""Optional PostgreSQL Materialised Quota Index (`platform_jobs.project_quota_index`).

Implements the indexed read plane of Option C (Hybrid Scalable Registry):
  - Runtime quota workers remain 100% independent of PostgreSQL uptime (reading
    per-project labelled K8s `ConfigMap`s and persisting WAL-first to Object Storage).
  - After durable WAL persistence, workers optionally upsert a per-project indexed row
    into `platform_jobs.project_quota_index` (idempotent `ON CONFLICT DO UPDATE`) so the
    Quotas Dashboard (`:8088`) serves 500–2,000+ project portfolios in <50ms with SQL
    filtering, sorting, and pagination.
  - During PostgreSQL HA failover (~2+ min RTO) or when `DATABASE_URL` is unset, every
    method degrades cleanly (`None` / `False`) so callers seamlessly fall back to
    per-shard Object Storage `latest.json` pointers with zero outage.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
from typing import Any, Callable


class ProjectQuotaIndexStore:
    """Fail-open PostgreSQL index adapter for per-project quota policy & latest headroom."""

    def __init__(
        self,
        dsn: str | None = None,
        connect_fn: Callable[[str], Any] | None = None,
        sslmode: str | None = None,
        sslrootcert: str | None = None,
    ) -> None:
        self.dsn = (dsn if dsn is not None else os.getenv("DATABASE_URL", "")).strip()
        self._connect_fn = connect_fn
        self.sslmode = (sslmode if sslmode is not None else os.getenv("DB_SSLMODE", "verify-full")).strip()
        self.sslrootcert = (sslrootcert if sslrootcert is not None else os.getenv("DB_SSLROOTCERT", "")).strip()

    @property
    def enabled(self) -> bool:
        return bool(self.dsn or self._connect_fn is not None)

    def _connect(self) -> Any:
        if self._connect_fn is not None:
            return self._connect_fn(self.dsn)
        conn_kwargs: dict[str, Any] = {"connect_timeout": 3}
        if "statement_timeout" not in self.dsn:
            conn_kwargs["options"] = "-c statement_timeout=5000"
        if self.sslmode and "sslmode=" not in self.dsn:
            conn_kwargs["sslmode"] = self.sslmode
        if self.sslrootcert and "sslrootcert=" not in self.dsn and Path(self.sslrootcert).is_file():
            conn_kwargs["sslrootcert"] = self.sslrootcert
        try:
            import psycopg  # type: ignore

            return psycopg.connect(self.dsn, **conn_kwargs)
        except ImportError:
            import psycopg2  # type: ignore

            return psycopg2.connect(self.dsn, **conn_kwargs)

    def upsert_project_snapshots(self, snapshots: list[dict[str, Any]]) -> int:
        """Idempotently upsert per-project quota index rows after WAL persistence.

        Never raises on transient DB failures; returns number of rows upserted (`0` on fallback).
        """
        if not self.enabled or not snapshots:
            return 0
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        sql = """
            INSERT INTO platform_jobs.project_quota_index (
                project_id, shard_key, tier_ref, enforcement_tier, breach_action,
                health, peak_util_pct, ci_freeze_recommended, unlimited_count,
                finding_count, last_run_id, policy_json, headroom_json,
                findings_json, mr_exports_json, updated_at
            ) VALUES (
                %s, %s, %s, %s, %s,
                %s, %s, %s, %s,
                %s, %s, %s::jsonb, %s::jsonb,
                %s::jsonb, %s::jsonb, %s
            )
            ON CONFLICT (project_id) DO UPDATE SET
                shard_key = EXCLUDED.shard_key,
                tier_ref = EXCLUDED.tier_ref,
                enforcement_tier = EXCLUDED.enforcement_tier,
                breach_action = EXCLUDED.breach_action,
                health = EXCLUDED.health,
                peak_util_pct = EXCLUDED.peak_util_pct,
                ci_freeze_recommended = EXCLUDED.ci_freeze_recommended,
                unlimited_count = EXCLUDED.unlimited_count,
                finding_count = EXCLUDED.finding_count,
                last_run_id = EXCLUDED.last_run_id,
                policy_json = EXCLUDED.policy_json,
                headroom_json = EXCLUDED.headroom_json,
                findings_json = EXCLUDED.findings_json,
                mr_exports_json = EXCLUDED.mr_exports_json,
                updated_at = EXCLUDED.updated_at
        """
        # Deduplicate by primary key (`project_id`, last-write-wins) so PostgreSQL
        # `ON CONFLICT (project_id) DO UPDATE` never fails with CardinalityViolation.
        deduped_by_pid: dict[str, dict[str, Any]] = {}
        for snap in snapshots:
            deduped_by_pid[str(snap["project_id"])] = snap
        rows_params = [
            (
                str(snap["project_id"]),
                str(snap.get("shard_key") or "all"),
                str(snap.get("tier_ref") or ""),
                str(snap.get("enforcement_tier") or "prod-mr-only"),
                str(snap.get("breach_action") or "gitops-mr-export"),
                str(snap.get("health") or "healthy"),
                float(snap.get("peak_util_pct") or 0.0),
                bool(snap.get("ci_freeze_recommended", False)),
                int(snap.get("unlimited_count") or 0),
                int(snap.get("finding_count") or 0),
                str(snap.get("last_run_id") or ""),
                json.dumps(snap.get("policy") or {}, sort_keys=True),
                json.dumps(snap.get("headroom") or [], sort_keys=True),
                json.dumps(snap.get("findings") or [], sort_keys=True),
                json.dumps(snap.get("mr_exports") or [], sort_keys=True),
                str(snap.get("updated_at") or now_iso),
            )
            for snap in deduped_by_pid.values()
        ]
        count = 0
        conn = None
        try:
            conn = self._connect()
            with conn:
                with conn.cursor() as cur:
                    batch_done = False
                    if len(rows_params) > 1:
                        try:
                            from psycopg2.extras import execute_values  # type: ignore

                            batch_sql = sql.replace(
                                """VALUES (
                %s, %s, %s, %s, %s,
                %s, %s, %s, %s,
                %s, %s, %s::jsonb, %s::jsonb,
                %s::jsonb, %s::jsonb, %s
            )""",
                                "VALUES %s",
                            )
                            cur.execute("SAVEPOINT p15_batch_upsert")
                            try:
                                execute_values(
                                    cur,
                                    batch_sql,
                                    rows_params,
                                    template="(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s::jsonb,%s::jsonb,%s::jsonb,%s)",
                                    page_size=200,
                                )
                                cur.execute("RELEASE SAVEPOINT p15_batch_upsert")
                                count = len(rows_params)
                                batch_done = True
                            except Exception as batch_exc:
                                sys.stderr.write(
                                    f"[p15-pg-index] Batch execute_values failed ({batch_exc}); "
                                    "rolling back to SAVEPOINT and retrying row-by-row.\n"
                                )
                                try:
                                    cur.execute("ROLLBACK TO SAVEPOINT p15_batch_upsert")
                                    cur.execute("RELEASE SAVEPOINT p15_batch_upsert")
                                except Exception:
                                    conn.rollback()
                                batch_done = False
                        except ImportError:
                            batch_done = False
                    if not batch_done:
                        for row_vals in rows_params:
                            cur.execute("SAVEPOINT p15_row_upsert")
                            try:
                                cur.execute(sql, row_vals)
                                cur.execute("RELEASE SAVEPOINT p15_row_upsert")
                                count += 1
                            except Exception as row_exc:
                                sys.stderr.write(
                                    f"[p15-pg-index] Row upsert failed for project={row_vals[0]}: {row_exc}\n"
                                )
                                try:
                                    cur.execute("ROLLBACK TO SAVEPOINT p15_row_upsert")
                                    cur.execute("RELEASE SAVEPOINT p15_row_upsert")
                                except Exception:
                                    conn.rollback()
        except Exception as exc:
            sys.stderr.write(f"[p15-pg-index] Warning: upsert_project_snapshots failed: {exc}\n")
            return 0
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
        return count

    def query_portfolio(
        self,
        allowed_projects: tuple[str, ...] | None = None,
    ) -> list[dict[str, Any]] | None:
        """Query indexed per-project rows scoped server-side to `allowed_projects`.

        Returns `None` if PostgreSQL index is disabled or unreachable so the caller
        falls back transparently to Object Storage `latest.json` shard pointers.
        """
        if not self.enabled:
            return None
        conn = None
        try:
            conn = self._connect()
            with conn:
                with conn.cursor() as cur:
                    base_cols = (
                        "project_id, shard_key, tier_ref, enforcement_tier, breach_action, "
                        "health, peak_util_pct, ci_freeze_recommended, unlimited_count, "
                        "finding_count, last_run_id, policy_json, headroom_json, "
                        "findings_json, mr_exports_json, updated_at"
                    )
                    if allowed_projects is not None and "*" not in allowed_projects:
                        if not allowed_projects:
                            return []
                        placeholders = ", ".join(["%s"] * len(allowed_projects))
                        cur.execute(
                            f"SELECT {base_cols} FROM platform_jobs.project_quota_index "
                            f"WHERE project_id IN ({placeholders}) "
                            "ORDER BY CASE health WHEN 'breach' THEN 0 WHEN 'attention' THEN 1 ELSE 2 END, "
                            "peak_util_pct DESC, project_id ASC",
                            tuple(allowed_projects),
                        )
                    else:
                        cur.execute(
                            f"SELECT {base_cols} FROM platform_jobs.project_quota_index "
                            "ORDER BY CASE health WHEN 'breach' THEN 0 WHEN 'attention' THEN 1 ELSE 2 END, "
                            "peak_util_pct DESC, project_id ASC"
                        )
                    rows = cur.fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                def _j(val: Any, default: Any) -> Any:
                    if isinstance(val, (dict, list)):
                        return val
                    if isinstance(val, str) and val.strip():
                        return json.loads(val)
                    return default

                out.append(
                    {
                        "project_id": r[0],
                        "shard_key": r[1],
                        "tier_ref": r[2],
                        "enforcement_tier": r[3],
                        "breach_action": r[4],
                        "health": r[5],
                        "peak_util_pct": float(r[6] or 0.0),
                        "ci_freeze_recommended": bool(r[7]),
                        "unlimited_count": int(r[8] or 0),
                        "finding_count": int(r[9] or 0),
                        "last_run_id": r[10] or "",
                        "policy": _j(r[11], {}),
                        "headroom": _j(r[12], []),
                        "findings": _j(r[13], []),
                        "mr_exports": _j(r[14], []),
                        "updated_at": str(r[15] or ""),
                    }
                )
            return out
        except Exception:
            return None
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
