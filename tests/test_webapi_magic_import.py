"""
`/api/v1/imports` — the upload path end to end.

The model is stubbed; what is under test is the HTTP surface and the ownership
and state rules behind it.
"""
from __future__ import annotations

import json

import pytest
from sqlalchemy import select

from skylight_local.db import sessionmaker
from skylight_local.models import (CalendarEvent, Category, EventCategory,
                                   ListModel)
from skylight_local.services import llm as llm_service

FLYER = [
    {"kind": "event", "summary": "Picture Day", "starts_at": "2026-10-14T09:00:00",
     "ends_at": None, "all_day": False, "rrule": None, "location": "Gymnasium",
     "notes": None, "assignee": None, "list_name": None, "confidence": 0.95,
     "source_quote": "Wednesday, October 14"},
    {"kind": "event", "summary": "Bake sale", "starts_at": "2026-10-20T08:00:00",
     "ends_at": None, "all_day": False, "rrule": None, "location": None,
     "notes": None, "assignee": None, "list_name": None, "confidence": 0.4,
     "source_quote": "maybe a bake sale"},
]


@pytest.fixture
def extraction(monkeypatch):
    proposed = list(FLYER)

    async def fake_run(session, *, household_id, task, prompt, system=None,
                       images=None, schema=None, timeout=None):
        from skylight_local.llm.base import Completion
        return Completion(text=json.dumps({"items": proposed}),
                          model="gemma4:12b", provider="local")

    async def fake_resolve(session, *, household_id, task):
        return llm_service.Bound(task=task, provider_name="local",
                                 model="gemma4:12b", provider=object(),
                                 credential=None)

    monkeypatch.setattr(llm_service, "run", fake_run)
    monkeypatch.setattr(llm_service, "resolve", fake_resolve)
    return proposed


@pytest.fixture
async def furnished(household):
    async with sessionmaker()() as session:
        session.add(Category(household_id=household.id, label="Sam"))
        session.add(ListModel(household_id=household.id, label="Groceries",
                              default_grocery_list=True))
        await session.commit()
    return household


def _upload(name="flyer.jpg", content=b"jpeg-bytes", mime="image/jpeg"):
    return {"file": (name, content, mime)}


async def _submit(client, web, **kw):
    r = await client.post("/api/v1/imports", headers=web, files=_upload(**kw))
    return r


# ---- submitting -------------------------------------------------------------

async def test_a_photo_comes_back_as_proposals(client, web, furnished, extraction):
    r = await _submit(client, web)
    assert r.status_code == 201
    body = r.json()
    assert body["status"] == "proposed"
    assert [i["code"] for i in body["items"]] == ["E1", "E2"]
    assert body["model_name"] == "gemma4:12b"


async def test_low_confidence_arrives_unticked(client, web, furnished, extraction):
    """Aggressive extraction, gated selection — the client renders this."""
    body = (await _submit(client, web)).json()
    by_code = {i["code"]: i for i in body["items"]}
    assert by_code["E1"]["preselected"] is True
    assert by_code["E2"]["preselected"] is False


async def test_submitting_writes_nothing_to_the_calendar(client, web, furnished,
                                                         extraction):
    await _submit(client, web)
    async with sessionmaker()() as s:
        assert (await s.execute(select(CalendarEvent))).scalars().all() == []


async def test_an_empty_file_is_refused(client, web, furnished, extraction):
    r = await client.post("/api/v1/imports", headers=web,
                          files=_upload(content=b""))
    assert r.status_code == 422


async def test_an_unreadable_type_is_refused_with_what_to_send(client, web,
                                                               furnished,
                                                               extraction):
    r = await client.post("/api/v1/imports", headers=web,
                          files=_upload(name="clip.mp4", content=b"x",
                                        mime="video/mp4"))
    assert r.status_code == 422
    assert "photo" in r.json()["error"]["message"]


async def test_an_oversized_file_is_refused(client, web, furnished, extraction):
    from skylight_local.webapi.magic_import import MAX_BYTES
    r = await client.post("/api/v1/imports", headers=web,
                          files=_upload(content=b"x" * (MAX_BYTES + 1)))
    assert r.status_code == 413


async def test_a_failed_extraction_is_a_batch_not_an_error_response(
        client, web, furnished, monkeypatch):
    """
    The user needs something to look at, retry from and delete. A 4xx would
    leave the client with nothing to point at.
    """
    async def none(session, *, household_id, task):
        return None

    monkeypatch.setattr(llm_service, "resolve", none)
    r = await _submit(client, web)
    assert r.status_code == 201
    assert r.json()["status"] == "failed"
    assert "Settings" in r.json()["error"]


