"""
guest_monitor.py - bounded re-scans of a CLAIMED guest report, and the one-per-domain collector demand. Pure logic over the existing
GuestReportStore (its `reports` and `counters` collections): no new collection, no new index, no model call, no Google RapidAPI.

Everything is OFF by default:
  GUEST_REPORT_ENQUEUE_COLLECTOR   [false]  when a report finishes with an AI profile, ask the external collector for posts about the domain
                                            (logics.enqueue_search_job, topic_key "guest:<domain>", platform reddit): once per domain per 24 h,
                                            at most GUEST_REPORT_COLLECTOR_DAILY_CAP [20] per day over all domains
  GUEST_REPORT_COLLECTOR_KEYWORDS_ORDER [terms_first]  terms_first | phrases_first: which stored list comes first in the (capped) keyword list
  GUEST_REPORT_RESCAN_ENABLED      [false]  the second loop in scheduler.py re-scans claimed reports on a bounded schedule
  GUEST_REPORT_RESCAN_MINUTES      ["15,60,360,1440"]  minutes AFTER THE REPORT FINISHES at which a report is re-scanned; consecutive values are at least
                                            10 minutes apart (a value that is not is dropped), nothing is scheduled at or after expires_at
  GUEST_REPORT_RESCAN_MAX_ACTIVE   [100]    most reports being monitored at once (a soft cap: two simultaneous claims can overshoot it by one each)

State: a `monitor` sub-document on the report row (the row's `status` is never touched, so visitors never see a progress page):
  {"enabled", "schedule": [minutes], "step", "next_scan_at", "last_scan_at", "scans", "failures", "last_status", "new_last", "stopped",
   "lease_owner", "lease_until"}
The report row also gets `shown_source_ids` (set by a re-scan): the free leads the page has shown, which a merge never displaces.
One conditional find_one_and_update (claim_due) takes a due report and its lease; a second worker cannot take it. A report stops after 3
consecutive failed scans, when its schedule is used up, or at expires_at. A scan never deletes a lead.
Monitoring starts when a report FINISHES with an AI profile (report_job.run; offsets count from the finish time). guest_claim.claim also calls start(),
which is a no-op for a report that already has a monitor. After a re-scan of a CLAIMED report, new leads are also copied to the owner's lead_store.
"""
import hashlib
import logging
import os
import re
from datetime import timedelta

import guest_report
from guest_report import _aware, _utc

log = logging.getLogger("flintel")

DEFAULT_MINUTES = "15,60,360,1440"
MIN_GAP_MINUTES = 10
MAX_FAILURES = 3
LEASE_SECONDS = 180
MAX_LEADS = 50
COLLECTOR_KEYWORDS = 20
COLLECTOR_PLATFORM = "reddit"
_DOMAIN = re.compile(r"[a-z0-9][a-z0-9.\-]{0,98}[a-z0-9]")
_RANK = {"High potential": 0, "Relevant": 1}


def _flag(name) -> bool:
    return os.getenv(name, "").strip().lower() in ("1", "true", "yes", "on")


def _int(name, default, lo, hi) -> int:
    try:
        return max(lo, min(hi, int(os.getenv(name, str(default)))))
    except ValueError:
        return default


def collector_enabled() -> bool: return _flag("GUEST_REPORT_ENQUEUE_COLLECTOR")
def collector_daily_cap() -> int: return _int("GUEST_REPORT_COLLECTOR_DAILY_CAP", 20, 1, 10000)
def rescan_enabled() -> bool: return _flag("GUEST_REPORT_RESCAN_ENABLED")
def max_active() -> int: return _int("GUEST_REPORT_RESCAN_MAX_ACTIVE", 100, 1, 100000)


def schedule_minutes() -> list:
    """The offsets in minutes: integers, ascending, the first and every step at least MIN_GAP_MINUTES after the one before it. An unusable
    setting falls back to the default; it never produces a gap below the minimum."""
    def parse(raw):
        out, last = [], 0
        for part in str(raw or "").split(","):
            try:
                m = int(part.strip())
            except ValueError:
                continue
            if m - last >= MIN_GAP_MINUTES:
                out.append(m)
                last = m
        return out
    return parse(os.getenv("GUEST_REPORT_RESCAN_MINUTES", DEFAULT_MINUTES)) or parse(DEFAULT_MINUTES)


