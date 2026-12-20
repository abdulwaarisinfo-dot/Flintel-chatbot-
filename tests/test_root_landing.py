"""tests/test_root_landing.py - (ROOT LANDING) ROOT_LANDING_ENABLED: the /get-leads landing page at "/" for signed-out visitors, the chat home at /chat,
chat_home_url() at every "back to the chat home" site, and the sign-in destinations. Real routes and middleware on the fixture app from
test_guest_claim_flow (mongomock + TestClient); Google is faked (no real OAuth round trip); no model is called.
The switch-OFF byte-identity check against an unchanged copy of the code was run separately (see CHANGELOG_ROOT_LANDING.txt); the tests here pin the
switch-off values to today's literals."""
import re
import sys

import pytest
from pymongo.errors import DuplicateKeyError
from starlette.responses import RedirectResponse

from tests.otp_helpers import request_code, signup_with_code
from tests.test_guest_claim_flow import JSON, start_report, world  # noqa: F401  (fixtures + helpers)
from tests.test_guest_gate import _guest_with_completed_chat, auth, env, gg  # noqa: F401  (fixtures world depends on)

LANDING = "<title>Find People Already Asking for What You Sell — Flintel</title>"
CHAT_HOME = "<title>Flintel — Find anything you want on social media</title>"
PW = "correct-horse-1"


def _configs():
    """Every config module object the app reads (the fixtures reload modules, so sys.modules["config"] alone is not enough)."""
    mods = [sys.modules.get("config")] + [getattr(sys.modules.get(m), "config", None) for m in ("routes", "get_leads_routes")]
    return [m for i, m in enumerate(mods) if m is not None and m not in mods[:i]]


@pytest.fixture
def switch(world, monkeypatch):
    def set_(on):
        for cfg in _configs():
            monkeypatch.setattr(cfg, "ROOT_LANDING_ENABLED", on, raising=False)
    set_(False)
    return set_


@pytest.fixture
def on(world, switch):
    switch(True)
    return world


@pytest.fixture
def off(world, switch):
    return world


def _base(c):
    return str(c.base_url).rstrip("/")


def _canonical(html):
    m = re.search(r'<link rel="canonical" href="([^"]*)">', html)
    return m.group(1) if m else None


def _signin_href(html):
    m = re.search(r'<a class="link" id="nav-signin" href="([^"]+)">Sign in</a>', html)
    assert m, "no Sign in link on the landing page"
    return m.group(1)


def _new_user(c, email):
    signup_with_code(c, email, resume="0")
    c.post("/logout", follow_redirects=False)


# ── "/" ───────────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_switch_off_signed_out_root_is_the_chat_home_with_its_canonical(off):
    r = off["client"].get("/")
    assert r.status_code == 200 and CHAT_HOME in r.text and LANDING not in r.text
    assert _canonical(r.text) == _base(off["client"]) + "/" and "x-robots-tag" not in r.headers


def test_switch_on_signed_out_root_renders_the_landing_page_in_place(on):
    r = on["client"].get("/", follow_redirects=False)
    assert r.status_code == 200 and LANDING in r.text and str(r.url).endswith("/")       # rendered, not redirected
    base = _base(on["client"])
    assert _canonical(r.text) == base + "/" and f'<meta property="og:url" content="{base}/">' in r.text
    assert '<script type="application/ld+json">' in r.text and '"@type":"Organization"' in r.text
    cc = r.headers["cache-control"]
    assert "no-store" in cc and not cc.startswith("public")


def test_switch_on_root_carries_the_verification_meta_when_configured(on, monkeypatch):
    for cfg in _configs():
        monkeypatch.setattr(cfg, "GOOGLE_SITE_VERIFICATION", "verify-token-123", raising=False)
    assert '<meta name="google-site-verification" content="verify-token-123">' in on["client"].get("/").text


def test_switch_on_with_guest_reports_off_root_is_the_chat_home(on, monkeypatch):
    monkeypatch.delenv("GUEST_REPORTS_ENABLED", raising=False)
    r = on["client"].get("/")
    assert CHAT_HOME in r.text and LANDING not in r.text


@pytest.mark.parametrize("state", [False, True])
def test_signed_in_root_is_the_chat_home_with_its_canonical_and_no_robots_header(world, switch, state):
    switch(state)
    c = world["client"]
    signup_with_code(c, "in%s@example.com" % state, resume="0")
    r = c.get("/")
    assert CHAT_HOME in r.text and LANDING not in r.text
    assert f'<link rel="canonical" href="{_base(c)}/">' in r.text and "x-robots-tag" not in r.headers


