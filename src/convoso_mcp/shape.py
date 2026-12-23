"""Turn raw Convoso responses into small, readable results.

Convoso's public help center documents request fields but not response bodies,
so these helpers accept the shapes seen in the community docs ("data",
"results", "entries", "agents", a bare list, or an object keyed by id) and
never assume one of them.
"""

from __future__ import annotations

import re
from datetime import date, datetime
from typing import Any, Iterable

ROW_KEYS = ("data", "results", "entries", "agents", "records", "items")

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DATETIME_RE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")


class InputError(ValueError):
    """A tool argument that can't be sent as-is."""


def extract_rows(body: Any) -> list[dict]:
    """Find the list of records in a response, whatever key it sits under."""
    if isinstance(body, list):
        return [r for r in body if isinstance(r, dict)]
    if not isinstance(body, dict):
        return []
    for key in ROW_KEYS:
        if key in body:
            inner = body[key]
            if isinstance(inner, list):
                return [r for r in inner if isinstance(r, dict)]
            if isinstance(inner, dict):
                nested = extract_rows(inner)
                if nested:
                    return nested
                # An object keyed by id, e.g. {"12345": {...}, "12346": {...}}
                vals = list(inner.values())
                if vals and all(isinstance(v, dict) for v in vals):
                    return vals
    return []


def extract_total(body: Any) -> int | None:
    """Total matching records, if the response reports one."""
    if isinstance(body, dict):
        for key in ("total_found", "total", "count"):
            val = body.get(key)
            if isinstance(val, (int, float)) or (isinstance(val, str) and val.isdigit()):
                return int(val)
        for key in ROW_KEYS:
            inner = body.get(key)
            if isinstance(inner, dict):
                t = extract_total(inner)
                if t is not None:
                    return t
    return None


def pick(row: dict, fields: Iterable[str]) -> dict:
    """Keep only the named fields that are present and not empty."""
    return {f: row[f] for f in fields if f in row and row[f] not in (None, "")}


def yn(value: Any) -> bool | None:
    """Convoso uses Y/N for many flags."""
    if isinstance(value, bool):
        return value
    if value is None:
        return None
    s = str(value).strip().upper()
    if s in ("Y", "YES", "1", "TRUE", "ACTIVE"):
        return True
    if s in ("N", "NO", "0", "FALSE", "INACTIVE"):
        return False
    return None


def to_int(value: Any) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return 0


def check_date(value: str | None, name: str) -> str | None:
    """Accept YYYY-MM-DD (or 'today'/'yesterday') and return YYYY-MM-DD."""
    if value in (None, ""):
        return None
    v = str(value).strip().lower()
    if v == "today":
        return date.today().isoformat()
    if v == "yesterday":
        return date.fromordinal(date.today().toordinal() - 1).isoformat()
    if not _DATE_RE.match(v):
        raise InputError(f"{name} must look like YYYY-MM-DD, got {value!r}.")
    try:
        datetime.strptime(v, "%Y-%m-%d")
    except ValueError:
        raise InputError(f"{name} is not a real date: {value!r}.") from None
    return v


def check_datetime(value: str | None, name: str, *, end: bool = False) -> str | None:
    """Accept 'YYYY-MM-DD HH:MM:SS' or a bare date, which becomes the start or end of that day."""
    if value in (None, ""):
        return None
    v = str(value).strip()
    if _DATETIME_RE.match(v):
        try:
            datetime.strptime(v, "%Y-%m-%d %H:%M:%S")
        except ValueError:
            raise InputError(f"{name} is not a real date and time: {value!r}.") from None
        return v
    d = check_date(v, name)
    return f"{d} {'23:59:59' if end else '00:00:00'}"


def clamp(value: int | None, default: int, low: int, high: int) -> int:
    if value is None:
        return default
    return max(low, min(high, int(value)))


def check_ids(value: str | int | list | None, name: str) -> str | None:
    """Accept one id, a list of ids, or a comma-separated string. Returns 'a,b,c' with no spaces."""
    if value in (None, "", []):
        return None
    items = value if isinstance(value, (list, tuple)) else str(value).split(",")
    cleaned = [str(i).strip() for i in items if str(i).strip()]
    for i in cleaned:
        if not re.fullmatch(r"[A-Za-z0-9_\-]+", i):
            raise InputError(f"{name} has an unexpected value: {i!r}.")
    return ",".join(cleaned) or None


def hms_to_seconds(value: Any) -> int:
    """'01:02:03' -> 3723. Numbers pass through."""
    if isinstance(value, (int, float)):
        return int(value)
    if not isinstance(value, str) or not value:
        return 0
    parts = value.split(":")
    try:
        nums = [int(float(p)) for p in parts]
    except ValueError:
        return 0
    total = 0
    for n in nums:
        total = total * 60 + n
    return total
