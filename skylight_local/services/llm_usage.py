"""
What the models have been used for, and what that is likely to have cost.

**Tokens are facts; money is an estimate.** `llm_usage` stores what happened —
tokens, milliseconds, whether it worked — and never a price. Cost is applied on
read from `llm_rates`, so a row is never wrong: correcting a rate corrects the
whole history, and a model nothing can price reads as "unpriced" rather than as
a confident zero.

**Local models are free, not cheap.** They cost electricity and a GPU somebody
already owns, which is not a number this can honestly put beside an API bill.
They report zero, and their real cost is the *time* column.
"""
from __future__ import annotations

import datetime as dt
from typing import Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import LLMUsage
from . import llm_rates


async def summary(session: AsyncSession, *, household_id: int,
                  since: dt.datetime, until: Optional[dt.datetime] = None
                  ) -> dict:
    """
    Usage over a window, rolled up three ways.

    By day for the shape of it, by task for "what is this feature costing us",
    and by model because that is the lever — switching a binding is the one
    action this page should lead to.

    Rolled up in SQL rather than in Python: a household that has run Magic
    Import for a year has tens of thousands of rows, and shipping them to the
    web process to add up would be a page that gets slower every week.
    """
    # Refreshed here rather than on a schedule: the page is the only thing that
    # needs a current price, and a lazy refresh means the numbers repair
    # themselves the moment somebody looks rather than needing a cron nobody
    # remembers. It never raises — see `llm_rates.refresh`.
    await llm_rates.refresh(session)
    rates = await llm_rates.known(session)

    where = [LLMUsage.household_id == household_id, LLMUsage.created_at >= since]
    if until is not None:
        where.append(LLMUsage.created_at < until)

    columns = (
        func.count(LLMUsage.id),
        func.sum(LLMUsage.input_tokens),
        func.sum(LLMUsage.output_tokens),
        func.sum(LLMUsage.duration_ms),
        func.sum(func.iif(LLMUsage.ok, 0, 1)),
    )

    async def grouped(*keys):
        rows = (await session.execute(
            select(*keys, *columns).where(*where).group_by(*keys))).all()
        return rows

    by_day = await grouped(func.date(LLMUsage.created_at))
    by_task = await grouped(LLMUsage.task)
    by_model = await grouped(LLMUsage.provider, LLMUsage.model)

    def totals(row, *, priced: Optional[tuple[str, str]] = None) -> dict:
        calls, tokens_in, tokens_out, ms, failed = row[-5:]
        out = {
            "calls": int(calls or 0),
            "input_tokens": int(tokens_in or 0),
            "output_tokens": int(tokens_out or 0),
            "seconds": round((ms or 0) / 1000, 1),
            "failed": int(failed or 0),
        }
        if priced is not None:
            out["cost"] = llm_rates.cost_of(
                rates, priced[0], priced[1], out["input_tokens"],
                out["output_tokens"])
        return out

    models = [{"provider": p, "model": m, **totals(row, priced=(p, m))}
              for row in by_model for p, m in [(row[0], row[1])]]

    # The window's cost is the sum of the models' — a day or a task can mix
    # models, and a single rate cannot be applied to a mixture.
    priced = [m["cost"] for m in models if m["cost"] is not None]
    stamp = llm_rates.as_of(rates)
    return {
        "since": since.date().isoformat(),
        #: When the prices were last checked, so an old figure can say so
        #: rather than being quietly trusted.
        "rates_as_of": stamp.date().isoformat() if stamp else None,
        "rates_source": llm_rates.SOURCE_NAME,
        "days": [{"day": str(row[0]), **totals(row)} for row in by_day],
        "tasks": [{"task": row[0], **totals(row)} for row in by_task],
        "models": sorted(models, key=lambda m: -m["calls"]),
        "total": {
            **totals([None, sum(m["calls"] for m in models),
                      sum(m["input_tokens"] for m in models),
                      sum(m["output_tokens"] for m in models),
                      sum(m["seconds"] * 1000 for m in models),
                      sum(m["failed"] for m in models)]),
            "cost": round(sum(priced), 4) if priced else None,
            #: True when something in the window has no published rate, so the
            #: page can say "at least this much" rather than implying a total.
            "unpriced_models": [m["model"] for m in models if m["cost"] is None],
        },
    }
