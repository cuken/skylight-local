"""
Request-body parsing.

**The real client sends form-encoded bodies, not JSON.** Its Retrofit interface
is `@FormUrlEncoded` (see the watchdog's `Api.java` in the teardown), so a
`request.json()` raises `JSONDecodeError` and every write endpoint 500s.

This was found by pointing the real device at the API on 2026-08-07: creating a
profile and saving settings both returned 500 while 274 unit tests passed,
because every test posted JSON.

Form values are always strings, so `"false"` assigned straight to a Boolean
column raises `TypeError: Not a boolean value`. `coerce()` handles that.
"""
from __future__ import annotations

from typing import Any

from fastapi import Request

_TRUE = {"true", "t", "yes", "on", "1"}
_FALSE = {"false", "f", "no", "off", "0"}


def coerce(value: Any) -> Any:
    """Turn a form string into the type it obviously represents."""
    if not isinstance(value, str):
        return value
    v = value.strip()
    low = v.lower()
    if low in _TRUE:
        return True
    if low in _FALSE:
        return False
    if low in ("null", "nil", "none", ""):
        return None
    if v.lstrip("-").isdigit():
        try:
            return int(v)
        except ValueError:
            return v
    return v


async def parse_body(request: Request, *, coerce_values: bool = True) -> dict:
    """
    Body as a dict, whatever the client encoded it as.

    Accepts JSON, form-urlencoded and multipart. Also unwraps the JSON:API
    `{"data": {"attributes": {...}}}` envelope, since some clients post that
    shape back.

    Returns `{}` rather than raising on an empty or unparseable body — a write
    with no body should be a 422 from the handler's own validation, not a 500
    from the parser.
    """
    raw = await request.body()
    if not raw:
        return {}

    ctype = (request.headers.get("content-type") or "").lower()
    data: Any = None

    if "json" in ctype:
        try:
            import json
            data = json.loads(raw)
        except Exception:
            data = None

    if data is None and ("form" in ctype or "multipart" in ctype):
        try:
            form = await request.form()
            data = {k: form.getlist(k) if len(form.getlist(k)) > 1 else form[k]
                    for k in form.keys()}
        except Exception:
            data = None

    if data is None:                      # unlabelled body — sniff it
        try:
            import json
            data = json.loads(raw)
        except Exception:
            try:
                form = await request.form()
                data = {k: form[k] for k in form.keys()}
            except Exception:
                return {}

    if not isinstance(data, dict):
        return {}

    # JSON:API envelope, if present
    inner = data.get("data")
    if isinstance(inner, dict):
        attrs = inner.get("attributes")
        if isinstance(attrs, dict):
            merged = dict(attrs)
            if "relationships" in inner:
                merged["relationships"] = inner["relationships"]
            if "id" in inner:
                merged.setdefault("id", inner["id"])
            data = merged

    if coerce_values:
        data = {k: coerce(v) for k, v in data.items()}
    return data
