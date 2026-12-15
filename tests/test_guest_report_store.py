"""tests/test_guest_report_store.py - guest_report.py: settings, fail-closed activation, hashing (no raw IP), ids, indexes (TTL), daily limits,
per-domain cache, the job lease, stale detection, expiry. In-memory collections; no database, no network."""
from datetime import datetime, timedelta, timezone

import pytest

import guest_report as gr
from tests.guest_report_fakes import FakeCollection

NOW = datetime(2026, 12, 15, 10, 0, tzinfo=timezone.utc)
SALT = "a-test-salt-that-is-long-enough"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for n in ("GUEST_REPORTS_ENABLED", "GUEST_REPORT_IP_SALT", "GUEST_REPORT_GUEST_DAILY_LIMIT", "GUEST_REPORT_IP_DAILY_LIMIT",
              "GUEST_REPORT_GLOBAL_DAILY_CAP", "GUEST_REPORT_VALID_DAYS", "GUEST_REPORT_RETENTION_DAYS", "GUEST_REPORT_CACHE_HOURS"):
        monkeypatch.delenv(n, raising=False)
    gr._logged.clear()
    gr.reset_default_store_for_tests()


def _store():
    s = gr.GuestReportStore(FakeCollection(), FakeCollection())
    assert s.ensure_indexes()
    return s


# ── activation: off by default, fail closed ──
def test_off_by_default_and_when_on_without_a_salt_it_fails_closed_and_says_why(monkeypatch, caplog):
    assert gr.active() is False
    monkeypatch.setenv("GUEST_REPORTS_ENABLED", "true")
    with caplog.at_level("WARNING", logger="flintel"):
        assert gr.active() is False
    assert "GUEST_REPORT_IP_SALT" in caplog.text
    monkeypatch.setenv("GUEST_REPORT_IP_SALT", "short")
    assert gr.active() is False
    monkeypatch.setenv("GUEST_REPORT_IP_SALT", SALT)
    assert gr.active() is True


def test_defaults_match_the_brief(monkeypatch):
    assert (gr.guest_daily_limit(), gr.ip_daily_limit(), gr.global_daily_cap(), gr.valid_days(), gr.retention_days(), gr.cache_hours(), gr.free_leads()) \
        == (3, 10, 100, 7, 30, 24, 3)
    monkeypatch.setenv("GUEST_REPORT_VALID_DAYS", "40")
    assert gr.retention_days() == 40                       # retention can never be shorter than validity


# ── hashing and ids ──
def test_ip_hash_is_salted_deterministic_and_does_not_contain_the_ip(monkeypatch):
    monkeypatch.setenv("GUEST_REPORT_IP_SALT", SALT)
    h = gr.hash_value("ip", "203.0.113.9")
    assert h == gr.hash_value("ip", "203.0.113.9") and len(h) == 32 and "203" not in h and "113" not in h
    assert gr.hash_value("ip", "203.0.113.10") != h and gr.hash_value("guest", "203.0.113.9") != h
    monkeypatch.setenv("GUEST_REPORT_IP_SALT", SALT + "x")
    assert gr.hash_value("ip", "203.0.113.9") != h


def test_report_ids_are_unguessable_and_validated():
    ids = {gr.new_report_id() for _ in range(500)}
    assert len(ids) == 500 and all(gr.valid_report_id(i) for i in ids)
    assert len(next(iter(ids))) == 32                      # 24 random bytes = 192 bits >= 128
    for bad in ("", "short", "x" * 33, "../etc/passwd" + "a" * 20, None, 5, "a" * 31 + "!"):
        assert not gr.valid_report_id(bad)


def test_domain_of_keeps_only_the_host():
    assert gr.domain_of("https://www.Acme.com/shop?x=1#y") == "acme.com"
    assert gr.domain_of("https://user:pw@acme.io:8443/p") == "acme.io"
    assert gr.domain_of("not a url") is None and gr.domain_of(None) is None


# ── indexes (TTL) ──
def test_ttl_and_unique_indexes_are_created():
    s = _store()
    kinds = {(tuple(i["keys"]), i["unique"], i["ttl"]) for i in s.reports.indexes}
    assert (("report_id",), True, None) in kinds and (("delete_at",), False, 0) in kinds
    assert any(i["keys"] == ["key", "slot"] and i["unique"] for i in s.counters.indexes) and any(i["keys"] == ["delete_at"] and i["ttl"] == 0 for i in s.counters.indexes)
    assert s.ready


