# 04. HTML-parsing security fix

Status: **Completed** (code and tests on GitHub in [`c7c09d32`](https://github.com/abdulwaarisinfo-dot/Flintel-chatbot-/commit/c7c09d32) and
[`53956080`](https://github.com/abdulwaarisinfo-dot/Flintel-chatbot-/commit/53956080)). Behaviour in production is **Unverified**: nothing was deployed or run there.

## Problem

`business_profile.extract_website_facts` parsed fetched website HTML with regexes (`_TITLE`, `_META_DESC`, `_META_DESC2`, `_HEAD`, `_SCRIPT`, `_TAG`).
These had super-linear behaviour on hostile markup. Measured on this container: `<h1>` repeated 20,000 times took ~6 s and 50,000 times ~53 s,
and the GIL stayed held (a second thread ticked 2× in 5.9 s). `analyze_website` is reached from `leads_profile_save`, i.e. a signed-in user can
point the server at a page they control. The only size bound before the fix was the fetch cap in `safe_fetch.py` (1,000,000 bytes, 12 s total deadline); the old `extract_website_facts` had no input cap of its own, and 50,000 `<h1>` tags (about 250 KB) fit under it. The 300 KB `MAX_HTML_CHARS` cap is new, added by the fix. (Corrected: an earlier version of this file wrongly called 300 KB the fetch cap.) A CVE-2025-6069 (stdlib `html.parser`) trigger
was **not** reproduced; the production Python patch version is unknown.

## Fix (`business_profile.py`, +169/−23)

- Regexes replaced by `html.parser`, fed in 16 KB chunks.
- Constants: `MAX_HTML_CHARS = 300_000`, `PARSE_CHUNK = 16_384`, `PARSE_BUDGET_SECONDS = 2.0`, `MAX_TITLE=160`, `MAX_DESCRIPTION=300`,
  `MAX_HEADING=140`, `MAX_HEADINGS=12`, `MAX_EXCERPT=1500`, `_MAX_RAW_SMALL=2000`, `_MAX_RAW_EXCERPT=12000`.
- `_Collector`: bounded buffer that collapses whitespace as it adds; `sep()` at tag boundaries.
- `_facts_parser_class()` builds `_FactsParser(HTMLParser)` with `convert_charrefs=False`; entities are re-emitted as `&name;` and decoded once in `_clean`.
- `extract_website_facts(html, _clock=None)`: cap input, feed chunks, stop when the clock passes the deadline, any parser exception returns partial results.
- Return shape unchanged: `{"title", "description", "headings", "text_excerpt"}`. Only caller: `analyze_website`.

### Deliberate behaviour differences

- First description meta wins in either attribute order.
- Headings inside comments or script strings are no longer collected; `-->` no longer leaks into text.
- An unclosed `h1`/`h2` keeps what was read; a new `h1`/`h2` ends an unclosed one.
- An unclosed `<title>` is not used.
- An unclosed `<script>`/`<noscript>` hides the rest of the page.
- On Python 3.13, `<title>` content is raw text.

## Tests (`tests/test_business_profile_html.py`, 20 functions, 25 collected)

Normal extraction, structure, bounds, input cap, unclosed headings and title, unterminated comment/CDATA, parser failure (monkeypatched),
time budget (fake clock), deep nesting (20k `div`s), a subprocess batch of 21 adversarial inputs with a 120 s hard limit (each < 10 s), and an
end-to-end `analyze_website` test.

## Evidence

| Check | Result |
|---|---|
| New tests on Python 3.13.18 (pytest) | 25/25 passed |
| New tests on 3.11.18 and 3.12.3 | 25/25 passed, run through a scratch runner without pytest (`/tmp`, not in the repo) |
| 21 hostile inputs at 300 KB | ≤ 0.31 s each on every version |
| Old regex implementation on the same batch (mutation check) | did not finish within 60 s |
| Full suite before / after | failure set identical (52 failed, +25 passed): [05](05-testing-and-audit-results.md) |

## Remaining risks

- Time budget is checked between 16 KB chunks, so one very slow chunk could overrun it. No such input was found.
- Python versions older than the ones tested, and the real production patch version, are untested.
- Other regex parsing elsewhere in the repo was not part of this task.
- `normalize_website_url` still accepts odd hosts such as `https://acme.com:evil` (see [06](06-pending-work-and-next-steps.md)).

Changelog with the exact diff: root [`CHANGELOG.txt`](../../../CHANGELOG.txt) (commit [`e6bff408`](https://github.com/abdulwaarisinfo-dot/Flintel-chatbot-/commit/e6bff408)). The GitHub copy's original "not committed" wording was wrong after the upload; the local copy is corrected.
