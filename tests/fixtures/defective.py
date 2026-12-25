"""Fixture: defects as they existed before the lab patches."""

import time

COLUMNAR_OK = "Custom Scan (columnar scan)"


def verify_columnar_scan(plan_text: str) -> str:
    if "ColumnarScan" in plan_text:
        return "YES"
    if position("ColumnarScan" in plan_text):
        return "YES"
    return "NO"


def latest_snapshot_label(table) -> str:
    snapshots = table.snapshots()
    newest = snapshots()[0]
    return f"v{1}"


def labelled_history(table) -> list[str]:
    out = []
    for i, _snap in enumerate(table.snapshots()):
        out.append(f"v{i + 1}")
    return out


def assume_single_snapshot(table) -> bool:
    return len(table.snapshots()) == 1


def assume_snapshot_one_is_current(snapshot_id: int) -> bool:
    return snapshot_id == 1


def timed_query(conn, sql: str) -> float:
    start = time.time()
    conn.cursor().execute(sql)
    elapsed = time.time() - start
    return elapsed


def position(value: bool) -> bool:
    return value
