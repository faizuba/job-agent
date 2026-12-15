"""
Tests for the automated eval (evaluate.py).

    python -m unittest discover tests        free: no AI, no internet

A grader is code too, and a buggy grader is worse than none: it gives you a confident
wrong score. So most tests here check the GRADER. A "scripted agent" replays the tool
calls a correct run would make (no model involved), and then we break that script on
purpose, one mistake at a time, to prove the grader notices each mistake.

The last test runs the REAL agent and checks it scores 100%. It costs API credit, so it
is skipped unless you ask for it:

    RUN_LIVE_EVAL=1 python -m unittest tests.test_eval
"""

import argparse
import io
import os
import sys
import tempfile
import types
import unittest
from contextlib import closing, redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import evaluate
import tracker_db
from tools import run_tool

# What a correct run does, step by step, as (action, arguments...).
CORRECT_SCRIPT = [
    ("update", "e01", "Skyline Airways", "Sales Strategy & Pricing Intern", "applied"),
    ("update", "e02", "Northbridge Consulting", "Data Analyst Intern", "applied"),
    ("update", "e03", "Harbor Capital", "Business Analyst Intern", "applied"),
    ("update", "e04", "Harbor Capital", "Business Analyst Intern", "assessment"),
    ("update", "e05", "Harbor Capital", "Business Analyst Intern", "interview"),
    # The late "we received your application" email. The code guardrail keeps 'interview'.
    ("update", "e06", "Harbor Capital", "Business Analyst Intern", "applied"),
    ("update", "e07", "Atlas Retail", "Pricing Analyst Intern", "rejected"),
    ("skip", "e08"),
    ("skip", "e09"),
    ("update", "e10", "Prairie Air", "Revenue Management Intern", "applied"),
    ("skip", "e11"),
    ("update", "e12", "Northbridge Consulting", "Strategy Consulting Intern", "applied"),
    ("draft", "priya.shah@northbridge.example", "Northbridge Consulting", "Data Analyst Intern"),
]


def scripted_agent(script):
    """Build a stand-in for agent.run_agent that performs `script` through the real tools."""
    def agent(task, ctx, verbose=False, cache=True, log=None):
        for action, *args in script:
            if action == "update":
                email_id, company, role, status = args
                run_tool("update_application", {
                    "company": company, "role": role, "status": status,
                    "event_date": ctx.inbox.read(email_id)["date"],
                    "summary": "scripted", "email_id": email_id}, ctx)
            elif action == "skip":
                run_tool("skip_email", {"email_id": args[0], "reason": "scripted"}, ctx)
            elif action == "draft":
                to, company, role = args
                app_id = next(a["id"] for a in tracker_db.find_applications(ctx.conn, company)
                              if a["role"] == role)
                run_tool("create_draft", {"application_id": app_id, "to": to, "subject": "Following up",
                                          "body": "Hi, just checking in."}, ctx)
        return "scripted run finished"
    return agent


def replace_step(script, email_id, new_step):
    """Copy of `script` with the step for `email_id` swapped (or removed if new_step is None)."""
    out = []
    for step in script:
        if len(step) > 1 and step[1] == email_id:
            if new_step is not None:
                out.append(new_step)
        else:
            out.append(step)
    return out


def grade(script):
    return evaluate.run_practice_eval(agent_fn=scripted_agent(script)).card


