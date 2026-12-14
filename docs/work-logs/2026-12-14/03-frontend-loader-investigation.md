# 03. Frontend loader investigation

Status: **Investigated**. Registration removal is **Completed** on GitHub (uploaded by the owner). Whether the loader should return is **Pending** (D1 in [06](06-pending-work-and-next-steps.md)).

## What the loader is

`frontend_loader.py` + `templates/loader.html`. `install_frontend_loader(app)` adds a middleware with an explicit page allowlist.
It intercepts only a `GET` with `Sec-Fetch-Dest: document` and `Sec-Fetch-Mode: navigate`, without header `X-Flintel-Client: 1`, and with
`FLINTEL_DISABLE_LOADER` unset. It answers with a ~2 KB spinner shell whose script does
`fetch(location.pathname + search, {headers: {'X-Flintel-Client': '1'}})`, then `document.open(); document.write(html); document.close()`.

## History (verified from `git log`)

| Date | Commit | Change |
|---|---|---|
| 4 Dec | [`bd042bfb`](https://github.com/abdulwaarisinfo-dot/Flintel-chatbot-/commit/bd042bfb) | uploaded `frontend_loader (1).py` |
| 4 Dec | [`0cb73393`](https://github.com/abdulwaarisinfo-dot/Flintel-chatbot-/commit/0cb73393) | deleted it |
| 4 Dec | [`c4a35c63`](https://github.com/abdulwaarisinfo-dot/Flintel-chatbot-/commit/c4a35c63) | `frontend_loader.py` logging and patterns (+38/−4) |
| 4 Dec | [`4285cc2a`](https://github.com/abdulwaarisinfo-dot/Flintel-chatbot-/commit/4285cc2a) | **registered** `install_frontend_loader(app)` in `index.py` (7 lines) |
| 4 Dec | [`acfa76f5`](https://github.com/abdulwaarisinfo-dot/Flintel-chatbot-/commit/acfa76f5) | added `tests/test_frontend_loader.py` (+226) |
| 14 Dec 18:14 | [`a5fa4909`](https://github.com/abdulwaarisinfo-dot/Flintel-chatbot-/commit/a5fa4909) | loader tests: `/get-leads` added to never-intercepted GETs, `POST /get-leads/start` to non-GET list |
| 14 Dec 18:25 | [`1748e080`](https://github.com/abdulwaarisinfo-dot/Flintel-chatbot-/commit/1748e080) | **removed** the 7-line registration from `index.py`; added the `get_leads_routes` include |

So the loader was live on GitHub `main` from 4 Dec until 14 Dec 18:25. Today's commits did not touch `frontend_loader.py` itself.
Current state: **not registered** in `index.py` on `main`.

## Findings

1. **Test fallout of registration.** With the loader registered, 14 browser-based tests failed (cancel/stop/refresh/independent-chats/integration).
   With `index.py` and `frontend_loader.py` stashed, all 88 of that set passed.
2. **Root cause (verified by enabling the loader through a scratch pytest plugin outside the repo and running one failing test):**
   the fixtures assume the document after `page.goto` is the final page. The `ui` fixture's `open_page` hides `#welcome-overlay` through an
   init-script `DOMContentLoaded` listener, which `document.open()` throws away; the next immediate `page.evaluate` runs on the shell
   before the async swap; the first-visit welcome overlay then intercepts pointer events.
3. **What this does and does not show.** It shows the *tests* are incompatible with the loader. It does not show the loader is wrong in a
   real browser, and it does not show real-user behaviour in production. **Unverified.**
4. **Consequence of removing the registration.** With it removed, `tests/test_frontend_loader.py` has 61 collected tests, of which **11 fail on
   `main`**: `test_registered_exactly_once_on_the_production_app_and_innermost` and 10× `test_a_browser_navigation_gets_only_the_loader[...]`.
   They fail because they assert the loader is registered. These were not weakened or deleted.
5. The removal was done in the working tree by Claude to restore a clean baseline, then uploaded by the owner. It was not discussed as a
   product decision, so the policy question is still open.

## Options (recommendation, not applied)

- A: re-register and fix the browser fixtures to wait for the swap.
- **B (recommended):** opt-in via a flag such as `FLINTEL_ENABLE_LOADER`, default off, and adjust the 11 registration tests to the flag.
- C: remove the loader and its tests.

See D1 in [06](06-pending-work-and-next-steps.md).
