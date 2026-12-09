"""Authentication fail-closed regressions."""

import pytest
from fastapi import HTTPException

import adapters.http_api as http_api


class _Cfg:
    def __init__(self, api_key, host="127.0.0.1"):
        self._server = {"api_key": api_key, "host": host}

    def get_section(self, name):
        assert name == "server"
        return dict(self._server)


@pytest.fixture(autouse=True)
def _clear_env(monkeypatch):
    monkeypatch.delenv("ECHOMIND_API_KEY", raising=False)
    monkeypatch.delenv("ECHOMIND_API_TOKEN", raising=False)
    http_api._AUTH_LOGGED = None


def _configure(monkeypatch, api_key, host="127.0.0.1"):
    cfg = _Cfg(api_key, host)
    monkeypatch.setattr(http_api, "get_config_manager", lambda: cfg)
    return cfg


def test_empty_key_is_explicit_no_auth(monkeypatch):
    _configure(monkeypatch, "")
    assert http_api._auth_state()[0] == "off"
    assert http_api.verify_api_key("") == ""


def test_unresolved_env_reference_is_misconfigured(monkeypatch):
    _configure(monkeypatch, "${ECHOMIND_API_KEY}")
    assert http_api._auth_state()[0] == "misconfigured"
    with pytest.raises(HTTPException) as exc:
        http_api.verify_api_key("")
    assert exc.value.status_code == 401


def test_unresolved_reference_does_not_fall_back_to_other_env(monkeypatch):
    _configure(monkeypatch, "${TYPO_KEY}")
    monkeypatch.setenv("ECHOMIND_API_KEY", "fallback-secret")
    assert http_api._auth_state()[0] == "misconfigured"


def test_resolved_reference_enables_auth(monkeypatch):
    _configure(monkeypatch, "${ECHOMIND_API_KEY}")
    monkeypatch.setenv("ECHOMIND_API_KEY", "secret")
    assert http_api._auth_state()[:2] == ("on", "secret")
    assert http_api.verify_api_key("secret") == "secret"


def test_literal_key_requires_matching_header(monkeypatch):
    _configure(monkeypatch, "secret")
    assert http_api.verify_api_key("secret") == "secret"
    with pytest.raises(HTTPException) as exc:
        http_api.verify_api_key("wrong")
    assert exc.value.status_code == 403
    with pytest.raises(HTTPException) as exc:
        http_api.verify_api_key("")
    assert exc.value.status_code == 403


def test_ready_reports_auth_misconfigured_without_valid_key(monkeypatch):
    _configure(monkeypatch, "${MISSING_KEY}")
    response = http_api.ready(None)
    assert response.status_code == 503
    assert b"auth_misconfigured" in response.body
