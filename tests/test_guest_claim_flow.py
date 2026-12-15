"""tests/test_guest_claim_flow.py - guest report -> sign-up/sign-in -> claim -> onboarding, through the REAL routes of the app (mongomock users, fake
password hasher as in test_guest_gate, e-mail delivery mocked). Real: the report routes, session binding, /signup/code, /signup/verify, /signup, /login,
_post_auth_target, the claim, the lead and profile stores (on mongomock). NOT real: Google/Apple login, an actual mailer, a real browser."""
import mongomock
import pytest

import funnel
import guest_report as gr
import lead_store
import business_profile
from tests.guest_report_fakes import FakeCollection
from tests.otp_helpers import fresh_codes_collection, request_code, signup_with_code
from tests.test_guest_gate import auth, env, gg, fake  # noqa: F401  (fixtures)

SALT = "a-test-salt-that-is-long-enough"
JSON = {"Accept": "application/json"}
AI = {"summary": "Acme makes invoicing software.", "sells": ["invoicing software for freelancers"], "ideal_customers": ["freelancers"],
      "problems_solved": ["late payments"], "geography": {"scope": "country", "places": ["Canada"]}, "competitors": ["Xero"], "product_terms": []}


def lead(i, label="Relevant"):
    return {"platform": "reddit", "source_id": f"src{i}", "url": f"https://www.reddit.com/r/x/comments/{i}/t/", "author": "someone", "title": f"t{i}",
            "text": f"b{i}", "label": label, "intent": "DIRECT_BUYING_INTENT", "retrieved_at": "2026-12-12T10:00:00+00:00", "community": "r/x", "explanation": "asks for a tool",
            "fit": "strong", "geography": "unknown", "limitations": [], "reasons": ["asks for a tool"], "suggested_opener": "Hi - happy to help.", "published_at": "2026-12-10T10:00:00+00:00", "recency": "recent", "score": 90,
            "evidence": {"kind": "exact_quote", "quote": f"Looking for a tool number {i}"}, "status": "new"}


@pytest.fixture
def world(auth, monkeypatch):
    import lead_routes
    monkeypatch.setenv("GUEST_REPORTS_ENABLED", "true")
    monkeypatch.setenv("GUEST_REPORT_IP_SALT", SALT)
    gr._logged.clear()
    rstore = gr.GuestReportStore(FakeCollection(), FakeCollection())
    assert rstore.ensure_indexes()
    events = FakeCollection()
    monkeypatch.setattr(gr, "default_store", lambda: rstore)
    monkeypatch.setattr(funnel, "_default_collection", lambda: events)
    import report_job
    monkeypatch.setattr(report_job, "start", lambda rid, deps=None: None)
    mdb = mongomock.MongoClient()["claim_flow"]
    stores = {"profiles": business_profile.ProfileStore(mdb["profiles"]), "leads": lead_store.LeadStore(mdb["scans"], mdb["leads"], mdb["quota"])}
    monkeypatch.setattr(lead_routes, "_STORES", stores)
    for name in ("get_current_user", "templates", "log"):        # lead_routes binds these at import; the fixture app is rebuilt per test
        monkeypatch.setattr(lead_routes, name, getattr(auth["idx"], name))
    auth.update(rstore=rstore, events=events, stores=stores)
    return auth


