"""tests/test_guest_google_discovery.py - the /get-leads guest report feeds its AI search keywords to the EXISTING Google RapidAPI flow
(google.search_google_for_reddit_posts -> flintel_google_posts). Mocked model, mocked RapidAPI, mongomock: no network, no production database.
What these tests cannot show: what the real RapidAPI host returns, or what the external "Background Service #2" does with the stubs."""
import json
import threading
from datetime import datetime, timezone

import pytest

mongomock = pytest.importorskip("mongomock")
import ai_profile  # noqa: E402
import google  # noqa: E402
import guest_report as gr  # noqa: E402
import report_job as rj  # noqa: E402
from tests.guest_report_fakes import FakeCollection  # noqa: E402

NOW = datetime(2026, 12, 15, 10, 0, tzinfo=timezone.utc)
BASE = {"summary": "Software for travel agencies to take online bookings.", "sells": "Online booking software for travel agencies and tour operators",
        "ideal_customers": "travel agencies, tour operators", "problems_solved": "manual bookings, no online payments",
        "geography": {"scope": "worldwide", "places": []}, "competitors": [], "product_terms": ["travel booking"]}
GROUND = "Travel agency booking software for tour operators. Online booking system with payments."
# 24 distinct, grounded keywords (different topical words, so none is a near-duplicate of another): the cap must hold at 20
KW = ["travel agency booking software", "tour operator reservation system", "online payments for tour companies", "manual bookings spreadsheet travel",
      "accept deposits for group tours", "itinerary management for agencies", "booking website for small tour business", "travel agent customer portal",
      "replace paper bookings tours", "tour availability calendar software", "agency commission tracking system", "online booking widget for tours",
      "tour operator invoicing software", "travel agency crm bookings", "sell day trips online reservations", "cancellation policy tours payments",
      "travel booking engine for agencies", "multi supplier tour reservations", "tour guide scheduling bookings", "customer bookings no online payments",
      "agency website with live booking", "tour package builder software", "travel agency quote and booking tool", "reservation software for tour companies"]


def _resp(obj):
    return {"id": "r", "status": "completed", "usage": {"input_tokens": 100, "output_tokens": 80},
            "output": [{"type": "message", "content": [{"type": "output_text", "text": json.dumps(obj)}]}]}


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("GUEST_REPORT_IP_SALT", "a-test-salt-that-is-long-enough")
    gr._logged.clear()
    monkeypatch.setattr(rj, "_GOOGLE_SLOTS", None)


# ── 1. exactly 20 keywords from the one profile call ──────────────────────────────────────────────────────────────
def test_flag_off_by_default_payload_and_schema_unchanged(monkeypatch):
    monkeypatch.delenv("GUEST_REPORT_GOOGLE_DISCOVERY", raising=False)
    p = ai_profile.build_payload(GROUND)
    assert "search_keywords" not in json.dumps(p["text"]["format"]["schema"])
    assert "search_keywords" not in p["instructions"]
    assert p["max_output_tokens"] == ai_profile.max_tokens() + ai_profile.config.LLM_REASONING_HEADROOM


def test_flag_on_requests_20_in_the_same_call_with_more_token_budget(monkeypatch):
    monkeypatch.setenv("GUEST_REPORT_GOOGLE_DISCOVERY", "true")
    p = ai_profile.build_payload(GROUND)
    sch = p["text"]["format"]["schema"]
    assert "search_keywords" in sch["required"] and "search_keywords" in sch["properties"]
    assert "exactly 20" in p["instructions"]
    assert p["max_output_tokens"] == ai_profile.max_tokens() + ai_profile.KEYWORD_TOKENS + ai_profile.config.LLM_REASONING_HEADROOM


def test_url_profile_yields_exactly_20_keywords_capped_and_one_model_call(monkeypatch):
    monkeypatch.setenv("GUEST_REPORT_GOOGLE_DISCOVERY", "true")
    monkeypatch.setattr(ai_profile.config, "OPENAI_API_KEY", "test-key", raising=False)
    calls = []

    def post(url, headers, payload, timeout):
        calls.append(payload)
        return _resp(dict(BASE, buyer_phrases=[], search_keywords=KW))
    out = ai_profile.build_profile(facts={"title": "T", "description": GROUND}, post=post)
    assert out["mode"] == "ai" and len(calls) == 1
    assert out["ai"]["search_keywords"] == KW[:20]


def test_fewer_valid_keywords_are_never_padded():
    raw = KW[:5] + ["x", "https://evil.example/a b", "<b>bold booking</b> now", 7, None, KW[0], KW[0].upper(), "totally unrelated gardening shovels"]
    got = ai_profile.clean_keywords(raw, GROUND)
    assert got == KW[:5]