async def test_submitting_requires_auth(client, furnished, extraction):
    r = await client.post("/api/v1/imports", files=_upload())
    assert r.status_code == 401


# ---- reading ----------------------------------------------------------------

async def test_imports_are_listed_newest_first(client, web, furnished, extraction):
    first = (await _submit(client, web)).json()["id"]
    second = (await _submit(client, web)).json()["id"]
    body = (await client.get("/api/v1/imports", headers=web)).json()
    assert [b["id"] for b in body["batches"]] == [second, first]


async def test_one_import_carries_its_items_and_their_provenance(
        client, web, furnished, extraction):
    batch_id = (await _submit(client, web)).json()["id"]
    body = (await client.get(f"/api/v1/imports/{batch_id}", headers=web)).json()
    assert body["items"][0]["source_quote"] == "Wednesday, October 14"
    assert body["items"][0]["payload"]["location"] == "Gymnasium"


async def test_another_households_import_is_a_404(app, furnished, extraction):
    """
    Tested against `_owned` rather than over HTTP, because a second household
    cannot be reached through the static principal at all: `resolve_household`
    refuses to pick when more than one exists, which is a stronger guarantee
    than this rule and would mask it with a 403.

    404 rather than 403 on purpose — a 403 would confirm the id exists.
    """
    from skylight_local.models import ImportBatch
    from skylight_local.webapi.magic_import import _owned
    from skylight_local.webauth import WebError, WebPrincipal

    async with sessionmaker()() as session:
        batch = ImportBatch(household_id=furnished.id, source="upload",
                            status="proposed")
        session.add(batch)
        await session.commit()

        outsider = WebPrincipal(household_id=furnished.id + 999,
                                subject="someone-else")
        with pytest.raises(WebError) as caught:
            await _owned(batch.id, outsider, session)
    assert caught.value.status_code == 404

    async with sessionmaker()() as session:
        owner = WebPrincipal(household_id=furnished.id, subject="static")
        assert (await _owned(batch.id, owner, session)).id == batch.id


# ---- reviewing and committing ----------------------------------------------

async def test_accepting_then_committing_creates_the_event(client, web,
                                                           furnished, extraction):
    batch_id = (await _submit(client, web)).json()["id"]
    r = await client.post(f"/api/v1/imports/{batch_id}/decisions", headers=web,
                          json={"decisions": [{"code": "E1", "action": "accept"}]})
    assert r.status_code == 200

    r = await client.post(f"/api/v1/imports/{batch_id}/commit", headers=web)
    assert r.status_code == 200
    assert r.json()["committed"] == 1

    async with sessionmaker()() as s:
        events = (await s.execute(select(CalendarEvent))).scalars().all()
    assert [e.summary for e in events] == ["Picture Day"]


async def test_an_edit_carries_only_the_changed_fields(client, web, furnished,
                                                       extraction):
    batch_id = (await _submit(client, web)).json()["id"]
    await client.post(f"/api/v1/imports/{batch_id}/decisions", headers=web,
                      json={"decisions": [
                          {"code": "E1", "action": "edit",
                           "payload": {"summary": "School photos"}}]})
    await client.post(f"/api/v1/imports/{batch_id}/commit", headers=web)
    async with sessionmaker()() as s:
        event = (await s.execute(select(CalendarEvent))).scalar_one()
    assert event.summary == "School photos"
    assert event.location == "Gymnasium"


async def test_a_rejected_item_does_not_commit(client, web, furnished, extraction):
    batch_id = (await _submit(client, web)).json()["id"]
    await client.post(f"/api/v1/imports/{batch_id}/decisions", headers=web,
                      json={"decisions": [{"code": "E1", "action": "reject"},
                                          {"code": "E2", "action": "accept"}]})
    r = await client.post(f"/api/v1/imports/{batch_id}/commit", headers=web)
    assert r.json()["committed"] == 1
    async with sessionmaker()() as s:
        events = (await s.execute(select(CalendarEvent))).scalars().all()
    assert [e.summary for e in events] == ["Bake sale"]


