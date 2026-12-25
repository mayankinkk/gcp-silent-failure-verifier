from __future__ import annotations

import re

from ..base import Check, Context, Finding, Severity, Status
from .plan_match_case import iter_source_files

TABLE_RE = re.compile(r"`?([A-Za-z_][\w-]*\.[A-Za-z_][\w-]*(?:\.[A-Za-z_][\w-]*)?)`?")
SYSTEM_TIME_RE = re.compile(r"FOR\s+SYSTEM_TIME\s+(?:AS\s+OF\s+)?", re.I)
SYSTEM_VERSION_RE = re.compile(r"FOR\s+SYSTEM_VERSION\s+AS\s+OF", re.I)
NO_AS_OF_RE = re.compile(r"FOR\s+SYSTEM_TIME\s+(?!AS\s+OF)", re.I)
BARE_TS_RE = re.compile(
    r"FOR\s+SYSTEM_TIME\s+AS\s+OF\s+(?![\"']|\bTIMESTAMP\b|\bDATETIME\b|\bDATE\b|\bCURRENT_)",
    re.I,
)
WINDOW_RE = re.compile(r"FOR\s+SYSTEM_TIME\s+AS\s+OF\s+[\w:\-.' ]+?\s+BETWEEN", re.I)
CLUSTER_FUNCS = re.compile(
    r"\b(?:COUNT|SUM|AVG|MIN|MAX|ARRAY_AGG|STRING_AGG|ANY_VALUE|APPROX_COUNT_DISTINCT)\s*\(",
    re.I,
)
SQL_STARTERS = re.compile(r"\b(SELECT|CREATE|INSERT|UPDATE|DELETE|MERGE|WITH)\b", re.I)


def _split_statements(text: str) -> list[str]:
    parts, buf, depth, in_str, quote = [], [], 0, False, ""
    i = 0
    while i < len(text):
        ch = text[i]
        if in_str:
            buf.append(ch)
            if ch == quote:
                in_str = False
            i += 1
            continue
        if ch in ("'", '"'):
            in_str, quote = True, ch
            buf.append(ch)
            i += 1
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
        elif ch == ";" and depth == 0:
            stmt = "".join(buf).strip()
            if stmt:
                parts.append(stmt)
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def _table_key(raw: str) -> str:
    return raw.strip("`").lower()


def _strip_comments(text: str) -> str:
    out: list[str] = []
    in_str, quote = False, ""
    i = 0
    while i < len(text):
        ch = text[i]
        if in_str:
            out.append(ch)
            if ch == quote:
                in_str = False
            i += 1
            continue
        if ch in ("'", '"'):
            in_str, quote = True, ch
            out.append(ch)
            i += 1
            continue
        if ch == "-" and text[i:i + 2] == "--":
            while i < len(text) and text[i] != "\n":
                i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def analyse_statement(raw: str) -> list[Finding]:
    stmt = _strip_comments(raw).strip()
    findings: list[Finding] = []
    if not SQL_STARTERS.search(stmt):
        return findings
    if not TABLE_RE.search(stmt):
        return findings

    if SYSTEM_VERSION_RE.search(stmt):
        findings.append(Finding(
            check_id="bq_timetravel",
            status=Status.FAIL,
            title="BigQuery does not accept FOR SYSTEM_VERSION AS OF",
            detail="PostgreSQL syntax. BigQuery rejects the whole statement; the query never runs.",
            evidence=stmt[:240],
            remediation="Rewrite as FOR SYSTEM_TIME AS OF <timestamp expression>.",
            severity=Severity.HIGH,
        ))

    if NO_AS_OF_RE.search(stmt):
        findings.append(Finding(
            check_id="bq_timetravel",
            status=Status.FAIL,
            title="FOR SYSTEM_TIME without AS OF",
            detail="Truncated time-travel clause; BigQuery rejects the statement.",
            evidence=stmt[:240],
            remediation="Write FOR SYSTEM_TIME AS OF <timestamp expression>.",
            severity=Severity.HIGH,
        ))

    if BARE_TS_RE.search(stmt) and not WINDOW_RE.search(stmt):
        findings.append(Finding(
            check_id="bq_timetravel",
            status=Status.WARN,
            title="Bare timestamp in FOR SYSTEM_TIME AS OF",
            detail=(
                "A literal without TIMESTAMP/DATETIME keyword is interpreted in the session "
                "timezone, silently shifting the snapshot by the UTC offset "
                "(observed: +8h)."
            ),
            evidence=stmt[:240],
            remediation="Write TIMESTAMP '2026-01-01 00:00:00 UTC' explicitly.",
            severity=Severity.MEDIUM,
        ))

    tables: dict[str, list[tuple[int, int, bool]]] = {}
    for m in TABLE_RE.finditer(stmt):
        key = _table_key(m.group(1))
        if "." not in key:
            continue
        tail = stmt[m.end(): m.end() + 160]
        with_as_of = bool(re.match(r"\s*FOR\s+SYSTEM_TIME\s+AS\s+OF", tail, re.I))
        tables.setdefault(key, []).append((m.start(), m.end(), with_as_of))

    for key, occurrences in tables.items():
        if len(occurrences) < 2:
            continue
        seen_with = [o for o in occurrences if o[2]]
        seen_without = [o for o in occurrences if not o[2]]
        if seen_with and seen_without:
            findings.append(Finding(
                check_id="bq_timetravel",
                status=Status.FAIL,
                title=f"Same table referenced with and without time travel: {key}",
                detail=(
                    "BigQuery rejects a statement that uses the same table both with and "
                    "without FOR SYSTEM_TIME AS OF. The query fails before any row is read, "
                    "so the audit silently returns nothing."
                ),
                evidence=f"{len(seen_with)} with AS OF, {len(seen_without)} without :: {stmt[:200]}",
                remediation=(
                    "SELECT the time-travelled rows into a temp table first, then join the "
                    "temp table against the current snapshot in a second statement."
                ),
                severity=Severity.HIGH,
            ))
    return findings


def run(ctx: Context) -> list[Finding]:
    roots = ctx.sql_roots or []
    if not roots:
        return [Finding(
            check_id="bq_timetravel",
            status=Status.SKIP,
            title="No source roots configured",
            detail="Pass --scan PATH (repeatable) to enable the static SQL scan.",
            severity=Severity.LOW,
        )]

    findings: list[Finding] = []
    scanned = 0
    for path in iter_source_files(roots):
        if path.suffix != ".sql":
            continue
        scanned += 1
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for stmt in _split_statements(_strip_comments(text)):
            for finding in analyse_statement(stmt):
                finding.detail = f"{path.name}: {finding.detail}"
                findings.append(finding)

    if not findings:
        findings.append(Finding(
            check_id="bq_timetravel",
            status=Status.PASS,
            title=f"No time-travel syntax faults in {scanned} SQL file(s)",
            detail=f"Scanned: {', '.join(roots)}",
            severity=Severity.LOW,
        ))
    return findings


CHECK = Check(
    check_id="bq_timetravel",
    title="BigQuery time-travel statement faults",
    failure_mode=(
        "A single statement that reads one table both with and without "
        "FOR SYSTEM_TIME AS OF is rejected outright, and FOR SYSTEM_VERSION / bare "
        "timestamps are rejected or silently shift the snapshot by the UTC offset."
    ),
    run=run,
    tags=("bigquery", "time-travel", "sql", "false-negative"),
)
