"""
Which model runs a task, and running it.

Everything that needs a model goes through `run()`. That is the point of the
module: Magic Import (#14), shopping match (#131) and recipe import (#132) each
have a different binding and different tolerance for failure, but none of them
should contain its own copy of "look up the binding, decrypt the credential,
decide what a missing row means, translate a provider error".

## A missing binding is off, not broken

`resolve()` returns None rather than raising when a household has not chosen a
model. Callers are expected to degrade — recipe import falls back to JSON-LD
only, shopping match falls back to a search link — because every one of these
features has a working non-model path, and *that* is the default. A model makes
them better; its absence must not make them fail.

`NotBound` exists for the one caller that genuinely cannot degrade (a user
pressing "Import" on a photo, where there is nothing else to try) and wants a
sentence explaining what to turn on.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import crypto, llm
from ..config import settings
from ..llm.base import (Completion, Credential, LLMError, LLMModel, LLMTask,
                        ModelUnavailable, NeedsLink)
from ..models import LLMAccount, LLMBinding, LLMUsage, _now

log = logging.getLogger("skylight_local")


class LLMConfigError(RuntimeError):
    """A binding or account cannot be used, phrased for whoever fixes it."""


class NotBound(LLMConfigError):
    """No model is configured for this task. Callers that can degrade should."""


@dataclass
class Bound:
    """A resolved binding: everything `run()` needs and nothing it does not."""
    task: LLMTask
    provider_name: str
    model: str
    provider: object
    credential: Credential
    account: Optional[LLMAccount] = None


# ---- accounts ---------------------------------------------------------------

#: `LLMAccount.status`. Two values, because there are two states a stored
#: credential can be in and the difference drives whether anything retries.
STATUS_OK = "ok"
STATUS_NEEDS_LINK = "needs_link"


async def get_account(session: AsyncSession, *, household_id: int,
                      provider: str) -> Optional[LLMAccount]:
    return (await session.execute(
        select(LLMAccount).where(LLMAccount.household_id == household_id,
                                 LLMAccount.provider == provider)
    )).scalar_one_or_none()


async def list_accounts(session: AsyncSession, *,
                        household_id: int) -> list[LLMAccount]:
    return list((await session.execute(
        select(LLMAccount).where(LLMAccount.household_id == household_id)
        .order_by(LLMAccount.provider)
    )).scalars())


def credential_for(account: Optional[LLMAccount], provider_name: str) -> Credential:
    """
    Build the credential a provider call needs.

    Works with no account at all, which is what makes the local provider usable
    out of the box: with `SKYLIGHT_OLLAMA_URL` set and nothing in the database,
    this returns an empty credential and the provider falls back to the
    deployment default.
    """
    if account is None:
        return Credential()
    key = None
    if account.api_key:
        try:
            key = crypto.decrypt(account.api_key)
        except crypto.SecretUndecryptable as exc:
            # The key was rotated without keeping the old one, so the stored
            # credential is gone. Say which of the two failures this is —
            # "set the env var" and "re-link the provider" are different jobs.
            raise LLMConfigError(
                f"Stored credential for {provider_name} cannot be decrypted. "
                f"Re-link the provider in Settings.") from exc
    return Credential(api_key=key, base_url=account.base_url or None)


def _encrypted(api_key: Optional[str]) -> Optional[str]:
    """
    Ciphertext for a key, or a `LLMConfigError` naming the missing env var.

    Deliberately called *before* the key is validated upstream. `crypto.encrypt`
    would raise either way, but raising it late means the key has already been
    sent to a third party on behalf of a system that then cannot keep it — the
    user's only clean recovery from which is revoking the key and issuing
    another. Failing first costs nothing and asks for nothing back.
    """
    try:
        return crypto.encrypt(api_key)
    except crypto.SecretUnavailable as exc:
        # `crypto` phrases this one with the command that generates a key, so
        # it is passed through rather than reworded — it is the whole fix.
        raise LLMConfigError(str(exc)) from exc


async def link_account(session: AsyncSession, *, household_id: int,
                       provider: str, api_key: Optional[str] = None,
                       base_url: Optional[str] = None) -> LLMAccount:
    """
    Store a credential for a provider, having first proved it works.

    The proof is `list_models` — the cheapest call every provider has, and one
    that fails exactly the way a bad key fails. Checking at the point of entry
    rather than at first use is the difference between a typo being rejected
    while somebody is still looking at the field they typed it into, and it
    surfacing a week later as an empty draft queue behind a `needs_link`
    account, with nothing to connect the two.

    Re-linking an existing account is the recovery path for `needs_link`, so it
    is the same call: a successful validation clears the status and the error.
    """
    impl = llm.base.get(provider)
    if impl is None:
        raise LLMConfigError(f"No such model provider: {provider!r}.")
    problem = impl.configured()
    if problem is not None:
        # Covers a provider that is designed but not built as well as one the
        # deployment cannot use — a missing `SKYLIGHT_SECRET_KEY`, most often —
        # and `configured()` already says which.
        raise LLMConfigError(problem)

    label = getattr(impl, "label", provider)
    api_key = (api_key or "").strip() or None
    base_url = (base_url or "").strip().rstrip("/") or None

    if getattr(impl, "requires_credential", True) and not api_key:
        raise LLMConfigError(f"{label} needs an API key.")
    ciphertext = _encrypted(api_key)

    try:
        await impl.list_models(credential=Credential(api_key=api_key,
                                                     base_url=base_url))
    except NeedsLink as exc:
        raise LLMConfigError(f"{label} rejected that key: {exc}") from exc
    except LLMError as exc:
        # Reaching the provider and being refused by it are different problems
        # with different fixes, so they are not collapsed into "invalid key" —
        # telling somebody their key is bad when the gateway is down sends them
        # to reissue a key that was fine.
        raise LLMConfigError(
            f"Could not check that key with {label}: {why(exc)}") from exc

    row = await get_account(session, household_id=household_id,
                            provider=provider)
    if row is None:
        row = LLMAccount(household_id=household_id, provider=provider)
        session.add(row)
    row.api_key = ciphertext
    row.base_url = base_url
    row.status, row.last_error = STATUS_OK, None
    await session.flush()
    return row


async def unlink_account(session: AsyncSession, *,
                         account: LLMAccount) -> list[str]:
    """
    Forget a credential, and unbind whatever was pointing at it.

    Returns the tasks that were unbound, so the caller can say so. Leaving the
    bindings in place would break the features rather than turn them off: the
    row would still resolve, the call would still be made, and it would fail
    with `NeedsLink` every time somebody used a feature they never touched.
    Unbinding puts them back on the non-model path, which every one of them has.

    Unbound rather than disabled-in-place, because a disabled row that came back
    on its own after a later re-link would be a household silently resuming
    sending photos to a vendor. Re-picking the model is one dropdown, and it is
    a decision worth taking again.
    """
    rows = list((await session.execute(
        select(LLMBinding).where(LLMBinding.household_id == account.household_id,
                                 LLMBinding.provider == account.provider)
    )).scalars())
    for row in rows:
        await session.delete(row)
    await session.delete(account)
    await session.flush()
    return sorted(row.task for row in rows)


# ---- bindings ---------------------------------------------------------------

async def get_binding(session: AsyncSession, *, household_id: int,
                      task: LLMTask) -> Optional[LLMBinding]:
    return (await session.execute(
        select(LLMBinding).where(LLMBinding.household_id == household_id,
                                 LLMBinding.task == task.value)
    )).scalar_one_or_none()


async def list_bindings(session: AsyncSession, *,
                        household_id: int) -> dict[str, LLMBinding]:
    rows = (await session.execute(
        select(LLMBinding).where(LLMBinding.household_id == household_id)
    )).scalars()
    return {row.task: row for row in rows}


async def resolve(session: AsyncSession, *, household_id: int,
                  task: LLMTask) -> Optional[Bound]:
    """
    The binding for a task, ready to use — or None when there is nothing usable.

    None covers every "this household has not set it up" case: no row, the row
    disabled, an unknown provider name, a provider that is not configured. They
    are one outcome for the caller (degrade), so they are one return value here
    rather than four exceptions each call site has to learn.

    A *broken* configuration — a credential that will not decrypt — still
    raises, because that one is not a household choosing not to use the feature.
    """
    binding = await get_binding(session, household_id=household_id, task=task)
    if binding is None or not binding.enabled:
        return None

    provider = llm.base.get(binding.provider)
    if provider is None:
        log.warning("household %s bound %s to unknown provider %r",
                    household_id, task.value, binding.provider)
        return None
    if provider.configured() is not None:
        return None

    account = await get_account(session, household_id=household_id,
                                provider=binding.provider)
    if account is not None and account.status != STATUS_OK:
        return None
    # A hosted provider with no stored key is *unconfigured*, not broken. The
    # binding can outlive the account — unlinking removes both, but a row can
    # also be deleted out from under one — and without this the call is made
    # anyway and fails with `NeedsLink` at the point somebody used the feature.
    # None sends the caller down the fallback path it already has.
    if getattr(provider, "requires_credential", True) and (
            account is None or not account.api_key):
        return None

    return Bound(task=task, provider_name=binding.provider, model=binding.model,
                 provider=provider,
                 credential=credential_for(account, binding.provider),
                 account=account)


async def set_binding(session: AsyncSession, *, household_id: int, task: LLMTask,
                      provider: str, model: str) -> LLMBinding:
    """
    Point a task at a model, after checking the pairing makes sense.

    Validation is deliberately about *capability*, not existence: a model that
    cannot see images is rejected for Magic Import here, because that is a
    permanent property and the UI should never have offered it. Whether the
    model still exists is checked at use time instead — it can be deleted from
    the host an hour after this call, so a check here would prove nothing while
    implying it had.
    """
    impl = llm.base.get(provider)
    if impl is None:
        raise LLMConfigError(f"No such model provider: {provider!r}.")
    problem = impl.configured()
    if problem is not None:
        raise LLMConfigError(problem)

    model = (model or "").strip()
    if not model:
        raise LLMConfigError("Pick a model.")

    if task.needs_vision:
        account = await get_account(session, household_id=household_id,
                                    provider=provider)
        offered = await impl.list_models(
            credential=credential_for(account, provider))
        match = next((m for m in offered if m.id == model), None)
        if match is None:
            raise LLMConfigError(
                f"{provider} is not serving a model called {model!r}.")
        if not match.satisfies(task):
            raise LLMConfigError(
                f"{model} cannot read images, and {task.label} needs to. "
                f"Pick a model with vision support.")

    row = await get_binding(session, household_id=household_id, task=task)
    if row is None:
        row = LLMBinding(household_id=household_id, task=task.value,
                         provider=provider, model=model)
        session.add(row)
    else:
        row.provider, row.model, row.enabled = provider, model, True
    row.updated_at = _now()
    return row


async def clear_binding(session: AsyncSession, *, household_id: int,
                        task: LLMTask) -> bool:
    row = await get_binding(session, household_id=household_id, task=task)
    if row is None:
        return False
    await session.delete(row)
    return True


# ---- the dropdown -----------------------------------------------------------

async def offerings(session: AsyncSession, *, household_id: int) -> list[dict]:
    """
    Every provider, whether it is usable, and what it is serving.

    Unavailable providers are listed *with their reason* rather than omitted —
    the same call `webapi/calendar_accounts.list_providers` makes, for the same
    reason: a greyed-out Claude with "not built yet, see #129" is a better
    answer than Claude silently not existing.

    Listing models is best-effort per provider. The local host being down must
    not take the whole Settings screen with it, so a failure becomes an
    `error` on that provider's entry and the others still render.
    """
    out = []
    for name, provider in sorted(llm.base.REGISTRY.items()):
        problem = provider.configured()
        entry = {
            "provider": name,
            "label": getattr(provider, "label", name),
            "available": problem is None,
            "unavailable_reason": problem,
            "planned": bool(getattr(provider, "planned", False)),
            "requires_credential": bool(getattr(provider, "requires_credential", True)),
            "linked": False,
            #: The id `DELETE /llm_accounts/{id}` needs. No part of the
            #: credential itself appears here, in any form — see `LLMAccount`.
            "account_id": None,
            "models": [],
            "error": None,
        }
        account = await get_account(session, household_id=household_id,
                                    provider=name)
        entry["linked"] = account is not None
        if account is not None:
            entry["status"] = account.status
            entry["account_id"] = account.id
            entry["last_error"] = account.last_error

        # Nothing to ask a provider that needs a key and has none: the answer is
        # "link one", which the entry already says by way of `linked`. Skipping
        # it keeps rendering Settings free of a doomed round trip per unlinked
        # provider, and keeps an unlinked one from showing an error it has not
        # earned.
        unlinked = entry["requires_credential"] and account is None
        if problem is None and not unlinked:
            try:
                models = await provider.list_models(
                    credential=credential_for(account, name))
                entry["models"] = [_model_json(m) for m in models]
            except (LLMError, LLMConfigError) as exc:
                entry["error"] = str(exc)
                entry["available"] = False
        out.append(entry)
    return out


def _model_json(model: LLMModel) -> dict:
    return {"id": model.id, "label": model.label, "vision": model.vision,
            "tools": model.tools, "context": model.context, "size": model.size}


def task_json(task: LLMTask, binding: Optional[LLMBinding]) -> dict:
    return {
        "task": task.value,
        "label": task.label,
        "description": task.description,
        "needs_vision": task.needs_vision,
        "provider": binding.provider if binding else None,
        "model": binding.model if binding else None,
        "enabled": bool(binding and binding.enabled),
    }


# ---- running ----------------------------------------------------------------

async def run(session: AsyncSession, *, household_id: int, task: LLMTask,
              prompt: str, system: Optional[str] = None,
              images: Optional[list[bytes]] = None,
              schema: Optional[dict] = None,
              max_tokens: Optional[int] = None,
              timeout: Optional[float] = None) -> Completion:
    """
    Run one turn for a task. Raises `NotBound` when nothing is configured.

    How long an answer may be comes from the task by default — see
    `LLMTask.max_output_tokens` — rather than from each call site. The limit is
    a property of the work ("a document can hold a hundred proposals"), not of
    the code that happens to ask, and leaving it to the connector defaults is
    what truncated a real Magic Import at 8k with nothing to show for it.

    Errors are translated on the way out, not swallowed: `NeedsLink` marks the
    account so Settings can show it, `ModelUnavailable` is left alone because
    the remedy is picking another model rather than re-linking. Callers that can
    degrade should catch `LLMConfigError` and `LLMError` and do so.
    """
    bound = await resolve(session, household_id=household_id, task=task)
    if bound is None:
        raise NotBound(
            f"No model is set up for {task.label}. "
            f"Choose one in Settings before using this.")

    started = time.monotonic()
    try:
        completion = await bound.provider.complete(
            credential=bound.credential,
            model=bound.model,
            prompt=prompt,
            system=system,
            images=images,
            schema=schema,
            max_tokens=max_tokens or task.max_output_tokens,
            timeout=timeout or settings.llm_timeout,
        )
    except NeedsLink as exc:
        record(session, bound, household_id, ok=False, why=str(exc), started=started)
        await _mark_needs_link(session, bound, str(exc))
        raise
    except ModelUnavailable as exc:
        # Deliberately not marked on the account: the credential is fine, the
        # model is gone. Flipping the account here would send somebody to
        # re-enter a working key.
        record(session, bound, household_id, ok=False, why=str(exc), started=started)
        raise
    except Exception as exc:                      # noqa: BLE001 — recorded, re-raised
        # A timeout still took time, and "why did this get slow" is answered by
        # the failures as much as by the successes (#167).
        record(session, bound, household_id, ok=False, why=str(exc), started=started)
        raise

    record(session, bound, household_id, ok=True, completion=completion,
           started=started)

    if bound.account is not None:
        bound.account.last_used_at = _now()
        if bound.account.status != STATUS_OK:
            bound.account.status, bound.account.last_error = STATUS_OK, None
    if completion.from_reasoning:
        # Not an error — see `llm/ollama.py` — but a provider that starts doing
        # this silently is how an integration breaks with no exception raised.
        log.info("llm: %s/%s answered via its reasoning channel",
                 bound.provider_name, bound.model)
    return completion


def record(session: AsyncSession, bound: Bound, household_id: int, *,
           ok: bool,
           completion: Optional[Completion] = None, why: str = "",
           started: Optional[float] = None) -> None:
    """
    Note that a call happened. Never the reason a call fails.

    Added to the session rather than committed: this is bookkeeping about
    somebody else's unit of work, and it has no business deciding when that
    work is durable. The caller commits, and if the caller rolls back then the
    call it is rolling back did not really happen either.

    A provider that reports no token counts — the local one does for Ollama,
    but a future one might not — records zeroes rather than nothing, so the
    *count* of calls stays true even where the size of them is unknown.
    """
    elapsed = int((time.monotonic() - started) * 1000) if started else 0
    session.add(LLMUsage(
        household_id=household_id, task=bound.task.value,
        provider=bound.provider_name, model=bound.model,
        input_tokens=getattr(completion, "input_tokens", 0) or 0,
        output_tokens=getattr(completion, "output_tokens", 0) or 0,
        # The provider's own measurement when it made one; ours otherwise.
        duration_ms=(getattr(completion, "duration_ms", 0) or elapsed),
        ok=ok, error=(why or None) and why[:500]))


async def warm(session: AsyncSession, *, household_id: int, task: LLMTask,
               timeout: float = 120.0) -> bool:
    """
    Ask the bound backend to get ready, and never raise.

    Returns whether it worked, for logging — nothing should branch on it. This
    is an optimisation: every caller's next step is to make the real call,
    which succeeds or fails on its own merits either way.

    It exists because a cold model load is slower than any sensible per-item
    timeout. A caller looping over a list pays that load inside the budget for
    the *first* item, which then loses the model's answer for a reason that has
    nothing to do with the item. Warming once moves the cost outside the loop.
    """
    bound = await resolve(session, household_id=household_id, task=task)
    if bound is None:
        return False
    warmer = getattr(bound.provider, "warm", None)
    if warmer is None:
        return False
    try:
        await warmer(credential=bound.credential, model=bound.model,
                     timeout=timeout)
        return True
    except Exception as exc:                      # noqa: BLE001 — see the rules
        log.info("llm: could not warm %s/%s: %s",
                 bound.provider_name, bound.model, why(exc))
        return False


def why(exc: BaseException) -> str:
    """
    A description that survives an exception with an empty `str()`.

    httpx's timeouts are the case that matters: `str(ReadTimeout())` is `''`,
    so a log line built from it reads "declined for 'ground beef': " and hides
    the one fact worth knowing. Cost us an hour on 2026-08-12.
    """
    text = str(exc).strip()
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__


async def _mark_needs_link(session: AsyncSession, bound: Bound, why: str) -> None:
    if bound.account is None:
        return
    bound.account.status = STATUS_NEEDS_LINK
    bound.account.last_error = why[:500]
    await session.flush()
