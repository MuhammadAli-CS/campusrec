# CampusRec

Pulls every public event at Cornell into one place and ranks them for each student,
using their interests, what they've liked/attended/dismissed, and their calendar.

## Run it

```bash
pip install -r requirements.txt
pip install -r requirements-embeddings.txt   # optional: semantic matching
python -m campusrec.ingest          # ~1.5 min: pulls ~2,000 upcoming events
python -m uvicorn campusrec.api:app --port 8000
```

Open http://localhost:8000. Tests: `python -m pytest` (GitHub Actions runs them, then builds and
smoke-tests the Docker image, on every push).

Or with Docker:

```bash
docker build -t campusrec .     # add --build-arg WITH_EMBEDDINGS=0 for a ~300 MB TF-IDF-only image
docker run -p 8000:8000 -v campusrec-data:/app/data --env-file .env campusrec
```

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

Cool Ithaca-stone palette, slate ink, Cornell red only for picks and main actions, one typeface
(Atkinson Hyperlegible Next, built for legibility). The one bold element is the week strip.

- **Your week**: seven columns from 8 AM to midnight showing your calendar's busy time (hatched)
  and where the recommended events fall (picks solid, others faint, clashes amber). Tap a day to jump to it.
  Fed by `GET /api/users/{id}/busy`.
