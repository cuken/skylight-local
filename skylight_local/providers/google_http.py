"""
Google Calendar over HTTP — the half of #57 that touches the network.

The parsing lives next door in `google_calendar.py` and stays there: it is pure,
tested against recorded payloads, and has nothing to say about OAuth. This
module is credentials, requests, paging and error mapping, and it hands whatever
it receives straight to `parse_events_page`.

Three things here are load-bearing and easy to undo by accident.

**`singleEvents=false`.** We take the *unexpanded* series: masters keep their
`recurrence` array, and overrides arrive separately carrying `recurringEventId`
and `originalStartTime`. That maps onto our `rrule` / `master_id` /
`recurrence_id` columns. Asking Google to pre-expand would discard the structure
`routers/calendar_events.py` is built on and turn one row into hundreds.

**No `timeMin` on the initial enumeration.** It is tempting — a wall calendar
does not need 2011 — and it is incompatible with what comes next: Google will
not issue a usable `syncToken` for a time-bounded query. So the first pass
enumerates everything once and every pass after it is a delta, which is both
cheaper overall and the pattern Google documents.

**The account's identity comes from its primary calendar.** We deliberately do
not request `openid`/`email`: the primary calendar's `id` *is* the account's
address, so the picker can label the account without asking for a scope that
would widen the consent screen for nothing.
"""
from __future__ import annotations

import datetime as dt
import logging
import os
import urllib.parse
from typing import Optional

import httpx

from ..config import settings
from ..ingest import IcsError, _parse_value_dt, _zone
from ..models import CalendarEvent
from .base import (NeedsReauth, ProviderError, ProviderPage, RemoteCalendar,
                   RemoteEventRef, SyncTokenExpired, TokenExpired, TokenSet,
                   WriteConflict, register)
from .google_calendar import parse_events_page

log = logging.getLogger("skylight_local")

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
API = "https://www.googleapis.com/calendar/v3"

#: A page is 250 events; this caps a first enumeration at 10,000. A real ceiling
#: rather than an unbounded loop, and one that says so in the log when it bites —
#: a silent truncation would look exactly like a complete sync, and a complete
#: sync is allowed to delete everything it did not see.
MAX_PAGES = int(os.environ.get("SKYLIGHT_GOOGLE_MAX_PAGES") or 40)


def _expires_at(payload: dict) -> Optional[dt.datetime]:
    seconds = payload.get("expires_in")
    if not seconds:
        return None
    # 60s of slack, so a token that expires mid-request is refreshed before use
    # rather than producing a 401 we then have to unwind.
    return (dt.datetime.now(dt.timezone.utc)
            + dt.timedelta(seconds=int(seconds) - 60))


def _utc(value: Optional[dt.datetime]) -> Optional[dt.datetime]:
    """
    Read a stored instant back as aware UTC.

    Everything in `calendar_events` is stored in UTC, but SQLite has no
    timezone-aware type and hands the value back naive — so the tzinfo has to be
    reattached before anything formats it. See `event_payload` for what goes
    wrong when it is not.
    """
    if value is None or value.tzinfo is not None:
        return value
    return value.replace(tzinfo=dt.timezone.utc)


def _until_to_utc(rrule_value: str, tz: dt.tzinfo) -> str:
    """
    Restate a wall-clock `UNTIL` back as UTC, for the trip out.

    The exact inverse of `ingest._rewrite_until`, and needed for the same
    reason read in the other direction. We store `UNTIL` as naive wall clock
    because our expander runs `ignoretz=True` and would otherwise misread a UTC
    value. RFC 5545 says the opposite for a zoned `DTSTART`: `UNTIL` must be
    UTC. Pushing our storage form to Google unchanged makes it read the digits
    as UTC, which for New York clips the series five hours early — quietly,
    on somebody's real calendar.
    """
    parts = []
    for piece in rrule_value.split(";"):
        key, _, value = piece.partition("=")
        if key.strip().upper() != "UNTIL" or not value:
            parts.append(piece)
            continue
        try:
            naive, date_only, was_utc = _parse_value_dt(value)
        except IcsError:
            parts.append(piece)
            continue
        if date_only or was_utc:            # already in a form Google accepts
            parts.append(piece)
            continue
        as_utc = naive.replace(tzinfo=tz).astimezone(dt.timezone.utc)
        parts.append("UNTIL=" + as_utc.strftime("%Y%m%dT%H%M%SZ"))
    return ";".join(parts)


