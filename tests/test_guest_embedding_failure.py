"""tests/test_guest_embedding_failure.py - an embedding failure must not read as "searched, no qualified leads", and a report with a failed source
is never served from the 24-hour per-domain cache. Real GuestReportStore over mongomock, real lead_engine.run_scan and report_job.run, fake search /
model / sources: no network, no real database. logics.py is not imported here."""
import sys
import types
from datetime import datetime, timedelta, timezone

import pytest

mongomock = pytest.importorskip("mongomock")
import guest_report as gr  # noqa: E402
import lead_connectors as lc  # noqa: E402
import lead_engine  # noqa: E402
import report_job as rj  # noqa: E402
import report_page  # noqa: E402
import report_routes  # noqa: E402
from tests.test_guest_rescan import AIP, T0, _ai_built, deps, lead, mstore  # noqa: E402
from tests.test_seo_basics import app_env  # noqa: E402,F401  (fixture used by lead_routes_mod)

DETAIL = lc.EMBEDDING_DETAIL


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("GUEST_REPORT_IP_SALT", "a-test-salt-that-is-long-enough")
    for k in ("GUEST_REPORT_ENQUEUE_COLLECTOR", "GUEST_REPORT_RESCAN_ENABLED", "GUEST_REPORT_CACHE_HOURS"):
        monkeypatch.delenv(k, raising=False)
    gr._logged.clear()


def _unavailable(queries, since_days, limit):
    raise lc.StoredSearchUnavailable()


def _no_match(queries, since_days, limit):
    return []


# ── the connector ──
def test_connector_returns_a_failed_source_with_the_exact_reason_never_complete_or_no_matches():
    out = lc.StoredRedditConnector(_unavailable).fetch([{"query": "looking for booking software"}], 30, 100)
    assert out["status"] == "failed" and out["reason"] == "embedding_unavailable" == lc.EMBEDDING_UNAVAILABLE
    assert out["records"] == [] and out["detail"] == DETAIL
    assert out["status"] not in ("ok", "empty", "complete", "no_matches")


def test_connector_legitimate_empty_and_other_failures_are_unchanged():
    c = lc.StoredRedditConnector(_no_match)
    assert c.fetch([{"query": "x y z"}], 30, 100)["status"] == "empty"                       # a real search that found nothing is still "empty"

    def boom(*a):
        raise RuntimeError("mongo down")
    out = lc.StoredRedditConnector(boom).fetch([{"query": "x y z"}], 30, 100)
    assert out["status"] == "failed" and "reason" not in out and out["detail"] == "The stored Reddit conversations could not be read."
    assert lc.StoredRedditConnector(lambda *a: [{"post_url": "u"}]).fetch([{"query": "x y z"}], 30, 100)["status"] == "ok"
    assert lc.StoredRedditConnector(_unavailable).fetch([], 30, 100)["status"] == "skipped"  # no queries: nothing to embed, as before


@pytest.fixture
def lead_routes_mod(app_env):
    """lead_routes as the existing app test environment imports it (database and the other heavy modules stubbed there)."""
    import importlib
    return importlib.import_module("lead_routes")


def _search_with(monkeypatch, lead_routes_mod, fake_get):
    fake = types.ModuleType("logics")
    fake.get_matched_signals = fake_get
    monkeypatch.setitem(sys.modules, "logics", fake)
    (conn,) = lead_routes_mod._default_connectors(["reddit"])
    return conn


def test_the_real_search_callable_turns_an_unscored_empty_result_into_a_failed_source(monkeypatch, lead_routes_mod):
    seen = {}

    def unscored(topic, queries, platform, limit=None, since_days=None, user_query=None, scan_state=None, **k):
        seen.update(topic=topic, platform=platform, limit=limit, since_days=since_days, state=scan_state)
        return []                                               # what the core returns when the embeddings were unusable: nothing written to scan_state["sims"]
    out = _search_with(monkeypatch, lead_routes_mod, unscored).fetch([{"query": "looking for booking software"}], 30, 100)
    assert out["status"] == "failed" and out["reason"] == "embedding_unavailable"
    assert seen["state"] == {} and (seen["topic"], seen["platform"], seen["limit"], seen["since_days"]) == ("lead-scan", "reddit", 100, 30)   # same call as before + scan_state


def test_the_real_search_callable_keeps_a_scored_empty_result_as_empty_and_matches_as_ok(monkeypatch, lead_routes_mod):
    def scored_nothing(*a, scan_state=None, **k):
        scan_state["sims"] = {}
        scan_state["complete"] = True
        return []
    assert _search_with(monkeypatch, lead_routes_mod, scored_nothing).fetch([{"query": "x y z"}], 30, 100)["status"] == "empty"

    def found(*a, scan_state=None, **k):
        return [{"post_url": "https://www.reddit.com/r/x/comments/1/t/"}]
    assert _search_with(monkeypatch, lead_routes_mod, found).fetch([{"query": "x y z"}], 30, 100)["status"] == "ok"


