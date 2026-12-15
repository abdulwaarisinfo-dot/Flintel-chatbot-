"""tests/test_post_login.py - the remembered post-sign-in path is an exact allowlist (post_login.safe_next), enforced at BOTH places that follow it
(routes._post_auth_target after sign-in/sign-up/Google, and routes.home after a redirect through "/"). Open-redirect attempts are refused."""
import base64
import json

import pytest
from itsdangerous import TimestampSigner

import post_login
from tests.otp_helpers import signup_with_code
from tests.test_guest_gate import auth, env, gg  # noqa: F401  (fixtures)

RID = "A" * 32
ALLOWED = ["/leads", "/leads/", "/leads/profile", "/leads/find", "/leads/my", "/leads/scan/abc123", "/leads/item/0f1e2d3c4b5a6978", f"/report/{RID}/claim", "/onboarding"]
REFUSED = [
    "//evil.example", "//evil.example/leads", "///evil.example", "/\\evil.example", "/leads\\..\\x", "\\\\evil.example", "http://evil.example", "https://evil.example/leads",
    "javascript:alert(1)", "evil.example", "leads", "", None, 5, ["/leads"], {"a": 1}, b"/leads",
    "/leadsx", "/leads.evil", "/leads?next=//evil", "/leads#x", "/leads/..", "/leads/../chat", "/leads/%2e%2e/x", "/leads/%2f%2fevil.example", "/leads//evil.example",
    "/leads/a b", "/leads/\n", "/leads/\x00", "/leads\r\nSet-Cookie: x=1", "/onboarding/", "/onboarding?x=1", "/onboarding/x", "/onboardingx", "/Onboarding",
    f"/report/{RID}", f"/report/{RID}/claim/", f"/report/{RID}/claim?x=1", f"/report/{RID}/status", f"/report/{RID}/bind", "/report/short/claim", f"/report/{'A' * 33}/claim",
    f"/report/{RID}/../claim", f"/report/%41{RID[1:]}/claim", "/chat/abc", "/", "/logout", "/auth/google/login", "/billing/upgrade", "/leads/" + "a" * 300,
]


@pytest.mark.parametrize("value", ALLOWED)
def test_allowed_paths_pass_unchanged(value):
    assert post_login.safe_next(value) == value


@pytest.mark.parametrize("value", REFUSED)
def test_everything_else_is_refused(value):
    assert post_login.safe_next(value) is None


def _forge(client, idx, data):
    """Puts exactly `data` into the signed session cookie the way SessionMiddleware writes it (what an attacker CANNOT do without the secret;
    here it proves that even a bad value that somehow got into the session is refused at use)."""
    raw = base64.b64encode(json.dumps(data).encode("utf-8"))
    client.cookies.set("session", TimestampSigner(str(idx.SESSION_SECRET_KEY)).sign(raw).decode("utf-8"), domain="flintel.test")


@pytest.mark.parametrize("evil", ["//evil.example", "https://evil.example/leads", "/\\evil.example", "/leads\\evil", "/leads/%2f%2fevil.example", "/onboarding/x"])
def test_post_auth_target_never_follows_an_unsafe_remembered_path(auth, evil):
    c, idx = auth["client"], auth["idx"]
    signup_with_code(c, "a@example.com", resume="0")
    c.post("/logout", follow_redirects=False)
    _forge(c, idx, {"post_login_next": evil})
    r = c.post("/login", data={"email": "a@example.com", "password": "correct-horse-1"}, headers={"Accept": "application/json"})
    assert r.status_code == 200 and r.json()["redirect"] == "/"


@pytest.mark.parametrize("good", ["/leads/my", "/onboarding", f"/report/{RID}/claim"])
def test_post_auth_target_follows_an_allowlisted_path(auth, good):
    c, idx = auth["client"], auth["idx"]
    signup_with_code(c, "b@example.com", resume="0")
    c.post("/logout", follow_redirects=False)
    _forge(c, idx, {"post_login_next": good})
    r = c.post("/login", data={"email": "b@example.com", "password": "correct-horse-1"}, headers={"Accept": "application/json"})
    assert r.json()["redirect"] == good


@pytest.mark.parametrize("evil", ["//evil.example", "https://evil.example", "/\\evil.example", "/leads\\x", "/leadsx"])
def test_home_never_redirects_to_an_unsafe_remembered_path(auth, evil):
    c, idx = auth["client"], auth["idx"]
    signup_with_code(c, "c@example.com", resume="0")
    uid = str(auth["users"].find_one({"email": "c@example.com"})["_id"])
    _forge(c, idx, {"user_id": uid, "email": "c@example.com", "post_login_next": evil})
    r = c.get("/", follow_redirects=False)
    assert r.status_code == 200 or (r.headers.get("location", "") not in (evil,) and "evil" not in r.headers.get("location", ""))


@pytest.mark.parametrize("good", ["/onboarding", "/leads/find", f"/report/{RID}/claim"])
def test_home_follows_an_allowlisted_path_once(auth, good):
    c, idx = auth["client"], auth["idx"]
    signup_with_code(c, "d@example.com", resume="0")
    uid = str(auth["users"].find_one({"email": "d@example.com"})["_id"])
    _forge(c, idx, {"user_id": uid, "email": "d@example.com", "post_login_next": good})
    r = c.get("/", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == good
    assert c.get("/", follow_redirects=False).status_code == 200                     # one-shot: it was removed from the session
