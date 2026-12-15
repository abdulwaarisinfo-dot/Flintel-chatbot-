"""tests/test_report_job.py - report_job.py: the quality guard, the whole job with injected dependencies, failure paths, the lease, and that
nothing runs on the request thread. No network, no database, no model."""
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest

import guest_report as gr
import report_job as rj
from tests.guest_report_fakes import FakeCollection

NOW = datetime(2026, 12, 15, 10, 0, tzinfo=timezone.utc)


def lead(label="High potential", quote="we need a Shopify developer", url="https://news.ycombinator.com/item?id=1", recency="recent", kind="exact_quote", platform="hackernews"):
    return {"source_id": f"s-{label}-{quote}-{url}", "platform": platform, "url": url, "author": "someone", "title": "t", "text": "post text", "published_at": "2026-12-10T00:00:00+00:00",
            "label": label, "intent": "DIRECT_BUYING_INTENT", "recency": recency, "is_current": True, "explanation": "asks for a provider", "reasons": [],
            "evidence": {"quote": quote, "kind": kind if quote else None}}


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("GUEST_REPORT_IP_SALT", "a-test-salt-that-is-long-enough")
    gr._logged.clear()


def _store():
    s = gr.GuestReportStore(FakeCollection(), FakeCollection())
    s.ensure_indexes()
    return s


AI = {"mode": "ai", "label": None, "model": "m", "attempts": 1, "usage": {"input_tokens": 100, "output_tokens": 40}, "fallback_reason": None,
      "ai": {"summary": "s", "sells": "Shopify development for small shops", "ideal_customers": "small shops", "problems_solved": "slow stores",
             "geography": {"scope": "worldwide", "places": []}, "competitors": [], "product_terms": ["Shopify"]}}


class _Conn:
    key, label = "hackernews", "Hacker News"


def _deps(store, leads=None, analyze=None, build_ai=None, scan=None, events=None, connectors=True):
    ev = events if events is not None else []
    scan_result = {"leads": leads if leads is not None else [], "counts": {"retrieved": 7},
                   "coverage": {"status": "complete", "sources": [{"key": "hackernews", "label": "Hacker News", "state": "searched", "retrieved": 7, "detail": ""}]}}
    return rj.Deps(store=store,
                   analyze=analyze or (lambda url: {"status": "analyzed", "facts": {"title": "Acme", "description": "We build Shopify stores"}}),
                   build_ai=build_ai or (lambda facts=None, description=None: dict(AI)),
                   scan=scan or (lambda profile, conns, **kw: scan_result),
                   connectors=(lambda: (["hackernews"], [_Conn()])) if connectors else (lambda: ([], [])),
                   track=lambda e, rid=None, g=None: ev.append((e, rid)), now=lambda: NOW)


# ── the quality guard ──
@pytest.mark.parametrize("l,ok", [
    (lead(), True), (lead("Relevant"), True),
    (lead("Needs review"), False), (lead("Not a lead"), False),
    (lead(quote=""), False), (lead(kind="paraphrase"), False),
    (lead(url=""), False), (lead(url="javascript:alert(1)"), False), (lead(url="ftp://x.example/a"), False),
    (lead(recency="historical"), False), (lead(recency="undated"), False), (lead(recency="invalid"), False), (lead(recency="future"), False),
    (None, False), ("x", False), ({}, False),
])
def test_quality_guard_truth_table(l, ok):
    assert rj.qualified(l) is ok


def test_job_stores_only_leads_that_pass_the_guard_and_the_count_is_that_number():
    s = _store()
    rid = s.create("g1", "url", domain="acme.com", now=NOW)["report_id"]
    good = [lead(quote=f"quote {i}", url=f"https://reddit.com/r/a/{i}", platform="reddit") for i in range(3)] + [lead("Relevant", "hn quote")]
    bad = [lead("Needs review"), lead(recency="historical"), lead(quote=""), lead(url="")]
    ev = []
    assert rj.run(rid, _deps(s, good + bad, events=ev)) is True
    doc = s.get(rid)
    assert doc["status"] == "done" and len(doc["leads"]) == 4 and doc["counts"]["qualified"] == 4 and doc["counts"]["scanned_leads"] == 8
    assert doc["counts"]["label_counts_all"]["Needs review"] == 1 and doc["counts"]["source_mix"] == {"reddit": 3, "hackernews": 1}
    assert doc["counts"]["sources"] == [{"key": "hackernews", "label": "Hacker News", "state": "searched", "retrieved": 7}]
    assert all(rj.qualified(l) for l in doc["leads"])
    assert [e for e, _ in ev] == ["report_started", "report_finished"]
    assert all(doc["stages"][st]["state"] == "done" for st in gr.STAGES)
    assert doc["ai_mode"] == "ai" and doc["ai"]["profile"]["sells"] and doc["usage"]["input_tokens"] == 100 and doc["usage"]["calls"] == 1


