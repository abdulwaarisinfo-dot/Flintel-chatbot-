"""tests/test_guest_email_flow_browser.py - the guest report -> e-mail sign-up / sign-in -> claim -> onboarding -> dashboard path in REAL Chromium against
the REAL app served by uvicorn on 127.0.0.1 (mongomock users, fake password hasher, e-mail delivery mocked: the 6-digit code is captured server-side).
Real: the page script, the polling script, the cookies and redirects, every route. NOT real: an actual mailer, Google/Apple, the model, Reddit/HN
(the finished report row is written by the test), production proxy/HTTPS/host settings.
Skipped when Chromium or Playwright is unavailable."""
import os
import socket
import threading
import time
from unittest import mock

import pytest

import email_verification as ev
import guest_report as gr
from tests.test_guest_claim_flow import AI, lead, world  # noqa: F401  (fixtures + helpers)
from tests.test_guest_gate import auth, env, gg  # noqa: F401
from tests.otp_helpers import fresh_codes_collection

SHOTS = os.environ.get("GUEST_FLOW_SHOTS")           # a directory: when set, screenshots of /onboarding are written there


@pytest.fixture
def live(world, monkeypatch):
    import uvicorn
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    server = uvicorn.Server(uvicorn.Config(world["idx"].app, host="127.0.0.1", port=port, log_level="warning", lifespan="off"))
    th = threading.Thread(target=server.run, daemon=True)
    th.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    assert server.started, "uvicorn did not start"
    codes = []
    fresh_codes_collection()
    patcher = mock.patch.object(ev, "send_code", side_effect=lambda to, code: codes.append((to, code)))
    patcher.start()
    world.update(base=f"http://127.0.0.1:{port}", codes=codes)
    yield world
    patcher.stop()
    server.should_exit = True
    th.join(timeout=5)


def wait_for(fn, what, timeout=10.0):
    end = time.time() + timeout
    while time.time() < end:
        v = fn()
        if v:
            return v
        time.sleep(0.05)
    raise AssertionError(f"timed out waiting for {what}")


def new_page(browser, base, width=375):
    ctx = browser.new_context(viewport={"width": width, "height": 900})
    pg = ctx.new_page()
    pg.route("**/*", lambda r: r.continue_() if r.request.url.startswith(base) else r.abort())       # no fonts / CDN: the page must work alone
    errors = []
    pg.on("pageerror", lambda e: errors.append(str(e)))
    pg.errors = errors
    return ctx, pg


def make_done(w, pg, base, site="acme.com"):
    pg.goto(base + "/get-leads")
    pg.fill("#hero-website", site)
    pg.click("#start button[data-submit]")
    pg.wait_for_url("**/report/*")
    rid = pg.url.rsplit("/", 1)[1]
    assert pg.locator("#rp-title").inner_text().startswith("Building your report")
    w["rstore"].reports.update_one({"report_id": rid}, {"$set": {"status": "done", "ai_mode": "ai", "ai": {"profile": AI, "mode": "ai"},
                                   "leads": [lead(i, "High potential" if i == 0 else "Relevant") for i in range(5)], "counts": {"qualified": 5}}})
    pg.wait_for_selector("text=We found 5 leads for you", timeout=15000)          # the polling script saw "done" and reloaded
    return rid


def test_new_account_by_email_from_the_report_page_to_the_dashboard(live, integrity_browser):
    w = live
    base = w["base"]
    ctx, pg = new_page(integrity_browser, base)
    rid = make_done(w, pg, base)
    # the page shows only the 3 free leads, each with a View Post link; the locked leads' source links are absent
    html = pg.content()
    assert html.count("<article") == 3 and html.count("View Post") == 3
    assert all(f"/r/x/comments/{i}/t/" in html for i in (0, 1, 2))
    assert not any(f"/comments/{i}/" in html for i in (3, 4))
    pg.click("#cta-email")
    assert pg.locator("#a-email").is_visible()
    pg.fill("#a-email", "browser@example.com")
    pg.click("#a-go")                                           # Send my code
    code = wait_for(lambda: next((c for t, c in w["codes"] if t == "browser@example.com"), None), "the mailed code")
    pg.wait_for_selector("#w-code:not([hidden])")
    pg.fill("#a-code", code)
    pg.click("#a-go")                                           # Verify code
    pg.wait_for_selector("#w-pass2:not([hidden])")
    pg.fill("#a-pass", "correct-horse-1")
    pg.fill("#a-pass2", "correct-horse-1")
    pg.click("#a-go")                                           # Create account -> redirect -> claim -> onboarding
    pg.wait_for_url("**/onboarding", timeout=15000)
    assert w["rstore"].get(rid)["claimed_by"] == "browser@example.com"
    assert pg.input_value("#f-sells") == "invoicing software for freelancers" and pg.input_value("#f-where") == "Canada"
    if SHOTS:
        os.makedirs(SHOTS, exist_ok=True)
        pg.screenshot(path=os.path.join(SHOTS, "onboarding-375-live.png"), full_page=True)
    pg.click("text=Start finding leads")
    pg.wait_for_url("**/leads", timeout=15000)
    pg.goto(base + "/leads/my")
    assert "Looking for a tool number 0" in pg.content()
    assert pg.errors == [], pg.errors
    ctx.close()


