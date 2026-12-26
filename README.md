# GCP Silent Failure Verifier

**A CLI that audits a live GCP agentic data stack for the failures that never raise an error.**

Most GCP integrations do not break loudly. They return **zero rows and a success
code**, report a cache as **`Usable` while holding no blocks**, print **`NO`
forever** because of a case-sensitive string match, and report a **300 ms network
round trip as a 336 ms query**. Every one of those produces a green-looking
verification report that is wrong.

This tool exists because all seven of those failure modes were hit for real while
building a five-project Google Cloud agentic data science series — and each one
was invisible until someone read the underlying measurement.

```bash
sfv --project my-project --no-database --scan ./sql --scan ./scripts
```

---

## The seven checks

| Check id | Failure mode | How it is caught |
|---|---|---|
| `fdw_silent_empty` | `bigquery_fdw` returns **0 rows with no error** when the cluster SA lacks `roles/bigquery.readSessionUser` | Verifies the IAM binding *and* runs a live probe comparing `SELECT COUNT(*)` on the foreign table against `bq query` on the BigQuery source |
| `columnar_cache_empty` | Columnar engine reports `status = Usable` while `block_count_in_cc = 0`, so every scan is uncached | Reads `g_columnar_relations` for **both** columns, then confirms with a case-insensitive `EXPLAIN ANALYZE` for `Custom Scan (columnar scan)` |
| `plan_match_case` | Verification assertions that are **permanently false** | Scans `.sql` / `.py` for `position('ColumnarScan' IN …)`, `'ColumnarScan' in plan`, `LIKE '%…%'` where the literal differs from the planner's spelling only by case or spacing |
| `iceberg_snapshot_label` | "Latest" snapshot that is actually stale | Flags `snapshots()[0]`, `v{i+1}` labels, `snapshot_id == 1`, and `len(snapshots()) == 1` assumptions |
| `latency_rtt_misdiagnosis` | **Round trip reported as query execution time** | Measures client median (`SELECT 1`) against server `EXPLAIN ANALYZE` execution time; also flags `time.time()` / `perf_counter()` wrapped around `.execute()` |
| `enrichment_empty` | Enrichment reported running while **`changeRequests` is empty** | Probes the **documented** location-scoped `changeRequests` + `agentTasks` REST collections; **FAIL only when a task for the context set exists and staged nothing** — 403 is an IAM WARN, 404 is an unverifiable WARN, never a FAIL |
| `bq_timetravel` | Statement rejected, or snapshot silently shifted by the UTC offset | Finds the same table used **with and without** `FOR SYSTEM_TIME AS OF` in one statement, `FOR SYSTEM_VERSION` (PostgreSQL syntax), and bare timestamps |

Static checks (3, 4, 7 and the source half of 5) run with **no cloud or database
access at all**. Live checks (1, 2, 5, 6) need an AlloyDB connection and `gcloud`
credentials.

---

## Install

```bash
python -m venv .venv
.venv/bin/pip install -e ".[dev]"
```

Requirements: Python ≥ 3.10, `psycopg` 3, and for the live checks `gcloud` /
`bq` on your PATH plus an AlloyDB Auth Proxy on `127.0.0.1:5432`.

## Usage

```bash
# 1. Static only — safe anywhere, no credentials touched
sfv --project "$PROJECT_ID" --no-database --scan ./sql --scan ./scripts

# 2. Full audit against a live stack
sfv \
  --project "$PROJECT_ID" --region us-central1 \
  --cluster "$ALLOYDB_CLUSTER_ID" --instance "$ALLOYDB_INSTANCE_ID" \
  --context-set "$CONTEXT_SET_ID" \
  --pg-host 127.0.0.1 --pg-port 5432 --pg-db postgres \
  --pg-user "$ALLOYDB_USER" --pg-password "$ALLOYDB_PASSWORD" \
  --scan ./sql --scan ./scripts

# 3. Machine-readable
sfv --project "$PROJECT_ID" --no-database --scan ./sql --json
```

| Flag | Purpose |
|---|---|
| `--scan PATH` | File or directory to scan for static defects (repeatable) |
| `--check ID` | Run only these checks (repeatable) |
| `--list-checks` | Print the catalogue with failure-mode descriptions |
| `--json` | Emit a JSON report instead of the terminal report |
| `--strict` | Treat `WARN` as a failing exit code |
| `--no-database` | Skip every live probe |
| `--timeout SEC` | Per-command timeout (default 60) |

Environment equivalents: `PROJECT_ID`, `REGION`, `ALLOYDB_CLUSTER_ID`,
`ALLOYDB_INSTANCE_ID`, `BQ_DATASET`, `SFV_CONTEXT_SET`, `SFV_PG_HOST`,
`SFV_PG_PORT`, `SFV_PG_DB`, `SFV_PG_USER`, `SFV_PG_PASSWORD`.

