"""
`/api/v1/imports` — Magic Import over HTTP (#14).

The upload half of the feature. Email submission and the emailed proposal are
#138; this deliberately shares the whole state machine with it, so that issue is
a transport rather than a second implementation.

Six endpoints, matching the states in `services/magic_import.py`:

    POST   /imports                  submit a document -> proposals
    GET    /imports                  recent batches, newest first
    GET    /imports/{id}             one batch with its items
    POST   /imports/{id}/decisions   accept / edit / reject, per item
    POST   /imports/{id}/commit      write the accepted ones
    POST   /imports/{id}/undo        remove what a commit created

`decisions` is separate from `commit` on purpose. The web screen could send
both together, but an emailed reply arrives as decisions with no commit, and a
reviewer may work through a long list across two sittings. Folding them into one
call would make the email path a special case of a thing it is not.
"""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, File, Form, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import get_session
from ..jsonapi import iso
from ..models import ImportBatch
from ..services import magic_import
from ..webauth import (CAP_WRITE, WebError, WebPrincipal, current_household,
                       requires)

router = APIRouter(prefix="/api/v1", tags=["magic import"])

#: A phone photo of a school newsletter, with room to spare. Large enough that
#: nobody has to think about it, small enough that an accidental video upload
#: is refused rather than sent to a model at 30 frames a second.
MAX_BYTES = 12 * 1024 * 1024

ACCEPTED = ("image/", "application/pdf", "text/",
            # An `.ics` routinely arrives as octet-stream from a mail client,
            # and refusing it would reject the most ordinary way an invite
            # reaches anybody. `magic_import.is_calendar` checks the name too.
            "application/ics", "application/octet-stream")


class DraftItemOut(BaseModel):
    id: int
    code: str
    kind: str
    status: str
    confidence: float
    #: Whether the review screen ticks this by default. Sent rather than derived
    #: in the client so the threshold lives in one place.
    preselected: bool
    payload: dict
    source_quote: Optional[str] = None
    error: Optional[str] = None
    committed_type: Optional[str] = None
    committed_id: Optional[int] = None


class BatchOut(BaseModel):
    id: int
    source: str
    status: str
    error: Optional[str] = None
    original_filename: Optional[str] = None
    model_provider: Optional[str] = None
    model_name: Optional[str] = None
    created_at: Optional[str] = None
    committed_at: Optional[str] = None
    items: list[DraftItemOut] = Field(default_factory=list)


class BatchesOut(BaseModel):
    batches: list[BatchOut]


class DecisionIn(BaseModel):
    code: str = Field(min_length=1, max_length=8)
    #: accept | edit | reject
    action: str = Field(pattern="^(accept|edit|reject)$")
    #: Only the fields being changed, on edit. Merged over the proposal, so a
    #: client correcting a time does not have to echo the location back.
    #:
    #: `category_id` is the one field here that is not the model's own: it is
    #: the reviewer answering "whose is this", and on an event or a chore it
    #: decides the profile the committed row is filed under. Null or absent
    #: leaves it as it was — unowned for an event, and whatever the document
    #: named for a chore.
    payload: Optional[dict] = None


class DecisionsIn(BaseModel):
    decisions: list[DecisionIn]


class CommittedOut(BaseModel):
    batch: BatchOut
    committed: int
    failed: int


class UndoneOut(BaseModel):
    batch: BatchOut
    removed: int


def _item_json(item) -> dict:
    import json
    return {
        "id": item.id, "code": item.code, "kind": item.kind,
        "status": item.status, "confidence": item.confidence,
        "preselected": magic_import.preselected(item),
        "payload": json.loads(item.payload),
        "source_quote": item.source_quote, "error": item.error,
        "committed_type": item.committed_type, "committed_id": item.committed_id,
    }


async def _batch_json(session: AsyncSession, batch: ImportBatch) -> dict:
    items = await magic_import.items_for(session, batch)
    return {
        "id": batch.id, "source": batch.source, "status": batch.status,
        "error": batch.error, "original_filename": batch.original_filename,
        "model_provider": batch.model_provider, "model_name": batch.model_name,
        "created_at": iso(batch.created_at),
        "committed_at": iso(batch.committed_at),
        "items": [_item_json(i) for i in items],
    }


async def _owned(batch_id: int, principal: WebPrincipal,
                 session: AsyncSession) -> ImportBatch:
    """Another household's import is a 404, never a 403 — same rule as everywhere."""
    batch = await session.get(ImportBatch, batch_id)
    if batch is None or batch.household_id != principal.household_id:
        raise WebError(404, f"No such import: {batch_id}.")
    return batch


# ---- submitting -------------------------------------------------------------

