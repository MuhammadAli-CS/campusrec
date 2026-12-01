# Deploying CampusRec

CampusRec needs **one always-on machine with a persistent disk**. It keeps its data in SQLite,
and its background jobs refresh events every few hours and send the Sunday email. That rules out
free tiers that wipe the disk or put the app to sleep when nobody's using it (for example Render's
free web services). The TF-IDF-only image (`WITH_EMBEDDINGS=0`) runs comfortably in 512 MB.

Pick one route.

| | Cost | Effort | Address |
|---|---|---|---|
| **A. Fly.io** | about $2–4/month, card required | lowest | free `https://<app>.fly.dev` |
| **B. A small VM** (DigitalOcean via GitHub Student Pack credit, Oracle Cloud always-free, Azure for Students) | $0 on credit / free tier | a bit more | your own domain (the Student Pack includes a free one) |

Free tiers and student offers change. Check the current terms before you sign up.

## A. Fly.io

From the repo root, after installing `flyctl` and running `fly auth login`:

```bash
fly launch --config deploy/fly.toml --copy-config --no-deploy   # pick a unique app name if "campusrec" is taken
fly volumes create campusrec_data --config deploy/fly.toml --region ewr --size 1
fly secrets set --config deploy/fly.toml CAMPUSREC_APP_URL=https://<app>.fly.dev CAMPUSREC_ADMIN_EMAILS=you@example.com
fly deploy --config deploy/fly.toml
```

Add the other settings from `.env.example` the same way, with `fly secrets set` (Google client, SMTP,
Anthropic key). Logs: `fly logs --config deploy/fly.toml`.

## B. A small Linux VM

1. Create an Ubuntu VM (1 GB RAM is enough), open ports 80 and 443, and point a domain's DNS
   `A` record at its IP.
2. On the VM: install Docker (`curl -fsSL https://get.docker.com | sh`), then
   ```bash
   git clone https://github.com/MuhammadAli-CS/campusrec.git && cd campusrec
   cp .env.example .env && nano .env      # CAMPUSREC_DOMAIN=your.domain, CAMPUSREC_APP_URL=https://your.domain, ...
   docker compose --env-file .env -f deploy/docker-compose.yml up -d --build
   ```
   Caddy gets the HTTPS certificate by itself the first time the domain is visited.
3. Update later with `git pull` and the same `docker compose … up -d --build`.

## After it's up

- [ ] **Google Calendar:** in Google Cloud Console, add `https://<your address>/api/google/callback`
      as an authorized redirect URI. Add the address as the app's home page and
      `https://<your address>/privacy` as its privacy policy. While the app is in *Testing*, only the
      Google accounts listed as test users (up to 100) can connect. Add your pilot students there, or
      they can use the iCal-link option instead.
- [ ] **Email** (Sunday digest and password reset): set `CAMPUSREC_SMTP_*`. A dedicated Gmail account
      with an app password works for a pilot (Gmail's limit is about 500 messages a day); a transactional service
      such as Resend or Brevo has a free tier with better deliverability.
- [ ] **Admin report:** set `CAMPUSREC_ADMIN_EMAILS` to your account's email, then open
      `/api/admin/stats`, or run `python -m campusrec.metrics` on the server.
- [ ] **Backups:** the whole app state is one SQLite file. Copy a consistent snapshot now and then:
      ```bash
      docker compose --env-file .env -f deploy/docker-compose.yml exec app python -c "import sqlite3; sqlite3.connect('/app/data/campusrec.db').backup(sqlite3.connect('/app/data/backup.db'))"
      ```
      (On Fly, run the same Python through `fly ssh console` with `/data/...` paths, then `fly ssh sftp get /data/backup.db`.)
- [ ] Sign up yourself, connect your calendar, check the feed, then share the link with a few clubs.

## What to measure

`python -m campusrec.metrics` (or `/api/admin/stats`) reports total and new users, weekly and
monthly active users, students who came back on two or more days, recommendations served, saves,
RSVPs and hides, calendar connections, and Sunday-email sends, opens and clicks. Opens come from a
tracking pixel and are approximate; clicks are reliable. The privacy page (`/privacy`) tells users all of this.