# ── collector demand ─────────────────────────────────────────────────────────────────────────────────────────────
def keywords_order() -> str:
    """GUEST_REPORT_COLLECTOR_KEYWORDS_ORDER: "terms_first" (default) or "phrases_first"; anything else is the default."""
    v = os.getenv("GUEST_REPORT_COLLECTOR_KEYWORDS_ORDER", "").strip().lower()
    return v if v in ("terms_first", "phrases_first") else "terms_first"


def collector_keywords(ai: dict) -> list:
    """The stored product terms and buyer-intent phrases (terms first unless GUEST_REPORT_COLLECTOR_KEYWORDS_ORDER=phrases_first): strings only, de-duplicated case-insensitively, at most COLLECTOR_KEYWORDS
    (and never more than the chat flow's own MAX_KEYWORDS)."""
    try:
        import config
        limit = min(COLLECTOR_KEYWORDS, int(getattr(config, "MAX_KEYWORDS", COLLECTOR_KEYWORDS)))
    except Exception:
        limit = COLLECTOR_KEYWORDS
    out, seen = [], set()
    phrases, terms = list((ai or {}).get("buyer_phrases") or []), list((ai or {}).get("product_terms") or [])
    for v in (phrases + terms if keywords_order() == "phrases_first" else terms + phrases):
        if isinstance(v, str):
            s = " ".join(v.split())[:120]
            if s and s.lower() not in seen:
                seen.add(s.lower())
                out.append(s)
        if len(out) >= limit:
            break
    return out


def request_collection(store, doc: dict, ai: dict, enqueue, now=None) -> dict:
    """Ask the external collector for posts about this report's domain. -> {"state": ..., ...}, also written to the report as `collector`.
    states: off | not_applicable | no_keywords | recent (this domain was asked for within 24 h) | cap (the daily cap is used) | queued | failed.
    The domain marker and the daily claim are atomic counter documents (unique key+slot), so two workers cannot both enqueue the same domain.
    Never raises."""
    now = _utc(now)
    try:
        if not collector_enabled():
            return {"state": "off"}
        domain = str(doc.get("domain") or "").lower()
        if doc.get("kind") != "url" or not _DOMAIN.fullmatch(domain):
            return {"state": "not_applicable"}
        kws = collector_keywords(ai)
        if not kws:
            return {"state": "no_keywords"}
        if not store._claim("collector", "collector", collector_daily_cap(), now):
            return _record(store, doc, {"state": "cap"}, now)
        marker = {"key": guest_report.hash_value("collector", domain), "slot": "domain"}
        try:
            store.counters.insert_one(dict(marker, count=1, delete_at=now + timedelta(hours=24)))
        except Exception as exc:
            if type(exc).__name__ == "DuplicateKeyError":
                store._give_back("collector", "collector", now)
                return _record(store, doc, {"state": "recent"}, now)
            raise
        topic_key = "guest:" + domain
        try:
            enqueue(topic_key, kws, COLLECTOR_PLATFORM)
        except Exception as exc:
            log.warning("guest report collector job failed (%s)", type(exc).__name__)
            try:                                        # nothing was queued: free the domain and the daily slot so a retry is possible
                store.counters.delete_one(marker)
            except Exception:
                log.warning("guest report collector marker not removed (%s)", type(exc).__name__)
            try:
                store._give_back("collector", "collector", now)
            except Exception:
                pass
            return _record(store, doc, {"state": "failed", "topic_key": topic_key}, now)
        return _record(store, doc, {"state": "queued", "topic_key": topic_key, "keywords": len(kws)}, now)
    except Exception as exc:
        log.warning("guest report collector request failed (%s)", type(exc).__name__)
        return {"state": "failed"}


def _record(store, doc, info, now):
    info = dict(info, at=now)
    try:
        store.reports.update_one({"report_id": doc.get("report_id")}, {"$set": {"collector": info}})
    except Exception:
        pass
    return info


# ── monitor state ────────────────────────────────────────────────────────────────────────────────────────────────
def _next_time(t0, minutes, step, expires_at):
    """The time of schedule step `step`, or None when the schedule is used up or the time is not before expires_at."""
    if step >= len(minutes):
        return None
    t = _aware(t0) + timedelta(minutes=minutes[step])
    return t if expires_at is None or t < _aware(expires_at) else None


