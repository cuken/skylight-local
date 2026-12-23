"""
SQLAlchemy models for skylight-local.

Field names deliberately mirror the wire format documented in
`reference/API-REFERENCE.md`, so serialisation stays a thin translation rather than a
mapping exercise.
"""
from __future__ import annotations

import datetime as dt
import secrets
from typing import Optional

from sqlalchemy import (
    Boolean, DateTime, Float, ForeignKey, Integer, String, Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def new_token() -> str:
    """36 chars, matching upstream's token length."""
    return secrets.token_urlsafe(27)[:36]


class Household(Base):
    __tablename__ = "households"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(120), default="Home")
    timezone: Mapped[str] = mapped_column(String(64), default="America/New_York")
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_now)

    # Premium add-on toggles live on household_config upstream. The column
    # names keep the upstream `disney_` wire/DB spelling (see household_config).
    disney_profile_pictures: Mapped[bool] = mapped_column(Boolean, default=False)
    disney_screensaver: Mapped[bool] = mapped_column(Boolean, default=False)

    # What the *panel* may do with rewards (#114). Nullable on purpose: null
    # means "whatever the deployment is configured for", so an install that
    # never touches these behaves exactly as it did when they were env-only,
    # and there is nothing to migrate. Read through
    # `services.household.device_permissions`, never `settings.*` directly —
    # a fallback implemented at each call site is a fallback implemented three
    # different ways.
    device_can_edit_rewards: Mapped[Optional[bool]] = mapped_column(Boolean)
    device_can_adjust_points: Mapped[Optional[bool]] = mapped_column(Boolean)

    #: Which Harris Teeter the household shops at (#137).
    #:
    #: A store id rather than an address, deliberately. Price, size and
    #: availability are all per-location on Kroger's API, so the store *is* the
    #: setting; an address would only ever be a way of finding one. Null means
    #: nobody has chosen yet, and the hand-off says so rather than guessing a
    #: default and quoting prices from a shop three states away.
    kroger_location_id: Mapped[Optional[str]] = mapped_column(String(24))
    kroger_location_name: Mapped[Optional[str]] = mapped_column(String(160))

    frames: Mapped[list["Frame"]] = relationship(back_populates="household")


class ActivationCode(Base):
    """Single-use pairing code consumed by POST /hq/frames/bind."""
    __tablename__ = "activation_codes"
    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(16), unique=True, index=True)
    household_id: Mapped[int] = mapped_column(ForeignKey("households.id"))
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_now)
    expires_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime(timezone=True))
    consumed_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime(timezone=True))


class GeocodeCache(Base):
    """
    One answer per distinct location string, kept forever (#197).

    The cache is the point of the design, not an optimisation bolted on. A
    household's events land on a handful of real places -- the school, the pool,
    one field -- so caching on the normalised string collapses hundreds of
    events into dozens of lookups *ever*. That is what keeps a hosted geocoder
    inside its usage policy, and what keeps the number of addresses leaving this
    network to a few dozen rather than one per event per refetch.

    Rows are household-scoped even though an address means the same thing
    everywhere: a shared table would let one household learn which places
    another has events at, by timing a lookup that returns instantly.

    A miss is cached too, as `found = False`. Without that, an address the
    geocoder cannot resolve is retried on every single poll forever.
    """
    __tablename__ = "geocode_cache"
    __table_args__ = (UniqueConstraint("household_id", "query"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    household_id: Mapped[int] = mapped_column(ForeignKey("households.id"), index=True)
    #: The normalised location string — lowercased and whitespace-collapsed, so
    #: "Main St" and "main  st" are one lookup rather than two.
    query: Mapped[str] = mapped_column(String(512), index=True)
    latitude: Mapped[Optional[float]] = mapped_column(Float)
    longitude: Mapped[Optional[float]] = mapped_column(Float)
    #: False records a lookup that ran and found nothing, which is a different
    #: fact from "not looked up" and has to survive restarts.
    found: Mapped[bool] = mapped_column(Boolean, default=False)
    #: What was actually sent, which is deliberately coarser than `query` --
    #: roughly "city, state zip". Recorded so a coarse hit is visibly coarse
    #: rather than silently pretending to be the building, and so "why is this
    #: event's weather from the next town" is answerable without guesswork.
    asked: Mapped[Optional[str]] = mapped_column(String(512))
    provider: Mapped[Optional[str]] = mapped_column(String(32))
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_now)


class Frame(Base):
    """A device. Upstream calls these 'frames' regardless of product."""
    __tablename__ = "frames"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(80), unique=True, index=True)
    household_id: Mapped[int] = mapped_column(ForeignKey("households.id"))
    token: Mapped[str] = mapped_column(String(64), default=new_token, index=True)
    released: Mapped[bool] = mapped_column(Boolean, default=False)

    timezone: Mapped[Optional[str]] = mapped_column(String(64))
    category_id: Mapped[Optional[int]] = mapped_column(Integer)

    # Display / behaviour settings, names as sent on the wire.
    brightness: Mapped[int] = mapped_column(Integer, default=255)
    slideshow_speed: Mapped[int] = mapped_column(Integer, default=10)
    slideshow_style: Mapped[int] = mapped_column(Integer, default=0)
    sleeps_at: Mapped[Optional[str]] = mapped_column(String(16))
    wakes_at: Mapped[Optional[str]] = mapped_column(String(16))
    currently_sleeping: Mapped[bool] = mapped_column(Boolean, default=False)
    sleep_mode_on: Mapped[bool] = mapped_column(Boolean, default=False)
    sleep_mode: Mapped[str] = mapped_column(String(24), default="screen_off")
    sleep_sound: Mapped[Optional[str]] = mapped_column(String(48))
    sleep_sound_volume: Mapped[int] = mapped_column(Integer, default=70)
    start_sound: Mapped[bool] = mapped_column(Boolean, default=False)
    show_caption: Mapped[bool] = mapped_column(Boolean, default=True)
    show_heart: Mapped[bool] = mapped_column(Boolean, default=True)
    blur_effect: Mapped[bool] = mapped_column(Boolean, default=True)
    current_album_id: Mapped[Optional[int]] = mapped_column(Integer)
    side_by_side: Mapped[bool] = mapped_column(Boolean, default=False)
    nightlight: Mapped[bool] = mapped_column(Boolean, default=False)
    nightlight_brightness: Mapped[int] = mapped_column(Integer, default=65)
    nightlight_color: Mapped[str] = mapped_column(String(24), default="off")

    # Calendar display preferences (Settings > Calendar).
    start_week_on: Mapped[str] = mapped_column(String(10), default="sunday")
    shade_weekends: Mapped[bool] = mapped_column(Boolean, default=False)
    dim_past_events: Mapped[bool] = mapped_column(Boolean, default=False)
    color_code_multi_profile_events: Mapped[bool] = mapped_column(Boolean, default=False)
    show_countdowns: Mapped[str] = mapped_column(String(24), default="always")
    schedule_view_days: Mapped[int] = mapped_column(Integer, default=3)

    task_due_notifications: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_now)

    #: When this device last authenticated, stamped in `auth.current_frame`.
    #:
    #: The device list previously had no way to age itself: `status_reports` is
    #: the only thing that recorded contact and the device has never written one
    #: (0 rows for every frame ever), so every device looked equally alive. A
    #: household then accumulates one row per activation and nobody dares prune
    #: it — which is exactly how this one reached seven frames for two real
    #: devices (#80). `released` cannot substitute: it means the *opposite* of
    #: old, since the client sends `release` for the binding it is taking up.
    last_seen_at: Mapped[Optional[dt.datetime]] = mapped_column(
        DateTime(timezone=True))
    #: Where it last spoke to us from, paired with `PushDevice.registered_ip`
    #: to notice a frame that is authenticating happily and receiving nothing
    #: (#195). Written on the same schedule as `last_seen_at`.
    last_seen_ip: Mapped[Optional[str]] = mapped_column(String(45))

    #: Hidden from the phone app's frame list (`POST /api/frames/{f}/hide`).
    #:
    #: Deliberately **not** `released`, which already means something else and
    #: is load-bearing: the client sends `release` for the binding it is *taking
    #: up*, so treating a hide as a release would unbind a live device. Hiding
    #: is a view preference and touches nothing but the listing.
    hidden: Mapped[bool] = mapped_column(Boolean, default=False)

    household: Mapped[Household] = relationship(back_populates="frames")


