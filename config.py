"""
FLINTEL — CONFIGURATION
============================================================================ 
Single place for every constant that used to live directly inside 
index.py's own config block. flintel.py, google.py, and website_
intelligence.py stay fully self-contained exactly as they already are — 
each owns its own small config block, per their own module docstrings — 
so none of THEIR constants live here; this file is index.py's config  
only. 

CONSTRAINT: import-safe with zero side effects other than reading env 
vars — no Mongo connection, no HTTP call, nothing that can fail or block
at import time. Exactly the same spirit as the top of index.py's own
former config block.

(MODEL) LLM_MODEL / LLM_REASONING_EFFORT / LLM_REASONING_HEADROOM /
LLM_VERBOSITY / OPENAI_RESPONSES_URL configure the LLM this product
calls out to (GPT-5 mini, via OpenAI Responses API — see logics.py for
the actual call). ANTHROPIC_API_KEY / CLAUDE_MODEL / CLAUDE_API_URL /
CLAUDE_API_VERSION are kept as deprecated/unused constants for
backward-compatibility with existing .env files.

(TIMEOUT-SIMPLIFICATION CHANGE) No "loose match" / "near match
confidence" / threshold constant lives here — that entire mechanism is
being removed outright, not reconfigured, so no config value is needed
for it.

(NAMESPACE-HYGIENE FIX) index.py does `from config import *`. Without an
explicit `__all__`, Python's wildcard import exports every top-level name
that doesn't start with an underscore — including the `os` module itself,
imported below purely so this file can read env vars. That leaked `os`
name was harmless in practice (index.py never referenced a bare `os.`
anywhere), but it was still an accident waiting to happen: any future
top-level import added here (e.g. `import re`) would silently leak into
index.py's namespace too. `__all__` below makes the exported surface
explicit and limits it to the actual config constants — nothing else
changes; every existing name index.py already relies on is still here,
unchanged.

(EMBEDDING CONFIG) EMBEDDING_PROVIDER / EMBEDDING_MODEL / OPENAI_API_KEY /
EMBEDDING_TIMEOUT / EMBEDDING_MAX_CHARS mirror the embedding config already
used by the background-service files (index.py and both flintel.py's own
embedding config block) name-for-name and default-for-default, so both
sides of the system embed with the same model/settings. SIGNAL_EMBEDDING_
CANDIDATE_POOL, SIGNAL_EMBEDDING_RECENCY_POOL, SIGNAL_EMBEDDING_SIMILARITY_
THRESHOLD, and SIGNAL_EMBEDDING_MAX_SCAN are web-service-only constants for
the retrieval/scoring step.

CANDIDATE_POOL and RECENCY_POOL now default to 0 (unlimited mode):
  0 or negative  → unlimited: skip lexical Tier 1, open cursor with no
                   .limit(), score in batched numpy (2000 docs/batch).
  positive N     → legacy hybrid mode (Tier 1 lexical up to N docs +
                   Tier 2 recency up to RECENCY_POOL). Rollback: set
                   both to 500 in .env.
SIGNAL_EMBEDDING_MAX_SCAN (default 0 = no cap): optional hard upper
limit on docs scanned in unlimited mode; a warning is logged if hit.

(MONGODB4 NOTE) MONGODB4 is a second signals-only read mirror, same
role as MONGODB2 (flintel_signals only). MONGODB3 stays the tertiary
connection for every OTHER collection — jobs, users, chats, etc. —
untouched by this addition.
"""

import os
import logging as _logging   # (SEARCH CREDITS) config-error logging; private name, not exported

__all__ = [
    # Strict intent mode + incremental rescan (accuracy over quantity)
    "STRICT_INTENT_MODE",
    "STRICT_WAIT_SECONDS",
    "STRICT_SUMMARY_MIN_OVERLAP",
    "STRICT_TITLE_MATCH_MIN_JACCARD",
    "INCREMENTAL_RESCAN_ENABLED",
    "INCREMENTAL_WATERMARK_FIELD",
    "INCREMENTAL_OVERLAP_SECONDS",
    "INCREMENTAL_FULL_SCAN_EVERY_N_POLLS",
    # Scan resilience (scan deadline, non-blocking stream, single-flight,
    # streaming score, Mongo timeouts)
    "SCAN_DEADLINE_SECONDS",
    "NONBLOCKING_STREAM_ENABLED",
    "SINGLE_FLIGHT_SCAN_ENABLED",
    "SINGLE_FLIGHT_STALE_SECONDS",
    "SCAN_DISCONNECT_GRACE_SECONDS",
    "SCAN_RESULT_TTL_SECONDS",
    "STREAMING_SCORE_ENABLED",
    "MONGO_SERVER_SELECTION_TIMEOUT_MS",
    "MONGO_CONNECT_TIMEOUT_MS",
    "MONGO_SOCKET_TIMEOUT_MS",
    "MONGO_FIND_MAX_TIME_MS",
    # MySQL read (signals written by the background services into MySQL)
    "MYSQL_READ_ENABLED",
    "MYSQL_HOST",
    "MYSQL_PORT",
    "MYSQL_USER",
    "MYSQL_PASSWORD",
    "MYSQL_SSL",
    "MYSQL_SSL_CA",
    "MYSQL_CONNECT_TIMEOUT",
    "MYSQL_READ_TIMEOUT",
    "MYSQL_READ_DATABASES",
    # Intent Bridge config (prototype ↔ production)
    "INTENT_BRIDGE_ENABLED",
    "INTENT_CANDIDATE_MULTIPLIER",
    "INTENT_CANDIDATE_MIN",
    "INTENT_CANDIDATE_MAX",
    "INTENT_SHORTCIRCUIT_HEAD",
    "INTENT_SHORTCIRCUIT_MIN_PASSING",
    "INTENT_SHORTCIRCUIT_MIN_CONFIDENCE",
    "INTENT_CLASSIFY_PARALLEL_BATCHES",
    "INTENT_BRIDGE_TIMEOUT_SECONDS",
    "INTENT_CACHE_ENABLED",
    "INTENT_CACHE_TTL_DAYS",
    "INTENT_CACHE_COLLECTION",
    # Keyword / matching limits
    "MAX_KEYWORDS",
    "CLAUDE_MAX_KEYWORDS",
    "SEARCH_WEBSITE_KEYWORDS",
    "MAX_MATCHED_RESULTS",
    "MAX_POSTS_PER_PLATFORM",
    "MAX_TIME_WINDOW_DAYS",
    "RECENT_DEFAULT_WINDOW_DAYS",
    "RECENCY_RANK_WEIGHT",
    "RECENCY_HALF_LIFE_DAYS",
    "OPTION_A_ENABLED",
    # Evidence-count limits
    "MAX_ANALYSIS_EVIDENCE",
    "MIN_ANALYSIS_EVIDENCE",
    "MAX_CHAT_EVIDENCE_POSTS",
    # Topic evidence cache
    "TOPIC_CACHE_MAX_EVIDENCE",
    "TOPIC_CACHE_MIN_TOPUP",
    "TOPIC_CACHE_TTL_DAYS",
    # Auth / session
    "SESSION_SECRET_KEY",
    "GOOGLE_CLIENT_ID",
    "GOOGLE_CLIENT_SECRET",
    # Claude analysis layer config (v4)
    "CLAUDE_MAX_TOKENS",
    "CLAUDE_MAP_MAX_TOKENS",
    "CLAUDE_MAP_CONCURRENCY",
    "CLAUDE_POSTS_PER_CHUNK",
    "CLAUDE_TIMEOUT_SECONDS",
    "CLAUDE_NOTES_PER_CHUNK",
    # Router + chat-summary config (v5)
    "CLAUDE_ROUTER_MAX_TOKENS",
    "CHAT_SUMMARY_MAX_TURNS",
    "CHAT_SUMMARY_TURN_CHAR_LIMIT",
    # Response-timeout config (v6)
    "RESPONSE_TIMEOUT",
    # Busy-lock config
    "BUSY_FLAG_TIMEOUT_SECONDS",
    "MAX_CONCURRENT_SEARCHES_PER_OWNER",
    "DEGRADED_MAX_CONCURRENT_SEARCHES",
    # Search credits (search_credits.py)
    "FREE_MONTHLY_CREDITS_DEFAULT",
    "FREE_MONTHLY_CREDITS_EFFECTIVE",
    "CREDIT_COST_RANGES",
    "CREDIT_MAX_COST",
    "CREDIT_FALLBACK_COST",
    "PLAN_CREDITS_STANDARD",
    "PLAN_CREDITS_BUSINESS",
    "CREDIT_ENFORCEMENT_DISABLED",
    "TURN_FINISH_ENABLED",
    "TURN_FINISH_DRY_RUN",
    "TURN_FINISH_BACKFILL_ENABLED",
    "TURN_FINISH_BACKFILL_MAX_CHATS",
    "TURN_FINISH_BACKFILL_MAX_TURNS",
    "TURN_FINISH_BACKFILL_MAX_AGE_DAYS",
    "TURN_FINISH_ONDEMAND_MAX_AGE_HOURS",
    "TURN_FINISH_ONDEMAND_MAX_TURNS",
    "TURN_FINISH_MAX_PASSES_PER_HOUR",
    "TURN_FINISH_ATTEMPTS_WARN",
    "TURN_FINISH_MAX_AGE_DAYS",
    "TURN_FINISH_SUMMARY_SECONDS",
    "RESERVATION_STALE_SECONDS",
    "ENQUEUE_TIMEOUT_SECONDS",
    "JOB_ATTRIBUTION_CAP",
    "CAS_MAX_TRIES",
    "JOB_ATTRIBUTION_MODE",
    # Simulated-stream config
    "STREAM_CHUNK_CHARS",
    "STREAM_CHUNK_DELAY_SECONDS",
    # Clarify-self-resolve config
    "CLAUDE_TOPIC_RESOLVER_MAX_TOKENS",
    # Website-URL keyword extraction config
    "MAX_WEBSITE_KEYWORDS",
    "WEBSITE_FETCH_TIMEOUT_SECONDS",
    "WEBSITE_FETCH_MAX_CHARS",
    "CLAUDE_WEBSITE_KEYWORD_MAX_TOKENS",
    # Website Intelligence — multi-page discovery + evidence caching
    "MAX_WEBSITE_PAGES",
    "WEBSITE_DISCOVERY_PATH_HINTS",
    "WEBSITE_EVIDENCE_CACHE_TTL_DAYS",
    "WEBSITE_EVIDENCE_MAX_TOKENS",
    "WEBSITE_INSIGHT_MAX_TOKENS",
    # URL + prompt merge (BEHAVIOR 2)
    "URL_PROMPT_MERGE_ENABLED",
    "URL_PROMPT_MAX_KEYWORDS",
    "URL_PROMPT_MAX_PHRASES",
    "URL_MERGED_MAX_PHRASES",
    # Model config (ANTHROPIC — deprecated/unused; kept for .env compatibility)
    "ANTHROPIC_API_KEY",
    "CLAUDE_MODEL",
    "CLAUDE_API_URL",
    "CLAUDE_API_VERSION",
    # Model config (OpenAI Responses API — active LLM backend)
    "LLM_MODEL",
    "LLM_REASONING_EFFORT",
    "LLM_REASONING_HEADROOM",
    "LLM_VERBOSITY",
    "OPENAI_RESPONSES_URL",
    # Live Reddit web-search links (separate, unverified; OFF unless enabled AND both daily caps are positive)
    "REDDIT_LIVE_LINKS_ENABLED",
    "REDDIT_LIVE_DAILY_CAP_GLOBAL",
    "REDDIT_LIVE_DAILY_CAP_PER_OWNER",
    "REDDIT_LIVE_OWNER_MIN_INTERVAL_SECONDS",
    "REDDIT_LIVE_MAX_INFLIGHT",
    "REDDIT_LIVE_TIMEOUT_SECONDS",
    "REDDIT_LIVE_MAX_OUTPUT_TOKENS",
    "REDDIT_LIVE_MAX_LINKS",
    "REDDIT_LIVE_ELIGIBLE_WINDOW_SECONDS",
    "REDDIT_LIVE_MODEL",
    # Signal report (class per retrieved post, exact quotes, coverage) added to answers; OFF by default, fail-safe
    "SIGNAL_REPORT_ENABLED",
    "ZERO_RESULT_MYSQL_PROBE_ENABLED",
    # Deployment identity + the trending-keywords background scheduler switch (paid LLM + Google calls)
    "FLINTEL_ENV",
    "TRENDING_KEYWORDS_ENABLED",
    "SESSION_COOKIE_SECURE",
    "ROOT_LANDING_ENABLED",
    "TRUSTED_HOSTS",
    "ORIGIN_CHECK_ENABLED",
    "LOGIN_RATE_LIMIT_ENABLED",
    "TRUSTED_PROXY_HOPS",
    "LOGIN_RATE_WINDOW_SECONDS",
    "LOGIN_MAX_FAILURES_PER_ACCOUNT_IP",
    "LOGIN_MAX_FAILURES_PER_IP",
    # Hacker News as a selectable, live-fetched platform (OFF by default)
    "HACKERNEWS_ENABLED",
    "HN_FETCH_TIMEOUT_SECONDS",
    "HN_MAX_PAGES_PER_KEYWORD",
    "HN_HITS_PER_PAGE",
    # Active-lead-intent workflow (historical recent window + live Reddit candidates; OFF by default)
    "ACTIVE_INTENT_ENABLED",
    "ACTIVE_INTENT_WINDOW_MINUTES",
    "ACTIVE_INTENT_LIVE_WAIT_SECONDS",
    "ACTIVE_INTENT_CLASSIFIER_DAILY_CAP_GLOBAL",
    "ACTIVE_INTENT_CLASSIFIER_DAILY_CAP_PER_OWNER",
    "ACTIVE_INTENT_CLASSIFIER_TIMEOUT_SECONDS",
    # Embedding config (mirrors background-service embedding config)
    "EMBEDDING_PROVIDER",
    "EMBEDDING_MODEL",
    "OPENAI_API_KEY",
    "EMBEDDING_TIMEOUT",
    "EMBEDDING_MAX_CHARS",
    # Signal-matching embedding config (web-service only)
    "ROUTER_MAX_MATCH_PHRASES",
    "SIGNAL_EMBEDDING_CANDIDATE_POOL",
    "SIGNAL_EMBEDDING_RECENCY_POOL",
    "SIGNAL_EMBEDDING_SIMILARITY_THRESHOLD",
    "SIGNAL_EMBEDDING_MAX_SCAN",
    "SIGNAL_EMBEDDING_FETCH_BATCH",
    "SIGNAL_EMBEDDING_MONGO_SCORE_BATCH",
    "SIGNAL_EMBEDDING_MYSQL_SCORE_BATCH",
    "SIGNAL_EMBEDDING_MYSQL_SCORE_BATCH_MIN",
    # Secondary MongoDB (signals mirror)
    "MONGODB2",
    # Tertiary MongoDB (everything except flintel_signals)
    "MONGODB3",
    # Quaternary MongoDB (signals mirror)
    "MONGODB4",
    # Lazy embedding backfill config
    "LAZY_EMBED_ENABLED",
    "LAZY_EMBED_MAX_DOCS_PER_QUERY",
    "LAZY_EMBED_BATCH_SIZE",
    "LAZY_EMBED_MIN_TEXT_CHARS",
    # SEO basics (public site URL, Search Console tag)
    "SITE_URL",
    "GOOGLE_SITE_VERIFICATION",
]

