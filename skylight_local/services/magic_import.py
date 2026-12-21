"""
Magic Import (#14): a document becomes proposals, proposals become rows.

The flow is one way and has one hinge:

    submit -> extract -> **proposed** -> decide -> commit -> (undo)

Nothing reaches the calendar, the chore list or the meal plan until somebody
says so. That is what lets extraction be *aggressive*, which is the deliberate
setting here: proposing a chore that was never a chore costs one click to
reject, while missing a real appointment costs the appointment. The asymmetry
is not symmetric, so neither is the tuning — low-confidence items are proposed
and shown unticked rather than withheld.

## Why the payload is JSON and the table is one

Five kinds with disjoint fields is either a JSON column or forty mostly-null
ones. Nothing ever queries a draft by `location`; the payload is written once
and read whole at commit, which is exactly what a blob is for.

## Committing is per item, never all-or-nothing

A batch whose five events are fine and whose one chore names a person the
household does not have should commit the five. `commit()` therefore records a
per-item error and carries on, rather than rolling the batch back — the
alternative is a household unable to import a term calendar because one line
mentioned a cousin.

## Resolving a chore to a person

A flyer names a person or it does not, and the two cases are not symmetrical.

A **name we cannot match** fails, loudly: a chore silently assigned to the
wrong child is worse than one that did not import, because nobody goes looking
for it — and quietly dropping a name the flyer did give is the same mistake
pointing the other way.

**No name at all** is Up For Grabs (#158) — `chores.category_id` is nullable
and null is precisely "nobody has taken this yet". This module used to refuse
that case too, back when the column was NOT NULL and there was no legal way to
record it; the refusal outlived its reason and cost a real import four chores
before anybody noticed. A single-profile household is the one shortcut kept:
one profile is not ambiguous, so the chore keeps its owner.
"""
from __future__ import annotations

import datetime as dt
import ipaddress
import json
import logging
import re
import secrets
import socket
import urllib.parse
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Any, Iterable, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..llm.base import LLMTask
from ..models import (CalendarEvent, Category, Chore, DraftItem, EventCategory,
                      Household, ImportBatch, ListItem, ListModel, Sitting,
                      _now)
from . import calendar as calendar_service
from . import llm as llm_service
from . import pdf

log = logging.getLogger("skylight_local")

#: How long an emailed proposal stays answerable. Long enough for a weekend,
#: short enough that a leaked reply address is not a standing grant.
REPLY_TTL = dt.timedelta(days=7)

#: Below this an item is proposed but not pre-selected. Not a filter — see the
#: module docstring on why nothing is withheld.
LOW_CONFIDENCE = 0.6

#: Kind -> the letter its code carries in an emailed proposal.
KIND_CODES = {"event": "E", "chore": "C", "list_item": "L", "meal": "M"}

#: Recipes are deliberately absent. They arrive from a URL with structured
#: JSON-LD (#64, #132), which is deterministic and better than any extraction
#: from a photo; a flyer proposing a recipe is not a case worth the surface.
KINDS = tuple(KIND_CODES)


class ImportError_(RuntimeError):
    """Something the submitter can act on."""


# ---- what we ask the model for ---------------------------------------------

#: One flat shape for every kind, rather than a `oneOf` per kind.
#:
#: Two reasons. Grammar-constrained decoding handles a flat object far more
#: reliably than a discriminated union — and `llm/ollama.py` makes every
#: property required, so a union would force the model to satisfy the *union*
#: of all branches anyway. And a flat shape lets the model decide "walk the dog
#: is a chore, not an event" while holding the whole document, which is the
#: judgement we actually want from it.
EXTRACTION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "kind": {"type": "string", "enum": list(KINDS)},
                    "summary": {"type": "string"},
                    "confidence": {"type": "number"},
                    "source_quote": {"type": "string"},
                    "starts_at": {"type": ["string", "null"]},
                    "ends_at": {"type": ["string", "null"]},
                    "all_day": {"type": ["boolean", "null"]},
                    "rrule": {"type": ["string", "null"]},
                    "location": {"type": ["string", "null"]},
                    "notes": {"type": ["string", "null"]},
                    "assignee": {"type": ["string", "null"]},
                    "list_name": {"type": ["string", "null"]},
                },
            },
        }
    },
}

