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
from index import log, templates
from routes import _SEO_CACHE, _site_base_url

router = APIRouter()

PENDING_KEY = "pending_website"          # session key read by lead_routes.leads_profile and cleared by leads_profile_save
FORM_IDS = ("hero", "cta")               # the page has the same form twice; this says which one an error belongs to
ERROR_TEXT = "Enter a valid website address, for example acme.com."
_NO_STORE = {"Cache-Control": "no-store"}


def _context(request: Request, *, form_id: str = "", value: str = "", error: str = "") -> dict:
    base = _site_base_url(request)
    return {"canonical_url": base + "/get-leads", "og_image_url": base + "/og-card.png",
            "form_id": form_id, "form_value": value, "form_error": error}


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
    try:
        request.session[PENDING_KEY] = website
    except Exception as exc:                                   # no session middleware (never in production): continue without it
        log.warning(f"get-leads: could not keep the website in the session: {exc}")
    return RedirectResponse("/leads/profile", status_code=303)
