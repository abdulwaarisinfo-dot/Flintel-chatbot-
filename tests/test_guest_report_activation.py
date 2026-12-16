"""tests/test_guest_report_activation.py - when are guest reports on, what happens when they are on but cannot run, and does the whole path
(submit -> queued -> worker -> status -> page) actually work. Fakes for Mongo, a mocked model/connectors, no network.
Rules under test: OFF (flag not true) = the old /leads/profile flow, on purpose; ON = always a report, a 422/429, or a recoverable 503 - never a silent
fallback to the old flow; no secret, raw IP, stack trace or setting name reaches a visitor."""
import logging
import sys
import threading
import re
import time
from datetime import datetime, timedelta, timezone

import pytest

import funnel
import guest_report as gr
import report_job as rj
from tests.guest_report_fakes import FakeCollection
from tests.test_guest_report_routes import IP, SALT, _post, _status, guest_env  # noqa: F401  (fixture + helpers)
from tests.test_seo_basics import _client, app_env  # noqa: F401
from tests.test_report_job import AI, NOW, _Conn, lead

_REAL_START = rj.start          # the real starter, captured before any fixture replaces it
SECRET_URI = "mongodb+srv://dbuser:SuperSecretPw@cluster0.example.mongodb.net/flintel_bot"


# ───────────── readiness ─────────────
@pytest.mark.parametrize("env,expected", [
    ({}, ("disabled", "flag_off")), ({"GUEST_REPORTS_ENABLED": "false"}, ("disabled", "flag_off")), ({"GUEST_REPORTS_ENABLED": "0"}, ("disabled", "flag_off")),
    ({"GUEST_REPORTS_ENABLED": "true"}, ("misconfigured", "salt_missing")),
    ({"GUEST_REPORTS_ENABLED": "true", "GUEST_REPORT_IP_SALT": "short"}, ("misconfigured", "salt_too_short")),
    ({"GUEST_REPORTS_ENABLED": "true", "GUEST_REPORT_IP_SALT": "x" * 16}, ("enabled", "ok")),
    ({"GUEST_REPORTS_ENABLED": "yes", "GUEST_REPORT_IP_SALT": " " + "x" * 20 + " "}, ("enabled", "ok")),
    ({"GUEST_REPORT_IP_SALT": "x" * 20}, ("disabled", "flag_off")),                       # a salt without the switch does nothing
])
def test_readiness_table(monkeypatch, env, expected):
    for k in ("GUEST_REPORTS_ENABLED", "GUEST_REPORT_IP_SALT"):
        monkeypatch.delenv(k, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    gr._logged.clear()
    assert gr.readiness() == expected and gr.active() is (expected[0] == "enabled")


def test_the_misconfiguration_is_logged_at_error_once_with_the_variable_name_and_never_the_value(monkeypatch, caplog):
    monkeypatch.setenv("GUEST_REPORTS_ENABLED", "true")
    monkeypatch.setenv("GUEST_REPORT_IP_SALT", "tooshort")
    gr._logged.clear()
    with caplog.at_level("ERROR", logger="flintel"):
        gr.readiness(); gr.readiness(); gr.readiness()
    errs = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errs) == 1 and "GUEST_REPORT_IP_SALT" in errs[0].getMessage() and "tooshort" not in caplog.text


# ───────────── off on purpose vs on-but-broken ─────────────
def test_off_is_the_intended_old_flow(app_env, monkeypatch):
    idx, _r, _d = app_env
    monkeypatch.delenv("GUEST_REPORTS_ENABLED", raising=False)
    monkeypatch.setattr(gr, "default_store", lambda: (_ for _ in ()).throw(AssertionError("store touched while off")))
    r = _post(_client(idx))
    assert r.status_code == 303 and r.headers["location"] == "/leads/profile"


@pytest.mark.parametrize("salt", [None, "short"])
def test_missing_or_short_salt_is_a_clear_503_with_nothing_started(guest_env, monkeypatch, caplog, salt):
    idx, store, started, *_ = guest_env
    (monkeypatch.delenv("GUEST_REPORT_IP_SALT", raising=False) if salt is None else monkeypatch.setenv("GUEST_REPORT_IP_SALT", salt))
    gr._logged.clear()
    with caplog.at_level("ERROR", logger="flintel"):
        r = _post(_client(idx))
    assert r.status_code == 503 and "location" not in r.headers and started == [] and store.reports.docs == []
    assert "start your report right now" in r.text and 'role="alert"' in r.text and 'value="acme.com"' in r.text       # recoverable: the form keeps the address
    assert "configuration error (salt_" in caplog.text
    for secret in ("SALT", "salt", "Traceback", IP):
        assert secret not in r.text