def test_clean_keywords_rejects_non_list_and_ungrounded():
    assert ai_profile.clean_keywords("a b c", GROUND) == [] and ai_profile.clean_keywords(None, GROUND) == []
    assert ai_profile.clean_keywords(["quantum thermal gardening"], GROUND) == []


# ── 2/3. the existing Google mechanism, existing storage ──────────────────────────────────────────────────────────
def _fake_rapidapi(monkeypatch, per_query=2):
    queries = []

    def fake(query, recent_day=False):
        queries.append((query, recent_day))
        n = len(queries)
        return {"results": [{"link": f"https://www.reddit.com/r/travel/comments/q{n}x{i}/t/", "position": i + 1} for i in range(per_query)]
                + [{"link": "https://example.com/not-reddit", "position": 9}]}
    monkeypatch.setattr(google, "_call_rapidapi_google_search", fake)
    return queries


def test_20_keywords_make_10_existing_searches_and_store_stubs_with_reddit_fetched_false(monkeypatch):
    queries = _fake_rapidapi(monkeypatch)
    col = mongomock.MongoClient().db.flintel_google_posts
    kws = KW[:20]
    google.search_google_for_reddit_posts(kws, col, search_keyword_for_storage=rj.GOOGLE_TAG)
    assert len(queries) == 10 and all(q.startswith("site:reddit.com ") for q, _ in queries)
    assert all(r is False for _, r in queries)
    docs = list(col.find({}))
    assert len(docs) == 20                                          # 10 queries x 2 reddit hits; the non-reddit hit is dropped
    for d in docs:
        assert d["reddit_fetched"] is False and d["search_keyword"] == "get-leads" and d["fetched_at"] is None
        assert d["post_url"].startswith("https://www.reddit.com/") and set(d["fuzzy_keywords"]) == set(kws)
        assert {"discovered_at", "google_rank", "subreddit", "next_retry_at", "fuzzy_matched"} <= set(d)
    # downstream discovery: the stubs are exactly what the existing background query (index on reddit_fetched) finds
    assert col.count_documents({"reddit_fetched": False}) == 20


def test_repeated_submission_dedupes_and_never_resets_a_fetched_stub(monkeypatch):
    _fake_rapidapi(monkeypatch)
    col = mongomock.MongoClient().db.flintel_google_posts
    google.search_google_for_reddit_posts(KW[:4], col, search_keyword_for_storage="get-leads")
    first = {d["post_url"]: d for d in col.find({})}
    col.update_one({"post_url": next(iter(first))}, {"$set": {"reddit_fetched": True}})     # the background service fetched one
    _fake_rapidapi(monkeypatch)                                                                # the same URLs come back
    google.search_google_for_reddit_posts(KW[:2], col, search_keyword_for_storage="get-leads")
    assert col.count_documents({}) == len(first)                                              # no duplicates
    assert col.find_one({"post_url": next(iter(first))})["reddit_fetched"] is True            # not reset to False
    assert set(col.find_one({"post_url": next(iter(first))})["fuzzy_keywords"]) >= set(KW[:4])


# ── 4. the report job wiring ──────────────────────────────────────────────────────────────────────────────────────
class _Conn:
    key, label = "reddit", "Reddit"


def _store():
    s = gr.GuestReportStore(FakeCollection(), FakeCollection())
    s.ensure_indexes()
    return s


def _run(monkeypatch, google_fn, flag="true", keywords=None, keys=("reddit",)):
    if flag is None:
        monkeypatch.delenv("GUEST_REPORT_GOOGLE_DISCOVERY", raising=False)
    else:
        monkeypatch.setenv("GUEST_REPORT_GOOGLE_DISCOVERY", flag)
    ai = dict(BASE, **({"search_keywords": keywords} if keywords is not None else {}))
    built = {"mode": "ai", "label": None, "model": "m", "attempts": 1, "usage": {"input_tokens": 1, "output_tokens": 1}, "fallback_reason": None, "ai": ai}
    scan = {"leads": [], "counts": {"retrieved": 0}, "coverage": {"status": "complete", "sources": []}}
    s = _store()
    rid = s.create("g1", "url", domain="acme.com", now=NOW)["report_id"]
    d = rj.Deps(store=s, analyze=lambda url: {"status": "analyzed", "facts": {"title": "T", "description": GROUND}},
                build_ai=lambda facts=None, description=None: built, scan=lambda p, c, **kw: scan,
                connectors=lambda: (list(keys), [_Conn()]), track=lambda *a, **k: None, now=lambda: NOW, google=google_fn)
    assert rj.run(rid, d) is True
    return s.get(rid)


