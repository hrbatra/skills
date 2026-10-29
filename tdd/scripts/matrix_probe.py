#!/usr/bin/env python3
"""
Test x (planted bug | refactor) matrix for pytest and vitest suites, with red-commit, contract,
coverage, and private-coupling gates.

Usage:
  uv run python matrix_probe.py <spec.json | -> [--strict]

A spec names one or more suites (e.g. a pytest backend and a vitest frontend) that share one
workdir, contract, and red commit. Every run happens in a temporary copy of the workdir; each
suite runs once for its baseline and once per planted bug, each in a single process, and reports
per-test outcomes as JSON.
"""

from __future__ import annotations

import argparse
import ast
import contextlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

SKIP_DIRS = {".git", ".tdd", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", "node_modules"}
SYMLINK_DIRS = {".venv", "venv", "env", "node_modules"}
JS_TS_SUFFIXES = {".ts", ".tsx", ".js", ".jsx", ".mts", ".cts", ".mjs", ".cjs"}
RUNNERS = ("pytest", "vitest")
DEFAULT_TIMEOUT_SECONDS = 60
SUITE_KEYS = {"runner", "python", "test_files", "target_files", "planted_mutants", "refactors", "baseline_patch", "red_tests"}
SHARED_KEYS = {"workdir", "suites", "contract_file", "red_commit", "timeout_seconds"}
# Worst outcome wins when one test name covers several runner items (e.g. parametrized cases).
SEVERITY = {"pass": 0, "skip": 1, "xfail": 2, "not_run": 3, "xpass": 4, "fail": 5, "error": 6, "timeout": 7}
KILL_OUTCOMES = {"fail", "error", "timeout"}


def copy_workspace(src: Path, dst: Path) -> None:
    for item in src.iterdir():
        if item.name in SKIP_DIRS and item.name not in SYMLINK_DIRS:
            continue
        target = dst / item.name
        if item.name in SYMLINK_DIRS and item.is_dir():
            target.symlink_to(item.resolve())
        elif item.is_dir():
            target.mkdir(parents=True, exist_ok=True)
            copy_workspace(item, target)
        elif item.is_file() or item.is_symlink():
            shutil.copy2(item, target, follow_symlinks=False)


# --- static Python checks: assertionless tests, private coupling ------------------------------------


def _node_has_direct_assertion(func_node: ast.AST) -> bool:
    for node in ast.walk(func_node):
        if isinstance(node, ast.Assert):
            return True
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Attribute) and (func.attr.startswith("assert") or func.attr in ("raises", "warns", "fail")):
                return True
            if isinstance(func, ast.Name) and (func.id.startswith("assert") or func.id in ("raises", "fail")):
                return True
    return False


def _has_assertion(func_node: ast.AST, helpers: dict[str, ast.AST], visited: set[str] | None = None) -> bool:
    if _node_has_direct_assertion(func_node):
        return True
    visited = visited or set()
    for node in ast.walk(func_node):
        if isinstance(node, ast.Call):
            callee = node.func.id if isinstance(node.func, ast.Name) else (
                node.func.attr if isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "self" else None
            )
            if callee and callee not in visited and callee in helpers:
                visited.add(callee)
                if _has_assertion(helpers[callee], helpers, visited):
                    return True
    return False


def _function_at(tree: ast.Module, line: int) -> tuple[ast.AST, dict[str, ast.AST]] | None:
    """The function whose first line (first decorator, else `def`) is 1-based `line`, with the helpers it can call."""
    funcs = (ast.FunctionDef, ast.AsyncFunctionDef)
    top = {n.name: n for n in tree.body if isinstance(n, funcs)}
    scopes = [(tree.body, top)]
    scopes.extend((n.body, {**top, **{c.name: c for c in n.body if isinstance(c, funcs)}}) for n in tree.body if isinstance(n, ast.ClassDef))
    for body, helpers in scopes:
        for node in body:
            if isinstance(node, funcs) and min([d.lineno for d in node.decorator_list] + [node.lineno]) == line:
                return node, helpers
    return None


def assertionless_python_tests(workdir: Path, locations: dict[str, list[tuple[str, int]]]) -> list[str]:
    """Collected tests whose function, found at the line pytest reports for it, contains no assertion."""
    trees: dict[str, ast.Module | None] = {}
    found: list[str] = []
    for name, locs in locations.items():
        for rel, line0 in locs:
            if rel not in trees:
                path = workdir / rel
                trees[rel] = ast.parse(path.read_text(encoding="utf-8"), filename=rel) if path.is_file() else None
            tree = trees[rel]
            hit = _function_at(tree, line0 + 1) if tree else None
            if hit and not _has_assertion(*hit):
                found.append(name)
                break
    return found


def _is_private(name: str) -> bool:
    return name.startswith("_") and not (name.startswith("__") and name.endswith("__"))


def _import_root(root: Path, rel: Path) -> Path:
    """Directory a file is imported from: the parent of its outermost package (e.g. `src` for src/pkg/mod.py)."""
    directory = (root / rel).parent
    while directory != root and (directory / "__init__.py").is_file():
        directory = directory.parent
    return directory


def module_name(root: Path, rel: Path) -> str:
    return ".".join((root / rel).relative_to(_import_root(root, rel)).with_suffix("").parts)


def private_coupling(workdir: Path, test_rels: list[Path], target_rels: list[Path]) -> dict[str, list[str]]:
    """Per test file: references to private (`_name`) attributes of target modules, via imports,
    attribute access on an imported target module, or patch targets such as `mock.patch("pkg.mod._x")`."""
    targets = {module_name(workdir, rel) for rel in target_rels if rel.suffix == ".py"}
    found: dict[str, list[str]] = {}
    for rel in test_rels:
        tree = ast.parse((workdir / rel).read_text(encoding="utf-8"), filename=str(rel))
        aliases: dict[str, str] = {}
        refs: list[str] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name in targets:
                        aliases[alias.asname or alias.name.split(".")[0]] = alias.name if alias.asname else alias.name.split(".")[0]
            elif isinstance(node, ast.ImportFrom) and node.module:
                for alias in node.names:
                    if node.module in targets and _is_private(alias.name):
                        refs.append(f"{node.module}.{alias.name}")
                    if f"{node.module}.{alias.name}" in targets:
                        aliases[alias.asname or alias.name] = f"{node.module}.{alias.name}"
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and _is_private(node.attr):
                dotted = _dotted(node.value, aliases)
                if dotted in targets:
                    refs.append(f"{dotted}.{node.attr}")
            elif isinstance(node, ast.Call) and node.args:
                first = node.args[0]
                if isinstance(first, ast.Constant) and isinstance(first.value, str):
                    owner, _, attr = first.value.rpartition(".")
                    if owner in targets and _is_private(attr):
                        refs.append(first.value)
                elif len(node.args) > 1 and isinstance(node.args[1], ast.Constant) and isinstance(node.args[1].value, str):
                    dotted = _dotted(first, aliases)
                    if dotted in targets and _is_private(node.args[1].value):
                        refs.append(f"{dotted}.{node.args[1].value}")
        if refs:
            found[str(rel)] = sorted(set(refs))
    return found


def _dotted(node: ast.AST, aliases: dict[str, str]) -> str | None:
    if isinstance(node, ast.Name):
        return aliases.get(node.id)
    if isinstance(node, ast.Attribute):
        base = _dotted(node.value, aliases)
        return f"{base}.{node.attr}" if base else None
    return None


# --- contract file: approved clauses + examples, cited by every test ---------------------------------

_CLAUSE_LINE = re.compile(r"^- (C\d+) \[(request|confirmed|inferred)\] \S")
_EXAMPLE_LINE = re.compile(r"^- (E\d+) \((C\d+(?:, *C\d+)*)\) \S")
_SECTION_LINE = re.compile(r"^## +(.+?)\s*$")
_STATUS_LINE = re.compile(r"^status:\s*(\S+)\s*$")
_CITATION_MARKERS = {"#": re.compile(r"^#\s*contract:\s*(.*?)\s*$"), "//": re.compile(r"^//\s*contract:\s*(.*?)\s*$")}


