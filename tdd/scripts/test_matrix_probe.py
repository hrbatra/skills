import json
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

from matrix_probe import (
    evaluate_matrix,
    is_strict_pass,
    module_name,
    private_coupling,
    strict_failures,
)


def write(root: Path, rel: str, text: str) -> Path:
    dest = root / rel
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(textwrap.dedent(text).lstrip("\n"), encoding="utf-8")
    return dest


GIT_IDENTITY = ["-c", "user.name=tdd", "-c", "user.email=tdd@example.invalid", "-c", "commit.gpgsign=false"]


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *GIT_IDENTITY, *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


def commit_all(repo: Path, message: str) -> str:
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message)
    return git(repo, "rev-parse", "HEAD")


def spec(proj: Path, tests: list[str], targets: list[str], shared: dict | None = None, **suite) -> dict:
    """A single-suite spec named "py"; `shared` holds workdir-level keys (contract_file, red_commit, ...)."""
    return {"workdir": str(proj), **(shared or {}), "suites": {"py": {"test_files": tests, "target_files": targets, **suite}}}


def bare_python_without(module: str, root: Path) -> Path:
    """An interpreter that sees this environment's packages except `module` (shadowed to fail on import)."""
    venv = root / f"no-{module}-venv"
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(venv)], check=True)
    site = next((venv / "lib").glob("python*/site-packages"))
    current = subprocess.run([sys.executable, "-c", "import sysconfig; print(sysconfig.get_paths()['purelib'])"],
                             capture_output=True, text=True, check=True).stdout.strip()
    shadow = root / f"shadow-{module}"
    write(shadow, f"{module}/__init__.py", f"raise ImportError('{module} hidden for this test')\n")
    (site / "paths.pth").write_text(f"{shadow}\n{current}\n", encoding="utf-8")
    return venv / "bin" / "python"


VALUE_MODEL = "def value():\n    return 1\n"
VALUE_TEST = """
    import unittest
    import model

    class Behavior(unittest.TestCase):
        def test_value(self):
            self.assertEqual(model.value(), 1)
"""
CALC_IMPL = "def add(a, b):\n    return a + b\n"
CALC_TEST = """
    import unittest
    from calc import add

    class Calc(unittest.TestCase):
        def test_add(self):
            self.assertEqual(add(2, 3), 5)
"""
CALC_CONTRACT = """
    # Contract: calc.add
    status: approved

    ## Interface
    add(a: int, b: int) -> int, in calc.py

    ## Clauses
    - C1 [request] add returns the arithmetic sum of a and b.
    - C2 [confirmed] Negative inputs are summed the same way,
      including mixed signs.

    ## Examples
    - E1 (C1) add(2, 3) -> 5
    - E2 (C2) add(-2, 7) -> 5

    ## Not contractual
    - helper names and call counts
"""
CITED_CALC_TEST = """
    import unittest
    from calc import add

    class Calc(unittest.TestCase):
        # contract: C1, C2
        def test_sums_positive_and_mixed_sign_inputs(self):
            self.assertEqual(add(2, 3), 5)
            self.assertEqual(add(-2, 7), 5)
"""
OFF_BY_ONE = {"clause": "C1", "file": "calc.py", "replace": [["a + b", "a + b + 1"]],
              "witness_setup": "from calc import add", "witness": "add(2, 3)"}
ABS_INPUTS = {"clause": "C2", "file": "calc.py", "replace": [["a + b", "abs(a) + abs(b)"]],
              "witness_setup": "from calc import add", "witness": "add(-2, 7)"}
SWAPPED = {"clause": "C1", "file": "calc.py", "replace": [["a + b", "b + a"]],
           "witness_setup": "from calc import add", "witness": "add(2, 3)"}
CLAMP_IMPL = "def clamp(x):\n    if x < 0:\n        return 0\n    return x\n"


class TempProject(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="tdd-probe-test-")
        self.root = Path(self._tmp.name).resolve()
        self.proj = self.root / "proj"

    def tearDown(self):
        self._tmp.cleanup()

    def calc_project(self, tests: str = CALC_TEST, impl: str = CALC_IMPL) -> Path:
        write(self.proj, "calc.py", impl)
        write(self.proj, "test_calc.py", tests)
        return self.proj

    def suite(self, report: dict) -> dict:
        return report["suites"]["py"]


class ConfinementTests(TempProject):
    def test_absolute_path_variant_is_rejected_and_real_source_untouched(self):
        model = write(self.proj, "model.py", VALUE_MODEL)
        write(self.proj, "test_model.py", VALUE_TEST)
        planted = {"abs_path": {"clause": "x", "file": str(model), "replace": [["return 1", "return 2"]],
                                "witness_setup": "import model", "witness": "model.value()"}}
        report = evaluate_matrix(spec(self.proj, ["test_model.py"], ["model.py"], planted_mutants=planted))
        self.assertIn("abs_path", self.suite(report)["invalid_variants"])
        self.assertEqual(model.read_text(), VALUE_MODEL)
        self.assertFalse(is_strict_pass(report))

    def test_variants_outside_this_suites_targets_are_rejected(self):
        write(self.proj, "model.py", VALUE_MODEL)
        helper = write(self.proj, "helper.py", "def h():\n    return 5\n")
        write(self.proj, "test_model.py", VALUE_TEST)
        outside = write(self.root, "outside.py", "X = 1\n")
        venv_pkg = write(self.proj, ".venv/pkg.py", "Y = 1\n")

        def planted(file: str, old: str, new: str) -> dict:
            return {"clause": "x", "file": file, "replace": [[old, new]], "witness_setup": "import model", "witness": "model.value()"}

        report = evaluate_matrix(spec(self.proj, ["test_model.py"], ["model.py"], planted_mutants={
            "traversal": planted("../outside.py", "X = 1", "X = 2"),
            "symlinked_env": planted(".venv/pkg.py", "Y = 1", "Y = 2"),
            "test_oracle_edit": planted("test_model.py", "model.value(), 1", "model.value(), 2"),
            "off_target": planted("helper.py", "return 5", "return 6"),
            "legit": planted("model.py", "return 1", "return 2"),
        }))
        invalid = self.suite(report)["invalid_variants"]
        self.assertEqual(sorted(invalid), ["off_target", "symlinked_env", "test_oracle_edit", "traversal"])
        self.assertIn("target_files", invalid["off_target"])
        self.assertIn("test files", invalid["test_oracle_edit"])
        self.assertEqual(self.suite(report)["kills_by_test"], {"Behavior.test_value": ["legit"]})
        self.assertEqual((outside.read_text(), venv_pkg.read_text(), helper.read_text()),
                         ("X = 1\n", "Y = 1\n", "def h():\n    return 5\n"))

    def test_baseline_patch_outside_workdir_is_a_spec_error(self):
        write(self.proj, "model.py", VALUE_MODEL)
        write(self.proj, "test_model.py", VALUE_TEST)
        victim = write(self.root, "sibling.py", "VALUE = 'original'\n")
        with self.assertRaises(ValueError):
            evaluate_matrix(spec(self.proj, ["test_model.py"], ["model.py"],
                                 baseline_patch={"file": str(victim), "content": "VALUE = 'changed'\n"}))
        self.assertEqual(victim.read_text(), "VALUE = 'original'\n")

    def test_invalid_variants_leave_no_writes_for_later_trials(self):
        write(self.proj, "model.py", VALUE_MODEL)
        write(self.proj, "other.py", "def other():\n    return 10\n")
        write(self.proj, "unexercised.py", "def unused():\n    return 1\n")
        write(self.proj, "test_model.py", """
            import unittest
            import model, other

            class Behavior(unittest.TestCase):
                def test_value(self):
                    self.assertEqual(model.value(), 1)

                def test_other(self):
                    self.assertEqual(other.other(), 10)
        """)
        witness = {"clause": "x", "witness_setup": "import model", "witness": "model.value()"}
        report = evaluate_matrix(spec(self.proj, ["test_model.py"], ["model.py", "other.py", "unexercised.py"], planted_mutants={
            "a_syntax_broken": {**witness, "file": "model.py", "replace": [["return 1", "return 1 +"]]},
            "b_partial_then_invalid": {**witness, "model.py": {"replace": [["return 1", "return 999"]]},
                                       "unexercised.py": {"replace": [["does_not_exist", "changed"]]}},
            "c_other_only": {**witness, "file": "other.py", "replace": [["return 10", "return 11"]]},
        }))
        self.assertEqual(sorted(self.suite(report)["invalid_variants"]), ["a_syntax_broken", "b_partial_then_invalid"])
        self.assertEqual(self.suite(report)["kills_by_test"], {"Behavior.test_value": [], "Behavior.test_other": ["c_other_only"]})