class GraderTests(unittest.TestCase):
    def test_correct_run_gets_full_marks(self):
        card = grade(CORRECT_SCRIPT)
        self.assertEqual(card.line(), "6/6 statuses, 3/3 skips, 1/1 drafts")
        self.assertTrue(card.perfect, card.problems)

    def test_role_names_match_loosely(self):
        # A real run once stored the role with extra words. Same application, so still correct.
        script = replace_step(CORRECT_SCRIPT, "e01", (
            "update", "e01", "Skyline Airways", "Sales Strategy and Pricing Intern (Summer 2027)", "applied"))
        self.assertTrue(grade(script).perfect)

    def test_wrong_status_is_caught(self):
        # Forgetting the interview email leaves Harbor Capital stuck at 'assessment'.
        card = grade(replace_step(CORRECT_SCRIPT, "e05", None))
        self.assertEqual(card.statuses_correct, 5)
        self.assertFalse(card.perfect)
        self.assertIn("Harbor Capital / Business Analyst Intern: status is 'assessment'", card.problems[0])

    def test_personal_email_tracked_as_application_is_caught(self):
        # Mom mentions an interview. Treating it as an application is a classic agent mistake.
        card = grade(replace_step(CORRECT_SCRIPT, "e09", (
            "update", "e09", "Mom", "Interview", "interview")))
        self.assertEqual(card.skips_correct, 2)
        self.assertTrue(any(p.startswith("Unexpected application: Mom") for p in card.problems))
        self.assertTrue(any(p.startswith("e09") for p in card.problems))

    def test_unhandled_email_is_caught(self):
        card = grade(replace_step(CORRECT_SCRIPT, "e11", None))
        self.assertEqual(card.skips_correct, 2)
        self.assertIn("e11 (career-center newsletter) was never handled", card.problems)

    def test_missing_application_is_caught(self):
        card = grade(replace_step(CORRECT_SCRIPT, "e10", None))
        self.assertIn("Missing application: Prairie Air / Revenue Management Intern", card.problems)

    def test_draft_to_noreply_is_caught(self):
        # Drafting to a noreply address breaks the "never invent an address" rule.
        card = grade(CORRECT_SCRIPT + [
            ("draft", "noreply@prairieair.example", "Prairie Air", "Revenue Management Intern")])
        self.assertEqual(card.drafts_correct, 1)          # the right draft still counts...
        self.assertFalse(card.perfect)                     # ...but the run isn't perfect
        self.assertIn("Unexpected draft to noreply@prairieair.example", card.problems)

    def test_missing_draft_is_caught(self):
        card = grade(CORRECT_SCRIPT[:-1])
        self.assertEqual(card.drafts_correct, 0)
        self.assertIn("No follow-up draft to priya.shah@northbridge.example", card.problems)

    def test_each_role_at_the_same_company_is_checked_separately(self):
        # Two Northbridge applications: finding one must not count for the other.
        card = grade(replace_step(CORRECT_SCRIPT, "e12", None))
        self.assertIn("Missing application: Northbridge Consulting / Strategy Consulting Intern",
                      card.problems)
        self.assertEqual(card.statuses_correct, 5)

    def test_eval_catches_downgrade_when_guardrail_is_removed(self):
        # README roadmap step 2, "break it on purpose", as a test: switch off the
        # never-move-backwards check and the late e06 email drags Harbor back to 'applied'.
        all_equal = {status: 1 for status in tracker_db.STATUS_RANK}
        with mock.patch.dict(tracker_db.STATUS_RANK, all_equal), \
             mock.patch.object(tracker_db, "FINAL_STATUSES", set()):
            card = grade(CORRECT_SCRIPT)
        self.assertIn("Harbor Capital / Business Analyst Intern: status is 'applied', expected 'interview'",
                      card.problems)

    def test_draft_recipient_parsed_from_display_name(self):
        tmp = Path(tempfile.mkdtemp())
        (tmp / "d1.txt").write_text("To: Priya Shah <Priya.Shah@northbridge.example>\nSubject: Hi\n\nBody\n")
        (tmp / "empty.txt").write_text("")
        self.assertEqual(evaluate.read_draft_recipients(tmp), ["priya.shah@northbridge.example"])
        self.assertEqual(evaluate.read_draft_recipients(tmp / "missing"), [])

    def test_eval_never_touches_the_practice_tracker(self):
        practice = Path(evaluate.__file__).with_name("tracker_practice.db")
        existed = practice.exists()
        before = practice.stat().st_mtime if existed else None
        grade(CORRECT_SCRIPT)
        self.assertEqual(practice.exists(), existed)
        if existed:
            self.assertEqual(practice.stat().st_mtime, before)

    def test_summary_over_several_runs(self):
        good = evaluate.run_practice_eval(agent_fn=scripted_agent(CORRECT_SCRIPT))
        bad = evaluate.run_practice_eval(agent_fn=scripted_agent(CORRECT_SCRIPT[:-1]))
        self.assertEqual(evaluate.summarize([good, bad]),
                         "1/2 runs perfect | 12/12 statuses, 6/6 skips, 1/2 drafts")


class ScoreFunctionTests(unittest.TestCase):
    def test_empty_tracker_scores_zero(self):
        tmp = Path(tempfile.mkdtemp())
        with closing(tracker_db.connect(str(tmp / "t.db"))) as conn:
            card = evaluate.score(conn, tmp / "drafts")
        self.assertEqual(card.line(), "0/6 statuses, 0/3 skips, 0/1 drafts")
        self.assertEqual(len(card.problems), 6 + 3 + 1)


class EvalCommandTests(unittest.TestCase):
    """`python main.py eval`, with the real agent swapped for the scripted one (free)."""

    def run_command(self, script, runs):
        import main
        fake_agent = types.ModuleType("agent")              # stands in for agent.py
        fake_agent.MODEL, fake_agent.run_agent = "scripted", scripted_agent(script)
        out = io.StringIO()
        with mock.patch.dict(sys.modules, {"agent": fake_agent}), \
             mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "not-a-real-key"}), \
             redirect_stdout(out):
            main.cmd_eval(argparse.Namespace(runs=runs, no_cache=False))
        return out.getvalue()

    def test_all_runs_pass(self):
        output = self.run_command(CORRECT_SCRIPT, runs=2)
        self.assertIn("Run 2: 6/6 statuses, 3/3 skips, 1/1 drafts  PASS", output)
        self.assertIn("2/2 runs perfect", output)

    def test_failing_run_prints_problems_and_exits_1(self):
        with self.assertRaises(SystemExit) as stop:
            self.run_command(CORRECT_SCRIPT[:-1], runs=1)
        self.assertEqual(stop.exception.code, 1)


@unittest.skipUnless(os.environ.get("RUN_LIVE_EVAL") == "1",
                     "costs API credit; run with RUN_LIVE_EVAL=1 to include it")
class LiveEvalTest(unittest.TestCase):
    def test_real_agent_scores_100_percent(self):
        run = evaluate.run_practice_eval()
        print(f"\nLive eval: {run.card.line()} | cost ${run.cost_usd or 0:.4f} | log: {run.log_path}")
        self.assertTrue(run.card.perfect, "\n".join(run.card.problems))


if __name__ == "__main__":
    unittest.main()