class Category(Base):
    """Family member + colour + calendar-source binding. The spine of the model."""
    __tablename__ = "categories"
    id: Mapped[int] = mapped_column(primary_key=True)
    household_id: Mapped[int] = mapped_column(ForeignKey("households.id"), index=True)
    label: Mapped[str] = mapped_column(String(80))
    color: Mapped[str] = mapped_column(String(16), default="#6E9BE0")
    selected_for_chore_chart: Mapped[bool] = mapped_column(Boolean, default=True)
    linked_to_profile: Mapped[bool] = mapped_column(Boolean, default=True)
    position: Mapped[int] = mapped_column(Integer, default=0)
    avatar_url: Mapped[Optional[str]] = mapped_column(String(512))

    #: Which web-app account *is* this person, if any.
    #:
    #: Matched against the token's `preferred_username`, so the web app can say
    #: "you are Casey" rather than treating every signed-in user as an
    #: anonymous administrator of everyone's data.
    #:
    #: Stored as the username rather than the OIDC `sub`: the subject is the
    #: stabler identifier, but it is an opaque UUID nobody can look up while
    #: setting the link. Renaming a user in the realm therefore breaks the
    #: link — visibly, and repaired by re-linking.
    #:
    #: Null is the normal state. A profile is a family member on a wall panel;
    #: most of them will never have an account.
    web_username: Mapped[Optional[str]] = mapped_column(String(160))
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_now)


class CalendarAccount(Base):
    """
    One linked external calendar account — a Google login, say — from which any
    number of `SourceCalendar` rows are imported.

    The account holds the credentials; the source calendars hold the per-calendar
    settings (which profile, what colour, when it last synced). That split is not
    ours: `CalendarsResponse.CalendarData.Attributes.ActiveCalendar` in
    `api-schemas.json` carries `name`, `id`, `role` and `editable` **per
    calendar**, so the client already models a single account exposing several
    calendars with different permissions.

    `access_token` and `refresh_token` are ciphertext — see `crypto.py`. They are
    never returned through either API in any form, redacted or otherwise.
    """
    __tablename__ = "calendar_accounts"
    id: Mapped[int] = mapped_column(primary_key=True)
    household_id: Mapped[int] = mapped_column(ForeignKey("households.id"), index=True)
    provider: Mapped[str] = mapped_column(String(32))           # google|microsoft|apple
    #: The provider's own stable identifier for the account, so reconnecting the
    #: same Google login updates the row instead of creating a duplicate.
    external_id: Mapped[Optional[str]] = mapped_column(String(255), index=True)
    email: Mapped[Optional[str]] = mapped_column(String(160))
    display_name: Mapped[Optional[str]] = mapped_column(String(160))
    #: The profile that connected this account, when the person who did it had
    #: one linked. It is what makes the account *theirs* — see
    #: `services.calendar_accounts.may_manage`. Null means nobody claimed it, so
    #: it belongs to the household and ordinary household management applies.
    owner_profile_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("categories.id"), index=True)

    access_token: Mapped[Optional[str]] = mapped_column(Text)    # encrypted
    refresh_token: Mapped[Optional[str]] = mapped_column(Text)   # encrypted
    token_expires_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime(timezone=True))
    scopes: Mapped[Optional[str]] = mapped_column(Text)          # space separated

    #: active | needs_reauth | revoked. `needs_reauth` stops the scheduler
    #: retrying: hammering an auth endpoint with a dead refresh token is how
    #: accounts get locked.
    status: Mapped[str] = mapped_column(String(24), default="active")
    last_error: Mapped[Optional[str]] = mapped_column(Text)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime(timezone=True))


class OAuthState(Base):
    """
    One in-flight `connect` handshake.

    A table rather than process memory for two reasons: the browser round trip
    has to survive a restart (the container gets replaced often enough), and
    single-use has to be *enforceable* — an in-memory set gives you no way to
    prove a state was consumed exactly once.

    Bound to the household and to the principal that started it, so a state
    token leaked out of one browser cannot be redeemed to attach an account to
    somebody else's household.
    """
    __tablename__ = "oauth_states"
    id: Mapped[int] = mapped_column(primary_key=True)
    state: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    household_id: Mapped[int] = mapped_column(ForeignKey("households.id"))
    subject: Mapped[Optional[str]] = mapped_column(String(160))
    provider: Mapped[str] = mapped_column(String(32))
    code_verifier: Mapped[Optional[str]] = mapped_column(String(128))
    redirect_uri: Mapped[str] = mapped_column(Text)
    #: Where to send the browser once the callback completes. Kept here rather
    #: than round-tripped through the provider so it cannot be used as an open
    #: redirect by anyone who can craft a callback URL.
    return_to: Mapped[Optional[str]] = mapped_column(Text)
    expires_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True))
    consumed_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_now)


