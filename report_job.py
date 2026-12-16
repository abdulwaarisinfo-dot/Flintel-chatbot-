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
from datetime import datetime, timedelta, timezone

import ai_profile
import business_profile
import config
import funnel
import guest_monitor
import guest_report
import lead_connectors
import lead_engine
import lead_intent

log = logging.getLogger("flintel")

SCAN_DAYS_DEFAULT = 30
SCAN_DAYS_MAX = 90                 # qualified() only accepts posts up to lead_engine.HISTORICAL_DAYS (90) old, so a longer window cannot add leads
SOURCE_DEADLINE = 30.0
MAX_STORED_LEADS = 50
SURFACED = ("High potential", "Relevant")
HEARTBEAT_MIN_SECONDS = 2.0        # the lease is renewed every max(this, lease / 3) seconds


def scan_days() -> int:
    """The publication-time window (days) every guest scan uses: the first scan, the source probe and the bounded re-scans. GUEST_REPORT_SCAN_DAYS,
    an integer clamped to 1-90; default 30; an invalid value falls back to 30. Read on every call, so the three uses always agree."""
    try:
        return max(1, min(SCAN_DAYS_MAX, int(os.getenv("GUEST_REPORT_SCAN_DAYS", str(SCAN_DAYS_DEFAULT)))))
    except (TypeError, ValueError):
        return SCAN_DAYS_DEFAULT


def max_queries() -> int:
    """Search queries each source gets from one guest report (the signed-in lead flow keeps its own 6). Default 12, which is Hacker News's own
    hard cap (hackernews_live.MAX_QUERIES); GUEST_REPORT_MAX_QUERIES=6 restores the old number."""
    try:
        return max(1, min(12, int(os.getenv("GUEST_REPORT_MAX_QUERIES", "12"))))
    except ValueError:
        return 12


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
    def __init__(self, store=None, analyze=None, build_ai=None, scan=None, connectors=None, track=None, now=None, probe=None, google=None, enqueue=None, lead_store=None):
        self.store = store
        self.analyze = analyze or business_profile.analyze_website
        self.build_ai = build_ai or ai_profile.build_profile
        self.scan = scan or lead_engine.run_scan
        self.connectors = connectors or default_connectors
        self.track = track or funnel.track
        self.now = now or (lambda: datetime.now(timezone.utc))
        self.probe = probe or default_probe
        self.google = google or default_google
        self.enqueue = enqueue or default_enqueue
        self._lead_store = lead_store


    def owner_leads(self):
        """The lead_store a claimed report's new leads are copied to (injected in tests; else the app's own store)."""
        if self._lead_store is not None:
            return self._lead_store
        import lead_routes
        return lead_routes._leads()


def default_connectors():
    """(selected source keys, connector objects) for the sources the registry says are enabled right now."""
    import lead_routes
    keys = [s["key"] for s in lead_connectors.available_sources()]
    return keys, lead_routes._default_connectors(keys)


# ── Google discovery (optional): the report's AI search keywords go to the EXISTING Google RapidAPI flow ────────────────────
GOOGLE_TAG = "get-leads"                         # search_keyword_for_storage: marks the stub rows as coming from /get-leads
_GOOGLE_SLOTS = None


def google_enabled() -> bool:
    return ai_profile.keywords_enabled()


def _google_slots():
    global _GOOGLE_SLOTS
    if _GOOGLE_SLOTS is None:
        _GOOGLE_SLOTS = threading.BoundedSemaphore(2)
    return _GOOGLE_SLOTS


def default_google(keywords, tag):
    """google.search_google_for_reddit_posts with the production stubs collection, exactly as the chat flow and the scheduler call it. It never
    raises (google.py returns [] on any failure). Returns the stub rows it wrote or found, or None when the RapidAPI key is not set."""
    import database
    import google
    if not getattr(google, "RAPIDAPI_KEY", None):
        return None
    return google.search_google_for_reddit_posts(list(keywords), database.google_posts_collection, search_keyword_for_storage=tag)


def default_enqueue(topic_key, keywords, platform):
    """logics.enqueue_search_job exactly as the chat flow calls it (an upsert by topic_key: the same topic resets ONE job, it never adds a second)."""
    import logics
    return logics.enqueue_search_job(topic_key, keywords, platform)


def start_google(d, keywords, source_keys) -> dict:
    """Start the Google search on a daemon thread (about 10 sequential RapidAPI calls must not hold up the report) and return at once with
    {"state", "keywords"}. state: off | no_keywords | no_reddit_source | busy | started. Never raises."""
    n = len(keywords or [])
    try:
        if not google_enabled():
            return {"state": "off", "keywords": 0}
        if not n:
            return {"state": "no_keywords", "keywords": 0}
        if "reddit" not in (source_keys or []):
            return {"state": "no_reddit_source", "keywords": n}
        slots = _google_slots()
        if not slots.acquire(blocking=False):
            return {"state": "busy", "keywords": n}
        kws = list(keywords)

        def _run():
            try:
                rows = d.google(kws, GOOGLE_TAG)
                log.info("guest report google discovery: keywords=%s stubs=%s", len(kws), "no_key" if rows is None else len(rows or []))
            except Exception as exc:
                log.warning("guest report google discovery failed (%s)", type(exc).__name__)
            finally:
                slots.release()
        try:
            threading.Thread(target=_run, name="guest-google", daemon=True).start()
        except Exception:
            slots.release()
            return {"state": "busy", "keywords": n}
        return {"state": "started", "keywords": n}
    except Exception:
        return {"state": "off", "keywords": 0}


