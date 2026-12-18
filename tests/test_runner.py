import json
from datetime import datetime, timedelta, timezone

import pytest
import responses

from sync import app, auth, graph as graphmod, runner
from sync.app import SyncRunError
from sync.config import ConfigError, load_config
from sync.graph import GraphError, TransientGraphError
from sync.ledger import Ledger

from conftest import BUCKET, PREFIX, CERT_PARAM, FakeContext, cert_value, put

REAL_NOW = datetime.now(timezone.utc)


class FakeGraph:
    def __init__(self, ctx=None, cost_ms=0):
        self.uploads, self.errors, self.ctx, self.cost_ms, self.hook = [], {}, ctx, cost_ms, None

    def upload(self, name, body, size):
        data = body.read()
        if self.ctx:
            self.ctx.ms -= self.cost_ms
        if self.hook:
            self.hook(name)
        if name in self.errors:
            raise self.errors[name]
        self.uploads.append((name, data))
        return {"id": "sp-" + name, "eTag": "t", "size": size}


def go(aws, ctx, graph, event=None, clock=None, s3=None, **cfg_over):
    from dataclasses import replace
    cfg = replace(load_config(), **cfg_over)
    led = Ledger(cfg.ledger_table, cfg.lease_seconds, cfg.max_attempts, resource=aws["ddb"])
    kw = {"clock": clock} if clock else {}
    return runner.run(cfg, event or {}, ctx, s3=s3 or aws["s3"], ledger=led, graph=graph, **kw)


def ledger_item(aws, name):
    return aws["table"].get_item(Key={"s3Key": PREFIX + name}).get("Item")


def meta(aws):
    return aws["table"].get_item(Key={"s3Key": "__meta__"})["Item"]


def emf(capsys):
    return [json.loads(l) for l in capsys.readouterr().out.splitlines() if l.startswith("{") and "_aws" in l]


def table_dump(aws):
    return aws["table"].scan()["Items"]


# --- basics, eligibility, collisions -------------------------------------------

def test_sync_eligible_only_and_second_run_is_noop(aws, ctx, capsys):
    put(aws, "a b.txt")
    put(aws, "x:y.txt")
    put(aws, "skip.filepart")
    put(aws, "zero.txt", b"")
    put(aws, "dir/nested.txt")
    g = FakeGraph()
    s, reasons = go(aws, ctx, g)
    assert reasons == []
    assert sorted(n for n, _ in g.uploads) == ["a b.txt", "x_y.txt"]
    assert s["synced"] == 2 and s["eligible"] == 2 and s["full_scan"] is True
    assert ledger_item(aws, "a b.txt")["status"] == "DONE"
    m = meta(aws)
    assert m["fullScanCompletedDate"] == datetime.now(timezone.utc).strftime("%Y-%m-%d")
    assert m["lastSyncedAt"] and m["createdAt"]
    assert len(emf(capsys)) == 1
    s2, r2 = go(aws, ctx, g)
    assert s2["synced"] == 0 and s2["full_scan"] is False and s2["skipped_duplicate"] == 2
    assert len(g.uploads) == 2 and r2 == []


def test_collision_excluded_and_raises(aws, ctx):
    put(aws, "A_B.txt")
    put(aws, "a:b.TXT")
    put(aws, "fine.txt")
    g = FakeGraph()
    s, reasons = go(aws, ctx, g)
    assert [n for n, _ in g.uploads] == ["fine.txt"]
    assert s["collisions"] == 1 and "collision" in reasons


# --- claim semantics through the run -------------------------------------------

def test_new_etag_vs_active_lease_is_busy(aws, ctx):
    key = put(aws, "a.txt")
    aws["table"].put_item(Item={"s3Key": key, "etag": "oldetag", "status": "IN_PROGRESS", "attempts": 0,
                                "leaseUntil": int(REAL_NOW.timestamp()) + 500})
    g = FakeGraph()
    s, reasons = go(aws, ctx, g)
    assert g.uploads == [] and s["skipped_duplicate"] == 1 and reasons == []
    assert ledger_item(aws, "a.txt")["etag"] == "oldetag"


def test_stale_lease_reclaimed(aws, ctx):
    key = put(aws, "a.txt")
    etag = aws["s3"].head_object(Bucket=BUCKET, Key=key)["ETag"].strip('"')
    aws["table"].put_item(Item={"s3Key": key, "etag": etag, "status": "IN_PROGRESS", "attempts": 1,
                                "leaseUntil": int(REAL_NOW.timestamp()) - 5})
    g = FakeGraph()
    s, _ = go(aws, ctx, g)
    assert s["synced"] == 1 and ledger_item(aws, "a.txt")["status"] == "DONE"