class SourceCalendar(Base):
    __tablename__ = "source_calendars"
    id: Mapped[int] = mapped_column(primary_key=True)
    household_id: Mapped[int] = mapped_column(ForeignKey("households.id"), index=True)
    provider: Mapped[str] = mapped_column(String(32))          # google|icloud|outlook|webcal|teamsnap
    email: Mapped[Optional[str]] = mapped_column(String(160))
    url: Mapped[Optional[str]] = mapped_column(Text)
    direction: Mapped[str] = mapped_column(String(12), default="one_way")
    category_id: Mapped[Optional[int]] = mapped_column(ForeignKey("categories.id"))
    default_for_new_events: Mapped[bool] = mapped_column(Boolean, default=False)
    last_synced_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime(timezone=True))

    # ---- account-backed sources (#56) --------------------------------------
    #: Null for the URL-fetched providers (`ics`, `webcal`), which need no login.
    calendar_account_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("calendar_accounts.id"), index=True)
    #: The provider's id for this specific calendar, e.g. a Google calendar id.
    remote_id: Mapped[Optional[str]] = mapped_column(String(255))
    #: The calendar's own name, as the provider shows it. Distinct from `email`,
    #: which is the *account* -- one login exposes many calendars, so falling
    #: back to the account address labels every one of them identically.
    display_name: Mapped[Optional[str]] = mapped_column(String(160))
    #: The delta cursor. Google's `nextSyncToken`; Graph's `deltaLink` later.
    #: A `410` means it expired — drop it and re-enumerate, which is normal.
    sync_token: Mapped[Optional[str]] = mapped_column(Text)
    color: Mapped[Optional[str]] = mapped_column(String(16))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    sync_interval_minutes: Mapped[Optional[int]] = mapped_column(Integer)
    last_error: Mapped[Optional[str]] = mapped_column(Text)
    #: Drives the scheduler's backoff. A calendar failing for two days should say
    #: so in the UI rather than just looking empty.
    consecutive_failures: Mapped[int] = mapped_column(Integer, default=0)
    last_attempt_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime(timezone=True))


class CalendarWriteback(Base):
    """
    An outbox row: a local change waiting to be pushed to the provider.

    Write-back is queued rather than done inline because the two alternatives are
    both wrong. Pushing during the request makes a calendar edit on a wall panel
    block on Google being reachable — and fail the edit when it isn't. Pushing
    on a fire-and-forget task loses the change entirely when the internet is
    down, which is precisely when someone will not notice.

    A pending row also **suppresses inbound overwrites** for its event
    (`services.calendar_writeback.pending_event_ids`). Without that, a poll
    landing between the edit and the push reverts the edit — which is the exact
    bug `two_way` has today, just arriving faster.
    """
    __tablename__ = "calendar_writebacks"
    id: Mapped[int] = mapped_column(primary_key=True)
    household_id: Mapped[int] = mapped_column(ForeignKey("households.id"), index=True)
    source_calendar_id: Mapped[int] = mapped_column(
        ForeignKey("source_calendars.id"), index=True)
    #: Null once the event is gone locally — a delete has to survive its row.
    event_id: Mapped[Optional[int]] = mapped_column(Integer, index=True)
    operation: Mapped[str] = mapped_column(String(16))          # create|update|delete
    #: The provider's event id. Absent on a create until the insert returns one.
    remote_id: Mapped[Optional[str]] = mapped_column(String(255))
    #: For `If-Match`, so a push cannot silently clobber an upstream change made
    #: since we last read the event.
    remote_etag: Mapped[Optional[str]] = mapped_column(String(255))
    #: The event as JSON at enqueue time. A delete carries none.
    payload: Mapped[Optional[str]] = mapped_column(Text)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[Optional[str]] = mapped_column(Text)
    #: pending | done | conflict | failed
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_now)
    completed_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime(timezone=True))


class CalendarEvent(Base):
    __tablename__ = "calendar_events"
    id: Mapped[int] = mapped_column(primary_key=True)
    household_id: Mapped[int] = mapped_column(ForeignKey("households.id"), index=True)
    uid: Mapped[str] = mapped_column(String(255), index=True)
    summary: Mapped[str] = mapped_column(String(512))
    description: Mapped[Optional[str]] = mapped_column(Text)
    location: Mapped[Optional[str]] = mapped_column(String(512))
    #: Where `location` is, once somebody has looked it up (#197). The frame
    #: fetches that spot's weather from OpenWeatherMap itself, so coordinates
    #: are the whole of what it needs from us.
    #:
    #: **Null, never 0.0, when unknown.** The client discards a coordinate pair
    #: that is exactly zero -- null island is off West Africa and is what an
    #: unset float looks like -- so a default of 0 would read as "geocoded to
    #: the Atlantic" rather than "not geocoded".
    latitude: Mapped[Optional[float]] = mapped_column(Float)
    longitude: Mapped[Optional[float]] = mapped_column(Float)
    #: Whether a lookup has been made, separate from whether it found anything.
    #: Without it an address the geocoder cannot resolve is indistinguishable
    #: from one nobody has tried, and the frame asks again on every poll.
    geocoding_attempted: Mapped[bool] = mapped_column(Boolean, default=False)
    starts_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), index=True)
    ends_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime(timezone=True))
    all_day: Mapped[bool] = mapped_column(Boolean, default=False)
    timezone: Mapped[Optional[str]] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(24), default="approved")
    rrule: Mapped[Optional[str]] = mapped_column(Text)           # RFC 5545
    master_id: Mapped[Optional[int]] = mapped_column(Integer, index=True)
    recurrence_id: Mapped[Optional[dt.datetime]] = mapped_column(DateTime(timezone=True))
    invited_emails: Mapped[Optional[str]] = mapped_column(Text)  # comma separated
    countdown_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    source_calendar_id: Mapped[Optional[int]] = mapped_column(ForeignKey("source_calendars.id"))
    editable: Mapped[bool] = mapped_column(Boolean, default=True)
    reminder_minutes: Mapped[Optional[int]] = mapped_column(Integer)
    #: The provider's own event id — **not** `uid`, which is the iCalUID. Google
    #: gives an override the same iCalUID as its master, so `uid` cannot address
    #: a single instance; `events.patch` and `events.delete` need this one.
    remote_id: Mapped[Optional[str]] = mapped_column(String(255))
    #: Provider etag at last read, sent back as `If-Match` on write-back.
    remote_etag: Mapped[Optional[str]] = mapped_column(String(255))
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_now)


