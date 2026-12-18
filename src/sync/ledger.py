"""DynamoDB idempotency ledger. Uses only GetItem, UpdateItem and BatchGetItem.

The run-level `__meta__` item lives in the same table under s3Key "__meta__".
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

import boto3
from botocore.exceptions import ClientError

MAX_ERROR_LEN = 300
META_KEY = "__meta__"
DONE, IN_PROGRESS, PENDING, FAILED = "DONE", "IN_PROGRESS", "PENDING", "FAILED"


@dataclass(frozen=True)
class Claim:
    claimed: bool
    attempts: int = 0       # attempts recorded on the item after the claim


def _failed_condition(exc: ClientError) -> bool:
    return exc.response["Error"]["Code"] == "ConditionalCheckFailedException"


class Ledger:
    def __init__(self, table_name: str, lease_seconds: int = 600, max_attempts: int = 5,
                 resource: Any = None):
        self.lease_seconds = lease_seconds
        self.max_attempts = max_attempts
        self.resource = resource or boto3.resource("dynamodb")
        self.table = self.resource.Table(table_name)

    # -- per-file items ---------------------------------------------------------
    def claim(self, key: str, etag: str, size: int, prior: dict[str, Any] | None,
              now: int | None = None) -> Claim:
        """Conditionally take the lease.

        Succeeds if the item does not exist, OR (etag differs AND (status != IN_PROGRESS OR lease expired)),
        OR (status != DONE AND lease expired AND attempts < MAX). A different version never takes over an
        unexpired IN_PROGRESS lease. If the etag changed, attempts restarts at 0 (decided from `prior`,
        the BatchGetItem result; the condition itself is evaluated atomically by DynamoDB).
        """
        now = int(time.time()) if now is None else now
        etag_changed = prior is not None and prior.get("etag") != etag
        attempts_expr = "attempts = :zero" if (prior is None or etag_changed) else \
            "attempts = if_not_exists(attempts, :zero)"
        try:
            resp = self.table.update_item(
                Key={"s3Key": key},
                UpdateExpression=(f"SET etag = :e, #sz = :sz, #st = :ip, leaseUntil = :lease, "
                                  f"claimedAt = :now, {attempts_expr} REMOVE lastError"),
                ConditionExpression=(
                    "attribute_not_exists(s3Key) "
                    "OR (etag <> :e AND (#st <> :ip OR leaseUntil < :now)) "
                    "OR (#st <> :done AND leaseUntil < :now AND attempts < :max)"),
                ExpressionAttributeNames={"#sz": "size", "#st": "status"},
                ExpressionAttributeValues={
                    ":e": etag, ":sz": size, ":ip": IN_PROGRESS, ":done": DONE, ":zero": 0,
                    ":lease": now + self.lease_seconds, ":now": now, ":max": self.max_attempts},
                ReturnValues="ALL_NEW",
            )
        except ClientError as exc:
            if not _failed_condition(exc):
                raise
            return Claim(False)
        return Claim(True, int(resp.get("Attributes", {}).get("attempts", 0)))

    def _guarded(self, key: str, etag: str, expr: str, values: dict[str, Any]) -> bool:
        """Update only while we still hold the claim (same etag, IN_PROGRESS)."""
        try:
            self.table.update_item(
                Key={"s3Key": key}, UpdateExpression=expr,
                ConditionExpression="etag = :e AND #st = :ip",
                ExpressionAttributeNames={n: a for n, a in
                                          (("#st", "status"), ("#sz", "size"), ("#at", "attempts"))
                                          if n in expr},
                ExpressionAttributeValues={":e": etag, ":ip": IN_PROGRESS, **values},
            )
            return True
        except ClientError as exc:
            if not _failed_condition(exc):
                raise
            return False

    def mark_done(self, key: str, etag: str, version_id: str, sp_item_id: str, sp_etag: str,
                  size: int, now: int | None = None, result: str = "uploaded") -> bool:
        """Returns False if the claim was lost (the caller must log and count it).

        `result` is "uploaded", or "exists" when CONFLICT_BEHAVIOR=fail found the file already there.
        """
        now = int(time.time()) if now is None else now
        expr = ("SET #st = :done, versionId = :v, spItemId = :i, spETag = :t, syncedAt = :now, "
                "#sz = :sz, leaseUntil = :zero, syncResult = :r REMOVE lastError")
        return self._guarded(key, etag, expr, {
            ":done": DONE, ":v": version_id or "null", ":i": sp_item_id, ":t": sp_etag,
            ":now": now, ":sz": size, ":zero": 0, ":r": result})

    def release(self, key: str, etag: str) -> bool:
        """Give the claim back without counting an attempt."""
        return self._guarded(key, etag, "SET #st = :pend, leaseUntil = :zero",
                             {":pend": PENDING, ":zero": 0})

    def mark_failed(self, key: str, etag: str, attempts: int, error: str) -> bool:
        """Record a file-specific failure. `attempts` is the new total. Returns True if now permanent."""
        permanent = attempts >= self.max_attempts
        self._guarded(key, etag,
                      "SET #st = :st, #at = :n, lastError = :err, leaseUntil = :zero",
                      {":st": FAILED if permanent else PENDING, ":n": attempts,
                       ":err": error[:MAX_ERROR_LEN], ":zero": 0})
        return permanent

    def batch_get(self, keys: list[str]) -> dict[str, dict[str, Any]]:
        """Fetch ledger items for many keys (100 per BatchGetItem, retrying UnprocessedKeys)."""
        found: dict[str, dict[str, Any]] = {}
        name = self.table.name
        for i in range(0, len(keys), 100):
            request: dict[str, Any] | None = {
                name: {"Keys": [{"s3Key": k} for k in keys[i:i + 100]], "ConsistentRead": True}}
            tries = 0
            while request:
                resp = self.resource.batch_get_item(RequestItems=request)
                for item in resp["Responses"].get(name, []):
                    found[item["s3Key"]] = item
                request = resp.get("UnprocessedKeys") or None
                if request:
                    tries += 1
                    if tries > 5:
                        raise RuntimeError("BatchGetItem kept returning UnprocessedKeys")
                    time.sleep(min(2.0, 0.05 * 2 ** tries))
        return found

    # -- meta item --------------------------------------------------------------
    def get_meta(self) -> dict[str, Any] | None:
        return self.table.get_item(Key={"s3Key": META_KEY}, ConsistentRead=True).get("Item")

    def update_meta(self, now: int, *, full_scan_date: str | None = None,
                    synced: bool = False, cert_warn_date: str | None = None) -> None:
        sets = ["lastRunAt = :now", "createdAt = if_not_exists(createdAt, :now)"]
        values: dict[str, Any] = {":now": now}
        if full_scan_date:
            sets.append("fullScanCompletedDate = :fs")
            values[":fs"] = full_scan_date
        if synced:
            sets.append("lastSyncedAt = :now")
        if cert_warn_date:
            sets.append("certWarnDate = :cw")
            values[":cw"] = cert_warn_date
        self.table.update_item(Key={"s3Key": META_KEY}, UpdateExpression="SET " + ", ".join(sets),
                               ExpressionAttributeValues=values)
