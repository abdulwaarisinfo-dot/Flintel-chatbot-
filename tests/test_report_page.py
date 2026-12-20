"""tests/test_report_page.py - GET /report/{id}: every state, locked-field leakage (source URLs and hidden leads must be ABSENT from guest HTML
and JSON), XSS escaping of AI and post text, noindex headers, expired and unknown ids. In-memory store, no network."""
import re
from datetime import datetime, timedelta, timezone

import pytest

import funnel
import guest_report as gr
import report_page
from tests.guest_report_fakes import FakeCollection
from tests.test_seo_basics import _client, app_env  # noqa: F401  (fixtures)

SALT = "a-test-salt-that-is-long-enough"
NOW = datetime.now(timezone.utc)
SECRET_URL = "https://www.reddit.com/r/secretsub/comments/zz9top/hidden_post_slug/"
SECRET_AUTHOR = "u_secret_author_77"
XSS = '<script>alert("x")</script><img src=x onerror=alert(1)>'


def lead(i, label="Relevant", quote=None, url=None):
    return {"platform": "reddit", "source_id": f"id{i}", "url": url or f"https://www.reddit.com/r/secretsub/comments/{i}/hidden_{i}/",
            "author": SECRET_AUTHOR, "title": f"hidden title {i}", "text": f"hidden body {i}", "community": "r/secretsub", "label": label,
            "published_at": (NOW - timedelta(days=2)).isoformat(), "recency": "recent", "outreach_draft": f"SECRET DRAFT {i}",
            "explanation": f"secret reason {i}", "reasons": [f"secret why {i}"], "score": 91,
            "evidence": {"kind": "exact_quote", "quote": quote or f"Looking for a tool that does thing number {i}"}}


@pytest.fixture
def env(app_env, monkeypatch):
    idx, _r, _d = app_env
    monkeypatch.setenv("GUEST_REPORTS_ENABLED", "true")
    monkeypatch.setenv("GUEST_REPORT_IP_SALT", SALT)
    gr._logged.clear()
    store = gr.GuestReportStore(FakeCollection(), FakeCollection())
    assert store.ensure_indexes()
    events = FakeCollection()
    monkeypatch.setattr(gr, "default_store", lambda: store)
    monkeypatch.setattr(funnel, "_default_collection", lambda: events)
    monkeypatch.setattr(report_page, "sources", lambda: [{"label": "Reddit", "kind": "Stored conversations (historical)"}])
    return _client(idx), store, events


def make(store, leads=None, status="done", ai_mode="ai", error=None, kind="url", stages=None, expired=False, ai=None):
    doc = store.create("guest1", kind, "acme.com" if kind == "url" else None, None if kind == "url" else "We sell dog biscuits")
    rid = doc["report_id"]
    fields = {"status": status, "ai_mode": ai_mode, "error": error, "leads": leads or [], "counts": {"qualified": len(leads or [])},
              "ai": {"profile": ai or {"summary": "Acme makes invoicing software.", "sells": ["invoicing software"], "ideal_customers": ["freelancers"],
                                        "problems_solved": ["late payments"], "geography": {"scope": "global", "places": ["Canada"]}, "competitors": ["Xero"]}}}
    if stages:
        fields["stages"] = stages
    if expired:
        fields["expires_at"] = NOW - timedelta(hours=1)
    store.reports.update_one({"report_id": rid}, {"$set": fields})
    return rid


def get(c, rid):
    return c.get(f"/report/{rid}")


# ── states ──
def test_done_state_shows_count_three_leads_and_the_sections_in_order(env):
    c, store, _ = env
    rid = make(store, [lead(i, "High potential" if i == 0 else "Relevant") for i in range(7)])
    r = get(c, rid)
    h = r.text
    assert r.status_code == 200 and "We found 7 leads for you" in h
    assert h.count("<article") == 3 and "4 more leads are locked too" in h and "Create a free account to open them" in h
    order = [h.index(x) for x in ("Here's what we understood about you", "3 free leads", "How Flintel finds clients", "How to reach out without being a spammer", "Open your leads with a free account")]
    assert order == sorted(order)
    assert "Looking for a tool that does thing number 0" in h and "High potential" in h and "2 days ago" in h and "Reddit" in h
    assert "Sign in" in h and "Continue with Google" in h and "Flintel never sends anything for you" in h
    assert "Stored conversations (historical)" in h