class EventCategory(Base):
    """Events are multi-profile; this is the join."""
    __tablename__ = "event_categories"
    __table_args__ = (UniqueConstraint("event_id", "category_id"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[int] = mapped_column(ForeignKey("calendar_events.id"), index=True)
    category_id: Mapped[int] = mapped_column(ForeignKey("categories.id"), index=True)


class Chore(Base):
    """
    Chores/tasks.

    `group` and `series` matter: assigning one chore to N people creates N rows
    that still know they belong together. Retrofitting this is painful.
    """
    __tablename__ = "chores"
    id: Mapped[int] = mapped_column(primary_key=True)
    household_id: Mapped[int] = mapped_column(ForeignKey("households.id"), index=True)
    #: Null means Up For Grabs — nobody has taken it yet (#158).
    #:
    #: Nullable because that is what the state *is*, rather than a flag beside a
    #: mandatory owner. The device already reads it this way: a chore whose
    #: `relationships.category` does not resolve is rendered as Up For Grabs, so
    #: an unassigned chore and a null category are the same fact.
    category_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("categories.id"), index=True, nullable=True)
    group: Mapped[Optional[str]] = mapped_column(String(64), index=True)   # one assignment across profiles
    series: Mapped[Optional[str]] = mapped_column(String(64), index=True)  # one recurring definition
    summary: Mapped[str] = mapped_column(String(512))
    description: Mapped[Optional[str]] = mapped_column(Text)
    emoji: Mapped[Optional[str]] = mapped_column(String(16))
    kind: Mapped[str] = mapped_column(String(16), default="anytime")  # timed|allday|anytime
    start: Mapped[Optional[dt.datetime]] = mapped_column(DateTime(timezone=True), index=True)
    start_time: Mapped[Optional[str]] = mapped_column(String(16))
    status: Mapped[str] = mapped_column(String(16), default="pending")  # pending|completed|skipped
    completed_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime(timezone=True))
    recurring: Mapped[bool] = mapped_column(Boolean, default=False)
    recurrence_set: Mapped[Optional[str]] = mapped_column(Text)   # RFC 5545
    recurring_until: Mapped[Optional[dt.datetime]] = mapped_column(DateTime(timezone=True))
    repeats_on_completed: Mapped[bool] = mapped_column(Boolean, default=False)
    up_for_grabs: Mapped[bool] = mapped_column(Boolean, default=False)
    star_value: Mapped[int] = mapped_column(Integer, default=0)
    is_late: Mapped[bool] = mapped_column(Boolean, default=False)
    routine_block: Mapped[Optional[str]] = mapped_column(String(16))  # morning|afternoon|evening
    position: Mapped[int] = mapped_column(Integer, default=0)
    in_task_box: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_now)


class ListModel(Base):
    __tablename__ = "lists"
    id: Mapped[int] = mapped_column(primary_key=True)
    household_id: Mapped[int] = mapped_column(ForeignKey("households.id"), index=True)
    label: Mapped[str] = mapped_column(String(160))
    color: Mapped[str] = mapped_column(String(16), default="#6E9BE0")
    kind: Mapped[str] = mapped_column(String(16), default="shopping")  # shopping|to_do (wire values; grocery/other are input aliases)
    hide_on_device: Mapped[bool] = mapped_column(Boolean, default=False)
    draft: Mapped[bool] = mapped_column(Boolean, default=False)
    default_grocery_list: Mapped[bool] = mapped_column(Boolean, default=False)
    position: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_now)


class ListItem(Base):
    __tablename__ = "list_items"
    id: Mapped[int] = mapped_column(primary_key=True)
    list_id: Mapped[int] = mapped_column(ForeignKey("lists.id"), index=True)
    label: Mapped[str] = mapped_column(String(512))
    status: Mapped[str] = mapped_column(String(16), default="pending")
    section: Mapped[Optional[str]] = mapped_column(String(120))
    position: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_now)


class MealCategory(Base):
    __tablename__ = "meal_categories"
    id: Mapped[int] = mapped_column(primary_key=True)
    household_id: Mapped[int] = mapped_column(ForeignKey("households.id"), index=True)
    label: Mapped[str] = mapped_column(String(80))
    color: Mapped[str] = mapped_column(String(16), default="#E5A263")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    position: Mapped[int] = mapped_column(Integer, default=0)


class Recipe(Base):
    """Lives in the Recipe Box, independent of any date."""
    __tablename__ = "recipes"
    mealie_id: Mapped[Optional[str]] = mapped_column(String(36))
    id: Mapped[int] = mapped_column(primary_key=True)
    household_id: Mapped[int] = mapped_column(ForeignKey("households.id"), index=True)
    summary: Mapped[str] = mapped_column(String(512))
    description: Mapped[Optional[str]] = mapped_column(Text)
    ingredients: Mapped[Optional[str]] = mapped_column(Text)
    meal_category_id: Mapped[Optional[int]] = mapped_column(ForeignKey("meal_categories.id"))
    draft: Mapped[bool] = mapped_column(Boolean, default=False)
    #: A model read this off a page that published no schema.org markup (#132).
    #: Recorded so the UI can say the fields were inferred rather than parsed,
    #: and so a wrong ingredient is traceable to a guess rather than to a
    #: contract the site actually published.
    inferred: Mapped[bool] = mapped_column(Boolean, default=False)
    inferred_by: Mapped[Optional[str]] = mapped_column(String(120))
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_now)


class Sitting(Base):
    """A recipe placed on a date. Carries its own rrule, same as events."""
    __tablename__ = "sittings"
    request_id: Mapped[Optional[str]] = mapped_column(String(36))
    id: Mapped[int] = mapped_column(primary_key=True)
    household_id: Mapped[int] = mapped_column(ForeignKey("households.id"), index=True)
    recipe_id: Mapped[Optional[int]] = mapped_column(ForeignKey("recipes.id"))
    meal_category_id: Mapped[Optional[int]] = mapped_column(ForeignKey("meal_categories.id"))
    summary: Mapped[str] = mapped_column(String(512))
    description: Mapped[Optional[str]] = mapped_column(Text)
    note: Mapped[Optional[str]] = mapped_column(Text)
    date: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), index=True)
    rrule: Mapped[Optional[str]] = mapped_column(Text)
    recurring: Mapped[bool] = mapped_column(Boolean, default=False)
    draft: Mapped[bool] = mapped_column(Boolean, default=False)


class Reward(Base):
    __tablename__ = "rewards"
    id: Mapped[int] = mapped_column(primary_key=True)
    household_id: Mapped[int] = mapped_column(ForeignKey("households.id"), index=True)
    name: Mapped[str] = mapped_column(String(255))
    description: Mapped[Optional[str]] = mapped_column(Text)
    emoji_icon: Mapped[Optional[str]] = mapped_column(String(16))
    point_value: Mapped[int] = mapped_column(Integer, default=10)
    respawn_on_redemption: Mapped[bool] = mapped_column(Boolean, default=True)
    origin: Mapped[str] = mapped_column(String(32), default="custom")
    category_id: Mapped[Optional[int]] = mapped_column(ForeignKey("categories.id"))
    redeemed_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime(timezone=True))


class RewardPoint(Base):
    """Ledger, not a running total — so history is auditable."""
    __tablename__ = "reward_points"
    id: Mapped[int] = mapped_column(primary_key=True)
    household_id: Mapped[int] = mapped_column(ForeignKey("households.id"), index=True)
    category_id: Mapped[int] = mapped_column(ForeignKey("categories.id"), index=True)
    delta: Mapped[int] = mapped_column(Integer)
    reason: Mapped[Optional[str]] = mapped_column(String(255))
    chore_id: Mapped[Optional[int]] = mapped_column(ForeignKey("chores.id"))
    reward_id: Mapped[Optional[int]] = mapped_column(ForeignKey("rewards.id"))
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_now)


