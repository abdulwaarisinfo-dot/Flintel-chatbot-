"""tests/test_guest_rescan.py - the collector demand (GUEST_REPORT_ENQUEUE_COLLECTOR) and the bounded re-scans of a claimed report
(GUEST_REPORT_RESCAN_*). Real GuestReportStore over mongomock (real query semantics for the atomic claims), mocked model, scan, enqueue and
Google: no network, no real database. What these cannot show: that the external collector acts on the job, or how real scans behave on production data."""
import threading
from datetime import datetime, timedelta, timezone

import pytest

mongomock = pytest.importorskip("mongomock")
import guest_claim  # noqa: E402
import guest_monitor as gm  # noqa: E402
import guest_report as gr  # noqa: E402
import report_job as rj  # noqa: E402

T0 = datetime(2026, 12, 16, 10, 0, tzinfo=timezone.utc)
AIP = {"summary": "Booking software for tour operators.", "sells": "Online booking software for travel agencies", "ideal_customers": "tour operators",
       "problems_solved": "manual bookings", "geography": {"scope": "worldwide", "places": []}, "competitors": [], "product_terms": ["travel booking", "Tour Software"],
       "buyer_phrases": [f"looking for booking software number {i} for my agency" for i in range(18)] + ["Looking for booking software number 0 for my agency"]}


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("GUEST_REPORT_IP_SALT", "a-test-salt-that-is-long-enough")
    for k in ("GUEST_REPORT_ENQUEUE_COLLECTOR", "GUEST_REPORT_RESCAN_ENABLED", "GUEST_REPORT_RESCAN_MINUTES", "GUEST_REPORT_RESCAN_MAX_ACTIVE",
              "GUEST_REPORT_COLLECTOR_DAILY_CAP", "GUEST_REPORT_COLLECTOR_KEYWORDS_ORDER"):
        monkeypatch.delenv(k, raising=False)
    gr._logged.clear()


def mstore():
    c = mongomock.MongoClient().db
    s = gr.GuestReportStore(c.reports, c.counters)
    assert s.ensure_indexes()
    return s


def lead(i, label="Relevant", score=50, published="2026-12-10T10:00:00+00:00"):
    return {"platform": "reddit", "source_id": f"src{i}", "url": f"https://www.reddit.com/r/x/comments/{i}/t/", "author": "a", "title": f"t{i}", "text": "b",
            "label": label, "score": score, "published_at": published, "recency": "recent", "evidence": {"kind": "exact_quote", "quote": f"quote {i}"}}


def done_report(s, domain="acme.com", leads=(), kind="url", ai=AIP, mode="ai", now=T0):
    doc = s.create("g1", kind, domain if kind == "url" else None, None if kind == "url" else "We sell dog biscuits", now)
    s.reports.update_one({"report_id": doc["report_id"]}, {"$set": {"status": "done", "ai": {"profile": ai}, "ai_mode": mode, "leads": list(leads),
                         "counts": {"qualified": len(leads)}, "finished_at": now}})
    return doc["report_id"]


class _Conn:
    key, label = "reddit", "Reddit"


def boom(*a, **k):
    raise AssertionError("must not be called")


def deps(s, scan_leads=None, scan_exc=None, now=T0, **kw):
    def scan(profile, conns, **k):
        if scan_exc:
            raise scan_exc
        return {"leads": list(scan_leads or []), "counts": {"retrieved": 5}, "coverage": {"status": "complete", "sources": []}}
    base = dict(store=s, scan=scan, connectors=lambda: (["reddit"], [_Conn()]), build_ai=boom, google=boom, enqueue=boom, now=lambda: now, track=lambda *a, **k: None)
    base.update(kw)
    return rj.Deps(**base)


# ── config ──
def test_schedule_default_and_minimum_gap(monkeypatch):
    assert gm.schedule_minutes() == [15, 60, 360, 1440]
    for raw, want in (("5,12,15,20,40", [12, 40]), ("60,15", [60]), ("x,,y", [15, 60, 360, 1440]), ("", [15, 60, 360, 1440]), ("10,20,30", [10, 20, 30])):
        monkeypatch.setenv("GUEST_REPORT_RESCAN_MINUTES", raw)
        sched = gm.schedule_minutes()
        assert sched == want and all(b - a >= 10 for a, b in zip([0] + sched, sched))


def test_every_flag_is_off_by_default():
    assert not gm.collector_enabled() and not gm.rescan_enabled()


# ── collector demand ──
def test_flags_off_means_no_enqueue_and_no_new_fields_through_a_real_run(monkeypatch):
    s = mstore()
    rid = s.create("g1", "url", "acme.com", None, T0)["report_id"]
    built = {"mode": "ai", "label": None, "model": "m", "attempts": 1, "usage": {"input_tokens": 1, "output_tokens": 1}, "fallback_reason": None, "ai": dict(AIP)}
    d = deps(s, build_ai=lambda facts=None, description=None: built, analyze=lambda u: {"status": "analyzed", "facts": {"title": "T", "description": "x"}})
    assert rj.run(rid, d) is True
    doc = s.get(rid)
    assert doc["status"] == "done" and "collector" not in doc and "monitor" not in doc
    assert s.counters.count_documents({"key": {"$in": ["collector"]}}) == 0


def _enqueue_recorder():
    calls = []
    return calls, lambda topic, kws, platform: calls.append((topic, list(kws), platform))


def test_collector_enqueues_once_per_domain_terms_first_by_default_capped(monkeypatch):
    monkeypatch.setenv("GUEST_REPORT_ENQUEUE_COLLECTOR", "true")
    s = mstore()
    calls, enq = _enqueue_recorder()
    rid = done_report(s)
    info = gm.request_collection(s, s.get(rid), AIP, enq, T0)
    assert info["state"] == "queued" and len(calls) == 1
    topic, kws, platform = calls[0]
    assert topic == "guest:acme.com" and platform == "reddit" and len(kws) == 20
    assert kws[:2] == AIP["product_terms"] and kws[2] == AIP["buyer_phrases"][0] and len({k.lower() for k in kws}) == 20     # terms first (the default), de-duplicated case-insensitively
    assert s.get(rid)["collector"]["state"] == "queued" and s.get(rid)["collector"]["topic_key"] == "guest:acme.com"
    again = gm.request_collection(s, s.get(done_report(s)), AIP, enq, T0 + timedelta(hours=23))
    assert again["state"] == "recent" and len(calls) == 1                                       # never twice within 24 h


