"""MCP server exposing read-only Convoso reports and lookups.

Every tool here calls a search or lookup endpoint. None of them can create,
change, delete or dial anything: the client refuses any endpoint that isn't on
its read-only allowlist, and every tool is marked read-only for MCP clients.
"""

from __future__ import annotations

import functools
import logging
from collections import defaultdict
from typing import Any, Awaitable, Callable, Literal

from mcp.types import ToolAnnotations

try:  # MCP Python SDK 2.x
    from mcp.server.mcpserver import MCPServer as _Server
    from mcp.server.mcpserver.exceptions import ToolError
except ImportError:  # MCP Python SDK 1.x
    from mcp.server.fastmcp import FastMCP as _Server  # type: ignore[no-redef]
    from mcp.server.fastmcp.exceptions import ToolError  # type: ignore[no-redef]

from . import shape as s
from .client import ConvosoClient, ConvosoError
from .redact import redact_text

log = logging.getLogger("convoso_mcp")

READ_ONLY = ToolAnnotations(
    readOnlyHint=True,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=True,
)

INSTRUCTIONS = """\
Read-only access to one Convoso account's campaigns, lists, call logs, leads,
agent stats, callbacks, DNC lookups and dispositions. Nothing here can change
data or place calls. Dates are YYYY-MM-DD; times are 'YYYY-MM-DD HH:MM:SS' in
the account's time zone. Prefer the summary tools (summarize_calls,
compare_campaigns, agent_performance) over paging raw call logs.
"""

CALL_TYPES = ("OUTBOUND", "INBOUND", "MANUAL", "3WAY")
CALLBACK_STAGES = ("COMPLETED", "PAST_DUE", "PENDING", "DISMISSED")

ClientFactory = Callable[[], ConvosoClient]


