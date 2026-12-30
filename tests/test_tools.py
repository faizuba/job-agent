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
from tools import ToolContext, check_event_date, check_follow_up_allowed, run_tool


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



class EventDateTests(ToolTestCase):
    """The guardrail on dates the model writes (check_event_date in tools.py)."""

    def test_real_dates_are_kept(self):
        out = self.update("applied", "e01", day="2026-11-01")
        self.assertEqual(out["action"], "created")
        self.assertEqual(tracker_db.find_applications(self.conn, "harbor")[0]["applied_date"], "2026-11-01")

    def test_a_missing_date_means_today(self):
        run_tool("update_application", {"company": "Harbor Capital", "role": "Business Analyst Intern",
                                        "status": "applied", "summary": "test", "email_id": "e01"}, self.ctx)
        app = tracker_db.find_applications(self.conn, "harbor")[0]
        self.assertEqual(app["applied_date"], date.today().isoformat())

    def test_other_date_formats_are_refused_and_nothing_is_saved(self):
        for bad in ["Nov 3, 2026", "11/03/2026", "2026-11-3", "20261103", "2026-02-30", "2026-11-01T09:00", "next Tuesday"]:
            with self.subTest(bad=bad):
                with self.assertRaisesRegex(ValueError, "YYYY-MM-DD"):
                    self.update("applied", "e01", day=bad)
        self.assertEqual(tracker_db.all_applications(self.conn), [])
        self.assertFalse(tracker_db.is_processed(self.conn, "e01"), "the email is still waiting to be handled")

    def test_future_dates_are_refused(self):
        next_week = (date.today() + timedelta(days=7)).isoformat()
        with self.assertRaisesRegex(ValueError, "in the future"):
            self.update("interview", "e05", day=next_week)
        self.assertEqual(tracker_db.all_applications(self.conn), [])

    def test_tomorrow_is_allowed_for_time_zones(self):
        # An email sent late in the evening in Asia can carry tomorrow's date here.
        today = date(2026, 12, 1)
        self.assertEqual(check_event_date("2026-12-02", today), "2026-12-02")
        with self.assertRaises(ValueError):
            check_event_date("2026-12-03", today)

    def test_spaces_around_a_date_are_fine(self):
        self.assertEqual(check_event_date(" 2026-11-01 ", date(2026, 12, 1)), "2026-11-01")

    def test_the_error_tells_the_model_what_it_sent(self):
        # agent.py turns an exception from run_tool into an is_error tool result, so the
        # model reads this message and tries again with a real date.
        with self.assertRaises(ValueError) as caught:
            self.update("applied", "e01", day="Nov 3, 2026")
        self.assertIn("got 'Nov 3, 2026'", str(caught.exception))

    def test_a_bad_date_can_no_longer_hide_an_application_from_follow_ups(self):
        # What used to happen: "Nov 3, 2026" sorts after every real date, so the
        # application never looked stale. Now only a real date gets in, and it's found.
        with self.assertRaises(ValueError):
            self.update("applied", "e02", day="Nov 3, 2020")
        self.update("applied", "e02", day="2020-11-03")
        stale = run_tool("list_stale_applications", {"days": 14}, self.ctx)
        self.assertEqual([a["company"] for a in stale], ["Harbor Capital"])


class FollowUpGuardrailTests(ToolTestCase):
    """create_draft only chases applications that are still waiting and have gone quiet
    (check_follow_up_allowed in tools.py), whatever application_id the model sends."""

    def days_ago(self, n):
        return (date.today() - timedelta(days=n)).isoformat()

    def test_applications_past_the_waiting_stage_are_refused(self):
        for i, status in enumerate(["interview", "offer", "rejected", "withdrawn"]):
            with self.subTest(status=status):
                app_id = self.update(status, f"x{i}", role=f"Intern {i}",
                                     day=self.days_ago(30))["application_id"]
                out = self.draft(app_id)
                self.assertIn(f"is at '{status}'", out["error"])
        self.assertEqual(self.draft_count(), 0)
        self.assertEqual(tracker_db.stale_applications(self.conn), [])

    def test_recent_news_is_refused(self):
        app_id = self.update("assessment", "e04", day=self.days_ago(3))["application_id"]
        out = self.draft(app_id)
        self.assertIn("less than 14 days ago", out["error"])
        self.assertIn(self.days_ago(3), out["error"], "the error says when the last news was")
        self.assertEqual(self.draft_count(), 0)

    def test_14_days_of_silence_is_enough_13_is_not(self):
        thirteen = self.update("applied", "x1", role="Intern A", day=self.days_ago(13))["application_id"]
        fourteen = self.update("applied", "x2", role="Intern B", day=self.days_ago(14))["application_id"]
        self.assertIn("error", self.draft(thirteen))
        self.assertNotIn("error", self.draft(fourteen))
        self.assertEqual(self.draft_count(), 1)

    def test_waiting_statuses_can_be_followed_up(self):
        for i, status in enumerate(["applied", "assessment"]):
            with self.subTest(status=status):
                app_id = self.update(status, f"x{i}", role=f"Intern {i}",
                                     day=self.days_ago(20))["application_id"]
                self.assertNotIn("error", self.draft(app_id))
        self.assertEqual(self.draft_count(), 2)

    def test_a_refusal_does_not_use_up_the_per_run_cap(self):
        fresh = self.update("applied", "x1", role="Intern A", day=self.days_ago(1))["application_id"]
        quiet = [self.update("applied", f"y{i}", role=f"Intern B{i}", day=self.days_ago(20))["application_id"]
                 for i in range(2)]
        for _ in range(3):
            self.assertIn("error", self.draft(fresh))
        self.assertEqual(self.ctx.drafts_created, 0)
        for app_id in quiet:                      # the cap is 2 in these tests: both still fit
            self.assertNotIn("error", self.draft(app_id))

    def test_create_draft_agrees_with_list_stale_applications(self):
        # Every mix of status and age: create_draft must accept exactly what the list shows.
        for status in tracker_db.STATUS_RANK:
            for age in (0, 13, 14, 40):
                self.update(status, f"{status}-{age}", role=f"{status} {age}", day=self.days_ago(age))
        listed = {a["id"] for a in tracker_db.stale_applications(self.conn)}
        allowed = {a["id"] for a in tracker_db.all_applications(self.conn)
                   if check_follow_up_allowed(a) is None}
        self.assertEqual(listed, allowed)
        self.assertEqual(len(listed), 4)          # applied and assessment, at 14 and 40 days

    def test_the_rule_on_its_own(self):
        app = {"company": "Northbridge", "role": "Data Analyst", "status": "applied",
               "last_update": "2026-11-17"}
        self.assertIsNone(check_follow_up_allowed(app, today=date(2026, 12, 1)))         # 14 days
        self.assertIsNotNone(check_follow_up_allowed(app, today=date(2026, 11, 30)))     # 13 days
        self.assertIsNone(check_follow_up_allowed(app, stale_days=7, today=date(2026, 11, 24)))


if __name__ == "__main__":
    unittest.main()
