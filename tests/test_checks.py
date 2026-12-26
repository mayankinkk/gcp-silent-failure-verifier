from __future__ import annotations

from pathlib import Path

import pytest

from sfv.base import Context, Status
from sfv.checks import ALL, BY_ID
from sfv.checks.bq_timetravel import _strip_comments, analyse_statement, run as bq_run
from sfv.checks.iceberg_snapshot_label import run as iceberg_run
from sfv.checks.plan_match_case import _mismatched_literal, run as plan_run, scan_text
from sfv.cli import main
from sfv.report import render_json
from sfv.runner import run_checks, select

FIXTURES = Path(__file__).parent / "fixtures"


def ctx(**kwargs) -> Context:
    defaults = dict(project_id="demo", sql_roots=[str(FIXTURES)])
    defaults.update(kwargs)
    return Context(**defaults)


def statuses(findings) -> set[str]:
    return {f.status.value for f in findings}


def test_registry_is_unique_and_wired():
    assert len(ALL) == len(BY_ID) == 7
    assert {c.check_id for c in ALL} == set(BY_ID)


def test_plan_match_detects_case_mismatch():
    findings = scan_text('if "ColumnarScan" in plan_text:\n    pass', "x.py")
    assert len(findings) == 1
    assert findings[0].status is Status.FAIL
    assert findings[0].remediation


@pytest.mark.parametrize(
    "literal,expect",
    [
        ("ColumnarScan", "columnar scan"),
        ("Columnar Scan", "columnar scan"),
        ("SeqScan", "seq scan"),
        ("index  scan", "index scan"),
        ("columnar scan", None),
        ("customer_id", None),
        ("SELECT", None),
    ],
)
def test_mismatched_literal(literal, expect):
    assert _mismatched_literal(literal) == expect


def test_static_scan_finds_all_fixture_defects():
    plan = plan_run(ctx())
    iceberg = iceberg_run(ctx())
    bq = bq_run(ctx())

    assert any(f.status is Status.FAIL for f in plan)
    assert any(f.status is Status.FAIL for f in iceberg)
    assert any("Same table referenced with and without time travel" in f.title for f in bq)
    assert any("FOR SYSTEM_VERSION" in f.title for f in bq)
    assert any("Bare timestamp" in f.title for f in bq)


def test_clean_sources_produce_no_failures(tmp_path):
    clean_sql = tmp_path / "clean.sql"
    clean_sql.write_text(
        "CREATE TEMP TABLE t AS\n"
        "SELECT * FROM `p.d.tbl` FOR SYSTEM_TIME AS OF TIMESTAMP '2026-01-01 00:00:00 UTC';\n"
        "SELECT COUNT(*) FROM t;\n",
        encoding="utf-8",
    )
    clean_py = tmp_path / "clean.py"
    clean_py.write_text(
        "def ok(plan_text):\n"
        "    return 'columnar scan' in plan_text.lower()\n"
        "def latest(table):\n"
        "    return sorted(table.snapshots(), key=lambda s: s['committed-at'], reverse=True)[0]\n",
        encoding="utf-8",
    )
    findings = bq_run(ctx(sql_roots=[str(tmp_path)]))
    assert not any(f.status is Status.FAIL for f in findings)
    findings = plan_run(ctx(sql_roots=[str(tmp_path)]))
    assert not any(f.status is Status.FAIL for f in findings)
    findings = iceberg_run(ctx(sql_roots=[str(tmp_path)]))
    assert not any(f.status is Status.FAIL for f in findings)


def test_comments_are_not_analysed():
    stmt = "-- FOR SYSTEM_VERSION AS OF TIMESTAMP 'x'\nSELECT 1;"
    assert analyse_statement(stmt) == []
    assert analyse_statement("SELECT 1;") == []


def test_comment_stripping_preserves_strings():
    text = "SELECT '-- not a comment' AS s, 1;"
    assert _strip_comments(text) == text


def test_time_travel_accepts_valid_forms():
    good = (
        "SELECT * FROM `p.d.tbl` FOR SYSTEM_TIME AS OF TIMESTAMP '2026-01-01 00:00:00 UTC';"
    )
    assert analyse_statement(good) == []


def test_skips_without_scan_roots():
    empty = ctx(sql_roots=[])
    for check_id in ("plan_match_case", "iceberg_snapshot_label", "bq_timetravel"):
        findings = BY_ID[check_id].execute(empty)
        assert statuses(findings) == {"SKIP"}


def test_checks_tolerate_missing_dependencies():
    offline = ctx(sql_roots=[], pg_dsn=None, context_set=None)
    for check in ALL:
        findings = check.execute(offline)
        assert findings, f"{check.check_id} produced no findings"
        assert statuses(findings) <= {"SKIP", "WARN"}


