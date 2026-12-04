#!/usr/bin/env python3
"""doc_drift_check.py - Documentation drift and stale-reference gate.

Purpose: Fails when governing documentation goes stale relative to the code it
governs: a retired entity still referenced in a governing doc (stale
reference), staged code changes without a staged documentation update, or
committed code newer than the documentation that governs it.
Data & Logic Flow: Reads the contract map in docs/contracts/doc-contracts.json,
maps changed paths (staged, then latest commit) onto contracts, and reports
stale-reference and drift findings; exits 1 under --check when findings exist.
Key Components: Contract, load_contracts, check_stale_references, check_drift

The contract map is fail-closed: a missing or malformed file exits 1.
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONTRACT_PATH = ROOT / "docs" / "contracts" / "doc-contracts.json"
COMMIT_TOLERANCE_SECONDS = 60


@dataclass
class Contract:
    id: str
    code_paths: list[str]
    doc_paths: list[str]
    prohibited: list[str] = field(default_factory=list)


def _run_git(args: list[str]) -> str | None:
    try:
        result = subprocess.run(
            ["git", *args],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    return result.stdout


def load_contracts() -> list[Contract]:
    """Parse the contract map; raise on missing or malformed input."""
    if not CONTRACT_PATH.exists():
        raise ValueError(f"missing contract map: {CONTRACT_PATH.relative_to(ROOT)}")
    try:
        data = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"malformed contract map: {exc}") from exc
    contracts: list[Contract] = []
    for entry in data.get("contracts", []):
        contracts.append(
            Contract(
                id=str(entry.get("id", "unnamed")),
                code_paths=list(entry.get("codePaths", [])),
                doc_paths=list(entry.get("docPaths", [])),
                prohibited=list(entry.get("prohibitedStaleReferences", [])),
            )
        )
    if not contracts:
        raise ValueError("contract map declares no contracts")
    return contracts


def _matches(path: str, patterns: list[str]) -> bool:
    return any(fnmatch.fnmatch(path, pattern) for pattern in patterns)


def _changed_files(diff_args: list[str]) -> list[str]:
    out = _run_git(["diff", *diff_args, "--name-only"])
    if out is None:
        return []
    return [line.strip() for line in out.splitlines() if line.strip()]


def _last_commit_epoch(path: Path) -> int | None:
    out = _run_git(["log", "-1", "--format=%ct", "--", path.relative_to(ROOT).as_posix()])
    if out is None:
        return None
    try:
        return int(out.strip().splitlines()[0])
    except (IndexError, ValueError):
        return None


def _read_doc_texts(doc_paths: list[str]) -> dict[str, str]:
    texts: dict[str, str] = {}
    for rel in doc_paths:
        path = ROOT / rel
        if path.exists():
            try:
                texts[rel] = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                texts[rel] = ""
    return texts


def check_stale_references(contract: Contract) -> list[str]:
    if not contract.prohibited:
        return []
    findings: list[str] = []
    for rel, text in _read_doc_texts(contract.doc_paths).items():
        for token in contract.prohibited:
            if token in text:
                findings.append(
                    f"[{contract.id}] stale reference in {rel}: '{token}' "
                    "(retired entity still mentioned as current)"
                )
    return findings


def check_drift(contract: Contract, staged: list[str], committed: list[str]) -> list[str]:
    findings: list[str] = []
    for scope_label, changed in (("staged", staged), ("latest commit", committed)):
        if not changed:
            continue
        code_changed = [p for p in changed if _matches(p, contract.code_paths)]
        if not code_changed:
            continue
        doc_changed = [p for p in changed if _matches(p, contract.doc_paths)]
        if not doc_changed:
            findings.append(
                f"[{contract.id}] drift: {scope_label} code changes "
                f"({', '.join(code_changed)}) without a matching update to "
                f"{', '.join(contract.doc_paths)}"
            )

    # Committed-code-vs-doc recency: newest code commit must not be strictly
    # newer than every governing doc beyond the landing tolerance. Skipped
    # while this contract's files are staged — the staged pairing above is
    # the in-flight proof of sync; the recency check judges the committed
    # state once the change lands.
    contract_staged = [p for p in staged if _matches(p, contract.code_paths + contract.doc_paths)]
    if contract_staged:
        return findings

    doc_epochs = [e for e in (_last_commit_epoch(ROOT / p) for p in contract.doc_paths) if e]
    code_epoch = max(
        (e for e in (_last_commit_epoch(ROOT / p) for p in contract.code_paths) if e),
        default=None,
    )
    if code_epoch and doc_epochs and code_epoch - max(doc_epochs) > COMMIT_TOLERANCE_SECONDS:
        findings.append(
            f"[{contract.id}] drift: committed code is newer than governing docs "
            f"{', '.join(contract.doc_paths)}"
        )
    return findings


def main() -> int:
    parser = argparse.ArgumentParser(description="Documentation drift gate.")
    parser.add_argument(
        "--check",
        action="store_true",
        help="Exit 1 when findings exist (default reports and exits 0).",
    )
    parser.add_argument("--report", action="store_true", help="Markdown report to stdout.")
    parser.add_argument("--json", action="store_true", help="JSON findings to stdout.")
    parser.add_argument("--numbered", action="store_true", help="Number each finding.")
    args = parser.parse_args()

    try:
        contracts = load_contracts()
    except ValueError as exc:
        print(f"[FAIL] doc_drift_check: {exc}", file=sys.stderr)
        return 1

    staged = _changed_files(["--cached"])
    committed = _changed_files(["HEAD^..HEAD"]) if _run_git(["rev-parse", "HEAD"]) else []

    findings: list[str] = []
    for contract in contracts:
        findings.extend(check_stale_references(contract))
        findings.extend(check_drift(contract, staged, committed))

    if args.numbered:
        for index, finding in enumerate(findings, start=1):
            print(f"{index}. {finding}")
    elif args.json:
        print(json.dumps({"findings": findings}, indent=2))
    elif args.report and findings:
        print("# Documentation drift findings\n")
        for finding in findings:
            print(f"- {finding}")
    elif findings:
        for finding in findings:
            print(f"[DRIFT] {finding}")
    else:
        print("[PASS] Documentation in sync with governing contracts.")

    if args.check and findings:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
