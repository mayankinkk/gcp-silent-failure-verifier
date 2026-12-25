from __future__ import annotations

import json
import re
import subprocess

from ..base import Check, Context, Finding, Severity, Status


def _flags(ctx: Context) -> dict[str, str]:
    if not ctx.alloydb_instance or not ctx.alloydb_cluster:
        return {}
    code, out = ctx.run_gcloud(
        "beta", "alloydb", "instances", "describe", ctx.alloydb_instance,
        "--cluster", ctx.alloydb_cluster, "--region", ctx.region, "--format", "json",
    )
    if code != 0:
        return {}
    try:
        return json.loads(out).get("databaseFlags") or {}
    except json.JSONDecodeError:
        return {}


def _cluster_sa(ctx: Context) -> str:
    if not ctx.alloydb_cluster:
        return ""
    _, out = ctx.run_gcloud(
        "beta", "alloydb", "clusters", "describe", ctx.alloydb_cluster,
        "--region", ctx.region, "--format", "value(serviceAccountEmail)",
    )
    return out.strip()


def _has_role(ctx: Context, member: str, role: str) -> bool | None:
    if not member:
        return None
    code, out = ctx.run_gcloud(
        "projects", "get-iam-policy", "--format", "json",
    )
    if code != 0:
        return None
    try:
        policy = json.loads(out)
    except json.JSONDecodeError:
        return None
    for binding in policy.get("bindings", []):
        if binding.get("role") == role and member in (binding.get("members") or []):
            return True
    return False


