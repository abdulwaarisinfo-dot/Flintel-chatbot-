"""tests/test_get_leads_auth_nav.py - (GET-LEADS AUTH) the signed-in state on the static /get-leads page, the "Sign in" entry that returns to
/get-leads, the account chooser scoped to that entry, and no shared caching of a response that carries a session cookie.
Real routes on the fixture app from test_guest_claim_flow (mongomock + TestClient). Google itself is faked: no real OAuth round trip happens here."""
import pytest
from starlette.responses import RedirectResponse

import post_login
from tests.otp_helpers import signup_with_code
from tests.test_guest_claim_flow import JSON, world  # noqa: F401  (fixtures + helpers)
from tests.test_guest_gate import auth, env, gg  # noqa: F401  (fixtures world depends on)


def _set_cookies(r):
    return [v for k, v in r.headers.multi_items() if k.lower() == "set-cookie"]


@pytest.fixture
def off(world, monkeypatch):
    monkeypatch.delenv("GUEST_REPORTS_ENABLED", raising=False)
    return world


@pytest.fixture
def google(world, monkeypatch):
    calls = []

    class O:
        async def authorize_redirect(self, request, redirect_uri, **kw):
            calls.append(kw)
            return RedirectResponse("https://accounts.google.test/a", status_code=302)
    holder = type("H", (), {"google": O()})()
    monkeypatch.setattr(world["rt"], "oauth", holder)
    return calls


# 1. status endpoint
def test_status_signed_out_is_false_and_never_cached(world):
    r = world["client"].get("/api/me/status")
    assert r.status_code == 200 and r.json() == {"signed_in": False} and "no-store" in r.headers["cache-control"]


def test_status_signed_in_reports_the_account_only(world):
    c = world["client"]
    signup_with_code(c, "me@example.com", resume="0")
    r = c.get("/api/me/status")
    assert r.json() == {"signed_in": True, "name": "me@example.com"} and "no-store" in r.headers["cache-control"]
    c.post("/logout", follow_redirects=False)
    assert c.get("/api/me/status").json() == {"signed_in": False}


# 2. caching of /get-leads
def test_no_cookie_stays_public_and_sets_nothing(world):
    r = world["client"].get("/get-leads")
    assert r.headers["cache-control"].startswith("public") and not _set_cookies(r)


def test_a_response_carrying_a_session_cookie_is_never_shared_cacheable(world):
    c = world["client"]
    signup_with_code(c, "cache@example.com", resume="0")
    r = c.get("/get-leads")
    assert any(s.startswith("session=") for s in _set_cookies(r))
    cc = r.headers["cache-control"]                      # the route says private; index.add_no_cache_headers turns any non-public value into no-store
    assert not cc.startswith("public") and "no-store" in cc


def test_the_html_is_identical_signed_in_and_signed_out(world):
    c = world["client"]
    before = c.get("/get-leads").text
    signup_with_code(c, "same@example.com", resume="0")
    after = c.get("/get-leads").text
    assert before == after and "same@example.com" not in after


# 3. "Sign in" navigation
def test_sign_in_links_go_to_the_sign_in_entry_when_guest_reports_are_on(world):
    h = world["client"].get("/get-leads").text
    assert h.count('href="/get-leads/signup?from=get-leads">Sign in') == 2 and "/api/me/status" in h


def test_sign_in_links_stay_on_the_home_page_when_guest_reports_are_off(off):
    h = off["client"].get("/get-leads").text
    assert h.count('href="/">Sign in') == 2 and "/get-leads/signup?from=get-leads" not in h


# 4. return to /get-leads after signing in (email sign-up and email sign-in)
def test_email_sign_up_from_the_sign_in_entry_returns_to_get_leads(world):
    c = world["client"]
    r = c.get("/get-leads/signup?from=get-leads")
    assert r.status_code == 200 and "Sign in or create your free account" in r.text
    assert signup_with_code(c, "back@example.com", resume="0").json()["redirect"] == "/get-leads"


def test_email_sign_in_from_the_sign_in_entry_returns_to_get_leads(world):
    c = world["client"]
    signup_with_code(c, "ret@example.com", resume="0")
    c.post("/logout", follow_redirects=False)
    c.get("/get-leads/signup?from=get-leads")
    r = c.post("/login", data={"email": "ret@example.com", "password": "correct-horse-1"}, headers=JSON)
    assert r.json()["redirect"] == "/get-leads"


@pytest.mark.parametrize("value", [None, "", "x", "/get-leads", "//evil.example", "https://evil.example"])
def test_any_other_from_value_keeps_onboarding(world, value):
    c = world["client"]
    c.get("/get-leads/signup" + ("" if value is None else "?from=" + value))
    assert signup_with_code(c, "o%s@example.com" % abs(hash(value)), resume="0").json()["redirect"] == "/onboarding"


def test_allowlist_accepts_exactly_get_leads():
    assert post_login.safe_next("/get-leads") == "/get-leads"
    for bad in ("/get-leads/", "/get-leads/x", "/get-leads?x=1", "/get-leads\n", "//get-leads", "/get-leadsx"):
        assert post_login.safe_next(bad) is None, bad


# 5. Google account chooser: only the /get-leads sign-up page asks for it
def test_choose_1_asks_google_for_the_account_chooser(world, google):
    r = world["client"].get("/auth/google/login?choose=1", follow_redirects=False)
    assert r.status_code == 302 and google == [{"prompt": "select_account"}]


def test_every_other_google_button_is_unchanged(world, google):
    c = world["client"]
    c.get("/auth/google/login", follow_redirects=False)
    c.get("/auth/google/login?resume=1", follow_redirects=False)
    c.get("/auth/google/login?choose=yes", follow_redirects=False)
    assert google == [{}, {}, {}]


def test_the_get_leads_sign_up_page_uses_the_chooser_and_chat_pages_do_not(world):
    c = world["client"]
    assert 'href="/auth/google/login?choose=1"' in c.get("/get-leads/signup").text
    assert 'href="/auth/google/login?choose=1"' in c.get("/get-leads/signup?from=get-leads").text
    assert "choose=1" not in c.get("/").text


# 6. the guest report path is untouched
def test_find_my_leads_still_starts_a_report(world):
    r = world["client"].post("/get-leads/start", data={"website": "acme.com", "form_id": "hero"}, headers={"x-forwarded-for": "203.0.113.5"},
                             follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/report/")


def test_flag_off_find_my_leads_still_goes_to_the_profile(off):
    r = off["client"].post("/get-leads/start", data={"website": "acme.com", "form_id": "hero"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/leads/profile"