def _joined(monkeypatch):
    done = threading.Event()
    seen = []

    def fn(kws, tag):
        seen.append((list(kws), tag))
        done.set()
        return []
    return fn, seen, done


def test_job_passes_the_20_keywords_and_tag_to_the_google_mechanism_off_thread(monkeypatch):
    fn, seen, done = _joined(monkeypatch)
    doc = _run(monkeypatch, fn, keywords=KW[:20])
    assert done.wait(5) and seen == [(KW[:20], "get-leads")]
    assert doc["counts"]["google_discovery"] == {"state": "started", "keywords": 20}
    assert "search_keywords" in doc["ai"]["profile"]


def test_job_does_not_wait_for_a_slow_google_call(monkeypatch):
    import time
    release = threading.Event()
    t0 = time.monotonic()
    doc = _run(monkeypatch, lambda k, t: release.wait(10), keywords=KW[:20])        # run() returned although Google is still blocked
    assert time.monotonic() - t0 < 5
    assert doc["status"] == "done" and doc["counts"]["google_discovery"]["state"] == "started"
    release.set()


@pytest.mark.parametrize("flag,kw,keys,state", [
    (None, KW[:20], ("reddit",), None), ("false", KW[:20], ("reddit",), None),
    ("true", None, ("reddit",), "no_keywords"), ("true", [], ("reddit",), "no_keywords"),
    ("true", KW[:20], ("hackernews",), "no_reddit_source"),
])
def test_google_is_not_called_when_off_or_nothing_to_search(monkeypatch, flag, kw, keys, state):
    calls = []
    doc = _run(monkeypatch, lambda k, t: calls.append(k), flag=flag, keywords=kw, keys=keys)
    assert calls == [] and doc["status"] == "done"
    assert (doc["counts"].get("google_discovery") or {}).get("state") == state


def test_a_failing_google_call_never_fails_the_report(monkeypatch):
    done = threading.Event()

    def boom(k, t):
        done.set()
        raise RuntimeError("rapidapi down")
    doc = _run(monkeypatch, boom, keywords=KW[:20])
    assert done.wait(5) and doc["status"] == "done"


def test_busy_when_the_bounded_slots_are_taken(monkeypatch):
    slots = rj._google_slots()
    assert slots.acquire(blocking=False) and slots.acquire(blocking=False)
    try:
        doc = _run(monkeypatch, lambda k, t: [], keywords=KW[:20])
        assert doc["counts"]["google_discovery"]["state"] == "busy" and doc["status"] == "done"
    finally:
        slots.release(); slots.release()


def _stub_modules(monkeypatch, col, key, fn=None):
    """default_google imports `database` and `google` at call time; other tests in the full suite swap those in sys.modules, so the stubs are
    installed there (not on this file's own imported copy)."""
    import sys, types
    monkeypatch.setitem(sys.modules, "database", types.SimpleNamespace(google_posts_collection=col))
    monkeypatch.setitem(sys.modules, "google", types.SimpleNamespace(RAPIDAPI_KEY=key, search_google_for_reddit_posts=fn or (lambda *a, **k: 1 / 0)))


def test_default_google_without_rapidapi_key_returns_none_and_calls_nothing(monkeypatch):
    _stub_modules(monkeypatch, object(), None)                      # the stub's search function raises if it is ever called
    assert rj.default_google(KW[:4], "get-leads") is None


# ── 5. the normal prompt flow is untouched ────────────────────────────────────────────────────────────────────────
def test_normal_flow_callers_and_google_module_are_unchanged():
    import hashlib, pathlib
    root = pathlib.Path(__file__).resolve().parent.parent
    src = (root / "index.py").read_text()
    assert "google_search.search_google_for_reddit_posts(" in src and "search_keyword_for_storage=msg.get(\"topic_key\")" in src
    sig = google.search_google_for_reddit_posts.__code__.co_varnames[:4]
    assert sig == ("keywords", "google_posts_collection", "search_keyword_for_storage", "recent_day")
    assert "report_job" not in (root / "google.py").read_text()


def test_default_google_calls_the_existing_function_with_the_production_collection_and_the_normal_search_defaults(monkeypatch):
    col, seen = object(), {}
    _stub_modules(monkeypatch, col, "k", lambda *a, **k: seen.update(a=a, k=k) or [])
    rj.default_google(KW[:20], "get-leads")
    assert seen["a"] == (KW[:20], col) and seen["k"] == {"search_keyword_for_storage": "get-leads"}      # recent_day left at google.py's own default (False)


def test_source_of_the_real_google_function_defaults_recent_day_to_false():
    import inspect
    assert inspect.signature(google.search_google_for_reddit_posts).parameters["recent_day"].default is False
