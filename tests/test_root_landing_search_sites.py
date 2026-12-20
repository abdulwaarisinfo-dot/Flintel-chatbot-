"""tests/test_root_landing_search_sites.py - (ROOT LANDING) the "back to the chat home" redirects inside POST /search and its two helpers:
"/" with ROOT_LANDING_ENABLED off (exactly as before), "/chat" with it on. Each site is reached by making the chat write fail (the code's own
fallback), with search credits off so the route's own branch answers. Real routes.search on the credit-route harness (mongomock); the router model is faked."""
import sys
from types import SimpleNamespace

import pytest

from tests.test_answer_persistence import env  # noqa: F401
from tests.test_search_credit_routes import CHAT_ROUTER, KEY1, SEARCH_ROUTER, app, flat_cost  # noqa: F401

STATES = [(False, "/"), (True, "/chat")]
EVIDENCE = {"url": "https://example.com", "structured_evidence": {"title": "Acme"}, "evidence_quality": "good"}


def _boom(*a, **k):
    raise RuntimeError("chat store down")


@pytest.fixture
def harness(app, flat_cost, monkeypatch):
    rt = app["rt"]
    monkeypatch.setattr(rt, "add_search_to_chat", _boom)
    monkeypatch.setattr(app["idx"], "add_search_to_chat", _boom)
    monkeypatch.setattr(rt, "add_chat_message_to_chat", _boom)
    monkeypatch.setattr(rt, "_credit_store", lambda: None)      # credits off: with credits on, a failed write ends in _credit_decision_response (tested below)
    app["switch"] = lambda on: monkeypatch.setattr(rt.config, "ROOT_LANDING_ENABLED", on, raising=False)
    return app


@pytest.mark.parametrize("state,want", STATES)
def test_normal_search(harness, state, want):
    harness["switch"](state)
    r = harness["send"]("Find people looking for a CRM for small teams", submit_key=KEY1)
    assert r.status_code == 303 and r.headers["location"] == want


@pytest.mark.parametrize("state,want", STATES)
def test_chat_type_message(harness, state, want):
    harness["switch"](state)
    harness["state"]["router"] = CHAT_ROUTER
    r = harness["send"]("Find people looking for a CRM for small teams", submit_key=KEY1)
    assert r.status_code == 303 and r.headers["location"] == want


@pytest.mark.parametrize("state,want", STATES)
def test_website_only_search(harness, monkeypatch, state, want):
    harness["switch"](state)
    rt = harness["rt"]
    harness["state"]["router"] = dict(SEARCH_ROUTER, website_only=True)
    monkeypatch.setattr(rt, "get_or_fetch_website_evidence", lambda *a, **k: dict(EVIDENCE))
    monkeypatch.setattr(rt, "generate_keywords_for_website_request", lambda *a, **k: {"keywords": ["acme crm"], "match_phrases": None})
    r = harness["send"]("https://example.com", submit_key=KEY1)
    assert r.status_code == 303 and r.headers["location"] == want


@pytest.mark.parametrize("state,want", STATES)
def test_topic_mismatch_reply(harness, monkeypatch, state, want):
    harness["switch"](state)
    rt = harness["rt"]
    wi = rt.website_intelligence
    harness["state"]["router"] = dict(SEARCH_ROUTER, url_ask_type="specific_topic")         # BEHAVIOR 3: a named topic next to the link
    monkeypatch.setattr(rt, "get_or_fetch_website_evidence", lambda *a, **k: dict(EVIDENCE, combined_text="Acme sells CRM software."))
    monkeypatch.setattr(wi, "check_topic_matches_website", lambda *a, **k: {"topic_matches_website": False}, raising=False)
    monkeypatch.setattr(wi, "format_structured_summary_for_answer", lambda *a, **k: None, raising=False)
    monkeypatch.setattr(wi, "build_topic_mismatch_reply", lambda *a, **k: "That topic does not match this website.", raising=False)
    r = harness["send"]("find people who want dog food https://example.com", submit_key=KEY1)
    assert r.status_code == 303 and r.headers["location"] == want


@pytest.mark.parametrize("state,want", STATES)
def test_plain_reply_helper(harness, state, want):
    harness["switch"](state)
    r = harness["rt"]._save_plain_reply_and_redirect("c1", "o1", "q", "a")
    assert r.status_code == 303 and r.headers["location"] == want


@pytest.mark.parametrize("state,want", STATES)
def test_credit_decision_redirect_without_a_chat(harness, state, want):
    harness["switch"](state)
    for kind in ("done", "redirect"):
        r = harness["rt"]._credit_decision_response(None, SimpleNamespace(kind=kind, chat_id=None), "q")
        assert r.status_code == 303 and r.headers["location"] == want