#: The half of the instruction that is identical for every import, ever.
#:
#: Split from the per-import half deliberately (#129). Caching upstream is a
#: **prefix match**, so it only pays when the stable text physically precedes
#: the volatile text — and the volatile part here is `today`, which sat in the
#: very first line and so invalidated everything after it on every single run.
#: Nothing downstream can recover the split once the two are one string, which
#: is why `llm.base.complete` takes them apart rather than concatenating.
#:
#: Worth knowing before expecting a bill to change: a cacheable prefix has a
#: minimum size (~1k tokens on most hosted models) and this is currently under
#: it, so the breakpoint is a no-op today. It costs nothing and starts paying
#: the moment these instructions grow past it.
SYSTEM_PROMPT = """Read the document you are given and propose everything a family would want on their
calendar, chore list, shopping lists or meal plan.

Kinds:
- event      something that happens at a time or on a day
- chore      a recurring or one-off task somebody has to do
- list_item  something to buy or fetch (use list_name for which list)
- meal       a planned meal on a date

Rules:
- starts_at / ends_at: ISO 8601 local wall-clock, "YYYY-MM-DDTHH:MM:SS".
  Infer the year from today's date when the document omits it.
- all_day: true when no clock time is given.
- rrule: an RFC 5545 rule such as "FREQ=WEEKLY;BYDAY=TH" when it repeats,
  and starts_at is then the FIRST occurrence. A date the document *excludes*
  is not the start date.
- assignee: only when the document names a person. Otherwise null.
- confidence: 0.0-1.0, how sure you are this belongs on a family calendar.
- source_quote: the exact line you read it from.

Propose generously. A wrong proposal is dismissed with one click; a missed
appointment is missed. When unsure, include it with a low confidence.

Do not propose things that already happened, anything explicitly cancelled,
or a deadline phrased as prose rather than a dated commitment."""

#: The half that changes per import. Today's date has to be here rather than in
#: `SYSTEM_PROMPT`: it changes daily, and in a cached prefix one changed byte
#: invalidates everything after it.
PROMPT = "Today is {today}. The household timezone is {timezone}."


# ---- extraction -------------------------------------------------------------

async def extract(session: AsyncSession, *, household_id: int, blob: bytes,
                  media_type: str, filename: Optional[str] = None,
                  source: str = "upload",
                  submitted_by: Optional[str] = None,
                  context: Optional[str] = None) -> ImportBatch:
    """
    Run the bound model over a document and record what it proposed.

    The batch row is written *before* the model runs, so a submission that dies
    mid-extraction is a visible `failed` batch rather than a request that
    vanished. Which model ran is recorded on the batch rather than read back
    from the binding later: the binding can change between proposing and
    replying, and "which model got this wrong" is the first question anybody
    asks.
    """
    household = await session.get(Household, household_id)
    timezone = (household.timezone if household else None) or "UTC"

    batch = ImportBatch(
        household_id=household_id, source=source, submitted_by=submitted_by,
        original_filename=filename, original_media_type=media_type,
        status="extracting", reply_token=secrets.token_urlsafe(24)[:32],
        expires_at=_now() + REPLY_TTL)
    session.add(batch)
    await session.flush()

    # A calendar file is already the answer. Reading it with a model would be
    # strictly worse — an exact `DTSTART` paraphrased by something that guesses
    # — and it would make importing an invite depend on having a model bound at
    # all. So this returns before the binding is even looked up (#162).
    if is_calendar(media_type, filename):
        return _from_calendar(session, batch, blob, timezone)

    bound = await llm_service.resolve(session, household_id=household_id,
                                      task=LLMTask.MAGIC_IMPORT)
    if bound is None:
        batch.status = "failed"
        batch.error = ("No model is set up for Magic Import. "
                       "Choose one in Settings before importing.")
        return batch
    batch.model_provider, batch.model_name = bound.provider_name, bound.model

    prompt = PROMPT.format(today=_now().date().isoformat(), timezone=timezone)
    try:
        images, document_text, notice = _read_document(blob, media_type)
    except pdf.PDFError as exc:
        batch.status, batch.error = "failed", str(exc)
        return batch

    if document_text:
        prompt = (f"{prompt}\n\n---\n{document_text[:100_000]}")
    if notice:
        # Recorded on the batch as well as in the prompt: silently reading the
        # first few pages of a long document is the kind of wrong answer nobody
        # catches, so it has to reach the person reviewing.
        batch.error = notice

    if context:
        # What someone *said* when they sent a document is often the half that
        # disambiguates it — "this is for Sam", "ignore the first page", "the
        # concert moved to the 22nd". It goes in as context rather than as the
        # document, so the attachment stays the thing being read and the note
        # stays a note.
        prompt = (f"{prompt}\n\n---\nThe person who sent this wrote:\n"
                  f"{context.strip()[:20_000]}")

    try:
        completion = await llm_service.run(
            session, household_id=household_id, task=LLMTask.MAGIC_IMPORT,
            system=SYSTEM_PROMPT, prompt=prompt, images=images,
            schema=EXTRACTION_SCHEMA)
        proposed = json.loads(completion.text).get("items") or []
    except Exception as exc:                       # noqa: BLE001 - recorded, not swallowed
        log.warning("magic import extraction failed for household %s: %s",
                    household_id, exc)
        batch.status = "failed"
        batch.error = str(exc)[:1000]
        return batch

    counters: dict[str, int] = {}
    for position, raw in enumerate(proposed):
        item = _draft_from(raw, batch_id=batch.id, position=position,
                           counters=counters)
        if item is not None:
            session.add(item)

    batch.status = "proposed"
    await session.flush()
    return batch


# ---- a link, which somebody has to fetch ------------------------------------

#: A page is text; a calendar behind a link is a calendar. Anything much larger
#: than this is not a school newsletter and is not worth reading into memory.
MAX_FETCH_BYTES = 8 * 1024 * 1024
FETCH_TIMEOUT = 20.0