def test_permanent_failure_skipped_until_etag_changes(aws, ctx):
    key = put(aws, "a.txt")
    etag = aws["s3"].head_object(Bucket=BUCKET, Key=key)["ETag"].strip('"')
    aws["table"].put_item(Item={"s3Key": key, "etag": etag, "status": "FAILED", "attempts": 5, "leaseUntil": 0})
    g = FakeGraph()
    s, reasons = go(aws, ctx, g)
    assert g.uploads == [] and reasons == [] and s["pending"] == 0
    put(aws, "a.txt", b"new content")
    s, _ = go(aws, ctx, g)
    assert s["synced"] == 1
    it = ledger_item(aws, "a.txt")
    assert it["status"] == "DONE" and it["attempts"] == 0


def test_etag_change_resets_attempts(aws, ctx):
    key = put(aws, "a.txt")
    aws["table"].put_item(Item={"s3Key": key, "etag": "old", "status": "PENDING", "attempts": 3, "leaseUntil": 0})
    g = FakeGraph()
    g.errors["a.txt"] = GraphError("graph PUT failed: HTTP 400", 400)
    go(aws, ctx, g)
    it = ledger_item(aws, "a.txt")
    assert it["attempts"] == 1            # reset to 0 on the new etag, then one failure


# --- S3 IfMatch ------------------------------------------------------------------

class MutatingS3:
    def __init__(self, real, mutate_key):
        self.real, self.mutate_key = real, mutate_key

    def get_object(self, **kw):
        assert kw["IfMatch"].startswith('"')
        self.real.put_object(Bucket=BUCKET, Key=self.mutate_key, Body=b"changed after listing")
        return self.real.get_object(**kw)

    def __getattr__(self, name):
        return getattr(self.real, name)


def test_if_match_412_releases_without_attempt(aws, ctx):
    key = put(aws, "a.txt")
    g = FakeGraph()
    s, reasons = go(aws, ctx, g, s3=MutatingS3(aws["s3"], key))
    it = ledger_item(aws, "a.txt")
    assert g.uploads == [] and reasons == [] and s["failed"] == 0
    assert it["attempts"] == 0 and it["leaseUntil"] == 0 and it["status"] == "PENDING"
    s, _ = go(aws, ctx, g)                         # next run picks up the new version
    assert s["synced"] == 1 and g.uploads[0][1] == b"changed after listing"


def test_deleted_after_listing_is_released(aws, ctx):
    key = put(aws, "a.txt")

    class Deleting(MutatingS3):
        def get_object(self, **kw):
            self.real.delete_object(Bucket=BUCKET, Key=key)
            return self.real.get_object(**kw)
    s, reasons = go(aws, ctx, FakeGraph(), s3=Deleting(aws["s3"], key))
    assert reasons == [] and ledger_item(aws, "a.txt")["attempts"] == 0


# --- error classes -----------------------------------------------------------------

@pytest.mark.parametrize("exc", [
    GraphError("graph PUT failed: HTTP 403", 403, systemic=True),
    TransientGraphError("gave up"),
    auth.AuthError("token acquisition failed: invalid_client"),
    ConfigError("cert"),
])
def test_systemic_error_stops_run_without_attempt(aws, ctx, capsys, exc):
    put(aws, "a.txt")
    put(aws, "b.txt")
    g = FakeGraph()
    g.errors["a.txt"] = g.errors["b.txt"] = exc
    s, reasons = go(aws, ctx, g)
    assert len(reasons) >= 1 and reasons[0].startswith("systemic_stop")
    seen = [k for k in ("a.txt", "b.txt") if ledger_item(aws, k)]
    assert len(seen) == 1                         # second file never attempted
    it = ledger_item(aws, seen[0])
    assert it["attempts"] == 0 and it["leaseUntil"] == 0 and it["status"] == "PENDING"
    assert s["failed"] == 0
    assert "fullScanCompletedDate" not in meta(aws) and meta(aws)["lastRunAt"]
    assert len(emf(capsys)) == 1                  # metric emitted before raising


def test_file_specific_errors_count_and_raise_once_at_max(aws, ctx):
    put(aws, "a.txt")
    g = FakeGraph()
    g.errors["a.txt"] = GraphError("graph PUT failed: HTTP 400 invalidRequest", 400)
    for n in range(1, 4):
        s, reasons = go(aws, ctx, g, max_attempts=3)
        it = ledger_item(aws, "a.txt")
        assert it["attempts"] == n and "invalidRequest" in it["lastError"]
        assert s["failed"] == 1
        assert (reasons == ["permanent_failure"]) == (n == 3)
    assert it["status"] == "FAILED" and s["permanent_failed"] == 1
    s, reasons = go(aws, ctx, g, max_attempts=3)  # not retried, no further raise
    assert reasons == [] and s["failed"] == 0 and ledger_item(aws, "a.txt")["attempts"] == 3


