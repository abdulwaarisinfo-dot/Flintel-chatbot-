"""
tests/test_business_profile_html.py - business_profile.extract_website_facts() on normal, malformed and hostile HTML.

The page is attacker-controlled (a signed-in user chooses the URL), and the regex parser this replaced was QUADRATIC on repeated unclosed tags
(`<h1>` x 50,000 took ~50 s and, because `re` holds the GIL, froze the whole worker). The tests below:
  * keep the extraction behaviour (title, meta description, h1/h2, visible text, script/style/noscript skipped) and the return structure;
  * check the bounds (input cap, heading count, text lengths);
  * run the hostile inputs in a SUBPROCESS with a hard timeout, so a regression to a quadratic parser fails the test instead of hanging the suite.
Assertions about what a malformed construct swallows are deliberately limited to what holds on every supported Python version: html.parser's
handling of unterminated comments and of <title> content differs between patch releases.
"""
import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

import business_profile as bp

ROOT = Path(__file__).resolve().parent.parent
KEYS = {"title", "description", "headings", "text_excerpt"}

PAGE = ("<html><head><title> Acme &amp; Co </title><meta name='description' content='We sell &quot;CRM&quot; tools'>"
        "<style>h1{color:red}</style><script>var s='<h1>fake</h1>';</script></head><body><noscript>no js</noscript>"
        "<h1>Acme <b>CRM</b></h1><h2>R&amp;D   team</h2><h3>not a heading</h3><p>Hello   world &amp; more</p><h1>Acme CRM</h1></body></html>")


# ── normal pages: the same facts as before ───────────────────────────────────────────────────────────────────────────────
def test_the_return_structure_is_unchanged():
    f = bp.extract_website_facts(PAGE)
    assert set(f) == KEYS
    assert isinstance(f["title"], str) and isinstance(f["description"], str) and isinstance(f["text_excerpt"], str)
    assert isinstance(f["headings"], list) and all(isinstance(h, str) for h in f["headings"])


def test_title_description_headings_and_visible_text_are_read():
    f = bp.extract_website_facts(PAGE)
    assert f["title"] == "Acme & Co"
    assert f["description"] == 'We sell "CRM" tools'
    assert f["headings"] == ["Acme CRM", "R&D team"]                     # h1 + h2 only, tags inside a heading become spaces, duplicates dropped
    assert f["text_excerpt"] == "Acme & Co Acme CRM R&D team not a heading Hello world & more Acme CRM"


def test_script_style_and_noscript_content_is_never_read():
    f = bp.extract_website_facts(PAGE)
    for secret in ("fake", "color:red", "var s", "no js"):
        assert secret not in f["text_excerpt"] and secret not in f["headings"]


def test_the_meta_description_is_found_in_either_attribute_order_and_the_first_one_wins():
    assert bp.extract_website_facts("<meta content='Reverse order' name='description'>")["description"] == "Reverse order"
    assert bp.extract_website_facts("<meta name='Description' content='one'><meta name='description' content='two'>")["description"] == "one"
    assert bp.extract_website_facts("<meta name='description' content='sc' />")["description"] == "sc"
    assert bp.extract_website_facts("<meta name='keywords' content='x'>")["description"] == ""


def test_headings_inside_comments_and_scripts_are_not_collected():
    f = bp.extract_website_facts("<!-- <h1>hidden</h1> --><h1>shown</h1><script>document.write('<h2>no</h2>')</script>")
    assert f["headings"] == ["shown"] and "-->" not in f["text_excerpt"]


def test_entities_are_decoded_once_and_unicode_is_kept():
    f = bp.extract_website_facts("<title>Tom &amp; Jerry&#39;s</title><h1>R&amp;D &copy; 2024</h1><p>caf&eacute; 日本語 Привет</p>")
    assert f["title"] == "Tom & Jerry's" and f["headings"] == ["R&D © 2024"]
    assert "café 日本語 Привет" in f["text_excerpt"]


@pytest.mark.parametrize("value", ["", None, "   ", 0, b"", []])
def test_empty_or_odd_input_gives_empty_facts(value):
    assert bp.extract_website_facts(value) == {"title": "", "description": "", "headings": [], "text_excerpt": ""}


def test_a_page_with_no_title_or_headings_still_gives_its_text():
    f = bp.extract_website_facts("<div>just <i>some</i> text</div>")
    assert f["title"] == "" and f["headings"] == [] and f["text_excerpt"] == "just some text"