def test_collector_marker_expires_after_24_hours_by_its_ttl_field():
    s = mstore()
    gm_env = pytest.MonkeyPatch()
    gm_env.setenv("GUEST_REPORT_ENQUEUE_COLLECTOR", "true")
    try:
        calls, enq = _enqueue_recorder()
        gm.request_collection(s, s.get(done_report(s)), AIP, enq, T0)
        marker = s.counters.find_one({"slot": "domain"})
        assert marker["delete_at"].replace(tzinfo=timezone.utc) == T0 + timedelta(hours=24)
    finally:
        gm_env.undo()


def test_collector_global_daily_cap_and_give_back(monkeypatch):
    monkeypatch.setenv("GUEST_REPORT_ENQUEUE_COLLECTOR", "true")
    monkeypatch.setenv("GUEST_REPORT_COLLECTOR_DAILY_CAP", "2")
    s = mstore()
    calls, enq = _enqueue_recorder()
    states = [gm.request_collection(s, s.get(done_report(s, f"site{i}.com")), AIP, enq, T0)["state"] for i in range(4)]
    assert states == ["queued", "queued", "cap", "cap"] and len(calls) == 2
    # a repeat of a queued domain is "recent" and gives its cap claim back, so it does not use a slot
    assert gm.request_collection(s, s.get(done_report(s, "site0.com")), AIP, enq, T0)["state"] in ("recent", "cap")
    assert s.counters.find_one({"key": "collector"})["count"] == 2
    # the next day has a fresh cap
    assert gm.request_collection(s, s.get(done_report(s, "site9.com")), AIP, enq, T0 + timedelta(days=1))["state"] == "queued"


def test_collector_skips_when_not_applicable(monkeypatch):
    monkeypatch.setenv("GUEST_REPORT_ENQUEUE_COLLECTOR", "true")
    s = mstore()
    calls, enq = _enqueue_recorder()
    assert gm.request_collection(s, s.get(done_report(s, kind="description")), AIP, enq, T0)["state"] == "not_applicable"
    assert gm.request_collection(s, s.get(done_report(s)), {"summary": "x"}, enq, T0)["state"] == "no_keywords"
    assert gm.request_collection(s, {"report_id": "r", "kind": "url", "domain": "bad domain/../x"}, AIP, enq, T0)["state"] == "not_applicable"
    assert calls == []


def test_collector_failure_never_fails_the_report_and_a_retry_is_possible(monkeypatch):
    monkeypatch.setenv("GUEST_REPORT_ENQUEUE_COLLECTOR", "true")
    s = mstore()
    rid = s.create("g1", "url", "acme.com", None, T0)["report_id"]

    def bad(topic, kws, platform):
        raise RuntimeError("mongo down")
    built = {"mode": "ai", "label": None, "model": "m", "attempts": 1, "usage": {"input_tokens": 1, "output_tokens": 1}, "fallback_reason": None, "ai": dict(AIP)}
    d = deps(s, build_ai=lambda facts=None, description=None: built, enqueue=bad, analyze=lambda u: {"status": "analyzed", "facts": {"title": "T", "description": "x"}})
    assert rj.run(rid, d) is True
    doc = s.get(rid)
    assert doc["status"] == "done" and doc["collector"]["state"] == "failed"
    assert s.counters.count_documents({"slot": "domain"}) == 0                         # the domain marker is gone ...
    assert s.counters.find_one({"key": "collector"})["count"] == 0                      # ... and the daily slot was given back
    calls, ok = _enqueue_recorder()
    assert gm.request_collection(s, s.get(done_report(s)), AIP, ok, T0)["state"] == "queued" and len(calls) == 1      # so a retry now goes through
    assert gm.request_collection(s, s.get(done_report(s)), AIP, ok, T0)["state"] == "recent" and len(calls) == 1


def test_a_failed_enqueue_does_not_use_up_the_daily_cap(monkeypatch):
    monkeypatch.setenv("GUEST_REPORT_ENQUEUE_COLLECTOR", "true")
    monkeypatch.setenv("GUEST_REPORT_COLLECTOR_DAILY_CAP", "1")
    s = mstore()

    def bad(*a):
        raise RuntimeError("x")
    for i in range(3):
        assert gm.request_collection(s, s.get(done_report(s, f"s{i}.com")), AIP, bad, T0)["state"] == "failed"
    calls, ok = _enqueue_recorder()
    assert gm.request_collection(s, s.get(done_report(s, "s9.com")), AIP, ok, T0)["state"] == "queued"


def test_keyword_order_is_configurable_terms_first_by_default(monkeypatch):
    ai = {"product_terms": ["t1", "t2"], "buyer_phrases": ["p1", "p2", "T1"]}
    assert gm.keywords_order() == "terms_first" and gm.collector_keywords(ai) == ["t1", "t2", "p1", "p2"]
    monkeypatch.setenv("GUEST_REPORT_COLLECTOR_KEYWORDS_ORDER", "phrases_first")
    assert gm.collector_keywords(ai) == ["p1", "p2", "T1", "t2"]
    monkeypatch.setenv("GUEST_REPORT_COLLECTOR_KEYWORDS_ORDER", " Terms_First ")
    assert gm.collector_keywords(ai) == ["t1", "t2", "p1", "p2"]
    monkeypatch.setenv("GUEST_REPORT_COLLECTOR_KEYWORDS_ORDER", "nonsense")
    assert gm.keywords_order() == "terms_first"
    monkeypatch.setenv("GUEST_REPORT_COLLECTOR_KEYWORDS_ORDER", "phrases_first")
    big = dict(AIP, buyer_phrases=[f"looking for a tool number {i}" for i in range(25)])
    kws = gm.collector_keywords(big)
    assert kws[0] == "looking for a tool number 0" and len(kws) == 20 and "travel booking" not in kws          # phrases fill the cap, so the terms are cut
    monkeypatch.delenv("GUEST_REPORT_COLLECTOR_KEYWORDS_ORDER")
    kws = gm.collector_keywords(big)
    assert kws[:2] == ["travel booking", "Tour Software"] and len(kws) == 20                                  # terms first: both terms survive the cut


