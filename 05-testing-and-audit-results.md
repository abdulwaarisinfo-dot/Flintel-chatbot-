# 05. Testing and audit results

Status: test runs **Completed**; audit **Investigated** (read-only, findings not fixed except the HTML one: [04](04-html-parsing-security-fix.md)).

## Full test suite (Python 3.13.18, tree equal to `origin/main` content for the files in [01](01-repository-updates.md))

| Run | Failed | Passed | Skipped | xfailed | Errors |
|---|---|---|---|---|---|
| Before HTML fix | 52 | 6446 | 81 | 10 | 3 |
| After HTML fix | 52 | **6471** | 81 | 10 | 3 |

The +25 passed are the new HTML tests; the failure set is identical across both runs.
Baseline before today's work was 41 failed + 3 collection errors, matching the owner's "41 pre-existing". The extra 11 failures are the loader
registration tests ([03](03-frontend-loader-investigation.md)).

Targeted: `test_lead_mvp` 83 passed; lead/SEO/discover/get-leads group 455 passed, 1 skipped; `test_get_leads_page` 10 passed.

## Pre-existing failures worth naming

- `tests/test_ui_accessibility`: `test_the_search_box_has_no_mode_selector_helper_text_or_field` (×2). The test asserts `templates/_search_mode.html`
  does not exist; the file is tracked and referenced by nothing.
- 3 collection errors: `tests/test_option_a_outreach.py` is missing (never committed on any ref), so `test_lead_qualification.py` (10 tests),
  `test_option_a_followup.py` (25) and `test_option_a_guard.py` (26) cannot be collected. `config.py:320-325` documents this. Option A is real
  and off by default (`OPTION_A_ENABLED`).
- 11 loader tests: see [03](03-frontend-loader-investigation.md).

## Test-environment fix (`tests/conftest.py`, commit [`c3479fca`](https://github.com/abdulwaarisinfo-dot/Flintel-chatbot-/commit/c3479fca), +7)

Symptom: about 20 errors "module 'httpx' has no attribute 'Response'" when a module ran alone. Verified cause: fixtures stub `sys.modules["httpx"]`,
so `starlette.testclient` imported lazily inside the stub window fails. Fix: pre-import `starlette.testclient` with the real httpx. In this container,
`httpx==0.27.2` and Python `playwright` 1.63.0 were pip-installed (environment only; not a repo change).

## `/get-leads` quality checks (static render at `localhost:8765`, no network/fonts/gzip)

| Tool | Result |
|---|---|
| Lighthouse 12, mobile | performance 98–99, accessibility 100, best-practices 96, SEO 100 |
| axe-core, 375 and 1440 px, normal and error states, FAQ open | 0 violations; colour-contrast "incomplete" items checked by hand, all pairs ≥ 4.66:1 |
| Layout at 320/375/768/1024/1440/1920 | zero horizontal overflow after fixes |

Fixes made during review: 320 px overflow (grid `minmax(0,1fr)`, `min-width:0`), CTA heading width, step thumbnails at ≤ 899 px, CTA cell row on mobile,
h1 minimum size, axe landmark/region issues. **Not tested through the real app with real data, fonts or CDN.** Real-device testing: Unverified.

## Read-only audit findings

| Severity | Finding | Status |
|---|---|---|
| High | ReDoS in `business_profile.extract_website_facts` | **Completed** ([04](04-html-parsing-security-fix.md)) |
| High | Unique-index creation failure is only logged (`database.py:155-162`), so quota/scan-lock atomicity would silently degrade. Reading of code, not executed | Pending (D4) |
| High | Loader unregistered, 11 tests failing | Investigated ([03](03-frontend-loader-investigation.md)) |
| High | `tests/test_option_a_outreach.py` missing | Pending (D2) |
| Medium | Existing-profile user submitting on `/get-leads`: input ignored, `pending_website` lingers (`lead_routes.py:127-137`) | Pending (D3) |
| Medium | After `SCAN_HARD_LIMIT` the lock is released while the worker thread continues (`lead_routes.py:226-239`) | Pending |
| Medium | `_search_mode.html` test/file contradiction | Pending |
| Medium | Google OAuth handoff untested | Unverified |
| Low | `normalize_website_url` accepts `https://acme.com:evil` | Pending |
| Low | Reddit connector swallows all errors (`lead_connectors.py:62`) | Pending |
| Low | `SESSION_COOKIE_SECURE` defaults to false (staging enforces it) | Pending |
| Low | Stale root `CHANGELOG.txt` text; orphan branches; stale stash | Pending |

Other noted risks: session is a client-side signed cookie so logout does not revoke it (pre-existing); CSRF protection relies on `origin_guard.py`
(Sec-Fetch-Site / Origin), not tokens.

## Not verified anywhere

Production behaviour, real MongoDB/MySQL, embeddings and Reddit paths, Google OAuth, the production Python patch version, and the CVE-2025-6069 trigger.