class GoogleCalendarProvider:
    """Google Calendar API v3. Stateless; credentials arrive per call."""

    name = "google"
    supports_writeback = True

    def __init__(self) -> None:
        #: Tests substitute an `httpx.MockTransport` here. A seam rather than a
        #: monkeypatched module global, so a test that forgets to set it makes a
        #: real request and fails loudly instead of silently sharing state with
        #: whatever ran before it.
        self.transport: Optional[httpx.BaseTransport] = None

    # ---- plumbing ----------------------------------------------------------

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=self.transport, timeout=30.0)

    def configured(self) -> Optional[str]:
        if not settings.google_client_id or not settings.google_client_secret:
            return ("Google is not configured: set SKYLIGHT_GOOGLE_CLIENT_ID and "
                    "SKYLIGHT_GOOGLE_CLIENT_SECRET (see docs/webapp.md).")
        return None

    def _raise_for(self, response: httpx.Response, what: str) -> None:
        """Map Google's HTTP vocabulary onto ours. Order matters here."""
        if response.status_code < 400:
            return
        if response.status_code == 410:
            # Only ever means an expired syncToken on a list; on a write it means
            # the event is already gone, which callers handle before reaching here.
            raise SyncTokenExpired(f"{what}: sync token expired")
        if response.status_code == 401:
            raise TokenExpired(f"{what}: access token rejected")
        if response.status_code == 412:
            raise WriteConflict(f"{what}: changed upstream since we last read it")
        if response.status_code == 403:
            body = response.text[:300]
            # 403 is overloaded: quota, rate limit, or genuinely no permission.
            # Only the last is permanent, and none of them are a dead grant — so
            # this is retryable and must not flip the account to needs_reauth.
            raise ProviderError(f"{what}: refused (403) {body}")
        raise ProviderError(f"{what}: HTTP {response.status_code} "
                            f"{response.text[:300]}")

    async def _token_call(self, data: dict, what: str) -> dict:
        async with self._client() as client:
            response = await client.post(TOKEN_URL, data=data)
        if response.status_code >= 400:
            body: dict = {}
            try:
                body = response.json()
            except ValueError:
                pass
            error = str(body.get("error") or "")
            # `invalid_grant` is the one that must never be retried: the user
            # revoked access, changed their password, or the token aged out of a
            # project still in Testing. Retrying presents a dead credential to an
            # auth endpoint on a loop, which is how accounts get locked.
            if error == "invalid_grant":
                raise NeedsReauth(
                    f"{what}: Google rejected the grant "
                    f"({body.get('error_description') or 'invalid_grant'}). "
                    f"The account must be reconnected.")
            raise ProviderError(f"{what}: HTTP {response.status_code} "
                                f"{response.text[:300]}")
        return response.json()

    # ---- authorization -----------------------------------------------------

    def authorize_url(self, *, state: str, redirect_uri: str,
                      code_challenge: Optional[str] = None,
                      login_hint: Optional[str] = None) -> str:
        """
        Where to send the browser.

        `access_type=offline` with `prompt=consent` is what actually produces a
        refresh token. Without `prompt=consent` Google returns one only on the
        *first* ever authorization for that client and user pair, so reconnecting
        an account after any problem yields an access token, no refresh token,
        and background sync that dies in an hour — with nothing in the response
        to say why.
        """
        params = {
            "client_id": settings.google_client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": settings.google_scopes,
            "access_type": "offline",
            "prompt": "consent",
            "include_granted_scopes": "true",
            "state": state,
        }
        if code_challenge:
            params["code_challenge"] = code_challenge
            params["code_challenge_method"] = "S256"
        if login_hint:
            # Skips the account chooser when someone already told us which
            # address they mean. Only a hint -- Google still lets them switch,
            # so it is never load-bearing.
            params["login_hint"] = login_hint
        return f"{AUTH_URL}?{urllib.parse.urlencode(params)}"

    async def exchange(self, *, code: str, redirect_uri: str,
                       code_verifier: Optional[str] = None) -> TokenSet:
        data = {
            "code": code,
            "client_id": settings.google_client_id,
            "client_secret": settings.google_client_secret,
            "redirect_uri": redirect_uri,
            "grant_type": "authorization_code",
        }
        if code_verifier:
            data["code_verifier"] = code_verifier
        payload = await self._token_call(data, "exchanging the authorization code")

        tokens = TokenSet(
            access_token=payload["access_token"],
            refresh_token=payload.get("refresh_token"),
            expires_at=_expires_at(payload),
            scopes=payload.get("scope") or settings.google_scopes,
        )
        if not tokens.refresh_token:
            raise ProviderError(
                "Google returned no refresh token, so this account could only "
                "sync for an hour. That usually means the consent screen was "
                "already approved for this client — revoke access at "
                "myaccount.google.com/permissions and connect again.")

        # Identity, without asking for an identity scope: the primary calendar's
        # id is the account's address.
        try:
            for calendar in await self.list_calendars(access_token=tokens.access_token):
                if calendar.primary:
                    tokens.external_id = calendar.remote_id
                    tokens.email = calendar.remote_id
                    tokens.display_name = calendar.name
                    break
        except ProviderError:
            # A nameless account is worth having; a failed connect is not.
            log.warning("google: could not read the primary calendar for labelling")
        return tokens

    async def refresh(self, *, refresh_token: str) -> TokenSet:
        payload = await self._token_call({
            "refresh_token": refresh_token,
            "client_id": settings.google_client_id,
            "client_secret": settings.google_client_secret,
            "grant_type": "refresh_token",
        }, "refreshing the access token")
        return TokenSet(
            access_token=payload["access_token"],
            # Google does not reissue one on refresh. Returning None here and
            # having the caller keep the existing value is correct; returning
            # the old one would make an actual rotation invisible.
            refresh_token=payload.get("refresh_token"),
            expires_at=_expires_at(payload),
            scopes=payload.get("scope"),
        )

    async def revoke(self, *, token: str) -> None:
        """
        Best effort. A disconnect must not be blocked by Google being
        unreachable — the credential is being deleted locally either way, and a
        token we can no longer present is not a token we can revoke later.
        """
        try:
            async with self._client() as client:
                await client.post(REVOKE_URL, data={"token": token})
        except httpx.HTTPError as exc:
            log.warning("google: revoke failed, disconnecting anyway: %s", exc)

    # ---- reading -----------------------------------------------------------

    async def list_calendars(self, *, access_token: str) -> list[RemoteCalendar]:
        out: list[RemoteCalendar] = []
        page_token = None
        async with self._client() as client:
            while True:
                params = {"maxResults": 250, "showHidden": "false"}
                if page_token:
                    params["pageToken"] = page_token
                response = await client.get(
                    f"{API}/users/me/calendarList", params=params,
                    headers={"Authorization": f"Bearer {access_token}"})
                self._raise_for(response, "listing calendars")
                payload = response.json()
                for item in payload.get("items") or []:
                    role = item.get("accessRole")
                    out.append(RemoteCalendar(
                        remote_id=item["id"],
                        name=item.get("summaryOverride") or item.get("summary") or item["id"],
                        color=item.get("backgroundColor"),
                        primary=bool(item.get("primary")),
                        access_role=role,
                        writable=role in ("owner", "writer"),
                    ))
                page_token = payload.get("nextPageToken")
                if not page_token:
                    return out

    async def fetch_page(self, *, access_token: str, remote_id: str,
                         sync_token: Optional[str] = None,
                         page_token: Optional[str] = None,
                         default_tz: str = "UTC") -> ProviderPage:
        params: dict[str, object] = {
            "singleEvents": "false",
            "maxResults": 250,
            "showDeleted": "true" if sync_token else "false",
        }
        if sync_token:
            # Google rejects most parameters alongside a syncToken, and quietly
            # invalidates the token if `singleEvents` differs from the initial
            # request — hence sending it every time rather than only on the first.
            params["syncToken"] = sync_token
        if page_token:
            params["pageToken"] = page_token

        async with self._client() as client:
            response = await client.get(
                f"{API}/calendars/{urllib.parse.quote(remote_id)}/events",
                params=params,
                headers={"Authorization": f"Bearer {access_token}"})
        self._raise_for(response, f"listing events in {remote_id}")
        return parse_events_page(response.json(), default_tz=default_tz)

    # ---- writing -----------------------------------------------------------

    def event_payload(self, event: CalendarEvent) -> dict:
        """
        A local event as a Google event resource.

        All-day events are stored anchored at UTC midnight (#25 — the device
        reads them by UTC date and ignores every timezone involved), so the date
        Google wants is simply the UTC date and no conversion is correct here.

        **Timed events must carry an explicit offset**, which is why `_utc`
        exists. SQLite has no timezone-aware type, so a `starts_at` read back
        from the database is *naive* however it was written — and a naive
        `dateTime` sent alongside a `timeZone` is read by Google as wall clock
        in that zone. An event stored at 15:00 UTC then lands at 15:00 New York:
        four hours late, on a real calendar, with nothing anywhere reporting an
        error. Found exactly that way (2026-08-10).
        """
        body: dict = {"summary": event.summary or ""}
        if event.description is not None:
            body["description"] = event.description
        if event.location is not None:
            body["location"] = event.location

        starts = _utc(event.starts_at)
        ends = _utc(event.ends_at)
        if event.all_day:
            if ends is None:
                ends = starts + dt.timedelta(days=1)
            body["start"] = {"date": starts.date().isoformat()}
            body["end"] = {"date": ends.date().isoformat()}
        else:
            tz_name = event.timezone or "UTC"
            if ends is None:
                # Google requires an end. An hour is the least surprising guess
                # and matches what its own UI does for a click-created event.
                ends = starts + dt.timedelta(hours=1)
            body["start"] = {"dateTime": starts.isoformat(), "timeZone": tz_name}
            body["end"] = {"dateTime": ends.isoformat(), "timeZone": tz_name}

        if event.rrule:
            tz = _zone(event.timezone) or dt.timezone.utc
            lines = []
            for line in event.rrule.splitlines():
                line = line.strip()
                if not line:
                    continue
                name, _, value = line.partition(":")
                if name.split(";", 1)[0].strip().upper() == "RRULE":
                    line = f"{name}:{_until_to_utc(value, tz)}"
                lines.append(line)
            if lines:
                body["recurrence"] = lines
        return body

    async def create_event(self, *, access_token: str, remote_id: str,
                           payload: dict) -> RemoteEventRef:
        async with self._client() as client:
            response = await client.post(
                f"{API}/calendars/{urllib.parse.quote(remote_id)}/events",
                json=payload,
                headers={"Authorization": f"Bearer {access_token}"})
        self._raise_for(response, "creating an event")
        body = response.json()
        return RemoteEventRef(remote_id=body["id"], remote_etag=body.get("etag"),
                              ical_uid=body.get("iCalUID"))

    async def update_event(self, *, access_token: str, remote_id: str,
                           event_remote_id: str, payload: dict,
                           etag: Optional[str] = None) -> RemoteEventRef:
        headers = {"Authorization": f"Bearer {access_token}"}
        if etag:
            headers["If-Match"] = etag
        async with self._client() as client:
            response = await client.patch(
                f"{API}/calendars/{urllib.parse.quote(remote_id)}"
                f"/events/{urllib.parse.quote(event_remote_id)}",
                json=payload, headers=headers)
        if response.status_code in (404, 410):
            raise WriteConflict("the event no longer exists upstream")
        self._raise_for(response, "updating an event")
        body = response.json()
        return RemoteEventRef(remote_id=body["id"], remote_etag=body.get("etag"),
                              ical_uid=body.get("iCalUID"))

    async def delete_event(self, *, access_token: str, remote_id: str,
                           event_remote_id: str,
                           etag: Optional[str] = None) -> None:
        headers = {"Authorization": f"Bearer {access_token}"}
        if etag:
            headers["If-Match"] = etag
        async with self._client() as client:
            response = await client.delete(
                f"{API}/calendars/{urllib.parse.quote(remote_id)}"
                f"/events/{urllib.parse.quote(event_remote_id)}",
                headers=headers)
        # Already gone is the outcome we wanted. Deleting is idempotent and a
        # queued delete that raced a deletion in Google's own UI is not an error.
        if response.status_code in (404, 410):
            return
        self._raise_for(response, "deleting an event")


google = register(GoogleCalendarProvider())
