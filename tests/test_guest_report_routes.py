"""tests/test_guest_report_routes.py - POST /get-leads/start with the GUEST_REPORTS_ENABLED flag, and GET /report/{id}/status.
Flag off (or unsafe) = exactly the old behaviour. No network, no database (in-memory collections), the job is never really started."""
import json
import socket
from datetime import datetime, timedelta, timezone

import pytest

import funnel
import guest_report as gr
from tests.guest_report_fakes import FakeCollection
from tests.test_seo_basics import _client, app_env  # noqa: F401  (fixtures)

SALT = "a-test-salt-that-is-long-enough"
IP = "203.0.113.9"


@pytest.fixture
def guest_env(app_env, monkeypatch):
    """Flag on, salt set, an in-memory store, funnel into memory, the job recorded instead of started, and any network use an error."""
    idx, _r, db_names = app_env
    monkeypatch.setenv("GUEST_REPORTS_ENABLED", "true")
    monkeypatch.setenv("GUEST_REPORT_IP_SALT", SALT)
    gr._logged.clear()
    store = gr.GuestReportStore(FakeCollection(), FakeCollection())
    assert store.ensure_indexes()
    events = FakeCollection()
    started = []
    monkeypatch.setattr(gr, "default_store", lambda: store)
    monkeypatch.setattr(funnel, "_default_collection", lambda: events)
    import report_job
    monkeypatch.setattr(report_job, "start", lambda rid, deps=None: started.append(rid))

    def boom(*a, **k):
        raise AssertionError("network used on the request thread")
    monkeypatch.setattr(socket, "create_connection", boom)
    import business_profile
    monkeypatch.setattr(business_profile, "analyze_website", boom)
    return idx, store, started, events, db_names


def _post(c, site="acme.com", ip=IP):
    return c.post("/get-leads/start", data={"website": site, "form_id": "hero"}, headers={"x-forwarded-for": ip}, follow_redirects=False)


# ── flag off or unsafe = today's behaviour ──
def test_flag_off_behaves_exactly_as_before(app_env, monkeypatch):
    idx, _r, db_names = app_env
    monkeypatch.delenv("GUEST_REPORTS_ENABLED", raising=False)
    monkeypatch.setattr(gr, "default_store", lambda: (_ for _ in ()).throw(AssertionError("store touched with the flag off")))
    import report_job
    monkeypatch.setattr(report_job, "start", lambda *a, **k: (_ for _ in ()).throw(AssertionError("job started with the flag off")))
    c = _client(idx)
    r = _post(c)
    assert r.status_code == 303 and r.headers["location"] == "/leads/profile" and c.cookies
    assert [n for n, m in db_names.items() if m.mock_calls] == []


def test_flag_on_without_a_salt_is_a_visible_error_not_a_silent_fallback(app_env, monkeypatch, caplog):
    idx, _r, _d = app_env
    monkeypatch.setenv("GUEST_REPORTS_ENABLED", "true")
    monkeypatch.delenv("GUEST_REPORT_IP_SALT", raising=False)
    gr._logged.clear()
    monkeypatch.setattr(gr, "default_store", lambda: (_ for _ in ()).throw(AssertionError("store touched without a salt")))
    c = _client(idx)
    with caplog.at_level("ERROR", logger="flintel"):
        r = _post(c)
    assert r.status_code == 503 and "location" not in r.headers and "GUEST_REPORT_IP_SALT" in caplog.text     # (was: silent 303 to /leads/profile)
    assert "GUEST_REPORT_IP_SALT" not in r.text and "salt" not in r.text.lower()                              # the visitor is told nothing internal
    assert "pending_website" not in str(c.cookies)


def test_flag_on_but_indexes_missing_is_a_recoverable_error_not_the_old_flow(guest_env, monkeypatch):
    idx, store, started, *_ = guest_env
    monkeypatch.setattr(gr, "default_store", lambda: None)
    r = _post(_client(idx))
    assert r.status_code == 503 and r.headers["retry-after"] == "30" and started == [] and store.reports.docs == []     # (was: silent 303)


def test_an_unexpected_error_while_creating_is_a_recoverable_error_not_the_old_flow(guest_env, monkeypatch):
    idx, store, started, *_ = guest_env
    monkeypatch.setattr(store, "create", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("mongo down")))
    r = _post(_client(idx))
    assert r.status_code == 503 and started == [] and "mongo down" not in r.text                                     # (was: silent 303)


# ── the new path ──
def test_flag_on_creates_a_report_starts_the_job_and_redirects_to_it(guest_env):
    idx, store, started, events, _d = guest_env
    c = _client(idx)
    r = _post(c, "https://www.Acme.com/shop?x=1")
    rid = r.headers["location"].rsplit("/", 1)[-1]
    assert r.status_code == 303 and r.headers["location"] == f"/report/{rid}" and gr.valid_report_id(rid)
    assert started == [rid]
    doc = store.get(rid)
    assert doc["status"] == "queued" and doc["kind"] == "url" and doc["domain"] == "acme.com" and doc["claimed_by"] is None
    assert doc["guest_key"] and len(doc["guest_key"]) == 32
    assert "fl_gid" in c.cookies                                                   # the guest id the report is bound to
    assert [e["event"] for e in events.docs] == ["url_submitted"]


