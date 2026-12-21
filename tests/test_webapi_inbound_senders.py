"""
`/api/v1/inbound_senders` — the allowlist that decides who may email documents
in (#138).

The rule under test is small; what matters is that the mistakes it refuses are
the ones somebody would actually make — a plus-tagged address that would never
match, a duplicate added by the second parent, another household's row.
"""
from __future__ import annotations

import pytest
from sqlalchemy import select

from skylight_local.config import settings as cfg
from skylight_local.db import sessionmaker
from skylight_local.models import InboundSender
from skylight_local.webauth import (CAP_MANAGE_HOUSEHOLD, MEMBER_CAPABILITIES,
                                    WebError, WebPrincipal, requires)


async def test_the_list_starts_empty(client, web, household):
    r = await client.get("/api/v1/inbound_senders", headers=web)
    assert r.status_code == 200
    assert r.json()["senders"] == []


async def test_the_list_says_where_to_send_and_whether_it_is_on(
        client, web, household, monkeypatch):
    """
    An allowlist is useless to somebody who does not know the address it
    guards, and an empty list is not the only reason mail might not arrive.
    """
    monkeypatch.setattr(cfg, "mail_username", "box@example.net")
    monkeypatch.setattr(cfg, "mail_password", "app-password")
    monkeypatch.setattr(cfg, "mail_address", "import@example.com")
    body = (await client.get("/api/v1/inbound_senders", headers=web)).json()
    assert body["import_address"] == "import@example.com"
    assert body["mail_enabled"] is True


async def test_mail_disabled_is_reported(client, web, household, monkeypatch):
    monkeypatch.setattr(cfg, "mail_username", "")
    body = (await client.get("/api/v1/inbound_senders", headers=web)).json()
    assert body["mail_enabled"] is False


async def test_adding_an_address_round_trips(client, web, household):
    r = await client.post("/api/v1/inbound_senders", headers=web,
                          json={"address": "parent@example.com", "label": "Jordan"})
    assert r.status_code == 201
    assert r.json()["address"] == "parent@example.com"

    listed = (await client.get("/api/v1/inbound_senders", headers=web)).json()
    assert [s["address"] for s in listed["senders"]] == ["parent@example.com"]


async def test_addresses_are_stored_lowercased(client, web, household):
    """
    `parse_message` lower-cases the envelope sender, so a stored address with
    capitals would never match anything.
    """
    r = await client.post("/api/v1/inbound_senders", headers=web,
                          json={"address": "  Parent@Example.COM  "})
    assert r.json()["address"] == "parent@example.com"


async def test_adding_the_same_address_twice_is_not_an_error(client, web,
                                                             household):
    """The UI should not have to know whether the other parent already added it."""
    first = await client.post("/api/v1/inbound_senders", headers=web,
                              json={"address": "parent@example.com"})
    second = await client.post("/api/v1/inbound_senders", headers=web,
                               json={"address": "PARENT@example.com"})
    assert second.status_code == 201
    assert second.json()["id"] == first.json()["id"]

    async with sessionmaker()() as session:
        rows = (await session.execute(select(InboundSender))).scalars().all()
    assert len(rows) == 1


@pytest.mark.parametrize("bad", ["not-an-address", "@example.com", "a@b",
                                 "two words@example.com", "a@@b.com"])
async def test_things_that_are_not_addresses_are_refused(client, web, household,
                                                          bad):
    r = await client.post("/api/v1/inbound_senders", headers=web,
                          json={"address": bad})
    assert r.status_code == 422


async def test_a_plus_tagged_address_is_refused_with_the_reason(client, web,
                                                                household):
    """
    The mistake somebody would actually make. Mail is matched on who it was
    sent *from*, and nobody sends from a subaddress — so this row would sit
    there never matching anything, which is worse than a refusal.
    """
    r = await client.post("/api/v1/inbound_senders", headers=web,
                          json={"address": "parent+school@example.com"})
    assert r.status_code == 422
    assert "+tag" in r.json()["error"]["message"]


async def test_removing_an_address(client, web, household):
    made = (await client.post("/api/v1/inbound_senders", headers=web,
                              json={"address": "parent@example.com"})).json()
    r = await client.delete(f"/api/v1/inbound_senders/{made['id']}", headers=web)
    assert r.status_code == 204
    listed = (await client.get("/api/v1/inbound_senders", headers=web)).json()
    assert listed["senders"] == []


async def test_removing_something_that_is_not_there_is_a_404(client, web,
                                                             household):
    r = await client.delete("/api/v1/inbound_senders/999999", headers=web)
    assert r.status_code == 404


async def test_another_households_sender_is_a_404(app, household):
    """
    404 rather than 403 — a 403 would confirm the id exists. Tested against the
    handler because `resolve_household` refuses to pick when more than one
    household exists, which would mask this with a 403 over HTTP.
    """
    from skylight_local.webapi.inbound_senders import remove_sender

    async with sessionmaker()() as session:
        row = InboundSender(household_id=household.id, address="a@b.com")
        session.add(row)
        await session.commit()

        outsider = WebPrincipal(household_id=household.id + 999,
                                subject="someone-else")
        with pytest.raises(WebError) as caught:
            await remove_sender(row.id, outsider, session)
    assert caught.value.status_code == 404


async def test_listing_requires_auth(client, household):
    assert (await client.get("/api/v1/inbound_senders")).status_code == 401


async def test_managing_the_allowlist_is_parent_only():
    """
    Who may put things in front of the whole household is a household-level
    decision, the same as which model reads their photos.
    """
    dependency = requires(CAP_MANAGE_HOUSEHOLD)
    member = WebPrincipal(household_id=1, subject="kid",
                          capabilities=MEMBER_CAPABILITIES)
    with pytest.raises(WebError) as caught:
        await dependency(principal=member)
    assert caught.value.status_code == 403


async def test_the_allowlist_actually_governs_delivery(app, household,
                                                       monkeypatch):
    """
    The end the UI exists for: a row here is what makes a forwarded message
    land instead of being refused.
    """
    from email.message import EmailMessage

    from skylight_local.services import inbound_mail, llm as llm_service

    async def fake_resolve(session, *, household_id, task):
        return None                      # extraction not the point here

    monkeypatch.setattr(llm_service, "resolve", fake_resolve)

    msg = EmailMessage()
    msg["From"] = "parent@example.com"
    msg["To"] = "import@example.com"
    msg["Subject"] = "Flyer"
    msg.set_content("soccer moved to Thursdays")
    parsed = inbound_mail.parse_message(msg.as_bytes())

    async with sessionmaker()() as session:
        with pytest.raises(inbound_mail.MailError, match="not an allowed sender"):
            await inbound_mail.deliver(session, parsed)

        session.add(InboundSender(household_id=household.id,
                                  address="parent@example.com"))
        await session.commit()

        what, batch = await inbound_mail.deliver(session, parsed)
        await session.commit()
    assert what == "submitted"
