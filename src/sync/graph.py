"""Microsoft Graph upload client: simple PUT, upload sessions, retry/backoff."""
from __future__ import annotations

import email.utils
import logging
import random
import time
from datetime import datetime, timezone
from typing import Any, BinaryIO, Callable
from urllib.parse import quote, urlparse

import requests

from . import auth
from .config import Config, log
from .filters import encode_path

GRAPH = "https://graph.microsoft.com/v1.0"
CONNECT_TIMEOUT = 5
READ_TIMEOUT_MAX = 60
TIME_RESERVE_S = 10                    # always leave this much Lambda time
SIMPLE_LIMIT = 4 * 1024 * 1024         # >= this uses an upload session
CHUNK_SIZE = 64 * 327680               # 20 MiB; must be a multiple of 320 KiB (max 60 MiB)
MAX_ATTEMPTS = 4
RETRY_STATUS = {429, 500, 502, 503, 504}
MAX_DELAY = 60.0
SAFETY_MARGIN_MS = 5000                # keep this much Lambda time after a sleep
# SharePoint rewrites Office Open XML files on upload (library metadata promotion), so the stored
# size can grow. For these, a stored size >= the source size is accepted.
OOXML_EXTENSIONS = {".docx", ".docm", ".dotx", ".xlsx", ".xlsm", ".xltx", ".xlsb", ".xlam",
                    ".pptx", ".pptm", ".potx", ".ppsx"}

_sleep: Callable[[float], None] = time.sleep


class GraphError(RuntimeError):
    """Non-retryable failure. `systemic` means the platform/permissions are at fault, not the file."""

    def __init__(self, message: str, status: int | None = None, systemic: bool = False):
        super().__init__(message)
        self.status = status
        self.systemic = systemic


class AlreadyExistsError(RuntimeError):
    """CONFLICT_BEHAVIOR=fail and a file with that name is already in SharePoint (HTTP 409)."""


class TransientGraphError(RuntimeError):
    """Retries exhausted or no time left; systemic (the next scheduled run retries)."""


def parse_retry_after(value: str | None, now: datetime | None = None) -> float | None:
    if not value:
        return None
    value = value.strip()
    if value.isdigit():
        return float(value)
    try:
        when = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    now = now or datetime.now(timezone.utc)
    return max(0.0, (when - now).total_seconds())


def _error_summary(resp: requests.Response) -> str:
    """Graph error code only (no body echo) to keep logs and ledger clean."""
    try:
        err = resp.json().get("error", {})
        return str(err.get("code", ""))[:100]
    except ValueError:
        return ""