def parse_contract(text: str) -> dict[str, Any]:
    """Parse the contract grammar: `status:` header, `## Clauses`, `## Examples`, optional `## Open questions`."""
    status: str | None = None
    section: str | None = None
    seen_sections: set[str] = set()
    clauses: dict[str, str] = {}
    examples: dict[str, list[str]] = {}
    open_questions: list[str] = []
    errors: list[str] = []
    example_lines: list[tuple[int, str, list[str]]] = []
    for lineno, raw in enumerate(text.splitlines(), 1):
        line = raw.rstrip()
        heading = _SECTION_LINE.match(line)
        if heading:
            section = heading.group(1).lower()
            seen_sections.add(section)
            continue
        if section is None:
            m = _STATUS_LINE.match(line)
            if m:
                status = m.group(1)
            continue
        if not line.startswith("- "):
            continue  # prose and indented continuation lines
        if section == "clauses":
            m = _CLAUSE_LINE.match(line)
            if not m:
                errors.append(f"line {lineno}: clause must look like '- C1 [request|confirmed|inferred] text': {line!r}")
            elif m.group(1) in clauses:
                errors.append(f"line {lineno}: duplicate clause id {m.group(1)}")
            else:
                clauses[m.group(1)] = m.group(2)
        elif section == "examples":
            m = _EXAMPLE_LINE.match(line)
            if not m:
                errors.append(f"line {lineno}: example must look like '- E1 (C1, C2) input -> expected': {line!r}")
                continue
            cited = [c.strip() for c in m.group(2).split(",")]
            example_lines.append((lineno, m.group(1), cited))
            if m.group(1) in examples:
                errors.append(f"line {lineno}: duplicate example id {m.group(1)}")
            else:
                examples[m.group(1)] = cited
        elif section == "open questions":
            open_questions.append(line[2:].strip())
    if status is None:
        errors.append("missing 'status:' line before the first section")
    for required in ("clauses", "examples"):
        if required not in seen_sections:
            errors.append(f"missing '## {required.capitalize()}' section")
    for lineno, eid, cited in example_lines:
        unknown = [c for c in cited if c not in clauses]
        if unknown:
            errors.append(f"line {lineno}: example {eid} cites unknown clauses {unknown}")
    return {"status": status, "clauses": clauses, "examples": examples, "open_questions": open_questions, "errors": errors}


def _comment_block_ids(lines: list[str], start: int, prefix: str) -> list[str]:
    """Clause ids from `contract:` markers in the comment lines directly above 0-based line `start`.
    For JS/TS (`//`), if `start` is the inner title line of a multiline `test.each(...)(\n  "title",` call,
    walk up to the enclosing `test`/`it` call line first."""
    ids = _upward_comments(lines, start, prefix)
    if not ids and prefix == "//":
        j = start - 1
        while j >= 0 and start - j <= 20:
            stripped = lines[j].strip()
            if not stripped or stripped.endswith((";", ");", "});")):
                break
            if stripped.startswith(("test(", "test.", "it(", "it.")):
                return _upward_comments(lines, j, prefix)
            j -= 1
    return ids


def _upward_comments(lines: list[str], start: int, prefix: str) -> list[str]:
    ids: list[str] = []
    i = start - 1
    while i >= 0 and lines[i].strip().startswith(prefix):
        m = _CITATION_MARKERS[prefix].match(lines[i].strip())
        if m:
            ids = [x.strip() for x in m.group(1).split(",") if x.strip()] + ids
        i -= 1
    return ids


def citations_at(workdir: Path, locations: dict[str, list[tuple[str, int]]]) -> dict[str, list[str]]:
    """Clause ids from the `# contract:` / `// contract:` comment lines directly above each test's source
    location as reported by its runner (first decorator or `def` for pytest, the `test(` call for vitest)."""
    lines: dict[str, list[str]] = {}
    cited: dict[str, list[str]] = {}
    for name, locs in locations.items():
        ids: list[str] = []
        for rel, line0 in locs:
            if rel not in lines:
                path = workdir / rel
                lines[rel] = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
            prefix = "//" if Path(rel).suffix in JS_TS_SUFFIXES else "#"
            ids.extend(i for i in _comment_block_ids(lines[rel], line0, prefix) if i not in ids)
        if ids:
            cited[name] = ids
    return cited


def contract_rel_path(spec: dict[str, Any], workdir: Path) -> Path | None:
    if "contract_file" not in spec:
        return None
    rel = Path(spec["contract_file"])
    if rel.is_absolute() or ".." in rel.parts or not (workdir / rel).is_file():
        raise ValueError(f"contract_file must be a relative path to an existing file inside workdir: {rel}")
    return rel