class BaselineOutcomeTests(TempProject):
    """The baseline is one normal run of the suite; per-test outcomes come from pytest itself."""

    def test_shared_state_failure_in_the_normal_run_is_a_baseline_failure(self):
        write(self.proj, "calc.py", """
            calls = 0

            def add(a, b):
                global calls
                calls += 1
                return -999 if calls > 1 else a + b

            def subtract(a, b):
                global calls
                calls += 1
                return -999 if calls > 1 else a - b
        """)
        write(self.proj, "test_calc.py", """
            import unittest
            from calc import add, subtract

            class PublicBehavior(unittest.TestCase):
                def test_add(self):
                    self.assertEqual(add(2, 3), 5)

                def test_subtract(self):
                    self.assertEqual(subtract(9, 2), 7)
        """)
        report = evaluate_matrix(spec(self.proj, ["test_calc.py"], ["calc.py"]))
        self.assertEqual(self.suite(report)["baseline_outcomes"], {"PublicBehavior.test_add": "pass", "PublicBehavior.test_subtract": "fail"})
        self.assertFalse(is_strict_pass(report))

    def test_runner_collection_includes_inherited_tests(self):
        write(self.proj, "api.py", "def add(a, b):\n    return a + b\n\ndef can_read(owner):\n    return True\n")
        write(self.proj, "base_case.py", """
            import unittest
            from api import can_read

            class PermissionCases(unittest.TestCase):
                def test_other_owner_denied(self):
                    self.assertFalse(can_read('other'))
        """)
        write(self.proj, "test_api.py", """
            import unittest
            import base_case
            from api import add

            class TestPermissions(base_case.PermissionCases):
                pass

            class TestAdd(unittest.TestCase):
                def test_add(self):
                    self.assertEqual(add(2, 3), 5)
        """)
        suite = self.suite(evaluate_matrix(spec(self.proj, ["test_api.py"], ["api.py"])))
        self.assertEqual(sorted(suite["collection"]["tests"]), ["TestAdd.test_add", "TestPermissions.test_other_owner_denied"])
        self.assertIn("TestPermissions.test_other_owner_denied", suite["baseline_failures_exposing_prod_bugs"])

    def test_xfail_skip_parametrized_setup_and_teardown_outcomes(self):
        write(self.proj, "api.py", "def add(a, b):\n    return a + b\n")
        write(self.proj, "test_api.py", """
            import unittest
            import pytest
            from api import add

            @pytest.fixture
            def broken_setup():
                raise RuntimeError("fixture setup failed")

            @pytest.fixture
            def broken_teardown():
                yield
                raise RuntimeError("fixture teardown failed")

            class TestApi(unittest.TestCase):
                @unittest.expectedFailure
                def test_known_bug(self):
                    self.assertEqual(add(2, 3), 6)

                @unittest.skip("not now")
                def test_skipped(self):
                    self.assertEqual(add(2, 3), 99)

            @pytest.mark.parametrize("a,b,c", [(1, 2, 3), (2, 2, 5)])
            def test_param(a, b, c):
                assert add(a, b) == c

            @pytest.mark.parametrize("a,b,c", [(1, 2, 3), (2, 2, 4)])
            def test_param_ok(a, b, c):
                assert add(a, b) == c

            def test_setup_error(broken_setup):
                assert add(1, 1) == 2

            def test_teardown_error(broken_teardown):
                assert add(1, 1) == 2
        """)
        outcomes = self.suite(evaluate_matrix(spec(self.proj, ["test_api.py"], ["api.py"])))["baseline_outcomes"]
        self.assertEqual(outcomes, {
            "TestApi.test_known_bug": "xfail", "TestApi.test_skipped": "skip", "test_param": "fail",
            "test_param_ok": "pass", "test_setup_error": "error", "test_teardown_error": "error",
        })

    def test_pytest_crash_after_passing_test_is_a_collection_error(self):
        self.calc_project()
        write(self.proj, "conftest.py", "import os\n\ndef pytest_runtest_teardown(item):\n    os._exit(2)\n")
        report = evaluate_matrix(spec(self.proj, ["test_calc.py"], ["calc.py"], planted_mutants={"off": OFF_BY_ONE}))
        self.assertTrue(self.suite(report)["collection"]["errors"])
        self.assertFalse(is_strict_pass(report, audit=True))


