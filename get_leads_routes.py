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
from fastapi import APIRouter, Query, Request
from fastapi.responses import RedirectResponse

import business_profile
import config
import post_login
import funnel
import guest_report
import report_job
from index import get_anon_id, log, templates
from routes import _SEO_CACHE, _client_ip, _site_base_url

router = APIRouter()
guest_report.readiness()          # logs, once at start-up, a switched-on-but-misconfigured feature (variable NAME only), so it shows in the deploy log

PENDING_KEY = "pending_website"          # session key read by lead_routes.leads_profile and cleared by leads_profile_save
FORM_IDS = ("hero", "cta")               # the page has the same form twice; this says which one an error belongs to
ERROR_TEXT = "Enter a valid website address, for example acme.com."
_NO_STORE = {"Cache-Control": "no-store"}
SESSION_COOKIE = "session"                 # Starlette SessionMiddleware's default cookie name (index.py does not change it)
_PRIVATE_PAGE = {"Cache-Control": "private, no-cache"}
SIGNUP_NEXT = {"get-leads": "/get-leads"}  # (GET-LEADS AUTH) ?from= values -> fixed, allowlisted return paths (post_login.safe_next); anything else -> /onboarding


def _context(request: Request, *, form_id: str = "", value: str = "", error: str = "", describe_value: str = "", describe_location: str = "",
             describe_error: str = "") -> dict:
    base = _site_base_url(request)
    # (ROOT LANDING) with the switch on the same page is served at "/", so /get-leads names "/" as the canonical address (one URL for search engines)
    return {"canonical_url": base + ("/" if getattr(config, "ROOT_LANDING_ENABLED", False) else "/get-leads"), "og_image_url": base + "/og-card.png",
            "form_id": form_id, "form_value": value, "form_error": error,
            # "No website? Describe your business" exists only while guest reports are on (the page is byte-identical with them off)
            "describe_enabled": guest_report.active(), "describe_value": describe_value, "describe_location": describe_location,
            "describe_error": describe_error}


@router.get("/get-leads", include_in_schema=False)
def get_leads_page(request: Request):
    """Static landing page: nothing user-specific is read, so a shared cache may keep it (_SEO_CACHE).
    (GET-LEADS AUTH) The HTML is the same for everyone, but a request that carries a session cookie gets that cookie re-sent by SessionMiddleware;
    such a response is not marked public (index.add_no_cache_headers then sends no-store), so no shared cache (Cloudflare) can ever store one
    visitor's session cookie and serve it to another."""
    headers = _PRIVATE_PAGE if SESSION_COOKIE in request.cookies else _SEO_CACHE
    return templates.TemplateResponse(request, "get-leads.html", _context(request), headers=headers)


def root_landing_response(request: Request):
    """(ROOT LANDING) The landing page rendered at "/" for a signed-out visitor (routes.home decides when). Same template and context as /get-leads,
    plus the home page's verification meta and Organization JSON-LD; canonical and og:url are "/". Never shared-cacheable: "/" shows the chat home
    to signed-in users, so no Cache-Control is set here and index.add_no_cache_headers sends no-store."""
    from routes import _seo_context
    seo = _seo_context(request)
    ctx = dict(_context(request), canonical_url=seo["canonical_url"], google_site_verification=seo["google_site_verification"], org_jsonld=seo["org_jsonld"])
    return templates.TemplateResponse(request, "get-leads.html", ctx)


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


UNAVAILABLE_TEXT = "We couldn't start your report right now. Please try again in a minute."
_RETRY = {"Retry-After": "30"}


def _unavailable(request: Request, *, form_id: str = "", value: str = "", describe=None):
    """A recoverable 503 for the visitor: the form stays filled, the text is fixed (no stack trace, no setting names, no addresses). The reason is in
    the server log, where each failure class has its own message. `describe` = (text, place) when it was the no-website form."""
    if describe is not None:
        ctx = _context(request, describe_value=describe[0], describe_location=describe[1], describe_error=UNAVAILABLE_TEXT)
    else:
        ctx = _context(request, form_id=form_id, value=value, error=UNAVAILABLE_TEXT)
    return templates.TemplateResponse(request, "get-leads.html", ctx, status_code=503, headers=dict(_NO_STORE, **_RETRY))


