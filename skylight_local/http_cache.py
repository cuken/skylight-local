"""
Conditional GET — one ETag implementation for every router (#22).

Five routers grew their own copy of this: `lists`, `chores`, `rewards`,
`meals`, and an inline one in `calendar_events`. Each was written correctly by
following the pattern in front of it, and they still drifted apart:

    lists/chores      sort_keys, default separators, 32-char digest
    rewards/meals     sort_keys, compact separators, 32-char digest
    calendar_events   sort_keys, compact separators, FULL digest

…which is harmless in isolation, since each router only compares its own tags
with its own tags. The header handling had drifted in a way that was not
harmless:

    lists/chores/meals/calendar_events   honour `W/` weak validators and `*`
    rewards                              honoured neither

So a client offering `If-None-Match: W/"…"` — which is what a cache that has
revalidated once will send — got a full 200 from `/hq/rewards` every time and
a 304 from everything else. That is exactly the "the device sometimes doesn't
refresh" class of bug the issue was filed to prevent, and it was already here.

**These tags are per-request content hashes.** They save bandwidth, not work:
the document must be built before it can be hashed, so the expensive part of a
request still happens on a 304. Making them cheap needs `updated_at` columns
and is separate work — deliberately not done here, because changing the
semantics while consolidating would make any resulting bug impossible to
attribute.

**Ordering matters at the call site, not here.** `conditional()` takes an
already-built document, so anything a router must do regardless of the
response code — `chores.promote_late_chores` is the live example, since a
panel that polls all night and always gets 304 must still roll its chores
forward — has already run by the time this is called. Do not turn this into a
dependency or decorator that can short-circuit before the handler body: that
would silently break rollover, and the only symptom would be chores that never
advance on the one kind of device the feature exists for.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any

from fastapi import Request, Response

#: Length of the hex digest kept in the tag. 32 hex chars is 128 bits — far
#: past any collision concern for a value compared against itself, and short
#: enough to stay readable in a log.
_DIGEST_CHARS = 32


def _render(document: Any) -> str:
    """
    The exact bytes we hash *and* send.

    Serialising once matters: hashing one rendering and returning a different
    one means the tag can stay equal while the body changes (or the reverse).
    `sort_keys` makes the tag stable across dict ordering; `default=str`
    matches what the routers relied on for stray datetimes.
    """
    return json.dumps(document, sort_keys=True, separators=(",", ":"),
                      default=str)


def etag_for(document: Any) -> str:
    """The quoted strong ETag for `document`."""
    body = _render(document)
    return '"' + hashlib.sha256(body.encode()).hexdigest()[:_DIGEST_CHARS] + '"'


def _offered(request: Request) -> set[str]:
    """
    The tags in `If-None-Match`, with weak validators reduced to their opaque
    part.

    RFC 9110 §13.1.2: If-None-Match uses the *weak* comparison function, so
    `W/"abc"` and `"abc"` are a match. Dropping the `W/` prefix is what makes
    that true, and it is the step `rewards` was missing.
    """
    raw = request.headers.get("if-none-match")
    if not raw:
        return set()
    tags = {t.strip() for t in raw.split(",") if t.strip()}
    return {t[2:] if t.startswith("W/") else t for t in tags}


def conditional(document: Any, request: Request) -> Response:
    """
    Serve `document` with an `ETag`, or `304` when the client already has it.

    The 304 carries the ETag back, as RFC 9110 §15.4.5 requires — without it a
    cache cannot tell which stored representation was just validated.
    """
    body = _render(document)
    tag = '"' + hashlib.sha256(body.encode()).hexdigest()[:_DIGEST_CHARS] + '"'

    offered = _offered(request)
    if tag in offered or "*" in offered:
        return Response(status_code=304, headers={"ETag": tag})

    return Response(content=body, media_type="application/json",
                    headers={"ETag": tag})
