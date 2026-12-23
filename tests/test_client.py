import httpx
import pytest

from conftest import FAKE_TOKEN, load
from convoso_mcp.client import (
    KNOWN_WRITE_ENDPOINTS,
    READ_ONLY_ENDPOINTS,
    ConfigError,
    ConvosoAPIError,
    ConvosoClient,
    RateLimiter,
    ReadOnlyViolation,
)


async def test_posts_form_with_token_to_v1(fake):
    fake.on("campaigns/search", load("campaigns_search"))
    c = fake.client()
    body = await c.post("campaigns/search")
    assert body["data"][0]["id"] == "1001"
    path, form = fake.requests[0]
    assert path == "campaigns/search"
    assert form["auth_token"] == FAKE_TOKEN


async def test_caller_cannot_override_token(fake):
    fake.on("users/search", [])
    c = fake.client()
    await c.post("users/search", {"auth_token": "someone-elses", "user": "x"})
    assert fake.requests[0][1]["auth_token"] == FAKE_TOKEN


async def test_empty_and_none_params_are_dropped_and_lists_joined(fake):
    fake.on("agent-performance/search", {"data": []})
    c = fake.client()
    await c.post("agent-performance/search", {"date_start": None, "campaign_ids": ["1", "2"], "x": "", "flag": True})
    form = fake.requests[0][1]
    assert "date_start" not in form and "x" not in form
    assert form["campaign_ids"] == "1,2"
    assert form["flag"] == "1"


@pytest.mark.parametrize("endpoint", sorted(KNOWN_WRITE_ENDPOINTS))
async def test_every_known_write_endpoint_is_refused_before_any_request(fake, endpoint):
    c = fake.client()
    with pytest.raises(ReadOnlyViolation):
        await c.post(endpoint, {"lead_id": "1"})
    assert fake.requests == []


def test_allowlist_and_write_list_do_not_overlap():
    assert READ_ONLY_ENDPOINTS.isdisjoint(KNOWN_WRITE_ENDPOINTS)
    for ep in READ_ONLY_ENDPOINTS:
        assert ep.endswith(("/search", "/retrieve", "/get-recordings")), ep


async def test_unknown_endpoint_refused(fake):
    with pytest.raises(ReadOnlyViolation):
        await fake.client().post("leads/anything-new")


def test_missing_token_is_a_clear_config_error(monkeypatch):
    monkeypatch.delenv("CONVOSO_AUTH_TOKEN", raising=False)
    with pytest.raises(ConfigError, match="CONVOSO_AUTH_TOKEN"):
        ConvosoClient()


def test_token_read_from_env(monkeypatch):
    monkeypatch.setenv("CONVOSO_AUTH_TOKEN", "  env-token  ")
    c = ConvosoClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={})))
    assert c._token == "env-token"
    assert "env-token" not in repr(c)


async def test_success_false_becomes_api_error_with_code(fake):
    fake.on("log/retrieve", load("error_bad_campaign"))
    with pytest.raises(ConvosoAPIError) as ei:
        await fake.client().post("log/retrieve", {"campaign_id": "9"})
    assert ei.value.code == 6026
    assert "Invalid campaign ID" in str(ei.value)


@pytest.mark.parametrize("status,phrase", [(401, "rejected the token"), (403, "isn't valid for this office"), (500, "internal error")])
async def test_http_errors_from_public_glossary(fake, status, phrase):
    fake.on("users/search", lambda f: httpx.Response(status, json={"success": False, "error": "nope"}))
    with pytest.raises(ConvosoAPIError, match=phrase):
        await fake.client(max_retries=0).post("users/search")


async def test_error_text_that_echoes_token_is_redacted(fake):
    fake.on("users/search", {"success": False, "error": f"bad token {FAKE_TOKEN} for auth_token={FAKE_TOKEN}"})
    with pytest.raises(ConvosoAPIError) as ei:
        await fake.client().post("users/search")
    assert FAKE_TOKEN not in str(ei.value)
    assert "[REDACTED]" in str(ei.value)


async def test_retries_on_503_then_succeeds(fake):
    calls = {"n": 0}

    def flaky(form):
        calls["n"] += 1
        if calls["n"] < 3:
            return httpx.Response(503)
        return {"data": []}

    fake.on("campaigns/search", flaky)
    assert await fake.client(max_retries=3).post("campaigns/search") == {"data": []}
    assert calls["n"] == 3


async def test_does_not_retry_on_401(fake):
    calls = {"n": 0}

    def deny(form):
        calls["n"] += 1
        return httpx.Response(401, json={"error": "Invalid authentication token"})

    fake.on("campaigns/search", deny)
    with pytest.raises(ConvosoAPIError):
        await fake.client(max_retries=3).post("campaigns/search")
    assert calls["n"] == 1


async def test_network_failure_after_retries_is_clean_error(fake):
    def boom(form):
        raise httpx.ConnectError("connection refused")

    fake.on("campaigns/search", boom)
    with pytest.raises(ConvosoAPIError, match="Couldn't reach Convoso"):
        await fake.client(max_retries=2).post("campaigns/search")
    assert len(fake.requests) == 3


async def test_timeout_after_retries(fake):
    def slow(form):
        raise httpx.ReadTimeout("slow")

    fake.on("campaigns/search", slow)
    with pytest.raises(ConvosoAPIError, match="didn't answer in time"):
        await fake.client(max_retries=1).post("campaigns/search")


async def test_non_json_body(fake):
    fake.on("campaigns/search", lambda f: httpx.Response(200, text="<html>maintenance</html>"))
    with pytest.raises(ConvosoAPIError, match="non-JSON"):
        await fake.client().post("campaigns/search")


async def test_rate_limiter_spaces_requests():
    now = {"t": 100.0}
    slept = []

    async def fake_sleep(sec):
        slept.append(sec)
        now["t"] += sec

    rl = RateLimiter(2.0, clock=lambda: now["t"], sleep=fake_sleep)
    await rl.wait()
    await rl.wait()
    await rl.wait()
    assert slept == [0.5, 0.5]
