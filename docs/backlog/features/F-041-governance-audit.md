# F-041 — Governance Audit Remediation and CI Scope Constraint

- **Status**: Merged
- **Date**: 2026-12-04
- **Parent Plan**: `.planning/01-architecture-mvp.md`
- **Issues**: owner instruction (audit + CI scope), no GitHub issue

## Summary

Ran `project-scaffold audit` (initially 1 FAIL, 6 WARN) and remediated every
finding except one intentional warning:

- Added the canonical `CODING_STANDARDS.md` (17 judgement-call rules),
  the project-local `.agents/skills/code-review/SKILL.md`, the
  `docs/contracts/doc-contracts.json` contract map, and the self-contained
  `scripts/doc_drift_check.py` wired into `scripts/verify_pipeline.py`.
- Refreshed `docs/ARCHITECTURE.md` and `docs/api/openapi.yaml` to the real
  topology and API surface (the new drift gate caught genuine staleness).
- Completed architecture headers on sampled non-trivial files.
- `VERSION` stays deliberately absent: releases are annotated `vX.Y.Z` tags
  mirroring `client/pubspec.yaml` (PR #66 decision, matching the scaffold's
  tag-as-authoritative invariant).

## Owner constraint

Release APKs embed the private dart-define env (Simkuliah NPM/password, FCM),
so GitHub CI must never build, sign, or publish release APKs, and `.env`
files are never committed. Codified in `AGENTS.md` (constraint 3),
`CODING_STANDARDS.md` (rule 14), and the README Releases section. CI stays
limited to lint, test, and contract verification.

## Verification Matrix

| Target / Stack | Command Executed | Result |
| :--- | :--- | :--- |
| Governance audit | `project-scaffold audit .` | PASSED (23/24, 0 FAIL, 1 intentional WARN) |
| Documentation drift gate | `python3 scripts/doc_drift_check.py --check` | PASS |
| Automated Pipeline Gate (clean main) | `python3 scripts/verify_pipeline.py --fast` | PASS |
| Two-axis pre-commit review | `.agents/skills/code-review/SKILL.md` (self-review) | 0 blocking |
