import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load_dotenv(path: Path) -> None:
    """KEY=value lines from a git-ignored .env file. Real environment variables win."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if value:  # a blank template line means "not set", not "set to empty"
            os.environ.setdefault(key, value)


load_dotenv(ROOT / ".env")

DB_PATH = Path(os.environ.get("CAMPUSREC_DB", ROOT / "data" / "campusrec.db"))
WEB_DIR = ROOT / "web"

# Campus the MVP targets. Both sources are public and need no student login.
CAMPUS_TZ = "America/New_York"
LOCALIST_API = "https://events.cornell.edu/api/2"
CAMPUSGROUPS_ICS = "https://cornell.campusgroups.com/ical/cornell/ical_cornell.ics"

# How far ahead we ingest and recommend.
HORIZON_DAYS = int(os.environ.get("CAMPUSREC_HORIZON_DAYS", "45"))

# Where the app lives, for links in emails.
APP_URL = os.environ.get("CAMPUSREC_APP_URL", "http://localhost:8000").rstrip("/")

# Accounts allowed to see the usage report at /api/admin/stats (comma-separated emails).
ADMIN_EMAILS = {e.strip().lower() for e in os.environ.get("CAMPUSREC_ADMIN_EMAILS", "").split(",") if e.strip()}

# Google Calendar free/busy (campusrec/google_calendar.py). Leave empty to hide the option.
GOOGLE_CLIENT_ID = os.environ.get("CAMPUSREC_GOOGLE_CLIENT_ID", "")
GOOGLE_CLIENT_SECRET = os.environ.get("CAMPUSREC_GOOGLE_CLIENT_SECRET", "")

# Background jobs (campusrec/scheduler.py).
SCHEDULER_ENABLED = os.environ.get("CAMPUSREC_SCHEDULER", "on").lower() not in ("0", "off", "false")
INGEST_EVERY_HOURS = float(os.environ.get("CAMPUSREC_INGEST_EVERY_HOURS", "3"))

# Outgoing mail for the weekly digest.
SMTP_HOST = os.environ.get("CAMPUSREC_SMTP_HOST", "")
SMTP_PORT = int(os.environ.get("CAMPUSREC_SMTP_PORT", "587"))
SMTP_USER = os.environ.get("CAMPUSREC_SMTP_USER", "")
SMTP_PASSWORD = os.environ.get("CAMPUSREC_SMTP_PASSWORD", "")
SMTP_STARTTLS = os.environ.get("CAMPUSREC_SMTP_STARTTLS", "on").lower() not in ("0", "off", "false")
SMTP_FROM = os.environ.get("CAMPUSREC_SMTP_FROM", SMTP_USER or "campusrec@localhost")

# Club email ingestion. Students forward listservs to events+<token>@domain (plus-addressing).
INBOX_ADDRESS = os.environ.get("CAMPUSREC_INBOX_ADDRESS", "")
INBOUND_SECRET = os.environ.get("CAMPUSREC_INBOUND_SECRET", "")

USER_AGENT ="CampusRec/0.1 (student event recommender)"
HTTP_TIMEOUT = 60.0
