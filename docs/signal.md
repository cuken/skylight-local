# Magic Import over Signal

Send the school newsletter to a bot on Signal, get back what it found, and
answer with 👍 — or say what to change in your own words.

```
YOU  <photo of the newsletter>
BOT  Found 3:
       [E1] Soccer practice — 2026-09-03 15:30
       [E2] Picture day — 2026-09-05
       [C1] Return permission slip   (unsure)

     👍 to add them, or tell me what to change.
YOU  make E1 4pm and drop the chore
BOT  Updated: …
YOU  👍
BOT  Added 2.
```

Tracking: **#287**.

## The bot needs a phone number, and that is the whole setup

Signal accounts *are* phone numbers. The bot needs one that is not already
registered with Signal, and this is the only part of this feature that cannot
be solved in code.

### "It only needs the number at setup" — half true

Registration takes one SMS or voice code. After that `signal-cli` holds the
account's own identity keys and **never touches the carrier again**. Day-to-day
operation does not need the number to still be yours, so a prepaid SIM you stop
topping up keeps working.

The half that is false is the dangerous half. The number remains the account's
identity forever, and carriers recycle numbers. Whoever is issued it next can
register Signal on it and **take the account over**. Princeton's recycled-number
study found 171 of 259 sampled numbers still tied to live accounts somewhere.

**If the number is ever going to lapse, turn on Signal's Registration Lock** —
a PIN required to re-register the account. Treat it as mandatory for the
setup-then-drop approach, not optional.

### What works

| Option | Registers | Survives | Notes |
|---|---|---|---|
| Prepaid SIM, kept active | reliably | indefinitely | ~$3–10/mo. The robust answer. |
| Prepaid SIM, then dormant | reliably | until recycled | Free after setup. **Registration Lock required.** |
| Twilio / VoIP | usually | indefinitely | Signal blocks some ranges. Try voice verification if SMS never arrives. |
| **Google Voice** | **no** | — | Tested. See below. |
| **Smartwatch number share** | **no** | — | See below. |

### Google Voice does not work — tested 2026-08-24

Not "hit and miss". It fails, and it fails in the shape most likely to waste an
afternoon: **Signal accepts the registration and never delivers the code.**

    POST /v1/register/{gv}  {"captcha": ...}                -> 201
    POST /v1/register/{gv}  {"use_voice": true}             -> 201
    ... clean session, fresh captcha, correct sequencing ...
    POST /v1/register/{gv}  {"captcha": ...}                -> 201
    POST /v1/register/{gv}  {"use_voice": true}  (+75s)     -> 201

**Four dispatch attempts across both channels. Nothing was ever delivered.**
No error anywhere in signal-cli's logs; a pending account written to disk each
time. The number was confirmed healthy in the same minute by texting it from a
handset — instant.

So Signal classifies the range as VoIP and silently declines to send while
still answering 201. There is nothing to retry and no setting to change; **the
success code is the trap.**

One genuinely useful thing came out of it, and it is not GV-specific. Voice
cannot be the *first* verification channel:

> Invalid verification method: Before requesting voice verification you need to
> request SMS verification and wait a minute.

So the voice fallback is always `register` → wait ≥60s → `register` with
`use_voice`. Worth knowing when a real number's SMS is slow, because reaching
for voice straight away just returns 400.

**A smartwatch "number share" line does not work.** Carrier number-sharing
gives the watch *your phone's* number; any distinct number on the bill cannot
receive SMS independently, so there is no second account to register.

Registration may also demand a CAPTCHA. Open Signal's registration page in a
browser, solve it, copy the `signalcaptcha://` URI and pass the token — they
expire within minutes, so do it in one sitting.

## Configuration

The channel is inert until both of these are set. The poller does not start,
and nothing else in the app notices.

```
SKYLIGHT_SIGNAL_API=http://signal-cli:8080     # the bridge
SKYLIGHT_SIGNAL_NUMBER=+15551234567            # the bot's own number
SKYLIGHT_SIGNAL_POLL=5                         # seconds; it is a conversation
SKYLIGHT_SIGNAL_POLL_ENABLED=1
```

