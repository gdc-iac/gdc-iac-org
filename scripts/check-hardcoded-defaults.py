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

"""Raw-source and Helm template scanner for Issue #131 (dual-pass CI guardrail).

Inspired by helmvalidator's `legacy_probe` raw-template pass and `initial_violations`
ratchet, this scanner inspects raw Helm `values.yaml`, Helm templates (including
unrendered `{{ if }}` branches), Helmfile templates, Argo CD manifests, Dockerfiles,
application source code, and operational scripts outside example/doc/test/CI fixture
paths.

Pass `--baseline scripts/hardcoded-defaults-baseline.txt` to enforce a strict
no-regression ratchet while remaining Issue #131 cleanup PRs land.
"""

from __future__ import annotations

import argparse
import collections
from dataclasses import dataclass
from pathlib import Path
import re
import sys


SCAN_ROOTS = (
    "scripts",
    "charts",
    "foundations/releases",
    "foundations-argo",
    "blueprints",
)

SCAN_EXTENSIONS = {
    ".py",
    ".go",
    ".sh",
    ".bash",
    ".yaml",
    ".yml",
    ".tpl",
    ".gotmpl",
    ".tf",
    ".json",
    ".toml",
    ".js",
    ".ts",
}

SCAN_FILENAMES = {
    "Dockerfile",
    "Containerfile",
    "Makefile",
}

EXCLUDED_PATH_PARTS = (
    "/tests/",
    "/test/",
    "/ci/",
    "/docs/",
    "/samples/",
    "/examples/custom-job-inventory/",
    "/environments/dev/",
    "/manifests/",
    "/diagrams/",
    "/.git/",
    "/__pycache__/",
)

EXCLUDED_FILENAMES = {
    "README.md",
    "tenants.yaml",
    "hardcoded-defaults-baseline.txt",
    "check-hardcoded-defaults.py",
    "values.schema.json",
}

# Narrow permanent allowlist for intentional loopback KMS SAN interception in p11-vault.
PERMANENT_LINE_ALLOWLIST: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    (
        "blueprints/patterns/p11-vault/src/gdc-kms-bridge/main.go",
        "public-gcp-api",
        re.compile(r"(cloudkms|oauth2)\.googleapis\.com"),
    ),
    (
        "blueprints/patterns/p11-vault/chart/templates/apps/workloads.yaml",
        "public-gcp-api",
        re.compile(r"(cloudkms|oauth2)\.googleapis\.com"),
    ),
)


@dataclass(frozen=True)
class Rule:
  rule_id: str
  description: str
  pattern: re.Pattern[str]
  only_filenames: tuple[str, ...] = ()
  only_extensions: tuple[str, ...] = ()
  skip_comments: bool = True


