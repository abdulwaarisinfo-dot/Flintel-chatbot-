"""tests/test_prelaunch_report.py - pre-launch report wording: the busy message, the "search did not finish" line, and the zero-lead wording."""
import report_page
import report_routes
from tests.test_report_page import env, get, lead, make  # noqa: F401  (fixtures)
from tests.test_seo_basics import app_env  # noqa: F401

BUSY = "We're very busy right now. Please try again in a minute."
INCOMPLETE = "Part of the search did not finish, so this is not a sign of zero demand."


def _counts(store, rid, **counts):
    store.reports.update_one({"report_id": rid}, {"$set": {"counts": dict({"qualified": 0}, **counts)}})


# ── (1) busy / never_started ──
def test_busy_and_never_started_have_the_busy_message():
    assert report_routes.FAILURE_MESSAGES["busy"] == BUSY and report_routes.FAILURE_MESSAGES["never_started"] == BUSY
    for code in ("busy", "never_started"):
        assert report_routes.public_status({"status": "failed", "error": code})["message"] == BUSY


def test_other_failures_keep_their_messages():
    assert report_routes.public_status({"status": "failed", "error": "internal_error"})["message"] == report_routes.GENERIC_FAILURE
    assert "could not read that website" in report_routes.public_status({"status": "failed", "error": "site_unreadable"})["message"]


def test_busy_report_page_shows_the_message_and_a_retry(env):
    c, store, _ = env
    for code in ("busy", "never_started"):
        h = get(c, make(store, status="failed", error=code)).text
        assert BUSY.replace("'", "&#39;") in h and 'href="/get-leads"' in h and "Something went wrong" not in h


# ── (2) the search-did-not-finish line ──
def test_search_incomplete_rule():
    f = report_page.search_incomplete
    assert f({"coverage_status": "partial"}) and f({"coverage_status": "unavailable"})
    assert f({"coverage_status": "complete", "sources": [{"key": "reddit", "state": "failed"}]})          # a timed-out source is "failed"
    assert f({"sources": [{"key": "hackernews", "state": "partial"}]})
    assert not f({"coverage_status": "complete", "sources": [{"key": "reddit", "state": "searched"}]})
    assert not f({}) and not f(None) and not f({"sources": "junk"})


def test_build_view_passes_coverage_status_through(env):
    _, store, _ = env
    rid = make(store, [])
    _counts(store, rid, coverage_status="partial")
    v = report_page.build_view(store.get(rid))
    assert v["coverage_status"] == "partial" and v["incomplete"] is True


def test_zero_leads_with_a_timed_out_source_shows_the_line(env):
    c, store, _ = env
    rid = make(store, [])
    _counts(store, rid, coverage_status="partial", sources=[{"key": "reddit", "label": "Reddit", "state": "failed", "retrieved": 0},
                                                         {"key": "hackernews", "label": "Hacker News", "state": "searched", "retrieved": 4}])
    assert INCOMPLETE in get(c, rid).text


def test_few_leads_with_a_failed_source_shows_the_line(env):
    c, store, _ = env
    rid = make(store, [lead(0), lead(1)])
    _counts(store, rid, qualified=2, coverage_status="complete", sources=[{"key": "reddit", "state": "failed"}])
    h = get(c, rid).text
    assert INCOMPLETE in h and "fewer than 3" in h


def test_complete_search_never_shows_the_line(env):
    c, store, _ = env
    for leads in ([], [lead(0)]):
        rid = make(store, leads)
        _counts(store, rid, qualified=len(leads), coverage_status="complete", sources=[{"key": "reddit", "state": "searched"}])
        assert INCOMPLETE not in get(c, rid).text
    assert INCOMPLETE not in get(c, make(store, [])).text                       # legacy row without coverage data


def test_the_line_is_only_in_the_few_or_zero_state(env):
    c, store, _ = env
    rid = make(store, [lead(i) for i in range(5)])
    _counts(store, rid, qualified=5, coverage_status="partial", sources=[{"key": "reddit", "state": "failed"}])
    h = get(c, rid).text
    assert "We found 5 leads for you" in h and INCOMPLETE not in h


# ── (3) zero-lead wording ──
def test_zero_leads_wording_and_try_another_link(env):
    c, store, _ = env
    h = get(c, make(store, [])).text
    assert "We found 0 qualified leads this time" in h and "fewer than 3" not in h and "no qualified leads" not in h
    assert '<a class="btn" id="try-another" href="/get-leads">Try another website</a>' in h


def test_few_leads_keep_the_fewer_than_3_wording_and_no_try_another(env):
    c, store, _ = env
    h = get(c, make(store, [lead(0)])).text
    assert "We found 1 qualified lead" in h and "fewer than 3" in h and "Try another website" not in h
