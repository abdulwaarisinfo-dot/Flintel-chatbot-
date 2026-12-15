"""tests/test_onboarding_and_no_website.py - /onboarding (validation, prefill, write-through ProfileStore) and the no-website path (description report,
"Just sign up"). Real routes on the fixture app from test_guest_claim_flow; nothing is fetched, no model is called."""
import re
import socket

import pytest

import funnel
import guest_report as gr
from tests.otp_helpers import signup_with_code
from tests.test_guest_claim_flow import AI, JSON, claim, lead, new_user_via_email, start_report, world  # noqa: F401  (fixtures + helpers)
from tests.test_guest_gate import auth, env, gg  # noqa: F401  (fixtures world depends on)

GOOD = {"sells": "invoicing software for freelancers", "ideal_customers": "freelancers", "problems_solved": "late payments", "where": "", "competitors": "",
        "business_name": "Acme"}


# ───────────── onboarding ─────────────
def test_signed_out_onboarding_remembers_the_path_and_sign_in_returns_to_it(world):
    w = world
    c = w["client"]
    signup_with_code(c, "o@example.com", resume="0")
    c.post("/logout", follow_redirects=False)
    r = c.get("/onboarding", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/"
    assert c.post("/login", data={"email": "o@example.com", "password": "correct-horse-1"}, headers=JSON).json()["redirect"] == "/onboarding"


def test_no_report_means_empty_fields_and_a_name_field(world):
    c = world["client"]
    signup_with_code(c, "e@example.com", resume="0")
    h = c.get("/onboarding").text
    assert 'name="business_name" type="text"' in h and "Tell us a little about your business" in h and "We filled this in" not in h
    assert not re.search(r"<textarea[^>]*>[^<]+</textarea>", h)
    for want in ("What you sell", "Who buys it", "Problems you solve", "Where you serve", "Competitors", "Start finding leads"):
        assert want in h


def test_prefilled_from_the_report_and_the_name_comes_from_the_domain(world):
    w = world
    rid = start_report(w)
    w["client"].post(f"/report/{rid}/bind")
    new_user_via_email(w, "p@example.com")
    claim(w["client"], rid)
    h = w["client"].get("/onboarding").text
    assert "We filled this in from your report" in h and 'value="acme.com"' in h and "invoicing software for freelancers" in h and 'name="business_name" type="text"' not in h


@pytest.mark.parametrize("data,field", [
    ({**GOOD, "sells": "too short"}, "sells"),
    ({**GOOD, "business_name": "", "website": ""}, "business_name"),
    ({**GOOD, "website": "not a url at all"}, "website"),
])
def test_validation_errors_are_shown_and_nothing_is_saved(world, data, field):
    w = world
    c = w["client"]
    signup_with_code(c, "v@example.com", resume="0")
    r = c.post("/onboarding", data=data, follow_redirects=False)
    assert r.status_code == 422 and 'id="form-errors"' in r.text
    assert w["stores"]["profiles"].get("v@example.com") is None


def test_valid_post_writes_through_validate_and_the_store_then_goes_to_the_dashboard(world):
    w = world
    c = w["client"]
    signup_with_code(c, "s@example.com", resume="0")
    r = c.post("/onboarding", data=dict(GOOD, where="Berlin, Munich", competitors="Xero, FreshBooks"), follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/leads"
    p = w["stores"]["profiles"].get("s@example.com")
    assert p["user"]["geography"] == {"scope": "region", "places": ["Berlin", "Munich"]} and p["user"]["competitors"] == ["Xero", "FreshBooks"]
    assert p["user"]["business_name"] == "Acme" and p["derived"] and p["onboarded_at"] and p["version"] == 1
    assert c.get("/leads").status_code == 200
    assert "Berlin, Munich" in c.get("/onboarding").text                                   # the person's own words are what is shown now


@pytest.mark.parametrize("where", ["", "Worldwide", "global", "Anywhere"])
def test_blank_or_worldwide_means_worldwide(world, where):
    w = world
    c = w["client"]
    signup_with_code(c, "w@example.com", resume="0")
    assert c.post("/onboarding", data=dict(GOOD, where=where), follow_redirects=False).status_code == 303
    assert w["stores"]["profiles"].get("w@example.com")["user"]["geography"] == {"scope": "worldwide", "places": []}


def test_the_ai_geography_scope_is_kept_when_the_place_is_unchanged(world):
    w = world
    rid = start_report(w)
    w["client"].post(f"/report/{rid}/bind")
    new_user_via_email(w, "g@example.com")
    claim(w["client"], rid)
    c = w["client"]
    c.post("/onboarding", data=dict(GOOD, where="Canada", website="https://acme.com"), follow_redirects=False)
    assert w["stores"]["profiles"].get("g@example.com")["user"]["geography"] == {"scope": "country", "places": ["Canada"]}


def test_ai_text_in_the_prefill_is_escaped(world):
    w = world
    rid = start_report(w)
    w["rstore"].reports.update_one({"report_id": rid}, {"$set": {"ai": {"profile": dict(AI, sells=['</textarea><script>alert(1)</script>'], summary="x")}}})
    w["client"].post(f"/report/{rid}/bind")
    new_user_via_email(w, "x@example.com")
    claim(w["client"], rid)
    h = w["client"].get("/onboarding").text
    assert "<script>alert(1)" not in h and "&lt;script&gt;alert(1)" in h


def test_email_verification_state_never_blocks_onboarding(world, monkeypatch):
    w = world
    import email_verification
    c = w["client"]
    signup_with_code(c, "nv@example.com", resume="0")
    monkeypatch.setattr(email_verification, "default_store", lambda: (_ for _ in ()).throw(AssertionError("verification consulted")))
    assert c.get("/onboarding").status_code == 200
    assert c.post("/onboarding", data=GOOD, follow_redirects=False).status_code == 303


def test_onboarding_headers_ids_and_labels(world):
    c = world["client"]
    signup_with_code(c, "h@example.com", resume="0")
    r = c.post("/onboarding", data={**GOOD, "sells": "x"}, follow_redirects=False)
    for resp in (c.get("/onboarding"), r):
        assert "noindex" in resp.headers["x-robots-tag"] and "no-store" in resp.headers["cache-control"]
        ids = re.findall(r'\bid="([^"]+)"', resp.text)
        assert len(ids) == len(set(ids))
        for f in re.findall(r'<label[^>]*for="([^"]+)"', resp.text):
            assert f'id="{f}"' in resp.text
        assert resp.text.count("<h1") == 1


def test_a_signed_out_post_changes_nothing(world):
    w = world
    r = w["client"].post("/onboarding", data=GOOD, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/" and w["stores"]["profiles"].c.count_documents({}) == 0


def test_a_user_cannot_write_another_users_profile_through_the_form(world):
    w = world
    c = w["client"]
    signup_with_code(c, "me@example.com", resume="0")
    c.post("/onboarding", data=dict(GOOD, owner_key="victim@example.com", email="victim@example.com"), follow_redirects=False)
    assert w["stores"]["profiles"].get("victim@example.com") is None and w["stores"]["profiles"].get("me@example.com")


# ───────────── no-website path ─────────────
@pytest.fixture
def off(world, monkeypatch):
    monkeypatch.delenv("GUEST_REPORTS_ENABLED", raising=False)
    monkeypatch.setattr(gr, "default_store", lambda: (_ for _ in ()).throw(AssertionError("store touched with the flag off")))
    return world


def test_flag_off_no_describe_option_no_store_and_redirects(off):
    c = off["client"]
    h = c.get("/get-leads").text
    assert "Describe your business" not in h and "nosite" not in h and "/get-leads/describe" not in h
    r = c.post("/get-leads/describe", data={"description": "we sell dog biscuits to pet shops"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/get-leads"
    r = c.get("/get-leads/signup", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/get-leads"


def test_flag_on_the_landing_page_offers_the_no_website_option(world):
    h = world["client"].get("/get-leads").text
    assert "No website? Describe your business" in h and 'action="/get-leads/describe"' in h and 'href="/get-leads/signup"' in h
    ids = re.findall(r'\bid="([^"]+)"', h)
    assert len(ids) == len(set(ids))


def test_a_description_creates_a_report_without_any_fetch(world, monkeypatch):
    w = world
    started = []
    import report_job
    monkeypatch.setattr(report_job, "start", lambda rid, deps=None: started.append(rid))
    monkeypatch.setattr(socket, "create_connection", lambda *a, **k: (_ for _ in ()).throw(AssertionError("network used")))
    import business_profile
    monkeypatch.setattr(business_profile, "analyze_website", lambda *a, **k: (_ for _ in ()).throw(AssertionError("site fetched")))
    r = w["client"].post("/get-leads/describe", data={"description": "We make dog biscuits for pet shops", "location": "Leeds"}, headers={"x-forwarded-for": "203.0.113.7"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/report/")
    rid = r.headers["location"].rsplit("/", 1)[1]
    doc = w["rstore"].get(rid)
    assert doc["kind"] == "description" and doc["domain"] is None and doc["description"] == "We make dog biscuits for pet shops Based in Leeds." and started == [rid]
    assert "description_submitted" in [e["event"] for e in w["events"].docs]
    assert "Building your report" in w["client"].get(f"/report/{rid}").text


@pytest.mark.parametrize("text", ["", "short", "   a   b   "])
def test_a_too_short_description_is_refused_with_a_message_and_stores_nothing(world, text):
    w = world
    r = w["client"].post("/get-leads/describe", data={"description": text}, follow_redirects=False)
    assert r.status_code == 422 and "Describe what you sell in a sentence" in r.text and 'role="alert"' in r.text
    assert w["rstore"].reports.docs == []


def test_the_description_is_escaped_when_shown_back(world):
    r = world["client"].post("/get-leads/describe", data={"description": '<b>x</b>'}, follow_redirects=False)
    assert r.status_code == 422 and "<b>x</b>" not in r.text and "&lt;b&gt;x&lt;/b&gt;" in r.text


def test_description_reports_are_rate_limited_like_url_reports(world, monkeypatch):
    w = world
    monkeypatch.setenv("GUEST_REPORT_GUEST_DAILY_LIMIT", "1")
    d = {"description": "We make dog biscuits for pet shops"}
    assert w["client"].post("/get-leads/describe", data=d, follow_redirects=False).status_code == 303
    r = w["client"].post("/get-leads/describe", data=d, follow_redirects=False)
    assert r.status_code == 429 and "limit" in r.text.lower()


def test_a_finished_description_report_shows_what_the_person_wrote(world):
    w = world
    rid = w["client"].post("/get-leads/describe", data={"description": "We make dog biscuits for pet shops"}, follow_redirects=False).headers["location"].rsplit("/", 1)[1]
    w["rstore"].reports.update_one({"report_id": rid}, {"$set": {"status": "done", "ai_mode": "ai", "ai": {"profile": AI}, "leads": [lead(0), lead(1), lead(2)], "counts": {"qualified": 3}}})
    assert "You told us: We make dog biscuits for pet shops" in w["client"].get(f"/report/{rid}").text


def test_just_sign_up_goes_to_sign_up_then_onboarding_with_empty_fields(world):
    w = world
    c = w["client"]
    r = c.get("/get-leads/signup")
    assert r.status_code == 200 and "Create your free account" in r.text and "noindex" in r.headers["x-robots-tag"] and "/bind" not in r.text.split("var BIND")[1].split(";")[0]
    r = signup_with_code(c, "nosite@example.com", resume="0")
    assert r.json()["redirect"] == "/onboarding"
    h = c.get("/onboarding").text
    assert "Tell us a little about your business" in h and w["stores"]["profiles"].get("nosite@example.com") is None
    assert c.post("/onboarding", data=GOOD, follow_redirects=False).headers["location"] == "/leads"