def test_a_failed_index_build_means_not_ready_and_the_default_store_refuses(monkeypatch, caplog):
    bad = gr.GuestReportStore(FakeCollection(fail_index=True), FakeCollection())
    with caplog.at_level("WARNING", logger="flintel"):
        assert bad.ensure_indexes() is False and bad.ready is False
    assert "stay disabled" in caplog.text
    import sys, types
    db = types.SimpleNamespace(db3={gr.REPORTS_COLLECTION: FakeCollection(fail_index=True), gr.COUNTERS_COLLECTION: FakeCollection()})
    monkeypatch.setitem(sys.modules, "database", db)
    assert gr.default_store() is None


# ── retention and what is stored ──
def test_a_report_expires_after_validity_and_is_deleted_after_retention_and_stores_no_html_or_ip():
    s = _store()
    d = s.create("g" * 32, "url", domain="acme.com", now=NOW)
    assert d["expires_at"] - NOW == timedelta(days=7) and d["delete_at"] - NOW == timedelta(days=30)
    assert not gr.is_expired(d, NOW + timedelta(days=6, hours=23)) and gr.is_expired(d, NOW + timedelta(days=7))
    assert set(d) == {"report_id", "guest_key", "kind", "domain", "description", "status", "stages", "error", "ai", "ai_mode", "leads", "counts", "usage",
                      "cache_hit", "claimed_by", "lease_owner", "lease_until", "created_at", "started_at", "finished_at", "expires_at", "delete_at"}
    assert not any(k in d for k in ("html", "ip", "text_excerpt", "facts", "website"))
    assert d["claimed_by"] is None and d["status"] == "queued"


# ── limits ──
def test_the_guest_limit_is_3_a_day_and_resets_the_next_day():
    s = _store()
    for _ in range(3):
        assert s.claim_limits("guest-1", "ip-a", NOW) == (True, None)
    assert s.claim_limits("guest-1", "ip-a", NOW) == (False, "guest_limit")
    assert s.claim_limits("guest-2", "ip-a", NOW) == (True, None)                        # another guest, same IP
    assert s.claim_limits("guest-1", "ip-a", NOW + timedelta(days=1)) == (True, None)


def test_the_ip_limit_is_10_a_day(monkeypatch):
    s = _store()
    for i in range(10):
        assert s.claim_limits(f"g{i}", "ip-x", NOW)[0]
    assert s.claim_limits("g-new", "ip-x", NOW) == (False, "ip_limit")


def test_the_global_cap_is_100_by_default_and_configurable(monkeypatch):
    monkeypatch.setenv("GUEST_REPORT_GLOBAL_DAILY_CAP", "5")
    s = _store()
    for i in range(5):
        assert s.claim_limits(f"g{i}", f"ip{i}", NOW)[0]
    assert s.claim_limits("g9", "ip9", NOW) == (False, "global_limit")
    assert s.claim_limits("g9", "ip9", NOW, count_global=False) == (True, None)            # a cached copy costs nothing
    assert gr.global_daily_cap() == 5
    monkeypatch.delenv("GUEST_REPORT_GLOBAL_DAILY_CAP")
    assert gr.global_daily_cap() == 100


def test_a_refused_report_hands_back_the_counters_it_already_took(monkeypatch):
    monkeypatch.setenv("GUEST_REPORT_GLOBAL_DAILY_CAP", "1")
    s = _store()
    assert s.claim_limits("g1", "ip1", NOW)[0]
    for _ in range(5):                                                    # g2 is refused by the global cap again and again ...
        assert s.claim_limits("g2", "ip2", NOW) == (False, "global_limit")
    # ... and none of those refusals used up g2's own daily allowance: with the global cap lifted it still gets all 3
    monkeypatch.setenv("GUEST_REPORT_GLOBAL_DAILY_CAP", "100")
    assert [s.claim_limits("g2", "ip2", NOW)[0] for _ in range(4)] == [True, True, True, False]


def test_counters_hold_only_hashes_and_expire_in_three_days(monkeypatch):
    monkeypatch.setenv("GUEST_REPORT_IP_SALT", SALT)
    s = _store()
    s.claim_limits("guest-raw-id", gr.hash_value("ip", "198.51.100.7"), NOW)
    dump = repr(s.counters.docs)
    assert "198.51.100.7" not in dump and "guest-raw-id" not in dump
    assert all(d["delete_at"] - NOW == timedelta(days=3) for d in s.counters.docs)


# ── per-domain cache ──
def _done(s, domain, finished, guest="g1"):
    d = s.create(guest, "url", domain=domain, now=finished - timedelta(minutes=2))
    s.reports.update_one({"report_id": d["report_id"]}, {"$set": {"status": "done", "finished_at": finished, "leads": [{"url": "https://x.example/1", "evidence": {"quote": "q"}}],
                                                                    "counts": {"qualified": 1}, "ai": {"profile": {"sells": "x" * 12}}, "ai_mode": "ai"}})
    return d["report_id"]