class Message(Base):
    """Photo/push channel. Acknowledged with a sync token."""
    __tablename__ = "messages"
    id: Mapped[int] = mapped_column(primary_key=True)
    household_id: Mapped[int] = mapped_column(ForeignKey("households.id"), index=True)
    asset_url: Mapped[Optional[str]] = mapped_column(Text)
    asset_type: Mapped[str] = mapped_column(String(24), default="photo")
    caption: Mapped[Optional[str]] = mapped_column(Text)
    from_email: Mapped[Optional[str]] = mapped_column(String(160))
    album_ids: Mapped[Optional[str]] = mapped_column(String(255))
    sync_token: Mapped[Optional[str]] = mapped_column(String(64), index=True)
    acknowledged_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime(timezone=True))
    destroyed: Mapped[bool] = mapped_column(Boolean, default=False)
    liked: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_now)


class Album(Base):
    """
    A photo album. `kind` mirrors upstream's grouping and drives the Photos tab;
    `exclude_from_slideshow` is the only field the device can PATCH.
    """
    __tablename__ = "albums"
    id: Mapped[int] = mapped_column(primary_key=True)
    household_id: Mapped[int] = mapped_column(ForeignKey("households.id"), index=True)
    title: Mapped[str] = mapped_column(String(160))
    kind: Mapped[str] = mapped_column(String(32), default="custom")
    exclude_from_slideshow: Mapped[bool] = mapped_column(Boolean, default=False)
    position: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_now)


class DeviceAuthorization(Base):
    """
    One in-flight OAuth 2.0 device-authorization grant (RFC 8628).

    The device POSTs /oauth/authorize_device, gets a device_code + user_code,
    then polls /oauth/token until the grant is approved. The frame shows the
    user_code on screen and someone approves it from the web app's "Add a
    Device" -- see routers/oauth_device.py.

    `approved_at` is NULL until that happens. There is deliberately no
    `expires_at` here: an unapproved grant ages out against `created_at` via
    GRANT_TTL_SECONDS, which answers the same question without a migration.
    """
    __tablename__ = "device_authorizations"
    id: Mapped[int] = mapped_column(primary_key=True)
    device_code: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    user_code: Mapped[str] = mapped_column(String(16), index=True)
    household_id: Mapped[int] = mapped_column(ForeignKey("households.id"))
    frame_id: Mapped[Optional[int]] = mapped_column(ForeignKey("frames.id"))
    access_token: Mapped[Optional[str]] = mapped_column(String(64), index=True)
    refresh_token: Mapped[Optional[str]] = mapped_column(String(64))
    scope: Mapped[str] = mapped_column(String(120), default="")
    fingerprint: Mapped[Optional[str]] = mapped_column(String(160))
    hardware: Mapped[Optional[str]] = mapped_column(String(160))
    approved_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_now)


class GroceryAccount(Base):
    """
    A linked grocery account — today, Kroger (and so Harris Teeter) (#137).

    Separate from `CalendarAccount` rather than a `provider` value on it: they
    share a handshake and nothing else. A calendar account owns source calendars
    and a sync schedule; this owns a cart and a store, and conflating them would
    put six nullable columns on a table where they are meaningless.

    `access_token` and `refresh_token` are ciphertext, exactly as they are there
    — see `crypto.py`. A refresh token here is a standing grant to write to
    somebody's shopping cart, which is a smaller blast radius than a calendar
    and still not something to keep in plaintext in every backup snapshot.
    """
    __tablename__ = "grocery_accounts"
    id: Mapped[int] = mapped_column(primary_key=True)
    household_id: Mapped[int] = mapped_column(ForeignKey("households.id"), index=True)
    provider: Mapped[str] = mapped_column(String(32), default="kroger")

    access_token: Mapped[Optional[str]] = mapped_column(Text)    # encrypted
    refresh_token: Mapped[Optional[str]] = mapped_column(Text)   # encrypted
    token_expires_at: Mapped[Optional[dt.datetime]] = mapped_column(
        DateTime(timezone=True))
    scopes: Mapped[Optional[str]] = mapped_column(Text)

    #: active | needs_reauth. As on `CalendarAccount`, `needs_reauth` stops us
    #: retrying with a dead refresh token.
    status: Mapped[str] = mapped_column(String(24), default="active")
    last_error: Mapped[Optional[str]] = mapped_column(Text)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True),
                                                    default=_now)


class PushDevice(Base):
    """
    A device registered against our Pushy-compatible endpoint (#65).

    The client's SDK is pointed at us by DNS, registers, and then holds an MQTT
    connection whose **topic is its own token**. We mint both halves of the
    credential, so this table is the whole of the auth story: the broker asks us
    whether a username/password pair is valid and whether it may subscribe.

    `auth_key` is deliberately long. `PushyMqttConnection` logs
    `authKey.substring(0, 45)` on every connect, so a key shorter than 45
    characters raises `StringIndexOutOfBoundsException` inside the SDK before it
    ever reaches the broker — a failure that would look like a broker problem
    and is not one.
    """
    __tablename__ = "push_devices"
    id: Mapped[int] = mapped_column(primary_key=True)
    household_id: Mapped[int] = mapped_column(ForeignKey("households.id"), index=True)
    #: Username, client id, and topic name all at once — the SDK subscribes to
    #: the topic matching its own client id, which it sets to the token.
    token: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    auth_key: Mapped[str] = mapped_column(String(128))
    app_id: Mapped[Optional[str]] = mapped_column(String(64))
    android_id: Mapped[Optional[str]] = mapped_column(String(64))
    platform: Mapped[Optional[str]] = mapped_column(String(24))
    sdk: Mapped[Optional[int]] = mapped_column(Integer)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_now)
    last_seen_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime(timezone=True))
    #: Who registered, so an unsubscribed frame can be spotted (#195).
    #:
    #: `/register` is the Pushy SDK's call and carries no frame credential —
    #: there is nothing in it that says which frame it belongs to, and nothing
    #: in a frame's own requests that names its push token. The source address
    #: is the one fact both halves share, and for a wall-mounted device on a LAN
    #: it is stable. A heuristic, deliberately: see `services.push_health`.
    registered_ip: Mapped[Optional[str]] = mapped_column(String(45))


class StatusReport(Base):
    """Device telemetry. Genuinely useful for a wall device (eMMC health, uptime)."""
    __tablename__ = "status_reports"
    id: Mapped[int] = mapped_column(primary_key=True)
    frame_id: Mapped[Optional[int]] = mapped_column(ForeignKey("frames.id"), index=True)
    serial_number: Mapped[Optional[str]] = mapped_column(String(64), index=True)
    payload: Mapped[str] = mapped_column(Text)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_now)


