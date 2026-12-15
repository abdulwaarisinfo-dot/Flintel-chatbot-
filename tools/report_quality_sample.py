#!/usr/bin/env python3
"""Exports up to 20 recent guest reports' qualified leads to a CSV so a person can rate them by hand.

    python3 tools/report_quality_sample.py --out sample.csv [--reports 20] [--from-json reports.json]

Columns: report (first 8 characters of the id), quote, label, source, age, why_it_matched, rating (empty, for you to fill in).
NO NETWORK CALLS: it reads the stored reports (database.py, read-only) or, with --from-json, a local file of report documents, and writes a file.
It exports no author name, no URL and no e-mail. The ratings you give say nothing about real-world accuracy beyond the sample you rate.
"""
import argparse
import csv
import json
import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

COLUMNS = ("report", "quote", "label", "source", "age", "why_it_matched", "rating")


def _age(published_at, now) -> str:
    try:
        dt = datetime.fromisoformat(str(published_at).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        days = (now - dt).days
        return "today" if days <= 0 else f"{days} day{'s' if days != 1 else ''} ago"
    except Exception:
        return "unknown"


def rows_for(reports, now=None):
    now = now or datetime.now(timezone.utc)
    for rep in reports:
        for lead in rep.get("leads") or []:
            ev = lead.get("evidence") or {}
            why = " ".join(x for x in [lead.get("explanation")] + list(lead.get("reasons") or []) if x)
            yield {"report": str(rep.get("report_id", ""))[:8], "quote": ev.get("quote") or "", "label": lead.get("label") or "",
                   "source": lead.get("platform") or "", "age": _age(lead.get("published_at"), now), "why_it_matched": why, "rating": ""}


def export(reports, path, now=None) -> int:
    n = 0
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=COLUMNS)
        w.writeheader()
        for row in rows_for(reports, now):
            w.writerow(row)
            n += 1
    return n


def main(argv=None, reports=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", required=True)
    ap.add_argument("--reports", type=int, default=20)
    ap.add_argument("--from-json")
    args = ap.parse_args(argv)
    limit = max(1, min(20, args.reports))
    if reports is None:
        if args.from_json:
            with open(args.from_json, encoding="utf-8") as fh:
                reports = json.load(fh)
        else:
            import database
            reports = list(database.db3["flintel_guest_reports"].find({"status": "done", "cache_hit": {"$ne": True}}, {"report_id": 1, "leads": 1})
                           .sort("finished_at", -1).limit(limit))
    n = export(list(reports)[:limit], args.out)
    print(f"wrote {n} lead row(s) to {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
