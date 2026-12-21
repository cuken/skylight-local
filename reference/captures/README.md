# Raw captures

The original project worked from `flows.jsonl`: 144 decrypted request/response
pairs from the real Skylight API, recorded against an activated device on both
the free (`basic`) and Plus (`cal_plus`) tiers, with a fully populated
household. **It is not published here.** It came from a real household's
account and held that household's data, ids and device tokens.

`../API-REFERENCE.md` is a readable, scrubbed digest of it, truncated per
endpoint. Ids in it were renumbered and tokens, codes and signed URLs removed,
so treat the values as illustrative and the shapes as the evidence.

If you record your own capture (see `skyproxy/`), one line per flow in the
form `method, path, query, req_body, status, resp_body` is what the rest of the
docs assume. Keep it out of version control.

## Known gaps — do not infer behaviour from silence

- **No all-day events.** All 27 are `all_day: false`. Anything about all-day
  storage or midnight anchoring is iCalendar convention, not observed.
- **No countdowns.** Captured against a household with none configured, so
  `GET /hq/calendar_events/countdowns` returned an empty `data`.
- **Almost no writes.** Nearly every flow is a read. Request shapes for
  POST/PATCH/DELETE are inferred from `../api-schemas.json`, not observed.
- **`sittings/migrate`** has empty request *and* response bodies in all four hits.
