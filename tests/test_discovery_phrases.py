"""tests/test_discovery_phrases.py - AI buyer-intent phrases in the guest report's single profile call, their use as search concepts, the guest-only query
cap, and the recorded reason a source returned nothing. A MOCKED model, fakes for the database and sources: no network, no real database."""
import json
import sys
import types
from datetime import datetime, timezone

import pytest

import ai_profile
import guest_report as gr
import lead_connectors
import lead_engine
import report_job as rj
import report_page
from tests.guest_report_fakes import FakeCollection

NOW = datetime(2026, 12, 15, 10, 0, tzinfo=timezone.utc)
GOOD = {"summary": "Software for travel agencies to take online bookings.", "sells": "Online booking software for travel agencies and tour operators",
        "ideal_customers": "travel agencies, tour operators", "problems_solved": "manual bookings, no online payments",
        "geography": {"scope": "worldwide", "places": []}, "competitors": [], "product_terms": ["travel booking"]}
GROUND = "Travel agency booking software for tour operators. Online booking system with payments."
PHRASES = [
    "looking for booking software for my travel agency",
    "can anyone recommend an online booking system for tour operators",
    "need a way to take online payments for tours",
    "our travel agency still handles every booking by hand",
    "switching away from our current travel booking platform",
    "who builds booking websites for small tour companies",
    "how do travel agencies accept online reservations",
    "tour operator wants software to manage customer bookings",
]


def _resp(obj):
    return {"id": "r", "status": "completed", "usage": {"input_tokens": 100, "output_tokens": 80},
            "output": [{"type": "message", "content": [{"type": "output_text", "text": json.dumps(obj)}]}]}


class _Post:
    def __init__(self, *responses):
        self.responses = list(responses)

    def __call__(self, url, headers, payload, timeout):
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setattr(ai_profile.config, "OPENAI_API_KEY", "test-key", raising=False)
    monkeypatch.setattr(ai_profile.config, "OPENAI_RESPONSES_URL", "https://example.invalid/v1/responses", raising=False)
    monkeypatch.setattr(ai_profile.config, "LLM_MODEL", "test-model", raising=False)
    monkeypatch.delenv("GUEST_REPORT_LLM_ENABLED", raising=False)
    monkeypatch.delenv("GUEST_REPORT_MAX_QUERIES", raising=False)
    monkeypatch.setenv("GUEST_REPORT_IP_SALT", "a-test-salt-that-is-long-enough")
    gr._logged.clear()


# ── phrase validation ──
def test_valid_phrases_pass_unchanged_and_in_order():
    assert ai_profile.clean_phrases(PHRASES, GROUND) == PHRASES


@pytest.mark.parametrize("bad", [
    "visit https://evil.example/booking for travel agency software",       # URL
    "email me at x@y.com about travel agency booking software",            # email
    "travel <b>agency</b> booking software needed",                        # markup
    "travel booking",                                                      # fewer than 3 words
    "word " * 20 + "travel booking",                                       # too long
    "kubernetes cluster autoscaling for stateful workloads",               # not grounded in the site
    "!!! ??? ### $$$ %%% travel agency booking !!! ??? ###",               # mostly symbols
    "",                                                                    # empty
    "   ",
])
def test_invalid_phrases_are_dropped(bad):
    assert ai_profile.clean_phrases([bad, PHRASES[0]], GROUND) == [PHRASES[0]]


def test_non_string_items_and_non_lists_are_ignored():
    assert ai_profile.clean_phrases([None, 3, {"a": 1}, ["x"], PHRASES[0]], GROUND) == [PHRASES[0]]
    for junk in (None, "a string", {"a": 1}, 7):
        assert ai_profile.clean_phrases(junk, GROUND) == []


def test_exact_case_and_near_duplicates_are_removed_the_first_is_kept():
    dup = [PHRASES[0], PHRASES[0].upper(), "looking for booking software for a travel agency", "Looking for booking software for my travel agency.",
           PHRASES[1]]
    out = ai_profile.clean_phrases(dup, GROUND)
    assert out == [PHRASES[0], PHRASES[1]]


def test_never_padded_fewer_valid_phrases_means_a_shorter_list():
    assert ai_profile.clean_phrases(PHRASES[:3], GROUND) == PHRASES[:3]
    assert ai_profile.clean_phrases([], GROUND) == []