def start_report(w, n_leads=5, client=None):
    """A guest submits a URL (real route); the job result is written straight into the row. -> report id."""
    c = client or w["client"]
    r = c.post("/get-leads/start", data={"website": "acme.com", "form_id": "hero"}, headers={"x-forwarded-for": "203.0.113.5"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/report/"), r.text[:200]
    rid = r.headers["location"].rsplit("/", 1)[1]
    w["rstore"].reports.update_one({"report_id": rid}, {"$set": {"status": "done", "ai_mode": "ai", "ai": {"profile": AI, "mode": "ai"},
                                   "leads": [lead(i, "High potential" if i == 0 else "Relevant") for i in range(n_leads)], "counts": {"qualified": n_leads}}})
    return rid


def claim(c, rid):
    return c.get(f"/report/{rid}/claim", follow_redirects=False)


def new_user_via_email(w, email="new@example.com", extra=None):
    return signup_with_code(w["client"], email, resume="0", extra=extra)


# ───────────── the whole path, new account ─────────────
def test_guest_to_dashboard_with_a_new_account_by_email(world):
    w = world
    c = w["client"]
    rid = start_report(w)
    page = c.get(f"/report/{rid}")
    assert page.status_code == 200 and "We found 5 leads" in page.text
    assert c.post(f"/report/{rid}/bind").status_code == 204                      # the page script does this when the panel opens
    r = new_user_via_email(w)
    body = r.json()
    assert r.status_code == 200 and body["ok"] is True and body["redirect"] == f"/report/{rid}/claim"
    r = claim(c, rid)
    assert r.status_code == 303 and r.headers["location"] == "/onboarding"
    leads = w["stores"]["leads"].list_leads("new@example.com")
    assert len(leads) == 5 and {l["status"] for l in leads} == {"new"} and all(l["from_guest_report"] == rid for l in leads)
    prof = w["stores"]["profiles"].get("new@example.com")
    assert prof["source"] == "guest_report" and prof["user"] == {} and prof["ai"]["sells"] == AI["sells"] and prof["website"]["url"] == "https://acme.com"
    # onboarding, prefilled from the report
    page = c.get("/onboarding")
    assert page.status_code == 200 and "invoicing software for freelancers" in page.text and "Canada" in page.text and "Xero" in page.text
    r = c.post("/onboarding", data={"sells": "invoicing software for freelancers", "ideal_customers": "freelancers", "problems_solved": "late payments",
                                    "where": "Canada", "competitors": "Xero", "business_name": "acme.com", "website": "https://acme.com"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/leads"
    prof = w["stores"]["profiles"].get("new@example.com")
    assert prof["user"]["sells"] == "invoicing software for freelancers" and prof["user"]["geography"] == {"scope": "country", "places": ["Canada"]}
    assert prof["ai"]["sells"] == AI["sells"] and prof["onboarded_at"] and prof["claimed_report"] == rid
    # the dashboard shows the claimed leads
    dash = c.get("/leads/my")
    assert dash.status_code == 200 and "Looking for a tool number 0" in dash.text
    names = [e["event"] for e in w["events"].docs]
    assert names.count("signup_completed") == 1 and names.count("onboarding_started") == 1 and names.count("onboarding_completed") == 1


def test_an_existing_account_with_a_profile_logs_in_and_lands_on_leads_without_overwriting(world):
    w = world
    c = w["client"]
    signup_with_code(c, "old@example.com", resume="0")                         # the account exists (and the browser is signed in as it)
    c.post("/logout", follow_redirects=False)
    w["stores"]["profiles"].save("old@example.com", business_profile.build({"business_name": "Mine", "sells": "my own product line here", "ideal_customers": "",
                                 "problems_solved": "", "competitors": [], "product_terms": [], "exclusions": [], "notes": "", "website": None,
                                 "geography": {"scope": "worldwide", "places": []}}))
    rid = start_report(w)
    assert c.post(f"/report/{rid}/bind").status_code == 204
    r = c.post("/login", data={"email": "old@example.com", "password": "correct-horse-1"}, headers=JSON)
    assert r.status_code == 200 and r.json()["redirect"] == f"/report/{rid}/claim"
    r = claim(c, rid)
    assert r.status_code == 303 and r.headers["location"] == "/leads"
    prof = w["stores"]["profiles"].get("old@example.com")
    assert prof["user"]["business_name"] == "Mine" and "source" not in prof          # the existing profile is untouched
    assert len(w["stores"]["leads"].list_leads("old@example.com")) == 5            # the report's leads still arrive


def test_an_existing_account_without_a_profile_gets_the_onboarding_branch(world):
    w = world
    c = w["client"]
    signup_with_code(c, "noprof@example.com", resume="0")
    c.post("/logout", follow_redirects=False)
    rid = start_report(w)
    c.post(f"/report/{rid}/bind")
    assert c.post("/login", data={"email": "noprof@example.com", "password": "correct-horse-1"}, headers=JSON).json()["redirect"] == f"/report/{rid}/claim"
    assert claim(c, rid).headers["location"] == "/onboarding"


# ───────────── idempotency, one claim, ownership ─────────────
@pytest.mark.parametrize("account", ["new", "existing"])
def test_a_second_claim_does_nothing_for_both_account_branches(world, account):
    w = world
    c = w["client"]
    if account == "existing":
        signup_with_code(c, "e@example.com", resume="0")
        c.post("/logout", follow_redirects=False)
    rid = start_report(w)
    c.post(f"/report/{rid}/bind")
    if account == "new":
        new_user_via_email(w, "e@example.com")
    else:
        c.post("/login", data={"email": "e@example.com", "password": "correct-horse-1"}, headers=JSON)
    first = claim(c, rid)
    scans_after_first = len(w["stores"]["leads"].list_scans("e@example.com"))
    leads_after_first = w["stores"]["leads"].list_leads("e@example.com")
    prof_after_first = w["stores"]["profiles"].get("e@example.com")
    for _ in range(3):
        again = claim(c, rid)
        assert again.status_code == 303 and again.headers["location"] == first.headers["location"]
    assert len(w["stores"]["leads"].list_scans("e@example.com")) == scans_after_first == 1
    assert [l["lead_id"] for l in w["stores"]["leads"].list_leads("e@example.com")] == [l["lead_id"] for l in leads_after_first] and len(leads_after_first) == 5
    assert w["stores"]["profiles"].get("e@example.com")["created_at"] == prof_after_first["created_at"]
    assert [e["event"] for e in w["events"].docs].count("signup_completed") == 1


def test_a_status_the_user_changed_survives_a_second_claim(world):
    w = world
    c = w["client"]
    rid = start_report(w)
    c.post(f"/report/{rid}/bind")
    new_user_via_email(w, "keep@example.com")
    claim(c, rid)
    lid = w["stores"]["leads"].list_leads("keep@example.com")[0]["lead_id"]
    w["stores"]["leads"].set_status("keep@example.com", lid, "contacted")
    claim(c, rid)
    assert w["stores"]["leads"].get_lead("keep@example.com", lid)["status"] == "contacted"


def test_another_account_cannot_claim_a_claimed_report(world):
    w = world
    c = w["client"]
    rid = start_report(w)
    c.post(f"/report/{rid}/bind")
    new_user_via_email(w, "first@example.com")
    assert claim(c, rid).status_code == 303
    c.post("/logout", follow_redirects=False)
    # the SAME browser (cookie + guest cookie) signs in as someone else: the report is already taken
    signup_with_code(c, "second@example.com", resume="0", fresh=True)
    r = claim(c, rid)
    assert r.status_code == 403 and "already belongs to an account" in r.text
    assert w["stores"]["leads"].list_leads("second@example.com") == [] and w["stores"]["profiles"].get("second@example.com") is None


def test_a_leaked_report_id_alone_never_claims(world):
    w = world
    victim = w["client"]
    rid = start_report(w)
    assert "We found 5 leads" in victim.get(f"/report/{rid}").text
    # an attacker has the id (it is readable by design) and a valid account, but a different browser: no session binding, no guest cookie
    import starlette.testclient as tc
    attacker = tc.TestClient(w["idx"].app, base_url="https://flintel.test")
    signup_with_code(attacker, "attacker@example.com", resume="0")
    r = claim(attacker, rid)
    assert r.status_code == 403 and "can't be opened from this browser" in r.text
    assert w["stores"]["leads"].list_leads("attacker@example.com") == [] and w["stores"]["profiles"].get("attacker@example.com") is None
    assert w["rstore"].get(rid)["claimed_by"] is None
    # and the attacker cannot create the binding either
    assert attacker.post(f"/report/{rid}/bind").status_code == 403
    assert attacker.get(f"/report/{rid}/continue/google", follow_redirects=False).headers["location"] == "/auth/google/login"
    assert claim(attacker, rid).status_code == 403


def test_a_signed_out_visitor_cannot_claim_and_is_sent_to_the_report(world):
    w = world
    rid = start_report(w)
    r = claim(w["client"], rid)
    assert r.status_code == 303 and r.headers["location"] == f"/report/{rid}" and w["rstore"].get(rid)["claimed_by"] is None


def test_the_guest_cookie_alone_is_enough_when_the_session_binding_is_lost(world):
    w = world
    c = w["client"]
    rid = start_report(w)
    new_user_via_email(w, "cookie@example.com")                                # never bound: the session has no pending_report
    assert claim(c, rid).headers["location"] == "/onboarding"


def test_unfinished_unknown_and_expired_reports_cannot_be_claimed(world):
    w = world
    c = w["client"]
    rid = start_report(w)
    w["rstore"].reports.update_one({"report_id": rid}, {"$set": {"status": "running"}})
    assert c.post(f"/report/{rid}/bind").status_code == 403
    new_user_via_email(w, "x@example.com")
    assert claim(c, rid).status_code == 404
    assert claim(c, gr.new_report_id()).status_code == 404 and claim(c, "bad").status_code == 404
    w["rstore"].reports.update_one({"report_id": rid}, {"$set": {"status": "done", "expires_at": gr._utc() - gr.timedelta(hours=1)}})
    assert claim(c, rid).status_code == 410


def test_a_crashed_claim_is_finished_by_the_next_call_without_duplicates(world, monkeypatch):
    w = world
    c = w["client"]
    rid = start_report(w)
    new_user_via_email(w, "crash@example.com")
    real = w["stores"]["leads"].save_scan
    monkeypatch.setattr(w["stores"]["leads"], "save_scan", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db hiccup")))
    assert claim(c, rid).status_code == 503
    assert w["rstore"].get(rid)["claimed_by"] == "crash@example.com" and not w["rstore"].get(rid).get("claim_done")
    monkeypatch.setattr(w["stores"]["leads"], "save_scan", real)
    assert claim(c, rid).headers["location"] == "/onboarding"
    assert len(w["stores"]["leads"].list_leads("crash@example.com")) == 5 and w["rstore"].get(rid)["claim_done"] is True


def test_first_lead_opened_counts_once(world):
    w = world
    c = w["client"]
    rid = start_report(w)
    new_user_via_email(w, "open@example.com")
    claim(c, rid)
    lid = w["stores"]["leads"].list_leads("open@example.com")[0]["lead_id"]
    assert c.get(f"/leads/item/{lid}").status_code == 200 and c.get(f"/leads/item/{lid}").status_code == 200
    assert [e["event"] for e in w["events"].docs].count("first_lead_opened") == 1


# ───────────── the sign-up side: session carries the report, Google entry ─────────────
def test_the_bind_survives_the_whole_email_round_trip_and_is_cleared_after_the_claim(world):
    w = world
    c = w["client"]
    rid = start_report(w)
    assert c.post(f"/report/{rid}/bind").status_code == 204
    fresh_codes_collection()
    code = request_code(c, "trip@example.com")[1]
    assert c.post("/signup/verify", data={"email": "trip@example.com", "code": code}, headers=JSON).json()["ok"]
    r = c.post("/signup", data={"password": "correct-horse-1", "confirm_password": "correct-horse-1"}, headers=JSON)
    assert r.json()["redirect"] == f"/report/{rid}/claim"
    assert claim(c, rid).status_code == 303
    assert c.get("/onboarding").status_code == 200
    r2 = c.post("/signup/code", data={"email": "other@example.com"}, headers=JSON)          # nothing remembered any more
    assert w["rstore"].get(rid)["claimed_by"] == "trip@example.com"


@pytest.mark.parametrize("existing", [False, True])
def test_google_entry_binds_and_the_google_callback_lands_on_the_claim(world, monkeypatch, existing):
    """The Google round trip is SIMULATED: the callback's token exchange is faked, everything else (session, _post_auth_target, claim) is real.
    What real Google could still change is listed in the phase report."""
    from types import SimpleNamespace
    w = world
    c = w["client"]
    if existing:
        w["idx"].users_collection.insert_one({"email": "g@example.com", "name": "G", "google_id": "g1", "provider": "google"})

    async def token(request):
        return {"userinfo": {"sub": "g1", "email": "g@example.com", "name": "G"}}
    monkeypatch.setattr(w["rt"], "oauth", SimpleNamespace(google=SimpleNamespace(authorize_access_token=token)))
    rid = start_report(w)
    assert c.get(f"/report/{rid}/continue/google", follow_redirects=False).headers["location"] == "/auth/google/login"
    r = c.get("/auth/google/callback", follow_redirects=False)
    assert r.status_code in (302, 303, 307) and r.headers["location"] == f"/report/{rid}/claim"
    assert claim(c, rid).headers["location"] == "/onboarding"
    assert len(w["stores"]["leads"].list_leads("g@example.com")) == 5


def test_a_report_page_sign_in_uses_the_claim_path_in_the_json_redirect(world):
    w = world
    c = w["client"]
    signup_with_code(c, "pw@example.com", resume="0")
    c.post("/logout", follow_redirects=False)
    rid = start_report(w)
    c.post(f"/report/{rid}/bind")
    bad = c.post("/login", data={"email": "pw@example.com", "password": "wrong-password"}, headers=JSON)
    assert bad.status_code == 401
    ok = c.post("/login", data={"email": "pw@example.com", "password": "correct-horse-1"}, headers=JSON)
    assert ok.json()["redirect"] == f"/report/{rid}/claim"


def test_bind_counts_signup_clicked_once_and_google_entry_counts_too(world):
    w = world
    c = w["client"]
    rid = start_report(w)
    c.post(f"/report/{rid}/bind")
    c.get(f"/report/{rid}/continue/google", follow_redirects=False)
    assert [e["event"] for e in w["events"].docs].count("signup_clicked") == 2
    assert all(set(e) <= {"_id", "event", "report_id", "guest_hash", "ts", "delete_at"} for e in w["events"].docs)
