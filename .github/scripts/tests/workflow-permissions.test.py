# Copyright (c) Cratis. All rights reserved.
# Licensed under the MIT license. See LICENSE file in the project root for full license information.
"""Exercise the caller-facing permissions checker and its bootstrap inputs offline."""
import base64
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / ".github/scripts/verify-workflow-permissions.py"
FIXTURES = Path(__file__).parent / "fixtures/workflow-permissions"
BOOTSTRAP = ROOT / ".github/scripts/bootstrap-common-workflows.sh"


def check(directory):
    return subprocess.run([sys.executable, "-B", str(SCRIPT), "--dir", str(directory)],
                          capture_output=True, text=True, timeout=15)


class WorkflowPermissionsTests(unittest.TestCase):
    def test_read_only_reusable_only_and_documented_writes_pass(self):
        directory = FIXTURES / "good/.github/workflows"
        result = check(directory)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_unapproved_writes_missing_permissions_and_unreasoned_exceptions_fail(self):
        cases = {
            "broken": {"missing.yml", "workflow-write.yml", "blank-reason.yml", "missing-reason.yml",
                       "unlisted-job.yml"},
            "security": {"hostile.yml", "workflow-write.yml"},
        }
        for case, workflows in cases.items():
            with self.subTest(case=case):
                result = check(FIXTURES / case / ".github/workflows")
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                for workflow in workflows:
                    self.assertIn(workflow, result.stdout)
                if case == "broken":
                    self.assertIn("unrelated", result.stdout)
                    self.assertNotIn("'publish'", result.stdout)

    def test_unreadable_workflows_are_not_reported_as_policy_violations(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary) / "workflows"
            with self.subTest(case="missing directory"):
                result = check(directory)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            directory.mkdir()
            (directory / "invalid.yml").write_text("on: [push\n", encoding="utf-8")
            with self.subTest(case="invalid YAML"):
                result = check(directory)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            (directory / "invalid.yml").write_text("on: push\npermissions: " + "[" * 5000 + "]" * 5000 + "\n", encoding="utf-8")
            with self.subTest(case="parser crash"):
                result = check(directory)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertNotIn("Traceback", result.stderr)

    def test_filename_cannot_emit_a_github_actions_log_command(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            (directory / "workflow\n::warning::example.yml").write_text("on: push\n", encoding="utf-8")
            result = check(directory)
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertFalse(any(line.startswith("::warning::") for line in result.stdout.splitlines()))

    # Adding permissions to these two bootstrapped callers rewrites them in every organization repository, so it ships
    # as its own reviewed rollout; until then they are the only allowed violations. Empty this set with that change.
    PENDING_BOOTSTRAP_ROLLOUT = {"cleanup-pr-artifacts.yml", "update-packages.yml"}

    def test_bootstrapped_workflows_pass_without_exceptions(self):
        source = BOOTSTRAP.read_text(encoding="utf-8")
        retired = set(re.findall(r'^LEGACY_WRAPPER_HASHES\["([^"]+)"\]=', source, re.M))
        payloads = re.findall(r'^BOOTSTRAPPED_FILES\["(\.github/workflows/[^"]+)"\]="([^"]+)"', source, re.M)
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary) / "workflows"
            directory.mkdir()
            for path, encoded in payloads:
                if path not in retired:
                    (directory / Path(path).name).write_bytes(base64.b64decode(encoded))
            result = check(directory)
            violations = set(re.findall(r"^'([^']+)': ", result.stdout, re.M))
            self.assertEqual(violations, self.PENDING_BOOTSTRAP_ROLLOUT, result.stdout + result.stderr)
            self.assertEqual(result.returncode, 1 if violations else 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
