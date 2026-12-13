"""
Tests for export.py (the CSV export for dashboards). No AI, no internet.

They build a small tracker in a temp folder, export it, and read the CSVs back.
"""

import csv
import os
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import export
import tracker_db


def read_csv(path: Path) -> list[dict]:
    with path.open(newline="", encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


class ExportTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.conn = tracker_db.connect(str(self.dir / "tracker.db"))
        add = lambda c, r, s, d, e: tracker_db.upsert_application(self.conn, c, r, s, d, f"{s} email", email_id=e)
        # Harbor: applied, assessment 6 days later, then interview
        add("Harbor Capital", "Business Analyst Intern", "applied", "2026-01-01", "e1")
        add("Harbor Capital", "Business Analyst Intern", "assessment", "2026-01-07", "e2")
        add("Harbor Capital", "Business Analyst Intern", "interview", "2026-01-15", "e3")
        # Atlas: rejected 4 days after applying
        add("Atlas Retail", "Pricing Analyst Intern", "applied", "2026-01-05", "e4")
        add("Atlas Retail", "Pricing Analyst Intern", "rejected", "2026-01-09", "e5")
        # Skyline: no reply yet
        add("Skyline Airways", "Sales Strategy Intern", "applied", "2026-01-02", "e6")
        # Société Générale: first email we saw was already the offer (no 'applied' email)
        add("Société Générale", "Markets Intern", "offer", "2026-02-01", "e7")

    def tearDown(self):
        self.conn.close()

    def export(self):
        paths = export.export_csv(self.conn, self.dir / "exports")
        return {name: read_csv(path) for name, path in paths.items()}

    def test_writes_three_files_with_headers(self):
        paths = export.export_csv(self.conn, self.dir / "exports")
        self.assertEqual(sorted(paths), ["applications", "events", "funnel"])
        for name, path in paths.items():
            self.assertTrue(path.exists(), name)

    def test_one_row_per_application_with_days_to_first_response(self):
        apps = {r["company"]: r for r in self.export()["applications"]}
        self.assertEqual(len(apps), 4)
        self.assertEqual(apps["Harbor Capital"]["status"], "interview")
        self.assertEqual(apps["Harbor Capital"]["first_response_date"], "2026-01-07")
        self.assertEqual(apps["Harbor Capital"]["days_to_first_response"], "6")
        self.assertEqual(apps["Atlas Retail"]["days_to_first_response"], "4")
        self.assertEqual(apps["Skyline Airways"]["days_to_first_response"], "", "no reply yet stays blank")
        self.assertEqual(apps["Société Générale"]["days_to_first_response"], "0",
                         "offer was the first email we saw, so applied_date is that day")

    def test_furthest_stage_and_is_final(self):
        apps = {r["company"]: r for r in self.export()["applications"]}
        self.assertEqual(apps["Harbor Capital"]["furthest_stage"], "interview_or_later")
        self.assertEqual(apps["Atlas Retail"]["furthest_stage"], "heard_back")
        self.assertEqual(apps["Skyline Airways"]["furthest_stage"], "applied")
        self.assertEqual(apps["Société Générale"]["furthest_stage"], "offer")
        self.assertEqual(apps["Atlas Retail"]["is_final"], "True")
        self.assertEqual(apps["Harbor Capital"]["is_final"], "False")

    def test_funnel_counts_each_stage_or_later(self):
        funnel = {r["stage"]: r for r in self.export()["funnel"]}
        self.assertEqual([r for r in funnel], [s for s, _ in export.FUNNEL], "stages stay in order")
        counts = {stage: int(r["applications"]) for stage, r in funnel.items()}
        self.assertEqual(counts, {
            "applied": 4,
            "heard_back": 3,             # Harbor, Atlas (rejected), Société
            "assessment_or_later": 2,    # Harbor, Société
            "interview_or_later": 2,
            "offer": 1,
        })
        self.assertEqual(funnel["heard_back"]["percent_of_applied"], "75.0")

    def test_funnel_remembers_stages_passed_before_a_rejection(self):
        add = lambda s, d, e: tracker_db.upsert_application(
            self.conn, "Northwind", "Data Intern", s, d, f"{s} email", email_id=e)
        add("applied", "2026-03-01", "n1")
        add("interview", "2026-03-10", "n2")
        add("rejected", "2026-03-20", "n3")
        apps = {r["company"]: r for r in self.export()["applications"]}
        self.assertEqual(apps["Northwind"]["status"], "rejected")
        self.assertEqual(apps["Northwind"]["furthest_stage"], "interview_or_later")

    def test_events_include_company_and_role_in_date_order(self):
        events = self.export()["events"]
        self.assertEqual(len(events), 7)
        self.assertEqual([e["event_date"] for e in events], sorted(e["event_date"] for e in events))
        first = events[0]
        self.assertEqual((first["company"], first["role"], first["status"]),
                         ("Harbor Capital", "Business Analyst Intern", "applied"))
        self.assertNotIn("email_id", first, "Gmail message ids aren't useful in a dashboard")

    def test_empty_tracker_still_writes_headers(self):
        with closing(tracker_db.connect(str(self.dir / "empty.db"))) as conn:
            paths = export.export_csv(conn, self.dir / "empty_exports")
        header = paths["applications"].read_text(encoding="utf-8-sig").splitlines()[0]
        self.assertEqual(header.split(","), export.APPLICATION_COLUMNS)
        funnel = read_csv(paths["funnel"])
        self.assertEqual({r["applications"] for r in funnel}, {"0"})

    def test_running_twice_replaces_the_files(self):
        self.export()
        tracker_db.upsert_application(self.conn, "Contoso", "Ops Intern", "applied", "2026-04-01", "x")
        self.assertEqual(len(self.export()["applications"]), 5)


if __name__ == "__main__":
    unittest.main()