def check_contract(contract_rel: Path | None, workdir: Path, suites: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """`suites`: {name: {"collected": [test], "citations": {test: [clause]}}}. Checked across every suite."""
    if contract_rel is None:
        return {"status": "not_checked", "reason": "no contract_file in spec; tests were not traced to clauses"}
    parsed = parse_contract((workdir / contract_rel).read_text(encoding="utf-8"))
    clauses = parsed["clauses"]
    citations: dict[str, dict[str, list[str]]] = {}
    uncited: dict[str, list[str]] = {}
    unknown: dict[str, dict[str, list[str]]] = {}
    for name, suite in suites.items():
        cited = {t: ids for t, ids in suite["citations"].items() if t in suite["collected"]}
        citations[name] = cited
        if missing := [t for t in suite["collected"] if t not in cited]:
            uncited[name] = missing
        if bad := {t: [c for c in ids if c not in clauses] for t, ids in cited.items() if any(c not in clauses for c in ids)}:
            unknown[name] = bad
    cited_ids = {c for suite in citations.values() for ids in suite.values() for c in ids}
    with_examples = {c for cited in parsed["examples"].values() for c in cited}
    inferred = [c for c, source in clauses.items() if source == "inferred"]
    without_examples = [c for c in clauses if c not in with_examples]
    uncovered = [c for c in clauses if c not in cited_ids]

    problems: list[str] = []
    if parsed["errors"]:
        problems.append(f"contract format errors: {parsed['errors']}")
    if parsed["status"] != "approved":
        problems.append(f"contract status is {parsed['status']!r}; set 'status: approved' once open questions are resolved")
    if not clauses:
        problems.append("contract has no clauses")
    if without_examples:
        problems.append(f"clauses without an example pinning the expected value: {without_examples}")
    if parsed["open_questions"]:
        problems.append(f"open questions must be resolved into clauses first: {parsed['open_questions']}")
    if unknown:
        problems.append(f"tests cite clause ids the contract does not define: {unknown}")
    if uncited:
        problems.append(f"tests citing no clause (add '# contract: C1' or '// contract: C1' directly above the test): {uncited}")
    if uncovered:
        problems.append(f"clauses no test cites: {uncovered}")

    return {
        "status": "failed" if problems else "verified",
        "file": str(contract_rel),
        "approval": parsed["status"],
        "clauses": clauses,
        "examples": parsed["examples"],
        "open_questions": parsed["open_questions"],
        "inferred_clauses": inferred,
        "clauses_without_examples": without_examples,
        "citations": citations,
        "uncited_tests": uncited,
        "uncovered_clauses": uncovered,
        "unknown_citations": unknown,
        "errors": parsed["errors"],
        "problems": problems,
    }


# --- variants: staged, confined, rolled back -----------------------------------------------------------


def _apply_replacements(text: str, replacements: list[list[str]], rel: Path, allow_multi: bool) -> str:
    for old, new in replacements:
        if old == new:
            raise ValueError(f"No-op replacement in {rel}: {old!r}")
        count = text.count(old)
        if count == 0:
            raise ValueError(f"Pattern not found in {rel}: {old!r}")
        if count > 1 and not allow_multi:
            raise ValueError(f"Ambiguous pattern matches {count} times in {rel} (provide more context or set 'replace_all': true): {old!r}")
        text = text.replace(old, new) if allow_multi else text.replace(old, new, 1)
    return text


def _normalize_variant(variant_spec: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Accept {"file", "replace"|"content"} for one file and {rel: content|{"replace": ...}} for several."""
    if "file" in variant_spec and ("replace" in variant_spec or "content" in variant_spec):
        if "content" in variant_spec:
            return {str(variant_spec["file"]): {"content": variant_spec["content"]}}
        return {str(variant_spec["file"]): {"replace": variant_spec["replace"], "replace_all": bool(variant_spec.get("replace_all"))}}
    out: dict[str, dict[str, Any]] = {}
    for rel_str, val in variant_spec.items():
        if isinstance(val, str):
            out[rel_str] = {"content": val}
        elif isinstance(val, dict) and "replace" in val:
            out[rel_str] = {"replace": val["replace"], "replace_all": bool(val.get("replace_all"))}
        else:
            raise ValueError(f"Invalid variant entry for {rel_str}")
    return out


def check_confined(rel_str: str, tmp_dir: Path, allowed: set[Path], forbidden: set[Path]) -> Path:
    """Reject any variant path that is absolute, traverses upward, resolves outside the copy,
    names a test file, or falls outside the suite's target_files."""
    rel = Path(rel_str)
    if rel.is_absolute() or ".." in rel.parts:
        raise ValueError(f"Variant path must be relative and inside workdir (no absolute paths or '..'): {rel_str!r}")
    resolved = (tmp_dir / rel).resolve()
    if not resolved.is_relative_to(tmp_dir.resolve()):
        raise ValueError(f"Variant path resolves outside the audited copy (symlinked directory?): {rel_str!r}")
    if resolved in forbidden:
        raise ValueError(f"Variants may not modify test files (only production code is mutable): {rel_str!r}")
    if resolved not in allowed:
        raise ValueError(f"Variant path is not in this suite's target_files: {rel_str!r}")
    return rel


def apply_variant(base_dir: Path, tmp_dir: Path, variant_spec: dict[str, Any], allowed: set[Path], forbidden: set[Path]) -> list[Path]:
    """Stage and validate every file change (confinement, pattern match, Python syntax) before writing,
    so an invalid variant never leaves partial writes in the shared copy."""
    staged: list[tuple[Path, str]] = []
    for rel_str, entry in _normalize_variant(variant_spec).items():
        rel = check_confined(rel_str, tmp_dir, allowed, forbidden)
        src_file = base_dir / rel
        if not src_file.is_file():
            raise ValueError(f"Variant target does not exist: {rel}")
        orig_text = src_file.read_text(encoding="utf-8")
        text = entry["content"] if "content" in entry else _apply_replacements(orig_text, entry["replace"], rel, entry["replace_all"])
        if text == orig_text:
            raise ValueError(f"Variant produced identical file content for {rel}")
        if rel.suffix == ".py":
            ast.parse(text, filename=str(rel))
        staged.append((rel, text))
    written: list[Path] = []
    try:
        for rel, text in staged:
            (tmp_dir / rel).write_text(text, encoding="utf-8")
            written.append(rel)
    except Exception:
        restore_files(base_dir, tmp_dir, written)
        raise
    return written


def restore_files(base_dir: Path, tmp_dir: Path, modified: list[Path]) -> None:
    for rel in modified:
        src, dst = base_dir / rel, tmp_dir / rel
        if src.resolve() != dst.resolve():
            shutil.copy2(src, dst)


def _variant_signature(tmp_dir: Path, modified: list[Path]) -> tuple[tuple[str, str], ...]:
    return tuple(
        (str(rel), ast.unparse(ast.parse((tmp_dir / rel).read_text(encoding="utf-8"))) if rel.suffix == ".py"
         else (tmp_dir / rel).read_text(encoding="utf-8"))
        for rel in sorted(modified)
    )


# --- processes ------------------------------------------------------------------------------------------


def run_command(cmd: list[str], cwd: Path, env: dict[str, str], timeout: float) -> tuple[int, str, bool]:
    proc = subprocess.Popen(cmd, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            start_new_session=(os.name == "posix"))
    try:
        out, err = proc.communicate(timeout=timeout)
        return proc.returncode, (out + "\n" + err).strip(), False
    except subprocess.TimeoutExpired:
        if os.name == "posix":
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
        out, err = proc.communicate()
        return -9, (out + "\n" + err).strip(), True


def _subprocess_env(tmp_dir: Path, test_rels: list[Path], target_rels: list[Path], extra_paths: list[Path]) -> dict[str, str]:
    """PYTHONPATH puts the copy's import roots ahead of site-packages, so an editable install of the
    original project cannot shadow the copy the probe mutates. A fixed hash seed keeps set and dict
    reprs comparable between the processes that evaluate a witness."""
    paths = [str(tmp_dir)]
    paths.extend(str(_import_root(tmp_dir, rel)) for rel in target_rels if rel.suffix == ".py")
    paths.extend(str((tmp_dir / rel).parent) for rel in test_rels)
    paths.extend(str(p) for p in extra_paths)
    return {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONHASHSEED": "0",
            "PYTHONPATH": os.pathsep.join(dict.fromkeys(paths))}


def _first_line(output: str) -> str:
    lines = [ln for ln in output.splitlines() if ln.strip()]
    return lines[0] if lines else ""


def _last_line(output: str) -> str:
    lines = [ln for ln in output.splitlines() if ln.strip()]
    return lines[-1] if lines else ""


# --- runners: one process per run, per-test outcomes as JSON ------------------------------------------

PYTEST_PLUGIN = r'''
import json, os

import pytest

_OUT = os.environ["TDD_OUTCOMES"]


def _emit(record):
    with open(_OUT, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record) + "\n")


def pytest_collectreport(report):
    if report.failed:
        _emit({"kind": "collect_error", "nodeid": report.nodeid, "detail": str(report.longrepr)[-2000:]})


def pytest_internalerror(excrepr):
    _emit({"kind": "collect_error", "nodeid": "<pytest>", "detail": str(excrepr)[-2000:]})


def pytest_collection_finish(session):
    root = session.config.rootpath
    items = []
    for item in session.items:
        classes = [node.name for node in item.listchain() if isinstance(node, pytest.Class)]
        def_file, def_line, _ = item.location
        module = item.path.relative_to(root).as_posix() if item.path.is_relative_to(root) else str(item.path)
        items.append({"nodeid": item.nodeid, "module": module, "def_file": def_file, "def_line": def_line,
                      "name": ".".join([*classes, getattr(item, "originalname", None) or item.name])})
    _emit({"kind": "collected", "items": items})


def pytest_runtest_logstart(nodeid, location):
    _emit({"kind": "start", "nodeid": nodeid})


def pytest_runtest_logreport(report):
    _emit({"kind": "report", "nodeid": report.nodeid, "when": report.when, "outcome": report.outcome,
           "wasxfail": hasattr(report, "wasxfail"), "detail": str(report.longrepr)[-2000:] if report.failed else ""})


def pytest_sessionfinish(session, exitstatus):
    _emit({"kind": "finish", "exitstatus": int(exitstatus)})
'''


def _worst(cells: list[dict[str, str]]) -> dict[str, str]:
    return max(cells, key=lambda c: SEVERITY[c["outcome"]])


def _pytest_cell(records: list[dict[str, Any]], started: bool, timed_out: bool) -> dict[str, str]:
    by_phase = {r["when"]: r for r in records}
    setup, call, teardown = by_phase.get("setup"), by_phase.get("call"), by_phase.get("teardown")
    if setup is None:
        return {"outcome": "timeout" if started and timed_out else "error" if started else "not_run", "phase": "setup", "detail": ""}
    if setup["outcome"] == "failed":
        return {"outcome": "error", "phase": "setup", "detail": setup["detail"]}
    if setup["outcome"] == "skipped":
        return {"outcome": "xfail" if setup["wasxfail"] else "skip", "phase": "setup", "detail": ""}
    if call is None:
        return {"outcome": "timeout" if timed_out else "error", "phase": "call", "detail": ""}
    if call["outcome"] == "failed":
        return {"outcome": "xpass" if call["wasxfail"] else "fail", "phase": "call", "detail": call["detail"]}
    if call["outcome"] == "skipped":
        return {"outcome": "xfail" if call["wasxfail"] else "skip", "phase": "call", "detail": ""}
    if call["wasxfail"]:
        return {"outcome": "xpass", "phase": "call", "detail": ""}
    if teardown is None or teardown["outcome"] == "failed":
        return {"outcome": "timeout" if timed_out and teardown is None else "error", "phase": "teardown",
                "detail": teardown["detail"] if teardown else "missing teardown report"}
    return {"outcome": "pass", "phase": "call", "detail": ""}


def _workdir_rel(root: Path, path_from_root: str) -> str:
    return Path(os.path.normpath(root / path_from_root)).as_posix()


def run_pytest(
    python_exe: str, tmp_dir: Path, root: Path, env: dict[str, str], work: Path, test_rels: list[Path],
    selectors: list[str], timeout: float, coverage_args: list[str] | None = None,
) -> dict[str, Any]:
    """Run pytest once from the suite root `root` (workdir-relative), with selectors relative to it.
    Returns {"cells": {name: cell}, "items": {name: [nodeid]}, "locations": {name: [(file, 0-based line)]},
    "incomplete": [name], "collection_errors", "timed_out", "detail"}; names and locations are workdir-relative."""
    outcomes = work / "outcomes.jsonl"
    outcomes.unlink(missing_ok=True)
    cmd = [python_exe, "-B", "-m", *(coverage_args or []), "pytest", "-p", "_tdd_outcomes", "-p", "no:cacheprovider",
           "-q", f"--rootdir={tmp_dir / root}", *selectors]
    rc, out, timed_out = run_command(cmd, tmp_dir / root, {**env, "TDD_OUTCOMES": str(outcomes)}, timeout)
    records = [json.loads(ln) for ln in outcomes.read_text(encoding="utf-8").splitlines()] if outcomes.is_file() else []
    collected = next((r["items"] for r in records if r["kind"] == "collected"), [])
    errors = [f"{r['nodeid']}: {_last_line(r['detail'])}" for r in records if r["kind"] == "collect_error"]
    finished = any(r["kind"] == "finish" for r in records)
    if not records:
        errors.append(f"pytest produced no results (exit {rc}): {_last_line(out)}")
    elif not timed_out and not finished:
        errors.append(f"pytest terminated before session finish (exit {rc}): {_last_line(out)}")
    started = {r["nodeid"] for r in records if r["kind"] == "start"}
    reports: dict[str, list[dict[str, Any]]] = {}
    for r in records:
        if r["kind"] == "report":
            reports.setdefault(r["nodeid"], []).append(r)
    multi = len(test_rels) > 1
    items: dict[str, list[str]] = {}
    locations: dict[str, list[tuple[str, int]]] = {}
    per_item: dict[str, list[dict[str, str]]] = {}
    for item in collected:
        name = f"{_workdir_rel(root, item['module'])}::{item['name']}" if multi else item["name"]
        items.setdefault(name, []).append(item["nodeid"])
        location = (_workdir_rel(root, item["def_file"]), item["def_line"])
        if location not in locations.get(name, []):
            locations.setdefault(name, []).append(location)
        per_item.setdefault(name, []).append(_pytest_cell(reports.get(item["nodeid"], []), item["nodeid"] in started, timed_out))
    if "--collect-only" not in selectors and not timed_out and not errors:
        all_cells = [c for cells in per_item.values() for c in cells]
        if rc not in (0, 1):
            errors.append(f"pytest exited with code {rc}: {_last_line(out)}")
        elif rc == 1 and all(c["outcome"] in ("pass", "skip", "xfail") for c in all_cells):
            errors.append(f"pytest exited with code 1 despite no failing test records: {_last_line(out)}")
    incomplete = [n for n, c in per_item.items() if any(x["outcome"] == "not_run" for x in c)]
    return {"cells": {n: _worst(c) for n, c in per_item.items()}, "items": items, "locations": locations,
            "incomplete": incomplete, "collection_errors": errors, "timed_out": timed_out, "detail": _last_line(out)}


VITEST_STATUS = {"passed": "pass", "failed": "fail", "skipped": "skip", "pending": "skip", "todo": "skip"}


def vitest_command(package_dir: Path) -> list[str]:
    local = package_dir / "node_modules" / ".bin" / "vitest"
    return [str(local)] if local.exists() else ["npx", "vitest"]


def run_vitest(
    tmp_dir: Path, root: Path, env: dict[str, str], work: Path, test_rels: list[Path], selectors: list[str], timeout: float,
    coverage_targets: list[Path] | None = None,
) -> dict[str, Any]:
    """Run vitest once from its package root `root` (where package.json and vitest.config live), with selectors
    relative to it. Same result shape as run_pytest, plus "coverage_map"; names stay workdir-relative."""
    base = tmp_dir / root
    report = work / "vitest.json"
    report.unlink(missing_ok=True)
    cov_flags = ["--coverage.enabled=true", "--coverage.provider=v8", "--coverage.reporter=json",
                 *(f"--coverage.include={t.relative_to(root).as_posix()}" for t in coverage_targets)] if coverage_targets else []
    cmd = [*vitest_command(base), "run", "--reporter=json", f"--outputFile={report}", "--includeTaskLocation", *cov_flags, *selectors]
    rc, out, timed_out = run_command(cmd, base, {**env, "CI": "1"}, timeout)
    if not report.is_file():
        reason = "timed out" if timed_out else f"exit {rc}"
        return {"cells": {}, "items": {}, "locations": {}, "collection_errors": [f"vitest produced no report ({reason}): {_last_line(out)}"],
                "timed_out": timed_out, "detail": _last_line(out), "coverage_map": None}
    data = json.loads(report.read_text(encoding="utf-8"))
    multi = len(test_rels) > 1
    cells: dict[str, dict[str, str]] = {}
    items: dict[str, list[str]] = {}
    locations: dict[str, list[tuple[str, int]]] = {}
    errors: list[str] = []
    for file_result in data.get("testResults", []):
        rel = Path(os.path.relpath(file_result["name"], tmp_dir)).as_posix()
        if file_result.get("status") == "failed" and not file_result.get("assertionResults"):
            errors.append(f"{rel}: {_last_line(file_result.get('message', ''))}")
        for a in file_result.get("assertionResults", []):
            name = (f"{rel}::" if multi else "") + " > ".join([*a.get("ancestorTitles", []), a["title"]])
            cell = {"outcome": VITEST_STATUS.get(a["status"], "error"), "phase": "call",
                    "detail": "\n".join(a.get("failureMessages") or [])[-2000:]}
            cells[name] = _worst([cells[name], cell]) if name in cells else cell
            items.setdefault(name, []).append(Path(os.path.relpath(file_result["name"], base)).as_posix())
            if a.get("location"):
                locations.setdefault(name, []).append((rel, a["location"]["line"] - 1))
    return {"cells": cells, "items": items, "locations": locations, "collection_errors": errors, "timed_out": timed_out,
            "detail": _last_line(out), "coverage_map": data.get("coverageMap")}


def test_file_selectors(suite: dict[str, Any]) -> list[str]:
    """The suite's test files as paths relative to the suite root, where its runner is started."""
    return [r.relative_to(suite["root"]).as_posix() for r in suite["test_rels"]]


def collected_count(suite: dict[str, Any], tmp_dir: Path, env: dict[str, str], work: Path, timeout: float) -> int:
    """Number of tests the runner collects (sizes per-run time budgets): `pytest --collect-only` or `vitest list`."""
    files = test_file_selectors(suite)
    if suite["runner"] == "pytest":
        run = run_pytest(suite["python"], tmp_dir, suite["root"], env, work, suite["test_rels"], ["--collect-only", *files], timeout)
        return max(1, sum(len(nodeids) for nodeids in run["items"].values()))
    listing = work / "vitest-list.json"
    listing.unlink(missing_ok=True)
    base = tmp_dir / suite["root"]
    run_command([*vitest_command(base), "list", f"--json={listing}", *files], base, {**env, "CI": "1"}, timeout)
    return max(1, len(json.loads(listing.read_text(encoding="utf-8")))) if listing.is_file() else 1


def run_suite(suite: dict[str, Any], tmp_dir: Path, env: dict[str, str], work: Path, selectors: list[str],
              timeout: float, measure_coverage: bool = False) -> dict[str, Any]:
    if suite["runner"] == "pytest":
        cov = coverage_run_args(work, tmp_dir, suite["py_targets"]) if measure_coverage else None
        return run_pytest(suite["python"], tmp_dir, suite["root"], env, work, suite["test_rels"], selectors, timeout, cov)
    return run_vitest(tmp_dir, suite["root"], env, work, suite["test_rels"], selectors, timeout,
                      suite["target_rels"] if measure_coverage else None)


def selectors_for(suite: dict[str, Any], run: dict[str, Any], names: list[str]) -> list[str]:
    """Runner selectors for the given test names: pytest node ids, or vitest test files (relative to the suite root)."""
    picked = [item for n in names for item in run["items"].get(n, [])]
    return list(dict.fromkeys(picked)) if picked else test_file_selectors(suite)


# --- structural coverage: the baseline run must execute every line and branch of target_files ----------

COVERAGE_REPORT_SCRIPT = r"""
import json, os, sys
import coverage
data_file, rc_file, out_file, *targets = sys.argv[1:]
cov = coverage.Coverage(data_file=data_file, config_file=rc_file)
cov.load()
measured = {os.path.realpath(p) for p in cov.get_data().measured_files()}
result = {}
for target in targets:
    if os.path.realpath(target) in measured:
        cov.json_report(morfs=[target], outfile=out_file)
        with open(out_file) as fh:
            info = next(iter(json.load(fh)["files"].values()))
        result[target] = {"imported": True, "missing_lines": info["missing_lines"],
                          "missing_branches": info.get("missing_branches", []), "excluded_lines": info["excluded_lines"]}
    else:
        _, statements, excluded, missing, _ = cov.analysis2(target)
        result[target] = {"imported": False, "missing_lines": sorted(missing), "missing_branches": [],
                          "excluded_lines": sorted(excluded)}
print(json.dumps(result))
"""


def python_module_available(python_exe: str, module: str) -> bool:
    return subprocess.run([python_exe, "-B", "-c", f"import {module}"], capture_output=True).returncode == 0


def coverage_run_args(work: Path, tmp_dir: Path, py_targets: list[Path]) -> list[str]:
    """`-m coverage run` arguments; an empty rcfile keeps the gate independent of the project's coverage config."""
    (work / "empty.rc").write_text("", encoding="utf-8")
    include = ",".join(str(tmp_dir / t) for t in py_targets)
    return ["coverage", "run", "--branch", f"--rcfile={work / 'empty.rc'}", f"--data-file={work / 'data'}",
            f"--include={include}", "-m"]


def _arc_label(arc: list[int]) -> str:
    return f"L{arc[0]}->" + ("exit" if arc[1] < 0 else f"L{arc[1]}")


def python_coverage(python_exe: str, work: Path, tmp_dir: Path, env: dict[str, str], py_targets: list[Path],
                    timeout: float) -> tuple[dict[str, dict[str, Any]], list[str], str | None]:
    cmd = [python_exe, "-B", "-c", COVERAGE_REPORT_SCRIPT, str(work / "data"), str(work / "empty.rc"),
           str(work / "report.json"), *(str(tmp_dir / t) for t in py_targets)]
    rc, out, timed_out = run_command(cmd, tmp_dir, env, timeout)
    try:
        raw = json.loads(_last_line(out))
    except (json.JSONDecodeError, ValueError):
        return {}, [], f"coverage report failed (exit {rc}{', timed out' if timed_out else ''}): {_last_line(out)}"
    targets: dict[str, dict[str, Any]] = {}
    never_imported: list[str] = []
    for rel in py_targets:
        info = raw[str(tmp_dir / rel)]
        if not info["imported"]:
            never_imported.append(str(rel))
        targets[str(rel)] = {"missing_lines": info["missing_lines"],
                             "missing_branches": [_arc_label(a) for a in info["missing_branches"]],
                             "excluded_lines": info["excluded_lines"]}
    return targets, never_imported, None


def vitest_coverage(coverage_map: dict[str, Any], tmp_dir: Path, targets: list[Path]) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """Missing statement lines and untaken branch paths from vitest's istanbul-format coverage map."""
    by_rel = {Path(os.path.relpath(path, tmp_dir)).as_posix(): data for path, data in coverage_map.items()}
    result: dict[str, dict[str, Any]] = {}
    never_imported: list[str] = []
    for rel in targets:
        data = by_rel.get(rel.as_posix())
        if data is None or not any(data["s"].values()):
            never_imported.append(str(rel))
        if data is None:
            result[str(rel)] = {"missing_lines": [], "missing_branches": [], "excluded_lines": []}
            continue
        missing_lines = sorted({data["statementMap"][sid]["start"]["line"] for sid, count in data["s"].items() if count == 0})
        missing_branches = [
            f"L{data['branchMap'][bid].get('line', data['branchMap'][bid]['loc']['start']['line'])} "
            f"{data['branchMap'][bid]['type']} path {i}"
            for bid, counts in data["b"].items() for i, count in enumerate(counts) if count == 0
        ]
        result[str(rel)] = {"missing_lines": missing_lines, "missing_branches": missing_branches, "excluded_lines": []}
    return result, never_imported


def coverage_report(suite: dict[str, Any], baseline: dict[str, Any], work: Path, tmp_dir: Path, env: dict[str, str],
                    timeout: float) -> dict[str, Any]:
    base: dict[str, Any] = {"not_measurable": [str(t) for t in suite["target_rels"] if t not in suite["measurable"]]}
    if not suite["measurable"]:
        return {"status": "not_supported", "reason": f"no {suite['runner']}-measurable files among target_files", **base}
    if not suite["coverage_available"]:
        hint = "uv add --dev coverage" if suite["runner"] == "pytest" else "pnpm add -D @vitest/coverage-v8 (or npm/yarn)"
        return {"status": "unavailable", "reason": f"coverage tooling is not installed for {suite['runner']} ({hint})", **base}
    if baseline["collection_errors"] or not baseline["cells"]:
        return {"status": "not_run", "reason": "the baseline run did not collect tests", **base}
    if suite["runner"] == "pytest":
        targets, never_imported, error = python_coverage(suite["python"], work, tmp_dir, env, suite["measurable"], timeout)
        if error:
            return {"status": "unavailable", "reason": error, **base}
    else:
        if not baseline.get("coverage_map"):
            return {"status": "unavailable", "reason": "vitest reported no coverage map", **base}
        targets, never_imported = vitest_coverage(baseline["coverage_map"], tmp_dir, suite["measurable"])
    problems = [
        f"{rel}: never imported from the probe's copy during the baseline run; the tests either do not use it "
        "or import an installed copy of the original instead" if rel in never_imported
        else f"{rel}: missing lines {info['missing_lines']}, missing branches {info['missing_branches']}"
        for rel, info in targets.items()
        if rel in never_imported or info["missing_lines"] or info["missing_branches"]
    ]
    return {"status": "failed" if problems else "verified", "targets": targets, "never_imported": never_imported,
            "problems": problems, **base}


# --- red-commit evidence: tests failed before the implementation existed and are frozen since ------------


def _git(workdir: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(["git", "-C", str(workdir), *args], capture_output=True)


def _git_paths(workdir: Path, *args: str) -> list[Path]:
    proc = _git(workdir, args[0], "-z", *args[1:])
    if proc.returncode != 0:
        raise ValueError(f"git {' '.join(args)} failed: {proc.stderr.decode(errors='replace').strip()}")
    paths = [Path(p) for p in proc.stdout.decode().split("\0") if p]
    # Same scope as copy_workspace: caches, VCS metadata, envs, and .tdd worktrees are not part of the experiment.
    return [p for p in paths if not (set(p.parts) & (SKIP_DIRS | SYMLINK_DIRS))]


def resolve_red_commit(workdir: Path, rev: str) -> str:
    if _git(workdir, "rev-parse", "--is-inside-work-tree").returncode != 0:
        raise ValueError(f"red_commit requires workdir to be inside a git work tree: {workdir}")
    proc = _git(workdir, "rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}")
    if proc.returncode != 0:
        raise ValueError(f"red_commit does not resolve to a commit: {rev!r}")
    return proc.stdout.decode().strip()


def _file_at_commit(workdir: Path, sha: str, rel: Path) -> bytes | None:
    proc = _git(workdir, "cat-file", "-e", f"{sha}:./{rel.as_posix()}")
    if proc.returncode != 0:
        return None
    return _git(workdir, "show", f"{sha}:./{rel.as_posix()}").stdout


def build_red_workspace(workdir: Path, sha: str, dst: Path, tracked: list[Path], untracked: list[Path]) -> None:
    """Copy the workspace (keeping ignored local files), then roll every tracked or untracked change back to `sha`."""
    copy_workspace(workdir, dst)
    root = dst.resolve()
    for rel in [*untracked, *tracked]:
        target = dst / rel
        if not target.parent.resolve().is_relative_to(root):
            raise RuntimeError(f"refusing to write through a symlink outside the red copy: {rel}")
        if target.is_symlink() or target.is_file():
            target.unlink()
    for rel in tracked:
        content = _file_at_commit(workdir, sha, rel)
        if content is not None:
            (dst / rel).parent.mkdir(parents=True, exist_ok=True)
            (dst / rel).write_bytes(content)


def _red_kind(cell: dict[str, str]) -> str:
    """red | stub_red | not_red | unrunnable. Only a test-body failure (`fail` in `call`) is evidence the test discriminates the pre-change code."""
    if cell["outcome"] in ("not_run", "error", "timeout") or cell.get("phase", "call") != "call":
        return "unrunnable"
    if cell["outcome"] == "fail":
        return "stub_red" if "NotImplementedError" in cell["detail"] else "red"
    return "not_red"


RED_KIND_PROBLEMS = {
    "stub_red": "fails only on NotImplementedError; commit a plausible wrong implementation (or the buggy revision) instead of a stub",
    "not_red": "passes against the red_commit implementation, so it does not discriminate it from the change",
    "unrunnable": "did not fail inside the test call at red_commit (setup/teardown error, timeout, or not run)",
}


NON_CODE_FILES = {".gitignore", "openapi.json", "uv.lock", "pnpm-lock.yaml", "package-lock.json", "yarn.lock"}


def _is_non_code_asset(rel: Path) -> bool:
    return rel.name in NON_CODE_FILES or rel.name.endswith(".d.ts") or rel.suffix in (".md", ".css")


def verify_red_evidence(spec: dict[str, Any], workdir: Path, suites: dict[str, dict[str, Any]], contract_rel: Path | None,
                        timeout: float) -> dict[str, Any]:
    if "red_commit" not in spec:
        return {"status": "not_checked", "reason": "no red_commit in spec; independence of the tests from the implementation was not checked"}
    sha = resolve_red_commit(workdir, str(spec["red_commit"]))
    tracked = _git_paths(workdir, "diff", "--name-only", "--no-renames", "--relative", sha, "--")
    untracked = _git_paths(workdir, "ls-files", "--others", "--exclude-standard")
    test_rels = [r for s in suites.values() for r in s["test_rels"]]
    target_rels = [r for s in suites.values() for r in s["target_rels"]]
    frozen = [*test_rels, *([contract_rel] if contract_rel else [])]
    frozen_changed = sorted(
        str(rel) for rel in frozen
        if _file_at_commit(workdir, sha, rel) != ((workdir / rel).read_bytes() if (workdir / rel).is_file() else None)
    )
    exempt = set(frozen) | set(target_rels)
    outside = sorted({str(rel) for rel in [*tracked, *untracked] if rel not in exempt and not _is_non_code_asset(rel)})

    problems: list[str] = []
    per_suite: dict[str, dict[str, Any]] = {}
    with tempfile.TemporaryDirectory(prefix="tdd-red-") as red_str, tempfile.TemporaryDirectory(prefix="tdd-red-work-") as work_str:
        red_dir, work = Path(red_str).resolve(), Path(work_str).resolve()
        build_red_workspace(workdir, sha, red_dir, tracked, untracked)
        (work / "_tdd_outcomes.py").write_text(PYTEST_PLUGIN, encoding="utf-8")
        for name, suite in suites.items():
            env = _subprocess_env(red_dir, suite["test_rels"], suite["target_rels"], [work])
            run = run_suite(suite, red_dir, env, work, test_file_selectors(suite), timeout * max(1, suite["test_count"]))
            # pytest's longrepr ends with the failing line; vitest's failure message starts with the assertion.
            summary = _first_line if suite["runner"] == "vitest" else _last_line
            outcomes = {t: {"outcome": c["outcome"], "red_kind": _red_kind(c), "detail": summary(c["detail"])}
                        for t, c in run["cells"].items()}
            required = suite["red_tests"] if suite["red_tests"] is not None else list(run["cells"])
            per_suite[name] = {"required_red_tests": required, "red_outcomes": outcomes, "collection_errors": run["collection_errors"]}
            if run["collection_errors"]:
                problems.append(f"{name}: tests could not be collected at red_commit: {run['collection_errors']}")
            if not required:
                problems.append(f"{name}: no tests are required to be red")
            for test in required:
                cell = outcomes.get(test)
                if cell is None:
                    problems.append(f"{name}: red_tests entry {test!r} was not collected at red_commit")
                elif cell["red_kind"] != "red":
                    problems.append(f"{name}: {test} {RED_KIND_PROBLEMS[cell['red_kind']]} (outcome: {cell['outcome']})")
    if frozen_changed:
        problems.insert(0, f"frozen files differ from red_commit (tests and contract are frozen once red is recorded): {frozen_changed}")
    if outside:
        problems.insert(0, f"files outside target_files and frozen files changed since red_commit: {outside}")
    return {"status": "failed" if problems else "verified", "red_commit": sha, "suites": per_suite,
            "frozen_files_changed_since_red": frozen_changed, "changed_outside_targets_since_red": outside, "problems": problems}


# --- planted bugs (Bug-Planter proposals) ----------------------------------------------------------------

PLANTED_KEYS = ("clause", "witness", "witness_setup")
IDENTITY_REPR = re.compile(r" at 0x[0-9a-fA-F]+")

WITNESS_SCRIPT = r"""
import json, sys
setup, expr = sys.argv[1], sys.argv[2]
ns = {}
try:
    exec(setup, ns)
    out = {"value": repr(eval(expr, ns))}
except BaseException as exc:
    out = {"raises": f"{type(exc).__name__}: {exc}"}
print(json.dumps(out))
"""


def planted_shape_problem(entry: Any, runner: str) -> str | None:
    if not isinstance(entry, dict):
        return "planted mutant must be an object with a clause and a file change"
    if not isinstance(entry.get("clause"), str) or not entry["clause"].strip():
        return "planted mutant needs a non-empty 'clause' naming the contract clause it violates"
    if runner == "pytest" and (not isinstance(entry.get("witness"), str) or not entry["witness"].strip()):
        return "planted mutant needs a non-empty 'witness' expression (evaluated on both versions if the mutant survives)"
    if not isinstance(entry.get("witness_setup", ""), str):
        return "planted mutant 'witness_setup' must be Python statements in a string"
    return None


def run_witness(python_exe: str, tmp_dir: Path, env: dict[str, str], setup: str, expr: str, timeout: float) -> str:
    """repr of the witness value, `raises <Type>: <msg>`, or `timeout`."""
    rc, out, timed_out = run_command([python_exe, "-B", "-c", WITNESS_SCRIPT, setup, expr], tmp_dir, env, timeout)
    if timed_out:
        return "timeout"
    try:
        result = json.loads(_last_line(out))
    except (json.JSONDecodeError, ValueError):
        return f"witness runner failed (exit {rc}): {_last_line(out)}"
    return result["value"] if "value" in result else f"raises {result['raises']}"


# --- spec handling ------------------------------------------------------------------------------------------


def _rel_files(workdir: Path, values: Any, field: str, suite: str) -> list[Path]:
    if not isinstance(values, list) or not values or not all(isinstance(v, str) for v in values):
        raise ValueError(f"suite {suite!r}: '{field}' must be a non-empty list of relative paths")
    rels = [Path(v) for v in values]
    for rel in rels:
        if rel.is_absolute() or ".." in rel.parts or not (workdir / rel).is_file():
            raise ValueError(f"suite {suite!r}: {field} entry must be a relative path to an existing file inside workdir: {rel}")
    return rels


PYTEST_ROOT_MARKERS = ("pytest.ini", "pyproject.toml", "setup.cfg", "tox.ini")


def _nearest_dir(workdir: Path, start: Path, has: Any) -> Path | None:
    """Nearest directory from `start`'s folder up to `workdir` satisfying `has(abs_dir)`, as a workdir-relative path."""
    directory = (workdir / start).parent
    while True:
        if has(directory):
            return directory.relative_to(workdir)
        if directory == workdir:
            return None
        directory = directory.parent


def prepare_suites(spec: dict[str, Any], workdir: Path) -> dict[str, dict[str, Any]]:
    if misplaced := sorted(set(spec) & SUITE_KEYS):
        raise ValueError(f"{misplaced} are per-suite keys; put them inside a suite under 'suites'")
    if unknown := sorted(set(spec) - SHARED_KEYS):
        raise ValueError(f"unknown spec keys: {unknown}")
    suites_spec = spec.get("suites")
    if not isinstance(suites_spec, dict) or not suites_spec:
        raise ValueError("spec needs 'suites': {name: {runner, test_files, target_files, ...}}")
    suites: dict[str, dict[str, Any]] = {}
    for name, s in suites_spec.items():
        if not isinstance(s, dict):
            raise ValueError(f"suite {name!r} must be an object")
        if unknown := sorted(set(s) - SUITE_KEYS):
            raise ValueError(f"suite {name!r}: unknown keys {unknown}")
        test_rels = _rel_files(workdir, s.get("test_files"), "test_files", name)
        target_rels = _rel_files(workdir, s.get("target_files"), "target_files", name)
        js = [r.suffix in JS_TS_SUFFIXES for r in test_rels]
        inferred = "vitest" if all(js) else "pytest" if not any(js) else None
        runner = s.get("runner", inferred)
        if runner not in RUNNERS or runner != inferred:
            raise ValueError(f"suite {name!r}: runner must be 'pytest' for .py tests or 'vitest' for JS/TS tests, not mixed (got {runner!r})")
        if runner == "vitest":
            root = _nearest_dir(workdir, test_rels[0], lambda d: (d / "package.json").is_file()) or Path()
            if outside := [str(r) for r in [*test_rels, *target_rels] if not r.is_relative_to(root)]:
                raise ValueError(f"suite {name!r}: vitest test_files and target_files must be inside the package root "
                                 f"{root.as_posix() or '.'} (nearest package.json above the first test file): {outside}")
        else:
            root = _nearest_dir(workdir, test_rels[0], lambda d: any((d / m).is_file() for m in PYTEST_ROOT_MARKERS)) or Path()
            if outside := [str(r) for r in test_rels if not r.is_relative_to(root)]:
                raise ValueError(f"suite {name!r}: pytest test_files must be inside the suite root {root.as_posix() or '.'}: {outside}")
        venv = _nearest_dir(workdir, test_rels[0], lambda d: (d / ".venv" / "bin" / "python").exists())
        default_python = str(workdir / venv / ".venv" / "bin" / "python") if venv is not None else sys.executable
        python_exe = s.get("python", default_python)
        red_tests = s.get("red_tests")
        if red_tests is not None and not (isinstance(red_tests, list) and all(isinstance(t, str) for t in red_tests)):
            raise ValueError(f"suite {name!r}: red_tests must be a list of collected test names")
        measurable = [t for t in target_rels if (t.suffix == ".py") == (runner == "pytest") and (t.suffix == ".py" or t.suffix in JS_TS_SUFFIXES)]
        if runner == "pytest":
            available = python_module_available(python_exe, "coverage")
            if not python_module_available(python_exe, "pytest"):
                raise ValueError(f"suite {name!r}: pytest is not importable by {python_exe}")
        else:
            available = (workdir / root / "node_modules" / "@vitest" / "coverage-v8").is_dir()
        suites[name] = {
            "runner": runner, "root": root, "python": python_exe, "test_rels": test_rels, "target_rels": target_rels,
            "py_targets": [t for t in target_rels if t.suffix == ".py"], "measurable": measurable,
            "coverage_available": available, "red_tests": red_tests,
            "planted": dict(s.get("planted_mutants", {})), "refactors": dict(s.get("refactors", {})),
            "baseline_patch": s.get("baseline_patch"), "test_count": 1,
        }
    return suites


# --- evaluation ----------------------------------------------------------------------------------------------


def evaluate_suite(name: str, suite: dict[str, Any], workdir: Path, timeout: float, clauses: dict[str, str] | None) -> dict[str, Any]:
    invalid: dict[str, str] = {}
    planted: dict[str, dict[str, Any]] = {}
    for p_name, entry in suite["planted"].items():
        problem = planted_shape_problem(entry, suite["runner"])
        if not problem and clauses is not None and entry["clause"] not in clauses:
            problem = f"planted mutant cites clause {entry['clause']!r}, which the contract does not define"
        if problem:
            invalid[p_name] = problem
        else:
            planted[p_name] = entry

    with tempfile.TemporaryDirectory(prefix="tdd-matrix-") as tmp_str, tempfile.TemporaryDirectory(prefix="tdd-work-") as work_str:
        tmp_dir, work = Path(tmp_str).resolve(), Path(work_str).resolve()
        copy_workspace(workdir, tmp_dir)
        (work / "_tdd_outcomes.py").write_text(PYTEST_PLUGIN, encoding="utf-8")
        env = _subprocess_env(tmp_dir, suite["test_rels"], suite["target_rels"], [work])
        tests_resolved = {(tmp_dir / r).resolve() for r in suite["test_rels"]}
        allowed = {(tmp_dir / t).resolve() for t in suite["target_rels"]}
        all_tests = test_file_selectors(suite)

        suite["test_count"] = collected_count(suite, tmp_dir, env, work, timeout * 5)
        baseline_failures: dict[str, str] = {}
        ref_base = workdir
        if suite["baseline_patch"]:
            pre = run_suite(suite, tmp_dir, env, work, all_tests, timeout * suite["test_count"])
            baseline_failures = {t: f"{c['outcome']}: {_last_line(c['detail'])}" for t, c in pre["cells"].items() if c["outcome"] != "pass"}
            apply_variant(workdir, tmp_dir, suite["baseline_patch"], allowed, tests_resolved)
            ref_base = work / "ref"
            ref_base.mkdir()
            copy_workspace(tmp_dir, ref_base)

        run_budget = timeout * suite["test_count"]
        baseline = run_suite(suite, tmp_dir, env, work, all_tests, run_budget, measure_coverage=suite["coverage_available"])
        coverage = coverage_report(suite, baseline, work, tmp_dir, env, timeout)
        failures_after = {t: f"{c['outcome']}: {_last_line(c['detail'])}" for t, c in baseline["cells"].items() if c["outcome"] != "pass"}
        passing = [t for t, c in baseline["cells"].items() if c["outcome"] == "pass"]
        passing_selectors = selectors_for(suite, baseline, passing)

        mutants: dict[str, dict[str, Any]] = {}
        seen: dict[tuple[tuple[str, str], ...], str] = {}
        for m_name, entry in planted.items():
            variant = {k: v for k, v in entry.items() if k not in PLANTED_KEYS}
            record: dict[str, Any] = {"clause": entry["clause"]}
            mutants[m_name] = record
            try:
                modified = apply_variant(ref_base, tmp_dir, variant, allowed, tests_resolved)
            except Exception as exc:
                invalid[m_name] = str(exc)
                record["status"] = "invalid"
                continue
            try:
                sig = _variant_signature(tmp_dir, modified)
                if sig in seen:
                    invalid[m_name] = f"Duplicate of planted mutant {seen[sig]!r}"
                    record["status"] = "invalid"
                    continue
                seen[sig] = m_name
                run = run_suite(suite, tmp_dir, env, work, passing_selectors, run_budget)
                if run["collection_errors"]:
                    invalid[m_name] = f"collection or import failed under the mutant: {run['collection_errors']}"
                    record["status"] = "invalid"
                    continue
                cells = {t: run["cells"].get(t, {"outcome": "not_run", "detail": ""}) for t in passing}
                incomplete = set(run.get("incomplete", ()))
                if (any(c["outcome"] == "not_run" for c in cells.values()) or any(t in incomplete for t in passing)) and not run["timed_out"]:
                    invalid[m_name] = "some baseline-passing tests did not run under the mutant"
                    record["status"] = "invalid"
                    continue
                record["killed_by"] = [t for t, c in cells.items() if c["outcome"] in KILL_OUTCOMES]
                if run["timed_out"]:
                    record["timed_out"] = True
                if record["killed_by"]:
                    record["status"] = "killed"
                elif suite["runner"] != "pytest":
                    record["status"] = "survived"
                    record["witness"] = "not run: witnesses are Python expressions"
                else:
                    witness_dir = tmp_dir / suite["root"]
                    mutated = run_witness(suite["python"], witness_dir, env, entry.get("witness_setup", ""), entry["witness"], timeout)
                    restore_files(ref_base, tmp_dir, modified)
                    original = run_witness(suite["python"], witness_dir, env, entry.get("witness_setup", ""), entry["witness"], timeout)
                    record["witness"] = {"original": original, "mutant": mutated}
                    if IDENTITY_REPR.search(original) or IDENTITY_REPR.search(mutated):
                        record["status"] = "unresolved"
                        record["detail"] = "witness value repr is identity-based (contains a memory address); return a comparable value"
                    elif original == mutated:
                        record["status"] = "unresolved"
                        record["detail"] = "witness gives the same result on the original and the mutant, so it shows no violation"
                    else:
                        record["status"] = "survived"
            finally:
                restore_files(ref_base, tmp_dir, modified)

        refactors: dict[str, dict[str, Any]] = {}
        for r_name, r_spec in suite["refactors"].items():
            try:
                modified = apply_variant(ref_base, tmp_dir, r_spec, allowed, tests_resolved)
            except Exception as exc:
                invalid[r_name] = str(exc)
                continue
            try:
                run = run_suite(suite, tmp_dir, env, work, passing_selectors, run_budget)
            finally:
                restore_files(ref_base, tmp_dir, modified)
            if run["collection_errors"] or run["timed_out"]:
                invalid[r_name] = f"refactor did not run cleanly: {run['collection_errors'] or 'timed out'}"
                continue
            refactors[r_name] = {"broken_tests": [t for t in passing if run["cells"].get(t, {}).get("outcome") != "pass"]}

    kills_by_test = {t: sorted(m for m, r in mutants.items() if t in r.get("killed_by", [])) for t in passing}
    brittle = {t: [r for r, res in refactors.items() if t in res["broken_tests"]] for t in passing}
    return {
        "runner": suite["runner"],
        "root": suite["root"].as_posix() or ".",
        "python": suite["python"] if suite["runner"] == "pytest" else None,
        "test_files": [str(r) for r in suite["test_rels"]],
        "target_files": [str(r) for r in suite["target_rels"]],
        "baseline_patch": bool(suite["baseline_patch"]),
        "collection": {"tests": list(baseline["cells"]), "errors": baseline["collection_errors"]},
        "baseline_outcomes": {t: c["outcome"] for t, c in baseline["cells"].items()},
        "baseline_failures_exposing_prod_bugs": baseline_failures if suite["baseline_patch"] else failures_after,
        "broken_tests_after_patch": failures_after if suite["baseline_patch"] else {},
        "coverage": coverage,
        "citations": citations_at(workdir, baseline["locations"]),
        "assertionless_tests": assertionless_python_tests(workdir, baseline["locations"]) if suite["runner"] == "pytest" else None,
        "private_coupling": private_coupling(workdir, suite["test_rels"], suite["target_rels"]) if suite["runner"] == "pytest" else None,
        "mutants": mutants,
        "mutants_killed": f"{sum(r.get('status') == 'killed' for r in mutants.values())}/"
                          f"{sum(r.get('status') in ('killed', 'survived') for r in mutants.values())}",
        "surviving_mutants": [m for m, r in mutants.items() if r.get("status") == "survived"],
        "planted_unresolved": {m: r["detail"] for m, r in mutants.items() if r.get("status") == "unresolved"},
        "refactors": refactors,
        "brittle_tests_broken_by_refactor": {t: rs for t, rs in brittle.items() if rs},
        "kills_by_test": kills_by_test,
        "invalid_variants": invalid,
    }


def evaluate_matrix(spec: dict[str, Any]) -> dict[str, Any]:
    workdir = Path(spec.get("workdir", ".")).resolve()
    timeout = float(spec.get("timeout_seconds", DEFAULT_TIMEOUT_SECONDS))
    suites = prepare_suites(spec, workdir)
    contract_rel = contract_rel_path(spec, workdir)
    clauses = parse_contract((workdir / contract_rel).read_text(encoding="utf-8"))["clauses"] if contract_rel else None

    suite_reports = {name: evaluate_suite(name, suite, workdir, timeout, clauses) for name, suite in suites.items()}
    red_evidence = verify_red_evidence(spec, workdir, suites, contract_rel, timeout)
    contract = check_contract(contract_rel, workdir, {
        name: {"collected": rep["collection"]["tests"], "citations": rep["citations"]} for name, rep in suite_reports.items()
    })

    citations = contract.get("citations", {})
    non_citing = {
        f"{name}:{m}": r["killed_by"]
        for name, rep in suite_reports.items() for m, r in rep["mutants"].items()
        if contract_rel and r.get("status") == "killed"
        and not any(r["clause"] in citations.get(name, {}).get(t, []) for t in r["killed_by"])
    }
    killed_clauses = {
        r["clause"]
        for name, rep in suite_reports.items() for m, r in rep["mutants"].items()
        if r.get("status") == "killed" and f"{name}:{m}" not in non_citing
    }
    clauses_without = [c for c in contract.get("clauses", {}) if c not in killed_clauses] if contract_rel else []
    return {
        "red_evidence": red_evidence,
        "contract": contract,
        "clauses_without_killed_planted_mutant": clauses_without,
        "planted_killed_only_by_non_citing_tests": non_citing,
        "timeout_seconds": timeout,
        "suites": suite_reports,
    }


def strict_failures(report: dict[str, Any], audit: bool = False) -> list[str]:
    """Every strict gate the report fails, in gate order; empty means strict passes.
    In default (change) mode, `red_evidence` and `contract` must be `verified` and `baseline_patch` is rejected;
    `audit=True` (`--audit`) allows standalone suite audits where those are `not_checked` or patched."""
    failures: list[str] = []
    red = report["red_evidence"]
    if red["status"] == "failed" or (not audit and red["status"] != "verified"):
        failures.append(f"red_evidence is {red['status']}: {red.get('problems') or red.get('reason')}")
    contract = report["contract"]
    if contract["status"] == "failed" or (not audit and contract["status"] != "verified"):
        failures.append(f"contract is {contract['status']}: {contract.get('problems') or contract.get('reason')}")
    if report["clauses_without_killed_planted_mutant"]:
        failures.append(f"clauses without a killed planted mutant: {report['clauses_without_killed_planted_mutant']}")
    if report["planted_killed_only_by_non_citing_tests"]:
        failures.append(f"planted mutants killed only by non-citing tests: {report['planted_killed_only_by_non_citing_tests']}")
    for name, s in report["suites"].items():
        checks: list[tuple[Any, str]] = [
            (s["collection"]["errors"], f"test collection errors: {s['collection']['errors']}"),
            (not s["collection"]["tests"], "no tests collected"),
            (s["baseline_patch"] and not audit, "baseline_patch is only allowed with --audit; fix target_files on disk"),
            (s["baseline_failures_exposing_prod_bugs"] and not s["baseline_patch"],
             f"tests not passing on the current code: {sorted(s['baseline_failures_exposing_prod_bugs'])}"),
            (s["broken_tests_after_patch"], f"tests broken after baseline_patch: {sorted(s['broken_tests_after_patch'])}"),
            (s["coverage"]["status"] != "verified",
             f"coverage is {s['coverage']['status']}: {s['coverage'].get('problems') or s['coverage'].get('reason')}"),
            (s["assertionless_tests"], f"assertionless tests: {s['assertionless_tests']}"),
            (s["private_coupling"], f"tests reach into private names of target modules: {s['private_coupling']}"),
            (s["mutants_killed"].endswith("/0"), "no planted mutant was evaluated"),
            (s["surviving_mutants"], f"surviving planted mutants: {s['surviving_mutants']}"),
            (s["planted_unresolved"], f"unresolved planted mutants: {sorted(s['planted_unresolved'])}"),
            (s["brittle_tests_broken_by_refactor"], f"tests broken by contract-preserving refactors: {s['brittle_tests_broken_by_refactor']}"),
            (s["invalid_variants"], f"invalid variants: {sorted(s['invalid_variants'])}"),
        ]
        failures.extend(f"{name}: {message}" for failed, message in checks if failed)
    return failures


def is_strict_pass(report: dict[str, Any], audit: bool = False) -> bool:
    return not strict_failures(report, audit=audit)


def main() -> int:
    parser = argparse.ArgumentParser(description="Run the test x planted-bug matrix with red-commit, contract, and coverage gates.")
    parser.add_argument("spec", help="Path to JSON spec file or '-' for stdin")
    parser.add_argument("--strict", action="store_true", help="Exit non-zero if any gate fails")
    parser.add_argument("--audit", action="store_true", help="Suite-audit mode: allow omitted red_commit/contract_file and baseline_patch")
    args = parser.parse_args()
    raw = sys.stdin.read() if args.spec == "-" else Path(args.spec).read_text(encoding="utf-8")
    try:
        report = evaluate_matrix(json.loads(raw))
    except ValueError as exc:
        print(json.dumps({"spec_error": str(exc)}, indent=2))
        return 1
    print(json.dumps(report, indent=2))
    failures = strict_failures(report, audit=args.audit)
    if args.strict and failures:
        print("strict gates failed:\n" + "\n".join(f"- {f}" for f in failures), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
