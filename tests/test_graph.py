import io
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime

import pytest
import responses

from sync import auth, graph
from sync.config import load_config
from sync.graph import GraphClient, GraphError, TransientGraphError, parse_retry_after

BASE = "https://graph.microsoft.com/v1.0/drives/b!drive-id/items/FOLDERID:/f.txt:"
PUT_URL = BASE + "/content"


@pytest.fixture
def client(monkeypatch):
    sleeps = []
    monkeypatch.setattr(graph, "_sleep", sleeps.append)
    tokens = []

    def fake_token(cfg, force_refresh=False):
        tokens.append(force_refresh)
        return "tok-refreshed" if force_refresh else "tok"
    monkeypatch.setattr(auth, "get_token", fake_token)
    c = GraphClient(load_config(), lambda: 100_000)
    c.sleeps, c.tokens = sleeps, tokens
    return c


@responses.activate
def test_simple_put(client):
    responses.put(PUT_URL, json={"id": "i", "size": 3, "eTag": "t"}, status=201)
    item = client.upload("f.txt", io.BytesIO(b"abc"), 3)
    assert item["id"] == "i"
    req = responses.calls[0].request
    assert "conflictBehavior=replace" in req.url
    assert req.headers["Authorization"] == "Bearer tok"
    assert req.body == b"abc"


@responses.activate
def test_retry_after_429(client):
    responses.put(PUT_URL, status=429, headers={"Retry-After": "7"})
    responses.put(PUT_URL, json={"id": "i", "size": 3})
    client.upload("f.txt", io.BytesIO(b"abc"), 3)
    assert client.sleeps == [7.0]


@responses.activate
def test_retry_after_capped_and_date(client):
    responses.put(PUT_URL, status=503, headers={"Retry-After": "3600"})
    responses.put(PUT_URL, json={"id": "i", "size": 3})
    client.upload("f.txt", io.BytesIO(b"abc"), 3)
    assert client.sleeps == [60.0]
    when = datetime.now(timezone.utc) + timedelta(seconds=30)
    assert 25 < parse_retry_after(format_datetime(when)) <= 30
    assert parse_retry_after("garbage") is None


@responses.activate
def test_gives_up_after_four_attempts(client):
    responses.put(PUT_URL, status=500)
    with pytest.raises(TransientGraphError):
        client.upload("f.txt", io.BytesIO(b"abc"), 3)
    assert len(responses.calls) == 4


@responses.activate
def test_no_sleep_past_lambda_time(client):
    client.time_left_ms = lambda: 20_000
    responses.put(PUT_URL, status=429, headers={"Retry-After": "30"})
    with pytest.raises(TransientGraphError, match="not enough"):
        client.upload("f.txt", io.BytesIO(b"abc"), 3)
    assert client.sleeps == [] and len(responses.calls) == 1


@responses.activate
def test_connection_error_retried(client):
    import requests
    responses.put(PUT_URL, body=requests.ConnectionError("boom https://secret"))
    responses.put(PUT_URL, json={"id": "i", "size": 3})
    client.upload("f.txt", io.BytesIO(b"abc"), 3)
    assert len(responses.calls) == 2


@responses.activate
def test_401_refreshes_once(client):
    responses.put(PUT_URL, status=401)
    responses.put(PUT_URL, json={"id": "i", "size": 3})
    client.upload("f.txt", io.BytesIO(b"abc"), 3)
    assert client.tokens == [False, True]
    assert responses.calls[1].request.headers["Authorization"] == "Bearer tok-refreshed"


@responses.activate
def test_401_twice_is_systemic(client):
    responses.put(PUT_URL, status=401)
    with pytest.raises(GraphError) as e:
        client.upload("f.txt", io.BytesIO(b"abc"), 3)
    assert e.value.status == 401 and e.value.systemic and len(responses.calls) == 2
    assert client.tokens == [False, True]      # refreshed exactly once


@responses.activate
def test_timeout_bounded_by_remaining_time(client):
    responses.put(PUT_URL, json={"id": "i", "size": 3})
    client.upload("f.txt", io.BytesIO(b"abc"), 3)
    assert responses.calls[0].request.req_kwargs["timeout"] == (5, 60)          # 100 s left -> capped at 60
    client.time_left_ms = lambda: 32_000
    responses.put(PUT_URL, json={"id": "i", "size": 3})
    client.upload("f.txt", io.BytesIO(b"abc"), 3)
    assert responses.calls[1].request.req_kwargs["timeout"] == (5, 22)          # 32 - 10


@responses.activate
def test_too_little_time_raises_without_sending(client):
    client.time_left_ms = lambda: 14_999                                         # read timeout would be < 5
    with pytest.raises(TransientGraphError):
        client.upload("f.txt", io.BytesIO(b"abc"), 3)
    assert len(responses.calls) == 0


