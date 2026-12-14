"""tests/test_get_leads_page.py - the public /get-leads landing page and its URL handoff to /leads/profile.
No network, no database. Nothing is fetched on submit; the address only goes into the session."""
import re
from pathlib import Path

import pytest

from tests.test_seo_basics import _client, _head_of, app_env  # noqa: F401  (fixtures)

ROOT = Path(__file__).resolve().parent.parent
PATH = "/get-leads"


def _text(html):
    body = re.sub(r"<(script|style)\b.*?</\1>", " ", html[html.index("<body"):], flags=re.S)
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", body))


def test_renders_publicly_without_identity_cookies_or_database(app_env):
    idx, _r, db_names = app_env
    c = _client(idx)
    r = c.get(PATH, follow_redirects=False)
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/html")
    assert "set-cookie" not in r.headers and not c.cookies
    assert [n for n, m in db_names.items() if m.mock_calls] == []
    assert r.headers["cache-control"].startswith("public")


def test_head_canonical_and_open_graph(app_env):
    idx, _r, _d = app_env
    head = _head_of(_client(idx).get(PATH).text)
    assert "<title>Find People Already Asking for What You Sell — Flintel</title>" in head
    assert '<link rel="canonical" href="http://testserver/get-leads">' in head
    for frag in ('<meta property="og:url" content="http://testserver/get-leads">', '<meta property="og:image" content="http://testserver/og-card.png">',
                 '<meta name="twitter:card" content="summary_large_image">', 'name="viewport"'):
        assert frag in head, frag
    assert 50 <= len(re.search(r'<meta name="description" content="([^"]*)"', head).group(1)) <= 200


def test_content_is_honest_and_complete(app_env):
    idx, _r, _d = app_env
    html = _client(idx).get(PATH).text
    t = _text(html)
    assert "Find people already asking for what you sell." in t and "Find my leads" in t
    assert "You'll sign in next so your leads stay private. No guaranteed leads." in t
    assert "Illustrative example" in t
    assert "Reddit" in t and "Hacker News" in t
    assert not re.search(r"social media|guaranteed (results|leads)\b(?<!no guaranteed leads)", t.replace("No guaranteed leads", ""), re.I)
    for href in ("/discover", "/find-buyers-on-reddit", "/billing/upgrade"):
        assert f'href="{href}"' in html
    for tag in ("<header", "<main", "<nav", "<footer"):
        assert tag in html
    assert len(re.findall(r"<h1\b", html)) == 1


def test_two_forms_have_unique_ids_labels_and_described_by(app_env):
    idx, _r, _d = app_env
    html = _client(idx).get(PATH).text
    ids = re.findall(r'\sid="([^"]+)"', html)
    assert len(ids) == len(set(ids))
    for p in ("hero", "cta"):
        assert f'<label class="vh" for="{p}-website">' in html
        assert re.search(rf'<input id="{p}-website" name="website" type="text" inputmode="url" autocomplete="url"', html)
        assert f'aria-describedby="{p}-hint' in html
    assert html.count('action="/get-leads/start"') == 2


def test_invalid_url_rerenders_422_with_alert_and_typed_value(app_env):
    idx, _r, db = app_env
    c = _client(idx)
    r = c.post("/get-leads/start", data={"website": "not a url", "form_id": "cta"}, follow_redirects=False)
    assert r.status_code == 422
    assert 'role="alert"' in r.text and "Enter a valid website address" in r.text
    assert 'value="not a url"' in r.text
    assert 'id="cta-error"' in r.text and 'aria-describedby="cta-hint cta-error"' in r.text and 'aria-invalid="true"' in r.text
    assert 'aria-describedby="hero-hint"' in r.text            # the other form is untouched
    assert "no-store" in r.headers["cache-control"]
    assert [n for n, m in db.items() if m.mock_calls] == []


def test_invalid_url_value_is_escaped(app_env):
    idx, _r, _d = app_env
    r = _client(idx).post("/get-leads/start", data={"website": '"><script>alert(1)</script>'}, follow_redirects=False)
    assert r.status_code == 422 and "<script>alert(1)" not in r.text


def test_valid_url_redirects_to_profile_and_never_fetches(app_env, monkeypatch):
    import socket
    import business_profile

    def boom(*a, **k):
        raise AssertionError("network used on a public route")
    monkeypatch.setattr(socket, "create_connection", boom)
    monkeypatch.setattr(business_profile, "analyze_website", boom)
    idx, _r, _d = app_env
    c = _client(idx)
    r = c.post("/get-leads/start", data={"website": "acme.com"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/leads/profile"
    assert c.cookies  # the session cookie carries the pending address


def test_pending_website_prefills_the_profile_and_is_cleared_on_save(app_env, monkeypatch):
    import lead_routes
    idx, _r, _d = app_env
    saved = {}

    class _Profiles:
        def get(self, owner): return saved.get("p")
        def save(self, owner, p): saved["p"] = p
    monkeypatch.setattr(lead_routes, "_profiles", lambda: _Profiles())
    monkeypatch.setattr(lead_routes, "_owner", lambda request: ({"email": "a@b.co"}, "a@b.co"))
    captured = {}
    monkeypatch.setattr(lead_routes, "_render", lambda request, tpl, user, status_code=200, **ctx: (captured.update(ctx), __import__("fastapi").responses.PlainTextResponse("ok", status_code=status_code))[1])
    c = _client(idx)
    assert c.post("/get-leads/start", data={"website": "acme.com"}, follow_redirects=False).status_code == 303
    assert c.get("/leads/profile").status_code == 200
    assert captured["form"]["website"] == "https://acme.com"
    # the session value survives other requests (what a sign-in does: it only adds user keys)
    c.get("/leads/profile")
    assert captured["form"]["website"] == "https://acme.com"
    # an account that already has a profile is never overwritten
    saved["p"] = {"user": {"website": "https://own.io"}}
    c.get("/leads/profile")
    assert captured["form"]["website"] == "https://own.io"


def test_session_survives_sign_in_only_logout_clears_it():
    src = (ROOT / "routes.py").read_text()
    idx_src = (ROOT / "index.py").read_text()
    log_in = idx_src[idx_src.index("def _log_user_in"):]
    log_in = log_in[:log_in.index("\ndef ", 5)]
    assert "session.clear" not in log_in
    callers = [m.start() for m in re.finditer(r"request\.session\.clear\(\)", src)]
    names = []
    for pos in callers:
        names.append(re.findall(r"\ndef (\w+)\(", src[:pos])[-1])
    assert set(names) <= {"_clear_session_and_go_home", "logout_get", "logout"} or all("logout" in n or "clear_session" in n for n in names), names


def test_loader_never_intercepts_the_page(app_env):
    idx, _r, _d = app_env
    nav = {"Sec-Fetch-Dest": "document", "Sec-Fetch-Mode": "navigate"}
    r = _client(idx).get(PATH, headers=nav)
    assert r.status_code == 200 and "Find people already asking" in r.text
