"""oauth_manager.init() idempotency guard (#151).

One memory recall called init() 20-30 times, each re-reading three files and
logging two INFO lines. The guard may skip the reload only while nothing that
init() reads could have changed.
"""

import importlib
import json
import logging
import os
import sys

import pytest

_LOGGER = "services.oauth_manager"


def _write_creds(path, access, refresh="test-refresh", expires_at=4_102_444_800_000):
    path.write_text(json.dumps({
        "claudeAiOauth": {
            "accessToken": access,
            "refreshToken": refresh,
            "expiresAt": expires_at,
        },
    }))


@pytest.fixture
def om(monkeypatch, tmp_path):
    mod = sys.modules.get("services.oauth_manager")
    if mod is None or not hasattr(mod, "_init_signature"):
        # A sibling test may have left a stub module behind.
        monkeypatch.delitem(sys.modules, "services.oauth_manager", raising=False)
        mod = importlib.import_module("services.oauth_manager")
    primary = tmp_path / "primary.json"
    failover = tmp_path / "failover.json"
    state = tmp_path / "state.json"
    _write_creds(primary, "test-access-1")
    _write_creds(failover, "test-failover-access")
    monkeypatch.setattr(mod, "CREDENTIALS_PATH", str(primary))
    monkeypatch.setattr(mod, "FAILOVER_CREDENTIALS_PATH", str(failover))
    monkeypatch.setattr(mod, "FAILOVER_STATE_PATH", str(state))
    monkeypatch.setattr(mod, "_patched", True)  # no SDK monkey-patch side effect
    monkeypatch.setattr(mod, "OAUTH_NO_REFRESH", False)
    monkeypatch.delenv("OAUTH_INIT_GUARD", raising=False)
    # init() pops these; let monkeypatch restore them afterwards.
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    mod._reset_for_tests()
    yield mod
    mod._reset_for_tests()


@pytest.fixture
def read_calls(om, monkeypatch):
    calls = []
    real = om._read_credentials

    def counting(path=None):
        calls.append(path)
        return real(path)

    monkeypatch.setattr(om, "_read_credentials", counting)
    return calls


def _oauth_records(caplog):
    return [r for r in caplog.records if r.name == _LOGGER]


def test_second_init_skips_reload_and_logs_nothing(om, read_calls, caplog):
    assert om.init() is True
    assert len(read_calls) == 2  # primary + failover
    read_calls.clear()
    caplog.clear()

    with caplog.at_level(logging.DEBUG, logger=_LOGGER):
        assert om.init() is True

    assert read_calls == []
    assert _oauth_records(caplog) == []
    assert om.get_access_token() == "test-access-1"


def test_replaced_credentials_file_is_reloaded(om, read_calls, tmp_path):
    assert om.init() is True
    replacement = tmp_path / "primary.json.tmp"
    _write_creds(replacement, "test-access-2", refresh="test-refresh-2")
    os.replace(replacement, om.CREDENTIALS_PATH)  # how _save_credentials rotates
    read_calls.clear()

    assert om.init() is True

    assert read_calls  # full load ran
    assert om.get_access_token() == "test-access-2"
    assert om._accounts["primary"].refresh_token == "test-refresh-2"


def test_discarded_hard_expired_token_forces_full_path(om, read_calls):
    assert om.init() is True
    acct = om._accounts["primary"]
    acct.expires_at = 1
    om._discard_hard_expired_access(acct)
    assert acct.access_token is None
    read_calls.clear()

    assert om.init() is True

    assert read_calls
    assert acct.access_token == "test-access-1"


def test_failover_state_change_is_reloaded(om, read_calls):
    assert om.init() is True
    assert om.get_active_account() == "primary"
    with open(om.FAILOVER_STATE_PATH, "w") as f:
        json.dump({"active": "failover", "reason": "quota", "primary_retry_at": None}, f)
    read_calls.clear()

    assert om.init() is True

    assert read_calls
    assert om.get_active_account() == "failover"


def test_in_memory_account_switch_forces_full_path(om, read_calls):
    assert om.init() is True
    om._set_active("failover", reason="quota", retry_at=None)  # persist failed
    read_calls.clear()

    assert om.init() is True

    assert read_calls


def test_guard_expires_after_max_age(om, read_calls, monkeypatch):
    assert om.init() is True
    monkeypatch.setattr(om, "_init_loaded_at", om._init_loaded_at - om._INIT_GUARD_MAX_AGE_S - 1)
    read_calls.clear()

    assert om.init() is True

    assert read_calls


def test_missing_primary_file_never_takes_fast_path(om, read_calls):
    assert om.init() is True
    os.remove(om.CREDENTIALS_PATH)
    read_calls.clear()

    om.init()

    assert read_calls


def test_flag_off_restores_unguarded_reload(om, read_calls, monkeypatch, caplog):
    monkeypatch.setenv("OAUTH_INIT_GUARD", "0")
    assert om.init() is True
    read_calls.clear()
    caplog.clear()

    with caplog.at_level(logging.INFO, logger=_LOGGER):
        assert om.init() is True

    assert len(read_calls) == 2
    messages = [r.getMessage() for r in _oauth_records(caplog)]
    assert any(m.startswith("OAuth failover credentials loaded") for m in messages)
    assert any(m.startswith("OAuth loaded") for m in messages)
