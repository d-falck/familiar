"""Command line onto the job table, so Iris can start and check long work.

    python -m job_cli start --kind sweep --chat -100123 --prompt "..."
    python -m job_cli status [--chat -100123] [--thread 357]
    python -m job_cli progress --id 7 --text "200/833 chats" [--cursor chat-200]
    python -m job_cli cancel --id 7

The scheduler enqueues in Python and never touches this; it exists for the
work Damon asks for in conversation. A job started here is picked up by the
bot's worker within a few seconds, runs in its own context, and posts its
result back to the conversation it was started from — so the reply slot
stays free and the chat keeps answering while it runs.
"""

from __future__ import annotations

import argparse
import os
import sys

from job_store import JobStore


def _store(path: str | None) -> JobStore:
    return JobStore(path or os.environ.get("HISTORY_DB_PATH", "./history.sqlite"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="job_cli", description=__doc__)
    parser.add_argument("--db", help="override the database path")
    sub = parser.add_subparsers(dest="command", required=True)

    start = sub.add_parser("start", help="queue a long job")
    start.add_argument("--kind", required=True, help="e.g. sweep, triage, research")
    start.add_argument("--chat", required=True, type=int, help="chat id to report back to")
    start.add_argument("--thread", type=int, default=0)
    start.add_argument("--prompt", required=True, help="the full instruction for the job")

    status = sub.add_parser("status", help="what is running")
    status.add_argument("--chat", type=int)
    status.add_argument("--thread", type=int, default=0)
    status.add_argument("--json", action="store_true")

    progress = sub.add_parser("progress", help="record progress on a running job")
    progress.add_argument("--id", required=True, type=int)
    progress.add_argument("--text", required=True)
    progress.add_argument("--cursor", help="resume point, if this job has one")

    cancel = sub.add_parser("cancel", help="stop a job")
    cancel.add_argument("--id", required=True, type=int)

    args = parser.parse_args(argv)
    jobs = _store(args.db)

    if args.command == "start":
        job_id, created = jobs.enqueue(args.kind, args.chat, args.thread, args.prompt)
        if created:
            print(f"queued job #{job_id} ({args.kind})")
        else:
            print(f"job #{job_id} ({args.kind}) is already running for this conversation")
        return 0

    if args.command == "status":
        if args.json:
            print(jobs.as_json(args.chat, args.thread if args.chat is not None else None))
        else:
            print(jobs.describe(args.chat, args.thread if args.chat is not None else None))
        return 0

    if args.command == "progress":
        jobs.set_progress(args.id, args.text, args.cursor)
        print(f"job #{args.id} progress recorded")
        return 0

    if args.command == "cancel":
        if jobs.cancel(args.id):
            print(f"job #{args.id} cancelled")
            return 0
        print(f"job #{args.id} was not running")
        return 1

    return 2


if __name__ == "__main__":
    sys.exit(main())
