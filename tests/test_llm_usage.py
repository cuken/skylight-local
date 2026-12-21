"""
Usage tracking (#167): what ran, and what it likely cost.

Two properties are worth more than the arithmetic here. **Recording never
changes behaviour** — a feature must not fail, or succeed differently, because
bookkeeping did something. And **money is derived, never stored**: a rate can
be corrected afterwards and the history corrects with it, which is only true if
the rows hold tokens.
"""
from __future__ import annotations

import datetime as dt

import pytest
from sqlalchemy import select

from skylight_local.db import sessionmaker
from skylight_local.llm.base import Completion, Credential, LLMTask
from skylight_local.models import LLMUsage, _now
from skylight_local.services import llm as llm_service
from skylight_local.services import llm_rates as rates
from skylight_local.services import llm_usage as usage


class FakeProvider:
    """A provider that answers, or fails, on demand."""

    def __init__(self, completion=None, boom=None):
        self.completion, self.boom = completion, boom
        self.called: dict = {}

    async def complete(self, **kwargs):
        self.called = kwargs
        if self.boom is not None:
            raise self.boom
        return self.completion


def bind(monkeypatch, provider, *, model="claude-haiku-4-5-20251001",
         name="anthropic"):
    async def fake_resolve(session, *, household_id, task):
        return llm_service.Bound(task=task, provider_name=name, model=model,
                                 provider=provider, credential=Credential())

    monkeypatch.setattr(llm_service, "resolve", fake_resolve)


async def rows():
    async with sessionmaker()() as session:
        return list((await session.execute(
            select(LLMUsage).order_by(LLMUsage.id))).scalars())


# ---- how much room the answer gets -------------------------------------------

async def test_how_long_an_answer_may_be_comes_from_the_task(app, household,
                                                             monkeypatch):
    """
    The ceiling is a property of the work, not of the call site. Magic Import
    reads a document that can hold a hundred proposals; a real school calendar
    was cut off at the connector's 8k default and the batch failed with nothing
    in it, which is the bug this closes.
    """
    provider = FakeProvider(Completion(text="{}", model="m", provider="anthropic"))
    bind(monkeypatch, provider)

    async with sessionmaker()() as session:
        await llm_service.run(session, household_id=household.id,
                              task=LLMTask.MAGIC_IMPORT, prompt="read this")
        assert provider.called["max_tokens"] == LLMTask.MAGIC_IMPORT.max_output_tokens
        assert provider.called["max_tokens"] > 8192

        await llm_service.run(session, household_id=household.id,
                              task=LLMTask.SHOPPING_MATCH, prompt="which one?")
        # A one-line answer invents no limit of its own; the connector default
        # is already far above it.
        assert provider.called["max_tokens"] is None


async def test_a_caller_may_still_say_how_much_room_it_needs(app, household,
                                                             monkeypatch):
    provider = FakeProvider(Completion(text="{}", model="m", provider="anthropic"))
    bind(monkeypatch, provider)

    async with sessionmaker()() as session:
        await llm_service.run(session, household_id=household.id,
                              task=LLMTask.SHOPPING_MATCH, prompt="hi",
                              max_tokens=256)
    assert provider.called["max_tokens"] == 256


# ---- recording ---------------------------------------------------------------

async def test_a_successful_call_is_recorded_with_its_tokens(app, household,
                                                             monkeypatch):
    bind(monkeypatch, FakeProvider(Completion(
        text="{}", model="claude-haiku-4-5-20251001", provider="anthropic",
        input_tokens=1200, output_tokens=90, duration_ms=430)))

    async with sessionmaker()() as session:
        await llm_service.run(session, household_id=household.id,
                              task=LLMTask.SHOPPING_MATCH, prompt="which one?")
        await session.commit()

    (row,) = await rows()
    assert (row.task, row.provider, row.model) == (
        "shopping_match", "anthropic", "claude-haiku-4-5-20251001")
    assert (row.input_tokens, row.output_tokens) == (1200, 90)
    assert row.duration_ms == 430
    assert row.ok is True and row.error is None


async def test_a_failed_call_is_recorded_too(app, household, monkeypatch):
    """
    A timeout still took time, and "why did this get slow" is answered by the
    failures as much as by the successes.
    """
    bind(monkeypatch, FakeProvider(boom=RuntimeError("upstream timed out")))

    async with sessionmaker()() as session:
        with pytest.raises(RuntimeError):
            await llm_service.run(session, household_id=household.id,
                                  task=LLMTask.MAGIC_IMPORT, prompt="read this")
        await session.commit()

    (row,) = await rows()
    assert row.ok is False
    assert "timed out" in (row.error or "")
    assert row.task == "magic_import"


