"""
`/api/v1/llm_*` — what models are on offer, and which one runs which feature.

Two endpoints do the whole Settings screen:

* `GET /llm_settings` — every provider (available or not, with the reason), the
  models each is serving, and the current binding per task. One call, because
  the screen cannot render any part of itself without all of it: a dropdown of
  models is meaningless without knowing which are selectable for that task.
* `PUT /llm_settings/{task}` — bind a task to a model, or `DELETE` to turn the
  feature off.

Linking a *credentialled* provider is `webapi/llm_accounts.py` (#127). It is a
separate module because it is a separate kind of operation — one writes a
secret, these two write a preference — and because the reason a screen can
render at all without it still holds: the local provider needs no key, so
Settings worked before any of that existed.
"""
from __future__ import annotations

import datetime as dt
from typing import Optional

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import get_session
from ..llm.base import LLMTask, task_from
from ..models import _now
from ..services import llm as llm_service
from ..services import llm_usage as usage_service
from ..webauth import (CAP_MANAGE_HOUSEHOLD, WebError, WebPrincipal,
                       current_household, requires)

router = APIRouter(prefix="/api/v1", tags=["models"])


class ModelOut(BaseModel):
    id: str
    label: str
    vision: bool
    tools: bool
    context: Optional[int] = None
    size: Optional[int] = None


class LLMProviderOut(BaseModel):
    """
    Named for its domain, not just its role. `webapi/calendar_accounts.py`
    already has a `ProviderOut`, and two classes sharing a name make Pydantic
    module-qualify *both* generated component names — so the collision renames
    the other one's TypeScript type too, silently, in a file nobody edited.
    """
    provider: str
    label: str
    available: bool
    #: Why not, when `available` is false. Rendered as the tooltip on a greyed
    #: out option — see `webapi/calendar_accounts.list_providers`, same idea.
    unavailable_reason: Optional[str] = None
    #: Designed, not built (#128/#129/#130). The UI shows these so the roadmap
    #: is visible in the product rather than only in the tracker.
    planned: bool = False
    requires_credential: bool = True
    linked: bool = False
    status: Optional[str] = None
    #: What `DELETE /llm_accounts/{id}` needs. Null when nothing is linked. The
    #: key itself is never here, redacted or otherwise (#127).
    account_id: Optional[int] = None
    #: Why the provider last refused us — set alongside a `needs_link` status.
    last_error: Optional[str] = None
    #: Why *this request* could not list models. Distinct from `last_error`:
    #: that one is a stored fact about the account, this one is about now.
    error: Optional[str] = None
    models: list[ModelOut] = Field(default_factory=list)


class TaskOut(BaseModel):
    task: str
    label: str
    description: str
    #: The dropdown for this task must offer only models with `vision` when
    #: true. Sent rather than hard-coded in the client so the rule lives in one
    #: place — `LLMTask.needs_vision`.
    needs_vision: bool
    provider: Optional[str] = None
    model: Optional[str] = None
    enabled: bool = False


class LLMSettingsOut(BaseModel):
    providers: list[LLMProviderOut]
    tasks: list[TaskOut]
    #: False means no credential can be stored, so #127's providers stay
    #: unusable no matter what is typed. Surfaced for the same reason
    #: `credentials_encrypted` is on the calendar equivalent.
    credentials_encrypted: bool


class BindRequest(BaseModel):
    provider: str = Field(min_length=1, max_length=32)
    model: str = Field(min_length=1, max_length=160)


@router.get("/llm_settings", response_model=LLMSettingsOut)
async def get_settings(
    principal: WebPrincipal = Depends(current_household),
    session: AsyncSession = Depends(get_session),
) -> dict:
    from ..crypto import configured as crypto_configured

    bindings = await llm_service.list_bindings(
        session, household_id=principal.household_id)
    return {
        "providers": await llm_service.offerings(
            session, household_id=principal.household_id),
        "tasks": [llm_service.task_json(task, bindings.get(task.value))
                  for task in LLMTask],
        "credentials_encrypted": crypto_configured(),
    }


class UsageBucketOut(BaseModel):
    calls: int
    input_tokens: int
    output_tokens: int
    seconds: float
    failed: int


class UsageDayOut(UsageBucketOut):
    day: str


class UsageTaskOut(UsageBucketOut):
    task: str


class UsageModelOut(UsageBucketOut):
    provider: str
    model: str
    #: Estimated USD. **Null means unpriced**, not free — the difference
    #: matters, and the page says so rather than showing a confident zero.
    cost: Optional[float] = None


class UsageTotalOut(UsageBucketOut):
    cost: Optional[float] = None
    unpriced_models: list[str] = Field(default_factory=list)


class UsageOut(BaseModel):
    since: str
    #: When the prices behind `cost` were last checked, and where they came
    #: from. Shown so an old figure can say it is old rather than be trusted.
    rates_as_of: Optional[str] = None
    rates_source: Optional[str] = None
    days: list[UsageDayOut]
    tasks: list[UsageTaskOut]
    models: list[UsageModelOut]
    total: UsageTotalOut


@router.get("/llm_usage", response_model=UsageOut)
async def usage(
    days: int = Query(default=30, ge=1, le=365),
    # Any member may look. What it costs the household is not a secret from the
    # household, and hiding it behind the manage capability would mean the
    # person who notices a bill is the one who cannot see it.
    principal: WebPrincipal = Depends(current_household),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """What the models have been used for lately, and what it likely cost."""
    since = _now() - dt.timedelta(days=days)
    return await usage_service.summary(
        session, household_id=principal.household_id, since=since)


@router.put("/llm_settings/{task}", response_model=TaskOut)
async def bind(
    task: str,
    body: BindRequest,
    # Which model the household's data is sent to is a household-level decision,
    # not a personal one: it governs where a photo of somebody's kitchen goes.
    principal: WebPrincipal = Depends(requires(CAP_MANAGE_HOUSEHOLD)),
    session: AsyncSession = Depends(get_session),
) -> dict:
    parsed = _task(task)
    try:
        row = await llm_service.set_binding(
            session, household_id=principal.household_id, task=parsed,
            provider=body.provider, model=body.model)
    except llm_service.LLMConfigError as exc:
        raise WebError(422, str(exc), code="cannot_bind")
    await session.commit()
    return llm_service.task_json(parsed, row)


@router.delete("/llm_settings/{task}", response_model=TaskOut)
async def unbind(
    task: str,
    principal: WebPrincipal = Depends(requires(CAP_MANAGE_HOUSEHOLD)),
    session: AsyncSession = Depends(get_session),
) -> dict:
    parsed = _task(task)
    await llm_service.clear_binding(
        session, household_id=principal.household_id, task=parsed)
    await session.commit()
    return llm_service.task_json(parsed, None)


def _task(value: str) -> LLMTask:
    parsed = task_from(value)
    if parsed is None:
        known = ", ".join(t.value for t in LLMTask)
        raise WebError(404, f"No such task: {value!r}. Known tasks: {known}.")
    return parsed
