import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = Path(os.environ.get("CAMPUSREC_DB", ROOT / "data" / "campusrec.db"))
WEB_DIR = ROOT / "web"

# Campus the MVP targets. Both sources are public and need no student login.
CAMPUS_TZ = "America/New_York"
LOCALIST_API = "https://events.cornell.edu/api/2"
CAMPUSGROUPS_ICS = "https://cornell.campusgroups.com/ical/cornell/ical_cornell.ics"

# How far ahead we ingest and recommend.
HORIZON_DAYS = int(os.environ.get("CAMPUSREC_HORIZON_DAYS", "45"))

# Club email ingestion. Students forward listservs to events+<token>@domain (plus-addressing).
INBOX_ADDRESS = os.environ.get("CAMPUSREC_INBOX_ADDRESS", "")
INBOUND_SECRET = os.environ.get("CAMPUSREC_INBOUND_SECRET", "")

USER_AGENT ="CampusRec/0.1 (student event recommender)"
HTTP_TIMEOUT = 60.0