def start(store, doc: dict, now=None) -> bool:
    """Begin monitoring a report (called when the report finishes; also from the claim, where it is a no-op if a monitor exists). One conditional update: a report that already has a monitor is left
    alone, and nothing starts when the feature is off, the report is not finished or unexpired, or MAX_ACTIVE reports are already monitored."""
    now = _utc(now)
    try:
        if not rescan_enabled() or doc.get("status") != "done" or guest_report.is_expired(doc, now):
            return False
        if store.reports.count_documents({"monitor.enabled": True}) >= max_active():
            return False
        minutes = schedule_minutes()
        nxt = _next_time(now, minutes, 0, doc.get("expires_at"))
        if nxt is None:
            return False
        mon = {"enabled": True, "schedule": minutes, "step": 0, "t0": now, "next_scan_at": nxt, "last_scan_at": None, "scans": 0, "failures": 0,
               "last_status": None, "new_last": 0, "stopped": None, "lease_owner": None, "lease_until": None}
        r = store.reports.update_one({"report_id": doc.get("report_id"), "status": "done", "monitor": {"$exists": False}}, {"$set": {"monitor": mon}})
        return bool(getattr(r, "modified_count", getattr(r, "matched_count", 0)))
    except Exception as exc:
        log.warning("guest report monitor not started (%s)", type(exc).__name__)
        return False


def claim_due(store, worker: str, now=None):
    """ONE atomic find_one_and_update: the report row (without _id) whose scan is due and not leased, now leased to `worker`; None otherwise."""
    now = _utc(now)
    doc = store.reports.find_one_and_update(
        {"status": "done", "monitor.enabled": True, "expires_at": {"$gt": now}, "monitor.next_scan_at": {"$lte": now},
         "$or": [{"monitor.lease_until": None}, {"monitor.lease_until": {"$lte": now}}]},
        {"$set": {"monitor.lease_owner": worker, "monitor.lease_until": now + timedelta(seconds=LEASE_SECONDS)}},
        sort=[("monitor.next_scan_at", 1)])
    if doc is None:
        return None
    doc = dict(doc)
    doc.pop("_id", None)
    return doc


def _owned(report_id, worker):
    return {"report_id": report_id, "monitor.lease_owner": worker}


def finish_ok(store, report_id, worker, mon: dict, fields: dict, new_count: int, now=None) -> bool:
    """Record a successful scan: the merged `fields` (leads, counts.*) and the next step, in one update that only the lease holder can apply."""
    now = _utc(now)
    step = int(mon.get("step") or 0) + 1
    t0 = mon.get("t0") or now
    doc = store.reports.find_one({"report_id": report_id}, {"expires_at": 1}) or {}
    nxt = _next_time(t0, list(mon.get("schedule") or []), step, doc.get("expires_at"))
    st = dict(fields)
    st.update({"monitor.step": step, "monitor.last_scan_at": now, "monitor.scans": int(mon.get("scans") or 0) + 1, "monitor.failures": 0,
               "monitor.last_status": "ok", "monitor.new_last": int(new_count), "monitor.lease_owner": None, "monitor.lease_until": None,
               "monitor.next_scan_at": nxt, "monitor.enabled": nxt is not None, "monitor.stopped": None if nxt is not None else "complete"})
    r = store.reports.update_one(_owned(report_id, worker), {"$set": st})
    return bool(getattr(r, "matched_count", 0))


def finish_failed(store, report_id, worker, mon: dict, now=None) -> bool:
    """Record a failed scan: the leads are untouched; the same step is retried after the minimum gap, and after MAX_FAILURES in a row the report is
    no longer monitored."""
    now = _utc(now)
    failures = int(mon.get("failures") or 0) + 1
    stop = failures >= MAX_FAILURES
    st = {"monitor.failures": failures, "monitor.last_status": "failed", "monitor.lease_owner": None, "monitor.lease_until": None,
          "monitor.next_scan_at": None if stop else now + timedelta(minutes=MIN_GAP_MINUTES), "monitor.enabled": not stop,
          "monitor.stopped": "failures" if stop else None}
    r = store.reports.update_one(_owned(report_id, worker), {"$set": st})
    return bool(getattr(r, "matched_count", 0))


# ── merge ────────────────────────────────────────────────────────────────────────────────────────────────────────
def _strength(l: dict):
    score = l.get("score")
    return (-_RANK.get(l.get("label"), 9), score if isinstance(score, (int, float)) else -1, str(l.get("published_at") or ""))


