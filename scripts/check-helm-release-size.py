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

"""Helm release Secret size guardrail (ported from helmvalidator's helm_release_size_check).

Helm v3 stores every release in a Kubernetes Secret as `base64(gzip(json(release.Release)))`
(with Kubernetes' 1 MiB etcd object size limit). Failing above 850 KiB gives headroom
for Secret metadata and Kubernetes overhead before `helm install`/`upgrade` fails in
cluster.
"""

from __future__ import annotations

import argparse
import base64
import gzip
import json
from pathlib import Path
import sys


DEFAULT_MAX_BYTES = 850 * 1024  # 850 KiB (870,400 bytes), matching helmvalidator


def _parse_chart_metadata(chart_yaml_path: Path) -> dict[str, str]:
  """Extracts top-level scalar fields from Chart.yaml using stdlib only."""
  metadata: dict[str, str] = {}
  for raw_line in chart_yaml_path.read_text(encoding="utf-8").splitlines():
    if not raw_line or raw_line[0].isspace() or raw_line.lstrip().startswith("#"):
      continue
    if ":" not in raw_line:
      continue
    key, val = raw_line.split(":", 1)
    val = val.strip().strip("\"'")
    if val:
      metadata[key.strip()] = val
  return metadata


def _read_chart_files(chart_dir: Path) -> tuple[dict, list[dict], list[dict]]:
  """Loads Chart.yaml metadata, raw templates, and non-test chart files."""
  chart_yaml_path = chart_dir / "Chart.yaml"
  metadata = _parse_chart_metadata(chart_yaml_path)

  templates: list[dict] = []
  files: list[dict] = []

  for path in sorted(chart_dir.rglob("*")):
    if not path.is_file():
      continue
    rel = path.relative_to(chart_dir).as_posix()
    # Skip test-only / CI-only fixtures that are not packaged into production releases.
    if rel.startswith(("tests/", "ci/")) or rel == ".helmignore":
      continue
    raw = path.read_bytes()
    entry = {"name": rel, "data": base64.b64encode(raw).decode("ascii")}
    if rel.startswith("templates/"):
      templates.append(entry)
    else:
      files.append(entry)

  return metadata, templates, files


def compute_release_secret_bytes(
    chart_dir: Path,
    manifest_text: str,
    release_name: str = "test-release",
    namespace: str = "default",
) -> int:
  """Returns len(base64(gzip(json(release.Release)))) in bytes."""
  metadata, templates, files = _read_chart_files(chart_dir)
  release_obj = {
      "name": release_name,
      "info": {
          "first_deployed": "2026-01-01T00:00:00Z",
          "last_deployed": "2026-01-01T00:00:00Z",
          "description": "Install complete",
          "status": "deployed",
      },
      "chart": {
          "metadata": metadata,
          "templates": templates,
          "files": files,
      },
      "config": {},
      "manifest": manifest_text,
      "version": 1,
      "namespace": namespace,
  }
  payload = json.dumps(release_obj, separators=(",", ":")).encode("utf-8")
  compressed = gzip.compress(payload, compresslevel=9, mtime=0)
  encoded = base64.b64encode(compressed)
  return len(encoded)


def main(argv: list[str] | None = None) -> int:
  parser = argparse.ArgumentParser(description="Validate Helm v3 release Secret size <= 850 KiB.")
  parser.add_argument("--chart-dir", required=True, help="Path to Helm chart directory.")
  parser.add_argument("--manifest", required=True, help="Path to rendered YAML manifest file.")
  parser.add_argument("--release-name", default="test-release")
  parser.add_argument("--namespace", default="default")
  parser.add_argument("--max-bytes", type=int, default=DEFAULT_MAX_BYTES)
  args = parser.parse_args(argv)

  chart_dir = Path(args.chart_dir)
  manifest_path = Path(args.manifest)
  if not (chart_dir / "Chart.yaml").is_file():
    print(f"Error: Chart.yaml not found in {chart_dir}", file=sys.stderr)
    return 2
  if not manifest_path.is_file():
    print(f"Error: rendered manifest file not found: {manifest_path}", file=sys.stderr)
    return 2

  size_bytes = compute_release_secret_bytes(
      chart_dir=chart_dir,
      manifest_text=manifest_path.read_text(encoding="utf-8"),
      release_name=args.release_name,
      namespace=args.namespace,
  )
  size_kib = size_bytes / 1024.0
  max_kib = args.max_bytes / 1024.0

  if size_bytes > args.max_bytes:
    print(
        f"❌ Helm release Secret payload for {chart_dir} is {size_kib:.1f} KiB "
        f"({size_bytes} bytes), exceeding {max_kib:.0f} KiB limit (K8s 1 MiB Secret headroom).",
        file=sys.stderr,
    )
    return 1

  print(f"✅ Helm release Secret size OK: {size_kib:.1f} KiB / {max_kib:.0f} KiB ({size_bytes} bytes).")
  return 0


if __name__ == "__main__":
  sys.exit(main())
