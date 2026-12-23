"""Keep the API token out of anything a user or model can see."""

from __future__ import annotations

import re
from typing import Any

REDACTED = "[REDACTED]"

# Matches auth_token=... in a query string or form body, and "auth_token": "..." in JSON.
_FORM_RE = re.compile(r"(auth_token=)[^&\s\"']+", re.IGNORECASE)
_JSON_RE = re.compile(r"(\"auth_token\"\s*:\s*\")[^\"]*(\")", re.IGNORECASE)


def redact_text(text: str, secrets: list[str] | tuple[str, ...] = ()) -> str:
    """Replace every known secret and any auth_token value in ``text``."""
    out = text
    for secret in secrets:
        if secret:
            out = out.replace(secret, REDACTED)
    out = _FORM_RE.sub(r"\1" + REDACTED, out)
    out = _JSON_RE.sub(r"\1" + REDACTED + r"\2", out)
    return out


def redact_obj(obj: Any, secrets: list[str] | tuple[str, ...] = ()) -> Any:
    """Recursively redact secrets in strings, and drop auth_token keys, in a JSON-like value."""
    if isinstance(obj, str):
        return redact_text(obj, secrets)
    if isinstance(obj, dict):
        return {
            k: (REDACTED if str(k).lower() == "auth_token" else redact_obj(v, secrets))
            for k, v in obj.items()
        }
    if isinstance(obj, (list, tuple)):
        return [redact_obj(v, secrets) for v in obj]
    return obj
