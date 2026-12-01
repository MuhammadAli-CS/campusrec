# CampusRec

Pulls every public event at Cornell into one place and ranks them for each student,
using their interests, what they've liked/attended/dismissed, and their calendar.

## Run it

```bash
pip install -r requirements.txt
python -m campusrec.ingest          # ~1.5 min: pulls ~2,000 upcoming events
python -m uvicorn campusrec.api:app --port 8000
```

Open http://localhost:8000. Tests: `python -m pytest`.

## Where the events come from (no student login needed)

| Source | What | How |
|---|---|---|
| `events.cornell.edu` | Official university calendar (talks, exhibits, athletics, departments) | Public Localist JSON API, `/api/2/events` |
| `cornell.campusgroups.com` | Student club events | Public school-wide ICS feed, `/ical/cornell/ical_cornell.ics` |

Notes:
- The CampusGroups feed hides most locations ("Sign in to download the location"), so we link to the RSVP page instead.
- "Private" club events (members only) are stored but hidden by default.
- Multi-day "events" longer than a week (waivers, forms) are skipped.
- An event cross-posted to both sources is kept once (the Localist copy wins because it has the location).

## Club emails (`campusrec/emails.py`, `campusrec/extract.py`)

Many club events only go out on listservs. Each student gets a forwarding address,
`events+<token>@<your domain>`, and sets a Gmail filter that forwards their club lists to it.
The `+token` says who received the email, and **events from an email are shown only to the
students who received it**. Mail sent to the bare address (e.g. a shared inbox subscribed to public lists) is visible to everyone.

Claude reads each email and returns every event in it as JSON matching a schema
(title, local start/end, location, organizer, description, tags, free food, RSVP link).
It resolves "this Friday" against the sent date and skips deadlines and events that already happened.
Without an `ANTHROPIC_API_KEY` it falls back to a much rougher regex extractor.

Ways to get mail in:

| Path | Use |
|---|---|
| Profile → *Club emails* → paste | Manual / demo |
| `POST /api/inbound/email?token=$CAMPUSREC_INBOUND_SECRET` with the raw MIME as the body | Email webhook (Cloudflare Email Workers, Mailgun raw MIME, …) |
| `python -m campusrec.emails imap --every 5` | Poll a dedicated inbox (Gmail + app password) |
| `python -m campusrec.emails import mail.mbox` | Backfill from `.eml` files or a Google Takeout `.mbox` |

Settings (environment variables):

| Variable | Purpose |
|---|---|
| `ANTHROPIC_API_KEY` | Turns on Claude extraction |
| `CAMPUSREC_EXTRACT_MODEL` | Defaults to `claude-opus-5-5` |
| `CAMPUSREC_EXTRACTOR` | `claude` or `heuristic` to force one |
| `CAMPUSREC_INBOX_ADDRESS` | e.g. `events@yourdomain.com`; shown to students with their `+token` |
| `CAMPUSREC_INBOUND_SECRET` | Required token for the webhook |
| `CAMPUSREC_IMAP_HOST` / `_USER` / `_PASSWORD` / `_FOLDER` | IMAP polling |

Claude requests opt into server-side refusal fallbacks (`fallbacks: "default"`), so if a safety
classifier declines an email, the API retries it on another model inside the same call.

## How recommendations work (`campusrec/recommender.py`)

Each upcoming event gets a score for each student, made of:

1. **Meaning** — a sentence embedding (local `all-MiniLM-L6-v2` model, cached per event in SQLite)
   compared against one vector per interest and one for the events they've liked. The best-matching
   interest wins, so "hiking" surfaces rock climbing and gorge walks with no shared words.
   Campus shorthand is spelled out first ("ML" → "machine learning").
2. **Words** — TF-IDF similarity on the same text, with synonym expansion ("free food" → pizza, boba, …).
   Good at exact names the embedding model doesn't know.
3. **Topics** — every event is mapped onto ~26 canonical topics (`campusrec/taxonomy.py`) from its
   source tags and text; events whose topics match the student's get a boost. The same topics drive
   the filter chips in the feed.
4. **Habits** — boosts for organizers they've liked, clubs whose listserv they're on, and the time
   slots (weekday evenings, weekend afternoons, …) they usually pick, learned from their feedback.
