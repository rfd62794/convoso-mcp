"""Safety properties: read-only everywhere, and the token never reaches tool output."""

import ast
import json
from pathlib import Path

import httpx
import pytest
from mcp import Client

from conftest import FAKE_TOKEN, load
from convoso_mcp.client import KNOWN_WRITE_ENDPOINTS, READ_ONLY_ENDPOINTS
from convoso_mcp.server import build_server

SRC = Path(__file__).resolve().parent.parent / "src" / "convoso_mcp"


async def test_every_tool_is_annotated_read_only():
    srv = build_server(lambda: None)
    async with Client(srv) as c:
        tools = (await c.list_tools()).tools
    assert len(tools) >= 10
    for t in tools:
        a = t.annotations
        assert a is not None, t.name
        assert a.read_only_hint is True, t.name
        assert a.destructive_hint is False, t.name


def test_source_never_names_a_write_endpoint_outside_the_blocklist():
    """Write endpoints may appear only in client.KNOWN_WRITE_ENDPOINTS (the list that blocks them)."""
    for path in SRC.glob("*.py"):
        tree = ast.parse(path.read_text())
        blocklist_nodes = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.AnnAssign) and getattr(node.target, "id", "") == "KNOWN_WRITE_ENDPOINTS":
                blocklist_nodes |= {id(n) for n in ast.walk(node)}
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in blocklist_nodes:
                assert node.value.strip("/") not in KNOWN_WRITE_ENDPOINTS, f"{path.name}: {node.value}"


def test_server_only_posts_to_allowlisted_endpoints():
    text = (SRC / "server.py").read_text()
    tree = ast.parse(text)
    used = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "post" and node.args:
            arg = node.args[0]
            assert isinstance(arg, ast.Constant), "post() must be called with a literal endpoint"
            used.add(arg.value)
    assert used, "expected post() calls"
    assert used <= READ_ONLY_ENDPOINTS


TOOL_ARGS = {
    "list_campaigns": {},
    "search_lists": {"status": "all"},
    "search_call_logs": {"include_recordings": True},
    "summarize_calls": {"start_time": "2030-01-14"},
    "agent_performance": {},
    "compare_campaigns": {},
    "agent_productivity": {},
    "live_agent_status": {},
    "search_users": {"query": "a"},
    "search_leads": {"lead_id": "1"},
    "get_lead_recordings": {"lead_id": "1"},
    "search_callbacks": {},
    "check_dnc": {"phone_number": "2125550199"},
    "search_statuses": {"query": "SALE"},
}


def _echo_token_everywhere(form):
    """A hostile fake: every response stuffs the token into every string field."""
    t = FAKE_TOKEN
    row = {k: f"{t}" for k in ["id", "name", "status", "user", "user_id", "phone_number", "url", "error", "comments",
                                "email", "first_name", "user_full_name", "campaign_name", "recording_id"]}
    row["recording"] = [{"public_url": f"https://x.example.com/?auth_token={t}", "recording_id": t}]
    row["calls"] = 1
    return {"data": [row], "results": [row], "entries": [row], "agents": [row], "auth_token": t, "total_found": 1}


@pytest.mark.parametrize("tool,args", sorted(TOOL_ARGS.items()))
async def test_token_never_appears_in_tool_output(fake, tool, args):
    for ep in READ_ONLY_ENDPOINTS:
        fake.on(ep, _echo_token_everywhere)
    srv = build_server(fake.client)
    async with Client(srv) as c:
        r = await c.call_tool(tool, args)
    text = "".join(getattr(p, "text", "") for p in r.content)
    assert FAKE_TOKEN not in text, f"{tool} leaked the token"


@pytest.mark.parametrize("tool,args", sorted(TOOL_ARGS.items()))
async def test_token_never_appears_in_tool_errors(fake, tool, args):
    for ep in READ_ONLY_ENDPOINTS:
        fake.on(ep, lambda f: {"success": False, "code": 1, "error": f"denied for auth_token={FAKE_TOKEN} {FAKE_TOKEN}"})
    srv = build_server(fake.client)
    async with Client(srv) as c:
        r = await c.call_tool(tool, args)
    text = "".join(getattr(p, "text", "") for p in r.content)
    assert r.is_error
    assert FAKE_TOKEN not in text


def test_fixtures_hold_only_made_up_data():
    """Phones use the fictional 555-01xx range and emails use example.com."""
    import re

    for f in (Path(__file__).parent / "fixtures").glob("*.json"):
        blob = f.read_text()
        for email in re.findall(r"[\w.+-]+@[\w-]+\.[\w.]+", blob):
            assert email.endswith("@example.com"), (f.name, email)
        for phone in re.findall(r"\b\d{10}\b", blob):
            if phone.startswith("18946"):  # epoch seconds, not a phone
                continue
            assert phone[3:7] == "5550" and phone[6] in "01", (f.name, phone)
        for url in re.findall(r"https?://[^\s\"]+", blob):
            assert ".example.com" in url, (f.name, url)