RULES: tuple[Rule, ...] = (
    Rule(
        rule_id="lab-fqdn",
        description="Hardcoded lab FQDN/org identifier (org-12345 / *.gdch.test / *.gdc.test)",
        pattern=re.compile(r"(?i)(google\.gdch\.test|org-12345|\.gdc\.test)"),
    ),
    Rule(
        rule_id="example-domain",
        description="Placeholder @example.com or example.com identity/domain default",
        pattern=re.compile(r"""(?i)(@example\.com\b|["']example\.com["'])"""),
    ),
    Rule(
        rule_id="public-gcp-registry",
        description="Public GCP container registry default (docker.pkg.dev / private-cloud-staging / distroless)",
        pattern=re.compile(r"(?i)(docker\.pkg\.dev|gcr\.io/private-cloud-staging|gcr\.io/distroless)"),
    ),
    Rule(
        rule_id="public-gcp-api",
        description="Non-configurable public googleapis.com endpoint",
        pattern=re.compile(r"(?i)googleapis\.com"),
    ),
    Rule(
        rule_id="aws-default-region",
        description="Hardcoded AWS us-east-1 region fallback",
        pattern=re.compile(r"""region_name\s*=\s*['"]us-east-1['"]"""),
    ),
    Rule(
        rule_id="destructive-env-default",
        description="Destructive default ENV=prd or fixed cleanup namespace",
        pattern=re.compile(r"""(ENV:-prd|NAMESPACE:-gemma-inference|^\s*NAMESPACE=["']default["'])"""),
    ),
    Rule(
        rule_id="fake-gdc-domain",
        description="Hardcoded placeholder GDC domain or Harbor registry",
        pattern=re.compile(r"(?i)(harbor\.gdc\.local|\.gdc\.local\b|objectstorage\.gdc\.goog)"),
    ),
    Rule(
        rule_id="helm-default-placeholder",
        description="Helm template default/coalesce fallback to placeholder zone/project/registry",
        pattern=re.compile(
            r"""\b(default|coalesce)\b[^\n]*["'](zone1|us-central1|us-east1-c|test-project|my-gdc-project|my-db-project|your-project-id|harbor\.gdc\.local[^"']*)["']"""
        ),
        only_extensions=(".yaml", ".yml", ".tpl", ".gotmpl"),
    ),
    Rule(
        rule_id="values-placeholder",
        description="Hardcoded placeholder zone/project/namespace/registry in values.yaml",
        pattern=re.compile(
            r"""^\s*(projectId|namespace|location|region)\s*:\s*["']?(zone1|us-central1|us-east1-c|test-project|my-gdc-project|my-db-project|my-namespace|your-project-id|default)["']?\s*(#.*)?$"""
        ),
        only_filenames=("values.yaml",),
    ),
    Rule(
        rule_id="code-placeholder-fallback",
        description="Hardcoded placeholder zone/project/MinIO fallback in runtime code or script",
        pattern=re.compile(
            r"""(os\.getenv|os\.environ\.get|:-|:=|\bDEFAULT_[A-Z_]+\s*=|^\s*(PROJECT_ID|NAMESPACE|TARGET_NAMESPACE|GDCH_ZONE|ORG_NAME|S3_ENDPOINT|S3_REGION)\s*=)[^\n]*["'](zone1|us-central1|us-east1-c|test-project|my-gdc-project|my-db-project|your-project-id|gdc-dev|http://minio:9000|minioadmin)["']"""
        ),
        only_extensions=(".py", ".go", ".sh", ".bash"),
    ),
)


@dataclass(frozen=True)
class Finding:
  rel_path: str
  line_no: int
  rule_id: str
  line_text: str


def is_excluded(rel_path: str) -> bool:
  normalized = "/" + rel_path.lstrip("/")
  name = Path(rel_path).name
  if name in EXCLUDED_FILENAMES or name.endswith(".md") or name.startswith("test_") or name.endswith("_test.go") or name.endswith("_test.yaml"):
    return True
  for part in EXCLUDED_PATH_PARTS:
    if part in normalized:
      return True
  return False


def should_scan_file(path: Path, rel_path: str) -> bool:
  if not path.is_file():
    return False
  if is_excluded(rel_path):
    return False
  if path.name in SCAN_FILENAMES or path.suffix in SCAN_EXTENSIONS:
    return True
  return False


def is_comment_line(line: str, suffix: str) -> bool:
  stripped = line.lstrip()
  if not stripped:
    return True
  if suffix in (".go", ".js", ".ts"):
    return stripped.startswith("//") or stripped.startswith("/*") or stripped.startswith("*")
  return stripped.startswith("#")


def is_permanently_allowlisted(rel_path: str, rule_id: str, line: str) -> bool:
  for allowed_path, allowed_rule, pattern in PERMANENT_LINE_ALLOWLIST:
    if rel_path == allowed_path and rule_id == allowed_rule and pattern.search(line):
      return True
  return False


def scan_file(path: Path, rel_path: str) -> list[Finding]:
  findings: list[Finding] = []
  try:
    text = path.read_text(encoding="utf-8")
  except (OSError, UnicodeDecodeError):
    return findings

  for line_no, line in enumerate(text.splitlines(), start=1):
    is_comment = is_comment_line(line, path.suffix)
    for rule in RULES:
      if rule.only_filenames and path.name not in rule.only_filenames:
        continue
      if rule.only_extensions and path.suffix not in rule.only_extensions:
        continue
      if rule.skip_comments and is_comment:
        continue
      if rule.pattern.search(line):
        if is_permanently_allowlisted(rel_path, rule.rule_id, line):
          continue
        findings.append(
            Finding(
                rel_path=rel_path,
                line_no=line_no,
                rule_id=rule.rule_id,
                line_text=line.strip(),
            )
        )
  return findings