@responses.activate
def test_404_on_folder_is_systemic_but_other_4xx_is_not(client):
    responses.put(PUT_URL, status=404)
    with pytest.raises(GraphError) as e:
        client.upload("f.txt", io.BytesIO(b"abc"), 3)
    assert e.value.systemic
    responses.replace(responses.PUT, PUT_URL, status=400, json={"error": {"code": "invalidRequest"}})
    with pytest.raises(GraphError) as e:
        client.upload("f.txt", io.BytesIO(b"abc"), 3)
    assert not e.value.systemic


@responses.activate
def test_403_permanent_no_retry(client):
    responses.put(PUT_URL, status=403, json={"error": {"code": "accessDenied", "message": "secret-ish"}})
    with pytest.raises(GraphError, match="403 accessDenied") as e:
        client.upload("f.txt", io.BytesIO(b"abc"), 3)
    assert e.value.systemic
    assert "secret-ish" not in str(e.value)
    assert len(responses.calls) == 1 and client.sleeps == []


@responses.activate
def test_size_mismatch_fails(client):
    responses.put(PUT_URL, json={"id": "i", "size": 99})
    with pytest.raises(GraphError, match="size mismatch"):
        client.upload("f.txt", io.BytesIO(b"abc"), 3)


@responses.activate
def test_ooxml_growth_accepted(client):
    url = PUT_URL.replace("f.txt", "Book.xlsx")
    responses.put(url, json={"id": "i", "size": 8})
    assert client.upload("Book.xlsx", io.BytesIO(b"abc"), 3)["size"] == 8


@responses.activate
def test_ooxml_shrink_still_fails(client):
    url = PUT_URL.replace("f.txt", "Book.xlsx")
    responses.put(url, json={"id": "i", "size": 2})
    with pytest.raises(GraphError, match="size mismatch"):
        client.upload("Book.xlsx", io.BytesIO(b"abc"), 3)


@responses.activate
def test_name_is_encoded(client):
    url = "https://graph.microsoft.com/v1.0/drives/b!drive-id/items/FOLDERID:/a%20b%26.txt:/content"
    responses.put(url, json={"id": "i", "size": 1})
    client.upload("a b&.txt", io.BytesIO(b"x"), 1)


@responses.activate
def test_upload_session_large_file(client, monkeypatch):
    monkeypatch.setattr(graph, "CHUNK_SIZE", 10 * 327680)
    size = 4 * 1024 * 1024 + 10 * 327680 + 5      # 3 chunks (10*320KiB each)
    data = b"z" * size
    up = "https://upload.example.sharepoint.com/sess?tempauth=abc"
    responses.post(BASE + "/createUploadSession", json={"uploadUrl": up})
    responses.put(up, status=202, json={})
    responses.put(up, status=202, json={})
    responses.put(up, status=201, json={"id": "big", "size": size})
    item = client.upload("f.txt", io.BytesIO(data), size)
    assert item["id"] == "big"
    create = responses.calls[0].request
    assert b"replace" in create.body
    chunks = responses.calls[1:]
    assert len(chunks) == 3
    for c in chunks:
        assert "Authorization" not in c.request.headers       # never send token to upload URL
    assert chunks[0].request.headers["Content-Range"] == f"bytes 0-{graph.CHUNK_SIZE - 1}/{size}"
    assert chunks[-1].request.headers["Content-Range"].endswith(f"-{size - 1}/{size}")
    assert graph.CHUNK_SIZE % 327680 == 0


@responses.activate
def test_upload_session_size_verified(client, monkeypatch):
    monkeypatch.setattr(graph, "CHUNK_SIZE", 10 * 327680)
    size = graph.SIMPLE_LIMIT
    up = "https://upload.example.sharepoint.com/sess"
    responses.post(BASE + "/createUploadSession", json={"uploadUrl": up})
    responses.put(up, status=202)
    responses.put(up, status=201, json={"id": "big", "size": size - 1})
    with pytest.raises(GraphError, match="size mismatch"):
        client.upload("f.txt", io.BytesIO(b"z" * size), size)


@responses.activate
def test_upload_session_rejects_non_https_url(client):
    responses.post(BASE + "/createUploadSession", json={"uploadUrl": "http://evil/x"})
    with pytest.raises(GraphError, match="uploadUrl"):
        client.upload("f.txt", io.BytesIO(b"z" * graph.SIMPLE_LIMIT), graph.SIMPLE_LIMIT)


@responses.activate
def test_chunk_416_is_file_specific(client):
    size = graph.SIMPLE_LIMIT
    up = "https://upload.example.sharepoint.com/sess"
    responses.post(BASE + "/createUploadSession", json={"uploadUrl": up})
    responses.put(up, status=416)
    with pytest.raises(GraphError) as e:
        client.upload("f.txt", io.BytesIO(b"z" * size), size)
    assert e.value.status == 416 and not e.value.systemic