def build_server(client_factory: ClientFactory | None = None):
    """Create the MCP server. Tests pass a factory that returns a mocked client."""
    factory = client_factory or ConvosoClient
    holder: dict[str, ConvosoClient] = {}

    def client() -> ConvosoClient:
        if "c" not in holder:
            holder["c"] = factory()
        return holder["c"]

    server = _Server(name="convoso", instructions=INSTRUCTIONS)

    def tool(fn: Callable[..., Awaitable[dict]]):
        """Register ``fn`` as a read-only tool whose errors come back short, plain and token-free."""

        @functools.wraps(fn)
        async def wrapper(*args, **kwargs):
            try:
                return await fn(*args, **kwargs)
            except (ConvosoError, s.InputError) as exc:
                raise ToolError(str(exc)) from None
            except Exception as exc:  # never leak a traceback or token
                secret = getattr(holder.get("c"), "_token", "")
                log.error("Unexpected error in %s: %s", fn.__name__, type(exc).__name__)
                raise ToolError(redact_text(f"Unexpected error: {type(exc).__name__}", (secret,))) from None

        return server.tool(annotations=READ_ONLY)(wrapper)

    # ---------------------------------------------------------------- campaigns

    @tool
    async def list_campaigns(active_only: bool = False) -> dict:
        """List the account's campaigns with their id, name, whether they're active and their last call date."""
        body = await client().post("campaigns/search")
        rows = []
        for r in s.extract_rows(body):
            last = r.get("last_call_date")
            if isinstance(last, dict):
                last = last.get("date")
            item = {"id": r.get("id"), "name": r.get("name"), "active": s.yn(r.get("status"))}
            if last:
                item["last_call_date"] = str(last)[:19]
            rows.append(item)
        if active_only:
            rows = [r for r in rows if r["active"]]
        return {"count": len(rows), "campaigns": rows}

    # -------------------------------------------------------------------- lists

    @tool
    async def search_lists(
        status: Literal["active", "inactive", "all"] = "active",
        campaign_id: str | None = None,
        list_id: str | None = None,
    ) -> dict:
        """Find lead lists, optionally for one campaign. Returns id, name, active flag and last called time."""
        wanted = {"active": ["1"], "inactive": ["0"], "all": ["1", "0"]}[status]
        rows = []
        for st in wanted:
            body = await client().post(
                "lists/search",
                {"status": st, "campaign_id": s.check_ids(campaign_id, "campaign_id"), "id": s.check_ids(list_id, "list_id")},
            )
            for r in s.extract_rows(body):
                rows.append(
                    {
                        "id": r.get("id"),
                        "name": r.get("name"),
                        "active": s.yn(r.get("status")),
                        **s.pick(r, ["campaign_id", "last_called_at"]),
                    }
                )
        return {"count": len(rows), "lists": rows}

    # ---------------------------------------------------------------- call logs

    def _call_log_params(**kw) -> dict:
        call_type = kw.get("call_type")
        if call_type:
            call_type = call_type.upper()
            if call_type not in CALL_TYPES:
                raise s.InputError(f"call_type must be one of {', '.join(CALL_TYPES)}.")
        return {
            "start_time": s.check_datetime(kw.get("start_time"), "start_time"),
            "end_time": s.check_datetime(kw.get("end_time"), "end_time", end=True),
            "campaign_id": s.check_ids(kw.get("campaign_id"), "campaign_id"),
            "list_id": s.check_ids(kw.get("list_id"), "list_id"),
            "lead_id": s.check_ids(kw.get("lead_id"), "lead_id"),
            "user_id": s.check_ids(kw.get("user_id"), "user_id"),
            "queue_id": s.check_ids(kw.get("queue_id"), "queue_id"),
            "status": kw.get("status") or None,
            "call_type": call_type,
            "phone_number": _digits(kw.get("phone_number")),
        }

    def _compact_call(r: dict, with_recordings: bool) -> dict:
        out = s.pick(
            r,
            [
                "id", "call_date", "campaign_id", "list_id", "lead_id", "user_id", "user",
                "phone_number", "number_dialed", "status", "status_name", "call_type",
            ],
        )
        out["call_length"] = s.to_int(r.get("call_length"))
        recs = r.get("recording") or r.get("recordings") or []
        if isinstance(recs, list) and recs:
            if with_recordings:
                out["recordings"] = [
                    s.pick(x, ["recording_id", "type", "public_url", "src"]) for x in recs if isinstance(x, dict)
                ]
            else:
                out["recording_count"] = len(recs)
        return out

    @tool
    async def search_call_logs(
        start_time: str | None = None,
        end_time: str | None = None,
        campaign_id: str | None = None,
        list_id: str | None = None,
        lead_id: str | None = None,
        user_id: str | None = None,
        queue_id: str | None = None,
        status: str | None = None,
        call_type: str | None = None,
        phone_number: str | None = None,
        limit: int = 25,
        offset: int = 0,
        order: Literal["asc", "desc"] = "desc",
        include_recordings: bool = False,
    ) -> dict:
        """Look up individual calls. Times are 'YYYY-MM-DD HH:MM:SS' or a bare date (Convoso defaults to today).
        call_type is OUTBOUND, INBOUND, MANUAL or 3WAY; status is a disposition code such as SALE.
        Returns at most 500 calls per page; use summarize_calls for totals."""
        params = _call_log_params(**locals())
        params.update(
            limit=s.clamp(limit, 25, 1, 500),
            offset=s.clamp(offset, 0, 0, 40000),
            order=order.upper(),
            include_recordings=1 if include_recordings else 0,
        )
        body = await client().post("log/retrieve", params)
        rows = s.extract_rows(body)
        calls = [_compact_call(r, include_recordings) for r in rows]
        counts: dict[str, int] = defaultdict(int)
        for c in calls:
            counts[str(c.get("status", "unknown"))] += 1
        return {
            "total_found": s.extract_total(body),
            "offset": params["offset"],
            "returned": len(calls),
            "status_counts_this_page": dict(sorted(counts.items(), key=lambda kv: -kv[1])),
            "calls": calls,
        }

    @tool
    async def summarize_calls(
        start_time: str,
        end_time: str | None = None,
        group_by: Literal["campaign", "agent", "status", "list", "call_type"] = "campaign",
        campaign_id: str | None = None,
        list_id: str | None = None,
        user_id: str | None = None,
        call_type: str | None = None,
        max_calls: int = 2000,
    ) -> dict:
        """Count calls and talk time over a period, grouped by campaign, agent, status, list or call type.
        Pages through call logs 500 at a time up to max_calls (at most 10000) and says if it stopped early."""
        base = _call_log_params(
            start_time=start_time, end_time=end_time or start_time, campaign_id=campaign_id,
            list_id=list_id, user_id=user_id, call_type=call_type,
        )
        cap = s.clamp(max_calls, 2000, 1, 10000)
        key_field = {"campaign": "campaign_id", "agent": "user_id", "status": "status", "list": "list_id", "call_type": "call_type"}[group_by]
        groups: dict[str, dict[str, Any]] = {}
        fetched, offset, total = 0, 0, None
        while fetched < cap and offset <= 40000:
            page = min(500, cap - fetched)
            body = await client().post("log/retrieve", {**base, "limit": page, "offset": offset, "order": "ASC"})
            rows = s.extract_rows(body)
            if total is None:
                total = s.extract_total(body)
            for r in rows:
                k = str(r.get(key_field) or "unknown")
                g = groups.setdefault(k, {"calls": 0, "talk_seconds": 0, "statuses": defaultdict(int)})
                if group_by == "agent" and r.get("user"):
                    g["agent"] = r.get("user")
                g["calls"] += 1
                g["talk_seconds"] += s.to_int(r.get("call_length"))
                g["statuses"][str(r.get("status") or "unknown")] += 1
            fetched += len(rows)
            offset += len(rows)
            if len(rows) < page or (total is not None and fetched >= total):
                break
        out = []
        for k, g in groups.items():
            top = sorted(g["statuses"].items(), key=lambda kv: -kv[1])[:5]
            item = {group_by: k, "calls": g["calls"], "talk_seconds": g["talk_seconds"],
                    "avg_call_seconds": round(g["talk_seconds"] / g["calls"], 1) if g["calls"] else 0,
                    "top_statuses": dict(top)}
            if "agent" in g:
                item["agent_name"] = g["agent"]
            out.append(item)
        out.sort(key=lambda x: -x["calls"])
        complete = total is None or fetched >= total
        return {
            "period": {"start": base["start_time"], "end": base["end_time"]},
            "calls_counted": fetched,
            "total_found": total,
            "complete": complete,
            "note": None if complete else "Stopped at max_calls; narrow the period or raise max_calls for full totals.",
            "groups": out,
        }

    # ------------------------------------------------------------- agent stats

    def _agent_perf_row(r: dict) -> dict:
        calls = s.to_int(r.get("calls"))
        human = s.to_int(r.get("human_answered"))
        row = {
            "user_id": r.get("user_id"),
            "name": r.get("name") or r.get("user_name"),
            "calls": calls,
            "human_answered": human,
            "contact_rate": round(human / calls, 4) if calls else None,
            **s.pick(r, ["am", "others", "talk_sec", "wait_sec", "pause_sec", "wrap_sec", "total_time",
                         "talk_sec_pt", "wait_sec_pt", "pause_sec_pt", "wrap_sec_pt", "call_type"]),
        }
        return row

    @tool
    async def agent_performance(
        date_start: str | None = None,
        date_end: str | None = None,
        campaign_ids: str | None = None,
        list_ids: str | None = None,
        queue_ids: str | None = None,
        user_ids: str | None = None,
        status_ids: str | None = None,
    ) -> dict:
        """Per-agent calls, human-answered calls, contact rate and talk/wait/pause/wrap time for a date range
        (YYYY-MM-DD; Convoso defaults to today). Id filters take comma-separated ids.
        contact_rate here means human_answered / calls."""
        body = await client().post(
            "agent-performance/search",
            {
                "date_start": s.check_date(date_start, "date_start"),
                "date_end": s.check_date(date_end, "date_end"),
                "campaign_ids": s.check_ids(campaign_ids, "campaign_ids"),
                "list_ids": s.check_ids(list_ids, "list_ids"),
                "queue_ids": s.check_ids(queue_ids, "queue_ids"),
                "user_ids": s.check_ids(user_ids, "user_ids"),
                "status_ids": s.check_ids(status_ids, "status_ids"),
            },
        )
        agents = [_agent_perf_row(r) for r in s.extract_rows(body)]
        agents.sort(key=lambda a: -a["calls"])
        total_calls = sum(a["calls"] for a in agents)
        total_human = sum(a["human_answered"] for a in agents)
        return {
            "agents": agents,
            "totals": {
                "agents": len(agents),
                "calls": total_calls,
                "human_answered": total_human,
                "contact_rate": round(total_human / total_calls, 4) if total_calls else None,
            },
        }

    @tool
    async def compare_campaigns(
        date_start: str | None = None,
        date_end: str | None = None,
        campaign_ids: str | None = None,
        include_inactive: bool = False,
        max_campaigns: int = 20,
    ) -> dict:
        """Rank campaigns by contact rate (human-answered calls / calls) over a date range, using
        agent performance totals per campaign. Answers questions like 'which campaign had the best
        contact rate yesterday?'. Makes one request per campaign, up to max_campaigns (at most 50)."""
        ds = s.check_date(date_start, "date_start")
        de = s.check_date(date_end, "date_end") or ds
        cap = s.clamp(max_campaigns, 20, 1, 50)
        wanted = s.check_ids(campaign_ids, "campaign_ids")
        camp_body = await client().post("campaigns/search")
        camps = s.extract_rows(camp_body)
        if wanted:
            ids = set(wanted.split(","))
            camps = [c for c in camps if str(c.get("id")) in ids]
        elif not include_inactive:
            camps = [c for c in camps if s.yn(c.get("status")) is not False]
        skipped = max(0, len(camps) - cap)
        results = []
        for c in camps[:cap]:
            body = await client().post(
                "agent-performance/search",
                {"date_start": ds, "date_end": de, "campaign_ids": str(c.get("id"))},
            )
            rows = s.extract_rows(body)
            calls = sum(s.to_int(r.get("calls")) for r in rows)
            human = sum(s.to_int(r.get("human_answered")) for r in rows)
            am = sum(s.to_int(r.get("am")) for r in rows)
            results.append(
                {
                    "campaign_id": c.get("id"),
                    "campaign_name": c.get("name"),
                    "calls": calls,
                    "human_answered": human,
                    "answering_machine": am,
                    "contact_rate": round(human / calls, 4) if calls else None,
                    "agents": len(rows),
                }
            )
        results.sort(key=lambda r: (r["contact_rate"] is None, -(r["contact_rate"] or 0), -r["calls"]))
        return {
            "period": {"start": ds or "today", "end": de or "today"},
            "definition": "contact_rate = human_answered / calls, from Convoso agent performance totals",
            "campaigns": results,
            "campaigns_not_checked": skipped,
        }

    @tool
    async def agent_productivity(
        date_start: str | None = None,
        date_end: str | None = None,
        campaign_id: str | None = None,
        agent_emails: str | None = None,
        limit: int = 1000,
        offset: int = 0,
    ) -> dict:
        """How agents spent their logged-in time: seconds per state (for example ready, paused, in call)
        per agent, from Convoso's agent productivity events. Dates are YYYY-MM-DD."""
        emails = None
        if agent_emails:
            parts = [e.strip() for e in str(agent_emails).split(",") if e.strip()]
            for e in parts:
                if "@" not in e or " " in e:
                    raise s.InputError(f"agent_emails has something that isn't an email: {e!r}.")
            emails = ",".join(parts)
        body = await client().post(
            "agent-productivity/search",
            {
                "date_start": s.check_date(date_start, "date_start"),
                "date_end": s.check_date(date_end, "date_end"),
                "campaign_id": s.check_ids(campaign_id, "campaign_id"),
                "agent_emails": emails,
                "limit": s.clamp(limit, 1000, 1, 1000),
                "offset": s.clamp(offset, 0, 0, 50000),
            },
        )
        rows = s.extract_rows(body)
        per: dict[str, dict[str, Any]] = {}
        for r in rows:
            uid = str(r.get("user_id") or "unknown")
            a = per.setdefault(uid, {"user_id": uid, "name": r.get("user_name"), "seconds_by_state": defaultdict(int), "events": 0})
            state = str(r.get("state") or r.get("availability_code") or "unknown")
            a["seconds_by_state"][state] += s.to_int(r.get("event_sec"))
            a["events"] += 1
        agents = []
        for a in per.values():
            a["seconds_by_state"] = dict(sorted(a["seconds_by_state"].items(), key=lambda kv: -kv[1]))
            a["total_seconds"] = sum(a["seconds_by_state"].values())
            agents.append(a)
        agents.sort(key=lambda a: -a["total_seconds"])
        return {"events_read": len(rows), "more_may_exist": len(rows) >= s.clamp(limit, 1000, 1, 1000), "agents": agents}

    @tool
    async def live_agent_status(
        campaign_id: str | None = None,
        queue_id: str | None = None,
        user_id: str | None = None,
    ) -> dict:
        """Right-now snapshot of agents: how many are logged in, in a call, ready or paused, and each
        agent's current status and time in it. Read-only (does not log anyone out)."""
        body = await client().post(
            "agent-monitor/search",
            {
                "campaign_id": s.check_ids(campaign_id, "campaign_id"),
                "queue_id": s.check_ids(queue_id, "queue_id"),
                "user_id": s.check_ids(user_id, "user_id"),
            },
        )
        agents = [
            s.pick(
                r,
                ["user_id", "user_full_name", "campaign_id", "campaign_name", "queue_name", "status",
                 "status_label", "status_time_sec", "status_time_mmss", "calls_today", "call_type"],
            )
            for r in s.extract_rows(body)
        ]
        summary = {}
        if isinstance(body, dict):
            summary = s.pick(
                body,
                ["agent_total", "agent_incall", "agent_ready", "agent_paused", "queue_dialable_leads",
                 "queue_calls_today", "queue_answered", "queue_dropped"],
            )
        return {"summary": summary, "agents": agents}

    @tool
    async def search_users(query: str | None = None, limit: int = 20, offset: int = 0) -> dict:
        """Find users (agents, supervisors, admins) by email, first name or last name."""
        body = await client().post(
            "users/search",
            {"user": query, "limit": s.clamp(limit, 20, 1, 200), "offset": s.clamp(offset, 0, 0, 100000)},
        )
        users = [
            s.pick(r, ["id", "first_name", "last_name", "email", "user_level", "acl_access_profile", "status", "connection_type", "last_login"])
            for r in s.extract_rows(body)
        ]
        return {"count": len(users), "users": users}

    # -------------------------------------------------------------------- leads

    LEAD_FIELDS = [
        "id", "first_name", "last_name", "status", "list_id", "owner_id", "phone_number",
        "email", "city", "state", "postal_code", "created_at", "modified_at", "last_called_at", "called_count",
    ]

    @tool
    async def search_leads(
        lead_id: str | None = None,
        list_id: str | None = None,
        status: str | None = None,
        phone_number: str | None = None,
        email: str | None = None,
        first_name: str | None = None,
        last_name: str | None = None,
        created_from: str | None = None,
        created_to: str | None = None,
        last_called_from: str | None = None,
        last_called_to: str | None = None,
        limit: int = 10,
        offset: int = 0,
    ) -> dict:
        """Look up leads by id, list, status, phone, email, name or created/last-called dates.
        Returns core contact fields only, at most 100 per page. Read-only."""
        params = {
            "lead_id": s.check_ids(lead_id, "lead_id"),
            "list_id": s.check_ids(list_id, "list_id"),
            "status": status or None,
            "phone_number": _digits(phone_number),
            "email": email or None,
            "first_name": first_name or None,
            "last_name": last_name or None,
            "created_at_start_date": s.check_datetime(created_from, "created_from"),
            "created_at_end_date": s.check_datetime(created_to, "created_to", end=True),
            "last_call_start_date": s.check_datetime(last_called_from, "last_called_from"),
            "last_call_end_date": s.check_datetime(last_called_to, "last_called_to", end=True),
            "limit": s.clamp(limit, 10, 1, 100),
            "offset": s.clamp(offset, 0, 0, 1000000),
        }
        filters = {k: v for k, v in params.items() if k not in ("limit", "offset") and v}
        if not filters:
            raise s.InputError("Give at least one filter, such as lead_id, list_id, phone_number or a date range.")
        body = await client().post("leads/search", params)
        leads = [s.pick(r, LEAD_FIELDS) for r in s.extract_rows(body)]
        return {"total_found": s.extract_total(body), "returned": len(leads), "leads": leads}

    @tool
    async def get_lead_recordings(
        lead_id: str,
        start_time: str | None = None,
        end_time: str | None = None,
        limit: int = 10,
    ) -> dict:
        """List call recordings for one lead: id, start and end time, length and a playback link.
        Links may expire, depending on the account's retention."""
        lid = s.check_ids(lead_id, "lead_id")
        if not lid or "," in lid:
            raise s.InputError("lead_id must be a single lead id.")
        body = await client().post(
            "leads/get-recordings",
            {
                "lead_id": lid,
                "start_time": s.check_datetime(start_time, "start_time"),
                "end_time": s.check_datetime(end_time, "end_time", end=True),
                "limit": s.clamp(limit, 10, 1, 100),
            },
        )
        recs = [s.pick(r, ["recording_id", "start_time", "end_time", "seconds", "url"]) for r in s.extract_rows(body)]
        return {"lead_id": lid, "count": len(recs), "recordings": recs}

    # ---------------------------------------------------------------- callbacks

    @tool
    async def search_callbacks(
        campaign_id: str | None = None,
        list_id: str | None = None,
        lead_id: str | None = None,
        user_id: str | None = None,
        stage: str | None = None,
        recipient: Literal["System", "Personal"] | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> dict:
        """Find scheduled callbacks. stage is COMPLETED, PAST_DUE, PENDING or DISMISSED."""
        if stage:
            stage = stage.upper()
            if stage not in CALLBACK_STAGES:
                raise s.InputError(f"stage must be one of {', '.join(CALLBACK_STAGES)}.")
        body = await client().post(
            "callbacks/search",
            {
                "campaign_id": s.check_ids(campaign_id, "campaign_id"),
                "list_id": s.check_ids(list_id, "list_id"),
                "lead_id": s.check_ids(lead_id, "lead_id"),
                "user_id": s.check_ids(user_id, "user_id"),
                "stage": stage,
                "recipient": recipient,
                "start_date": s.check_date(start_date, "start_date"),
                "end_date": s.check_date(end_date, "end_date"),
                "limit": s.clamp(limit, 20, 1, 500),
                "offset": s.clamp(offset, 0, 0, 50000),
            },
        )
        rows = [
            s.pick(r, ["id", "lead_id", "campaign_id", "campaign_name", "list_id", "callback_time", "stage",
                       "recipient", "user", "user_name", "status", "comments", "created_at"])
            for r in s.extract_rows(body)
        ]
        stages: dict[str, int] = defaultdict(int)
        for r in rows:
            stages[str(r.get("stage", "unknown"))] += 1
        return {"total_found": s.extract_total(body), "returned": len(rows), "by_stage_this_page": dict(stages), "callbacks": rows}

    # ---------------------------------------------------------------------- DNC

    @tool
    async def check_dnc(phone_number: str, campaign_id: str | None = None) -> dict:
        """Check whether a phone number is on the account's Do Not Call list (globally, or for one campaign;
        campaign_id 0 means the global list). Read-only: it never adds or removes numbers."""
        digits = _digits(phone_number)
        if not digits or not (7 <= len(digits) <= 15):
            raise s.InputError("phone_number should be a phone number with 7 to 15 digits.")
        body = await client().post(
            "dnc/search",
            {"phone_number": digits, "campaign_id": s.check_ids(campaign_id, "campaign_id"), "limit": 50},
        )
        entries = [
            s.pick(r, ["id", "phone_number", "campaign_id", "campaign_name", "insert_date", "phone_code"])
            for r in s.extract_rows(body)
        ]
        return {"phone_number": digits, "on_dnc": bool(entries), "entries": entries}

    # ----------------------------------------------------------------- statuses

    @tool
    async def search_statuses(query: str) -> dict:
        """Look up call dispositions (status codes) by code or description, with what each one counts as:
        final, contact, success, DNC, callback, voicemail."""
        if not query or not str(query).strip():
            raise s.InputError("query is required, for example 'SALE' or 'answering machine'.")
        body = await client().post("status/search", {"query": str(query).strip()})
        out = []
        for r in s.extract_rows(body):
            item = {"status": r.get("status"), "name": r.get("name")}
            for flag in ("final", "reached", "success", "dnc", "callback", "contact", "voicemail"):
                if flag in r:
                    item[flag] = s.yn(r.get(flag))
            if "custom_status" in r:
                item["custom"] = bool(r.get("custom_status"))
            out.append(item)
        return {"count": len(out), "statuses": out}

    return server


def _digits(value: Any) -> str | None:
    if value in (None, ""):
        return None
    d = "".join(ch for ch in str(value) if ch.isdigit())
    return d or None


def main() -> None:
    logging.basicConfig(level=logging.WARNING)
    # httpx logs request lines at INFO; keep it quiet. The token travels in the
    # POST body, never in the URL, but there's no reason to log requests at all.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    build_server().run()


if __name__ == "__main__":
    main()
