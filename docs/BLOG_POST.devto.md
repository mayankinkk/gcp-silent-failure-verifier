---
title: "The Green Checks That Were Lying: Seven Silent Failures in a GCP Agentic Data Stack"
published: true
description: "Seven ways a green verification result can be wrong in GCP - and a CLI that catches all of them before you act on it."
tags: googlecloud, bigquery, alloydb, dataengineering
canonical_url: https://github.com/mayankinkk/gcp-silent-failure-verifier
---

> **Repo:** `https://github.com/mayankinkk/gcp-silent-failure-verifier`
> **Skill:** `skills/gcp-silent-failure-verifier/SKILL.md`

I spent a week building a five-project Google Cloud agentic data science series:
BigQuery and Dataplex knowledge catalogs, an Iceberg lakehouse, AlloyDB with
`bigquery_fdw` and managed table sync, and finally an ADK agent wired to an MCP
Toolbox that could move real money through a production-style database.

Every project ended with a verification script. Every verification script
printed green.

Almost every green result was wrong.

This post is about the seven ways my own verification lied to me, and the tool
I built afterwards so it cannot happen again.

---

## 1. `bigquery_fdw` returns zero rows and no error

Pattern 1 of the AlloyDB project federates BigQuery into Postgres:

```sql
SELECT COUNT(*) FROM ft_vip_fulfillment_risk;
```

`0`. No error, no warning, exit code 0.

The query is syntactically perfect. The foreign table exists. The server is
reachable. What was missing was a single IAM binding: the AlloyDB cluster's
service account needs `roles/bigquery.readSessionUser` to open a Storage Read
API session. Without it, `bigquery_fdw` does not fail — it returns an empty
result set.

Downstream, a dashboard reads `0 at-risk carts` and reports business as usual.

**The verifier's fix:** don't just check that the flag `bigquery_fdw.enabled=on`
is set. Check the IAM binding *and* run a live probe:

```text
fdw rows = 0,  bigquery rows = 6060   →  FAIL (silent empty)
```

The probe compares `SELECT COUNT(*)` on the foreign table against `bq query` on
the BigQuery source. Equal counts pass. A zero against a non-zero is a
`CRITICAL` finding with the exact `gcloud projects add-iam-policy-binding`
command to fix it.

---

## 2. `status = Usable`, `block_count_in_cc = 0`

The AlloyDB columnar engine has a health column. It said `Usable`.

```sql
SELECT relation_name, status, block_count_in_cc FROM g_columnar_relations;
```

```text
carrier_sla_metrics_iceberg            Usable   0
historical_vip_fulfillment_log_iceberg  Usable   0
```

`google_columnar_engine_add` had returned success. The catalog agreed the
relation was usable. It was holding **zero blocks**, so every single scan was
going to the heap. Measured cost: **336 ms**.

One `google_columnar_engine_refresh()` later:

```text
carrier_sla_metrics_iceberg            Usable   4096
historical_vip_fulfillment_log_iceberg  Usable   4096
```

Same query, same plan shape: **0.23 ms**.

A 1,460× difference, hidden behind a status column that said everything was
fine. `status` describes *eligibility*, not *occupancy*. The verifier now
treats `block_count_in_cc` as the only cache-health signal that matters, and
confirms with `EXPLAIN ANALYZE` that the plan actually contains
`Custom Scan (columnar scan)`.

---

## 3. The check that reported `NO` forever

```sql
SELECT CASE
         WHEN position('ColumnarScan' IN plan_text) > 0 THEN 'YES'
         ELSE 'NO'
       END
```

The planner emits `Custom Scan (columnar scan)`.

`position()` in Postgres is **case-sensitive**. `'ColumnarScan'` never appears
in that string, in any case, ever. The expression is not "usually false" — it
is **structurally, permanently false**. The check reported `NO` for every
table, every run, including the runs where the columnar engine was demonstrably
working.

The Python version had the same bug:

```python
if "ColumnarScan" in plan_text:
    return "YES"
return "NO"
```