`SKYLIGHT_SIGNAL_API` points at anything exposing signal-cli's REST shape —
`bbernhard/signal-cli-rest-api` is the usual one. Only four calls are used
(receive, send, react, fetch attachment), so a different bridge means
reimplementing those four in `services/signal.py` and nothing else.

### Running the bridge

Run it as a `signal-cli` service beside skylight-local (for example
`bbernhard/signal-cli-rest-api` in `json-rpc` mode).

- **Pin it by digest, not `latest`.** The container holds the account's
  identity keys; an image that changes under a restart is a bad way to find
  out a new signal-cli release migrated the account store.
- **Publish no ports.** Anything that can reach 8080 can send as the
  household's bot and read everything sent to it, so only skylight-local
  should talk to it, over a private Docker network.
- **One instance, local disk.** The account store is SQLite. Keep it on a
  local volume with a single writer; SQLite over a network filesystem with two
  writers is a reliable way to corrupt it.

Losing the bridge's data volume means re-registering the number from
scratch, CAPTCHA and all. Back it up with the rest of the stack.

## Who is allowed to talk to it

`inbound_senders`, with `channel = 'signal'`.

**The value is the sender's UUID, not their phone number.** Signal identifies
accounts by ACI, and `sourceNumber` comes back null on ordinary inbound
messages — an allowlist holding phone numbers matches nothing. Verified against
a live account on 2026-08-24:

```json
{"sourceNumber": null,
 "sourceUuid": "00000000-0000-4000-8000-000000000001",
 "sourceName": "Jordan Smith"}
```

The number is still accepted for any envelope that carries one, so a row may
hold either. To find somebody's UUID, have them message the bot and read it
off the receive payload:

```bash
curl -s "$SIGNAL_API/v1/receive/$BOT_NUMBER" | jq -r '.[].envelope.sourceUuid'
```

Then add it:

```bash
curl -X POST "$SKYLIGHT/api/v1/inbound_senders" \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"address": "<uuid>", "channel": "signal", "label": "Jordan"}'
```

The API validates per channel, so an email address on the Signal channel is a
422 rather than a row that silently never matches.

`sourceName` is the sender's profile name. It is useful for labelling a row and
is **never** an authorisation input — the sender chooses it.

An email entry does **not** authorise the Signal path and vice versa: an
address and an account identity are different grants, and one channel's
allowlist should never open the other.

The allowlist means more here than it does for email. `From:` is a claim anyone
can make — which is why an emailed *reply* is authorised by a token in the
address rather than by its sender — whereas Signal authenticates its senders,
so a matching number really is that account.

What bounds a reply is unchanged, and is the half that matters: a reply may
only accept, edit or drop items **already proposed**.

## How a reaction finds its proposal

Signal has no message ids. A message is identified by its **send timestamp**,
and a reaction names the timestamp it targets. So the timestamp of the proposal
we sent is stored on the batch as `import_batches.reply_ref`, and that is the
only thing that can match a thumbs-up back to a set of drafts.

An amendment re-sends the list, and the **new** message's timestamp replaces
the old one — the household is looking at the revised message, so that is what
their 👍 will target.

If the bridge accepts a send but reports no timestamp, the bot says so rather
than leaving somebody thumbs-upping into the void.

## What the emoji mean

- 👍 ✅ ✔️ 🎉 — add everything still on the list, **including the items marked
  `(unsure)`**. They are on screen when you react, so "yes" means the list you
  can see.
- 👎 ❌ 🚫 — drop the whole thing.
- Anything else — ignored, and not replied to. A laughing face is not consent,
  and being scolded for reacting normally would be worse than silence.

Taking a 👍 back does **not** undo: by the time the reaction is removed the
events exist. The bot says so instead of pretending.

## Edits are prose, not a diff

The emailed path works by sending the list back with the lines changed. Nobody
does that on a phone, so a message arriving while an import is open goes to
`magic_import.amend()`, which hands the words back to the model **with the
current drafts as context** and gets a verdict per code: keep, drop, or change.

It is keyed by `DraftItem.code`, and every code is checked against a real
draft. An amendment can edit or drop what is on the household's screen. **It
cannot add.** A model that returns a code nobody was shown has that entry
dropped — otherwise "make it 4pm" could smuggle in an item that never appeared,
and the next 👍 would commit it.

