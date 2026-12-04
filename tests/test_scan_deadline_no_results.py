"""
tests/test_scan_deadline_no_results.py — a search that hits its time limit with NO evidence is INCOMPLETE, never a completed
"No Results" answer. The real stream_answer runs (retrieval, the model, the database are mocked).

  * first deadline with no evidence  -> turn left unanswered (not failed), no model call, scan not cancelled at once;
  * a reload after the late scan filled the cache -> a normal answer from the evidence;
  * a repeated deadline              -> the honest "incomplete" answer, no model call, never counted;
  * a scan that COMPLETES with zero  -> the genuine "No Results" answer, unchanged;
  * evidence in hand at the deadline -> unchanged (answered from it, scan cancelled).
"""
import json
import sys
import threading
import types

import pytest

from tests.test_active_intent_workflow import EMAIL, HIST_ROW, NOT_LEAD, _Req, seed_stream_message, rs  # noqa: F401
from tests.test_reddit_live import on  # noqa: F401
from tests.test_reliability_ux_perf import app_env, env  # noqa: F401

NO_RESULTS_ANSWER = {"format": "no_results", "searched": {"query": "q", "platforms": [], "time_window": None},
                     "message": "No posts matched.", "likely_reason": "none", "suggested_actions": []}


def drive(app_env, monkeypatch, *, evidence, response_timeout=2, msg_over=None, cached=None, answer=None, record=None):
    lg, idx, rt, chats, state = app_env
    rs._common_stubs(app_env, monkeypatch)
    monkeypatch.setattr(sys.modules["flintel"], "calculate_search_progress_percent", lambda *a, **k: 1, raising=False)
    monkeypatch.setattr(rt, "get_owner", lambda request: (EMAIL, "email"))
    pools, releases = [], []
    monkeypatch.setattr(rt, "get_evidence_with_topup", evidence)
    monkeypatch.setattr(rt, "get_matched_signals", lambda *a, **k: [])
    monkeypatch.setattr(rt, "analyze_with_claude",
                        lambda q, pool, extra_context=None: pools.append(list(pool)) or json.dumps(answer or rs.ANSWER))
    monkeypatch.setattr(rt, "get_cached_topic_evidence", lambda cid, tk: cached)
    if cached:
        monkeypatch.setattr(rt, "usable_cached_posts", lambda doc, *a, **k: list(doc["posts"]))
    real_release = rt._release_scan_handle
    monkeypatch.setattr(rt, "_release_scan_handle", lambda h, cancel: releases.append(bool(cancel)) or real_release(h, cancel))
    if record is not None:
        monkeypatch.setattr(rt, "record_scan_timeout", record)
    seed_stream_message(chats, "s1", query=NOT_LEAD, **(msg_over or {}))
    monkeypatch.setattr(rt, "StreamingResponse", lambda gen, **kw: types.SimpleNamespace(body_iterator=gen))
    monkeypatch.setattr(rt, "STREAM_CHUNK_DELAY_SECONDS", 0, raising=False)
    monkeypatch.setattr(rt, "RESPONSE_TIMEOUT", response_timeout, raising=False)
    monkeypatch.setattr(rt.config, "NONBLOCKING_STREAM_ENABLED", True, raising=False)
    monkeypatch.setattr(rt, "strict_intent_mode", lambda: False)
    monkeypatch.setattr(rt, "get_scan_status", lambda *a, **k: {"complete": True})
    events = []
    for line in rt.stream_answer(_Req(), "s1", "find crm buyers").body_iterator:
        if isinstance(line, str) and line.startswith("data:"):
            try:
                events.append(json.loads(line[5:].strip()))
            except ValueError:
                pass
    msg = chats.docs[("s1", EMAIL)]["messages"][0]
    return events, pools, releases, msg


@pytest.fixture
def slow_scan():
    """A scan that outlives the deadline; `finish(rows)` is the late completion."""
    gate, box = threading.Event(), {"rows": []}

    def evidence(**kw):
        gate.wait(20)
        return [dict(r) for r in box["rows"]]

    def finish(rows):
        box["rows"] = rows
        gate.set()
    yield evidence, finish
    gate.set()


