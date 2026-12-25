from __future__ import annotations

from ..base import Check, Context, Finding, Severity, Status


def _relation_rows(ctx: Context) -> tuple[list[str], list[dict[str, object]]]:
    with ctx.pg_connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT * FROM g_columnar_relations")
        cols = [d.name for d in cur.description or []]
        rows = [dict(zip(cols, r)) for r in cur.fetchall()]
    return cols, rows


def _pick(row: dict[str, object], *names: str) -> object:
    lower = {k.lower(): v for k, v in row.items()}
    for n in names:
        if n in lower:
            return lower[n]
    return None


def _plan_node(ctx: Context, sql: str) -> tuple[str, str]:
    with ctx.pg_connect() as conn, conn.cursor() as cur:
        cur.execute(f"EXPLAIN ANALYZE {sql}")
        plan = "\n".join(str(r[0]) for r in cur.fetchall())
    return plan, plan.lower()


def run(ctx: Context) -> list[Finding]:
    findings: list[Finding] = []
    try:
        cols, rows = _relation_rows(ctx)
    except Exception as exc:
        return [Finding(
            check_id="columnar_cache_empty",
            status=Status.SKIP,
            title="g_columnar_relations not readable",
            detail=f"{type(exc).__name__}: {exc}",
            severity=Severity.LOW,
        )]

    if not rows:
        return [Finding(
            check_id="columnar_cache_empty",
            status=Status.WARN,
            title="No columnar relations registered",
            detail="google_columnar_engine_add has never been run against this instance.",
            remediation="Run google_columnar_engine_add(relname => '<table>'); then verify block_count_in_cc > 0.",
            severity=Severity.MEDIUM,
        )]

    empty_but_usable: list[str] = []
    healthy: list[str] = []
    for row in rows:
        rel = _pick(row, "relation_name", "relname", "relation", "table_name", "name")
        status = str(_pick(row, "status", "state") or "")
        blocks = _pick(row, "block_count_in_cc", "block_count", "cc_block_count")
        try:
            block_n = int(blocks) if blocks is not None else None
        except (TypeError, ValueError):
            block_n = None

        if block_n == 0 and status.lower() == "usable":
            empty_but_usable.append(str(rel))
        elif block_n and block_n > 0:
            healthy.append(f"{rel}({block_n})")

    if empty_but_usable:
        findings.append(Finding(
            check_id="columnar_cache_empty",
            status=Status.FAIL,
            title=f"status=Usable but block_count_in_cc=0 for {len(empty_but_usable)} relation(s)",
            detail=(
                "The columnar catalog reports the relation as Usable while holding ZERO blocks. "
                "Queries still run - just uncached - so the status column alone is a false positive. "
                "Observed impact: 336 ms scans reported as 'cached', resolved to 0.23 ms after refresh."
            ),
            evidence=", ".join(empty_but_usable),
            remediation=(
                "SELECT google_columnar_engine_refresh(); then re-check block_count_in_cc > 0. "
                "Treat block_count_in_cc, not status, as the cache-health signal."
            ),
            severity=Severity.HIGH,
        ))

    if healthy:
        findings.append(Finding(
            check_id="columnar_cache_empty",
            status=Status.PASS,
            title=f"{len(healthy)} columnar relation(s) hold cached blocks",
            detail=", ".join(healthy),
            severity=Severity.LOW,
        ))

    if not empty_but_usable and not healthy:
        findings.append(Finding(
            check_id="columnar_cache_empty",
            status=Status.WARN,
            title="Columnar relations present but block_count_in_cc unreadable",
            detail=f"Columns found: {', '.join(cols)}",
            severity=Severity.MEDIUM,
        ))

    sample = healthy[0].split("(")[0] if healthy else (empty_but_usable[0] if empty_but_usable else None)
    if sample:
        try:
            _, lowered = _plan_node(ctx, f'SELECT COUNT(*) FROM public."{sample}"')
        except Exception as exc:
            findings.append(Finding(
                check_id="columnar_cache_empty",
                status=Status.WARN,
                title="EXPLAIN ANALYZE probe failed",
                detail=f"{type(exc).__name__}: {exc}",
                severity=Severity.MEDIUM,
            ))
        else:
            has_cc = "custom scan (columnar scan)" in lowered
            findings.append(Finding(
                check_id="columnar_cache_empty",
                status=Status.PASS if has_cc else Status.WARN,
                title="Columnar plan node present" if has_cc else "Plan did not choose columnar scan",
                detail=(
                    f"EXPLAIN ANALYZE on {sample} {'includes' if has_cc else 'lacks'} "
                    "Custom Scan (columnar scan)."
                ),
                evidence="match=case-insensitive",
                severity=Severity.LOW if has_cc else Severity.MEDIUM,
            ))
    return findings


CHECK = Check(
    check_id="columnar_cache_empty",
    title="Columnar cache reports Usable with zero cached blocks",
    failure_mode=(
        "google_columnar_engine_add can succeed while leaving block_count_in_cc = 0. "
        "status still reads Usable, so cache health checks based on status alone pass "
        "while every scan is uncached."
    ),
    run=run,
    tags=("alloydb", "columnar", "performance"),
)