# ── Keyword / matching limits ────────────────────────────────────────────
MAX_KEYWORDS = int(os.getenv("MAX_KEYWORDS", "20"))
CLAUDE_MAX_KEYWORDS = int(os.getenv("CLAUDE_MAX_KEYWORDS", "10"))
# Max keywords the 12-hourly trending-keywords cycle (scheduler.py) writes into
# its ONE combined flintel_search_jobs job per cycle (topic_key
# "auto_trending:<cycle time, YYYYMMDDTHHMMSSZ>", all keywords in a single
# `keywords` list; each cycle creates a new job). Independent of
# MAX_KEYWORDS / CLAUDE_MAX_KEYWORDS (user-search limits) — never derived from
# them. 0, negative or not a number = that job is not written (kill-switch);
# the cycle's Google search is unaffected either way.
try:
    SEARCH_WEBSITE_KEYWORDS = int(os.getenv("SEARCH_WEBSITE_KEYWORDS", "200"))
except (TypeError, ValueError):
    SEARCH_WEBSITE_KEYWORDS = 0
MAX_MATCHED_RESULTS = int(os.getenv("MAX_MATCHED_RESULTS", "25"))
MAX_POSTS_PER_PLATFORM = int(os.getenv("MAX_POSTS_PER_PLATFORM", "3"))
MAX_TIME_WINDOW_DAYS = int(os.getenv("MAX_TIME_WINDOW_DAYS", "3650"))

# (RECENCY, Phase 2 Step 2) A query that asks for the "latest / most recent / recent / current" posts but names no period is
# searched over this many days (documented default; the user's own period or calendar range always wins). 0 or negative
# turns the default off (such a query is then searched without a window, as before).
try:
    RECENT_DEFAULT_WINDOW_DAYS = int(os.getenv("RECENT_DEFAULT_WINDOW_DAYS", "30"))
except (TypeError, ValueError):
    RECENT_DEFAULT_WINDOW_DAYS = 30
# (RECENCY) Ordering of matched posts BEFORE any cap: score = similarity + RECENCY_RANK_WEIGHT * freshness, where freshness
# decays 1.0 -> 0.5 over RECENCY_HALF_LIFE_DAYS from the post's validated PUBLICATION time (unknown dates get 0, never a
# bonus). Cosine similarity is the primary key: a 0.05 weight lets a recent post overtake an older one of comparable
# similarity (within ~0.05), but not a clearly better match. NOT calibrated against labelled data; 0 restores pure
# similarity ordering.
try:
    RECENCY_RANK_WEIGHT = float(os.getenv("RECENCY_RANK_WEIGHT", "0.05"))
except (TypeError, ValueError):
    RECENCY_RANK_WEIGHT = 0.05
try:
    RECENCY_HALF_LIFE_DAYS = float(os.getenv("RECENCY_HALF_LIFE_DAYS", "30"))
except (TypeError, ValueError):
    RECENCY_HALF_LIFE_DAYS = 30.0

# (PILOT SAFETY, Gate 2) "Option A": a reply that asks to work WITH the posts of the previous answer ("draft outreach notes for
# these") is answered by logics.build_outreach_report(), a model-written plain-text report about named prospects. Its tests
# cannot be collected (tests/test_option_a_outreach.py, imported by all three Option A test files, does not exist) and its text
# bypasses answer_integrity.py, so it is OFF unless explicitly enabled. Off: the router is never offered the previous result, a
# pick of that option gets an honest "not available" reply, and nothing is generated. Read live by routes.py.
OPTION_A_ENABLED = os.getenv("OPTION_A_ENABLED", "false").lower() in ("1", "true", "yes")

# ── Evidence-count limits (EVIDENCE-BUDGET FEATURE — used by logics.py's
#    router/analysis/timeout-fallback layer to decide how many matched+
#    Google posts get retrieved, merged, and handed to the LLM for one
#    answer) ─────────────────────────────────────────────────────────────
# MAX_ANALYSIS_EVIDENCE: absolute safety ceiling on how much evidence the
# router's evidence planner is ever allowed to request for analysis.
# Mirrors flintel.py's own MAX_ANALYSIS_EVIDENCE (kept as a separate,
# independently-configurable constant, same convention as every other
# mirrored constant in this file, e.g. MAX_TIME_WINDOW_DAYS).
MAX_ANALYSIS_EVIDENCE = int(os.getenv("MAX_ANALYSIS_EVIDENCE", "100"))
# MIN_ANALYSIS_EVIDENCE: floor — never retrieve fewer than this many, even
# for the simplest query, so a tiny/malformed planner value can't starve
# the analysis of evidence.
MIN_ANALYSIS_EVIDENCE = int(os.getenv("MIN_ANALYSIS_EVIDENCE", "15"))
# MAX_CHAT_EVIDENCE_POSTS: fixed cap on how many evidence posts are ever
# shown in the final chat response — completely separate from the
# analysis evidence budget above. Referenced by CLAUDE_ANALYSIS_SYSTEM_
# PROMPT's own "post-count limit" instruction instead of a bare literal.
MAX_CHAT_EVIDENCE_POSTS = int(os.getenv("MAX_CHAT_EVIDENCE_POSTS", "7"))

# ── Topic Evidence Cache (per-chat, per-topic post reuse) ────────────────
# When the same topic (chat_id + topic_key) is asked about repeatedly, the
# system reuses previously-cached posts instead of re-querying Mongo and
# re-sending the same posts to Claude — new posts are only fetched when
# evidence_required exceeds what's already cached.

# Absolute ceiling on how many posts get stored per topic in the cache
# collection. Mirrors MAX_ANALYSIS_EVIDENCE but stays a separate,
# independently-configurable constant, same convention as every other
# mirrored constant in this file, so cache and live-fetch limits never
# accidentally collide with each other.
TOPIC_CACHE_MAX_EVIDENCE = int(os.getenv("TOPIC_CACHE_MAX_EVIDENCE", "100"))

