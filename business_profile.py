"""
business_profile.py — the user's business profile: validation, a structured representation, deterministic website understanding and an
owner-scoped store (pure except for the store, which takes an injected collection).

Facts the USER supplied are kept apart from anything DERIVED:
  profile["user"]      exactly what the user typed (trimmed, length-limited), never rewritten
  profile["website"]   {"url", "status", "facts"}: facts read from the public page ("analyzed" only when a page was really retrieved)
  profile["derived"]   deterministic search terms computed from the user's own words (no model call); labelled as derived
No model is called here: website understanding is a bounded, deterministic reading of the page (title, description, headings, visible text).
If the page cannot be retrieved, the status says so and nothing is invented.
"""
import re
from datetime import datetime, timezone
from html import unescape

MAX_TEXT = 2000
MAX_LIST_ITEMS = 12
MAX_ITEM = 80
GEO_SCOPES = ("worldwide", "country", "region", "city")
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_WS = re.compile(r"\s+")
_STOP = frozenset("""a an the and or of for to in on at by with from our we us you your they their it its is are was were be been i my me
that this these those as it's who whom which what when where why how not no yes can will would should could do does did have has had
sell sells selling provide provides providing offer offers offering help helps helping""".split())
_SPLIT = re.compile(r"[,\n;]+")


def _clean(value, limit=MAX_TEXT) -> str:
    return _WS.sub(" ", _CONTROL.sub(" ", unescape(str(value or "")))).strip()[:limit]


def _items(value, limit=MAX_LIST_ITEMS, item_limit=MAX_ITEM) -> list:
    raw = value if isinstance(value, (list, tuple)) else _SPLIT.split(str(value or ""))
    out, seen = [], set()
    for x in raw:
        t = _clean(x, item_limit)
        if t and t.lower() not in seen:
            seen.add(t.lower())
            out.append(t)
        if len(out) >= limit:
            break
    return out


def normalize_website_url(raw):
    """http(s) URL string or None. Adds https:// to a bare domain. Does NOT contact the site (see safe_fetch)."""
    t = _clean(raw, 300)
    if not t:
        return None
    if not re.match(r"^[a-z][a-z0-9+.-]*://", t, re.I):
        t = "https://" + t
    m = re.match(r"^(https?)://([^/\s?#@]+)([^\s]*)$", t, re.I)
    return t if m and "." in m.group(2) else None


def validate(raw: dict):
    """(user_fields, errors). `errors` maps field -> message. Required: what the business sells (>= 10 characters). The name is required
    unless a website is given (it can then be confirmed from the site)."""
    raw = raw if isinstance(raw, dict) else {}
    errors = {}
    user = {
        "business_name": _clean(raw.get("business_name"), 120),
        "sells": _clean(raw.get("sells")),
        "ideal_customers": _clean(raw.get("ideal_customers")),
        "problems_solved": _clean(raw.get("problems_solved")),
        "competitors": _items(raw.get("competitors")),
        "product_terms": _items(raw.get("product_terms")),
        "exclusions": _items(raw.get("exclusions")),
        "notes": _clean(raw.get("notes")),
    }
    scope = _clean(raw.get("geo_scope"), 20).lower() or "worldwide"
    places = _items(raw.get("geo_places"), limit=8)
    if scope not in GEO_SCOPES:
        errors["geo_scope"] = "Choose worldwide, country, region or city."
        scope = "worldwide"
    if scope != "worldwide" and not places:
        errors["geo_places"] = "Tell us which place you serve, or choose worldwide."
    user["geography"] = {"scope": scope, "places": places if scope != "worldwide" else []}
    website = None
    if _clean(raw.get("website"), 300):
        website = normalize_website_url(raw.get("website"))
        if website is None:
            errors["website"] = "Enter a valid website address, or leave it empty."
    user["website"] = website
    if len(user["sells"]) < 10:
        errors["sells"] = "Describe what your business sells in a sentence."
    if not user["business_name"] and not website:
        errors["business_name"] = "Enter your business name."
    return user, errors


def derive_terms(user: dict) -> dict:
    """Deterministic search terms from the user's OWN words (no model). Labelled `derived`; never shown as something the user wrote."""
    def words(text):
        return [w for w in re.findall(r"[a-z][a-z0-9+&'-]{2,}", str(text or "").lower()) if w not in _STOP]

    def top(texts, n):
        counts = {}
        for t in texts:
            for w in words(t):
                counts[w] = counts.get(w, 0) + 1
        return [w for w, _ in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))][:n]

    offering = top([user.get("sells"), " ".join(user.get("product_terms") or [])], 10)
    audience = top([user.get("ideal_customers")], 8)
    problems = top([user.get("problems_solved")], 10)
    return {"offering_terms": offering, "audience_terms": audience, "problem_terms": problems,
            "competitor_terms": [c.lower() for c in user.get("competitors") or []],
            "exclusion_terms": [e.lower() for e in user.get("exclusions") or []], "source": "derived from the user's own text; no model used"}