class MutantCellTests(TempProject):
    def test_import_time_error_under_a_mutant_is_invalid_not_a_kill(self):
        self.calc_project()
        planted = {"import_breaks": {**OFF_BY_ONE, "replace": [["def add", "raise TypeError('boom')\ndef add"]]}}
        suite = self.suite(evaluate_matrix(spec(self.proj, ["test_calc.py"], ["calc.py"], planted_mutants=planted)))
        self.assertIn("import_breaks", suite["invalid_variants"])
        self.assertEqual(suite["kills_by_test"], {"Calc.test_add": []})

    def test_exception_in_the_test_body_under_a_mutant_is_a_kill(self):
        self.calc_project()
        planted = {"raises": {**OFF_BY_ONE, "replace": [["return a + b", "raise KeyError('x')"]]}}
        suite = self.suite(evaluate_matrix(spec(self.proj, ["test_calc.py"], ["calc.py"], planted_mutants=planted)))
        self.assertEqual(suite["mutants"]["raises"]["status"], "killed")

    def test_nonterminating_mutant_is_killed_by_the_run_timeout(self):
        self.calc_project()
        planted = {"hangs": {**OFF_BY_ONE, "replace": [["return a + b", "while True:\n        pass"]]}}
        report = evaluate_matrix(spec(self.proj, ["test_calc.py"], ["calc.py"], {"timeout_seconds": 3}, planted_mutants=planted))
        record = self.suite(report)["mutants"]["hangs"]
        self.assertEqual((record["status"], record["killed_by"], record["timed_out"]), ("killed", ["Calc.test_add"], True))


class RedEvidenceTests(TempProject):
    """`red_commit`: the tests must fail against the pre-implementation revision and stay frozen since."""

    def red_project(self, red_impl: str, test_text: str = CALC_TEST) -> tuple[Path, str]:
        self.calc_project(test_text, red_impl)
        git(self.proj, "init", "-q")
        return self.proj, commit_all(self.proj, "red: contract tests against a wrong implementation")

    def red_spec(self, red: str, **suite) -> dict:
        return spec(self.proj, ["test_calc.py"], ["calc.py"], {"red_commit": red}, **suite)

    def test_wrong_impl_red_in_repo_subdir_with_ignored_local_file_verifies(self):
        repo = self.root / "repo"
        proj = repo / "svc"
        write(repo, ".gitignore", "local_cfg.py\n")
        write(proj, "local_cfg.py", "OFFSET = 0\n")
        write(proj, "calc.py", "from local_cfg import OFFSET\n\ndef add(a, b):\n    return OFFSET\n")
        write(proj, "test_calc.py", CITED_CALC_TEST)
        write(proj, "contracts/calc.md", CALC_CONTRACT)
        git(repo, "init", "-q")
        red = commit_all(repo, "red")
        write(proj, "calc.py", "from local_cfg import OFFSET\n\ndef add(a, b):\n    return a + b\n")
        report = evaluate_matrix(spec(proj, ["test_calc.py"], ["calc.py"],
                                      {"red_commit": red, "contract_file": "contracts/calc.md"},
                                      planted_mutants={"off": OFF_BY_ONE, "abs": ABS_INPUTS}))
        evidence = report["red_evidence"]
        self.assertEqual(evidence["status"], "verified", evidence)
        self.assertEqual(evidence["red_commit"], red)
        self.assertEqual(evidence["suites"]["py"]["red_outcomes"]["Calc.test_sums_positive_and_mixed_sign_inputs"]["red_kind"], "red")
        self.assertTrue(is_strict_pass(report), strict_failures(report))

    def test_setup_fixture_error_at_red_commit_is_unrunnable_not_red(self):
        tests = """
            import pytest
            from calc import add

            @pytest.fixture
            def db():
                assert add(1, 1) == 2, "fixture setup crashed"

            def test_add(db):
                assert add(2, 3) == 5
        """
        _, red = self.red_project("def add(a, b):\n    return 0\n", tests)
        write(self.proj, "calc.py", CALC_IMPL)
        evidence = evaluate_matrix(self.red_spec(red))["red_evidence"]
        self.assertEqual(evidence["suites"]["py"]["red_outcomes"]["test_add"]["red_kind"], "unrunnable")
        self.assertEqual(evidence["status"], "failed")

    def test_stub_only_red_is_not_evidence(self):
        _, red = self.red_project("def add(a, b):\n    raise NotImplementedError\n")
        write(self.proj, "calc.py", CALC_IMPL)
        evidence = evaluate_matrix(self.red_spec(red))["red_evidence"]
        self.assertEqual(evidence["suites"]["py"]["red_outcomes"]["Calc.test_add"]["red_kind"], "stub_red")
        self.assertEqual(evidence["status"], "failed")

    def test_test_weakened_after_red_is_rejected_and_red_runs_the_frozen_version(self):
        _, red = self.red_project("def add(a, b):\n    return 0\n")
        write(self.proj, "calc.py", CALC_IMPL)
        write(self.proj, "test_calc.py", CALC_TEST.replace("assertEqual(add(2, 3), 5)", "assertIsNotNone(add(2, 3))"))
        evidence = evaluate_matrix(self.red_spec(red))["red_evidence"]
        self.assertEqual(evidence["frozen_files_changed_since_red"], ["test_calc.py"])
        self.assertEqual(evidence["suites"]["py"]["red_outcomes"]["Calc.test_add"]["red_kind"], "red")
        self.assertEqual(evidence["status"], "failed")

    def test_non_target_changes_since_red_are_listed_but_ignored_files_are_not(self):
        self.calc_project(CALC_TEST, "def add(a, b):\n    return 0\n")
        write(self.proj, "fixtures.py", "SEED = 1\n")
        write(self.proj, ".gitignore", "*.log\n")
        git(self.proj, "init", "-q")
        red = commit_all(self.proj, "red with fixtures")
        write(self.proj, "calc.py", CALC_IMPL)
        write(self.proj, "fixtures.py", "SEED = 2\n")
        write(self.proj, "helper.py", "X = 1\n")
        write(self.proj, "README.md", "# Docs\n")
        write(self.proj, "style.css", "body { margin: 0; }\n")
        write(self.proj, "api.d.ts", "export type T = string;\n")
        write(self.proj, "openapi.json", "{}\n")
        write(self.proj, "run.log", "noise\n")
        evidence = evaluate_matrix(self.red_spec(red))["red_evidence"]
        self.assertEqual(evidence["changed_outside_targets_since_red"], ["fixtures.py", "helper.py"])
        self.assertEqual(evidence["status"], "failed")

    def test_test_passing_against_the_wrong_impl_is_not_red(self):
        _, red = self.red_project("def add(a, b):\n    return 5\n")
        write(self.proj, "calc.py", CALC_IMPL)
        evidence = evaluate_matrix(self.red_spec(red))["red_evidence"]
        self.assertEqual(evidence["suites"]["py"]["red_outcomes"]["Calc.test_add"]["red_kind"], "not_red")
        self.assertEqual(evidence["status"], "failed")

    def test_bugfix_red_tests_names_the_regression_tests(self):
        tests = """
            import unittest
            from calc import add

            class Calc(unittest.TestCase):
                def test_existing_small(self):
                    self.assertEqual(add(1, 1), 2)

                def test_regression_large(self):
                    self.assertEqual(add(200, 300), 500)
        """
        _, red = self.red_project("def add(a, b):\n    return min(a + b, 255)\n", tests)
        write(self.proj, "calc.py", CALC_IMPL)
        default = evaluate_matrix(self.red_spec(red))["red_evidence"]
        self.assertEqual(default["suites"]["py"]["required_red_tests"], ["Calc.test_existing_small", "Calc.test_regression_large"])
        self.assertEqual(default["status"], "failed")
        named = evaluate_matrix(self.red_spec(red, red_tests=["Calc.test_regression_large"]))["red_evidence"]
        self.assertEqual(named["status"], "verified", named)
        unknown = evaluate_matrix(self.red_spec(red, red_tests=["Calc.test_missing"]))["red_evidence"]
        self.assertTrue(any("Calc.test_missing" in p for p in unknown["problems"]), unknown["problems"])

    def test_red_commit_where_tests_cannot_import_fails(self):
        _, red = self.red_project("def subtract(a, b):\n    return a - b\n")
        write(self.proj, "calc.py", CALC_IMPL)
        evidence = evaluate_matrix(self.red_spec(red))["red_evidence"]
        self.assertEqual(evidence["status"], "failed")
        self.assertTrue(evidence["suites"]["py"]["collection_errors"], evidence)

    def test_unresolvable_red_commit_and_non_repo_workdir_are_spec_errors(self):
        self.red_project("def add(a, b):\n    return 0\n")
        with self.assertRaises(ValueError):
            evaluate_matrix(self.red_spec("0" * 40))
        plain = self.root / "plain"
        write(plain, "calc.py", CALC_IMPL)
        write(plain, "test_calc.py", CALC_TEST)
        with self.assertRaises(ValueError):
            evaluate_matrix(spec(plain, ["test_calc.py"], ["calc.py"], {"red_commit": "HEAD"}))

    def test_without_red_commit_evidence_is_reported_not_checked(self):
        self.calc_project()
        report = evaluate_matrix(spec(self.proj, ["test_calc.py"], ["calc.py"], planted_mutants={"off": OFF_BY_ONE}))
        self.assertEqual(report["red_evidence"]["status"], "not_checked")
        self.assertFalse(is_strict_pass(report))
        self.assertTrue(is_strict_pass(report, audit=True), strict_failures(report, audit=True))