def test_nothing_is_fetched_on_the_request_thread(guest_env):
    idx, *_ = guest_env
    assert _post(_client(idx)).status_code == 303          # guest_env patched sockets and analyze_website to raise


def test_an_invalid_address_is_still_a_422_and_creates_nothing(guest_env):
    idx, store, started, *_ = guest_env
    r = _post(_client(idx), "not a url ::")
    assert r.status_code == 422 and 'role="alert"' in r.text and store.reports.docs == [] and started == []


def test_no_raw_ip_is_stored_anywhere_or_logged(guest_env, caplog):
    idx, store, started, events, _d = guest_env
    with caplog.at_level("DEBUG"):
        _post(_client(idx), ip=IP)
    for coll in (store.reports, store.counters, events):
        assert IP not in repr(coll.docs)
    assert IP not in caplog.text
    assert any(d["slot"].startswith("ip:") and len(d["key"]) == 32 for d in store.counters.docs)


def test_funnel_rows_carry_no_personal_data(guest_env):
    idx, store, started, events, _d = guest_env
    _post(_client(idx))
    assert set(events.docs[0]) == {"_id", "event", "report_id", "guest_hash", "ts", "delete_at"}
    assert events.docs[0]["delete_at"] - events.docs[0]["ts"] == timedelta(days=90) and len(events.docs[0]["guest_hash"]) == 32


def test_funnel_failures_never_break_the_request(guest_env, monkeypatch):
    idx, store, started, *_ = guest_env
    monkeypatch.setattr(funnel, "_default_collection", lambda: (_ for _ in ()).throw(RuntimeError("funnel store down")))
    r = _post(_client(idx))
    assert r.status_code == 303 and r.headers["location"].startswith("/report/") and len(started) == 1


# ── limits ──
def test_the_fourth_report_from_one_guest_cookie_is_refused_with_a_clear_message(guest_env):
    idx, store, started, *_ = guest_env
    c = _client(idx)
    for i in range(3):
        assert _post(c, f"site{i}.com").status_code == 303
    r = _post(c, "site9.com")
    assert r.status_code == 429 and "limit of free reports" in r.text and r.headers["cache-control"].startswith("no-store")
    assert len(started) == 3 and len(store.reports.docs) == 3


def test_the_eleventh_report_from_one_ip_is_refused(guest_env):
    idx, store, started, *_ = guest_env
    for i in range(10):
        assert _post(_client(idx), f"s{i}.com").status_code == 303        # a new client = a new guest cookie, same IP
    r = _post(_client(idx), "s99.com")
    assert r.status_code == 429 and "Too many reports" in r.text and len(started) == 10


def test_the_global_cap_refuses_with_a_clear_message(guest_env, monkeypatch):
    idx, store, started, *_ = guest_env
    monkeypatch.setenv("GUEST_REPORT_GLOBAL_DAILY_CAP", "2")
    assert _post(_client(idx), "a.com", ip="198.51.100.1").status_code == 303 and _post(_client(idx), "b.com", ip="198.51.100.2").status_code == 303
    r = _post(_client(idx), "c.com", ip="198.51.100.3")
    assert r.status_code == 429 and "at capacity" in r.text and len(started) == 2


# ── per-domain cache ──
def test_a_finished_report_for_the_same_domain_is_copied_not_rerun(guest_env):
    idx, store, started, events, _d = guest_env
    now = datetime.now(timezone.utc)
    src = store.create("someone-else", "url", domain="acme.com", now=now - timedelta(hours=2))
    store.reports.update_one({"report_id": src["report_id"]}, {"$set": {"status": "done", "finished_at": now - timedelta(hours=1), "leads": [{"url": "u"}],
                                                                        "counts": {"qualified": 1}, "ai": {"profile": {}}, "ai_mode": "ai"}})
    r = _post(_client(idx), "acme.com")
    new_id = r.headers["location"].rsplit("/", 1)[-1]
    assert r.status_code == 303 and new_id != src["report_id"] and started == []              # no job
    clone = store.get(new_id)
    assert clone["status"] == "done" and clone["cache_hit"] and clone["leads"] == [{"url": "u"}] and clone["guest_key"] != "someone-else"
    assert not any(d["key"] == "global" for d in store.counters.docs)                         # a copy does not use the global cap
    assert [e["event"] for e in events.docs] == ["url_submitted", "report_started", "report_finished"]


# ── GET /report/{id}/status ──
def _status(c, rid):
    return c.get(f"/report/{rid}/status")


