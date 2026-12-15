"""Prometheus metrics for tenant lifecycle operations."""

from __future__ import annotations

import time

from prometheus_client import Counter, Gauge, Histogram

BACKUP_RUNS = Counter(
    "neatsprint_tenant_backup_runs_total",
    "Tenant backup operations by result.",
    ("result",),
)
BACKUP_DURATION = Histogram(
    "neatsprint_tenant_backup_duration_seconds",
    "Wall-clock duration of a tenant backup.",
)
BACKUP_LAST_SUCCESS = Gauge(
    "neatsprint_tenant_backup_last_success_timestamp_seconds",
    "Unix time of the most recent successful tenant backup.",
)


def record(result: str, seconds: float) -> None:
    BACKUP_RUNS.labels(result=result).inc()
    BACKUP_DURATION.observe(seconds)
    if result == "succeeded":
        BACKUP_LAST_SUCCESS.set(time.time())
