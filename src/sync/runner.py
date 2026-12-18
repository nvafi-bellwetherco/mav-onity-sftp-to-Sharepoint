"""The run loop: list -> select -> claim -> upload -> mark."""
from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from botocore.exceptions import BotoCoreError, ClientError

from . import auth, metrics
from .config import Config, ConfigError, check_lease, log
from .filters import find_collisions, ineligible_reason, sanitize_path
from .graph import AlreadyExistsError, GraphClient, GraphError, TransientGraphError
from .ledger import DONE, Ledger

SAMPLE_LIMIT = 20
_STALE_OBJECT_CODES = {"PreconditionFailed", "412", "NoSuchKey"}


def needs_work(item: dict[str, Any] | None, etag: str, now: int, max_attempts: int) -> bool:
    """Step 4: does this listed object need a claim attempt?"""
    if item is None or item.get("etag") != etag:
        return True
    if item.get("status") == DONE:
        return False
    if int(item.get("attempts", 0)) >= max_attempts:      # permanent failure
        return False
    return int(item.get("leaseUntil", 0)) < now


def is_systemic(exc: BaseException) -> bool:
    if isinstance(exc, GraphError):
        return exc.systemic
    return isinstance(exc, (TransientGraphError, auth.AuthError, ConfigError, ClientError, BotoCoreError))


def _list_eligible(s3: Any, cfg: Config) -> tuple[int, list[dict[str, Any]]]:
    listed = 0
    eligible: list[dict[str, Any]] = []
    kwargs: dict[str, Any] = {"Bucket": cfg.bucket, "Prefix": cfg.source_prefix}
    if not cfg.recursive:
        kwargs["Delimiter"] = "/"
    while True:
        page = s3.list_objects_v2(**kwargs)
        for obj in page.get("Contents", []):
            listed += 1
            reason = ineligible_reason(obj["Key"], obj["Size"], cfg.source_prefix,
                                       recursive=cfg.recursive, exclude=cfg.exclude_prefixes)
            if reason:
                log(logging.DEBUG, "skip_ineligible", key=obj["Key"], reason=reason)
                continue
            eligible.append({"key": obj["Key"], "size": obj["Size"],
                             "etag": obj["ETag"].strip('"'), "modified": obj["LastModified"]})
        if not page.get("IsTruncated"):
            return listed, eligible
        kwargs["ContinuationToken"] = page["NextContinuationToken"]


def run(cfg: Config, event: dict[str, Any], context: Any, *, s3: Any, ledger: Ledger,
        graph: GraphClient, clock: Callable[[], float] = time.time) -> tuple[dict[str, Any], list[str]]:
    """Execute one scheduled run. Returns (summary, raise_reasons); the caller raises if reasons."""
    remaining_ms = context.get_remaining_time_in_millis
    check_lease(cfg, remaining_ms())
    event = event if isinstance(event, dict) else {}
    dry = bool(event.get("dry_run"))
    now = int(clock())
    now_dt = datetime.fromtimestamp(now, timezone.utc)
    today = now_dt.strftime("%Y-%m-%d")

    meta = ledger.get_meta()
    full = bool(event.get("full")) or not meta or meta.get("fullScanCompletedDate") != today
    summary: dict[str, Any] = {
        "listed": 0, "eligible": 0, "candidates": 0, "pending": 0, "synced": 0,
        "skipped_duplicate": 0, "skipped_exists": 0, "failed": 0, "permanent_failed": 0, "collisions": 0,
        "mark_done_failed": 0, "stopped_by_time_guard": False, "full_scan": full, "dry_run": dry}
    reasons: list[str] = []
    aborted = False        # systemic stop or unexpected error: the scan was cut short

    try:
        aborted = _work(cfg, summary, reasons, now, now_dt, full, dry, remaining_ms, s3, ledger, graph, clock,
                        max_age_hours=_max_age(cfg, event))
    except Exception as exc:    # noqa: BLE001 - the run must still update meta and emit the metric
        aborted = True
        log(logging.ERROR, "run_failed", error_type=type(exc).__name__)
        reasons.append(f"unexpected_error:{type(exc).__name__}")

    if dry:
        log(logging.INFO, "run_summary", **summary)
        return summary, []

    cert_warn_date = None
    try:
        left = auth.cert_not_after(cfg) - now_dt
        if left < timedelta(days=cfg.cert_expiry_warn_days) and (meta or {}).get("certWarnDate") != today:
            cert_warn_date = today
            reasons.append("cert_expiring")
            log(logging.ERROR, "cert_expiring", days_left=left.days)
    except Exception as exc:    # noqa: BLE001
        reasons.append(f"cert_unavailable:{type(exc).__name__}")
        log(logging.ERROR, "cert_unavailable", error_type=type(exc).__name__)

    scan_done = full and not aborted and not summary["stopped_by_time_guard"]
    try:
        ledger.update_meta(now, full_scan_date=today if scan_done else None,
                           synced=summary["synced"] > 0, cert_warn_date=cert_warn_date)
    except Exception as exc:    # noqa: BLE001
        reasons.append(f"meta_update_failed:{type(exc).__name__}")
        log(logging.ERROR, "meta_update_failed", error_type=type(exc).__name__)

    meta = meta or {}
    last_synced = now if summary["synced"] > 0 else meta.get("lastSyncedAt")
    base = last_synced or meta.get("createdAt") or now
    metrics.emit_staleness(metrics.weekday_hours_between(float(base), float(now)), now,
                           namespace=cfg.metric_namespace)
    log(logging.INFO, "run_summary", **summary)
    return summary, reasons


