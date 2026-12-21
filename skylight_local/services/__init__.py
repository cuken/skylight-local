"""
Domain logic, shared by both API surfaces.

Parity between the frame and the browser means every rule would otherwise exist
twice: chore rollover, ledger arithmetic, rrule expansion, ownership checks.
Duplicated, that is how the two end up disagreeing about who has how many stars.

Each module here takes a session and a `household_id` and knows nothing about
HTTP. `routers/` (the device's JSON:API contract) and `webapi/` (`/api/v1`) are
thin adapters over it — which is also where the surfaces are allowed to differ:
input validation, wire shape and error format belong to the adapter, because the
device tolerates things a browser should not be allowed to send.
"""
