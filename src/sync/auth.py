"""Microsoft Entra client-credentials auth with a certificate held in SSM.

msal (and, through it, cryptography) are imported lazily, only when a token is
actually needed, so no-op runs on a 128 MB function stay fast.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any

import boto3

from .config import Config, ConfigError, log

SCOPES = ["https://graph.microsoft.com/.default"]

_cert: dict[str, Any] | None = None   # cached per warm container
_app: Any = None


class AuthError(RuntimeError):
    pass


def load_cert(cfg: Config) -> dict[str, Any]:
    """Return the cert parameter (cached). Never log the returned value."""
    global _cert
    if _cert is None:
        resp = boto3.client("ssm").get_parameter(Name=cfg.cert_param, WithDecryption=True)
        try:
            data = json.loads(resp["Parameter"]["Value"])
        except ValueError as exc:
            raise ConfigError("certificate parameter is not valid JSON") from exc
        if not isinstance(data, dict) or not data.get("private_key_pem") or not data.get("thumbprint_sha1"):
            raise ConfigError("certificate parameter is not provisioned (run the keygen function)")
        _cert = data
    return _cert


def cert_not_after(cfg: Config) -> datetime:
    raw = str(load_cert(cfg).get("not_after", ""))
    try:
        when = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ConfigError("certificate parameter has no valid not_after") from exc
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def _build_app(cfg: Config, cert: dict[str, Any]) -> Any:
    import msal   # lazy: heavy import
    return msal.ConfidentialClientApplication(
        cfg.client_id,
        authority=f"https://login.microsoftonline.com/{cfg.tenant_id}",
        client_credential={"private_key": cert["private_key_pem"],
                           "thumbprint": cert["thumbprint_sha1"]},
    )


def _get_app(cfg: Config) -> Any:
    global _app
    if _app is None:
        cert = load_cert(cfg)
        try:
            _app = _build_app(cfg, cert)
        except Exception as exc:   # never include the message (could echo key material)
            raise AuthError(f"could not build MSAL app: {type(exc).__name__}") from None
    return _app


def get_token(cfg: Config, force_refresh: bool = False) -> str:
    """Return a Graph token. force_refresh drops the cached cert and MSAL app."""
    global _cert, _app
    if force_refresh:
        _cert = None
        _app = None
    result = _get_app(cfg).acquire_token_for_client(scopes=SCOPES)
    token = result.get("access_token")
    if not token:
        code = result.get("error", "unknown")   # error code only, never the response
        log(logging.ERROR, "token_acquisition_failed", error=code)
        raise AuthError(f"token acquisition failed: {code}")
    return token


def reset() -> None:
    """Clear module caches (used by tests)."""
    global _cert, _app
    _cert = None
    _app = None
