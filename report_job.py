"""
report_job.py - the background job behind a guest lead report. It NEVER runs on the request thread: report_routes / get_leads_routes create the
row and call start(), which returns immediately.

One run, with a Mongo lease (guest_report.GuestReportStore.acquire / renew; a heartbeat thread renews it while the job lives, and a status read
marks a report whose lease lapsed as failed, so a killed or stuck job is detected rather than hanging forever):

  reading_site   safe_fetch (via business_profile.analyze_website: SSRF-safe, 1 MB, 12 s) -> extracted facts. No raw HTML is stored. Skipped for a
                 description-based report (no URL, no fetch).
  understanding  ai_profile.build_profile -> profile["ai"] (or the deterministic "basic understanding")
  searching      lead_engine.run_scan over the sources the registry says are enabled (stored Reddit posts, live Hacker News stories)
  ranking        the LEAD QUALITY GUARD (qualified()): only a lead with an exact quote, a source URL, a recent verified date and the label
                 "High potential" or "Relevant" counts. The stored count is the number that passes it.

Failures end as status "failed" with a short reason code; nothing internal is put in the message a visitor sees.
"""
import logging
import os
import threading
import uuid
from datetime import datetime, timezone

import ai_profile
import business_profile
import funnel
import guest_report
import lead_connectors
import lead_engine
import lead_intent

log = logging.getLogger("flintel")

SCAN_DAYS = 30
SOURCE_DEADLINE = 30.0
MAX_STORED_LEADS = 50
SURFACED = ("High potential", "Relevant")
HEARTBEAT_MIN_SECONDS = 2.0        # the lease is renewed every max(this, lease / 3) seconds


def _max_jobs() -> int:
    try:
        return max(1, min(32, int(os.getenv("GUEST_REPORT_MAX_JOBS", "4"))))
    except ValueError:
        return 4


_slots = None
_slots_lock = threading.Lock()


def _job_slots():
    global _slots
    with _slots_lock:
        if _slots is None:
            _slots = threading.BoundedSemaphore(_max_jobs())
        return _slots


# ── the lead quality guard ───────────────────────────────────────────────────────────────────────────────────────
def qualified(lead: dict) -> bool:
    """A lead counts in a guest report only with an exact quote, a source URL, a recent verified date (lead_engine.recency_of == "recent",
    the engine's own rule) and the label High potential or Relevant. Everything else is excluded from the count and the preview."""
    if not isinstance(lead, dict):
        return False
    ev = lead.get("evidence") or {}
    url = lead.get("url")
    return bool(ev.get("quote") and ev.get("kind") == "exact_quote"
                and isinstance(url, str) and url.lower().startswith(("http://", "https://"))
                and lead.get("recency") == "recent" and lead.get("label") in SURFACED)


def _tally(leads):
    labels, sources = {}, {}
    for l in leads:
        labels[l.get("label")] = labels.get(l.get("label"), 0) + 1
        sources[l.get("platform")] = sources.get(l.get("platform"), 0) + 1
    return labels, sources


# ── dependencies (injectable) ────────────────────────────────────────────────────────────────────────────────────
class Deps:
    def __init__(self, store=None, analyze=None, build_ai=None, scan=None, connectors=None, track=None, now=None):
        self.store = store
        self.analyze = analyze or business_profile.analyze_website
        self.build_ai = build_ai or ai_profile.build_profile
        self.scan = scan or lead_engine.run_scan
        self.connectors = connectors or default_connectors
        self.track = track or funnel.track
        self.now = now or (lambda: datetime.now(timezone.utc))


def default_connectors():
    """(selected source keys, connector objects) for the sources the registry says are enabled right now."""
    import lead_routes
    keys = [s["key"] for s in lead_connectors.available_sources()]
    return keys, lead_routes._default_connectors(keys)


def _cost_estimate(model, usage):
    try:
        import usage_meter
        in_rate, out_rate = usage_meter._get_rates(model)
        if in_rate is None or out_rate is None:
            return None
        return round(in_rate * usage["input_tokens"] / 1_000_000 + out_rate * usage["output_tokens"] / 1_000_000, 6)
    except Exception:
        return None


def build_scan_profile(ai: dict) -> dict:
    """profile["user"] stays EMPTY (the guest typed nothing); everything the AI understood is in the separate profile["ai"] block."""
    fills = {k: ai.get(k) for k in ("summary", "sells", "ideal_customers", "problems_solved", "geography", "competitors", "product_terms")}
    eff = lead_intent.effective_user({"user": {}, "ai": fills})
    return {"user": {}, "ai": fills, "derived": business_profile.derive_terms(eff), "website": {}, "version": 1}


# ── the job ──────────────────────────────────────────────────────────────────────────────────────────────────────
def _heartbeat(store, report_id, worker, lost: threading.Event):
    stop = threading.Event()
    interval = max(HEARTBEAT_MIN_SECONDS, guest_report.lease_seconds() / 3.0)

    def beat():
        while not stop.wait(interval):
            try:
                if not store.renew(report_id, worker):
                    lost.set()
                    return
            except Exception as exc:                       # a heartbeat must never die loudly; if the store is gone the lease lapses
                log.warning("guest report heartbeat failed (%s)", type(exc).__name__)
    threading.Thread(target=beat, name="guest-report-lease", daemon=True).start()
    return stop.set


