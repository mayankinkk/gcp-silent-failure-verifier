from __future__ import annotations

import re
from pathlib import Path

from ..base import Check, Context, Finding, Severity, Status

CANONICAL_PLAN_NODES = (
    "columnar scan",
    "custom scan",
    "seq scan",
    "index scan",
    "index only scan",
    "bitmap heap scan",
    "hash join",
    "merge join",
    "nested loop",
    "materialize",
    "gather",
    "sort",
)

PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("sql_position", re.compile(r"position\s*\(\s*'([^']+)'\s+IN\s+([A-Za-z_][\w.\"]*)\)", re.I)),
    ("sql_like", re.compile(r"([A-Za-z_][\w.\"]*)\s+(NOT\s+)?LIKE\s+'%([^%']+)%'", re.I)),
    ("py_in", re.compile(r"""['"]([^'"]+)['"]\s+in\s+([A-Za-z_]\w*)""")),
    ("py_find", re.compile(r"""\.find\(\s*['"]([^'"]+)['"]\s*\)""")),
)

SKIP_DIRS = {".git", ".venv", "node_modules", "__pycache__", ".agents", "dist", "build"}
SCAN_SUFFIXES = {".sql", ".py", ".psql"}


def _norm(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", value.lower())


_CANONICAL_NORMS = {_norm(n): n for n in CANONICAL_PLAN_NODES}


def _mismatched_literal(literal: str) -> str | None:
    canonical = _CANONICAL_NORMS.get(_norm(literal))
    if canonical and literal != canonical:
        return canonical
    return None


def iter_source_files(roots: list[str]):
    for root in roots:
        base = Path(root)
        if not base.exists():
            continue
        if base.is_file():
            yield base
            continue
        for path in base.rglob("*"):
            if not path.is_file() or path.suffix not in SCAN_SUFFIXES:
                continue
            if any(part in SKIP_DIRS for part in path.parts):
                continue
            yield path


def scan_text(text: str, source: str) -> list[Finding]:
    findings: list[Finding] = []
    for line_no, line in enumerate(text.splitlines(), 1):
        stripped = line.strip()
        if stripped.startswith("--") or stripped.startswith("#"):
            continue
        for kind, pattern in PATTERNS:
            for match in pattern.finditer(line):
                literal = match.group(1)
                canonical = _mismatched_literal(literal)
                if not canonical:
                    continue
                findings.append(Finding(
                    check_id="plan_match_case",
                    status=Status.FAIL,
                    title=f"Case-sensitive plan match: {literal!r} vs plan text {canonical!r}",
                    detail=(
                        f"{source}:{line_no} matches the EXPLAIN output case-sensitively "
                        f"({kind}). The planner emits {canonical!r}, so this expression is "
                        "permanently false and the check reports NO forever."
                    ),
                    evidence=stripped[:240],
                    remediation=(
                        "Compare case-insensitively: lower() / ILIKE in SQL, "
                        ".lower() or re.IGNORECASE in Python, or regex_match(x, '(?i)...')."
                    ),
                    severity=Severity.HIGH,
                ))
    return findings


def run(ctx: Context) -> list[Finding]:
    roots = ctx.sql_roots or []
    if not roots:
        return [Finding(
            check_id="plan_match_case",
            status=Status.SKIP,
            title="No source roots configured",
            detail="Pass --scan PATH (repeatable) to enable the static source scan.",
            severity=Severity.LOW,
        )]

    findings: list[Finding] = []
    scanned = 0
    for path in iter_source_files(roots):
        scanned += 1
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        findings.extend(scan_text(text, str(path)))

    if not findings:
        findings.append(Finding(
            check_id="plan_match_case",
            status=Status.PASS,
            title=f"No case-sensitive plan-node matches in {scanned} file(s)",
            detail=f"Scanned: {', '.join(roots)}",
            severity=Severity.LOW,
        ))
    return findings


CHECK = Check(
    check_id="plan_match_case",
    title="Case-sensitive EXPLAIN plan matching",
    failure_mode=(
        "Verification SQL and Python match plan output with position('ColumnarScan' IN ...) "
        "or 'ColumnarScan' in plan. The planner emits 'columnar scan', so the expression is "
        "always false and the assertion reports NO regardless of real behaviour."
    ),
    run=run,
    tags=("verification", "sql", "python", "false-negative"),
)
