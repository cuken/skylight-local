"""
The OpenAPI document, and the one way we serialise it.

Lives in the package rather than in `tools/` because the test that guards it
has to import it, and `tools/` is not importable: CI runs `.venv/bin/pytest`,
which — unlike `python -m pytest` — does not put the repo root on `sys.path`.
Found the hard way; the import worked locally and failed at collection in CI.

`tools/dump_openapi.py` is the CLI over this, and
`tests/test_openapi_is_current.py` the check that the checked-in file still
matches. One definition, three callers.
"""
from __future__ import annotations

import json
import pathlib

ROOT = pathlib.Path(__file__).resolve().parent.parent

#: Checked in, because `web/` generates its types from this file and the web
#: toolchain has no Python in it.
SPEC_PATH = ROOT / "openapi.json"


def document() -> dict:
    # Imported here, not at module scope: building the app pulls in the whole
    # router tree, and this module is imported by a test that runs early.
    from .main import app

    return app.openapi()


def serialise(spec: dict) -> str:
    """
    Sorted keys and a trailing newline, so the diff is reviewable and the
    staleness check compares text rather than dict ordering.
    """
    return json.dumps(spec, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