# ── /chat ─────────────────────────────────────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("state", [False, True])
@pytest.mark.parametrize("signed_in", [False, True])
def test_chat_is_noindex_without_a_canonical_in_every_combination(world, switch, state, signed_in):
    switch(state)
    c = world["client"]
    if signed_in:
        signup_with_code(c, f"c{state}{signed_in}@example.com", resume="0")
    r = c.get("/chat")
    assert r.status_code == 200 and CHAT_HOME in r.text
    assert r.headers["x-robots-tag"] == "noindex" and '<link rel="canonical"' not in r.text


def test_chat_renders_exactly_what_root_renders_apart_from_the_seo_block(off):
    c = off["client"]
    root, chat = c.get("/").text, c.get("/chat").text
    head = re.compile(r'(<link rel="apple-touch-icon"[^>]*>).*?(<link rel="preconnect")', re.S)   # index.html's {% if canonical_url %} block
    keys = re.compile(r'[0-9a-f]{32}')                                                          # new_submit_key() values, random per render
    norm = lambda h: keys.sub("K", head.sub(r"\1\2", h, count=1))
    assert '<link rel="canonical"' in root and '<link rel="canonical"' not in chat
    assert norm(root) == norm(chat)


def test_a_guest_gets_the_same_identity_at_chat_as_at_root(world):
    a, b = world["client"], world["client"].__class__(world["client"].app)
    ra, rb = a.get("/"), b.get("/chat")
    names = lambda r: sorted(v.split("=", 1)[0] for k, v in r.headers.multi_items() if k.lower() == "set-cookie")
    assert names(ra) == names(rb) and "fl_gid" in names(rb) and "session" in names(rb)


# ── chat_home_url(): switch off = today's "/", switch on = "/chat" ─────────────────────────────────────────────────────
@pytest.mark.parametrize("state,want", [(False, "/"), (True, "/chat")])
def test_new_chat_view_missing_chat_and_delete_chat(world, switch, state, want):
    switch(state)
    c = world["client"]
    c.get("/")
    assert c.post("/chats/new", follow_redirects=False).headers["location"] == want
    assert c.get("/chat/does-not-exist", follow_redirects=False).headers["location"] == want
    assert c.post("/chat/does-not-exist/delete", follow_redirects=False).headers["location"] == want


def _boom_dup(pattern):
    def f(*a, **k):
        raise DuplicateKeyError("E11000 duplicate key", 11000, {"keyPattern": pattern})
    return f


def _boom(*a, **k):
    raise RuntimeError("store down")


@pytest.mark.parametrize("state,want", [(False, "/"), (True, "/chat")])
@pytest.mark.parametrize("fail", ["dup_email", "dup_other", "error"])
def test_non_json_signup_failures(world, switch, monkeypatch, state, want, fail):
    switch(state)
    c = world["client"]
    raiser = {"dup_email": _boom_dup({"email": 1}), "dup_other": _boom_dup({"google_id": 1}), "error": _boom}[fail]
    monkeypatch.setattr(world["rt"], "create_email_user", raiser)
    r = signup_with_code(c, f"f{fail}{state}@example.com", resume="0", headers={})
    assert r.status_code == 303 and r.headers["location"] == want


@pytest.mark.parametrize("state,want", [(False, "/"), (True, "/chat")])
def test_template_links(world, gg, switch, state, want):
    c = world["client"]
    _guest_with_completed_chat(world, gg)          # made with the switch off: with it on, "/" is the static landing page and issues no guest identity
    switch(state)
    chat_page = c.get("/chat/c-guest").text
    assert f'<a class="signin-btn" href="{want}">' in chat_page
    assert f"window.location.href = '{want}';" in chat_page
    assert f"navigateTo('{want}', {{ method: 'GET' }});" in chat_page
    signup_with_code(c, f"t{state}@example.com", resume="0")
    assert f"navigateTo('{want}', {{ method: 'GET' }});" in c.get("/").text


def test_chat_home_url_reads_the_setting_on_every_call(switch):
    rt = sys.modules["routes"]
    switch(False)
    assert rt.chat_home_url() == "/"
    switch(True)
    assert rt.chat_home_url() == "/chat"


def test_sign_in_return_destinations_are_untouched_by_the_switch(on):
    c = on["client"]
    assert c.get("/leads/find", follow_redirects=False).headers["location"] == "/"              # _need_login
    signup_with_code(c, "keep@example.com", resume="0")
    assert c.post("/logout", follow_redirects=False).headers["location"] == "/"                 # logout


# ── sign-in journeys with the switch on ───────────────────────────────────────────────────────────────────────────────
class _Google:
    def __init__(self):
        self.google = self
        self.prompts = []

    async def authorize_redirect(self, request, redirect_uri, **kw):
        self.prompts.append(kw.get("prompt"))
        return RedirectResponse("https://accounts.google.test/auth", status_code=302)

    async def authorize_access_token(self, request):
        return {"userinfo": {"sub": "g-root", "email": "groot@example.com", "name": "G Root"}}