class _Text(HTMLParser):
    """Visible text from a page, without adding a dependency to get it."""

    SKIP = {"script", "style", "noscript", "svg", "head"}
    BREAK = {"p", "br", "div", "li", "tr", "h1", "h2", "h3", "h4", "section"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._muted = 0

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        if tag in self.SKIP:
            self._muted += 1
        elif tag in self.BREAK:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in self.SKIP and self._muted:
            self._muted -= 1

    def handle_data(self, data: str) -> None:
        if not self._muted and data.strip():
            self.parts.append(data.strip())

    def text(self) -> str:
        joined = " ".join(self.parts)
        return re.sub(r"\n\s*\n+", "\n\n", re.sub(r"[ \t]+", " ", joined)).strip()


def readable(html: str) -> str:
    parser = _Text()
    parser.feed(html)
    return parser.text()


def _safe_url(raw: str) -> str:
    """
    A URL we are willing to fetch **from the server**, or an error saying why.

    This runs on a machine that can reach the LAN — the model host, other
    services, a NAS — and the URL can arrive in an email from anybody on the allowlist.
    So a link is not fetched because it parses; it is fetched because it is
    public. Loopback, private and link-local addresses are refused, and so is
    any scheme that is not http(s).
    """
    from .. import ingest

    url = ingest.normalise_url(raw)
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ImportError_("Send a http:// or https:// link.")

    try:
        infos = socket.getaddrinfo(parsed.hostname, None)
    except socket.gaierror as exc:
        raise ImportError_(f"Could not find {parsed.hostname}: {exc}")

    for info in infos:
        address = ipaddress.ip_address(info[4][0])
        if (address.is_private or address.is_loopback or address.is_link_local
                or address.is_reserved or address.is_multicast):
            raise ImportError_(
                f"{parsed.hostname} is on this network, and links are fetched "
                f"by the server rather than by your browser.")
    return url


async def fetch_page(url: str) -> tuple[bytes, str]:
    """The bytes behind a link, and what they claim to be."""
    import httpx

    async with httpx.AsyncClient(follow_redirects=True,
                                 timeout=FETCH_TIMEOUT) as client:
        # Redirects are followed, so the destination is checked as well as the
        # link: a public URL that 302s to 169.254.169.254 is the whole trick.
        response = await client.get(url, headers={"User-Agent": USER_AGENT})
        response.raise_for_status()
        if str(response.url) != url:
            _safe_url(str(response.url))
        blob = response.content[:MAX_FETCH_BYTES]
    return blob, (response.headers.get("content-type") or "").lower()


#: Identifies us to whoever's page this is, and points at the project rather
#: than pretending to be a browser.
USER_AGENT = "skylight-local Magic Import (+https://github.com/ttufts/skylight-local)"


async def extract_link(session: AsyncSession, *, household_id: int, url: str,
                       source: str = "upload",
                       submitted_by: Optional[str] = None,
                       context: Optional[str] = None) -> ImportBatch:
    """
    Import what is behind a link.

    Fetching is the only new part: an `.ics` behind a URL is the same calendar
    as an `.ics` attached to an email, and a web page is the same text as a
    pasted one. So this resolves the link and hands the bytes to `extract`,
    which already knows what to do with both.
    """
    safe = _safe_url(url)
    try:
        blob, content_type = await fetch_page(safe)
    except ImportError_:
        raise
    except Exception as exc:                       # noqa: BLE001 — reported
        raise ImportError_(f"Could not fetch that link: {exc}")

    name = urllib.parse.urlparse(safe).path.rsplit("/", 1)[-1] or None
    if not is_calendar(content_type, name) and "html" in content_type:
        text = readable(blob.decode("utf-8", "replace"))
        if not text.strip():
            raise ImportError_("There was no readable text on that page.")
        blob, content_type = text.encode("utf-8"), "text/plain"

    return await extract(
        session, household_id=household_id, blob=blob,
        media_type=content_type.split(";")[0].strip(), filename=name,
        source=source, submitted_by=submitted_by,
        context=f"{context}\n\nFrom: {safe}" if context else f"From: {safe}")


# ---- calendars, which need no model -----------------------------------------

def is_calendar(media_type: Optional[str], filename: Optional[str]) -> bool:
    """
    Whether this is an iCalendar file.

    The filename counts as well as the type, because mail clients are casual
    about it: an `.ics` attachment routinely arrives as
    `application/octet-stream`, and refusing that would mean rejecting the most
    ordinary way an invite reaches anybody.
    """
    if (media_type or "").lower().split(";")[0].strip() in (
            "text/calendar", "application/ics"):
        return True
    return (filename or "").lower().strip().endswith(".ics")


def _from_calendar(session: AsyncSession, batch: ImportBatch, blob: bytes,
                   timezone: str) -> ImportBatch:
    """
    Draft items straight from VEVENTs, using the parser calendar sync already
    uses (`ingest.parse_ics`).

    Everything is preselected at full confidence, and that is not optimism: a
    `DTSTART` is a fact, not a reading. The review screen is still the gate —
    what is proposed here is exactly what the file says, and the household says
    whether they wanted it.
    """
    from .. import ingest

    try:
        parsed = ingest.parse_ics(blob.decode("utf-8", "replace"), timezone)
    except ingest.IcsError as exc:
        batch.status, batch.error = "failed", f"Could not read that calendar: {exc}"
        return batch

    if not parsed.events:
        batch.status = "proposed"          # a real, empty answer
        batch.error = "That calendar has no events in it."
        return batch

    zone = calendar_service.zone_for(parsed.calendar_timezone or timezone)
    for position, event in enumerate(parsed.events):
        starts = event.starts_at.astimezone(zone)
        ends = event.ends_at.astimezone(zone) if event.ends_at else None
        # `session.add`, not `batch.items.append`: touching the relationship
        # lazy-loads it, and a lazy load in async SQLAlchemy is a MissingGreenlet
        # rather than a slow query. Every other writer here does the same.
        session.add(DraftItem(
            batch_id=batch.id,
            code=f"E{position + 1}", kind="event", position=position,
            status="proposed", confidence=1.0,
            source_quote=(event.summary or "")[:200],
            payload=json.dumps({
                "summary": event.summary or "(untitled)",
                "starts_at": starts.replace(tzinfo=None).isoformat(timespec="seconds"),
                "ends_at": (ends.replace(tzinfo=None).isoformat(timespec="seconds")
                            if ends else None),
                "all_day": bool(event.all_day),
                "rrule": event.rrule,
                "location": event.location,
                "notes": event.description,
                "assignee": None,
                "list_name": None,
            })))

    batch.status = "proposed"
    return batch


def _read_document(blob: bytes, media_type: str
                   ) -> tuple[Optional[list[bytes]], str, Optional[str]]:
    """
    Turn whatever arrived into `(images, text, notice)`.

    A PDF yields **both** halves, always — see `services/pdf.py`. The text layer
    is exact where a model reading pixels is not; the rendered pages carry the
    columns, tables and emphasis that extracting text flattens away. Sending
    both also removes the "is this a scan?" question, which has no reliable
    answer and does not need one.
    """
    media_type = (media_type or "").lower()

    if media_type.startswith("image/"):
        return [blob], "", None

    if media_type == "application/pdf":
        content = pdf.read(blob)
        text = ""
        if content.text:
            text = ("The document's own text layer follows. These are the exact "
                    "characters, but its layout — columns, tables, emphasis — is "
                    "lost, so read the page images for structure and use this "
                    "for the wording:\n\n" + content.text)
        notice = None
        if content.truncated:
            notice = (f"Only the first {len(content.pages)} of "
                      f"{content.total_pages} pages were read.")
            text = f"{text}\n\n({notice})" if text else f"({notice})"
        return (content.pages or None), text, notice

    # Plain text, and anything else we were willing to accept.
    return None, blob.decode("utf-8", "replace"), None


def _draft_from(raw: Any, *, batch_id: int, position: int,
                counters: dict[str, int]) -> Optional[DraftItem]:
    """One proposed item, or None when the model returned something unusable."""
    if not isinstance(raw, dict):
        return None
    kind = str(raw.get("kind") or "").strip().lower()
    summary = str(raw.get("summary") or "").strip()
    if kind not in KIND_CODES or not summary:
        # Silently dropped rather than surfaced: the schema constrains `kind`
        # to the enum, so this is a model failing its own grammar, and a review
        # screen is not where somebody should learn that.
        return None

    counters[kind] = counters.get(kind, 0) + 1
    payload = {k: raw.get(k) for k in
               ("summary", "starts_at", "ends_at", "all_day", "rrule",
                "location", "notes", "assignee", "list_name")}
    payload["summary"] = summary

    try:
        confidence = min(1.0, max(0.0, float(raw.get("confidence", 1.0))))
    except (TypeError, ValueError):
        confidence = 0.5

    return DraftItem(
        batch_id=batch_id,
        code=f"{KIND_CODES[kind]}{counters[kind]}",
        kind=kind,
        payload=json.dumps(payload),
        confidence=confidence,
        source_quote=(str(raw.get("source_quote") or "").strip() or None),
        position=position,
    )


# ---- review -----------------------------------------------------------------

class UnknownProfile(ImportError_):
    """
    A profile a reviewer asked for that this household does not have.

    Its own class because the remedy differs from every other `ImportError_`
    here: the batch is fine and still reviewable, so the web layer answers 422
    against the field rather than 409 against the batch. It is a client bug or
    a hand-made request — the screen only ever offers real profiles — and
    silently dropping the choice would file somebody's whole import under
    nobody, which is precisely the failure this feature exists to fix.
    """


#: Kinds a profile can be attached to, and what it means on each.
#:
#: Events and chores are the two that answer "whose is this": an event carries
#: profiles through `event_categories` (a join, because events are
#: multi-profile), a chore through its single `category_id`. A list item
#: belongs to a *list* and a meal to a *date* — neither has an owner to set, so
#: a profile on one is refused rather than accepted and dropped.
PROFILED_KINDS = ("event", "chore")


@dataclass
class Decision:
    """One reviewer verdict, from the web screen or a diffed email reply."""
    code: str
    action: str                       # accept | reject | edit
    payload: Optional[dict] = None    # replaces the proposal, on edit


async def items_for(session: AsyncSession, batch: ImportBatch) -> list[DraftItem]:
    return list((await session.execute(
        select(DraftItem).where(DraftItem.batch_id == batch.id)
        .order_by(DraftItem.position, DraftItem.id)
    )).scalars())


def preselected(item: DraftItem) -> bool:
    """Whether the review screen ticks this by default. See `LOW_CONFIDENCE`."""
    return item.confidence >= LOW_CONFIDENCE


async def decide(session: AsyncSession, batch: ImportBatch,
                 decisions: Iterable[Decision]) -> list[DraftItem]:
    """
    Apply verdicts to a proposed batch.

    Unmentioned items are left `proposed` and simply do not commit, which is
    what makes an emailed reply work: a deleted line says nothing about itself,
    and "not mentioned" has to mean "not wanted" without the reply having to
    carry a rejection for it.
    """
    if batch.status not in ("proposed", "extracting"):
        raise ImportError_(
            f"This import is {batch.status} and cannot be reviewed again.")

    by_code = {item.code: item for item in await items_for(session, batch)}
    touched = []
    for decision in decisions:
        item = by_code.get((decision.code or "").strip().upper())
        if item is None:
            continue
        if decision.action == "reject":
            item.status = "rejected"
        elif decision.action == "edit":
            if decision.payload:
                merged = json.loads(item.payload)
                merged.update(decision.payload)
                # Checked here rather than at commit, while the reviewer is
                # still looking at the screen they chose it on. At commit it
                # would be one failed item among seventy-five successes, in a
                # list nobody re-reads.
                await _profile_named_in(session, batch.household_id, merged,
                                        kind=item.kind, code=item.code)
                item.payload = json.dumps(merged)
            item.status = "edited"
        elif decision.action == "accept":
            item.status = "accepted"
        touched.append(item)
    await session.flush()
    return touched


# ---- amending, in words -----------------------------------------------------

#: What an amendment may say about one already-proposed item.
#:
#: `code` is the join back to a real `DraftItem`, and the model is told to use
#: only codes it was shown. Anything it invents is dropped rather than created:
#: an amendment revises a proposal the household has already seen, and letting
#: one add items would turn "make E1 4pm" into an extraction the reviewer never
#: looked at.
AMENDMENT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "code": {"type": "string"},
                    "action": {"type": "string",
                               "enum": ["keep", "drop", "change"]},
                    "summary": {"type": ["string", "null"]},
                    "starts_at": {"type": ["string", "null"]},
                    "ends_at": {"type": ["string", "null"]},
                    "all_day": {"type": ["boolean", "null"]},
                    "rrule": {"type": ["string", "null"]},
                    "location": {"type": ["string", "null"]},
                    "notes": {"type": ["string", "null"]},
                    "assignee": {"type": ["string", "null"]},
                    "list_name": {"type": ["string", "null"]},
                },
            },
        }
    },
}

