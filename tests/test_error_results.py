"""A failed call reaches the client marked as an error, with advice that fits the failure.

Every case goes through the protocol, as a client receives it, with the API replaced by
a mock transport that answers with the bodies the API sends.
"""

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from influencers_club_mcp import server
from influencers_club_mcp.api_client import ApiError, InfluencersApiClient

BATCH = {"enrichment_mode": "raw", "platform": "instagram", "values": ["nike", "adidas"]}
SEARCH = {"platform": "instagram", "filters": {"is_verified": True}}

DAILY_LIMIT = {
    "error": "Your daily credit limit has been reached. Access will reset tomorrow.",
    "error_code": "daily_limit_exceeded",
    "retry_after": 30412,  # the seconds to midnight UTC
}
THROTTLED = {"error": "Too many requests. Please try again later.", "error_code": "throttled", "retry_after": 12}
ALLOWANCE_USED_UP = {"error": "Discovery API credit limit reached. Your allowance is topped up on subscription renewal."}
BATCH_RATE_LIMIT = {
    "error": "Rate limit exceeded",
    "error_code": "batch_rate_limit",
    "message": "Maximum 5 batch submissions per minute allowed. Please wait.",
    "retry_after": 60,
}
WRONG_LOCATION = {
    "error": [{"field": "location", "error": "Invalid location: 'Atlantis' is not a valid location"}],
    "error_code": "invalid_filters",
}


@pytest.fixture
def api(monkeypatch):
    monkeypatch.setenv("INFLUENCERS_CLUB_API_KEY", "key")
    fake = SimpleNamespace(requests=[])

    def answer(request):
        fake.requests.append(request)
        if isinstance(fake.answer, Exception):
            raise fake.answer
        return fake.answer

    client = InfluencersApiClient()
    client._client = httpx.AsyncClient(base_url="https://api.test", transport=httpx.MockTransport(answer))
    monkeypatch.setattr(server, "client", client)
    return fake


def call(tool: str, **arguments):
    """One tool call through the protocol, as a client's result arrives."""
    async def scenario():
        async with create_connected_server_and_client_session(server.mcp) as session:
            return await session.call_tool(tool, arguments)

    return asyncio.run(scenario())


def body(result) -> dict:
    return json.loads(result.content[0].text)


@pytest.mark.parametrize("lost_answer", [
    httpx.ReadTimeout("timed out"),
    httpx.Response(504, text="<html><body><h1>504 Gateway Time-out</h1></body></html>"),
])
def test_a_batch_start_with_no_answer_is_left_to_the_user(api, lost_answer):
    """The batch may be running and a second one is charged too: no retry, ask first."""
    api.answer = lost_answer
    result = call("create_batch_enrichment", **BATCH)
    out = body(result)
    assert result.isError is True and out["retryable"] is False
    assert out["message"].endswith("(the batch may already be running: ask the user before sending it again)")
    assert len(api.requests) == 1


def test_a_refused_batch_start_may_be_sent_again_after_the_wait(api):
    api.answer = httpx.Response(429, json=BATCH_RATE_LIMIT)
    result = call("create_batch_enrichment", **BATCH)
    assert result.isError is True
    assert body(result) == {"error": True, "status": 429, "message": BATCH_RATE_LIMIT["message"], "retryable": True,
                            "retry_after": 60}


def test_a_failure_before_the_batch_was_sent_keeps_its_own_advice(api, monkeypatch):
    async def no_token():
        raise ApiError(503, "Sign-in is unavailable", retryable=True)

    monkeypatch.setattr(server.client, "_headers", no_token)
    out = body(call("create_batch_enrichment", **BATCH))
    assert out == {"error": True, "status": 503, "message": "Sign-in is unavailable", "retryable": True}
    assert api.requests == []


def test_a_used_up_daily_limit_says_to_wait_not_to_retry(api):
    api.answer = httpx.Response(429, json=DAILY_LIMIT)
    result = call("discover_creators", **SEARCH)
    assert result.isError is True
    assert body(result) == {"error": True, "status": 429, "message": DAILY_LIMIT["error"], "retryable": False,
                            "retry_after": 30412}


def test_a_limit_is_worth_a_retry_only_when_the_api_names_a_short_wait(api):
    api.answer = httpx.Response(429, json=THROTTLED)
    out = body(call("discover_creators", **SEARCH))
    assert out["retryable"] is True and out["retry_after"] == 12

    api.answer = httpx.Response(429, json=ALLOWANCE_USED_UP)
    out = body(call("discover_creators", **SEARCH))
    assert out["retryable"] is False and "retry_after" not in out


def test_a_wait_that_is_not_a_number_keeps_the_error_and_its_message(api):
    api.answer = httpx.Response(429, json={**THROTTLED, "retry_after": "12"})
    out = body(call("discover_creators", **SEARCH))
    assert out == {"error": True, "status": 429, "message": THROTTLED["error"], "retryable": False}


def test_a_wrong_location_comes_back_as_an_error(api):
    api.answer = httpx.Response(400, json=WRONG_LOCATION)
    result = call("discover_creators", platform="instagram", filters={"location": ["Atlantis"]})
    out = body(result)
    assert result.isError is True and out["retryable"] is False
    assert "Invalid location: 'Atlantis'" in out["message"]
