import json
import logging

import pytest
import sentry_sdk

from influencers_club_mcp import sentry_config, server
from influencers_club_mcp.api_client import ApiError

# Up here because an event quotes the source lines around each stack frame.
TOKEN = "secret-token"
HANDLE = "some-handle"


@pytest.fixture
def events(monkeypatch):
    """Events Sentry would send, with the real configuration and no network."""
    sent = []
    real_init = sentry_sdk.init

    def offline_init(**options):
        real_init(**options, before_send=lambda event, hint: sent.append(event), send_client_reports=False)

    monkeypatch.setattr(sentry_sdk, "init", offline_init)
    monkeypatch.setattr(sentry_config.importlib.metadata, "version", lambda _name: "1.2.3")
    monkeypatch.setenv("SENTRY_DSN", "https://key@example.invalid/1")
    sentry_config.configure_sentry()
    yield sent
    sentry_sdk.get_client().close()
    sentry_sdk.get_global_scope().set_client(None)


def test_off_without_a_dsn(monkeypatch):
    monkeypatch.delenv("SENTRY_DSN", raising=False)
    monkeypatch.setattr(sentry_sdk, "init", lambda **_: pytest.fail("Sentry started"))
    sentry_config.configure_sentry()


def test_unexpected_tool_error_is_reported_without_local_data(events):
    logging.getLogger("influencers_club_mcp.api_client").warning("params=%s", HANDLE)
    try:
        token = TOKEN
        raise KeyError("missing")
    except KeyError as e:
        server._error_response(e)
    [event] = events
    assert event["exception"]["values"][0]["type"] == "KeyError"
    assert event["release"] == "1.2.3"
    payload = json.dumps(event, default=str)
    assert TOKEN not in payload
    assert HANDLE not in payload


def test_api_failures_are_reported_without_their_message(events):
    server._error_response(ApiError(503, f"body quoting {HANDLE}"))
    [event] = events
    assert "status=503" in event["logentry"]["formatted"]
    assert HANDLE not in json.dumps(event, default=str)


@pytest.mark.parametrize("error", [ApiError(404, "no such creator"), ValueError("bad platform")])
def test_caller_mistakes_are_not_reported(events, error):
    server._error_response(error)
    assert events == []