def test_analyze_website_still_uses_the_facts_and_reports_unreadable_pages():
    out = bp.analyze_website("https://acme.com", lambda u: {"text": PAGE})
    assert out["status"] == "analyzed" and out["facts"]["title"] == "Acme & Co" and set(out["facts"]) == KEYS
    empty = bp.analyze_website("https://acme.com", lambda u: {"text": "<script>x</script>"})
    assert empty["status"] == "unavailable" and empty["facts"] == {}


# ── bounds ─────────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_output_sizes_are_bounded():
    page = ("<title>" + "t" * 5000 + "</title><meta name='description' content='" + "d" * 5000 + "'>"
            + "".join(f"<h2>{i} {'h' * 500}</h2>" for i in range(100)) + "<p>" + "word " * 20000 + "</p>")
    f = bp.extract_website_facts(page)
    assert len(f["title"]) <= bp.MAX_TITLE and len(f["description"]) <= bp.MAX_DESCRIPTION
    assert len(f["headings"]) == bp.MAX_HEADINGS and all(len(h) <= bp.MAX_HEADING for h in f["headings"])
    assert len(f["text_excerpt"]) <= bp.MAX_EXCERPT


def test_input_beyond_the_cap_is_never_read():
    filler = "<p>x</p>" * (bp.MAX_HTML_CHARS // 8 + 10)                   # more than MAX_HTML_CHARS characters
    f = bp.extract_website_facts("<title>kept</title>" + filler + "<h1>past the cap</h1>")
    assert f["title"] == "kept" and f["headings"] == []
    near = bp.extract_website_facts("<h1>early</h1>" + filler[: bp.MAX_HTML_CHARS // 2])
    assert near["headings"] == ["early"]


def test_a_huge_input_is_cut_before_parsing(monkeypatch):
    fed = []
    from html.parser import HTMLParser
    real = HTMLParser.feed
    monkeypatch.setattr(HTMLParser, "feed", lambda self, data: (fed.append(len(data)), real(self, data))[1])
    bp.extract_website_facts("<p>x</p>" * 2_000_000)                       # 16 MB of markup
    assert sum(fed) <= bp.MAX_HTML_CHARS and max(fed) <= bp.PARSE_CHUNK


# ── malformed markup (deterministic; no timing) ──────────────────────────────────────────────────────────────────────────
def test_unclosed_headings_keep_what_was_read_and_a_new_heading_ends_the_old_one():
    assert bp.extract_website_facts("<h1>first<h2>second</h2>")["headings"] == ["first", "second"]
    assert bp.extract_website_facts("<h1>never closed")["headings"] == ["never closed"]
    assert bp.extract_website_facts("<h1>" * 50 + "<h2>real</h2>")["headings"] == ["real"]


def test_an_unclosed_title_is_not_used_and_a_closed_one_is():
    assert bp.extract_website_facts("<title>never closed <p>text")["title"] == ""
    assert bp.extract_website_facts("<title>a</title><title>b</title>")["title"] == "a"
    assert bp.extract_website_facts("<title/><p>x</p>")["title"] == ""


def test_unterminated_comment_and_cdata_do_not_break_the_earlier_content():
    for tail in ("<!-- never closed <h1>x</h1>", "<![CDATA[ never closed <h1>x</h1>", "<!", "<![", "</", "<?php", "<a href='", '<a b="c'):
        f = bp.extract_website_facts("<title>T</title><h1>before</h1>" + tail)
        assert f["title"] == "T" and f["headings"][0] == "before", tail
        assert set(f) == KEYS


def test_a_parser_failure_returns_what_was_read_instead_of_raising(monkeypatch):
    from html.parser import HTMLParser
    calls = {"n": 0}
    real = HTMLParser.feed

    def flaky(self, data):
        calls["n"] += 1
        if calls["n"] == 2:
            raise AssertionError("html.parser bug")
        return real(self, data)
    monkeypatch.setattr(HTMLParser, "feed", flaky)
    page = "<title>T</title><h1>first</h1>" + "<p>x</p>" * 6000                # more than one chunk
    f = bp.extract_website_facts(page)
    assert f["title"] == "T" and f["headings"] == ["first"] and calls["n"] == 2


def test_the_time_budget_stops_parsing_and_returns_partial_facts():
    page = "<title>T</title>" + "<p>x</p>" * 20000 + "<h1>late</h1>"
    ticks = iter([0.0, 0.1])                                                # deadline = 0 + budget; first chunk is read at 0.1, then the budget is gone
    f = bp.extract_website_facts(page, _clock=lambda: next(ticks, 10 ** 6))
    assert f["title"] == "T" and f["headings"] == [] and set(f) == KEYS
    ticks = iter([0.0])                                                     # the budget is gone before the first chunk
    f0 = bp.extract_website_facts(page, _clock=lambda: next(ticks, 10 ** 6))
    assert f0 == {"title": "", "description": "", "headings": [], "text_excerpt": ""}


def test_deep_nesting_is_read_without_recursion():
    depth = 20_000
    f = bp.extract_website_facts("<div>" * depth + "<h1>deep</h1>" + "</div>" * depth)
    assert f["headings"] == ["deep"]
    g = bp.extract_website_facts("<b>" * 100_000 + "<h1>too deep to reach</h1>")      # past the cap: not read, and nothing fails
    assert set(g) == KEYS and g["headings"] == []


# ── hostile inputs: run in a subprocess with a hard timeout, so a quadratic regression FAILS instead of hanging ───────────
_HOSTILE = r'''
import json, sys, time
sys.path.insert(0, sys.argv[1])
import business_profile as bp
N = bp.MAX_HTML_CHARS
cases = {
    "h1 x unclosed": "<h1>" * (N // 4),
    "h2 x unclosed": "<h2>" * (N // 4),
    "title x unclosed": "<title>" * (N // 7),
    "script x unclosed": "<script>" * (N // 8),
    "style x unclosed": "<style>" * (N // 7),
    "noscript x unclosed": "<noscript>" * (N // 10),
    "comment unterminated": "<!--" + "x" * N,
    "comment dashes": "<!--" + "--!" * (N // 3),
    "cdata unterminated": "<![CDATA[" + "]" * N,
    "tag never closed": "<a" + " " * N,
    "attribute never closed": '<a b="' + "x" * N,
    "many attributes": "<a " + "b=1 " * (N // 4),
    "angle brackets": "<" * N,
    "ampersands": "&" + "a" * N,
    "charrefs": "&#" * (N // 2),
    "nested divs": "<div>" * (N // 5),
    "nested inline": "<b><i>" * (N // 6),
    "close tags only": "</div>" * (N // 6),
    "script near-misses": "<script>" + "</scr" * (N // 5),
    "mixed": "<h1><title><script><!--<![CDATA[<a b='" * (N // 38),
    "huge 5MB page": "<p>word</p>" * 450_000,
}
out = {}
for name, html in cases.items():
    t = time.perf_counter()
    f = bp.extract_website_facts(html)
    out[name] = {"seconds": time.perf_counter() - t, "keys": sorted(f), "headings": len(f["headings"]), "excerpt": len(f["text_excerpt"]),
                 "title": len(f["title"]), "description": len(f["description"])}
print(json.dumps(out))
'''


def test_hostile_pages_finish_quickly_and_stay_bounded():
    try:
        done = subprocess.run([sys.executable, "-I", "-c", _HOSTILE, str(ROOT)], capture_output=True, text=True, timeout=120)
    except subprocess.TimeoutExpired:                                        # the old regex parser needed minutes for ONE of these
        pytest.fail("extract_website_facts did not finish the hostile inputs within 120 s: a quadratic parser has been reintroduced")
    assert done.returncode == 0, done.stderr[-2000:]
    results = json.loads(done.stdout.strip().splitlines()[-1])
    assert len(results) >= 20
    for name, r in results.items():
        assert r["keys"] == sorted(KEYS), name
        assert r["headings"] <= bp.MAX_HEADINGS and r["excerpt"] <= bp.MAX_EXCERPT, name
        assert r["title"] <= bp.MAX_TITLE and r["description"] <= bp.MAX_DESCRIPTION, name
        assert r["seconds"] < 10, f"{name} took {r['seconds']:.1f}s"          # ~0.3 s worst case on 3.11-3.13; the cap is generous on purpose


def test_analyze_website_survives_a_hostile_page_end_to_end():
    start = time.perf_counter()
    out = bp.analyze_website("https://evil.example", lambda u: {"text": "<h1>" * 60_000 + "<title>" * 60_000})
    assert out["status"] in ("analyzed", "unavailable") and "facts" in out
    assert time.perf_counter() - start < 30                                  # (the old code needed minutes here; the real guard is the subprocess test)
