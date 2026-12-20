"""
report_routes.py - the guest lead report's routes.

  GET /report/{id}/status   JSON progress for the polling page. Public by the unguessable id (192 random bits), no cookie needed, no listing route.
                            It NEVER contains a source URL, a lead, a quote or an outreach draft: only the state, the stages and, once finished,
                            the number of leads that passed the quality guard. noindex via X-Robots-Tag; never cached.

  GET /report/{id}          The report page (templates/report.html). Same rules: public by id, noindex, no-store, no referrer. Everything the template
                            receives comes from report_page.build_view (a whitelist): no source URL, no hidden lead, no outreach draft.
  POST /report/{id}/signup-click  204; records `signup_clicked` (kept for completeness; the page no longer calls it: bind/continue do).
  POST /report/{id}/bind          204. Remembers in the signed session "this browser is signing up FOR this report" - only when this browser holds
                                  the report's guest cookie (the cookie that started it). 403 otherwise. Also sets post_login_next to the claim path.
  GET  /report/{id}/continue/google  binds as above, then 303 to the existing /auth/google/login.
  GET  /report/{id}/claim         after sign-in: claims the report for the signed-in account (guest_claim.claim), then 303 to /onboarding or /leads.
                                  Needs BOTH a signed-in account AND (the session binding OR the guest cookie). A leaked report id alone never claims.
Nothing in this module reads or writes a database unless a report id is given, and a report row only exists when GUEST_REPORTS_ENABLED was true.
"""
import logging
from datetime import datetime, timezone

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response

import funnel
import guest_report

log = logging.getLogger("flintel")
router = APIRouter()

_HEADERS = {"X-Robots-Tag": "noindex, nofollow", "Cache-Control": "no-store"}
_PAGE_HEADERS = dict(_HEADERS, **{"Referrer-Policy": "no-referrer"})
STAGE_LABELS = {"reading_site": "Reading your site", "understanding": "Understanding your business", "searching": "Searching",
                "ranking": "Ranking what we found"}
FAILURE_MESSAGES = {
    "site_unreadable": "We could not read that website. Check the address, or describe your business instead.",
    "not_enough_text": "There was not enough text to understand the business. Please describe it in a sentence.",
    "no_sources": "No lead sources are available right now. Please try again later.",
    "embedding_unavailable": "We could not search the stored conversations just now. This is not a result of zero leads. Please try again in a few minutes.",
    "busy": "We're very busy right now. Please try again in a minute.",
    "never_started": "We're very busy right now. Please try again in a minute.",
}
GENERIC_FAILURE = "Something went wrong while building this report. Please try again."


def public_status(doc: dict, now=None) -> dict:
    """The only shape a guest ever receives. No URLs, no leads, no quotes, no profile text, no ids besides the report's own."""
    now = now or datetime.now(timezone.utc)
    if guest_report.is_expired(doc, now):
        return {"state": "expired", "stages": []}
    state = doc.get("status")
    stages = [{"name": s, "label": STAGE_LABELS[s], "state": ((doc.get("stages") or {}).get(s) or {}).get("state", "pending")} for s in guest_report.STAGES]
    out = {"state": state if state in ("queued", "running", "done", "failed") else "failed", "stages": stages}
    if out["state"] == "done":
        counts = doc.get("counts") or {}
        n = int(counts.get("qualified") or 0)
        out.update(qualified_count=n, enough_leads=n >= 3, understanding=("basic understanding" if doc.get("ai_mode") == "basic" else "ai"),
                   cached=bool(doc.get("cache_hit")))
    elif out["state"] == "failed":
        out["message"] = FAILURE_MESSAGES.get(doc.get("error"), GENERIC_FAILURE)
    return out


@router.get("/report/{report_id}/status", include_in_schema=False)
def report_status(report_id: str):
    if not guest_report.valid_report_id(report_id):
        return JSONResponse({"state": "not_found"}, status_code=404, headers=_HEADERS)
    store = guest_report.default_store()
    if store is None:                                 # switched off or the database/indexes are unavailable: not a "not found" (the log says which)
        return JSONResponse({"state": "unavailable"}, status_code=503, headers=_HEADERS)
    try:
        store.mark_stale(report_id)                   # a killed or stuck job is detected on read
        doc = store.get(report_id)
    except Exception as exc:
        log.warning("guest report status failed (%s)", type(exc).__name__)
        return JSONResponse({"state": "unavailable"}, status_code=503, headers=_HEADERS)
    if not doc:
        return JSONResponse({"state": "not_found"}, status_code=404, headers=_HEADERS)
    return JSONResponse(public_status(doc), headers=_HEADERS)


def _page(request: Request, view: dict, status: int):
    from index import templates                      # imported late: index includes this router at its end
    return templates.TemplateResponse(request, "report.html", {"v": view}, status_code=status, headers=_PAGE_HEADERS)


