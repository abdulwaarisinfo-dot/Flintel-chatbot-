"""tests/test_guest_report_model.py - which model the guest-report profile call uses, and how a 404 model_not_found is handled. A MOCKED model and a fake
transport: no network, no real key. Nothing here may change the model any other feature uses."""
import json
import logging

import httpx
import pytest

import ai_profile
import intent_classifier
from tools import llm_probe

SECRET = "sk-PLANTED-SECRET-abcdef123456"
FACTS = {"title": "Acme Plumbing", "description": "We repair boilers and fix leaking pipes for homeowners.", "headings": ["Boiler repair"]}
GOOD = {"summary": "A plumbing company that repairs boilers.", "sells": "Boiler repair and emergency plumbing for homeowners",
        "ideal_customers": "homeowners", "problems_solved": "broken boilers, leaking pipes",
        "geography": {"scope": "worldwide", "places": []}, "competitors": [], "product_terms": ["boiler repair"]}


def _resp(obj):
    return {"id": "r", "status": "completed", "usage": {"input_tokens": 10, "output_tokens": 5},
            "output": [{"type": "message", "content": [{"type": "output_text", "text": json.dumps(obj)}]}]}


def not_found(model="bad-model"):
    req = httpx.Request("POST", "https://api.openai.com/v1/responses")
    body = {"error": {"message": f"The model `{model}` does not exist or you do not have access to it. key {SECRET}", "type": "invalid_request_error",
                      "code": "model_not_found", "param": None}}
    return httpx.HTTPStatusError("404 " + SECRET, request=req, response=httpx.Response(404, content=json.dumps(body), request=req))


class _Post:
    def __init__(self, *responses):
        self.responses, self.calls, self.payloads, self.urls = list(responses), 0, [], []

    def __call__(self, url, headers, payload, timeout):
        self.calls += 1
        self.payloads.append(payload)
        self.urls.append(url)
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setattr(ai_profile.config, "OPENAI_API_KEY", SECRET, raising=False)
    monkeypatch.setattr(ai_profile.config, "OPENAI_RESPONSES_URL", "https://example.invalid/v1/responses", raising=False)
    monkeypatch.setattr(ai_profile.config, "LLM_MODEL", "product-model", raising=False)
    monkeypatch.setattr(ai_profile.config, "REDDIT_LIVE_MODEL", "", raising=False)
    monkeypatch.delenv("GUEST_REPORT_LLM_MODEL", raising=False)
    monkeypatch.delenv("GUEST_REPORT_LLM_ENABLED", raising=False)
    ai_profile._model_logged.clear()


def _build(post):
    return ai_profile.build_profile(facts=FACTS, post=post, record_usage=lambda *a: None, sleep=lambda s: None)


# ── which model is used ──
def test_without_an_override_the_product_wide_model_is_used():
    assert ai_profile.model_name() == "product-model" == ai_profile.build_payload("x")["model"]


@pytest.mark.parametrize("value", ["gpt-5-mini", "gpt-4.1-mini", "o4-mini", "ft:gpt-4o-mini:org:name:id", "gpt-5-mini-2025-08-07", "  gpt-5-mini  "])
def test_an_override_is_used_for_the_request_that_is_actually_sent(monkeypatch, value):
    monkeypatch.setenv("GUEST_REPORT_LLM_MODEL", value)
    post = _Post(_resp(GOOD))
    out = _build(post)
    assert post.payloads[0]["model"] == value.strip() and out["model"] == value.strip() and out["mode"] == "ai"


def test_the_override_changes_nothing_else_the_endpoint_the_schema_and_the_parameters_are_the_same(monkeypatch):
    base = ai_profile.build_payload("same text")
    monkeypatch.setenv("GUEST_REPORT_LLM_MODEL", "another-model")
    over = ai_profile.build_payload("same text")
    assert {k: v for k, v in over.items() if k != "model"} == {k: v for k, v in base.items() if k != "model"}
    assert over["text"]["format"]["type"] == "json_schema" and over["text"]["format"]["strict"] is True
    post = _Post(_resp(GOOD))
    _build(post)
    assert post.urls == ["https://example.invalid/v1/responses"]


def test_the_override_does_not_change_the_model_other_features_use(monkeypatch):
    monkeypatch.setenv("GUEST_REPORT_LLM_MODEL", "guest-only-model")
    assert ai_profile.config.LLM_MODEL == "product-model"
    assert intent_classifier.build_payload("a query")["model"] == "product-model"