class ContractTests(TempProject):
    """`contract_file`: an approved, frozen contract whose clauses every test cites and every clause is cited by."""

    def project(self, contract: str = CALC_CONTRACT, tests: str = CITED_CALC_TEST) -> Path:
        self.calc_project(tests)
        write(self.proj, "contracts/calc-add.md", contract)
        return self.proj

    def check(self, **suite) -> dict:
        return evaluate_matrix(spec(self.proj, ["test_calc.py"], ["calc.py"], {"contract_file": "contracts/calc-add.md"}, **suite))

    def test_traced_contract_still_needs_a_killed_planted_mutant_per_clause(self):
        self.project()
        report = self.check()
        contract = report["contract"]
        self.assertEqual(contract["status"], "verified", contract["problems"])
        self.assertEqual(contract["clauses"], {"C1": "request", "C2": "confirmed"})
        self.assertEqual(contract["citations"], {"py": {"Calc.test_sums_positive_and_mixed_sign_inputs": ["C1", "C2"]}})
        self.assertEqual(report["clauses_without_killed_planted_mutant"], ["C1", "C2"])
        self.assertFalse(is_strict_pass(report))

    def test_unready_contract_lists_each_reason_and_inferred_clauses_are_reported_not_blocking(self):
        draft = (CALC_CONTRACT.replace("status: approved", "status: draft")
                 .replace("- C2 [confirmed]", "- C2 [inferred]")
                 .replace("    - E2 (C2) add(-2, 7) -> 5\n", "")
                 + "\n    ## Open questions\n    - Should floats be accepted?\n")
        self.project(contract=draft)
        contract = self.check()["contract"]
        self.assertEqual(contract["status"], "failed")
        self.assertEqual(contract["approval"], "draft")
        self.assertEqual(contract["inferred_clauses"], ["C2"])
        self.assertEqual(contract["clauses_without_examples"], ["C2"])
        self.assertEqual(contract["open_questions"], ["Should floats be accepted?"])
        self.assertFalse(any("inferred" in p for p in contract["problems"]), contract["problems"])

    def test_malformed_or_inconsistent_contract_lines_are_reported_not_raised(self):
        broken = CALC_CONTRACT.replace("- C2 [confirmed] Negative", "- C2 confirmed: Negative").replace("- E2 (C2)", "- E1 (C9)")
        self.project(contract=broken)
        errors = self.check()["contract"]["errors"]
        self.assertTrue(any("C2 confirmed" in e for e in errors), errors)
        self.assertTrue(any("duplicate" in e and "E1" in e for e in errors), errors)
        self.assertTrue(any("C9" in e for e in errors), errors)

    def test_citation_gaps_uncited_tests_uncovered_clauses_unknown_ids(self):
        self.project(tests="""
            import unittest
            from calc import add

            class Calc(unittest.TestCase):
                # contract: C1, C7
                def test_sum(self):
                    self.assertEqual(add(2, 3), 5)

                def test_mixed_sign(self):
                    self.assertEqual(add(-2, 7), 5)
        """)
        contract = self.check()["contract"]
        self.assertEqual(contract["uncited_tests"], {"py": ["Calc.test_mixed_sign"]})
        self.assertEqual(contract["uncovered_clauses"], ["C2"])
        self.assertEqual(contract["unknown_citations"], {"py": {"Calc.test_sum": ["C7"]}})

    def test_citations_are_read_above_the_line_pytest_reports_for_each_test(self):
        write(self.proj, "calc.py", CALC_IMPL)
        write(self.proj, "base_case.py", """
            import unittest
            from calc import add

            class SharedCases(unittest.TestCase):
                # contract: C4
                def test_inherited(self):
                    self.assertEqual(add(1, 1), 2)
        """)
        write(self.proj, "test_place.py", """
            import pytest
            import base_case
            from calc import add

            # contract: C1
            @pytest.mark.parametrize("a", [1, 2])
            @pytest.mark.parametrize("b", [3])
            def test_marker_above_decorators(a, b):
                assert add(a, b) == a + b

            # contract: C2

            def test_blank_line_breaks_association():
                assert add(1, 2) == 3

            class TestCls:
                # contract: C3
                @pytest.mark.parametrize("x", ["p>q", "r]s"])
                def test_odd_parameter_ids(self, x):
                    assert add(len(x), 0) == 3

                @pytest.mark.parametrize("x", [1])
                # contract: C5
                def test_marker_between_decorator_and_def(self, x):
                    assert add(x, 0) == x

            class TestShared(base_case.SharedCases):
                pass
        """)
        suite = self.suite(evaluate_matrix(spec(self.proj, ["test_place.py"], ["calc.py"])))
        self.assertEqual(suite["citations"], {
            "test_marker_above_decorators": ["C1"],
            "TestCls.test_odd_parameter_ids": ["C3"],
            "TestShared.test_inherited": ["C4"],
        })
        self.assertEqual(suite["baseline_outcomes"]["TestCls.test_odd_parameter_ids"], "pass")

    def test_contract_is_frozen_with_red_commit_and_not_a_scope_change(self):
        self.project()
        write(self.proj, "calc.py", "def add(a, b):\n    return 0\n")
        git(self.proj, "init", "-q")
        red = commit_all(self.proj, "red")
        write(self.proj, "calc.py", CALC_IMPL)
        shared = {"contract_file": "contracts/calc-add.md", "red_commit": red}
        unchanged = evaluate_matrix(spec(self.proj, ["test_calc.py"], ["calc.py"], shared))["red_evidence"]
        self.assertEqual(unchanged["status"], "verified", unchanged["problems"])
        write(self.proj, "contracts/calc-add.md", CALC_CONTRACT.replace("add(2, 3) -> 5", "add(2, 3) -> 6"))
        changed = evaluate_matrix(spec(self.proj, ["test_calc.py"], ["calc.py"], shared))["red_evidence"]
        self.assertEqual(changed["frozen_files_changed_since_red"], ["contracts/calc-add.md"])
        self.assertEqual(changed["changed_outside_targets_since_red"], [])
        self.assertEqual(changed["status"], "failed")

    def test_missing_contract_file_is_a_spec_error_and_absent_field_is_not_checked(self):
        self.project()
        with self.assertRaises(ValueError):
            evaluate_matrix(spec(self.proj, ["test_calc.py"], ["calc.py"], {"contract_file": "contracts/missing.md"}))
        self.assertEqual(evaluate_matrix(spec(self.proj, ["test_calc.py"], ["calc.py"]))["contract"]["status"], "not_checked")