AMENDMENT_SYSTEM = """You are revising a list of proposals a person has already been shown. They have
replied in their own words asking for changes.

Return one entry for EVERY code you were given, and only codes you were given.

- keep    leave this item exactly as proposed
- drop    the person does not want this one
- change  the person wants it different; give the fields that change

Rules:
- Only fill fields you are changing. Leave the rest null and they keep their
  proposed values.
- starts_at / ends_at: ISO 8601 local wall-clock, "YYYY-MM-DDTHH:MM:SS".
- A person who mentions nothing about an item wants it kept. Silence is not a
  rejection here -- they are amending a list, not rewriting it.
- "drop the chore", "not the last one" and "only the first two" are all drops.
- Never invent an item. If they ask for something that is not in the list, do
  the best you can with what is there and ignore the rest."""

AMENDMENT_PROMPT = """Today is {today}. The household timezone is {timezone}.

This is what they were shown:
{proposal}

This is what they said:
{instruction}"""


async def amend(session: AsyncSession, batch: ImportBatch,
                instruction: str) -> list[DraftItem]:
    """
    Apply a plain-English revision to a proposed batch.

    The chat channels do not get the emailed round trip. Nobody retypes
    `[E1] Soccer practice — Tue 3 Sep, 15:30` into a phone keyboard to move it
    an hour; they write "make the first one 4pm and drop the chore". So the
    instruction goes back to the model **with the current drafts as context**,
    and what comes back is a verdict per code rather than a fresh extraction.

    That framing is the safety property, not a convenience. `AMENDMENT_SCHEMA`
    is keyed by code and every code is matched against a real `DraftItem`
    before it is applied, so the worst a confused amendment can do is edit or
    drop something already on the screen. It cannot add.

    Leaves the batch `proposed` -- amending is not approving, and the household
    still has to confirm. Returns the items it touched.
    """
    if batch.status != "proposed":
        raise ImportError_(
            f"This import is {batch.status} and cannot be amended.")

    items = await items_for(session, batch)
    live = [i for i in items if i.status not in ("rejected", "committed")]
    if not live:
        raise ImportError_("There is nothing left in this import to change.")

    household = await session.get(Household, batch.household_id)
    timezone = (household.timezone if household else None) or "UTC"

    bound = await llm_service.resolve(session, household_id=batch.household_id,
                                      task=LLMTask.MAGIC_IMPORT)
    if bound is None:
        raise ImportError_("No model is set up for Magic Import.")

    # Rendered the same way the household saw it, deliberately: the model is
    # being asked to resolve "the first one" and "the soccer thing" against the
    # exact text on their screen, and a different rendering here would be a
    # different list from the one they are talking about.
    from . import inbound_mail
    proposal = "\n".join(f"[{i.code}] {inbound_mail.describe(i)}" for i in live)

    completion = await llm_service.run(
        session, household_id=batch.household_id, task=LLMTask.MAGIC_IMPORT,
        system=AMENDMENT_SYSTEM,
        prompt=AMENDMENT_PROMPT.format(
            today=_now().date().isoformat(), timezone=timezone,
            proposal=proposal, instruction=instruction.strip()[:10_000]),
        schema=AMENDMENT_SCHEMA)

    known = {i.code for i in live}
    decisions: list[Decision] = []
    for raw in (json.loads(completion.text).get("items") or []):
        if not isinstance(raw, dict):
            continue
        code = str(raw.get("code") or "").strip().upper()
        if code not in known:
            continue                      # invented, or already dealt with
        action = str(raw.get("action") or "keep").strip().lower()
        if action == "drop":
            decisions.append(Decision(code=code, action="reject"))
        elif action == "change":
            # Only the keys it actually set. `decide` merges onto the existing
            # payload, so a null here has to mean "unchanged" rather than
            # "clear it" -- the model is told to leave untouched fields null,
            # and honouring those literally would blank a summary to move a
            # start time.
            payload = {k: v for k, v in raw.items()
                       if k not in ("code", "action") and v is not None}
            if payload:
                decisions.append(Decision(code=code, action="edit",
                                          payload=payload))
            else:
                decisions.append(Decision(code=code, action="accept"))
        else:
            decisions.append(Decision(code=code, action="accept"))

    return await decide(session, batch, decisions)


