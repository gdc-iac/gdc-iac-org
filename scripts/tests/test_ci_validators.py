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

"""Unit tests for scripts/check-hardcoded-defaults.py and scripts/check-helm-release-size.py."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import sys
import tempfile
import unittest


SCRIPTS_DIR = Path(__file__).resolve().parent.parent


def _load_module(name: str, filename: str):
  spec = importlib.util.spec_from_file_location(name, SCRIPTS_DIR / filename)
  assert spec and spec.loader
  module = importlib.util.module_from_spec(spec)
  sys.modules[name] = module
  spec.loader.exec_module(module)
  return module


scanner = _load_module("check_hardcoded_defaults", "check-hardcoded-defaults.py")
size_checker = _load_module("check_helm_release_size", "check-helm-release-size.py")


class CIValidatorTests(unittest.TestCase):

  def test_scanner_flags_unrendered_template_branch_and_values(self):
    with tempfile.TemporaryDirectory() as tmp:
      tmp_path = Path(tmp)
      chart_dir = tmp_path / "charts" / "demo"
      (chart_dir / "templates").mkdir(parents=True)
      (chart_dir / "values.yaml").write_text("namespace: test-project\n", encoding="utf-8")
      (chart_dir / "templates" / "deploy.yaml").write_text(
          "{{- if .Values.optionalBranch }}\n"
          'image: {{ .Values.registry | default "harbor.gdc.local/app" }}\n'
          "{{- end }}\n",
          encoding="utf-8",
      )

      findings = scanner.scan_repo(tmp_path, roots=("charts",))
      rules = {(f.rel_path, f.rule_id) for f in findings}
      self.assertIn(("charts/demo/values.yaml", "values-placeholder"), rules)
      self.assertIn(("charts/demo/templates/deploy.yaml", "fake-gdc-domain"), rules)
      self.assertIn(("charts/demo/templates/deploy.yaml", "helm-default-placeholder"), rules)

  def test_scanner_skips_ci_tests_and_examples(self):
    with tempfile.TemporaryDirectory() as tmp:
      tmp_path = Path(tmp)
      for rel in (
          "charts/demo/ci/test-values.yaml",
          "charts/demo/tests/demo_test.yaml",
          "blueprints/patterns/p1/docs/guide.md",
          "foundations-argo/environments/dev/sample.yaml",
      ):
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("host: org-12345.zone1.google.gdch.test\n", encoding="utf-8")

      findings = scanner.scan_repo(tmp_path, roots=("charts", "blueprints", "foundations-argo"))
      self.assertEqual(findings, [])

  def test_scanner_ratchet_blocks_new_violation_and_allows_baselined(self):
    with tempfile.TemporaryDirectory() as tmp:
      tmp_path = Path(tmp)
      script_path = tmp_path / "scripts" / "demo.sh"
      script_path.parent.mkdir(parents=True)
      script_path.write_text('ENV="${ENV:-prd}"\n', encoding="utf-8")

      baseline_path = tmp_path / "baseline.txt"
      self.assertEqual(
          scanner.main(["--repo-root", str(tmp_path), "--baseline", str(baseline_path), "--update-baseline"]),
          0,
      )
      self.assertEqual(scanner.main(["--repo-root", str(tmp_path), "--baseline", str(baseline_path)]), 0)

      # Introduce a new violation -> ratchet must fail.
      script_path.write_text('ENV="${ENV:-prd}"\nHOST="kms.org-12345.zone1.gdc.test"\n', encoding="utf-8")
      self.assertEqual(scanner.main(["--repo-root", str(tmp_path), "--baseline", str(baseline_path)]), 1)

  def test_scanner_allowlists_p11_loopback_kms_san(self):
    with tempfile.TemporaryDirectory() as tmp:
      tmp_path = Path(tmp)
      go_path = tmp_path / "blueprints" / "patterns" / "p11-vault" / "src" / "gdc-kms-bridge" / "main.go"
      go_path.parent.mkdir(parents=True)
      go_path.write_text('const cn = "cloudkms.googleapis.com"\nconst oauth = "oauth2.googleapis.com"\n', encoding="utf-8")

      findings = scanner.scan_repo(tmp_path, roots=("blueprints",))
      self.assertEqual(findings, [])

  def test_helm_release_size_passes_small_chart_and_fails_oversized(self):
    with tempfile.TemporaryDirectory() as tmp:
      tmp_path = Path(tmp)
      chart_dir = tmp_path / "demo-chart"
      (chart_dir / "templates").mkdir(parents=True)
      (chart_dir / "Chart.yaml").write_text("apiVersion: v2\nname: demo\nversion: 0.1.0\n", encoding="utf-8")
      (chart_dir / "values.yaml").write_text("replicas: 1\n", encoding="utf-8")
      (chart_dir / "templates" / "cm.yaml").write_text("apiVersion: v1\nkind: ConfigMap\n", encoding="utf-8")

      manifest = tmp_path / "rendered.yaml"
      manifest.write_text("apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: small\n", encoding="utf-8")

      self.assertEqual(size_checker.main(["--chart-dir", str(chart_dir), "--manifest", str(manifest)]), 0)
      self.assertEqual(
          size_checker.main(["--chart-dir", str(chart_dir), "--manifest", str(manifest), "--max-bytes", "64"]),
          1,
      )


if __name__ == "__main__":
  unittest.main()