class CoverageGateTests(TempProject):
    """Structural coverage: the baseline run must execute every line and branch of the suite's targets."""

    def clamp_project(self, asserts: str) -> Path:
        write(self.proj, "clamp.py", CLAMP_IMPL)
        write(self.proj, "settings.json", "{}\n")
        write(self.proj, "test_clamp.py", "from clamp import clamp\n\n\ndef test_clamp():\n" + textwrap.indent(asserts, "    ") + "\n")
        return self.proj

    def check(self, **suite) -> dict:
        targets = suite.pop("targets", ["clamp.py", "settings.json"])
        return evaluate_matrix(spec(self.proj, ["test_clamp.py"], targets, **suite))

    def test_untested_branch_lists_missing_lines_and_arcs_and_fails_strict(self):
        self.clamp_project("assert clamp(5) == 5")
        report = self.check()
        cov = self.suite(report)["coverage"]
        self.assertEqual(cov["status"], "failed")
        self.assertEqual(cov["targets"]["clamp.py"]["missing_lines"], [3])
        self.assertEqual(cov["targets"]["clamp.py"]["missing_branches"], ["L2->L3"])
        self.assertEqual(cov["not_measurable"], ["settings.json"])
        self.assertFalse(is_strict_pass(report))

    def test_fully_executed_targets_verify(self):
        self.clamp_project("assert clamp(5) == 5\nassert clamp(-3) == 0")
        cov = self.suite(self.check())["coverage"]
        self.assertEqual(cov["status"], "verified", cov)
        self.assertEqual(cov["targets"]["clamp.py"], {"missing_lines": [], "missing_branches": [], "excluded_lines": []})

    def test_target_never_imported_is_reported(self):
        self.clamp_project("assert clamp(5) == 5")
        write(self.proj, "unused.py", "def unused():\n    return 1\n")
        cov = self.suite(self.check(targets=["clamp.py", "unused.py"]))["coverage"]
        self.assertEqual(cov["targets"]["unused.py"]["missing_lines"], [1, 2])
        self.assertEqual(cov["never_imported"], ["unused.py"])
        self.assertTrue(any(p.startswith("unused.py: never imported") for p in cov["problems"]), cov["problems"])

    def test_interpreter_without_coverage_is_unavailable_and_fails_strict(self):
        self.clamp_project("assert clamp(5) == 5\nassert clamp(-3) == 0")
        report = self.check(python=str(bare_python_without("coverage", self.root)))
        self.assertEqual(self.suite(report)["coverage"]["status"], "unavailable")
        self.assertFalse(is_strict_pass(report))


class PlantedMutantTests(TempProject):
    """Bug-Planter proposals: clause-tagged; a witness is evaluated only when a mutant survives."""

    def check(self, planted: dict, tests: str = CITED_CALC_TEST) -> dict:
        self.calc_project(tests)
        write(self.proj, "contracts/calc-add.md", CALC_CONTRACT)
        return evaluate_matrix(spec(self.proj, ["test_calc.py"], ["calc.py"], {"contract_file": "contracts/calc-add.md"},
                                    planted_mutants=planted))

    def test_killed_planted_mutants_cover_every_clause_without_running_witnesses(self):
        report = self.check({"C1_off_by_one": OFF_BY_ONE, "C2_abs_inputs": ABS_INPUTS})
        mutants = self.suite(report)["mutants"]
        self.assertEqual(mutants["C2_abs_inputs"], {"clause": "C2", "status": "killed",
                                                   "killed_by": ["Calc.test_sums_positive_and_mixed_sign_inputs"]})
        self.assertEqual(report["clauses_without_killed_planted_mutant"], [])
        self.assertTrue(is_strict_pass(report, audit=True), strict_failures(report, audit=True))

    def test_survivor_whose_witness_differs_is_a_real_gap(self):
        weak = CITED_CALC_TEST.replace("            self.assertEqual(add(-2, 7), 5)\n", "")
        report = self.check({"C1_off_by_one": OFF_BY_ONE, "C2_abs_inputs": ABS_INPUTS}, tests=weak)
        record = self.suite(report)["mutants"]["C2_abs_inputs"]
        self.assertEqual((record["status"], record["witness"]), ("survived", {"original": "5", "mutant": "9"}))
        self.assertEqual(report["clauses_without_killed_planted_mutant"], ["C2"])
        self.assertIn("py: surviving planted mutants: ['C2_abs_inputs']", strict_failures(report))

    def test_survivor_whose_witness_agrees_is_unresolved(self):
        report = self.check({"C1_swap": SWAPPED, "C2_abs_inputs": ABS_INPUTS})
        suite = self.suite(report)
        self.assertEqual(suite["mutants"]["C1_swap"]["status"], "unresolved")
        self.assertIn("C1_swap", suite["planted_unresolved"])
        self.assertNotIn("C1_swap", suite["surviving_mutants"])
        self.assertFalse(is_strict_pass(report))

    def test_identity_repr_and_set_repr_witnesses(self):
        identity = {**SWAPPED, "witness": "object()"}
        string_set = {**SWAPPED, "replace": [["a + b", "a + b + 0"]], "witness": "{'alpha', 'beta', 'gamma', 'delta', str(add(2, 3))}"}
        suite = self.suite(self.check({"C1_identity": identity, "C1_set": string_set, "C2_abs_inputs": ABS_INPUTS}))
        self.assertIn("identity", suite["planted_unresolved"]["C1_identity"])
        # The fixed hash seed makes the same set print the same way in both witness processes.
        self.assertEqual(suite["mutants"]["C1_set"]["status"], "unresolved")
        self.assertIn("same result", suite["planted_unresolved"]["C1_set"])

    def test_malformed_or_unknown_clause_proposals_are_invalid(self):
        no_witness = {k: v for k, v in OFF_BY_ONE.items() if k != "witness"}
        suite = self.suite(self.check({"no_witness": no_witness, "unknown_clause": {**OFF_BY_ONE, "clause": "C9"},
                                       "C2_abs_inputs": ABS_INPUTS}))
        self.assertIn("witness", suite["invalid_variants"]["no_witness"])
        self.assertIn("C9", suite["invalid_variants"]["unknown_clause"])

    def test_planted_kill_only_by_tests_citing_other_clauses_is_flagged(self):
        tests = """
            import unittest
            from calc import add

            class Calc(unittest.TestCase):
                # contract: C1
                def test_returns_an_int(self):
                    self.assertIsInstance(add(2, 3), int)

                # contract: C2
                def test_mixed_sign(self):
                    self.assertEqual(add(-2, 7), 5)
        """
        report = self.check({"C1_off_by_one": OFF_BY_ONE, "C2_abs_inputs": ABS_INPUTS}, tests=tests)
        self.assertEqual(report["planted_killed_only_by_non_citing_tests"], {"py:C1_off_by_one": ["Calc.test_mixed_sign"]})
        self.assertEqual(report["clauses_without_killed_planted_mutant"], ["C1"])
        self.assertFalse(is_strict_pass(report, audit=True))


