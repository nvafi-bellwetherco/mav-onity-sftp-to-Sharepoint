"""Environment configuration and structured JSON logging."""
from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from typing import Any

_REQUIRED = (
    "BUCKET", "LEDGER_TABLE", "CERT_PARAM",
    "TENANT_ID", "CLIENT_ID", "SP_DRIVE_ID", "SP_FOLDER_ITEM_ID",
)


class ConfigError(RuntimeError):
    pass


@dataclass(frozen=True)
class Config:
    bucket: str
    source_prefix: str
    ledger_table: str
    cert_param: str
    tenant_id: str
    client_id: str
    drive_id: str
    folder_item_id: str
    lease_seconds: int = 600
    max_attempts: int = 5
    time_guard_seconds: int = 20
    incremental_window_hours: int = 48
    cert_expiry_warn_days: int = 30
    # Library defaults (top level, replace) match rocket-sharepointsync; template.yaml sets this job's values.
    recursive: bool = False                  # walk sub-folders and mirror them under the target folder
    conflict_behavior: str = "replace"       # "replace" or "fail" (never overwrite; existing = done)
    max_age_hours: int = 0                   # >0: only objects modified in this window are ever considered
    exclude_prefixes: tuple[str, ...] = ()   # relative to source_prefix
    metric_namespace: str = "rocket-sharepointsync"
    min_throughput_mbps: float = 0.0         # >0: don't start a file that can't finish in the time left


def _int(env: dict[str, str], name: str, default: int) -> int:
    try:
        value = int(env.get(name) or default)
    except ValueError as exc:
        raise ConfigError(f"{name} must be an integer") from exc
    if value < 0:
        raise ConfigError(f"{name} must not be negative")
    return value


def _float(env: dict[str, str], name: str, default: float) -> float:
    try:
        value = float(env.get(name) or default)
    except ValueError as exc:
        raise ConfigError(f"{name} must be a number") from exc
    if value < 0:
        raise ConfigError(f"{name} must not be negative")
    return value


def _bool(env: dict[str, str], name: str, default: bool) -> bool:
    raw = (env.get(name) or "").strip().lower()
    if not raw:
        return default
    if raw not in ("true", "false"):
        raise ConfigError(f"{name} must be true or false")
    return raw == "true"


def load_config(env: dict[str, str] | None = None) -> Config:
    env = os.environ if env is None else env
    missing = [k for k in _REQUIRED if not env.get(k)]
    if "SOURCE_PREFIX" not in env:      # may be "" (bucket root), but must be set
        missing.append("SOURCE_PREFIX")
    if missing:
        raise ConfigError(f"missing environment variables: {', '.join(missing)}")
    cfg = Config(
        bucket=env["BUCKET"], source_prefix=env["SOURCE_PREFIX"],
        ledger_table=env["LEDGER_TABLE"], cert_param=env["CERT_PARAM"],
        tenant_id=env["TENANT_ID"], client_id=env["CLIENT_ID"],
        drive_id=env["SP_DRIVE_ID"], folder_item_id=env["SP_FOLDER_ITEM_ID"],
        lease_seconds=_int(env, "LEASE_SECONDS", 600),
        max_attempts=_int(env, "MAX_ATTEMPTS", 5),
        time_guard_seconds=_int(env, "TIME_GUARD_SECONDS", 20),
        incremental_window_hours=_int(env, "INCREMENTAL_WINDOW_HOURS", 48),
        cert_expiry_warn_days=_int(env, "CERT_EXPIRY_WARN_DAYS", 30),
        recursive=_bool(env, "RECURSIVE", False),
        conflict_behavior=(env.get("CONFLICT_BEHAVIOR") or "replace").strip().lower(),
        max_age_hours=_int(env, "MAX_AGE_HOURS", 0),
        exclude_prefixes=tuple(p.strip().lstrip("/") for p in (env.get("EXCLUDE_PREFIXES") or "").split(",")
                               if p.strip().lstrip("/")),
        metric_namespace=env.get("METRIC_NAMESPACE") or "rocket-sharepointsync",
        min_throughput_mbps=_float(env, "MIN_THROUGHPUT_MBPS", 0.0),
    )
    if cfg.max_attempts < 1:
        raise ConfigError("MAX_ATTEMPTS must be at least 1")
    if cfg.conflict_behavior not in ("replace", "fail"):
        raise ConfigError("CONFLICT_BEHAVIOR must be replace or fail")
    if cfg.source_prefix and not cfg.source_prefix.endswith("/"):
        raise ConfigError("SOURCE_PREFIX must be empty or end with /")
    return cfg


def check_lease(cfg: Config, remaining_ms: int) -> None:
    """The lease must outlive the whole invocation (contract: lease*1000 > remaining_ms)."""
    if not cfg.lease_seconds * 1000 > remaining_ms:
        raise ConfigError("LEASE_SECONDS must be greater than the function timeout")


# --- logging -----------------------------------------------------------------

_logger = logging.getLogger("sync")
_logger.setLevel(os.environ.get("LOG_LEVEL", "INFO").upper())


def log(level: int, event: str, **fields: Any) -> None:
    """Emit one JSON log line. Callers must never pass secrets or file bytes."""
    if _logger.isEnabledFor(level):
        _logger.log(level, json.dumps({"event": event, **fields}, default=str))