# ── website understanding (deterministic) ─────────────────────────────────────────────────────────────────────────────────
# The page is attacker-controlled (the user supplies the URL), so it is read with html.parser.HTMLParser, never with lazy regexes: regexes of the
# form `<h1>(.*?)</h1>` are QUADRATIC on repeated unclosed tags, and `re` holds the GIL, so one hostile page used to freeze the whole worker.
# Every bound below is applied BEFORE or WHILE parsing, so the cost is linear in a capped input.
MAX_HTML_CHARS = 300_000          # the input is cut here before it is parsed
PARSE_CHUNK = 16_384              # fed in chunks so a wall-clock budget can be checked between them
PARSE_BUDGET_SECONDS = 2.0        # when exceeded, what has been read so far is used (never an exception)
MAX_TITLE, MAX_DESCRIPTION, MAX_HEADING, MAX_HEADINGS, MAX_EXCERPT = 160, 300, 140, 12, 1500
_MAX_RAW_SMALL = 2_000            # raw characters kept while reading ONE title or heading
_MAX_RAW_EXCERPT = 12_000         # raw characters kept for the text excerpt (the excerpt itself is cut to MAX_EXCERPT after decoding)
_SKIP_TAGS = frozenset({"script", "style", "noscript"})
_HEADING_TAGS = frozenset({"h1", "h2"})


class _Collector:
    """A bounded text buffer. Whitespace is collapsed as it is added (so indentation cannot use up the bound), tags act as a single space, and
    nothing is kept once `limit` raw characters are held. All operations are O(length of what is added)."""

    def __init__(self, limit: int):
        self.limit, self.parts, self.size, self._space = limit, [], 0, True

    def add(self, raw: str):
        if self.size >= self.limit:
            return
        t = _WS.sub(" ", raw[:self.limit])
        if self._space:
            t = t.lstrip(" ")
        if t:
            self.parts.append(t)
            self.size += len(t)
            self._space = t.endswith(" ")

    def sep(self):
        if not self._space and self.size < self.limit:
            self.parts.append(" ")
            self.size += 1
            self._space = True

    def text(self, limit: int) -> str:
        return _clean("".join(self.parts), limit)


def _facts_parser_class():
    from html.parser import HTMLParser

    class _FactsParser(HTMLParser):
        """Collects the title, the meta description, h1/h2 headings and a bounded text excerpt. Never recurses (nesting is not tracked beyond a
        counter), never keeps more than the bounds above. Entities are kept as written (convert_charrefs=False) and decoded once by `_clean`,
        and a tag counts as one space, exactly like the regex version it replaces."""

        def __init__(self):
            super().__init__(convert_charrefs=False)
            self.title, self.description, self.headings = "", None, []
            self._skip = 0                                  # >0 while inside script / style / noscript
            self._excerpt = _Collector(_MAX_RAW_EXCERPT)
            self._title, self._title_done = None, False     # a _Collector while a <title> is open
            self._heading_tag, self._heading = None, None

        # -- text --
        def _text(self, raw: str):
            if self._skip:
                return
            self._excerpt.add(raw)
            if self._title is not None:
                self._title.add(raw)
            if self._heading is not None:
                self._heading.add(raw)

        def handle_data(self, data):
            self._text(data)

        def handle_entityref(self, name):
            self._text(f"&{name};")

        def handle_charref(self, name):
            self._text(f"&#{name};")

        def _boundary(self):
            self._excerpt.sep()
            if self._title is not None:
                self._title.sep()
            if self._heading is not None:
                self._heading.sep()

        # -- structure --
        def _finish_heading(self):
            if self._heading is None:
                return
            h = self._heading.text(MAX_HEADING)
            self._heading_tag, self._heading = None, None
            if h and h not in self.headings and len(self.headings) < MAX_HEADINGS:
                self.headings.append(h)

        def handle_starttag(self, tag, attrs):
            self._boundary()
            if tag in _SKIP_TAGS:
                self._skip += 1
                return
            if self._skip:
                return
            if tag == "meta":
                if self.description is None:
                    d = {k.lower(): (v or "") for k, v in attrs}
                    if d.get("name", "").strip().lower() == "description" and "content" in d:
                        self.description = _clean(d["content"], MAX_DESCRIPTION)
            elif tag == "title":
                if not self._title_done and self._title is None:
                    self._title = _Collector(_MAX_RAW_SMALL)
            elif tag in _HEADING_TAGS:
                self._finish_heading()                      # a new h1/h2 ends an unclosed one (as a browser does)
                self._heading_tag, self._heading = tag, _Collector(_MAX_RAW_SMALL)

        def handle_startendtag(self, tag, attrs):
            if tag in _SKIP_TAGS:
                self._boundary()
                return                                      # "<script/>" has no content to skip
            self.handle_starttag(tag, attrs)
            if tag in _HEADING_TAGS:
                self._finish_heading()
            elif tag == "title":
                self._title = None

        def handle_endtag(self, tag):
            self._boundary()
            if tag in _SKIP_TAGS:
                self._skip = max(0, self._skip - 1)
                return
            if self._skip:
                return
            if tag == "title" and self._title is not None:
                self.title = self._title.text(MAX_TITLE)
                self._title, self._title_done = None, True
            elif tag == self._heading_tag:
                self._finish_heading()

        def finish(self):
            """End of input: an unclosed heading keeps what was read; an unclosed <title> is NOT used (a title needs its closing tag, as before)."""
            self._finish_heading()

        @property
        def excerpt(self):
            return self._excerpt.text(MAX_EXCERPT)

    return _FactsParser