def test_the_high_potential_leads_are_the_free_ones(env):
    c, store, _ = env
    rid = make(store, [lead(0), lead(1), lead(2), lead(3, "High potential", quote="the high one"), lead(4)])
    assert "the high one" in get(c, rid).text


def test_few_leads_is_honest_and_never_padded(env):
    c, store, _ = env
    rid = make(store, [lead(0), lead(1)])
    h = get(c, rid).text
    assert "We found 2 qualified leads" in h and "fewer than 3" in h and "not padding" in h and h.count("<article") == 2 and "more lead" not in h


def test_zero_leads(env):
    c, store, _ = env
    h = get(c, make(store, [])).text
    assert "We found 0 qualified leads this time" in h and "<article" not in h and "fewer than 3" not in h     # (PRELAUNCH) approved wording
    assert 'href="/get-leads"' in h and "Try another website" in h


def test_basic_understanding_is_labelled(env):
    c, store, _ = env
    assert "Basic understanding" in get(c, make(store, [lead(0)] * 1, ai_mode="basic")).text


def test_progress_state_polls_status_and_has_a_noscript_refresh(env):
    c, store, _ = env
    rid = make(store, status="running", stages={"reading_site": {"state": "done"}, "understanding": {"state": "running"}})
    h = get(c, rid).text
    assert "Building your report" in h and "Reading your site" in h and "Understanding your business" in h and "Searching" in h and "Ranking what we found" in h
    assert '/status' in h and 'http-equiv="refresh"' in h and "<article" not in h and "Open your leads" not in h


def test_failed_state_has_an_honest_message_and_a_retry(env):
    c, store, _ = env
    h = get(c, make(store, status="failed", error="site_unreadable")).text
    assert "We could not read that website" in h and 'href="/get-leads"' in h and "Try again" in h


def test_failed_state_never_shows_internal_error_text(env):
    c, store, _ = env
    h = get(c, make(store, status="failed", error="Traceback: pymongo secret")).text
    assert "Traceback" not in h and "pymongo" not in h and "Something went wrong" in h


def test_expired_and_unknown_and_malformed_ids(env):
    c, store, _ = env
    r = get(c, make(store, [lead(0)], expired=True))
    assert r.status_code == 410 and "expired" in r.text and "Looking for a tool" not in r.text
    r = get(c, gr.new_report_id())
    assert r.status_code == 404 and "not found" in r.text.lower()
    for bad in ("short", "x" * 33, "..%2F..%2Fetc", "a" * 31 + "!"):
        assert get(c, bad).status_code == 404


def test_store_unavailable_is_a_503_not_a_crash(env, monkeypatch):
    c, store, _ = env
    monkeypatch.setattr(store, "get", lambda rid: (_ for _ in ()).throw(RuntimeError("db down with secret")))
    r = get(c, gr.new_report_id())
    assert r.status_code == 503 and "secret" not in r.text


# ── headers ──
@pytest.mark.parametrize("make_kwargs", [dict(leads=[lead(0)]), dict(status="running"), dict(status="failed", error="x")])
def test_noindex_no_store_no_referrer_everywhere(env, make_kwargs):
    c, store, _ = env
    kw = dict(make_kwargs)
    rid = make(store, kw.pop("leads", None), **kw)
    for r in (get(c, rid), get(c, gr.new_report_id())):
        assert "noindex" in r.headers["x-robots-tag"] and "no-store" in r.headers["cache-control"] and r.headers["referrer-policy"] == "no-referrer"
        assert '<meta name="robots" content="noindex, nofollow">' in r.text


