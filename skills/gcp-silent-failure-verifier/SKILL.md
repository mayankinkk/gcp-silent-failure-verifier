---
name: gcp-silent-failure-verifier
description: >-
  Audit a live GCP agentic data stack for silent failures — empty-but-successful
  query results, false-positive cache status, assertions that can never pass, and
  latency misattributed to the wrong layer. Run this before trusting any
  verification output, benchmark, or "completed" enrichment status. Use when the
  user asks to verify a GCP data stack, debug a suspicious pass/fail result,
  check bigquery_fdw / AlloyDB columnar / Dataplex enrichment health, or asks
  "why is this check always NO / why is this query slow / did enrichment
  actually run".
---

# GCP Silent Failure Verifier

You are running an audit whose entire premise is: **a green result is not evidence
unless you know the check can actually fail.**

Most GCP integration failures do not raise. They return zero rows, report `Usable`
with an empty cache, print `NO` forever, or report a network round trip as query
execution time. Your job is to find those before the user acts on them.

## Iron Rules

1. **Never report PASS without evidence.** Every PASS in the output carries the
   measured value (`block_count_in_cc=4096`, `client_median=0.4ms`, row counts).
   Quote it back to the user.
2. **Never invent SQL or column names.** Read `g_columnar_relations`,
   `pg_foreign_table`, and `information_schema.columns` live before writing a
   probe. The columnar catalog uses `relation_name`, not `relname`.
3. **Never use client wall clock as a performance result.** If
   `latency_rtt_misdiagnosis` fires, the query timing you were about to quote is
   invalid. Re-measure with `EXPLAIN ANALYZE`.
4. **Never treat "task created" as "work done."** An enrichment job that exists
   with zero `changeRequests` is a failure, not progress.
5. **Never commit or print secrets.** Pass credentials via environment variables
   (`SFV_PG_PASSWORD`, `ALLOYDB_PASSWORD`); never hard-code them or echo them.
6. **Exit code is the contract:** `0` clean (and at least one check verified
   something), `1` FAIL present, `2` usage error, `--strict` with WARN, **or
   nothing verified (every finding is SKIP)**. Do not declare success on a
   non-zero exit — and never call an all-SKIP run a pass.

## How to Run

```bash
python -m venv .venv && .venv/bin/pip install -e ".[dev]"

# Static-only (no cloud or database access) — always safe to run first
sfv --project "$PROJECT_ID" --no-database --scan ./sql --scan ./scripts

# Full audit against a live stack
sfv \
  --project "$PROJECT_ID" --region us-central1 \
  --cluster "$ALLOYDB_CLUSTER_ID" --instance "$ALLOYDB_INSTANCE_ID" \
  --context-set "$CONTEXT_SET_ID" \
  --pg-host 127.0.0.1 --pg-port 5432 --pg-db postgres \
  --pg-user "$ALLOYDB_USER" --pg-password "$ALLOYDB_PASSWORD" \
  --scan ./sql --scan ./scripts --json
```

`--json` is required when you need to consume results programmatically.
`--list-checks` prints the catalogue. `--check ID` narrows to one check.
`--no-database` skips every live probe. If every check ends up SKIP (e.g.
`--no-database` with no `--scan`), the run exits `2` with `"passed": false` —
that is not a pass.

## The Checks

| id | Failure mode it catches | Typical signal |
|---|---|---|
| `fdw_silent_empty` | `bigquery_fdw` returns 0 rows with no error | missing `roles/bigquery.readSessionUser` on the cluster SA |
| `columnar_cache_empty` | cache reports `Usable` while holding 0 blocks | `status` green, `block_count_in_cc = 0` |
| `plan_match_case` | assertion permanently false | `position('ColumnarScan' IN plan)` vs plan text `columnar scan` |
| `iceberg_snapshot_label` | "latest" snapshot actually stale | `snapshots()[0]`, `v{i+1}`, `snapshot_id == 1` |
| `latency_rtt_misdiagnosis` | RTT reported as query cost | `client_median` ≫ `server_execution`, ratio in the thousands |
| `enrichment_empty` | enrichment never staged work | 200 from documented `changeRequests` with 0 items **and** an `agentTasks` entry for the context set; 403/404 are WARNs, never FAILs |
| `bq_timetravel` | statement rejected or snapshot shifted | mixed `FOR SYSTEM_TIME`, `FOR SYSTEM_VERSION`, bare timestamps |

## Decision Flow

1. **Run static first** (`--no-database --scan ...`). It is free and finds three
   of the seven classes outright.
2. **Run live second.** Database checks need a reachable AlloyDB (Auth Proxy on
   `127.0.0.1:5432` is the usual path).
3. **Interpret SKIP correctly.** SKIP means *not checked*, never *fine*. Always
   tell the user which checks were skipped and why.
4. **Triage by severity:** `CRITICAL` (silent-empty / disabled FDW) → fix now;
   `HIGH` (false assertion, zero change requests) → fix before trusting results;
   `WARN` (latency, wall clock) → correct the measurement method.
5. **Re-run the same command after each fix** and diff the output. A fix that does
   not change the finding was not the cause.

## Known Traps This Tool Exists For

- **`gcloud bigquery query` is not a command** — use `bq query`. The verifier
  falls back between both, but your own scripts will not.
- **Case matters in plan text.** Match case-insensitively (`lower()`, `ILIKE`,
  `(?i)`) or the check reports `NO` forever.
- **`google_columnar_engine_add` returning success proves nothing.** Verify
  `block_count_in_cc > 0`; if it is `0`, run `google_columnar_engine_refresh()`.
- **High-RTT links invert diagnosis.** A 0.23 ms query can measure as 336 ms in
  the client. Only `EXPLAIN ANALYZE` / `clock_timestamp()` is trustworthy.

## When the Audit Fails

Report to the user, in this order: the failing check id, the measured evidence,
the remediation string from the finding, and which checks were skipped. Then ask
whether to apply the fix. Never apply IAM, schema, or flag changes without
explicit confirmation.
