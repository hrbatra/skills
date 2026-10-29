import json
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

from test_matrix_probe import ABS_INPUTS, CALC_CONTRACT, CALC_IMPL, CITED_CALC_TEST, OFF_BY_ONE, commit_all, git, write

GATE = Path(__file__).with_name("stop_gate.py")


def run_gate(root: Path, stop_hook_active: bool = False) -> subprocess.CompletedProcess[str]:
    hook = {"hook_event_name": "Stop", "cwd": str(root), "stop_hook_active": stop_hook_active}
    return subprocess.run([sys.executable, str(GATE)], input=json.dumps(hook), capture_output=True, text=True, timeout=600)


class StopGateTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="tdd-gate-test-")
        self.root = Path(self._tmp.name).resolve() / "repo"
        write(self.root, "calc.py", "def add(a, b):\n    return 0\n")
        write(self.root, "test_calc.py", CITED_CALC_TEST)
        write(self.root, "contracts/calc.md", CALC_CONTRACT)
        write(self.root, ".gitignore", ".tdd/\n")
        git(self.root.parent, "init", "-q", str(self.root))
        self.red = commit_all(self.root, "red")
        write(self.root, "calc.py", CALC_IMPL)

    def tearDown(self):
        self._tmp.cleanup()

    def write_spec(self, **suite) -> None:
        spec = {
            "workdir": ".", "contract_file": "contracts/calc.md", "red_commit": self.red,
            "suites": {"py": {"test_files": ["test_calc.py"], "target_files": ["calc.py"], **suite}},
        }
        write(self.root, ".tdd/spec.json", json.dumps(spec))

    def test_without_a_spec_the_gate_does_nothing(self):
        result = run_gate(self.root)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertFalse((self.root / ".tdd").exists())

    def test_passing_gate_is_remembered_until_the_repo_changes(self):
        self.write_spec(planted_mutants={"off": OFF_BY_ONE, "abs": ABS_INPUTS})
        first = run_gate(self.root)
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertTrue((self.root / ".tdd" / "report.json").is_file())
        again = run_gate(self.root)
        self.assertEqual(again.returncode, 0)
        self.assertIn("unchanged since the last pass", again.stderr)
        write(self.root, "calc.py", "def add(a, b):\n    return a - b\n")
        changed = run_gate(self.root)
        self.assertEqual(changed.returncode, 2)
        self.assertIn("tests not passing on the current code", changed.stderr)

    def test_failing_probe_sends_the_agent_back_once_then_allows_the_stop(self):
        self.write_spec()
        blocked = run_gate(self.root)
        self.assertEqual(blocked.returncode, 2)
        self.assertIn("no planted mutant was evaluated", blocked.stderr)
        allowed = run_gate(self.root, stop_hook_active=True)
        self.assertEqual(allowed.returncode, 0)
        self.assertIn("no planted mutant was evaluated", allowed.stderr)
        self.assertIn("report these failures to the user", allowed.stderr)

    def test_failing_scripts_check_blocks_before_the_probe_runs(self):
        self.write_spec(planted_mutants={"off": OFF_BY_ONE, "abs": ABS_INPUTS})
        write(self.root, "scripts/check", textwrap.dedent("""
            #!/usr/bin/env bash
            echo "ruff: E999 SyntaxError in calc.py"
            exit 1
        """).lstrip())
        (self.root / "scripts" / "check").chmod(0o755)
        result = run_gate(self.root)
        self.assertEqual(result.returncode, 2)
        self.assertIn("scripts/check failed", result.stderr)
        self.assertIn("E999 SyntaxError", result.stderr)
        self.assertFalse((self.root / ".tdd" / "report.json").exists())


if __name__ == "__main__":
    unittest.main()