# When the user asks for more depth and the new evidence_required exceeds
# the already-cached count, the top-up fetch tries to bring in at least
# this many new posts (the evidence_required - cached_count delta gets
# clamped to this floor) — so a top-up is never a wasteful 1-2 post fetch
# unless that's genuinely all that's needed.
TOPIC_CACHE_MIN_TOPUP = int(os.getenv("TOPIC_CACHE_MIN_TOPUP", "5"))

# How many days a cache entry stays valid — lets old, stale topic-evidence
# caches automatically expire/get ignored when a very old chat is reopened
# (the posts landscape will have changed by then). 0 or negative means
# "never expire" (testing/debug only).
TOPIC_CACHE_TTL_DAYS = int(os.getenv("TOPIC_CACHE_TTL_DAYS", "7"))

# ── Auth / session ────────────────────────────────────────────────────────
# Load .env before reading SESSION_SECRET_KEY so a key defined only in
# .env is visible to the guard below. load_dotenv() is a no-op when the
# var is already set in the real environment, so OS-level env vars win.
from dotenv import load_dotenv as _load_dotenv
_load_dotenv()
SESSION_SECRET_KEY = os.getenv("SESSION_SECRET_KEY", "")
_INSECURE_SESSION_KEY_DEFAULTS = {"", "dev-only-change-me"}
if SESSION_SECRET_KEY in _INSECURE_SESSION_KEY_DEFAULTS:
    import sys
    sys.exit(
        "\n"
        "FATAL: SESSION_SECRET_KEY is not set or is using an insecure default.\n"
        "Every deployed environment (production, staging, and any dev server\n"
        "reachable over a network) must have a strong, randomly generated key.\n"
        "\n"
        "Generate one now:\n"
        "    python -c \"import secrets; print(secrets.token_hex(32))\"\n"
        "\n"
        "Then set it in your environment or .env file:\n"
        "    SESSION_SECRET_KEY=<the value above>\n"
    )
GOOGLE_CLIENT_ID = os.getenv("GOOGLE_CLIENT_ID")
GOOGLE_CLIENT_SECRET = os.getenv("GOOGLE_CLIENT_SECRET")

# ── Claude analysis layer config (v4) ────────────────────────────────────
CLAUDE_MAX_TOKENS       = int(os.getenv("CLAUDE_MAX_TOKENS", "2500"))
CLAUDE_MAP_MAX_TOKENS   = int(os.getenv("CLAUDE_MAP_MAX_TOKENS", "512"))
# Concurrent map-step / notes-condense calls (each is one model request over a batch of posts). They were strictly sequential: 1000 posts at 12 per batch is
# 84 requests one after another. 1 restores that behaviour. Order of results is preserved; a failed batch is retried once and any that still fail are reported.
try:
    CLAUDE_MAP_CONCURRENCY = max(1, min(16, int(os.getenv("CLAUDE_MAP_CONCURRENCY", "4"))))
except ValueError:
    CLAUDE_MAP_CONCURRENCY = 4
CLAUDE_POSTS_PER_CHUNK  = int(os.getenv("CLAUDE_POSTS_PER_CHUNK", "12"))
CLAUDE_TIMEOUT_SECONDS  = float(os.getenv("CLAUDE_TIMEOUT_SECONDS", "60"))
CLAUDE_NOTES_PER_CHUNK  = int(os.getenv("CLAUDE_NOTES_PER_CHUNK", "8"))

# ── Router + chat-summary config (v5) ────────────────────────────────────
CLAUDE_ROUTER_MAX_TOKENS       = int(os.getenv("CLAUDE_ROUTER_MAX_TOKENS", "800"))
CHAT_SUMMARY_MAX_TURNS         = int(os.getenv("CHAT_SUMMARY_MAX_TURNS", "8"))
CHAT_SUMMARY_TURN_CHAR_LIMIT   = int(os.getenv("CHAT_SUMMARY_TURN_CHAR_LIMIT", "400"))

# ── Response-timeout config (v6) ──────────────────────────────────────────
RESPONSE_TIMEOUT = int(os.getenv("RESPONSE_TIMEOUT", "360"))

# ── Busy-lock config ──────────────────────────────────────────────────────
BUSY_FLAG_TIMEOUT_SECONDS = int(os.getenv("BUSY_FLAG_TIMEOUT_SECONDS", "400"))

# ── Search credits (search_credits.py) ───────────────────────────────────
# FREE_MONTHLY_CREDITS: accepted searches per owner per UTC calendar month.
# Unset/empty = 40. A whole number 1..10000 is used as given; anything else
# (0, negative, non-integer, too large) logs an ERROR and enforces 40 —
# an invalid value never turns enforcement off.
FREE_MONTHLY_CREDITS_DEFAULT = 40


def _parse_free_monthly_credits(raw):
    if raw is None or not str(raw).strip():
        return FREE_MONTHLY_CREDITS_DEFAULT
    text = str(raw).strip()
    if text.isdigit() and 1 <= int(text) <= 10000:
        return int(text)
    _logging.getLogger("flintel.config").error(
        f"FREE_MONTHLY_CREDITS={text!r} is invalid (must be a whole number 1-10000); "
        f"enforcing the default of {FREE_MONTHLY_CREDITS_DEFAULT}.")
    return FREE_MONTHLY_CREDITS_DEFAULT


FREE_MONTHLY_CREDITS_EFFECTIVE = _parse_free_monthly_credits(os.getenv("FREE_MONTHLY_CREDITS"))


# (USAGE-BASED CREDITS) A search costs a whole number of credits chosen by the
# router per effort category; the server validates it against these inclusive
# ranges. Anything missing/invalid (or a router failure) is charged
# CREDIT_FALLBACK_COST. Constants, not environment settings: a typo in the
# environment must never change what a search costs.
CREDIT_COST_RANGES = {"standard": (3, 5), "complex": (5, 8), "deep": (8, 14)}
CREDIT_MAX_COST = max(high for _low, high in CREDIT_COST_RANGES.values())


# CREDIT_FALLBACK_COST: the deterministic charge when the router gave no valid
# effort/cost. Unset/empty = 4. A whole number inside the STANDARD range (3-5)
# is used as given; anything else logs an ERROR and uses 4 — an invalid value
# never turns enforcement off.
CREDIT_FALLBACK_COST_DEFAULT = 4


def _parse_credit_fallback_cost(raw):
    if raw is None or not str(raw).strip():
        return CREDIT_FALLBACK_COST_DEFAULT
    text = str(raw).strip()
    low, high = CREDIT_COST_RANGES["standard"]
    if text.isascii() and text.isdigit() and low <= int(text) <= high:
        return int(text)
    _logging.getLogger("flintel.config").error(
        f"CREDIT_FALLBACK_COST={text!r} is invalid (must be a whole number {low}-{high}); "
        f"using the default of {CREDIT_FALLBACK_COST_DEFAULT}.")
    return CREDIT_FALLBACK_COST_DEFAULT


CREDIT_FALLBACK_COST = _parse_credit_fallback_cost(os.getenv("CREDIT_FALLBACK_COST"))


# PLAN_CREDITS_STANDARD / PLAN_CREDITS_BUSINESS: monthly credits of an ACTIVE
# paid plan record (flintel_plans); it replaces the free allowance, it does not
# add to it. A whole number 1..1000000 is used as given; anything else logs an
# ERROR and uses the default. Prices are informational only (no billing code).
PLAN_CREDITS_STANDARD_DEFAULT = 400
PLAN_CREDITS_BUSINESS_DEFAULT = 1500


def _parse_plan_credits(name, raw, default):
    if raw is None or not str(raw).strip():
        return default
    text = str(raw).strip()
    if text.isascii() and text.isdigit() and 1 <= int(text) <= 1000000:
        return int(text)
    _logging.getLogger("flintel.config").error(
        f"{name}={text!r} is invalid (must be a whole number 1-1000000); using the default of {default}.")
    return default


PLAN_CREDITS_STANDARD = _parse_plan_credits(
    "PLAN_CREDITS_STANDARD", os.getenv("PLAN_CREDITS_STANDARD"), PLAN_CREDITS_STANDARD_DEFAULT)
PLAN_CREDITS_BUSINESS = _parse_plan_credits(
    "PLAN_CREDITS_BUSINESS", os.getenv("PLAN_CREDITS_BUSINESS"), PLAN_CREDITS_BUSINESS_DEFAULT)


# ── Billing (billing.py, Lemon Squeezy hosted checkout) ──────────────────
# All five values below are required for checkout and webhooks to work; with any
# of them missing billing.configured() is False, checkout answers 503 and the
# webhook rejects every delivery (nothing is ever granted). They are read from
# the environment ONLY — never hard-code them. Prices ($19 / $59) are constants
# in billing.py (display only: the amount charged is the price of the variant
# configured in the Lemon Squeezy dashboard, never a value sent by the browser).
#   LEMONSQUEEZY_API_KEY             server-side API key (checkout creation)
#   LEMONSQUEEZY_STORE_ID            numeric store id
#   LEMONSQUEEZY_VARIANT_ID_STANDARD numeric variant id of the Standard plan ($19/month)
#   LEMONSQUEEZY_VARIANT_ID_BUSINESS numeric variant id of the Business plan ($59/month)
#   LEMONSQUEEZY_WEBHOOK_SECRET      signing secret of the webhook (HMAC-SHA256)
#   LEMONSQUEEZY_TEST_MODE           exactly "true" = use/accept Lemon Squeezy TEST mode only;
#                                    anything else = live mode only
def _billing_value(name, numeric=False):
    value = (os.getenv(name) or "").strip()
    if numeric and value and not (value.isascii() and value.isdigit()):
        _logging.getLogger("flintel.config").error(
            f"{name} is invalid (must be a whole number); billing stays disabled until it is fixed.")
        return ""
    return value


LEMONSQUEEZY_API_KEY = _billing_value("LEMONSQUEEZY_API_KEY")
LEMONSQUEEZY_STORE_ID = _billing_value("LEMONSQUEEZY_STORE_ID", numeric=True)
LEMONSQUEEZY_VARIANT_ID_STANDARD = _billing_value("LEMONSQUEEZY_VARIANT_ID_STANDARD", numeric=True)
LEMONSQUEEZY_VARIANT_ID_BUSINESS = _billing_value("LEMONSQUEEZY_VARIANT_ID_BUSINESS", numeric=True)
LEMONSQUEEZY_WEBHOOK_SECRET = _billing_value("LEMONSQUEEZY_WEBHOOK_SECRET")
LEMONSQUEEZY_TEST_MODE = (os.getenv("LEMONSQUEEZY_TEST_MODE") or "").strip().lower() == "true"


