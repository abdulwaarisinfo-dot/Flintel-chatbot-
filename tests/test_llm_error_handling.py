"""tests/test_llm_error_handling.py - the guest-report profile call's HTTP error logging and retry rules, and tools/llm_probe.py. A MOCKED model and a
fake transport: no network, no real key. The planted secret below must never appear in a log line, a stored reason or probe output."""
import json
import logging

import httpx
import pytest

import ai_profile
from tools import llm_probe

SECRET = "sk-PLANTED-SECRET-abcdef123456"
FACTS = {"title": "Acme Plumbing", "description": "We repair boilers and fix leaking pipes for homeowners.", "headings": ["Boiler repair"]}
GOOD = {"summary": "A plumbing company that repairs boilers.", "sells": "Boiler repair and emergency plumbing for homeowners",
        "ideal_customers": "homeowners", "problems_solved": "broken boilers, leaking pipes",
        "geography": {"scope": "worldwide", "places": []}, "competitors": [], "product_terms": ["boiler repair"]}


def _resp(obj):
    return {"id": "r", "status": "completed", "usage": {"input_tokens": 10, "output_tokens": 5},
            "output": [{"type": "message", "content": [{"type": "output_text", "text": json.dumps(obj)}]}]}


def http_error(status, code="invalid_api_key", type_="invalid_request_error", message="Incorrect API key provided: " + SECRET, body=None):
    req = httpx.Request("POST", "https://api.openai.com/v1/responses")
    content = body if body is not None else json.dumps({"error": {"message": message, "type": type_, "code": code, "param": None}})
    return httpx.HTTPStatusError("boom " + SECRET, request=req, response=httpx.Response(status, content=content, request=req))


class _Post:
    def __init__(self, *responses):
        self.responses, self.calls = list(responses), 0

    def __call__(self, url, headers, payload, timeout):
        self.calls += 1
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setattr(ai_profile.config, "OPENAI_API_KEY", SECRET, raising=False)
    monkeypatch.setattr(ai_profile.config, "OPENAI_RESPONSES_URL", "https://example.invalid/v1/responses", raising=False)
    monkeypatch.setattr(ai_profile.config, "LLM_MODEL", "test-model", raising=False)
    monkeypatch.delenv("GUEST_REPORT_LLM_ENABLED", raising=False)


def _build(post, sleeps=None):
    sl = sleeps if sleeps is not None else []
    return ai_profile.build_profile(facts=FACTS, post=post, record_usage=lambda *a: None, sleep=lambda s: sl.append(s)), sl


# ── describe_http_error ──
def test_status_and_code_are_extracted_and_nothing_else():
    assert ai_profile.describe_http_error(http_error(401)) == (401, "invalid_api_key")
    assert ai_profile.describe_http_error(http_error(404, code="model_not_found")) == (404, "model_not_found")
    assert ai_profile.describe_http_error(http_error(429, code=None, type_="insufficient_quota")) == (429, "insufficient_quota")


def test_the_message_the_key_and_the_body_never_come_out():
    for exc in (http_error(401), http_error(400, message="x " + SECRET, code="bad " + SECRET)):
        status, code = ai_profile.describe_http_error(exc)
        assert SECRET not in f"{status} {code}" and (code is None or len(code) <= 40)


def test_odd_codes_are_reduced_to_a_safe_identifier():
    status, code = ai_profile.describe_http_error(http_error(400, code="a b\nc<script>d"))
    assert (status, code) == (400, "abcscriptd")
    assert ai_profile.describe_http_error(http_error(400, code="x" * 200)) == (400, "invalid_request_error")   # too long to be a code: dropped, the error type is used
    assert ai_profile.describe_http_error(http_error(400, code="x" * 200, type_="y" * 200)) == (400, None)


@pytest.mark.parametrize("body", ["not json at all", "[]", '{"error": "a string"}', '{"error": {"code": 5}}', ""])
def test_unreadable_error_bodies_give_a_status_and_no_code(body):
    assert ai_profile.describe_http_error(http_error(500, body=body)) == (500, None)


def test_non_http_exceptions_have_no_status():
    for exc in (RuntimeError("x"), httpx.ConnectTimeout("t"), ValueError(), None):
        assert ai_profile.describe_http_error(exc) == (None, None)


# ── what is logged and stored ──
def test_the_log_and_the_stored_reason_carry_status_and_code_but_no_secret_or_body(caplog):
    caplog.set_level(logging.WARNING, logger="flintel")
    out, _ = _build(_Post(http_error(401)))
    assert out["mode"] == "basic" and out["fallback_reason"] == "model_call_failed:HTTPStatusError:401"
    text = caplog.text
    assert "status=401" in text and "code=invalid_api_key" in text and "HTTPStatusError" in text
    assert SECRET not in text and "Incorrect API key" not in text and SECRET not in json.dumps(out, default=str)


def test_a_non_http_failure_keeps_the_old_reason_format(caplog):
    caplog.set_level(logging.WARNING, logger="flintel")
    out, _ = _build(_Post(RuntimeError("boom"), RuntimeError("boom")))
    assert out["fallback_reason"] == "model_call_failed:RuntimeError" and out["attempts"] == 2
    assert "status=None" in caplog.text


