"""
The checked-in `openapi.json` must match what the app actually serves.

`web/` generates its types from that file rather than from a running server, so
the file is the seam between the two languages. If it goes stale the generated
types describe an API that no longer exists — and TypeScript will happily
compile against them, which is the exact failure #70 exists to prevent.

Also holds the line on duplicate operation ids. Fifteen routes registered one
function for two methods, which gave both methods the same generated id and
made the document unusable to any generator. They are single-method routes now;
this fails if another one appears.
"""
from __future__ import annotations

import collections
import json

# From the package, not from `tools/` — CI runs `.venv/bin/pytest`, which does
# not put the repo root on `sys.path` the way `python -m pytest` does, so a
# `tools.` import here collects fine locally and dies in CI.
from skylight_local.openapi_spec import SPEC_PATH as SPEC, document, serialise


def test_checked_in_spec_matches_the_app():
    assert SPEC.exists(), "openapi.json is missing — run tools/dump_openapi.py"
    if SPEC.read_text(encoding="utf-8") != serialise(document()):
        raise AssertionError(
            "openapi.json is stale. Regenerate it with\n"
            "    ./.venv/bin/python tools/dump_openapi.py\n"
            "and then refresh the client types with\n"
            "    cd web && bun run codegen")


def test_no_duplicate_operation_ids():
    """
    A generator derives symbol names from operation ids, so two operations
    sharing one id silently collapse into a single symbol.

    Note that an explicit `operation_id=` does *not* fix this: FastAPI sets it
    per **route**, and `api_route(..., methods=["PATCH", "PUT"])` is one route
    serving two methods, so both operations inherit the same id. The fix is a
    route per method, which lets FastAPI generate a distinct id for each.
    """
    spec = json.loads(SPEC.read_text(encoding="utf-8"))
    seen = collections.Counter(
        op["operationId"]
        for item in spec["paths"].values()
        for op in item.values()
        if isinstance(op, dict) and "operationId" in op
    )
    duplicates = {name: n for name, n in seen.items() if n > 1}
    assert not duplicates, f"Duplicate operationIds: {duplicates}"
