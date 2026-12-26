from __future__ import annotations

import json
import os
import sys
from typing import Any

from .base import Finding, Status
from .checks import BY_ID
from .runner import Report

STATUS_ORDER = {Status.FAIL: 0, Status.WARN: 1, Status.SKIP: 2, Status.PASS: 3}


def _color(text: str, code: str, enabled: bool) -> str:
    return f"\033[{code}m{text}\033[0m" if enabled else text


def _badge(status: Status, enabled: bool) -> str:
    codes = {Status.FAIL: "31;1", Status.WARN: "33;1", Status.PASS: "32", Status.SKIP: "90"}
    return _color(f"[{status.value}]", codes[status], enabled)


def render_text(report: Report, project_id: str, stream=None) -> str:
    stream = stream or sys.stdout
    enabled = hasattr(stream, "isatty") and stream.isatty() and not os.environ.get("NO_COLOR")
    out: list[str] = []
    append = out.append

    append(_color("GCP Silent Failure Verifier", "1;36", enabled))
    append(f"project: {project_id}")
    append("")

    grouped: dict[str, list[Finding]] = {}
    for f in report.findings:
        grouped.setdefault(f.check_id, []).append(f)

    for check_id in report.executed:
        check = BY_ID.get(check_id)
        label = check.title if check else check_id
        findings = grouped.get(check_id, [])
        if not findings:
            continue
        worst = min((f.status for f in findings), key=lambda s: STATUS_ORDER[s])
        append(f"{_badge(worst, enabled)} {label}")
        append(_color(f"  {check.failure_mode if check else ''}", "90", enabled))
        for f in sorted(findings, key=lambda x: STATUS_ORDER[x.status]):
            if f.status is Status.PASS and len(findings) > 1:
                continue
            append(f"  {_badge(f.status, enabled)} {f.title}")
            if f.detail:
                for line in f.detail.splitlines():
                    append(f"        {line}")
            if f.evidence:
                append(_color(f"        evidence: {f.evidence}", "90", enabled))
            if f.remediation and f.status in (Status.FAIL, Status.WARN):
                append(_color(f"        fix: {f.remediation}", "36", enabled))
        append("")

    counts = report.counts()
    append(_color("summary", "1", enabled))
    append(
        f"  FAIL {counts['FAIL']}   WARN {counts['WARN']}   "
        f"PASS {counts['PASS']}   SKIP {counts['SKIP']}"
    )
    if not report.has_verified:
        append(_color(
            "  NOTHING VERIFIED: every check was skipped - this run is not a pass.",
            "31;1", enabled,
        ))
    if report.skipped_checks:
        append(f"  unknown check ids: {', '.join(report.skipped_checks)}")

    text = "\n".join(out) + "\n"
    stream.write(text)
    return text


def render_json(report: Report, project_id: str) -> str:
    payload: dict[str, Any] = {
        "project_id": project_id,
        "counts": report.counts(),
        "executed": report.executed,
        "unknown_checks": report.skipped_checks,
        "passed": not report.has_fail and report.has_verified,
        "verified": report.has_verified,
        "findings": [f.to_dict() for f in report.findings],
    }
    return json.dumps(payload, indent=2) + "\n"