class PrivateCouplingTests(TempProject):
    def test_imports_attributes_and_patch_targets_of_private_names_are_reported(self):
        write(self.proj, "calc.py", "def _a():\n    return 1\n")
        write(self.proj, "src/pkg/__init__.py", "")
        write(self.proj, "src/pkg/mod.py", "def _e():\n    return 1\n")
        write(self.proj, "test_calc.py", """
            from unittest import mock
            import calc
            from calc import _a, add
            from pkg.mod import _e

            def test_reaches_inside():
                calc._b()
                calc.__name__
                calc.add(1, 2)
                with mock.patch("calc._c"), mock.patch.object(calc, "_d"), mock.patch("calc.public"):
                    pass
        """)
        self.assertEqual(module_name(self.proj, Path("src/pkg/mod.py")), "pkg.mod")
        self.assertEqual(private_coupling(self.proj, [Path("test_calc.py")], [Path("calc.py"), Path("src/pkg/mod.py")]),
                         {"test_calc.py": ["calc._a", "calc._b", "calc._c", "calc._d", "pkg.mod._e"]})

    def test_private_coupling_fails_strict(self):
        self.calc_project(impl=CALC_IMPL + "\n\ndef _double(x):\n    return add(x, x)\n", tests="""
            from calc import _double, add

            def test_add_and_double():
                assert add(2, 3) == 5
                assert _double(2) == 4
        """)
        report = evaluate_matrix(spec(self.proj, ["test_calc.py"], ["calc.py"], planted_mutants={"off": OFF_BY_ONE}))
        self.assertEqual(self.suite(report)["private_coupling"], {"test_calc.py": ["calc._double"]})
        self.assertFalse(is_strict_pass(report))


class RefactorTests(TempProject):
    def test_supplied_refactor_that_breaks_a_mocking_test_marks_it_brittle(self):
        self.calc_project(impl="def load(src):\n    return list(src)\n\ndef total(src):\n    return sum(load(src))\n", tests="""
            from unittest import mock
            import calc

            def test_total():
                with mock.patch("calc.load", return_value=[2, 3]) as load:
                    assert calc.total("x") == 5
                    load.assert_called_once_with("x")
        """)
        inline = {"inline_load": {"file": "calc.py", "replace": [["return sum(load(src))", "return sum(list(src))"]]}}
        suite = self.suite(evaluate_matrix(spec(self.proj, ["test_calc.py"], ["calc.py"], refactors=inline)))
        self.assertEqual(suite["brittle_tests_broken_by_refactor"], {"test_total": ["inline_load"]})

    def test_refactor_that_turns_passing_test_into_skip_marks_it_brittle(self):
        self.calc_project(impl="FAST = True\n\ndef add(a, b):\n    return a + b\n", tests="""
            import pytest
            import calc

            def test_add():
                if not getattr(calc, "FAST", False):
                    pytest.skip("fast path removed")
                assert calc.add(2, 3) == 5
        """)
        drop_flag = {"drop_fast": {"file": "calc.py", "replace": [["FAST = True\n\n", ""]]}}
        suite = self.suite(evaluate_matrix(spec(self.proj, ["test_calc.py"], ["calc.py"], refactors=drop_flag)))
        self.assertEqual(suite["brittle_tests_broken_by_refactor"], {"test_add": ["drop_fast"]})


class SpecShapeTests(TempProject):
    def test_old_and_mixed_shapes_are_rejected(self):
        self.calc_project()
        write(self.proj, "widget.test.ts", "test('x', () => {});\n")
        with self.assertRaisesRegex(ValueError, "per-suite keys"):
            evaluate_matrix({"workdir": str(self.proj), "test_files": ["test_calc.py"], "target_files": ["calc.py"]})
        with self.assertRaisesRegex(ValueError, "not mixed"):
            evaluate_matrix(spec(self.proj, ["test_calc.py", "widget.test.ts"], ["calc.py"]))
        with self.assertRaisesRegex(ValueError, "unknown keys"):
            evaluate_matrix(spec(self.proj, ["test_calc.py"], ["calc.py"], equivalent_mutants={}))
        with self.assertRaisesRegex(ValueError, "'suites'"):
            evaluate_matrix({"workdir": str(self.proj)})

    def test_strict_failures_name_each_failing_gate_and_reject_baseline_patch_without_audit(self):
        self.calc_project(impl="def add(a, b):\n    return 0\n")
        patched = evaluate_matrix(spec(self.proj, ["test_calc.py"], ["calc.py"],
                                       baseline_patch={"file": "calc.py", "content": CALC_IMPL},
                                       planted_mutants={"off": OFF_BY_ONE}))
        self.assertTrue(any("red_evidence is not_checked" in f for f in strict_failures(patched)))
        self.assertTrue(any("contract is not_checked" in f for f in strict_failures(patched)))
        self.assertTrue(any("baseline_patch is only allowed with --audit" in f for f in strict_failures(patched)))
        self.assertEqual(strict_failures(patched, audit=True), [])
        self.calc_project()
        self.assertEqual(strict_failures(evaluate_matrix(spec(self.proj, ["test_calc.py"], ["calc.py"])), audit=True),
                         ["py: no planted mutant was evaluated"])


