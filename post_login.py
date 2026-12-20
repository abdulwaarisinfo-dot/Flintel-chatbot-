"""
post_login.py - the ONE place that decides whether a remembered "go here after sign-in" path may be followed.

`safe_next(value)` returns the path to redirect to, or None. It is an exact allowlist, not a prefix test on user text:
  /leads                    and  /leads/<segments>     (segments: letters, digits . _ ~ -)        the lead pages, as before
  /report/<32-char id>/claim                                                                       claiming a guest report after sign-in
  /onboarding                                                                                      the one-screen onboarding
Everything else is refused: other paths, absolute or scheme-relative URLs ("//host"), backslashes, percent-encoding, whitespace and control
characters, query strings and fragments, anything over 200 characters, and anything that is not a string.
The value normally comes from the signed session (set by our own code), but it is validated again here because a redirect is a security
boundary and because older code stored request.url.path.
"""
import re

_MAX = 200
_RULES = (
    re.compile(r"^/leads(?:/[A-Za-z0-9._~-]+)*/?$"),
    re.compile(r"^/report/[A-Za-z0-9_-]{32}/claim$"),
    re.compile(r"^/onboarding$"),
    re.compile(r"^/get-leads$"),                               # (GET-LEADS AUTH) back to the landing page after "Sign in" there
)


def safe_next(value):
    if not isinstance(value, str) or not value or len(value) > _MAX:
        return None
    if not value.startswith("/") or value.startswith("//") or "\\" in value:
        return None
    if ".." in value.split("/"):
        return None
    if any(rule.fullmatch(value) for rule in _RULES):          # fullmatch: "$" would accept a trailing newline
        return value
    return None