def test_unknown_check_id_is_reported():
    checks, unknown = select(["nope"])
    assert unknown == ["nope"]
    assert checks == []

    checks, unknown = select(["plan_match_case", "nope"])
    assert unknown == ["nope"]
    assert [c.check_id for c in checks] == ["plan_match_case"]

    checks, unknown = select([])
    assert unknown == []
    assert checks == list(ALL)


def test_json_report_shape():
    report = run_checks(ctx(sql_roots=[str(FIXTURES)]), ["plan_match_case"])
    payload = __import__("json").loads(render_json(report, "demo"))
    assert payload["project_id"] == "demo"
    assert payload["passed"] is False
    assert payload["counts"]["FAIL"] >= 1
    assert payload["findings"]


def test_exit_codes(capsys, monkeypatch):
    monkeypatch.setattr(
        "sys.argv",
        ["sfv", "--project", "demo", "--no-database", "--scan", str(FIXTURES),
         "--check", "plan_match_case", "--json"],
    )
    assert main() == 1

    # All findings SKIP = nothing verified = NOT a pass (exit 2, not 0).
    monkeypatch.setattr(
        "sys.argv",
        ["sfv", "--project", "demo", "--no-database", "--check", "plan_match_case", "--json"],
    )
    assert main() == 2

    monkeypatch.setattr("sys.argv", ["sfv", "--check", "bogus"])
    assert main() == 2


def test_all_skip_is_not_a_pass():
    report = run_checks(ctx(sql_roots=[]), None)
    payload = __import__("json").loads(render_json(report, "demo"))
    assert payload["counts"]["SKIP"] == 7
    assert payload["counts"]["PASS"] == 0
    assert payload["verified"] is False
    assert payload["passed"] is False
    assert not report.has_verified


# --- fdw_silent_empty: IAM -------------------------------------------------


def _fdw_ready(monkeypatch, role_state=True, tables=None, bq_count=0):
    from sfv.checks import fdw_silent_empty as fdw

    monkeypatch.setattr(fdw, "_flags", lambda c: {"bigquery_fdw.enabled": "on"})
    monkeypatch.setattr(fdw, "_cluster_sa", lambda c: "sa@demo.iam.gserviceaccount.com")
    monkeypatch.setattr(fdw, "_has_role", lambda c, m, r: role_state)
    monkeypatch.setattr(
        fdw, "_foreign_tables",
        lambda c: tables if tables is not None else [("ft_ok", "demo", "ds", "tbl")],
    )
    monkeypatch.setattr(fdw, "_bq_count", lambda c, p, d, t: bq_count)
    return fdw


class _FakeCursor:
    def __init__(self, rows):
        self._rows = rows

    def execute(self, query):
        pass

    def fetchone(self):
        return (self._rows,)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _FakeConn:
    def __init__(self, rows):
        self._rows = rows

    def cursor(self):
        return _FakeCursor(self._rows)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_has_role_takes_project_positionally_and_normalizes_members(monkeypatch):
    from sfv.checks import fdw_silent_empty as fdw

    seen: list[tuple] = []
    policy = {
        "bindings": [{
            "role": "roles/bigquery.readSessionUser",
            "members": ["serviceAccount:sa@demo.iam.gserviceaccount.com"],
        }]
    }

    def fake_run_gcloud(self, *args, **kwargs):
        seen.append(args)
        return 0, __import__("json").dumps(policy)

    monkeypatch.setattr(Context, "run_gcloud", fake_run_gcloud)

    # Bare email compared against serviceAccount:-prefixed member: must match.
    assert fdw._has_role(
        ctx(), "sa@demo.iam.gserviceaccount.com", "roles/bigquery.readSessionUser",
    ) is True
    # Prefixed input must match too.
    assert fdw._has_role(
        ctx(), "serviceAccount:sa@demo.iam.gserviceaccount.com",
        "roles/bigquery.readSessionUser",
    ) is True
    # Wrong role: False, not None.
    assert fdw._has_role(ctx(), "sa@demo.iam.gserviceaccount.com", "roles/other") is False
    # PROJECT_ID is passed positionally (gcloud errors on --project alone).
    assert seen[0] == ("projects", "get-iam-policy", "demo", "--format", "json")

    # gcloud failure -> None (unverified), never False (missing role).
    monkeypatch.setattr(
        Context, "run_gcloud", lambda self, *a, **k: (1, "ERROR: required argument"),
    )
    assert fdw._has_role(ctx(), "sa@demo.iam.gserviceaccount.com",
                         "roles/bigquery.readSessionUser") is None


def test_fdw_emits_skip_when_iam_policy_unreadable(monkeypatch):
    fdw = _fdw_ready(monkeypatch, role_state=None)
    findings = fdw.run(ctx(alloydb_cluster="c1", alloydb_instance="i1"))
    iam = [f for f in findings if "IAM" in f.title]
    assert iam and iam[0].status is Status.SKIP


