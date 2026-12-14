"""
tests/test_frontend_loader.py — the frontend loader (frontend_loader.py): a browser's normal page NAVIGATION gets the small
templates/loader.html, the loader's own fetch (X-Flintel-Client: 1) gets the real page, and nothing else is touched.

Two layers: the REAL production app object (index.app, database stubbed like tests/test_seo_basics.py) for registration and route
coverage, and a small isolated app for the cookie / redirect / query semantics that need no database. These prove what the server
sends; they cannot prove how a real browser renders it (see the report: a deployed check is still needed).
"""
import re

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.testclient import TestClient
from starlette.middleware.sessions import SessionMiddleware

import frontend_loader as fl
from tests.test_seo_basics import app_env  # noqa: F401  (fixture)


def _client(idx):
    # a stubbed database / OAuth object may raise inside a route that WAS reached: that is a 500 here, not a test crash
    return TestClient(idx.app, raise_server_exceptions=False)

NAV = {"Sec-Fetch-Dest": "document", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Site": "none",
       "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/126.0 Safari/537.36"}
FETCH = {**NAV, "Sec-Fetch-Dest": "empty", "Sec-Fetch-Mode": "cors", "X-Flintel-Client": "1"}
LOADER_MARK = 'id="fl-loader"'

# the user-facing HTML pages, from the real route table (routes.py / lead_routes.py)
PAGES = ["/", "/billing/upgrade", "/chat/abc123", "/chat/0f1e2d3c4b5a69788796a5b4c3d2e1f0",
         "/leads", "/leads/profile", "/leads/find", "/leads/my", "/leads/scan/s1", "/leads/item/l1"]


def is_loader(r):
    return r.status_code == 200 and LOADER_MARK in r.text and len(r.text) < 4000


# ───────────── real production app ─────────────
def test_registered_exactly_once_on_the_production_app_and_innermost(app_env):
    idx, _r, _d = app_env
    gates = [m for m in idx.app.user_middleware if getattr(m.kwargs.get("dispatch"), "__name__", "") == "frontend_loader_gate"]
    assert len(gates) == 1
    assert idx.app.user_middleware[-1] is gates[0]                    # added first = innermost: security / cache / gzip middleware wrap it
    assert getattr(idx.app.state, fl._INSTALLED_FLAG) is True
    assert idx.app.routes and sum(1 for r in idx.app.routes if getattr(r, "path", "") == "/billing/upgrade") == 1


@pytest.mark.parametrize("path", PAGES)
def test_a_browser_navigation_gets_only_the_loader(app_env, path):
    idx, _r, _d = app_env
    r = _client(idx).get(path, headers=NAV, follow_redirects=False)
    assert is_loader(r), (path, r.status_code, r.text[:200])
    assert r.headers["content-type"].startswith("text/html")
    assert "no-store" in r.headers["cache-control"]
    assert "set-cookie" not in r.headers                              # nothing user-specific, no session written
    assert "<form" not in r.text and "search-form" not in r.text and "sidebar" not in r.text.lower()   # no application markup
    assert "X-Flintel-Client" in r.text and "location.pathname + location.search" in r.text


def test_the_internal_fetch_reaches_the_real_page(app_env):
    idx, _r, _d = app_env
    r = _client(idx).get("/billing/upgrade", headers=FETCH, follow_redirects=False)
    assert r.status_code == 200 and LOADER_MARK not in r.text and len(r.text) > 4000
    assert "Pricing" in r.text or "plan" in r.text.lower()


def test_the_fetch_header_alone_bypasses_the_gate_even_with_navigation_headers(app_env):
    idx, _r, _d = app_env
    r = _client(idx).get("/billing/upgrade", headers={**NAV, "X-Flintel-Client": "1"}, follow_redirects=False)
    assert LOADER_MARK not in r.text and r.status_code == 200


def test_a_crawler_or_curl_without_fetch_metadata_gets_the_full_page(app_env):
    idx, _r, _d = app_env
    for ua in ("Googlebot/2.1 (+http://www.google.com/bot.html)", "curl/8.4.0", "facebookexternalhit/1.1"):
        r = _client(idx).get("/billing/upgrade", headers={"User-Agent": ua}, follow_redirects=False)
        assert r.status_code == 200 and LOADER_MARK not in r.text and len(r.text) > 4000