# ── Guest search gate (guest_gate.py) ─────────────────────────────────────────
# A visitor who is not signed in may complete GUEST_SEARCH_LIMIT genuine searches
# (default 1); the next real search needs an account. Counted on the SERVER, per
# persistent guest identity (the signed fl_gid cookie), only when a real search's
# answer was actually saved — never for small talk, errors, timeouts or cancels.
#   GUEST_SEARCH_LIMIT            whole number >= 0; 0 switches the gate OFF (guests then only
#                                 have the normal free credit allowance). Default 1. An invalid
#                                 value is ignored with a warning and the default applies.
#   GUEST_INFLIGHT_STALE_SECONDS  a reserved-but-unfinished guest search older than this may be
#                                 taken over by a new one. Default 900; never below
#                                 RESPONSE_TIMEOUT + 60, so a search that is still legitimately
#                                 running is not taken over.
#   GUEST_ID_COOKIE_MAX_AGE_DAYS  lifetime of the signed guest-identity cookie. Default 400.
def _guest_int(name, default, minimum, maximum):
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        return default
    text = str(raw).strip()
    if text.isascii() and text.isdigit() and minimum <= int(text) <= maximum:
        return int(text)
    _logging.getLogger("flintel.config").warning(
        f"{name}={text!r} ignored (must be a whole number {minimum}-{maximum}); using {default}.")
    return default


GUEST_SEARCH_LIMIT = _guest_int("GUEST_SEARCH_LIMIT", 1, 0, 1000)
# (GUEST CREDITS) GUEST_CREDIT_ALLOWANCE: the guest allowance in CREDITS (cumulative, measured with the existing
# research-cost calculation). Unset/invalid -> None. Precedence (guest_gate.gate_mode()):
#   1. GUEST_CREDIT_ALLOWANCE set (whole number >= 0; 0 = gate off)  -> credit allowance, that value
#   2. unset, but GUEST_SEARCH_LIMIT explicitly set                  -> the legacy "N completed searches" rule (0 = off)
#   3. neither set                                                    -> credit allowance, default 5
# When both are set the credit allowance wins.
GUEST_CREDIT_ALLOWANCE_DEFAULT = 5
GUEST_CREDIT_ALLOWANCE = (_guest_int("GUEST_CREDIT_ALLOWANCE", -1, 0, 100000)
                          if (os.getenv("GUEST_CREDIT_ALLOWANCE") or "").strip() else -1)
GUEST_CREDIT_ALLOWANCE = None if GUEST_CREDIT_ALLOWANCE < 0 else GUEST_CREDIT_ALLOWANCE
GUEST_SEARCH_LIMIT_EXPLICIT = bool((os.getenv("GUEST_SEARCH_LIMIT") or "").strip())
# Code constants (not environment settings): a signup with fewer hours than this left in its UTC month hands the guest
# usage over to the NEXT month (the first month in which a free allowance can really be spent); an activation claim older
# than this may be revoked or taken over (liveness only - correctness never depends on it).
GUEST_HANDOVER_MIN_REMAINING_HOURS = 72
ACTIVATION_CLAIM_STALE_SECONDS = 120
GUEST_INFLIGHT_STALE_SECONDS = max(_guest_int("GUEST_INFLIGHT_STALE_SECONDS", 900, 60, 86400), RESPONSE_TIMEOUT + 60)
GUEST_ID_COOKIE_MAX_AGE_DAYS = _guest_int("GUEST_ID_COOKIE_MAX_AGE_DAYS", 400, 1, 400)


# CREDIT_ENFORCEMENT_DISABLED: EMERGENCY KILL SWITCH ONLY. Exactly "true"
# (any case) turns credit enforcement off for EVERY user — searches become
# unlimited, nothing is reserved or recorded, and LLM/collector cost is
# unbounded while it is set. Anyone who can change the environment can
# bypass the limit with it. Any other value is ignored (with a warning).
def _parse_credit_kill_switch(raw):
    if raw is None or not str(raw).strip():
        return False
    if str(raw).strip().lower() == "true":
        _logging.getLogger("flintel.config").warning(
            "CREDIT_ENFORCEMENT_DISABLED=true: EMERGENCY ONLY — search credit limits are OFF for all users.")
        return True
    _logging.getLogger("flintel.config").warning(
        f"CREDIT_ENFORCEMENT_DISABLED={str(raw).strip()!r} ignored (only 'true' disables enforcement).")
    return False


CREDIT_ENFORCEMENT_DISABLED = _parse_credit_kill_switch(os.getenv("CREDIT_ENFORCEMENT_DISABLED"))


# TURN_FINISH_ENABLED: the durable turn queue (turn_finisher.py) is OFF unless this is exactly "true" (any case).
# Anything else, including 1/yes/on, is ignored with a warning. Off means database.py defines no queue collection
# and nothing in the app creates, claims or processes queue documents.
def _parse_turn_finish_enabled(raw):
    if raw is None or not str(raw).strip():
        return False
    if str(raw).strip().lower() == "true":
        return True
    _logging.getLogger("flintel.config").warning(
        f"TURN_FINISH_ENABLED={str(raw).strip()!r} ignored (only 'true' enables the turn queue); it stays OFF.")
    return False


# TURN_FINISH_DRY_RUN: defaults to true. While true (and, in this version, always: see turn_finisher.py) the queue
# only RECORDS turns; it claims, leases, processes and answers nothing. Only an explicit "false" (any case) turns
# it off; any other value is ignored with a warning and the dry run stays on.
def _parse_turn_finish_dry_run(raw):
    if raw is None or not str(raw).strip():
        return True
    text = str(raw).strip().lower()
    if text in ("true", "false"):
        return text == "true"
    _logging.getLogger("flintel.config").warning(
        f"TURN_FINISH_DRY_RUN={str(raw).strip()!r} ignored (use 'true' or 'false'); the dry run stays ON.")
    return True


TURN_FINISH_ENABLED = _parse_turn_finish_enabled(os.getenv("TURN_FINISH_ENABLED"))
TURN_FINISH_DRY_RUN = _parse_turn_finish_dry_run(os.getenv("TURN_FINISH_DRY_RUN"))


# Limits of the durable turn queue (turn_finisher.py). They only matter once processing exists (never in a dry run) and are all
# bounded: a missing, non-numeric or out-of-range value falls back to the default (with a warning), so no setting can
# produce 0 / negative / unlimited batches or budgets.
def _turn_finish_strict_true(name):
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        return False
    if str(raw).strip().lower() == "true":
        return True
    _logging.getLogger("flintel.config").warning(f"{name}={str(raw).strip()!r} ignored (only 'true' enables it); it stays OFF.")
    return False


TURN_FINISH_BACKFILL_ENABLED = _turn_finish_strict_true("TURN_FINISH_BACKFILL_ENABLED")      # OFF by default
TURN_FINISH_BACKFILL_MAX_CHATS = _guest_int("TURN_FINISH_BACKFILL_MAX_CHATS", 20, 1, 200)      # chats scanned per pass
TURN_FINISH_BACKFILL_MAX_TURNS = _guest_int("TURN_FINISH_BACKFILL_MAX_TURNS", 50, 1, 200)      # turns recorded per pass
TURN_FINISH_BACKFILL_MAX_AGE_DAYS = _guest_int("TURN_FINISH_BACKFILL_MAX_AGE_DAYS", 3, 1, 30)  # only recent turns
TURN_FINISH_ONDEMAND_MAX_AGE_HOURS = _guest_int("TURN_FINISH_ONDEMAND_MAX_AGE_HOURS", 0, 0, 720)  # 0 = page views record nothing
TURN_FINISH_ONDEMAND_MAX_TURNS = _guest_int("TURN_FINISH_ONDEMAND_MAX_TURNS", 5, 1, 50)       # per page view
TURN_FINISH_MAX_PASSES_PER_HOUR = _guest_int("TURN_FINISH_MAX_PASSES_PER_HOUR", 20, 1, 1000)   # a PASS budget, not money
TURN_FINISH_ATTEMPTS_WARN = _guest_int("TURN_FINISH_ATTEMPTS_WARN", 8, 1, 100)
TURN_FINISH_MAX_AGE_DAYS = _guest_int("TURN_FINISH_MAX_AGE_DAYS", 30, 1, 365)                  # older jobs are parked
TURN_FINISH_SUMMARY_SECONDS = _guest_int("TURN_FINISH_SUMMARY_SECONDS", 300, 60, 3600)


def _warn_if_free_allowance_below_max_cost(effective, enforcement_disabled=False):
    """Startup WARNING when the free allowance is smaller than the dearest search
    (CREDIT_MAX_COST). Nothing is clamped or changed: a search that costs more
    than the credits available is denied with the usual exhausted message."""
    if enforcement_disabled or effective >= CREDIT_MAX_COST:
        return False
    low = min(low_ for low_, _high in CREDIT_COST_RANGES.values())
    _logging.getLogger("flintel.config").warning(
        f"FREE_MONTHLY_CREDITS={effective} is below the maximum search cost of {CREDIT_MAX_COST} credits "
        f"(standard {CREDIT_COST_RANGES['standard'][0]}-{CREDIT_COST_RANGES['standard'][1]}, complex "
        f"{CREDIT_COST_RANGES['complex'][0]}-{CREDIT_COST_RANGES['complex'][1]}, deep "
        f"{CREDIT_COST_RANGES['deep'][0]}-{CREDIT_COST_RANGES['deep'][1]}). Searches costing more than the credits "
        f"available are denied with the 'out of free searches' message, never clamped"
        + (f"; below {low} credits NO search can run." if effective < low else "."))
    return True


_warn_if_free_allowance_below_max_cost(FREE_MONTHLY_CREDITS_EFFECTIVE, CREDIT_ENFORCEMENT_DISABLED)

RESERVATION_STALE_SECONDS = 900   # a reservation/claim this old is treated as abandoned (liveness only)
ENQUEUE_TIMEOUT_SECONDS = 30      # bounds how long a request waits for its enqueue; never proof
JOB_ATTRIBUTION_CAP = 50          # last N request ids kept on a job's credit_request_ids (bounded evidence)
CAS_MAX_TRIES = 3                 # conditional-update retries after a state-preserving version change


# JOB_ATTRIBUTION_MODE: whether a credited search also records its request id
# on the collector's job document (`credit_request_ids`).
#   off   (default) — the job write is exactly the pre-credit update; the
#                     external collector sees no new field. Rare ambiguous
#                     enqueues (timeout/crash between claim and an
#                     acknowledged enqueue) stay charged in
#                     needs_reconciliation until an operator closes them.
#   field           — the same upsert also records the id, so recovery can
#                     prove which request's enqueue landed. Enable only after
#                     the collector is verified to accept the field.
# Any other value logs an ERROR and uses "off".
def _parse_job_attribution_mode(raw):
    if raw is None or not str(raw).strip():
        return "off"
    text = str(raw).strip().lower()
    if text in ("off", "field"):
        return text
    _logging.getLogger("flintel.config").error(
        f"JOB_ATTRIBUTION_MODE={str(raw).strip()!r} is invalid (use 'off' or 'field'); using 'off'.")
    return "off"