def test_status_unknown_malformed_and_no_listing(guest_env):
    idx, *_ = guest_env
    c = _client(idx)
    for rid in (gr.new_report_id(), "short", "a" * 40):
        r = _status(c, rid)
        assert r.status_code == 404 and r.json() == {"state": "not_found"}
    assert _status(c, "..%2F..%2Fetc").status_code == 404
    assert c.get("/report").status_code == 404 and c.get("/report/").status_code == 404
    paths = {getattr(rt, "path", "") for rt in idx.app.routes if getattr(rt, "path", "").startswith("/report")}
    assert paths == {"/report/{report_id}", "/report/{report_id}/status", "/report/{report_id}/signup-click", "/report/{report_id}/bind",
                     "/report/{report_id}/continue/google", "/report/{report_id}/claim"}                    # every route takes ONE id: nothing lists or enumerates reports


def test_status_progress_noindex_and_no_cache(guest_env):
    idx, store, *_ = guest_env
    rid = store.create("g", "url", domain="acme.com")["report_id"]
    store.acquire(rid, "w", datetime.now(timezone.utc))
    store.set_stage(rid, "w", "reading_site", "done")
    store.set_stage(rid, "w", "understanding", "running")
    r = _status(_client(idx), rid)
    body = r.json()
    assert r.status_code == 200 and body["state"] == "running" and [s["state"] for s in body["stages"]] == ["done", "running", "pending", "pending"]
    assert [s["label"] for s in body["stages"]] == ["Reading your site", "Understanding your business", "Searching", "Ranking what we found"]
    assert r.headers["x-robots-tag"] == "noindex, nofollow" and r.headers["cache-control"].startswith("no-store")
    assert "set-cookie" not in r.headers or "fl_gid" not in r.headers.get("set-cookie", "")


def test_a_guest_never_receives_locked_data_in_the_status_json(guest_env):
    idx, store, *_ = guest_env
    d = store.create("owner-guest", "url", domain="acme.com")
    secret_url, secret_quote = "https://reddit.example/r/x/SECRET-LEAD-URL", "SECRET exact quote text"
    store.reports.update_one({"report_id": d["report_id"]}, {"$set": {"status": "done", "ai_mode": "ai", "cache_hit": False, "counts": {"qualified": 5},
        "leads": [{"url": secret_url, "evidence": {"quote": secret_quote}, "suggested_opener": "SECRET outreach draft", "author": "SECRET-author"}],
        "ai": {"profile": {"sells": "SECRET profile text"}}}})
    r = _status(_client(idx), d["report_id"])           # a DIFFERENT browser: no cookie, another guest
    text = r.text
    assert r.status_code == 200 and r.json() == {"state": "done", "stages": r.json()["stages"], "qualified_count": 5, "enough_leads": True,
                                                  "understanding": "ai", "cached": False}
    for secret in ("SECRET", "reddit.example", "owner-guest", "http", "\"leads\"", "opener", "quote"):
        assert secret not in text


def test_status_failed_expired_and_stale_jobs(guest_env):
    idx, store, *_ = guest_env
    c = _client(idx)
    now = datetime.now(timezone.utc)
    failed = store.create("g", "url", domain="a.com")["report_id"]
    store.fail(failed, None, "site_unreadable")
    b = _status(c, failed).json()
    assert b["state"] == "failed" and "could not read that website" in b["message"] and "site_unreadable" not in json.dumps(b)
    other = store.create("g", "url", domain="b.com")["report_id"]
    store.fail(other, None, "internal_error: Traceback secret")
    assert _status(c, other).json()["message"] == "Something went wrong while building this report. Please try again."
    expired = store.create("g", "url", domain="c.com", now=now - timedelta(days=8))["report_id"]
    assert _status(c, expired).json() == {"state": "expired", "stages": []}
    stale = store.create("g", "url", domain="d.com")["report_id"]
    store.acquire(stale, "w", now - timedelta(seconds=300))
    assert _status(c, stale).json()["state"] == "failed"                                      # detected on read: the lease lapsed
    never = store.create("g", "url", domain="e.com", now=now - timedelta(seconds=300))["report_id"]
    assert _status(c, never).json()["state"] == "failed"


def test_status_with_no_store_or_a_broken_store(guest_env, monkeypatch):
    idx, store, *_ = guest_env
    c = _client(idx)
    rid = gr.new_report_id()
    monkeypatch.setattr(gr, "default_store", lambda: None)
    assert _status(c, rid).status_code == 503 and _status(c, rid).json() == {"state": "unavailable"}      # (was 404: an unavailable store is not "not found")
    monkeypatch.setattr(gr, "default_store", lambda: store)
    monkeypatch.setattr(store, "get", lambda r: (_ for _ in ()).throw(RuntimeError("down")))
    assert _status(c, rid).status_code == 503