def _max_age(cfg: Config, event: dict[str, Any]) -> int:
    """MAX_AGE_HOURS, or a positive integer `max_age_hours` in the event (manual catch-up runs)."""
    override = event.get("max_age_hours")
    if isinstance(override, int) and not isinstance(override, bool) and override > 0:
        return override
    return cfg.max_age_hours


def _work(cfg: Config, summary: dict[str, Any], reasons: list[str], now: int, now_dt: datetime,
          full: bool, dry: bool, remaining_ms: Callable[[], int], s3: Any, ledger: Ledger,
          graph: GraphClient, clock: Callable[[], float], max_age_hours: int = 0) -> bool:
    """Steps 2-6. Returns True if the run was cut short by a systemic stop."""
    listed, eligible = _list_eligible(s3, cfg)
    summary["listed"], summary["eligible"] = listed, len(eligible)

    prefix_len = len(cfg.source_prefix)
    groups = find_collisions({o["key"]: o["key"][prefix_len:] for o in eligible})
    if groups:
        summary["collisions"] = len(groups)
        excluded = {k for g in groups for k in g}
        for g in groups:
            log(logging.ERROR, "name_collision", keys=g)
        eligible = [o for o in eligible if o["key"] not in excluded]
        reasons.append("collision")

    if max_age_hours:
        # Like rclone --max-age: older objects are never considered (they may have been archived
        # out of the SharePoint folder on purpose, and must not be copied back).
        cutoff = now_dt - timedelta(hours=max_age_hours)
        candidates = [o for o in eligible if o["modified"] >= cutoff]
        summary["max_age_hours"] = max_age_hours
    elif full:
        candidates = eligible
    else:
        cutoff = now_dt - timedelta(hours=cfg.incremental_window_hours)
        candidates = [o for o in eligible if o["modified"] >= cutoff]
    summary["candidates"] = len(candidates)

    items = ledger.batch_get([o["key"] for o in candidates]) if candidates else {}
    pending = sorted((o for o in candidates
                      if needs_work(items.get(o["key"]), o["etag"], now, cfg.max_attempts)),
                     key=lambda o: o["modified"])
    for o in candidates:
        it = items.get(o["key"])
        if it and it.get("etag") == o["etag"] and it.get("status") != DONE \
                and int(it.get("attempts", 0)) >= cfg.max_attempts:
            log(logging.WARNING, "skip_permanent_failure", key=o["key"])
    summary["pending"] = len(pending)
    summary["skipped_duplicate"] = len(candidates) - len(pending)

    if dry:
        summary["samples"] = [o["key"] for o in pending[:SAMPLE_LIMIT]]
        return False

    started = 0
    for obj in pending:
        if remaining_ms() < cfg.time_guard_seconds * 1000:
            summary["stopped_by_time_guard"] = True
            log(logging.WARNING, "time_guard_stop")
            break
        if started and cfg.min_throughput_mbps:
            # Leave a large file for the next run (which starts with it, oldest first) rather than
            # start an upload that the Lambda timeout would cut off.
            need_ms = obj["size"] / (cfg.min_throughput_mbps * 1_000_000) * 1000
            if remaining_ms() - cfg.time_guard_seconds * 1000 < need_ms:
                summary["stopped_by_time_guard"] = True
                log(logging.WARNING, "time_guard_stop_large_file", key=obj["key"], size=obj["size"])
                break
        started += 1
        if _process(cfg, obj, items.get(obj["key"]), summary, reasons, s3, ledger, graph, clock):
            return True
    return False