A field left null in an amendment means *unchanged*, not *cleared*.

## Asking it things

Four questions, answered from the database:

```
what's coming up / what are our plans this weekend
what's on the grocery list
what chores are left
what's for dinner
when does Quinn's swim class start up again
```

### What it costs

**A model never sees the household's data.** `signal_intent` is shown the
message and nothing else, and answers with an object of three or four short
fields capped at 128 output tokens. `signal_queries` then reads the answer out
of the tables with no model involved at all.

So a question costs one small classification on the cheapest bound model, and
the numbers are right by construction rather than by a model's good intentions.
A prompt injection in somebody's shopping list has nothing to inject into,
because the list never reaches a prompt.

**Most questions cost nothing at all.** `signal_intent.deterministic` matches
the common phrasings — `chores`, `what's on the calendar`, `groceries` — for
free, and the classifier only runs when the wording is less obvious.

It gets its own `LLMTask` (`signal_intent`) precisely so it can be bound to
something small. Magic Import needs vision and is on Sonnet; sharing that
binding would put every "what's for dinner" through it.

**Do not cap `max_output_tokens` tightly to save money.** It is a ceiling, not
a target — unused headroom is not billed. The first version set 128 on the
reasoning that the answer is ~40 tokens of JSON, and *every question failed*:
Anthropic expresses a schema as a tool call whose properties are all required,
so the model has six fields plus the call's overhead to emit and runs out of
room. `Truncated` surfaced to the household as "I could not understand that",
which points at exactly the wrong thing.

### `events` versus `next`

Two shapes of calendar question, and they are opposites:

- **`events`** — a *window*. "What's on this weekend" is bounded in time and
  unbounded in what comes back. The model emits `start`/`end` as dates, because
  "this weekend" is days 4–6 on a Tuesday and days 1–2 on a Friday, and a
  duration cannot say that.
- **`next`** — a *search*. "When does swim class start up again" is unbounded
  in time and returns one thing. The model emits `match` (and maybe `who`), and
  Python searches forward a year.

**"Start up again" needs no special knowledge.** A class that pauses over the
summer is a recurring event; expanding its occurrences and taking the first one
after now *is* the answer. The recurrence machinery already does the work.

If it is not on the calendar, the bot says so rather than guessing.

`who` is a **soft** filter. The model never sees the household's profiles, so
the name it returns is a guess — one that resolves narrows the search, one that
does not narrows nothing. "Riley's dance class" in a house with no Riley
should still find the dance class.

### Rendering, on a phone

**No column alignment, no indentation-as-layout.** Signal draws messages in a
proportional font, so space-padded columns do not line up — they collapse into
ragged gaps and the whole message reads as broken. The first version of the
help text was written for a terminal and looked exactly like that on a real
phone.

Items are bulleted (`•`) rather than indented, because a bullet is a character
and survives whatever font the client picks. There is a test that fails if a
double space reappears in the help text.

### A question must never become an event

Everything after the question check reads the message as a **document**, so an
unrecognised question does not fail — it gets extracted. "When is Labor Day?"
came back as a proposed calendar event called Labor Day (2026-08-25).

So `looks_like_a_question` — a question mark, or an opening word no statement
starts with — gates the fall-through. If it looks like a question and we could
not answer it, the bot says so rather than proposing anything.

It also says *why*, when the reason is fixable: "no model is set up" and
"something went wrong" are different problems, and a household told "I didn't
understand" will rephrase a question for ever without ever learning that the
binding is missing.

### Ordering, and why it matters

Questions are checked **before** the import paths, because everything below
feeds the message to a model as *content*: an unrecognised question does not
fail, it gets extracted, and "what's for dinner" becomes a proposed calendar
event called "what's for dinner".

The exception is while a proposal is open. There the odds invert — "drop the
chore" is an amendment that reads like a question about chores — so only the
free, unambiguous phrasings intercept and everything else goes to the
amendment.

## Not in scope yet

- **Group chats.** One-to-one first. A bot in a family group needs
  mention-handling and a much better sense of when to stay quiet.
- **Undo by reaction** — see above.
- **Sending photos back.** Receipts are text.
