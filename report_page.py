"""
report_page.py - the view model for the public guest report page (GET /report/{id}).

`build_view(doc, now)` is the ONLY thing the template receives. It is a whitelist: it copies the few fields a guest may see and nothing else,
so a field that is added to a stored report later can never leak by accident. What a guest NEVER receives, in HTML or JSON:
  - any source URL (lead url, community, author, source id) EXCEPT the stored `url` of each of the first FREE_LEADS leads, and only when it is a plain
    http(s) link (safe_url): every locked lead's URL stays out of the HTML and the JSON, so those posts cannot be found without an account;
  - the leads beyond the first FREE_LEADS (only their number);
  - outreach drafts, scores, reasons.
Everything shown is rendered with Jinja autoescape (AI text and quotes from public posts are untrusted).
"""
from datetime import datetime, timezone

import guest_report
import platforms

LABEL_ORDER = {"High potential": 0, "Relevant": 1}
FIELD_CAP = 300            # every understood-text field is cut to this many characters
QUOTE_CAP = 400


def _t(v, cap=FIELD_CAP) -> str:
    return " ".join(str(v or "").split())[:cap]


def safe_url(v) -> str:
    """The stored lead url unchanged if it is a plain absolute http(s) link, else "". Never builds or edits a URL."""
    if not isinstance(v, str) or not (0 < len(v) <= 2000) or v != v.strip() or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in v):
        return ""
    try:
        from urllib.parse import urlsplit
        u = urlsplit(v)
        return v if u.scheme in ("http", "https") and u.hostname else ""
    except Exception:
        return ""


def _list(v, n=6) -> list:
    return [_t(x, 120) for x in (v if isinstance(v, (list, tuple)) else []) if _t(x, 120)][:n]


def age_text(published_at, now) -> str:
    try:
        dt = datetime.fromisoformat(str(published_at).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        days = (now - dt).days
        if days <= 0:
            return "today"
        return f"{days} day{'s' if days != 1 else ''} ago"
    except Exception:
        return "recently"


def understanding(doc: dict) -> dict:
    ai = ((doc.get("ai") or {}).get("profile")) or {}
    geo = ai.get("geography") or {}
    return {"summary": _t(ai.get("summary")), "sells": _list(ai.get("sells")), "customers": _list(ai.get("ideal_customers")),
            "problems": _list(ai.get("problems_solved")), "places": _list(geo.get("places") if isinstance(geo, dict) else []),
            "competitors": _list(ai.get("competitors")), "basic": doc.get("ai_mode") == "basic"}


def free_leads(doc: dict, now) -> list:
    import guest_monitor
    out = []
    # the leads already shown first (`shown_source_ids`, set by a re-scan), then the rest by label; with none stored this is the original rule
    for l in guest_monitor.free_order(doc.get("leads"), doc.get("shown_source_ids"), guest_report.free_leads()):
        out.append({"quote": _t((l.get("evidence") or {}).get("quote"), QUOTE_CAP), "label": _t(l.get("label"), 40),
                    "source": _t(platforms.label(l.get("platform"), "Public post"), 40), "age": age_text(l.get("published_at"), now),
                    "url": safe_url(l.get("url"))})
    return out


def sources() -> list:
    try:
        import lead_connectors
        return [{"label": s["label"], "kind": s["kind"]} for s in lead_connectors.available_sources()]
    except Exception:
        return []


OVERDUE_HIDE_MINUTES = 10


def monitoring(doc: dict, now) -> dict:
    """{"when": "in about 15 minutes"} only while a re-scan is genuinely scheduled for this (claimed) report; else {}. Relative wording, no clock time.
    A check that is overdue by up to OVERDUE_HIDE_MINUTES reads "shortly"; one overdue by more is not mentioned at all (the loop may not be running).
    Nothing about what a check found."""
    import guest_monitor
    nxt = guest_monitor.next_check(doc, now)
    if not nxt:
        return {}
    minutes = (nxt - guest_monitor._aware(now)).total_seconds() / 60
    if minutes < -OVERDUE_HIDE_MINUTES:
        return {}
    if minutes <= 1:
        when = "shortly"
    elif minutes < 90:
        when = f"in about {int(round(minutes))} minutes"
    else:
        h = int(round(minutes / 60))
        when = f"in about {h} hours"
    return {"when": when}


INCOMPLETE_COVERAGE = ("partial", "unavailable")
INCOMPLETE_SOURCE_STATES = ("failed", "partial")         # lead_engine maps a source that timed out to "failed"


def search_incomplete(counts) -> bool:
    """True when part of the search did not finish: the scan's coverage_status is partial/unavailable, or a source failed or timed out."""
    counts = counts if isinstance(counts, dict) else {}
    if counts.get("coverage_status") in INCOMPLETE_COVERAGE:
        return True
    return any(isinstance(s, dict) and s.get("state") in INCOMPLETE_SOURCE_STATES for s in (counts.get("sources") or []))


def build_view(doc: dict, now=None) -> dict:
    """state: progress | done | few | failed | expired. `few` = finished with fewer than FREE_LEADS qualified leads (never padded)."""
    from report_routes import STAGE_LABELS, FAILURE_MESSAGES, GENERIC_FAILURE   # one source of truth for the wording
    now = now or datetime.now(timezone.utc)
    if guest_report.is_expired(doc, now):
        return {"state": "expired"}
    status = doc.get("status")
    domain = _t(doc.get("domain"), 100)
    if status in ("queued", "running"):
        stages = [{"label": STAGE_LABELS[s], "state": ((doc.get("stages") or {}).get(s) or {}).get("state", "pending")} for s in guest_report.STAGES]
        return {"state": "progress", "stages": stages, "domain": domain}
    if status != "done":
        return {"state": "failed", "message": FAILURE_MESSAGES.get(doc.get("error"), GENERIC_FAILURE), "domain": domain}
    shown = free_leads(doc, now)
    total = len([l for l in (doc.get("leads") or []) if isinstance(l, dict)])      # the stored list IS the guard-passed list
    return {"report_id": doc.get("report_id"), "state": "done" if total >= guest_report.free_leads() else "few", "domain": domain, "total": total, "leads": shown,
            "locked": max(0, total - len(shown)), "understanding": understanding(doc), "sources": sources(), "monitoring": monitoring(doc, now),
            "description": _t(doc.get("description"), 200) if doc.get("kind") == "description" else "",
            "coverage_status": (doc.get("counts") or {}).get("coverage_status"), "incomplete": search_incomplete(doc.get("counts"))}
