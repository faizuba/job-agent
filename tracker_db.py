"""
tracker_db.py — the agent's long-term memory.

The AI model forgets everything between runs. This SQLite database is what lets
the agent "remember" your applications from one morning to the next.

Four tables:
  applications      one row per (company, role) you applied to
  events            history: every email that changed an application
  processed_emails  email IDs the agent already handled, so it never re-reads them
  followups         follow-up drafts already written, so it never nags the same person twice
"""

import sqlite3
from datetime import date, datetime, timedelta

DB_PATH = "tracker.db"

# Allowed statuses, in the order an application normally moves through them.
STATUS_RANK = {
    "applied": 1,
    "assessment": 2,   # online test, HireVue, case study
    "interview": 3,
    "offer": 4,
    "rejected": 5,
    "withdrawn": 5,
}
FINAL_STATUSES = {"offer", "rejected", "withdrawn"}

# Follow-ups: an application is worth chasing only while it is still WAITING for an answer
# and the company has been quiet for STALE_DAYS days. list_stale_applications shows these,
# and create_draft (tools.py) refuses anything else, so the two always agree.
WAITING_STATUSES = ("applied", "assessment")
STALE_DAYS = 14

SCHEMA = """
CREATE TABLE IF NOT EXISTS applications (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    company       TEXT NOT NULL,
    role          TEXT NOT NULL,
    status        TEXT NOT NULL,
    applied_date  TEXT,
    last_update   TEXT NOT NULL,
    notes         TEXT,
    UNIQUE(company, role)
);
CREATE TABLE IF NOT EXISTS events (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    application_id  INTEGER REFERENCES applications(id),
    email_id        TEXT,
    status          TEXT,
    event_date      TEXT,
    summary         TEXT
);
CREATE TABLE IF NOT EXISTS processed_emails (
    email_id      TEXT PRIMARY KEY,
    processed_at  TEXT NOT NULL,
    outcome       TEXT
);
-- silent_since is a copy of the application's last_update when the draft was written.
-- While the two still match, the company hasn't replied since, so one draft is enough.
CREATE TABLE IF NOT EXISTS followups (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    application_id  INTEGER NOT NULL REFERENCES applications(id),
    silent_since    TEXT NOT NULL,
    drafted_at      TEXT NOT NULL,
    to_address      TEXT,
    subject         TEXT,
    UNIQUE(application_id, silent_since)
);
"""


def connect(path: str = DB_PATH) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row          # rows behave like dicts
    conn.executescript(SCHEMA)
    return conn


def find_applications(conn, company: str) -> list[dict]:
    """Case-insensitive partial match, so 'skyline' finds 'Skyline Airways'."""
    rows = conn.execute(
        "SELECT * FROM applications WHERE company LIKE ? ORDER BY last_update DESC",
        (f"%{company.strip()}%",),
    ).fetchall()
    return [dict(r) for r in rows]


def upsert_application(conn, company, role, status, event_date, summary,
                       email_id=None, notes=None) -> dict:
    """
    Create the application if it's new, otherwise move its status forward.

    Guardrail: status never moves backwards (a late 'we received your application'
    email must not overwrite 'interview'), and final statuses are never changed.
    """
    status = status.lower().strip()
    if status not in STATUS_RANK:
        raise ValueError(f"status must be one of {sorted(STATUS_RANK)}")
    event_date = event_date or date.today().isoformat()

    existing = conn.execute(
        "SELECT * FROM applications WHERE lower(company)=lower(?) AND lower(role)=lower(?)",
        (company, role),
    ).fetchone()

    if existing is None:
        cur = conn.execute(
            "INSERT INTO applications (company, role, status, applied_date, last_update, notes) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (company, role, status, event_date, event_date, notes),
        )
        app_id, action = cur.lastrowid, "created"
    else:
        app_id = existing["id"]
        old = existing["status"]
        if old in FINAL_STATUSES or STATUS_RANK[status] < STATUS_RANK[old]:
            action = f"kept status '{old}' (won't move from '{old}' to '{status}')"
            conn.execute("UPDATE applications SET last_update=max(last_update, ?) WHERE id=?",
                         (event_date, app_id))
        else:
            action = f"updated '{old}' -> '{status}'"
            conn.execute(
                "UPDATE applications SET status=?, last_update=max(last_update, ?), "
                "notes=coalesce(?, notes) WHERE id=?",
                (status, event_date, notes, app_id),
            )

    conn.execute(
        "INSERT INTO events (application_id, email_id, status, event_date, summary) VALUES (?,?,?,?,?)",
        (app_id, email_id, status, event_date, summary),
    )
    if email_id:
        mark_processed(conn, email_id, f"application {app_id}: {action}", commit=False)
    conn.commit()
    return {"application_id": app_id, "action": action}


def is_processed(conn, email_id: str) -> bool:
    return conn.execute("SELECT 1 FROM processed_emails WHERE email_id=?",
                        (email_id,)).fetchone() is not None


def mark_processed(conn, email_id: str, outcome: str, commit: bool = True):
    conn.execute(
        "INSERT OR REPLACE INTO processed_emails (email_id, processed_at, outcome) VALUES (?,?,?)",
        (email_id, datetime.now().isoformat(timespec="seconds"), outcome),
    )
    if commit:
        conn.commit()


def stale_applications(conn, days: int = STALE_DAYS) -> list[dict]:
    """
    Applications still waiting (applied/assessment) with no news for `days` days,
    minus the ones that already got a follow-up during this silence. Without that last
    part, a daily run would draft the same follow-up again every morning.
    """
    cutoff = (date.today() - timedelta(days=days)).isoformat()
    rows = conn.execute(
        "SELECT * FROM applications a WHERE status IN (?, ?) "
        "AND last_update <= ? "
        "AND NOT EXISTS (SELECT 1 FROM followups f "
        "                WHERE f.application_id = a.id AND f.silent_since = a.last_update) "
        "ORDER BY last_update",
        (*WAITING_STATUSES, cutoff),
    ).fetchall()
    return [dict(r) for r in rows]


def get_application(conn, application_id: int) -> dict | None:
    row = conn.execute("SELECT * FROM applications WHERE id=?", (application_id,)).fetchone()
    return dict(row) if row else None


def followup_drafted_at(conn, app: dict) -> str | None:
    """When a follow-up was drafted during the current silence, or None if there isn't one."""
    row = conn.execute(
        "SELECT drafted_at FROM followups WHERE application_id=? AND silent_since=?",
        (app["id"], app["last_update"]),
    ).fetchone()
    return row["drafted_at"] if row else None


def record_followup(conn, app: dict, to: str, subject: str):
    conn.execute(
        "INSERT INTO followups (application_id, silent_since, drafted_at, to_address, subject) "
        "VALUES (?,?,?,?,?)",
        (app["id"], app["last_update"], datetime.now().isoformat(timespec="seconds"), to, subject),
    )
    conn.commit()


def all_applications(conn) -> list[dict]:
    return [dict(r) for r in conn.execute(
        "SELECT * FROM applications ORDER BY last_update DESC").fetchall()]
