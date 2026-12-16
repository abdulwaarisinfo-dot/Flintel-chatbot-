"""
guest_claim.py - turns a finished guest report into the signed-in account's own data, exactly once.

claim(...) is called by GET /report/{id}/claim AFTER the route has checked that the caller is signed in and holds the session binding or the
guest cookie of that report. What it does:
  1. take the claim with one conditional update (guest_report.claim_report): a second call by the same account is a no-op ("mine"), a call by
     another account is refused ("taken"), so a report can never belong to two people;
  2. on the first call: copy the report's qualified leads into the account's lead store (status "new", marked with the report id) and, only if
     the account has NO profile yet, create its profile from the report's AI understanding (profile["user"] stays empty: the person confirms it
     on /onboarding, which is the only place that writes their own words);
  3. say where to go next: /onboarding for a new profile, /leads when the account already had one.
Both account branches (a brand-new account and an existing account that signs in or links Google) go through the same code. If the process dies
between step 1 and the copy, the next call by the same account finishes the copy (leads are upserted by source id, the profile is created only
if missing); a crash there can leave one extra scan summary row, never a duplicate lead.
Nothing here fetches a URL or calls a model.
"""
import logging
from datetime import datetime, timezone

import funnel

log = logging.getLogger("flintel")

SOURCE_TAG = "guest_report"


def _profile_from_report(doc: dict) -> dict:
    import report_job
    ai = ((doc.get("ai") or {}).get("profile")) or {}
    profile = report_job.build_scan_profile(ai)
    domain = doc.get("domain")
    profile["website"] = ({"url": "https://" + domain, "status": "not_analyzed", "facts": {}} if domain else {})
    profile.update(source=SOURCE_TAG, claimed_report=doc.get("report_id"), onboarded_at=None)
    return profile


def _scan_from_report(doc: dict, now: datetime) -> dict:
    leads = []
    for l in doc.get("leads") or []:
        if isinstance(l, dict) and l.get("source_id"):
            leads.append(dict(l, from_guest_report=doc.get("report_id")))
    return {"created_at": now.isoformat(), "since_days": 30, "leads": leads, "counts": {"qualified": len(leads), "from_guest_report": True},
            "coverage": (doc.get("counts") or {}).get("coverage_status"), "statement": "Copied from your guest report.", "timings": None,
            "concepts": None, "excluded": None}


def claim(store, profiles, lead_store, report_id: str, email: str, now=None, track=funnel.track) -> dict:
    """-> {"result": "claimed"|"mine"|"taken"|"missing"|"expired"|"not_ready", "landing": "onboarding"|"leads"|None}"""
    import guest_report
    now = now or datetime.now(timezone.utc)
    doc = store.get(report_id)
    if not doc:
        return {"result": "missing", "landing": None}
    if guest_report.is_expired(doc, now):
        return {"result": "expired", "landing": None}
    result = store.claim_report(report_id, email, now)
    if result in ("taken", "missing", "not_ready"):
        return {"result": result, "landing": None}
    doc = store.get(report_id) or doc
    if result == "mine" and doc.get("claim_done"):
        return {"result": "mine", "landing": doc.get("claim_landing") or "leads"}
    existing = profiles.get(email)
    had_profile = bool(existing) and existing.get("claimed_report") != report_id      # a profile made by an interrupted earlier try of THIS claim does not count
    scan = lead_store.save_scan(email, _scan_from_report(doc, now))
    if not existing:
        profiles.save(email, _profile_from_report(doc))
    landing = "leads" if had_profile else "onboarding"
    store.finish_claim(report_id, email, landing, scan.get("scan_id"))
    if result == "claimed":
        track("signup_completed", report_id=report_id)
        try:
            import guest_monitor                      # normally a no-op: report_job.run already started the monitor when the report finished; this catches a report that has none (flag GUEST_REPORT_RESCAN_ENABLED, default off); never blocks the claim
            guest_monitor.start(store, doc, now)
        except Exception as exc:
            log.warning("guest report monitor not started after claim (%s)", type(exc).__name__)
    return {"result": result, "landing": landing}


def note_first_lead_opened(report_id: str, email: str, store=None, track=funnel.track) -> bool:
    """Funnel: the first time the account that claimed `report_id` opens one of its leads. One conditional update decides, so it counts once.
    Never raises (a funnel failure must never break the lead page)."""
    try:
        import guest_report
        store = store or guest_report.default_store()
        if store is None or not guest_report.valid_report_id(str(report_id or "")):
            return False
        r = store.reports.update_one({"report_id": report_id, "claimed_by": email, "first_lead_opened": {"$ne": True}}, {"$set": {"first_lead_opened": True}})
        if getattr(r, "matched_count", 0):
            track("first_lead_opened", report_id=report_id)
            return True
    except Exception as exc:
        log.warning("first_lead_opened not recorded (%s)", type(exc).__name__)
    return False
