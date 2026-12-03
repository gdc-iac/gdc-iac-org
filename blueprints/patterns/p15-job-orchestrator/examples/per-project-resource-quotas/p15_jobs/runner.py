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
"""Pattern 15 `gdc-standard-job-runner-v1` CLI for Per-Project Resource Quota Enforcement.

Supports:
  - `--mode enforce-project-quotas`: Per-project Plane 1 `ResourceQuota` + Plane 2 IaaS/PaaS
    quota drift, threshold warning, breach, and unlimited `-1` auditing.

Exits with code `2` on invalid/non-retryable configuration so Pattern 15's Layer 1
`podFailurePolicy` aborts immediately without retry storms.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sys
import time
from typing import Any, Callable

from .k8s_registry import resolve_shard_key  # Also ensures `common/` is on sys.path
from common.redaction import redact_payload
from common.storage import DualModeStorageAdapter, build_job_artifact_key
from .quota_enforcer import execute_project_quota_enforcement, write_latest_shard_pointer

SUPPORTED_MODES = ("enforce-project-quotas",)


def run_project_quota_job(
    mode: str,
    job_id: str,
    run_id: str,
    window_start: str | None = None,
    window_end: str | None = None,
    shard_key: str = "all",
    sink_uri: str = "",
    enforcement_mode: str = "audit",
    output_file: str | None = None,
    storage: DualModeStorageAdapter | None = None,
    namespace: str | None = None,
    registry_override: dict[str, Any] | None = None,
    k8s_list_fn: Callable[[str, str, str, str], list[dict[str, Any]]] | None = None,
    plane2_fixture_override: dict[str, list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Execute the per-project resource quota job and persist WAL + CSV + result.json."""
    if mode not in SUPPORTED_MODES:
        raise ValueError(f"Unsupported quota worker --mode {mode!r}; expected one of {list(SUPPORTED_MODES)}")
    if enforcement_mode not in ("audit", "dry-run", "hitl-approval", "enforce"):
        raise ValueError(f"Unsupported --enforcement-mode {enforcement_mode!r}")

    t0 = time.monotonic()
    now = datetime.now(timezone.utc)
    w_end = window_end or now.strftime("%Y-%m-%dT%H:%M:%SZ")
    w_start = window_start or (now - timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%SZ")
    eff_shard = resolve_shard_key(shard_key)
    ns = namespace or os.getenv("NAMESPACE", "platform-jobs")
    store = storage or DualModeStorageAdapter()
    target_ns = [n.strip() for n in os.getenv("TARGET_NAMESPACES", ns).split(",") if n.strip()]

    result = execute_project_quota_enforcement(
        job_id=job_id,
        run_id=run_id,
        window_start=w_start,
        window_end=w_end,
        shard_key=eff_shard,
        enforcement_mode=enforcement_mode,
        storage=store,
        target_namespaces=target_ns,
        namespace=ns,
        registry_override=registry_override,
        k8s_list_fn=k8s_list_fn,
        plane2_fixture_override=plane2_fixture_override,
        now_utc=now,
        write_latest_pointer=False,
    )

    pointer_key = str(result.pop("latest_pointer_key", "") or "")
    pointer_doc = result.pop("latest_pointer_doc", None)

    result.setdefault("metrics", {})["duration_ms"] = round((time.monotonic() - t0) * 1000, 2)
    result["sink_uri"] = sink_uri or result.get("wal_uri", "")
    # Single-pass secret redaction (avoid redundant double regex scan inside put_json)
    result = redact_payload(result)

    key = build_job_artifact_key(ns, job_id, run_id, "result.json", ts=now)
    result["artifact_uri"] = store.put_json(key, result, redact=False)

    # Persist `latest.json` pointer strictly AFTER `result.json` is durably stored (monotonic window_end guard)
    if pointer_key and isinstance(pointer_doc, dict):
        pointer_doc["result_key"] = key
        write_latest_shard_pointer(store, pointer_key, pointer_doc)

    if output_file:
        out_path = Path(output_file)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(result, indent=2, sort_keys=True), encoding="utf-8")

    return result


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Pattern 15 Per-Project Resource Quota Worker")
    parser.add_argument("--mode", required=True, help="Worker mode: enforce-project-quotas")
    parser.add_argument("--job-id", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--window-start", default="")
    parser.add_argument("--window-end", default="")
    parser.add_argument("--shard-key", default="all")
    parser.add_argument("--sink-uri", default="")
    parser.add_argument(
        "--enforcement-mode",
        default="audit",
        choices=("audit", "dry-run", "hitl-approval", "enforce", "auto-remediate"),
    )
    parser.add_argument("--output-file", default="/tmp/p15-result.json")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    # Normalise legacy `auto-remediate` CLI alias to `enforce` (production quotas always export GitOps MRs)
    enf_mode = "enforce" if args.enforcement_mode == "auto-remediate" else args.enforcement_mode
    try:
        res = run_project_quota_job(
            mode=args.mode,
            job_id=args.job_id,
            run_id=args.run_id,
            window_start=args.window_start or None,
            window_end=args.window_end or None,
            shard_key=args.shard_key,
            sink_uri=args.sink_uri,
            enforcement_mode=enf_mode,
            output_file=args.output_file,
        )
    except ValueError as exc:
        sys.stderr.write(f"Non-retryable configuration error: {exc}\n")
        return 2
    except Exception as exc:
        sys.stderr.write(f"Transient quota worker failure: {exc}\n")
        return 1

    print(
        json.dumps(
            {
                "status": res["status"],
                "mode": res["mode"],
                "data_source": res["data_source"],
                "registry_source": res["registry_source"],
                "artifact_uri": res["artifact_uri"],
                "wal_uri": res["wal_uri"],
                "csv_report_uri": res["csv_report_uri"],
                "metrics": res["metrics"],
            }
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