def extract_website_facts(html: str, _clock=None) -> dict:
    """Facts that are literally on the page: title, meta description, h1/h2 headings and a text excerpt. Nothing is inferred. Linear in a
    capped input (MAX_HTML_CHARS), with a wall-clock budget; malformed, unclosed, nested or hostile markup returns what was readable and
    never raises. `_clock` is a test hook (a monotonic-seconds callable)."""
    import time
    clock = _clock or time.monotonic
    html = html if isinstance(html, str) else str(html or "")
    html = html[:MAX_HTML_CHARS]
    parser = _facts_parser_class()()
    deadline = clock() + PARSE_BUDGET_SECONDS
    try:
        for i in range(0, len(html), PARSE_CHUNK):
            if clock() > deadline:
                break
            parser.feed(html[i:i + PARSE_CHUNK])
        else:
            parser.close()
    except Exception:                          # an HTMLParser bug on some Python patch levels: use what was read so far
        pass
    try:
        parser.finish()
    except Exception:
        pass
    return {"title": parser.title, "description": parser.description or "", "headings": parser.headings, "text_excerpt": parser.excerpt}


def analyze_website(url: str, fetch=None) -> dict:
    """{"url", "status": "analyzed" | "unavailable" | "unsafe", "facts", "message"}. `fetch(url)` must return {"text": html} or raise;
    default: safe_fetch.fetch_public_page. A failure is reported, never guessed around."""
    import safe_fetch
    fetch = fetch or safe_fetch.fetch_public_page
    out = {"url": url, "status": "unavailable", "facts": {}, "message": "", "checked_at": datetime.now(timezone.utc).isoformat()}
    try:
        page = fetch(url)
        facts = extract_website_facts(page.get("text"))
        if not (facts["title"] or facts["description"] or facts["headings"] or facts["text_excerpt"]):
            out["message"] = "The page had no readable text. Please describe your business below."
            return out
        out.update(status="analyzed", facts=facts, message="We read your public website. Check the details below.")
    except safe_fetch.UnsafeUrl as exc:
        out.update(status="unsafe", message=str(exc))
    except Exception as exc:
        out["message"] = (str(exc) if isinstance(exc, safe_fetch.FetchFailed) else "The website could not be read.") + " Please describe your business below."
    return out


def build(user: dict, website: dict = None) -> dict:
    return {"user": user, "website": website or {"url": user.get("website"), "status": "not_provided" if not user.get("website") else "not_analyzed", "facts": {}},
            "derived": derive_terms(user), "version": 1}


# ── persistence: owner-scoped, one profile per signed-in owner ────────────────────────────────────────────────────────────
class ProfileStore:
    """`collection` offers find_one(filter) and update_one(filter, {"$set": ...}, upsert=True) (a pymongo Collection, or a test double).
    Every call filters on `owner_key`; there is no call that reads another owner's profile."""

    def __init__(self, collection):
        self.c = collection

    @staticmethod
    def _owner(owner_key):
        if not isinstance(owner_key, str) or "@" not in owner_key:
            raise PermissionError("A signed-in account is required.")
        return owner_key

    def get(self, owner_key):
        doc = self.c.find_one({"owner_key": self._owner(owner_key)})
        if not doc:
            return None
        doc = dict(doc)
        doc.pop("_id", None)
        return doc

    def save(self, owner_key, profile: dict):
        owner = self._owner(owner_key)
        now = datetime.now(timezone.utc).isoformat()
        existing = self.c.find_one({"owner_key": owner})
        doc = dict(profile, owner_key=owner, updated_at=now, created_at=(existing or {}).get("created_at") or now)
        self.c.update_one({"owner_key": owner}, {"$set": doc}, upsert=True)
        return doc