# ---- committing -------------------------------------------------------------

async def commit(session: AsyncSession, batch: ImportBatch) -> dict[str, int]:
    """
    Write every accepted or edited item into its real table.

    Per item, never all-or-nothing: one unresolvable chore must not cost the
    household the twelve events beside it. Failures are recorded on the item
    with a sentence the reviewer can act on.
    """
    if batch.status == "committed":
        raise ImportError_("This import has already been added.")
    if batch.status == "undone":
        raise ImportError_("This import was undone and cannot be re-added.")

    household = await session.get(Household, batch.household_id)
    committed = failed = 0

    for item in await items_for(session, batch):
        if item.status not in ("accepted", "edited"):
            continue
        try:
            target, row_id = await _commit_one(session, batch, item, household)
            item.committed_type, item.committed_id = target, row_id
            item.status, item.error = "committed", None
            committed += 1
        except ImportError_ as exc:
            item.status, item.error = "failed", str(exc)[:500]
            failed += 1

    batch.status = "committed"
    batch.committed_at = _now()
    # Spent on commit: the proposal has been answered, so the reply address
    # must stop being an authority over this household.
    batch.reply_token = None
    await session.flush()
    return {"committed": committed, "failed": failed}


async def _commit_one(session: AsyncSession, batch: ImportBatch,
                      item: DraftItem, household: Optional[Household]
                      ) -> tuple[str, int]:
    payload = json.loads(item.payload)
    handler = {
        "event": _commit_event,
        "chore": _commit_chore,
        "list_item": _commit_list_item,
        "meal": _commit_meal,
    }[item.kind]
    return await handler(session, batch, payload, household)


