# convoso-mcp

An unofficial, **read-only** [Model Context Protocol](https://modelcontextprotocol.io) server for the Convoso dialer API. It lets Claude (or any MCP client) answer questions about your own Convoso account, such as "which campaign had the best contact rate yesterday?", "who's paused right now?" or "is this number on our DNC list?", without being able to change anything.

> Not affiliated with or endorsed by Convoso. Built only from Convoso's public help center and a public community SDK's docs, and tested against made-up sample data.

## What it can and can't do

It can read. It cannot create, edit or delete leads, lists, callbacks, statuses or DNC entries, change campaign status, log agents out, or place calls. That's enforced three ways:

1. The HTTP client has an allowlist of 12 search/lookup endpoints and refuses anything else before a request is built.
2. Every tool is marked `readOnlyHint: true, destructiveHint: false` for MCP clients.
3. Tests prove every publicly documented write endpoint is refused, that the server only calls allowlisted endpoints, and that no write endpoint string appears in the source outside the blocklist.

## Tools

| Tool | Convoso endpoint | What you get |
|---|---|---|
| `list_campaigns` | `campaigns/search` | Campaigns with active flag and last call date |
| `search_lists` | `lists/search` | Lead lists, by status or campaign |
| `search_call_logs` | `log/retrieve` | Individual calls with filters (date, campaign, list, agent, disposition, call type, phone) |
| `summarize_calls` | `log/retrieve` (paged) | Call counts and talk time grouped by campaign, agent, status, list or call type |
| `agent_performance` | `agent-performance/search` | Per-agent calls, human-answered calls, contact rate and time breakdown |
| `compare_campaigns` | `campaigns/search` + `agent-performance/search` | Campaigns ranked by contact rate (human answered / calls) |
| `agent_productivity` | `agent-productivity/search` | Seconds per agent state (ready, paused, in call…) |
| `live_agent_status` | `agent-monitor/search` | Right-now counts of agents in call, ready, paused, plus each agent's status |
| `search_users` | `users/search` | Users by name or email |
| `search_leads` | `leads/search` | Leads by id, list, status, phone, email, name or dates (core fields only) |
| `get_lead_recordings` | `leads/get-recordings` | Recording ids, times, lengths and playback links for one lead |
| `search_callbacks` | `callbacks/search` | Callbacks by stage, campaign, list, lead, agent or date |
| `check_dnc` | `dnc/search` | Whether a number is on the global or a campaign DNC list |
| `search_statuses` | `status/search` | Disposition codes and what each counts as (contact, success, DNC…) |

Results are trimmed to the fields a person would read, not raw API dumps. Page sizes are capped at the documented maximums.

## Setup

You need a Convoso API token. In Convoso: **API > Authorization Token**, add a token and tick only the read permissions you want this server to have. A read-only token is the second safety layer.

```bash
pip install .            # from this folder (not yet on PyPI)
export CONVOSO_AUTH_TOKEN=your-token
convoso-mcp              # runs over stdio
```

Claude Desktop (`claude_desktop_config.json`):

```json
{
  "mcpServers": {
    "convoso": {
      "command": "convoso-mcp",
      "env": { "CONVOSO_AUTH_TOKEN": "your-token" }
    }
  }
}
```

Settings (environment variables):

| Variable | Default | Meaning |
|---|---|---|
| `CONVOSO_AUTH_TOKEN` | (required) | Your API token. Sent only as the `auth_token` POST field, never in a URL, log line or tool result. |
| `CONVOSO_MAX_RPS` | `2` | Max requests per second. Convoso doesn't publish rate limits, so this is deliberately gentle. |
| `CONVOSO_BASE_URL` | `https://api.convoso.com/v1/` | Override for testing. |

Works with the MCP Python SDK 1.20+ and 2.x. Requests time out after 30 seconds and retry up to 3 times with backoff on timeouts, network errors and HTTP 429/5xx. Authentication errors aren't retried.

## Token safety

* The token comes only from the environment (or the constructor), and a tool argument can't override it.
* Every response is scrubbed for the token before a tool sees it, and every error message is redacted.
* Unexpected errors come back as a generic message with no traceback.
* A test feeds a hostile fake API that echoes the token into every field and error, and checks that no tool output or error contains it.

## Tests

```bash
pip install ".[test]"
pytest
```

90 tests, all offline. They run against a fake Convoso built from the JSON files in `tests/fixtures/`. Every fixture is invented: phone numbers are in the fictional 555-01xx range, emails and links are on `example.com`, and a test checks that stays true.

## Live check

Before trusting the numbers, run every endpoint and tool once against a real account:

```bash
export CONVOSO_AUTH_TOKEN=your-token
python scripts/live_check.py --date 2030-01-14
```

It writes `live_check_report.md` with field names and types only, never values, and marks each endpoint OK, DIFFERS or NO ROWS.

## Public sources used

Official Convoso help center (request fields, base URL, auth, status codes):

* API overview: base URL `https://api.convoso.com/v1/`, `auth_token` POST field, endpoint list — https://help.convoso.com/hc/en-us/articles/360017016313
* API Arguments: every endpoint's POST fields, types and error codes — https://help.convoso.com/hc/en-us/articles/34813397203611
* API Glossary: HTTP status codes 200/401/403/500 and the endpoint list — https://help.convoso.com/hc/en-us/articles/37988572145691-API-Glossary
* Searching Call Logs via API — https://help.convoso.com/hc/en-us/articles/115002345614-Searching-Call-Logs-via-API
* Searching Agent Activity via API — https://help.convoso.com/hc/en-us/articles/30073137153947-Searching-Agent-Activity-via-API
* API section index — https://help.convoso.com/hc/en-us/sections/34813390281243-API

Community documentation (response shapes; unofficial, MIT-licensed, "not affiliated with or endorsed by Convoso"):

* convoso-js API reference — https://thornebridge.github.io/convoso-js/api-reference/ (campaigns, lists, call-logs, leads, agent-performance, agent-productivity, agent-monitor, users, callbacks, dnc, status pages)

No code was copied from either source.

## Known gaps

* **Response shapes are unconfirmed.** Convoso's public pages document request fields but not response bodies (those examples live inside the logged-in app). Shapes here follow the community docs, and the parser accepts several layouts (`data`, `results`, `entries`, `agents`, a bare list, or an object keyed by id). Before relying on numbers, run each tool once against a real account.
* **Contact rate** in `compare_campaigns` and `agent_performance` is defined as `human_answered / calls` from agent performance. Your shop may define contact rate by dispositions instead; `search_statuses` shows which codes Convoso flags as contacts.
* **Rate limits** aren't published, hence the conservative default.
* `summarize_calls` stops at `max_calls` (default 2,000, max 10,000) and the documented 40,000 offset, and says when its totals are partial.
* Not included on purpose: every insert, update and delete endpoint, campaign status, agent logout, lead validation and revenue.

## License

MIT. Copyright (c) 2026 Robert Floyd Dugger (RFD IT Services). See [LICENSE](LICENSE).
