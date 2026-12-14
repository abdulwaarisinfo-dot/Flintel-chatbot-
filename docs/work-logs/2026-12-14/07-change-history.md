# 07. Change history

Source: `git log` / `git show --stat` on `origin/main`, as of `e6bff408` (the table below). Eight later documentation-only commits exist; see the second table. All commits: author WARIS ALI, timezone +0500, 14 Dec 2026.
Status of all rows: **Completed** (on GitHub). Local checkout was 15 commits behind at first write-up and 23 at last audit ([01](01-repository-updates.md)).

| Time | Commit | Message | Files (lines) | See |
|---|---|---|---|---|
| 18:12 | [`5b3369b6`](https://github.com/abdulwaarisinfo-dot/Flintel-chatbot-/commit/5b3369b6) | Add files via upload | `templates/get-leads.html` (+513) | [02](02-get-leads-and-lead-system.md) |
| 18:13 | [`c3479fca`](https://github.com/abdulwaarisinfo-dot/Flintel-chatbot-/commit/c3479fca) | Enhance comments in conftest.py for clarity | `tests/conftest.py` (+7) | [05](05-testing-and-audit-results.md) |
| 18:14 | [`a5fa4909`](https://github.com/abdulwaarisinfo-dot/Flintel-chatbot-/commit/a5fa4909) | Update test parameters for frontend loader tests | `tests/test_frontend_loader.py` (+2/−2) | [03](03-frontend-loader-investigation.md) |
| 18:15 | [`5ddfb7f7`](https://github.com/abdulwaarisinfo-dot/Flintel-chatbot-/commit/5ddfb7f7) | Add files via upload | `tests/test_get_leads_page.py` (+144) | [02](02-get-leads-and-lead-system.md) |
| 18:24 | [`0b68108b`](https://github.com/abdulwaarisinfo-dot/Flintel-chatbot-/commit/0b68108b) | Add files via upload | `get_leads_routes.py` (+57) | [02](02-get-leads-and-lead-system.md) |
| 18:25 | [`1748e080`](https://github.com/abdulwaarisinfo-dot/Flintel-chatbot-/commit/1748e080) | Refactor frontend loader and add get_leads_routes | `index.py` (+2/−7) | [02](02-get-leads-and-lead-system.md), [03](03-frontend-loader-investigation.md) |
| 18:28 | [`e65b0d27`](https://github.com/abdulwaarisinfo-dot/Flintel-chatbot-/commit/e65b0d27) | Enhance lead profile form with pending website handling | `lead_routes.py` (+13/−1) | [02](02-get-leads-and-lead-system.md) |
| 21:47 | [`c7c09d32`](https://github.com/abdulwaarisinfo-dot/Flintel-chatbot-/commit/c7c09d32) | Add files via upload | `tests/test_business_profile_html.py` (+226) | [04](04-html-parsing-security-fix.md) |
| 21:48 | [`53956080`](https://github.com/abdulwaarisinfo-dot/Flintel-chatbot-/commit/53956080) | Refactor website facts extraction method | `business_profile.py` (+169/−23) | [04](04-html-parsing-security-fix.md) |
| 21:49 | [`e6bff408`](https://github.com/abdulwaarisinfo-dot/Flintel-chatbot-/commit/e6bff408) | Add files via upload | root `CHANGELOG.txt` (+246) | [04](04-html-parsing-security-fix.md) |

Notes:

- Commit messages are the owner's upload messages and are quoted as they are; some (for example `1748e080` "Refactor frontend loader") describe the
  change loosely. The actual diff of `1748e080` removed the loader registration and added the `get_leads_routes` include.
- Not on this list because they were not committed: ZIP deliveries (`flintel-get-leads.zip`, `flintel-all-work.zip`, `flintel-html-parsing-fix.zip`
  in `/tmp`, outside the repo), scratch test plugins and runners, and the Lighthouse/axe setup in `/tmp/lh`.
- The local `docs/work-logs/2026-12-14/` folder is uncommitted. Copies of these files were uploaded to the repository root on GitHub (second table), so GitHub has them in the wrong place.

## Later commits (documentation only, 23:21 to 23:30)

| Time | Commit | Change |
|---|---|---|
| 23:21 | [`978f70e5`](https://github.com/abdulwaarisinfo-dot/Flintel-chatbot-/commit/978f70e5) | root `01-repository-updates.md` (+43) |
| 23:22 | [`9378294c`](https://github.com/abdulwaarisinfo-dot/Flintel-chatbot-/commit/9378294c) | root `02-get-leads-and-lead-system.md` (+68) |
| 23:26 | [`0def4793`](https://github.com/abdulwaarisinfo-dot/Flintel-chatbot-/commit/0def4793) | root `03-frontend-loader-investigation.md` (+49) |
| 23:27 | [`e9174822`](https://github.com/abdulwaarisinfo-dot/Flintel-chatbot-/commit/e9174822) | root `04-html-parsing-security-fix.md` (+56) |
| 23:28 | [`c972ed2d`](https://github.com/abdulwaarisinfo-dot/Flintel-chatbot-/commit/c972ed2d) | root `05-testing-and-audit-results.md` (+66) |
| 23:28 | [`54738370`](https://github.com/abdulwaarisinfo-dot/Flintel-chatbot-/commit/54738370) | root `06-pending-work-and-next-steps.md` (+35) |
| 23:29 | [`e26cb143`](https://github.com/abdulwaarisinfo-dot/Flintel-chatbot-/commit/e26cb143) | root `07-change-history.md` (+25) |
| 23:30 | [`9eb039fe`](https://github.com/abdulwaarisinfo-dot/Flintel-chatbot-/commit/9eb039fe) | root `README.md` replaced (+48/−436): project README overwritten |