# ── why a source returned nothing (recorded on the report; changes no behaviour) ────────────────────────────────────────
PROBE_MAX_MS = 3000


def default_probe(since_days: int, now) -> str:
    """READ-ONLY, three bounded find_one calls on the primary stored-posts collection (the one the guest search reads): "no_vectors" when no post
    has an embedding, "none_in_window" when none does inside the window, "dates_not_datetime" when the only embedded posts have numeric dates (the
    search compares datetimes, so those can never match), else "has_candidates". Raises on any database problem; the caller records "unknown"."""
    import database
    import timerange
    coll = database.signals_collection
    emb = {"embedding": {"$exists": True, "$ne": None}}
    if coll.find_one(emb, {"_id": 1}, max_time_ms=PROBE_MAX_MS) is None:
        return "no_vectors"
    window = {"created_utc": {"$gte": now - timedelta(days=since_days), "$lt": now + timerange.FUTURE_TOLERANCE}}
    if coll.find_one({"$and": [emb, window]}, {"_id": 1}, max_time_ms=PROBE_MAX_MS) is not None:
        return "has_candidates"
    if coll.find_one({"$and": [emb, {"created_utc": {"$type": "number"}}]}, {"_id": 1}, max_time_ms=PROBE_MAX_MS) is not None:
        return "dates_not_datetime"
    return "none_in_window"


def source_reason(src: dict, probe, now, key_present: bool = None):
    """A short code saying why a source returned no posts, or None when it returned some. Never raises."""
    try:
        if int(src.get("retrieved") or 0) > 0:
            return None
        state, detail = src.get("state"), str(src.get("detail") or "")
        if state == "failed" and detail == lead_connectors.EMBEDDING_DETAIL:
            return lead_connectors.EMBEDDING_UNAVAILABLE
        if state == "failed":
            return "timed_out" if detail.startswith("The search did not finish") else "source_failed"
        if state == "unavailable":
            return "rate_limited_or_unavailable"
        if state == "not_searched":
            return "not_searched"
        if state not in ("searched", "partial"):
            return "unconfirmed"
        if src.get("key") == "reddit":
            if key_present is None:
                key_present = bool(getattr(config, "OPENAI_API_KEY", ""))
            if not key_present:
                return "no_embedding_key"               # the stored posts are searched by embedding; without a key nothing can be compared
            try:
                found = probe(scan_days(), now)
            except Exception as exc:
                log.warning("guest report source probe failed (%s)", type(exc).__name__)
                return "unknown"
            return {"no_vectors": "no_vectors", "none_in_window": "none_in_window", "dates_not_datetime": "dates_not_datetime",
                    "has_candidates": "no_matches"}.get(found, "unknown")
        return "no_matches"
    except Exception:
        return "unknown"


def embedding_failed(sources) -> bool:
    """True when any source row (counts.sources, or the scan's coverage sources) failed because the search could not be embedded."""
    return any(isinstance(s, dict) and s.get("state") == "failed" and (s.get("reason") == lead_connectors.EMBEDDING_UNAVAILABLE
                                                                        or s.get("detail") == lead_connectors.EMBEDDING_DETAIL) for s in sources or [])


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


