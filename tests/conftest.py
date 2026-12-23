"""Test helpers: a fake Convoso API built from made-up fixtures.

No test talks to the real Convoso API. Every fixture under tests/fixtures is
invented data shaped after the public documentation.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from convoso_mcp.client import ConvosoClient  # noqa: E402

FIXTURES = ROOT / "tests" / "fixtures"
FAKE_TOKEN = "tok_FAKE_9f8e7d6c5b4a_do_not_leak"


def load(name: str):
    return json.loads((FIXTURES / f"{name}.json").read_text())


async def _no_sleep(_seconds: float) -> None:
    return None


class FakeConvoso:
    """Routes requests by endpoint path. Each route is a callable(form) -> httpx.Response or JSON."""

    def __init__(self):
        self.routes: dict[str, object] = {}
        self.requests: list[tuple[str, dict[str, str]]] = []

    def on(self, endpoint: str, handler):
        self.routes[endpoint] = handler
        return self

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.split("/v1/", 1)[-1].strip("/")
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        self.requests.append((path, form))
        handler = self.routes.get(path)
        if handler is None:
            return httpx.Response(404, json={"success": False, "error": f"no fake route for {path}"})
        result = handler(form) if callable(handler) else handler
        if isinstance(result, httpx.Response):
            return result
        return httpx.Response(200, json=result)

    def client(self, **kw) -> ConvosoClient:
        kw.setdefault("rate_per_sec", 0)
        kw.setdefault("sleep", _no_sleep)
        return ConvosoClient(FAKE_TOKEN, transport=httpx.MockTransport(self.handle), **kw)


@pytest.fixture
def fake() -> FakeConvoso:
    return FakeConvoso()