5. **Timing** — a small bonus for sooner events; events that clash with their calendar (or with
   other events they're going to) are flagged and their score halved.
6. Repeats of the same weekly meeting are collapsed, and each organizer is capped at 3 slots.

Each card shows *why* ("Close to your interest: hiking", "You liked CS Club before", matching terms).
Set `CAMPUSREC_EMBEDDINGS=off` to run on TF-IDF alone (no model download).

## Weekly digest (`campusrec/digest.py`)

Students don't check websites, so the main delivery is a Sunday-evening email: what they're going
to this week plus the top picks, with add-to-calendar links. Preview it at
`/api/users/{id}/digest` or via the link on the profile page. Sending needs SMTP settings
(`CAMPUSREC_SMTP_HOST`, `_PORT`, `_USER`, `_PASSWORD`, `_FROM`); students opt in with an email
address on their profile. `python -m campusrec.digest send-due` sends everyone's who is due.

## Background jobs (`campusrec/scheduler.py`)

The web process re-ingests every `CAMPUSREC_INGEST_EVERY_HOURS` (default 3) and checks for due
digests every 15 minutes. Set `CAMPUSREC_SCHEDULER=off` to disable (e.g. when running several
web workers; then run `python -m campusrec.ingest` and `python -m campusrec.digest send-due` from cron).

## The web app (`web/`)

- **For you**: the ranked feed, with quick windows (Today, Tomorrow, This weekend, 7/14/30 days),
  *Free only* and *Hide clashes* switches, topic chips, and a *Soonest* sort that groups events by day.
  The API takes the same filters: `/api/users/{id}/recommendations?when=weekend&free=true`.
- **Event details**: clicking a card opens the full description, every date, a map link, calendar
  buttons and Share. Shared links look like `/?event=<id>` and open the same view
  (`GET /api/events/{id}`, which keeps club-email events with their recipients).
- **My plans**: what you're going to, plus everything you starred, under *Saved for later*
  (`/api/users/{id}/saved`).
- Undo on *Going* and *Not for me*, light/dark/system theme, a bottom tab bar on phones, and `/` to search.

## Getting events into your own calendar

Every card has **Google Cal** (prefilled event link) and **.ics** (Apple/Outlook) buttons, and
*My plans* exposes `/api/users/{id}/plans.ics`, a feed you can subscribe to.

## Calendar

Students paste their calendar's private iCal link (Google: Settings → your calendar →
Integrate calendar → "Secret address in iCal format") or upload an `.ics`. We expand recurring
classes (RRULE/EXDATE/moved instances, DST-correct) and keep only start, end and title.

## Layout

```
campusrec/
  sources/localist.py      official calendar API
  sources/campusgroups.py  club ICS feed
  ics.py                   iCalendar parser + recurrence expansion
  ingest.py                fetch all sources -> SQLite (data/campusrec.db), de-duplicate
  emails.py                club emails -> events (parsing, routing, webhook/IMAP/file import)
  extract.py               Claude structured extraction + offline regex fallback
  calendar_sync.py         import a student's busy times
  recommender.py           ranking, explanations, conflicts, plans
  embeddings.py            local sentence embeddings, cached in SQLite
  taxonomy.py              canonical topics + keyword classifier
  export.py                .ics files and Google Calendar links
  digest.py                weekly email: build, send, send-due
  scheduler.py             in-process background ingest + digest sending
  auth.py                  accounts, password hashing, cookie sessions, reset tokens
  mailer.py                SMTP sending (or a dev outbox folder)
  api.py                   FastAPI routes + serves web/
web/                       single-page UI (vanilla JS)
tests/
```

## Accounts (`campusrec/auth.py`)

Email + password sign-up and sign-in, standard library only: scrypt password hashes, random
session tokens stored hashed with a 30-day expiry, an HttpOnly `SameSite=Lax` cookie
(`Secure` when `CAMPUSREC_APP_URL` is https), login rate-limiting per email, and changing your
password signs out other devices. Every `/api/users/{id}/…` route is only callable by that user.
The plans calendar feed uses a per-user secret key in the URL instead, since calendar apps can't send cookies.
Google sign-in (works with Cornell accounts) would be the natural next addition on top of this.

**Password reset:** "Forgot your password?" emails a single-use link (`/?reset=<token>`) that
works for one hour; using it signs out every existing session. The response is the same whether
or not the email has an account. Needs outgoing mail (`campusrec/mailer.py`): the `CAMPUSREC_SMTP_*`
settings, or `CAMPUSREC_MAIL_OUTBOX=<dir>` during development to write emails to disk instead of sending.

## Not production-ready yet

- **Calendar link fetch**: the server downloads whatever URL a user pastes. Before hosting publicly, block private/internal IP ranges.
- **Digest email** needs an SMTP account; until then only the preview works.

## Roadmap

- **Google Calendar OAuth** with the free/busy scope, instead of pasting a link.
- **Collaborative filtering** once there are enough users ("students like you went to…"), plus friends' RSVPs.
- **Push notifications / same-day nudges** on top of the weekly digest.
- **A bigger embedding model** (or Claude-generated event summaries) once there's an eval set: MiniLM still
  reads "ML reading group" mostly as "reading group".
- **More campuses**: many schools run Localist and CampusGroups, so the two source modules mostly need a different base URL.
