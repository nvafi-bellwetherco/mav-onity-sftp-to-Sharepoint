"""Lambda entrypoint (scheduled): event {} | {"dry_run": true} | {"full": true}."""
from __future__ import annotations

from typing import Any

import boto3
from botocore.config import Config as BotoConfig

from . import runner
from .config import load_config
from .graph import GraphClient
from .ledger import Ledger

_clients: dict[str, Any] = {}
_BOTO = BotoConfig(connect_timeout=5, read_timeout=30, retries={"max_attempts": 3, "mode": "standard"})


class SyncRunError(RuntimeError):
    """Raised once, at the end of a run, so the Errors alarm fires."""


def _s3() -> Any:
    if "s3" not in _clients:
        _clients["s3"] = boto3.client("s3", config=_BOTO)
    return _clients["s3"]


def _resource() -> Any:
    if "ddb" not in _clients:
        _clients["ddb"] = boto3.resource("dynamodb", config=_BOTO)
    return _clients["ddb"]


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    cfg = load_config()
    if isinstance(event, dict) and event.get("action") == "resolve_folder":
        # Manual, read-only: look up SP_FOLDER_ITEM_ID for a path in SP_DRIVE_ID.
        path = str(event.get("path") or "")
        return GraphClient(cfg, context.get_remaining_time_in_millis).resolve_folder(path)
    ledger = Ledger(cfg.ledger_table, cfg.lease_seconds, cfg.max_attempts, resource=_resource())
    graph = GraphClient(cfg, context.get_remaining_time_in_millis)
    summary, reasons = runner.run(cfg, event, context, s3=_s3(), ledger=ledger, graph=graph)
    if reasons:
        raise SyncRunError("; ".join(reasons))
    return summary