# ── retry rules ──
@pytest.mark.parametrize("status", [400, 401, 403, 404, 422])
def test_a_client_error_that_cannot_change_is_not_retried(status):
    post = _Post(http_error(status), http_error(status))
    out, sleeps = _build(post)
    assert post.calls == 1 and out["attempts"] == 1 and out["mode"] == "basic" and sleeps == []
    assert out["fallback_reason"] == f"model_call_failed:HTTPStatusError:{status}"


def test_a_rate_limit_is_retried_once_after_a_pause_and_can_recover():
    post = _Post(http_error(429, code="rate_limit_exceeded"), _resp(GOOD))
    out, sleeps = _build(post)
    assert post.calls == 2 and out["mode"] == "ai" and out["attempts"] == 2 and sleeps == [ai_profile.RETRY_PAUSE_SECONDS]


@pytest.mark.parametrize("code", sorted(ai_profile.PERMANENT_429_CODES))
def test_an_exhausted_quota_is_not_retried(code):
    post = _Post(http_error(429, code=code), http_error(429, code=code))
    out, sleeps = _build(post)
    assert post.calls == 1 and out["mode"] == "basic" and sleeps == []


def test_a_second_rate_limit_failure_falls_back_with_one_pause_only():
    post = _Post(http_error(429, code="rate_limit_exceeded"), http_error(429, code="rate_limit_exceeded"))
    out, sleeps = _build(post)
    assert post.calls == 2 and out["mode"] == "basic" and len(sleeps) == 1
    assert out["fallback_reason"] == "model_call_failed:HTTPStatusError:429"


@pytest.mark.parametrize("exc", [http_error(500, code="server_error"), http_error(503, code=None), httpx.ReadTimeout("t"), httpx.ConnectError("c")])
def test_server_errors_and_network_failures_still_get_the_second_try_without_a_pause(exc):
    post = _Post(exc, _resp(GOOD))
    out, sleeps = _build(post)
    assert post.calls == 2 and out["mode"] == "ai" and sleeps == []


def test_invalid_model_output_still_gets_its_second_try():
    post = _Post(_resp({"summary": 1}), _resp(GOOD))
    out, _ = _build(post)
    assert post.calls == 2 and out["mode"] == "ai"


def test_the_happy_path_is_untouched():
    post = _Post(_resp(GOOD))
    out, sleeps = _build(post)
    assert out["mode"] == "ai" and post.calls == 1 and out["fallback_reason"] is None and sleeps == []


# ── tools/llm_probe.py ──
def _probe(monkeypatch, results, key=SECRET):
    monkeypatch.setattr(ai_profile.config, "OPENAI_API_KEY", key, raising=False)
    lines, sent = [], []

    def send(url, headers, payload, timeout):
        sent.append((url, dict(headers), payload))
        return results.pop(0)
    rc = llm_probe.main(send=send, out=lines.append)
    return rc, "\n".join(lines), sent


OK = {"status": 200, "type": None, "code": None, "param": None, "elapsed": 0.4, "failure": None,
      "result": {"response_status": "completed", "incomplete_reason": None, "input_tokens": 9, "output_tokens": 5}}


def _bad(status, **kw):
    return dict(OK, status=status, result=None, type=kw.get("type"), code=kw.get("code"), param=kw.get("param"))


def test_probe_without_a_key_sends_nothing_and_exits_2(monkeypatch):
    rc, text, sent = _probe(monkeypatch, [], key="")
    assert rc == 2 and sent == [] and "NOT SET" in text and "cannot run" in text


def test_probe_sends_exactly_two_requests_the_second_with_the_apps_real_payload(monkeypatch):
    rc, text, sent = _probe(monkeypatch, [dict(OK), dict(OK)])
    assert rc == 0 and len(sent) == 2
    minimal, full = sent[0][2], sent[1][2]
    assert set(minimal) == {"model", "input", "max_output_tokens", "store"} and minimal["max_output_tokens"] == 16
    assert set(full) == set(ai_profile.build_payload("x")) and full["text"]["format"]["type"] == "json_schema" and full["text"]["format"]["strict"] is True
    assert "both requests succeeded" in text


def test_probe_reports_status_and_error_identifiers_only(monkeypatch):
    rc, text, _ = _probe(monkeypatch, [dict(OK), _bad(400, type="invalid_request_error", code="unsupported_value", param="reasoning.effort")])
    assert rc == 1 and "HTTP 400" in text and "code=unsupported_value" in text and "param=reasoning.effort" in text
    assert "HTTP 200 OK" in text


def test_probe_output_never_contains_the_key_or_a_message(monkeypatch):
    rc, text, _ = _probe(monkeypatch, [_bad(401, type="invalid_request_error", code="invalid_api_key"), _bad(401, code="invalid_api_key")])
    assert rc == 1 and SECRET not in text and "set, looks like a key" in text and "Incorrect API key" not in text


def test_probe_reports_a_missing_response_by_exception_type(monkeypatch):
    dead = dict(OK, status=None, result=None, failure="ConnectTimeout")
    rc, text, _ = _probe(monkeypatch, [dead, dead])
    assert rc == 1 and "NO RESPONSE (ConnectTimeout)" in text


def test_probe_identifier_filter_drops_everything_but_a_short_safe_token():
    assert llm_probe._ident("invalid_api_key") == "invalid_api_key"
    assert llm_probe._ident("bad key!\n<x>") == "badkeyx" and llm_probe._ident("x" * 500) is None and llm_probe._ident("my key " + SECRET) is None
    assert llm_probe._ident(None) is None and llm_probe._ident(5) is None and llm_probe._ident("   ") is None