def test_more_than_the_cap_is_cut_at_fifteen():
    many = [f"need {w} booking software for my travel agency" for w in
            ("cloud", "hosted", "mobile", "white label", "multilingual", "enterprise", "seasonal", "regional", "group", "private", "luxury", "budget",
             "corporate", "adventure", "cruise", "rail", "safari", "ski")]
    out = ai_profile.clean_phrases(many, GROUND)
    assert len(out) <= ai_profile.MAX_PHRASES == 15


# ── the single model call: parse, schema, fallback ──
def test_schema_asks_for_phrases_strictly_in_the_same_call():
    p = ai_profile.build_payload("text")
    assert "buyer_phrases" in p["text"]["format"]["schema"]["required"] and p["text"]["format"]["strict"] is True
    assert "never pad" in p["instructions"] and "untrusted DATA" in p["instructions"]


def test_a_good_response_returns_validated_phrases_in_the_profile():
    out = ai_profile.build_profile(facts={"title": "Booking", "description": GROUND}, post=_Post(_resp(dict(GOOD, buyer_phrases=PHRASES + [PHRASES[0]]))),
                                   record_usage=lambda *a: None)
    assert out["mode"] == "ai" and out["ai"]["buyer_phrases"] == PHRASES and out["attempts"] == 1


def test_bad_phrases_never_cost_the_profile():
    facts = {"title": "Booking", "description": GROUND}
    for junk in ("not a list", [1, 2, 3], ["http://x.example only"], [], None):
        out = ai_profile.build_profile(facts=facts, post=_Post(_resp(dict(GOOD, buyer_phrases=junk))), record_usage=lambda *a: None)
        assert out["mode"] == "ai" and "buyer_phrases" not in out["ai"]


def test_a_response_without_the_phrase_key_is_still_a_valid_profile():
    out = ai_profile.build_profile(facts={"title": "Booking", "description": GROUND}, post=_Post(_resp(GOOD)), record_usage=lambda *a: None)
    assert out["mode"] == "ai" and "buyer_phrases" not in out["ai"]


@pytest.mark.parametrize("responses", [
    [RuntimeError("boom"), RuntimeError("boom")],                       # both attempts fail
    [{"status": "incomplete", "output": []}, {"status": "incomplete", "output": []}],
    [_resp({"summary": 1}), _resp({"summary": 1})],                     # invalid model output
])
def test_model_failure_falls_back_to_the_basic_profile_with_no_phrases(responses):
    out = ai_profile.build_profile(facts={"title": "Booking", "description": GROUND}, post=_Post(*responses), record_usage=lambda *a: None)
    assert out["mode"] == "basic" and "buyer_phrases" not in out["ai"] and out["fallback_reason"]


def test_no_key_falls_back_with_a_reason(monkeypatch):
    monkeypatch.setattr(ai_profile.config, "OPENAI_API_KEY", "", raising=False)
    out = ai_profile.build_profile(facts={"title": "Booking", "description": GROUND}, post=_Post(), record_usage=lambda *a: None)
    assert out["mode"] == "basic" and out["fallback_reason"] == "no_api_key" and "buyer_phrases" not in out["ai"]


# ── search concepts ──
def _profile(phrases=None, **ai):
    fills = {"summary": "s", "sells": "Online booking software for travel agencies", "ideal_customers": "", "problems_solved": "",
             "geography": {"scope": "worldwide", "places": []}, "competitors": [], "product_terms": []}
    fills.update(ai)
    profile = rj.build_scan_profile(fills)
    if phrases is not None:
        profile["ai"]["buyer_phrases"] = phrases
    return profile


TEMPLATES = ["looking for Online booking software for travel agencies", "need Online booking software for travel agencies",
             "recommend Online booking software for travel agencies", "best Online booking software for travel agencies recommendations",
             "hire Online booking software for travel agencies", "who can build Online booking software for travel agencies",
             "looking to hire someone for Online booking software for travel agencies"]


def test_without_phrases_the_concepts_are_exactly_the_old_ones():
    assert [c["query"] for c in lead_engine.search_concepts(_profile())] == TEMPLATES
    assert [c["query"] for c in lead_engine.search_concepts(_profile([]))] == TEMPLATES
    assert [c["query"] for c in lead_engine.search_concepts({"user": {"sells": "plumbing"}})][:1] == ["looking for plumbing"]


def test_with_phrases_they_come_first_then_templates_fill_the_rest_up_to_the_limit():
    qs = [c["query"] for c in lead_engine.search_concepts(_profile(PHRASES))]
    assert qs[:8] == PHRASES and qs[8:] == TEMPLATES[:4] and len(qs) == 12
    assert {c["type"] for c in lead_engine.search_concepts(_profile(PHRASES))[:8]} == {"buyer_intent"}


