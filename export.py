"""
export.py — turn the tracker into CSV files for Power BI, Tableau or Excel.

Dashboards are easier to build from flat tables than from a SQLite file, so
`python main.py export` writes three CSVs into exports/ (gitignored, because
they contain your real applications):

  applications.csv  one row per application, with dashboard-ready columns:
                    the furthest stage it reached and how many days the
                    company took to first reply
  events.csv        every email that changed an application, with its company
                    and role joined in, for timelines
  funnel.csv        how many applications reached each stage:
                    applied -> heard back -> assessment -> interview -> offer

No AI and no internet: it only reads the database.
"""

import csv
from datetime import date
from pathlib import Path

import tracker_db

# Stages for the funnel, in order. An application "reached" a stage if any of
# its events (or its current status) is that stage or a later one. Rejected and
# withdrawn aren't stages you progress to, so they only count as "heard back"
# (rejected) or nothing extra (withdrawn).
FUNNEL = [
    ("applied", None),                                       # every application
    ("heard_back", {"assessment", "interview", "offer", "rejected"}),
    ("assessment_or_later", {"assessment", "interview", "offer"}),
    ("interview_or_later", {"interview", "offer"}),
    ("offer", {"offer"}),
]

APPLICATION_COLUMNS = [
    "id", "company", "role", "status", "is_final", "applied_date", "last_update",
    "first_response_date", "days_to_first_response", "furthest_stage", "notes",
]
EVENT_COLUMNS = ["id", "application_id", "company", "role", "status", "event_date", "summary"]
FUNNEL_COLUMNS = ["stage", "applications", "percent_of_applied"]


def _day(text):
    """'2026-01-10' or '2026-01-10T09:30:00' -> date, or None if it's missing or unreadable."""
    try:
        return date.fromisoformat(str(text)[:10])
    except ValueError:
        return None


def build_tables(conn) -> dict[str, list[dict]]:
    """Read the tracker and return the three tables as lists of dicts."""
    apps = [dict(r) for r in conn.execute("SELECT * FROM applications ORDER BY id")]
    events = [dict(r) for r in conn.execute(
        "SELECT e.id, e.application_id, a.company, a.role, e.status, e.event_date, e.summary "
        "FROM events e JOIN applications a ON a.id = e.application_id "
        "ORDER BY e.event_date, e.id")]

    by_app: dict[int, list[dict]] = {}
    for e in events:
        by_app.setdefault(e["application_id"], []).append(e)

    rows, reached = [], []
    for a in apps:
        history = by_app.get(a["id"], [])
        statuses = {e["status"] for e in history} | {a["status"]}
        reached.append(statuses)

        # First reply: the earliest event that isn't the "we got your application" one.
        applied = _day(a["applied_date"])
        replies = sorted(d for e in history if e["status"] != "applied" and (d := _day(e["event_date"])))
        first = replies[0] if replies else None
        days = (first - applied).days if first and applied else None

        furthest = "applied"
        for stage, needs in FUNNEL[1:]:
            if needs and statuses & needs:
                furthest = stage
        rows.append({
            **{k: a[k] for k in ("id", "company", "role", "status", "applied_date", "last_update", "notes")},
            "is_final": a["status"] in tracker_db.FINAL_STATUSES,
            "first_response_date": first.isoformat() if first else "",
            "days_to_first_response": "" if days is None else days,
            "furthest_stage": furthest,
        })

    total = len(apps)
    funnel = []
    for stage, needs in FUNNEL:
        count = total if needs is None else sum(1 for s in reached if s & needs)
        funnel.append({
            "stage": stage,
            "applications": count,
            "percent_of_applied": round(100 * count / total, 1) if total else 0,
        })
    return {"applications": rows, "events": events, "funnel": funnel}


def export_csv(conn, out_dir: str | Path) -> dict[str, Path]:
    """Write applications.csv, events.csv and funnel.csv into out_dir (replacing
    any old ones) and return their paths."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    tables = build_tables(conn)
    columns = {"applications": APPLICATION_COLUMNS, "events": EVENT_COLUMNS, "funnel": FUNNEL_COLUMNS}
    paths = {}
    for name, rows in tables.items():
        path = out / f"{name}.csv"
        # utf-8-sig adds a byte-order mark so Excel shows accents (Société, Zürich) correctly.
        with path.open("w", newline="", encoding="utf-8-sig") as f:
            writer = csv.DictWriter(f, fieldnames=columns[name])
            writer.writeheader()
            writer.writerows(rows)
        paths[name] = path
    return paths