def _zone_of(household) -> dt.tzinfo:
    return calendar_service.zone_for(
        household.timezone if household is not None else None)


def _local_ts(value, field: str, zone: dt.tzinfo) -> Optional[dt.datetime]:
    """
    A timestamp a model produced, read as the household's wall clock.

    `calendar_service.parse_ts` reads a naive timestamp as **UTC**. That is
    right for the device contract -- the frame sends `Z`-suffixed instants --
    and wrong for everything a model writes, because `SYSTEM_PROMPT` asks for
    "ISO 8601 local wall-clock" on purpose: a flyer says "8:30am", not
    "12:30Z", and the model has no business guessing an offset.

    Stamping that as UTC moved every imported event by the household's offset.
    Found live on 2026-08-25: an 8:30am climbing session landed at 4:30am, which
    is exactly UTC-4. All-day items were worse -- a bare `T00:00:00` became
    midnight UTC, which is 8pm the *previous day* in New York, so the date
    itself was wrong.

    An explicit offset is honoured; only naive values get the household's zone.
    """
    if value in (None, ""):
        return None
    raw = str(value).strip()
    if raw.endswith(("Z", "z")):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(raw)
    except ValueError:
        raise ImportError_(f"`{field}` is not a timestamp: {value!r}")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=zone)
    return parsed.astimezone(dt.timezone.utc)