def _journey_start(c):
    """Signed out at "/" (landing) -> its Sign in link. -> the sign-in page response."""
    home = c.get("/", follow_redirects=False)
    assert home.status_code == 200 and LANDING in home.text
    href = _signin_href(home.text)
    assert href == "/get-leads/signup?from=get-leads"
    page = c.get(href, follow_redirects=False)
    assert page.status_code == 200 and "Sign in or create your free account" in page.text and LANDING not in page.text
    return page


def _land(c, location):
    """Follow `location` to the end; no response on the way may be the landing page. -> the final response."""
    seen = []
    r = c.get(location, follow_redirects=False)
    while r.status_code in (302, 303, 307):
        seen.append(r)
        r = c.get(r.headers["location"], follow_redirects=False)
    for x in seen + [r]:
        assert LANDING not in x.text, x.url
    return r


def test_google_sign_in_from_the_landing_page_ends_on_the_chat_home(on, monkeypatch):
    c = on["client"]
    google = _Google()
    monkeypatch.setattr(on["rt"], "oauth", google)
    page = _journey_start(c)
    assert 'href="/auth/google/login?choose=1"' in page.text
    assert c.get("/auth/google/login?choose=1", follow_redirects=False).status_code == 302 and google.prompts == ["select_account"]
    cb = c.get("/auth/google/callback", follow_redirects=False)
    assert cb.headers["location"] == "/"
    final = _land(c, "/")
    assert final.status_code == 200 and CHAT_HOME in final.text and 'id="nav-signin"' not in final.text


def test_email_sign_up_from_the_landing_page_ends_on_the_chat_home(on):
    c = on["client"]
    _journey_start(c)
    r = signup_with_code(c, "newroot@example.com", resume="0")
    assert r.json()["redirect"] == "/"
    assert CHAT_HOME in _land(c, "/").text


def test_email_sign_in_from_the_landing_page_ends_on_the_chat_home(on):
    c = on["client"]
    _new_user(c, "oldroot@example.com")
    _journey_start(c)
    r = c.post("/login", data={"email": "oldroot@example.com", "password": PW}, headers=JSON)
    assert r.json()["redirect"] == "/"
    assert CHAT_HOME in _land(c, "/").text


@pytest.mark.parametrize("path", ["google", "signup", "signin"])
def test_a_saved_leads_destination_wins_on_every_path(on, monkeypatch, path):
    c = on["client"]
    if path == "signin":
        _new_user(c, "saved@example.com")
    assert c.get("/leads/find", follow_redirects=False).headers["location"] == "/"
    _journey_start(c)
    if path == "google":
        monkeypatch.setattr(on["rt"], "oauth", _Google())
        c.get("/auth/google/login?choose=1", follow_redirects=False)
        target = c.get("/auth/google/callback", follow_redirects=False).headers["location"]
    elif path == "signup":
        target = signup_with_code(c, "savedup@example.com", resume="0").json()["redirect"]
    else:
        target = c.post("/login", data={"email": "saved@example.com", "password": PW}, headers=JSON).json()["redirect"]
    assert target == "/leads/find"


def test_a_report_claim_destination_is_kept(on):
    c = on["client"]
    rid = start_report(on)
    assert c.post(f"/report/{rid}/bind", follow_redirects=False).status_code in (200, 204)
    _journey_start(c)
    assert signup_with_code(c, "claimer@example.com", resume="0").json()["redirect"] == f"/report/{rid}/claim"


def test_the_plain_sign_up_entry_still_goes_to_onboarding(on):
    c = on["client"]
    c.get("/get-leads/signup")
    assert signup_with_code(c, "onb@example.com", resume="0").json()["redirect"] == "/onboarding"


def test_switch_off_from_get_leads_still_returns_to_get_leads(off):
    c = off["client"]
    c.get("/get-leads/signup?from=get-leads")
    assert signup_with_code(c, "gl@example.com", resume="0").json()["redirect"] == "/get-leads"


def test_switch_off_from_get_leads_never_overwrites_a_saved_destination(off):
    c = off["client"]
    c.get("/leads/find", follow_redirects=False)
    c.get("/get-leads/signup?from=get-leads")
    assert signup_with_code(c, "glkeep@example.com", resume="0").json()["redirect"] == "/leads/find"


# ── /get-leads stays independent ──────────────────────────────────────────────────────────────────────────────────────
def test_get_leads_still_works_and_names_root_as_canonical_only_with_the_switch_on(world, switch):
    c = world["client"]
    r = c.get("/get-leads")
    base = _base(c)
    assert r.status_code == 200 and _canonical(r.text) == base + "/get-leads" and r.headers["cache-control"].startswith("public")
    assert "google-site-verification" not in r.text and "application/ld+json" not in r.text
    switch(True)
    r = c.get("/get-leads")
    assert r.status_code == 200 and _canonical(r.text) == base + "/" and r.headers["cache-control"].startswith("public")
