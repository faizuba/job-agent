"""
Tests for the CSV export (export.py and `python main.py export`). No AI, no internet.

They build a small tracker in a temp folder, export it, and read the CSV files back
the way a dashboard tool would.
"""

import argparse
import csv
import io
import os
import sys
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from datetime import date
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import export
import main
import tracker_db

TODAY = date(2026, 12, 1)        # fixed, so "days since" numbers don't change from day to day


def read_csv(path: Path) -> list[dict]:
    with open(path, newline="", encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


class ExportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.db = self.tmp / "tracker.db"
        self.conn = tracker_db.connect(str(self.db))
        self.addCleanup(self.conn.close)

    def add(self, company, role, status, day, email_id, summary=None):
        return tracker_db.upsert_application(self.conn, company, role, status, day,
                                             summary or f"{status} email", email_id=email_id)

    def export(self):
        paths = export.export_tracker(self.conn, self.tmp / "out", today=TODAY)
        apps = {r["company"]: r for r in read_csv(paths["applications"])}
        return apps, read_csv(paths["events"])

    def test_columns_and_one_row_per_application(self):
        self.add("Harbor Capital", "Business Analyst Intern", "applied", "2026-11-01", "e1")
        self.add("Harbor Capital", "Business Analyst Intern", "interview", "2026-11-10", "e2")
        self.add("Skyline Airways", "Pricing Intern", "applied", "2026-11-20", "e3")
        paths = export.export_tracker(self.conn, self.tmp / "out", today=TODAY)
        with open(paths["applications"], newline="", encoding="utf-8-sig") as f:
            header = next(csv.reader(f))
        self.assertEqual(header, export.APPLICATION_COLUMNS)
        apps, events = self.export()
        self.assertEqual(sorted(apps), ["Harbor Capital", "Skyline Airways"])
        self.assertEqual(len(events), 3)

    def test_days_to_response_counts_from_the_application_email(self):
        self.add("Harbor Capital", "Business Analyst Intern", "applied", "2026-11-01", "e1")
        self.add("Harbor Capital", "Business Analyst Intern", "interview", "2026-11-10", "e2")
        harbor = self.export()[0]["Harbor Capital"]
        self.assertEqual(harbor["status"], "interview")
        self.assertEqual(harbor["heard_back"], "1")
        self.assertEqual(harbor["first_response_date"], "2026-11-10")
        self.assertEqual(harbor["days_to_response"], "9")
        self.assertEqual(harbor["days_since_update"], "21")          # 10 Nov -> 1 Dec

    def test_no_reply_yet(self):
        self.add("Skyline Airways", "Pricing Intern", "applied", "2026-11-20", "e1")
        skyline = self.export()[0]["Skyline Airways"]
        self.assertEqual(skyline["heard_back"], "0")
        self.assertEqual(skyline["first_response_date"], "")
        self.assertEqual(skyline["days_to_response"], "")

    def test_first_email_already_a_reply_leaves_days_to_response_blank(self):
        # The agent never saw the application go out, so 0 days would be a lie.
        self.add("Atlas Retail", "Pricing Analyst Intern", "rejected", "2026-11-05", "e1")
        atlas = self.export()[0]["Atlas Retail"]
        self.assertEqual(atlas["heard_back"], "1")
        self.assertEqual(atlas["first_response_date"], "2026-11-05")
        self.assertEqual(atlas["days_to_response"], "")

    def test_withdrawing_is_not_hearing_back(self):
        self.add("Prairie Air", "Revenue Intern", "applied", "2026-11-01", "e1")
        self.add("Prairie Air", "Revenue Intern", "withdrawn", "2026-11-03", "e2")
        self.assertEqual(self.export()[0]["Prairie Air"]["heard_back"], "0")

    def test_followups_are_counted(self):
        self.add("Northbridge Consulting", "Data Analyst Intern", "applied", "2026-11-01", "e1")
        app = tracker_db.find_applications(self.conn, "Northbridge")[0]
        tracker_db.record_followup(self.conn, app, "priya@northbridge.example", "Following up")
        self.assertEqual(self.export()[0]["Northbridge Consulting"]["followups_drafted"], "1")

    def test_bad_dates_leave_blank_cells_instead_of_crashing(self):
        self.add("Harbor Capital", "Business Analyst Intern", "applied", "next Tuesday", "e1")
        harbor = self.export()[0]["Harbor Capital"]
        self.assertEqual(harbor["days_since_update"], "")

    def test_events_are_in_date_order_with_company_and_role(self):
        self.add("Harbor Capital", "Business Analyst Intern", "applied", "2026-11-01", "e1")
        self.add("Atlas Retail", "Pricing Analyst Intern", "applied", "2026-10-15", "e2")
        self.add("Harbor Capital", "Business Analyst Intern", "interview", "2026-11-10", "e3")
        events = self.export()[1]
        self.assertEqual([e["event_date"] for e in events], ["2026-10-15", "2026-11-01", "2026-11-10"])
        self.assertEqual(events[0]["company"], "Atlas Retail")
        self.assertEqual(events[2]["role"], "Business Analyst Intern")

    def test_commas_quotes_and_accents_survive(self):
        summary = 'Invite for "Superday", Paris office, café at 9'
        self.add("Société Générale", "Sales Intern", "interview", "2026-11-01", "e1", summary=summary)
        apps, events = self.export()
        self.assertIn("Société Générale", apps)
        self.assertEqual(events[0]["summary"], summary)

    def test_running_again_overwrites_instead_of_appending(self):
        self.add("Harbor Capital", "Business Analyst Intern", "applied", "2026-11-01", "e1")
        self.export()
        apps, events = self.export()
        self.assertEqual(len(apps), 1)
        self.assertEqual(len(events), 1)

    def test_export_does_not_change_the_tracker(self):
        self.add("Harbor Capital", "Business Analyst Intern", "applied", "2026-11-01", "e1")
        before = tracker_db.all_applications(self.conn)
        self.export()
        self.assertEqual(tracker_db.all_applications(self.conn), before)


class ExportCommandTests(unittest.TestCase):
    """`python main.py export`, run from a temporary folder."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.old_cwd = os.getcwd()
        os.chdir(self.tmp)                    # main.py's tracker paths are relative to where you run it
        self.addCleanup(os.chdir, self.old_cwd)

    def run_export(self, fake=True):
        out = io.StringIO()
        with redirect_stdout(out):
            main.cmd_export(argparse.Namespace(fake=fake, out="exports"))
        return out.getvalue()

    def test_missing_tracker_gives_a_clear_message_and_creates_nothing(self):
        with self.assertRaises(SystemExit) as stop:
            self.run_export()
        self.assertIn("Run the agent first", str(stop.exception))
        self.assertFalse((self.tmp / main.PRACTICE_DB).exists())
        self.assertFalse((self.tmp / "exports").exists())

    def test_exports_the_practice_tracker(self):
        with closing(tracker_db.connect(main.PRACTICE_DB)) as conn:
            tracker_db.upsert_application(conn, "Harbor Capital", "Business Analyst Intern",
                                          "applied", "2026-11-01", "applied email", email_id="e1")
        printed = self.run_export()
        self.assertIn("Exported 1 applications", printed)
        self.assertEqual(len(read_csv(self.tmp / "exports" / "applications.csv")), 1)

    def test_real_tracker_is_the_default(self):
        with mock.patch.object(tracker_db, "DB_PATH", "real.db"):
            with self.assertRaises(SystemExit) as stop:
                self.run_export(fake=False)
        self.assertIn("real.db", str(stop.exception))


if __name__ == "__main__":
    unittest.main()
