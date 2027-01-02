"""
main.py — the command line you actually run.

  python main.py run --fake        practice run on the sample inbox (start here)
  python main.py run --fake --no-cache   same, with prompt caching off (for cost comparisons)
  python main.py run               real run on your Gmail
  python main.py eval --runs 3     grade 3 fresh practice runs against the answer key
  python main.py show              print your tracker table (no AI, no cost)
  python main.py export --fake     save the tracker as CSV for Power BI / Tableau (no AI, no cost)
  python main.py reset --fake      delete the practice database to start over
"""

import argparse
import os
from pathlib import Path

import tracker_db

PRACTICE_DB = "tracker_practice.db"


def load_env_file(path: Path | None = None) -> None:
    """Copy KEY=value lines from .env into the environment, so you don't have to
    `export ANTHROPIC_API_KEY=...` in every new terminal.

    It's a tiny version of what the python-dotenv library does:
      - blank lines and lines starting with # are skipped
      - `export KEY=value` works too (some guides write .env files that way)
      - empty values like `AGENT_MODEL=` are skipped, so the program's default is used
        instead of an empty string
      - a non-empty value you already exported in your shell wins over the file
    """
    if path is None:
        path = Path(__file__).with_name(".env")   # look next to main.py, not wherever you ran it from
    if not path.exists():
        return
    # "utf-8-sig" removes the invisible byte-order mark some Windows editors put at the
    # start of a file. Without it, the first line's name would be "\ufeffANTHROPIC_API_KEY".
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue                              # skip blank lines and comments
        key, value = line.split("=", 1)
        key = key.strip()
        if key.startswith("export "):
            key = key[len("export "):].strip()
        value = value.strip().strip("\"'")
        if not key or not value:
            continue                              # an empty value would hide the default
        if not os.environ.get(key):               # your shell's value wins, unless it's empty
            os.environ[key] = value


def require_api_key():
    if not os.environ.get("ANTHROPIC_API_KEY"):
        raise SystemExit("No ANTHROPIC_API_KEY found. Run ./setup.sh to save it in .env.")


def cmd_run(args):
    from agent import MODEL, run_agent    # imported here so `show` works without the AI library
    from inbox import FakeInbox, GmailInbox
    from prompts import daily_task
    from run_log import RunLog
    from tools import ToolContext

    require_api_key()
    inbox = FakeInbox() if args.fake else GmailInbox()
    conn = tracker_db.connect(PRACTICE_DB if args.fake else tracker_db.DB_PATH)
    ctx = ToolContext(inbox, conn, max_drafts=args.max_drafts)
    cache = not args.no_cache
    task = daily_task(args.days)
    log = RunLog(MODEL, "practice" if args.fake else "gmail", cache, task)

    print(f"Running agent on {MODEL} ({'practice inbox' if args.fake else 'Gmail'}, "
          f"prompt caching {'on' if cache else 'off'})...\n")
    summary = run_agent(task, ctx, cache=cache, log=log)

    print("\n=== Actions taken ===")
    print("\n".join(f"- {line}" for line in ctx.log) or "- none")
    print("\n=== Agent summary ===\n" + summary)
    print_table(conn)
    if ctx.log_path:
        print(f"\nFull step-by-step log saved to {ctx.log_path.relative_to(Path(__file__).parent)}")


