"""
guest_report.py - the store, limits and settings of the GUEST LEAD REPORT (a visitor pastes a website on /get-leads and gets a report
without an account).

What is stored (nothing else): an unguessable report id, the guest's random id (the signed fl_gid cookie value, needed to bind a later
claim), the NORMALISED DOMAIN or the one-line description, the structured profile (profile["ai"]), the qualified leads, counters and
timestamps. Never raw website HTML and never a raw IP address: an IP only ever enters the daily limit counters as a salted HMAC.

Retention: a report is valid for GUEST_REPORT_VALID_DAYS (default 7). A Mongo TTL index physically deletes it GUEST_REPORT_RETENTION_DAYS
(default 30) after creation, so unclaimed guest data cannot live forever. Counters expire after 3 days.

Everything is OFF unless GUEST_REPORTS_ENABLED is true, and it fails closed: without GUEST_REPORT_IP_SALT, or when the indexes could not be
created, active() says no and the caller behaves exactly as before this feature existed.

Environment (read at call time; defaults in brackets):
  GUEST_REPORTS_ENABLED [false]        the kill switch
  GUEST_REPORT_IP_SALT [unset]         REQUIRED when enabled: secret salt for the IP / guest hashes (>= 16 characters)
  GUEST_REPORT_GUEST_DAILY_LIMIT [3]   reports per guest cookie per UTC day
  GUEST_REPORT_IP_DAILY_LIMIT [10]     reports per (salted-hash of) client IP per UTC day
  GUEST_REPORT_GLOBAL_DAILY_CAP [100]  new (non-cached) reports per UTC day, all visitors
  GUEST_REPORT_VALID_DAYS [7]          how long a report link works
  GUEST_REPORT_RETENTION_DAYS [30]     days after creation when the row is physically deleted (>= valid days)
  GUEST_REPORT_CACHE_HOURS [24]        a finished report for the same domain is copied instead of re-run (0 = off)
  GUEST_REPORT_LEASE_SECONDS [60]      the running job's lease; a report whose lease lapsed is marked failed
  GUEST_REPORT_QUEUE_SECONDS [120]     a report still queued after this long is marked failed (its job never started)
  GUEST_FREE_LEADS [3]                 leads a guest may see in part
"""
import copy
import hashlib
import hmac
import logging
import os
import re
import secrets
import threading
from datetime import datetime, timedelta, timezone

log = logging.getLogger("flintel")

try:
    from pymongo.errors import DuplicateKeyError
except Exception:                                    # pragma: no cover - pymongo is a dependency; this keeps the module importable without it
    class DuplicateKeyError(Exception):
        pass

REPORTS_COLLECTION = "flintel_guest_reports"
COUNTERS_COLLECTION = "flintel_guest_report_counters"
STATUSES = ("queued", "running", "done", "failed", "expired")
STAGES = ("reading_site", "understanding", "searching", "ranking")
STAGE_STATES = ("pending", "running", "done", "skipped", "failed")
ID_RE = re.compile(r"^[A-Za-z0-9_-]{32}$")             # secrets.token_urlsafe(24): 24 random bytes = 192 bits
COUNTER_DAYS = 3

LIMIT_MESSAGES = {
    "guest_limit": "You have reached today's limit of free reports. Please come back tomorrow, or create a free account.",
    "ip_limit": "Too many reports have been requested from your network today. Please try again tomorrow.",
    "global_limit": "We are at capacity for free reports today. Please try again tomorrow, or create a free account.",
}


# ── settings ─────────────────────────────────────────────────────────────────────────────────────────────────────
def _env_bool(name, default=False):
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_int(name, default, lo=0, hi=1_000_000):
    try:
        v = int(os.getenv(name, "").strip() or default)
    except ValueError:
        return default
    return v if lo <= v <= hi else default