def _guest_runtime(request: Request, **form):   # form: the kwargs _unavailable needs
    """-> (store, None) when guest reports can run, (None, None) when they are OFF on purpose (the old behaviour is intended), or (None, response) when
    they are switched ON but cannot run: that is an error to show, never a reason to quietly send the visitor down the old flow."""
    state, reason = guest_report.readiness()
    if state == "disabled":
        return None, None
    if state == "misconfigured":
        log.error("get-leads: guest report refused - configuration error (%s)", reason)
        return None, _unavailable(request, **form)
    store = guest_report.default_store()
    if store is None:
        err = guest_report.store_error or {}
        log.error("get-leads: guest report refused - storage unavailable (stage=%s, %s)", err.get("stage", "unknown"), err.get("type", "unknown"))
        return None, _unavailable(request, **form)
    return store, None


def _start_guest_report(request: Request, website: str, form_id: str, raw: str):
    """(GUEST REPORT) Returns None ONLY when the feature is switched off (GUEST_REPORTS_ENABLED not true): the caller then does what it always did
    (session + redirect to /leads/profile). When the feature is on it always returns a Response: 303 to /report/{id} (a new, reused or cached report),
    429 for a limit, or 503 for a configuration/storage/creation/job failure (each logged under its own message). Nothing here fetches the URL:
    the report job does, on its own thread, through safe_fetch."""
    store, refused = _guest_runtime(request, form_id=form_id, value=raw[:300])
    if refused is not None:
        return refused
    if store is None:
        return None
    domain = guest_report.domain_of(website)
    if not domain:                                                  # normalize_website_url accepted it but no host could be taken: same inline error
        return templates.TemplateResponse(request, "get-leads.html", _context(request, form_id=form_id, value=raw[:300], error=ERROR_TEXT),
                                          status_code=422, headers=_NO_STORE)
    try:
        guest = get_anon_id(request)
        ip_hash = guest_report.hash_value("ip", _client_ip(request))      # the raw address is never stored or logged
        funnel.track("url_submitted", None, guest)
        again = store.find_inflight(guest, domain)
        if again:                                                   # double click / second tab: the same report, no second one, no second count
            return RedirectResponse(f"/report/{again['report_id']}", status_code=303)
        cached = store.find_cached(domain)
        ok, reason = store.claim_limits(guest, ip_hash, count_global=cached is None)
    except Exception as exc:
        log.error("get-leads: guest report could not be checked (%s) - database error before creation", type(exc).__name__)
        return _unavailable(request, form_id=form_id, value=raw[:300])
    if not ok:
        return templates.TemplateResponse(
            request, "get-leads.html", _context(request, form_id=form_id, value=raw[:300], error=guest_report.LIMIT_MESSAGES[reason]),
            status_code=429, headers=_NO_STORE)
    try:
        if cached:
            doc = store.clone(cached, guest)
            funnel.track("report_started", doc["report_id"], guest)
            funnel.track("report_finished", doc["report_id"], guest)
            return RedirectResponse(f"/report/{doc['report_id']}", status_code=303)
        doc = store.create(guest, "url", domain=domain)
    except Exception as exc:
        log.error("get-leads: guest report creation failed (%s)", type(exc).__name__)
        return _unavailable(request, form_id=form_id, value=raw[:300])
    try:
        report_job.start(doc["report_id"])
    except Exception as exc:
        log.error("get-leads: the report job could not be started (%s); report %s marked failed", type(exc).__name__, doc["report_id"][:8])
        try:
            store.fail(doc["report_id"], None, "never_started")
        except Exception:
            pass
        return _unavailable(request, form_id=form_id, value=raw[:300])
    return RedirectResponse(f"/report/{doc['report_id']}", status_code=303)


