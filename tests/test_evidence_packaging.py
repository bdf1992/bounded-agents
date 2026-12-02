"""Evidence must identify executed source; installed commands need their inputs."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from bounded_agents import evals


class EvidenceProvenance(unittest.TestCase):
    def checkout(self, root: Path) -> Path:
        package = root / "bounded_agents"
        (package / "data" / "kb").mkdir(parents=True)
        (package / "evals.py").write_text("# fixture source\n")
        (package / "data" / "kb" / "article.md").write_text("Fixture article\n")
        self.git(root, "init", "-q")
        self.git(root, "add", ".")
        self.git(root, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                 "commit", "-qm", "fixture")
        return package

    def git(self, root: Path, *args: str) -> str:
        return subprocess.run(["git", *args], cwd=root, check=True, capture_output=True,
                              text=True).stdout.strip()

    def identity(self, root: Path) -> dict:
        with patch.object(evals, "ROOT", root), patch.object(evals, "DATA", root / "bounded_agents" / "data"):
            return evals.provenance(None, [])

    def test_clean_commit_comes_from_executed_checkout_not_environment(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.checkout(root)
            expected = self.git(root, "rev-parse", "HEAD")
            with patch.dict(os.environ, {"GITHUB_SHA": "0" * 40}):
                result = self.identity(root)
            self.assertEqual(result["commit"], expected)
            self.assertEqual(result["source_kind"], "checkout")
            self.assertFalse(result["working_tree_dirty"])
            self.assertEqual(len(result["source_sha256"]), 64)

    def test_dirty_source_has_a_different_digest_and_visible_report_label(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            package = self.checkout(root)
            clean = self.identity(root)
            (package / "evals.py").write_text("# changed source\n")
            dirty = self.identity(root)
            self.assertEqual(dirty["commit"], clean["commit"])
            self.assertTrue(dirty["working_tree_dirty"])
            self.assertNotEqual(dirty["source_sha256"], clean["source_sha256"])
            report = evals.report_md({"provenance": dirty, "metrics": {}, "rows": []}, [])
            self.assertIn("dirty", report)
            self.assertIn(dirty["source_sha256"], report)

    def test_installed_copy_does_not_claim_surrounding_repository_commit(self):
        with tempfile.TemporaryDirectory() as tmp:
            outer = Path(tmp)
            package = self.checkout(outer)
            installed = outer / "unrelated-environment" / "site-packages"
            shutil.copytree(package, installed / "bounded_agents")
            with patch.dict(os.environ, {"GITHUB_SHA": "1" * 40}):
                result = self.identity(installed)
            self.assertEqual(result["commit"], "unknown")
            self.assertEqual(result["source_kind"], "installed")
            self.assertIsNone(result["working_tree_dirty"])
            self.assertEqual(len(result["source_sha256"]), 64)


class InstalledInputs(unittest.TestCase):
    def test_package_only_copy_runs_demo_and_eval_and_writes_to_cwd(self):
        # The wheel smoke in CI checks setuptools inclusion. This isolates the
        # runtime from checkout-only files and an existing output directory.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            installed = root / "site-packages"
            package = installed / "bounded_agents"
            shutil.copytree(Path(evals.__file__).resolve().parent, package,
                            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            cwd = root / "caller"
            cwd.mkdir()
            env = dict(os.environ, PYTHONPATH=str(installed))
            env.pop("ANTHROPIC_API_KEY", None)
            env.pop("BA_MODEL", None)
            env.pop("BA_REVIEW_MODEL", None)
            for command in ("demo", "eval"):
                with self.subTest(command=command):
                    result = subprocess.run([sys.executable, "-m", "bounded_agents", command],
                                            cwd=cwd, env=env, capture_output=True, text=True, timeout=30)
                    self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
            report = json.loads((cwd / "evals" / "report.json").read_text())
            self.assertEqual(report["provenance"]["commit"], "unknown")
            self.assertEqual(report["provenance"]["source_kind"], "installed")
            self.assertFalse((installed / "evals").exists())


if __name__ == "__main__":
    unittest.main()
