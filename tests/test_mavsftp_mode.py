"""mav-sftp-sharepointsync mode: RECURSIVE, CONFLICT_BEHAVIOR=fail, MAX_AGE_HOURS, EXCLUDE_PREFIXES.

These replace rclone `copy --max-age 1d --exclude-from <files already on SharePoint>`.
"""
import io
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest
import responses

from sync import auth, graph as graphmod
from sync.config import ConfigError, load_config
from sync.filters import encode_path, find_collisions, ineligible_reason, sanitize_path
from sync.graph import AlreadyExistsError, GraphClient, GraphError

from conftest import FakeContext, put
from test_runner import FakeGraph, go, ledger_item

MODE = {"recursive": True, "conflict_behavior": "fail", "max_age_hours": 48}


class ExistsGraph(FakeGraph):
    """Graph fake where some paths already exist in SharePoint."""

    def __init__(self, existing=()):
        super().__init__()
        self.existing = set(existing)

    def upload(self, name, body, size):
        if name in self.existing:
            body.read()
            raise AlreadyExistsError(name)
        return super().upload(name, body, size)


# --- config --------------------------------------------------------------------

def test_library_defaults_are_conservative():
    cfg = load_config()
    assert (cfg.recursive, cfg.conflict_behavior, cfg.max_age_hours, cfg.exclude_prefixes) == \
        (False, "replace", 0, ())
    assert cfg.metric_namespace == "rocket-sharepointsync"


def test_mode_env_parsed(monkeypatch):
    monkeypatch.setenv("RECURSIVE", "true")
    monkeypatch.setenv("CONFLICT_BEHAVIOR", "fail")
    monkeypatch.setenv("MAX_AGE_HOURS", "24")
    monkeypatch.setenv("EXCLUDE_PREFIXES", " archive/ , /other/ ,")
    monkeypatch.setenv("METRIC_NAMESPACE", "mav-sftp-sharepointsync")
    cfg = load_config()
    assert cfg.recursive and cfg.conflict_behavior == "fail" and cfg.max_age_hours == 24
    assert cfg.exclude_prefixes == ("archive/", "other/")
    assert cfg.metric_namespace == "mav-sftp-sharepointsync"


@pytest.mark.parametrize("name,value", [("CONFLICT_BEHAVIOR", "rename"), ("RECURSIVE", "yes"),
                                        ("SOURCE_PREFIX", "no-slash")])
