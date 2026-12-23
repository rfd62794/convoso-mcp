"""A small, read-only HTTP client for the Convoso API.

Facts this client relies on come from public documentation only:

* Base URL ``https://api.convoso.com/v1/`` and the ``auth_token`` POST field:
  Convoso help center, "What is an API and How Do I Use it?"
* Request fields per endpoint: Convoso help center, "API Arguments".
* Response shapes: the community convoso-js docs (unofficial). Convoso's own
  public pages do not publish response bodies, so parsing is defensive.

The client only knows about read endpoints. Any other path is refused before a
request is built, so no code path in this package can create, change, delete
or dial anything.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from typing import Any, Mapping

import httpx

from .redact import redact_obj, redact_text

DEFAULT_BASE_URL = "https://api.convoso.com/v1/"
TOKEN_ENV = "CONVOSO_AUTH_TOKEN"

# Every endpoint this package is allowed to call. All are searches or lookups.
READ_ONLY_ENDPOINTS: frozenset[str] = frozenset(
    {
        "campaigns/search",
        "lists/search",
        "log/retrieve",
        "leads/search",
        "leads/get-recordings",
        "agent-performance/search",
        "agent-productivity/search",
        "agent-monitor/search",
        "users/search",
        "callbacks/search",
        "dnc/search",
        "status/search",
    }
)

# Endpoints documented publicly that change data or act on the dialer.
# Listed so tests can prove none of them is reachable.
KNOWN_WRITE_ENDPOINTS: frozenset[str] = frozenset(
    {
        "campaigns/status",
        "lists/insert",
        "lists/update",
        "lists/delete",
        "leads/insert",
        "leads/update",
        "leads/delete",
        "log/update",
        "callbacks/insert",
        "callbacks/update",
        "callbacks/delete",
        "dnc/insert",
        "dnc/delete",
        "status/insert",
        "status/update",
        "revenue/update",
        "agent-monitor/logout",
    }
)

RETRY_STATUS = {429, 500, 502, 503, 504}

log = logging.getLogger("convoso_mcp")


class ConvosoError(Exception):
    """Base error. Messages are always token-redacted."""


class ConfigError(ConvosoError):
    """Missing or invalid configuration, such as no token."""


class ReadOnlyViolation(ConvosoError):
    """Raised if code asks for an endpoint outside the read-only allowlist."""


class ConvosoAPIError(ConvosoError):
    """Convoso answered, but with an error."""

    def __init__(self, message: str, *, status: int | None = None, code: Any = None):
        super().__init__(message)
        self.status = status
        self.code = code


class RateLimiter:
    """Spaces requests at least ``1 / rate`` seconds apart."""

    def __init__(self, rate_per_sec: float, clock=time.monotonic, sleep=asyncio.sleep):
        self.interval = 1.0 / rate_per_sec if rate_per_sec > 0 else 0.0
        self._clock = clock
        self._sleep = sleep
        self._next = 0.0
        self._lock = asyncio.Lock()

    async def wait(self) -> None:
        if self.interval <= 0:
            return
        async with self._lock:
            now = self._clock()
            if now < self._next:
                await self._sleep(self._next - now)
                now = self._next
            self._next = now + self.interval


# Plain-language meanings for the HTTP statuses in Convoso's public API glossary.
_HTTP_MEANINGS = {
    401: "Convoso rejected the token (missing or invalid). Check CONVOSO_AUTH_TOKEN.",
    403: "Convoso says this token isn't valid for this office or lacks permission for this report.",
    500: "Convoso had an internal error processing the request.",
}


class ConvosoClient:
    def __init__(
        self,
        token: str | None = None,
        *,
        base_url: str | None = None,
        timeout: float = 30.0,
        max_retries: int = 3,
        backoff: float = 0.5,
        rate_per_sec: float | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep=asyncio.sleep,
    ):
        token = token if token is not None else os.environ.get(TOKEN_ENV, "")
        token = token.strip()
        if not token:
            raise ConfigError(
                f"No Convoso API token. Set the {TOKEN_ENV} environment variable "
                "to a token created under API > Authorization Token in Convoso."
            )
        self._token = token
        self.base_url = (base_url or os.environ.get("CONVOSO_BASE_URL") or DEFAULT_BASE_URL).rstrip("/") + "/"
        self.max_retries = max(0, max_retries)
        self.backoff = backoff
        self._sleep = sleep
        if rate_per_sec is None:
            rate_per_sec = float(os.environ.get("CONVOSO_MAX_RPS", "2"))
        self.limiter = RateLimiter(rate_per_sec, sleep=sleep)
        self._http = httpx.AsyncClient(
            base_url=self.base_url,
            timeout=httpx.Timeout(timeout),
            transport=transport,
            headers={"User-Agent": "convoso-mcp/0.1 (unofficial, read-only)"},
        )

    def __repr__(self) -> str:  # never show the token
        return f"ConvosoClient(base_url={self.base_url!r}, token=[REDACTED])"

    async def aclose(self) -> None:
        await self._http.aclose()

    async def __aenter__(self) -> "ConvosoClient":
        return self

    async def __aexit__(self, *exc) -> None:
        await self.aclose()

    def _redact(self, text: str) -> str:
        return redact_text(text, (self._token,))

    async def post(self, endpoint: str, params: Mapping[str, Any] | None = None) -> Any:
        """POST a read request and return the decoded JSON body."""
        endpoint = endpoint.strip("/")
        if endpoint not in READ_ONLY_ENDPOINTS:
            raise ReadOnlyViolation(f"Endpoint '{endpoint}' is not on the read-only allowlist.")

        form: dict[str, str] = {}
        for key, value in (params or {}).items():
            if value is None or value == "":
                continue
            if key.lower() == "auth_token":
                continue  # only the configured token is ever sent
            if isinstance(value, bool):
                value = "1" if value else "0"
            elif isinstance(value, (list, tuple, set)):
                value = ",".join(str(v) for v in value)
            form[key] = str(value)
        form["auth_token"] = self._token

        attempt = 0
        while True:
            await self.limiter.wait()
            try:
                resp = await self._http.post(endpoint, data=form)
            except httpx.TimeoutException:
                if attempt < self.max_retries:
                    attempt += 1
                    await self._sleep(self.backoff * 2 ** (attempt - 1))
                    continue
                raise ConvosoAPIError(f"Convoso didn't answer in time ({endpoint}).") from None
            except httpx.TransportError as exc:
                if attempt < self.max_retries:
                    attempt += 1
                    await self._sleep(self.backoff * 2 ** (attempt - 1))
                    continue
                msg = self._redact(f"Couldn't reach Convoso ({endpoint}): {type(exc).__name__}")
                raise ConvosoAPIError(msg) from None

            if resp.status_code in RETRY_STATUS and attempt < self.max_retries:
                attempt += 1
                retry_after = resp.headers.get("Retry-After")
                try:
                    delay = float(retry_after) if retry_after else self.backoff * 2 ** (attempt - 1)
                except ValueError:
                    delay = self.backoff * 2 ** (attempt - 1)
                await self._sleep(min(delay, 30.0))
                continue
            break

        body: Any
        try:
            body = resp.json()
        except ValueError:
            body = None

        if resp.status_code >= 400:
            meaning = _HTTP_MEANINGS.get(resp.status_code, f"HTTP {resp.status_code}")
            detail = _error_text(body)
            msg = meaning if not detail else f"{meaning} Convoso said: {detail}"
            raise ConvosoAPIError(self._redact(msg), status=resp.status_code, code=_error_code(body))

        if body is None:
            raise ConvosoAPIError(f"Convoso returned a non-JSON response for {endpoint}.", status=resp.status_code)

        # Convoso can answer HTTP 200 with {"success": false, ...}.
        if isinstance(body, dict) and body.get("success") is False:
            detail = _error_text(body) or "request failed"
            code = _error_code(body)
            label = f" (code {code})" if code not in (None, "") else ""
            raise ConvosoAPIError(self._redact(f"Convoso error{label}: {detail}"), status=resp.status_code, code=code)

        # Belt and braces: if the API ever echoes the token back, scrub it
        # before any tool can see it.
        return redact_obj(body, (self._token,))


def _error_text(body: Any) -> str:
    if isinstance(body, dict):
        for key in ("error", "message", "text", "msg"):
            val = body.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()[:300]
    return ""


def _error_code(body: Any) -> Any:
    if isinstance(body, dict):
        return body.get("code")
    return None
