#!/usr/bin/env python3
"""READ-ONLY diagnostic for one guest report plus corpus coverage. Run it where the app runs (the Render shell):

    python3 tools/report_diagnose.py <report_id>
    python3 tools/report_diagnose.py <report_id> --no-corpus     # skip the corpus counts (they can be slow on a big collection)

Prints, for the report: status, ai mode and fallback_reason, the number of AI buyer phrases, each source's recorded reason when it returned nothing, retrieved / scanned / qualified, label counts, per-source state, the stage names with their
timestamps and the gaps between them, and the stored usage. Then corpus coverage for flintel_signals on each configured cluster: total, with an
embedding, and newer than 30 days.

It only reads: find_one and count calls. It does NOT import database.py (that module creates indexes on import), writes nothing, makes no model call and
fetches no website. Output holds setting NAMES, counts and ids only - never a connection string, key, raw IP or report lead text.
Needs MONGODB3 (reports). Corpus uses MONGODB_URI, MONGODB2, MONGODB4 when set; MONGODB_DB defaults to flintel_bot.
Exit code: 0 = report found and printed, 1 = bad id / not found / database not reachable."""
import os
import re
import sys
from datetime import datetime, timedelta, timezone

ID_RE = re.compile(r"^[A-Za-z0-9_-]{32}$")
DB = os.getenv("MONGODB_DB", "flintel_bot")
MAXMS = 20000
WINDOW_DAYS = 30
STAGES = ("reading_site", "understanding", "searching", "ranking")


def _client(uri):
    from pymongo import MongoClient
    return MongoClient(uri, serverSelectionTimeoutMS=15000, appname="report_diagnose_readonly")


def _err(e):
    return type(e).__name__          # the type only: an exception text can contain a connection string


def _iso(v):
    return v.isoformat() if isinstance(v, datetime) else ("-" if v is None else str(v))


def _aware(v):
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
    return None


def report_section(report_id):
    uri = os.getenv("MONGODB3", "")
    if not uri:
        print("report: MONGODB3 is not set here - cannot read reports")
        return 1
    try:
        c = _client(uri)
        doc = c[DB]["flintel_guest_reports"].find_one({"report_id": report_id}, {"_id": 0, "leads": 0, "guest_key": 0, "ip_hash": 0}, max_time_ms=MAXMS)
    except Exception as e:                                                    # noqa: BLE001
        print("report: database not reachable (%s)" % _err(e))
        return 1
    if not doc:
        print("report: not found (expired reports are deleted by the TTL index)")
        return 1
    ai, counts, usage = doc.get("ai") or {}, doc.get("counts") or {}, doc.get("usage") or {}
    print("== report %s..." % report_id[:8])
    print("status            :", doc.get("status"), "| error:", (doc.get("error") or "-") if not isinstance(doc.get("error"), dict) else doc["error"].get("code", "error"))
    print("domain            :", doc.get("domain"))
    print("created / started / finished:", _iso(doc.get("created_at")), "/", _iso(doc.get("started_at")), "/", _iso(doc.get("finished_at")))
    s, f = _aware(doc.get("started_at")), _aware(doc.get("finished_at"))
    if s and f:
        print("total run seconds :", round((f - s).total_seconds(), 1))
    print("ai_mode           :", doc.get("ai_mode"), "| model:", ai.get("model"), "| fallback_reason:", ai.get("fallback_reason"))
    print("buyer phrases     :", len((ai.get("profile") or {}).get("buyer_phrases") or []), "(AI-written search phrases kept on the report)")
    print("retrieved         :", counts.get("retrieved"), "| scanned_leads:", counts.get("scanned_leads"), "| qualified:", counts.get("qualified"),
          "| high_potential:", counts.get("high_potential"))
    print("labels (all)      :", counts.get("label_counts_all"))
    print("labels (qualified):", counts.get("label_counts_qualified"))
    print("coverage_status   :", counts.get("coverage_status"))
    for src in counts.get("sources") or []:
        print("  source          : %s state=%s retrieved=%s reason=%s" % (src.get("key"), src.get("state"), src.get("retrieved"), src.get("reason") or "-"))
    print("usage             :", {k: usage.get(k) for k in ("input_tokens", "output_tokens", "calls", "cost_estimate_usd")})
    print("stages (name state at; gap = seconds since the previous stage stamp):")
    prev = _aware(doc.get("started_at"))
    for name in STAGES:
        st = (doc.get("stages") or {}).get(name) or {}
        at = _aware(st.get("at"))
        gap = ("%.1fs" % (at - prev).total_seconds()) if (at and prev) else "-"
        print("  %-14s %-8s %s  gap=%s" % (name, st.get("state"), _iso(st.get("at")), gap))
        prev = at or prev
    other = [k for k in doc if k.lower().startswith(("timing", "scan_ms")) or k == "timings"]
    print("stored timings    :", {k: doc[k] for k in other} if other else "none stored (only the stage stamps above exist)")
    return 0


def corpus_section():
    cutoff_dt = datetime.now(timezone.utc) - timedelta(days=WINDOW_DAYS)
    cutoff_ep = cutoff_dt.timestamp()
    recent = {"$or": [{"created_utc": {"$gte": cutoff_ep}}, {"created_utc": {"$gte": cutoff_dt}}]}   # the field may be epoch seconds or a date
    print("== corpus coverage (flintel_signals, newer than %d days = created_utc >= %s)" % (WINDOW_DAYS, cutoff_dt.date()))
    for label, env in (("primary", "MONGODB_URI"), ("cluster_2", "MONGODB2"), ("cluster_4", "MONGODB4")):
        uri = os.getenv(env, "")
        if not uri:
            print("%-9s : %s not set - skipped" % (label, env))
            continue
        try:
            coll = _client(uri)[DB]["flintel_signals"]
            total = coll.estimated_document_count(maxTimeMS=MAXMS)
            emb = coll.count_documents({"embedding.0": {"$exists": True}}, maxTimeMS=MAXMS)
            new = coll.count_documents(recent, maxTimeMS=MAXMS)
            new_emb = coll.count_documents({"$and": [recent, {"embedding.0": {"$exists": True}}]}, maxTimeMS=MAXMS)
            print("%-9s : total~%s | with embedding %s | newer than %dd %s | both %s" % (label, total, emb, WINDOW_DAYS, new, new_emb))
        except Exception as e:                                                # noqa: BLE001
            print("%-9s : could not be counted (%s) - collection too large or unreachable" % (label, _err(e)))
    print("note: 'total' is the collection's estimate, the other counts are exact and use maxTimeMS=%d. Topic coverage (how many are on-topic) needs the"
          " report's keywords and is not computed here." % MAXMS)


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    corpus = "--no-corpus" not in args
    ids = [a for a in args if not a.startswith("--")]
    if len(ids) != 1 or not ID_RE.match(ids[0]):
        print("usage: python3 tools/report_diagnose.py <32-character report id> [--no-corpus]")
        return 1
    rc = report_section(ids[0])
    if corpus:
        corpus_section()
    return rc


if __name__ == "__main__":
    sys.exit(main())