@pytest.mark.parametrize("dest,mode", [("iframe", "navigate"), ("image", "no-cors"), ("script", "no-cors"), ("empty", "cors"),
                                       ("document", "same-origin"), ("document", "cors")])
def test_only_document_navigations_are_intercepted(app_env, dest, mode):
    idx, _r, _d = app_env
    r = _client(idx).get("/billing/upgrade", headers={"Sec-Fetch-Dest": dest, "Sec-Fetch-Mode": mode}, follow_redirects=False)
    assert LOADER_MARK not in r.text


@pytest.mark.parametrize("path", ["/discover", "/find-buyers-on-reddit", "/get-leads", "/robots.txt", "/sitemap.xml", "/api/health/ready", "/chats",
                                  "/api/me/usage", "/api/billing/status", "/api/billing/portal", "/chat/abc/stream?topic_key=x",
                                  "/auth/google/login", "/auth/google/callback", "/logout", "/chat/abc/stream/", "/favicon.ico"])
def test_everything_else_is_never_intercepted_even_for_a_browser_navigation(app_env, path):
    idx, _r, _d = app_env
    r = _client(idx).get(path, headers=NAV, follow_redirects=False)
    assert LOADER_MARK not in r.text, path


@pytest.mark.parametrize("method,path", [("POST", "/search"), ("POST", "/login"), ("POST", "/signup"), ("POST", "/logout"),
                                         ("POST", "/chats/new"), ("POST", "/chat/abc/cancel"), ("POST", "/chat/abc/delete"),
                                         ("POST", "/api/billing/checkout"), ("POST", "/webhooks/lemonsqueezy"),
                                         ("POST", "/webhooks/resend"), ("POST", "/leads/find"), ("POST", "/get-leads/start"), ("PUT", "/"), ("DELETE", "/billing/upgrade")])
def test_non_get_requests_are_never_intercepted(app_env, method, path):
    idx, _r, _d = app_env
    r = _client(idx).request(method, path, headers=NAV, follow_redirects=False)
    assert LOADER_MARK not in r.text, (method, path)


def test_head_is_not_intercepted(app_env):
    idx, _r, _d = app_env
    r = _client(idx).head("/billing/upgrade", headers=NAV, follow_redirects=False)
    assert LOADER_MARK not in (r.text or "") and r.headers.get("content-length") != str(len(open(fl._LOADER_PATH, encoding="utf-8").read().encode()))


def test_the_kill_switch_serves_the_full_page(app_env, monkeypatch):
    idx, _r, _d = app_env
    monkeypatch.setenv("FLINTEL_DISABLE_LOADER", "1")
    r = _client(idx).get("/billing/upgrade", headers=NAV, follow_redirects=False)
    assert LOADER_MARK not in r.text and len(r.text) > 4000


def test_the_allowlist_matches_the_real_get_page_routes_and_nothing_dynamic_leaks_in():
    ok = ["/", "/billing/upgrade", "/chat/x", "/chat/x/", "/leads", "/leads/profile", "/leads/find", "/leads/my", "/leads/scan/s", "/leads/item/i"]
    no = ["/chat", "/chat/", "/chat/x/stream", "/chat/x/cancel", "/chats", "/api/billing/status", "/billing", "/billing/upgrade/x",
          "/auth/google/login", "/logout", "/webhooks/lemonsqueezy", "/leads/item/i/status", "/leads/scan/s/extra", "/leads/other", "/discover",
          "/find-buyers-on-reddit", "/robots.txt", "/static/x.js", "//", "/chat/x/y"]
    assert all(fl._PAGE_RE.match(p) for p in ok), [p for p in ok if not fl._PAGE_RE.match(p)]
    assert not any(fl._PAGE_RE.match(p) for p in no), [p for p in no if fl._PAGE_RE.match(p)]


def test_every_allowlisted_page_is_a_real_get_route(app_env):
    idx, _r, _d = app_env
    gets = {r.path for r in idx.app.routes if "GET" in (getattr(r, "methods", None) or ())}
    for p in ("/", "/billing/upgrade", "/chat/{chat_id}", "/leads", "/leads/profile", "/leads/find", "/leads/my",
              "/leads/scan/{scan_id}", "/leads/item/{lead_id}"):
        assert p in gets, p


# ───────────── install semantics ─────────────
def test_install_is_idempotent_and_never_double_registers():
    app = FastAPI()
    assert fl.install_frontend_loader(app) is True
    assert fl.install_frontend_loader(app) is False
    assert sum(1 for m in app.user_middleware if getattr(m.kwargs.get("dispatch"), "__name__", "") == "frontend_loader_gate") == 1