def test_unexpected_exception_is_file_specific_class_name_only(aws, ctx):
    put(aws, "a.txt")
    g = FakeGraph()
    g.errors["a.txt"] = ValueError("secret detail")
    go(aws, ctx, g)
    it = ledger_item(aws, "a.txt")
    assert it["attempts"] == 1 and it["lastError"] == "ValueError"


def test_mark_done_failure_is_counted_not_silent(aws, ctx):
    key = put(aws, "a.txt")
    g = FakeGraph()
    g.hook = lambda name: aws["table"].update_item(
        Key={"s3Key": key}, UpdateExpression="SET etag = :x", ExpressionAttributeValues={":x": "stolen"})
    s, _ = go(aws, ctx, g)
    assert s["mark_done_failed"] == 1 and s["synced"] == 0


# --- time guard, windows, scan semantics ------------------------------------------

def test_time_guard_stops_new_files_and_full_scan_not_recorded(aws):
    ctx = FakeContext(40_000)
    for n in "abc":
        put(aws, f"{n}.txt")
    g = FakeGraph(ctx, cost_ms=25_000)
    s, reasons = go(aws, ctx, g)
    assert s["synced"] == 1 and s["stopped_by_time_guard"] is True and reasons == []
    assert "fullScanCompletedDate" not in meta(aws)
    ctx.ms = 300_000
    s, _ = go(aws, ctx, g)                         # still a full scan (not recorded yet); finishes
    assert s["full_scan"] is True and s["synced"] == 2
    assert "fullScanCompletedDate" in meta(aws)


def test_oldest_first(aws, ctx):
    put(aws, "new.txt")
    aws["s3"].put_object(Bucket=BUCKET, Key=PREFIX + "newer.txt", Body=b"x")
    g = FakeGraph()
    go(aws, ctx, g)
    assert [n for n, _ in g.uploads] == ["new.txt", "newer.txt"]


def test_incremental_window_vs_full_scan(aws, ctx):
    put(aws, "old.txt")
    later = REAL_NOW + timedelta(hours=72)             # object is now 72 h old
    clock = lambda: later.timestamp()
    today = later.strftime("%Y-%m-%d")
    aws["table"].put_item(Item={"s3Key": "__meta__", "createdAt": 1, "lastSyncedAt": 1,
                                "fullScanCompletedDate": today})
    g = FakeGraph()
    s, _ = go(aws, ctx, g, clock=clock)
    assert s["full_scan"] is False and s["candidates"] == 0 and g.uploads == []
    s, _ = go(aws, ctx, g, event={"full": True}, clock=clock)
    assert s["full_scan"] is True and s["synced"] == 1
    # a different (earlier-recorded) date forces a full scan too
    put(aws, "old2.txt")
    aws["table"].update_item(Key={"s3Key": "__meta__"}, UpdateExpression="SET fullScanCompletedDate = :d",
                             ExpressionAttributeValues={":d": "1999-01-01"})
    s, _ = go(aws, ctx, g, clock=clock)
    assert s["full_scan"] is True and s["synced"] == 1
    assert meta(aws)["fullScanCompletedDate"] == today


def test_incremental_includes_recent(aws, ctx):
    aws["table"].put_item(Item={"s3Key": "__meta__", "createdAt": 1,
                                "fullScanCompletedDate": datetime.now(timezone.utc).strftime("%Y-%m-%d")})
    put(aws, "recent.txt")
    s, _ = go(aws, ctx, FakeGraph())
    assert s["full_scan"] is False and s["synced"] == 1


# --- dry run --------------------------------------------------------------------------

def test_dry_run_makes_no_writes_and_no_metric(aws, ctx, capsys):
    for i in range(25):
        put(aws, f"f{i:02}.txt")
    g = FakeGraph()
    s, reasons = go(aws, ctx, g, event={"dry_run": True})
    assert s["dry_run"] and s["pending"] == 25 and len(s["samples"]) == 20 and s["synced"] == 0
    assert g.uploads == [] and reasons == []
    assert table_dump(aws) == []
    assert emf(capsys) == []
    # also with a collision and expiring cert: still no raise reasons, no writes
    put(aws, "A.txt"); put(aws, "a.TXT")
    aws["ssm"].put_parameter(Name=CERT_PARAM, Value=cert_value(1), Type="SecureString", Overwrite=True)
    s, reasons = go(aws, ctx, g, event={"dry_run": True, "full": True})
    assert reasons == [] and table_dump(aws) == [] and s["collisions"] == 1


