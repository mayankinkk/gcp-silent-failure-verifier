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

    monkeypatch.setattr(
        "sys.argv",
        ["sfv", "--project", "demo", "--no-database", "--check", "plan_match_case", "--json"],
    )
    assert main() == 0

    monkeypatch.setattr("sys.argv", ["sfv", "--check", "bogus"])
    assert main() == 2
