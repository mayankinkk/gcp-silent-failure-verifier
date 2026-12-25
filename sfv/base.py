from __future__ import annotations

import enum
import os
import shutil
from dataclasses import dataclass, field
from typing import Any, Callable

_GCLOUD_CANDIDATES = (
    os.path.expanduser("~/.local/bin/gcloud"),
    os.path.expanduser("~/google-cloud-sdk/bin/gcloud"),
    "/usr/lib/google-cloud-sdk/bin/gcloud",
)


def which(name: str) -> str | None:
    found = shutil.which(name)
    if found:
        return found
    if name == "gcloud":
        for candidate in _GCLOUD_CANDIDATES:
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                return candidate
    if name == "bq":
        for base in (
            os.path.expanduser("~/.local/bin"),
            os.path.expanduser("~/google-cloud-sdk/bin"),
            "/usr/lib/google-cloud-sdk/bin",
        ):
            candidate = os.path.join(base, "bq")
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                return candidate
    return None


class Status(str, enum.Enum):
    PASS = "PASS"
    FAIL = "FAIL"
    WARN = "WARN"
    SKIP = "SKIP"


class Severity(str, enum.Enum):
    CRITICAL = "CRITICAL"
    HIGH = "HIGH"
    MEDIUM = "MEDIUM"
    LOW = "LOW"


@dataclass
class Finding:
    check_id: str
    status: Status
    title: str
    detail: str
    evidence: str = ""
    remediation: str = ""
    severity: Severity = Severity.MEDIUM

    def to_dict(self) -> dict[str, Any]:
        return {
            "check_id": self.check_id,
            "status": self.status.value,
            "severity": self.severity.value,
            "title": self.title,
            "detail": self.detail,
            "evidence": self.evidence,
            "remediation": self.remediation,
        }


@dataclass
class Context:
    project_id: str
    region: str = "us-central1"
    alloydb_cluster: str | None = None
    alloydb_instance: str | None = None
    bigquery_dataset: str | None = None
    lakehouse_catalog: str | None = None
    context_set: str | None = None
    context_set_location: str = "us"
    sql_roots: list[str] = field(default_factory=list)
    pg_dsn: dict[str, Any] | None = None
    timeout: int = 60

    def run_gcloud(self, *args: str, check: bool = False) -> tuple[int, str]:
        import subprocess

        binary = which("gcloud")
        if not binary:
            return 127, "gcloud not found on PATH"
        cmd = [binary, *args, "--project", self.project_id]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=self.timeout,
            )
        except subprocess.TimeoutExpired:
            return 124, f"gcloud timed out after {self.timeout}s: {' '.join(cmd)}"
        out = (proc.stdout or "") + (proc.stderr or "")
        if check and proc.returncode != 0:
            return proc.returncode, out.strip()
        return proc.returncode, out.strip()

    def pg_connect(self):
        import psycopg

        if not self.pg_dsn:
            raise RuntimeError(
                "No AlloyDB connection configured. Set --pg-host/--pg-user/--pg-password "
                "or SFV_PG_* environment variables."
            )
        return psycopg.connect(
            autocommit=True,
            connect_timeout=self.timeout,
            **self.pg_dsn,
        )


CheckFn = Callable[[Context], list[Finding]]


@dataclass
class Check:
    check_id: str
    title: str
    failure_mode: str
    run: CheckFn
    tags: tuple[str, ...] = ()

    def execute(self, ctx: Context) -> list[Finding]:
        try:
            findings = self.run(ctx)
        except Exception as exc:
            return [
                Finding(
                    check_id=self.check_id,
                    status=Status.SKIP,
                    title=self.title,
                    detail=f"Check could not run: {type(exc).__name__}: {exc}",
                    severity=Severity.LOW,
                )
            ]
        for f in findings:
            if not f.check_id:
                f.check_id = self.check_id
        return findings
