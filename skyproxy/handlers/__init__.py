"""
Local endpoint implementations. Add one at a time; anything not here proxies
to Skylight untouched, so the app never breaks mid-migration.

Order of attack (easiest first, and step 1 also stops the app self-updating):
    1. POST /hq/status_reports        - kill updates, take over telemetry
    2. GET  /hq/frames/{frame}/show   - own device settings + feature_bundle (=Plus)
    3. GET  /hq/categories            - profiles
    4. GET  /hq/frames/{frame}/lists  - lists + list_items
    5. GET  /hq/chores                - tasks
    6. GET  /hq/calendar_events       - the big one
"""
from . import status_reports          # noqa: F401
