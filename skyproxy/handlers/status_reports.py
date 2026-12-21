"""Take over the telemetry + update channel.

Returning null for every next_* pins the app on its current build forever,
which is exactly what you want once you're self-hosting.
"""
from registry import handler

POLL_MINUTES = 5

@handler("POST", r"^/hq/status_reports$")
def status_reports(ctx):
    b = ctx.body or {}
    return {
        "data": {
            "id": "1",
            "type": "status_report",
            "attributes": {
                "application_version_code": b.get("application_version_code"),
                "watchdog_version_code":    b.get("watchdog_version_code"),
                "skyboard_version_code":    b.get("skyboard_version_code"),
                "os_build_version":         b.get("os_build_version"),
                "serial_number":            b.get("serial_number"),
                "manufacturer":             b.get("manufacturer"),
                "os_api_level":             b.get("os_api_level"),
                "abi":                      b.get("abi"),
            },
        },
        "meta": {
            "poll_interval_minutes": POLL_MINUTES,
            "next_application_version": None,     # <- no more auto-updates
            "next_watchdog_version":    None,
            "next_skyboard_version":    None,
            "next_firmware_ota_package": None,
            "reinstall_application": False,
        },
    }
