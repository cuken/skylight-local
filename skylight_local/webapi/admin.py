"""
The two health signals nothing has ever been able to read (#68).

**Status reports** are written on every device poll — disk, RAM, uptime, app and
watchdog versions — and until now went into the table and stayed there. They are
the only telemetry the frame emits, and for a device screwed to a wall that is
the difference between "it looks fine" and knowing.

**The refresh transport** has died silently twice, and both times the only
symptom was a panel quietly showing stale data (#65). `refresh.describe()` has
carried `last_success` for a while; nothing exposed it. Reading it is what turns
"the lists look stale" into "nothing has been delivered since Tuesday" — the
question that took most of a session to answer by hand when #67 turned out to be
#104.
"""
from __future__ import annotations

import json
from typing import Any, Optional

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import refresh
from ..db import get_session
from ..jsonapi import iso
from ..models import Frame, StatusReport
from ..webauth import (CAP_MANAGE_HOUSEHOLD, WebError, WebPrincipal,
                       current_household, requires)

router = APIRouter(prefix="/api/v1", tags=["admin"])


class StatusReportOut(BaseModel):
    id: int
    frame_id: Optional[int]
    serial_number: Optional[str]
    created_at: Optional[str]
    #: The device's own payload, passed through. An open map on purpose: it is
    #: the client's shape, not ours, and naming its keys here would drop
    #: whatever a firmware update starts sending.
    payload: dict[str, Any]


class StatusReportsOut(BaseModel):
    reports: list[StatusReportOut]
    #: Null on the last page. Telemetry grows on every poll, so this paginates.
    next_cursor: Optional[int]


class RefreshHealthOut(BaseModel):
    transport: str
    mqtt_host: Optional[str]
    #: The field this endpoint exists for. A `last_success` that has aged past a
    #: few hours means the panel is showing stale data and nobody has noticed.
    last_success: Optional[str]
    last_failure_at: Optional[str]
    last_failure: Optional[str]
    configured: bool
    command: Optional[str]
    debounce_seconds: float


class RefreshRunOut(RefreshHealthOut):
    #: False when no transport is configured, in which case nothing was sent
    #: and the rest of this is the reason.
    delivered: bool


def _report_json(row: StatusReport) -> dict:
    try:
        payload = json.loads(row.payload)
    except (TypeError, ValueError):
        payload = {}
    if not isinstance(payload, dict):
        payload = {"value": payload}
    return {
        "id": row.id,
        "frame_id": row.frame_id,
        "serial_number": row.serial_number,
        "created_at": iso(row.created_at),
        "payload": payload,
    }


@router.get("/status_reports", response_model=StatusReportsOut)
async def status_reports(
    frame_id: Optional[int] = Query(default=None,
                                    description="Only this device's reports."),
    limit: int = Query(default=50, ge=1, le=200),
    cursor: Optional[int] = Query(default=None,
                                  description="Id to page back from; reports "
                                              "are newest first."),
    principal: WebPrincipal = Depends(current_household),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """
    Device telemetry, newest first.

    Scoped by resolving the frames of *this* household and filtering to them —
    `status_reports` has no `household_id` of its own, and a report can arrive
    with a null `frame_id` when the device reports by serial before it is bound.
    Those are deliberately excluded rather than shown to everybody.
    """
    frames = (await session.execute(
        select(Frame.id).where(Frame.household_id == principal.household_id)
    )).scalars().all()

    if frame_id is not None:
        if frame_id not in frames:
            raise WebError(404, f"No such device: {frame_id}.")
        frames = [frame_id]
    if not frames:
        return {"reports": [], "next_cursor": None}

    query = (select(StatusReport)
             .where(StatusReport.frame_id.in_(frames))
             .order_by(StatusReport.id.desc())
             .limit(limit + 1))
    if cursor is not None:
        query = query.where(StatusReport.id < cursor)

    rows = (await session.execute(query)).scalars().all()
    more = len(rows) > limit
    page = rows[:limit]
    return {
        "reports": [_report_json(r) for r in page],
        "next_cursor": page[-1].id if (page and more) else None,
    }


@router.get("/admin/refresh", response_model=RefreshHealthOut)
async def refresh_health(
    principal: WebPrincipal = Depends(current_household),
) -> dict:
    """Read-only: what the transport is, and when it last worked."""
    return refresh.describe()


@router.post("/admin/refresh", response_model=RefreshRunOut)
async def refresh_now(
    principal: WebPrincipal = Depends(requires(CAP_MANAGE_HOUSEHOLD)),
) -> dict:
    """
    Send a refresh immediately, bypassing the debounce, and report what happened.

    A diagnostic rather than something the app should need: every write already
    pushes. It exists so "is the transport alive?" can be answered by pressing a
    button instead of by reading container logs, which is how that question has
    had to be answered so far.
    """
    delivered = await refresh.refresh_now()
    return {**refresh.describe(), "delivered": delivered}
