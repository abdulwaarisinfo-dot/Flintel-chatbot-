"""tests/test_embedding_failure_core.py - what the REAL get_matched_signals() core leaves in its scan_state when the query embeddings are unusable,
and that lead_connectors.embedding_unusable() tells that apart from a genuine search that scored everything and found nothing.
Uses the existing logics test doubles (tests/test_mysql_read.py): no network, no database, no model. logics.py is NOT modified."""
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests.test_mysql_read import cfg, lg, mdoc, mongo_coll, run  # noqa: E402,F401
import lead_connectors  # noqa: E402


def _calls(lg, monkeypatch):
    seen = []
    real = lg._register_scan_status
    monkeypatch.setattr(lg, "_register_scan_status", lambda *a, **k: (seen.append((a, k)), real(*a, **k))[1])
    return seen


def _run_with_embeddings(lg, monkeypatch, docs, embed):
    monkeypatch.setattr(lg, "signals_collection", mongo_coll(docs))
    monkeypatch.setattr(lg, "generate_query_embeddings_batch", embed)
    state = {}
    out = lg.get_matched_signals(topic_key="lead-scan", keywords=["looking for booking software"], targeting_platform="reddit", scan_state=state)
    return out, state


# ── the failure shapes ──
@pytest.mark.parametrize("embed", [lambda items: None, lambda items: [], lambda items: [[0.0, 0.0, 0.0, 0.0]], lambda items: [[]]],
                         ids=["none", "empty-list", "zero-vector", "empty-vector"])
def test_unusable_embeddings_leave_no_scored_marker_in_scan_state_streaming_path(lg, cfg, monkeypatch, embed):
    seen = _calls(lg, monkeypatch)
    out, state = _run_with_embeddings(lg, monkeypatch, [mdoc("u/1", 0.9)], embed)
    assert out == [] and "sims" not in state
    assert lead_connectors.embedding_unusable(out, state) is True
    # the core's own signal: registered with scored=False (a no-op for a scan with no chat_id, which is why scan_state is the channel read)
    assert any(a[:2] == (None, "lead-scan") and k.get("scored") is False for a, k in seen)
    assert lg._SCAN_STATUS.get((None, "lead-scan")) is None


def test_unusable_embeddings_on_the_non_streaming_path_too(lg, cfg, monkeypatch):
    monkeypatch.setattr(cfg, "STREAMING_SCORE_ENABLED", False)
    out, state = _run_with_embeddings(lg, monkeypatch, [mdoc("u/1", 0.9)], lambda items: None)
    assert out == [] and "sims" not in state and state.get("complete") is True     # the collections WERE read; nothing could be scored
    assert lead_connectors.embedding_unusable(out, state) is True


def test_api_error_timeout_and_missing_client_make_the_batch_embedder_return_none(lg, monkeypatch):
    class Boom:
        class embeddings:
            @staticmethod
            def create(**k): raise TimeoutError("slow")
    monkeypatch.setattr(lg, "_get_openai_client", lambda: Boom)
    assert lg.generate_query_embeddings_batch(["a b c"]) is None                    # timeout
    class Err:
        class embeddings:
            @staticmethod
            def create(**k): raise RuntimeError("api error")
    monkeypatch.setattr(lg, "_get_openai_client", lambda: Err)
    assert lg.generate_query_embeddings_batch(["a b c"]) is None                    # API error
    monkeypatch.setattr(lg, "_get_openai_client", lambda: None)
    assert lg.generate_query_embeddings_batch(["a b c"]) is None                    # no key / no client


# ── a genuine search is NOT an embedding failure ──
def test_a_scored_search_with_no_match_is_not_an_embedding_failure(lg, cfg, monkeypatch):
    from tests.test_mysql_read import Q
    out, state = _run_with_embeddings(lg, monkeypatch, [mdoc("u/1", 0.1), mdoc("u/2", 0.2)], lambda items: [Q for _ in items])      # below the 0.35 threshold
    assert out == [] and "sims" in state
    assert lead_connectors.embedding_unusable(out, state) is False


def test_an_empty_collection_with_working_embeddings_is_not_an_embedding_failure(lg, cfg, monkeypatch):
    from tests.test_mysql_read import Q
    out, state = _run_with_embeddings(lg, monkeypatch, [], lambda items: [Q for _ in items])
    assert out == [] and lead_connectors.embedding_unusable(out, state) is False


def test_a_search_with_matches_is_never_an_embedding_failure(lg, cfg, monkeypatch):
    from tests.test_mysql_read import Q
    out, state = _run_with_embeddings(lg, monkeypatch, [mdoc("u/1", 0.9)], lambda items: [Q for _ in items])
    assert out and lead_connectors.embedding_unusable(out, state) is False


def test_the_predicate_alone(lg):
    f = lead_connectors.embedding_unusable
    assert f([], {}) is True and f([], {"complete": True}) is True
    assert f([], {"sims": {}}) is False and f([], {"sims": {}, "complete": False}) is False
    assert f([], {"complete": False}) is False                       # a cancelled scan is a different condition
    assert f([{"post_url": "u"}], {}) is False and f([], None) is False and f([], "x") is False