async def test_an_item_can_be_filed_under_a_profile(client, web, furnished,
                                                    extraction):
    """
    The reviewer answering "whose is this". Rides on the existing edit action
    rather than a new endpoint: it is one more field of the same decision.
    """
    async with sessionmaker()() as s:
        riley = Category(household_id=furnished.id, label="Riley")
        s.add(riley)
        await s.commit()
        riley_id = riley.id

    batch_id = (await _submit(client, web)).json()["id"]
    r = await client.post(f"/api/v1/imports/{batch_id}/decisions", headers=web,
                          json={"decisions": [
                              {"code": "E1", "action": "edit",
                               "payload": {"category_id": riley_id}}]})
    assert r.status_code == 200
    await client.post(f"/api/v1/imports/{batch_id}/commit", headers=web)

    async with sessionmaker()() as s:
        event = (await s.execute(select(CalendarEvent))).scalar_one()
        links = (await s.execute(
            select(EventCategory).where(EventCategory.event_id == event.id)
        )).scalars().all()
    assert [link.category_id for link in links] == [riley_id]


async def test_a_profile_that_does_not_exist_is_a_422_not_a_conflict(
        client, web, furnished, extraction):
    """
    Against the field, and 422 rather than 409: the batch is fine and still
    reviewable — one value of one decision is not. A 409 would read as "this
    import is over", which is the one thing that has not gone wrong.
    """
    batch_id = (await _submit(client, web)).json()["id"]
    r = await client.post(f"/api/v1/imports/{batch_id}/decisions", headers=web,
                          json={"decisions": [
                              {"code": "E1", "action": "edit",
                               "payload": {"category_id": 9999}}]})
    assert r.status_code == 422
    body = r.json()["error"]
    assert body["code"] == "unknown_profile"
    assert body["field"] == "category_id"


async def test_an_unknown_action_is_rejected_by_validation(client, web, furnished,
                                                           extraction):
    batch_id = (await _submit(client, web)).json()["id"]
    r = await client.post(f"/api/v1/imports/{batch_id}/decisions", headers=web,
                          json={"decisions": [{"code": "E1", "action": "maybe"}]})
    assert r.status_code == 422


async def test_reviewing_a_committed_batch_is_a_conflict(client, web, furnished,
                                                         extraction):
    batch_id = (await _submit(client, web)).json()["id"]
    await client.post(f"/api/v1/imports/{batch_id}/decisions", headers=web,
                      json={"decisions": [{"code": "E1", "action": "accept"}]})
    await client.post(f"/api/v1/imports/{batch_id}/commit", headers=web)
    r = await client.post(f"/api/v1/imports/{batch_id}/decisions", headers=web,
                          json={"decisions": [{"code": "E2", "action": "accept"}]})
    assert r.status_code == 409


async def test_committing_twice_is_a_conflict(client, web, furnished, extraction):
    batch_id = (await _submit(client, web)).json()["id"]
    await client.post(f"/api/v1/imports/{batch_id}/decisions", headers=web,
                      json={"decisions": [{"code": "E1", "action": "accept"}]})
    await client.post(f"/api/v1/imports/{batch_id}/commit", headers=web)
    r = await client.post(f"/api/v1/imports/{batch_id}/commit", headers=web)
    assert r.status_code == 409


# ---- undo -------------------------------------------------------------------

async def test_undo_removes_what_the_import_created(client, web, furnished,
                                                    extraction):
    batch_id = (await _submit(client, web)).json()["id"]
    await client.post(f"/api/v1/imports/{batch_id}/decisions", headers=web,
                      json={"decisions": [{"code": "E1", "action": "accept"},
                                          {"code": "E2", "action": "accept"}]})
    await client.post(f"/api/v1/imports/{batch_id}/commit", headers=web)

    r = await client.post(f"/api/v1/imports/{batch_id}/undo", headers=web)
    assert r.status_code == 200
    assert r.json()["removed"] == 2
    assert r.json()["batch"]["status"] == "undone"

    async with sessionmaker()() as s:
        assert (await s.execute(select(CalendarEvent))).scalars().all() == []


async def test_undo_before_commit_is_a_conflict(client, web, furnished, extraction):
    batch_id = (await _submit(client, web)).json()["id"]
    r = await client.post(f"/api/v1/imports/{batch_id}/undo", headers=web)
    assert r.status_code == 409


async def test_undoing_another_households_import_is_a_404(client, web, furnished,
                                                          extraction):
    r = await client.post("/api/v1/imports/999999/undo", headers=web)
    assert r.status_code == 404
