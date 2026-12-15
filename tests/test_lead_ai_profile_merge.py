"""tests/test_lead_ai_profile_merge.py - profile["ai"] fills only what the user left empty (lead_intent.effective_user), and the lead engine
works from it. Synthetic evaluation data (evaluation/lead_eval_data.py): this shows the engine treats AI-derived facts like typed ones; it says
NOTHING about how good a real model's facts are or about real-world accuracy. No network, no database."""
import sys
from datetime import timedelta
from pathlib import Path

import business_profile as bp
import lead_engine
import lead_intent

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "evaluation"))
import lead_eval_data as data  # noqa: E402
import run_lead_eval as ev  # noqa: E402

AI = {"sells": "AI sells text for stores", "ideal_customers": "AI audience", "problems_solved": "AI problems", "product_terms": ["AI term"],
      "competitors": ["AI competitor"], "geography": {"scope": "city", "places": ["Leeds"]}, "exclusions": ["should-never-be-used"], "summary": "s"}


def test_a_profile_without_an_ai_block_is_returned_unchanged_the_same_object():
    user = {"sells": "x" * 12}
    assert lead_intent.effective_user({"user": user}) is user
    assert lead_intent.effective_user({"user": user, "ai": {}}) is user
    assert lead_intent.effective_user({"user": user, "ai": "junk"}) is user
    assert lead_intent.effective_user(None) == {} and lead_intent.effective_user({}) == {}


def test_user_typed_facts_always_win_and_ai_only_fills_gaps():
    user = {"sells": "typed offer for boilers", "ideal_customers": "", "competitors": ["TypedCo"], "geography": {"scope": "worldwide", "places": []}}
    eff = lead_intent.effective_user({"user": user, "ai": AI})
    assert eff["sells"] == "typed offer for boilers" and eff["competitors"] == ["TypedCo"]       # typed: untouched
    assert eff["ideal_customers"] == "AI audience" and eff["problems_solved"] == "AI problems" and eff["product_terms"] == ["AI term"]   # gaps: filled
    assert eff["geography"] == {"scope": "worldwide", "places": []}                                # an explicit user geography is never replaced
    assert user["ideal_customers"] == "" and "problems_solved" not in user                         # the user's own dict is not modified


def test_ai_facts_never_add_exclusions_and_geography_fills_only_when_absent():
    eff = lead_intent.effective_user({"user": {}, "ai": AI})
    assert "exclusions" not in eff and eff["geography"] == {"scope": "city", "places": ["Leeds"]}


def test_search_concepts_use_both_and_user_words_win():
    only_ai = lead_engine.search_concepts({"user": {}, "ai": {"sells": "boiler repair for homeowners", "ideal_customers": "homeowners",
                                                              "geography": {"scope": "city", "places": ["Leeds"]}}, "derived": {}})
    assert only_ai and any("boiler repair" in c["query"] and "Leeds" in c["query"] for c in only_ai)
    mixed = lead_engine.search_concepts({"user": {"sells": "we install heat pumps"}, "ai": {"sells": "boiler repair"}, "derived": {}})
    assert any("heat pump" in c["query"] for c in mixed) and not any("boiler" in c["query"] for c in mixed)


def test_signature_from_ai_facts_matches_the_one_from_the_same_typed_facts():
    spec = next(iter(data.BUSINESSES.values()))
    user, errors = bp.validate(spec)
    assert not errors
    typed = lead_intent.signature({"user": user})
    fills = {k: user.get(k) for k in ("sells", "ideal_customers", "problems_solved", "geography", "competitors", "product_terms")}
    got = lead_intent.signature({"user": {}, "ai": fills})
    assert got["offer"] == typed["offer"] and got["identifiers"] == typed["identifiers"] and got["problems"] == typed["problems"]


def test_an_ai_only_profile_gives_the_same_labels_as_the_same_facts_typed_by_a_user_on_every_synthetic_item():
    total = same = 0
    for biz, spec in data.BUSINESSES.items():
        user, errors = bp.validate(spec)
        assert not errors
        fills = {k: user.get(k) for k in ("sells", "ideal_customers", "problems_solved", "geography", "competitors", "product_terms")}
        typed_profile = bp.build(user)
        eff = lead_intent.effective_user({"user": {}, "ai": fills})
        ai_profile = {"user": {}, "ai": fills, "derived": bp.derive_terms(eff), "website": {}, "version": 1}
        recs = []
        for n, it in enumerate(i for i in data.items() if i["biz"] == biz):
            recs.append({"title": it["title"], "post_text": it["body"], "post_url": f"https://www.reddit.com/r/t/comments/e{n}x/x/", "platform": "reddit",
                         "author": f"u{n}", "published_at": (ev.NOW - timedelta(days=it["days"])).isoformat()})
        a = {l["url"]: l["label"] for l in lead_engine.run_scan(typed_profile, [ev._Conn(recs)], now=ev.NOW)["leads"]}
        b = {l["url"]: l["label"] for l in lead_engine.run_scan(ai_profile, [ev._Conn(recs)], now=ev.NOW)["leads"]}
        for url in set(a) | set(b):
            total += 1
            same += a.get(url) == b.get(url)
    assert total > 100 and same == total


def test_without_the_ai_block_the_whole_synthetic_evaluation_is_unchanged():
    """The headline numbers of run_lead_eval.py (profiles with user facts only) must not move: the merge adds nothing when there is no ai block.
    Pinned to what origin/main produced BEFORE the merge existed (124 true positives, 8 false negatives, 1 false positive of 234 synthetic items)."""
    m = ev.metrics(ev.evaluate(lead_engine))
    assert (m["tp"], m["fn"], m["fp"]) == (124, 8, 1)