async def test_nothing_is_recorded_when_no_model_is_bound(app, household,
                                                          monkeypatch):
    """`NotBound` is the feature being off, not a call that happened."""
    async def unbound(session, *, household_id, task):
        return None

    monkeypatch.setattr(llm_service, "resolve", unbound)
    async with sessionmaker()() as session:
        with pytest.raises(llm_service.NotBound):
            await llm_service.run(session, household_id=household.id,
                                  task=LLMTask.SHOPPING_MATCH, prompt="x")
        await session.commit()

    assert await rows() == []


async def test_recording_does_not_commit_on_the_caller_s_behalf(app, household,
                                                                monkeypatch):
    """
    Bookkeeping about somebody else's unit of work has no business deciding
    when that work becomes durable. If the caller rolls back, the call it is
    rolling back did not really happen either.
    """
    bind(monkeypatch, FakeProvider(Completion(
        text="{}", model="m", provider="anthropic", input_tokens=5,
        output_tokens=5)))

    async with sessionmaker()() as session:
        await llm_service.run(session, household_id=household.id,
                              task=LLMTask.SHOPPING_MATCH, prompt="x")
        await session.rollback()

    assert await rows() == []


# ---- pricing -----------------------------------------------------------------




# ---- the rollup --------------------------------------------------------------

async def _usage(household, **over):
    async with sessionmaker()() as session:
        session.add(LLMUsage(household_id=household.id, **{
            "task": "shopping_match", "provider": "anthropic",
            "model": "claude-haiku-4-5-20251001", "input_tokens": 1000,
            "output_tokens": 100, "duration_ms": 500, "ok": True, **over}))
        await session.commit()


async def test_the_summary_rolls_up_by_task_and_by_model(app, household):
    await _usage(household)
    await _usage(household, task="magic_import", model="claude-sonnet-4-6",
                 input_tokens=20_000, output_tokens=500, duration_ms=4_000)
    await _usage(household, ok=False, error="timeout", input_tokens=0,
                 output_tokens=0)

    async with sessionmaker()() as session:
        out = await usage.summary(session, household_id=household.id,
                                  since=_now() - dt.timedelta(days=7))

    by_task = {t["task"]: t for t in out["tasks"]}
    assert by_task["shopping_match"]["calls"] == 2
    assert by_task["shopping_match"]["failed"] == 1
    assert by_task["magic_import"]["input_tokens"] == 20_000

    by_model = {m["model"]: m for m in out["models"]}
    assert by_model["claude-haiku-4-5-20251001"]["cost"] == pytest.approx(
        (1000 * 1.0 + 100 * 5.0) / 1_000_000)
    assert out["total"]["calls"] == 3
    assert out["total"]["seconds"] == pytest.approx(5.0)


async def test_a_window_that_mixes_priced_and_unpriced_says_so(app, household):
    """"At least this much" is honest; a total that silently omits is not."""
    await _usage(household)
    await _usage(household, provider="mystery", model="who-knows")

    async with sessionmaker()() as session:
        out = await usage.summary(session, household_id=household.id,
                                  since=_now() - dt.timedelta(days=7))
    assert out["total"]["unpriced_models"] == ["who-knows"]
    assert out["total"]["cost"] is not None      # the priced part still counts


async def test_older_calls_are_outside_the_window(app, household):
    await _usage(household)
    async with sessionmaker()() as session:
        old = LLMUsage(household_id=household.id, task="shopping_match",
                       provider="anthropic", model="claude-haiku-4-5",
                       input_tokens=999_999, output_tokens=0, ok=True,
                       created_at=_now() - dt.timedelta(days=40))
        session.add(old)
        await session.commit()

        out = await usage.summary(session, household_id=household.id,
                                  since=_now() - dt.timedelta(days=30))
    assert out["total"]["input_tokens"] == 1000


async def test_another_household_s_usage_is_not_counted(app, household):
    from skylight_local.models import Household

    async with sessionmaker()() as session:
        other = Household(name="Next door", timezone="UTC")
        session.add(other)
        await session.commit()
        await session.refresh(other)
        other_id = other.id

    await _usage(household)
    async with sessionmaker()() as session:
        session.add(LLMUsage(household_id=other_id, task="shopping_match",
                             provider="anthropic", model="claude-haiku-4-5",
                             input_tokens=500_000, output_tokens=0, ok=True))
        await session.commit()

        out = await usage.summary(session, household_id=household.id,
                                  since=_now() - dt.timedelta(days=7))
    assert out["total"]["input_tokens"] == 1000