def test_no_cookie_is_needed_and_none_is_required_to_read(env):
    c, store, _ = env
    rid = make(store, [lead(0)])
    c.cookies.clear()
    assert get(c, rid).status_code == 200 and not c.cookies


# ── locked-field leakage ──
def test_guest_html_and_json_contain_no_locked_source_url_author_hidden_lead_or_draft(env):
    """Only the stored url of each FREE lead (ids 0-2) may appear, and only in HTML; everything locked stays absent from HTML and JSON."""
    c, store, _ = env
    rid = make(store, [lead(i) for i in range(8)])
    html = get(c, rid).text
    js = c.get(f"/report/{rid}/status").text
    free_urls = [f"https://www.reddit.com/r/secretsub/comments/{i}/hidden_{i}/" for i in range(3)]
    for body in (html, js):
        for secret in ("hidden_", "SECRET_PLACEHOLDER", SECRET_AUTHOR, "SECRET DRAFT", "secret reason", "secret why", "hidden title", "hidden body", "zz9top", "source_id", "id7"):
            if secret == "hidden_" and body is html:
                continue                                           # the free leads' own urls contain it: checked precisely below
            assert secret not in body, secret
    for i in range(3, 8):
        assert f"hidden_{i}" not in html and f"hidden_{i}" not in js and f"/comments/{i}/" not in html and f"/comments/{i}/" not in js
        assert f"thing number {i}" not in html and f"thing number {i}" not in js
    assert "reddit.com" not in js and "secretsub" not in js          # the JSON never carries a source url, free lead or not
    hrefs = re.findall(r'href="(https?://[^"]+)"', html)
    assert [h for h in hrefs if not h.startswith("https://fonts.")] == free_urls     # exactly the three free leads' stored urls, nothing else


def test_view_post_button_for_each_free_lead_opens_the_exact_stored_url_safely(env):
    c, store, _ = env
    rid = make(store, [lead(i) for i in range(5)])
    h = get(c, rid).text
    for i in range(3):
        u = f"https://www.reddit.com/r/secretsub/comments/{i}/hidden_{i}/"
        assert f'<a class="btn" href="{u}" target="_blank" rel="noopener noreferrer">View Post</a>' in h
    assert h.count("View Post") == 3


@pytest.mark.parametrize("bad", ["", "javascript:alert(1)", "ftp://x.example/a", "//evil.example/x", "/relative/path", "data:text/html,x", "javascript://x.example/%0Aalert(1)", "https://", " https://x.example/a",
                                 "https://x.example/a b", "https://x.example/a\nb", None, 5, "https://" + "a" * 2100 + ".example/"])
def test_no_view_post_button_without_a_valid_http_url(env, bad):
    c, store, _ = env
    l0 = lead(0)
    l0["url"] = bad
    rid = make(store, [l0])
    h = get(c, rid).text
    assert "View Post" not in h and "<article" in h and not re.search(r'href="(?:javascript|ftp|data|//)', h)


def test_view_post_url_is_escaped_in_the_attribute(env):
    c, store, _ = env
    l0 = lead(0, url='https://x.example/a?q=1&r="><script>alert(1)</script>')
    rid = make(store, [l0])
    h = get(c, rid).text
    assert "<script>alert(1)</script>" not in h and 'href="https://x.example/a?q=1&amp;r=&#34;&gt;&lt;script&gt;alert(1)&lt;/script&gt;"' in h


def test_view_model_is_a_whitelist(env):
    _, store, _ = env
    rid = make(store, [lead(i) for i in range(5)])
    v = report_page.build_view(store.get(rid))
    assert set(v) <= {"report_id", "state", "domain", "total", "leads", "locked", "understanding", "sources", "description", "monitoring",
                      "coverage_status", "incomplete"}      # (PRELAUNCH) a status string and a bool: no URL, lead or quote
    assert all(set(l) == {"quote", "label", "source", "age", "url"} for l in v["leads"]) and len(v["leads"]) == 3 and v["locked"] == 2