def _real_store_path(monkeypatch, db3):
    """Exercise the REAL guest_report.default_store() against `db3` (what database.db3 would be)."""
    gr.reset_default_store_for_tests()
    monkeypatch.setattr(sys.modules["database"], "db3", db3, raising=False)
    monkeypatch.undo if False else None


class _Db:
    def __init__(self, reports, counters):
        self.m = {gr.REPORTS_COLLECTION: reports, gr.COUNTERS_COLLECTION: counters}

    def __getitem__(self, k):
        return self.m[k]


class _BadDb:
    def __getitem__(self, k):
        raise RuntimeError(f"cannot connect to {SECRET_URI}")


def test_index_initialisation_failure_is_logged_precisely_and_shown_as_a_recoverable_503(app_env, monkeypatch, caplog):
    idx, _r, _d = app_env
    monkeypatch.setenv("GUEST_REPORTS_ENABLED", "true")
    monkeypatch.setenv("GUEST_REPORT_IP_SALT", SALT)
    gr._logged.clear()
    class Boom(FakeCollection):
        def create_index(self, *a, **k):
            raise RuntimeError(f"not authorized on flintel_bot to execute command createIndexes, uri {SECRET_URI}")
    _real_store_path(monkeypatch, _Db(Boom(), FakeCollection()))
    import report_job
    monkeypatch.setattr(report_job, "start", lambda *a, **k: (_ for _ in ()).throw(AssertionError("job started")))
    with caplog.at_level("ERROR", logger="flintel"):
        r = _post(_client(idx))
    assert r.status_code == 503 and "location" not in r.headers
    assert "report_id unique" in caplog.text and "RuntimeError" in caplog.text and "createIndexes" in caplog.text and gr.store_error["stage"] == "indexes"
    assert "SuperSecretPw" not in caplog.text and "SuperSecretPw" not in r.text and "<redacted>" in caplog.text           # credentials never reach a log
    assert "createIndexes" not in r.text and "flintel_bot" not in r.text


def test_database_unreachable_is_a_recoverable_503_and_scrubbed(app_env, monkeypatch, caplog):
    idx, _r, _d = app_env
    monkeypatch.setenv("GUEST_REPORTS_ENABLED", "true")
    monkeypatch.setenv("GUEST_REPORT_IP_SALT", SALT)
    gr._logged.clear()
    _real_store_path(monkeypatch, _BadDb())
    with caplog.at_level("ERROR", logger="flintel"):
        r = _post(_client(idx))
    assert r.status_code == 503 and "stage=database" in caplog.text and "SuperSecretPw" not in caplog.text + r.text


def test_after_the_database_recovers_the_next_request_after_the_retry_gate_works(app_env, monkeypatch):
    idx, _r, _d = app_env
    monkeypatch.setenv("GUEST_REPORTS_ENABLED", "true")
    monkeypatch.setenv("GUEST_REPORT_IP_SALT", SALT)
    import report_job
    monkeypatch.setattr(report_job, "start", lambda *a, **k: None)
    gr.reset_default_store_for_tests()
    monkeypatch.setattr(sys.modules["database"], "db3", _BadDb(), raising=False)
    c = _client(idx)
    assert _post(c).status_code == 503
    monkeypatch.setattr(sys.modules["database"], "db3", _Db(FakeCollection(), FakeCollection()), raising=False)
    assert _post(c).status_code == 503                                   # inside the 60 s gate: not hammering a broken database
    monkeypatch.setattr(gr, "_store_failed_at", 1.0)                     # the gate has passed
    r = _post(c)
    assert r.status_code == 303 and r.headers["location"].startswith("/report/")


def test_report_creation_error_is_a_503_and_its_own_log_line(guest_env, monkeypatch, caplog):
    idx, store, started, *_ = guest_env
    monkeypatch.setattr(store, "create", lambda *a, **k: (_ for _ in ()).throw(RuntimeError(f"insert failed {SECRET_URI}")))
    with caplog.at_level("ERROR", logger="flintel"):
        r = _post(_client(idx))
    assert r.status_code == 503 and "guest report creation failed (RuntimeError)" in caplog.text and "SuperSecretPw" not in caplog.text + r.text
    assert "configuration error" not in caplog.text and started == []


def test_a_database_error_before_creation_is_distinguished_in_the_log(guest_env, monkeypatch, caplog):
    idx, store, started, *_ = guest_env
    monkeypatch.setattr(store, "claim_limits", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("counter write failed")))
    with caplog.at_level("ERROR", logger="flintel"):
        r = _post(_client(idx))
    assert r.status_code == 503 and "database error before creation" in caplog.text and started == []