JOB_ATTRIBUTION_MODE = _parse_job_attribution_mode(os.getenv("JOB_ATTRIBUTION_MODE"))

# ── Simulated-stream config ──────────────────────────────────────────────
STREAM_CHUNK_CHARS         = int(os.getenv("STREAM_CHUNK_CHARS", "3"))
STREAM_CHUNK_DELAY_SECONDS = float(os.getenv("STREAM_CHUNK_DELAY_SECONDS", "0.02"))

# ── Clarify-self-resolve config ──────────────────────────────────────────
CLAUDE_TOPIC_RESOLVER_MAX_TOKENS = int(os.getenv("CLAUDE_TOPIC_RESOLVER_MAX_TOKENS", "400"))

# ── Website-URL keyword extraction config ────────────────────────────────
MAX_WEBSITE_KEYWORDS               = int(os.getenv("MAX_WEBSITE_KEYWORDS", "20"))
WEBSITE_FETCH_TIMEOUT_SECONDS      = float(os.getenv("WEBSITE_FETCH_TIMEOUT_SECONDS", "15"))
WEBSITE_FETCH_MAX_CHARS            = int(os.getenv("WEBSITE_FETCH_MAX_CHARS", "8000"))
CLAUDE_WEBSITE_KEYWORD_MAX_TOKENS  = int(os.getenv("CLAUDE_WEBSITE_KEYWORD_MAX_TOKENS", "1200"))

# ── Website Intelligence — multi-page discovery + evidence caching ──────
# Kitne pages tak (homepage samet) discover/fetch karna hai — controlled,
# same-domain, koi uncontrolled crawling nahi.
MAX_WEBSITE_PAGES = int(os.getenv("MAX_WEBSITE_PAGES", "5"))

# Homepage ke internal links mein se kaunse paths follow karne layak hain
# — sirf yeh path-hints jin links mein match karein unhi ko follow karo.
WEBSITE_DISCOVERY_PATH_HINTS = [
    "about", "products", "product", "services", "service",
    "pricing", "price", "faq", "faqs", "contact", "features", "feature",
]

# Website evidence cache kitne din tak valid rahega — TTL index isi se
# banega (topic_evidence_cache ke TOPIC_CACHE_TTL_DAYS jaisa pattern).
# Website content occasionally badal sakta hai, is liye topic-evidence
# cache se chhota TTL rakha gaya hai.
WEBSITE_EVIDENCE_CACHE_TTL_DAYS = int(os.getenv("WEBSITE_EVIDENCE_CACHE_TTL_DAYS", "3"))

# Structured business-evidence + website-insight-answer Claude call ke
# liye max_tokens — CLAUDE_WEBSITE_KEYWORD_MAX_TOKENS se thoda zyada,
# kyunke yeh call structured schema + insight-answer text dono produce
# karta hai.
WEBSITE_EVIDENCE_MAX_TOKENS = int(os.getenv("WEBSITE_EVIDENCE_MAX_TOKENS", "1200"))
WEBSITE_INSIGHT_MAX_TOKENS = int(os.getenv("WEBSITE_INSIGHT_MAX_TOKENS", "1200"))

# ── URL + prompt merge (BEHAVIOR 2) ──────────────────────────────────────
# Jab user ek hi message mein URL aur ask (jaise "sales la do") dono de,
# to website-derived keywords ke sath prompt ke apne keywords/phrases bhi
# merge hote hain.
URL_PROMPT_MERGE_ENABLED = os.getenv("URL_PROMPT_MERGE_ENABLED", "true").strip().lower() in ("1", "true", "yes", "on")
# Prompt ke maximum kitne keywords merged list mein pehle rakhe jayen.
URL_PROMPT_MAX_KEYWORDS = int(os.getenv("URL_PROMPT_MAX_KEYWORDS", "10"))
# Prompt ke maximum kitne match_phrases merged list mein pehle rakhe jayen.
URL_PROMPT_MAX_PHRASES = int(os.getenv("URL_PROMPT_MAX_PHRASES", "7"))
# Merge ke baad match_phrases ki total limit (website 7 + prompt 3 = 10).
URL_MERGED_MAX_PHRASES = int(os.getenv("URL_MERGED_MAX_PHRASES", "15"))

# ── Model config (ANTHROPIC — DEPRECATED / UNUSED) ───────────────────────
# These constants are kept so existing .env files with ANTHROPIC_API_KEY or
# CLAUDE_MODEL set do not cause import errors. They are NOT used by any
# active code path — the LLM backend is now OpenAI (see block below).
ANTHROPIC_API_KEY   = os.getenv("ANTHROPIC_API_KEY")
CLAUDE_MODEL        = os.getenv("CLAUDE_MODEL", "claude-haiku-4-5-20251001")
CLAUDE_API_URL      = "https://api.anthropic.com/v1/messages"
CLAUDE_API_VERSION  = os.getenv("CLAUDE_API_VERSION", "2023-06-01")

# ── Embedding config (mirrors background-service embedding config —
#    index.py and both flintel.py's own embedding config block — name-for-
#    name and default-for-default, so both sides of the system embed with
#    the same model/settings) ──────────────────────────────────────────────
EMBEDDING_PROVIDER  = os.getenv("EMBEDDING_PROVIDER", "openai")
EMBEDDING_MODEL     = os.getenv("EMBEDDING_MODEL", "text-embedding-3-small")
OPENAI_API_KEY      = os.getenv("OPENAI_API_KEY", "")
EMBEDDING_TIMEOUT   = int(os.getenv("EMBEDDING_TIMEOUT", "20"))
EMBEDDING_MAX_CHARS = int(os.getenv("EMBEDDING_MAX_CHARS", "8000"))

# ── Signal-matching embedding config (web-service only — the background
#    service has no equivalent matching step, so no mirrored constant is
#    needed here) ───────────────────────────────────────────────────────
# Mongo se time-window/platform filter ke baad kitne candidate docs fetch
# karke unka embedding compare karna hai — cosine similarity calculation
# ye size tak hi chalegi, is se bara pool kabhi nahi banega (cost/latency
# safety ceiling, MAX_MATCHED_RESULTS jaisa hi concept).
# (SEMANTIC QUERY REPRESENTATION FIX) How many match_phrases the router
# is allowed to contribute. match_phrases are the primary SEMANTIC search
# representation — each one is embedded and compared by MEANING against
# candidate posts — so this has to be large enough to cover every intent
# angle a request genuinely spans (buyer voice AND seller voice AND
# problem-signal voice, etc.). This was previously a bare literal 7
# inside logics.py's _parse_router_json(), which silently truncated whole
# intent angles off the end of the list.
ROUTER_MAX_MATCH_PHRASES = int(os.getenv("ROUTER_MAX_MATCH_PHRASES", "12"))

# (UNLIMITED CANDIDATE POOL) Default 0 = unlimited mode.
#   0 or negative  → unlimited: lexical Tier 1 is skipped, ALL docs in
#                     the time window with a valid embedding are scored via
#                     batched numpy (no .limit() on the cursor).
#   positive N     → legacy hybrid: Tier 1 lexical capped at N docs.
# Rollback: set SIGNAL_EMBEDDING_CANDIDATE_POOL=500 in .env.
SIGNAL_EMBEDDING_CANDIDATE_POOL = int(os.getenv("SIGNAL_EMBEDDING_CANDIDATE_POOL", "0"))

# (UNLIMITED CANDIDATE POOL) Default 0 = unlimited mode.
#   0 or negative  → unlimited: this constant is ignored; the single
#                     unlimited cursor already covers recency.
#   positive N     → legacy hybrid: Tier 2 recency pool capped at N docs.
# Rollback: set SIGNAL_EMBEDDING_RECENCY_POOL=500 in .env.
SIGNAL_EMBEDDING_RECENCY_POOL = int(os.getenv("SIGNAL_EMBEDDING_RECENCY_POOL", "0"))

# Minimum cosine similarity score jispar ek candidate document "match"
# count hota hai. Is se neeche wale docs discard honge, chahe wo pool
# mein aaye hi kyun na hon.
SIGNAL_EMBEDDING_SIMILARITY_THRESHOLD = float(os.getenv("SIGNAL_EMBEDDING_SIMILARITY_THRESHOLD", "0.35"))

# (UNLIMITED POOL SAFETY CAP) Hard upper limit on docs scanned in
# unlimited mode. 0 or negative = no cap. Positive N = stop after N docs
# and log a warning. Ignored in legacy mode (CANDIDATE_POOL > 0).
SIGNAL_EMBEDDING_MAX_SCAN = int(os.getenv("SIGNAL_EMBEDDING_MAX_SCAN", "0"))

# (PARALLEL FETCH) pymongo cursor batch_size for the unlimited-mode fetch.
# Larger values reduce round-trips at the cost of more memory per batch.
# Applies per-collection cursor. Default 5000 (raised from hard-coded 2000).
SIGNAL_EMBEDDING_FETCH_BATCH = int(os.getenv("SIGNAL_EMBEDDING_FETCH_BATCH", "5000"))

# ── Scoring batch sizes (independent of the fetch batch above) ───────────────────────────────────────────────────────────
# SIGNAL_EMBEDDING_FETCH_BATCH (above) is how many rows are READ per round trip: the pymongo cursor batch and the MySQL
# keyset batch / SQL LIMIT. The two variables below are how many already-fetched rows are SCORED per NumPy operation. They never
# affect each other, a fetch batch, a similarity threshold, a score, the result order or which rows are kept.
#   SIGNAL_EMBEDDING_MONGO_SCORE_BATCH  MongoDB streaming scorer: rows buffered before each flush. EXPLICIT (any integer >= 1):
#       used as given, independent of the fetch batch. UNSET (or invalid, see below): the legacy effective value
#       max(1, min(int(SIGNAL_EMBEDDING_FETCH_BATCH or 2000), 2000)), i.e. 2000 at the default fetch batch of 5000. That legacy
#       value is resolved at scan time in logics._mongo_score_batch(), so a fetch batch changed at runtime is still followed.
#       Here the attribute is the explicit validated value, or None when there is none.
#   SIGNAL_EMBEDDING_MYSQL_SCORE_BATCH  default = the effective SIGNAL_EMBEDDING_FETCH_BATCH (never below the 500 minimum).
#       MySQL has always scored each fetched batch in one operation, so the default keeps exactly that; a smaller value scores
#       each fetched batch in chunks of this size (same rows, same order), a larger one changes nothing because a scoring chunk
#       cannot exceed one fetched batch. MINIMUM 500: very small float32 matrix products take a different BLAS path whose scores
#       can differ by ~1e-7, enough to flip a row sitting exactly on the similarity threshold. A value from 1 to 499 is raised
#       to 500 with a warning. (If the fetch batch itself is below 500, a fetched batch is simply scored in one operation, as before.)
# Invalid values (not an integer, zero or negative) are NOT errors: a warning is logged and the default above is used (for the
# Mongo variable: the legacy min(fetch batch, 2000) default), so a bad value can never produce an empty-batch loop. Only the two
# scoring variables are validated this way; the existing SIGNAL_EMBEDDING_FETCH_BATCH keeps its original parsing.
SIGNAL_EMBEDDING_MYSQL_SCORE_BATCH_MIN = 500