def guest_daily_limit(): return _env_int("GUEST_REPORT_GUEST_DAILY_LIMIT", 3, 1, 1000)
def ip_daily_limit(): return _env_int("GUEST_REPORT_IP_DAILY_LIMIT", 10, 1, 10000)
def global_daily_cap(): return _env_int("GUEST_REPORT_GLOBAL_DAILY_CAP", 100, 1, 1_000_000)
def valid_days(): return _env_int("GUEST_REPORT_VALID_DAYS", 7, 1, 90)
def retention_days(): return max(valid_days(), _env_int("GUEST_REPORT_RETENTION_DAYS", 30, 1, 365))
def cache_hours(): return _env_int("GUEST_REPORT_CACHE_HOURS", 24, 0, 24 * 30)
def lease_seconds(): return _env_int("GUEST_REPORT_LEASE_SECONDS", 60, 10, 3600)
def queue_seconds(): return _env_int("GUEST_REPORT_QUEUE_SECONDS", 120, 10, 3600)
def free_leads(): return _env_int("GUEST_FREE_LEADS", 3, 0, 20)


def _salt() -> str:
    return (os.getenv("GUEST_REPORT_IP_SALT") or "").strip()


_logged = set()


def _log_once(key, message, level=logging.WARNING):
    if key not in _logged:
        _logged.add(key)
        log.log(level, message)


_URI = re.compile(r"mongodb(?:\+srv)?://\S+", re.I)


def scrub(text, limit=300) -> str:
    """A diagnostic message that is safe to log: connection strings (which may hold credentials) are removed and the length is capped."""
    return _URI.sub("mongodb://<redacted>", str(text))[:limit]


def enabled() -> bool:
    return _env_bool("GUEST_REPORTS_ENABLED", False)


def salt_ok() -> bool:
    return len(_salt()) >= 16


def readiness():
    """-> (state, reason). state "disabled" (the switch is off: the old /get-leads behaviour is the intended one), "misconfigured" (the switch is ON but a
    required setting is bad: guest reports cannot run safely) or "enabled" (settings are valid; the database is checked separately by default_store()).
    Reasons: flag_off, salt_missing, salt_too_short, ok. Logs the problem once, with the variable NAME only (never a value)."""
    if not enabled():
        return "disabled", "flag_off"
    s = _salt()
    if not s:
        _log_once("salt", "GUEST_REPORTS_ENABLED is true but GUEST_REPORT_IP_SALT is not set: guest reports CANNOT start. Set GUEST_REPORT_IP_SALT "
                          "(16+ random characters) or set GUEST_REPORTS_ENABLED=false.", logging.ERROR)
        return "misconfigured", "salt_missing"
    if len(s) < 16:
        _log_once("salt", "GUEST_REPORTS_ENABLED is true but GUEST_REPORT_IP_SALT is shorter than 16 characters: guest reports CANNOT start. Use 16+ "
                          "random characters or set GUEST_REPORTS_ENABLED=false.", logging.ERROR)
        return "misconfigured", "salt_too_short"
    return "enabled", "ok"


def active() -> bool:
    """True only when the feature is switched on AND its settings are valid. (When it is on but misconfigured this is False, but callers that care
    must use readiness(): a misconfigured feature is an error to surface, not a reason to quietly behave as if it were off.)"""
    return readiness()[0] == "enabled"


# ── hashing (no raw IP anywhere) ─────────────────────────────────────────────────────────────────────────────────
def hash_value(namespace: str, value: str) -> str:
    """Salted HMAC-SHA256 of `value`, 32 hex characters. Used for the IP limit key and the funnel's guest key; the raw value is never kept."""
    return hmac.new(_salt().encode("utf-8"), f"{namespace}:{value}".encode("utf-8"), hashlib.sha256).hexdigest()[:32]


def new_report_id() -> str:
    return secrets.token_urlsafe(24)


def valid_report_id(report_id) -> bool:
    return isinstance(report_id, str) and bool(ID_RE.match(report_id))


def domain_of(website_url: str):
    """The lower-case host without a leading "www.", or None. Only the host is kept: no path, query or credentials."""
    from urllib.parse import urlsplit
    try:
        host = (urlsplit(str(website_url or "")).hostname or "").lower().strip(".")
    except ValueError:
        return None
    host = host[4:] if host.startswith("www.") else host
    return host or None


def _utc(now=None):
    return now or datetime.now(timezone.utc)


