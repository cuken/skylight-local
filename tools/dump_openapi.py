"""
Write the OpenAPI document to `openapi.json` at the repo root.

    ./.venv/bin/python tools/dump_openapi.py

The checked-in copy is what `web/` generates its types from, so the web
toolchain never needs a Python environment — `bun run codegen` reads that file
and nothing else. `tests/test_openapi_is_current.py` fails if it drifts from
what the app actually serves, which is the half of #70 that keeps the two
honest.

The logic itself is in `skylight_local/openapi_spec.py`; this is only the CLI.
"""
from __future__ import annotations

from skylight_local.openapi_spec import SPEC_PATH, ROOT, document, serialise

if __name__ == "__main__":
    SPEC_PATH.write_text(serialise(document()), encoding="utf-8")
    print(f"wrote {SPEC_PATH.relative_to(ROOT)}")