def _positive_int_env(name: str, default, minimum: int = 1):
    """Validated integer >= minimum from the environment; `default` (None = "no explicit value") when unset or invalid."""
    fallback = default if default is None else max(minimum, default)
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        return fallback
    try:
        value = int(str(raw).strip())
        if value >= minimum:
            return value
        if value > 0:
            _logging.getLogger("flintel.config").warning(
                "%s=%d is below the minimum %d; using %d", name, value, minimum, minimum)
            return minimum
    except (TypeError, ValueError):
        pass
    _logging.getLogger("flintel.config").warning(
        "%s=%r is not a positive integer; using the default %s", name, raw,
        fallback if fallback is not None else "(the legacy min(SIGNAL_EMBEDDING_FETCH_BATCH, 2000))")
    return fallback


SIGNAL_EMBEDDING_MONGO_SCORE_BATCH = _positive_int_env("SIGNAL_EMBEDDING_MONGO_SCORE_BATCH", None)    # None = not set / invalid
SIGNAL_EMBEDDING_MYSQL_SCORE_BATCH = _positive_int_env(
    "SIGNAL_EMBEDDING_MYSQL_SCORE_BATCH", SIGNAL_EMBEDDING_FETCH_BATCH, SIGNAL_EMBEDDING_MYSQL_SCORE_BATCH_MIN)

# ── Concurrent searches (per-chat busy lock) ─────────────────────────────────────────────────────────────────────────────
# The busy flag that stops a duplicate submission is scoped to ONE CHAT (see index.busy_scope_key): a search running in chat A
# no longer blocks a search in chat B. This is the owner-wide safety cap on how many searches one owner (a registered user, or
# a guest) may have running at the same time across all of their chats; a request beyond it is declined with a plain message
# (nothing is queued, charged or saved). Invalid / zero / negative values fall back to 3 with a warning. It is a soft cap:
# two requests that arrive in the same instant can overshoot it by one, because count-then-set is not one atomic step.
MAX_CONCURRENT_SEARCHES_PER_OWNER = _positive_int_env("MAX_CONCURRENT_SEARCHES_PER_OWNER", 3)
# While MongoDB (the store that enforces the cap across workers) is failing, each process falls back to its own in-memory
# bookkeeping: the per-owner cap above is still enforced inside the process, and this is the most searches the PROCESS admits
# in total during such an outage. Beyond it new submissions are declined with a "try again" notice instead of running
# unbounded. Invalid values fall back to 20 with a warning.
DEGRADED_MAX_CONCURRENT_SEARCHES = _positive_int_env("DEGRADED_MAX_CONCURRENT_SEARCHES", 20)

# ── Secondary signals-only MongoDB (READ-ONLY mirror of flintel_signals) ──
MONGODB2 = os.getenv("MONGODB2", "")

# ── Tertiary MongoDB (primary home for every collection EXCEPT
#    flintel_signals — jobs, users, chats, busy-owners, google_posts,
#    topic_evidence_cache, website_evidence_cache) ─────────────────
MONGODB3 = os.getenv("MONGODB3", "")

# ── Quaternary signals-only MongoDB (READ-ONLY mirror of flintel_signals) ──
# flintel_bot database ka flintel_signals read karta hai, bilkul MONGODB2 ki tarah.
MONGODB4 = os.getenv("MONGODB4", "")

# ── LLM config (OpenAI Responses API — active backend) ───────────────────
# Primary model for all LLM calls (_call_claude / _call_claude_stream in
# logics.py, claude() in intent_prototype/llm.py). Use a separate env var
# (LLM_MODEL) rather than reusing CLAUDE_MODEL — deployments may still have
# CLAUDE_MODEL=claude-haiku-... set, and sending that to OpenAI would 404.
_LLM_REASONING_EFFORT_ALLOWED = {"minimal", "low", "medium", "high"}
_llm_reasoning_effort_raw = os.getenv("LLM_REASONING_EFFORT", "low")
if _llm_reasoning_effort_raw not in _LLM_REASONING_EFFORT_ALLOWED:
    import warnings as _warnings
    _warnings.warn(
        f"LLM_REASONING_EFFORT={_llm_reasoning_effort_raw!r} is not one of "
        f"{sorted(_LLM_REASONING_EFFORT_ALLOWED)}; falling back to 'low'.",
        RuntimeWarning,
        stacklevel=2,
    )
    _llm_reasoning_effort_raw = "low"

LLM_MODEL              = os.getenv("LLM_MODEL", "gpt-5-mini")
LLM_REASONING_EFFORT   = _llm_reasoning_effort_raw
LLM_REASONING_HEADROOM = int(os.getenv("LLM_REASONING_HEADROOM", "2048"))
LLM_VERBOSITY          = os.getenv("LLM_VERBOSITY", "")
OPENAI_RESPONSES_URL   = os.getenv("OPENAI_RESPONSES_URL", "https://api.openai.com/v1/responses")

# ── Lazy embedding backfill config ────────────────────────────────────────
# When enabled, get_matched_signals() silently embeds any candidate docs
# that are missing their embedding vector, saves the vector to the primary
# collection, and includes those docs in the scoring pass — so they're not
# silently skipped.
LAZY_EMBED_ENABLED            = os.getenv("LAZY_EMBED_ENABLED", "1") in ("1", "true", "yes")
LAZY_EMBED_MAX_DOCS_PER_QUERY = int(os.getenv("LAZY_EMBED_MAX_DOCS_PER_QUERY", "100"))
LAZY_EMBED_BATCH_SIZE         = int(os.getenv("LAZY_EMBED_BATCH_SIZE", "50"))
LAZY_EMBED_MIN_TEXT_CHARS     = int(os.getenv("LAZY_EMBED_MIN_TEXT_CHARS", "20"))

# ── Intent Bridge config (intent_prototype ↔ production pipeline) ────────
# Master switch — False = production behaviour completely unchanged.
# Flag on = prototype intent-classification pipeline runs as an overlay on
# top of the existing keyword-matched candidates. Any failure inside the
# bridge falls back to original candidates — never crashes, never returns
# fewer posts than production would.
INTENT_BRIDGE_ENABLED           = os.getenv("INTENT_BRIDGE_ENABLED", "").lower() in ("1", "true", "yes")

# Candidate pool sizing: evidence_required * multiplier, clamped to [MIN, MAX].
# The bridge fetches a larger-than-needed pool so intent classification has
# enough material to select the best evidence_required posts from.
INTENT_CANDIDATE_MULTIPLIER     = int(os.getenv("INTENT_CANDIDATE_MULTIPLIER", "4"))
INTENT_CANDIDATE_MIN            = int(os.getenv("INTENT_CANDIDATE_MIN", "100"))
INTENT_CANDIDATE_MAX            = int(os.getenv("INTENT_CANDIDATE_MAX", "200"))

# Short-circuit: classify the top HEAD candidates first; if at least
# MIN_PASSING of them pass at confidence >= MIN_CONFIDENCE, skip classifying
# the rest (saves LLM calls when the top results are already high-quality).
INTENT_SHORTCIRCUIT_HEAD        = int(os.getenv("INTENT_SHORTCIRCUIT_HEAD", "50"))
INTENT_SHORTCIRCUIT_MIN_PASSING = int(os.getenv("INTENT_SHORTCIRCUIT_MIN_PASSING", "15"))
INTENT_SHORTCIRCUIT_MIN_CONFIDENCE = float(os.getenv("INTENT_SHORTCIRCUIT_MIN_CONFIDENCE", "0.70"))

# Number of parallel batches for concurrent classification (ThreadPoolExecutor).
INTENT_CLASSIFY_PARALLEL_BATCHES = int(os.getenv("INTENT_CLASSIFY_PARALLEL_BATCHES", "3"))

# Total bridge timeout in seconds — if exceeded, return original candidates.
INTENT_BRIDGE_TIMEOUT_SECONDS   = int(os.getenv("INTENT_BRIDGE_TIMEOUT_SECONDS", "25"))

# Per-post classification cache (stored in MongoDB intent_classification_cache
# collection). Avoids re-classifying the same post on repeated queries.
INTENT_CACHE_ENABLED            = os.getenv("INTENT_CACHE_ENABLED", "true").lower() in ("1", "true", "yes")
INTENT_CACHE_TTL_DAYS           = int(os.getenv("INTENT_CACHE_TTL_DAYS", "30"))
INTENT_CACHE_COLLECTION         = os.getenv("INTENT_CACHE_COLLECTION", "intent_classification_cache")


# ── STRICT INTENT MODE (accuracy over quantity) ──────────────────────────
# OFF by default: with the flag off every code path behaves exactly as it
# did before this block existed (prompt text included).
#
# ON: (1) the intent bridge is forced on for any query that has text;
# (2) the bridge never pads with posts that FAILED the intent filter, and a
# bridge timeout/failure never hands raw unfiltered candidates onward;
# (3) seller/provider/hiring/chatter intents are HARD-excluded for buyer
# queries; (4) Google stubs never pad the count; (5) the answer prompt's
# "PREFER RELATED SIGNALS" rule is replaced by a no-padding rule;
# (6) summaries are verified against post text and cards are built from one
# DB doc; (7) polling stops when the scan is complete or STRICT_WAIT_SECONDS
# passes, instead of waiting out RESPONSE_TIMEOUT for a target count.
STRICT_INTENT_MODE = os.getenv("STRICT_INTENT_MODE", "false").lower() in ("1", "true", "yes")
# Hard cap on how long strict mode waits for the target count while a scan
# is still running (the full RESPONSE_TIMEOUT only applies to the non-strict
# path).
STRICT_WAIT_SECONDS = int(os.getenv("STRICT_WAIT_SECONDS", "75"))
# Minimum share of a summary's content tokens that must appear in the post
# text (title + body). Below it the summary is dropped.
STRICT_SUMMARY_MIN_OVERLAP = float(os.getenv("STRICT_SUMMARY_MIN_OVERLAP", "0.5"))
# Minimum Jaccard token overlap between an answer title and a post title for
# the two to be treated as the same post (strict matching only).
STRICT_TITLE_MATCH_MIN_JACCARD = float(os.getenv("STRICT_TITLE_MATCH_MIN_JACCARD", "0.6"))


