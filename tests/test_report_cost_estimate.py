"""tests/test_report_cost_estimate.py - the per-report token and cost ESTIMATE, from a run with a MOCKED model reply and MOCKED prices.
Nothing here measures real tokens or real cost: usage numbers are what the fake reply says, rates are what this test sets. Run with -s to see the table."""
import pytest

import guest_report as gr
import report_job as rj
import usage_meter
from tests.guest_report_fakes import FakeCollection
from tests.test_ai_profile import FACTS, GOOD, _Post, _resp
from tests.test_report_job import NOW, _Conn, lead

MOCK_RATES = {"in": 0.25, "out": 2.00}                    # USD per 1M tokens: made up for this test


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    import ai_profile
    monkeypatch.setenv("GUEST_REPORT_IP_SALT", "a-test-salt-that-is-long-enough")
    monkeypatch.setattr(ai_profile.config, "OPENAI_API_KEY", "test-key", raising=False)
    monkeypatch.setattr(ai_profile.config, "OPENAI_RESPONSES_URL", "https://example.invalid/v1/responses", raising=False)
    monkeypatch.setattr(ai_profile.config, "LLM_MODEL", "mock-model", raising=False)
    monkeypatch.setattr(usage_meter, "_get_rates", lambda model: (MOCK_RATES["in"], MOCK_RATES["out"]))
    gr._logged.clear()


def _run(usage_pairs):
    import ai_profile
    s = gr.GuestReportStore(FakeCollection(), FakeCollection())
    s.ensure_indexes()
    rid = s.create("g1", "url", domain="acme.com", now=NOW)["report_id"]
    post = _Post(*[_resp(GOOD, usage=u) for u in usage_pairs])
    d = rj.Deps(store=s, analyze=lambda url: {"status": "analyzed", "facts": FACTS},
                build_ai=lambda facts=None, description=None: ai_profile.build_profile(facts=facts, description=description, post=post, record_usage=lambda *a: None),
                scan=lambda profile, conns, **kw: {"leads": [lead()], "counts": {"retrieved": 3}, "coverage": {"status": "complete", "sources": []}},
                connectors=lambda: (["hackernews"], [_Conn()]), track=lambda *a, **k: None, now=lambda: NOW)
    assert rj.run(rid, d) is True
    return s.get(rid)["usage"]


@pytest.mark.parametrize("name,usage_pairs", [("typical (1 call, 1800 in / 450 out)", [(1800, 450)]), ("large site (1 call, 6000 in / 900 out)", [(6000, 900)])])
def test_per_report_tokens_and_estimated_cost_with_mocked_prices(name, usage_pairs, capsys):
    u = _run(usage_pairs)
    tin, tout = sum(p[0] for p in usage_pairs), sum(p[1] for p in usage_pairs)
    expect = round(MOCK_RATES["in"] * tin / 1e6 + MOCK_RATES["out"] * tout / 1e6, 6)
    assert (u["input_tokens"], u["output_tokens"], u["calls"]) == (tin, tout, len(usage_pairs)) and u["cost_estimate_usd"] == expect
    with capsys.disabled():
        print(f"\nCOST-ESTIMATE [MOCKED model reply, MOCKED prices in={MOCK_RATES['in']}/1M out={MOCK_RATES['out']}/1M] {name}: "
              f"input={u['input_tokens']} output={u['output_tokens']} calls={u['calls']} -> ${u['cost_estimate_usd']:.6f} per report "
              f"(model call only: no connector, hosting or database cost; NOT a measurement)")