class SrcLayoutTests(TempProject):
    def test_copy_is_imported_ahead_of_an_editable_install_of_the_original(self):
        write(self.proj, "src/pkg/__init__.py", "")
        write(self.proj, "src/pkg/calc.py", CALC_IMPL)
        write(self.proj, "tests/test_calc.py", "from pkg.calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n")
        venv = self.root / "venv"
        subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(venv)], check=True)
        site = next((venv / "lib").glob("python*/site-packages"))
        current = subprocess.run([sys.executable, "-c", "import sysconfig; print(sysconfig.get_paths()['purelib'])"],
                                 capture_output=True, text=True, check=True).stdout.strip()
        (site / "editable.pth").write_text(f"{self.proj / 'src'}\n{current}\n", encoding="utf-8")
        planted = {"off": {**OFF_BY_ONE, "file": "src/pkg/calc.py", "witness_setup": "from pkg.calc import add"}}
        suite = self.suite(evaluate_matrix(spec(self.proj, ["tests/test_calc.py"], ["src/pkg/calc.py"],
                                                python=str(venv / "bin" / "python"), planted_mutants=planted)))
        self.assertEqual(suite["coverage"]["status"], "verified", suite["coverage"])
        self.assertEqual(suite["mutants"]["off"]["status"], "killed")


class MultiSuiteTests(TempProject):
    def test_contract_and_clause_kills_are_checked_across_suites(self):
        write(self.proj, "backend/calc.py", CALC_IMPL)
        write(self.proj, "backend/test_calc.py", """
            from calc import add

            # contract: C1
            def test_sum():
                assert add(2, 3) == 5
        """)
        write(self.proj, "edge/abs_sum.py", "def combine(a, b):\n    return a + b\n")
        write(self.proj, "edge/test_signs.py", """
            from abs_sum import combine

            # contract: C2
            def test_mixed_sign():
                assert combine(-2, 7) == 5
        """)
        write(self.proj, "contracts/calc-add.md", CALC_CONTRACT)
        report = evaluate_matrix({
            "workdir": str(self.proj), "contract_file": "contracts/calc-add.md",
            "suites": {
                "backend": {"test_files": ["backend/test_calc.py"], "target_files": ["backend/calc.py"],
                            "planted_mutants": {"C1_off": {**OFF_BY_ONE, "file": "backend/calc.py"}}},
                "edge": {"test_files": ["edge/test_signs.py"], "target_files": ["edge/abs_sum.py"],
                         "planted_mutants": {"C2_abs": {**ABS_INPUTS, "file": "edge/abs_sum.py",
                                                        "witness_setup": "from abs_sum import combine", "witness": "combine(-2, 7)"}}},
            },
        })
        self.assertEqual(report["contract"]["status"], "verified", report["contract"]["problems"])
        self.assertEqual(report["contract"]["citations"], {"backend": {"test_sum": ["C1"]}, "edge": {"test_mixed_sign": ["C2"]}})
        self.assertEqual(report["clauses_without_killed_planted_mutant"], [])
        self.assertTrue(is_strict_pass(report, audit=True), strict_failures(report, audit=True))


VITEST_PACKAGES = ("vitest", "@vitest/coverage-v8", "jsdom")


def _shared_vitest_modules() -> Path | None:
    """node_modules with vitest, @vitest/coverage-v8, and jsdom, installed once with pnpm; None when unavailable."""
    cache = Path(tempfile.gettempdir()) / "tdd-probe-vitest-modules"
    if all((cache / "node_modules" / pkg / "package.json").is_file() for pkg in VITEST_PACKAGES):
        return cache / "node_modules"
    if not shutil.which("pnpm"):
        return None
    cache.mkdir(exist_ok=True)
    (cache / "package.json").write_text('{"name": "tdd-probe-vitest", "private": true, "type": "module"}\n', encoding="utf-8")
    proc = subprocess.run(["pnpm", "add", "-D", *VITEST_PACKAGES], cwd=cache, capture_output=True, text=True)
    return cache / "node_modules" if proc.returncode == 0 else None


CLAMP_TS = """
    export function clamp(x: number): number {
      if (x < 0) {
        return 0;
      }
      return x;
    }
"""


class VitestTests(TempProject):
    @classmethod
    def setUpClass(cls):
        cls.modules = _shared_vitest_modules()
        if cls.modules is None:
            raise unittest.SkipTest("pnpm/node unavailable: vitest suite tests need `pnpm add -D vitest @vitest/coverage-v8`")

    def vitest_project(self, tests: str) -> Path:
        write(self.proj, "package.json", '{"name": "app", "private": true, "type": "module"}\n')
        (self.proj / "node_modules").symlink_to(self.modules)
        write(self.proj, "src/clamp.ts", CLAMP_TS)
        write(self.proj, "src/clamp.test.ts", tests)
        return self.proj

    def check(self, shared: dict | None = None, **suite) -> dict:
        return evaluate_matrix({"workdir": str(self.proj), **(shared or {}), "suites": {
            "web": {"test_files": ["src/clamp.test.ts"], "target_files": ["src/clamp.ts"], **suite}}})

    def test_describe_scoped_names_coverage_kills_and_unwitnessed_survivors(self):
        self.vitest_project("""
            import { describe, test, expect } from "vitest";
            import { clamp } from "./clamp";

            describe("clamp", () => {
              test("passes values through", () => { expect(clamp(5)).toBe(5); });
              describe("negatives", () => {
                test("floors at zero", () => { expect(clamp(-3)).toBe(0); });
              });
            });
        """)
        report = self.check(planted_mutants={
            "floor_dropped": {"clause": "floor", "file": "src/clamp.ts", "replace": [["return 0;", "return x;"]]},
            "lte": {"clause": "floor", "file": "src/clamp.ts", "replace": [["x < 0", "x <= 0"]]},
        })
        web = report["suites"]["web"]
        self.assertEqual(web["collection"]["tests"], ["clamp > passes values through", "clamp > negatives > floors at zero"])
        self.assertEqual(web["coverage"]["status"], "verified", web["coverage"])
        self.assertEqual(web["mutants"]["floor_dropped"]["killed_by"], ["clamp > negatives > floors at zero"])
        self.assertEqual(web["mutants"]["lte"]["status"], "survived")
        self.assertIn("not run", web["mutants"]["lte"]["witness"])
        self.assertIn("web: surviving planted mutants: ['lte']", strict_failures(report))

    def test_untaken_branch_and_import_failure(self):
        self.vitest_project("""
            import { test, expect } from "vitest";
            import { clamp } from "./clamp";

            test("passes values through", () => { expect(clamp(5)).toBe(5); });
        """)
        cov = self.check()["suites"]["web"]["coverage"]
        self.assertEqual(cov["status"], "failed")
        self.assertEqual(cov["targets"]["src/clamp.ts"]["missing_lines"], [3])
        self.assertEqual(cov["targets"]["src/clamp.ts"]["missing_branches"], ["L2 if path 0"])
        write(self.proj, "src/clamp.test.ts", 'import { nope } from "./missing";\nimport { test } from "vitest";\ntest("x", () => { nope(); });\n')
        self.assertTrue(self.check()["suites"]["web"]["collection"]["errors"])

    def test_js_citations_are_read_above_each_tasks_reported_location(self):
        self.vitest_project("""
            import { describe, test, expect } from "vitest";
            import { clamp } from "./clamp";

            const row = (n: number) => [n, n];

            describe("positive", () => {
              // contract: C1
              test("keeps value", () => { expect(clamp(5)).toBe(5); });
              // contract: C1
              test.each([
                row(1),
                row(2),
              ])(
                "keeps %i as %i",
                (n, out) => { expect(clamp(n)).toBe(out); },
              );
              // contract: C1
              test("keeps values when subtotal > 100", () => { expect(clamp(101)).toBe(101); });
            });
            describe("negative", () => {
              // contract: C2
              test("floors", () => { expect(clamp(-3)).toBe(0); });
              test("keeps value", () => { expect(clamp(0)).toBe(0); });
            });
        """)
        write(self.proj, "contracts/clamp.md", """
            status: approved

            ## Clauses
            - C1 [request] Non-negative values pass through.
            - C2 [request] Negative values become 0.

            ## Examples
            - E1 (C1) clamp(5) -> 5
            - E2 (C2) clamp(-3) -> 0
        """)
        contract = self.check({"contract_file": "contracts/clamp.md"})["contract"]
        self.assertEqual(contract["citations"]["web"], {
            "positive > keeps value": ["C1"],
            "positive > keeps 1 as 1": ["C1"],
            "positive > keeps 2 as 2": ["C1"],
            "positive > keeps values when subtotal > 100": ["C1"],
            "negative > floors": ["C2"],
        })
        self.assertEqual(contract["uncited_tests"], {"web": ["negative > keeps value"]})
        self.assertEqual(contract["status"], "failed")


