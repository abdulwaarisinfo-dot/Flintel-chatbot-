# 06. Pending work and next steps

Status: **Pending**. Nothing below was started. A remediation plan was presented; the owner has not approved anything beyond the HTML fix.

## Decisions needed

| ID | Question | Recommendation | Why it matters |
|---|---|---|---|
| D1 | Loader policy ([03](03-frontend-loader-investigation.md)) | B: opt-in flag `FLINTEL_ENABLE_LOADER`, default off; adjust the 11 registration tests to the flag | 11 tests fail on `main`; loader was live 4–14 Dec |
| D2 | Supply the original `tests/test_option_a_outreach.py` | Owner provides it | 3 test files uncollectable; Option A untested |
| D3 | Submit on `/get-leads` when a profile exists | A: prefill the profile form with a notice and clear `pending_website` | Input silently ignored today |
| D4 | Missing unique indexes at startup | 503 on the lead features only; rest of the app keeps running | Quota/lock atomicity silently degrades |
| D5 | Remove orphan `templates/_search_mode.html` | Confirm removal (or change the test) | Resolves 2 failing accessibility tests |
| D6 | Order | Phase by phase vs all at once | |

## Unfixed findings

See the table in [05](05-testing-and-audit-results.md): scan-lock release after hard limit, `normalize_website_url` host validation, Reddit
connector error swallowing, `SESSION_COOKIE_SECURE` default, Google OAuth handoff test.

## Housekeeping (not acted on)

- Pull the missing commits into the local checkout: 23 at last audit (15 at first write-up); needs the owner's go-ahead. Note a local `CHANGELOG.txt` and `docs/work-logs/` exist untracked and would collide with the root copies of the same files on pull.
- Upload the corrected `CHANGELOG.txt` (local copy fixed), and remove the misplaced root copies of the work-log files and restore the project `README.md` on GitHub (see [01](01-repository-updates.md)); each needs a commit by the owner.
- Review orphan branches `origin/fix/discover-content-module-name` and `origin/docs-and-tests/restore-purchase-step-billing-readme`.
- Drop `stash@{0}` if confirmed unneeded.

## Not yet verified

Production Python version; Google sign-in with `/get-leads`; real-device behaviour of the landing page; the remaining unread Figma frames
(designed parts are labelled in [02](02-get-leads-and-lead-system.md)).

## Constraints that remain in force

No commit, push, deploy, DB change or production env change without explicit owner approval. Tests are not to be weakened or deleted to pass.