# ---- models (#14, #127) -----------------------------------------------------

class LLMAccount(Base):
    """
    One model backend a household has linked — the local Ollama box, or later a
    hosted provider (#127).

    Deliberately the same shape as `CalendarAccount`, including the encryption
    rule: `api_key` is ciphertext (see `crypto.py`) and is never returned
    through either API in any form, redacted or otherwise. The justification is
    the same one, and if anything stronger — a calendar token reads somebody's
    schedule, an API key spends their money.

    `api_key` is nullable because the local provider genuinely has no secret;
    its whole credential is `base_url`. A schema that required a key would have
    made the one provider we actually run a special case.
    """
    __tablename__ = "llm_accounts"
    __table_args__ = (UniqueConstraint("household_id", "provider"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    household_id: Mapped[int] = mapped_column(ForeignKey("households.id"), index=True)
    #: Matches a key in `llm.base.REGISTRY`: local|opencode|anthropic|openai.
    provider: Mapped[str] = mapped_column(String(32))
    api_key: Mapped[Optional[str]] = mapped_column(Text)
    #: Overrides the deployment default. The only credential the local provider has.
    base_url: Mapped[Optional[str]] = mapped_column(String(255))
    #: ok | needs_link. Set to needs_link on `NeedsLink` and not retried — the
    #: fix is a person, and re-presenting a dead key is how keys get locked.
    status: Mapped[str] = mapped_column(String(24), default="ok")
    last_error: Mapped[Optional[str]] = mapped_column(Text)
    last_used_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_now)


class LLMBinding(Base):
    """
    Which model runs which feature, per household.

    One binding per `llm.base.LLMTask`, not one global model, because the three
    consumers want genuinely different things: Magic Import (#14) needs vision
    and does not care about latency, shopping match (#131) wants small and fast,
    recipe import (#132) is a text fallback that mostly never runs.

    A missing row is not an error — it means the feature is off for that
    household, which is the correct default for a feature that costs money or
    GPU time. Read it through `services.llm`, never by querying here, so the
    fallback exists once rather than at three call sites.
    """
    __tablename__ = "llm_bindings"
    __table_args__ = (UniqueConstraint("household_id", "task"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    household_id: Mapped[int] = mapped_column(ForeignKey("households.id"), index=True)
    #: `LLMTask` value — magic_import | shopping_match | recipe_import.
    task: Mapped[str] = mapped_column(String(32))
    provider: Mapped[str] = mapped_column(String(32))
    #: Provider-scoped model id, e.g. "gemma4:12b". Not validated against a list
    #: at write time beyond "the provider offers it now": a model can be deleted
    #: off the host afterwards, so `ModelUnavailable` at use time is a real case
    #: that has to be handled regardless, and a second check here would only
    #: give a false sense that it cannot happen.
    model: Mapped[str] = mapped_column(String(160))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_now)


class LLMRate(Base):
    """
    What a model costs, as published somewhere that keeps up.

    Rates are refreshed from a public table rather than typed in, because a
    hand-written price is wrong the moment a vendor changes one and nobody
    notices — which had already happened here: `claude-opus-4-5` is $5/$25 and
    was being costed at the `claude-opus-4` family rate of $15/$75, a threefold
    overcharge from a prefix that used to be right (#170).

    Stored per exact model id. Matching is by longest prefix at *read* time, so
    a dated id (`claude-haiku-4-5-20251001`) finds its family when the exact row
    is missing, but never inherits a sibling's price when its own row exists.
    """
    __tablename__ = "llm_rates"
    __table_args__ = (UniqueConstraint("provider", "model"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    provider: Mapped[str] = mapped_column(String(32), index=True)
    model: Mapped[str] = mapped_column(String(160))
    #: USD per million tokens. Stored per million rather than per token because
    #: that is how every vendor publishes them and how anybody checks them.
    input_per_million: Mapped[float] = mapped_column(Float)
    output_per_million: Mapped[float] = mapped_column(Float)
    #: Where it came from, so a wrong number can be traced rather than argued
    #: about. `builtin` for the seeded fallback.
    source: Mapped[str] = mapped_column(String(64), default="builtin")
    fetched_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), default=_now)


class LLMUsage(Base):
    """
    One model call, after the fact: what it was for, and what it cost.

    Written at the single choke point every feature goes through
    (`services.llm.run`), which is the only reason this is one table and not
    three half-implementations.

    **Tokens are recorded; money is not.** A price is an opinion that changes
    without warning and differs per account, so storing dollars would age badly
    and silently — a row written last month would keep asserting last month's
    rate as fact. Tokens are what actually happened, and cost is derived on
    read from a table that can be corrected.

    Failures are recorded too. A call that timed out still took time, still
    tells you a provider is struggling, and is exactly what somebody is looking
    for when they ask why a feature got slow.
    """
    __tablename__ = "llm_usage"
    id: Mapped[int] = mapped_column(primary_key=True)
    household_id: Mapped[int] = mapped_column(ForeignKey("households.id"), index=True)
    #: `LLMTask` value, so usage can be read per feature — "what is Magic
    #: Import costing us" is the question people actually ask.
    task: Mapped[str] = mapped_column(String(32), index=True)
    provider: Mapped[str] = mapped_column(String(32))
    #: Recorded as it was *then*. A household that switches models wants to see
    #: the switch in the history, not have it rewritten.
    model: Mapped[str] = mapped_column(String(160))
    input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    duration_ms: Mapped[int] = mapped_column(Integer, default=0)
    ok: Mapped[bool] = mapped_column(Boolean, default=True)
    #: Why it failed, trimmed. Null on success.
    error: Mapped[Optional[str]] = mapped_column(String(500))
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), default=_now, index=True)


# ---- Magic Import (#14) -----------------------------------------------------

