from __future__ import annotations

import argparse
import os
import sys

from .base import Context
from .checks import ALL, BY_ID
from .report import render_json, render_text
from .runner import run_checks


def _env(*names: str, default: str = "") -> str:
    for n in names:
        value = os.environ.get(n)
        if value:
            return value
    return default


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="sfv",
        description=(
            "Audit a live GCP agentic data stack for silent failures: "
            "empty-but-successful results, false-positive cache status, "
            "permanently-false assertions, and misattributed latency."
        ),
    )
    p.add_argument("--project", default=_env("PROJECT_ID", "GOOGLE_CLOUD_PROJECT"),
                   help="GCP project id (env: PROJECT_ID)")
    p.add_argument("--region", default=_env("REGION", default="us-central1"))
    p.add_argument("--cluster", default=_env("ALLOYDB_CLUSTER_ID"),
                   help="AlloyDB cluster id")
    p.add_argument("--instance", default=_env("ALLOYDB_INSTANCE_ID"),
                   help="AlloyDB instance id")
    p.add_argument("--dataset", default=_env("BQ_DATASET"),
                   help="BigQuery dataset")
    p.add_argument("--catalog", default=_env("LAKEHOUSE_CATALOG_ID"),
                   help="Dataplex lakehouse catalog id")
    p.add_argument("--context-set", default=_env("SFV_CONTEXT_SET"),
                   help="Dataplex context set id")
    p.add_argument("--context-set-location", default=_env("SFV_CONTEXT_SET_LOCATION", default="us"))

    p.add_argument("--scan", action="append", default=[], metavar="PATH",
                   help="File or directory to scan for static defects (repeatable)")
    p.add_argument("--check", action="append", default=[], metavar="ID",
                   help="Run only this check id (repeatable)")
    p.add_argument("--list-checks", action="store_true",
                   help="Print available checks and exit")

    p.add_argument("--pg-host", default=_env("SFV_PG_HOST", "ALLOYDB_IP"))
    p.add_argument("--pg-port", default=_env("SFV_PG_PORT", "5432"))
    p.add_argument("--pg-db", default=_env("SFV_PG_DB", "postgres"))
    p.add_argument("--pg-user", default=_env("SFV_PG_USER", "ALLOYDB_USER"))
    p.add_argument("--pg-password", default=_env("SFV_PG_PASSWORD", "ALLOYDB_PASSWORD"))
    p.add_argument("--no-database", action="store_true",
                   help="Skip all live database probes")

    p.add_argument("--json", action="store_true", help="Emit JSON")
    p.add_argument("--strict", action="store_true",
                   help="Treat WARN as a failing exit code")
    p.add_argument("--timeout", type=int, default=int(_env("SFV_TIMEOUT", default="60")))
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.list_checks:
        for check in ALL:
            print(f"{check.check_id:24} {check.title}")
            print(f"{'':24} {check.failure_mode}")
            print()
        return 0

    unknown = [c for c in args.check if c not in BY_ID]
    if unknown:
        print(f"unknown check id(s): {', '.join(unknown)}", file=sys.stderr)
        return 2

    if not args.project:
        parser.error("--project is required (or set PROJECT_ID)")

    pg_dsn = None
    if not args.no_database and args.pg_host and args.pg_user and args.pg_password:
        pg_dsn = {
            "host": args.pg_host,
            "port": int(args.pg_port),
            "dbname": args.pg_db,
            "user": args.pg_user,
            "password": args.pg_password,
        }

    ctx = Context(
        project_id=args.project,
        region=args.region,
        alloydb_cluster=args.cluster,
        alloydb_instance=args.instance,
        bigquery_dataset=args.dataset,
        lakehouse_catalog=args.catalog,
        context_set=args.context_set,
        context_set_location=args.context_set_location,
        sql_roots=list(args.scan),
        pg_dsn=pg_dsn,
        timeout=args.timeout,
    )

    report = run_checks(ctx, args.check or None)

    if args.json:
        sys.stdout.write(render_json(report, args.project))
    else:
        render_text(report, args.project)

    if report.has_fail:
        return 1
    if report.has_warn and args.strict:
        return 2
    if not report.has_verified:
        # Every finding is SKIP: nothing was checked, so nothing passed.
        return 2
    return 0
