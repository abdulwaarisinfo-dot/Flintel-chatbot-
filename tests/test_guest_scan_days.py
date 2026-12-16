"""tests/test_guest_scan_days.py - GUEST_REPORT_SCAN_DAYS: the one publication-time window of the first scan, the source probe and the re-scans."""
from datetime import timedelta

import pytest

mongomock = pytest.importorskip("mongomock")
import guest_monitor as gm  # noqa: E402
import report_job as rj  # noqa: E402
from tests.test_guest_rescan import AIP, T0, _monitored, deps, lead, mstore  # noqa: E402,F401


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.delenv("GUEST_REPORT_SCAN_DAYS", raising=False)
    monkeypatch.setenv("GUEST_REPORT_IP_SALT", "a-test-salt-that-is-long-enough")
    for k in ("GUEST_REPORT_ENQUEUE_COLLECTOR", "GUEST_REPORT_RESCAN_ENABLED"):
        monkeypatch.delenv(k, raising=False)


def test_default_is_30():
    assert rj.scan_days() == 30


@pytest.mark.parametrize("raw,want", [("60", 60), ("90", 90), ("1", 1), (" 45 ", 45), ("91", 90), ("100000", 90), ("0", 1), ("-5", 1),
                                      ("abc", 30), ("", 30), ("30.5", 30), ("1e2", 30), ("None", 30)])
def test_env_override_clamp_and_fallback(monkeypatch, raw, want):
    monkeypatch.setenv("GUEST_REPORT_SCAN_DAYS", raw)
    assert rj.scan_days() == want


def _capturing(seen):
    def scan(profile, conns, **k):
        seen.append(k.get("since_days"))
        return {"leads": [], "counts": {"retrieved": 5}, "coverage": {"status": "complete", "sources": []}}
    return scan


@pytest.mark.parametrize("raw,want", [(None, 30), ("60", 60), ("90", 90), ("500", 90), ("x", 30)])
def test_run_passes_the_configured_window_to_the_scan(monkeypatch, raw, want):
    if raw is not None:
        monkeypatch.setenv("GUEST_REPORT_SCAN_DAYS", raw)
    s = mstore()
    rid = s.create("g1", "url", "acme.com", None, T0)["report_id"]
    built = {"mode": "ai", "label": None, "model": "m", "attempts": 1, "usage": {"input_tokens": 1, "output_tokens": 1}, "fallback_reason": None, "ai": dict(AIP)}
    seen = []
    d = deps(s, build_ai=lambda facts=None, description=None: built, analyze=lambda u: {"status": "analyzed", "facts": {"title": "T", "description": "x"}})
    d.scan = _capturing(seen)
    assert rj.run(rid, d) is True
    assert seen == [want]


@pytest.mark.parametrize("raw,want", [(None, 30), ("60", 60), ("90", 90), ("0", 1)])
def test_rescan_passes_the_same_configured_window(monkeypatch, raw, want):
    if raw is not None:
        monkeypatch.setenv("GUEST_REPORT_SCAN_DAYS", raw)
    s, rid = _monitored(monkeypatch, leads=[lead(1)])
    now = T0 + timedelta(minutes=16)
    assert gm.claim_due(s, "w", now)
    seen = []
    d = deps(s, now=now)
    d.scan = _capturing(seen)
    assert rj.rescan(rid, "w", d) == "ok"
    assert seen == [want]


def test_probe_uses_the_configured_window(monkeypatch):
    monkeypatch.setenv("GUEST_REPORT_SCAN_DAYS", "75")
    got = []
    def probe(days, now):
        got.append(days)
        return "none_in_window"
    out = rj.source_reason({"key": "reddit", "state": "searched", "retrieved": 0}, probe, T0, key_present=True)
    assert got == [75] and out == "none_in_window"
