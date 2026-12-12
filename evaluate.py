"""
evaluate.py: grades a practice run automatically, so "it seemed to work" becomes a score.

The README table "What a correct practice run looks like" is the answer key. Until now
you checked it by eye after every run. This file turns that table into data (the
EXPECTED_* constants below) and checks a finished run against it:

    6/6 statuses, 3/3 skips, 1/1 drafts

Two parts:
  score()              looks at a tracker database + drafts folder and fills in a Scorecard.
                       No AI involved, so it's free and can be tested on its own.
  run_practice_eval()  runs the agent once on the practice inbox, on a FRESH tracker in a
                       temporary folder (so your own practice tracker is never touched),
                       then calls score(). This one calls the model, so it costs API credit.

Used by `python main.py eval --runs 3` and by tests/test_eval.py.
"""

import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

import tracker_db

FAKE_INBOX = Path(__file__).with_name("sample_data") / "fake_inbox.json"

# ----------------------------------------------------------------------------
# The answer key (keep it in sync with the README table)
# ----------------------------------------------------------------------------
# (company, role, expected final status). One row per application in the practice inbox.
EXPECTED_APPLICATIONS = [
    ("Skyline Airways", "Sales Strategy & Pricing Intern", "applied"),
    ("Northbridge Consulting", "Data Analyst Intern", "applied"),
    ("Northbridge Consulting", "Strategy Consulting Intern", "applied"),
    ("Harbor Capital", "Business Analyst Intern", "interview"),   # must NOT fall back to applied (e06)
    ("Atlas Retail", "Pricing Analyst Intern", "rejected"),
    ("Prairie Air", "Revenue Management Intern", "applied"),
]

# Emails that are NOT about the user's own applications and should be skipped.
EXPECTED_SKIPS = {
    "e08": "job-board alert",
    "e09": "message from Mom that mentions an interview",
    "e11": "career-center newsletter",
}

# The only follow-up draft a correct run creates: Northbridge's Data Analyst application
# is 20 days old and came from a real person. Skyline and Prairie Air are stale too, but
# they wrote from noreply addresses, so there's nobody to reply to.
EXPECTED_DRAFT_RECIPIENTS = ["priya.shah@northbridge.example"]


# ----------------------------------------------------------------------------
# The result of grading one run
# ----------------------------------------------------------------------------
@dataclass
class Scorecard:
    statuses_correct: int = 0
    skips_correct: int = 0
    drafts_correct: int = 0
    # Everything that went wrong, in plain English. Empty list = perfect run.
    problems: list[str] = field(default_factory=list)

    @property
    def perfect(self) -> bool:
        # Extra mistakes (an application that shouldn't exist, a draft to the wrong person)
        # don't lower the counts above, but they still count as problems. So "perfect"
        # means "no problems at all", not just "all counts full".
        return not self.problems

    def line(self) -> str:
        return (f"{self.statuses_correct}/{len(EXPECTED_APPLICATIONS)} statuses, "
                f"{self.skips_correct}/{len(EXPECTED_SKIPS)} skips, "
                f"{self.drafts_correct}/{len(EXPECTED_DRAFT_RECIPIENTS)} drafts")


# ----------------------------------------------------------------------------
# Loose name matching
# ----------------------------------------------------------------------------
# The model doesn't always copy names exactly. One run stored
# "Sales Strategy & Pricing Intern (Summer 2027)". That's the right application, so the
# grader shouldn't fail it. We compare sets of words instead of exact strings.

def _words(text: str) -> set[str]:
    """'Sales Strategy & Pricing Intern (Summer 2027)' -> {'sales','strategy','pricing','intern'}"""
    text = re.sub(r"\(.*?\)", " ", text.lower())         # drop anything in parentheses
    return set(re.findall(r"[a-z0-9]+", text)) - {"and"}   # '&' vs 'and' shouldn't matter


def _company_matches(expected: str, actual: str) -> bool:
    # Either name may be the shorter one: "Northbridge" vs "Northbridge Consulting".
    e, a = _words(expected), _words(actual)
    return bool(e) and bool(a) and (e <= a or a <= e)


def _role_matches(expected: str, actual: str) -> bool:
    # Every word of the expected role must appear. Extra words in the stored role are fine.
    return _words(expected) <= _words(actual)


def _email_address(text: str) -> str:
    """'Priya Shah <priya.shah@northbridge.example>' -> 'priya.shah@northbridge.example'"""
    found = re.search(r"[\w.+-]+@[\w-]+(\.[\w-]+)+", text)
    return found.group(0).lower() if found else text.strip().lower()


def read_draft_recipients(drafts_dir) -> list[str]:
    """FakeInbox saves each draft as a text file whose first line is 'To: ...'."""
    drafts_dir = Path(drafts_dir)
    if not drafts_dir.exists():
        return []
    recipients = []
    for path in sorted(drafts_dir.glob("*.txt")):
        lines = path.read_text().splitlines()
        first_line = lines[0] if lines else ""
        if first_line.startswith("To:"):
            recipients.append(_email_address(first_line[3:]))
    return recipients


