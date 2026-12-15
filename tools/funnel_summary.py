#!/usr/bin/env python3
"""Funnel summary for the guest lead report: event counts and step-to-step conversion over the last N days.

    python3 tools/funnel_summary.py            # last 7 days, reads flintel_funnel_events through database.py (read-only)
    python3 tools/funnel_summary.py --days 30

READ-ONLY: it only runs a count per event. It prints no report id, no hashed key and nothing else from a row.
Conversion = events at a step / events at the previous step. Counts are EVENTS, not unique people (a guest who submits twice counts twice).
"""
import argparse
import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import funnel  # noqa: E402

STEPS = ("url_submitted", "report_started", "report_finished", "report_viewed", "signup_clicked", "signup_completed",
         "onboarding_started", "onboarding_completed", "first_lead_opened")
OTHER = ("report_failed",)


def summarize(counts: dict) -> list:
    """[(event, count, conversion_from_previous_step or None)] in funnel order, then the side events."""
    rows, prev = [], None
    for ev in STEPS:
        n = int(counts.get(ev, 0))
        rows.append((ev, n, (n / prev) if prev else None))
        prev = n
    rows += [(ev, int(counts.get(ev, 0)), None) for ev in OTHER]
    return rows


def count_events(collection, days: int, now=None) -> dict:
    since = (now or datetime.now(timezone.utc)) - timedelta(days=days)
    return {ev: collection.count_documents({"event": ev, "ts": {"$gte": since}}) for ev in funnel.EVENTS}


def render(rows, days) -> str:
    out = [f"Guest report funnel, last {days} day(s) (events, not unique people)", "", f"{'event':<24}{'count':>8}   conversion from previous step"]
    for ev, n, conv in rows:
        out.append(f"{ev:<24}{n:>8}   " + (f"{conv * 100:.1f}%" if conv is not None else "-"))
    return "\n".join(out)


def main(argv=None, collection=None, stdout=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--days", type=int, default=7)
    args = ap.parse_args(argv)
    days = max(1, min(365, args.days))
    if collection is None:
        import database
        collection = database.db3[funnel.COLLECTION]
    print(render(summarize(count_events(collection, days)), days), file=stdout or sys.stdout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