# ── the store ────────────────────────────────────────────────────────────────────────────────────────────────────
class GuestReportStore:
    """`reports` and `counters` are pymongo-style collections (or test doubles): find_one(filter, sort=), insert_one, update_one,
    find_one_and_update, create_index. Every method takes `now` so tests control time."""

    def __init__(self, reports, counters):
        self.reports, self.counters = reports, counters
        self.ready = False
        self.error = None

    def ensure_indexes(self) -> bool:
        """Creates every index the feature relies on. Returns False (and logs which index and why) on ANY failure: the caller then reports the feature as
        unavailable, because the unique indexes are what make the daily counters atomic and the TTL index is what bounds retention.
        `self.error` says what failed ({"stage","index","type","detail"}) for the log, the doctor tool and tests - never shown to visitors."""
        steps = (("reports", "report_id unique", lambda: self.reports.create_index("report_id", unique=True)),
                 ("reports", "delete_at TTL", lambda: self.reports.create_index("delete_at", expireAfterSeconds=0)),
                 ("reports", "domain+finished_at", lambda: self.reports.create_index([("domain", 1), ("finished_at", -1)])),
                 ("counters", "key+slot unique", lambda: self.counters.create_index([("key", 1), ("slot", 1)], unique=True)),
                 ("counters", "delete_at TTL", lambda: self.counters.create_index("delete_at", expireAfterSeconds=0)))
        self.error = None
        try:
            for coll, name, fn in steps:
                step = (coll, name)
                fn()
            self.ready = True
        except Exception as exc:
            self.ready = False
            self.error = {"stage": "indexes", "index": f"{step[0]}: {step[1]}", "type": type(exc).__name__, "detail": scrub(exc)}
            log.error("guest report indexes could not be created (%s on %s, %s): the feature is UNAVAILABLE until this is fixed. "
                      "Check the database user may create indexes on %s and %s.", type(exc).__name__, self.error["index"], self.error["detail"],
                      REPORTS_COLLECTION, COUNTERS_COLLECTION)
        return self.ready

    # daily limits: the same atomic pattern as lead_store.claim (a conditional update, then an insert the unique index arbitrates)
    def _claim(self, key, kind, cap, now) -> bool:
        slot = f"{kind}:{now.strftime('%Y-%m-%d')}"
        flt = {"key": key, "slot": slot}
        guard = dict(flt, count={"$lt": cap})
        if self.counters.find_one_and_update(guard, {"$inc": {"count": 1}}) is not None:
            return True
        try:
            self.counters.insert_one(dict(flt, count=1, delete_at=now + timedelta(days=COUNTER_DAYS)))
            return True
        except DuplicateKeyError:
            pass
        return self.counters.find_one_and_update(guard, {"$inc": {"count": 1}}) is not None

    def _give_back(self, key, kind, now):
        try:
            self.counters.update_one({"key": key, "slot": f"{kind}:{now.strftime('%Y-%m-%d')}"}, {"$inc": {"count": -1}})
        except Exception:
            pass

    def claim_limits(self, guest_key: str, ip_hash: str, now=None, count_global: bool = True):
        """(True, None) when this report may start, else (False, reason) with reason one of LIMIT_MESSAGES. The per-guest and per-IP
        counters always count; the global cap counts only when `count_global` (a cached copy costs nothing, so it does not). A claim taken
        before a later one fails is handed back."""
        now = _utc(now)
        guest_hash = hash_value("guest", guest_key)
        taken = []
        for key, kind, cap, reason in ((guest_hash, "guest", guest_daily_limit(), "guest_limit"), (ip_hash, "ip", ip_daily_limit(), "ip_limit"),
                                       ("global", "global", global_daily_cap(), "global_limit")):
            if kind == "global" and not count_global:
                continue
            if not self._claim(key, kind, cap, now):
                for k, kd in taken:
                    self._give_back(k, kd, now)
                return False, reason
            taken.append((key, kind))
        return True, None

    # reports
    def create(self, guest_key: str, kind: str, domain: str = None, description: str = None, now=None) -> dict:
        now = _utc(now)
        doc = {
            "report_id": new_report_id(), "guest_key": guest_key, "kind": kind, "domain": domain, "description": description,
            "status": "queued", "stages": {s: {"state": "pending", "at": None} for s in STAGES}, "error": None,
            "ai": None, "ai_mode": None, "leads": [], "counts": {}, "usage": {"input_tokens": 0, "output_tokens": 0, "calls": 0, "cost_estimate_usd": None},
            "cache_hit": False, "claimed_by": None, "lease_owner": None, "lease_until": None,
            "created_at": now, "started_at": None, "finished_at": None,
            "expires_at": now + timedelta(days=valid_days()), "delete_at": now + timedelta(days=retention_days()),
        }
        self.reports.insert_one(dict(doc))
        return doc

    def get(self, report_id):
        if not valid_report_id(report_id):
            return None
        doc = self.reports.find_one({"report_id": report_id})
        if not doc:
            return None
        doc = dict(doc)
        doc.pop("_id", None)
        return doc

    def find_inflight(self, guest_key: str, domain: str, now=None):
        """This guest's own queued/running report for the same domain, created recently: a double click or a second tab reuses it instead of starting
        (and counting) a second report. None when there is none."""
        now = _utc(now)
        horizon = now - timedelta(seconds=queue_seconds() + lease_seconds())
        for status in ("queued", "running"):
            doc = self.reports.find_one({"guest_key": guest_key, "domain": domain, "status": status, "created_at": {"$gte": horizon}})
            if doc:
                doc = dict(doc)
                doc.pop("_id", None)
                return doc
        return None

    def find_cached(self, domain: str, now=None):
        """A finished, unexpired report for the same domain made within GUEST_REPORT_CACHE_HOURS, or None. A report in which ANY source failed
        (counts.sources[].state == "failed", whatever else it found) is never served from here, so a search that could not run is never repeated
        to the next visitor as a result."""
        hours = cache_hours()
        if not domain or hours <= 0:
            return None
        now = _utc(now)
        doc = self.reports.find_one({"kind": "url", "domain": domain, "status": "done", "finished_at": {"$gte": now - timedelta(hours=hours)},
                                     "expires_at": {"$gt": now}, "counts.sources": {"$not": {"$elemMatch": {"state": "failed"}}}},
                                    sort=[("finished_at", -1)])
        return dict(doc) if doc else None

    def clone(self, src: dict, guest_key: str, now=None) -> dict:
        """A NEW report row for `guest_key` holding deep copies of the finished report's profile and leads (never the same object, never
        the same id). It keeps the source's finished_at so a copy does not extend the cache window."""
        now = _utc(now)
        doc = self.create(guest_key, src.get("kind") or "url", src.get("domain"), src.get("description"), now)
        fields = {"status": "done", "stages": {s: {"state": "done", "at": now} for s in STAGES}, "ai": copy.deepcopy(src.get("ai")),
                  "ai_mode": src.get("ai_mode"), "leads": copy.deepcopy(src.get("leads") or []), "counts": copy.deepcopy(src.get("counts") or {}),
                  "cache_hit": True, "started_at": now, "finished_at": src.get("finished_at") or now}
        self.reports.update_one({"report_id": doc["report_id"]}, {"$set": fields})
        doc.update(fields)
        return doc

    # claiming a finished report for a signed-in account (Phase 3). The claim itself is ONE conditional update, so two simultaneous claims
    # cannot both win; whether the caller may claim at all (session binding / guest cookie) is decided by the route BEFORE this is called.
    def claim_report(self, report_id: str, email: str, now=None) -> str:
        """"claimed" (this call took it), "mine" (already claimed by this same account: idempotent), "taken" (another account has it),
        "missing", or "not_ready" (not finished). Never raises for an ordinary race."""
        now = _utc(now)
        won = self.reports.find_one_and_update({"report_id": report_id, "status": "done", "claimed_by": None},
                                               {"$set": {"claimed_by": email, "claimed_at": now}})
        if won is not None:
            return "claimed"
        doc = self.reports.find_one({"report_id": report_id})
        if not doc:
            return "missing"
        if doc.get("claimed_by") == email:
            return "mine"
        if doc.get("claimed_by"):
            return "taken"
        return "not_ready"

    def finish_claim(self, report_id: str, email: str, landing: str, scan_id=None) -> bool:
        r = self.reports.update_one({"report_id": report_id, "claimed_by": email},
                                    {"$set": {"claim_done": True, "claim_landing": landing, "claim_scan_id": scan_id}})
        return bool(getattr(r, "matched_count", 0))

    # the job lease (the job is started by the route, never run on the request thread)
    def acquire(self, report_id: str, worker: str, now=None) -> bool:
        now = _utc(now)
        got = self.reports.find_one_and_update(
            {"report_id": report_id, "status": "queued"},
            {"$set": {"status": "running", "lease_owner": worker, "lease_until": now + timedelta(seconds=lease_seconds()), "started_at": now}})
        return got is not None

    def renew(self, report_id: str, worker: str, now=None) -> bool:
        now = _utc(now)
        r = self.reports.update_one({"report_id": report_id, "lease_owner": worker, "status": "running"},
                                    {"$set": {"lease_until": now + timedelta(seconds=lease_seconds())}})
        return bool(getattr(r, "matched_count", 0))

    def set_stage(self, report_id: str, worker: str, stage: str, state: str, now=None) -> bool:
        if stage not in STAGES or state not in STAGE_STATES:
            return False
        r = self.reports.update_one({"report_id": report_id, "lease_owner": worker, "status": "running"},
                                    {"$set": {f"stages.{stage}": {"state": state, "at": _utc(now)}}})
        return bool(getattr(r, "matched_count", 0))

    def finish(self, report_id: str, worker: str, fields: dict, now=None) -> bool:
        """Done, only while this worker still holds the lease (a job that was already declared failed cannot overwrite that)."""
        r = self.reports.update_one({"report_id": report_id, "lease_owner": worker, "status": "running"},
                                    {"$set": dict(fields, status="done", finished_at=_utc(now), lease_until=None)})
        return bool(getattr(r, "matched_count", 0))

    def fail(self, report_id: str, worker, reason: str, now=None) -> bool:
        flt = {"report_id": report_id, "status": {"$in": ["queued", "running"]}}
        if worker:
            flt["lease_owner"] = worker
        r = self.reports.update_one(flt, {"$set": {"status": "failed", "error": reason, "finished_at": _utc(now), "lease_until": None}})
        return bool(getattr(r, "matched_count", 0))

    def mark_stale(self, report_id: str, now=None) -> bool:
        """A killed or stuck job is detected here: a running report whose lease lapsed, or a queued one whose job never started, becomes
        failed. Idempotent; called whenever a status is read."""
        now = _utc(now)
        a = self.reports.update_one({"report_id": report_id, "status": "running", "lease_until": {"$lte": now}},
                                    {"$set": {"status": "failed", "error": "worker_lost", "finished_at": now, "lease_until": None}})
        b = self.reports.update_one({"report_id": report_id, "status": "queued", "created_at": {"$lte": now - timedelta(seconds=queue_seconds())}},
                                    {"$set": {"status": "failed", "error": "never_started", "finished_at": now}})
        return bool(getattr(a, "matched_count", 0) or getattr(b, "matched_count", 0))


