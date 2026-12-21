import json
from pathlib import Path

import httpx
from httpx import ASGITransport
from starlette.requests import Request

from skylight_local.routers.feature_flags import launchdarkly_stream


async def test_launchdarkly_bootstrap_is_host_gated(app):
    path = "/msdk/evalx/contexts/example-context"
    async with httpx.AsyncClient(transport=ASGITransport(app=app),
                                base_url="https://app.ourskylight.com") as wrong_client:
        wrong = await wrong_client.get(path)
        assert wrong.status_code == 404
    async with httpx.AsyncClient(transport=ASGITransport(app=app),
                                base_url="https://clientsdk.launchdarkly.com") as ld:
        response = await ld.get(path)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-skylight-local"] == "flags"


async def test_selected_frame_features_are_enabled(app):
    async with httpx.AsyncClient(transport=ASGITransport(app=app),
                                base_url="https://clientsdk.launchdarkly.com") as ld:
        response = await ld.get("/msdk/evalx/contexts/example-context")
    flags = response.json()

    for key in (
        "tablet-home-screen-whiteboard",
        "tablet-day-view-home",
        "up-for-grabs-improvements",
        "tablet-weather-and-events-on-screensaver",
    ):
        assert flags[key]["value"] is True
        assert flags[key]["variation"] == 0


def test_reference_flag_document_is_valid_json():
    path = Path(__file__).resolve().parents[1] / "reference" / "flags.json"
    assert isinstance(json.loads(path.read_text(encoding="utf-8")), dict)


async def test_launchdarkly_stream_starts_with_local_put_event():
    request = Request({
        "type": "http",
        "method": "GET",
        "path": "/meval/example",
        "headers": [(b"host", b"clientstream.launchdarkly.com")],
    })
    response = await launchdarkly_stream("example", request)
    first = await response.body_iterator.__anext__()
    assert response.media_type == "text/event-stream"
    assert first.startswith("event: put\ndata: ")
    payload = json.loads(first.removeprefix("event: put\ndata: ").removesuffix("\n\n"))
    assert payload["tablet-home-screen-whiteboard"]["value"] is True


# --------------------------------------------------------------------------
# what the image actually carries
# --------------------------------------------------------------------------

def test_reference_data_files_are_copied_into_the_image():
    """
    `reference/` is not installed with the package, so any setting whose
    default points there resolves to a path that exists in a checkout and not
    in the image. Both current cases fail *quietly*: absent flags fall back to
    the client's own defaults, and absent celebration records serve
    `reward_animations: []`, which the frame reads as "no celebration".

    That second one shipped to production twice with every test green. First
    the Dockerfile never copied it; then, with the COPY added, `.dockerignore`
    kept the file out of the build *context* and the build failed on a path the
    repository plainly has — so the deploy never ran and production silently
    stayed a commit behind.

    Hence three assertions per file, one per link in the chain: the repo has
    it, the build context admits it, and the image copies it and points the
    setting at it. Checking any one of them alone is what let this through.
    """
    from pathlib import Path
    from skylight_local.config import settings

    root = Path(__file__).resolve().parent.parent
    dockerfile = (root / "Dockerfile").read_text()
    dockerignore = (root / ".dockerignore").read_text().splitlines()

    referenced = {
        "SKYLIGHT_FLAGS_FILE": settings.feature_flags_file,
        "SKYLIGHT_REWARD_ANIMATIONS_FILE": settings.reward_animations_file,
    }
    for env, default in referenced.items():
        name = Path(default).name
        assert Path(default).is_file(), f"{name} missing from the checkout"
        assert f"COPY reference/{name}" in dockerfile, (
            f"Dockerfile never copies reference/{name}; the image would fall "
            f"back to a path that does not exist there")
        assert f"{env}=/opt/skylight/{name}" in dockerfile, (
            f"Dockerfile copies {name} but never points {env} at it")

        # `reference/*` is excluded wholesale, so each runtime input needs its
        # own negation. Without it the COPY above fails and the whole build
        # dies -- which reads as "deploy did not run", not "file missing".
        rel = Path(default).relative_to(root).as_posix()
        if any(line.strip() in ("reference/*", "reference/")
               for line in dockerignore):
            assert f"!{rel}" in [line.strip() for line in dockerignore], (
                f"{rel} is inside an ignored directory and never un-ignored; "
                f"the build context will not contain it")