def test_existing_account_signs_in_from_the_report_page_and_a_second_claim_visit_changes_nothing(live, integrity_browser):
    w = live
    base = w["base"]
    # the account exists first (created through the real endpoints)
    ctx0, pg0 = new_page(integrity_browser, base)
    make_done(w, pg0, base, "first.example")
    pg0.click("#cta-email")
    pg0.fill("#a-email", "again@example.com")
    pg0.click("#a-go")
    code = wait_for(lambda: next((c for t, c in w["codes"] if t == "again@example.com"), None), "the mailed code")
    pg0.fill("#a-code", code)
    pg0.click("#a-go")
    pg0.fill("#a-pass", "correct-horse-1")
    pg0.fill("#a-pass2", "correct-horse-1")
    pg0.click("#a-go")
    pg0.wait_for_url("**/onboarding", timeout=15000)
    pg0.click("text=Start finding leads")
    pg0.wait_for_url("**/leads", timeout=15000)
    ctx0.close()
    # a NEW browser (new guest cookie) makes a new report and signs IN with the existing account
    ctx, pg = new_page(integrity_browser, base)
    rid = make_done(w, pg, base, "second.example")
    pg.click("#cta-signin")
    pg.fill("#a-email", "again@example.com")
    pg.fill("#a-pass", "correct-horse-1")
    pg.click("#a-go")
    pg.wait_for_url("**/leads", timeout=15000)                   # existing profile: straight to the dashboard
    assert w["rstore"].get(rid)["claimed_by"] == "again@example.com"
    prof = w["stores"]["profiles"].get("again@example.com")
    assert prof["claimed_report"] != rid                         # the earlier profile was not overwritten by the second report
    n = len(w["stores"]["leads"].list_leads("again@example.com"))
    pg.goto(base + f"/report/{rid}/claim")                       # a second visit of the claim link
    pg.wait_for_url("**/leads")
    assert len(w["stores"]["leads"].list_leads("again@example.com")) == n and len(w["stores"]["leads"].list_scans("again@example.com")) == 2
    ctx.close()


def test_another_browser_with_the_leaked_link_cannot_claim(live, integrity_browser):
    w = live
    base = w["base"]
    ctx, pg = new_page(integrity_browser, base)
    rid = make_done(w, pg, base)
    ctx2, pg2 = new_page(integrity_browser, base)                # a different browser: no guest cookie, no session binding
    pg2.goto(base + f"/report/{rid}")                            # reading is public by the unguessable id
    assert "We found 5 leads" in pg2.content()
    pg2.click("#cta-email")
    pg2.fill("#a-email", "thief@example.com")
    pg2.click("#a-go")
    code = wait_for(lambda: next((c for t, c in w["codes"] if t == "thief@example.com"), None), "the mailed code")
    pg2.fill("#a-code", code)
    pg2.click("#a-go")
    pg2.fill("#a-pass", "correct-horse-1")
    pg2.fill("#a-pass2", "correct-horse-1")
    pg2.click("#a-go")
    pg2.wait_for_url("**/", timeout=15000)                       # the bind was refused, so sign-up lands on the home page, not the claim
    assert w["rstore"].get(rid)["claimed_by"] is None
    resp = pg2.goto(base + f"/report/{rid}/claim")
    assert resp.status == 403 and "can't be opened from this browser" in pg2.content()
    assert w["stores"]["leads"].list_leads("thief@example.com") == []
    ctx.close()
    ctx2.close()
