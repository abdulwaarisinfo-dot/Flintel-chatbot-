"""
onboarding_routes.py - /onboarding: ONE minimal screen that confirms the business profile a signed-in person starts with.

GET  /onboarding   Signed in: the form, prefilled from the profile the claimed guest report created (its AI understanding) or from what the person
                   already saved; empty for someone with no report. Signed out: the path is remembered (session post_login_next, allowlisted by
                   post_login.safe_next) and the visitor is sent to "/" to sign in, exactly like the /leads pages.
POST /onboarding   Validates with business_profile.validate, writes through ProfileStore (the AI understanding is kept beside the person's own words,
                   which now win), then 303 to /leads. E-mail verification state is never checked here: it must not block onboarding.
/leads/profile stays the full editor. Nothing here fetches a URL or calls a model.
"""
from datetime import datetime, timezone
from urllib.parse import urlparse

from fastapi import APIRouter, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import RedirectResponse

import business_profile
import funnel

router = APIRouter()
_NO_STORE = {"Cache-Control": "no-store", "X-Robots-Tag": "noindex, nofollow"}
_WORLD = {"", "worldwide", "global", "anywhere", "everywhere", "online", "remote"}


def _join(v) -> str:
    return ", ".join(str(x) for x in v) if isinstance(v, (list, tuple)) else str(v or "")


def _host(url) -> str:
    try:
        return (urlparse(url or "").hostname or "").removeprefix("www.")
    except Exception:
        return ""


def form_values(profile) -> dict:
    """What the screen shows: the person's own saved words win, then the AI understanding (a suggestion they can edit), else empty."""
    profile = profile or {}
    u, ai = profile.get("user") or {}, profile.get("ai") or {}

    def pick(key):
        return _join(u.get(key)) if u.get(key) else _join(ai.get(key))
    geo = u.get("geography") if (u.get("geography") or {}).get("places") else (ai.get("geography") or {})
    places = _join((geo or {}).get("places"))
    website = (u.get("website") or (profile.get("website") or {}).get("url") or "")
    return {"business_name": u.get("business_name") or _host(website), "sells": pick("sells"), "ideal_customers": pick("ideal_customers"),
            "problems_solved": pick("problems_solved"), "where": places, "competitors": pick("competitors"), "website": website}


def _geo(where: str, profile) -> dict:
    text = " ".join((where or "").split())[:200]
    if text.lower() in _WORLD:
        return {"geo_scope": "worldwide", "geo_places": ""}
    ai_geo = ((profile or {}).get("ai") or {}).get("geography") or {}
    same = text == _join(ai_geo.get("places"))
    scope = ai_geo.get("scope") if same and ai_geo.get("scope") in business_profile.GEO_SCOPES and ai_geo.get("scope") != "worldwide" else "region"
    return {"geo_scope": scope, "geo_places": text}


def _owner(request: Request):
    from lead_routes import _owner as owner
    return owner(request)


def _render(request: Request, user, form, errors, status=200, from_report=False):
    from index import templates
    return templates.TemplateResponse(request, "onboarding.html", {"user": user, "form": form, "errors": errors, "from_report": from_report,
                                                                   "show_name": not form.get("business_name") or "business_name" in errors},
                                      status_code=status, headers=_NO_STORE)


@router.get("/onboarding", include_in_schema=False)
def onboarding_page(request: Request):
    import lead_routes
    user, owner = _owner(request)
    if not owner:
        try:
            request.session["post_login_next"] = "/onboarding"
        except Exception:
            pass
        return RedirectResponse("/", status_code=303, headers=_NO_STORE)
    profile = lead_routes._profiles().get(owner)
    funnel.track("onboarding_started", (profile or {}).get("claimed_report"))
    return _render(request, user, form_values(profile), {}, from_report=bool(profile and profile.get("source") == "guest_report"))


@router.post("/onboarding", include_in_schema=False)
async def onboarding_save(request: Request):
    import lead_routes
    user, owner = _owner(request)
    if not owner:
        return RedirectResponse("/", status_code=303, headers=_NO_STORE)
    form = {k: str(v) for k, v in (await request.form()).items()}
    existing = await run_in_threadpool(lead_routes._profiles().get, owner)
    raw = dict(form, website=form.get("website") or form_values(existing).get("website"), **_geo(form.get("where", ""), existing))
    user_fields, errors = business_profile.validate(raw)
    if errors:
        shown = {k: form.get(k, "") for k in ("business_name", "sells", "ideal_customers", "problems_solved", "where", "competitors", "website")}
        return _render(request, user, shown, errors, status=422, from_report=bool(existing and existing.get("source") == "guest_report"))
    old_site = (existing or {}).get("website") or {}
    site = old_site if old_site.get("url") == user_fields["website"] else None
    profile = business_profile.build(user_fields, site)
    for keep in ("ai", "source", "claimed_report"):
        if (existing or {}).get(keep) is not None:
            profile[keep] = existing[keep]
    profile["onboarded_at"] = datetime.now(timezone.utc).isoformat()
    await run_in_threadpool(lead_routes._profiles().save, owner, profile)
    funnel.track("onboarding_completed", (existing or {}).get("claimed_report"))
    return RedirectResponse("/leads", status_code=303, headers=_NO_STORE)
