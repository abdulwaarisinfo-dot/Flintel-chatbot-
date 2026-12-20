"""tests/test_scan_statement_guest_scans.py - (SCAN FIX) GET /leads/scan/<id> for scans copied from a guest report.
Production: KeyError 'displayed' in lead_engine.scan_statement, because guest_claim._scan_from_report and guest_monitor.copy_new_leads store counts
{"qualified": n, ...} and coverage as a status string (or None), not the full scan record lead_engine.run_scan writes.
The records here are written by those REAL functions (unchanged) and rendered through the REAL route (mongomock + TestClient)."""
from datetime import datetime, timezone

import pytest

import guest_claim
import guest_monitor
import lead_engine
from tests.otp_helpers import signup_with_code
from tests.test_guest_claim_flow import lead, world  # noqa: F401  (fixtures + helpers)
from tests.test_guest_gate import auth, env, gg  # noqa: F401  (fixtures world depends on)

NOW = datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc)
OWNER = "scan@example.com"


@pytest.fixture
def signed_in(world):
    signup_with_code(world["client"], OWNER, resume="0")
    return world


def _get(w, scan_id):
    r = w["client"].get(f"/leads/scan/{scan_id}", follow_redirects=False)
    assert r.status_code == 200, (r.status_code, r.text[:300])
    return r.text


def _normal_scan(n, cov_status="complete", reasons=()):
    leads = [lead(i, "High potential" if i == 0 else "Relevant") for i in range(n)]
    for l in leads:
        l["is_current"] = True
    counts = {"retrieved": n + 3, "duplicates": 1, "evaluated": n + 2, "displayed": n, "excluded": 2, "high_potential": min(n, 1),
              "current_leads": n, "historical_or_undated": 0, "reconciled": True}
    cov = {"status": cov_status, "reasons": list(reasons), "sources": [{"key": "reddit", "label": "Reddit", "state": "searched", "retrieved": n + 3, "detail": "ok"}]}
    return {"created_at": NOW.isoformat(), "since_days": 30, "leads": leads, "counts": counts, "coverage": cov, "excluded": [],
            "timings": {}, "concepts": [], "statement": lead_engine.scan_statement(counts, cov)}


# (a) guest claim
@pytest.mark.parametrize("cov_status", ["complete", "partial", None])
def test_a_guest_claim_scan_renders_its_statement(signed_in, cov_status):
    w = signed_in
    doc = {"report_id": "r" * 32, "leads": [lead(i) for i in range(3)], "counts": {"qualified": 3, "coverage_status": cov_status}}
    saved = w["stores"]["leads"].save_scan(OWNER, guest_claim._scan_from_report(doc, NOW))
    assert "displayed" not in saved["counts"]                                   # the stored shape is unchanged
    h = _get(w, saved["scan_id"])
    assert "3 possible leads found" in h and "copied from your guest report" in h
    assert ("The search was not complete" in h) == (cov_status != "complete")
    assert ("This scan was not complete" in h) == (cov_status != "complete")          # the page banner reads the same normalised coverage
    assert "counts do not reconcile" not in h and "KeyError" not in h


def test_a_guest_claim_scan_with_no_leads_renders(signed_in):
    w = signed_in
    doc = {"report_id": "z" * 32, "leads": [], "counts": {"qualified": 0, "coverage_status": "partial"}}
    saved = w["stores"]["leads"].save_scan(OWNER, guest_claim._scan_from_report(doc, NOW))
    h = _get(w, saved["scan_id"])
    assert "No qualified leads were found, but the search was not complete. This does not show that no demand exists." in h
    assert "()" not in h.split("Scan results", 1)[1].split("Leads</h2>", 1)[0]


# (b) rescan record
def test_b_a_rescan_record_renders_its_statement(signed_in):
    w = signed_in
    assert guest_monitor.copy_new_leads(w["stores"]["leads"], OWNER, "m" * 32, [lead(i) for i in range(2)], now=NOW) == 2
    scan = w["stores"]["leads"].list_scans(OWNER)[0]
    assert scan["counts"].get("from_rescan") is True and scan["coverage"] is None
    h = _get(w, scan["scan_id"])
    assert "2 possible leads found" in h and "The search was not complete, so more leads may exist." in h
    assert "found by a re-check of your guest report" in h


# (c) normal scan: unchanged
def test_c_a_normal_scan_renders_exactly_as_before(signed_in):
    w = signed_in
    saved = w["stores"]["leads"].save_scan(OWNER, _normal_scan(2))
    h = _get(w, saved["scan_id"])
    assert "2 possible leads found, " in h and "5 retrieved · 1 duplicates · 4 evaluated · 2 shown · 2 excluded" in h
    assert "copied from your guest report" not in h and "The search was not complete" not in h


def test_c_a_normal_incomplete_zero_scan_keeps_its_reasons(signed_in):
    w = signed_in
    saved = w["stores"]["leads"].save_scan(OWNER, _normal_scan(0, "partial", ["Hacker News failed"]))
    h = _get(w, saved["scan_id"])
    assert "No qualified leads were found, but the search was not complete (Hacker News failed). This does not show that no demand exists." in h


def test_the_overview_tags_a_complete_guest_scan_as_complete(signed_in):
    w = signed_in
    good = {"sells": "invoicing software for freelancers", "ideal_customers": "freelancers", "problems_solved": "late payments", "where": "",
            "competitors": "", "business_name": "Acme"}
    assert w["client"].post("/onboarding", data=good, follow_redirects=False).status_code == 303       # a real profile, through the real form
    doc = {"report_id": "c" * 32, "leads": [lead(0)], "counts": {"qualified": 1, "coverage_status": "complete"}}
    w["stores"]["leads"].save_scan(OWNER, guest_claim._scan_from_report(doc, NOW))
    r = w["client"].get("/leads")
    assert r.status_code == 200 and ">Complete</span>" in r.text


# unit: the statement for every stored shape, and identical output for normal records
def test_statement_never_raises_on_partial_counts():
    assert lead_engine.scan_statement({"qualified": 2}, "complete") == "2 possible leads found, 2 of them current."
    assert lead_engine.scan_statement({"qualified": 2}, None, leads=[{}, {}, {}]).startswith("2 possible leads found, 3 of them current.")
    assert lead_engine.scan_statement({}, None).startswith("No qualified leads were found, but the search was not complete.")
    assert lead_engine.scan_statement(None, {"status": "bogus"}).startswith("No qualified leads were found, but the search was not complete.")


def test_statement_for_full_records_is_unchanged():
    full = {"displayed": 1, "current_leads": 0}
    assert lead_engine.scan_statement(full, {"status": "complete", "reasons": []}) == "1 possible lead found, 0 of them current."
    assert lead_engine.scan_statement({"displayed": 0}, {"status": "complete", "reasons": []}).startswith("No qualified leads were found in the posts")
    assert lead_engine.scan_statement({"displayed": 0}, {"status": "partial", "reasons": ["a", "b"]}) == \
        "No qualified leads were found, but the search was not complete (a; b). This does not show that no demand exists."


def test_coverage_view_never_promotes_unknown_to_complete():
    for raw in (None, "", "weird", 3, {"status": None}, {"status": "weird"}):
        assert lead_engine.coverage_view(raw)["status"] == "unavailable"
    assert lead_engine.coverage_view("partial") == {"status": "partial", "reasons": [], "sources": []}