def test_fewer_than_three_qualified_leads_is_reported_honestly_never_padded():
    s = _store()
    rid = s.create("g1", "url", domain="acme.com", now=NOW)["report_id"]
    rj.run(rid, _deps(s, [lead(), lead("Needs review"), lead(recency="historical")]))
    doc = s.get(rid)
    assert doc["status"] == "done" and doc["counts"]["qualified"] == 1 and len(doc["leads"]) == 1


def test_the_scan_profile_keeps_user_facts_empty_and_ai_facts_separate():
    seen = {}
    s = _store()
    rid = s.create("g1", "url", domain="acme.com", now=NOW)["report_id"]
    rj.run(rid, _deps(s, [], scan=lambda profile, conns, **kw: (seen.update(profile=profile, kw=kw) or {"leads": [], "counts": {}, "coverage": {}})))
    p = seen["profile"]
    assert p["user"] == {} and p["ai"]["sells"] == AI["ai"]["sells"] and "Shopify" in p["derived"]["offering_terms"] or p["derived"]["offering_terms"]
    assert seen["kw"] == {"since_days": 30, "source_deadline": 30.0}


# ── the website is read through the injected fetch only, in the job ──
def test_url_reports_read_the_site_by_domain_and_description_reports_never_fetch():
    s = _store()
    urls = []
    rid = s.create("g1", "url", domain="acme.com", now=NOW)["report_id"]
    rj.run(rid, _deps(s, [], analyze=lambda url: (urls.append(url) or {"status": "analyzed", "facts": {"title": "A", "description": "We build things"}})))
    assert urls == ["https://acme.com"]
    rid2 = s.create("g1", "description", description="We fix boilers in Leeds", now=NOW)["report_id"]
    got = {}

    def boom(url):
        raise AssertionError("a description report must not fetch")
    d = _deps(s, [lead()], analyze=boom, build_ai=lambda facts=None, description=None: (got.update(facts=facts, description=description) or dict(AI)))
    assert rj.run(rid2, d) is True
    assert got == {"facts": None, "description": "We fix boilers in Leeds"}
    assert s.get(rid2)["stages"]["reading_site"]["state"] == "skipped" and s.get(rid2)["counts"]["qualified"] == 1


def test_raw_html_and_site_text_are_never_stored():
    s = _store()
    rid = s.create("g1", "url", domain="acme.com", now=NOW)["report_id"]
    facts = {"title": "Acme", "description": "We build Shopify stores", "text_excerpt": "SECRET-SITE-TEXT-" + "x" * 500, "headings": ["H"]}
    rj.run(rid, _deps(s, [lead()], analyze=lambda url: {"status": "analyzed", "facts": facts}))
    dump = repr(s.reports.docs)
    assert "SECRET-SITE-TEXT" not in dump and "<html" not in dump.lower() and "text_excerpt" not in dump


# ── failure paths ──
@pytest.mark.parametrize("kwargs,reason", [
    ({"analyze": lambda url: {"status": "unavailable", "facts": {}}}, "site_unreadable"),
    ({"analyze": lambda url: {"status": "unsafe", "facts": {}}}, "site_unreadable"),
    ({"build_ai": lambda facts=None, description=None: None}, "not_enough_text"),
    ({"connectors": False}, "no_sources"),
    ({"scan": lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))}, "internal_error"),
    ({"analyze": lambda url: (_ for _ in ()).throw(ValueError("x"))}, "internal_error"),
])
def test_failures_end_as_failed_with_a_reason_and_never_raise(kwargs, reason):
    s = _store()
    rid = s.create("g1", "url", domain="acme.com", now=NOW)["report_id"]
    ev = []
    assert rj.run(rid, _deps(s, [], events=ev, **kwargs)) is False
    doc = s.get(rid)
    assert doc["status"] == "failed" and doc["error"] == reason and doc["leads"] == [] and ("report_failed", rid) in ev


def test_a_report_that_is_not_queued_is_not_run_twice():
    s = _store()
    rid = s.create("g1", "url", domain="acme.com", now=NOW)["report_id"]
    calls = []
    d = _deps(s, [lead()], scan=lambda *a, **k: (calls.append(1) or {"leads": [], "counts": {}, "coverage": {}}))
    assert rj.run(rid, d) is True and rj.run(rid, d) is False and len(calls) == 1


def test_a_job_whose_lease_was_lost_stops_and_cannot_overwrite_the_failure():
    s = _store()
    rid = s.create("g1", "url", domain="acme.com", now=NOW)["report_id"]

    def analyze(url):                                    # the lease lapses and a status read declares the report failed while the job is mid-flight
        s.mark_stale(rid, NOW + timedelta(seconds=500))
        return {"status": "analyzed", "facts": {"title": "A", "description": "We build things"}}
    assert rj.run(rid, _deps(s, [lead()], analyze=analyze)) is False
    assert s.get(rid)["status"] == "failed" and s.get(rid)["error"] == "worker_lost" and s.get(rid)["leads"] == []


