from __future__ import annotations

import re
import statistics
import time

from ..base import Check, Context, Finding, Severity, Status

NETWORK_BOUND_CLIENT_MS = 20.0
NETWORK_BOUND_RATIO = 10.0

WALL_CLOCK_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("py_perf_counter", re.compile(r"""(?:time\.time\(\)|time\.perf_counter\(\))[\s\S]{0,400}?\.execute\(""")),
    ("py_execute_then_clock", re.compile(r"""\.execute\([\s\S]{0,400}?(?:time\.time\(\)|time\.perf_counter\(\))""")),
    ("datetime_wall_clock", re.compile(r"""datetime\.now\(\)[\s\S]{0,400}?\.execute\(""")),
)


def _client_samples(ctx: Context, n: int = 7) -> list[float]:
    samples: list[float] = []
    with ctx.pg_connect() as conn, conn.cursor() as cur:
        for _ in range(n):
            start = time.perf_counter()
            cur.execute("SELECT 1")
            cur.fetchone()
            samples.append((time.perf_counter() - start) * 1000.0)
    return samples


def _server_ms(ctx: Context) -> float | None:
    with ctx.pg_connect() as conn, conn.cursor() as cur:
        cur.execute("EXPLAIN ANALYZE SELECT 1")
        plan = "\n".join(str(r[0]) for r in cur.fetchall())
    m = re.search(r"Execution Time:\s*([0-9.]+)\s*ms", plan)
    return float(m.group(1)) if m else None


def run(ctx: Context) -> list[Finding]:
    findings: list[Finding] = []

    try:
        samples = _client_samples(ctx)
        server = _server_ms(ctx)
    except Exception as exc:
        findings.append(Finding(
            check_id="latency_rtt_misdiagnosis",
            status=Status.SKIP,
            title="No database connection for latency probe",
            detail=f"{type(exc).__name__}: {exc}",
            severity=Severity.LOW,
        ))
    else:
        client = statistics.median(samples)
        if server is None:
            findings.append(Finding(
                check_id="latency_rtt_misdiagnosis",
                status=Status.WARN,
                title="Could not read server-side execution time",
                detail=f"Client median {client:.1f} ms; EXPLAIN ANALYZE gave no Execution Time.",
                severity=Severity.MEDIUM,
            ))
        else:
            ratio = client / server if server > 0 else float("inf")
            network_floor = max(0.0, client - server)
            evidence = (
                f"client_median={client:.1f}ms (min={min(samples):.1f}, max={max(samples):.1f}), "
                f"server_execution={server:.3f}ms, ratio={ratio:.0f}x, network_floor={network_floor:.1f}ms"
            )
            if client >= NETWORK_BOUND_CLIENT_MS and ratio >= NETWORK_BOUND_RATIO:
                findings.append(Finding(
                    check_id="latency_rtt_misdiagnosis",
                    status=Status.WARN,
                    title="Query latency is network-bound, not query-bound",
                    detail=(
                        "The client round trip is dominated by RTT while the server executes in "
                        "sub-millisecond time. Reading the client wall clock as 'query performance' "
                        "inverts the diagnosis: a 0.23 ms query reads as 336 ms. "
                        "Only EXPLAIN ANALYZE / clock_timestamp() inside the database is trustworthy."
                    ),
                    evidence=evidence,
                    remediation=(
                        "Report Execution Time from EXPLAIN ANALYZE, or measure server-side with "
                        "clock_timestamp() deltas. Never compare client wall clocks across hosts."
                    ),
                    severity=Severity.HIGH,
                ))
            else:
                findings.append(Finding(
                    check_id="latency_rtt_misdiagnosis",
                    status=Status.PASS,
                    title="Client and server latency are consistent",
                    detail="Round trip is not masking the query cost.",
                    evidence=evidence,
                    severity=Severity.LOW,
                ))

    for path in _scan_roots(ctx):
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for kind, pattern in WALL_CLOCK_PATTERNS:
            for match in pattern.finditer(text):
                line_no = text.count("\n", 0, match.start()) + 1
                line = text.splitlines()[line_no - 1]
                if line.strip().startswith(("--", "#")):
                    continue
                findings.append(Finding(
                    check_id="latency_rtt_misdiagnosis",
                    status=Status.WARN,
                    title=f"Client wall clock used around query execution ({kind})",
                    detail=(
                        f"{path}:{line_no} measures elapsed time in the client process. "
                        "This includes network RTT and driver overhead and must not be "
                        "reported as database execution time."
                    ),
                    evidence=line.strip()[:240],
                    remediation="Use EXPLAIN ANALYZE, or clock_timestamp() deltas computed inside the database.",
                    severity=Severity.MEDIUM,
                ))
                break

    if not findings:
        findings.append(Finding(
            check_id="latency_rtt_misdiagnosis",
            status=Status.SKIP,
            title="No latency probe or source roots available",
            detail="Configure a database connection or pass --scan PATH.",
            severity=Severity.LOW,
        ))
    return findings


def _scan_roots(ctx: Context):
    from .plan_match_case import iter_source_files

    return list(iter_source_files(ctx.sql_roots or []))


CHECK = Check(
    check_id="latency_rtt_misdiagnosis",
    title="Client RTT mistaken for query execution time",
    failure_mode=(
        "Latency measured in the client process includes network round trip. On a "
        "high-RTT link a sub-millisecond query reads as hundreds of milliseconds, "
        "so 'slow query' reports point at the wrong layer entirely."
    ),
    run=run,
    tags=("performance", "latency", "network", "misdiagnosis"),
)