def test_free_lead_count_follows_the_env_setting(env, monkeypatch):
    c, store, _ = env
    monkeypatch.setenv("GUEST_FREE_LEADS", "1")
    rid = make(store, [lead(i) for i in range(4)])
    h = get(c, rid).text
    assert h.count("<article") == 1 and "thing number 1" not in h


# ── XSS ──
def test_ai_and_post_text_is_escaped(env):
    c, store, _ = env
    ai = {"summary": XSS, "sells": [XSS], "ideal_customers": [XSS], "problems_solved": [XSS], "geography": {"places": [XSS]}, "competitors": [XSS]}
    rid = make(store, [lead(0, quote=XSS), lead(1), lead(2)], ai=ai)
    h = get(c, rid).text
    assert "<script>alert" not in h and "<img src=x" not in h and "&lt;script&gt;" in h and "&lt;img src=x onerror=alert(1)&gt;" in h


def test_description_report_text_is_escaped(env):
    c, store, _ = env
    rid = make(store, [lead(0)], kind="description")
    store.reports.update_one({"report_id": rid}, {"$set": {"description": XSS}})
    h = get(c, rid).text
    assert "<script>alert" not in h and "&lt;script&gt;" in h


# ── accessibility / structure ──
def test_ids_are_unique_and_there_is_one_h1_and_a_main(env):
    c, store, _ = env
    for kw in (dict(leads=[lead(i) for i in range(5)]), dict(leads=[]), dict(status="running"), dict(status="failed")):
        kw = dict(kw)
        h = get(c, make(store, kw.pop("leads", None), **kw)).text
        ids = re.findall(r'\bid="([^"]+)"', h)
        assert len(ids) == len(set(ids)), [i for i in ids if ids.count(i) > 1]
        assert h.count("<h1") == 1 and "<main" in h and '<html lang="en">' in h


def test_every_label_has_a_control_and_forms_use_the_existing_endpoints_only(env):
    c, store, _ = env
    h = get(c, make(store, [lead(i) for i in range(3)])).text
    for lab in re.findall(r'<label[^>]*for="([^"]+)"', h):
        assert f'id="{lab}"' in h
    assert "/continue/google" in h and "'/signup/code'" in h and "'/signup/verify'" in h and "'/signup'" in h and "'/login'" in h
    assert "prefers-reduced-motion" in h and "outline:3px" in h


# ── funnel ──
def test_view_and_signup_click_are_counted_without_personal_data(env):
    c, store, events = env
    rid = make(store, [lead(0)])
    get(c, rid)
    assert c.post(f"/report/{rid}/signup-click").status_code == 204
    assert c.post("/report/not-an-id/signup-click").status_code == 204
    rows = events.docs if hasattr(events, "docs") else list(events.find({}))
    names = sorted(r["event"] for r in rows)
    assert names == ["report_viewed", "signup_clicked"]
    assert all(set(r) <= {"_id", "event", "report_id", "guest_hash", "ts", "delete_at"} and r["guest_hash"] is None for r in rows)


def test_progress_and_failed_views_are_not_counted_as_views(env):
    c, store, events = env
    get(c, make(store, status="running"))
    get(c, make(store, status="failed"))
    assert not (events.docs if hasattr(events, "docs") else list(events.find({})))


def test_the_page_script_sends_no_request_that_could_race_the_session_binding(env):
    """Regression (found in the Chromium flow test): SessionMiddleware re-sends the cookie it READ on every response, so a second request in flight
    while /bind runs could overwrite the binding. The page must not fire a separate beacon; /bind itself counts signup_clicked."""
    c, store, _ = env
    h = get(c, make(store, [lead(i) for i in range(3)])).text
    assert "signup-click" not in h and "sendBeacon" not in h and "/bind" in h