def test_basic_understanding_reports_never_ask_the_collector(monkeypatch):
    monkeypatch.setenv("GUEST_REPORT_ENQUEUE_COLLECTOR", "true")
    s = mstore()
    rid = s.create("g1", "url", "acme.com", None, T0)["report_id"]
    built = {"mode": "basic", "label": "Basic understanding", "model": None, "attempts": 0, "usage": {"input_tokens": 0, "output_tokens": 0}, "fallback_reason": "no_api_key",
             "ai": dict(AIP)}
    d = deps(s, build_ai=lambda facts=None, description=None: built, analyze=lambda u: {"status": "analyzed", "facts": {"title": "T", "description": "x"}})
    assert rj.run(rid, d) is True and "collector" not in s.get(rid)


def test_two_workers_cannot_both_enqueue_the_same_domain(monkeypatch):
    monkeypatch.setenv("GUEST_REPORT_ENQUEUE_COLLECTOR", "true")
    s = mstore()
    calls, enq = _enqueue_recorder()
    docs = [s.get(done_report(s)) for _ in range(6)]
    ts = [threading.Thread(target=gm.request_collection, args=(s, d, AIP, enq, T0)) for d in docs]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(calls) == 1


# ── starting a monitor ──
def test_monitor_starts_only_with_the_flag_and_only_once(monkeypatch):
    s = mstore()
    rid = done_report(s)
    assert gm.start(s, s.get(rid), T0) is False and "monitor" not in s.get(rid)             # flag off
    monkeypatch.setenv("GUEST_REPORT_RESCAN_ENABLED", "true")
    assert gm.start(s, s.get(rid), T0) is True
    mon = s.get(rid)["monitor"]
    assert mon["enabled"] and mon["step"] == 0 and mon["schedule"] == [15, 60, 360, 1440] and mon["next_scan_at"].replace(tzinfo=timezone.utc) == T0 + timedelta(minutes=15)
    assert gm.start(s, s.get(rid), T0 + timedelta(minutes=1)) is False                          # a second claim path cannot restart it


def test_monitor_not_started_for_unfinished_expired_over_cap_or_too_late(monkeypatch):
    monkeypatch.setenv("GUEST_REPORT_RESCAN_ENABLED", "true")
    s = mstore()
    queued = s.create("g1", "url", "q.com", None, T0)
    assert gm.start(s, s.get(queued["report_id"]), T0) is False
    rid = done_report(s, "e.com")
    assert gm.start(s, s.get(rid), T0 + timedelta(days=8)) is False                              # expired
    monkeypatch.setenv("GUEST_REPORT_RESCAN_MAX_ACTIVE", "1")
    assert gm.start(s, s.get(done_report(s, "a.com")), T0) is True
    assert gm.start(s, s.get(done_report(s, "b.com")), T0) is False                              # global cap
    monkeypatch.setenv("GUEST_REPORT_RESCAN_MAX_ACTIVE", "100")
    late = done_report(s, "late.com")
    assert gm.start(s, s.get(late), T0 + timedelta(days=7) - timedelta(minutes=5)) is False      # the first scan would fall after expires_at


def test_claiming_a_report_starts_its_monitor_through_guest_claim(monkeypatch):
    monkeypatch.setenv("GUEST_REPORT_RESCAN_ENABLED", "true")
    s = mstore()
    rid = done_report(s, leads=[lead(i) for i in range(4)])

    class Profiles:
        def get(self, e): return None
        def save(self, e, p): return p

    class Leads:
        def save_scan(self, e, scan): return {"scan_id": "sc1"}
    out = guest_claim.claim(s, Profiles(), Leads(), rid, "a@example.com", T0, track=lambda *a, **k: None)
    assert out["result"] == "claimed" and s.get(rid)["monitor"]["enabled"] is True
    out2 = guest_claim.claim(s, Profiles(), Leads(), rid, "a@example.com", T0, track=lambda *a, **k: None)
    assert out2["result"] == "mine" and s.get(rid)["monitor"]["step"] == 0


def test_a_monitor_start_failure_is_logged_with_its_type_and_never_blocks_the_claim(monkeypatch, caplog):
    s = mstore()
    rid = done_report(s, leads=[lead(i) for i in range(4)])

    def broken(*a, **k):
        raise KeyError("secret-detail")
    monkeypatch.setattr(gm, "start", broken)

    class Profiles:
        def get(self, e): return None
        def save(self, e, p): return p

    class Leads:
        def save_scan(self, e, scan): return {"scan_id": "sc1"}
    with caplog.at_level("WARNING", logger="flintel"):
        out = guest_claim.claim(s, Profiles(), Leads(), rid, "a@example.com", T0, track=lambda *a, **k: None)
    assert out["result"] == "claimed"
    msgs = [r.getMessage() for r in caplog.records if "monitor not started after claim" in r.getMessage()]
    assert msgs and "KeyError" in msgs[0] and "secret-detail" not in msgs[0] and "a@example.com" not in msgs[0]


def test_a_finished_row_that_never_went_through_run_or_claim_has_no_monitor(monkeypatch):
    monkeypatch.setenv("GUEST_REPORT_RESCAN_ENABLED", "true")
    s = mstore()
    rid = done_report(s)
    assert "monitor" not in s.get(rid) and gm.claim_due(s, "w", T0 + timedelta(days=1)) is None


# ── the atomic claim ──
def _monitored(monkeypatch, leads=(), now=T0):
    monkeypatch.setenv("GUEST_REPORT_RESCAN_ENABLED", "true")
    s = mstore()
    rid = done_report(s, leads=leads, now=now)
    assert gm.start(s, s.get(rid), now)
    return s, rid


def test_claim_due_waits_until_due_and_leases_one_worker(monkeypatch):
    s, rid = _monitored(monkeypatch)
    assert gm.claim_due(s, "w1", T0 + timedelta(minutes=14)) is None
    got = gm.claim_due(s, "w1", T0 + timedelta(minutes=15))
    assert got["report_id"] == rid and "_id" not in got
    assert gm.claim_due(s, "w2", T0 + timedelta(minutes=15)) is None                          # leased
    assert gm.claim_due(s, "w2", T0 + timedelta(minutes=15, seconds=gm.LEASE_SECONDS + 1))["report_id"] == rid      # a dead worker's lease expires


