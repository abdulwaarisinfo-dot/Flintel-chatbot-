"""tests/test_guest_report_tools.py - tools/funnel_summary.py and tools/report_quality_sample.py (no network, in-memory data)."""
import csv
import io
from datetime import datetime, timedelta, timezone

import funnel
import guest_report as gr
from tests.guest_report_fakes import FakeCollection
from tools import funnel_summary as fs
from tools import report_quality_sample as rq

NOW = datetime(2026, 12, 15, 10, 0, tzinfo=timezone.utc)


def _events(counts):
    col = FakeCollection()
    for ev, n in counts.items():
        for _ in range(n):
            col.insert_one({"event": ev, "ts": NOW - timedelta(days=1), "report_id": None, "guest_hash": "h" * 32})
    col.insert_one({"event": "url_submitted", "ts": NOW - timedelta(days=40)})                 # outside the window
    return col


def test_funnel_summary_counts_and_step_conversion():
    col = _events({"url_submitted": 100, "report_started": 80, "report_finished": 60, "report_failed": 20, "report_viewed": 30, "signup_clicked": 15})
    rows = fs.summarize(fs.count_events(col, 7, now=NOW))
    by = {ev: (n, conv) for ev, n, conv in rows}
    assert by["url_submitted"] == (100, None) and by["report_started"][0] == 80 and abs(by["report_started"][1] - 0.8) < 1e-9
    assert abs(by["report_finished"][1] - 0.75) < 1e-9 and abs(by["signup_clicked"][1] - 0.5) < 1e-9
    assert by["signup_completed"] == (0, 0.0) and by["report_failed"] == (20, None)
    out = io.StringIO()
    assert fs.main(["--days", "7"], collection=col, stdout=out) == 0
    text = out.getvalue()
    assert "url_submitted" in text and "80.0%" in text and "h" * 32 not in text


def test_funnel_summary_never_divides_by_zero():
    rows = fs.summarize({})
    assert all(n == 0 for _e, n, _c in rows) and all(c is None for _e, _n, c in rows[:2])


def test_funnel_track_writes_the_events_it_knows_and_nothing_else(monkeypatch):
    monkeypatch.setenv("GUEST_REPORT_IP_SALT", "a-test-salt-that-is-long-enough")
    col = FakeCollection()
    assert funnel.track("report_viewed", "rid", "guest-id", collection=col, now=NOW) is True
    assert funnel.track("not_an_event", collection=col) is False and funnel.track("report_viewed", collection=object()) is False   # never raises
    assert len(col.docs) == 1 and col.docs[0]["guest_hash"] != "guest-id" and "guest-id" not in repr(col.docs)
    monkeypatch.delenv("GUEST_REPORT_IP_SALT")
    assert funnel.track("report_viewed", "rid", "guest-id", collection=col) is False and len(col.docs) == 1       # no salt, no unhashed id


def test_quality_sample_exports_quote_label_source_age_and_why_without_urls_or_authors(tmp_path):
    lead = {"platform": "reddit", "label": "High potential", "published_at": (NOW - timedelta(days=3)).isoformat(), "url": "https://reddit.example/SECRET",
            "author": "SECRET-author", "explanation": "asks for a provider", "reasons": ["recent"], "evidence": {"quote": "I need a Shopify developer", "kind": "exact_quote"}}
    reports = [{"report_id": "abcdefgh1234567890" + "x" * 14, "leads": [lead, dict(lead, label="Relevant", evidence={"quote": "second"})]}]
    path = tmp_path / "sample.csv"
    assert rq.export(reports, str(path), now=NOW) == 2
    text = path.read_text(encoding="utf-8")
    rows = list(csv.DictReader(io.StringIO(text)))
    assert list(rows[0]) == list(rq.COLUMNS) and rows[0]["report"] == "abcdefgh" and rows[0]["quote"] == "I need a Shopify developer"
    assert rows[0]["age"] == "3 days ago" and rows[0]["source"] == "reddit" and "asks for a provider" in rows[0]["why_it_matched"] and rows[0]["rating"] == ""
    assert "SECRET" not in text and "reddit.example" not in text


def test_quality_sample_main_reads_a_local_file_only_and_caps_at_20_reports(tmp_path):
    import json
    reports = [{"report_id": f"{i:032d}", "leads": [{"platform": "hackernews", "label": "Relevant", "published_at": NOW.isoformat(), "evidence": {"quote": f"q{i}"}}]} for i in range(30)]
    src, out = tmp_path / "r.json", tmp_path / "o.csv"
    src.write_text(json.dumps(reports), encoding="utf-8")
    assert rq.main(["--out", str(out), "--from-json", str(src), "--reports", "99"]) == 0
    assert len(list(csv.DictReader(out.open(encoding="utf-8")))) == 20
