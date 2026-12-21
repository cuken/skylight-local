# Contributing

Conventions for anyone (human or agent) adding endpoints to skylight-local.

## Stack

FastAPI · SQLAlchemy 2 (async) · SQLite (aiosqlite) · pytest (`asyncio_mode=auto`).

```bash
./tools/dev-venv.sh                      # a venv that matches CI
./.venv/bin/pytest -q                    # must be green before you push
./.venv/bin/python -m uvicorn skylight_local.main:app --reload
```

**Use the script, and one venv per checkout.** Both halves matter, and both
have produced a green local run against a red CI one:

* **CI builds a 3.12 venv.** A 3.13 interpreter accepts things 3.12 does not —
  `Path.read_text(newline=...)` is the one that got through — so a newer local
  Python will pass a suite that CI then fails.
* **`pip install -e` records an absolute path.** A venv shared between this
  repo and a worktree resolves `skylight_local` to whichever was installed
  last, so you can spend an afternoon testing code you are not editing. `.venv`
  is gitignored; make one per worktree.

Run it as `./.venv/bin/pytest`, not `python -m pytest`: the second puts the
working directory on `sys.path` and hides an import that CI cannot resolve.

## Ground rules

1. **Never invent the wire format.** Field names, types and nullability come from
   `reference/API-REFERENCE.md` (captured live) and `reference/api-schemas.json`
   (154 schemas from the client's own serialisers). If the two disagree, the
   capture wins. If neither covers it, say so in the PR rather than guessing.

2. **JSON:API envelope, always.** Use `skylight_local/jsonapi.py`:
   `document(data, included=..., meta=...)` and `resource(type, id, attributes)`.
   IDs are **strings** on the wire even though ours are ints.

3. **One router module per endpoint group**, in `skylight_local/routers/`, exposing
   a module-level `router = APIRouter(prefix="/hq")`. `main.py` auto-discovers it —
   do **not** edit `main.py` to register it. That keeps parallel work conflict-free.

4. **Auth**: depend on `current_frame` from `skylight_local.auth`. It resolves the
   HTTP Basic token to a `Frame` or raises 401. Scope every query by
   `frame.household_id` — never trust an id from the client without checking
   ownership (return 404, not 403, for other households' rows). On `/api` the
   dependency is `mobileauth.current_user` and the frame comes from the path via
   `mobileauth.frame_for`, which applies the same ownership rule.

5. **Recurrence is RFC 5545.** Store `rrule` as text; expand with `python-dateutil`.
   Do not hand-roll recurrence — events *and* meal sittings both use it.

6. **Don't extend `models.py` casually.** The schema already covers every entity
   the app knows about. If you genuinely need a new column, add it and say
   why in the PR; if you need a new *table*, raise it in the PR before building on it.

7. **Tests are the deliverable, not an extra.** Every endpoint needs: happy path,
   auth-required, ownership isolation, and the specific behaviour the issue calls
   out (rollover, reassignment-on-delete, `304`, whatever). Use the fixtures in
   `tests/conftest.py` — `client`, `bound` (a bound frame + auth headers),
   `household`, `activation_code`.

8. **Conditional GETs.** Several endpoints return `304` upstream and the client
   relies on it. If the issue mentions `304`, implement `ETag`/`If-None-Match`.

## Three surfaces

There are three APIs in this repo and they are not the same kind of thing.

| | `/hq` — `skylight_local/routers/` | `/api` — `routers/mobile_*.py` | `/api/v1` — `skylight_local/webapi/` |
|---|---|---|---|
| client | the Skylight device app | Skylight's **phone** app | our own web app |
| addressed by | the credential | a numeric frame id | the principal's household |
| shape | JSON:API `data`/`included`/`meta` | JSON:API | plain JSON |
| ids | strings on the wire | strings on the wire | integers |
| request bodies | form-encoded (see `reqbody.py`) | JSON | JSON |
| errors | `{"detail": {"errors": [...]}}` | `{"detail": {"errors": [...]}}` | `{"error": {"code", "message", "field?"}}` |
| auth | `current_frame` — a frame's Basic/Bearer token | `mobileauth.current_user` — a person's OAuth token | `current_household` — `webauth.py` |
| scope | `frame.household_id` | `principal.household_id` | `principal.household_id` |
| may it change? | **no** — reverse-engineered, load-bearing | **no** — same | yes, it's ours |

`/hq` and `/api` are both reverse-engineered from a client we do not control, so
the same rule applies to both. `/api` is mostly *addressing*: its handlers
resolve the frame and then call the `/hq` handler, and where the two genuinely
differ the difference lives in `serializers_mobile.py` and nowhere else. See
`docs/mobile.md`.

**Never reshape `/hq` to suit the web app.** Its every oddity is a constraint
imposed by a client we do not control, and the test suite exists to hold it
still. If the web app needs something different, it belongs in `webapi/`.

Practical consequences:

- Raise `WebError` (from `webauth`) in web routes, never a bare `HTTPException`.
  The error envelope is registered against that class specifically — a handler
  on `HTTPException` itself would rewrite every `/hq` response as a side effect.
- Gate privileged routes with `Depends(requires(CAP_...))` so the requirement is
  visible in the route declaration and a handler cannot forget it.
- Timestamps are ISO-8601 UTC with `Z` (`jsonapi.iso` is fine for this).
- Paginate anything that grows without bound — messages, the reward ledger,
  chores — with `?limit` and `?cursor`.
- Another household's id is a **404**, same rule as `/hq`.

## The service layer

Parity means every rule exists twice: chore rollover, ledger arithmetic, rrule
expansion, ownership checks. Duplicated, that is how the frame and the browser
end up disagreeing about who has how many stars.

> Domain logic lives in `skylight_local/services/<domain>.py`, taking a session
> and a `household_id`. Both `routers/` and `webapi/` are thin adapters over it.

Extract the domain you need as part of your issue — not as a big-bang refactor.
The existing `/hq` tests are the safety net: they must stay green **and
unmodified**. If you find yourself editing them, the extraction changed
behaviour and is wrong.

**Delete the code you extracted.** An extraction that leaves the original in
place below it does not fail — Python simply takes the last definition, the
adapters become dead code, and the surface you did not touch carries on running
the copy. That is #83: `routers/chores.py` shadowed its own service layer for
weeks while `webapi/` used the real one, so the frame and the browser ran
different rules and #79 could not be fixed where the rule appeared to live.
`tests/test_no_shadowed_definitions.py` now fails the suite on it.

## The web app

```bash
cd web && bun install
bun run dev          # proxies /api to 127.0.0.1:8791
bun run test         # vitest + Testing Library
bun run typecheck
bun run build
```

Bun, not Node — this repo is built on a machine with no Node, and the image
uses an `oven/bun` stage.

**Tests are the deliverable here too.** The suite runs with
`TZ=America/New_York` fixed in `vitest.config.ts`, because screens render
date-dependent UI and a run must not depend on the developer's zone — the
UTC-versus-local day bug only showed up in a zone with an offset.

`src/test/server.ts` is a small typed fetch stub rather than MSW: it answers a
dozen routes, records what was sent, and replies with the **real error
envelope**, so a passing test is testing the contract and not a convenient
fiction. Reach for MSW when tests need streaming, redirects or realistic
network failure.

Worth testing, from experience:

* branches that a user can get *stuck* in — the 403 with no way out was a real
  trap, and it looked fine in a screenshot
* anything computing a **local** date; `toISOString()` is the UTC day
* controls that mirror a server-side authorisation rule, so the UI does not
  offer a button that will 403
* pure helpers with clean inputs and outputs, like `describeRecurrence`

## Anti-goals

- No new dependencies without justification in the PR.
- No changes to `auth.py`, `entitlement.py`, `jsonapi.py`, `webauth.py`, or
  `main.py` unless the issue is specifically about them — those are shared
  foundations. In particular, `main.py` needs no edit to register a router in
  either package: both are auto-discovered.
- Don't reformat files you didn't otherwise change.

## PR expectations

Branch `feat/<issue-number>-<slug>`, e.g. `feat/7-calendar-events`.

The PR description should state: what's implemented, which reference source each
non-obvious field came from, anything you had to guess, and anything you
deliberately left out.

## External calendar providers

A provider is one implementation of the protocol in
`skylight_local/providers/base.py`, registered on import from
`providers/__init__.py`. Nothing outside that package should branch on a
provider name — if you find yourself writing `if provider == "google"`, the hole
is in the protocol.

- **Never infer a deletion from absence on an API page.** A delta says "these
  changed", not "these are all of them". `apply_page` honours only *stated*
  deletions; `full_sync=True` is the separate mode where absence is
  authoritative, and it may only run once every page has actually been read.
- **`two_way` requires a write path.** It is accepted only on a linked account
  whose provider sets `supports_writeback` and for a calendar the account can
  actually write to. Anything else gets a 422 that says why.
- **Credentials go through `crypto.py`**, never into a column raw, and never
  back out through an API response in any form.
- **Distinguish the three failure kinds**: `SyncTokenExpired` is control flow,
  `NeedsReauth` is terminal and stops retries, everything else is retryable.
  Conflating the first two makes people reconnect healthy accounts.