DESCRIBE_ERROR = "Describe what you sell in a sentence, for example: we make invoicing software for freelancers."
MIN_DESCRIPTION = 10


@router.post("/get-leads/describe", include_in_schema=False)
async def get_leads_describe(request: Request):
    """(GUEST REPORT) The no-website path: one line about the business plus an optional place. Creates a description-based report. NOTHING is
    fetched (there is no URL). Switched off = back to the landing page, nothing stored (the option is not shown then). Switched on but unable to
    run = the same recoverable 503 as the URL form."""
    form = await request.form()
    text = " ".join(str(form.get("description") or "").split())[:300]
    place = " ".join(str(form.get("location") or "").split())[:80]
    store, refused = _guest_runtime(request, describe=(text, place))
    if refused is not None:
        return refused
    if store is None:
        return RedirectResponse("/get-leads", status_code=303)
    if len(text) < MIN_DESCRIPTION:
        return templates.TemplateResponse(request, "get-leads.html",
                                          _context(request, describe_value=text, describe_location=place, describe_error=DESCRIBE_ERROR),
                                          status_code=422, headers=_NO_STORE)
    try:
        guest = get_anon_id(request)
        ip_hash = guest_report.hash_value("ip", _client_ip(request))
        funnel.track("description_submitted", None, guest)
        ok, reason = store.claim_limits(guest, ip_hash, count_global=True)
    except Exception as exc:
        log.error("get-leads: description report could not be checked (%s) - database error before creation", type(exc).__name__)
        return _unavailable(request, describe=(text, place))
    if not ok:
        return templates.TemplateResponse(request, "get-leads.html",
                                          _context(request, describe_value=text, describe_location=place, describe_error=guest_report.LIMIT_MESSAGES[reason]),
                                          status_code=429, headers=_NO_STORE)
    try:
        doc = store.create(guest, "description", description=(text + (f" Based in {place}." if place else "")))
    except Exception as exc:
        log.error("get-leads: description report creation failed (%s)", type(exc).__name__)
        return _unavailable(request, describe=(text, place))
    try:
        report_job.start(doc["report_id"])
    except Exception as exc:
        log.error("get-leads: the report job could not be started (%s); report %s marked failed", type(exc).__name__, doc["report_id"][:8])
        try:
            store.fail(doc["report_id"], None, "never_started")
        except Exception:
            pass
        return _unavailable(request, describe=(text, place))
    return RedirectResponse(f"/report/{doc['report_id']}", status_code=303)


@router.get("/get-leads/signup", include_in_schema=False)
def get_leads_signup(request: Request, from_: str = Query(None, alias="from")):
    """(GUEST REPORT) "Sign up" for someone with no website and no report: straight to the sign-up block, then /onboarding with empty fields.
    The path to return to is remembered in the signed session (post_login.safe_next allowlists "/onboarding")."""
    if not guest_report.active():
        return RedirectResponse("/get-leads", status_code=303)
    try:
        if from_ in SIGNUP_NEXT:
            # (ROOT LANDING) switch on: nothing is remembered, so sign-in ends on "/" (the chat home for a signed-in user). Switch off: back to /get-leads,
            # but never over a destination already saved (a /leads page, a report claim, /onboarding).
            if not getattr(config, "ROOT_LANDING_ENABLED", False) and not post_login.safe_next(request.session.get("post_login_next")):
                request.session["post_login_next"] = SIGNUP_NEXT[from_]
        else:
            request.session["post_login_next"] = "/onboarding"
    except Exception:
        pass
    return templates.TemplateResponse(request, "guest_signup.html", {"signin_entry": from_ in SIGNUP_NEXT}, headers={"Cache-Control": "no-store", "X-Robots-Tag": "noindex, nofollow"})