- **For you**: *Top picks* (the best 5, ranked) followed by *Also worth a look*, the rest of the
  ranked set laid out like a planner (date in the left gutter, that day's events beside it), with
  long-running exhibits gathered under *Exhibits and all-day events*.
  Each row shows the time, title, "place, hosted by club" and one plain-English reason ("You said you're into hiking",
  "From a club email you get", "Overlaps your calendar (2–3 PM)"). One *When* menu and a *Filters*
  panel (free only, hide clashes, topics) replace the old switches and chips.
  The API takes the same filters: `/api/users/{id}/recommendations?when=weekend&free=true`.
- **Event details**: the full description, every date, a map link, *I'm going* / *Save for later* /
  *Not for me*, calendar links and Share. Shared links look like `/?event=<id>` and open the same view
  (`GET /api/events/{id}`, which keeps club-email events with their recipients).
- **My plans**: what you're going to and what you've bookmarked, by day (`/api/users/{id}/saved`),
  plus the subscribable calendar link.
- Bookmark and hide straight from the list, undo on *Going* and *Not for me*, light/dark/system theme,
  a bottom tab bar on phones, and `/` (or the search box in the top bar) to search.

## Getting events into your own calendar

Every card has **Google Cal** (prefilled event link) and **.ics** (Apple/Outlook) buttons, and
*My plans* exposes `/api/users/{id}/plans.ics`, a feed you can subscribe to.

## Calendar

Two ways to tell CampusRec when a student is busy. Both are re-synced with every ingest, and their busy
times are stored separately (`busy.source`).

**Connect Google Calendar** (`campusrec/google_calendar.py`): OAuth with only the
`calendar.freebusy` scope ("View your availability in your calendars"). We learn *when* they're
busy, never what their events are, so clashes read "Clashes with your Google Calendar (2–3 PM)". The OAuth
state is single-use and bound to the signed-in user; a grant with the calendar box unticked is refused;
access tokens are refreshed automatically; a grant revoked on Google's side disconnects cleanly; and
*Disconnect* also revokes the token at Google. To enable it:

1. Google Cloud Console → APIs & Services → enable the **Google Calendar API**.
2. OAuth consent screen: add the `.../auth/calendar.freebusy` scope; while the app is in "Testing",
   add the students' Google accounts as test users (up to 100). Going past that means Google's
   verification for the scope.
3. Credentials → Create OAuth client ID → *Web application*; authorized redirect URI
   `<CAMPUSREC_APP_URL>/api/google/callback` (e.g. `http://localhost:8000/api/google/callback`).
4. Set `CAMPUSREC_GOOGLE_CLIENT_ID` and `CAMPUSREC_GOOGLE_CLIENT_SECRET` and restart.

Refresh tokens are stored in the database as-is, so protect the database file (or add encryption at rest before hosting).

**Paste an iCal link** (any provider) or upload an `.ics`. We expand recurring classes
(RRULE/EXDATE/moved instances, DST-correct) and keep only start, end and title. The server
resolves the link's host at every redirect and refuses private, loopback and link-local addresses,
so a pasted link can't be used to reach internal services or cloud metadata. Downloads are capped at 10 MB.

## Evaluation and benchmarks

`evals/README.md` has the full protocol.

- **Ranking:** `python -m campusrec.evaluate label …` collects graded relevance judgments over a
  pool drawn from every ranker. `python -m campusrec.evaluate recommender` then reports NDCG@10, P@10 and MRR@10
  for chronological, TF-IDF-only, embeddings-only and hybrid ranking, with bootstrap confidence intervals.
- **Extraction:** hand-label real listserv `.eml` files, then `python -m campusrec.evaluate extraction` reports
  event precision/recall and per-field accuracy for the regex extractor and Claude.
- **Performance:** `python -m campusrec.bench [--ingest]` gives ranking p50/p95/p99 latency and ingest time per source.

Measured on a Windows laptop (Python 3.11, CPU only), 12 students × 10 runs, 14-day window:

| | p50 | p95 | p99 |
|---|---|---|---|
| Ranking ~650 candidate events, before (2026-11-30) | 144 ms | 157 ms | 250 ms |
| **After caching the TF-IDF index (2026-12-01)** | **24 ms** | **26 ms** | **27 ms** |
| Same, embeddings switched off | 18 ms | 26 ms | 36 ms |
| Full ingest | 33 s (Localist API 30.5 s for 552 events, CampusGroups ICS 2.4 s for 463) | | |

Profiling showed half of each request went into re-fitting TF-IDF and about a sixth into building
"why" explanations for every candidate. Now the index is fitted once per corpus (keyed on a hash of
the indexed text, so an ingest invalidates it) and explanations are built only for returned events.

## Layout

```
campusrec/
  sources/localist.py      official calendar API
  sources/campusgroups.py  club ICS feed
  ics.py                   iCalendar parser + recurrence expansion
  ingest.py                fetch all sources -> SQLite (data/campusrec.db), de-duplicate
  emails.py                club emails -> events (parsing, routing, webhook/IMAP/file import)
  extract.py               Claude structured extraction + offline regex fallback
  calendar_sync.py         busy times from iCal links (with private-address blocking)
  google_calendar.py       Google Calendar OAuth, free/busy sync
  recommender.py           ranking, explanations, conflicts, plans
  embeddings.py            local sentence embeddings, cached in SQLite
  taxonomy.py              canonical topics + keyword classifier
  export.py                .ics files and Google Calendar links
  digest.py                weekly email: build, send, send-due
  scheduler.py             in-process background ingest + digest sending
  auth.py                  accounts, password hashing, cookie sessions, reset tokens
  mailer.py                SMTP sending (or a dev outbox folder)
  evaluate.py              offline evals: ranking (NDCG/P/MRR + ablation), extraction accuracy
  bench.py                 ranking latency and ingest timing
  api.py                   FastAPI routes + serves web/
web/                       single-page UI (vanilla JS)
evals/                     eval protocol, starter personas, your judgments
tests/
Dockerfile, .github/workflows/ci.yml
```

## Accounts (`campusrec/auth.py`)

Email + password sign-up and sign-in, standard library only: scrypt password hashes, random
session tokens stored hashed with a 30-day expiry, an HttpOnly `SameSite=Lax` cookie
(`Secure` when `CAMPUSREC_APP_URL` is https), login rate-limiting per email, and changing your
password signs out other devices. Every `/api/users/{id}/…` route is only callable by that user.
The plans calendar feed uses a per-user secret key in the URL instead, since calendar apps can't send cookies.
Signing in with Google would be the natural next addition on top of this; it works with Cornell accounts.

**Password reset:** "Forgot your password?" emails a single-use link (`/?reset=<token>`) that
works for one hour; using it signs out every existing session. The response is the same whether
or not the email has an account. Needs outgoing mail (`campusrec/mailer.py`): the `CAMPUSREC_SMTP_*`
settings, or `CAMPUSREC_MAIL_OUTBOX=<dir>` during development to write emails to disk instead of sending.

## Deploying and measuring

[`deploy/DEPLOY.md`](deploy/DEPLOY.md) covers two routes: Fly.io (`deploy/fly.toml`), or any small
VM with Docker and Caddy for automatic HTTPS (`deploy/docker-compose.yml`). Either way it's one
always-on machine with a persistent disk. The container fixes the data volume's ownership on
start, then runs as a non-root user.

`python -m campusrec.metrics` (or `/api/admin/stats` for `CAMPUSREC_ADMIN_EMAILS`) reports users,
weekly and monthly actives, returning users, recommendations served, saves and RSVPs, calendar
connections, and Sunday-email opens and clicks. Email links are HMAC-signed, so the click counter can't be
used as an open redirect. `/privacy` tells users what's stored, and Profile → Account deletes everything,
including events from their forwarded emails, which would otherwise become public.

## Not production-ready yet

- **Digest email** needs an SMTP account; until then only the preview works.
- **Google Calendar** needs an OAuth client, and Google's scope verification beyond 100 test users.
- **SQLite + in-process scheduler** suit one server; several workers need Postgres and a separate job runner.

## Roadmap

- **Collaborative filtering** once there are enough users ("students like you went to…"), plus friends' RSVPs.
- **Push notifications / same-day nudges** on top of the weekly digest.
- **A bigger embedding model** (or Claude-generated event summaries) once there's an eval set: MiniLM still
  reads "ML reading group" mostly as "reading group".
- **More campuses**: many schools run Localist and CampusGroups, so the two source modules mostly need a different base URL.