def test_a_missing_template_starts_the_app_without_the_gate(monkeypatch, tmp_path):
    monkeypatch.setattr(fl, "_LOADER_PATH", str(tmp_path / "missing.html"))
    app = FastAPI()
    assert fl.install_frontend_loader(app) is False and app.user_middleware == []


# ───────────── cookies, sessions, redirects, queries (isolated app) ─────────────
@pytest.fixture
def mini():
    app = FastAPI()
    fl.install_frontend_loader(app)
    app.add_middleware(SessionMiddleware, secret_key="k" * 32)

    @app.get("/")
    def home(request: Request):
        request.session["visits"] = request.session.get("visits", 0) + 1
        return JSONResponse({"query": dict(request.query_params), "visits": request.session["visits"],
                             "cookie": request.cookies.get("probe")})

    @app.get("/chat/{chat_id}")
    def chat(chat_id: str):
        return RedirectResponse("/?from=chat", status_code=303)

    @app.get("/billing/upgrade")
    def billing():
        return PlainTextResponse("REAL BILLING PAGE")

    @app.get("/auth/google/login")
    def oauth():
        return RedirectResponse("https://accounts.example/o/oauth2", status_code=302)

    @app.get("/chat/{chat_id}/stream")
    def stream(chat_id: str):
        return PlainTextResponse("event: x\n\n", media_type="text/event-stream")

    @app.post("/webhooks/lemonsqueezy")
    def hook():
        return {"ok": True}
    return TestClient(app)


def test_query_string_reaches_the_route_on_the_internal_fetch_and_the_loader_refetches_it(mini):
    r = mini.get("/?a=1&b=two", headers=NAV)
    assert is_loader(r) and "location.search" in r.text               # the loader re-requests path + query itself
    r2 = mini.get("/?a=1&b=two", headers=FETCH)
    assert r2.json()["query"] == {"a": "1", "b": "two"}


def test_the_loader_response_writes_no_session_but_the_real_fetch_does_and_cookies_reach_the_route(mini):
    r = mini.get("/", headers=NAV)
    assert is_loader(r) and "set-cookie" not in r.headers and not mini.cookies
    r1 = mini.get("/", headers=FETCH)
    assert r1.json()["visits"] == 1 and "session=" in r1.headers.get("set-cookie", "")      # session cookie is issued by the real route
    r2 = mini.get("/", headers={**FETCH, "Cookie": f"probe=abc; session={mini.cookies.get('session')}"})
    assert r2.json()["visits"] == 2 and r2.json()["cookie"] == "abc"   # the session and any cookie travel with the fetch
    assert is_loader(mini.get("/", headers=NAV))                      # a navigation in between never changes the session
    assert mini.get("/", headers=FETCH).json()["visits"] == 3


def test_redirects_are_left_to_the_route_and_followed_by_the_fetch(mini):
    r = mini.get("/chat/abc", headers=FETCH, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/?from=chat"
    r2 = mini.get("/chat/abc", headers=FETCH, follow_redirects=True)
    assert r2.json()["query"] == {"from": "chat"}
    assert is_loader(mini.get("/chat/abc", headers=NAV, follow_redirects=False))      # the navigation itself is not redirected: the loader follows


def test_oauth_sse_post_and_webhook_are_untouched(mini):
    oauth = mini.get("/auth/google/login", headers=NAV, follow_redirects=False)
    assert oauth.status_code == 302 and oauth.headers["location"].startswith("https://accounts.example/")
    sse = mini.get("/chat/abc/stream", headers=NAV)
    assert sse.headers["content-type"].startswith("text/event-stream") and LOADER_MARK not in sse.text
    hook = mini.post("/webhooks/lemonsqueezy", headers=NAV, json={})
    assert hook.json() == {"ok": True}
    assert mini.post("/billing/upgrade", headers=NAV).status_code == 405       # a POST is answered by the route layer, not the loader


def test_the_loader_page_itself_is_safe_and_self_contained():
    html = open(fl._LOADER_PATH, encoding="utf-8").read()
    assert "X-Flintel-Client" in html and "credentials: 'same-origin'" in html and "r.redirected" in html
    assert not re.search(r"<script[^>]+src=", html)                   # no external script; nothing user-specific is embedded