### Exit codes

| Code | Meaning |
|---|---|
| `0` | No `FAIL` findings **and at least one check actually verified something** (a `WARN` still requires `--strict` to fail) |
| `1` | At least one `FAIL` |
| `2` | Usage error, unknown check id, `--strict` with `WARN`, **or nothing verified (every finding is `SKIP`) |

**`SKIP` is never a pass.** It means *not checked*. A run where every check was
skipped exits `2`, reports `"passed": false` / `"verified": false` in JSON, and
prints `NOTHING VERIFIED` in the text summary. The report always says which
checks were skipped and why.

---

## Sample output

A real audit against a live project:

```
[PASS] bigquery_fdw silent-empty result
[PASS] Columnar cache reports Usable with zero cached blocks
[PASS] Case-sensitive EXPLAIN plan matching
  [PASS] No case-sensitive plan-node matches in 22 file(s)
[PASS] Iceberg snapshot identity derived from list position
[PASS] BigQuery time-travel statement faults

[WARN] Client RTT mistaken for query execution time
  [WARN] Query latency is network-bound, not query-bound
        evidence: client_median=307.7ms, server_execution=0.084ms,
                  ratio=3664x, network_floor=307.7ms

[FAIL] Semantic enrichment staged zero change requests
  [FAIL] Enrichment task exists but staged ZERO change requests
        evidence: GET .../v1/projects/P/locations/us/changeRequests -> 200
                  GET .../v1/projects/P/locations/us/agentTasks -> 200
        fix: Do not report the enrichment as complete. Re-run the task from
             Knowledge Studio and confirm changeRequests > 0 (or job output)
             before scoring.

summary
  FAIL 1   WARN 3   PASS 8   SKIP 0
```

Classification rules for `enrichment_empty` (the endpoints are the
**documented** location-scoped collections, not guesses):

| Probe result | Verdict |
|---|---|
| HTTP 401/403 | `WARN` — IAM blocked the probe; says nothing about enrichment |
| HTTP 404/405/400 on `changeRequests` | `WARN` — endpoint absent on this API build; cannot verify |
| 200 with items | `PASS` |
| 200 with 0 items **and** an `agentTasks` entry references the context set | `FAIL` — task exists, staged nothing |
| 200 with 0 items, no matching task | `SKIP` — nothing was supposed to stage work |
| transport error / unparseable body | `SKIP` |

That `3664x` ratio is the whole point of the latency check: the database
executes `SELECT 1` in **0.084 ms** while the client observes **307.7 ms**. Any
timing taken in the client process on this link is measuring the network, not
the query — which is exactly how a 0.23 ms query got reported as 336 ms during
the original lab.

---

## Evidence it works

```bash
.venv/bin/python -m pytest -q      # 31 passed
```

The test suite contains two fixtures that encode the defects as they originally
existed:

- `tests/fixtures/defective.sql` — `FOR SYSTEM_VERSION AS OF`, mixed time travel
  on one table, a bare timestamp
- `tests/fixtures/defective.py` — `"ColumnarScan" in plan_text`,
  `snapshots()[0]`, `v{i+1}`, `time.time()` around `.execute()`

Against those fixtures the verifier reports **9 FAIL / 3 WARN** (the live checks
report `SKIP`, never a fake pass). Against the patched, real project sources it
reports **0 FAIL**. That pair of results is the regression guarantee: the checks
fire on the broken input and stay quiet on the fixed one. A run with **no**
verification input (`--no-database` and no `--scan`) reports 7 `SKIP`, exits
**2**, and sets `"passed": false`.

---

## The skill

[`skills/gcp-silent-failure-verifier/SKILL.md`](skills/gcp-silent-failure-verifier/SKILL.md)
packages this as an agent skill so a coding agent runs the audit instead of
trusting verification output. It encodes the six operational rules learned the
hard way, including *"never report PASS without evidence"* and *"SKIP is not
fine"*.

---

## Repository layout

```
sfv/
  base.py                      Context, Finding, Check, gcloud/bq resolution
  cli.py                       argparse entry point (console script: sfv)
  runner.py                    check selection and execution
  report.py                    terminal + JSON renderers
  checks/
    fdw_silent_empty.py        live IAM + foreign-table row probe
    columnar_cache_empty.py    g_columnar_relations + EXPLAIN ANALYZE
    plan_match_case.py         static scan for case-sensitive plan matching
    iceberg_snapshot_label.py  static scan for snapshot-ordering assumptions
    latency_rtt.py             live RTT vs server execution + wall-clock scan
    enrichment_empty.py        Dataplex change-request probe
    bq_timetravel.py           BigQuery time-travel statement analysis
skills/gcp-silent-failure-verifier/SKILL.md
tests/test_checks.py           19 tests, offline
tests/fixtures/                defective.sql, defective.py
```

## License

MIT