def test_a_job_that_cannot_start_marks_the_report_failed_and_shows_a_503(guest_env, monkeypatch, caplog):
    idx, store, started, *_ = guest_env
    import report_job
    monkeypatch.setattr(report_job, "start", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("can't start new thread")))
    with caplog.at_level("ERROR", logger="flintel"):
        r = _post(_client(idx))
    assert r.status_code == 503 and "could not be started" in caplog.text
    (doc,) = store.reports.docs
    assert doc["status"] == "failed" and doc["error"] == "never_started"


# ───────────── the user-visible outcomes while ON ─────────────
def test_valid_url_redirects_to_the_report_and_never_to_leads_profile(guest_env):
    idx, store, started, *_ = guest_env
    r = _post(_client(idx), "acme.com")
    assert r.status_code == 303 and r.headers["location"].startswith("/report/") and "/leads/profile" not in r.headers["location"] and len(started) == 1


@pytest.mark.parametrize("bad", ["", "not a url ::", "ftp://x.example", "http://", "localhost"])
def test_invalid_url_is_a_422_with_an_inline_error_and_creates_nothing(guest_env, bad):
    idx, store, started, *_ = guest_env
    r = _post(_client(idx), bad)
    assert r.status_code == 422 and 'role="alert"' in r.text and "valid website address" in r.text and store.reports.docs == [] and started == []


def test_rate_limit_is_a_429_with_the_right_message(guest_env, monkeypatch):
    idx, store, started, *_ = guest_env
    monkeypatch.setenv("GUEST_REPORT_GUEST_DAILY_LIMIT", "1")
    c = _client(idx)
    assert _post(c, "a.com").status_code == 303
    r = _post(c, "b.com")
    assert r.status_code == 429 and "limit of free reports" in r.text and 'role="alert"' in r.text
    assert len(started) == 1


def test_a_double_submit_reuses_the_in_flight_report_and_counts_once(guest_env, monkeypatch):
    idx, store, started, *_ = guest_env
    monkeypatch.setenv("GUEST_REPORT_GUEST_DAILY_LIMIT", "1")
    c = _client(idx)
    first = _post(c, "acme.com")
    second = _post(c, "https://www.acme.com/")
    assert first.status_code == second.status_code == 303 and first.headers["location"] == second.headers["location"]
    assert len(store.reports.docs) == 1 and len(started) == 1
    assert _post(c, "other.com").status_code == 429                         # the one allowed report was counted once, not twice


def test_a_different_guest_does_not_reuse_my_report(guest_env):
    idx, store, started, *_ = guest_env
    a, b = _client(idx), _client(idx)
    ra, rb = _post(a, "acme.com", ip="198.51.100.1"), _post(b, "acme.com", ip="198.51.100.2")
    assert ra.headers["location"] != rb.headers["location"] or len(store.reports.docs) == 2


# ───────────── the whole path: queued -> worker -> lease/heartbeat -> status -> page ─────────────
def _fake_deps(store, delay=0.0):
    def analyze(url):
        time.sleep(delay)
        return {"status": "analyzed", "facts": {"title": "Acme", "description": "We build Shopify stores"}}
    scan = {"leads": [lead(), lead("Relevant", url="https://www.reddit.com/r/x/comments/2/t/"), lead(url="https://www.reddit.com/r/x/comments/3/t/")],
            "counts": {"retrieved": 9}, "coverage": {"status": "complete", "sources": []}}
    return rj.Deps(store=store, analyze=analyze, build_ai=lambda facts=None, description=None: dict(AI), scan=lambda p, c, **kw: scan,
                   connectors=lambda: (["hackernews"], [_Conn()]), track=lambda *a, **k: None)


def test_end_to_end_submit_worker_polling_and_page(guest_env, monkeypatch):
    idx, store, started, events, _d = guest_env
    threads = []
    real_start = _REAL_START
    monkeypatch.setattr(rj, "start", lambda rid, deps=None: threads.append(real_start(rid, _fake_deps(store, delay=0.3))) or threads[-1])
    monkeypatch.setattr(rj, "HEARTBEAT_MIN_SECONDS", 0.05)
    c = _client(idx)
    r = _post(c)
    rid = r.headers["location"].rsplit("/", 1)[1]
    assert r.status_code == 303 and store.get(rid)["status"] in ("queued", "running")
    seen = set()
    deadline = time.time() + 10
    while time.time() < deadline:
        j = _status(c, rid).json()
        seen.add(j["state"])
        if j["state"] in ("done", "failed"):
            break
        time.sleep(0.05)
    threads[0].join(timeout=5)
    assert j["state"] == "done" and j["qualified_count"] == 3 and "running" in seen | {"queued"}
    doc = store.get(rid)
    assert doc["status"] == "done" and doc["lease_until"] is None and doc["lease_owner"] and doc["counts"]["qualified"] == 3
    page = c.get(f"/report/{rid}")
    assert page.status_code == 200 and "We found 3 leads for you" in page.text and "Here's what we understood about you" in page.text
    stored = sorted(l["url"] for l in doc["leads"] if l.get("url"))               # all 3 are free leads: exactly their stored urls are on the page
    shown = sorted(h for h in re.findall(r'href="(https?://[^"]+)"', page.text) if not h.startswith("https://fonts."))
    assert shown == stored and len(stored) == 3
    assert "reddit.com" not in _status(c, rid).text                              # the JSON never carries a source url


