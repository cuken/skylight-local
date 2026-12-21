"""status_reports must be unauthenticated and must never offer an update."""


async def test_unauthenticated(client, household):
    r = await client.post("/hq/status_reports", data={
        "serial_number": "TESTSERIAL1", "application_version_code": "1",
        "os_api_level": "33", "manufacturer": "HUAQIN", "abi": "arm64-v8a",
    })
    assert r.status_code == 200, r.text


async def test_never_offers_an_update(client, household):
    r = await client.post("/hq/status_reports", data={
        "serial_number": "S", "application_version_code": "1",
        "watchdog_version_code": "1", "skyboard_version_code": "1",
    })
    meta = r.json()["meta"]
    for k in ("next_application_version", "next_watchdog_version",
              "next_skyboard_version", "next_firmware_ota_package"):
        assert meta[k] is None, f"{k} must be null or the device will self-update"
    assert meta["reinstall_application"] is False
    assert meta["poll_interval_minutes"] > 0


async def test_echoes_reported_versions(client, household):
    r = await client.post("/hq/status_reports", data={
        "serial_number": "ABC", "application_version_code": "22909",
    })
    a = r.json()["data"]["attributes"]
    assert a["serial_number"] == "ABC"
    assert a["application_version_code"] == "22909"


async def test_report_is_persisted(client, household):
    await client.post("/hq/status_reports", data={"serial_number": "PERSISTED"})
    from sqlalchemy import select
    from skylight_local import db as dbmod
    from skylight_local.models import StatusReport
    async with dbmod.sessionmaker()() as s:
        rows = (await s.execute(select(StatusReport))).scalars().all()
    assert any(r.serial_number == "PERSISTED" for r in rows)