class GraphClient:
    def __init__(self, cfg: Config, time_left_ms: Callable[[], int],
                 session: requests.Session | None = None):
        self.cfg = cfg
        self.time_left_ms = time_left_ms
        self.session = session or requests.Session()
        self._token: str | None = None

    # -- low level ------------------------------------------------------------
    def _auth_header(self, refresh: bool = False) -> dict[str, str]:
        if refresh or self._token is None:
            self._token = auth.get_token(self.cfg, force_refresh=refresh)
        return {"Authorization": f"Bearer {self._token}"}

    def _timeout(self) -> tuple[float, float]:
        """(connect, read) bounded by the Lambda time left; refuse to send with too little."""
        read = min(READ_TIMEOUT_MAX, self.time_left_ms() / 1000.0 - TIME_RESERVE_S)
        if read < CONNECT_TIMEOUT:
            raise TransientGraphError("not enough Lambda time left to send a request")
        return (CONNECT_TIMEOUT, read)

    def _delay(self, attempt: int, resp: requests.Response | None) -> float:
        hinted = parse_retry_after(resp.headers.get("Retry-After")) if resp is not None else None
        if hinted is not None:
            return min(hinted, MAX_DELAY)
        return random.uniform(0, min(MAX_DELAY, 2 ** attempt))   # full jitter

    def request(self, method: str, url: str, *, authed: bool = True, ok: tuple[int, ...] = (200, 201),
                headers: dict[str, str] | None = None, **kwargs: Any) -> requests.Response:
        refreshed = False
        attempt = 0
        while True:
            attempt += 1
            hdrs = dict(headers or {})
            if authed:
                hdrs.update(self._auth_header())
            timeout = self._timeout()
            resp: requests.Response | None = None
            reason: str
            try:
                resp = self.session.request(method, url, headers=hdrs, timeout=timeout, **kwargs)
            except requests.RequestException as exc:
                reason = type(exc).__name__          # never include the URL/message
            else:
                if resp.status_code in ok:
                    return resp
                if resp.status_code == 401 and authed and not refreshed:
                    refreshed = True
                    attempt -= 1
                    self._auth_header(refresh=True)
                    log(logging.WARNING, "graph_401_token_refreshed")
                    continue
                if resp.status_code not in RETRY_STATUS:
                    code = _error_summary(resp)
                    # 401 (after refresh), 403 and 404 on the drive/folder (authed requests) are systemic.
                    systemic = authed and resp.status_code in (401, 403, 404)
                    raise GraphError(f"graph {method} failed: HTTP {resp.status_code} {code}".strip(),
                                     resp.status_code, systemic)
                reason = f"HTTP {resp.status_code}"
            if attempt >= MAX_ATTEMPTS:
                raise TransientGraphError(f"graph {method} gave up after {attempt} attempts: {reason}")
            delay = self._delay(attempt, resp)
            if delay * 1000 + SAFETY_MARGIN_MS >= self.time_left_ms():
                raise TransientGraphError(f"not enough Lambda time to retry ({reason})")
            log(logging.WARNING, "graph_retry", attempt=attempt, reason=reason, delay=round(delay, 2))
            _sleep(delay)

    # -- uploads --------------------------------------------------------------
    def _item_path(self, name: str) -> str:
        drive = quote(self.cfg.drive_id, safe="!")
        folder = quote(self.cfg.folder_item_id, safe="")
        # `name` may be a relative path ("sub/dir/file.txt"); Graph creates missing parent folders.
        return f"{GRAPH}/drives/{drive}/items/{folder}:/{encode_path(name)}:"

    def resolve_folder(self, path: str) -> dict[str, Any]:
        """Read-only: the driveItem for `path` (relative to the drive root) and its sub-folder names."""
        drive = quote(self.cfg.drive_id, safe="!")
        resp = self.request("GET", f"{GRAPH}/drives/{drive}/root:/{encode_path(path.strip('/'))}"
                                   "?$select=id,name,webUrl,folder,parentReference", ok=(200,))
        item = resp.json()
        if "folder" not in item:
            raise GraphError(f"{path} is not a folder")
        kids = self.request("GET", f"{GRAPH}/drives/{drive}/items/{quote(item['id'], safe='')}/children"
                                   "?$select=name,folder&$top=999", ok=(200,)).json().get("value", [])
        return {"id": item["id"], "name": item.get("name"), "webUrl": item.get("webUrl"),
                "childCount": item.get("folder", {}).get("childCount"),
                "subfolders": sorted(k["name"] for k in kids if "folder" in k)}

    def upload(self, name: str, body: BinaryIO, size: int) -> dict[str, Any]:
        """Upload `size` bytes read from `body` as `name`; verify and return the driveItem.

        With CONFLICT_BEHAVIOR=fail, raises AlreadyExistsError if `name` already exists.
        """
        try:
            if size < SIMPLE_LIMIT:
                item = self._simple(name, body.read())
            else:
                item = self._session(name, body, size)
        except GraphError as exc:
            if exc.status == 409 and self.cfg.conflict_behavior == "fail":
                raise AlreadyExistsError(name) from None
            raise
        stored = item.get("size")
        if stored != size and not (_is_ooxml(name) and isinstance(stored, int) and stored >= size):
            raise GraphError(f"size mismatch after upload: expected {size}, got {stored}")
        return item

    def _simple(self, name: str, data: bytes) -> dict[str, Any]:
        url = self._item_path(name) + f"/content?@microsoft.graph.conflictBehavior={self.cfg.conflict_behavior}"
        resp = self.request("PUT", url, data=data,
                            headers={"Content-Type": "application/octet-stream"})
        return resp.json()

    def _session(self, name: str, body: BinaryIO, size: int) -> dict[str, Any]:
        resp = self.request("POST", self._item_path(name) + "/createUploadSession",
                            json={"item": {"@microsoft.graph.conflictBehavior": self.cfg.conflict_behavior}})
        upload_url = resp.json().get("uploadUrl", "")
        if urlparse(upload_url).scheme != "https":
            raise GraphError("createUploadSession returned an invalid uploadUrl")
        start = 0
        while start < size:
            chunk = _read_exactly(body, min(CHUNK_SIZE, size - start))
            if not chunk:
                raise GraphError("source ended before expected size")
            end = start + len(chunk) - 1
            resp = self.request(
                "PUT", upload_url, authed=False, data=chunk, ok=(200, 201, 202),
                headers={"Content-Range": f"bytes {start}-{end}/{size}",
                         "Content-Type": "application/octet-stream"})
            start = end + 1
            if start >= size:
                if resp.status_code not in (200, 201):
                    raise GraphError("upload session did not return the final driveItem")
                return resp.json()
        raise GraphError("upload session ended unexpectedly")


def _read_exactly(body: BinaryIO, n: int) -> bytes:
    parts: list[bytes] = []
    got = 0
    while got < n:
        part = body.read(n - got)
        if not part:
            break
        parts.append(part)
        got += len(part)
    return b"".join(parts)


def _is_ooxml(name: str) -> bool:
    dot = name.rfind(".")
    return dot != -1 and name[dot:].lower() in OOXML_EXTENSIONS
