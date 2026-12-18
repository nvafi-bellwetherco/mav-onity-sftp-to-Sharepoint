import json
import subprocess
import sys

import pytest

from sync import auth
from sync.config import ConfigError, load_config
from conftest import CERT_PARAM, cert_value


class FakeApp:
    built = 0

    def __init__(self, cert):
        FakeApp.built += 1
        self.cert = cert

    def acquire_token_for_client(self, scopes):
        return {"access_token": "T-" + self.cert["thumbprint_sha1"]}


@pytest.fixture
def fake(monkeypatch, aws):
    FakeApp.built = 0
    monkeypatch.setattr(auth, "_build_app", lambda cfg, cert: FakeApp(cert))
    return aws


def test_cert_loaded_from_ssm_and_cached(fake):
    cfg = load_config()
    assert auth.get_token(cfg) == "T-AB"
    fake["ssm"].delete_parameter(Name=CERT_PARAM)           # cached: SSM not read again
    assert auth.get_token(cfg) == "T-AB" and FakeApp.built == 1


def test_refresh_drops_cached_cert_and_app(fake):
    cfg = load_config()
    auth.get_token(cfg)
    new = json.loads(cert_value())
    new["thumbprint_sha1"] = "ZZ"
    fake["ssm"].put_parameter(Name=CERT_PARAM, Value=json.dumps(new), Type="SecureString", Overwrite=True)
    assert auth.get_token(cfg) == "T-AB"
    assert auth.get_token(cfg, force_refresh=True) == "T-ZZ" and FakeApp.built == 2


def test_unprovisioned_cert_rejected(fake):
    fake["ssm"].put_parameter(Name=CERT_PARAM, Value="{}", Type="SecureString", Overwrite=True)
    with pytest.raises(ConfigError):
        auth.get_token(load_config())


def test_token_failure_raises_code_only(monkeypatch, fake):
    class Bad(FakeApp):
        def acquire_token_for_client(self, scopes):
            return {"error": "invalid_client", "error_description": "SECRET-DETAIL"}
    monkeypatch.setattr(auth, "_build_app", lambda cfg, cert: Bad(cert))
    with pytest.raises(auth.AuthError, match="invalid_client") as e:
        auth.get_token(load_config())
    assert "SECRET-DETAIL" not in str(e.value)


def test_cert_not_after(fake):
    assert auth.cert_not_after(load_config()).year >= 2026


def test_msal_and_cryptography_not_imported_until_needed():
    code = ("import sys; sys.path.insert(0, 'src')\n"
            "import sync.app, sync.runner, sync.auth, sync.graph, sync.ledger, sync.metrics\n"
            "bad = [m for m in ('msal', 'cryptography') if m in sys.modules]\n"
            "assert not bad, bad")
    root = __file__.rsplit("/tests/", 1)[0]
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