def is_expired(doc: dict, now=None) -> bool:
    exp = (doc or {}).get("expires_at")
    return bool(exp is not None and _utc(now) >= _aware(exp))


def _aware(dt):
    """pymongo returns naive UTC datetimes unless tz_aware=True; treat naive as UTC."""
    return dt if getattr(dt, "tzinfo", None) else dt.replace(tzinfo=timezone.utc)


# ── the default store (Mongo), built once; None when it is unavailable or its indexes are missing ─────────────────
_store = None
_store_failed_at = 0.0
_store_lock = threading.Lock()


store_error = None          # the last reason default_store() returned None: {"stage","type","detail",...}; for logs, tools and tests only


def default_store():
    """The Mongo-backed store, built once. None when the database or its indexes are unavailable (store_error says why; it is logged at ERROR with the
    exception type and a scrubbed message). A failure is not retried for 60 s, so a broken database is not hammered on every request."""
    global _store, _store_failed_at, store_error
    import time
    with _store_lock:
        if _store is not None and _store.ready:
            return _store
        if _store is None and time.monotonic() - _store_failed_at < 60 and _store_failed_at:
            return None
        try:
            import database
            s = GuestReportStore(database.db3[REPORTS_COLLECTION], database.db3[COUNTERS_COLLECTION])
        except Exception as exc:
            store_error = {"stage": "database", "type": type(exc).__name__, "detail": scrub(exc)}
            log.error("guest report store unavailable: could not reach the database (%s: %s)", store_error["type"], store_error["detail"])
            _store_failed_at = time.monotonic() or 1.0
            return None
        if not s.ensure_indexes():
            store_error = s.error
            _store_failed_at = time.monotonic() or 1.0
            return None
        store_error = None
        _store = s
        return _store


def reset_default_store_for_tests():
    global _store, _store_failed_at, store_error
    _store, _store_failed_at, store_error = None, 0.0, None
