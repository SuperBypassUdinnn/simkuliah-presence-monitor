# Code Review — simkuliah-presence-monitor

Project-local, self-contained two-axis review gate. Run before committing
implementation changes (executable code, scripts, hooks, tests, CI workflows,
runtime configuration) or technical contract documents (`AGENTS.md`,
`CODING_STANDARDS.md`, `docs/api/**`, `docs/DATABASE_SCHEMA.md`,
`docs/contracts/doc-contracts.json`, `docs/decisions/**`). Prose-only docs
(README, plans, backlog logs, reports) are review-free.

## Review base

- Work not yet committed: `HEAD`.
- Otherwise the merge-base with `main` (`git merge-base HEAD main`).

## Axis 1 — Standards

Read `CODING_STANDARDS.md` and `.agents/rules/architecture.md`, then review the
full diff against each numbered rule. Domain-semantics violations (rules 1-5,
14) are **blocking**. Convention violations (6-13, 15-17) are blocking when the
change introduces them and advisory when it merely touches adjacent code.

## Axis 2 — Spec

Identify the governing document for the change:

- The `F-XXX` log in `docs/backlog/features/` whose Summary/Changes the diff
  must match, or
- The `.planning/` plan it executes, or
- The originating GitHub issue, or
- For contract documents: the audit finding or owner instruction that
  motivated them.

Verify every claim in the governing doc is actually implemented by the diff,
and every behavioral change in the diff is either claimed there or flagged as
unclaimed scope.

## Procedure

```bash
BASE=$(git merge-base HEAD main 2>/dev/null || echo HEAD)
git diff "$BASE" --stat
git diff "$BASE"
```

1. Classify each changed file: implementation / contract / prose.
2. Walk the Standards rules against the implementation diff.
3. Walk the Spec document against the implementation diff.
4. Run `python3 scripts/verify_pipeline.py --fast` and require PASS.
5. Write findings as `[BLOCKING]` / `[ADVISORY]` with file:line and the rule
   or spec clause violated. Zero blocking findings is the gate; advisory
   findings go to the PR description.

## Output contract

```
Review base: <sha or HEAD>
Standards: <N blocking, M advisory>
Spec: <governing doc> — <aligned | divergences listed>
Blocking findings: <none | list>
Advisory notes: <list>
Verification: verify_pipeline --fast = PASS
```

Self-review is acceptable for solo work; state "self-review" explicitly in the
output so the record is honest.
