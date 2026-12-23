"""Live accuracy check: run every read endpoint once against a real Convoso account.

Usage:
    export CONVOSO_AUTH_TOKEN=your-token
    python scripts/live_check.py [--date YYYY-MM-DD] [--out live_check_report.md]

It only calls the server's read-only allowlist. The report it writes contains
field NAMES and types only, never values, so it holds no lead, agent or call
data and is safe to share. Nothing is printed or saved from the responses
themselves.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from mcp import Client  # noqa: E402

from convoso_mcp import shape as s  # noqa: E402
from convoso_mcp.client import ConvosoClient, ConvosoError  # noqa: E402
from convoso_mcp.server import build_server  # noqa: E402

# Fields the server reads from each endpoint's records (from the public docs it was built on).
EXPECTED = {
    "campaigns/search": {"id", "name", "status", "last_call_date"},
    "lists/search": {"id", "name", "status", "last_called_at"},
    "log/retrieve": {"id", "call_date", "campaign_id", "list_id", "lead_id", "user_id", "user",
                     "phone_number", "number_dialed", "status", "call_length", "call_type", "recording"},
    "leads/search": {"id", "first_name", "last_name", "status", "list_id", "phone_number", "email", "created_at"},
    "leads/get-recordings": {"recording_id", "start_time", "end_time", "seconds", "url"},
    "agent-performance/search": {"user_id", "name", "calls", "human_answered", "am", "talk_sec", "total_time"},
    "agent-productivity/search": {"user_id", "user_name", "state", "event_sec"},
    "agent-monitor/search": {"user_id", "user_full_name", "status", "status_label", "status_time_mmss", "calls_today"},
    "users/search": {"id", "first_name", "last_name", "email", "user_level", "status"},
    "callbacks/search": {"id", "lead_id", "campaign_id", "callback_time", "stage", "recipient"},
    "dnc/search": {"id", "phone_number", "campaign_id", "insert_date"},
    "status/search": {"status", "name", "final", "contact", "success", "dnc"},
}
TOP_LEVEL = {
    "log/retrieve": {"total_found", "results"},
    "agent-monitor/search": {"agents", "agent_total", "agent_incall", "agent_ready", "agent_paused"},
}


def describe(body) -> dict:
    """Shape of a response, without any values."""
    if isinstance(body, list):
        top = "list"
        top_keys = []
    elif isinstance(body, dict):
        top = "object"
        top_keys = sorted(body.keys())
    else:
        return {"top": type(body).__name__}
    rows = s.extract_rows(body)
    row_key = None
    if isinstance(body, dict):
        for k in s.ROW_KEYS:
            if k in body:
                row_key = k
                inner = body[k]
                if isinstance(inner, dict):
                    row_key += " (object: " + ", ".join(sorted(inner.keys())[:8]) + ")"
                break
    fields = {}
    for r in rows[:20]:
        for k, v in r.items():
            fields.setdefault(k, type(v).__name__)
    return {"top": top, "top_keys": top_keys, "row_key": row_key, "rows": len(rows), "fields": fields}


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default=(date.today() - timedelta(days=1)).isoformat(), help="day with call activity")
    ap.add_argument("--out", default="live_check_report.md")
    args = ap.parse_args()
    d = args.date

    client = ConvosoClient()
    raw: dict[str, object] = {}
    errors: dict[str, str] = {}

    async def grab(ep, params=None):
        try:
            raw[ep] = await client.post(ep, params or {})
        except ConvosoError as exc:
            errors[ep] = str(exc)

    await grab("campaigns/search")
    await grab("lists/search", {"status": "1"})
    await grab("log/retrieve", {"start_time": f"{d} 00:00:00", "end_time": f"{d} 23:59:59", "limit": 20, "include_recordings": 1})
    lead_id = next((r.get("lead_id") for r in s.extract_rows(raw.get("log/retrieve")) if r.get("lead_id")), None)
    await grab("leads/search", {"created_at_start_date": f"{d} 00:00:00", "created_at_end_date": f"{d} 23:59:59", "limit": 5})
    if lead_id:
        await grab("leads/get-recordings", {"lead_id": lead_id, "limit": 5})
    else:
        errors["leads/get-recordings"] = "skipped: no call on that date to take a lead id from"
    await grab("agent-performance/search", {"date_start": d, "date_end": d})
    await grab("agent-productivity/search", {"date_start": d, "date_end": d, "limit": 50})
    await grab("agent-monitor/search")
    await grab("users/search", {"limit": 5})
    await grab("callbacks/search", {"limit": 5})
    await grab("dnc/search", {"limit": 5})
    await grab("status/search", {"query": "A"})

    # Then run every tool end to end through the MCP server.
    tool_args = {
        "list_campaigns": {}, "search_lists": {"status": "active"},
        "search_call_logs": {"start_time": d, "limit": 5}, "summarize_calls": {"start_time": d, "max_calls": 500},
        "agent_performance": {"date_start": d}, "compare_campaigns": {"date_start": d, "max_campaigns": 5},
        "agent_productivity": {"date_start": d, "limit": 50}, "live_agent_status": {},
        "search_users": {"limit": 5}, "search_leads": {"created_from": d, "created_to": d, "limit": 5},
        "search_callbacks": {"limit": 5}, "check_dnc": {"phone_number": "2125550199"},
        "search_statuses": {"query": "A"},
    }
    if lead_id:
        tool_args["get_lead_recordings"] = {"lead_id": str(lead_id)}
    tool_results = {}
    async with Client(build_server(lambda: client)) as c:
        for name, a in tool_args.items():
            r = await c.call_tool(name, a)
            text = "".join(getattr(p, "text", "") for p in r.content)
            tool_results[name] = ("error: " + text[:200]) if r.is_error else "ok"
    await client.aclose()

    lines = [f"# Convoso MCP live check ({d})", "", "Field names and types only. No values were saved.", "",
             "## Endpoints", ""]
    problems = 0
    for ep, want in EXPECTED.items():
        lines.append(f"### {ep}")
        if ep in errors:
            lines.append(f"- ERROR: {errors[ep]}")
            problems += 1
            lines.append("")
            continue
        info = describe(raw.get(ep))
        got = set(info.get("fields", {}))
        missing = sorted(want - got) if info.get("rows") else []
        top_missing = sorted(TOP_LEVEL.get(ep, set()) - set(info.get("top_keys", [])))
        verdict = "OK" if not missing and not top_missing and info.get("rows") else ("NO ROWS (can't judge fields)" if not info.get("rows") else "DIFFERS")
        if verdict == "DIFFERS":
            problems += 1
        lines += [f"- Verdict: {verdict}", f"- Top level: {info.get('top')} with keys {info.get('top_keys')}",
                  f"- Records under: {info.get('row_key')}, {info.get('rows')} seen",
                  f"- Expected fields missing: {missing or 'none'}"]
        if top_missing:
            lines.append(f"- Expected top-level keys missing: {top_missing}")
        lines.append(f"- Fields seen: {json.dumps(info.get('fields', {}))}")
        lines.append("")
    lines += ["## Tools", ""]
    for name, res in tool_results.items():
        lines.append(f"- {name}: {res}")
        if res != "ok":
            problems += 1
    Path(args.out).write_text("\n".join(lines) + "\n")
    print(f"Wrote {args.out}: {problems} problem(s) found.")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
