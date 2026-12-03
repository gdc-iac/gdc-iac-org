#!/usr/bin/env python3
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
"""Operator Review CLI: Inspect Per-Project Quota Settings, Live Headroom & Findings.

Zero external dependencies (Python standard library only). Supports both:
  - Scalable per-project GitOps directory (`--registry-dir manifests/quotas-gitops/`)
  - Legacy single-file `project-quotas.json` (`--registry project-quotas.json`)
  - Multi-shard merging (`--headroom-csv shard-00.csv shard-01.csv ...`,
    `--result-json shard-00-res.json shard-01-res.json ...`)
"""

from __future__ import annotations

import argparse
import csv
import importlib.util
import json
from pathlib import Path
import sys
from typing import Any

_SCRIPT_DIR = Path(__file__).resolve().parent
_EXAMPLE_DIR = _SCRIPT_DIR.parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from _krm_loader import load_krm_documents


def _load_quota_common() -> Any:
    mod_name = "_p15_quota_common_shared"
    if mod_name in sys.modules:
        return sys.modules[mod_name]
    spec = importlib.util.spec_from_file_location(mod_name, _EXAMPLE_DIR / "p15_jobs" / "quota_common.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


_QC = _load_quota_common()


def build_project_review(
    registry: dict[str, Any],
    headroom_rows: list[dict[str, str]] | None = None,
    result_doc: dict[str, Any] | None = None,
    project_filter: str | None = None,
    only_attention: bool = False,
    result_docs: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Build structured per-project review records combining policy, headroom, and findings."""
    tiers = dict(registry.get("tiers") or {})
    raw_projects = list(registry.get("projects") or [])
    projects = [_QC.resolve_project_policy(p, tiers=tiers) for p in raw_projects]
    if project_filter:
        projects = [p for p in projects if p.get("project_id") == project_filter]

    rows_by_proj: dict[str, list[dict[str, str]]] = {}
    for row in headroom_rows or []:
        rows_by_proj.setdefault(str(row.get("project_id") or ""), []).append(row)

    docs_to_merge = list(result_docs or [])
    if result_doc:
        docs_to_merge.append(result_doc)
    findings_by_proj: dict[str, list[dict[str, Any]]] = {}
    for doc in docs_to_merge:
        for fnd in doc.get("all_findings") or []:
            findings_by_proj.setdefault(str(fnd.get("project_id") or ""), []).append(fnd)

    reviews: list[dict[str, Any]] = []
    for proj in projects:
        pid = str(proj.get("project_id") or "unknown")
        q = proj.get("quotas") or {}
        p_rows = rows_by_proj.get(pid, [])
        p_findings = findings_by_proj.get(pid, [])
        if only_attention:
            p_rows = [r for r in p_rows if str(r.get("status", "ok")).lower() != "ok"]
            if not p_rows and not p_findings:
                continue

        clusters = [
            f"{c.get('name', 'local-cluster')}:{','.join(c.get('namespaces') or [pid])}"
            for c in (proj.get("plane1_clusters") or [])
        ]
        reviews.append(
            {
                "project_id": pid,
                "shard": str(proj.get("shard") or "all"),
                "tier_ref": str(proj.get("tier_ref") or ""),
                "gitops_repo": str(proj.get("gitops_repo") or ""),
                "enforcement_tier": str(q.get("enforcement_tier") or "prod-mr-only"),
                "breach_action": str(q.get("breach_action") or "gitops-mr-export"),
                "warn_pct": q.get("warn_pct", 80),
                "critical_pct": q.get("critical_pct", 95),
                "plane1_clusters": clusters,
                "plane1_k8s_resource_quota": dict(q.get("plane1_k8s_resource_quota") or {}),
                "plane2_caps": dict(q.get("plane2_caps") or {}),
                "gemini_rpm_cap": q.get("gemini_rpm_cap"),
                "harbor_storage_gb": q.get("harbor_storage_gb"),
                "headroom": p_rows,
                "findings": p_findings,
            }
        )
    return reviews


def format_review_table(reviews: list[dict[str, Any]]) -> str:
    """Render a scannable plain-text operator summary table for terminal review."""
    if not reviews:
        return "No matching projects found."

    lines: list[str] = []
    for rev in reviews:
        pid = rev["project_id"]
        tier_suffix = f" (preset={rev['tier_ref']})" if rev.get("tier_ref") else ""
        lines.append("=" * 84)
        lines.append(
            f"PROJECT: {pid} | Shard: {rev['shard']} | Tier: {rev['enforcement_tier']}{tier_suffix} "
            f"| Breach Policy: {rev['breach_action']} | Alerts: warn>={rev['warn_pct']}% crit>={rev['critical_pct']}%"
        )
        if rev["gitops_repo"]:
            lines.append(f"  GitOps Repo : {rev['gitops_repo']}")
        if rev["plane1_clusters"]:
            lines.append(f"  Plane 1 Scopes: {', '.join(rev['plane1_clusters'])}")

        p1 = rev["plane1_k8s_resource_quota"]
        p2 = rev["plane2_caps"]
        lines.append(
            f"  Plane 1 K8s ResourceQuota : {json.dumps(p1, sort_keys=True) if p1 else '(not set)'}"
        )
        lines.append(
            f"  Plane 2 IaaS/PaaS Caps    : {json.dumps(p2, sort_keys=True) if p2 else '(not set)'}"
        )
        lines.append(
            f"  Native Service Caps       : gemini_rpm_cap={rev['gemini_rpm_cap']} | "
            f"harbor_storage_gb={rev['harbor_storage_gb']} GiB"
        )

        if rev["headroom"]:
            lines.append("")
            lines.append(
                f"  {'PLANE':<18} {'METRIC':<26} {'USED':>8} {'LIMIT':>8} {'UTIL%':>7}  {'STATUS'}"
            )
            lines.append("  " + "-" * 78)
            for row in rev["headroom"]:
                lines.append(
                    f"  {str(row.get('plane', '')):<18} "
                    f"{str(row.get('metric', '')):<26} "
                    f"{str(row.get('used', '')):>8} "
                    f"{str(row.get('limit', '')):>8} "
                    f"{str(row.get('utilisation_pct', '')):>6}%  "
                    f"{str(row.get('status', '')).upper()}"
                )

        if rev["findings"]:
            lines.append("")
            lines.append(f"  Active Findings & Action Items ({len(rev['findings'])}):")
            for fnd in rev["findings"]:
                lines.append(
                    f"    - [{str(fnd.get('severity', '')).upper()}] {fnd.get('rule_id')} "
                    f"({fnd.get('target_kind')}/{fnd.get('target_name')}): {fnd.get('reason')} "
                    f"[channel={fnd.get('remediation_channel')}]"
                )
        lines.append("")
    return "\n".join(lines).rstrip()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Review per-project quota policy settings, live multi-shard headroom, and active findings."
    )
    src_group = parser.add_mutually_exclusive_group(required=True)
    src_group.add_argument("--registry-dir", default="", help="Path to scalable per-project GitOps quota dir")
    src_group.add_argument("--registry", default="", help="Path to legacy project-quotas.json")
    parser.add_argument(
        "--headroom-csv",
        nargs="+",
        default=[],
        help="One or more project-quota-headroom.csv files (supports multi-shard merge)",
    )
    parser.add_argument(
        "--result-json",
        nargs="+",
        default=[],
        help="One or more Pattern 15 result.json files (supports multi-shard merge)",
    )
    parser.add_argument("--project", default="", help="Filter output to a single project_id")
    parser.add_argument(
        "--only-attention",
        action="store_true",
        help="Show only projects/metrics in warn, critical-warn, breach, or active finding state",
    )
    parser.add_argument("--format", choices=("table", "json"), default="table")
    args = parser.parse_args(argv)

    if args.registry_dir:
        projects, tiers, schema_errors = _QC.parse_registry_directory(
            Path(args.registry_dir), krm_loader_fn=load_krm_documents
        )
        registry: dict[str, Any] = {"tiers": tiers, "projects": projects}
        if schema_errors:
            sys.stderr.write(f"Warning: {len(schema_errors)} malformed quota file(s) skipped.\n")
    else:
        registry = json.loads(Path(args.registry).read_text(encoding="utf-8"))

    headroom_rows: list[dict[str, str]] = []
    for csv_path in args.headroom_csv:
        with Path(csv_path).open(encoding="utf-8", newline="") as fh:
            headroom_rows.extend(csv.DictReader(fh))

    result_docs: list[dict[str, Any]] = [
        json.loads(Path(res_path).read_text(encoding="utf-8")) for res_path in args.result_json
    ]

    reviews = build_project_review(
        registry=registry,
        headroom_rows=headroom_rows or None,
        result_docs=result_docs or None,
        project_filter=args.project or None,
        only_attention=args.only_attention,
    )
    if args.format == "json":
        print(json.dumps({"projects": reviews}, indent=2, sort_keys=True))
    else:
        print(format_review_table(reviews))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