# ── the scan and the reason code ──
PROFILE = {"user": {}, "ai": {"sells": "Online booking software for travel agencies"}, "derived": {}, "website": {}, "version": 1}


def test_run_scan_reports_the_failed_source_not_a_complete_zero_lead_search():
    scan = lead_engine.run_scan(PROFILE, [lc.StoredRedditConnector(_unavailable)], since_days=30)
    src = scan["coverage"]["sources"][0]
    assert src["state"] == "failed" and src["detail"] == DETAIL and scan["coverage"]["status"] != "complete"
    assert "No qualified leads were found in the posts retrieved" not in scan["statement"] and "not complete" in scan["statement"]
    ok = lead_engine.run_scan(PROFILE, [lc.StoredRedditConnector(_no_match)], since_days=30)                # the genuine zero-lead search is still complete
    assert ok["coverage"]["status"] == "complete" and "No qualified leads were found in the posts retrieved" in ok["statement"]


def test_source_reason_is_embedding_unavailable_even_when_the_probe_says_there_are_candidates():
    src = {"key": "reddit", "label": "Reddit", "state": "failed", "detail": DETAIL, "retrieved": 0}
    probe = lambda days, now: "has_candidates"                                                        # the probe that used to turn this into "no_matches"
    assert rj.source_reason(src, probe, T0, key_present=True) == "embedding_unavailable"
    assert rj.source_reason(dict(src, detail="The search did not finish within 30 seconds."), probe, T0, key_present=True) == "timed_out"
    assert rj.source_reason(dict(src, detail="The stored Reddit conversations could not be read."), probe, T0, key_present=True) == "source_failed"
    assert rj.source_reason(dict(src, state="searched", detail=""), probe, T0, key_present=True) == "no_matches"       # a genuine empty search


# ── the report ──
def _run(s, scan, connectors=None, domain="acme.com", now=T0, **kw):
    rid = s.create("g1", "url", domain, None, now)["report_id"]
    built = _ai_built()
    d = deps(s, scan=scan, build_ai=lambda facts=None, description=None: built, now=now,
             analyze=lambda u: {"status": "analyzed", "facts": {"title": "T", "description": "x"}}, **kw)
    if connectors is not None:
        d.connectors = connectors
    return rid, rj.run(rid, d)


def _real_scan(profile, connectors, **k):
    return lead_engine.run_scan(profile, connectors, **k)


def test_a_report_whose_only_source_could_not_embed_is_failed_and_retryable_not_zero_leads():
    s = mstore()
    rid, ok = _run(s, _real_scan, connectors=lambda: (["reddit"], [lc.StoredRedditConnector(_unavailable)]))
    doc = s.get(rid)
    assert ok is False and doc["status"] == "failed" and doc["error"] == "embedding_unavailable" and not doc.get("leads")
    assert s.find_cached("acme.com", T0) is None
    view = report_page.build_view(doc, T0)
    assert view["state"] == "failed" and "not a result of zero leads" in view["message"]
    assert report_routes.public_status(doc, T0)["state"] == "failed"
    assert "monitor" not in doc and "collector" not in doc


def test_a_genuine_zero_lead_search_is_still_a_finished_report_and_is_cached_as_before():
    s = mstore()
    rid, ok = _run(s, _real_scan, connectors=lambda: (["reddit"], [lc.StoredRedditConnector(_no_match)]))
    doc = s.get(rid)
    assert ok is True and doc["status"] == "done" and doc["leads"] == [] and doc["counts"]["qualified"] == 0
    assert [r["state"] for r in doc["counts"]["sources"]] == ["searched"] and report_page.build_view(doc, T0)["state"] == "few"
    assert s.find_cached("acme.com", T0)["report_id"] == rid                      # the existing behaviour for a successful zero-lead report


def _scan_with(sources, leads=()):
    def scan(profile, conns, **k):
        return {"leads": list(leads), "counts": {"retrieved": 3}, "coverage": {"status": "partial", "sources": sources}}
    return scan


def test_a_partial_report_keeps_its_leads_records_the_reason_and_is_never_cached():
    s = mstore()
    sources = [{"key": "reddit", "label": "Reddit", "state": "failed", "detail": DETAIL, "retrieved": 0},
               {"key": "hackernews", "label": "Hacker News", "state": "searched", "detail": "", "retrieved": 3}]
    rid, ok = _run(s, _scan_with(sources, [lead(1), lead(2)]))
    doc = s.get(rid)
    assert ok is True and doc["status"] == "done" and len(doc["leads"]) == 2                    # real results from the other source are not thrown away
    rows = {r["key"]: r for r in doc["counts"]["sources"]}
    assert rows["reddit"]["state"] == "failed" and rows["reddit"]["reason"] == "embedding_unavailable" and "reason" not in rows["hackernews"]
    assert s.find_cached("acme.com", T0) is None                                               # mixed successful + failed: never cached


