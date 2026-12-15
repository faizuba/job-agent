"""
Tests for the tools and database. No AI and no internet needed:
    python -m unittest discover tests

Testing tools on their own is a habit worth keeping. If a tool is buggy, the
agent will look "dumb" and you'll waste time blaming the prompt.
"""

import os
import sys
import tempfile
import unittest
from datetime import date, timedelta
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.chdir(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import tracker_db
from inbox import FakeInbox
from tools import ToolContext, run_tool


class ToolTestCase(unittest.TestCase):
    """Shared setup: an empty tracker and the practice inbox, in a temporary folder."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db_path = os.path.join(self.tmp, "test.db")
        self.conn = tracker_db.connect(self.db_path)
        self.ctx = self.new_run()

    def new_run(self):
        """What main.py builds at the start of every run: the per-run counters start at zero."""
        return ToolContext(FakeInbox(drafts_dir=os.path.join(self.tmp, "drafts")),
                           self.conn, max_drafts=2)

    def draft(self, application_id, to="a@b.example"):
        return run_tool("create_draft", {"application_id": application_id, "to": to,
                                         "subject": "Follow-up", "body": "Hi"}, self.ctx)

    def draft_count(self):
        folder = os.path.join(self.tmp, "drafts")
        return len(os.listdir(folder)) if os.path.exists(folder) else 0

    def update(self, status, email_id, company="Harbor Capital", role="Business Analyst Intern",
               day="2026-11-01"):
        return run_tool("update_application", {
            "company": company, "role": role, "status": status,
            "event_date": day, "summary": "test", "email_id": email_id}, self.ctx)


class ToolTests(ToolTestCase):
    def test_search_finds_and_flags_processed(self):
        results = run_tool("search_emails", {"query": "application"}, self.ctx)
        self.assertTrue(len(results) >= 5)
        self.update("applied", results[0]["id"])
        again = run_tool("search_emails", {"query": "application"}, self.ctx)
        self.assertTrue(again[0]["already_processed"])

    def test_status_moves_forward(self):
        self.update("applied", "e03")
        out = self.update("interview", "e05")
        self.assertIn("-> 'interview'", out["action"])

    def test_status_never_moves_backwards(self):
        self.update("interview", "e05")
        out = self.update("applied", "e06")          # the late duplicate confirmation
        self.assertIn("kept status 'interview'", out["action"])
        self.assertEqual(tracker_db.find_applications(self.conn, "harbor")[0]["status"], "interview")

    def test_final_status_is_locked(self):
        self.update("rejected", "e07", company="Atlas Retail", role="Pricing Analyst Intern")
        self.update("interview", "x1", company="Atlas Retail", role="Pricing Analyst Intern")
        self.assertEqual(tracker_db.find_applications(self.conn, "atlas")[0]["status"], "rejected")

    def test_invalid_status_rejected(self):
        with self.assertRaises(ValueError):
            self.update("ghosted", "e01")

    def test_stale_detection(self):
        self.update("applied", "e02", company="Northbridge Consulting", role="Data Analyst Intern",
                    day="2020-01-01")
        stale = run_tool("list_stale_applications", {"days": 14}, self.ctx)
        self.assertEqual(stale[0]["company"], "Northbridge Consulting")

    def test_skip_marks_processed(self):
        run_tool("skip_email", {"email_id": "e08", "reason": "job alert"}, self.ctx)
        self.assertTrue(tracker_db.is_processed(self.conn, "e08"))

    def test_draft_limit_enforced(self):
        # Three different applications, so only the per-run cap (2 here) can stop the third.
        ids = [self.update("applied", f"x{i}", role=f"Intern {i}")["application_id"] for i in range(3)]
        self.assertNotIn("error", self.draft(ids[0]))
        self.assertNotIn("error", self.draft(ids[1]))
        self.assertIn("Draft limit reached", self.draft(ids[2])["error"])
        self.assertEqual(self.draft_count(), 2)


class FollowUpTests(ToolTestCase):
    """One follow-up per silence: the agent runs every morning, but must not nag every morning."""

    def days_ago(self, n):
        return (date.today() - timedelta(days=n)).isoformat()

    def stale(self):
        result = run_tool("list_stale_applications", {"days": 14}, self.ctx)
        return [] if result == "None." else result

    def test_three_mornings_one_draft(self):
        self.update("applied", "e02", day=self.days_ago(20))
        for _ in range(3):
            self.ctx = self.new_run()                # same tracker, new morning
            for app in self.stale():
                self.draft(app["id"])
        self.assertEqual(self.draft_count(), 1)

    def test_second_draft_is_refused_even_if_the_model_asks(self):
        app_id = self.update("applied", "e02", day=self.days_ago(20))["application_id"]
        self.draft(app_id)
        self.ctx = self.new_run()
        again = self.draft(app_id, to="someone.else@harborcapital.example")
        self.assertIn("already drafted", again["error"])
        self.assertEqual(self.draft_count(), 1)
        self.assertEqual(self.ctx.drafts_created, 0)      # a refusal doesn't use up the per-run cap

    def test_news_then_silence_allows_a_new_follow_up(self):
        app_id = self.update("applied", "e03", day=self.days_ago(40))["application_id"]
        self.draft(app_id)
        self.assertEqual(self.stale(), [])                # quiet for 40 days, but already chased
        self.update("assessment", "e04", day=self.days_ago(16))     # they replied, then went quiet
        self.assertEqual([a["id"] for a in self.stale()], [app_id])
        self.assertNotIn("error", self.draft(app_id))

    def test_two_roles_at_one_company_are_separate(self):
        first = self.update("applied", "x1", role="Data Analyst Intern", day=self.days_ago(20))
        second = self.update("applied", "x2", role="Strategy Intern", day=self.days_ago(20))
        self.draft(first["application_id"])
        self.assertEqual([a["id"] for a in self.stale()], [second["application_id"]])
        self.assertNotIn("error", self.draft(second["application_id"]))

    def test_unknown_application_is_refused(self):
        self.assertIn("No application with id 999", self.draft(999)["error"])
        self.assertEqual(self.draft_count(), 0)

    def test_failed_draft_can_be_retried(self):
        app_id = self.update("applied", "e02", day=self.days_ago(20))["application_id"]
        with mock.patch.object(self.ctx.inbox, "create_draft", side_effect=OSError("Gmail is down")):
            with self.assertRaises(OSError):
                self.draft(app_id)
        self.assertEqual([a["id"] for a in self.stale()], [app_id])

    def test_tracker_made_before_this_feature_still_works(self):
        self.update("applied", "e02", day=self.days_ago(20))
        self.conn.execute("DROP TABLE followups")          # what an older tracker.db looks like
        self.conn.close()
        self.conn = tracker_db.connect(self.db_path)
        self.ctx = self.new_run()
        self.assertEqual(len(self.stale()), 1)


if __name__ == "__main__":
    unittest.main()