def test_fdw_iceberg_4part_zero_rows_is_compared_not_blind_passed(monkeypatch):
    fdw = _fdw_ready(
        monkeypatch,
        role_state=True,
        tables=[("ft_iceberg", "demo", "cat.ns", "shipments")],
        bq_count=42,
    )
    monkeypatch.setattr(Context, "pg_connect", lambda self: _FakeConn(0))

    seen: dict[str, str] = {}

    def fake_bq(c, p, d, t):
        seen["ref"] = f"{p}.{d}.{t}"
        return 42

    monkeypatch.setattr(fdw, "_bq_count", fake_bq)
    findings = fdw.run(ctx(alloydb_cluster="c1", alloydb_instance="i1"))

    # Source comparison uses the documented 4-part P.C.N.T ref.
    assert seen["ref"] == "demo.cat.ns.shipments"
    silent = [f for f in findings if "SILENT EMPTY" in f.title]
    assert silent and silent[0].status is Status.FAIL
    assert not any(
        f.status is Status.PASS and "ft_iceberg" in f.title for f in findings
    )


def test_fdw_iceberg_4part_unknown_source_is_warn_not_pass(monkeypatch):
    fdw = _fdw_ready(
        monkeypatch,
        role_state=True,
        tables=[("ft_iceberg", "demo", "cat.ns", "shipments")],
        bq_count=None,
    )
    monkeypatch.setattr(Context, "pg_connect", lambda self: _FakeConn(0))
    findings = fdw.run(ctx(alloydb_cluster="c1", alloydb_instance="i1"))
    probe = [f for f in findings if "ft_iceberg" in f.title or "Source count" in f.title]
    assert probe and all(f.status is Status.WARN for f in probe)


def test_fdw_missing_ftoptions_is_warned_not_silently_skipped(monkeypatch):
    fdw = _fdw_ready(monkeypatch, role_state=True, tables=[("ft_broken", "", "", "")])
    findings = fdw.run(ctx(alloydb_cluster="c1", alloydb_instance="i1"))
    broken = [f for f in findings if "ft_broken" in f.title]
    assert broken and broken[0].status is Status.WARN


# --- enrichment_empty: status classification --------------------------------


def _enr(monkeypatch, responses: dict[str, tuple[int, str]]):
    from sfv.checks import enrichment_empty as en

    monkeypatch.setattr(en, "_token", lambda: "token")

    def fake_get(path, token):
        for key, resp in responses.items():
            if key in path:
                return resp
        return 404, "{}"

    monkeypatch.setattr(en, "_get", fake_get)
    return en


def enr_ctx():
    return ctx(context_set="auraretail-churn-context", project_id="demo")


def test_enrichment_403_is_warn_never_fail(monkeypatch):
    en = _enr(monkeypatch, {"changeRequests": (403, "forbidden"),
                            "agentTasks": (403, "forbidden")})
    findings = en.run(enr_ctx())
    assert len(findings) == 1
    assert findings[0].status is Status.WARN
    assert "IAM" in findings[0].title


def test_enrichment_all_404_is_warn_never_fail(monkeypatch):
    en = _enr(monkeypatch, {"changeRequests": (404, "{}"),
                            "agentTasks": (404, "{}")})
    findings = en.run(enr_ctx())
    assert len(findings) == 1
    assert findings[0].status is Status.WARN
    assert "not present" in findings[0].title


def test_enrichment_zero_with_task_evidence_is_fail(monkeypatch):
    en = _enr(monkeypatch, {
        "changeRequests": (200, '{"changeRequests": []}'),
        "agentTasks": (200, '{"agentTasks": [{"name": "projects/demo/locations/us/'
                             'agentTasks/t1", "config": {"contextSet": '
                             '"auraretail-churn-context"}}]}'),
    })
    findings = en.run(enr_ctx())
    assert len(findings) == 1
    assert findings[0].status is Status.FAIL


def test_enrichment_zero_without_task_is_skip(monkeypatch):
    en = _enr(monkeypatch, {
        "changeRequests": (200, '{"changeRequests": []}'),
        "agentTasks": (200, '{"agentTasks": [{"name": "projects/demo/locations/us/'
                             'agentTasks/other"}]}'),
    })
    findings = en.run(enr_ctx())
    assert len(findings) == 1
    assert findings[0].status is Status.SKIP


def test_enrichment_zero_with_unreadable_tasks_is_warn(monkeypatch):
    en = _enr(monkeypatch, {
        "changeRequests": (200, '{"changeRequests": []}'),
        "agentTasks": (403, "forbidden"),
    })
    findings = en.run(enr_ctx())
    assert len(findings) == 1
    assert findings[0].status is Status.WARN


def test_enrichment_nonzero_change_requests_is_pass(monkeypatch):
    en = _enr(monkeypatch, {
        "changeRequests": (200, '{"changeRequests": [{"name": "cr/1"}, '
                                '{"name": "cr/2"}]}'),
        "agentTasks": (404, "{}"),
    })
    findings = en.run(enr_ctx())
    assert len(findings) == 1
    assert findings[0].status is Status.PASS
