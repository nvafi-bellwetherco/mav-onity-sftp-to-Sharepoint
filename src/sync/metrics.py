"""The single custom metric: SyncStalenessHours (CloudWatch EMF, no dimensions)."""
from __future__ import annotations

import json
import time
from datetime import datetime, time as dtime, timedelta, timezone

NAMESPACE = "rocket-sharepointsync"
METRIC = "SyncStalenessHours"


def weekday_hours_between(start: float, end: float) -> float:
    """Hours between two epoch timestamps counting only Mon-Fri (UTC)."""
    if end <= start:
        return 0.0
    s = datetime.fromtimestamp(start, timezone.utc)
    e = datetime.fromtimestamp(end, timezone.utc)
    total = 0.0
    day = s.date()
    while day <= e.date():
        if day.weekday() < 5:
            d0 = datetime.combine(day, dtime.min, timezone.utc)
            lo, hi = max(s, d0), min(e, d0 + timedelta(days=1))
            if hi > lo:
                total += (hi - lo).total_seconds()
        day += timedelta(days=1)
    return total / 3600.0


def emit_staleness(hours: float, now: float | None = None, namespace: str = NAMESPACE) -> None:
    """Print one EMF line (picked up from the Lambda log stream)."""
    ts = int((time.time() if now is None else now) * 1000)
    print(json.dumps({
        "_aws": {
            "Timestamp": ts,
            "CloudWatchMetrics": [{
                "Namespace": namespace,
                "Dimensions": [[]],
                "Metrics": [{"Name": METRIC, "Unit": "None"}],
            }],
        },
        METRIC: round(hours, 2),
    }))
