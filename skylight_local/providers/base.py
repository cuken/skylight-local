"""
The calendar-provider interface, and the registry the rest of the code talks to.

Google (#57), Microsoft (#58) and iCloud (#59) are three implementations of one
interface, so that the scheduler, the services and the web API never learn the
difference. Anything a caller has to special-case by provider name is a hole in
this file, not a fact about the provider.

Two shapes are deliberately *not* provider-specific:

`ProviderPage` — one page of changes, already normalised into `ParsedEvent`s.
Providers differ wildly in how they express a delta and not at all in what a
delta means, so the difference is absorbed here rather than downstream.

**Deletions are stated, never inferred.** A page carries the keys it says were
removed. It does not assert that everything absent from it is gone — an
incremental page means "these changed", and reading it as "these are all of
them" is how you delete a household's calendar in one poll. `full_sync` is the
separate, explicit mode where absence *is* authoritative.
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from typing import Optional, Protocol, runtime_checkable

from ..ingest import ParsedEvent
from ..models import CalendarEvent


# ---- errors -----------------------------------------------------------------

class ProviderError(RuntimeError):
    """Anything the provider refused or could not answer. Retryable by default."""


class NeedsReauth(ProviderError):
    """
    The account's authorization is gone — a revoked or expired refresh token.

    **Not retryable.** The scheduler flips the account to `needs_reauth` and
    stops: repeatedly presenting a dead credential to an auth endpoint is how
    accounts get rate-limited or locked, and no amount of retrying will produce
    consent that the user withdrew.
    """


class TokenExpired(ProviderError):
    """
    The *access* token was rejected (401). Ordinary and expected — they last an
    hour. The provider raises it rather than refreshing inline, because only the
    caller holds the account row the new token has to be written back to.
    """


class SyncTokenExpired(ProviderError):
    """
    The stored delta cursor is too old (Google answers `410 GONE`).

    Control flow, not failure. Drop the token and re-enumerate. It must not
    count toward `consecutive_failures`, must not set `last_error`, and must
    never surface as `needs_reauth` — otherwise people disconnect and reconnect
    perfectly healthy accounts, losing their calendar-to-profile mappings for
    nothing.
    """


class WriteConflict(ProviderError):
    """
    An `If-Match` push lost: upstream changed since we last read the event.

    Upstream wins. Overwriting somebody's real calendar with a stale copy is a
    worse outcome than dropping our local edit and saying so.
    """


# ---- value objects ----------------------------------------------------------

@dataclass
class TokenSet:
    """What an exchange or refresh hands back, plus whatever it says about who."""
    access_token: str
    refresh_token: Optional[str] = None
    expires_at: Optional[dt.datetime] = None
    scopes: Optional[str] = None
    external_id: Optional[str] = None
    email: Optional[str] = None
    display_name: Optional[str] = None


@dataclass
class RemoteCalendar:
    """One calendar the account exposes, as offered to the picker."""
    remote_id: str
    name: str
    color: Optional[str] = None
    primary: bool = False
    access_role: Optional[str] = None
    #: Whether *this* calendar accepts writes. Per-calendar, not per-account:
    #: `api-schemas.json` carries `editable` on each `ActiveCalendar`, and a
    #: shared calendar you can only read is the common case, not an edge one.
    writable: bool = False


@dataclass
class ProviderPage:
    """One page of changes from a provider, normalised."""
    events: list[ParsedEvent] = field(default_factory=list)
    #: Keys the page explicitly says are gone: `(uid, recurrence_id_or_None)`.
    deletions: list[tuple[str, Optional[dt.datetime]]] = field(default_factory=list)
    #: Present only on the final page; store it and send it next time.
    next_sync_token: Optional[str] = None
    #: Present when more pages remain.
    next_page_token: Optional[str] = None


@dataclass
class RemoteEventRef:
    """What a write returns: how to address and version the event next time."""
    remote_id: str
    remote_etag: Optional[str] = None
    #: The iCalUID the provider assigned. Load-bearing on a create: it is what
    #: the event will come back as on the next sync, and a local row still
    #: carrying our invented uid would not match it — so the event we just
    #: pushed would return as a second, duplicate copy.
    ical_uid: Optional[str] = None


# ---- the interface ----------------------------------------------------------

@runtime_checkable
class CalendarProvider(Protocol):
    """
    One external calendar service.

    Implementations are stateless singletons registered in `REGISTRY`; every
    method takes the credentials it needs rather than holding them, so nothing
    here caches a token across households.
    """

    name: str
    #: Whether `two_way` is honest for this provider. A source may only be set
    #: `two_way` when its provider says yes — otherwise `direction` promises an
    #: edit will reach the calendar when nothing implements that.
    supports_writeback: bool

    def configured(self) -> Optional[str]:
        """None when usable; otherwise why not, phrased for the person fixing it."""

    # -- authorization --
    def authorize_url(self, *, state: str, redirect_uri: str,
                      code_challenge: Optional[str] = None,
                      login_hint: Optional[str] = None) -> str: ...

    async def exchange(self, *, code: str, redirect_uri: str,
                       code_verifier: Optional[str] = None) -> TokenSet: ...

    async def refresh(self, *, refresh_token: str) -> TokenSet: ...

    async def revoke(self, *, token: str) -> None: ...

    # -- reading --
    async def list_calendars(self, *, access_token: str) -> list[RemoteCalendar]: ...

    async def fetch_page(self, *, access_token: str, remote_id: str,
                         sync_token: Optional[str] = None,
                         page_token: Optional[str] = None,
                         default_tz: str = "UTC") -> ProviderPage: ...

    # -- writing --
    def event_payload(self, event: CalendarEvent) -> dict:
        """A local event as this provider's JSON body."""

    async def create_event(self, *, access_token: str, remote_id: str,
                           payload: dict) -> RemoteEventRef: ...

    async def update_event(self, *, access_token: str, remote_id: str,
                           event_remote_id: str, payload: dict,
                           etag: Optional[str] = None) -> RemoteEventRef: ...

    async def delete_event(self, *, access_token: str, remote_id: str,
                           event_remote_id: str,
                           etag: Optional[str] = None) -> None: ...


#: provider name -> implementation. Populated at import of each provider module;
#: `get()` is the only supported way in, so a typo is an error rather than a
#: silently absent integration.
REGISTRY: dict[str, CalendarProvider] = {}


def register(provider: CalendarProvider) -> CalendarProvider:
    REGISTRY[provider.name] = provider
    return provider


def get(name: Optional[str]) -> Optional[CalendarProvider]:
    return REGISTRY.get((name or "").strip().lower())


def supports_writeback(name: Optional[str]) -> bool:
    provider = get(name)
    return bool(provider and provider.supports_writeback)
