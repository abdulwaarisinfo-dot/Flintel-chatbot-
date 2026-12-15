"""
get_leads_routes.py — the public landing page /get-leads and its one form handler.

GET  /get-leads         Public, static page. No session, no user, no database, no credits on render (same pattern as
                        /find-buyers-on-reddit: canonical + Open Graph tags, a public cache header).
POST /get-leads/start   Validates the typed website address WITHOUT contacting it, keeps it in the signed session as
                        `pending_website` and sends the visitor on to /leads/profile (which asks them to sign in first and then
                        prefills the website field). An invalid value re-renders the page with HTTP 422, an inline alert and the
                        typed value kept.

Nothing here fetches a URL: the only place a website is ever read is lead_routes.leads_profile_save (safe_fetch, signed-in only).
The router is included by index.py next to lead_routes.router.
"""
from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse

import business_profile
import funnel
import guest_report
import report_job
from index import get_anon_id, log, templates
from routes import _SEO_CACHE, _client_ip, _site_base_url

router = APIRouter()

PENDING_KEY = "pending_website"          # session key read by lead_routes.leads_profile and cleared by leads_profile_save
FORM_IDS = ("hero", "cta")               # the page has the same form twice; this says which one an error belongs to
ERROR_TEXT = "Enter a valid website address, for example acme.com."
_NO_STORE = {"Cache-Control": "no-store"}


def _context(request: Request, *, form_id: str = "", value: str = "", error: str = "", describe_value: str = "", describe_location: str = "",
             describe_error: str = "") -> dict:
    base = _site_base_url(request)
    return {"canonical_url": base + "/get-leads", "og_image_url": base + "/og-card.png",
            "form_id": form_id, "form_value": value, "form_error": error,
            # "No website? Describe your business" exists only while guest reports are on (the page is byte-identical with them off)
            "describe_enabled": guest_report.active(), "describe_value": describe_value, "describe_location": describe_location,
            "describe_error": describe_error}


@router.get("/get-leads", include_in_schema=False)
def get_leads_page(request: Request):
    """Static landing page: nothing user-specific is read, so a shared cache may keep it (_SEO_CACHE)."""
    return templates.TemplateResponse(request, "get-leads.html", _context(request), headers=_SEO_CACHE)


@router.post("/get-leads/start", include_in_schema=False)
async def get_leads_start(request: Request):
    form = await request.form()
    raw = str(form.get("website") or "")
    form_id = str(form.get("form_id") or "")
    form_id = form_id if form_id in FORM_IDS else FORM_IDS[0]
    website = business_profile.normalize_website_url(raw)
    if website is None:
        # the typed text is shown back exactly as typed (Jinja escapes it); the response is per-visitor, so never cached
        return templates.TemplateResponse(
            request, "get-leads.html", _context(request, form_id=form_id, value=raw[:300], error=ERROR_TEXT),
            status_code=422, headers=_NO_STORE)
    started = _start_guest_report(request, website, form_id, raw)
    if started is not None:
        return started
    try:
        request.session[PENDING_KEY] = website
    except Exception as exc:                                   # no session middleware (never in production): continue without it
        log.warning(f"get-leads: could not keep the website in the session: {exc}")
    return RedirectResponse("/leads/profile", status_code=303)


def _start_guest_report(request: Request, website: str, form_id: str, raw: str):
    """(GUEST REPORT) Returns a Response when a guest report was started (303 to /report/{id}) or refused by a limit (429), or None when the
    feature is off or cannot run safely - the caller then does exactly what it always did (session + redirect to /leads/profile).
    Nothing here fetches the URL: the report job does, on its own thread, through safe_fetch."""
    if not guest_report.active():
        return None
    store = guest_report.default_store()
    if store is None:                                              # indexes missing / database unavailable: fail closed to the old behaviour
        return None
    try:
        domain = guest_report.domain_of(website)
        if not domain:
            return None
        guest = get_anon_id(request)
        ip_hash = guest_report.hash_value("ip", _client_ip(request))      # the raw address is never stored or logged
        funnel.track("url_submitted", None, guest)
        cached = store.find_cached(domain)
        ok, reason = store.claim_limits(guest, ip_hash, count_global=cached is None)
        if not ok:
            return templates.TemplateResponse(
                request, "get-leads.html",
                _context(request, form_id=form_id, value=raw[:300], error=guest_report.LIMIT_MESSAGES[reason]),
                status_code=429, headers=_NO_STORE)
        if cached:
            doc = store.clone(cached, guest)
            funnel.track("report_started", doc["report_id"], guest)
            funnel.track("report_finished", doc["report_id"], guest)
        else:
            doc = store.create(guest, "url", domain=domain)
            report_job.start(doc["report_id"])
        return RedirectResponse(f"/report/{doc['report_id']}", status_code=303)
    except Exception as exc:
        log.warning(f"get-leads: guest report could not start ({type(exc).__name__}); using the sign-in handoff")
        return None


DESCRIBE_ERROR = "Describe what you sell in a sentence, for example: we make invoicing software for freelancers."
MIN_DESCRIPTION = 10


@router.post("/get-leads/describe", include_in_schema=False)
async def get_leads_describe(request: Request):
    """(GUEST REPORT) The no-website path: one line about the business plus an optional place. Creates a description-based report. NOTHING is
    fetched (there is no URL). Off (flag false / unsafe) = back to the landing page, nothing stored."""
    if not guest_report.active():
        return RedirectResponse("/get-leads", status_code=303)
    store = guest_report.default_store()
    if store is None:
        return RedirectResponse("/get-leads", status_code=303)
    form = await request.form()
    text = " ".join(str(form.get("description") or "").split())[:300]
    place = " ".join(str(form.get("location") or "").split())[:80]
    if len(text) < MIN_DESCRIPTION:
        return templates.TemplateResponse(request, "get-leads.html",
                                          _context(request, describe_value=text, describe_location=place, describe_error=DESCRIBE_ERROR),
                                          status_code=422, headers=_NO_STORE)
    try:
        guest = get_anon_id(request)
        ip_hash = guest_report.hash_value("ip", _client_ip(request))
        funnel.track("description_submitted", None, guest)
        ok, reason = store.claim_limits(guest, ip_hash, count_global=True)
        if not ok:
            return templates.TemplateResponse(request, "get-leads.html",
                                              _context(request, describe_value=text, describe_location=place, describe_error=guest_report.LIMIT_MESSAGES[reason]),
                                              status_code=429, headers=_NO_STORE)
        doc = store.create(guest, "description", description=(text + (f" Based in {place}." if place else "")))
        report_job.start(doc["report_id"])
        return RedirectResponse(f"/report/{doc['report_id']}", status_code=303)
    except Exception as exc:
        log.warning(f"get-leads: description report could not start ({type(exc).__name__})")
        return RedirectResponse("/get-leads", status_code=303)


@router.get("/get-leads/signup", include_in_schema=False)
def get_leads_signup(request: Request):
    """(GUEST REPORT) "Sign up" for someone with no website and no report: straight to the sign-up block, then /onboarding with empty fields.
    The path to return to is remembered in the signed session (post_login.safe_next allowlists "/onboarding")."""
    if not guest_report.active():
        return RedirectResponse("/get-leads", status_code=303)
    try:
        request.session["post_login_next"] = "/onboarding"
    except Exception:
        pass
    return templates.TemplateResponse(request, "guest_signup.html", {}, headers={"Cache-Control": "no-store", "X-Robots-Tag": "noindex, nofollow"})
