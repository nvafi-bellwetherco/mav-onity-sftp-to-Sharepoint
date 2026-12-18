import json
from datetime import datetime, timezone

from sync import metrics


def ts(y, m, d, h=0, mi=0):
    return datetime(y, m, d, h, mi, tzinfo=timezone.utc).timestamp()


# 2026-01-09 is a Friday, 2026-01-12 a Monday
def test_friday_noon_to_monday_noon_is_24h():
    assert metrics.weekday_hours_between(ts(2026, 1, 9, 12), ts(2026, 1, 12, 12)) == 24.0


def test_weekend_only_is_zero():
    assert metrics.weekday_hours_between(ts(2026, 1, 10, 1), ts(2026, 1, 11, 23)) == 0.0


def test_friday_evening_to_monday_morning():
    assert metrics.weekday_hours_between(ts(2026, 1, 9, 18), ts(2026, 1, 12, 6)) == 12.0


def test_full_week_is_120h_and_midweek_plain():
    assert metrics.weekday_hours_between(ts(2026, 1, 5), ts(2026, 1, 12)) == 120.0
    assert metrics.weekday_hours_between(ts(2026, 1, 6, 8), ts(2026, 1, 6, 11)) == 3.0


def test_reversed_range_is_zero():
    assert metrics.weekday_hours_between(ts(2026, 1, 12), ts(2026, 1, 9)) == 0.0


def test_emf_single_metric_no_dimensions(capsys):
    metrics.emit_staleness(1.234, now=1_700_000_000)
    doc = json.loads(capsys.readouterr().out)
    cw = doc["_aws"]["CloudWatchMetrics"]
    assert len(cw) == 1 and cw[0]["Namespace"] == "rocket-sharepointsync"
    assert cw[0]["Dimensions"] == [[]]
    assert cw[0]["Metrics"] == [{"Name": "SyncStalenessHours", "Unit": "None"}]
    assert doc["SyncStalenessHours"] == 1.23