def test_the_worker_renews_its_lease_while_working(guest_env, monkeypatch):
    idx, store, *_ = guest_env
    monkeypatch.setattr(rj, "HEARTBEAT_MIN_SECONDS", 0.05)
    monkeypatch.setattr(gr, "lease_seconds", lambda: 0.3)      # the env floor is 10 s; a short lease makes the heartbeat interval 0.1 s
    rid = store.create("g", "url", domain="acme.com")["report_id"]
    renewals = []
    real = store.renew
    monkeypatch.setattr(store, "renew", lambda *a, **k: renewals.append(1) or real(*a, **k))
    t = _REAL_START(rid, _fake_deps(store, delay=0.5))
    t.join(timeout=10)
    assert len(renewals) >= 2 and store.get(rid)["status"] == "done"


def test_a_job_that_never_started_is_failed_by_the_next_poll(guest_env):
    idx, store, *_ = guest_env
    c = _client(idx)
    rid = store.create("g", "url", domain="acme.com", now=datetime.now(timezone.utc) - timedelta(seconds=gr.queue_seconds() + 60))["report_id"]
    j = _status(c, rid).json()
    assert j["state"] == "failed" and "message" in j and store.get(rid)["error"] == "never_started"
    assert "never_started" not in str(j)                                                              # the code is internal, the message is safe


def test_a_worker_that_died_is_failed_by_the_next_poll(guest_env):
    idx, store, *_ = guest_env
    c = _client(idx)
    rid = store.create("g", "url", domain="acme.com")["report_id"]
    assert store.acquire(rid, "w1", now=datetime.now(timezone.utc) - timedelta(seconds=gr.lease_seconds() + 60))
    j = _status(c, rid).json()
    assert j["state"] == "failed" and store.get(rid)["error"] == "worker_lost"


def test_two_workers_cannot_run_the_same_report(guest_env):
    idx, store, *_ = guest_env
    rid = store.create("g", "url", domain="acme.com")["report_id"]
    results = []
    ts = [threading.Thread(target=lambda: results.append(store.acquire(rid, f"w{i}"))) for i in range(6)]
    [t.start() for t in ts]; [t.join() for t in ts]
    assert results.count(True) == 1


# ───────────── the doctor tool ─────────────
def test_doctor_reports_each_state_without_secrets(monkeypatch):
    from tools import guest_report_doctor as doc
    monkeypatch.delenv("GUEST_REPORTS_ENABLED", raising=False)
    monkeypatch.delenv("GUEST_REPORT_IP_SALT", raising=False)
    gr._logged.clear()
    code, lines = doc.diagnose()
    assert code == 0 and "OFF on purpose" in "\n".join(lines)
    monkeypatch.setenv("GUEST_REPORTS_ENABLED", "true")
    code, lines = doc.diagnose()
    assert code == 1 and "NOT READY - configuration (salt_missing)" in "\n".join(lines)
    monkeypatch.setenv("GUEST_REPORT_IP_SALT", "this-is-a-long-secret-salt-value")
    monkeypatch.setattr(gr, "default_store", lambda: None)
    monkeypatch.setattr(gr, "store_error", {"stage": "indexes", "index": "reports: report_id unique", "type": "OperationFailure", "detail": "not authorized"}, raising=False)
    code, lines = doc.diagnose()
    out = "\n".join(lines)
    assert code == 1 and "NOT READY - storage" in out and "report_id unique" in out and "this-is-a-long-secret-salt-value" not in out
    monkeypatch.setattr(gr, "default_store", lambda: object())
    code, lines = doc.diagnose()
    assert code == 0 and "READY" in "\n".join(lines)


# ───────────── the old authenticated flow is untouched ─────────────
def test_the_legacy_profile_handoff_still_works_when_off(app_env, monkeypatch):
    idx, _r, _d = app_env
    monkeypatch.delenv("GUEST_REPORTS_ENABLED", raising=False)
    c = _client(idx)
    r = _post(c, "acme.com")
    assert r.status_code == 303 and r.headers["location"] == "/leads/profile" and c.cookies