class ImportBatch(Base):
    """
    One document submitted for extraction, and everything proposed from it.

    The batch exists because the review is **asynchronous and partial**. An
    emailed proposal is replied to twenty minutes or three days later, so
    something has to hold the proposal in the meantime; and accepting three of
    five items leaves the other two in a state that is neither live nor gone.
    Both are the same requirement, which is why there is one row per submission
    rather than per item.

    It is also the only thing that makes undo a real operation. A document
    produces events *and* chores *and* meals across four tables; "undo that
    import" is answerable only if something recorded which rows arrived
    together.
    """
    __tablename__ = "import_batches"
    id: Mapped[int] = mapped_column(primary_key=True)
    household_id: Mapped[int] = mapped_column(ForeignKey("households.id"), index=True)
    #: upload | email | signal — how it arrived, which decides how the proposal
    #: goes back.
    source: Mapped[str] = mapped_column(String(16), default="upload")
    #: Web subject or the From: address. Not an authorization decision on its
    #: own; see `reply_token`.
    submitted_by: Mapped[Optional[str]] = mapped_column(String(255))
    original_filename: Mapped[Optional[str]] = mapped_column(String(255))
    original_media_type: Mapped[Optional[str]] = mapped_column(String(80))
    #: extracting | proposed | committed | undone | failed
    status: Mapped[str] = mapped_column(String(16), default="extracting", index=True)
    error: Mapped[Optional[str]] = mapped_column(Text)
    #: Which model produced this, recorded per batch rather than read from the
    #: binding at review time — the binding can change between proposing and
    #: replying, and "which model got this wrong" is the first question asked.
    model_provider: Mapped[Optional[str]] = mapped_column(String(32))
    model_name: Mapped[Optional[str]] = mapped_column(String(160))
    #: The credential an emailed reply carries, in `import+<token>@`. Single-use
    #: and time-boxed: `From:` is a suggestion, so this is the actual authority.
    #: A reply may only accept, edit or reject items already proposed — never
    #: introduce new ones — which bounds what a forged reply can achieve to
    #: approving things the household was already looking at.
    reply_token: Mapped[Optional[str]] = mapped_column(String(64), unique=True, index=True)
    expires_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime(timezone=True))
    #: Where the proposal went, for channels that have no reply address.
    #:
    #: Signal identifies a message by its send timestamp -- there are no
    #: message ids -- and a reaction names the timestamp it is reacting to. So
    #: the thumbs-up that approves this batch arrives carrying the timestamp of
    #: the message we sent, and this is the only thing that can match it back.
    #: Stored as text because it is an opaque handle whose meaning belongs to
    #: the channel, not to us.
    reply_ref: Mapped[Optional[str]] = mapped_column(String(64), index=True)
    committed_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime(timezone=True))
    undone_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_now)

    items: Mapped[list["DraftItem"]] = relationship(
        back_populates="batch", cascade="all, delete-orphan")


class DraftItem(Base):
    """
    One thing the model proposed, in whatever domain it belongs to.

    Deliberately one table rather than four. A single flyer yields events,
    chores and meals together; they are reviewed in one screen, committed as one
    unit and undone as one unit, and a per-domain table would make every one of
    those a four-way join for no gain. `kind` says which service commits it and
    `payload` carries that domain's fields.

    `code` is what makes the email round-trip tractable. Each item is labelled
    `E1`, `C2` and so on in the proposal, so a reply is *diffed* against a known
    set rather than parsed from scratch: code present and unchanged is an
    accept, code present with different text is an edit, code absent is a
    reject. Matching ~8 known items is a different problem from open-ended
    extraction out of quoted text, signatures and mobile top-posting.

    `source_quote` is the line the model read this from. Captured at extraction
    because it costs nothing then and is the only way to tell a misreading from
    a hallucination afterwards.
    """
    __tablename__ = "draft_items"
    __table_args__ = (UniqueConstraint("batch_id", "code"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    batch_id: Mapped[int] = mapped_column(ForeignKey("import_batches.id"), index=True)
    #: Stable within a batch and printed in the proposal: E1, C1, L1, M1, R1.
    code: Mapped[str] = mapped_column(String(8))
    #: event | chore | list_item | meal | recipe
    kind: Mapped[str] = mapped_column(String(16))
    #: The domain payload as JSON. Not columns: five kinds with disjoint fields
    #: in one table is either a JSON blob or forty mostly-null columns, and the
    #: blob is never queried by field — it is read whole at commit.
    payload: Mapped[str] = mapped_column(Text)
    #: 0.0-1.0 as reported by the model. Drives pre-selection, not filtering:
    #: extraction is deliberately aggressive, so a low-confidence item is shown
    #: unticked rather than hidden. Proposing a maybe-chore costs one click;
    #: missing a real appointment costs the appointment.
    confidence: Mapped[float] = mapped_column(default=1.0)
    #: proposed | accepted | edited | rejected | committed | failed
    status: Mapped[str] = mapped_column(String(16), default="proposed", index=True)
    #: Where it landed, so undo can find it again.
    committed_type: Mapped[Optional[str]] = mapped_column(String(32))
    committed_id: Mapped[Optional[int]] = mapped_column(Integer)
    #: Why this item alone could not be committed, while its siblings were.
    error: Mapped[Optional[str]] = mapped_column(Text)
    source_quote: Mapped[Optional[str]] = mapped_column(Text)
    position: Mapped[int] = mapped_column(Integer, default=0)

    batch: Mapped["ImportBatch"] = relationship(back_populates="items")


class InboundSender(Base):
    """
    An address allowed to email documents into a household (#138).

    Submission only ever *proposes*, so an unknown sender is cheap to refuse and
    nothing is written by an unauthenticated message either way. The allowlist
    exists so a stranger who learns the address cannot fill somebody's review
    queue with rubbish, not because a submission is dangerous.

    Replies are a different matter and are **not** governed by this: `From:` is
    a suggestion, so a reply is authorised by `import_batches.reply_token` in
    the address it was sent to. Treating a matching `From:` as authority would
    make the allowlist a list of addresses worth spoofing.
    """
    __tablename__ = "inbound_senders"
    __table_args__ = (UniqueConstraint("household_id", "address"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    household_id: Mapped[int] = mapped_column(ForeignKey("households.id"), index=True)
    #: Stored lower-cased; compared exactly. No wildcards or domain matching —
    #: "anyone at this domain" is a much larger grant than it looks.
    #:
    #: For `channel="signal"` this is the sender's number in E.164, and the
    #: comparison means considerably more than it does for email: Signal
    #: authenticates its senders, so a matching number really is that account,
    #: where a matching `From:` is only a claim.
    address: Mapped[str] = mapped_column(String(255), index=True)
    #: email | signal — which transport this identity is on. An address and a
    #: phone number are not interchangeable, and an allowlist that ignored the
    #: distinction would let one channel's entry authorise the other.
    channel: Mapped[str] = mapped_column(String(16), default="email", index=True)
    label: Mapped[Optional[str]] = mapped_column(String(120))
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_now)


class MailboxConfig(Base):
    """
    The Magic Import mailbox, editable in Settings rather than by redeploy (#148).

    **One row, not one per household.** `inbound_mail.household_for_sender`
    looks up `inbound_senders` with no household filter, so a single mailbox
    already serves every household and routes by who sent the message. A
    per-household mailbox would break that routing for nothing.

    `password` is ciphertext (see `crypto.py`) and is never returned through
    either API in any form, redacted or otherwise. The justification is
    stronger than for a calendar token: this credential reads *every* message
    sent to the import address and can send as that mailbox.

    A stored row wins over the environment, which stays as the default — the
    same arrangement as `llm_accounts.base_url` over `settings.ollama_url`, so
    a deployment configured by env keeps working with nothing to migrate.
    """
    __tablename__ = "mailbox_config"
    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(255))
    password: Mapped[Optional[str]] = mapped_column(Text)
    imap_host: Mapped[str] = mapped_column(String(160), default="imap.gmail.com")
    imap_port: Mapped[int] = mapped_column(Integer, default=993)
    smtp_host: Mapped[str] = mapped_column(String(160), default="smtp.gmail.com")
    smtp_port: Mapped[int] = mapped_column(Integer, default=587)
    #: What households send to, and the base the reply token is built onto.
    #: Blank falls back to the mailbox itself, which works because Gmail does
    #: subaddressing natively.
    address: Mapped[Optional[str]] = mapped_column(String(255))
    folder: Mapped[str] = mapped_column(String(80), default="INBOX")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    #: ok | needs_credential. Set when a login is refused, so the card can say
    #: why polling stopped instead of looking merely quiet.
    status: Mapped[str] = mapped_column(String(24), default="ok")
    last_error: Mapped[Optional[str]] = mapped_column(Text)
    last_polled_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_now)


class User(Base):
    """
    A person who signs in from the **phone app**.

    The frame has never had one: a `Frame` is bound to a household by a token
    and every `/hq` request resolves the household through that binding, with
    nobody holding the credential. The phone app is the opposite shape — a
    person signs in and their membership decides which household they see — and
    `/api/user` is the first call it makes and the one it uses to decide the
    account is real (#252).

    **This is a projection of an identity, not a credential store.** There is no
    password column and there never should be one: authentication happens at
    Keycloak (or, in development, against the `static` web token), and this row
    exists only so the identity has a stable numeric id to hang `/api/user`,
    `sender_id` and future ownership off. Deleting a row here logs somebody out;
    it does not delete an account, because we do not hold one.

    `subject` is what the identity provider calls this person —
    `preferred_username`, falling back to `sub`. Stored rather than the opaque
    `sub` for the same reason `Category.web_username` is: it is the value a human
    can read and match against a profile link.
    """
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True)
    household_id: Mapped[int] = mapped_column(ForeignKey("households.id"), index=True)
    subject: Mapped[str] = mapped_column(String(160), unique=True, index=True)
    email: Mapped[Optional[str]] = mapped_column(String(255))
    #: What the account holder calls themselves, and their birthday. Written by
    #: `PUT /api/frames/{f}/profile` — the app's "edit owner profile" screen —
    #: and nothing else. Both nullable: the identity provider supplies neither,
    #: so an account that never opens that screen simply has none.
    name: Mapped[Optional[str]] = mapped_column(String(160))
    birthday: Mapped[Optional[str]] = mapped_column(String(16))
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_now)
    last_seen_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime(timezone=True))