def run(report_id: str, deps: Deps = None) -> bool:
    """Runs one report to a final state. True when it finished as done. Never raises."""
    d = deps or Deps(store=guest_report.default_store())
    store = d.store
    if store is None:
        return False
    worker = uuid.uuid4().hex
    stop_heartbeat = None
    try:
        if not store.acquire(report_id, worker, d.now()):
            return False                                   # not queued (already running, finished or failed): another worker owns it
        lost = threading.Event()
        stop_heartbeat = _heartbeat(store, report_id, worker, lost)
        doc = store.get(report_id)
        d.track("report_started", report_id, doc.get("guest_key"))
        facts, description = None, None
        # 1. reading the site (never for a description-based report)
        if doc["kind"] == "url":
            store.set_stage(report_id, worker, "reading_site", "running", d.now())
            res = d.analyze("https://" + doc["domain"])
            if (res or {}).get("status") != "analyzed":
                return _fail(d, doc, worker, "site_unreadable")
            facts = res.get("facts") or {}
            store.set_stage(report_id, worker, "reading_site", "done", d.now())
        else:
            description = doc.get("description")
            store.set_stage(report_id, worker, "reading_site", "skipped", d.now())
        if lost.is_set():
            return False
        # 2. understanding the business
        store.set_stage(report_id, worker, "understanding", "running", d.now())
        built = d.build_ai(facts=facts, description=description)
        if not built:
            return _fail(d, doc, worker, "not_enough_text")
        store.set_stage(report_id, worker, "understanding", "done", d.now())
        if lost.is_set():
            return False
        # 3. searching
        store.set_stage(report_id, worker, "searching", "running", d.now())
        keys, connectors = d.connectors()
        if not connectors:
            return _fail(d, doc, worker, "no_sources")
        profile = build_scan_profile(built["ai"])
        scan = d.scan(profile, connectors, since_days=SCAN_DAYS, source_deadline=SOURCE_DEADLINE)
        store.set_stage(report_id, worker, "searching", "done", d.now())
        if lost.is_set():
            return False
        # 4. ranking: the quality guard
        store.set_stage(report_id, worker, "ranking", "running", d.now())
        all_leads = list(scan.get("leads") or [])
        passed = [l for l in all_leads if qualified(l)][:MAX_STORED_LEADS]
        labels_all, _ = _tally(all_leads)
        labels_q, sources_q = _tally(passed)
        counts = {"qualified": len(passed), "high_potential": labels_q.get("High potential", 0), "scanned_leads": len(all_leads),
                  "retrieved": (scan.get("counts") or {}).get("retrieved", 0), "label_counts_all": labels_all, "label_counts_qualified": labels_q,
                  "source_mix": sources_q, "coverage_status": (scan.get("coverage") or {}).get("status"),
                  "sources": [{"key": c["key"], "label": c["label"], "state": c["state"], "retrieved": c.get("retrieved", 0)}
                              for c in (scan.get("coverage") or {}).get("sources", []) if isinstance(c, dict) and {"key", "label", "state"} <= set(c)]}
        usage = dict(built.get("usage") or {"input_tokens": 0, "output_tokens": 0})
        usage.update(calls=built.get("attempts", 0), cost_estimate_usd=_cost_estimate(built.get("model"), usage))
        log.info("guest report %s quality: scanned=%s qualified=%s labels_all=%s labels_qualified=%s sources=%s understanding=%s",
                 report_id[:8], len(all_leads), len(passed), labels_all, labels_q, sources_q, built["mode"])
        store.set_stage(report_id, worker, "ranking", "done", d.now())
        ok = store.finish(report_id, worker, {
            "ai": {"profile": built["ai"], "mode": built["mode"], "label": built.get("label"), "model": built.get("model"),
                   "fallback_reason": built.get("fallback_reason")},
            "ai_mode": built["mode"], "leads": passed, "counts": counts, "usage": usage, "error": None}, d.now())
        if ok:
            d.track("report_finished", report_id, doc.get("guest_key"))
        return ok
    except Exception as exc:
        log.warning("guest report %s failed (%s)", str(report_id)[:8], type(exc).__name__)
        try:
            store.fail(report_id, worker, "internal_error", d.now())
            d.track("report_failed", report_id, None)
        except Exception:
            pass
        return False
    finally:
        if stop_heartbeat:
            stop_heartbeat()


def _fail(d, doc, worker, reason) -> bool:
    d.store.fail(doc["report_id"], worker, reason, d.now())
    d.track("report_failed", doc["report_id"], doc.get("guest_key"))
    return False


def start(report_id: str, deps: Deps = None) -> threading.Thread:
    """Starts the job on its own daemon thread and returns at once. A bounded number of jobs run at the same time
    (GUEST_REPORT_MAX_JOBS, default 4); a job that cannot get a slot in time is failed as "busy"."""
    def target():
        slots = _job_slots()
        if not slots.acquire(timeout=max(5, guest_report.queue_seconds() - 15)):
            try:
                (deps.store if deps else guest_report.default_store()).fail(report_id, None, "busy")
            except Exception:
                pass
            return
        try:
            run(report_id, deps)
        finally:
            slots.release()
    t = threading.Thread(target=target, name="guest-report-job", daemon=True)
    t.start()
    return t
