"""
The web app's API surface: `/api/v1`.

Separate from `routers/` on purpose. `routers/` implements a contract we
reverse-engineered and do not control — JSON:API envelopes, form-encoded
bodies, frame-name-scoped paths, and behaviour that looks wrong and is
load-bearing. Everything in here is ours, so it is plain JSON, household-scoped,
and free to be shaped by what a browser actually needs.

Same discovery rule as `routers/`: one module per domain, each exposing a
module-level `router = APIRouter(prefix="/api/v1")`. `main.py` picks it up with
no edit, so parallel work on different domains never collides in one file.
"""