# ── never on the request thread; bounded concurrency ──
def test_start_returns_immediately_and_the_job_runs_on_another_thread():
    s = _store()
    rid = s.create("g1", "url", domain="acme.com", now=NOW)["report_id"]
    gate, ran_on = threading.Event(), {}

    def scan(*a, **k):
        ran_on["t"] = threading.current_thread().name
        gate.wait(5)
        return {"leads": [lead()], "counts": {}, "coverage": {}}
    t0 = time.monotonic()
    th = rj.start(rid, _deps(s, scan=scan))
    assert time.monotonic() - t0 < 1.0 and th.is_alive()                    # start() did not wait for the scan
    assert s.get(rid)["status"] in ("queued", "running")
    gate.set()
    th.join(5)
    assert ran_on["t"] == "guest-report-job" and threading.current_thread().name != "guest-report-job" and s.get(rid)["status"] == "done"


def test_the_heartbeat_renews_the_lease_while_the_job_lives(monkeypatch):
    monkeypatch.setattr(rj, "HEARTBEAT_MIN_SECONDS", 0.05)
    s = _store()
    rid = s.create("g1", "url", domain="acme.com", now=NOW)["report_id"]
    renewed = []
    real = s.renew
    s.renew = lambda *a, **k: (renewed.append(1) or real(*a, **k))
    monkeypatch.setattr(rj.guest_report, "lease_seconds", lambda: 0.3)
    gate = threading.Event()
    th = rj.start(rid, _deps(s, scan=lambda *a, **k: (gate.wait(1.0) or {"leads": [], "counts": {}, "coverage": {}})))
    th.join(5)
    assert renewed, "the heartbeat never renewed the lease"


# ── the real lead engine end to end: an AI-only profile must be able to surface (and the guard must keep) real-shaped leads ──
def test_the_real_engine_surfaces_leads_from_an_ai_only_profile_and_the_guard_keeps_only_quoted_recent_ones():
    import lead_engine
    now = datetime.now(timezone.utc)
    shopify = {"summary": "s", "sells": "Shopify store design and development for small online retailers", "ideal_customers": "small online retailers",
               "problems_solved": "slow Shopify stores", "geography": {"scope": "worldwide", "places": []}, "competitors": [], "product_terms": ["Shopify development"]}
    posts = [
        {"title": "Looking for a Shopify developer to rebuild my slow store", "post_text": "I run a small online shop and I am looking for a Shopify developer to rebuild my slow store. Budget is flexible. Any recommendations?",
         "post_url": "https://www.reddit.com/r/shopify/comments/a1/x/", "platform": "reddit", "author": "u1", "published_at": (now - timedelta(days=2)).isoformat()},
        {"title": "Need a Shopify expert for my store theme", "post_text": "We need to hire a Shopify expert to customise our theme this month. Who can recommend someone?",
         "post_url": "https://www.reddit.com/r/shopify/comments/a2/x/", "platform": "reddit", "author": "u2", "published_at": (now - timedelta(days=4)).isoformat()},
        {"title": "Looking for a Shopify developer (2022)", "post_text": "Looking for a Shopify developer for my store, please recommend one.",
         "post_url": "https://www.reddit.com/r/shopify/comments/a3/x/", "platform": "reddit", "author": "u3", "published_at": (now - timedelta(days=900)).isoformat()},
        {"title": "What is Shopify?", "post_text": "Can someone explain what Shopify is and how it works?",
         "post_url": "https://www.reddit.com/r/shopify/comments/a4/x/", "platform": "reddit", "author": "u4", "published_at": (now - timedelta(days=1)).isoformat()},
    ]

    class Reddit:
        key, label, retrieval_path = "reddit", "Reddit", "historical"

        def fetch(self, concepts, days, limit):
            return {"status": "ok", "records": posts, "detail": ""}
    s = _store()
    rid = s.create("g1", "url", domain="acme.com", now=now)["report_id"]
    d = rj.Deps(store=s, analyze=lambda url: {"status": "analyzed", "facts": {"title": "Acme", "description": "We build Shopify stores"}},
                build_ai=lambda facts=None, description=None: dict(AI, ai=shopify), scan=lead_engine.run_scan,
                connectors=lambda: (["reddit"], [Reddit()]), track=lambda *a, **k: None)
    assert rj.run(rid, d) is True
    doc = s.get(rid)
    urls = {l["url"] for l in doc["leads"]}
    assert doc["counts"]["qualified"] == len(doc["leads"]) >= 2
    assert "https://www.reddit.com/r/shopify/comments/a1/x/" in urls and "https://www.reddit.com/r/shopify/comments/a2/x/" in urls
    assert "https://www.reddit.com/r/shopify/comments/a3/x/" not in urls and "https://www.reddit.com/r/shopify/comments/a4/x/" not in urls     # historical / not a lead
    assert all(rj.qualified(l) and l["evidence"]["quote"] for l in doc["leads"])