def test_two_workers_racing_for_one_due_report_exactly_one_wins(monkeypatch):
    for _ in range(15):
        s, rid = _monitored(monkeypatch)
        wins, barrier = [], threading.Barrier(8)

        def go(n):
            barrier.wait()
            if gm.claim_due(s, f"w{n}", T0 + timedelta(minutes=16)):
                wins.append(n)
        ts = [threading.Thread(target=go, args=(n,)) for n in range(8)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        assert len(wins) == 1


def test_expired_or_stopped_reports_are_never_claimed(monkeypatch):
    s, rid = _monitored(monkeypatch)
    assert gm.claim_due(s, "w", T0 + timedelta(days=8)) is None
    s.reports.update_one({"report_id": rid}, {"$set": {"monitor.enabled": False}})
    assert gm.claim_due(s, "w", T0 + timedelta(hours=1)) is None


# ── a re-scan ──
def test_rescan_makes_no_model_google_or_collector_call_and_merges_new_leads(monkeypatch):
    old = [lead(1, "High potential", 90), lead(2)]
    s, rid = _monitored(monkeypatch, leads=old)
    now = T0 + timedelta(minutes=16)
    assert gm.claim_due(s, "w", now)
    d = deps(s, scan_leads=[lead(2), lead(3), lead(4, "Not a lead")], now=now)             # boom() for build_ai, google and enqueue: any call fails the test
    assert rj.rescan(rid, "w", d) == "ok"
    doc = s.get(rid)
    assert [l["source_id"] for l in doc["leads"]] == ["src1", "src2", "src3"] and doc["counts"]["qualified"] == 3 and doc["counts"]["high_potential"] == 1
    mon = doc["monitor"]
    assert mon["step"] == 1 and mon["scans"] == 1 and mon["new_last"] == 1 and mon["failures"] == 0 and mon["lease_owner"] is None
    assert mon["next_scan_at"].replace(tzinfo=timezone.utc) == T0 + timedelta(minutes=60) and doc["status"] == "done"


def test_rescan_never_deletes_leads_even_when_the_scan_returns_nothing_or_fewer(monkeypatch):
    old = [lead(i) for i in range(5)]
    s, rid = _monitored(monkeypatch, leads=old)
    for n, found in enumerate(([], [lead(0)])):
        now = T0 + timedelta(minutes=16 + 70 * n)
        assert gm.claim_due(s, "w", now) or n == 1 and gm.claim_due(s, "w", now + timedelta(hours=1))
        rj.rescan(rid, "w", deps(s, scan_leads=found, now=now))
    assert [l["source_id"] for l in s.get(rid)["leads"]] == [f"src{i}" for i in range(5)]


def test_merge_keeps_the_stronger_record_and_the_cap_without_evicting():
    old = [lead(1, "Relevant", 40), lead(2, "High potential", 90)]
    merged, added, replaced = gm.merge_leads(old, [lead(1, "High potential", 80), lead(2, "Relevant", 99), lead(1, "Relevant", 1)])
    assert [(l["source_id"], l["label"]) for l in merged] == [("src1", "High potential"), ("src2", "High potential")] and (added, replaced) == (0, 1)
    same, _, rep = gm.merge_leads([lead(1, "Relevant", 50)], [lead(1, "Relevant", 50)])
    assert rep == 0 and same == [lead(1, "Relevant", 50)]                                      # a tie keeps the old record
    later, _, _ = gm.merge_leads([lead(1, published="2026-12-01T00:00:00+00:00")], [lead(1, published="2026-12-09T00:00:00+00:00")])
    assert later[0]["published_at"].startswith("2026-12-09")
    full = [lead(i) for i in range(50)]
    merged, added, _ = gm.merge_leads(full, [lead(100 + i, "High potential", 99) for i in range(5)])
    assert len(merged) == 50 and added == 0 and [l["source_id"] for l in merged] == [f"src{i}" for i in range(50)]
    m2, a2, _ = gm.merge_leads(full[:48], [lead(100 + i) for i in range(5)])
    assert len(m2) == 50 and a2 == 2
    assert gm.merge_leads(None, [{"no": "id"}, "x", None]) == ([], 0, 0)


def test_failures_keep_the_leads_retry_after_the_minimum_gap_and_stop_after_three(monkeypatch):
    old = [lead(i) for i in range(3)]
    s, rid = _monitored(monkeypatch, leads=old)
    now = T0 + timedelta(minutes=16)
    for n in range(3):
        assert gm.claim_due(s, "w", now)
        assert rj.rescan(rid, "w", deps(s, scan_exc=RuntimeError("down"), now=now)) == "failed"
        mon = s.get(rid)["monitor"]
        assert mon["failures"] == n + 1 and mon["last_status"] == "failed" and mon["step"] == 0 and s.get(rid)["leads"] == old
        if n < 2:
            assert mon["enabled"] and mon["next_scan_at"].replace(tzinfo=timezone.utc) == now + timedelta(minutes=10)
        now += timedelta(minutes=11)
    mon = s.get(rid)["monitor"]
    assert mon["enabled"] is False and mon["stopped"] == "failures" and gm.claim_due(s, "w", now + timedelta(days=1)) is None


def test_a_success_resets_the_failure_count(monkeypatch):
    s, rid = _monitored(monkeypatch)
    now = T0 + timedelta(minutes=16)
    gm.claim_due(s, "w", now)
    rj.rescan(rid, "w", deps(s, scan_exc=RuntimeError("x"), now=now))
    now += timedelta(minutes=11)
    gm.claim_due(s, "w", now)
    assert rj.rescan(rid, "w", deps(s, scan_leads=[lead(9)], now=now)) == "ok" and s.get(rid)["monitor"]["failures"] == 0


def test_a_missing_stored_profile_or_no_sources_is_a_failure_not_a_crash(monkeypatch):
    s, rid = _monitored(monkeypatch)
    now = T0 + timedelta(minutes=16)
    gm.claim_due(s, "w", now)
    assert rj.rescan(rid, "w", deps(s, connectors=lambda: ([], []), now=now)) == "failed"
    s.reports.update_one({"report_id": rid}, {"$set": {"ai": None}})
    now += timedelta(minutes=11)
    gm.claim_due(s, "w", now)
    assert rj.rescan(rid, "w", deps(s, now=now)) == "failed"


def test_a_rescan_without_the_lease_changes_nothing(monkeypatch):
    s, rid = _monitored(monkeypatch, leads=[lead(1)])
    before = s.get(rid)
    assert rj.rescan(rid, "intruder", deps(s, scan_leads=[lead(2)], now=T0 + timedelta(minutes=16))) == "lost"
    assert s.get(rid) == before


def test_the_schedule_is_bounded_and_ends_before_expires_at(monkeypatch):
    s, rid = _monitored(monkeypatch)
    now = T0
    runs = 0
    for _ in range(10):
        now = (s.get(rid)["monitor"]["next_scan_at"] or now)
        if not s.get(rid)["monitor"]["enabled"]:
            break
        now = now.replace(tzinfo=timezone.utc) + timedelta(seconds=1)
        assert gm.claim_due(s, "w", now)
        assert now < s.get(rid)["expires_at"].replace(tzinfo=timezone.utc)
        assert rj.rescan(rid, "w", deps(s, now=now)) == "ok"
        runs += 1
    mon = s.get(rid)["monitor"]
    assert runs == 4 and mon["enabled"] is False and mon["stopped"] == "complete" and mon["next_scan_at"] is None and mon["scans"] == 4
    monkeypatch.setenv("GUEST_REPORT_RESCAN_MINUTES", "15,60,99999")
    s2, rid2 = _monitored(monkeypatch)
    assert s2.get(rid2)["monitor"]["schedule"] == [15, 60, 99999]
    for t in (T0 + timedelta(minutes=16), T0 + timedelta(minutes=61)):
        gm.claim_due(s2, "w", t)
        rj.rescan(rid2, "w", deps(s2, now=t))
    assert s2.get(rid2)["monitor"]["enabled"] is False                                         # 99999 minutes is after expires_at: never scheduled


# ── the scheduler loop ──
@pytest.fixture
def sched(monkeypatch):
    """scheduler.py imported against stub database / google / logics modules (as tests/test_trending_schedule_state.py does), then removed again."""
    import importlib
    import sys
    import types
    db = types.ModuleType("database")
    db.google_posts_collection = object()
    db.auto_keywords_collection = object()
    gg = types.ModuleType("google")
    gg.search_google_for_reddit_posts = lambda *a, **k: []
    lg = types.ModuleType("logics")
    lg.generate_trending_keywords_via_web_search = lambda: []
    lg.enqueue_search_job = lambda *a, **k: None
    for name, mod in (("database", db), ("google", gg), ("logics", lg)):
        monkeypatch.setitem(sys.modules, name, mod)
    original = sys.modules.pop("scheduler", None)
    mod = importlib.import_module("scheduler")
    yield mod
    sys.modules.pop("scheduler", None)
    if original is not None:
        sys.modules["scheduler"] = original


def test_the_loop_claims_and_rescans_one_report_and_stays_off_by_default(monkeypatch, sched):
    s, rid = _monitored(monkeypatch)
    seen = []
    monkeypatch.setattr(gr, "default_store", lambda: s)
    monkeypatch.setattr(rj, "rescan", lambda report_id, worker, deps=None: seen.append((report_id, worker)) or "ok")
    monkeypatch.setattr(gm, "claim_due", lambda store, worker, now=None: {"report_id": rid} if not seen else None)
    assert sched._guest_rescan_once("w1") is True and seen == [(rid, "w1")]
    assert sched._guest_rescan_once("w1") is False
    monkeypatch.delenv("GUEST_REPORT_RESCAN_ENABLED")
    assert sched.start_guest_rescan_scheduler() is None                                          # flag off: no task is created, nothing is scheduled


def test_the_loop_does_nothing_without_a_store(monkeypatch, sched):
    monkeypatch.setattr(gr, "default_store", lambda: None)
    assert sched._guest_rescan_once("w") is False                                                 # no in-memory fallback without the claim


# ── the page ──
from tests.test_report_page import env, get, lead as plead, make  # noqa: E402,F401  (fixtures + helpers of the existing page tests)
from tests.test_seo_basics import app_env  # noqa: E402,F401  (fixture used by `env`)


def _monitor(store, rid, **over):
    mon = {"enabled": True, "schedule": [15, 60], "step": 0, "t0": T0, "next_scan_at": datetime.now(timezone.utc) + timedelta(minutes=20), "scans": 0, "failures": 0}
    mon.update(over)
    store.reports.update_one({"report_id": rid}, {"$set": {"monitor": mon}})


def test_copy_appears_only_while_a_rescan_is_genuinely_scheduled(env, monkeypatch):
    c, store, _ = env
    rid = make(store, [plead(i) for i in range(5)])
    assert "Still gathering" not in get(c, rid).text                                       # no monitor at all
    _monitor(store, rid)
    assert "Still gathering" not in get(c, rid).text                                       # the loop's flag is off: nothing is running, so nothing is claimed
    monkeypatch.setenv("GUEST_REPORT_RESCAN_ENABLED", "true")
    h = get(c, rid).text
    assert "Still gathering conversations for your business. Next check in about 20 minutes." in h and 'id="monitoring-note"' in h
    assert "UTC" not in h.split('id="monitoring-note"')[1].split("</p>")[0] and "will find" not in h and "we will" not in h.lower().replace("we will never", "")
    for over in ({"enabled": False}, {"next_scan_at": None}):
        _monitor(store, rid, **over)
        assert "Still gathering" not in get(c, rid).text, over


def test_no_copy_on_an_expired_report_or_one_that_is_not_done(env, monkeypatch):
    c, store, _ = env
    monkeypatch.setenv("GUEST_REPORT_RESCAN_ENABLED", "true")
    rid = make(store, [plead(i) for i in range(5)], expired=True)
    _monitor(store, rid)
    assert "Still gathering" not in get(c, rid).text
    rid2 = make(store, [], status="running")
    _monitor(store, rid2)
    assert "Still gathering" not in get(c, rid2).text


def test_page_shows_the_real_merged_count_and_locked_leads_stay_absent(env, monkeypatch):
    c, store, _ = env
    monkeypatch.setenv("GUEST_REPORT_RESCAN_ENABLED", "true")
    leads = [plead(i) for i in range(5)]
    rid = make(store, leads)
    assert "We found 5 leads for you" in get(c, rid).text
    merged, _, _ = gm.merge_leads(leads, [plead(i) for i in range(3, 11)])                   # a rescan found 6 new ones
    store.reports.update_one({"report_id": rid}, {"$set": {"leads": merged, "counts": {"qualified": len(merged)}}})
    _monitor(store, rid)
    h = get(c, rid).text
    js = c.get(f"/report/{rid}/status").text
    assert "We found 11 leads for you" in h and h.count("<article") == 3 and "8 more leads are locked too" in h
    for body in (h, js):
        assert not any(f"/comments/{i}/" in body for i in range(3, 11)) and "hidden title" not in body and "SECRET DRAFT" not in body
    assert [x for x in __import__("re").findall(r'href="(https?://[^"]+)"', h) if not x.startswith("https://fonts.")] == \
        [f"https://www.reddit.com/r/secretsub/comments/{i}/hidden_{i}/" for i in range(3)]        # only the 3 free leads' View Post links


def _note(c, rid):
    h = get(c, rid).text
    return h.split('id="monitoring-note"')[1].split("</p>")[0] if 'id="monitoring-note"' in h else None


def test_page_note_is_relative_and_hidden_when_more_than_10_minutes_overdue(env, monkeypatch):
    c, store, _ = env
    monkeypatch.setenv("GUEST_REPORT_RESCAN_ENABLED", "true")
    rid = make(store, [plead(i) for i in range(5)])
    now = datetime.now(timezone.utc)
    for delta, want in ((timedelta(minutes=45, seconds=20), "in about 45 minutes"), (timedelta(hours=6), "in about 6 hours"), (timedelta(seconds=30), "shortly"),
                        (-timedelta(minutes=9), "shortly")):
        _monitor(store, rid, next_scan_at=now + delta)
        note = _note(c, rid)
        assert note and f"Next check {want}." in note and "UTC" not in note and ":" not in note.split("Next check")[1].split(".")[0], (delta, note)
    for late in (11, 90, 3000):
        _monitor(store, rid, next_scan_at=now - timedelta(minutes=late))
        assert _note(c, rid) is None, late


# ── item 6: the free leads are frozen ──
def test_free_order_puts_the_shown_ones_first_and_is_the_old_rule_with_nothing_frozen():
    leads = [lead(1, "Relevant"), lead(2, "High potential"), lead(3, "Relevant"), lead(4, "High potential"), lead(5, "Relevant")]
    assert [l["source_id"] for l in gm.free_order(leads, None, 3)] == ["src2", "src4", "src1"]            # unchanged original rule
    assert [l["source_id"] for l in gm.free_order(leads, ["src1", "src3", "src5"], 3)] == ["src1", "src3", "src5"]
    assert [l["source_id"] for l in gm.free_order(leads, ["src3", "gone"], 3)] == ["src3", "src2", "src4"]  # an unknown id is skipped; the rest fill by label
    assert [l["source_id"] for l in gm.free_order(leads, ["src1", "src3", "src5"], 2)] == ["src1", "src3"]  # never more than n


def test_merge_upgrades_a_frozen_lead_but_never_changes_its_quote_or_url():
    old = [lead(1, "Relevant", 40), lead(2, "Relevant", 40)]
    better = lead(1, "High potential", 95)
    better["url"] = "https://www.reddit.com/r/other/comments/999/changed/"
    better["evidence"] = {"kind": "exact_quote", "quote": "a different quote", "extra": "kept"}
    other = dict(lead(2, "High potential", 95), url="https://www.reddit.com/r/other/comments/998/x/", evidence={"kind": "exact_quote", "quote": "new quote 2"})
    merged, added, replaced = gm.merge_leads(old, [better, other], frozen=["src1"])
    m1, m2 = merged
    assert (m1["label"], m1["score"]) == ("High potential", 95) and m1["url"] == old[0]["url"] and m1["evidence"]["quote"] == "quote 1" and m1["evidence"]["extra"] == "kept"
    assert m2["url"].endswith("/998/x/") and m2["evidence"]["quote"] == "new quote 2"                    # a lead that was not shown may still be replaced whole
    assert replaced == 2 and old[0]["evidence"]["quote"] == "quote 1"


def _shown(c, rid):
    import re
    return re.findall(r"quote (\d+)", get(c, rid).text)


def test_rescan_never_displaces_the_shown_free_leads_and_new_leads_go_behind(monkeypatch):
    old = [lead(i, "Relevant", 40) for i in range(1, 6)]
    s, rid = _monitored(monkeypatch, leads=old)
    shown_before = [l["source_id"] for l in gm.free_order(s.get(rid)["leads"], None, 3)]
    assert shown_before == ["src1", "src2", "src3"]
    now = T0 + timedelta(minutes=16)
    assert gm.claim_due(s, "w", now)
    fresh = [lead(10, "High potential", 99), lead(11, "High potential", 98), lead(4, "High potential", 97)]      # better than every shown lead; src4 was NOT shown
    assert rj.rescan(rid, "w", deps(s, scan_leads=fresh, now=now)) == "ok"
    doc = s.get(rid)
    assert doc["shown_source_ids"] == shown_before
    from report_page import free_leads
    assert [x["quote"] for x in free_leads(doc, now)] == ["quote 1", "quote 2", "quote 3"]                  # the page shows the same three, same order
    assert [l["source_id"] for l in doc["leads"]][:5] == [f"src{i}" for i in range(1, 6)] and len(doc["leads"]) == 7
    # a later scan: still the same three; an upgrade of a shown lead keeps its slot, quote and url
    later = T0 + timedelta(minutes=61)
    assert gm.claim_due(s, "w", later)
    up = dict(lead(2, "High potential", 99), url="https://www.reddit.com/r/z/comments/777/z/", evidence={"kind": "exact_quote", "quote": "rewritten"})
    assert rj.rescan(rid, "w", deps(s, scan_leads=[up, lead(12, "High potential", 99)], now=later)) == "ok"
    doc = s.get(rid)
    shown = free_leads(doc, later)
    assert [x["quote"] for x in shown] == ["quote 1", "quote 2", "quote 3"] and shown[1]["label"] == "High potential"
    assert shown[1]["url"] == old[1]["url"] and doc["shown_source_ids"] == shown_before
    assert doc["counts"]["qualified"] == len(doc["leads"]) == 8 and doc["leads"][1]["score"] == 99


def test_a_report_with_fewer_free_leads_than_slots_fills_them_without_moving_the_shown_ones(monkeypatch):
    s, rid = _monitored(monkeypatch, leads=[lead(1, "Relevant"), lead(2, "Relevant")])
    now = T0 + timedelta(minutes=16)
    assert gm.claim_due(s, "w", now)
    assert rj.rescan(rid, "w", deps(s, scan_leads=[lead(5, "High potential", 90), lead(6, "Relevant")], now=now)) == "ok"
    doc = s.get(rid)
    assert doc["shown_source_ids"] == ["src1", "src2"]
    from report_page import free_leads
    assert [x["quote"] for x in free_leads(doc, now)] == ["quote 1", "quote 2", "quote 5"]             # the open slot takes the best new lead; the two shown stay first


def test_locked_leads_stay_out_of_the_page_after_a_frozen_merge(env, monkeypatch):
    c, store, _ = env
    monkeypatch.setenv("GUEST_REPORT_RESCAN_ENABLED", "true")
    leads = [plead(i) for i in range(5)]
    rid = make(store, leads)
    shown = gm.shown_ids(leads, None, 3)
    merged, _, _ = gm.merge_leads(leads, [dict(plead(7), label="High potential", score=99)], frozen=shown)
    store.reports.update_one({"report_id": rid}, {"$set": {"leads": merged, "shown_source_ids": shown, "counts": {"qualified": len(merged)}}})
    h = get(c, rid).text
    js = c.get(f"/report/{rid}/status").text
    assert h.count("<article") == 3 and "We found 6 leads for you" in h
    for body in (h, js):
        assert "/comments/7/" not in body and "shown_source_ids" not in body


# ══ rescan v3 (a): the monitor starts when the report FINISHES ══
def _ai_built(mode="ai"):
    return {"mode": mode, "label": None if mode == "ai" else "Basic understanding", "model": "m" if mode == "ai" else None, "attempts": 1 if mode == "ai" else 0,
            "usage": {"input_tokens": 1, "output_tokens": 1}, "fallback_reason": None if mode == "ai" else "no_api_key", "ai": dict(AIP)}


def _run_report(s, monkeypatch=None, now=T0, mode="ai", kind="url", **kw):
    rid = (s.create("g1", "url", "acme.com", None, T0) if kind == "url" else s.create("g1", "description", None, "We sell dog biscuits", T0))["report_id"]
    built = _ai_built(mode)
    d = deps(s, build_ai=lambda facts=None, description=None: built, analyze=lambda u: {"status": "analyzed", "facts": {"title": "T", "description": "x"}},
             scan_leads=[lead(1), lead(2)], now=now, **kw)
    return rid, rj.run(rid, d)


def test_run_starts_the_monitor_at_finish_and_the_schedule_counts_from_the_finish_time(monkeypatch):
    monkeypatch.setenv("GUEST_REPORT_RESCAN_ENABLED", "true")
    s = mstore()
    finish = T0 + timedelta(minutes=3)
    rid, ok = _run_report(s, now=finish)
    assert ok is True
    doc = s.get(rid)
    mon = doc["monitor"]
    assert doc["status"] == "done" and doc.get("claimed_by") is None                       # nobody has claimed it: it is monitored anyway
    assert mon["enabled"] and mon["step"] == 0 and mon["schedule"] == [15, 60, 360, 1440]
    assert mon["t0"].replace(tzinfo=timezone.utc) == finish and mon["next_scan_at"].replace(tzinfo=timezone.utc) == finish + timedelta(minutes=15)


def test_description_reports_with_an_ai_profile_are_monitored_too(monkeypatch):
    monkeypatch.setenv("GUEST_REPORT_RESCAN_ENABLED", "true")
    s = mstore()
    rid, ok = _run_report(s, kind="description")
    assert ok and s.get(rid)["monitor"]["enabled"] is True


def test_no_monitor_without_the_flag_or_for_basic_understanding_or_a_failed_report(monkeypatch):
    s = mstore()
    rid, ok = _run_report(s)
    assert ok and "monitor" not in s.get(rid)                                               # flag off
    monkeypatch.setenv("GUEST_REPORT_RESCAN_ENABLED", "true")
    rid, ok = _run_report(s, mode="basic")
    assert ok and "monitor" not in s.get(rid)                                               # no AI profile
    rid = s.create("g1", "url", "acme.com", None, T0)["report_id"]
    d = deps(s, analyze=boom, now=T0)
    assert rj.run(rid, d) is False and "monitor" not in s.get(rid)                          # failed


def test_a_monitor_start_failure_never_fails_the_report(monkeypatch, caplog):
    monkeypatch.setenv("GUEST_REPORT_RESCAN_ENABLED", "true")

    def broken(*a, **k):
        raise KeyError("secret-detail")
    monkeypatch.setattr(gm, "start", broken)
    s = mstore()
    with caplog.at_level("WARNING", logger="flintel"):
        rid, ok = _run_report(s)
    assert ok is True and s.get(rid)["status"] == "done"
    msgs = [r.getMessage() for r in caplog.records if "monitor not started" in r.getMessage()]
    assert msgs and "KeyError" in msgs[0] and "secret-detail" not in msgs[0]


def test_a_later_claim_is_a_no_op_for_a_report_that_already_has_a_monitor(monkeypatch):
    monkeypatch.setenv("GUEST_REPORT_RESCAN_ENABLED", "true")
    s = mstore()
    rid, _ = _run_report(s, now=T0)
    before = s.get(rid)["monitor"]
    ls = _lead_store()
    out = guest_claim.claim(s, _Profiles(), ls, rid, "a@example.com", T0 + timedelta(minutes=5), track=lambda *a, **k: None)
    assert out["result"] == "claimed"
    assert s.get(rid)["monitor"] == before                                                  # same t0, same schedule, same next_scan_at: nothing restarted


def test_the_claim_still_starts_a_monitor_for_a_report_that_finished_without_one(monkeypatch):
    s = mstore()
    rid, _ = _run_report(s, now=T0)                                                         # flag was off at the finish
    assert "monitor" not in s.get(rid)
    monkeypatch.setenv("GUEST_REPORT_RESCAN_ENABLED", "true")
    claim_time = T0 + timedelta(minutes=5)
    guest_claim.claim(s, _Profiles(), _lead_store(), rid, "a@example.com", claim_time, track=lambda *a, **k: None)
    assert s.get(rid)["monitor"]["t0"].replace(tzinfo=timezone.utc) == claim_time           # the fallback counts from the claim


def test_monitor_not_started_at_finish_when_the_active_cap_is_full(monkeypatch):
    monkeypatch.setenv("GUEST_REPORT_RESCAN_ENABLED", "true")
    monkeypatch.setenv("GUEST_REPORT_RESCAN_MAX_ACTIVE", "1")
    s = mstore()
    r1, _ = _run_report(s)
    r2, ok = _run_report(s)
    assert ok and "monitor" in s.get(r1) and "monitor" not in s.get(r2)


# ══ rescan v3 (b): a CLAIMED report's new leads are copied to its owner ══
class _Profiles:
    def get(self, e): return None
    def save(self, e, p): return p


def _lead_store():
    import lead_store
    c = mongomock.MongoClient().db
    return lead_store.LeadStore(c.scans, c.leads, c.quota)


OWNER = "owner@example.com"


def _claimed(monkeypatch, leads=(), ls=None, claim=True):
    """a monitored report; with claim=True it is claimed by OWNER through guest_claim (so the owner already has the claim-time copy)."""
    monkeypatch.setenv("GUEST_REPORT_RESCAN_ENABLED", "true")
    s = mstore()
    rid = done_report(s, leads=leads)
    ls = ls or _lead_store()
    if claim:
        assert guest_claim.claim(s, _Profiles(), ls, rid, OWNER, T0, track=lambda *a, **k: None)["result"] == "claimed"
    else:
        assert gm.start(s, s.get(rid), T0)
    return s, rid, ls


def _rescan(s, rid, ls, found, at=16):
    now = T0 + timedelta(minutes=at)
    assert gm.claim_due(s, "w", now)
    return rj.rescan(rid, "w", deps(s, scan_leads=found, now=now, lead_store=ls))


def _owner_rows(ls):
    return {r["source_id"]: r for r in ls.leads.find({"owner_key": OWNER}, {"_id": 0})}


def test_rescan_copies_only_new_leads_to_the_owner_and_never_touches_existing_rows(monkeypatch):
    s, rid, ls = _claimed(monkeypatch, leads=[lead(1), lead(2)])
    rows = _owner_rows(ls)
    assert set(rows) == {"src1", "src2"}
    ls.set_status(OWNER, rows["src1"]["lead_id"], "contacted")                                # the owner has worked on a lead
    ls.set_notes(OWNER, rows["src2"]["lead_id"], "call on monday")
    before = _owner_rows(ls)
    scans_before = ls.scans.count_documents({"owner_key": OWNER})
    found = [lead(1, "High potential", 99), lead(2, "High potential", 99), lead(3), lead(4)]   # stronger versions of src1 and src2, two new
    assert _rescan(s, rid, ls, found) == "ok"
    after = _owner_rows(ls)
    assert set(after) == {"src1", "src2", "src3", "src4"}
    assert after["src1"] == before["src1"] and after["src2"] == before["src2"]                # byte-for-byte: status, notes, scores, timestamps, scan ids
    assert after["src1"]["status"] == "contacted" and after["src2"]["notes"] == "call on monday"
    assert after["src3"]["status"] == "new" and after["src3"]["from_guest_report"] == rid and after["src3"]["lead_id"] and after["src3"]["owner_key"] == OWNER
    assert ls.scans.count_documents({"owner_key": OWNER}) == scans_before + 1
    scan = ls.scans.find_one({"owner_key": OWNER, "counts.from_rescan": True})
    assert scan["lead_source_ids"] == ["src3", "src4"] and after["src3"]["first_seen_scan"] == scan["scan_id"]
    assert s.get(rid)["status"] == "done" and len(s.get(rid)["leads"]) == 4                    # the report itself merged as before


def test_nothing_is_copied_for_an_unclaimed_report(monkeypatch):
    s, rid, ls = _claimed(monkeypatch, leads=[lead(1)], claim=False)
    assert _rescan(s, rid, ls, [lead(1), lead(2)]) == "ok"
    assert ls.leads.count_documents({}) == 0 and ls.scans.count_documents({}) == 0
    assert len(s.get(rid)["leads"]) == 2


def test_no_new_leads_means_no_scan_record(monkeypatch):
    s, rid, ls = _claimed(monkeypatch, leads=[lead(1), lead(2)])
    n = ls.scans.count_documents({})
    assert _rescan(s, rid, ls, [lead(1), lead(2)]) == "ok"
    assert ls.scans.count_documents({}) == n and ls.leads.count_documents({}) == 2


def test_a_failed_copy_does_not_fail_the_rescan_and_the_next_one_catches_up(monkeypatch, caplog):
    s, rid, ls = _claimed(monkeypatch, leads=[lead(1)])
    real = ls.save_scan

    def broken(*a, **k):
        raise ConnectionError("secret mongo uri")
    ls.save_scan = broken
    with caplog.at_level("WARNING", logger="flintel"):
        assert _rescan(s, rid, ls, [lead(1), lead(2)]) == "ok"
    msgs = [r.getMessage() for r in caplog.records if "copy to owner failed" in r.getMessage()]
    assert msgs and "ConnectionError" in msgs[0] and "secret" not in msgs[0]
    assert set(_owner_rows(ls)) == {"src1"} and [l["source_id"] for l in s.get(rid)["leads"]] == ["src1", "src2"]
    assert s.get(rid)["monitor"]["failures"] == 0 and s.get(rid)["monitor"]["step"] == 1      # the scan itself counted as a success
    ls.save_scan = real
    assert _rescan(s, rid, ls, [], at=61) == "ok"                                             # the next scan finds nothing, but copies the lead it missed
    assert set(_owner_rows(ls)) == {"src1", "src2"}


def test_copy_uses_the_claiming_account_not_the_report_guest_key(monkeypatch):
    s, rid, ls = _claimed(monkeypatch, leads=[lead(1)])
    assert _rescan(s, rid, ls, [lead(1), lead(9)]) == "ok"
    assert ls.leads.count_documents({"owner_key": OWNER}) == 2 and ls.leads.count_documents({"owner_key": {"$ne": OWNER}}) == 0


def test_the_claim_during_a_rescan_window_does_not_duplicate_rows(monkeypatch):
    """claimed_by is set BEFORE the claim-time copy runs; a rescan in between and the claim copy must end with one row per source_id."""
    monkeypatch.setenv("GUEST_REPORT_RESCAN_ENABLED", "true")
    s = mstore()
    rid = done_report(s, leads=[lead(1)])
    ls = _lead_store()
    assert gm.start(s, s.get(rid), T0)
    assert s.claim_report(rid, OWNER, T0) == "claimed"                                       # claimed, claim copy not yet done
    assert _rescan(s, rid, ls, [lead(1), lead(2)]) == "ok"
    guest_claim.claim(s, _Profiles(), ls, rid, OWNER, T0, track=lambda *a, **k: None)
    rows = list(ls.leads.find({"owner_key": OWNER}))
    assert sorted(r["source_id"] for r in rows) == ["src1", "src2"]
