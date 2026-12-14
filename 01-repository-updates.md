# 01. Repository updates

Status: **Completed** (documentation of verified state).

## Local vs GitHub

| Item | Value | How verified |
|---|---|---|
| `origin/main` | `e6bff408` | `git fetch origin main` |
| Local `HEAD` | `b3d61c65` | `git rev-parse` |
| Divergence | 0 ahead, 15 behind (fast-forwardable) | `git rev-list --left-right --count` |
| Files byte-identical to `origin/main` | `templates/get-leads.html`, `get_leads_routes.py`, `index.py`, `lead_routes.py`, `business_profile.py`, `frontend_loader.py`, `tests/conftest.py`, `tests/test_frontend_loader.py`, `tests/test_get_leads_page.py`, `tests/test_business_profile_html.py` | `cmp` against `git show origin/main:<path>` |

Consequence: the local `git status` shows five modified and five untracked files. They are not unpublished work; the local branch simply has
not pulled the ten commits below. Nothing in this log asks for, or records, a pull by Claude.

## Today's commits on GitHub (all by WARIS ALI)

Full table with links: [07-change-history.md](07-change-history.md). Summary by theme:

| Theme | Commits | Detail |
|---|---|---|
| Landing page and its tests | `5b3369b6`, `5ddfb7f7`, `0b68108b` | [02](02-get-leads-and-lead-system.md) |
| Test-environment fix | `c3479fca` | [05](05-testing-and-audit-results.md) |
| Loader tests and registration removal | `a5fa4909`, `1748e080` | [03](03-frontend-loader-investigation.md) |
| Profile prefill | `e65b0d27` | [02](02-get-leads-and-lead-system.md) |
| HTML-parsing fix | `c7c09d32`, `53956080` | [04](04-html-parsing-security-fix.md) |
| Changelog | `e6bff408` | root `CHANGELOG.txt` (see note below) |

## Other repository facts observed (Investigated, not changed)

- Two orphan remote branches share no merge base with `main`: `origin/fix/discover-content-module-name` and
  `origin/docs-and-tests/restore-purchase-step-billing-readme`.
- A stale local stash exists: `stash@{0}: On main: pre-sync no-results-fix copy (identical to origin/main)`.
- `templates/_search_mode.html` is tracked but referenced by nothing (see [05](05-testing-and-audit-results.md)).
- Root `CHANGELOG.txt` (246 lines, commit `e6bff408`) is the changelog of the HTML-parsing fix. Its text still says "Not committed, pushed or
  deployed", which is now out of date because the fix is on GitHub. It was not edited. It sits at the repo root, not in `docs/`.
- `docs/` already contained `HN_DATA_AUDIT.md` and `STAGING_NOTES.md`; this log adds only `docs/work-logs/2026-12-14/`.

## Earlier context (not 14 December)

Dec 4 commits `a1e03d3f`, `f7a113ea`, `0de201d7`, `b3d61c65` (No-Results fix: `scan_incomplete_answer_envelope` in `logics.py`,
`record_scan_timeout` in `index.py`) and the loader commits are background only. Loader history is in [03](03-frontend-loader-investigation.md).
