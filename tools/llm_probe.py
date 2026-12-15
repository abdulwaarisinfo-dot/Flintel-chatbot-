#!/usr/bin/env python3
"""Finds out WHY the guest-report profile call fails, from the machine where it fails (the Render shell):

    python3 tools/llm_probe.py

It sends exactly two small requests to the endpoint the app uses, once each, with no retry:
  1. MINIMAL  - model + a one-word input + a tiny output cap. Separates "the key / model / URL is wrong" from "the request shape is wrong".
  2. FULL     - the SAME payload the guest report sends (ai_profile.build_payload: strict json_schema, reasoning effort, token cap, store=false),
                with a short made-up business text.
For each it prints ONLY: the HTTP status, OpenAI's error type / code / param (short identifiers), elapsed seconds, and for a 200 the response status
and token counts. It never prints a response body, an error message (those can echo part of a key), a request body or any secret; the key itself is
reported only as set / not set and whether it looks like a key.

How to read it:
  minimal OK,  full OK       -> the call works now; the earlier failures were intermittent (rate limit / outage) - check the Render log timing
  minimal 401                -> the key is invalid, revoked, or for another project (OPENAI_API_KEY)
  minimal 404 model_not_found -> the model name is wrong or this key has no access to it (set GUEST_REPORT_LLM_MODEL, or LLM_MODEL) or OPENAI_RESPONSES_URL points at the wrong place
  minimal 429                -> quota / billing or rate limit (error code insufficient_quota vs rate_limit_exceeded)
  minimal OK,  full 400      -> a parameter or the strict schema is rejected for this model (error param says which)
  3xx                        -> OPENAI_RESPONSES_URL redirects (the app does not follow redirects)
Costs two small paid calls (the full one produces a short JSON profile). Writes nothing, touches no database.
Exit code: 0 both calls succeeded, 1 at least one failed, 2 it could not run (no key)."""
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

SAMPLE_BUSINESS_TEXT = ("Title: Acme Plumbing\nDescription: We repair boilers and fix leaking pipes for homeowners and landlords in Leeds.\n"
                        "Headings: Boiler repair | Emergency plumbing")
_SAFE = re.compile(r"[^A-Za-z0-9_.\-]")


def _ident(value, limit=40):
    """A short identifier or None: longer than `limit` or containing "sk-" (a key fragment) is dropped entirely, and only letters, digits and _ . -
    survive, so a message or a key can never pass through."""
    if not isinstance(value, str) or not value or len(value) > limit or "sk-" in value.lower():
        return None
    return _SAFE.sub("", value) or None


def _send(url, headers, payload, timeout):
    """-> {"status", "type", "code", "param", "elapsed", "result"} for ONE request, never raising. No body or message is kept."""
    import httpx
    out = {"status": None, "type": None, "code": None, "param": None, "elapsed": None, "result": None, "failure": None}
    t0 = time.monotonic()
    try:
        with httpx.Client(timeout=timeout, follow_redirects=False) as client:
            r = client.post(url, headers=headers, json=payload)
        out["status"] = r.status_code
        try:
            body = r.json()
        except Exception:
            body = None
        if r.status_code >= 400 and isinstance(body, dict) and isinstance(body.get("error"), dict):
            err = body["error"]
            out.update(type=_ident(err.get("type")), code=_ident(err.get("code")), param=_ident(err.get("param")))
        elif r.status_code < 300 and isinstance(body, dict):
            usage = body.get("usage") if isinstance(body.get("usage"), dict) else {}
            inc = body.get("incomplete_details") if isinstance(body.get("incomplete_details"), dict) else {}
            out["result"] = {"response_status": _ident(body.get("status")), "incomplete_reason": _ident(inc.get("reason")),
                             "input_tokens": usage.get("input_tokens") if isinstance(usage.get("input_tokens"), int) else None,
                             "output_tokens": usage.get("output_tokens") if isinstance(usage.get("output_tokens"), int) else None}
    except Exception as exc:                                    # connection error, timeout, TLS: the type name only
        out["failure"] = type(exc).__name__
    out["elapsed"] = round(time.monotonic() - t0, 1)
    return out


def _line(label, r):
    if r["failure"]:
        return f"{label:8s}: NO RESPONSE ({r['failure']}) after {r['elapsed']}s"
    if r["status"] is not None and r["status"] < 300:
        res = r["result"] or {}
        return (f"{label:8s}: HTTP {r['status']} OK in {r['elapsed']}s | response status={res.get('response_status')} "
                f"incomplete_reason={res.get('incomplete_reason') or '-'} tokens in/out={res.get('input_tokens')}/{res.get('output_tokens')}")
    return (f"{label:8s}: HTTP {r['status']} in {r['elapsed']}s | error type={r['type'] or '-'} code={r['code'] or '-'} param={r['param'] or '-'}")


def main(argv=None, send=None, out=print):
    send = send or _send
    import ai_profile
    config = ai_profile.config                      # the very settings object the app's profile call reads, so the probe cannot disagree with it
    key = getattr(config, "OPENAI_API_KEY", "") or ""
    url = getattr(config, "OPENAI_RESPONSES_URL", "")
    model = ai_profile.model_name()                 # the model the guest-report profile call really uses (GUEST_REPORT_LLM_MODEL, else LLM_MODEL)
    scheme_host_path = re.sub(r"[?#].*$", "", url)
    out(f"endpoint  : {scheme_host_path}   (OPENAI_RESPONSES_URL)")
    out(f"model     : {model or '(empty)'}   (GUEST_REPORT_LLM_MODEL if set, else LLM_MODEL)")
    out(f"api key   : {'set' if key else 'NOT SET'}" + (f", {'looks like a key (sk-...)' if key.startswith('sk-') else 'does NOT start with sk-'}" if key else ""))
    out(f"app uses  : reasoning={getattr(config, 'LLM_REASONING_EFFORT', None)} headroom={getattr(config, 'LLM_REASONING_HEADROOM', None)} "
        f"timeout={ai_profile.timeout_seconds()}s output cap={ai_profile.max_tokens()}+headroom")
    if not key:
        out("RESULT    : cannot run - OPENAI_API_KEY is not set here (the app would report fallback_reason=no_api_key).")
        return 2
    headers = {"Authorization": f"Bearer {key}", "content-type": "application/json"}
    timeout = ai_profile.timeout_seconds()
    minimal = {"model": model, "input": "Reply with the word ok.", "max_output_tokens": 16, "store": False}
    full = ai_profile.build_payload(SAMPLE_BUSINESS_TEXT)
    r1 = send(url, headers, minimal, timeout)
    out(_line("minimal", r1))
    r2 = send(url, headers, full, timeout)
    out(_line("full", r2))
    ok = all(r["status"] is not None and r["status"] < 300 and not r["failure"] for r in (r1, r2))
    out("RESULT    : " + ("both requests succeeded." if ok else "at least one request failed - read the lines above against the guide in this file's header."))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