class MobileAuthorization(Base):
    """
    One phone-app sign-in: the browser authorization-code grant, plus the tokens
    it produced (#254).

    Deliberately **not** `DeviceAuthorization`. That table models RFC 8628 — a
    device_code polled until a human approves it — and is bound to a `Frame`.
    This one models RFC 6749 §4.1 with PKCE, is bound to a `User`, and carries
    two different code exchanges at once:

      * `state`/`idp_verifier`/`code_challenge_at_idp` — **our** leg to Keycloak,
        where we are the client;
      * `code`/`code_challenge` — the **app's** leg to us, where we are the
        authorization server and must verify the app's `code_verifier`.

    Conflating the two is how a PKCE implementation ends up verifying a challenge
    against itself, so they are named for whose secret each one is.

    Row lifecycle: created at `/oauth/authorize` with no user; the callback fills
    `user_id`/`household_id` and mints `code`; `/oauth/token` consumes `code` and
    fills the tokens. A row with `consumed_at` set and no `access_token` is an
    abandoned sign-in and is safe to prune.
    """
    __tablename__ = "mobile_authorizations"
    id: Mapped[int] = mapped_column(primary_key=True)
    client_id: Mapped[str] = mapped_column(String(64))
    redirect_uri: Mapped[str] = mapped_column(Text)
    scope: Mapped[str] = mapped_column(String(120), default="")

    #: The app's PKCE challenge, verified against the `code_verifier` it sends
    #: to `/oauth/token`. S256 only — see `services/mobile_auth.py`.
    code_challenge: Mapped[str] = mapped_column(String(128))
    code_challenge_method: Mapped[str] = mapped_column(String(8), default="S256")
    #: The app's own `state`, echoed back on the redirect. Opaque to us.
    app_state: Mapped[Optional[str]] = mapped_column(Text)

    #: Our leg to the identity provider: the `state` we send it, and the PKCE
    #: verifier we keep. Null on the `static` development path, which has no
    #: identity provider to talk to.
    state: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    idp_verifier: Mapped[Optional[str]] = mapped_column(String(128))

    #: The authorization code we hand the app. Single-use: `consumed_at` is set
    #: the first time it is redeemed and a second redemption is refused.
    code: Mapped[Optional[str]] = mapped_column(String(64), index=True)
    code_issued_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime(timezone=True))
    consumed_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime(timezone=True))

    user_id: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"), index=True)
    household_id: Mapped[Optional[int]] = mapped_column(ForeignKey("households.id"))

    access_token: Mapped[Optional[str]] = mapped_column(String(64), index=True)
    refresh_token: Mapped[Optional[str]] = mapped_column(String(64), index=True)
    #: 86400 seconds after issue, matching the capture. The app refreshes rather
    #: than re-authorising on a cold start, so this expiring is routine.
    access_expires_at: Mapped[Optional[dt.datetime]] = mapped_column(
        DateTime(timezone=True))

    #: The `skylight_api_client_device_*` fields, which ride on the **token**
    #: request rather than authorize. Recorded because they are the only thing
    #: distinguishing two phones on one account.
    device_fingerprint: Mapped[Optional[str]] = mapped_column(String(160))
    device_platform: Mapped[Optional[str]] = mapped_column(String(32))
    device_name: Mapped[Optional[str]] = mapped_column(String(160))
    device_app_version: Mapped[Optional[str]] = mapped_column(String(32))

    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_now)


class TaskBoxItem(Base):
    """
    A saved task template — the phone app's Task Box (#255).

    `GET /api/frames/{f}/task_box/items` returns these, and they are created on
    the app's Add Task form by ticking "Save to Task Box". **That write is not
    captured**, so nothing here creates one from the phone yet; the table exists
    so the read has somewhere real to come from and so the web app can fill it.
    Attribute set is exactly what the capture returned.
    """
    __tablename__ = "task_box_items"
    id: Mapped[int] = mapped_column(primary_key=True)
    household_id: Mapped[int] = mapped_column(ForeignKey("households.id"), index=True)
    summary: Mapped[str] = mapped_column(String(255))
    emoji_icon: Mapped[Optional[str]] = mapped_column(String(16))
    routine: Mapped[bool] = mapped_column(Boolean, default=False)
    reward_points: Mapped[Optional[int]] = mapped_column(Integer)
    position: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=_now)