def test_find_cached_within_24h_only_and_clone_is_a_deep_independent_copy():
    s = _store()
    rid = _done(s, "acme.com", NOW - timedelta(hours=3))
    src = s.find_cached("acme.com", NOW)
    assert src and src["report_id"] == rid and s.find_cached("other.com", NOW) is None
    assert s.find_cached("acme.com", NOW + timedelta(hours=30)) is None
    clone = s.clone(src, "guest-2", NOW)
    assert clone["report_id"] != rid and clone["guest_key"] == "guest-2" and clone["cache_hit"] and clone["status"] == "done"
    assert clone["leads"] == src["leads"] and clone["leads"] is not src["leads"] and clone["ai"] is not src["ai"]
    stored_clone = s.get(clone["report_id"])
    stored_clone["leads"][0]["url"] = "changed"
    assert s.get(rid)["leads"][0]["url"] == "https://x.example/1"                         # the source row is untouched
    assert clone["finished_at"] == src["finished_at"]                                     # a copy does not extend the cache window


def test_cache_can_be_switched_off_and_ignores_failed_or_expired_reports(monkeypatch):
    s = _store()
    rid = _done(s, "acme.com", NOW - timedelta(hours=1))
    s.reports.update_one({"report_id": rid}, {"$set": {"expires_at": NOW - timedelta(minutes=1)}})
    assert s.find_cached("acme.com", NOW) is None
    rid2 = _done(s, "b.com", NOW - timedelta(hours=1))
    s.reports.update_one({"report_id": rid2}, {"$set": {"status": "failed"}})
    assert s.find_cached("b.com", NOW) is None
    _done(s, "c.com", NOW - timedelta(hours=1))
    monkeypatch.setenv("GUEST_REPORT_CACHE_HOURS", "0")
    assert s.find_cached("c.com", NOW) is None


# ── the lease ──
def test_only_one_worker_can_acquire_a_queued_report():
    s = _store()
    d = s.create("g", "url", domain="a.com", now=NOW)
    assert s.acquire(d["report_id"], "w1", NOW) is True and s.acquire(d["report_id"], "w2", NOW) is False
    assert s.get(d["report_id"])["status"] == "running"


def test_the_heartbeat_renews_only_for_the_lease_holder_and_finish_needs_the_lease():
    s = _store()
    rid = s.create("g", "url", domain="a.com", now=NOW)["report_id"]
    s.acquire(rid, "w1", NOW)
    assert s.renew(rid, "w1", NOW + timedelta(seconds=30)) and not s.renew(rid, "w2", NOW)
    assert s.finish(rid, "w2", {"counts": {}}, NOW) is False and s.finish(rid, "w1", {"counts": {"qualified": 2}}, NOW)
    assert s.get(rid)["status"] == "done" and s.get(rid)["counts"] == {"qualified": 2}


def test_a_killed_job_is_detected_when_its_lease_lapses_and_cannot_overwrite_the_failure():
    s = _store()
    rid = s.create("g", "url", domain="a.com", now=NOW)["report_id"]
    s.acquire(rid, "w1", NOW)
    assert s.mark_stale(rid, NOW + timedelta(seconds=30)) is False                         # lease (60 s) still valid
    assert s.mark_stale(rid, NOW + timedelta(seconds=61)) is True
    doc = s.get(rid)
    assert doc["status"] == "failed" and doc["error"] == "worker_lost"
    assert s.finish(rid, "w1", {"counts": {"qualified": 9}}, NOW + timedelta(seconds=70)) is False        # the zombie job cannot revive it
    assert s.get(rid)["status"] == "failed"


def test_a_report_whose_job_never_started_is_failed_after_the_queue_timeout():
    s = _store()
    rid = s.create("g", "url", domain="a.com", now=NOW)["report_id"]
    assert s.mark_stale(rid, NOW + timedelta(seconds=60)) is False
    assert s.mark_stale(rid, NOW + timedelta(seconds=121)) is True and s.get(rid)["error"] == "never_started"


def test_stage_updates_need_the_lease_and_known_names():
    s = _store()
    rid = s.create("g", "url", domain="a.com", now=NOW)["report_id"]
    s.acquire(rid, "w1", NOW)
    assert s.set_stage(rid, "w1", "searching", "running", NOW) and s.get(rid)["stages"]["searching"]["state"] == "running"
    assert not s.set_stage(rid, "w2", "searching", "done", NOW) and not s.set_stage(rid, "w1", "bogus", "done", NOW) and not s.set_stage(rid, "w1", "searching", "bogus", NOW)


def test_get_rejects_malformed_ids_without_touching_the_store():
    s = _store()
    s.reports.find_one = lambda *a, **k: (_ for _ in ()).throw(AssertionError("queried"))
    assert s.get("../../x") is None and s.get({"$ne": 1}) is None
