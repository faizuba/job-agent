"""
tools.py — the agent's hands.

Two halves:
  1. TOOL_SCHEMAS: what we TELL the model about each tool (name, description, inputs).
     The model never sees your Python code, only these descriptions. Clear
     descriptions are the single biggest factor in whether the agent uses tools well.
  2. run_tool(): what actually HAPPENS when the model asks for a tool.
     The model only *requests*; your code decides whether and how to run it.
     That's where guardrails live.
"""

import re
from datetime import date, timedelta

import tracker_db

STATUSES = list(tracker_db.STATUS_RANK)

TOOL_SCHEMAS = [
    {
        "name": "search_emails",
        "description": (
            "Search the user's inbox. Returns a list of emails (id, from, subject, date, snippet) "
            "and whether each was already processed on a previous run. Uses Gmail search syntax, "
            "e.g. 'application OR interview OR assessment OR offer OR unfortunately'. "
            "Skip emails marked already_processed=true."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Gmail-style search query."},
                "newer_than_days": {"type": "integer", "description": "Only emails from the last N days."},
                "max_results": {"type": "integer", "description": "Default 20, max 50."},
            },
            "required": ["query"],
        },
    },
    {
        "name": "read_email",
        "description": "Read the full text of one email by id. Use when the snippet isn't enough "
                       "to tell the company, role, or what happened.",
        "input_schema": {
            "type": "object",
            "properties": {"email_id": {"type": "string"}},
            "required": ["email_id"],
        },
    },
    {
        "name": "find_application",
        "description": "Look up existing tracker rows for a company (partial, case-insensitive match). "
                       "Call this before update_application so you reuse the exact role name already stored.",
        "input_schema": {
            "type": "object",
            "properties": {"company": {"type": "string"}},
            "required": ["company"],
        },
    },
    {
        "name": "update_application",
        "description": (
            "Create or update a job application in the tracker based on one email. "
            "Status meanings: applied = confirmation received; assessment = online test / HireVue / case; "
            "interview = interview scheduled or completed; offer = offer extended; "
            "rejected = they declined; withdrawn = the user withdrew. "
            "Statuses never move backwards; the tool will tell you if it kept the old status."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "company": {"type": "string", "description": "Company name, e.g. 'Skyline Airways'."},
                "role": {"type": "string", "description": "Job title as written in the email."},
                "status": {"type": "string", "enum": STATUSES},
                "event_date": {"type": "string",
                               "description": "The date the email was sent, YYYY-MM-DD. Not a future "
                                              "interview or deadline date: put those in notes."},
                "summary": {"type": "string", "description": "One sentence: what this email said."},
                "email_id": {"type": "string", "description": "The email this update came from."},
                "notes": {"type": "string", "description": "Optional: deadlines, interviewer names, links."},
            },
            "required": ["company", "role", "status", "event_date", "summary", "email_id"],
        },
    },
    {
        "name": "skip_email",
        "description": "Mark an email as not about one of the user's own applications (job alerts, "
                       "newsletters, marketing, personal mail) so future runs ignore it.",
        "input_schema": {
            "type": "object",
            "properties": {
                "email_id": {"type": "string"},
                "reason": {"type": "string", "description": "Short reason, e.g. 'LinkedIn job alert'."},
            },
            "required": ["email_id", "reason"],
        },
    },
    {
        "name": "list_stale_applications",
        "description": "List applications still in 'applied' or 'assessment' with no update for N days. "
                       "These are candidates for a polite follow-up. Applications that already got a "
                       "follow-up draft are left out until there is news and they go quiet again.",
        "input_schema": {
            "type": "object",
            "properties": {"days": {"type": "integer", "description": "Default 14."}},
        },
    },
    {
        "name": "create_draft",
        "description": "Save a follow-up email as a DRAFT for the user to review. It is never sent automatically. "
                       "Keep it short (under 120 words), polite, and specific to the company and role. "
                       "Only for applications from list_stale_applications: still at 'applied' or "
                       "'assessment' with no news for 14+ days. "
                       "Only one follow-up per application is allowed until the company replies.",
        "input_schema": {
            "type": "object",
            "properties": {
                "application_id": {"type": "integer",
                                   "description": "The application's `id` from list_stale_applications."},
                "to": {"type": "string", "description": "Recipient address (from the original email)."},
                "subject": {"type": "string"},
                "body": {"type": "string"},
            },
            "required": ["application_id", "to", "subject", "body"],
        },
    },
]


def check_event_date(value: str | None, today: date | None = None) -> str:
    """GUARDRAIL: the model writes event dates, so check them before they're saved.

    The tracker compares dates as text ("2026-11-01" < "2026-11-15"), which only works
    for YYYY-MM-DD. "Nov 3, 2026" would sort after every real date, so that application
    would never look stale and never get a follow-up. A future date (an interview next
    week instead of the email's date) does the same. Raising here sends the error back
    to the model, which fixes the date and tries again. Nothing is saved meanwhile.
    """
    today = today or date.today()
    if not value:
        return today.isoformat()
    text = str(value).strip()
    try:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
            raise ValueError
        day = date.fromisoformat(text)
    except ValueError:
        raise ValueError(f"event_date must be the email's date as YYYY-MM-DD, like "
                         f"{today.isoformat()}; got {value!r}") from None
    if day > today + timedelta(days=1):   # one day of slack for time zones
        raise ValueError(f"event_date {text} is in the future. Use the date the email was sent; "
                         f"put a future interview or deadline date in notes instead.")
    return text


