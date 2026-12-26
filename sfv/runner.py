from __future__ import annotations

from dataclasses import dataclass, field

from .base import Check, Context, Finding, Status
from .checks import ALL, BY_ID


@dataclass
class Report:
    findings: list[Finding] = field(default_factory=list)
    executed: list[str] = field(default_factory=list)
    skipped_checks: list[str] = field(default_factory=list)

    def counts(self) -> dict[str, int]:
        tally = {s.value: 0 for s in Status}
        for f in self.findings:
            tally[f.status.value] += 1
        return tally

    @property
    def has_fail(self) -> bool:
        return any(f.status is Status.FAIL for f in self.findings)

    @property
    def has_warn(self) -> bool:
        return any(f.status is Status.WARN for f in self.findings)

    @property
    def has_verified(self) -> bool:
        """True only if at least one finding actually verified something.

        SKIP means *not checked*; a report of nothing but SKIPs is not a pass.
        """
        return any(f.status is not Status.SKIP for f in self.findings)


def select(check_ids: list[str] | None) -> tuple[list[Check], list[str]]:
    if not check_ids:
        return list(ALL), []
    chosen, unknown = [], []
    for cid in check_ids:
        check = BY_ID.get(cid)
        if check is None:
            unknown.append(cid)
        else:
            chosen.append(check)
    return chosen, unknown


def run_checks(ctx: Context, check_ids: list[str] | None = None) -> Report:
    checks, unknown = select(check_ids)
    report = Report(skipped_checks=unknown)
    for check in checks:
        report.executed.append(check.check_id)
        report.findings.extend(check.execute(ctx))
    return report