def test_first_deadline_with_no_evidence_is_not_a_no_results_answer(app_env, on, monkeypatch, slow_scan):
    evidence, finish = slow_scan
    events, pools, releases, msg = drive(app_env, monkeypatch, evidence=evidence)
    assert pools == []                                              # no model call from nothing
    assert not [e for e in events if e.get("done") or e.get("delta")]
    assert [e for e in events if e.get("error") == "search still running"]
    assert msg["claude_answer"] is None and msg["results"] is None   # unanswered, so a reload can still answer it
    assert not msg.get("failed_at") and not msg.get("cancelled_at")  # not failed, not stopped
    assert msg["scan_timeouts"] == 1
    assert releases == [True]                                        # released as before; a scan already past retrieval still writes the cache
    finish([])


def test_a_reload_after_the_late_scan_filled_the_cache_answers_from_the_evidence(app_env, on, monkeypatch, slow_scan):
    evidence, finish = slow_scan
    drive(app_env, monkeypatch, evidence=evidence)                  # the first stream defers
    finish([HIST_ROW] * 3)
    events, pools, _r, msg = drive(app_env, monkeypatch, evidence=lambda **kw: [dict(HIST_ROW)] * 3, msg_over={"scan_timeouts": 1})
    done = [e for e in events if e.get("done")]
    assert len(pools) == 1 and len(pools[0]) == 3
    assert len(done) == 1 and done[0]["results"]                     # a normal completed answer
    assert "incomplete" not in (msg["claude_answer"] or "")


def test_a_repeated_deadline_saves_the_honest_incomplete_answer(app_env, on, monkeypatch, slow_scan):
    evidence, finish = slow_scan
    events, pools, _r, msg = drive(app_env, monkeypatch, evidence=evidence, msg_over={"scan_timeouts": 1})
    ans = json.loads(msg["claude_answer"])
    assert pools == []                                              # still no model call
    assert ans["answer_status"] == "incomplete" and ans["incomplete_reason"] == "scan_deadline"
    assert "no matching posts exist" in ans["message"].lower() or "does not mean" in ans["message"].lower()
    done = [e for e in events if e.get("done")]
    assert len(done) == 1 and done[0]["results"] == []              # (the results save itself is stubbed by this suite)
    finish([])


def test_if_the_deferral_cannot_be_recorded_the_turn_is_still_answered_not_looped(app_env, on, monkeypatch, slow_scan):
    evidence, finish = slow_scan
    _e, pools, _r, msg = drive(app_env, monkeypatch, evidence=evidence, record=lambda *a, **k: False)
    assert pools == [] and json.loads(msg["claude_answer"])["answer_status"] == "incomplete"
    finish([])


def test_a_scan_that_completes_with_zero_results_is_still_a_genuine_no_results(app_env, on, monkeypatch):
    events, pools, _r, msg = drive(app_env, monkeypatch, evidence=lambda **kw: [], response_timeout=30, answer=NO_RESULTS_ANSWER)
    ans = json.loads(msg["claude_answer"])
    assert len(pools) == 1 and pools[0] == []                       # the normal path: the model was asked with an empty pool
    assert ans["format"] == "no_results" and ans.get("answer_status") != "incomplete"
    assert "scan_timeouts" not in msg
    assert [e for e in events if e.get("done")]


def test_evidence_in_hand_at_the_deadline_is_unchanged(app_env, on, monkeypatch, slow_scan):
    evidence, finish = slow_scan
    cached = {"posts": [dict(HIST_ROW)] * 2, "strict_mode": False}
    events, pools, releases, msg = drive(app_env, monkeypatch, evidence=evidence, cached=cached)
    assert len(pools) == 1 and len(pools[0]) == 2                   # answered from the cached evidence
    assert releases == [True]                                       # and the scan is cancelled at the deadline, as before
    assert "scan_timeouts" not in msg and [e for e in events if e.get("done")]
    finish([])


def test_the_incomplete_answer_is_not_rewritten_by_the_no_results_enrichment(app_env):
    from logics import scan_incomplete_answer_envelope, enrich_no_results_answer
    raw = scan_incomplete_answer_envelope()
    assert enrich_no_results_answer(raw, "q", "all", None, None, [], coverage_fn=lambda: [{"source": "x", "total": 0}]) == raw
