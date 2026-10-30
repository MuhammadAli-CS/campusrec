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

1. Each upcoming event becomes a TF-IDF vector of its title, organizer, categories and description.
2. A student's taste vector = their stated interests (with synonym expansion, so "free food"
   matches "pizza", "boba", "refreshments") + events marked Interested / Going / Went − events dismissed.
3. Score = cosine similarity + a boost for organizers they've liked + a small bonus for sooner events.
4. Events from a club whose listserv they're on get a boost ("From your mailing lists").
5. Events that overlap their calendar (or other events they're going to) are flagged and their score is halved.
6. Repeats of the same weekly meeting are collapsed, and each organizer is capped at 3 slots so one club can't fill the feed.

Each card shows *why* it was recommended (the matching terms).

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
  api.py                   FastAPI routes + serves web/
web/                       single-page UI (vanilla JS)
tests/
```

## Not production-ready yet

- **No real auth**: a user is just an id in the browser's localStorage. Add sign-in (Google OAuth works with Cornell accounts) before anyone else uses it.
- **Calendar link fetch**: the server downloads whatever URL a user pastes. Before hosting publicly, block private/internal IP ranges.
- **Ingest** runs manually or from the Refresh button. Schedule it (cron / a background job) every hour or so.

## Roadmap

- **Semantic matching**: swap TF-IDF word overlap for embeddings, so "ML reading group" matches "neural network paper club" even with no shared words.
- **Google Calendar OAuth** with the free/busy scope, instead of pasting a link.
- **Weekly digest email / push** ("your week at Cornell"). Students don't check websites, so this is the main way they'll actually see recommendations.
- **Collaborative filtering** once there are enough users ("students like you went to…"), plus friends' RSVPs.
- **Learn time preferences** (e.g. never recommend 8am events to someone who never goes to them).
- **More campuses**: many schools run Localist and CampusGroups, so the two source modules mostly need a different base URL.
