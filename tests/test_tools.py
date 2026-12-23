"""End-to-end tool tests over an in-memory MCP connection, against the fake API."""

import json

import httpx
import pytest
from mcp import Client

from conftest import FAKE_TOKEN, load
from convoso_mcp.server import build_server


async def call(fake, name, args=None):
    srv = build_server(fake.client)
    async with Client(srv) as c:
        r = await c.call_tool(name, args or {})
    text = "".join(getattr(part, "text", "") for part in r.content)
    return r.is_error, (text if r.is_error else json.loads(text))


async def test_list_campaigns(fake):
    fake.on("campaigns/search", load("campaigns_search"))
    err, out = await call(fake, "list_campaigns")
    assert not err
    assert out["count"] == 3
    assert out["campaigns"][2] == {"id": "1003", "name": "Sample Old Test Campaign", "active": False, "last_call_date": "2029-11-02 10:00:00"}
    err, out = await call(fake, "list_campaigns", {"active_only": True})
    assert [c["id"] for c in out["campaigns"]] == ["1001", "1002"]


async def test_search_lists_all_queries_both_statuses(fake):
    fake.on("lists/search", lambda f: load("lists_search_active" if f["status"] == "1" else "lists_search_inactive"))
    err, out = await call(fake, "search_lists", {"status": "all", "campaign_id": "1001"})
    assert not err and out["count"] == 3
    assert [f["status"] for _, f in fake.requests] == ["1", "0"]
    assert all(f["campaign_id"] == "1001" for _, f in fake.requests)


async def test_search_call_logs_shapes_and_sends_filters(fake):
    fake.on("log/retrieve", load("log_retrieve_page"))
    err, out = await call(fake, "search_call_logs", {"start_time": "2030-01-14", "campaign_id": "1001", "call_type": "outbound", "limit": 9999})
    assert not err
    assert out["total_found"] == 3 and out["returned"] == 3
    assert out["calls"][0]["recording_count"] == 1
    assert "recordings" not in out["calls"][0]
    assert out["calls"][0]["call_length"] == 312
    _, form = fake.requests[0]
    assert form["start_time"] == "2030-01-14 00:00:00"
    assert form["call_type"] == "OUTBOUND"
    assert form["limit"] == "500"  # clamped to the documented maximum
    assert form["order"] == "DESC"
    assert form["include_recordings"] == "0"


async def test_search_call_logs_with_recordings(fake):
    fake.on("log/retrieve", load("log_retrieve_page"))
    _, out = await call(fake, "search_call_logs", {"include_recordings": True})
    assert out["calls"][0]["recordings"][0]["recording_id"] == "rec1"


async def test_search_call_logs_rejects_bad_call_type(fake):
    err, text = await call(fake, "search_call_logs", {"call_type": "ROBO"})
    assert err and "call_type must be one of" in text
    assert fake.requests == []


def _paged(form):
    rows = load("log_retrieve_all")["results"]
    off, lim = int(form["offset"]), int(form["limit"])
    return {"offset": off, "limit": lim, "total_found": len(rows), "results": rows[off : off + lim]}


async def test_summarize_calls_pages_and_groups(fake):
    fake.on("log/retrieve", _paged)
    err, out = await call(fake, "summarize_calls", {"start_time": "2030-01-14", "group_by": "campaign"})
    assert not err
    assert out["calls_counted"] == 1200 and out["complete"] is True
    assert len(fake.requests) == 3  # 500 + 500 + 200
    by = {g["campaign"]: g for g in out["groups"]}
    assert by["1001"]["calls"] == 800 and by["1002"]["calls"] == 400
    assert out["period"] == {"start": "2030-01-14 00:00:00", "end": "2030-01-14 23:59:59"}


async def test_summarize_calls_stops_at_cap_and_says_so(fake):
    fake.on("log/retrieve", _paged)
    _, out = await call(fake, "summarize_calls", {"start_time": "2030-01-14", "group_by": "agent", "max_calls": 600})
    assert out["calls_counted"] == 600 and out["complete"] is False and out["note"]
    assert {g["agent"] for g in out["groups"]} == {"2001", "2002", "2003", "2004"}
    assert all("agent_name" in g for g in out["groups"])


async def test_agent_performance_totals_and_contact_rate(fake):
    fake.on("agent-performance/search", load("agent_performance_1001"))
    _, out = await call(fake, "agent_performance", {"date_start": "2030-01-14", "campaign_ids": "1001, 1002"})
    assert out["totals"] == {"agents": 2, "calls": 200, "human_answered": 40, "contact_rate": 0.2}
    assert out["agents"][0]["contact_rate"] == 0.25
    assert fake.requests[0][1]["campaign_ids"] == "1001,1002"