# ── INCREMENTAL RESCAN ───────────────────────────────────────────────────
# Default ON, but it only changes anything for the top-up path of
# get_evidence_with_topup(); off = the old full scan on every poll.
INCREMENTAL_RESCAN_ENABLED = os.getenv("INCREMENTAL_RESCAN_ENABLED", "true").lower() in ("1", "true", "yes")
# Which document field is the "a new document arrived" watermark. Empty =
# auto: "_id" (ObjectId insert time) else "created_utc". Set to an ingestion
# timestamp field (e.g. "ingested_at") once watermark_probe.py shows one.
INCREMENTAL_WATERMARK_FIELD = os.getenv("INCREMENTAL_WATERMARK_FIELD", "").strip()
# The delta query starts this many seconds BEFORE the stored watermark, and
# results are de-duplicated by post_url.
INCREMENTAL_OVERLAP_SECONDS = int(os.getenv("INCREMENTAL_OVERLAP_SECONDS", "90"))
# With a created_utc watermark (late-ingested old posts are invisible to it)
# a complete scan is forced on every N-th poll / cache refresh. 0 = never.
INCREMENTAL_FULL_SCAN_EVERY_N_POLLS = int(os.getenv("INCREMENTAL_FULL_SCAN_EVERY_N_POLLS", "10"))


# ── SCAN RESILIENCE ──────────────────────────────────────────────────────
# Fix for searches that hang for minutes with no progress bar and no
# Google call (primary collection scan never finishing, /stream blocked on
# a synchronous scan, repeated refreshes each starting a fresh full scan,
# unlimited-mode docs piling up in RAM). Every flag below, when switched
# off (or set to 0 where noted), restores the previous behaviour of the
# part it controls. STRICT_INTENT_MODE and INCREMENTAL_RESCAN_ENABLED keep
# their meaning unchanged.

# Upper bound (seconds) on how long get_matched_signals() waits for all
# three signal collections to finish. When it passes, the scan stops and
# returns what it has. 0 = no limit (old behaviour: wait forever).
SCAN_DEADLINE_SECONDS = int(os.getenv("SCAN_DEADLINE_SECONDS", "90"))

# Make the /stream endpoint non-blocking: the StreamingResponse is returned
# immediately and the scan runs while the generator streams progress.
# false = old synchronous path (scan finishes before any byte is sent).
NONBLOCKING_STREAM_ENABLED = os.getenv("NONBLOCKING_STREAM_ENABLED", "true").lower() in ("1", "true", "yes")

# Single-flight scans: only one scan runs per (chat_id, topic_key); other
# requests (refresh, reconnect) attach to it instead of starting their own.
# false = every request runs its own scan (old behaviour).
SINGLE_FLIGHT_SCAN_ENABLED = os.getenv("SINGLE_FLIGHT_SCAN_ENABLED", "true").lower() in ("1", "true", "yes")

# Seconds after which a stuck single-flight registry entry expires on its
# own, so a hung scan can never block that (chat_id, topic_key) forever.
# 0 = never expire (not recommended).
SINGLE_FLIGHT_STALE_SECONDS = int(os.getenv("SINGLE_FLIGHT_STALE_SECONDS", "600"))
# A page refresh (or a dropped connection) closes the stream that is waiting on a running scan. Cancelling the scan the moment
# its last waiter leaves made a refresh INTERRUPT the run and start it again from scratch. The scan now survives this many
# seconds without a waiter, so the reconnecting stream re-attaches to the SAME run. A user's Stop always cancels at once.
# 0 = the previous behaviour (cancel immediately). Invalid values fall back to 10.
# A scan that FINISHED successfully is recorded on the turn's own message (scan_done_at; its evidence is in the per-chat topic cache,
# also in MongoDB). A reconnecting stream - on ANY worker - uses it instead of scanning the same query again for this many seconds.
# 0 = never reuse a finished scan. Invalid values fall back to 120.
try:
    SCAN_RESULT_TTL_SECONDS = max(0, int(os.getenv("SCAN_RESULT_TTL_SECONDS", "120")))
except ValueError:
    SCAN_RESULT_TTL_SECONDS = 120
try:
    SCAN_DISCONNECT_GRACE_SECONDS = max(0, int(os.getenv("SCAN_DISCONNECT_GRACE_SECONDS", "10")))
except ValueError:
    SCAN_DISCONNECT_GRACE_SECONDS = 10

# Score documents while streaming them from the cursor, so docs below the
# similarity threshold are dropped immediately instead of all being held in
# RAM first. false = old behaviour (collect all docs, then score).
STREAMING_SCORE_ENABLED = os.getenv("STREAMING_SCORE_ENABLED", "true").lower() in ("1", "true", "yes")

# MongoClient timeouts in milliseconds (used by database.py). A query that
# hangs now fails instead of waiting forever. 0 = not set (pymongo default).
# serverSelectionTimeoutMS: how long to wait to find a usable server.
MONGO_SERVER_SELECTION_TIMEOUT_MS = int(os.getenv("MONGO_SERVER_SELECTION_TIMEOUT_MS", "15000"))
# connectTimeoutMS: how long to wait when opening a new connection.
MONGO_CONNECT_TIMEOUT_MS = int(os.getenv("MONGO_CONNECT_TIMEOUT_MS", "15000"))
# socketTimeoutMS: how long a single socket read/write may block.
MONGO_SOCKET_TIMEOUT_MS = int(os.getenv("MONGO_SOCKET_TIMEOUT_MS", "120000"))
# max_time_ms applied to signals find() queries (server-side limit).
# 0 = off (no max_time_ms).
MONGO_FIND_MAX_TIME_MS = int(os.getenv("MONGO_FIND_MAX_TIME_MS", "120000"))

# ── MySQL read (MYSQL READ) ──────────────────────────────────────────────────
# The background services also write signals into MySQL (`<db>.flintel_signals`
# in each database below). When MYSQL_READ_ENABLED is on, get_matched_signals()
# reads those rows as extra sources next to the Mongo collections and scores
# them exactly like Mongo docs (same query embeddings, same cosine, same
# SIGNAL_EMBEDDING_SIMILARITY_THRESHOLD). SELECT-only; nothing is written.
# false (default) = MySQL is never touched or imported; behaviour is unchanged.
MYSQL_READ_ENABLED = os.getenv("MYSQL_READ_ENABLED", "false").lower() in ("1", "true", "yes")
MYSQL_HOST = os.getenv("MYSQL_HOST", "")
MYSQL_PORT = int(os.getenv("MYSQL_PORT", "3306"))
MYSQL_USER = os.getenv("MYSQL_USER", "")
MYSQL_PASSWORD = os.getenv("MYSQL_PASSWORD", "")   # never logged
MYSQL_SSL = os.getenv("MYSQL_SSL", "false").lower() in ("1", "true", "yes")
MYSQL_SSL_CA = os.getenv("MYSQL_SSL_CA", "")         # optional CA file path
MYSQL_CONNECT_TIMEOUT = int(os.getenv("MYSQL_CONNECT_TIMEOUT", "10"))
MYSQL_READ_TIMEOUT = int(os.getenv("MYSQL_READ_TIMEOUT", "60"))
# Comma list of database names; each one is read as `<db>`.flintel_signals.
# Only [A-Za-z0-9_] names are accepted (anything else is skipped + warned).
MYSQL_READ_DATABASES = os.getenv("MYSQL_READ_DATABASES", "flintel,flintel_static,flintel_google")

# ── SEO basics (SEO) ─────────────────────────────────────────────────────────
# SITE_URL: this site's public origin, e.g. https://example.com (no path, no
# trailing slash). Used for the absolute URLs in /robots.txt, /sitemap.xml and
# the canonical / Open Graph / JSON-LD tags. Empty (default) = built from each
# request's own base URL, which behind a TLS-terminating proxy can come out as
# http:// — set it in production.
SITE_URL = os.getenv("SITE_URL", "").strip().rstrip("/")
# GOOGLE_SITE_VERIFICATION: the Search Console "HTML tag" token. Empty (default)
# = the <meta name="google-site-verification"> tag is not rendered at all.
GOOGLE_SITE_VERIFICATION = os.getenv("GOOGLE_SITE_VERIFICATION", "").strip()


# ── Live Reddit web-search links (separate, UNVERIFIED; see reddit_live.py) ───────────────────────────────────────────
# Off by default. The feature is inert unless REDDIT_LIVE_LINKS_ENABLED is true AND BOTH daily caps below are valid positive
# integers within the fixed ceilings in reddit_live.py (a missing, zero, negative, non-numeric or over-ceiling cap disables it: it fails closed). Nothing here changes credits,
# billing or retrieval; no price is assumed anywhere - the caps count attempts, not money.
def _live_pos_int(name: str, default: int = 0) -> int:
    """A strictly positive integer from the environment, or `default` (0 = "not configured") for anything else."""
    try:
        value = int(str(os.getenv(name, "")).strip())
    except ValueError:
        return default
    return value if value > 0 else default


REDDIT_LIVE_LINKS_ENABLED = os.getenv("REDDIT_LIVE_LINKS_ENABLED", "false").lower() in ("1", "true", "yes")
REDDIT_LIVE_DAILY_CAP_GLOBAL = _live_pos_int("REDDIT_LIVE_DAILY_CAP_GLOBAL")            # attempts per UTC day, all users
REDDIT_LIVE_DAILY_CAP_PER_OWNER = _live_pos_int("REDDIT_LIVE_DAILY_CAP_PER_OWNER")      # attempts per UTC day, one signed-in user
REDDIT_LIVE_OWNER_MIN_INTERVAL_SECONDS = _live_pos_int("REDDIT_LIVE_OWNER_MIN_INTERVAL_SECONDS", 30)
# Simultaneous paid calls ONE process may have in flight (process-local, NOT a distributed limit). Unset = 2; set but invalid
# (non-numeric, zero, negative) = 0, which keeps the feature off. Values above the ceiling in reddit_live.py also keep it off.
REDDIT_LIVE_MAX_INFLIGHT = (2 if not str(os.getenv("REDDIT_LIVE_MAX_INFLIGHT", "")).strip() else _live_pos_int("REDDIT_LIVE_MAX_INFLIGHT"))
REDDIT_LIVE_TIMEOUT_SECONDS = _live_pos_int("REDDIT_LIVE_TIMEOUT_SECONDS", 25)
REDDIT_LIVE_MAX_OUTPUT_TOKENS = _live_pos_int("REDDIT_LIVE_MAX_OUTPUT_TOKENS", 2000)
REDDIT_LIVE_MAX_LINKS = _live_pos_int("REDDIT_LIVE_MAX_LINKS", 8)
REDDIT_LIVE_ELIGIBLE_WINDOW_SECONDS = _live_pos_int("REDDIT_LIVE_ELIGIBLE_WINDOW_SECONDS", 900)
REDDIT_LIVE_MODEL = os.getenv("REDDIT_LIVE_MODEL", "").strip()          # empty = LLM_MODEL