def free_order(leads: list, frozen, n: int) -> list:
    """The leads the page shows for free, at most `n`: first the FROZEN ones (the stored `shown_source_ids`, in the order they were shown), then the
    rest ordered by label (High potential, Relevant), scan order kept inside a label. With nothing frozen this is the original rule."""
    leads = [l for l in (leads or []) if isinstance(l, dict)]
    by_id = {l.get("source_id"): l for l in leads if l.get("source_id")}
    out, used = [], set()
    for sid in (frozen if isinstance(frozen, (list, tuple)) else []):
        if len(out) < n and sid in by_id and sid not in used:
            used.add(sid)
            out.append(by_id[sid])
    rest = sorted((l for l in leads if l.get("source_id") not in used or not l.get("source_id")), key=lambda l: _RANK.get(l.get("label"), 9))
    return (out + rest)[:n]


def shown_ids(leads: list, frozen, n: int) -> list:
    """The source_ids of what the page shows right now (the set a merge must not displace)."""
    return [l["source_id"] for l in free_order(leads, frozen, n) if l.get("source_id")]


def merge_leads(old: list, new: list, cap: int = MAX_LEADS, frozen=None):
    """(merged, added, replaced). Matched by source_id; an existing lead is replaced in place only by a STRONGER record (a higher label, then a
    higher score, then a later date; a tie keeps the old one). A `frozen` (already shown) lead may be upgraded this way but keeps its stored quote
    and url. New leads are appended in order until `cap` is reached: no existing lead is ever removed or evicted, and a new lead that does not
    fit is simply not added."""
    frozen = set(frozen or [])
    merged = [l for l in (old or []) if isinstance(l, dict)]
    index = {l.get("source_id"): i for i, l in enumerate(merged) if l.get("source_id")}
    added = replaced = 0
    for l in new or []:
        if not isinstance(l, dict) or not l.get("source_id"):
            continue
        i = index.get(l["source_id"])
        if i is not None:
            if _strength(l) > _strength(merged[i]):
                if l["source_id"] in frozen:
                    keep = merged[i]
                    l = dict(l, evidence=dict(l.get("evidence") or {}, quote=(keep.get("evidence") or {}).get("quote")))
                    if "url" in keep:
                        l["url"] = keep["url"]
                    else:
                        l.pop("url", None)
                merged[i] = l
                replaced += 1
        elif len(merged) < cap:
            index[l["source_id"]] = len(merged)
            merged.append(l)
            added += 1
    return merged, added, replaced


# ── copy to the owner ───────────────────────────────────────────────────────────────────────────────────────────
def copy_new_leads(lead_store, owner: str, report_id: str, leads: list, now=None) -> int:
    """Copy the report leads the CLAIMING account does not have yet into its lead_store, through the existing LeadStore.save_scan (whose
    _upsert_lead is keyed on owner_key + source_id). Only source_ids ABSENT from the owner's store are passed on, so an existing row (its status,
    notes, first_seen_*, last_seen_*) is never touched. It is a catch-up, not a diff: a lead whose earlier copy failed is copied next time.
    No new leads -> no scan record is written. Returns how many were copied; raises on a store error (the caller logs it)."""
    now = _utc(now)
    mine = [l for l in (leads or []) if isinstance(l, dict) and l.get("source_id")]
    if not mine or not owner:
        return 0
    have = {r.get("source_id") for r in lead_store.leads.find({"owner_key": owner, "source_id": {"$in": [l["source_id"] for l in mine]}}, {"source_id": 1})}
    fresh, seen = [], set()
    for l in mine:
        if l["source_id"] not in have and l["source_id"] not in seen:
            seen.add(l["source_id"])
            fresh.append(dict(l, from_guest_report=report_id))
    if not fresh:
        return 0
    lead_store.save_scan(owner, {"created_at": now.isoformat(), "since_days": 30, "leads": fresh,
                                 "counts": {"qualified": len(fresh), "from_guest_report": True, "from_rescan": True}, "coverage": None,
                                 "statement": "Found by a re-check of your guest report.", "timings": None, "concepts": None, "excluded": None})
    return len(fresh)


# ── what the page may say ────────────────────────────────────────────────────────────────────────────────────────
def next_check(doc: dict, now=None):
    """The time of the next scheduled check, only while one is genuinely scheduled (the feature is on, the report is monitored, not expired and
    its next scan is set); else None."""
    now = _utc(now)
    try:
        mon = doc.get("monitor") or {}
        nxt = mon.get("next_scan_at")
        if (rescan_enabled() and mon.get("enabled") and nxt and doc.get("status") == "done" and not guest_report.is_expired(doc, now)
                and _aware(nxt) < _aware(doc.get("expires_at"))):
            return _aware(nxt)
    except Exception:
        pass
    return None
