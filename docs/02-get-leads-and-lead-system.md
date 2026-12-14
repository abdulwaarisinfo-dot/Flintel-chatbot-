# 02. `/get-leads` and the lead system

Status: **Completed** for routes, behaviour and tests. Visual design is **Partially Completed**: only the hero was read from Figma
before the Figma tool hit its plan call limit; the rest is derived or designed (see "Design provenance").

## Routes (`get_leads_routes.py`, commit [`0b68108b`](https://github.com/abdulwaarisinfo-dot/Flintel-chatbot-/commit/0b68108b))

| Route | Behaviour |
|---|---|
| `GET /get-leads` | Public static page. No session, user, database or credits touched on render. Uses the shared `_SEO_CACHE` headers (as `/find-buyers-on-reddit`). Canonical and Open Graph tags. |
| `POST /get-leads/start` | Validates with `business_profile.normalize_website_url` **without contacting the site**. Invalid: re-renders with HTTP 422, `role="alert"` message, typed value kept (cut to 300 chars, escaped by Jinja), `Cache-Control: no-store`. Valid: stores it in `request.session["pending_website"]` and returns 303 to `/leads/profile`. |

`form_id` is `hero` or `cta` (the page has the same form twice); anything else falls back to `hero`.
If there is no session middleware the handler logs a warning and still redirects (never the case in production).

Wiring: `index.py` ends with `import get_leads_routes; app.include_router(get_leads_routes.router)` (commit
[`1748e080`](https://github.com/abdulwaarisinfo-dot/Flintel-chatbot-/commit/1748e080), which also removed the loader registration, see
[03](03-frontend-loader-investigation.md)). The page is not linked from `/` and not in the sitemap, as instructed.

## Link to the lead system (`lead_routes.py`, commit [`e65b0d27`](https://github.com/abdulwaarisinfo-dot/Flintel-chatbot-/commit/e65b0d27))

- `GET /leads/profile`: when the user has no saved profile and the form website is empty, a non-empty string in
  `session["pending_website"]` prefills the website field (inside try/except).
- `POST /leads/profile` (`leads_profile_save`): after a successful save, `session.pop("pending_website", None)` (inside try/except).
- The only place a website is ever fetched remains `leads_profile_save` → `business_profile.analyze_website` (SSRF-safe fetch, signed-in only).

Not changed: scan flow (`leads_find_start`: lock 90 s, quota default 5/day via `LEAD_SCANS_PER_DAY`, 45 s `SCAN_HARD_LIMIT`),
`lead_store.py`, `lead_connectors.py`, auth/OAuth, billing.

## Template (`templates/get-leads.html`, commit [`5b3369b6`](https://github.com/abdulwaarisinfo-dot/Flintel-chatbot-/commit/5b3369b6))

Light design with CSS variables. Sections: announcement-bar slot, header/nav, hero (h1 "Find people already asking for what you sell."),
URL form, labelled "Illustrative example" lead mock, sources strip, three steps, "what counts as a lead", FAQ (`<details>`), final CTA with
the same form, footer. Honest sources only: Reddit and Hacker News. No invented statistics.

Accessibility structure: form macro `url_form(...)` gives unique ids (`hero-website`, `cta-website`), a visually hidden label and
`aria-describedby`; the CTA is a `<section aria-label="Get started with your website">`; the announcement bar sits inside `<header>`.
A small inline script disables the submit button and re-enables it on `pageshow`.

### Design provenance

| Label | What |
|---|---|
| MATCHED | Values read from the Figma desktop code: `#e4ebe6`, `#f9fbf9`, `#f2f5f3`, `#d2d9d4`, `#58635b`, `#08872b`, `#0000000f`; radii 8/6/9999 |
| DERIVED | Mobile, tablet and wide-screen rules (mobile frames beyond the hero were never read) |
| DESIGNED | Announcement bar, sources strip, pixel strip (mascot slot), lead mock, step thumbnails, counts cells, FAQ, CTA cell strip, footer content |
| APPROXIMATED (read from screenshots) | `#2bd66a`, `#a855f7`, `#e39a00`, `#66b8ff`, `#ff8ad7`, `#c79bff`, `#2dff6a`, `#bfe3ff`, `#ffa6df`, `#cf9eff`, `#e6ece8`, `#cdd3cf`, `#b9bfba`, grid `rgba(88,99,91,.09)` |
| Added, not in the design | `#066224` (small green text, contrast), focus `#0b5fff`, error `#b42318`, badge `#fff8e1/#6a4500/#9a6700` |

Figma file key `a0V6ztEl4bqWzO7jlDG18A`. The tool became unusable (Starter plan call limit); the user told Claude to stop using it.

## Tests (`tests/test_get_leads_page.py`, 10 tests, commit [`5ddfb7f7`](https://github.com/abdulwaarisinfo-dot/Flintel-chatbot-/commit/5ddfb7f7))

Public render without cookies/DB; head, canonical and OG; honest content; unique form ids and labels; 422 with alert and typed value;
escaping; valid URL redirects and never fetches (sockets and `analyze_website` patched to raise); prefill and clear on save (fake stores);
session survives sign-in (source check that `_log_user_in` never clears the session); loader never intercepts the page.
Result: 10 passed ([05](05-testing-and-audit-results.md)).

## End-to-end probe (scratch, not in the repo)

Real `POST /login` with fake stores and stubbed fetch: `/get-leads` 200 → `POST /get-leads/start` 303 `/leads/profile` → signed-out
`/leads/profile` 303 `/` → login → redirect `/leads/profile` prefilled with `https://acme.com` → save 303 `/leads/find`; session keys
afterwards: `email`, `user_id` only. **Google sign-in was not exercised** (Unverified).

## Known gap in this feature

A signed-in user who already has a profile and submits on `/get-leads` has the input ignored, and `pending_website` stays in the session
(`lead_routes.py` around lines 127-137). Open decision D3 in [06](06-pending-work-and-next-steps.md).
