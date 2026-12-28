"""
export.py — save the tracker as CSV files for Power BI, Tableau or Excel.

    python main.py export --fake     practice tracker  -> exports/applications.csv, exports/events.csv
    python main.py export            your real tracker -> the same two files

WHY CSV?
Power BI and Tableau can read SQLite, but only after you install an ODBC driver.
Every dashboard tool (and Excel, and Google Sheets) opens CSV with no setup, so CSV
is the quickest way from "the agent filled my tracker" to "I have a funnel chart".

TWO FILES, LIKE TWO TABLES:
  applications.csv  one row per application, plus a few columns worked out here so
                    the dashboard doesn't need formulas: days since the last news,
                    whether the company replied, and how many days that took.
  events.csv        one row per email that changed an application (the history).
                    Join it to applications.csv on application_id.

The export only reads your applications. It never changes them.

The files contain your real application data, so the exports/ folder is in .gitignore.
"""

import csv
from datetime import date
from pathlib import Path

# A status that means the company answered you. "withdrawn" is missing on purpose:
# that's you pulling out, not them replying.
RESPONSE_STATUSES = ("assessment", "interview", "offer", "rejected")

APPLICATION_COLUMNS = [
    "application_id", "company", "role", "status", "applied_date", "last_update",
    "days_since_update", "heard_back", "first_response_date", "days_to_response",
    "followups_drafted", "notes",
]
EVENT_COLUMNS = ["event_id", "application_id", "company", "role", "status", "event_date", "summary"]


def to_date(text: str | None) -> date | None:
    """'2026-11-01' (or '2026-11-01T09:30:00') -> a date. Anything else -> None.

    The model writes event dates, so a bad one must leave a blank cell, not crash the export.
    """
    try:
        return date.fromisoformat((text or "")[:10])
    except ValueError:
        return None


def days_between(start: date | None, end: date | None) -> int | None:
    return (end - start).days if start and end else None


def application_rows(conn, today: date | None = None) -> list[dict]:
    """One dict per application, with the extra dashboard columns filled in."""
    today = today or date.today()
    placeholders = ",".join("?" * len(RESPONSE_STATUSES))
    rows = conn.execute(
        f"""
        SELECT a.*,
               (SELECT min(e.event_date) FROM events e
                 WHERE e.application_id = a.id AND e.status = 'applied') AS applied_event_date,
               (SELECT min(e.event_date) FROM events e
                 WHERE e.application_id = a.id AND e.status IN ({placeholders})) AS first_response_date,
               (SELECT count(*) FROM followups f WHERE f.application_id = a.id) AS followups_drafted
          FROM applications a
         ORDER BY a.id
        """,
        RESPONSE_STATUSES,
    ).fetchall()

    result = []
    for r in rows:
        first_response = to_date(r["first_response_date"])
        applied = to_date(r["applied_event_date"])
        # Only count "days to response" when we saw the application go out first.
        # If the first email the agent saw was already an interview invite, the real
        # application date is unknown, so the cell stays blank instead of showing 0.
        days_to_response = days_between(applied, first_response)
        if days_to_response is not None and days_to_response < 0:
            days_to_response = None
        result.append({
            "application_id": r["id"],
            "company": r["company"],
            "role": r["role"],
            "status": r["status"],
            "applied_date": r["applied_date"],
            "last_update": r["last_update"],
            "days_since_update": days_between(to_date(r["last_update"]), today),
            "heard_back": 1 if (first_response or r["status"] in RESPONSE_STATUSES) else 0,
            "first_response_date": r["first_response_date"],
            "days_to_response": days_to_response,
            "followups_drafted": r["followups_drafted"],
            "notes": r["notes"],
        })
    return result


def event_rows(conn) -> list[dict]:
    """Every event, oldest first, with the company and role copied in so the file reads on its own."""
    rows = conn.execute(
        "SELECT e.id AS event_id, e.application_id, a.company, a.role, e.status, e.event_date, e.summary "
        "FROM events e JOIN applications a ON a.id = e.application_id "
        "ORDER BY e.event_date, e.id"
    ).fetchall()
    return [dict(r) for r in rows]


def write_csv(path: Path, columns: list[str], rows: list[dict]) -> None:
    # utf-8-sig adds a tiny marker at the start of the file so Excel shows accents
    # (Société Générale) correctly. Power BI, Tableau and Python ignore it.
    # newline="" is what the csv module asks for, so rows don't get blank lines between them.
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=columns)
        writer.writeheader()
        writer.writerows(rows)


def export_tracker(conn, folder: str | Path, today: date | None = None) -> dict[str, Path]:
    """Write applications.csv and events.csv into `folder` (created if needed).

    Returns {"applications": path, "events": path}. Running it again overwrites both
    files, so a dashboard pointed at them just needs a refresh.
    """
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    paths = {"applications": folder / "applications.csv", "events": folder / "events.csv"}
    write_csv(paths["applications"], APPLICATION_COLUMNS, application_rows(conn, today))
    write_csv(paths["events"], EVENT_COLUMNS, event_rows(conn))
    return paths
