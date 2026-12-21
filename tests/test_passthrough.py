"""Unimplemented endpoints must not 404 — they proxy, or 501 when disabled."""
from skylight_local.config import settings


async def test_unimplemented_returns_501_when_passthrough_off(client, bound):
    _n, _t, hdr = bound
    assert settings.passthrough is False
    r = await client.get("/hq/definitely_not_implemented", headers=hdr)
    assert r.status_code == 501
    assert "Not implemented locally" in r.json()["errors"][0]


async def test_healthz(client):
    r = await client.get("/healthz")
    assert r.status_code == 200
    assert r.json()["ok"] is True


async def test_healthz_says_which_commit_it_is(client, monkeypatch):
    """
    So that "is production on this commit?" is answerable by curl (#213).

    The CI check that exists to catch "main moved but production did not" was
    green on two runs where it never executed — the CI did not schedule a job
    whose `needs:` failed, and an unscheduled job reports success. Asking the
    running service is the only answer that cannot be green by omission, and
    over plain HTTP it needs no deploy credentials.
    """
    monkeypatch.setattr(settings, "build", "4deb243f16b6")
    assert (await client.get("/healthz")).json()["build"] == "4deb243f16b6"


async def test_healthz_build_is_honest_outside_the_image(client):
    """`dev` for a working tree — never a stale sha that looks deployed."""
    assert (await client.get("/healthz")).json()["build"] == "dev"


def test_passthrough_is_off_unless_asked_for(monkeypatch):
    """
    Off by default: with it on, a device signed in to a real Skylight account
    would send that account's token upstream for anything we do not answer.
    """
    from skylight_local.config import Settings
    monkeypatch.delenv("SKYLIGHT_PASSTHROUGH", raising=False)
    assert Settings().passthrough is False
    monkeypatch.setenv("SKYLIGHT_PASSTHROUGH", "1")
    assert Settings().passthrough is True