def _process(cfg: Config, obj: dict[str, Any], prior: dict[str, Any] | None, summary: dict[str, Any],
             reasons: list[str], s3: Any, ledger: Ledger, graph: GraphClient,
             clock: Callable[[], float]) -> bool:
    """Handle one file. Returns True when the run must stop (systemic error)."""
    key, etag, size = obj["key"], obj["etag"], obj["size"]
    claimed = False
    try:
        claim = ledger.claim(key, etag, size, prior, now=int(clock()))
        if not claim.claimed:
            summary["skipped_duplicate"] += 1
            log(logging.INFO, "skip_busy", key=key)
            return False
        claimed = True
        try:
            resp = s3.get_object(Bucket=cfg.bucket, Key=key, IfMatch=f'"{etag}"')
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") in _STALE_OBJECT_CODES:
                ledger.release(key, etag)
                summary["skipped_duplicate"] += 1
                log(logging.INFO, "object_changed_after_listing", key=key)
                return False
            raise
        version_id = resp.get("VersionId")
        try:
            try:
                item = graph.upload(sanitize_path(key[len(cfg.source_prefix):]), resp["Body"], size)
                result = "uploaded"
            except AlreadyExistsError:
                item, result = {}, "exists"
        finally:
            resp["Body"].close()
        if ledger.mark_done(key, etag, version_id or "null", item.get("id", ""),
                            item.get("eTag", ""), size, now=int(clock()), result=result):
            if result == "exists":
                summary["skipped_exists"] += 1
                log(logging.INFO, "skip_exists_in_sharepoint", key=key)
            else:
                summary["synced"] += 1
                log(logging.INFO, "synced", key=key, size=size)
        else:
            summary["mark_done_failed"] += 1
            log(logging.ERROR, "mark_done_failed", key=key)
        return False
    except Exception as exc:    # noqa: BLE001 - classified below
        text = f"{type(exc).__name__}: {exc}" if isinstance(exc, (GraphError, TransientGraphError)) \
            else type(exc).__name__
        if is_systemic(exc):
            log(logging.ERROR, "systemic_error", key=key, error=text[:200])
            reasons.append(f"systemic_stop:{type(exc).__name__}")
            if claimed:
                try:
                    ledger.release(key, etag)
                except Exception as rel:    # noqa: BLE001
                    log(logging.ERROR, "release_failed", key=key, error_type=type(rel).__name__)
            return True
        summary["failed"] += 1
        log(logging.ERROR, "file_failed", key=key, error=text[:200])
        if not claimed:     # unexpected failure in claiming itself: nothing to record
            return False
        attempts = claim.attempts + 1
        try:
            if ledger.mark_failed(key, etag, attempts, text):
                summary["permanent_failed"] += 1
                reasons.append("permanent_failure")
                log(logging.ERROR, "permanent_failure", key=key, attempts=attempts)
        except Exception as rec:    # noqa: BLE001
            log(logging.ERROR, "mark_failed_error", key=key, error_type=type(rec).__name__)
        return False