def cmd_eval(args):
    """Run the agent several times on the practice inbox and score each run (see evaluate.py).

    Each run starts from an empty tracker in a temporary folder, so your practice
    tracker isn't touched. Exits with code 1 if any run was not perfect, which makes it
    easy to use from a script later ("did my prompt change break anything?").
    """
    require_api_key()
    from agent import MODEL               # imported here so `show` works without the AI library
    from evaluate import run_practice_eval, summarize

    if args.runs < 1:
        raise SystemExit("--runs must be at least 1")
    print(f"Evaluating {MODEL} on the practice inbox: {args.runs} fresh run(s), "
          f"prompt caching {'off' if args.no_cache else 'on'}. This uses API credit.\n")

    runs = []
    for i in range(1, args.runs + 1):
        print(f"Run {i}: ", end="", flush=True)      # shows progress while the agent works
        run = run_practice_eval(cache=not args.no_cache)
        cost = f"${run.cost_usd:.4f}" if run.cost_usd is not None else "cost unknown"
        print(f"{run.card.line()}  {'PASS' if run.card.perfect else 'FAIL'}  ({cost})")
        for problem in run.card.problems:
            print(f"    - {problem}")
        runs.append(run)

    print("\n" + summarize(runs))
    print("Step-by-step logs are in runs/ (one JSON file per run).")
    if not all(r.card.perfect for r in runs):
        raise SystemExit(1)


def cmd_show(args):
    print_table(tracker_db.connect(PRACTICE_DB if args.fake else tracker_db.DB_PATH))


def cmd_export(args):
    """Save the tracker as two CSV files for a dashboard (see export.py). No AI, no cost."""
    from export import export_tracker

    db = Path(PRACTICE_DB if args.fake else tracker_db.DB_PATH)
    if not db.exists():          # connect() would quietly create an empty tracker; say so instead
        hint = "python main.py run --fake" if args.fake else "python main.py run"
        raise SystemExit(f"No tracker at {db} yet. Run the agent first: {hint}")
    conn = tracker_db.connect(str(db))
    try:
        paths = export_tracker(conn, args.out)
        count = len(tracker_db.all_applications(conn))
    finally:
        conn.close()
    print(f"Exported {count} applications from {db}:")
    for path in paths.values():
        print(f"  {path}")
    print("Open them in Power BI, Tableau or Excel. Run this again to refresh them.")


def cmd_reset(args):
    path = Path(PRACTICE_DB if args.fake else tracker_db.DB_PATH)
    if not args.fake and input(f"Delete {path}? This erases your real tracker. Type yes: ") != "yes":
        return
    path.unlink(missing_ok=True)
    print(f"Deleted {path}")


def print_table(conn):
    rows = tracker_db.all_applications(conn)
    print(f"\n=== Tracker ({len(rows)} applications) ===")
    if not rows:
        return
    print(f"{'Company':<24}{'Role':<36}{'Status':<12}{'Applied':<12}{'Last update':<12}")
    for r in rows:
        print(f"{r['company'][:23]:<24}{r['role'][:35]:<36}{r['status']:<12}"
              f"{(r['applied_date'] or '')[:10]:<12}{r['last_update'][:10]:<12}")


if __name__ == "__main__":
    load_env_file()
    p = argparse.ArgumentParser(description="Job application tracker agent")
    sub = p.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="run the agent")
    run.add_argument("--fake", action="store_true", help="use the practice inbox")
    run.add_argument("--days", type=int, default=30, help="how far back to look (default 30)")
    run.add_argument("--max-drafts", type=int, default=3)
    run.add_argument("--no-cache", action="store_true",
                     help="turn prompt caching off (to measure what caching saves)")
    run.set_defaults(func=cmd_run)

    ev = sub.add_parser("eval", help="score fresh practice runs against the answer key")
    ev.add_argument("--runs", type=int, default=1, help="how many runs (default 1)")
    ev.add_argument("--no-cache", action="store_true", help="turn prompt caching off")
    ev.set_defaults(func=cmd_eval)

    show = sub.add_parser("show", help="print the tracker")
    show.add_argument("--fake", action="store_true")
    show.set_defaults(func=cmd_show)

    export = sub.add_parser("export", help="save the tracker as CSV files for a dashboard")
    export.add_argument("--fake", action="store_true", help="export the practice tracker")
    export.add_argument("--out", default="exports", help="folder for the CSV files (default exports)")
    export.set_defaults(func=cmd_export)

    reset = sub.add_parser("reset", help="delete the tracker database")
    reset.add_argument("--fake", action="store_true")
    reset.set_defaults(func=cmd_reset)

    args = p.parse_args()
    args.func(args)