def test_a_report_with_any_failed_source_is_never_cached_whatever_the_reason_or_lead_count():
    s = mstore()
    for i, (state, detail) in enumerate((("failed", "The search did not finish within 30 seconds."), ("failed", "The Hacker News search failed."))):
        sources = [{"key": "reddit", "label": "Reddit", "state": "searched", "detail": "", "retrieved": 1}, {"key": "hackernews", "label": "HN", "state": state, "detail": detail, "retrieved": 0}]
        for leads in ([], [lead(1)]):
            rid, ok = _run(s, _scan_with(sources, leads), domain=f"site{i}.com")
            assert ok is True and s.get(rid)["status"] == "done"
            assert s.find_cached(f"site{i}.com", T0) is None, (detail, len(leads))


def test_other_states_keep_the_cache_behaviour_they_had():
    s = mstore()
    for n, state in enumerate(("searched", "partial", "unavailable", "not_searched")):
        sources = [{"key": "reddit", "label": "Reddit", "state": state, "detail": "", "retrieved": 0}]
        rid, _ = _run(s, _scan_with(sources), domain=f"keep{n}.com")
        assert s.find_cached(f"keep{n}.com", T0)["report_id"] == rid, state


# ── the cache itself (before / after) ──
def _row(s, domain, sources, status="done", now=T0, **extra):
    doc = s.create("g1", "url", domain, None, now)
    counts = {"qualified": 0}
    if sources is not None:
        counts["sources"] = sources
    s.reports.update_one({"report_id": doc["report_id"]}, {"$set": dict({"status": status, "finished_at": now, "counts": counts, "leads": []}, **extra)})
    return doc["report_id"]


def test_find_cached_never_returns_a_failed_source_report_even_one_stored_before_this_fix():
    s = mstore()
    failed = [{"key": "reddit", "label": "Reddit", "state": "failed", "retrieved": 0}]
    _row(s, "old.com", failed)                                                                    # a legacy row: done, zero leads, failed source
    assert s.find_cached("old.com", T0) is None
    older_ok = _row(s, "mix.com", [{"key": "reddit", "state": "searched"}], now=T0 - timedelta(hours=2))
    _row(s, "mix.com", failed, now=T0 - timedelta(hours=1))                                       # a NEWER failed one must not hide or replace the good one
    assert s.find_cached("mix.com", T0)["report_id"] == older_ok
    _row(s, "mixed.com", [{"key": "reddit", "state": "searched"}, {"key": "hackernews", "state": "failed"}])
    assert s.find_cached("mixed.com", T0) is None
    _row(s, "failedstatus.com", None, status="failed")
    assert s.find_cached("failedstatus.com", T0) is None


def test_find_cached_still_serves_successful_reports_and_legacy_rows_without_source_rows():
    s = mstore()
    a = _row(s, "zero.com", [{"key": "reddit", "state": "searched"}])
    b = _row(s, "legacy.com", None)                                                               # no counts.sources at all
    assert s.find_cached("zero.com", T0)["report_id"] == a and s.find_cached("legacy.com", T0)["report_id"] == b
    assert s.find_cached("zero.com", T0 + timedelta(hours=25)) is None                            # the 24 h duration is unchanged
    copy = s.clone(s.find_cached("zero.com", T0), "g2", T0)
    assert copy["status"] == "done" and copy["cache_hit"] is True and copy["report_id"] != a


# ── a rescan reads the same signal ──
def test_a_rescan_whose_search_could_not_embed_is_a_failed_scan_not_a_quiet_one(monkeypatch):
    monkeypatch.setenv("GUEST_REPORT_RESCAN_ENABLED", "true")
    import guest_monitor as gm
    from tests.test_guest_rescan import done_report
    s = mstore()
    rid = done_report(s, leads=[lead(1)])
    assert gm.start(s, s.get(rid), T0)
    now = T0 + timedelta(minutes=16)
    assert gm.claim_due(s, "w", now)
    d = deps(s, scan=_real_scan, now=now, connectors=lambda: (["reddit"], [lc.StoredRedditConnector(_unavailable)]))
    assert rj.rescan(rid, "w", d) == "failed"
    mon = s.get(rid)["monitor"]
    assert mon["failures"] == 1 and mon["step"] == 0 and [l["source_id"] for l in s.get(rid)["leads"]] == ["src1"]       # retried, counted, nothing lost
    assert gm.claim_due(s, "w", now + timedelta(minutes=5)) is None and gm.claim_due(s, "w", now + timedelta(minutes=11))
    d2 = deps(s, scan=_real_scan, now=now, connectors=lambda: (["reddit"], [lc.StoredRedditConnector(_no_match)]))          # a genuine empty rescan is still ok
    assert rj.rescan(rid, "w", d2) == "ok" and s.get(rid)["monitor"]["failures"] == 0