Both were patched to compare case-insensitively. The verifier's `plan_match_case`
check now scans your `.sql` and `.py` files for exactly this pattern —
`position('…' IN …)`, `'…' in …`, `LIKE '%…%'` — normalises the literal against
the planner's real vocabulary, and fails when the two differ only by case or
spacing.

---

## 4. `snapshots()[0]` is the oldest snapshot, not the newest

BigLake's `LoadTableResponse` returns a **single** snapshot in
`metadata.snapshots`. Code that does:

```python
newest = table.snapshots()[0]
```

or derives a version label from a list index:

```python
for i, snap in enumerate(table.snapshots()):
    labels.append(f"v{i + 1}")
```

is reading list position, not commit order. Combined with an assumption like
`len(snapshots()) == 1`, the "latest version" in a time-travel report can point
at stale history while looking perfectly plausible.

The verifier flags all four variants: `snapshots()[0]`, index-derived `v{n}`
labels, `snapshot_id == 1`, and single-snapshot assumptions. The correct
pattern is `ORDER BY committed_at DESC` or reading
`metadata.current_snapshot_id`.

---

## 5. 0.23 ms query, reported as 336 ms

This one cost me the most time.

My machine is ~330 ms from `us-central1` (baseline ping to `8.8.8.8` is 50 ms,
so the path to the region is genuinely long). I was timing queries in the
client:

```python
t0 = time.perf_counter()
cur.execute(sql)
elapsed = time.perf_counter() - t0
```

A query the database executes in 0.23 ms measured as **336 ms** in my process.
I spent real time investigating a "slow query" that was not slow. The query was
fine; my stopwatch was on the wrong side of the ocean.

The verifier measures both sides:

```text
client_median=307.7ms   server_execution=0.084ms   ratio=3664x
```

When `client_median ≥ 20ms` and the ratio is ≥ 10×, it reports
**"Query latency is network-bound, not query-bound"** and tells you to use
`EXPLAIN ANALYZE` or `clock_timestamp()` deltas computed inside the database.
It also scans your source for `time.time()` / `perf_counter()` wrapped around
`.execute()` and warns on each one.

**Rule: only the database can tell you how long the database took.**

---

## 6. An enrichment task that staged nothing

Part 2 of the series ran Dataplex semantic enrichment against a knowledge
catalog. The task was created. The context set existed. The console said it was
running.

`changeRequests` was empty. Every candidate endpoint returned `404`. The
enrichment never staged a single change request, and nothing anywhere raised an
error. A verification script that only checked "was the job created" would have
scored Path A as complete.

The verifier distinguishes three states, which matters:

- context set missing → `SKIP` (nothing to check)
- context set exists, **no endpoint answers** → `FAIL`: *progress is
  unverifiable*, with all five probed URLs and their status codes as evidence
- endpoint answers with `0` items → `FAIL`: *staged nothing*

It cannot make a proprietary API appear, but it will not let an unverifiable
job be reported as done.

---

## 7. BigQuery rejects your time-travel query before reading a row

Three syntax faults, all silent until the query runs:

```sql
-- (a) PostgreSQL syntax, not BigQuery
FOR SYSTEM_VERSION AS OF TIMESTAMP '2026-01-01 00:00:00 UTC'

-- (b) same table, with and without time travel, in ONE statement
FROM `p.d.t` FOR SYSTEM_TIME AS OF TIMESTAMP '...' AS a
JOIN `p.d.t` AS b ON ...

-- (c) bare timestamp: session timezone applies, snapshot shifts by the UTC offset
FOR SYSTEM_TIME AS OF 2026-01-01 00:00:00
```

(c) is the nastiest. It **succeeds** — and returns the wrong snapshot. Observed
impact: an +8 hour shift. You get rows, you get a number, you get a confident
answer about a moment in time that is not the one you asked for.

The fix for (b) is to materialise first:

```sql
CREATE TEMP TABLE travel AS
SELECT * FROM `p.d.t` FOR SYSTEM_TIME AS OF TIMESTAMP '2026-01-01 00:00:00 UTC';

SELECT COUNT(*) FROM travel;   -- second statement, current snapshot
```

---

## Building the verifier

```
sfv/
  base.py          Context, Finding, Check, gcloud/bq binary resolution
  cli.py           argparse entry point (console script: sfv)
  runner.py        check selection and execution
  report.py        terminal + JSON renderers
  checks/          seven independent checks, each returning Findings
```

Design decisions worth keeping:

**Checks are independent and fail soft.** A check that cannot run returns
`SKIP` with a reason — never an exception, never a silent pass. Seven checks
each produce `PASS` / `FAIL` / `WARN` / `SKIP` findings, and the report groups
them by check with a worst-status badge.

**Evidence is mandatory.** Every `Finding` carries `evidence` and
`remediation` strings. A `PASS` without a measured value is not shown as a
finding; you get the aggregate badge instead. This is the direct countermeasure
to failure mode #3 — a check that cannot show its measurement cannot claim a
result.

**Exit codes are the contract.** `0` clean, `1` FAIL present, `2` usage error or
`--strict` with WARN. CI can gate on it.

**Static and live are separated on purpose.** Three checks run with zero
credentials (`--no-database --scan ./sql`), so you can audit a repository in a
pre-commit hook or a PR check. The four live checks need AlloyDB and `gcloud`.

### Two bugs I wrote while writing the checks

Worth admitting, because they are the same class of bug the tool exists to
catch:

1. `gcloud bigquery query` **is not a command**. My first BigQuery count probe
   failed silently and the check degraded to `WARN: probe inconclusive`. The
   tool now resolves both `bq` and `gcloud` from `PATH` plus the standard
   install locations, and only reports a count it actually parsed.

2. I queried `g_columnar_relations` for a column named `relname`. The real
   column is `relation_name`. The check returned `public.None does not exist`
   and the plan probe silently did nothing. Fixed by reading
   `information_schema.columns` before writing the probe — which is, itself,
   rule #2 of the skill.

---

## Results

**Against the defective fixtures** (`tests/fixtures/defective.sql`,
`defective.py` — the defects as they originally existed):

```text
FAIL 9   WARN 3   PASS 0   SKIP 4      exit 1
```

**Against the patched, real project sources:**

```text
FAIL 0   WARN 2   PASS 3   SKIP 4      exit 0
```

**Against the live stack** (AlloyDB + BigQuery + Dataplex, no scan):

```text
FAIL 1   WARN 3   PASS 8   SKIP 0      exit 1
```

The live `FAIL` is failure mode #6 — the enrichment task that never staged
anything. The live `WARN` is failure mode #5, with the `3664x` ratio printed
as evidence. The `PASS` rows include a real `fdw` row-count probe against
BigQuery and a real `block_count_in_cc = 4096`.

```bash
.venv/bin/python -m pytest -q     # 19 passed
```

---

## What I would tell anyone verifying a GCP data integration

1. **Ask what "pass" means.** If the check cannot fail, it is not a check.
2. **Compare two independent sources.** Foreign table vs `bq query`. Client
   clock vs `EXPLAIN ANALYZE`. Status column vs block count.
3. **Read the catalog, don't guess the schema.** `relation_name`, not `relname`.
4. **`SKIP` is not `PASS`.** Print what you did not check.
5. **Assume zero rows is a bug until proven otherwise.**
6. **Never trust a client-side stopwatch across a network boundary.**

The series taught me how to wire BigQuery, Dataplex, Iceberg, AlloyDB, ADK and
MCP Toolbox together. The failures taught me something more durable: **the
distance between "the query succeeded" and "the answer is true" is exactly
where every real bug lives.**

---

*Built for the Skill Ville Challenge. Repo contains the seven checks, the
`gcp-silent-failure-verifier` skill, the defective fixtures, and 19 offline
tests.*