# ── Active-lead-intent workflow (see active_intent.py) ────────────────────────────────────────────────────────────────
# OFF by default: with it off, nothing in this block has any effect and every search behaves exactly as before. When on, it
# only acts on a signed-in owner's plain lead search that (a) a small GPT classifier call (intent_classifier.py) judges, from
# the MEANING of the request, to be a search for people with active demand or for relevant current discussions AND (b) has no
# explicit time range of the user's own, AND only while the Live Reddit links feature above is itself active (enabled, valid caps, valid in-flight limit).
ACTIVE_INTENT_ENABLED = os.getenv("ACTIVE_INTENT_ENABLED", "false").lower() in ("1", "true", "yes")
# The LIVE Reddit search window, in minutes (Active Intent only; the saved-post/Historical search does NOT use it and keeps its own
# time range): the live search is told this window and every returned post is date-verified against Reddit's own metadata. Unset or blank -> 30. A value
# that is not a plain positive integer (zero, negative, "abc", "2.5", "true", "1_500") is INVALID: it is stored as 0 here and
# the workflow stays off (fail closed, with a warning log) - it is never silently replaced. The upper bound
# (MAX_WINDOW_MINUTES = 10080, 7 days) lives in active_intent.py, which also fails closed above it. 1500 works as configured.
def _active_intent_window_minutes(raw):
    import re as _re
    text = "" if raw is None else str(raw).strip()
    if not text:
        return 30
    return int(text) if _re.fullmatch(r"[0-9]+", text) and int(text) > 0 else 0


ACTIVE_INTENT_WINDOW_MINUTES = _active_intent_window_minutes(os.getenv("ACTIVE_INTENT_WINDOW_MINUTES"))
# How long (seconds, from the moment the live branch starts) the answer waits for it before going on without it
# (default 30, at most 60; invalid -> 30). The live call itself is still bounded by REDDIT_LIVE_TIMEOUT_SECONDS; the date
# check against Reddit runs inside the same wait, and a branch that overruns it is left behind without losing the answer.
ACTIVE_INTENT_LIVE_WAIT_SECONDS = _live_pos_int("ACTIVE_INTENT_LIVE_WAIT_SECONDS", 30)
# The intent classifier's OWN daily budget (attempts per UTC day; separate from the Live links caps above). BOTH are required:
# unset, zero, negative, non-numeric or above the fixed ceilings (100000 / 1000, intent_classifier.py) = the classifier is off
# and Active Intent never starts (fail closed). Its timeout is per phase, in seconds (default 10).
ACTIVE_INTENT_CLASSIFIER_DAILY_CAP_GLOBAL = _live_pos_int("ACTIVE_INTENT_CLASSIFIER_DAILY_CAP_GLOBAL")
ACTIVE_INTENT_CLASSIFIER_DAILY_CAP_PER_OWNER = _live_pos_int("ACTIVE_INTENT_CLASSIFIER_DAILY_CAP_PER_OWNER")
ACTIVE_INTENT_CLASSIFIER_TIMEOUT_SECONDS = _live_pos_int("ACTIVE_INTENT_CLASSIFIER_TIMEOUT_SECONDS", 10)


# ── Hacker News (selectable platform, fetched LIVE from the public Algolia HN API; see hackernews_live.py) ──────────────
# OFF by default: with it off Hacker News is not offered ("Coming soon"), not searched, and every search behaves exactly as before.
# Fail closed: the flag must be an explicit true value AND every numeric setting below must be either unset or a plain integer in
# its range; a set-but-invalid value keeps Hacker News OFF (with a warning), it is never silently replaced.
def _hn_int(name, default, low, high):
    """(value, ok). Unset/blank -> (default, True); a plain integer in [low, high] -> (value, True); anything else -> (default, False)."""
    import re as _re
    text = os.getenv(name)
    text = "" if text is None else str(text).strip()
    if not text:
        return default, True
    if _re.fullmatch(r"[0-9]+", text) and low <= int(text) <= high:
        return int(text), True
    return default, False


_hn_timeout, _hn_ok1 = _hn_int("HN_FETCH_TIMEOUT_SECONDS", 12, 1, 60)         # hard overall deadline of ONE Hacker News fetch
_hn_pages, _hn_ok2 = _hn_int("HN_MAX_PAGES_PER_KEYWORD", 3, 1, 10)            # page cap per keyword
_hn_hits, _hn_ok3 = _hn_int("HN_HITS_PER_PAGE", 50, 1, 100)                   # Algolia hitsPerPage
HN_FETCH_TIMEOUT_SECONDS = _hn_timeout
HN_MAX_PAGES_PER_KEYWORD = _hn_pages
HN_HITS_PER_PAGE = _hn_hits
_hn_requested = os.getenv("HACKERNEWS_ENABLED", "false").strip().lower() in ("1", "true", "yes")
HACKERNEWS_ENABLED = bool(_hn_requested and _hn_ok1 and _hn_ok2 and _hn_ok3)
if _hn_requested and not HACKERNEWS_ENABLED:
    _logging.getLogger("flintel.config").warning(
        "HACKERNEWS_ENABLED is true but an HN_* setting is invalid (timeout 1-60, pages 1-10, hits 1-100): Hacker News stays OFF.")


# ── Signal report (signal_intel.py): classify the posts a search returned, show coverage. OFF by default (answers unchanged); "true" turns it on.
# Probe the configured MySQL sources (three bounded read-only aggregate SELECTs) when a search returns nothing, so the "why" is real.
# Off by default (fail-closed): index coverage of the publication column on the real MySQL tables is unverified. While off, MySQL
# coverage is reported as UNKNOWN, never as empty.
# Deployment identity. Only the value "staging" changes behaviour (it flips the default of TRENDING_KEYWORDS_ENABLED below); anything
# else, including unset, keeps the existing production behaviour exactly.
FLINTEL_ENV = os.getenv("FLINTEL_ENV", "").strip().lower()


def _parse_trending_enabled(raw, env):
    """TRENDING_KEYWORDS_ENABLED: the 12-hourly trending-keywords cycle (one LLM web-search call + one Google-discovery call + a search job).
    Explicit value wins: 1/true/yes/on enable, 0/false/no/off disable; an unrecognised value is IGNORED with a warning and the default applies.
    Default when unset: DISABLED when FLINTEL_ENV=staging, ENABLED otherwise (the pre-existing behaviour, so production is unchanged)."""
    default = env != "staging"
    if raw is None or not str(raw).strip():
        return default
    v = str(raw).strip().lower()
    if v in ("1", "true", "yes", "on"):
        return True
    if v in ("0", "false", "no", "off"):
        return False
    _logging.getLogger("flintel.config").warning(f"TRENDING_KEYWORDS_ENABLED={str(raw).strip()!r} ignored; default {default} applies.")
    return default


# Mark the SESSION cookie Secure (sent only over HTTPS). Off by default so existing deployments are unchanged; the staging preflight requires it, and any
# HTTPS deployment should set it. (The guest-identity cookie already sets Secure adaptively when the visitor arrives over HTTPS.)
SESSION_COOKIE_SECURE = os.getenv("SESSION_COOKIE_SECURE", "false").strip().lower() in ("1", "true", "yes", "on")
# (ROOT LANDING) KILL SWITCH, OFF by default. On: a signed-out visitor at "/" sees the /get-leads landing page (only while guest reports are active);
# the chat home's "back to chat" redirects and links go to /chat. Off: "/" and every redirect and link are exactly as before.
ROOT_LANDING_ENABLED = os.getenv("ROOT_LANDING_ENABLED", "false").strip().lower() in ("1", "true", "yes", "on")
# Host-header and cross-origin hardening, TRUSTED_HOSTS is unset by default; ORIGIN_CHECK_ENABLED is ON by default (the staging preflight requires both):
#   TRUSTED_HOSTS        comma list of hostnames this app answers to; any other Host header gets 400 (Starlette TrustedHostMiddleware). This also stops a
#                        hostile Host header from steering the Google OAuth redirect_uri, the billing return URL and every request.url-derived value.
#   ORIGIN_CHECK_ENABLED reject cross-site state-changing requests (Sec-Fetch-Site, else Origin vs Host; origin_guard.py). ON by default; set false to disable.
TRUSTED_HOSTS = os.getenv("TRUSTED_HOSTS", "").strip()
ORIGIN_CHECK_ENABLED = os.getenv("ORIGIN_CHECK_ENABLED", "true").strip().lower() in ("1", "true", "yes", "on")
# Failed-login throttle (login_throttle.py). ON by default (it only ever blocks after repeated FAILED logins; storage errors fail open).
def _int_env(name, default, lo):
    try:
        return max(lo, int(os.getenv(name, str(default)).strip()))
    except ValueError:
        return default
# Number of reverse proxies YOU control in front of the app. The client address is the Nth entry from the RIGHT of X-Forwarded-For (earlier entries are
# client-supplied and forgeable). 1 = one proxy (previous behaviour); 0 = ignore X-Forwarded-For and use the socket peer (app directly exposed).
TRUSTED_PROXY_HOPS = _int_env("TRUSTED_PROXY_HOPS", 1, 0)
LOGIN_RATE_LIMIT_ENABLED = os.getenv("LOGIN_RATE_LIMIT_ENABLED", "true").strip().lower() in ("1", "true", "yes", "on")
LOGIN_RATE_WINDOW_SECONDS = _int_env("LOGIN_RATE_WINDOW_SECONDS", 900, 60)
LOGIN_MAX_FAILURES_PER_ACCOUNT_IP = _int_env("LOGIN_MAX_FAILURES_PER_ACCOUNT_IP", 8, 1)
LOGIN_MAX_FAILURES_PER_IP = _int_env("LOGIN_MAX_FAILURES_PER_IP", 40, 1)
TRENDING_KEYWORDS_ENABLED = _parse_trending_enabled(os.getenv("TRENDING_KEYWORDS_ENABLED"), FLINTEL_ENV)
ZERO_RESULT_MYSQL_PROBE_ENABLED = os.getenv("ZERO_RESULT_MYSQL_PROBE_ENABLED", "false").strip().lower() in ("1", "true", "yes", "on")
SIGNAL_REPORT_ENABLED = os.getenv("SIGNAL_REPORT_ENABLED", "false").strip().lower() in ("1", "true", "yes", "on")