@router.post("/imports", status_code=201, response_model=BatchOut)
async def submit(
    file: UploadFile = File(...),
    source: str = Form("upload"),
    principal: WebPrincipal = Depends(requires(CAP_WRITE)),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """
    Submit a document and get proposals back.

    Runs the model inline rather than queueing. Extraction is 15-60 seconds on a
    local model, which is a long request but a simple one, and the alternative —
    a job table and polling — is machinery this does not need yet. The batch row
    exists before the model runs, so even a request the client abandons leaves a
    visible batch rather than nothing.
    """
    blob = await file.read()
    if not blob:
        raise WebError(422, "That file is empty.", code="empty_file")
    if len(blob) > MAX_BYTES:
        raise WebError(
            413, f"That file is {len(blob) // 1024 // 1024} MB; the limit is "
                 f"{MAX_BYTES // 1024 // 1024} MB.", code="too_large")

    media_type = (file.content_type or "").lower()
    if (media_type.startswith("application/octet-stream")
            and not magic_import.is_calendar(media_type, file.filename)):
        raise WebError(
            422, "Cannot tell what that file is. Send a photo, a PDF, a "
                 "calendar (.ics) or plain text.",
            code="unsupported_media_type")
    if not any(media_type.startswith(prefix) for prefix in ACCEPTED):
        raise WebError(
            422, f"Cannot read {media_type or 'that file'}. Send a photo, a PDF "
                 f"or plain text.", code="unsupported_media_type")

    batch = await magic_import.extract(
        session, household_id=principal.household_id, blob=blob,
        media_type=media_type, filename=file.filename,
        source="email" if source == "email" else "upload",
        submitted_by=principal.subject)
    await session.commit()

    # A failed extraction is a 200 with a failed batch, not an error response:
    # the batch is a real thing the user can look at, retry from and delete, and
    # a 4xx would leave the client with nothing to point at.
    return await _batch_json(session, batch)


class LinkIn(BaseModel):
    url: str = Field(min_length=4, max_length=2048)


@router.post("/imports/link", status_code=201, response_model=BatchOut)
async def submit_link(
    body: LinkIn,
    principal: WebPrincipal = Depends(requires(CAP_WRITE)),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """
    Import what is behind a link — a school calendar page, or an `.ics`.

    The fetch happens **here**, not in the browser, which is the whole reason
    the service refuses anything that resolves onto this network: the server can
    reach the LAN and the person sending a link may only be on the allowlist
    (#162).
    """
    try:
        batch = await magic_import.extract_link(
            session, household_id=principal.household_id, url=body.url,
            submitted_by=principal.subject)
    except magic_import.ImportError_ as exc:
        raise WebError(422, str(exc), field="url")
    await session.commit()
    return await _batch_json(session, batch)


# ---- reading ----------------------------------------------------------------

@router.get("/imports", response_model=BatchesOut)
async def list_imports(
    limit: int = 20,
    principal: WebPrincipal = Depends(current_household),
    session: AsyncSession = Depends(get_session),
) -> dict:
    rows = list((await session.execute(
        select(ImportBatch)
        .where(ImportBatch.household_id == principal.household_id)
        .order_by(ImportBatch.id.desc())
        .limit(max(1, min(limit, 100)))
    )).scalars())
    return {"batches": [await _batch_json(session, b) for b in rows]}


@router.get("/imports/{batch_id}", response_model=BatchOut)
async def get_import(
    batch_id: int,
    principal: WebPrincipal = Depends(current_household),
    session: AsyncSession = Depends(get_session),
) -> dict:
    return await _batch_json(session, await _owned(batch_id, principal, session))


# ---- reviewing --------------------------------------------------------------

@router.post("/imports/{batch_id}/decisions", response_model=BatchOut)
async def decide(
    batch_id: int,
    body: DecisionsIn,
    principal: WebPrincipal = Depends(requires(CAP_WRITE)),
    session: AsyncSession = Depends(get_session),
) -> dict:
    batch = await _owned(batch_id, principal, session)
    try:
        await magic_import.decide(session, batch, [
            magic_import.Decision(code=d.code, action=d.action, payload=d.payload)
            for d in body.decisions])
    except magic_import.UnknownProfile as exc:
        # Before the general case, and a different status: the batch is fine
        # and still reviewable, one field of one decision is not.
        raise WebError(422, str(exc), field="category_id",
                       code="unknown_profile")
    except magic_import.ImportError_ as exc:
        raise WebError(409, str(exc), code="not_reviewable")
    await session.commit()
    return await _batch_json(session, batch)


@router.post("/imports/{batch_id}/commit", response_model=CommittedOut)
async def commit(
    batch_id: int,
    principal: WebPrincipal = Depends(requires(CAP_WRITE)),
    session: AsyncSession = Depends(get_session),
) -> dict:
    batch = await _owned(batch_id, principal, session)
    try:
        result = await magic_import.commit(session, batch)
    except magic_import.ImportError_ as exc:
        raise WebError(409, str(exc), code="not_committable")
    await session.commit()
    return {"batch": await _batch_json(session, batch), **result}


@router.post("/imports/{batch_id}/undo", response_model=UndoneOut)
async def undo(
    batch_id: int,
    principal: WebPrincipal = Depends(requires(CAP_WRITE)),
    session: AsyncSession = Depends(get_session),
) -> dict:
    batch = await _owned(batch_id, principal, session)
    try:
        removed = await magic_import.undo(session, batch)
    except magic_import.ImportError_ as exc:
        raise WebError(409, str(exc), code="not_undoable")
    await session.commit()
    return {"batch": await _batch_json(session, batch), "removed": removed}