# --- staleness metric -------------------------------------------------------------------

def test_staleness_is_weekday_only(aws, ctx, capsys):
    fri = datetime(2026, 1, 9, 12, tzinfo=timezone.utc)
    mon = datetime(2026, 1, 12, 12, tzinfo=timezone.utc)
    aws["table"].put_item(Item={"s3Key": "__meta__", "createdAt": int(fri.timestamp()) - 99999,
                                "lastSyncedAt": int(fri.timestamp()), "fullScanCompletedDate": "2026-01-12"})
    s, _ = go(aws, ctx, FakeGraph(), clock=lambda: mon.timestamp())
    out = emf(capsys)
    assert len(out) == 1 and out[0]["SyncStalenessHours"] == 24.0


def test_staleness_falls_back_to_created_and_resets_on_sync(aws, ctx, capsys):
    tue = datetime(2026, 1, 13, 12, tzinfo=timezone.utc)
    aws["table"].put_item(Item={"s3Key": "__meta__", "createdAt": int(tue.timestamp()) - 3 * 3600,
                                "fullScanCompletedDate": "2026-01-13"})
    go(aws, ctx, FakeGraph(), clock=lambda: tue.timestamp())
    assert emf(capsys)[0]["SyncStalenessHours"] == 3.0
    put(aws, "a.txt")
    go(aws, ctx, FakeGraph(), clock=lambda: tue.timestamp())
    assert emf(capsys)[0]["SyncStalenessHours"] == 0.0


# --- cert expiry ---------------------------------------------------------------------------

def test_cert_expiry_warns_once_per_day(aws, ctx):
    aws["ssm"].put_parameter(Name=CERT_PARAM, Value=cert_value(10), Type="SecureString", Overwrite=True)
    g = FakeGraph()
    _, r1 = go(aws, ctx, g)
    assert r1 == ["cert_expiring"]
    _, r2 = go(aws, ctx, g)
    assert r2 == []
    tomorrow = REAL_NOW + timedelta(days=1)
    _, r3 = go(aws, ctx, g, clock=lambda: tomorrow.timestamp())
    assert r3 == ["cert_expiring"]


def test_healthy_cert_no_warning(aws, ctx):
    _, r = go(aws, ctx, FakeGraph())
    assert r == []


# --- misc ----------------------------------------------------------------------------------

def test_lease_must_exceed_function_timeout(aws):
    with pytest.raises(ConfigError):
        go(aws, FakeContext(600_001), FakeGraph())


# --- handler end to end -----------------------------------------------------------------------

@responses.activate
def test_handler_end_to_end_and_single_raise(aws, ctx, monkeypatch, capsys):
    monkeypatch.setattr(auth, "get_token", lambda cfg, force_refresh=False: "tok")
    monkeypatch.setattr(graphmod, "_sleep", lambda s: None)
    put(aws, "ok.txt", b"abc")
    responses.put("https://graph.microsoft.com/v1.0/drives/b!drive-id/items/FOLDERID:/ok.txt:/content",
                  json={"id": "i", "size": 3})
    out = app.handler({}, ctx)
    assert out["synced"] == 1 and "samples" not in out
    assert ledger_item(aws, "ok.txt")["status"] == "DONE"
    capsys.readouterr()
    put(aws, "A.txt"); put(aws, "a.TXT")
    with pytest.raises(SyncRunError, match="collision"):
        app.handler({}, ctx)
    assert len(emf(capsys)) == 1                    # metric emitted before the raise
    assert meta(aws)["lastRunAt"]
    out = app.handler({"dry_run": True}, ctx)       # dry run never raises
    assert out["collisions"] == 1 and out["dry_run"] is True


@responses.activate
def test_handler_graph_down_raises_systemic_without_penalty(aws, ctx, monkeypatch):
    monkeypatch.setattr(auth, "get_token", lambda cfg, force_refresh=False: "tok")
    monkeypatch.setattr(graphmod, "_sleep", lambda s: None)
    put(aws, "ok.txt", b"abc")
    responses.put("https://graph.microsoft.com/v1.0/drives/b!drive-id/items/FOLDERID:/ok.txt:/content",
                  status=503)
    with pytest.raises(SyncRunError, match="systemic_stop"):
        app.handler({}, ctx)
    assert len(responses.calls) == 4
    assert ledger_item(aws, "ok.txt")["attempts"] == 0