def test_phrases_are_never_padded_with_invented_ones_and_a_duplicate_template_is_not_repeated():
    qs = [c["query"] for c in lead_engine.search_concepts(_profile([TEMPLATES[0], PHRASES[0]]))]
    assert qs[0] == TEMPLATES[0] and qs[1] == PHRASES[0] and qs.count(TEMPLATES[0]) == 1


def test_a_claimed_account_profile_never_carries_the_phrases():
    p = rj.build_scan_profile(dict(GOOD, buyer_phrases=PHRASES))
    assert "buyer_phrases" not in p["ai"]


# ── the guest-only query cap ──
class _Search:
    def __init__(self):
        self.queries = None

    def __call__(self, queries, since_days, limit):
        self.queries = list(queries)
        return []


def _twelve():
    return [{"id": f"c{i}", "type": "t", "query": f"query number {i} about travel", "keywords": []} for i in range(12)]


def test_connectors_keep_six_queries_by_default_so_the_signed_in_flow_is_unchanged(monkeypatch):
    s = _Search()
    lead_connectors.StoredRedditConnector(s).fetch(_twelve(), 30, 100)
    assert len(s.queries) == 6
    seen = {}
    monkeypatch.setattr(lead_connectors.hackernews_live, "fetch", lambda qs, **kw: (seen.update(q=list(qs)) or ([], {"state": "empty"})))
    lead_connectors.HackerNewsConnector(now=NOW).fetch(_twelve(), 30, 100)
    assert len(seen["q"]) == 6


def test_a_raised_cap_applies_to_that_instance_only(monkeypatch):
    s, other = _Search(), _Search()
    a, b = lead_connectors.StoredRedditConnector(s), lead_connectors.StoredRedditConnector(other)
    a.max_queries = 12
    a.fetch(_twelve(), 30, 100)
    b.fetch(_twelve(), 30, 100)
    assert len(s.queries) == 12 and len(other.queries) == 6


@pytest.mark.parametrize("value,expected", [(None, 12), ("6", 6), ("12", 12), ("99", 12), ("0", 1), ("-3", 1), ("abc", 12)])
def test_the_guest_cap_is_configurable_and_clamped(monkeypatch, value, expected):
    if value is not None:
        monkeypatch.setenv("GUEST_REPORT_MAX_QUERIES", value)
    assert rj.max_queries() == expected


# ── the job: phrases reach the scan, reasons are recorded, zero stays zero ──
AI = {"mode": "ai", "label": None, "model": "m", "attempts": 1, "usage": {"input_tokens": 100, "output_tokens": 40}, "fallback_reason": None,
      "ai": dict(GOOD, buyer_phrases=PHRASES)}


class _Conn:
    def __init__(self, key="reddit", label="Reddit"):
        self.key, self.label = key, label


def _store():
    s = gr.GuestReportStore(FakeCollection(), FakeCollection())
    s.ensure_indexes()
    return s


def _run(sources, probe=None, ai=AI, key_present=True, monkeypatch=None, leads=None):
    s = _store()
    rid = s.create("g1", "url", domain="travel.example", now=NOW)["report_id"]
    seen = {}
    conns = [_Conn()]

    def scan(profile, connectors, **kw):
        seen.update(profile=profile, connectors=connectors, kw=kw)
        return {"leads": leads or [], "counts": {"retrieved": sum(x.get("retrieved", 0) for x in sources)},
                "coverage": {"status": "partial", "sources": sources}}
    d = rj.Deps(store=s, analyze=lambda url: {"status": "analyzed", "facts": {"title": "T", "description": GROUND}},
                build_ai=lambda facts=None, description=None: dict(ai), scan=scan, connectors=lambda: (["reddit"], conns),
                track=lambda *a, **k: None, now=lambda: NOW, probe=probe or (lambda days, now: "has_candidates"))
    assert rj.run(rid, d) is True
    return s.get(rid), seen, conns


def _src(key="reddit", state="searched", retrieved=0, detail=""):
    return {"key": key, "label": key.title(), "state": state, "retrieved": retrieved, "detail": detail}


def test_the_job_gives_the_scan_the_phrases_and_this_reports_connectors_the_raised_cap():
    doc, seen, conns = _run([_src(retrieved=5)])
    assert seen["profile"]["ai"]["buyer_phrases"] == PHRASES and conns[0].max_queries == 12
    assert "buyer_phrases" in doc["ai"]["profile"]                      # kept on the report so a zero can be explained
    assert [c["query"] for c in lead_engine.search_concepts(seen["profile"])][:8] == PHRASES