@router.get("/report/{report_id}", include_in_schema=False)
def report_page_view(request: Request, report_id: str):
    import report_page
    if not guest_report.valid_report_id(report_id):
        return _page(request, {"state": "notfound"}, 404)
    store = guest_report.default_store()
    if store is None:
        return _page(request, {"state": "failed", "message": "This report is temporarily unavailable. Please try again in a moment."}, 503)
    try:
        store.mark_stale(report_id)
        doc = store.get(report_id)
    except Exception as exc:
        log.warning("guest report page failed (%s)", type(exc).__name__)
        return _page(request, {"state": "failed", "message": "This report is temporarily unavailable. Please try again in a moment."}, 503)
    if not doc:
        return _page(request, {"state": "notfound"}, 404)
    view = report_page.build_view(doc)
    if view["state"] in ("done", "few"):
        funnel.track("report_viewed", report_id=report_id)
    return _page(request, view, 410 if view["state"] == "expired" else 200)


@router.post("/report/{report_id}/signup-click", include_in_schema=False)
def report_signup_click(report_id: str):
    if guest_report.valid_report_id(report_id):
        funnel.track("signup_clicked", report_id=report_id)
    return Response(status_code=204, headers=_HEADERS)


# ── signup binding and claim (Phase 3) ─────────────────────────────────────────────────────────────────────────────
PENDING_KEY = "pending_report"          # session: the report this browser is signing up for (set only by _bind)
NEXT_KEY = "post_login_next"            # session: routes._post_auth_target / routes.home follow it (post_login.safe_next allowlist)


def _guest_cookie_matches(request: Request, doc: dict) -> bool:
    from index import peek_guest_id
    gid = peek_guest_id(request)
    return bool(gid and doc and doc.get("guest_key") and gid == doc.get("guest_key"))


def _load(report_id: str):
    """(store, doc) or (None, None). Never raises."""
    if not guest_report.valid_report_id(report_id):
        return None, None
    store = guest_report.default_store()
    if store is None:
        return None, None
    try:
        return store, store.get(report_id)
    except Exception as exc:
        log.warning("guest report load failed (%s)", type(exc).__name__)
        return None, None


def _bind(request: Request, report_id: str) -> bool:
    """True and the session is marked only for a finished, unexpired report whose guest cookie THIS browser holds."""
    store, doc = _load(report_id)
    if not doc or doc.get("status") != "done" or guest_report.is_expired(doc) or not _guest_cookie_matches(request, doc):
        return False
    request.session[PENDING_KEY] = report_id
    request.session[NEXT_KEY] = f"/report/{report_id}/claim"
    funnel.track("signup_clicked", report_id=report_id)          # counted here, not by a separate request: a second request in flight
    return True                                                  # would re-send the OLD session cookie and could overwrite this one


@router.post("/report/{report_id}/bind", include_in_schema=False)
def report_bind(request: Request, report_id: str):
    return Response(status_code=204 if _bind(request, report_id) else 403, headers=_HEADERS)


@router.get("/report/{report_id}/continue/google", include_in_schema=False)
def report_continue_google(request: Request, report_id: str):
    _bind(request, report_id)                       # a failed bind only means the report is not carried over; signing in still works
    return RedirectResponse("/auth/google/login", status_code=303, headers=_HEADERS)


def _landing_url(landing: str, profiles, email: str) -> str:
    if landing == "onboarding":
        try:
            p = profiles.get(email) or {}
            if p.get("onboarded_at"):
                return "/leads"
        except Exception:
            pass
        return "/onboarding"
    return "/leads"


@router.get("/report/{report_id}/claim", include_in_schema=False)
def report_claim(request: Request, report_id: str):
    from index import get_current_user
    import guest_claim
    import lead_routes
    if not guest_report.valid_report_id(report_id):
        return _page(request, {"state": "notfound"}, 404)
    user = get_current_user(request)
    email = (user or {}).get("email")
    if not email:
        return RedirectResponse(f"/report/{report_id}", status_code=303, headers=_HEADERS)      # not signed in: nothing is claimed
    store, doc = _load(report_id)
    if not doc:
        return _page(request, {"state": "notfound"}, 404)
    bound = request.session.get(PENDING_KEY) == report_id
    if not (bound or _guest_cookie_matches(request, doc)):
        log.info("guest report claim refused: no binding (report %s)", report_id[:8])
        return _page(request, {"state": "denied"}, 403)
    try:
        out = guest_claim.claim(store, lead_routes._profiles(), lead_routes._leads(), report_id, email)
    except Exception as exc:
        log.warning("guest report claim failed (%s)", type(exc).__name__)
        return _page(request, {"state": "failed", "message": "We could not finish this just now. Please try again in a moment."}, 503)
    res = out["result"]
    if res == "taken":
        return _page(request, {"state": "taken"}, 403)
    if res == "expired":
        return _page(request, {"state": "expired"}, 410)
    if res in ("missing", "not_ready"):
        return _page(request, {"state": "notfound"}, 404)
    for k in (PENDING_KEY,):
        request.session.pop(k, None)
    if request.session.get(NEXT_KEY) == f"/report/{report_id}/claim":
        request.session.pop(NEXT_KEY, None)
    return RedirectResponse(_landing_url(out["landing"], lead_routes._profiles(), email), status_code=303, headers=_HEADERS)