async def test_compare_campaigns_ranks_by_contact_rate(fake):
    fake.on("campaigns/search", load("campaigns_search"))
    fake.on("agent-performance/search", lambda f: load(f"agent_performance_{f['campaign_ids']}"))
    _, out = await call(fake, "compare_campaigns", {"date_start": "2030-01-13"})
    ranked = [(c["campaign_id"], c["contact_rate"]) for c in out["campaigns"]]
    # 1003 is inactive and skipped by default; 1002 uses the keyed-by-id response shape
    assert ranked == [("1002", 0.5), ("1001", 0.2)]
    assert all(f.get("date_end") == "2030-01-13" for p, f in fake.requests if p.startswith("agent"))


async def test_agent_productivity_sums_seconds_by_state(fake):
    fake.on("agent-productivity/search", load("agent_productivity"))
    _, out = await call(fake, "agent_productivity", {"date_start": "2030-01-14", "agent_emails": "alpha@example.com"})
    alpha = out["agents"][0]
    assert alpha["user_id"] == "2001"
    assert alpha["seconds_by_state"] == {"PAUSED": 1800, "INCALL": 900, "READY": 600}
    assert alpha["total_seconds"] == 3300


async def test_agent_productivity_rejects_non_email(fake):
    err, text = await call(fake, "agent_productivity", {"agent_emails": "not an email"})
    assert err and "isn't an email" in text


async def test_live_agent_status(fake):
    fake.on("agent-monitor/search", load("agent_monitor"))
    _, out = await call(fake, "live_agent_status")
    assert out["summary"]["agent_incall"] == 1 and out["summary"]["agent_paused"] == 1
    assert out["agents"][1]["status_time_mmss"] == "05:00"
    assert "extension" not in out["agents"][0]


async def test_search_users_bare_list_response(fake):
    fake.on("users/search", load("users_search"))
    _, out = await call(fake, "search_users", {"query": "alpha"})
    assert out["count"] == 2 and out["users"][0]["email"] == "alpha@example.com"
    assert fake.requests[0][1]["user"] == "alpha"


async def test_search_leads_needs_a_filter(fake):
    err, text = await call(fake, "search_leads", {})
    assert err and "at least one filter" in text


async def test_search_leads_core_fields_only(fake):
    fake.on("leads/search", load("leads_search"))
    _, out = await call(fake, "search_leads", {"phone_number": "(212) 555-0101", "created_from": "2030-01-01"})
    lead = out["leads"][0]
    assert lead["id"] == "7001" and "carrier_name" not in lead and "date_of_birth" not in lead
    form = fake.requests[0][1]
    assert form["phone_number"] == "2125550101"
    assert form["created_at_start_date"] == "2030-01-01 00:00:00"


async def test_get_lead_recordings(fake):
    fake.on("leads/get-recordings", load("lead_recordings"))
    _, out = await call(fake, "get_lead_recordings", {"lead_id": "7001"})
    assert out["recordings"][0]["seconds"] == 312
    err, text = await call(fake, "get_lead_recordings", {"lead_id": "1,2"})
    assert err and "single lead id" in text


async def test_search_callbacks(fake):
    fake.on("callbacks/search", load("callbacks_search"))
    _, out = await call(fake, "search_callbacks", {"stage": "pending", "campaign_id": "1001"})
    assert out["total_found"] == 2 and out["by_stage_this_page"] == {"PENDING": 1, "PAST_DUE": 1}
    assert fake.requests[0][1]["stage"] == "PENDING"


async def test_check_dnc_hit_and_miss(fake):
    fake.on("dnc/search", lambda f: load("dnc_hit" if f["phone_number"] == "2125550199" else "dnc_miss"))
    _, hit = await call(fake, "check_dnc", {"phone_number": "212-555-0199"})
    _, miss = await call(fake, "check_dnc", {"phone_number": "2125550150"})
    assert hit["on_dnc"] is True and hit["entries"][0]["campaign_name"] == "Global"
    assert miss["on_dnc"] is False
    err, text = await call(fake, "check_dnc", {"phone_number": "12"})
    assert err


async def test_search_statuses_flags(fake):
    fake.on("status/search", load("status_search"))
    _, out = await call(fake, "search_statuses", {"query": "SALE"})
    sale = out["statuses"][0]
    assert sale["contact"] is True and sale["dnc"] is False and sale["custom"] is False


async def test_api_error_comes_back_as_tool_error(fake):
    fake.on("log/retrieve", load("error_bad_campaign"))
    err, text = await call(fake, "search_call_logs", {"campaign_id": "9999"})
    assert err and "6026" in text and "Invalid campaign ID" in text


async def test_unexpected_crash_is_generic_and_token_free(fake):
    def crash(form):
        raise RuntimeError(f"kaboom {FAKE_TOKEN}")

    fake.on("campaigns/search", crash)
    err, text = await call(fake, "list_campaigns")
    assert err and FAKE_TOKEN not in text and "kaboom" not in text
