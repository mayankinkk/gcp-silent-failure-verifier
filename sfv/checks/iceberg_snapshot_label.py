from __future__ import annotations

import re

from ..base import Check, Context, Finding, Severity, Status
from .plan_match_case import SCAN_SUFFIXES, SKIP_DIRS, iter_source_files

PATTERNS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    (
        "first_snapshot_as_latest",
        re.compile(r"""\.?snapshots\s*\(\s*\)\s*\[\s*0\s*\]"""),
        "snapshots()[0] is the OLDEST snapshot, not the latest.",
    ),
    (
        "first_snapshot_as_latest",
        re.compile(r"""\.snapshots\s*\[\s*0\s*\]"""),
        "snapshots[0] is the OLDEST snapshot, not the latest.",
    ),
    (
        "first_snapshot_as_latest",
        re.compile(r"""latest\s*(?:snapshot)?\s*=\s*[^#\n]*\.snapshots\s*\(\s*\)""", re.I),
        "Assigning the raw snapshots() collection to a 'latest' variable.",
    ),
    (
        "index_derived_version_label",
        re.compile(r"""v\s*\{\s*(?:i\s*\+\s*1|idx\s*\+\s*1|index\s*\+\s*1)\s*\}"""),
        "Version label derived from list index, which does not track snapshot order.",
    ),
    (
        "hardcoded_snapshot_one",
        re.compile(r"""snapshot_id\s*(?:==|eq)\s*1\b"""),
        "Assuming snapshot_id 1 is the current version.",
    ),
    (
        "assume_single_snapshot",
        re.compile(r"""len\s*\(\s*[^)\n]*\.snapshots\s*\(\s*\)\s*\)\s*(?:==|<)\s*1""", re.I),
        "Assuming the metadata exposes only one snapshot.",
    ),
)


def run(ctx: Context) -> list[Finding]:
    roots = ctx.sql_roots or []
    if not roots:
        return [Finding(
            check_id="iceberg_snapshot_label",
            status=Status.SKIP,
            title="No source roots configured",
            detail="Pass --scan PATH (repeatable) to enable the static source scan.",
            severity=Severity.LOW,
        )]

    findings: list[Finding] = []
    scanned = 0
    for path in iter_source_files(roots):
        if path.suffix not in SCAN_SUFFIXES:
            continue
        scanned += 1
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for line_no, line in enumerate(text.splitlines(), 1):
            stripped = line.strip()
            if stripped.startswith(("--", "#")):
                continue
            for kind, pattern, explanation in PATTERNS:
                if not pattern.search(line):
                    continue
                findings.append(Finding(
                    check_id="iceberg_snapshot_label",
                    status=Status.FAIL,
                    title=f"Iceberg snapshot mislabeling: {kind}",
                    detail=(
                        f"{path}:{line_no} — {explanation} BigLake's LoadTableResponse "
                        "returns a single snapshot, so index- and first-element-derived "
                        "labels silently point at stale history."
                    ),
                    evidence=stripped[:240],
                    remediation=(
                        "Order by committed_at DESC and take the first row, or read "
                        "current-snapshot from table metadata (metadata.current_snapshot_id) "
                        "rather than list position."
                    ),
                    severity=Severity.HIGH,
                ))

    if not findings:
        findings.append(Finding(
            check_id="iceberg_snapshot_label",
            status=Status.PASS,
            title=f"No snapshot-ordering assumptions found in {scanned} file(s)",
            detail=f"Scanned: {', '.join(roots)}",
            severity=Severity.LOW,
        ))
    return findings


CHECK = Check(
    check_id="iceberg_snapshot_label",
    title="Iceberg snapshot identity derived from list position",
    failure_mode=(
        "Code takes snapshots()[0] or derives a v1/v2 label from a list index. "
        "BigLake returns a single snapshot in LoadTableResponse, so the 'latest' "
        "label is stale and time-travel evidence points at the wrong version."
    ),
    run=run,
    tags=("iceberg", "biglake", "time-travel", "false-negative"),
)
