"""The server starts and lists its tools over stdio, and a missing token is a clear tool error."""

import os
import sys
from pathlib import Path

from mcp import Client, StdioServerParameters

from convoso_mcp.server import build_server

SRC = Path(__file__).resolve().parent.parent / "src"


async def test_stdio_server_lists_tools_without_touching_the_network():
    env = {k: v for k, v in os.environ.items() if k != "CONVOSO_AUTH_TOKEN"}
    env["PYTHONPATH"] = str(SRC)
    params = StdioServerParameters(command=sys.executable, args=["-m", "convoso_mcp.server"], env=env)
    async with Client(params) as c:
        names = {t.name for t in (await c.list_tools()).tools}
    assert {"list_campaigns", "compare_campaigns", "check_dnc", "search_call_logs"} <= names


async def test_missing_token_is_reported_as_tool_error(monkeypatch):
    monkeypatch.delenv("CONVOSO_AUTH_TOKEN", raising=False)
    async with Client(build_server()) as c:
        r = await c.call_tool("list_campaigns", {})
    text = "".join(getattr(p, "text", "") for p in r.content)
    assert r.is_error and "CONVOSO_AUTH_TOKEN" in text