def _when(payload: dict, field: str = "starts_at", *,
          zone: Optional[dt.tzinfo] = None) -> dt.datetime:
    parsed = _local_ts(payload.get(field), field,
                       zone or dt.timezone.utc)
    if parsed is None:
        raise ImportError_(f"No usable date was read for {payload.get('summary')!r}.")
    return parsed


async def _profile_named_in(session: AsyncSession, household_id: int,
                            payload: dict, *, kind: str,
                            code: str = "") -> Optional[Category]:
    """
    The profile a reviewer put this item on, or None if they left it alone.

    `category_id` in the payload is the reviewer's answer to "whose is this",
    and it is deliberately a different thing from `assignee`, which is the
    *model's* reading of a name printed on the document. They disagree often
    and the person wins — see `_commit_chore`.

    Absent is the ordinary case and means None, not an error: a document with
    nothing personal in it commits exactly as it did before this existed.
    """
    raw = payload.get("category_id")
    if raw is None or raw == "":
        return None

    where = f" on {code}" if code else ""
    if kind not in PROFILED_KINDS:
        raise UnknownProfile(
            f"A {kind.replace('_', ' ')}{where} cannot belong to a profile. "
            f"Only events and chores can.")
    try:
        wanted = int(raw)
    except (TypeError, ValueError):
        raise UnknownProfile(f"{raw!r}{where} is not a profile id.")

    row = await session.get(Category, wanted)
    if row is None or row.household_id != household_id:
        # Same answer for "no such row" and "somebody else's row", on purpose:
        # distinguishing them tells an outsider which ids exist.
        raise UnknownProfile(f"No such profile{where}: {wanted}.")
    return row


async def _commit_event(session, batch, payload, household) -> tuple[str, int]:
    zone = _zone_of(household)
    starts = _when(payload, zone=zone)
    ends = _local_ts(payload.get("ends_at"), "ends_at", zone)
    event = CalendarEvent(
        household_id=batch.household_id,
        uid=calendar_service.new_uid(),
        summary=payload["summary"][:512],
        description=payload.get("notes"),
        location=payload.get("location"),
        starts_at=starts,
        ends_at=ends,
        all_day=bool(payload.get("all_day")),
        timezone=household.timezone if household else None,
        rrule=calendar_service.rrule_text(payload.get("rrule")),
        status="approved",
    )
    session.add(event)
    await session.flush()

    # Events reached their real table with no profile at all until this: the
    # join was simply never written, so an imported school calendar belonged to
    # nobody and could not be filtered to the child it was for. Seventy-two
    # events off one flyer had to be reassigned by hand to find that out.
    profile = await _profile_named_in(session, batch.household_id, payload,
                                      kind="event")
    if profile is not None:
        session.add(EventCategory(event_id=event.id, category_id=profile.id))
        await session.flush()
    return "calendar_event", event.id


async def _commit_chore(session, batch, payload, household) -> tuple[str, int]:
    # A profile the reviewer picked wins over a name the model read off the
    # page. Both are guesses about the same question and only one of them was
    # made by somebody who knows the household.
    category = await _profile_named_in(session, batch.household_id, payload,
                                       kind="chore")
    if category is None:
        category = await _resolve_person(session, batch.household_id,
                                         payload.get("assignee"))
    # None is Up For Grabs, not an error — see `_resolve_person`.
    starts = _local_ts(payload.get("starts_at"), "starts_at", _zone_of(household))
    rrule = calendar_service.rrule_text(payload.get("rrule"))
    chore = Chore(
        household_id=batch.household_id,
        category_id=category.id if category else None,
        summary=payload["summary"][:512],
        description=payload.get("notes"),
        kind="allday" if starts else "anytime",
        start=starts,
        recurring=bool(rrule),
        recurrence_set=rrule,
        status="pending",
        # Say it in the column too (#180). `_resolve_person` returning None is
        # the whole point of #158 — a flyer that names nobody still imports —
        # but this constructs the row directly, so it never reached the
        # reconciliation in `chores.apply_fields` that keeps the flag and the
        # category agreeing. The chore went out as `up_for_grabs: false` with a
        # null category: owned by nobody and filed under nothing, so the client
        # parsed it and rendered it in no column at all. Two real chores off a
        # school flyer were invisible on the frame this way.
        up_for_grabs=category is None,
    )
    session.add(chore)
    await session.flush()
    # The second invariant this constructor has to restate by hand, for the same
    # reason as `up_for_grabs` above: it never goes through `chores.create`,
    # which sets these from the row's own id after the flush. `create` says why
    # it is not cosmetic — the client's serialiser drops a chore with nulls
    # here, and one bad row fails the whole list, so the frame answers "Chores
    # could not be loaded!" rather than skipping it. Invisible while these rows
    # were also unflagged; the moment #180 made them renderable, they took the
    # Tasks screen down with them.
    chore.group = chore.group or str(chore.id)
    chore.series = chore.series or str(chore.id)
    return "chore", chore.id


