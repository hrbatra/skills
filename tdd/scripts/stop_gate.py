#!/usr/bin/env python3
"""
Stop hook for Codex and Claude Code (same JSON input and exit-code protocol in both).

While a TDD change is in its matrix phase (`.tdd/spec.json` exists in the repo), the agent cannot
finish until `scripts/check` (when present) and `matrix_probe.py <spec> --strict` both pass. Earlier
phases, such as waiting for the user to approve a contract, are never interrupted.

Exit 0 allows the stop. Exit 2 sends the agent back with the failures on stderr. A stop that follows a
block (`stop_hook_active`) is always allowed, so the agent can report what it could not fix instead of
looping. A pass is remembered by a fingerprint of HEAD, the working tree outside `.tdd/`, and the spec,
so later turns on an unchanged repo do not rerun the probe.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

PROBE = Path(__file__).with_name("matrix_probe.py")
SPEC = Path(".tdd/spec.json")
REPORT = Path(".tdd/report.json")
PASS_MARK = Path(".tdd/gate_pass")
OUTSIDE_TDD = ["--", ".", ":!.tdd"]


def repo_root(cwd: Path) -> Path:
    proc = subprocess.run(["git", "-C", str(cwd), "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    return Path(proc.stdout.strip()) if proc.returncode == 0 else cwd


def fingerprint(root: Path) -> str | None:
    """Hash of HEAD, tracked changes, untracked file contents (outside .tdd), and the spec; None outside git."""
    digest = hashlib.sha256()
    for args in (["rev-parse", "HEAD"], ["diff", "HEAD", *OUTSIDE_TDD], ["ls-files", "--others", "--exclude-standard", "-z", *OUTSIDE_TDD]):
        proc = subprocess.run(["git", "-C", str(root), *args], capture_output=True)
        if proc.returncode != 0:
            return None
        digest.update(proc.stdout)
        if args[0] == "ls-files":
            for name in filter(None, proc.stdout.split(b"\0")):
                digest.update((root / name.decode()).read_bytes())
    digest.update((root / SPEC).read_bytes())
    return digest.hexdigest()


def tail(text: str, lines: int = 30) -> str:
    return "\n".join(text.strip().splitlines()[-lines:])


def gate_failures(root: Path) -> list[str]:
    check = root / "scripts" / "check"
    if check.is_file():
        proc = subprocess.run([str(check)], cwd=root, capture_output=True, text=True)
        if proc.returncode != 0:
            return [f"scripts/check failed:\n{tail(proc.stdout + proc.stderr)}"]
    # The project's interpreter runs its tests; outside a uv project, the hook's own interpreter does.
    python = ["uv", "run", "python"] if (root / "pyproject.toml").is_file() else [sys.executable]
    proc = subprocess.run([*python, str(PROBE), str(SPEC), "--strict"], cwd=root, capture_output=True, text=True)
    (root / REPORT).write_text(proc.stdout, encoding="utf-8")
    if proc.returncode != 0:
        return [f"matrix_probe --strict failed:\n{tail(proc.stderr or proc.stdout)}"]
    return []


def main() -> int:
    hook = json.loads(sys.stdin.read() or "{}")
    root = repo_root(Path(hook.get("cwd") or "."))
    if not (root / SPEC).is_file():
        return 0
    mark = root / PASS_MARK
    current = fingerprint(root)
    if current and mark.is_file() and mark.read_text(encoding="utf-8") == current:
        print("tdd gate: unchanged since the last pass", file=sys.stderr)
        return 0
    mark.unlink(missing_ok=True)

    failures = gate_failures(root)
    if not failures:
        if current:
            mark.write_text(current, encoding="utf-8")
        return 0
    reason = f"TDD gate ({SPEC}) failed:\n" + "\n".join(failures) + f"\nFull probe report: {REPORT}"
    if hook.get("stop_hook_active"):
        print(f"{reason}\nAllowing the stop because the agent was already sent back once; report these failures to the user.",
              file=sys.stderr)
        return 0
    print(f"{reason}\nFix these, or stop again and tell the user what blocks you.", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