@pytest.mark.parametrize("bad", ["", "   ", "has space", "quote\"d", "x" * 41, "bad/slash", "-leading", "line\nbreak", SECRET, "model-" + SECRET])
def test_an_empty_or_invalid_override_is_ignored_and_never_logged(monkeypatch, caplog, bad):
    caplog.set_level(logging.ERROR, logger="flintel")
    monkeypatch.setenv("GUEST_REPORT_LLM_MODEL", bad)
    assert ai_profile.model_name() == "product-model"
    assert SECRET not in caplog.text and (bad.strip() == "" or "GUEST_REPORT_LLM_MODEL" in caplog.text)


def test_an_invalid_override_is_reported_once_not_on_every_call(monkeypatch, caplog):
    caplog.set_level(logging.ERROR, logger="flintel")
    monkeypatch.setenv("GUEST_REPORT_LLM_MODEL", "has space")
    for _ in range(5):
        ai_profile.model_name()
    assert caplog.text.count("invalid model id") == 1


# ── the 404 ──
def test_a_404_model_not_found_is_one_call_no_retry_and_falls_back_to_the_basic_profile(caplog):
    caplog.set_level(logging.WARNING, logger="flintel")
    post = _Post(not_found("product-model"), not_found("product-model"))
    out = _build(post)
    assert post.calls == 1 and out["attempts"] == 1 and out["mode"] == "basic" and out["fallback_reason"] == "model_call_failed:HTTPStatusError:404"
    assert out["ai"]["sells"]                                         # the report still gets a (basic) understanding


def test_the_404_log_names_the_status_code_model_and_the_variable_to_set_but_no_secret_or_body(caplog):
    caplog.set_level(logging.WARNING, logger="flintel")
    _build(_Post(not_found("product-model")))
    text = caplog.text
    warning = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    hint = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert len(warning) == 1 and "status=404" in warning[0] and "code=model_not_found" in warning[0] and "model=product-model" in warning[0]
    assert len(hint) == 1 and "model=product-model" in hint[0] and "GUEST_REPORT_LLM_MODEL" in hint[0] and "tools/llm_probe.py" in hint[0]
    assert SECRET not in text and "does not exist or you do not have access" not in text


def test_the_404_log_shows_the_override_when_one_is_set(monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger="flintel")
    monkeypatch.setenv("GUEST_REPORT_LLM_MODEL", "my-guest-model")
    _build(_Post(not_found("my-guest-model")))
    assert "model=my-guest-model" in caplog.text and "model=product-model" not in caplog.text


def test_a_model_name_that_looks_like_a_key_is_never_logged(monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger="flintel")
    monkeypatch.setattr(ai_profile.config, "LLM_MODEL", SECRET, raising=False)       # a key pasted into LLM_MODEL by mistake
    _build(_Post(not_found("x")))
    assert SECRET not in caplog.text and "model=None" in caplog.text


def test_a_different_404_is_not_given_the_model_hint(caplog):
    caplog.set_level(logging.WARNING, logger="flintel")
    req = httpx.Request("POST", "https://x.invalid")
    other = httpx.HTTPStatusError("n", request=req, response=httpx.Response(404, content=json.dumps({"error": {"code": "not_found"}}), request=req))
    _build(_Post(other))
    assert "status=404" in caplog.text and "GUEST_REPORT_LLM_MODEL" not in caplog.text


def test_recovery_after_setting_a_valid_model_the_same_request_succeeds(monkeypatch):
    first = _Post(not_found("product-model"))
    assert _build(first)["mode"] == "basic"
    monkeypatch.setenv("GUEST_REPORT_LLM_MODEL", "working-model")
    second = _Post(_resp(GOOD))
    out = _build(second)
    assert out["mode"] == "ai" and second.payloads[0]["model"] == "working-model" and out["fallback_reason"] is None


# ── the probe tests the same model the app uses ──
def test_the_probe_checks_the_guest_model_not_just_the_product_model(monkeypatch):
    monkeypatch.setenv("GUEST_REPORT_LLM_MODEL", "probe-me")
    sent, lines = [], []
    ok = {"status": 200, "type": None, "code": None, "param": None, "elapsed": 0.1, "failure": None,
          "result": {"response_status": "completed", "incomplete_reason": None, "input_tokens": 1, "output_tokens": 1}}
    llm_probe.main(send=lambda url, h, payload, t: (sent.append(payload), dict(ok))[1], out=lines.append)
    assert [p["model"] for p in sent] == ["probe-me", "probe-me"] and any("model     : probe-me" in l for l in lines)
