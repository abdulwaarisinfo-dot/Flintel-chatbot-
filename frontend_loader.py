"""
View-Source hide: browser ke normal page-open (navigation) ko chhota loader milta hai,
loader phir same URL ko fetch() se mangta hai aur asli page milta hai.

- Route sirf EK baar chalta hai (loader wali request route tak pohanchti hi nahi).
- Bots / curl / Googlebot (jin ke paas Sec-Fetch-* headers nahi) ko poora page milta hai -> SEO safe.
- POST / API / stream / OAuth routes ko touch nahi karta.
"""
import logging
import os
import re
from fastapi import Request
from fastapi.responses import HTMLResponse

log = logging.getLogger("flintel-web")

_LOADER_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "templates", "loader.html")

# The EXPLICIT allowlist of user-facing HTML pages (GET only), taken from the real route table (routes.py, lead_routes.py).
# A new HTML page is covered by adding its path here; nothing else is ever intercepted. Deliberately NOT listed:
#   /chats (JSON), /chat/<id>/stream (SSE), /api/*, /webhooks/*, /auth/google/* and /logout (redirect chains, the OAuth
#   round trip must be a real navigation), /robots.txt, /sitemap.xml, static icons, and the public SEO pages
#   /discover and /find-buyers-on-reddit (they exist to be read by crawlers and previews, and hold nothing private).
# Every POST and every non-navigation request (fetch / XHR / EventSource: Sec-Fetch-Dest is not "document") is out of scope by
# the method / header checks below, whatever the path.
_PAGE_PATTERNS = (
    r"",                                    # "/"
    r"/billing/upgrade",
    r"/chat/[^/]+",                         # "/chat/<id>" only (never "/chat/<id>/stream", "/cancel", ...)
    r"/leads",
    r"/leads/(?:profile|find|my)",
    r"/leads/scan/[^/]+",
    r"/leads/item/[^/]+",
)
_PAGE_RE = re.compile(r"^(?:" + "|".join(_PAGE_PATTERNS) + r")/?$")
# A trailing slash is matched too, so "/billing/upgrade/" is not a way around the loader: the loader's own fetch of that URL is
# answered by the route layer's redirect to the canonical path, which the loader follows and shows in the address bar.
_INSTALLED_FLAG = "_flintel_frontend_loader_installed"


def install_frontend_loader(app):
    """Registers the loader gate on `app` exactly once (a second call is a no-op). Returns True if it installed it.
    If the loader template cannot be read the app starts WITHOUT the gate (full pages, as before): a missing static
    file must never stop the service from starting."""
    if getattr(app.state, _INSTALLED_FLAG, False):
        return False
    try:
        with open(_LOADER_PATH, "r", encoding="utf-8") as f:
            loader_html = f.read()
    except OSError as exc:
        log.warning(f"frontend loader not installed: {exc}")
        return False
    setattr(app.state, _INSTALLED_FLAG, True)

    @app.middleware("http")
    async def frontend_loader_gate(request: Request, call_next):
        h = request.headers
        if (
            request.method == "GET"
            and _PAGE_RE.match(request.url.path)
            and h.get("sec-fetch-dest") == "document"
            and h.get("sec-fetch-mode") == "navigate"
            and h.get("x-flintel-client") != "1"
            and os.getenv("FLINTEL_DISABLE_LOADER") != "1"
        ):
            return HTMLResponse(
                loader_html,
                headers={
                    "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
                    "Vary": "Sec-Fetch-Dest, Sec-Fetch-Mode, X-Flintel-Client, Accept-Encoding",
                },
            )
        return await call_next(request)
    return True
