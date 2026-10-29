---
name: tdd
description: >-
  Build and audit full-stack changes (e.g. FastAPI + React) test-first, autonomously:
  a light tier for small changes, and a full tier with an intake interview, a frozen
  contract, context-isolated Test-Writer and Bug-Planter subagents, a pytest/vitest
  bug-planting probe, and live browser verification of UI flows.
---

# TDD & High-Signal Testing

Optimize for high-signal behavioral evidence and low maintenance drag: **5 robust
behavioral tests beat 400 brittle or redundant ones.**

## 1. Formal Model & Test Failure Modes

Let $C = \{c_1, \dots, c_k\}$ be the explicit contract clauses partitioning program space $\mathcal{P}$ into:
- **Contract-preserving programs** $\mathcal{P}^+ = \{P \in \mathcal{P} : P \models C\}$ (valid implementations $I$ and internal refactors $R \in \mathcal{P}^+$).
- **Clause-violating mutants** $\mathcal{P}^- = \bigcup_{i=1}^k \mathcal{P}^-_{c_i}$, where $M \in \mathcal{P}^-_{c_i}$ violates clause $c_i$.

A suite $T$ must satisfy conditional independence from the implementation ($T \perp I \mid C$) and simultaneously minimize Type II error (escaped faults) and Type I error (refactor breakage) with minimal cardinality $|T|$:

$$\alpha(T) = \max_{i \in \{1..k\}} P_{M \sim \mathcal{P}^-_{c_i}}\!\big(T(M) = \text{pass}\big) \to 0, \qquad \beta(T) = P_{R \sim \mathcal{P}^+}\!\big(T(R) = \text{fail}\big) \to 0$$

Every test failure mode violates one of these terms:
- **Circular ($T \not\perp I \mid C$):** Expected values are copied from $I$'s formulas or unverified output rather than derived from $C$, collapsing mutual information $\mathcal{I}(T(I);\, I \in \mathcal{P}^+ \mid I) \to 0$.
- **Weak ($\alpha(T) > 0$):** Passes under a plausible $M \in \mathcal{P}^-_{c_i}$ (count-only/negative-only checks, round-trips without concrete values, aliased inputs, or symptom-only repros that miss the faulty path).
- **Brittle ($\beta(T) > 0$):** Fails under a contract-preserving $R \in \mathcal{P}^+$ (importing/calling/patching `_private` helpers, mocking internal collaborators/querysets, or asserting pointer identity `is`, CSS classes, key order, or non-contractual prose).
- **Redundant:** $\text{Kills}(t) \subseteq \bigcup_{t' \neq t} \text{Kills}(t')$ across all plausible faults in $\mathcal{P}^-$ (smoke tests alongside rich scenarios, duplicate calls checking one extra postcondition, or tests reading static fixtures without calling production code). Overlap on a sampled mutant set is review evidence, never proof.
- **Missing:** A clause $c_i$, multi-call state transition, tenant/permission filter, work-amplification bound, or cross-stack seam has no citing test that kills $M \in \mathcal{P}^-_{c_i}$.

## 2. Full-Stack Boundary Rules

