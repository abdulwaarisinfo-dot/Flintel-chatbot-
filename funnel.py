"""
funnel.py - a tiny, privacy-safe funnel event log for the guest lead report.

One row per event in `flintel_funnel_events`: {event, report_id, guest_hash, ts, delete_at}. No e-mail, no IP, no text, no user agent: the guest
key is a salted HMAC (guest_report.hash_value). Rows are deleted by a TTL index after FUNNEL_RETENTION_DAYS (90).

track() NEVER raises and never blocks a request for long: any failure (no database, bad event, no salt) is swallowed and logged at debug level.
tools/funnel_summary.py prints the counts and the step-to-step conversion.
"""
import logging
import threading
from datetime import datetime, timedelta, timezone

log = logging.getLogger("flintel")

COLLECTION = "flintel_funnel_events"
RETENTION_DAYS = 90
EVENTS = ("url_submitted", "report_started", "report_finished", "report_failed", "report_viewed", "signup_clicked",
          "signup_completed", "onboarding_started", "onboarding_completed", "first_lead_opened", "description_submitted")

_collection = None
_lock = threading.Lock()


def _default_collection():
    """The Mongo collection (TTL index created once per process), or None."""
    global _collection
    with _lock:
        if _collection is None:
            import database
            col = database.db3[COLLECTION]
            col.create_index("delete_at", expireAfterSeconds=0)
            col.create_index([("event", 1), ("ts", 1)])
            _collection = col
        return _collection


def track(event: str, report_id: str = None, guest_key: str = None, collection=None, now=None) -> bool:
    """Records one event. True when a row was written. Swallows every error."""
    try:
        if event not in EVENTS:
            return False
        import guest_report
        if not guest_report.salt_ok():
            return False                                   # no salt, no hashed key: record nothing rather than an unhashed id
        col = collection if collection is not None else _default_collection()
        now = now or datetime.now(timezone.utc)
        col.insert_one({"event": event, "report_id": report_id if isinstance(report_id, str) else None,
                        "guest_hash": guest_report.hash_value("funnel", guest_key) if guest_key else None,
                        "ts": now, "delete_at": now + timedelta(days=RETENTION_DAYS)})
        return True
    except Exception as exc:
        log.debug("funnel event %r not recorded (%s)", event, type(exc).__name__)
        return False