def check_follow_up_allowed(app: dict, stale_days: int = tracker_db.STALE_DAYS,
                            today: date | None = None) -> str | None:
    """GUARDRAIL: only chase an application that is still waiting and has gone quiet.

    The model picks the application_id for create_draft. If it picks the wrong one, or
    misreads list_stale_applications, we must not save a "just checking in" draft for an
    application that is already at interview, was rejected, or got an answer yesterday.
    This is the same rule list_stale_applications uses, checked again here in code.

    Returns None when a follow-up is fine, otherwise the reason, which goes back to the
    model as an error so it can move on.
    """
    today = today or date.today()
    name = f"{app['company']} / {app['role']}"
    if app["status"] not in tracker_db.WAITING_STATUSES:
        return (f"{name} is at '{app['status']}', so there is nothing to follow up on. "
                f"Follow-ups are only for applications still at "
                f"{' or '.join(repr(s) for s in tracker_db.WAITING_STATUSES)}.")
    cutoff = (today - timedelta(days=stale_days)).isoformat()
    if app["last_update"] > cutoff:   # YYYY-MM-DD text compares like dates
        return (f"{name} last had news on {app['last_update']}, less than {stale_days} days ago. "
                f"Only follow up after {stale_days} days without news.")
    return None


class ToolContext:
    """Everything tools need, plus per-run guardrail counters."""

    def __init__(self, inbox, conn, max_drafts: int = 3, stale_days: int = tracker_db.STALE_DAYS):
        self.inbox = inbox
        self.conn = conn
        self.max_drafts = max_drafts
        self.stale_days = stale_days   # days without news before a follow-up is allowed
        self.drafts_created = 0
        self.log = []   # human-readable record of every action, printed at the end
        self.log_path = None   # where the full JSON run log was saved (set by agent.py)


def run_tool(name: str, args: dict, ctx: ToolContext):
    """Dispatch a tool request from the model to real code. Returns JSON-able data."""
    if name == "search_emails":
        results = ctx.inbox.search(
            args["query"],
            max_results=min(int(args.get("max_results", 20)), 50),
            newer_than_days=args.get("newer_than_days"),
        )
        for r in results:
            r["already_processed"] = tracker_db.is_processed(ctx.conn, r["id"])
        return results

    if name == "read_email":
        return ctx.inbox.read(args["email_id"])

    if name == "find_application":
        return tracker_db.find_applications(ctx.conn, args["company"]) or "No matching applications."

    if name == "update_application":
        result = tracker_db.upsert_application(
            ctx.conn, args["company"], args["role"], args["status"],
            check_event_date(args.get("event_date")),
            args["summary"], email_id=args.get("email_id"), notes=args.get("notes"),
        )
        ctx.log.append(f"{args['company']} / {args['role']}: {result['action']}")
        return result

    if name == "skip_email":
        tracker_db.mark_processed(ctx.conn, args["email_id"], f"skipped: {args['reason']}")
        return {"ok": True}

    if name == "list_stale_applications":
        return tracker_db.stale_applications(ctx.conn, int(args.get("days", ctx.stale_days))) or "None."

    if name == "create_draft":
        # GUARDRAIL: cap drafts per run, enforced in code, not just in the prompt.
        if ctx.drafts_created >= ctx.max_drafts:
            return {"error": f"Draft limit reached ({ctx.max_drafts} per run). Do not create more."}
        app = tracker_db.get_application(ctx.conn, int(args["application_id"]))
        if app is None:
            return {"error": f"No application with id {args['application_id']}. "
                             "Use an id from list_stale_applications."}
        # GUARDRAIL: only applications that are still waiting and have gone quiet.
        not_allowed = check_follow_up_allowed(app, ctx.stale_days)
        if not_allowed:
            return {"error": not_allowed}
        # GUARDRAIL: one follow-up per silence, however many mornings the agent runs.
        drafted_at = tracker_db.followup_drafted_at(ctx.conn, app)
        if drafted_at:
            return {"error": f"A follow-up for {app['company']} / {app['role']} was already drafted on "
                             f"{drafted_at[:10]} and there has been no news since. Do not draft another."}
        result = ctx.inbox.create_draft(args["to"], args["subject"], args["body"])
        # Recorded only after the draft is saved: if saving fails, the next run can try again.
        tracker_db.record_followup(ctx.conn, app, args["to"], args["subject"])
        ctx.drafts_created += 1
        ctx.log.append(f"Drafted follow-up: '{args['subject']}' -> {args['to']}")
        return result

    raise ValueError(f"Unknown tool: {name}")