def _foreign_tables(ctx: Context) -> list[tuple[str, str, str, str]]:
    with ctx.pg_connect() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT c.relname, COALESCE(ft.ftoptions, ARRAY[]::text[])
            FROM pg_foreign_table ft
            JOIN pg_class c ON c.oid = ft.ftrelid
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = 'public'
            ORDER BY c.relname
            """
        )
        rows = cur.fetchall()

    parsed: list[tuple[str, str, str, str]] = []
    for name, opts in rows:
        kv = {}
        for item in opts or []:
            if "=" in item:
                k, v = item.split("=", 1)
                kv[k] = v
        parsed.append((name, kv.get("project", ""), kv.get("dataset", ""), kv.get("table", "")))
    return parsed


def _bq_count(ctx: Context, project: str, dataset: str, table: str) -> int | None:
    from ..base import which

    ref = f"`{project}.{dataset}.{table}`"
    sql = f"SELECT COUNT(*) AS c FROM {ref}"
    bq = which("bq")
    gcloud = which("gcloud")
    attempts: list[list[str]] = []
    if bq:
        attempts.append([bq, "query", "--use_legacy_sql=false", "--project_id", project, "--format=csv", sql])
    if gcloud:
        attempts.append([gcloud, "bigquery", "query", "--use_legacy_sql=false", "--format=value(NUMERIC(1))", sql])
    if not attempts:
        return None
    for cmd in attempts:
        try:
            proc = subprocess.run(
                cmd, capture_output=True, text=True, timeout=ctx.timeout,
            )
        except (FileNotFoundError, subprocess.TimeoutExpired):
            continue
        out = ((proc.stdout or "") + (proc.stderr or "")).strip()
        if proc.returncode != 0:
            continue
        m = re.search(r"-?\d+", out)
        if m:
            return int(m.group())
    return None


def run(ctx: Context) -> list[Finding]:
    findings: list[Finding] = []
    flags = _flags(ctx)
    fdw_on = flags.get("bigquery_fdw.enabled")
    if fdw_on is None:
        findings.append(Finding(
            check_id="fdw_silent_empty",
            status=Status.SKIP,
            title="bigquery_fdw flag not readable",
            detail="Could not read database flags (AlloyDB not configured or gcloud unavailable).",
            severity=Severity.LOW,
        ))
        return findings

    if fdw_on != "on":
        findings.append(Finding(
            check_id="fdw_silent_empty",
            status=Status.FAIL,
            title="bigquery_fdw is disabled",
            detail=f"Database flag bigquery_fdw.enabled = {fdw_on!r}.",
            evidence=f"instance={ctx.alloydb_instance}",
            remediation="Set --database-flags=bigquery_fdw.enabled=on on the AlloyDB primary instance.",
            severity=Severity.CRITICAL,
        ))
        return findings

    findings.append(Finding(
        check_id="fdw_silent_empty",
        status=Status.PASS,
        title="bigquery_fdw enabled",
        detail="Database flag bigquery_fdw.enabled = on.",
        severity=Severity.LOW,
    ))

    sa = _cluster_sa(ctx)
    role_state = _has_role(ctx, sa, "roles/bigquery.readSessionUser")
    if role_state is False:
        findings.append(Finding(
            check_id="fdw_silent_empty",
            status=Status.FAIL,
            title="Cluster SA missing roles/bigquery.readSessionUser",
            detail=(
                "Without readSessionUser the Storage Read API rejects the session and "
                "bigquery_fdw returns ZERO ROWS WITH NO ERROR."
            ),
            evidence=f"serviceAccount={sa}",
            remediation=(
                "gcloud projects add-iam-policy-binding $PROJECT_ID "
                f"--member=serviceAccount:{sa} --role=roles/bigquery.readSessionUser --condition=None"
            ),
            severity=Severity.CRITICAL,
        ))
    elif role_state is True:
        findings.append(Finding(
            check_id="fdw_silent_empty",
            status=Status.PASS,
            title="Cluster SA has roles/bigquery.readSessionUser",
            detail="Prevents the classic silent-empty FDW result.",
            evidence=f"serviceAccount={sa}",
            severity=Severity.LOW,
        ))

    try:
        tables = _foreign_tables(ctx)
    except Exception as exc:
        findings.append(Finding(
            check_id="fdw_silent_empty",
            status=Status.SKIP,
            title="Foreign tables not enumerable",
            detail=f"{type(exc).__name__}: {exc}",
            severity=Severity.LOW,
        ))
        return findings

    if not tables:
        findings.append(Finding(
            check_id="fdw_silent_empty",
            status=Status.WARN,
            title="No foreign tables in public schema",
            detail="Nothing to probe. Pattern 1 may not be deployed.",
            severity=Severity.MEDIUM,
        ))
        return findings

    for name, project, dataset, table in tables:
        if not (project and dataset and table):
            continue
        if dataset.startswith("auraretail") or "." in dataset:
            pass
        try:
            with ctx.pg_connect() as conn, conn.cursor() as cur:
                cur.execute(f'SELECT COUNT(*) FROM public."{name}"')
                fdw_rows = int(cur.fetchone()[0])
        except Exception as exc:
            findings.append(Finding(
                check_id="fdw_silent_empty",
                status=Status.WARN,
                title=f"Could not probe foreign table {name}",
                detail=f"{type(exc).__name__}: {exc}",
                severity=Severity.MEDIUM,
            ))
            continue

        source_dataset = dataset.split(".")[-1] if "." in dataset else dataset
        if "." in dataset:
            findings.append(Finding(
                check_id="fdw_silent_empty",
                status=Status.PASS,
                title=f"4-part Iceberg foreign table readable: {name}",
                detail=f"Returned {fdw_rows} row(s) via dataset={dataset!r}.",
                severity=Severity.LOW,
            ))
            continue

        bq_rows = _bq_count(ctx, project, source_dataset, table)
        if bq_rows is None:
            findings.append(Finding(
                check_id="fdw_silent_empty",
                status=Status.WARN,
                title=f"Source count unavailable for {name}",
                detail="BigQuery did not return a count; probe inconclusive.",
                severity=Severity.MEDIUM,
            ))
            continue

        if fdw_rows == 0 and bq_rows > 0:
            findings.append(Finding(
                check_id="fdw_silent_empty",
                status=Status.FAIL,
                title=f"SILENT EMPTY: {name} returns 0 rows, source has {bq_rows}",
                detail=(
                    "bigquery_fdw returned zero rows while the BigQuery source is non-empty. "
                    "No error is raised - callers see an empty result and proceed."
                ),
                evidence=f"fdw=0, bigquery={bq_rows}, source={project}.{source_dataset}.{table}",
                remediation=(
                    "Verify roles/bigquery.readSessionUser on the cluster SA, "
                    "bigquery_fdw.enabled=on, and the user mapping on bigquery_server."
                ),
                severity=Severity.CRITICAL,
            ))
        else:
            findings.append(Finding(
                check_id="fdw_silent_empty",
                status=Status.PASS,
                title=f"Live probe OK: {name}",
                detail=f"Foreign table returned {fdw_rows} row(s); BigQuery source has {bq_rows}.",
                evidence=f"source={project}.{source_dataset}.{table}",
                severity=Severity.LOW,
            ))
    return findings


CHECK = Check(
    check_id="fdw_silent_empty",
    title="bigquery_fdw silent-empty result",
    failure_mode=(
        "A missing roles/bigquery.readSessionUser binding makes bigquery_fdw return "
        "zero rows with no error, so downstream dashboards and agents read an "
        "empty-but-successful result."
    ),
    run=run,
    tags=("alloydb", "bigquery", "iam", "fdw"),
)