def scan_profile_with_phrases(ai: dict) -> dict:
    """build_scan_profile plus the AI buyer-intent phrases (kept off build_scan_profile so a claimed account's stored profile never carries them)."""
    profile = build_scan_profile(ai)
    if ai.get("buyer_phrases"):
        profile["ai"]["buyer_phrases"] = list(ai["buyer_phrases"])
    return profile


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
        cap = max_queries()
        for c in connectors:                                # this report's connectors only; the signed-in flow's instances keep 6
            try:
                c.max_queries = cap
            except Exception:
                pass
        profile = scan_profile_with_phrases(built["ai"])
        google_info = start_google(d, built["ai"].get("search_keywords"), keys)
        scan = d.scan(profile, connectors, since_days=scan_days(), source_deadline=SOURCE_DEADLINE)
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
                  "sources": []}
        if google_info["state"] != "off":
            counts["google_discovery"] = google_info
        for c in (scan.get("coverage") or {}).get("sources", []):
            if isinstance(c, dict) and {"key", "label", "state"} <= set(c):
                row = {"key": c["key"], "label": c["label"], "state": c["state"], "retrieved": c.get("retrieved", 0)}
                reason = source_reason(c, d.probe, d.now())
                if reason:
                    row["reason"] = reason                  # why this source gave nothing: no_embedding_key, no_vectors, none_in_window, no_matches, ...
                counts["sources"].append(row)
        usage = dict(built.get("usage") or {"input_tokens": 0, "output_tokens": 0})
        usage.update(calls=built.get("attempts", 0), cost_estimate_usd=_cost_estimate(built.get("model"), usage))
        log.info("guest report %s quality: scanned=%s qualified=%s labels_all=%s labels_qualified=%s sources=%s understanding=%s source_reasons=%s",
                 report_id[:8], len(all_leads), len(passed), labels_all, labels_q, sources_q, built["mode"],
                 {x["key"]: x.get("reason") for x in counts["sources"] if x.get("reason")})
        if embedding_failed(counts["sources"]) and not passed:
            return _fail(d, doc, worker, lead_connectors.EMBEDDING_UNAVAILABLE)      # a search that could not run is not "no qualified leads": failed, try again
        store.set_stage(report_id, worker, "ranking", "done", d.now())
        ok = store.finish(report_id, worker, {
            "ai": {"profile": built["ai"], "mode": built["mode"], "label": built.get("label"), "model": built.get("model"),
                   "fallback_reason": built.get("fallback_reason")},
            "ai_mode": built["mode"], "leads": passed, "counts": counts, "usage": usage, "error": None}, d.now())
        if ok:
            d.track("report_finished", report_id, doc.get("guest_key"))
            if built["mode"] == "ai":                          # flag GUEST_REPORT_ENQUEUE_COLLECTOR (default off): one bounded collector request per domain
                guest_monitor.request_collection(store, doc, built["ai"], d.enqueue, d.now())
                try:                                           # flag GUEST_REPORT_RESCAN_ENABLED (default off): bounded re-scans, counted from this finish time
                    fresh = store.get(report_id) or {}
                    guest_monitor.start(store, fresh, d.now())
                except Exception as exc:
                    log.warning("guest report %s monitor not started (%s)", str(report_id)[:8], type(exc).__name__)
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


def rescan(report_id: str, worker: str, deps: Deps = None) -> str:
    """One bounded re-scan of a CLAIMED report that guest_monitor.claim_due leased to `worker`. The profile is rebuilt from the stored `ai` profile:
    NO model call, no Google, no collector request. It runs the same connectors, scan, quality guard and tally as run(), then merges by source_id
    (guest_monitor.merge_leads: never deletes a lead, the 50 cap kept). Returns "ok", "failed" or "lost" (the lease was no longer ours). Never raises."""
    d = deps or Deps(store=guest_report.default_store())
    store = d.store
    mon = {}
    try:
        doc = store.get(report_id)
        mon = (doc or {}).get("monitor") or {}
        if not doc or mon.get("lease_owner") != worker:
            return "lost"
        ai = (doc.get("ai") or {}).get("profile")
        if not isinstance(ai, dict) or not ai.get("sells"):
            raise ValueError("no stored profile")
        keys, connectors = d.connectors()
        if not connectors:
            raise ValueError("no sources")
        cap = max_queries()
        for c in connectors:
            try:
                c.max_queries = cap
            except Exception:
                pass
        scan = d.scan(scan_profile_with_phrases(ai), connectors, since_days=scan_days(), source_deadline=SOURCE_DEADLINE)
        passed = [l for l in (scan.get("leads") or []) if qualified(l)]
        if not passed and embedding_failed((scan.get("coverage") or {}).get("sources")):
            raise ValueError("embedding_unavailable")                   # not a clean "nothing new": the scan failed, so the step is retried (and counted)
        n_free = guest_report.free_leads()
        frozen = guest_monitor.shown_ids(doc.get("leads"), doc.get("shown_source_ids"), n_free)       # what the page shows now: a merge must not displace it
        merged, added, replaced = guest_monitor.merge_leads(doc.get("leads"), passed, MAX_STORED_LEADS, frozen=frozen)
        labels_q, sources_q = _tally(merged)
        fields = {"leads": merged, "shown_source_ids": frozen, "counts.qualified": len(merged), "counts.high_potential": labels_q.get("High potential", 0),
                  "counts.label_counts_qualified": labels_q, "counts.source_mix": sources_q}
        ok = guest_monitor.finish_ok(store, report_id, worker, mon, fields, added, d.now())
        if ok:
            try:                                               # a CLAIMED report: its owner's lead_store gets the leads it does not have yet
                owner = (store.get(report_id) or {}).get("claimed_by")
                if owner:
                    copied = guest_monitor.copy_new_leads(d.owner_leads(), owner, report_id, merged, d.now())
                    log.info("guest report %s rescan: copied_to_owner=%s", report_id[:8], copied)
            except Exception as exc:
                log.warning("guest report %s rescan: copy to owner failed (%s)", report_id[:8], type(exc).__name__)
        log.info("guest report %s rescan: scanned=%s qualified_new=%s replaced=%s total=%s", report_id[:8], len(scan.get("leads") or []), added, replaced, len(merged))
        return "ok" if ok else "lost"
    except Exception as exc:
        log.warning("guest report %s rescan failed (%s)", str(report_id)[:8], type(exc).__name__)
        try:
            guest_monitor.finish_failed(store, report_id, worker, mon, d.now())
        except Exception:
            pass
        return "failed"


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