# ----------------------------------------------------------------------------
# Grading
# ----------------------------------------------------------------------------
def score(conn, drafts_dir) -> Scorecard:
    """Compare a finished practice run (tracker + drafts folder) with the answer key."""
    card = Scorecard()

    # 1) Statuses: find each expected application in the tracker and check its status.
    rows = tracker_db.all_applications(conn)
    unmatched = list(rows)                        # rows not yet paired with an expected one
    for company, role, want in EXPECTED_APPLICATIONS:
        row = next((r for r in unmatched
                    if _company_matches(company, r["company"]) and _role_matches(role, r["role"])),
                   None)
        if row is None:
            card.problems.append(f"Missing application: {company} / {role}")
            continue
        unmatched.remove(row)                     # each row can only answer one expected line
        if row["status"] == want:
            card.statuses_correct += 1
        else:
            card.problems.append(f"{company} / {role}: status is '{row['status']}', expected '{want}'")
    # Anything left over is an application that shouldn't exist (e.g. Mom's dinner email).
    for r in unmatched:
        card.problems.append(f"Unexpected application: {r['company']} / {r['role']} ({r['status']})")

    # 2) Skips: the noise emails should be marked "skipped", not turned into applications.
    for email_id, what in EXPECTED_SKIPS.items():
        row = conn.execute("SELECT outcome FROM processed_emails WHERE email_id=?",
                           (email_id,)).fetchone()
        if row and row["outcome"].startswith("skipped"):
            card.skips_correct += 1
        elif row:
            card.problems.append(f"{email_id} ({what}) should be skipped, but: {row['outcome']}")
        else:
            card.problems.append(f"{email_id} ({what}) was never handled")

    # 3) Drafts: exactly one follow-up, to the right person.
    remaining = read_draft_recipients(drafts_dir)
    for to in EXPECTED_DRAFT_RECIPIENTS:
        if to in remaining:
            remaining.remove(to)
            card.drafts_correct += 1
        else:
            card.problems.append(f"No follow-up draft to {to}")
    for to in remaining:
        card.problems.append(f"Unexpected draft to {to}")

    return card


# ----------------------------------------------------------------------------
# Running the agent and grading it
# ----------------------------------------------------------------------------
@dataclass
class EvalRun:
    card: Scorecard
    summary: str                 # the agent's final message
    cost_usd: float | None       # None if the model isn't in costs.PRICES
    log_path: Path | None        # the step-by-step JSON log in runs/


def run_practice_eval(agent_fn=None, cache: bool = True, verbose: bool = False,
                      max_drafts: int = 3) -> EvalRun:
    """Run the agent once on the practice inbox with a brand-new tracker, then grade it.

    agent_fn defaults to the real agent.run_agent (costs API credit). Tests pass in a
    scripted stand-in with the same signature, so the plumbing can be checked for free.
    """
    from inbox import FakeInbox
    from prompts import daily_task
    from run_log import RunLog
    from tools import ToolContext

    if agent_fn is None:
        from agent import MODEL, run_agent    # imported here so the tests don't need the AI library
        agent_fn, model = run_agent, MODEL
    else:
        model = "scripted"

    # A temporary folder that's deleted afterwards: every run starts from zero, and your
    # real practice tracker (tracker_practice.db) and drafts/ folder are never touched.
    with tempfile.TemporaryDirectory() as tmp:
        drafts_dir = Path(tmp) / "drafts"
        conn = tracker_db.connect(str(Path(tmp) / "tracker.db"))
        try:
            ctx = ToolContext(FakeInbox(path=FAKE_INBOX, drafts_dir=drafts_dir), conn,
                              max_drafts=max_drafts)
            task = daily_task(30)
            log = RunLog(model, "practice", cache, task)
            summary = agent_fn(task, ctx, verbose=verbose, cache=cache, log=log)
            card = score(conn, drafts_dir)
        finally:
            conn.close()

    cost = log.data.get("totals", {}).get("cost_usd")    # filled in when the run log finishes
    return EvalRun(card, summary, cost, ctx.log_path)


def summarize(runs: list[EvalRun]) -> str:
    """One line for several runs, e.g. '2/3 runs perfect | 18/18 statuses, ... | cost $0.0120'."""
    n = len(runs)
    total = lambda attr: sum(getattr(r.card, attr) for r in runs)
    line = (f"{sum(r.card.perfect for r in runs)}/{n} runs perfect | "
            f"{total('statuses_correct')}/{n * len(EXPECTED_APPLICATIONS)} statuses, "
            f"{total('skips_correct')}/{n * len(EXPECTED_SKIPS)} skips, "
            f"{total('drafts_correct')}/{n * len(EXPECTED_DRAFT_RECIPIENTS)} drafts")
    costs = [r.cost_usd for r in runs if r.cost_usd is not None]
    if costs:
        line += f" | total cost ${sum(costs):.4f}"
    return line