class FullStackLayoutTests(TempProject):
    """backend/ and frontend/ each carry their own tooling: backend/.venv + pyproject, frontend/node_modules + vitest.config.ts."""

    @classmethod
    def setUpClass(cls):
        cls.modules = _shared_vitest_modules()
        if cls.modules is None:
            raise unittest.SkipTest("pnpm/node unavailable: needs `pnpm add -D vitest @vitest/coverage-v8 jsdom`")

    def build(self) -> Path:
        backend, frontend = self.proj / "backend", self.proj / "frontend"
        write(backend, "pyproject.toml", """
            [project]
            name = "api"
            version = "0"

            [tool.pytest.ini_options]
            pythonpath = ["."]
            testpaths = ["tests"]
        """)
        write(backend, "app/__init__.py", "")
        write(backend, "app/pricing.py", "def total(subtotal):\n    return subtotal * 0.9 if subtotal >= 100 else subtotal\n")
        write(backend, "tests/test_pricing.py", """
            from app.pricing import total


            # contract: C1
            def test_discount_is_inclusive_at_100():
                assert total(100) == 90
                assert total(99) == 99
        """)
        venv = backend / ".venv"
        subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(venv)], check=True)
        site = next((venv / "lib").glob("python*/site-packages"))
        current = subprocess.run([sys.executable, "-c", "import sysconfig; print(sysconfig.get_paths()['purelib'])"],
                                 capture_output=True, text=True, check=True).stdout.strip()
        (site / "dev-tools.pth").write_text(f"{current}\n", encoding="utf-8")

        write(frontend, "package.json", '{"name": "web", "private": true, "type": "module"}\n')
        (frontend / "node_modules").symlink_to(self.modules)
        write(frontend, "vitest.config.ts", """
            import { fileURLToPath } from "node:url";
            import { defineConfig } from "vitest/config";

            export default defineConfig({
              resolve: { alias: { "@": fileURLToPath(new URL("./src", import.meta.url)) } },
              test: { environment: "jsdom" },
            });
        """)
        write(frontend, "src/format.ts", "export function formatTotal(total: number): string {\n  return `$${total.toFixed(2)}`;\n}\n")
        write(frontend, "src/format.test.ts", """
            import { test, expect } from "vitest";
            import { formatTotal } from "@/format";

            // contract: C2
            test("renders the formatted total into the page", () => {
              const el = document.createElement("span");
              el.textContent = formatTotal(90);
              expect(el.textContent).toBe("$90.00");
            });
        """)
        write(self.proj, "contracts/quote.md", """
            status: approved

            ## Clauses
            - C1 [request] 10% discount when subtotal >= 100 (inclusive).
            - C2 [request] Totals show a dollar sign and two decimals.

            ## Examples
            - E1 (C1) total(100) -> 90
            - E2 (C2) formatTotal(90) -> "$90.00"
        """)
        return venv

    def test_each_suite_runs_from_its_own_package_root_with_its_own_tooling(self):
        venv = self.build()
        report = evaluate_matrix({"workdir": str(self.proj), "contract_file": "contracts/quote.md", "suites": {
            "backend": {"test_files": ["backend/tests/test_pricing.py"], "target_files": ["backend/app/pricing.py"],
                        "planted_mutants": {"C1_exclusive": {
                            "clause": "C1", "file": "backend/app/pricing.py", "replace": [["subtotal >= 100", "subtotal > 100"]],
                            "witness_setup": "from app.pricing import total", "witness": "total(100)"}}},
            "frontend": {"test_files": ["frontend/src/format.test.ts"], "target_files": ["frontend/src/format.ts"],
                         "planted_mutants": {"C2_one_decimal": {
                             "clause": "C2", "file": "frontend/src/format.ts", "replace": [["toFixed(2)", "toFixed(1)"]]}}},
        }})
        backend, frontend = report["suites"]["backend"], report["suites"]["frontend"]
        self.assertEqual((backend["root"], backend["python"]), ("backend", str(venv / "bin" / "python")))
        self.assertEqual(frontend["root"], "frontend")
        self.assertEqual(frontend["baseline_outcomes"], {"renders the formatted total into the page": "pass"})
        self.assertEqual(frontend["coverage"]["status"], "verified", frontend["coverage"])
        self.assertEqual(report["contract"]["citations"], {
            "backend": {"test_discount_is_inclusive_at_100": ["C1"]},
            "frontend": {"renders the formatted total into the page": ["C2"]},
        })
        self.assertTrue(is_strict_pass(report, audit=True), strict_failures(report, audit=True))

    def test_vitest_files_outside_the_package_root_are_a_spec_error(self):
        self.build()
        write(self.proj, "shared/util.ts", "export const x = 1;\n")
        with self.assertRaisesRegex(ValueError, "package.json"):
            evaluate_matrix({"workdir": str(self.proj), "suites": {"frontend": {
                "test_files": ["frontend/src/format.test.ts"], "target_files": ["shared/util.ts"]}}})


if __name__ == "__main__":
    unittest.main()