- **Test through public boundaries:** Backend/API tests use real internal collaborators and a real test DB (FastAPI `TestClient`/`httpx`; `pytest-django` savepoints). Frontend unit/component tests use a component container + MSW network interceptor + accessible roles (`getByRole`, `userEvent`). Changed UI flows also require live browser verification (§5 step 7).
- **Schema parity ($\text{mock} \subseteq \text{range}(I_{\text{be}})$):** Frontend MSW handlers and fixtures must be typed against the backend's OpenAPI schema (`openapi-typescript` / `/openapi.json`) or validated against Pydantic response models—never hand-invented JSON that can drift from the API.
- **External work bounds are contractual; internal call counts are brittle:** Never assert call counts on private helpers. Do assert external bounds (e.g., constant SQL query count on 2 vs. 5 rows, or 1 session handshake vs. per-RPC reload).
- **Cohesive scenarios & multi-call lifecycles:** Combine related postconditions of one execution path (values, ordering, precision, input non-mutation) into one rich scenario; never merge distinct paths (happy vs. error) into one giant test. For stateful, cached, or idempotent operations (including retry controls clearing stale errors), call the **same instance/endpoint twice in sequence** (`call 1 caches/exhausts -> call 2 re-enters`).
- **Never alias independent dimensions:** Give distinct values to independent fields, arguments, IDs vs. positions, and **DB tenants/actors** (always seed a second tenant's decoy row so a missing `.filter(org=...)` fails). When a clause selects one item from a collection (e.g., first validation error), seed $\ge 2$ distinct items and assert exact text or explicit exclusion of the unselected item—never a substring check.
- **Signal parity for bug fixes:** A regression test must reproduce the bug's discriminating signal (exact call path, state transition, or boundary trace), not a generic top-level error or timeout. (Use `$debug` first if the root cause is unknown.)

## 3. Tier Selection

Announce the chosen tier and reason before starting. Escalate from Light to Full (and say so) if scope grows or hits a product ambiguity. **Run autonomously without approval pauses**; pause only for a genuine product ambiguity (a user-visible behavior decision the request does not settle).

- **Light** (*single module, <150 changed lines, small bugfix, no cross-stack contract*):
  1. State 3–5 concrete `input -> expected` examples in chat (derived from the request, never from code).
  2. Write and run the test first: it must fail with an assertion failure for the right reason (on current buggy code for bugfixes).
  3. Implement, run `scripts/check`, and audit against §1–§2. No contract file, worktree, subagents, or probe spec.
- **Full** (*multi-module or cross-stack features, domain logic, money, permissions/tenancy, or suite audits*): Follow §4–§5.

## 4. Intake & Contract (`contracts/<change>.md`)

**Intake interview.** Before drafting a Full-tier contract, batch-ask the user every open decision that changes user-visible behavior (boundary inclusivity, error/empty states, permissions/tenancy, defaults, repeat-call semantics), showing the concrete example each question decides (`total(100)` → discounted or not?). Skip if the request settles everything. Afterwards, run autonomously.

The contract is frozen with the red base and read independently by `Test-Writer`, `Implementer`, and `Bug-Planter`:

```markdown
# Contract: pricing.total
status: approved

## Interface
POST /api/quote {subtotal: number} -> {total: number} (FastAPI, backend/app/pricing.py: total(subtotal) -> Decimal).
QuoteForm in frontend/src/QuoteForm.tsx shows the total, or the API's error message. Errors: 422 for negative subtotals.

## Clauses
- C1 [request] 10% discount when subtotal >= 100 (inclusive).
- C2 [inferred] 8% tax applies to the discounted amount.
- C3 [confirmed] Result is rounded half-up to cents.
- C4 [request] A negative subtotal is rejected with 422, and the form shows the message without clearing the input.

## Examples
- E1 (C1, C3) total(99.99) -> 107.99
- E2 (C1, C2, C3) total(100) -> 97.20
- E3 (C4) POST {subtotal: -1} -> 422; form shows "subtotal must be >= 0" and keeps "-1" in the input

## Not contractual
- helper names, call counts, intermediate values, CSS classes
```

- **Grammar rules:**
  - `status: approved` (or `draft` while `## Open questions` has `- ` bullets or any clause lacks an example). Set `approved` yourself once open questions are empty and every clause has an example.
  - `## Interface`: public routes, signatures, types, error types, and component names.
  - `## Clauses`: `- C<n> [request|confirmed|inferred] text`. `[inferred]` clauses do not block the probe, but must be listed in the final handoff.
  - `## Examples`: `- E<n> (C<n>, ...) input -> expected` pinning every boundary and branch. Every clause needs $\ge 1$ example.
  - `## Not contractual`: internal details tests must not assert (source of contract-preserving refactors).
  - **Amendments:** Any change after freeze resets `status: draft`, requires a new `red_commit`, and is reported in the handoff.

## 5. Full Tier Workflow

Subagents share the repo's git database; worktrees separate writes and provide git evidence, while independence comes from execution order ($T$ frozen before $I$), clean subagent context, and `red_commit` verification.

0. **Intake & Contract** (§4).
1. **Red base.** Commit the contract plus the interface with a **plausible wrong implementation** (returns a constant, ignores an input)—never `raise NotImplementedError` (rejected as `stub_red`). For bugfixes, use the current buggy revision without a stub. Create the test worktree:
   ```bash
   git worktree add .tdd/wt/tests -b tdd/tests HEAD
   grep -qx '.tdd/' .git/info/exclude || echo '.tdd/' >> .git/info/exclude
   ```
2. **Test-Writer (context-isolated subagent).**
   - *Inputs:* ONLY contract path, interface/fixture paths, this `SKILL.md` path, absolute worktree path, and test commands. Zero implementation notes or plans.
   - *Action:* Working strictly inside `.tdd/wt/tests`, write cohesive scenarios using the contract's examples (`pytest` for backend, `vitest` for frontend). Place `# contract: C1, C2` (`// contract:` in JS/TS) on the line directly above each test, above any decorators. Verify assertion failures against the red base and commit on `tdd/tests`.
   - *Output:* List of **assumptions** (decisions the contract left open). Product-level assumptions go to the user; others become `[inferred]` clause amendments.
3. **Freeze.** Verify `git diff --name-only HEAD tdd/tests` touches only test files, merge `tdd/tests`, record `RED=$(git rev-parse HEAD)`, and run `git worktree remove .tdd/wt/tests`.
4. **Implement `target_files`.** Route adaptively: implement in the main session for shallow changes; spawn per-module/layer Implementer subagents for deep or multi-module work. Never edit test files or the contract.
5. **Green & Disagreements.** Never edit a frozen test from the main session to make it pass. Resolve failures against the cited clauses:
   - Implementation misread clause $\to$ fix `target_files`.
   - Test misread clause $\to$ amend contract (§4), have `Test-Writer` revise the test, and record a new `RED`.
   - Clause is ambiguous $\to$ ask the user.
6. **Bug-Planter (context-isolated subagent) & Probe.**
   - *Inputs:* Contract, frozen tests, and real `target_files`.
   - *Output:* `planted_mutants` per suite ($\ge 1$ per clause $C_i$, spanning backend and frontend where a clause crosses both). Backend entries include a `witness` expression (evaluated only if the mutant survives).
   - *Gate:* Commit or gitignore scratch files, write `.tdd/spec.json`, and run `uv run python ~/.agents/skills/tdd/scripts/matrix_probe.py .tdd/spec.json --strict`. For any survivor, verify the witness difference genuinely violates the cited clause before treating it as a test gap.
7. **Live UI Verification** (*when UI or user-facing flows change, after `pytest` and `vitest` pass*).
   - Boot the real backend + seeded DB + real frontend with **zero network mocks**.
   - Click through the happy path and every contractual error/empty state using browser automation (`playwriter`, Playwright, or computer use) with the contract's example inputs.
   - Require **zero `pageerror` events, zero unexpected `console.error` logs, and zero `5xx` responses**; save screenshots and console/network logs under `.tdd/ui/`.
8. **Repair.** Send surviving mutants ("clause C2 violated by input X") or refactor breaks ("test depends on non-contractual detail Y") back to `Test-Writer` in contract terms, record a new `RED` verified against the red base, and rerun step 6.

**Completion & Handoff.** Done when `scripts/check`, `matrix_probe.py --strict`, and Live UI verification pass. Delete `.tdd/spec.json` and report: (1) tier & reason, (2) `[inferred]` clauses & amendments, (3) `Test-Writer` assumptions, (4) per-suite probe results (kills, coverage), (5) UI flows & `.tdd/ui/` evidence paths, and (6) anything unresolved.

**Harness & Stop Hook.**
- *Codex:* `spawn_agent` with `fork_turns: "none"` and `reasoning_effort: "high"` (omit `model` so subagents inherit the parent session's model); instruct subagents to work only inside the worktree and audit `~/.codex/sessions` for out-of-tree access.
- *Claude Code:* Fresh `Agent` call with `isolation: "worktree"` and `worktree.baseRef: "head"`.
- *Optional Stop Hook* (`~/.claude/settings.json` or `~/.codex/hooks.json`): blocks turn completion while `.tdd/spec.json` exists until `scripts/check` and `matrix_probe.py --strict` pass (sending the agent back once on failure):
  ```json
  {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "python3 ~/.agents/skills/tdd/scripts/stop_gate.py", "timeout": 1800}]}]}}
  ```

## 6. Probe Specification (`scripts/matrix_probe.py`)

```json
{
  "workdir": ".",
  "contract_file": "contracts/pricing.md",
  "red_commit": "<RED sha>",
  "suites": {
    "backend": {
      "test_files": ["backend/tests/test_pricing.py"],
      "target_files": ["backend/app/pricing.py"],
      "planted_mutants": {
        "C2_tax_before_discount": {
          "clause": "C2", "file": "backend/app/pricing.py",
          "replace": [["subtotal * 0.9 * 1.08", "subtotal * 1.08 - subtotal * 0.1"]],
          "witness_setup": "from app.pricing import total", "witness": "total(100)"
        }
      }
    },
    "frontend": {
      "test_files": ["frontend/src/QuoteForm.test.tsx"],
      "target_files": ["frontend/src/QuoteForm.tsx"],
      "planted_mutants": {
        "C4_input_cleared_on_error": {
          "clause": "C4", "file": "frontend/src/QuoteForm.tsx",
          "replace": [["setError(err.message);", "setError(err.message); setSubtotal('');"]]
        }
      }
    }
  }
}
```

- **Keys:** Shared: `workdir`, `contract_file`, `red_commit`, `timeout_seconds` (default 60). Per-suite (`suites.<name>`): `test_files`, `target_files` (both required), `runner` (`pytest` or `vitest`, inferred from extensions), `python` (defaults to nearest `.venv/bin/python` above `test_files[0]`), `planted_mutants`, `refactors`, `red_tests` (subset of tests required to fail at `red_commit` for bugfixes), `baseline_patch` (temporary fix for auditing buggy code on disk).
- **Suite roots:** Each suite runs from the nearest parent directory above `test_files[0]` containing `package.json` (`vitest`, loading local `vitest.config.*` and `node_modules`) or `pyproject.toml`/`pytest.ini`/`setup.cfg`/`tox.ini` (`pytest`). All spec paths, citations, and report names remain relative to `workdir`.
- **`--strict` gates (all must hold; pass `--audit` for standalone suite audits where `red_commit`/`contract_file` are omitted or `baseline_patch` is used):**
  1. `red_evidence.status == "verified"`: frozen files match `red_commit`, no untracked/modified files outside `target_files` and frozen files, and required tests fail inside the test call (`red`, not `stub_red`, `not_red`, or setup/teardown/timeout `unrunnable`) at `red_commit`.
  2. `contract.status == "verified"`: approved, no open questions, every clause has an example, every test cites a defined clause directly above its runner-reported line, and every clause is cited.
  3. `clauses_without_killed_planted_mutant == []` and `planted_killed_only_by_non_citing_tests == {}`: every contract clause has $\ge 1$ confirmed planted mutant killed by a test that cites that clause.
  4. Per suite: zero collection/runner errors, no `baseline_patch` (unless `--audit`), all baseline tests pass, 100% line and branch `coverage` on `target_files` (`coverage.py --branch` / `@vitest/coverage-v8`), `assertionless_tests == []` and `private_coupling == {}` (`pytest`), $\ge 1$ evaluated mutant, `surviving_mutants == []`, `planted_unresolved == {}` (survivor witness gave identical or memory-address repr), `brittle_tests_broken_by_refactor == {}` (all baseline-passing tests remain `pass` under refactors), and `invalid_variants == {}`.