def scan_repo(repo_root: Path, roots: tuple[str, ...] = SCAN_ROOTS) -> list[Finding]:
  all_findings: list[Finding] = []
  for root_rel in roots:
    root_dir = repo_root / root_rel
    if not root_dir.exists():
      continue
    for path in sorted(root_dir.rglob("*")):
      rel_path = path.relative_to(repo_root).as_posix()
      if should_scan_file(path, rel_path):
        all_findings.extend(scan_file(path, rel_path))
  return all_findings


def summarize_counts(findings: list[Finding]) -> dict[tuple[str, str], int]:
  counts: dict[tuple[str, str], int] = collections.Counter()
  for f in findings:
    counts[(f.rel_path, f.rule_id)] += 1
  return dict(sorted(counts.items()))


def load_baseline(path: Path) -> dict[tuple[str, str], int]:
  baseline: dict[tuple[str, str], int] = {}
  if not path.exists():
    return baseline
  for raw_line in path.read_text(encoding="utf-8").splitlines():
    line = raw_line.strip()
    if not line or line.startswith("#"):
      continue
    rel_path, rule_id, count_str = line.split("\t")
    baseline[(rel_path, rule_id)] = int(count_str)
  return baseline


def write_baseline(path: Path, counts: dict[tuple[str, str], int]) -> None:
  header = [
      "# Ratchet baseline for Issue #131 raw-source/template hardcoded-default scanner.",
      "# Format: <relative_path>\\t<rule_id>\\t<max_allowed_count>",
      "# New or increased violations fail CI. Regenerate after cleaning files:",
      "#   python3 scripts/check-hardcoded-defaults.py --baseline scripts/hardcoded-defaults-baseline.txt --update-baseline",
      "",
  ]
  lines = header + [f"{p}\t{r}\t{c}" for (p, r), c in sorted(counts.items())]
  path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
  parser = argparse.ArgumentParser(description="Scan repository for hardcoded default zones, projects, and domains.")
  parser.add_argument("--repo-root", default=str(Path(__file__).resolve().parent.parent))
  parser.add_argument("--baseline", default="", help="Path to ratchet baseline file.")
  parser.add_argument("--update-baseline", action="store_true", help="Write current counts to --baseline and exit 0.")
  parser.add_argument("--strict-baseline", action="store_true", help="Fail if baseline contains stale entries.")
  args = parser.parse_args(argv)

  repo_root = Path(args.repo_root).resolve()
  findings = scan_repo(repo_root)
  counts = summarize_counts(findings)

  if args.update_baseline:
    if not args.baseline:
      print("Error: --update-baseline requires --baseline <path>.", file=sys.stderr)
      return 2
    write_baseline(Path(args.baseline), counts)
    print(f"Updated baseline {args.baseline} ({len(counts)} file/rule entries, {len(findings)} total findings).")
    return 0

  baseline = load_baseline(Path(args.baseline)) if args.baseline else {}

  regressions: list[tuple[str, str, int, int]] = []
  stale: list[tuple[str, str, int, int]] = []

  for key, current in sorted(counts.items()):
    allowed = baseline.get(key, 0)
    if current > allowed:
      regressions.append((key[0], key[1], allowed, current))

  for key, allowed in sorted(baseline.items()):
    current = counts.get(key, 0)
    if current < allowed:
      stale.append((key[0], key[1], allowed, current))

  if regressions:
    print("❌ Hardcoded-default guardrail detected new or increased violations:", file=sys.stderr)
    by_key: dict[tuple[str, str], list[Finding]] = collections.defaultdict(list)
    for f in findings:
      by_key[(f.rel_path, f.rule_id)].append(f)
    for rel_path, rule_id, allowed, current in regressions:
      print(f"  - {rel_path} [{rule_id}]: found {current} (baseline allowed: {allowed})", file=sys.stderr)
      for f in by_key[(rel_path, rule_id)]:
        print(f"      L{f.line_no}: {f.line_text}", file=sys.stderr)
    return 1

  if stale:
    print(f"ℹ️  {len(stale)} baseline entries can be tightened (run with --update-baseline).")
    if args.strict_baseline:
      print("❌ --strict-baseline failed due to stale baseline entries.", file=sys.stderr)
      return 1

  print(f"✅ Hardcoded-default scan passed ({len(findings)} baselined findings, 0 regressions).")
  return 0


if __name__ == "__main__":
  sys.exit(main())