async def _resolve_person(session: AsyncSession, household_id: int,
                          name: Optional[str]) -> Optional[Category]:
    """
    Turn a name off a flyer into a profile — or leave the chore Up For Grabs.

    **None is an answer, not a failure (#158).** This used to refuse when a
    flyer named nobody and the household had more than one profile, on the
    grounds that `chores.category_id` was NOT NULL so there was no legal way to
    record "we do not know". That constraint is gone: null *is* the unowned
    state, the device already renders an unresolved category as Up For Grabs,
    and `db.py::_relax_chore_category` exists solely to have dropped the NOT
    NULL. Refusing outlived its reason, and cost a real import four chores.

    A name we cannot match still fails, and that is the case the original
    reasoning was actually about — a chore silently assigned to the wrong child
    is worse than one that did not import. Quietly dropping a name the flyer
    *did* give is the same mistake in a different direction, so it stays loud.
    """
    wanted = (name or "").strip()
    people = list((await session.execute(
        select(Category).where(Category.household_id == household_id)
        .order_by(Category.id)
    )).scalars())

    if not wanted:
        # One profile is not ambiguous, so it keeps its owner. Otherwise
        # nobody has taken this yet, which is exactly Up For Grabs — including
        # for a household with no profiles at all, where a chore is now
        # importable rather than blocked on making one.
        return people[0] if len(people) == 1 else None

    for person in people:
        if (person.label or "").strip().lower() == wanted.lower():
            return person
    raise ImportError_(f"No profile called {name!r}. Assign this one by hand.")


async def _commit_list_item(session, batch, payload, household) -> tuple[str, int]:
    target = await _resolve_list(session, batch.household_id,
                                 payload.get("list_name"))
    position = (await session.execute(
        select(ListItem.position).where(ListItem.list_id == target.id)
        .order_by(ListItem.position.desc()).limit(1)
    )).scalar()
    row = ListItem(list_id=target.id, label=payload["summary"][:512],
                   status="pending", position=(position or 0) + 1)
    session.add(row)
    await session.flush()
    return "list_item", row.id


async def _resolve_list(session: AsyncSession, household_id: int,
                        name: Optional[str]) -> ListModel:
    """
    Named list, else the default grocery list, else refuse.

    Deliberately does not create a list. Importing a document should not invent
    durable structure the household then has to tidy up — the failure is
    recoverable in one click, an unwanted list is not.
    """
    lists = list((await session.execute(
        select(ListModel).where(ListModel.household_id == household_id)
        .order_by(ListModel.position, ListModel.id)
    )).scalars())
    if not lists:
        raise ImportError_("This household has no lists to add to.")

    wanted = (name or "").strip().lower()
    if wanted:
        for candidate in lists:
            if (candidate.label or "").strip().lower() == wanted:
                return candidate
    for candidate in lists:
        if candidate.default_grocery_list:
            return candidate
    if name:
        raise ImportError_(f"No list called {name!r}, and no default list.")
    return lists[0]


async def _commit_meal(session, batch, payload, household) -> tuple[str, int]:
    when = _when(payload, zone=_zone_of(household))
    sitting = Sitting(
        household_id=batch.household_id,
        summary=payload["summary"][:512],
        note=payload.get("notes"),
        date=when,
        rrule=calendar_service.rrule_text(payload.get("rrule")),
        recurring=bool(payload.get("rrule")),
        draft=False,
    )
    session.add(sitting)
    await session.flush()
    return "sitting", sitting.id


# ---- undo -------------------------------------------------------------------

TABLES = {"calendar_event": CalendarEvent, "chore": Chore,
          "list_item": ListItem, "sitting": Sitting}


async def undo(session: AsyncSession, batch: ImportBatch) -> int:
    """
    Remove everything this batch created.

    Only rows it created, addressed by the ids it recorded — never "everything
    that looks like it came from here". A row the household has since edited is
    still deleted, because they asked for the import to be undone and a partial
    undo is harder to reason about than a complete one.
    """
    if batch.status != "committed":
        raise ImportError_("Only a committed import can be undone.")

    removed = 0
    for item in await items_for(session, batch):
        if item.status != "committed" or not item.committed_id:
            continue
        model = TABLES.get(item.committed_type or "")
        if model is None:
            continue
        row = await session.get(model, item.committed_id)
        if row is not None and getattr(row, "household_id", batch.household_id) \
                == batch.household_id:
            if isinstance(row, CalendarEvent):
                # The join rows have to go first, exactly as `webapi/calendar.py`
                # `_drop` does it. Nothing here created one until profiles could
                # be chosen, so undo got away with deleting the event alone; now
                # that an import can file an event under somebody, undoing it
                # without this leaves a link pointing at a row that is gone.
                for link in (await session.execute(
                    select(EventCategory)
                    .where(EventCategory.event_id == row.id)
                )).scalars().all():
                    await session.delete(link)
                await session.flush()
            await session.delete(row)
            removed += 1
        item.status = "rejected"
        item.committed_type = item.committed_id = None

    batch.status = "undone"
    batch.undone_at = _now()
    await session.flush()
    return removed