def test_a_basic_profile_job_scans_exactly_as_before():
    basic = dict(AI, mode="basic", label="basic understanding", ai={k: v for k, v in AI["ai"].items() if k != "buyer_phrases"})
    doc, seen, _ = _run([_src(retrieved=5)], ai=basic)
    assert "buyer_phrases" not in seen["profile"]["ai"]


@pytest.mark.parametrize("src,probe_result,expected", [
    (_src(), "no_vectors", "no_vectors"),
    (_src(), "none_in_window", "none_in_window"),
    (_src(), "dates_not_datetime", "dates_not_datetime"),
    (_src(), "has_candidates", "no_matches"),
    (_src(), "garbage", "unknown"),
    (_src("hackernews"), "no_vectors", "no_matches"),
    (_src(retrieved=4), "no_vectors", None),
    (_src(state="failed", detail="The search did not finish within 30 seconds."), "x", "timed_out"),
    (_src(state="failed", detail="The stored Reddit conversations could not be read."), "x", "source_failed"),
    (_src("hackernews", state="unavailable"), "x", "rate_limited_or_unavailable"),
    (_src(state="not_searched"), "x", "not_searched"),
])
def test_empty_source_reasons(src, probe_result, expected):
    assert rj.source_reason(src, lambda days, now: probe_result, NOW, key_present=True) == expected


def test_no_embedding_key_is_named_and_the_database_is_not_asked():
    def boom(days, now):
        raise AssertionError("must not probe without a key")
    assert rj.source_reason(_src(), boom, NOW, key_present=False) == "no_embedding_key"


def test_a_failing_probe_records_unknown_and_never_breaks_the_report():
    def boom(days, now):
        raise RuntimeError("mongodb://user:pw@host/db is down")
    assert rj.source_reason(_src(), boom, NOW, key_present=True) == "unknown"
    doc, _, _ = _run([_src(), _src("hackernews", retrieved=3)], probe=boom)
    assert doc["status"] == "done" and doc["counts"]["sources"][0]["reason"] == "unknown"
    assert "pw@host" not in json.dumps(doc["counts"], default=str)


def test_the_reason_is_stored_on_the_report_only_where_a_source_was_empty(monkeypatch):
    monkeypatch.setattr(rj.config, "OPENAI_API_KEY", "k", raising=False)
    doc, _, _ = _run([_src(), _src("hackernews", retrieved=3)], probe=lambda d, n: "none_in_window")
    rows = {r["key"]: r for r in doc["counts"]["sources"]}
    assert rows["reddit"]["reason"] == "none_in_window" and "reason" not in rows["hackernews"]
    assert set(rows["hackernews"]) == {"key", "label", "state", "retrieved"}      # the existing fields are exactly as before


def test_zero_qualified_leads_stays_an_honest_zero_and_nothing_is_padded(monkeypatch):
    monkeypatch.setattr(rj.config, "OPENAI_API_KEY", "k", raising=False)
    doc, _, _ = _run([_src(), _src("hackernews")], probe=lambda d, n: "no_vectors")
    assert doc["status"] == "done" and doc["counts"]["qualified"] == 0 and doc["leads"] == []
    view = report_page.build_view(doc, now=NOW)
    assert view["state"] == "few" and view["total"] == 0 and view["leads"] == [] and view["locked"] == 0


# ── the probe itself: read-only, bounded ──
class _Coll:
    def __init__(self, answers):
        self.answers, self.calls = list(answers), []

    def find_one(self, flt, proj=None, **kw):
        self.calls.append((flt, proj, kw))
        return self.answers.pop(0)

    def __getattr__(self, name):                       # any write or aggregation method would land here and fail the test
        raise AssertionError("the probe must only read: " + name)


@pytest.mark.parametrize("answers,expected,calls", [
    ([None], "no_vectors", 1),
    ([{"_id": 1}, {"_id": 2}], "has_candidates", 2),
    ([{"_id": 1}, None, {"_id": 3}], "dates_not_datetime", 3),
    ([{"_id": 1}, None, None], "none_in_window", 3),
])
def test_default_probe_reads_only_with_a_time_bound(monkeypatch, answers, expected, calls):
    coll = _Coll(answers)
    monkeypatch.setitem(sys.modules, "database", types.SimpleNamespace(signals_collection=coll))
    assert rj.default_probe(30, NOW) == expected
    assert len(coll.calls) == calls and all(kw.get("max_time_ms") == rj.PROBE_MAX_MS for _, _, kw in coll.calls)
