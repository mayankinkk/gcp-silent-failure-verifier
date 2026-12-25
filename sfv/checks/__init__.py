from __future__ import annotations

from ..base import Check
from . import (
    bq_timetravel,
    columnar_cache_empty,
    enrichment_empty,
    fdw_silent_empty,
    iceberg_snapshot_label,
    latency_rtt,
    plan_match_case,
)

ALL: tuple[Check, ...] = (
    fdw_silent_empty.CHECK,
    columnar_cache_empty.CHECK,
    plan_match_case.CHECK,
    iceberg_snapshot_label.CHECK,
    latency_rtt.CHECK,
    enrichment_empty.CHECK,
    bq_timetravel.CHECK,
)

BY_ID: dict[str, Check] = {c.check_id: c for c in ALL}

__all__ = ["ALL", "BY_ID"]