def test_mode_env_rejected(monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(ConfigError):
        load_config()


def test_empty_source_prefix_allowed_but_must_be_set(monkeypatch):
    monkeypatch.setenv("SOURCE_PREFIX", "")
    assert load_config().source_prefix == ""
    monkeypatch.delenv("SOURCE_PREFIX")
    with pytest.raises(ConfigError):
        load_config()


# --- filters -------------------------------------------------------------------

def test_recursive_eligibility():
    assert ineligible_reason("p/a/b.txt", 3, "p/") == "nested"
    assert ineligible_reason("p/a/b.txt", 3, "p/", recursive=True) is None
    assert ineligible_reason("p/a/", 0, "p/", recursive=True) == "folder_marker"
    assert ineligible_reason("p/a/b.filepart", 3, "p/", recursive=True) == "temporary_file"
    assert ineligible_reason("p/x.filepart/b.txt", 3, "p/", recursive=True) is None
    assert ineligible_reason("p/skip/b.txt", 3, "p/", recursive=True, exclude=("skip/",)) == "excluded_prefix"
    assert ineligible_reason("p/a/:/b.txt", 3, "p/", recursive=True) is None      # ":" -> "_"
    assert ineligible_reason("p/a/ ./b.txt", 3, "p/", recursive=True) == "empty_name"


def test_path_sanitise_encode_and_collisions():
    assert sanitize_path("misc files/a:b.xlsx") == "misc files/a_b.xlsx"
    assert sanitize_path("plain.txt") == "plain.txt"
    assert encode_path("misc files/a#b.txt") == "misc%20files/a%23b.txt"
    assert find_collisions({"k1": "Dir/a.txt", "k2": "dir/A.TXT", "k3": "other/a.txt"}) == [["k1", "k2"]]


# --- runner --------------------------------------------------------------------

def test_recursive_mirrors_paths_and_skips_excluded(aws, ctx):
    put(aws, "top.txt")
    put(aws, "miscfiles/report.xlsx")
    put(aws, "deep/a/b/c.csv")
    put(aws, "archive/ldf.txt")
    put(aws, "miscfiles/")                       # folder marker
    g = FakeGraph()
    s, reasons = go(aws, ctx, g, **MODE, exclude_prefixes=("archive/",))
    assert reasons == []
    assert sorted(n for n, _ in g.uploads) == ["deep/a/b/c.csv", "miscfiles/report.xlsx", "top.txt"]
    assert s["synced"] == 3 and s["max_age_hours"] == 48
    assert ledger_item(aws, "miscfiles/report.xlsx")["syncResult"] == "uploaded"


def test_existing_in_sharepoint_marked_done_and_never_retried(aws, ctx):
    put(aws, "miscfiles/already.txt")
    put(aws, "new.txt")
    g = ExistsGraph(existing={"miscfiles/already.txt"})
    s, reasons = go(aws, ctx, g, **MODE)
    assert reasons == [] and s["synced"] == 1 and s["skipped_exists"] == 1
    it = ledger_item(aws, "miscfiles/already.txt")
    assert it["status"] == "DONE" and it["syncResult"] == "exists"
    # Archived out of SharePoint later by Power Automate: never copied back.
    g.existing.clear()
    s2, _ = go(aws, ctx, g, **MODE)
    assert s2["synced"] == 0 and [n for n, _ in g.uploads] == ["new.txt"]


def test_max_age_excludes_old_objects_even_on_full_scan(aws, ctx):
    put(aws, "old.txt")
    put(aws, "new.txt")
    g = FakeGraph()
    later = (datetime.now(timezone.utc) + timedelta(hours=30)).timestamp()
    # 30 h later with a 24 h window: both objects are now too old.
    s, _ = go(aws, ctx, g, event={"full": True}, clock=lambda: later, **{**MODE, "max_age_hours": 24})
    assert s["candidates"] == 0 and g.uploads == []
    # A manual catch-up run can widen the window.
    s, _ = go(aws, ctx, g, event={"max_age_hours": 72}, clock=lambda: later, **MODE)
    assert s["synced"] == 2


def test_bad_max_age_override_ignored(aws, ctx):
    put(aws, "a.txt")
    s, _ = go(aws, ctx, FakeGraph(), event={"max_age_hours": "999"}, **MODE)
    assert s["max_age_hours"] == 48


def test_replaced_source_is_retried_once_with_fail(aws, ctx):
    """A re-drop with a new etag is tried again; if the name is still in SharePoint it is left alone."""
    put(aws, "a.txt")
    g = ExistsGraph()
    go(aws, ctx, g, **MODE)
    put(aws, "a.txt", b"corrected")
    g.existing.add("a.txt")
    s, reasons = go(aws, ctx, g, **MODE)
    assert reasons == [] and s["skipped_exists"] == 1
    assert [d for n, d in g.uploads] == [b"data"]


def test_metric_namespace_used(aws, ctx, capsys):
    import json
    put(aws, "a.txt")
    go(aws, ctx, FakeGraph(), **MODE, metric_namespace="mav-sftp-sharepointsync")
    lines = [json.loads(l) for l in capsys.readouterr().out.splitlines() if '"_aws"' in l]
    assert lines[-1]["_aws"]["CloudWatchMetrics"][0]["Namespace"] == "mav-sftp-sharepointsync"


# --- graph ---------------------------------------------------------------------

BASE = "https://graph.microsoft.com/v1.0/drives/b!drive-id/items/FOLDERID:/"


@pytest.fixture
def fail_client(monkeypatch):
    monkeypatch.setattr(graphmod, "_sleep", lambda s: None)
    monkeypatch.setattr(auth, "get_token", lambda cfg, force_refresh=False: "tok")
    return GraphClient(replace(load_config(), conflict_behavior="fail"), lambda: 100_000)


@responses.activate
def test_fail_mode_simple_put_409_is_already_exists(fail_client):
    url = BASE + "misc%20files/a.txt:/content"
    responses.put(url, status=409, json={"error": {"code": "nameAlreadyExists"}})
    with pytest.raises(AlreadyExistsError):
        fail_client.upload("misc files/a.txt", io.BytesIO(b"abc"), 3)
    assert "conflictBehavior=fail" in responses.calls[0].request.url
    assert len(responses.calls) == 1


@responses.activate
def test_fail_mode_upload_session_409(fail_client):
    responses.post(BASE + "big.bin:/createUploadSession", status=409,
                   json={"error": {"code": "nameAlreadyExists"}})
    size = graphmod.SIMPLE_LIMIT
    with pytest.raises(AlreadyExistsError):
        fail_client.upload("big.bin", io.BytesIO(b"x" * size), size)
    assert b'"fail"' in responses.calls[0].request.body


@responses.activate
def test_replace_mode_409_still_a_file_error(monkeypatch):
    monkeypatch.setattr(auth, "get_token", lambda cfg, force_refresh=False: "tok")
    c = GraphClient(load_config(), lambda: 100_000)
    responses.put(BASE + "a.txt:/content", status=409, json={"error": {"code": "resourceLocked"}})
    with pytest.raises(GraphError) as e:
        c.upload("a.txt", io.BytesIO(b"abc"), 3)
    assert e.value.status == 409 and not e.value.systemic


@responses.activate
def test_xlsb_size_growth_accepted(fail_client):
    responses.put(BASE + "r.xlsb:/content", json={"id": "i", "size": 900})
    assert fail_client.upload("r.xlsb", io.BytesIO(b"x" * 800), 800)["id"] == "i"


# --- large files, folder lookup ---------------------------------------------------

def test_large_file_left_for_next_run_unless_first(aws):
    put(aws, "small.txt", b"x" * 10)
    put(aws, "z_big.bin", b"x" * 3_000_000)          # 3 MB at 0.01 MB/s = 300 s
    ctx = FakeContext(200_000)
    g = FakeGraph()
    s, reasons = go(aws, ctx, g, **MODE, min_throughput_mbps=0.01, time_guard_seconds=20)
    assert [n for n, _ in g.uploads] == ["small.txt"] and s["stopped_by_time_guard"] and reasons == []
    s, _ = go(aws, ctx, g, **MODE, min_throughput_mbps=0.01, time_guard_seconds=20)
    assert [n for n, _ in g.uploads] == ["small.txt", "z_big.bin"]   # first in its run: always started


@responses.activate
def test_resolve_folder(fail_client):
    root = "https://graph.microsoft.com/v1.0/drives/b!drive-id/root:/MAV_Reporting/fromSFTP"
    responses.get(root, json={"id": "FID", "name": "fromSFTP", "webUrl": "u", "folder": {"childCount": 2}})
    responses.get("https://graph.microsoft.com/v1.0/drives/b!drive-id/items/FID/children",
                  json={"value": [{"name": "miscfiles", "folder": {}}, {"name": "a.txt"}]})
    out = fail_client.resolve_folder("/MAV_Reporting/fromSFTP/")
    assert out["id"] == "FID" and out["subfolders"] == ["miscfiles"]
    assert all(c.request.method == "GET" for c in responses.calls)


@responses.activate
def test_resolve_folder_via_handler(aws, monkeypatch):
    from sync import app
    monkeypatch.setattr(auth, "get_token", lambda cfg, force_refresh=False: "tok")
    root = "https://graph.microsoft.com/v1.0/drives/b!drive-id/root:/X"
    responses.get(root, json={"id": "FID", "folder": {"childCount": 0}})
    responses.get("https://graph.microsoft.com/v1.0/drives/b!drive-id/items/FID/children", json={"value": []})
    assert app.handler({"action": "resolve_folder", "path": "X"}, FakeContext())["id"] == "FID"
