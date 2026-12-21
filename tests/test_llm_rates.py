"""
Model prices that keep themselves current (#170).

The bug this exists to prevent is not a typo. A hand-written table was charging
`claude-opus-4-5` at `claude-opus-4`'s $15/$75 when it costs $5/$25 — a rule
that was right when written and became a threefold overcharge when a vendor
shipped a cheaper model into the same family. Nobody would have noticed.
"""
from __future__ import annotations

import datetime as dt

import pytest
from sqlalchemy import select

from skylight_local.db import sessionmaker
from skylight_local.models import LLMRate, _now
from skylight_local.services import llm_rates as rates

#: A slice of the real file, in its real shape.
PUBLISHED = {
    "claude-haiku-4-5-20251001": {
        "litellm_provider": "anthropic",
        "input_cost_per_token": 1e-06, "output_cost_per_token": 5e-06},
    "claude-opus-4-5": {
        "litellm_provider": "anthropic",
        "input_cost_per_token": 5e-06, "output_cost_per_token": 2.5e-05},
    "claude-opus-4-1": {
        "litellm_provider": "anthropic",
        "input_cost_per_token": 1.5e-05, "output_cost_per_token": 7.5e-05},
    "gpt-4o-mini": {
        "litellm_provider": "openai",
        "input_cost_per_token": 1.5e-07, "output_cost_per_token": 6e-07},
    # Skipped: a provider this app cannot bind, a qualified id, and an entry
    # with no price at all — all three appear in the real file.
    "gemini-2.5-pro": {"litellm_provider": "vertex_ai",
                       "input_cost_per_token": 1e-06,
                       "output_cost_per_token": 1e-05},
    "vertex_ai/claude-opus-4-5": {"litellm_provider": "anthropic",
                                  "input_cost_per_token": 5e-06,
                                  "output_cost_per_token": 2.5e-05},
    "sample-embedding": {"litellm_provider": "openai", "mode": "embedding"},
}


@pytest.fixture
def published(monkeypatch):
    async def fake_download():
        return PUBLISHED

    monkeypatch.setattr(rates, "_download", fake_download)


async def refreshed(**kwargs):
    async with sessionmaker()() as session:
        out = await rates.refresh(session, **kwargs)
        await session.commit()
        return out


async def stored():
    async with sessionmaker()() as session:
        return {(r.provider, r.model): r for r in
                (await session.execute(select(LLMRate))).scalars()}


# ---- matching ---------------------------------------------------------------

async def test_a_cheaper_model_in_an_old_family_is_not_charged_the_old_price(
        app, published):
    """The bug, exactly: opus-4-5 is $5/$25, opus-4-1 is $15/$75."""
    await refreshed()
    known = await stored()

    assert rates.cost_of(known, "anthropic", "claude-opus-4-5", 1_000_000, 0) == 5.0
    assert rates.cost_of(known, "anthropic", "claude-opus-4-1", 1_000_000, 0) == 15.0


async def test_a_dated_id_still_finds_its_family(app, published):
    """`claude-opus-4-5-20251101` has no row of its own; its family does."""
    await refreshed()
    known = await stored()
    assert rates.cost_of(known, "anthropic", "claude-opus-4-5-20251101",
                         1_000_000, 0) == 5.0


async def test_an_exact_row_beats_any_prefix(app, published):
    await refreshed()
    known = await stored()
    assert rates.cost_of(known, "anthropic", "claude-haiku-4-5-20251001",
                         0, 1_000_000) == 5.0


async def test_zen_is_priced_from_anthropic_because_it_resells_at_list(
        app, published):
    await refreshed()
    known = await stored()
    assert rates.cost_of(known, "opencode", "claude-haiku-4-5-20251001",
                         1_000_000, 0) == 1.0


async def test_a_local_model_is_free_and_an_unknown_one_is_not_priced(
        app, published):
    await refreshed()
    known = await stored()
    assert rates.cost_of(known, "local", "gemma3:4b", 9_000_000, 9_000_000) == 0.0
    assert rates.cost_of(known, "mystery", "who-knows", 1_000, 1_000) is None


# ---- refreshing --------------------------------------------------------------

async def test_only_models_this_app_can_bind_are_stored(app, published):
    await refreshed()
    known = await stored()

    assert ("anthropic", "claude-opus-4-5") in known
    assert ("openai", "gpt-4o-mini") in known
    # A provider this cannot bind, a qualified id, and a priceless entry.
    assert not any(m == "gemini-2.5-pro" for _, m in known)
    assert not any("/" in m for _, m in known)
    assert not any(m == "sample-embedding" for _, m in known)


async def test_the_fallback_does_not_suppress_the_first_fetch(app, published):
    """
    Seeding stamps built-in rows *now*. Counting those as fresh would mean a
    new install never fetched for its first day — the fallback suppressing the
    thing it exists to back up.
    """
    out = await refreshed()
    assert out["fetched"] is True
    assert (await stored())[("anthropic", "claude-opus-4-5")].source == "litellm"


async def test_a_second_look_the_same_day_does_not_refetch(app, published):
    await refreshed()
    again = await refreshed()
    assert again["fetched"] is False


async def test_a_stale_table_is_refetched(app, published):
    await refreshed()
    async with sessionmaker()() as session:
        for row in (await session.execute(select(LLMRate))).scalars():
            row.fetched_at = _now() - dt.timedelta(days=3)
        await session.commit()

    assert (await refreshed())["fetched"] is True


async def test_an_unreachable_source_leaves_the_old_prices_in_place(app,
                                                                    monkeypatch):
    """
    A page must not fail because a price list was down. Old prices, said to be
    old, beat no page at all.
    """
    async def boom():
        raise RuntimeError("github is having a day")

    monkeypatch.setattr(rates, "_download", boom)
    out = await refreshed()

    assert out["fetched"] is False
    assert "github" in out["reason"]
    # The built-in floor is still there, so costing still works.
    known = await stored()
    assert rates.cost_of(known, "anthropic", "claude-haiku-4-5", 1_000_000, 0) == 1.0


async def test_the_builtin_table_agrees_with_the_source(app, published):
    """
    A fallback that disagrees with the thing it falls back to is worse than no
    fallback: the number changes depending on whether the network was up.
    """
    await refreshed()
    known = await stored()
    for (provider, model), (into, out) in rates.BUILTIN.items():
        if (provider, model) not in known:
            continue                    # not in this fixture's slice
        row = known[(provider, model)]
        if row.source != rates.SOURCE_NAME:
            continue
        assert (row.input_per_million, row.output_per_million) == (into, out), model
