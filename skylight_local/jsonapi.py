"""
JSON:API helpers.

The client expects `{"data": ..., "included": [...], "meta": {...}}` where each
resource is `{"id": "<string>", "type": "<type>", "attributes": {...}}`.
IDs are always strings on the wire, even though ours are integers.
"""
from __future__ import annotations

import datetime as dt
from typing import Any, Iterable


def iso(value: dt.datetime | dt.date | None) -> str | None:
    if value is None:
        return None
    if isinstance(value, dt.datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=dt.timezone.utc)
        return value.astimezone(dt.timezone.utc).isoformat().replace("+00:00", "Z")
    return value.isoformat()


def resource(type_: str, id_: Any, attributes: dict[str, Any],
             relationships: dict[str, Any] | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {"id": str(id_), "type": type_, "attributes": attributes}
    if relationships:
        out["relationships"] = relationships
    return out


def document(data: Any, included: Iterable[dict] | None = None,
             meta: dict | None = None) -> dict[str, Any]:
    doc: dict[str, Any] = {"data": data}
    if included is not None:
        doc["included"] = list(included)
    if meta is not None:
        doc["meta"] = meta
    return doc


def rel_one(type_: str, id_: Any) -> dict[str, Any]:
    """
    A to-one relationship, or an explicit *empty* one.

    `None` has to serialise as `{"data": null}` — the JSON:API spec's way of
    saying "there is no related resource". Building `{"id": "None"}` instead
    would be a reference to a resource id that cannot exist, which the client
    tries to resolve, fails to find, and renders from whatever its fallback is.
    That is the shape an Up For Grabs chore takes (#158).
    """
    if id_ is None:
        return {"data": None}
    return {"data": {"id": str(id_), "type": type_}}


def rel_many(type_: str, ids: Iterable[Any]) -> dict[str, Any]:
    return {"data": [{"id": str(i), "type": type_} for i in ids]}


def errors(messages: list[str]) -> dict[str, Any]:
    return {"errors": messages}
