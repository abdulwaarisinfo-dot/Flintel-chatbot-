"""
routes.py — all FastAPI route handlers for the Flintel web service,
extracted from index.py to keep that module to shared infrastructure  
and business logic. Imports `app` from index.py and registers every
route on it; index.py imports this module once, at the bottom, purely 
for its side effect of registering these routes.   
"""

import contextlib
import json
import re
import time
import threading
import logging
import uuid

from concurrent.futures import wait as _futures_wait   # <-- SCAN FIX step 4: non-blocking scan wait

from fastapi import Request, Form, BackgroundTasks
from fastapi.responses import RedirectResponse, JSONResponse
from fastapi.responses import StreamingResponse as _StarletteStreamingResponse   # (STREAM DISCONNECT FIX)
import inspect   # (STREAM DISCONNECT FIX)


_STOP_POLL_SECONDS = 1.0     # (STOP) how often a running stream re-reads the durable stop flag (the in-process event is instant)

# (RANGE POLL CAP) The most ADDITIONAL top-up polls (after the initial scan) a stream makes while it waits for more evidence on a
# search with an EXPLICIT time range (a typed range or an Active Intent window). Such a poll is a full rescan of the whole window
# (the range path deliberately skips the topic cache and the incremental scan state), so repeating it every ~2 s for up to
# RESPONSE_TIMEOUT only re-reads the same window. 3 polls ~ 6 s of extra wait for the collector to ingest. Searches WITHOUT a time
# range are not affected by this constant at all.
RANGE_SEARCH_MAX_EXTRA_POLLS = 3
# (NO-RESULTS RACE FIX) How many times a search that hit its time limit with NO evidence is left unanswered (so the late scan can fill
# the cache and a reload answers from it) before the honest "incomplete" answer is saved. Never a completed zero-result answer.
SCAN_TIMEOUT_DEFERRALS = 1


def _close_stream_generator_when_idle(gen):
    """(STREAM DISCONNECT FIX) Closes a streaming route's sync generator once
    no thread is executing it, so its `finally` runs (clear the busy flag,
    release/cancel the scan, release the turn lease). Runs in a short-lived
    thread because the generator may still be inside one step (e.g. a 2 s
    poll sleep) when the response ends; closing it then would raise
    "generator already executing". Nothing resumes it after the response
    has ended, so closing it once it is idle cannot race with the stream."""
    if not inspect.isgenerator(gen) or gen.gi_frame is None:
        return   # not a generator, or already finished (normal completion)

    def _closer():
        deadline = time.time() + 600
        while gen.gi_running and time.time() < deadline:
            time.sleep(0.05)
        try:
            gen.close()
        except Exception as exc:
            logging.getLogger("flintel-web").warning(f"Closing an abandoned answer stream failed: {exc}")
    threading.Thread(target=_closer, name="stream-closer", daemon=True).start()


class StreamingResponse(_StarletteStreamingResponse):
    """(STREAM DISCONNECT FIX) Starlette's StreamingResponse, plus: when the
    response ends — finished, failed, or cancelled because the browser
    disconnected — the route's sync generator is closed explicitly. Without
    this, after a disconnect Starlette left the generator suspended inside a
    reference cycle, so its `finally` only ran whenever Python's cyclic
    garbage collector happened to run: the owner's busy flag stayed set
    (blocking their next message with "Please wait…"), the scan was not
    cancelled, and the dropped research turn could not be picked up."""

    def __init__(self, content, *args, **kwargs):
        self._source_generator = content if inspect.isgenerator(content) else None
        super().__init__(content, *args, **kwargs)

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            if self._source_generator is not None:
                _close_stream_generator_when_idle(self._source_generator)

import post_login                                       # exact allowlist for the remembered post-sign-in path
import config                                          # <-- SCAN FIX step 4: live flag reads
import flintel
import google as google_search   # the new google.py module — needed here
    # for the Google-fallback stub-results read-back at RESPONSE_TIMEOUT
    # (mirrors index.py's own `import google as google_search` alias)
import website_intelligence
from logics import get_or_fetch_website_evidence, generate_keywords_for_website_request, acquire_scan, get_cached_topic_evidence, usable_cached_posts, cancel_scan, scan_in_progress_locally, done_scan_handle, matcher_for_kind, request_kind_note
from logics import smalltalk_reply   # (SMALL-TALK FAST PATH)
from logics import exploratory_target, exploratory_reply, scope_reply, is_confirmation, is_business_question, CHAT_UNAVAILABLE_REPLY   # (GROUNDED ANSWERS)
import answer_integrity
from answer_integrity import validate_plain_text   # (GATE 2) plain-text replies may not state time-dependent facts about the data
from logics import build_guidance_note   # (DATA-BACKED GUIDANCE)
from logics import platform_display_value   # (PLATFORM PERSISTENCE)
from logics import record_job_time_range, build_time_range_note   # (DATE/TIME)
from logics import enrich_no_results_answer   # (NO-RESULTS UI)
from logics import scan_incomplete_answer_envelope   # (NO-RESULTS RACE FIX)
from logics import freshness_enabled, enrich_freshness_answer   # (FRESHNESS DISCLOSURE)
from logics import enrich_signal_report, result_coverage_if_enabled, zero_result_coverage_for, enrich_search_mode, search_mode_scope, enrich_search_coverage   # (SIGNAL INTELLIGENCE)
import search_modes   # (SEARCH MODES) pure: mode normalisation, canonical URLs, merge, provenance
import signal_intel   # (GENERAL DISCOVERY) pure detector; not part of the stubbed `flintel` module
from logics import hackernews_only, hackernews_note   # (HACKER NEWS) no collector job for HN alone; honest per-platform status line
import os   # (DATE/TIME) DEFAULT_USER_TIMEZONE env var
import timerange   # (DATE/TIME)
import turn_finisher   # (STREAM LEASE) the stream holds its turn's lease while it runs
import turn_control    # (STOP) in-process stop signal of a running research turn
from index import get_user_chat_list, chat_exists, set_chat_platform   # (FAST NAVIGATION / FAST PATH)
from index import set_chat_research_offer   # (GROUNDED ANSWERS)
from logics import build_outreach_report, build_previous_results_router_block   # (OPTION A)
from logics import detect_offer_selection, parse_option_pick, offer_clarification_reply, _clean_stored_post   # (OPTION A GUARD)
from logics import find_offer_in_answer, mentions_previous_results, requests_new_research, previous_or_new_clarification   # (OPTION A GUARD)

from index import (
    app,
    templates,
    pwd_context,
    oauth,
    log,
    # config the routes read directly
    RESPONSE_TIMEOUT,
    STREAM_CHUNK_CHARS,
    STREAM_CHUNK_DELAY_SECONDS,
    MAX_KEYWORDS,                       # <-- FIX: was missing, caused NameError in search()
    MAX_ANALYSIS_EVIDENCE,              # <-- EVIDENCE-BUDGET: needed in stream_answer()
    MIN_ANALYSIS_EVIDENCE,              # <-- EVIDENCE-BUDGET: needed in stream_answer()
    # business logic
    normalize_topic_key,
    normalize_platform,
    normalize_platforms, supported_platforms, unsupported_requested,
    generate_fuzzy_keywords,
    enqueue_search_job,
    get_matched_signals,
    get_evidence_with_topup,            # <-- TOPIC EVIDENCE CACHE: needed in stream_answer()
    analyze_with_claude,
    _call_claude,
    classify_and_maybe_chat,
    resolve_unclear_topic,
    _extract_first_url,
    fetch_website_text,
    extract_keywords_from_website,
    append_to_chat_summary,
    _extract_claude_format,
    _extract_near_match_confidence,     # <-- CLOSEST-MATCHES TIER-3 REFINEMENT: needed in stream_answer()
    _NO_DATA_CLAUDE_FORMATS,
    _patch_post_urls_into_answer,
    build_time_scope,                   # (RECENCY) the message's effective publication window, for the answer checks
    time_scope_context,
    _usage_attribution,
    _usage_request_id,                  # (GUEST GATE) the per-request id that owns a guest reservation
    _inject_website_context_into_answer,
    _finalize_answer_and_results,       # <-- Bug 2b helper from index.py
    _resolved_request_note,             # <-- MULTI-TURN CONTEXT: needed in stream_answer()
    strict_intent_mode,                 # <-- STRICT INTENT MODE (config.STRICT_INTENT_MODE)
    strict_wait_done,                   # <-- STRICT wait/target rule (W2 + W3)
    get_scan_status,
    _elapsed_seconds,                   # <-- GOOGLE-FALLBACK POLLING FIX: needed in stream_answer()
    mark_google_fallback_triggered,     # <-- GOOGLE-FALLBACK POLLING FIX: needed in stream_answer()
    _trigger_google_fallback_search,    # <-- GOOGLE-FALLBACK POLLING FIX: needed in stream_answer()
    mark_search_progress_generated,     # <-- SEARCH-PROGRESS UI: needed in stream_answer()
    save_search_progress_to_chat,       # <-- SEARCH-PROGRESS UI: needed in stream_answer()
    record_scan_timeout,                # <-- NO-RESULTS RACE FIX: needed in stream_answer()
    get_current_user,
    _log_user_in,
    create_email_user,
    upsert_google_user,
    get_owner,
    generate_chat_title,
    create_chat_session,
    get_chat_session,
    get_user_chats,
    delete_chat_session,
    add_search_to_chat,
    add_chat_message_to_chat,
    save_signal_results_to_chat,
    save_claude_answer_to_chat,
    save_answer_for_gate,               # (GUEST GATE) compare-and-set answer save for gated guests
    save_last_website_context_to_chat,  # <-- WEBSITE INTELLIGENCE: needed in search()
    save_message_feedback,
    migrate_anon_chats_to_owner,
    peek_guest_id,                      # (GUEST GATE) this browser's guest id (never creates one)
    _read_guest_cookie,                 # (GUEST GATE) proves the browser really returned its signed identity cookie
    _set_on_latest_message,             # (GUEST GATE) stamps a running guest search when its owner signs in
    _is_owner_busy,
    _set_owner_busy,                    # <-- FIX: was missing, used in stream_answer()
    _clear_owner_busy,                  # <-- FIX: was missing, used in stream_answer()
    busy_scope_key,                     # (CONCURRENT CHATS) busy flag key = owner + chat
    count_owner_busy,                   # (CONCURRENT CHATS) owner-wide cap on running searches
    reserve_search_slot, store_is_degraded, start_lease_heartbeat, acquire_owner_busy, _release_search_slot, transfer_search_slot, clear_busy_flag_only,   # (CONCURRENT CHATS) atomic cap + per-chat flag
    mark_turn_cancelled, is_turn_cancelled, mark_turn_failed, finalize_pending_answer,   # (STOP) / (FAILED TURN)
    claim_scan_lease, mark_scan_done, clear_scan_lease, start_scan_lease_heartbeat, save_pending_answer, read_run_state,   # (WORKER-INDEPENDENT REFRESH)
    CANCEL_CANCELLED, CANCEL_ALREADY_CANCELLED, CANCEL_ALREADY_COMPLETE, CANCEL_NOT_FOUND,
    _fill_in_message_outputs,
    schedule_unfinished_turns,          # (NON-BLOCKING CHAT PAGE)
    CLAUDE_BLOCKED_FALLBACK_REPLY,
    CLAUDE_CLARIFY_FALLBACK_REPLY,
    CLAUDE_CHAT_FALLBACK_SYSTEM_PROMPT,
)
from database import users_collection  # <-- FIX: was missing, used in signup()/login()
from database import google_posts_collection  # <-- GOOGLE-FALLBACK POLLING FIX: needed in stream_answer()
from datetime import datetime, timezone, timedelta
from pymongo.errors import DuplicateKeyError
from config import URL_PROMPT_MERGE_ENABLED, URL_PROMPT_MAX_KEYWORDS, URL_PROMPT_MAX_PHRASES, URL_MERGED_MAX_PHRASES
import search_credits   # (SEARCH CREDITS) free-plan monthly search credits
import billing          # (BILLING) Lemon Squeezy checkout + webhook -> plan entitlements
import credit_cost      # (USAGE-BASED CREDITS) validates the router's effort/cost proposal; no LLM
import guest_gate       # (GUEST GATE) server-side limit on a visitor's genuine searches
import reddit_live       # (LIVE REDDIT LINKS) separate, unverified, disabled-by-default links; see reddit_live.py
import active_intent     # (ACTIVE INTENT) historical recent window + separate live candidates in one answer; OFF by default
import email_verification   # (EMAIL SIGN-UP) emailed 6-digit code before an account is created
import email_delivery
import uuid as _uuid
from jinja2 import pass_context   # (HOME UI) context-aware template helpers


# ─────────────────────────────────────────────────────────────────────────────
# WEBSITE INTELLIGENCE — module-level helpers/constants shared by both
# search() (BEHAVIOR 1/2/3 + the vague follow-up reuse feature) and
# stream_answer() (the website_only streaming branch). Additive only —
# nothing here changes any existing route's behavior on its own.
# ─────────────────────────────────────────────────────────────────────────────

# (VAGUE WEBSITE FOLLOW-UP REUSE — LOOSENED, FIX 3) Last-resort Python
# backup for a router "chat"/"clarify" turn with NO url in the message,
# used ONLY when the router itself didn't already flag reuse via
# use_website_context/website_topic_relation — that addendum rule in
# CLAUDE_ROUTER_WEBSITE_CONTEXT_ADDENDUM (logics.py) is now the PRIMARY
# signal, since it can actually understand arbitrary phrasing the way a
# fixed regex never can.
#
# This backup used to require a positive keyword match (reddit/posts/
# reviews/etc.) and so silently missed any other phrasing ("mujhe iske
# baare mein aur batao", "kya log ispar bura bol rahe hain"). It now
# DEFAULTS TO REUSE and only turns reuse OFF on two negative/"opposite"
# signals:
#   1. _WEBSITE_FOLLOWUP_SMALLTALK_RE — the message is pure small talk
#      with nothing else in it (a bare "hi"/"thanks"/"ok" etc.). Genuine
#      chit-chat must never silently reuse a saved website's keywords —
#      this preserves the original small-talk exclusion.
#   2. _WEBSITE_FOLLOWUP_NEW_TOPIC_RE — the message itself signals a
#      switch to something else ("instead", "a different topic", "alag
#      topic", "naya brand", "ignore that website", etc.).
# Anything else, in any phrasing/language, now defaults to reuse.
_WEBSITE_FOLLOWUP_SMALLTALK_RE = re.compile(
    r"^\s*(hi+|hello+|hey+|salaam\w*|assalam\w*|thanks?|thank\s*you|shukriya|"
    r"ok(?:ay)?|bye+|good\s*(?:morning|afternoon|evening|night)|yes|yeah|"
    r"no|haan|nahi|theek\s*hai)\s*[.,!?]*\s*$",
    re.IGNORECASE,
)
_WEBSITE_FOLLOWUP_NEW_TOPIC_RE = re.compile(
    r"\b(instead|different\s+(?:topic|brand|business|industry)|another\s+"
    r"(?:topic|brand|business)|switch(?:ing)?\s+to|not\s+about|forget\s+"
    r"(?:that|it|the\s+website)|ignore\s+(?:that|the)\s+website|alag\s+topic|"
    r"dusra\s+topic|dusri\s+company|kisi\s+aur|naya\s+topic|naye\s+topic|"
    r"new\s+topic|new\s+brand)\b",
    re.IGNORECASE,
)


# (POST-REFERENCE FEATURE, FIX 4) Detects a message that references a
# specific post by its NUMBER or POSITION ("number 3", "post #2", "pehla
# wala", "us doosre wale ke baare mein", "last wala") — English + Roman
# Urdu, digits or ordinal words. This is only a GATE (should we even
# bother looking up the last search's posts?) — the actual number/
# position is resolved separately by _extract_referenced_post_number()
# below, and the router prompt still makes the final call on whether
# this is really a reference-to-previous-result follow-up.
_POST_REFERENCE_RE = re.compile(
    r"\b(?:number|no\.?|#)\s*\d+\b"
    r"|\b\d+\s*(?:number|wala|walay|waali)\b"
    r"|\bpost\s*#?\s*\d+\b"
    r"|\b(?:pehl[ae]i?|first|doosr[ae]?|dusr[ae]?|second|tees?r[ae]?|tisr[ae]?|third|"
    r"chauth[ae]i?|fourth|paanchw[ae]|panchw[ae]|fifth|aakhri|akhri|last)\b",
    re.IGNORECASE,
)

# Ordinal-word -> 1-based position, English + common Roman Urdu spellings.
# Only used as a fallback when no explicit digit ("number 3", "post #2")
# is present in the message.
_POST_ORDINAL_WORDS = {
    "first": 1, "pehla": 1, "pehle": 1, "pehli": 1,
    "second": 2, "doosra": 2, "dusra": 2, "doosre": 2, "dusre": 2,
    "third": 3, "teesra": 3, "tisra": 3, "teesre": 3, "tisre": 3,
    "fourth": 4, "chautha": 4, "chauthi": 4, "chauthe": 4,
    "fifth": 5, "paanchwa": 5, "panchwa": 5, "paanchwe": 5, "panchwe": 5,
}


def _extract_referenced_post_number(query: str, total: int):
    """Best-effort: pulls the specific 1-based post number the user means
    out of their message, or None if it can't be confidently resolved
    (caller then falls back to handing Claude the WHOLE numbered list —
    see _build_referenced_post_context()). Tries explicit digits first
    ("number 3", "post #2", "3 number wala"), then ordinal words (English
    + Roman Urdu), then "aakhri"/"last" (resolved against `total`, the
    actual count of posts available, so it can never point past the end
    of the list)."""
    q = (query or "").lower()
    m = (
        re.search(r"\b(?:number|no\.?|#)\s*(\d+)\b", q)
        or re.search(r"\b(\d+)\s*(?:number|wala|walay|waali)\b", q)
        or re.search(r"\bpost\s*#?\s*(\d+)\b", q)
    )
    if m:
        return int(m.group(1))
    for word, num in _POST_ORDINAL_WORDS.items():
        if re.search(rf"\b{word}\b", q):
            return num
    if total and re.search(r"\b(?:aakhri|akhri|last)\b", q):
        return total
    return None


def _get_last_search_message_posts(chat: dict):
    """(POST-REFERENCE FEATURE, FIX 4) Walks this chat's messages
    newest-first looking for the most recent SEARCH-type message
    (message_type != "chat") that both has a saved claude_answer AND
    that answer actually contains posts — reading straight from
    chats_collection (via the already-fetched `chat` dict), never from
    the rolling `summary`, since the summary never keeps individual
    post title/link/sentiment data (that's the whole bug this fix
    exists to close).

    Flattens platforms[].posts[] (source_list format) or every subject's
    platforms[].posts[] (comparison format) into ONE list, renumbered
    1..N in the order posts actually appear on the page, top to bottom,
    across every platform section — DELIBERATELY not the same numbering
    as each platform section's own "Post 1/2/3..." UI label (which
    resets per platform, see chat.html/index.html's buildPostBlock()),
    since a single flat, chat-wide numbering is what lets one "number 3"
    resolve unambiguously in the common single-platform case, and
    degrades gracefully to "hand Claude the whole list" otherwise (see
    _build_referenced_post_context()).

    Skips past a search message with no usable posts (e.g. a genuine
    no_results answer) to an OLDER one that has them, so "number 3"
    after a later, unrelated chat aside still resolves against the last
    message that actually showed numbered posts. Returns None if no
    message in this chat ever had any — callers must treat that as
    "nothing to inject," never fabricate posts."""
    for msg in reversed((chat or {}).get("messages") or []):
        if msg.get("message_type") == "chat":
            continue
        answer = msg.get("claude_answer")
        if not answer:
            continue
        try:
            cleaned = answer.strip()
            if cleaned.startswith("```"):
                cleaned = cleaned.strip("`").strip()
                cleaned = re.sub(r"^json\s*", "", cleaned, flags=re.IGNORECASE).strip()
            data = json.loads(cleaned)
        except (ValueError, TypeError):
            continue
        if not isinstance(data, dict):
            continue

        platform_lists = []
        if data.get("format") == "source_list":
            platform_lists = [data.get("platforms")]
        elif data.get("format") == "comparison":
            subjects = data.get("subjects") or []
            platform_lists = [s.get("platforms") for s in subjects if isinstance(s, dict)]

        flat = []
        for platforms in platform_lists:
            for platform_entry in (platforms or []):
                if not isinstance(platform_entry, dict):
                    continue
                for post in (platform_entry.get("posts") or []):
                    if not isinstance(post, dict):
                        continue
                    flat.append({
                        "number": len(flat) + 1,
                        "platform": platform_entry.get("platform"),
                        "title": post.get("title"),
                        "source": post.get("source"),
                        "summary": post.get("summary"),
                        "sentiment": post.get("sentiment"),
                        "link": post.get("link"),
                    })

        if flat:
            return flat
        # This message parsed fine but had no posts (e.g. no_results) —
        # keep looking further back rather than stopping here.

    return None


def _get_latest_search_result(chat: dict):
    """(OPTION A — REUSE PREVIOUS RESULTS) The NEWEST search-type message in
    this chat that has a saved answer, with the posts that answer showed —
    numbered, titled and linked exactly as stored, plus each post's stored
    text from msg["results"] (matched by URL) as evidence. Returns None when
    the chat has no answered search. Never looks further back than the newest
    answered search: Option A is about the result the user just saw."""
    for msg in reversed((chat or {}).get("messages") or []):
        if msg.get("message_type") == "chat":
            continue
        if not msg.get("claude_answer"):
            return None
        posts = _get_last_search_message_posts({"messages": [msg]}) or []
        texts, dates = {}, {}
        for r in msg.get("results") if isinstance(msg.get("results"), list) else []:
            if isinstance(r, dict) and isinstance(r.get("post_url"), str) and isinstance(r.get("post_text"), str):
                texts[r["post_url"]] = r["post_text"]
            if isinstance(r, dict) and isinstance(r.get("post_url"), str) and r.get("published_at"):
                dates[r["post_url"]] = r["published_at"]     # (DATE/TIME) original publication time
        # identity fields only from the stored record, every field a safe type
        posts = [_clean_stored_post(dict(post, post_text=texts.get(post.get("link"), "")
                                         if isinstance(post.get("link"), str) else "",
                                         published_at=dates.get(post.get("link"))
                                         if isinstance(post.get("link"), str) else None), i)
                 for i, post in enumerate(posts)]
        # the offer is looked for in every field the answer displays
        # (followup_question, business_insight, executive_summary, conclusion, …)
        offered, offer = find_offer_in_answer(msg["claude_answer"])
        return {"message": msg, "posts": posts, "offered": offered, "offer": offer,
                "original_query": msg.get("resolved_query") or msg.get("query") or ""}
    return None



def _request_timezone(request, form_tz=None) -> str:
    """(DATE/TIME) The user's IANA timezone: the browser's (sent with the form,
    validated, remembered in the session), else the session's, else
    config.DEFAULT_USER_TIMEZONE (Asia/Karachi). Never the server's own zone."""
    try:
        if isinstance(form_tz, str) and timerange.is_valid_tz(form_tz.strip()):
            request.session["tz"] = form_tz.strip()
            return form_tz.strip()
        saved = request.session.get("tz")
        if isinstance(saved, str) and timerange.is_valid_tz(saved):
            return saved
    except Exception:
        pass
    configured = getattr(config, "DEFAULT_USER_TIMEZONE", None) or os.getenv("DEFAULT_USER_TIMEZONE")
    return configured if timerange.is_valid_tz(configured) else timerange.DEFAULT_TZ


def _chat_platform_display(chat: dict) -> str:
    """(PLATFORM PERSISTENCE) The dropdown value this chat's page opens with."""
    saved = (chat or {}).get("selected_platform")
    if isinstance(saved, str) and saved:
        return platform_display_value(saved)
    for msg in reversed((chat or {}).get("messages") or []):
        if msg.get("message_type") != "chat" and msg.get("targeting_platform"):
            return platform_display_value(msg["targeting_platform"])
    return "All Platforms"

def _chat_unsearched_platforms(chat: dict) -> list:
    """(COMING SOON) Platforms the chat's latest search was asked for but did not cover. Only known labels are returned."""
    saved = (chat or {}).get("unsearched_platforms")
    known = ("X / Twitter", "LinkedIn", "Facebook")
    return [p for p in saved if p in known] if isinstance(saved, list) else []


def _save_plain_reply_and_redirect(chat_id: str, owner_key: str, query: str, answer: str):
    """(OPTION A) Saves a plain (non-search) reply in the chat and redirects to
    it — no search message, no search job. Best-effort, like the chat branch."""
    redirect_chat_id = None
    try:
        add_chat_message_to_chat(chat_id, owner_key, query, answer)
        try:
            append_to_chat_summary(chat_id, owner_key, query, answer)
        except Exception as exc:
            log.warning(f"Updating chat summary failed for chat_id={chat_id}: {exc}")
        redirect_chat_id = chat_id
    except Exception as exc:
        log.warning(f"Saving reply failed for query={query!r}: {exc}")
    return RedirectResponse(url=f"/chat/{redirect_chat_id}" if redirect_chat_id else chat_home_url(), status_code=303)


OPTION_A_DISABLED_REPLY = ("Drafting outreach notes from the earlier results isn't available in this version, so I haven't "
                           "generated anything. You can run a new search, or open any result's source link to read the post.")


def _option_a_enabled() -> bool:
    """(PILOT SAFETY) Option A (outreach notes from the previous result) is OFF unless config.OPTION_A_ENABLED is set; read live."""
    return bool(getattr(config, "OPTION_A_ENABLED", False))


def _checked_chat_reply(text: str) -> str:
    """(GATE 2) A model-written plain-text reply may not state a time-dependent fact about Flintel's data (answer_integrity.
    validate_plain_text). If nothing is left, the fixed unavailable reply is used. Fixed, server-written replies are not
    passed through here."""
    checked = validate_plain_text(text)
    return checked if (checked or "").strip() else CHAT_UNAVAILABLE_REPLY


def _build_referenced_post_context(flat_posts: list, query: str):
    """Turns the flattened, numbered post list from
    _get_last_search_message_posts() into the "Referenced post data"
    text block injected into the router/chat call's user_message. When
    the message's number/position can be confidently resolved AND is in
    range, hands Claude ONLY that one post's real data — title, link,
    sentiment, everything already grounded, nothing invented. Otherwise
    (ambiguous phrasing, or a number Flintel can't confidently resolve)
    hands Claude the WHOLE numbered list so it can reconcile "number 3"
    itself using the router-prompt rule (CLAUDE_ROUTER_SYSTEM_PROMPT,
    "2. chat" section) — never guesses on Flintel's own side which post
    was meant."""
    number = _extract_referenced_post_number(query, total=len(flat_posts))
    if number is not None and 1 <= number <= len(flat_posts):
        post = flat_posts[number - 1]
        return (
            f"The user is referring to post number {number} from the results you "
            f"last showed them. Its real data (use this, not general knowledge):\n"
            f"{json.dumps(post, ensure_ascii=False)}"
        )
    return (
        "The user referenced a specific numbered/positioned post, but Flintel "
        "couldn't confidently resolve which exact number they mean from the "
        "message alone — here is the full numbered list of posts from the last "
        "search results shown to them, in the order they appeared on the page:\n"
        f"{json.dumps(flat_posts, ensure_ascii=False)}"
    )


def _evidence_to_structured_summary(se):
    """(WEBSITE INTELLIGENCE CACHE) Adapts the flat `structured_evidence`
    dict returned by get_or_fetch_website_evidence()/logics.py into the
    SAME {"overview": ..., "sections": [{"title": ..., "bullets": [...]}]}
    shape website_intelligence.format_structured_summary_for_answer() (and
    the chat.html frontend rendering website_context) already expect
    elsewhere in this file (from extract_keywords_from_website()'s own
    "structured_summary" field) — `sections` is a LIST of
    {title, bullets} dicts, not a dict keyed by title. No section is added
    unless it actually has at least one bullet to show. `pricing` is
    joined into a plain string if it comes back as a list, so it never
    renders as a Python repr. Returns None if nothing usable was found at
    all."""
    if not se:
        return None

    overview = se.get("value_proposition") or se.get("business") or ""
    sections = []

    products_services = (se.get("products_services") or [])[:5]
    if products_services:
        sections.append({"title": "What they offer", "bullets": products_services})

    who_bullets = []
    target_customer = se.get("target_customer")
    if target_customer:
        who_bullets.append(f"Target customer: {target_customer}")
    pricing = se.get("pricing")
    if isinstance(pricing, list):
        pricing = ", ".join(p for p in pricing if isinstance(p, str) and p.strip())
    if pricing:
        who_bullets.append(f"Pricing: {pricing}")
    if who_bullets:
        sections.append({"title": "Who it's for & pricing", "bullets": who_bullets})

    features = (se.get("features") or [])[:4]
    if features:
        sections.append({"title": "Notable", "bullets": features})

    if not overview and not sections:
        return None

    return {"overview": overview, "sections": sections}


def _build_website_context_summary(ctx):
    """Router ko dene ke liye saved website context ka chhota text."""
    if not ctx:
        return None
    parts = [f"URL: {ctx.get('url')}"]
    if ctx.get("business"):
        parts.append(f"Business: {ctx['business']}")
    kws = [k for k in (ctx.get("keywords") or []) if isinstance(k, str)][:8]
    if kws:
        parts.append("Saved keywords: " + ", ".join(kws))
    return "\n".join(parts)


def _build_website_note(ctx, mode):
    """Analysis ke extra_context ke liye note. mode: own | related | unrelated"""
    ctx = ctx or {}
    biz = ctx.get("business") or ctx.get("url") or "their website"
    if mode == "own":
        return (
            f"Note: the user previously shared their own website ({biz}). This request is about "
            f"their own business/niche, so read the posts as leads/market signals relevant to that "
            f"business. If genuinely supported, business_insight may explain how these posts relate to it."
        )
    if mode == "related":
        return (
            f"Note: the user's own website ({biz}) was shared earlier in this chat. This request is about "
            f"a specific topic connected to it — keep the analysis focused on that topic only."
        )
    return (
        f"Note: the user's own website ({biz}) was shared earlier in this chat, but THIS request's topic "
        f"has no direct connection to their niche. Begin the first sentence of the answer's "
        f"executive_summary (or the \"message\" field for no_results) with one short note, in the same "
        f"language style the user wrote in, saying: you checked their website, this topic isn't directly "
        f"connected to their niche, but you're sharing these posts anyway in case they're useful. Do not "
        f"treat the posts as leads for their business."
    )


def _merge_unique(primary, secondary, limit):
    """Do string lists ko merge karta hai: primary pehle, phir secondary;
    case-insensitive dedupe; limit tak."""
    out, seen = [], set()
    for lst in (primary, secondary):
        for item in (lst or []):
            if not isinstance(item, str):
                continue
            clean = item.strip()
            key = clean.lower()
            if not clean or key in seen:
                continue
            seen.add(key)
            out.append(clean)
            if len(out) >= limit:
                return out
    return out


# ─────────────────────────────────────────────────────────────────────────────
# (SEARCH CREDITS) Helpers for POST /search. With the kill switch on,
# _credit_store() is None and search() runs its pre-credit code unchanged.
# ─────────────────────────────────────────────────────────────────────────────

def _credit_store():
    return search_credits.default_store()


def _format_credit_reset(request, resets_at) -> str:
    try:
        from zoneinfo import ZoneInfo
        local = resets_at.astimezone(ZoneInfo(_request_timezone(request)))
        hour = local.strftime("%I").lstrip("0") or "12"
        return f"{local.strftime('%b')} {local.day}, {hour}:{local.strftime('%M %p')}"
    except Exception:
        return resets_at.strftime("%Y-%m-%d %H:%M UTC")


def _delete_empty_chat(owner_key, chat_id, request):
    """Only an empty chat (no messages) created for a denied request."""
    if not owner_key or not chat_id:
        return
    try:
        from index import chats_collection as _chats
        result = _chats.delete_one({"chat_id": chat_id, "owner_key": owner_key, "messages": {"$size": 0}})
        if result.deleted_count and request.session.get("active_chat_id") == chat_id:
            request.session.pop("active_chat_id", None)
    except Exception as exc:
        log.warning(f"Empty-chat cleanup failed for chat_id={chat_id}: {exc}")


# ─────────────────────────────────────────────────────────────────────────────
# (GUEST GATE) A visitor who is not signed in may complete GUEST_SEARCH_LIMIT genuine searches
# (guest_gate.py). The denial values are authoritative for the browser, which opens exactly one
# popup from them — never from a status code alone:
#   X-Flintel-Denial: guest-auth-required   403  guest used the allowance  -> sign-up / sign-in modal
#   X-Flintel-Denial: credits-exhausted     429  signed-in user, no credits -> upgrade modal (unchanged)
#   X-Flintel-Denial: guest-search-in-progress / guest-gate-unavailable      -> inline message only
# ─────────────────────────────────────────────────────────────────────────────
GUEST_AUTH_MESSAGE = "You've used your free credits. Create your free account to continue."
GUEST_BUSY_MESSAGE = "Your first search is still finishing. It will appear in your conversation as soon as it is ready."
GUEST_IDENTITY_MESSAGE = ("We couldn't confirm your browser's session. Please make sure cookies are enabled, "
                          "refresh the page and try again.")
GUEST_UNAVAILABLE_MESSAGE = "Searching is temporarily unavailable. Please try again in a moment."


def _guest_reserve(request, owner_key, topic_key, chat_id=None, cost=None, cost_reason=None, routed=None):
    """(token, denial). token: the reservation owned by this request (None when the gate does not apply).
    denial: a guest_gate.Decision to answer with, or None. Called right before a genuine search is accepted
    (before its credit reservation / job enqueue). Fails closed if the gate store is unavailable.
    (GUEST CREDITS) The search's cost is bound to the reservation here, BEFORE anything is enqueued: `cost` when the caller
    already decided it (the credited path), otherwise - only for an eligible guest with the gate on - the routed cost from
    guest_gate.routed_cost(routed). If that cannot be decided the search is refused as unavailable (nothing reserved)."""
    try:
        owner = owner_key or get_owner(request)[0]
    except Exception as exc:
        log.warning(f"Guest gate: owner lookup failed (not applied): {exc}")
        return None, None
    if not guest_gate.is_guest_owner(owner):
        return None, None
    try:
        gate = guest_gate.default_gate()
    except Exception as exc:
        log.warning(f"Guest gate unavailable: {type(exc).__name__}")
        return None, guest_gate.Decision(guest_gate.UNAVAILABLE)
    if gate is None:
        return None, None
    if not _guest_identity_confirmed(request, owner):
        return None, guest_gate.Decision(guest_gate.IDENTITY)
    if cost is None and routed is not None:
        try:
            routed_decision = guest_gate.routed_cost(routed)
            cost, cost_reason = routed_decision.cost, routed_decision.reason
        except Exception as exc:
            log.warning(f"Guest gate: the routed cost could not be decided ({type(exc).__name__}); search refused, nothing reserved")
            return None, guest_gate.Decision(guest_gate.UNAVAILABLE)
    token = _usage_request_id() or _uuid.uuid4().hex
    decision = gate.reserve(owner, token, topic_key, chat_id, cost=cost, cost_reason=cost_reason)
    if decision.kind != guest_gate.ALLOW:
        return None, decision
    if decision.resumed:
        return None, None       # a retry of a search that is still being worked on: the original request owns the reservation
    return token, None


def _guest_identity_confirmed(request, owner):
    """Fail closed: a guest search is only admitted when the browser really returned the signed identity cookie
    for THIS id. A browser that refuses or drops cookies would otherwise get a brand-new identity — and a fresh
    allowance — on every request. (The denial response itself sets the cookie, so a normal visitor is fine on the
    next attempt.) Tampered / missing cookies never reach the gate store."""
    try:
        return _read_guest_cookie(request) == owner
    except Exception:
        return False


def _guest_bind_cost(owner_key, token, cost):
    """(GUEST CREDITS) After the credit reservation: the gate counts THIS cost when the answer completes (the credit store's
    stored charge wins over the value passed at reserve time). No token / no cost: nothing. Never raises."""
    if not token or not cost:
        return
    try:
        gate = guest_gate.default_gate()
        if gate is not None:
            gate.bind_cost(owner_key, token, cost)
    except Exception as exc:
        log.warning(f"Guest gate cost binding skipped: {type(exc).__name__}")


def _gate_owner(request, owner_key):
    try:
        return owner_key or get_owner(request)[0]
    except Exception:
        return None


def _guest_release(owner_key, token):
    """Frees this request's guest reservation (nothing is counted). No-op without a token."""
    if token:
        guest_gate.on_search_incomplete(owner_key, token)


def _guest_gate_denial_response(request, decision, query, owner_key=None, cleanup_chat=None):
    """The response for a search the guest gate refused. 403 guest-auth-required opens the sign-up modal;
    busy / unavailable are plain inline messages (neither popup)."""
    if cleanup_chat and owner_key:
        _delete_empty_chat(owner_key, cleanup_chat, request)
    if decision.kind == guest_gate.AUTH_REQUIRED:
        status_code, denial, message, headers = 403, "guest-auth-required", GUEST_AUTH_MESSAGE, {}
    elif decision.kind == guest_gate.BUSY:
        status_code, denial, message, headers = 409, "guest-search-in-progress", GUEST_BUSY_MESSAGE, {}
    elif decision.kind == guest_gate.IDENTITY:
        status_code, denial, message, headers = 403, "guest-identity-required", GUEST_IDENTITY_MESSAGE, {}
    else:
        status_code, denial, message, headers = 503, "guest-gate-unavailable", GUEST_UNAVAILABLE_MESSAGE, {"Retry-After": "30"}
    headers = {**headers, "X-Flintel-Denial": denial}
    chats_safe = []
    try:
        owner = owner_key or get_owner(request)[0]
        chats_safe = get_user_chat_list(owner)
    except Exception as exc:
        log.warning(f"Chat lookup failed while rendering a guest-gate response: {exc}")
    return templates.TemplateResponse(
        request,
        "index.html",
        {
            "error": message,
            "denial": denial,
            "query": query,
            "user": get_current_user(request),
            "chats": chats_safe,
            "chat_id": request.session.get("active_chat_id"),
            "guest_gate_state": "auth_required" if decision.kind == guest_gate.AUTH_REQUIRED else None,
        },
        status_code=status_code,
        headers=headers,
    )


def _guest_gate_precheck(request, query, owner_key, cleanup_chat):
    """Optimization only (read-only): refuses an already-used / busy guest before the costly website fetch and
    keyword work. The atomic reserve at acceptance stays the only authority. None means "go on"."""
    try:
        owner = owner_key or get_owner(request)[0]
        if not guest_gate.is_guest_owner(owner):
            return None
        gate = guest_gate.default_gate()
        if gate is None:
            return None
        if not _guest_identity_confirmed(request, owner):
            return _guest_gate_denial_response(request, guest_gate.Decision(guest_gate.IDENTITY), query, owner,
                                               cleanup_chat=cleanup_chat)
        decision = gate.peek(owner)
    except Exception as exc:
        log.warning(f"Guest gate precheck skipped: {exc}")
        return None
    if decision.kind == guest_gate.ALLOW:
        return None
    return _guest_gate_denial_response(request, decision, query, owner, cleanup_chat=cleanup_chat)


def _guest_stop_events(chat_id, owner_key, topic_key, verdict, gate_key, token=None):
    """SSE events for a search the gate stopped before / instead of delivering its answer. ABANDON / DISCARD: a newer search
    owns the reservation (or the allowance is used) - the explicit superseded notice is saved so the turn finishes,
    and nothing from the superseded run is saved or shown. DEFER: the gate store is unavailable - nothing is saved,
    the turn stays pending for a later retry."""
    if verdict == guest_gate.WAIT:
        # Another runner (a first tab, a retry, the worker) is generating this very answer: no second model call.
        # Wait for its stored answer (bounded) and replay it; the page's own reconnect logic covers a longer wait.
        deadline = time.time() + RESPONSE_TIMEOUT
        while time.time() < deadline:
            try:
                fresh = get_chat_session(chat_id, owner_key)
                row = next((m for m in reversed((fresh or {}).get("messages") or []) if m.get("topic_key") == topic_key), None)
            except Exception as exc:
                log.warning(f"Polling for the running guest answer failed for topic_key={topic_key}: {exc}")
                row = None
            if row and row.get("claude_answer"):
                yield f"data: {json.dumps({'delta': row['claude_answer']})}\n\n"
                yield f"data: {json.dumps({'done': True, 'results': row.get('results') or [], **_guest_done_extra(gate_key, chat_id)})}\n\n"
                return
            time.sleep(1)
        yield f"data: {json.dumps({'error': 'still working'})}\n\n"
    elif verdict in (guest_gate.ABANDON, guest_gate.DISCARD):
        note = guest_gate.superseded_answer()
        stored = None
        try:
            # compare-and-set: the notice can never overwrite an answer another runner already stored
            if save_answer_for_gate(chat_id, owner_key, topic_key, note, gate_key, token):
                save_signal_results_to_chat(chat_id, owner_key, topic_key, [])
            else:
                stored = True
        except Exception as exc:
            log.warning(f"Saving the superseded-search notice failed for topic_key={topic_key}: {exc}")
        if stored:                          # a real answer won meanwhile: show that one, never the notice
            yield from _guest_stop_events(chat_id, owner_key, topic_key, guest_gate.WAIT, gate_key, token)
            return
        yield f"data: {json.dumps({'delta': note})}\n\n"
        yield f"data: {json.dumps({'done': True, 'results': [], **_guest_done_extra(gate_key, chat_id)})}\n\n"
    else:
        yield f"data: {json.dumps({'error': 'temporarily unavailable'})}\n\n"


def _guest_is_gated(gate_key, token) -> bool:
    """True for a search the guest gate governs (a guest identity with a request token, gate on)."""
    return bool(token) and guest_gate.is_guest_owner(gate_key) and guest_gate.default_gate() is not None


def _guest_done_extra(owner_key, chat_id):
    """Extra fields for the stream's final `done` event: tells the page the guest has now used the allowance so
    it opens the sign-up modal AFTER the answer is shown. Read-only; any error means no flag."""
    return {"guest_gate": "auth_required"} if guest_gate.auth_required_for(owner_key, chat_id) else {}


def _credit_decision_response(request, decision, query, owner_key=None, cleanup_chat=None):
    """Turn a search_credits.Decision into the route's response. Denials are
    HTTP 429 / 503 with X-Flintel-Denial; duplicate and reconciliation answers
    reuse the existing 200 state-card (busy-decline) path."""
    kind = decision.kind
    if kind in ("done", "redirect"):
        return RedirectResponse(url=f"/chat/{decision.chat_id}" if decision.chat_id else chat_home_url(), status_code=303)
    if kind in ("exhausted", "unavailable") and decision.cleanup_ok and cleanup_chat:
        _delete_empty_chat(owner_key, cleanup_chat, request)
    status_code, headers, denial = 200, {}, None
    if kind == "exhausted":
        message = search_credits.EXHAUSTED_MESSAGE.format(reset=_format_credit_reset(request, decision.resets_at))
        retry_after = max(1, int((decision.resets_at - datetime.now(timezone.utc)).total_seconds()))
        status_code, denial = 429, "credits-exhausted"
        headers = {"X-Flintel-Denial": denial, "Retry-After": str(retry_after)}
        try:
            if guest_gate.is_guest_owner(owner_key or get_owner(request)[0]):
                # (GUEST GATE) the existing contract (429 + credits-exhausted) is unchanged, but the server says
                # WHO was denied, so a visitor who is not signed in is sent to sign-up and never to the upgrade popup
                headers["X-Flintel-Audience"] = "guest"
        except Exception:
            pass
    elif kind == "unavailable":
        message = search_credits.UNAVAILABLE_MESSAGE
        status_code, denial = 503, "credit-store-unavailable"
        headers = {"X-Flintel-Denial": denial, "Retry-After": "30"}
    elif kind == "reconciliation":
        message = decision.message or search_credits.RECONCILIATION_MESSAGE
    else:
        message = decision.message or search_credits.IN_FLIGHT_MESSAGE
    chats_safe = []
    try:
        if owner_key:
            chats_safe = get_user_chat_list(owner_key)
    except Exception as exc:
        log.warning(f"Chat lookup failed while rendering a credit response: {exc}")
    return templates.TemplateResponse(
        request,
        "index.html",
        {
            "error": message,
            "denial": denial,
            "query": query,
            "user": get_current_user(request),
            "chats": chats_safe,
            "chat_id": request.session.get("active_chat_id"),
        },
        status_code=status_code,
        headers=headers,
    )


def _run_credited_search(request, store, rid, query, topic_key, owner_key, owner_type, active_chat_id,
                         form_chat_id, keywords, targeting_platform, message_kwargs, expects_job,
                         time_range_obj=None, after_save=None, routed=None):
    """The accepted-search path with credits: resolve the chat first (its id is
    recorded on the reservation), reserve, claim, enqueue only after the claim
    matched, then save the message. Never enqueues after a rejected reservation."""
    try:
        if not owner_key:
            owner_key, owner_type = get_owner(request)
        active_chat_id = active_chat_id or form_chat_id or request.session.get("active_chat_id")
        if not active_chat_id or not get_chat_session(active_chat_id, owner_key):
            active_chat_id = create_chat_session(owner_key, owner_type, title=generate_chat_title(query))
        request.session["active_chat_id"] = active_chat_id
    except Exception as exc:
        log.warning(f"Chat resolution failed before the credit reservation: {exc}")
        return _credit_decision_response(request, search_credits.Decision("unavailable"), query, owner_key)
    rid = rid or search_credits.request_id(owner_key, None)   # lookup failed earlier: a fresh, non-deduplicated id

    # (GUEST GATE) a visitor who is not signed in: reserve the one genuine search BEFORE any credit is
    # reserved or job queued. Refused -> nothing is charged or enqueued.
    cost = credit_cost.select_cost(routed)               # (USAGE-BASED CREDITS) also the cost a guest's completed answer counts
    guest_token, guest_denial = _guest_reserve(request, owner_key, topic_key, active_chat_id, cost=cost.cost,
                                               cost_reason=cost.reason)
    if guest_denial is not None:
        return _guest_gate_denial_response(request, guest_denial, query, owner_key, cleanup_chat=active_chat_id)

    def _enqueue(credit_request_id):
        result = enqueue_search_job(topic_key, keywords, targeting_platform, credit_request_id=credit_request_id,
                                    attribute=search_credits.job_attribution_enabled())
        if time_range_obj is not None:
            try:
                record_job_time_range(topic_key, time_range_obj)   # (DATE/TIME) best-effort hint
            except Exception as exc:
                log.warning(f"Recording the job time range failed for topic_key={topic_key}: {exc}")
        return result

    # (USAGE-BASED CREDITS) The router result already in hand (no extra model
    # call) is validated here, right before the one atomic reservation; an
    # entry that already exists for this request id keeps its stored cost.
    try:
        try:
            ticket = store.reserve(owner_key, owner_type, rid, topic_key, active_chat_id, expects_job,
                                   retry_message=message_kwargs, cost=cost.cost, effort=cost.effort,
                                   cost_reason=cost.reason)
            if isinstance(ticket, search_credits.Decision):
                _guest_release(owner_key, guest_token)          # (GUEST GATE) refused: nothing was started
                return _credit_decision_response(request, ticket, query, owner_key, cleanup_chat=active_chat_id)
            _guest_bind_cost(owner_key, guest_token, getattr(ticket, "cost", None))   # the stored charge is what counts
            decision = store.run(ticket, _enqueue if expects_job else None, message_kwargs)
        except search_credits.CreditStoreError as exc:
            log.warning(f"Credit store unavailable for this search: {exc}")
            decision = search_credits.Decision("unavailable", cleanup_ok=False)
    except BaseException:
        _guest_release(owner_key, guest_token)                  # (GUEST GATE) never leave a dead reservation
        raise
    if decision.kind != "done":
        _guest_release(owner_key, guest_token)                  # (GUEST GATE) not accepted: nothing counted
    if decision.kind == "done" and after_save is not None:
        try:
            after_save(decision.chat_id)
        except Exception as exc:
            log.warning(f"Post-save bookkeeping failed for chat_id={decision.chat_id}: {exc}")
    return _credit_decision_response(request, decision, query, owner_key, cleanup_chat=active_chat_id)


def _credit_precheck_response(request, store, rid, query, owner_key, cleanup_chat, routed=None):
    """(SEARCH CREDITS) Optimization only: skips website fetch/keyword LLM work
    for an owner already at the limit, at points where the turn is certain to
    become a search. Never charges, refunds or writes; any doubt (no store, no
    request id, a read error, an existing entry for this id) returns None and
    the atomic reservation stays the only authority."""
    if store is None or not rid:
        return None
    try:
        owner, owner_type = (owner_key, None) if owner_key else get_owner(request)
        decision = store.precheck_exhausted(owner, rid, cost=credit_cost.select_cost(routed).cost,
                                            owner_type=owner_type)
    except Exception as exc:
        log.warning(f"Credit precheck skipped: {exc}")
        return None
    if decision is None:
        return None
    return _credit_decision_response(request, decision, query, owner, cleanup_chat=cleanup_chat)


# ─────────────────────────────────────────────────────────────────────────────
# (HOME UI) Template helpers for templates/index.html: whether this owner has
# started a conversation (hides "Explore Flintel", shows the greeting layout)
# and the time-of-day greeting. Read-only; derived from existing chat records.
# ─────────────────────────────────────────────────────────────────────────────

# Local hour -> heading. Morning 05:00-11:59, Afternoon 12:00-16:59,
# Evening 17:00-20:59, Night 21:00-04:59. The browser picks the entry for its
# own local hour (the final source of truth); the server only supplies the
# first-paint label, from the session/default timezone.
GREETING_BY_HOUR = tuple(
    "Morning thoughts" if 5 <= h < 12 else
    "Afternoon thoughts" if 12 <= h < 17 else
    "Evening thoughts" if 17 <= h < 21 else
    "Night thoughts"
    for h in range(24)
)


def _utcnow():
    return datetime.now(timezone.utc)


def greeting_for_hour(hour: int) -> str:
    return GREETING_BY_HOUR[int(hour) % 24]


def greeting_first_paint(tz_name: str, now_utc=None) -> str:
    """Server fallback label: the hour in `tz_name`, else in the default timezone."""
    from zoneinfo import ZoneInfo
    now_utc = now_utc or _utcnow()
    try:
        return greeting_for_hour(now_utc.astimezone(ZoneInfo(tz_name)).hour)
    except Exception:
        return greeting_for_hour(now_utc.astimezone(timezone.utc).hour)


def owner_has_started_conversation(owner_key, on_error: bool = True) -> bool:
    """True when this owner has at least one saved turn with a non-blank user
    message. Owner-scoped, read-only, uses the existing owner_key index; an
    empty chat record, or turns with blank text, do not count. If the lookup
    fails it answers `on_error`: True by default (treated as started, so Explore
    Flintel never reappears because of a database hiccup); a first-time visitor
    passes False so a database error never hides the public About section."""
    if not owner_key:
        return False
    try:
        from index import chats_collection as _chats
        return _chats.find_one(
            {"owner_key": owner_key, "messages": {"$elemMatch": {"query": {"$regex": r"\S"}}}},
            {"_id": 1},
        ) is not None
    except Exception as exc:
        log.warning(f"Conversation-started lookup failed ({type(exc).__name__}); answering {on_error}")
        return on_error


def _is_fresh_visitor(request) -> bool:
    """True only when the request carries NO identity at all: not signed in, no guest id in the session and no valid
    signed guest cookie (a tampered or missing cookie reads as None). Such a visitor (a first visit, or a search crawler)
    is about to be given a brand-new random id, so it cannot own any chat and no database lookup is needed. Anything
    uncertain returns False so the existing behaviour applies. Must be evaluated BEFORE get_owner(), which writes the new
    id into the session."""
    try:
        session = request.session
        return not (session.get("user_id") or session.get("anon_id") or _read_guest_cookie(request))
    except Exception:
        return False


@pass_context
def _tpl_conversation_started(context) -> bool:
    request = context.get("request")
    if request is None:
        return False
    fresh = bool(getattr(getattr(request, "state", None), "fresh_visitor", False))
    try:
        owner_key, _owner_type = get_owner(request)
    except Exception as exc:
        log.warning(f"Owner lookup failed for the home page ({type(exc).__name__}); "
                    f"treating as {'not started' if fresh else 'started'}")
        return not fresh
    # A first-time visitor fails open to "not started" (About stays visible); an existing owner fails to "started".
    return owner_has_started_conversation(owner_key, on_error=not fresh)


@pass_context
def _tpl_home_greeting(context) -> dict:
    request = context.get("request")
    tz_name = _request_timezone(request) if request is not None else timerange.DEFAULT_TZ
    return {"label": greeting_first_paint(tz_name), "hours": list(GREETING_BY_HOUR)}


templates.env.globals["conversation_started"] = _tpl_conversation_started
def _platform_enabled(key):
    """(HACKER NEWS) True when `key` is an enabled platform (the dropdown shows a flag-gated one as selectable only then)."""
    try:
        import platforms as _pf
        return key in _pf.enabled_keys()
    except Exception:
        return False


templates.env.globals["platform_enabled"] = _platform_enabled      # (HACKER NEWS) dropdown option selectable vs "Coming soon"
templates.env.globals["live_links_enabled"] = reddit_live.is_active    # (LIVE REDDIT LINKS) False unless enabled AND both caps are set
templates.env.globals["live_links_for"] = reddit_live.render_links      # (LIVE REDDIT LINKS) re-validates stored links before they reach a page
templates.env.globals["home_greeting"] = _tpl_home_greeting


def chat_home_url() -> str:
    """(ROOT LANDING) Where "back to the chat home" goes: "/chat" while config.ROOT_LANDING_ENABLED is on (then "/" is the landing page for signed-out
    visitors), "/" when it is off (exactly as before). Read on every call, never cached at import."""
    return "/chat" if getattr(config, "ROOT_LANDING_ENABLED", False) else "/"


templates.env.globals["chat_home_url"] = chat_home_url


# ─────────────────────────────────────────────────────────────────────────────
# ROUTES — SEARCH / CHAT
# ─────────────────────────────────────────────────────────────────────────────

@app.get("/")
def home(request: Request):
    """(BARE-URL HOME FIX) Visiting the plain root URL directly (no
    chat_id anywhere in the request) must always show a fresh, empty
    home screen — exactly like visiting claude.ai or chatgpt.com
    directly always shows a new blank conversation, never whatever chat
    was last open in a previous session. This route no longer reads
    `active_chat_id` from the session to decide what to render, and
    never passes a populated `chat` back to the template — only the
    sidebar's chat list is still fetched, so existing chat history
    remains visible and clickable in the sidebar exactly as before.

    A specific chat is ONLY ever rendered by visiting its own URL,
    `GET /chat/{chat_id}` (see view_chat() below, completely UNCHANGED)
    — that route still sets `active_chat_id` in the session when opened,
    exactly as it always has; this fix only changes what the BARE root
    URL itself renders, never what a specific chat URL renders.

    UNCHANGED: chats list fetching, current-user lookup, and the
    template/response contract for index.html (request/user/chats/
    chat_id/chat/pending_stream_topic_key keys are still all passed, just
    with chat_id/chat/pending_stream_topic_key always at their empty
    defaults now instead of being conditionally populated)."""
    # (LEAD MVP) A signed-out visitor who tried to open a /leads page is brought back there once they have signed in.
    _next = request.session.get("post_login_next")
    if _next and get_current_user(request):
        request.session.pop("post_login_next", None)
        _safe = post_login.safe_next(_next)                     # exact allowlist (/leads pages, /report/<id>/claim, /onboarding)
        if _safe:
            return RedirectResponse(_safe, status_code=303)

    # (ROOT LANDING) Switch on, guest reports active, signed out: the /get-leads landing page, rendered here (no redirect; the address stays "/").
    if getattr(config, "ROOT_LANDING_ENABLED", False) and get_current_user(request) is None:
        import guest_report
        if guest_report.active():
            import get_leads_routes
            return get_leads_routes.root_landing_response(request)
    return _render_chat_home(request)


@app.get("/chat")
def chat_home(request: Request):
    """(ROOT LANDING) The chat home at its own address, whatever ROOT_LANDING_ENABLED says: exactly what "/" renders for the chat home, never indexed
    (X-Robots-Tag: noindex) and without a canonical tag."""
    response = _render_chat_home(request, canonical=False)
    response.headers["X-Robots-Tag"] = "noindex"
    return response


def _render_chat_home(request: Request, canonical: bool = True):
    """(ROOT LANDING) Today's chat home, shared by "/" and /chat. Unchanged from home(); `canonical=False` (only /chat) leaves out the SEO block."""
    # (STALE-SESSION FIX) Mirrors new_chat()'s own
    # request.session.pop("active_chat_id", None) — visiting the bare
    # home URL must be a genuinely fresh start in BOTH senses: the
    # visual render (already handled below, unchanged) AND the
    # session-side chat pointer search() falls back to whenever the
    # submitted form's own chat_id is empty. Without this, a message
    # typed from this visually-empty home screen was silently
    # appended onto whatever chat was active before the user
    # navigated here (back button, logo click, typing "/" directly —
    # any path other than the "New" button), since search()'s own
    # `chat_id or request.session.get("active_chat_id")` fallback
    # would still resolve to that stale value.
    request.state.fresh_visitor = _is_fresh_visitor(request)   # (SEO) before get_owner() gives this request an id
    request.session.pop("active_chat_id", None)

    chats = []
    owner_key = None
    try:
        owner_key, _owner_type = get_owner(request)
        chats = get_user_chat_list(owner_key)
    except Exception as exc:
        log.warning(f"Chat lookup failed on home page: {exc}")

    return templates.TemplateResponse(
        request,
        "index.html",
        {
            "user": get_current_user(request),
            "chats": chats,
            "chat_id": None,
            "chat": None,
            "pending_stream_topic_key": None,
            "guest_gate_state": guest_gate.auth_required_for(owner_key),   # (GUEST GATE) informational only
            **(_seo_context(request) if canonical else dict(_seo_context(request), canonical_url="")),
        },
    )


def _usage_attributed(endpoint):
    """(USAGE) One request id per POST /search, created before routing so the
    router, topic resolution and website analysis are attributed too;
    add_search_to_chat() stores it on the message for every later step."""
    import functools
    import uuid

    @functools.wraps(endpoint)
    def wrapper(request, *args, **kwargs):
        try:
            owner_key = get_owner(request)[0]
        except Exception:
            owner_key = None
        with _usage_attribution(request_id=uuid.uuid4().hex, owner_key=owner_key, chat_id=kwargs.get("chat_id")):
            return endpoint(request, *args, **kwargs)
    return wrapper


def _finish_search_submission(request, owner_key, busy_key):
    """End of POST /search: the submission's busy flag is cleared, but if it left a turn waiting to be streamed in the
    chat it redirects to, the owner's search slot is handed to that chat's stream (index.transfer_search_slot) instead of
    being freed - the cap then holds across the redirect. Anything else frees the slot."""
    keep = False
    target = None
    try:
        from index import chats_collection as chats_collection
        chat = request.session.get("active_chat_id")
        if chat:
            doc = chats_collection.find_one({"chat_id": chat, "owner_key": owner_key}, {"messages": 1})
            for m in reversed((doc or {}).get("messages") or []):
                if m.get("topic_key"):
                    keep = not turn_control.is_closed(m) and (m.get("claude_answer") in (None, ""))
                    break
            target = busy_scope_key(owner_key, str(chat)[:80])
    except Exception as exc:
        log.warning(f"Slot hand-over lookup failed (slot released): {exc}")
    if keep and target:
        clear_busy_flag_only(busy_key)
        transfer_search_slot(busy_key, target)
    else:
        _clear_owner_busy(busy_key)


def _release_scan_handle(handle, cancel_now: bool) -> None:
    """handle.release(cancel_now=...), tolerating a handle whose release() takes no argument (older/stub handles)."""
    try:
        handle.release(cancel_now=cancel_now)
    except TypeError:
        handle.release()


@app.post("/search")
@_usage_attributed
def search(
    request: Request,
    query: str = Form(...),
    platform: str = Form("All Platforms"),
    chat_id: str = Form(None),
    tz: str = Form(None),
    submit_key: str = Form(None),   # (SEARCH CREDITS) same key = same request (retries)
    search_mode: str = Form(None),   # (SEARCH MODES) live | historical | combined; absent = the default (combined)
):
    # (DATE/TIME) ONE reference instant for this whole request: every relative
    # phrase ("last 3 hours", "today") is resolved against it.
    reference_utc = datetime.now(timezone.utc)
    search_mode = search_mode.strip() if isinstance(search_mode, str) else ""   # (SEARCH MODES) direct calls pass the Form default object
    # (PER-USER BUSY LOCK) Additive check at the very start, before any
    # existing logic below runs — declines a new request from THIS SAME
    # owner_key while their previous one is still being processed by
    # Claude. Never enqueues a job, never calls the router, never creates
    # a chat message for a declined request. Every other owner_key is
    # completely unaffected — this only ever reads/writes a document keyed
    # to the current request's own owner_key.
    # (CONCURRENT CHATS) An EXPLICIT blank chat_id (the new-chat form posts chat_id="") means "start a new chat". It must never
    # fall back to the session's active_chat_id: that pointer is shared by every tab of this browser, so another tab's chat
    # could swallow this message and its busy state. Only a request that omits chat_id entirely keeps the session fallback.
    if chat_id is not None and not str(chat_id).strip():
        request.session.pop("active_chat_id", None)
        chat_id = None

    busy_owner_key = None          # the owner (what the owner-wide cap counts)
    busy_key = None                # the busy flag of THIS owner's THIS chat
    try:
        busy_owner_key, _busy_owner_type = get_owner(request)
    except Exception as exc:
        log.warning(f"Owner lookup failed during busy-check (treating as not busy): {exc}")
    if busy_owner_key:
        _scope_chat = chat_id or request.session.get("active_chat_id")
        # an existing chat: its own flag (a duplicate submission in the SAME chat is still declined). A chat that does not
        # exist yet gets a one-off key, so it can never collide with, or be blocked by, another chat's flag.
        busy_key = busy_scope_key(busy_owner_key, str(_scope_chat)[:80] if _scope_chat else "new-" + uuid.uuid4().hex)

    def _decline_busy(message):
        chats_safe, chat_id_safe = [], None
        try:
            chats_safe = get_user_chat_list(busy_owner_key)
            chat_id_safe = request.session.get("active_chat_id")
        except Exception as exc:
            log.warning(f"Chat lookup failed while rendering busy-decline: {exc}")
        return templates.TemplateResponse(
            request,
            "index.html",
            {
                "error": message,
                "query": query,
                "user": get_current_user(request),
                "chats": chats_safe,
                "chat_id": chat_id_safe,
            },
        )

    if busy_key and _is_owner_busy(busy_key):
        return _decline_busy("Please wait for your current request to finish first.")

    # (CONCURRENT CHATS) Owner-wide safety cap, enforced ATOMICALLY: a search slot is reserved with one insert under a unique
    # index (index.reserve_search_slot), so simultaneous submissions - in any worker process - can never exceed the cap.
    # Then the chat's own busy flag is taken atomically too (acquire_owner_busy), so a simultaneous duplicate submission in
    # the SAME chat is declined. Nothing is queued, charged or saved for a declined request.
    _slot_held = False
    if busy_key:
        if reserve_search_slot(busy_owner_key, busy_key) is False:
            if store_is_degraded() is True:          # the store is failing: the bounded in-memory fallback is full
                return _decline_busy("Flintel is handling a lot of searches right now. Please try again in a moment.")
            return _decline_busy(f"You already have {count_owner_busy(busy_owner_key)} searches running. Wait for one to finish, or stop one, then try again.")
        _slot_held = True
        if acquire_owner_busy(busy_key) is False:
            _release_search_slot(busy_key)
            return _decline_busy("Please wait for your current request to finish first.")

    try:
        topic_key = normalize_topic_key(query)
        targeting_platform = supported_platforms(platform)   # (PLATFORM MULTI-SELECT) + (COMING SOON) only live platforms ever reach the search
        # (COMING SOON) what was explicitly selected but is not searched: disclosed on the chat page; a request for ONLY
        # such sources is declined below, before any chat, credit or job exists, instead of becoming a Reddit search.
        skipped_platforms, _names_live = unsupported_requested(platform)
        platform_error = None
        if skipped_platforms and not _names_live:
            platform_error = (f"{', '.join(skipped_platforms)} {'is' if len(skipped_platforms) == 1 else 'are'} not supported yet. "
                              "Flintel searches Reddit right now. Select Reddit and search again.")

        if not topic_key or platform_error:
            # Best-effort context for the error re-render only — never let a
            # chat-lookup hiccup get in the way of showing the validation error.
            chats_safe, chat_id_safe = [], None
            try:
                owner_key, _owner_type = get_owner(request)
                chats_safe = get_user_chat_list(owner_key)
                chat_id_safe = request.session.get("active_chat_id")
            except Exception as exc:
                log.warning(f"Chat lookup failed while rendering empty-query error: {exc}")

            return templates.TemplateResponse(
                request,
                "index.html",
                {
                    "error": platform_error or "Please enter a search term.",
                    "query": query,
                    "user": get_current_user(request),
                    "chats": chats_safe,
                    "chat_id": chat_id_safe,
                },
            )

        # ─────────────────────────────────────────────────────────────────────
        # (SEARCH CREDITS) Same-key lookup before the router — NOT a credit
        # check (Option B: non-search turns stay available at zero credits).
        # A retry of a finished search redirects to it; one still in flight
        # gets the busy card; anything else continues. A store failure here
        # only skips the lookup — the reservation below is authoritative.
        # ─────────────────────────────────────────────────────────────────────
        credit_store = _credit_store()
        credit_rid = None
        if credit_store is not None:
            credit_owner = None
            try:
                credit_owner, _credit_owner_type = get_owner(request)
                credit_rid = search_credits.request_id(credit_owner, submit_key)
                early = credit_store.lookup(credit_owner, credit_rid)
            except Exception as exc:
                log.warning(f"Credit same-key lookup failed (continuing): {exc}")
                early = None
            if early is not None and early.kind != "continue":
                return _credit_decision_response(request, early, query, credit_owner)

        # ─────────────────────────────────────────────────────────────────────
        # v5 ROUTING STEP (v6: abuse/harm screening; KEYWORD-GENERATION SWAP:
        # keyword list; TIME-WINDOW/PAIN-POINT/CLARIFY FEATURE: time window +
        # pain-point-aware keywords + a 4th "clarify" intent; ROUTER INTENT
        # REFINEMENT: prompt-only tightening of when "chat"/"search"/"clarify"
        # each fire — see the module docstring) — runs BEFORE anything else
        # below. Decides whether this message is "search" (the pipeline below
        # runs), "chat" (Claude answers directly), "blocked" (Claude declines
        # directly), or "clarify" (Claude asks a short follow-up question
        # instead of guessing a topic).
        #
        # Owner/active-chat resolution + the router call itself are wrapped
        # in one try/except: ANY failure here falls back to intent="search"
        # with routed_keywords/routed_time_window_days left as None, and the
        # search pipeline below re-resolves owner/chat itself AND falls back
        # to generate_fuzzy_keywords() for the keyword list — so a routing
        # failure can NEVER block, skip, or under-supply a real search job.
        # ─────────────────────────────────────────────────────────────────────
        # ─────────────────────────────────────────────────────────────────────
        # (SMALL-TALK FAST PATH — EARLY) "hello" / "thanks" / "I am Hamza" are
        # answered here, before the router step reads the whole chat (its
        # messages, answers and matched posts) several times: one light
        # ownership check, then the same chat-message save as before. Anything
        # that is not clearly small talk continues below exactly as before.
        # ─────────────────────────────────────────────────────────────────────
        early_reply = smalltalk_reply(query)
        if early_reply:
            try:
                fast_owner, fast_owner_type = get_owner(request)
                fast_chat_id = chat_id or request.session.get("active_chat_id")
                if not chat_exists(fast_chat_id, fast_owner):
                    fast_chat_id = create_chat_session(fast_owner, fast_owner_type, title=generate_chat_title(query))
                request.session["active_chat_id"] = fast_chat_id
                set_chat_platform(fast_chat_id, fast_owner, platform_display_value(targeting_platform), skipped_platforms)   # (PLATFORM PERSISTENCE)
                return _save_plain_reply_and_redirect(fast_chat_id, fast_owner, query, early_reply)
            except Exception as exc:
                log.warning(f"Early small-talk path failed for query={query!r} (continuing normally): {exc}")

        # ─────────────────────────────────────────────────────────────────────
        # (GROUNDED ANSWERS) "How can you help me find leads for my CRM?" —
        # answered from Flintel's verified capabilities only (no model-written
        # advice, nothing searched or claimed), ending with the exact search a
        # "yes" will run. A bare "yes" right after that reply runs it.
        # ─────────────────────────────────────────────────────────────────────
        explore = None if early_reply else exploratory_target(query)
        if explore:
            try:
                ex_owner, ex_owner_type = get_owner(request)
                ex_chat_id = chat_id or request.session.get("active_chat_id")
                if not chat_exists(ex_chat_id, ex_owner):
                    ex_chat_id = create_chat_session(ex_owner, ex_owner_type, title=generate_chat_title(query))
                request.session["active_chat_id"] = ex_chat_id
                set_chat_platform(ex_chat_id, ex_owner, platform_display_value(targeting_platform), skipped_platforms)
                ex_answer = exploratory_reply(explore)
                set_chat_research_offer(ex_chat_id, ex_owner, {"query": explore["offer"], "answer": ex_answer})
                return _save_plain_reply_and_redirect(ex_chat_id, ex_owner, query, ex_answer)
            except Exception as exc:
                log.warning(f"Exploratory-question path failed for query={query!r} (continuing normally): {exc}")
        offer_accepted = False
        if is_confirmation(query):
            try:
                cf_owner, _cf_type = get_owner(request)
                cf_chat = get_chat_session(chat_id or request.session.get("active_chat_id"), cf_owner)
                offer = (cf_chat or {}).get("research_offer") or {}
                last = ((cf_chat or {}).get("messages") or [{}])[-1]
                # only an offer that is the very last thing Flintel said in this chat
                if offer.get("query") and last.get("claude_answer") == offer.get("answer"):
                    query = f"{query.strip()} — {offer['query']}"
                    topic_key = normalize_topic_key(query)
                    offer_accepted = True
                    log.info(f"Research offer accepted | chat_id={cf_chat.get('chat_id')} | query={offer['query']!r}")
            except Exception as exc:
                log.warning(f"Research-offer lookup failed for query={query!r} (continuing normally): {exc}")

        owner_key = owner_type = None
        active_chat_id = None
        intent = "search"
        chat_reply = None
        routed = {}
        routed_keywords = None
        routed_match_phrases = None
        routed_time_window_days = None
        routed_unfiltered = False
        routed_request_kind = None         # (REQUEST KIND) None = lead discovery (the unchanged pipeline)
        routed_subject = None
        # (WEBSITE INTELLIGENCE — VAGUE FOLLOW-UP REUSE) True only when this
        # message's keywords were reused from a previously stored
        # last_website_context instead of being freshly generated — used
        # below purely to skip a redundant enqueue_search_job() call, since
        # the matching job for those keywords/topic is already collecting
        # data under the ORIGINAL message's topic_key.
        reuse_website_keywords = False
        # (BUG 1) Set once, inside the router try-block below, to the
        # chat's currently stored last_website_context (if any) — reused
        # by both the router's own website_ctx_summary and the VAGUE
        # WEBSITE FOLLOW-UP REUSE block right after it, so both read the
        # exact same snapshot instead of two separate Mongo reads.
        saved_website_ctx = None
        # (BUG 1) The short note appended to analyze_with_claude()'s extra
        # context (via stream_answer()'s extra_ctx_parts) whenever this
        # message reused a previously shared website's keywords, or the
        # router flagged this search as related/unrelated to it. None for
        # every other message — completely unused otherwise.
        website_note = None
        # (STRUCTURED WEBSITE SUMMARY) Stays None for every case except the
        # two website-derived-keywords paths in INTEGRATION POINT 2 below
        # (BEHAVIOR 2, and the BEHAVIOR 3 confirmed-match branch) — never set
        # for a BEHAVIOR 3 mismatch, no URL at all, unfiltered mode, or a
        # plain keyword search with no URL.
        website_answer_context = None
        # (CLARIFY-SELF-RESOLVE FEATURE) Captured here (not just inside the
        # try block below) so it's still safely readable afterwards even if
        # something later in the try block raises — resolve_unclear_topic()
        # only ever needs this for extra continuity, so an empty string is a
        # completely safe default, identical to how classify_and_maybe_chat()
        # already treats an empty/missing summary.
        chat_summary_for_resolve = ""
        # (OPTION A) The latest stored result handed to the router, if any.
        latest_result = None
        website_ctx_summary = None
        routing_failed = False
        router_had_evidence = False   # (GROUNDED ANSWERS) stored posts / website evidence given to the router

        try:
            owner_key, owner_type = get_owner(request)
            active_chat_id = chat_id or request.session.get("active_chat_id")
            if not active_chat_id or not get_chat_session(active_chat_id, owner_key):
                active_chat_id = create_chat_session(owner_key, owner_type, title=generate_chat_title(query))
            request.session["active_chat_id"] = active_chat_id
            set_chat_platform(active_chat_id, owner_key, platform_display_value(targeting_platform), skipped_platforms)   # (PLATFORM PERSISTENCE)

            existing_chat = get_chat_session(active_chat_id, owner_key)
            chat_summary = (existing_chat or {}).get("summary") or ""
            chat_summary_for_resolve = chat_summary

            saved_website_ctx = (existing_chat or {}).get("last_website_context")
            website_ctx_summary = (
                _build_website_context_summary(saved_website_ctx)
                if saved_website_ctx and not _extract_first_url(query) else None
            )

            # (POST-REFERENCE FEATURE, FIX 4) Only bother looking up the
            # last search's posts when the message actually looks like a
            # number/position reference — best-effort, never blocks
            # routing: any failure here just leaves referenced_post_context
            # None, same as before this feature existed.
            referenced_post_context = None
            if _POST_REFERENCE_RE.search(query):
                try:
                    flat_posts = _get_last_search_message_posts(existing_chat)
                    if flat_posts:
                        referenced_post_context = _build_referenced_post_context(flat_posts, query)
                except Exception as exc:
                    log.warning(f"Referenced-post lookup failed for query={query!r}: {exc}")

            # (SMALL-TALK FAST PATH) A message that is ONLY "hi" / "how are you" /
            # "thanks" / "what can you do" gets its ready reply without the router
            # LLM call; everything else is routed exactly as before.
            fast_reply = smalltalk_reply(query)
            if fast_reply:
                routed = {"intent": "chat", "reply": fast_reply, "smalltalk_fast_path": True}
            else:
                # (OPTION A) Show the router the latest stored result so a reply
                # like "Option A is better" can reuse those exact posts.
                previous_results_context = None
                if not _extract_first_url(query):
                    try:
                        latest_result = _get_latest_search_result(existing_chat)
                        # Only when the last answer offered options, or the message is
                        # about the posts already shown — plain refinements never get it.
                        if _option_a_enabled() and latest_result and (latest_result["offer"]["options"] or mentions_previous_results(query)):
                            previous_results_context = build_previous_results_router_block(
                                latest_result["original_query"], latest_result["offered"], latest_result["posts"])
                    except Exception as exc:
                        log.warning(f"Previous-result lookup failed for query={query!r}: {exc}")
                        latest_result = None
                routed = classify_and_maybe_chat(query, chat_summary, website_ctx_summary, referenced_post_context,
                                                 previous_results_context=previous_results_context)
                router_had_evidence = bool(referenced_post_context or previous_results_context or website_ctx_summary)
            intent = routed.get("intent", "search")
            chat_reply = routed.get("reply")
            routed_keywords = routed.get("keywords")
            routed_match_phrases = routed.get("match_phrases")
            routed_time_window_days = routed.get("time_window_days")
            routed_unfiltered = routed.get("unfiltered") or False
            routed_request_kind = routed.get("request_kind") if intent == "search" else None
            routed_subject = routed.get("subject") if routed_request_kind else None
        except Exception as exc:
            log.warning(f"v5 routing step failed for query={query!r} (defaulting to normal search pipeline): {exc}")
            intent = "search"
            routing_failed = True
        if offer_accepted and intent in ("chat", "clarify"):
            # (GROUNDED ANSWERS) "yes" to the search Flintel itself offered: run it.
            intent = "search"

        # ─────────────────────────────────────────────────────────────────────
        # (OPTION A GUARD) Only for a reply that is NOTHING BUT a pick from the
        # options the latest stored answer offered ("Option A is better", "go
        # with B", "both"). Picking the "work with these posts" option never
        # starts a search — even if routing failed or the router said "search";
        # an unclear pick is asked about instead of searched. Every other
        # message (and every chat without such an offer) is untouched.
        # ─────────────────────────────────────────────────────────────────────
        offer_note = None
        if routing_failed and latest_result is None:
            chat_readable = False
            try:
                if not owner_key:
                    owner_key, owner_type = get_owner(request)
                if not active_chat_id:
                    active_chat_id = chat_id or request.session.get("active_chat_id")
                reloaded_chat = get_chat_session(active_chat_id, owner_key) if active_chat_id else None
                chat_readable = True
                latest_result = _get_latest_search_result(reloaded_chat)
            except Exception as exc:
                log.warning(f"Option-A guard could not reload the chat for query={query!r}: {exc}")
            if not chat_readable and parse_option_pick(query):
                # The chat (and any offer in it) can't be read: never turn a bare
                # option pick into a literal keyword search.
                return _save_plain_reply_and_redirect(
                    active_chat_id, owner_key, query,
                    "I couldn't load the previous result just now, so I haven't started anything — "
                    "please send your choice again in a moment.")
        if not _option_a_enabled() and intent == "previous_results":
            # (PILOT SAFETY) a previous-results route can only come from a router that was never offered the option, but if it
            # does arrive nothing is generated: an honest reply instead.
            return _save_plain_reply_and_redirect(active_chat_id, owner_key, query, OPTION_A_DISABLED_REPLY)
        offer_choice = None
        if intent != "blocked" and not _extract_first_url(query):
            try:
                offer_choice = detect_offer_selection(query, (latest_result or {}).get("offered"))
            except Exception as exc:
                log.warning(f"Option-A guard: offer detection failed for query={query!r}: {exc}")
        if offer_choice and not _option_a_enabled() and offer_choice["kind"] in ("previous_results", "both"):
            return _save_plain_reply_and_redirect(active_chat_id, owner_key, query, OPTION_A_DISABLED_REPLY)
        if offer_choice:
            kind = offer_choice["kind"]
            if kind in ("previous_results", "both"):
                if intent != "previous_results":
                    log.info(f"Option-A guard: {intent!r} -> 'previous_results' for an option pick | query={query!r}")
                intent = "previous_results"
                routed = {"intent": "previous_results", "previous_results_numbers": None}
                if kind == "both":
                    offer_note = ("You also picked an option that needs a new search — I haven't started it. "
                                  "Say “run the new search” when you want it.")
            elif (kind == "new_search" and (routing_failed or intent == "previous_results")) or \
                    (kind == "unclear" and (routing_failed or intent == "search")):
                return _save_plain_reply_and_redirect(
                    active_chat_id, owner_key, query,
                    offer_clarification_reply(offer_choice["options"], routing_failed=routing_failed,
                                              numbered=offer_choice.get("numbered", False)))
        elif intent == "previous_results" and requests_new_research(query):
            # The router wants to reuse the shown posts, but the message also asks
            # for new / more / different research ("Option A, but find five more
            # buyers"): never silently turn that into a report — ask.
            return _save_plain_reply_and_redirect(
                active_chat_id, owner_key, query,
                previous_or_new_clarification(len((latest_result or {}).get("posts") or [])))

        # ─────────────────────────────────────────────────────────────────────
        # (OPTION A — REUSE PREVIOUS RESULTS) The user wants to work WITH the
        # posts already shown (e.g. outreach notes for them). Builds the report
        # from the STORED posts only: no new search, no search job, no new
        # search message. Missing posts are said plainly, never substituted.
        # ─────────────────────────────────────────────────────────────────────
        if intent == "previous_results":
            prev_posts = (latest_result or {}).get("posts") or []
            numbers = routed.get("previous_results_numbers")
            if numbers and prev_posts:
                prev_posts = [p for p in prev_posts if p["number"] in numbers] or prev_posts
            answer = build_outreach_report(query, (latest_result or {}).get("original_query"), prev_posts,
                                           business_context=website_ctx_summary,
                                           chat_summary=chat_summary_for_resolve)
            if offer_note:
                answer += "\n\n" + offer_note
            return _save_plain_reply_and_redirect(active_chat_id, owner_key, query, answer)

        # ─────────────────────────────────────────────────────────────────────
        # VAGUE WEBSITE FOLLOW-UP REUSE (WEBSITE INTELLIGENCE, Point 3) — a
        # message with NO url of its own, in a chat that already has a
        # stored `last_website_context` (saved by BEHAVIOR 1/2/3 below on an
        # earlier message in this SAME chat), reuses those stored keywords
        # instead of asking the user to clarify or answering generically.
        # Runs AFTER the v5 routing step above, BEFORE CLARIFY-SELF-RESOLVE
        # immediately below — so a successful reuse here switches `intent`
        # to "search" and CLARIFY-SELF-RESOLVE's own `if intent == "clarify"`
        # check simply never fires for this message, saving the extra
        # resolve_unclear_topic() Claude call entirely.
        #
        # (BUG 1) The router itself now sees the saved website context (via
        # website_ctx_summary above) and can classify this turn directly,
        # returning routed["use_website_context"] and/or
        # routed["website_topic_relation"] — this block's own
        # _WEBSITE_FOLLOWUP_RE regex check is kept ONLY as a backup for
        # "clarify"/"chat" turns the router didn't already flag for reuse.
        # last_website_context itself is deliberately NEVER overwritten
        # here — it stays exactly as BEHAVIOR 1/2/3 originally saved it, so
        # later follow-ups keep working off the same saved keywords.
        #
        # Best-effort only: any failure here simply leaves `intent`/
        # routed_* completely untouched, falling straight through to the
        # EXISTING clarify-self-resolve / chat / search handling below
        # exactly as it works today — no new failure mode is introduced.
        # ─────────────────────────────────────────────────────────────────────
        if not _extract_first_url(query):
            try:
                ctx = saved_website_ctx
                # (MULTI-TURN CONTEXT) a router that failed twice made no
                # decision at all — never reuse saved website keywords for it.
                if ctx and ctx.get("keywords") and intent != "blocked" and not routed.get("router_failed") \
                        and not routed.get("smalltalk_fast_path"):   # small talk never starts a website search
                    should_reuse = bool(routed.get("use_website_context"))
                    if not should_reuse and intent in ("clarify", "chat"):
                        # (LOOSENED BACKUP, FIX 3) Default to reuse now —
                        # only skip it on genuine small talk or an explicit
                        # new-topic signal (see the regex definitions above).
                        stripped_query = query.strip()
                        is_smalltalk_only = bool(_WEBSITE_FOLLOWUP_SMALLTALK_RE.match(stripped_query))
                        names_new_topic = bool(_WEBSITE_FOLLOWUP_NEW_TOPIC_RE.search(query))
                        should_reuse = not is_smalltalk_only and not names_new_topic
                    if should_reuse:
                        intent = "search"
                        # (FRESH KEYWORDS FROM SAVED EVIDENCE) Purane saved
                        # keywords blindly reuse karne ke bajaye, saved
                        # structured_evidence + user ke NAYE prompt se naye
                        # keywords/match_phrases generate hote hain. Website
                        # dobara fetch NAHI hoti — sirf saved evidence use hota
                        # hai. reuse_website_keywords jaan-boojh kar False hi
                        # rehta hai, taake neeche enqueue_search_job() in naye
                        # keywords ke sath chale.
                        fresh = None
                        saved_evidence = ctx.get("structured_evidence")
                        if saved_evidence:
                            try:
                                fresh = generate_keywords_for_website_request(query, ctx.get("url"), saved_evidence)
                            except Exception as exc:
                                log.warning(f"Fresh keyword generation from saved website evidence failed: {exc}")
                                fresh = None
                        if fresh and fresh.get("keywords"):
                            routed_keywords = fresh["keywords"]
                            routed_match_phrases = fresh.get("match_phrases")
                            log.info(f"Fresh keywords from saved website evidence | chat_id={active_chat_id} | keywords={routed_keywords}")
                        else:
                            # fallback: purani chats (jin mein structured_evidence save nahi) ya generation fail
                            routed_keywords = ctx["keywords"]
                            routed_match_phrases = ctx.get("match_phrases")
                            log.info(f"Reusing last website context (fallback) | chat_id={active_chat_id} | keywords={routed_keywords}")
                        website_note = _build_website_note(ctx, "own")
                    elif intent == "search" and routed.get("website_topic_relation") in ("related", "unrelated"):
                        website_note = _build_website_note(ctx, routed["website_topic_relation"])
            except Exception as exc:
                log.warning(f"Website follow-up reuse check failed for query={query!r}: {exc}")

        # ─────────────────────────────────────────────────────────────────────
        # CLARIFY-SELF-RESOLVE — before ever falling back to asking the user,
        # make ONE best-effort attempt to resolve the topic using Claude's own
        # knowledge (no web search, no new information beyond the message +
        # the existing rolling chat summary). If that succeeds, this message
        # is switched to a NORMAL "search" from here on — 100% as-is, using
        # whatever keywords/time_window_days it resolved, falling straight
        # through into the exact same pipeline below. If it can't confidently
        # resolve anything, or the call fails outright, intent stays
        # "clarify" and the EXISTING clarify-question flow immediately below
        # runs completely unchanged.
        # ─────────────────────────────────────────────────────────────────────
        # (DATA-BACKED GUIDANCE) A guidance question with no known market is asked
        # about, never resolved to a guessed topic and searched.
        if intent == "clarify" and not routed.get("guidance"):
            resolved = None
            try:
                resolved = resolve_unclear_topic(query, chat_summary_for_resolve)
            except Exception as exc:
                log.warning(f"Clarify self-resolve step failed for query={query!r}: {exc}")
                resolved = None
            if resolved and resolved.get("keywords"):
                intent = "search"
                routed_keywords = resolved["keywords"]
                routed_match_phrases = resolved.get("match_phrases")
                routed_time_window_days = resolved.get("time_window_days")
                log.info(f"Clarify self-resolved to search | query={query!r} | keywords={routed_keywords}")

        # ─────────────────────────────────────────────────────────────────────
        # WEBSITE-URL BEHAVIOR ROUTING (INTEGRATION POINT 1) — additive only,
        # scoped entirely to this block, using ONLY website_intelligence.py's
        # own functions (no reimplementation of any of its logic here). Runs
        # AFTER the routing step / CLARIFY-SELF-RESOLVE above, BEFORE the
        # existing chat/blocked/clarify handling branch immediately below.
        #
        # "blocked" messages are left completely untouched by this block —
        # abusive/harmful content should never trigger a website fetch or
        # summary, so it falls straight through to the existing
        # chat/blocked/clarify branch below exactly as it always has.
        # ─────────────────────────────────────────────────────────────────────
        detected_url_for_routing = None
        if intent != "blocked":
            detected_url_for_routing = _extract_first_url(query)

        if detected_url_for_routing:
            # PRIMARY SIGNAL: the router's own "website_only" flag, when
            # present, or its classification. "chat" already means "no
            # clear topic/request was found in the text" — no need to
            # second-guess that with the pure-Python helper below.
            if routed.get("website_only") is True or intent == "chat":
                is_bare_url_request = True
            else:
                # intent == "clarify" (no explicit topic named) OR the
                # router-failure fallback "search" — in both cases, double-check
                # with the heuristic instead of assuming a bare URL, so a real
                # stated ask alongside the link (e.g. "...its my web so find me
                # for customers") is not incorrectly force-summarized.
                try:
                    has_shaped_language = website_intelligence.has_request_shaped_language(
                        query, detected_url_for_routing
                    )
                    is_generic_leadgen = website_intelligence.is_generic_leadgen_ask(query)
                    is_bare_url_request = (not has_shaped_language)
                except Exception as exc:
                    log.warning(f"has_request_shaped_language failed for query={query!r}: {exc}")
                    is_bare_url_request = False
                    is_generic_leadgen = False

            if is_bare_url_request:
                # BEHAVIOR 1 — bare URL, no real ask: fetch/reuse cached
                # website evidence, generate website-derived keywords, and
                # kick off a real (website-scoped) search job instead of
                # just summarizing the site. Best-effort throughout: any
                # failure fetching evidence simply leaves this block a
                # no-op, and control falls straight through to the
                # EXISTING clarify/chat fallback-reply behavior immediately
                # below exactly as it works today — no new failure mode is
                # introduced.
                evidence = None
                try:
                    evidence = get_or_fetch_website_evidence(detected_url_for_routing, query, _call_claude)
                except Exception as exc:
                    log.warning(f"Website evidence fetch failed for url={detected_url_for_routing!r}: {exc}")
                    evidence = None

                if evidence:
                    # (SEARCH CREDITS) with evidence in hand this turn is certainly a
                    # search: skip keyword generation for an owner already at the limit
                    early_denial = _guest_gate_precheck(request, query, owner_key, active_chat_id)   # (GUEST GATE)
                    if early_denial is None:
                        early_denial = _credit_precheck_response(request, credit_store, credit_rid, query,
                                                                 owner_key, active_chat_id, routed=routed)
                    if early_denial is not None:
                        return early_denial
                    if evidence.get("evidence_quality") != "failed":
                        try:
                            kw = generate_keywords_for_website_request(
                                query, evidence["url"], evidence["structured_evidence"]
                            )
                        except Exception as exc:
                            log.warning(f"Website keyword generation failed for url={evidence.get('url')!r}: {exc}")
                            kw = {"keywords": None, "match_phrases": None}
                    else:
                        kw = {"keywords": None, "match_phrases": None}

                    keywords = kw.get("keywords")
                    if keywords is None:
                        bare_structured_evidence = evidence.get("structured_evidence") or {}
                        bare_seed = bare_structured_evidence.get("title") or bare_structured_evidence.get("business")
                        keywords = generate_fuzzy_keywords(bare_seed) if bare_seed else []
                    keywords = keywords[:MAX_KEYWORDS]

                    if credit_store is not None:
                        # (SEARCH CREDITS) reserve before any enqueue; legacy path below unchanged
                        def _save_site_ctx(saved_chat_id, kw=kw, keywords=keywords, evidence=evidence):
                            if keywords:
                                save_last_website_context_to_chat(
                                    saved_chat_id, owner_key or get_owner(request)[0],
                                    {
                                        "url": evidence["url"],
                                        "topic_key": topic_key,
                                        "keywords": keywords,
                                        "match_phrases": kw.get("match_phrases"),
                                        "business": (
                                            (evidence.get("structured_evidence") or {}).get("business")
                                            or (evidence.get("structured_evidence") or {}).get("title")
                                        ),
                                        "structured_evidence": evidence.get("structured_evidence"),
                                    },
                                )
                        return _run_credited_search(
                            request, credit_store, credit_rid, query, topic_key, owner_key, owner_type,
                            active_chat_id, chat_id, keywords, targeting_platform,
                            {
                                "query": query, "topic_key": topic_key, "keywords": keywords,
                                "targeting_platform": targeting_platform,
                                "match_phrases": kw.get("match_phrases"),
                                "website_only": True,
                                "website_evidence": {
                                    "url": evidence["url"],
                                    "structured_evidence": evidence["structured_evidence"],
                                    "evidence_quality": evidence["evidence_quality"],
                                },
                            },
                            expects_job=bool(keywords) and not hackernews_only(targeting_platform), after_save=_save_site_ctx, routed=routed,
                        )

                    # (GUEST GATE) legacy path (credit kill switch on): reserve before any job is queued
                    guest_token, guest_denial = _guest_reserve(request, owner_key, topic_key, active_chat_id, routed=routed)
                    if guest_denial is not None:
                        return _guest_gate_denial_response(request, guest_denial, query, _gate_owner(request, owner_key))
                    if keywords and not hackernews_only(targeting_platform):       # (HACKER NEWS) HN alone collects nothing: no job
                        try:
                            enqueue_search_job(topic_key, keywords, targeting_platform)
                        except BaseException:
                            _guest_release(_gate_owner(request, owner_key), guest_token)
                            raise

                    redirect_chat_id = None
                    try:
                        if not owner_key:
                            owner_key, owner_type = get_owner(request)
                        if not active_chat_id or not get_chat_session(active_chat_id, owner_key):
                            active_chat_id = create_chat_session(owner_key, owner_type, title=generate_chat_title(query))
                        request.session["active_chat_id"] = active_chat_id

                        add_search_to_chat(
                            active_chat_id, owner_key, query, topic_key, keywords, targeting_platform,
                            match_phrases=kw.get("match_phrases"),
                            website_only=True,
                            website_evidence={
                                "url": evidence["url"],
                                "structured_evidence": evidence["structured_evidence"],
                                "evidence_quality": evidence["evidence_quality"],
                            },
                        )
                        if keywords:
                            try:
                                save_last_website_context_to_chat(
                                    active_chat_id, owner_key,
                                    {
                                        "url": evidence["url"],
                                        "topic_key": topic_key,
                                        "keywords": keywords,
                                        "match_phrases": kw.get("match_phrases"),
                                        "business": (
                                            (evidence.get("structured_evidence") or {}).get("business")
                                            or (evidence.get("structured_evidence") or {}).get("title")
                                        ),
                                        "structured_evidence": evidence.get("structured_evidence"),
                                    },
                                )
                            except Exception as exc:
                                log.warning(f"Saving last website context failed for chat_id={active_chat_id}: {exc}")
                        redirect_chat_id = active_chat_id
                    except Exception as exc:
                        log.warning(f"Saving website-only search failed for query={query!r}: {exc}")

                    if redirect_chat_id:
                        return RedirectResponse(url=f"/chat/{redirect_chat_id}", status_code=303)
                    return RedirectResponse(url=chat_home_url(), status_code=303)
                # else: evidence fetch failed — fall through to the EXISTING
                # clarify/chat fallback-reply behavior below exactly as it
                # works today (do not introduce a new failure mode).
            else:
                # Otherwise: intent is "search" (directly, or resolved to
                # "search" via CLARIFY-SELF-RESOLVE above) and there IS
                # request-shaped language alongside the URL — force intent to
                # "search" if it isn't already, and let INTEGRATION POINT 2
                # (inside the search-type branch below) handle the
                # topic-vs-website connection check instead of the plain
                # WEBSITE-URL KEYWORD EXTRACTION call that used to run there.
                intent = "search"

        # ── CHAT-TYPE, BLOCKED-TYPE, OR CLARIFY-TYPE MESSAGE: answer/decline/ ──
        # ── ask directly, never touch the keyword-generation / job-queue /   ──
        # ── signal-matching pipeline at all. (v6: "blocked" reuses the exact ──
        # ── same handling as "chat"; "clarify" reuses it too — same message  ──
        # ── shape, same redirect — only where the answer text comes from     ──
        # ── below differs. "clarify" only ever reaches here if the           ──
        # ── CLARIFY-SELF-RESOLVE step above couldn't resolve a topic, AND    ──
        # ── (if a URL was present) BEHAVIOR 1 above couldn't produce a       ──
        # ── summary reply.)                                                  ──
        if intent in ("chat", "blocked", "clarify"):
            research_offer = None
            if intent == "blocked":
                # Never re-sent to Claude for a fallback — a canned decline is
                # enough, and there's no reason to hand harmful content to
                # another prompt just to get a polite "no".
                answer = (chat_reply or "").strip() or CLAUDE_BLOCKED_FALLBACK_REPLY
            elif intent == "clarify":
                # Same pattern: never re-sent to Claude for a fallback — a
                # consultant-style clarifying question is enough if the
                # router's own reply text was missing/unusable for some
                # reason.
                answer = _checked_chat_reply((chat_reply or "").strip()) if (chat_reply or "").strip() else CLAUDE_CLARIFY_FALLBACK_REPLY
            else:
                answer = _checked_chat_reply((chat_reply or "").strip()) if (chat_reply or "").strip() else ""
                if not answer:
                    # (GROUNDED ANSWERS) No second, general-purpose LLM call: a
                    # missing router reply gets an honest, fixed message.
                    answer = CHAT_UNAVAILABLE_REPLY
                if (not routed.get("smalltalk_fast_path") and not router_had_evidence
                        and is_business_question(query)):
                    # (GROUNDED ANSWERS) A business / market question the router
                    # answered as conversation, with no collected evidence in
                    # hand: never show model-written advice as Flintel's answer.
                    # Verified capabilities + an offer to run the real search.
                    info = exploratory_target(query)
                    research_offer_query = info["offer"] if info else " ".join(query.split())[:200]
                    answer = exploratory_reply(info) if info else scope_reply(research_offer_query)
                    research_offer = {"query": research_offer_query, "answer": answer}

            redirect_chat_id = None
            try:
                if not owner_key:
                    owner_key, owner_type = get_owner(request)
                if not active_chat_id or not get_chat_session(active_chat_id, owner_key):
                    active_chat_id = create_chat_session(owner_key, owner_type, title=generate_chat_title(query))
                request.session["active_chat_id"] = active_chat_id

                add_chat_message_to_chat(active_chat_id, owner_key, query, answer)
                if research_offer:
                    set_chat_research_offer(active_chat_id, owner_key, research_offer)   # (GROUNDED ANSWERS)
                try:
                    append_to_chat_summary(active_chat_id, owner_key, query, answer)
                except Exception as exc:
                    log.warning(f"Updating chat summary failed for chat_id={active_chat_id}: {exc}")
                redirect_chat_id = active_chat_id
            except Exception as exc:
                log.warning(f"Saving {intent}-type message failed for query={query!r}: {exc}")

            if redirect_chat_id:
                return RedirectResponse(url=f"/chat/{redirect_chat_id}", status_code=303)
            return RedirectResponse(url=chat_home_url(), status_code=303)

        # ── SEARCH-TYPE MESSAGE: everything below is the v1-v7 pipeline,   ──
        # ── UNCHANGED except for WHERE `keywords` comes from and the new   ──
        # ── `time_window_days` value carried alongside it. (This branch is ──
        # ── now also reached by a "clarify" message the CLARIFY-SELF-      ──
        # ── RESOLVE step above successfully resolved — from this point on  ──
        # ── it is treated 100% identically to any other search message.)   ──

        # ─────────────────────────────────────────────────────────────────────
        # WEBSITE-URL KEYWORD EXTRACTION (INTEGRATION POINT 2) — if the user's
        # message itself contains a website URL, this decides between
        # BEHAVIOR 2 ("find leads/customers/posts related to MY site", no
        # separately-named topic — cache-aware via get_or_fetch_website_
        # evidence(), falling back to the ORIGINAL, UNCHANGED
        # extract_keywords_from_website() call) and BEHAVIOR 3 (a SEPARATE
        # named topic alongside the URL, checked against the site's own
        # content via website_intelligence.check_topic_matches_website()).
        # Uses ONLY website_intelligence.py's/logics.py's own functions for
        # the new logic — no reimplementation here.
        #
        # `website_context_url` is set whenever BEHAVIOR 2 or BEHAVIOR 3
        # actually produced website-derived keywords for this message — used
        # further below (AFTER the main add_search_to_chat() call) to persist
        # a fresh `last_website_context` for the VAGUE WEBSITE FOLLOW-UP
        # REUSE feature above to pick up on a later message in this chat.
        # ─────────────────────────────────────────────────────────────────────
        website_context_url = None
        # (URL+PROMPT MERGE) Router ki di hui keywords/phrases, is se PEHLE ke
        # kisi bhi website-derived override se pehle capture ki gayi hain.
        prompt_keywords_from_router = list(routed_keywords) if routed_keywords else []
        prompt_phrases_from_router = list(routed_match_phrases) if routed_match_phrases else []
        behavior2_website_keywords = False
        # (FRESH KEYWORDS FROM SAVED EVIDENCE) Set only when BEHAVIOR 2's
        # cached-evidence branch, or BEHAVIOR 3's confirmed-match branch,
        # actually had a structured_evidence dict available — persisted
        # alongside last_website_context below so a later, URL-less
        # follow-up can generate fresh keywords from it without ever
        # re-fetching the website. Stays None on every other path.
        website_structured_evidence_for_save = None
        # (BUG 1) Set whenever BEHAVIOR 2/3 (or BEHAVIOR 1 above) manages to
        # pull a short business/title seed out of the website's own
        # evidence — used ONLY by the final generate_fuzzy_keywords()
        # safety-net fallback further below, so a fuzzy-keyword fallback
        # never has to fall back to seeding itself with the raw URL string.
        website_seed_for_fallback = None
        detected_url = _extract_first_url(query)
        if detected_url:
            # Same pure-Python heuristic used in INTEGRATION POINT 1 above,
            # reused here for the SAME underlying question: is there real
            # request-shaped language beyond just referencing/pasting the
            # link? No separately-named topic (BEHAVIOR 2) vs a separately
            # named topic alongside the URL (BEHAVIOR 3 candidate).
            try:
                uat = routed.get("url_ask_type")
                if uat == "generic_own_business":
                    has_named_topic = False
                elif uat == "specific_topic":
                    has_named_topic = True
                else:
                    # router ne nahi bataya (fail/None): purana heuristic backup
                    has_named_topic = (
                        website_intelligence.has_request_shaped_language(query, detected_url)
                        and not website_intelligence.is_generic_leadgen_ask(query)
                    )
            except Exception as exc:
                log.warning(f"has_request_shaped_language failed for url={detected_url!r}: {exc}")
                has_named_topic = False

            if not has_named_topic:
                # BEHAVIOR 2 — "find me leads/customers/posts related to my
                # site" with no separately-named topic. Cache-aware: tries
                # the shared website-evidence cache/fetch first (the SAME
                # get_or_fetch_website_evidence() BEHAVIOR 1 uses), so a
                # site already fetched earlier in this chat isn't fetched a
                # second time. Any failure, missing evidence, or a "failed"
                # evidence_quality falls straight through to the ORIGINAL
                # fetch_website_text() + extract_keywords_from_website()
                # path exactly as it worked before this feature — a pure
                # safety net, no new failure mode.
                if credit_store is not None or guest_gate.configured_limit() > 0:
                    # (SEARCH CREDITS) this branch always ends as a search unless the
                    # time-range step later asks a question; parse_time_range is pure,
                    # so evaluating it here gives the same answer it gives below
                    try:
                        _peek_range = timerange.parse_time_range(query, reference_utc, _request_timezone(request, tz))
                    except Exception:
                        _peek_range = None
                    if not isinstance(_peek_range, timerange.Clarification):
                        early_denial = _guest_gate_precheck(request, query, owner_key, active_chat_id)   # (GUEST GATE)
                        if early_denial is None:
                            early_denial = _credit_precheck_response(request, credit_store, credit_rid, query,
                                                                     owner_key, active_chat_id, routed=routed)
                        if early_denial is not None:
                            return early_denial
                website_evidence = None
                try:
                    website_evidence = get_or_fetch_website_evidence(detected_url, query, _call_claude)
                except Exception as exc:
                    log.warning(f"Website evidence fetch failed for url={detected_url!r}: {exc}")
                    website_evidence = None

                used_cached_evidence = False
                if website_evidence and website_evidence.get("evidence_quality") != "failed":
                    kw = None
                    try:
                        kw = generate_keywords_for_website_request(
                            query, website_evidence["url"], website_evidence["structured_evidence"]
                        )
                    except Exception as exc:
                        log.warning(f"Website keyword generation failed for url={website_evidence.get('url')!r}: {exc}")
                        kw = None
                    # (BUG 1) A usable business/title seed came out of this
                    # evidence regardless of whether keyword generation
                    # itself succeeded — captured here so the final
                    # generate_fuzzy_keywords() safety net below never has
                    # to seed itself with the raw URL string.
                    _se = website_evidence.get("structured_evidence") or {}
                    website_seed_for_fallback = (_se.get("business") or _se.get("title") or "")[:80] or None
                    if kw and kw.get("keywords"):
                        routed_keywords = kw["keywords"]
                        routed_match_phrases = kw.get("match_phrases")
                        log.info(f"Website-derived keywords used | url={detected_url!r} | keywords={routed_keywords}")
                        website_answer_context = website_intelligence.format_structured_summary_for_answer(
                            _evidence_to_structured_summary(website_evidence.get("structured_evidence"))
                        )
                        website_context_url = website_evidence.get("url") or detected_url
                        behavior2_website_keywords = True
                        website_structured_evidence_for_save = website_evidence.get("structured_evidence")
                        used_cached_evidence = True

                if not used_cached_evidence:
                    # PURANA path — safety net, unchanged, except the site
                    # is no longer re-fetched if we already have its text
                    # from the evidence cache above (BUG 1).
                    website_keywords = None
                    website_text = None
                    website_extraction_result = None
                    try:
                        website_text = (website_evidence or {}).get("combined_text") or fetch_website_text(detected_url)
                        website_extraction_result = extract_keywords_from_website(query, detected_url, website_text)
                    except Exception as exc:
                        log.warning(f"Website fetch/keyword-extraction failed for url={detected_url!r}: {exc}")
                        website_extraction_result = None
                    if website_extraction_result:
                        website_keywords = website_extraction_result.get("keywords")
                        if website_keywords:
                            routed_keywords = website_keywords
                            routed_match_phrases = website_extraction_result.get("match_phrases")
                            log.info(f"Website-derived keywords used | url={detected_url!r} | keywords={routed_keywords}")
                            website_context_url = detected_url
                            behavior2_website_keywords = True
                        website_answer_context = website_intelligence.format_structured_summary_for_answer(
                            website_extraction_result.get("structured_summary")
                        )
            else:
                # BEHAVIOR 3 candidate — a separately named topic alongside
                # the URL: check whether that topic genuinely connects to
                # what the website offers, via ONE combined Claude call that
                # produces both the match verdict and (if it matches) the
                # keyword list in one shot. The website text fed into that
                # check is now sourced from the shared evidence cache first
                # (get_or_fetch_website_evidence()'s own "combined_text"),
                # to avoid a redundant fetch — falling back to
                # fetch_website_text() exactly as before whenever the cache
                # doesn't have it.
                website_text_for_match = None
                topic_match_result = None
                # (FRESH KEYWORDS FROM SAVED EVIDENCE) Initialized BEFORE the
                # try below so it is always defined by the time the
                # confirmed-match branch further down reads it, even if the
                # try block raises before its own inner assignment runs.
                cached_evidence_for_match = None
                try:
                    cached_evidence_for_match = None
                    try:
                        cached_evidence_for_match = get_or_fetch_website_evidence(detected_url, query, _call_claude)
                    except Exception as exc:
                        log.warning(f"Website evidence fetch failed for url={detected_url!r}: {exc}")
                        cached_evidence_for_match = None

                    website_text_for_match = (
                        cached_evidence_for_match.get("combined_text")
                        if cached_evidence_for_match and cached_evidence_for_match.get("combined_text")
                        else fetch_website_text(detected_url)
                    )
                    topic_match_result = website_intelligence.check_topic_matches_website(
                        query, detected_url, website_text_for_match, call_claude_fn=_call_claude
                    )
                except Exception as exc:
                    log.warning(f"Topic-vs-website check failed for url={detected_url!r}: {exc}")
                    topic_match_result = None

                if not topic_match_result or not isinstance(topic_match_result.get("topic_matches_website"), bool):
                    # Inconclusive/failure — fall straight through to the
                    # EXISTING behavior as if this integration point didn't
                    # exist: the plain extract_keywords_from_website() call,
                    # feeding the EXISTING safety-net chain
                    # (routed_keywords -> generate_fuzzy_keywords()) exactly
                    # as before this feature.
                    website_extraction_result = None
                    try:
                        website_text = (
                            website_text_for_match
                            if website_text_for_match is not None
                            else fetch_website_text(detected_url)
                        )
                        website_extraction_result = extract_keywords_from_website(query, detected_url, website_text)
                    except Exception as exc:
                        log.warning(f"Website fetch/keyword-extraction failed for url={detected_url!r}: {exc}")
                        website_extraction_result = None
                    if website_extraction_result:
                        website_keywords = website_extraction_result.get("keywords")
                        if website_keywords:
                            routed_keywords = website_keywords
                            routed_match_phrases = website_extraction_result.get("match_phrases")
                            log.info(f"Website-derived keywords used | url={detected_url!r} | keywords={routed_keywords}")
                            website_context_url = detected_url
                        website_answer_context = website_intelligence.format_structured_summary_for_answer(
                            website_extraction_result.get("structured_summary")
                        )
                elif topic_match_result["topic_matches_website"] is True:
                    # Topic genuinely connects to the website — use the
                    # keywords produced by the SAME call, exactly like
                    # extract_keywords_from_website()'s existing output is
                    # used today. The structured summary also comes straight
                    # from this SAME call's own "structured_summary" field —
                    # no separate summarize_website_structured() call needed.
                    # generate_keywords_for_website_request() is deliberately
                    # NOT called again here — the keywords from this SAME
                    # check_topic_matches_website() call are reused as-is.
                    # (PHRASE-MATCHING FEATURE) topic_match_result comes from
                    # website_intelligence.check_topic_matches_website(),
                    # which is out of scope for this feature and does not
                    # return match_phrases — routed_match_phrases simply
                    # stays None for this path, which get_matched_signals()
                    # already handles gracefully (falls back to the
                    # existing keyword-based check).
                    if topic_match_result.get("keywords"):
                        routed_keywords = topic_match_result["keywords"]
                        log.info(
                            f"Topic-vs-website match confirmed | url={detected_url!r} | "
                            f"keywords={routed_keywords}"
                        )
                        website_context_url = detected_url
                        website_structured_evidence_for_save = (cached_evidence_for_match or {}).get("structured_evidence")
                    website_answer_context = website_intelligence.format_structured_summary_for_answer(
                        topic_match_result.get("structured_summary")
                    )
                else:
                    # BEHAVIOR 3's actual trigger — the stated topic does NOT
                    # connect to this website: tell the user plainly instead
                    # of enqueuing an irrelevant search, and skip the rest of
                    # the search pipeline for this request entirely.
                    mismatch_answer = website_intelligence.build_topic_mismatch_reply(query)

                    redirect_chat_id = None
                    try:
                        if not owner_key:
                            owner_key, owner_type = get_owner(request)
                        if not active_chat_id or not get_chat_session(active_chat_id, owner_key):
                            active_chat_id = create_chat_session(owner_key, owner_type, title=generate_chat_title(query))
                        request.session["active_chat_id"] = active_chat_id

                        add_chat_message_to_chat(active_chat_id, owner_key, query, mismatch_answer)
                        try:
                            append_to_chat_summary(active_chat_id, owner_key, query, mismatch_answer)
                        except Exception as exc:
                            log.warning(f"Updating chat summary failed for chat_id={active_chat_id}: {exc}")
                        redirect_chat_id = active_chat_id
                    except Exception as exc:
                        log.warning(f"Saving topic-mismatch reply failed for query={query!r}: {exc}")

                    if redirect_chat_id:
                        return RedirectResponse(url=f"/chat/{redirect_chat_id}", status_code=303)
                    return RedirectResponse(url=chat_home_url(), status_code=303)

        # (URL+PROMPT MERGE) BEHAVIOR 2 (URL + generic ask, no separately-named
        # topic) mein website-derived keywords ne router ki prompt-based keywords
        # ko override kar diya tha — yahan dono ko merge karte hain (prompt pehle,
        # phir website), taake user ka apna prompt bhi search mein reflect ho.
        # BEHAVIOR 1 / BEHAVIOR 3 / follow-up reuse mein behavior2_website_keywords
        # False rehta hai, isliye wahan yeh block kabhi nahi chalta.
        if URL_PROMPT_MERGE_ENABLED and behavior2_website_keywords and (prompt_keywords_from_router or prompt_phrases_from_router):
            merged_kw = _merge_unique(prompt_keywords_from_router[:URL_PROMPT_MAX_KEYWORDS], routed_keywords, MAX_KEYWORDS)
            merged_ph = _merge_unique(prompt_phrases_from_router[:URL_PROMPT_MAX_PHRASES], routed_match_phrases, URL_MERGED_MAX_PHRASES)
            if merged_kw:
                routed_keywords = merged_kw
            if merged_ph:
                routed_match_phrases = merged_ph
            log.info(f"URL+prompt keywords merged | prompt_kw={prompt_keywords_from_router[:URL_PROMPT_MAX_KEYWORDS]} | final_kw={routed_keywords}")

        # (unfiltered mode) routed_unfiltered as parsed from the router is NEVER
        # trusted blindly — flintel.is_time_only_request() requires a genuine
        # positive time_window_days before "unfiltered" is allowed to mean
        # anything. This re-assigns routed_unfiltered to the VALIDATED result,
        # so this same, now-safe value is what both the keywords decision below
        # AND the add_search_to_chat(...) call further down use — an
        # unvalidated flag is never allowed to reach either place.
        routed_unfiltered = bool(routed_unfiltered) and flintel.is_time_only_request(routed)

        # (KEYWORD-GENERATION SWAP) Keywords now come from the SAME Claude
        # routing call above instead of the old plain-Python template
        # generator (or, per the features above, from the clarify
        # self-resolve step, the vague-website-follow-up reuse step, or the
        # website-URL extraction step). generate_fuzzy_keywords() is KEPT,
        # unchanged, purely as a safety-net fallback for when none of those
        # produced usable keywords.
        if routed_keywords:
            keywords = routed_keywords
        elif routed_unfiltered:
            # (unfiltered mode) A validated unfiltered request skips keyword
            # generation entirely — get_matched_signals() takes the
            # unfiltered=True early-return path instead of ever needing a
            # keyword list. If routed_unfiltered is False (unvalidated, or the
            # router never set it), this branch is never taken and behavior
            # below is 100% identical to before this feature.
            keywords = []
        else:
            # (BUG 1) fuzzy_seed prefers a short business/title seed pulled
            # from the website's own evidence (website_seed_for_fallback)
            # over the raw query text whenever a URL is present — before
            # this, a fuzzy fallback for a URL-containing query fed the raw
            # URL string itself into generate_fuzzy_keywords(), producing
            # junk keywords.
            fuzzy_seed = query
            if detected_url:
                fuzzy_seed = website_seed_for_fallback or query.replace(detected_url, " ").strip() or query
            log.warning(f"No usable keywords for query={query!r} — fuzzy fallback with seed={fuzzy_seed!r}")
            keywords = generate_fuzzy_keywords(fuzzy_seed)
        keywords = keywords[:MAX_KEYWORDS]

        # (TIME-WINDOW FEATURE) time_window_days is purely a downstream
        # matching/filtering concern — see get_matched_signals() — so it is
        # NOT passed into enqueue_search_job() (the background service's job
        # doesn't change based on it); it's only carried along onto the chat
        # message below so re-matching this same message later stays scoped
        # to the same window the user actually asked for.
        # (DATE/TIME) Explicit publication range from the user's own words. It
        # replaces the router's coarse time_window_days for this message; a
        # materially ambiguous phrase gets one short question instead of a guess.
        time_range_obj = None
        time_window_source = None      # (RANGE ORIGIN) how `time_window_days` came about: "default_recent" (automatic, from a bare recency word) or "explicit_period"
        try:
            _parsed_range = timerange.parse_time_range(query, reference_utc, _request_timezone(request, tz))
        except Exception as exc:
            log.warning(f"Time-range parsing failed for query={query!r} (searching without a range): {exc}")
            _parsed_range = None
        if isinstance(_parsed_range, timerange.Clarification):
            if not owner_key:
                owner_key, owner_type = get_owner(request)
            clarify_chat_id = active_chat_id or chat_id or request.session.get("active_chat_id")
            if not chat_exists(clarify_chat_id, owner_key):
                clarify_chat_id = create_chat_session(owner_key, owner_type, title=generate_chat_title(query))
            request.session["active_chat_id"] = clarify_chat_id
            set_chat_platform(clarify_chat_id, owner_key, platform_display_value(targeting_platform), skipped_platforms)
            return _save_plain_reply_and_redirect(clarify_chat_id, owner_key, query, _parsed_range.question)
        if isinstance(_parsed_range, timerange.TimeRange):
            time_range_obj = _parsed_range
            routed_time_window_days = None

        # (RECENCY, Phase 2 Step 2) "latest / recent / current" with no stated period becomes a real lookback (default
        # config.RECENT_DEFAULT_WINDOW_DAYS); a period or calendar range the user gave always wins; a follow-up that
        # refines an earlier search keeps the constraint that search already had. The result is stored on the message,
        # so retrieval (get_matched_signals), ranking and the answer checks all see the same window.
        try:
            _resolved_q = routed.get("resolved_query") if intent == "search" else None
            _resolved_range = None
            if _resolved_q and _resolved_q != query and time_range_obj is None and not routed_time_window_days:
                try:                          # a period the router carried into its restatement of a follow-up
                    _rr = timerange.parse_time_range(_resolved_q, reference_utc, _request_timezone(request, tz))
                    _resolved_range = _rr if isinstance(_rr, timerange.TimeRange) else None
                except Exception:
                    _resolved_range = None
            _lb_days, _lb_range, _lb_source = timerange.effective_lookback(
                query, _resolved_q, routed_time_window_days, time_range_obj, _resolved_range,
                default_days=getattr(config, "RECENT_DEFAULT_WINDOW_DAYS", 30),
                max_days=getattr(config, "MAX_TIME_WINDOW_DAYS", 3650))
            if _lb_source == "restated_range":
                time_range_obj = _lb_range
            elif _lb_source in ("default_recent", "explicit_period"):
                routed_time_window_days = _lb_days
                time_window_source = _lb_source
            if _lb_source != "none":
                log.info(f"Lookback | query={query!r} | source={_lb_source} | days={routed_time_window_days} | range={bool(time_range_obj)}")
        except Exception as exc:
            log.warning(f"Lookback resolution failed for query={query!r} (searching as routed): {exc}")

        time_window_days = routed_time_window_days
        if not time_window_days:
            time_window_source = None

        # (GENERAL DISCOVERY) "Show me recent threads" / "a general unfiltered sample" names NO topic: it is a request for a sample of
        # what was collected, not a keyword search. The router often gives it no period (so the check above refused it) and, after a
        # follow-up, may even carry the previous topic's keywords; the message itself decides. Such a request becomes a real unfiltered
        # search over the requested period (or the default recent window), with no topic keywords and no intent filter.
        if intent == "search" and not routed_unfiltered and (signal_intel.is_general_discovery_request(query)
                                                           or (not website_context_url and not reuse_website_keywords
                                                               and signal_intel.keywords_are_generic_discovery(keywords))):
            routed_unfiltered = True
            keywords = []
            if not time_window_days and time_range_obj is None:
                time_window_days = int(getattr(config, "RECENT_DEFAULT_WINDOW_DAYS", 30) or 30)
                time_window_source = "default_recent"
            log.info(f"General discovery | query={query!r} | days={time_window_days} | range={bool(time_range_obj)}")

        # (VAGUE WEBSITE FOLLOW-UP REUSE) When this message's keywords were
        # reused from a stored last_website_context, the matching job for
        # them is already collecting data under the ORIGINAL message's
        # topic_key — enqueueing a second, duplicate job here for the SAME
        # keywords under this NEW topic_key would be redundant work with no
        # benefit, so it's skipped. Every other case enqueues exactly as
        # before this feature.
        # (REQUEST KIND) A request that names a PERSON only searches the posts Flintel has ALREADY stored: it never queues a new
        # collection job for that name (no proactive gathering of posts about an individual). Every other request is unchanged.
        _skip_collector_job = (bool(reuse_website_keywords) or routed_request_kind == "person_mentions"
                               or hackernews_only(targeting_platform))        # (HACKER NEWS) HN alone collects nothing: no job

        if credit_store is not None:
            # (SEARCH CREDITS) reserve before any enqueue; the legacy path below is unchanged
            def _save_main_ctx(saved_chat_id):
                if website_context_url and keywords:
                    save_last_website_context_to_chat(
                        saved_chat_id, owner_key or get_owner(request)[0],
                        {
                            "url": website_context_url,
                            "topic_key": topic_key,
                            "keywords": keywords,
                            "match_phrases": routed_match_phrases,
                            "business": website_seed_for_fallback,
                            "structured_evidence": website_structured_evidence_for_save,
                        },
                    )
            credit_message = {
                "query": query, "topic_key": topic_key, "keywords": keywords,
                "targeting_platform": targeting_platform,
                "time_window_days": time_window_days,
                **({"time_window_source": time_window_source} if time_window_source else {}),
                "unfiltered": routed_unfiltered,
                **({"search_mode": search_modes.normalize_mode(search_mode)} if search_mode else {}),   # (SEARCH MODES)
                "website_context": website_answer_context,
                "match_phrases": routed_match_phrases,
                "evidence_required": routed.get("evidence_required"),
                "website_note": "\n\n".join(n for n in (website_note, build_guidance_note(query)
                                                        if routed.get("guidance") else None,
                                                        build_time_range_note(time_range_obj)) if n) or None,
                "resolved_query": routed.get("resolved_query") if intent == "search" else None,
                **({"time_range": time_range_obj.to_doc(reference_utc)} if time_range_obj is not None else {}),
                **({"request_kind": routed_request_kind, "subject": routed_subject} if routed_request_kind else {}),
            }
            return _run_credited_search(
                request, credit_store, credit_rid, query, topic_key, owner_key, owner_type,
                active_chat_id, chat_id, keywords, targeting_platform, credit_message,
                expects_job=not _skip_collector_job, time_range_obj=time_range_obj,
                after_save=_save_main_ctx, routed=routed,
            )

        # (GUEST GATE) legacy path (credit kill switch on): reserve before any job is queued
        guest_token, guest_denial = _guest_reserve(request, owner_key, topic_key, active_chat_id, routed=routed)
        if guest_denial is not None:
            return _guest_gate_denial_response(request, guest_denial, query, _gate_owner(request, owner_key))
        if not _skip_collector_job:
            try:
                enqueue_search_job(topic_key, keywords, targeting_platform)
                if time_range_obj is not None:
                    record_job_time_range(topic_key, time_range_obj)   # (DATE/TIME) hint for the collector
            except BaseException:
                _guest_release(_gate_owner(request, owner_key), guest_token)
                raise

        # Chat/session bookkeeping is best-effort on top of the above: if
        # anything here fails — a stale/corrupt session cookie, a hiccup on the
        # flintel_users_chat collection, a Claude API error, etc. — it must
        # NEVER take down or skip the actual search job that was just queued.
        redirect_chat_id = None
        try:
            if not owner_key:
                owner_key, owner_type = get_owner(request)
            active_chat_id = active_chat_id or chat_id or request.session.get("active_chat_id")
            if not active_chat_id or not get_chat_session(active_chat_id, owner_key):
                active_chat_id = create_chat_session(owner_key, owner_type, title=generate_chat_title(query))
            request.session["active_chat_id"] = active_chat_id
            add_search_to_chat(
                active_chat_id, owner_key, query, topic_key, keywords, targeting_platform,
                time_window_days=time_window_days,
                **({"time_window_source": time_window_source} if time_window_source else {}),
                **({"search_mode": search_modes.normalize_mode(search_mode)} if search_mode else {}),   # (SEARCH MODES)
                unfiltered=routed_unfiltered,
                website_context=website_answer_context,
                match_phrases=routed_match_phrases,
                evidence_required=routed.get("evidence_required"),
                # (DATA-BACKED GUIDANCE) a guidance question adds its instructions to the
                # note the analysis step already receives (extra_context).
                website_note="\n\n".join(n for n in (website_note, build_guidance_note(query)
                                                        if routed.get("guidance") else None,
                                                        build_time_range_note(time_range_obj)) if n) or None,
                resolved_query=routed.get("resolved_query") if intent == "search" else None,   # (MULTI-TURN CONTEXT)
                **({"time_range": time_range_obj.to_doc(reference_utc)} if time_range_obj is not None else {}),
                **({"request_kind": routed_request_kind, "subject": routed_subject} if routed_request_kind else {}),
            )
            # (WEBSITE INTELLIGENCE) Whenever this message's keywords came
            # from the website (BEHAVIOR 2, or a BEHAVIOR 3 confirmed
            # match), persist a fresh last_website_context on this chat —
            # AFTER add_search_to_chat() above, and deliberately WITHOUT
            # website_only (this is a normal Reddit-evidence search, not a
            # website-only reply) — so a later, vague follow-up message in
            # this same chat can reuse it (see the VAGUE WEBSITE FOLLOW-UP
            # REUSE block near the top of this function).
            if website_context_url and keywords:
                try:
                    save_last_website_context_to_chat(
                        active_chat_id, owner_key,
                        {
                            "url": website_context_url,
                            "topic_key": topic_key,
                            "keywords": keywords,
                            "match_phrases": routed_match_phrases,
                            "business": website_seed_for_fallback,
                            "structured_evidence": website_structured_evidence_for_save,
                        },
                    )
                except Exception as exc:
                    log.warning(f"Saving last website context failed for chat_id={active_chat_id}: {exc}")
            redirect_chat_id = active_chat_id
        except Exception as exc:
            log.warning(f"Chat bookkeeping failed for topic_key={topic_key} (job was still queued): {exc}")

        # Stay on the same chat thread — like Claude/ChatGPT keeping you in the
        # conversation you're in, instead of bouncing back to the home screen.
        if redirect_chat_id:
            return RedirectResponse(url=f"/chat/{redirect_chat_id}", status_code=303)
        return RedirectResponse(url=chat_home_url(), status_code=303)
    finally:
        if busy_key:
            _finish_search_submission(request, busy_owner_key, busy_key)


# ─────────────────────────────────────────────────────────────────────────────
# ROUTES — CHATS
# ─────────────────────────────────────────────────────────────────────────────

@app.get("/chats")
def list_chats(request: Request):
    """Sidebar-style list of every chat belonging to the current owner
    (signed-in email, or guest UUID)."""
    owner_key, _owner_type = get_owner(request)
    return {"chats": get_user_chats(owner_key)}


@app.post("/chats/new")
def new_chat(request: Request, title: str = Form(None)):
    """(NEW CHAT BEHAVIOR FIX) Clicking "New chat" now behaves exactly
    like Claude/ChatGPT: it does NOT create any new chat document in
    Mongo, and does NOT touch any existing chat. It only clears
    `active_chat_id` from the session, so the very next page load
    (home()) renders the empty/home search screen with no active chat
    selected — ready for the user to type their first message.

    The actual chat document is still created lazily, exactly as it
    already is: the moment the user's first message is sent via
    POST /search (chat, blocked, clarify, or search intent), that
    existing, UNCHANGED logic creates a new chat via
    create_chat_session() whenever active_chat_id is missing or invalid
    for the current owner. Nothing about that creation logic changed.

    REMOVED (no longer needed): the previous v4.4 FIX reuse-if-empty
    logic that checked whether the currently active chat had zero
    messages and reused it instead of creating a duplicate — that
    problem can no longer occur, since this route itself never creates
    an empty chat anymore for there to be a duplicate of.

    `title` is still accepted as a form parameter for backward-
    compatible form compatibility with any existing frontend that posts
    it, but it is no longer used for anything, since no chat is created
    here to title."""
    request.session.pop("active_chat_id", None)
    return RedirectResponse(url=chat_home_url(), status_code=303)


# (GUEST GATE) the only sign-in error codes a redirect may carry back to a conversation page
GUEST_AUTH_ERRORS = {"google_failed": "Google sign-in didn't complete. Please try again, or sign in with your email."}


@app.get("/chat/{chat_id}")
def view_chat(request: Request, chat_id: str, background_tasks: BackgroundTasks, auth_error: str = None):
    """Opens a specific past chat and makes it active again — this is how
    a returning user (or a user who just logged back in with their email)
    gets the same chat back, including any previously matched post cards
    AND Claude's previously generated answer, exactly as saved.

    Note for the template: render each message's `query`, `results`
    (title, post_text, post_url, platform) as post cards, and
    `claude_answer` as the actual answer text. `keywords` and
    `time_window_days` stay on the message purely for internal use and
    should not be displayed here. (v5) A message with
    `"message_type": "chat"` has no `results` to show (it's always an
    empty list) — just render `query` + `claude_answer` like a normal
    conversational turn, with no post cards underneath. (v6) A polite
    "blocked" decline, a "clarify" clarifying question, and a timeout
    "nothing found yet" answer all use this exact same rendering path
    already — no template changes needed for any of them.

    NOTE (JSON-ANALYSIS-PROMPT SWAP): `claude_answer` will now typically
    be a raw JSON string for search-type messages. This template contract
    note is left exactly as it was — no template/rendering changes were
    made as part of that swap, per what was asked.

    (STREAMING WIRING FIX) Before filling anything in, this now looks at
    the LAST message in the chat: if it has a `topic_key` and its
    `claude_answer` is still falsy, that message's `topic_key` is passed
    to `_fill_in_message_outputs()` as `skip_topic_key`, so a template's
    streaming JS is expected to open
    `GET /chat/{chat_id}/stream?topic_key=...` for that one message
    instead."""
    owner_key, _owner_type = get_owner(request)
    chat = get_chat_session(chat_id, owner_key)
    if not chat:
        return RedirectResponse(url=chat_home_url(), status_code=303)

    request.session["active_chat_id"] = chat_id

    # (STREAMING WIRING FIX) Identify the one freshly-added search-type
    # message (if any) still waiting on its very first answer, so it can
    # be reserved for the new streaming route instead of being filled in
    # here like every other message.
    pending_stream_topic_key = None
    messages = chat.get("messages") or []
    if messages:
        latest_msg = messages[-1]
        if latest_msg.get("topic_key") and latest_msg.get("claude_answer") is None and not turn_control.is_closed(latest_msg):
            pending_stream_topic_key = latest_msg["topic_key"]       # (STOP) a stopped turn is never streamed again

    # (NON-BLOCKING CHAT PAGE) Older SEARCH-type messages still missing their
    # post cards / answer are no longer filled in here (that ran a full posts
    # scan before the page could render). They are recorded in the durable
    # queue and finished by the turn-finisher worker with the same
    # _fill_in_message_outputs() logic; they render as "Researching" until
    # then, exactly as before while their answer was being generated.
    if messages:
        schedule_unfinished_turns(chat_id, owner_key, messages, skip_topic_key=pending_stream_topic_key)

    return templates.TemplateResponse(
        request,
        "chat.html",
        {
            "user": get_current_user(request),
            "chat": chat,
            "chats": get_user_chat_list(owner_key),
            "pending_stream_topic_key": pending_stream_topic_key,
            # (GUEST GATE) set only for a guest who has used the allowance AND whose completed search is this
            # conversation: the page shows the answer, then opens the sign-up modal. A refresh keeps it.
            # While one of its searches is still unanswered (e.g. a refresh after a crash between the count and the
            # stored answer) the modal waits: the stream delivers the answer first and then opens it.
            "guest_gate_state": (None if any(m.get("message_type") != "chat" and m.get("claude_answer") is None
                                             and not turn_control.is_closed(m)
                                             for m in (chat.get("messages") or []))
                                 else guest_gate.auth_required_for(owner_key, chat_id)),
            "guest_auth_error": GUEST_AUTH_ERRORS.get(auth_error or ""),
            # (PLATFORM PERSISTENCE) the chat reopens with its own platform choice;
            # older chats fall back to their latest search's platform.
            "selected_platform": _chat_platform_display(chat),
            "unsearched_platforms": _chat_unsearched_platforms(chat),
        },
    )


@app.get("/chat/{chat_id}/stream")
def stream_answer(request: Request, chat_id: str, topic_key: str):
    """(STREAMING ADD-ON, rebuilt by SIMULATED-STREAM FIX) Server-Sent-
    Events endpoint: delivers Claude's analysis answer for one specific
    search-type message (identified by `topic_key`, within this chat) as
    a sequence of small paced chunks, so a template can show it arriving
    with the same "typing" impression as Claude.ai/ChatGPT.

    Each SSE event is a JSON payload on a `data:` line:
      {"delta": "<next chunk of text>"}   -- zero or more, as text is paced out
      {"done": true}                       -- exactly once, when finished
      {"error": "<short reason>"}          -- instead of the above, on failure

    (SIMULATED-STREAM FIX) The text streamed out here is NOT Claude's raw
    token-by-token output. `event_generator()` first calls the existing,
    UNCHANGED, blocking `analyze_with_claude()` to get the COMPLETE
    answer, runs it through `_patch_post_urls_into_answer()`, THEN paces
    that final string out in small pieces (`STREAM_CHUNK_CHARS`
    characters, `STREAM_CHUNK_DELAY_SECONDS` pause between pieces) to
    reproduce the live-typing impression.

    On successful completion, this SAME already-patched string is saved
    via the EXACT SAME save_claude_answer_to_chat() /
    append_to_chat_summary() / save_signal_results_to_chat() calls
    already used by _fill_in_message_outputs().

    Unchanged guard: if the target message's `claude_answer` is already
    truthy, this immediately replays that cached text as a single `delta`
    event followed by `done`, and returns — it never redoes any
    matching/Claude work for a message that already has its answer.

    (WEBSITE INTELLIGENCE) Immediately after that cached-answer guard, and
    BEFORE the normal get_matched_signals()/get_evidence_with_topup() call
    below, a message saved with `website_only: True` (BEHAVIOR 1 in
    search()) is served by its OWN generator entirely — it never touches
    signal matching at all, and instead re-derives (or replays, if another
    request for the same owner is already in flight) a website-insight
    answer straight from the message's stored `website_evidence` via
    website_intelligence.build_website_insight_answer().

    (TIME-WINDOW FEATURE) The ONLY change in this route: the
    get_matched_signals() call now also passes
    `since_days=msg.get("time_window_days")` — for every message with no
    stored time window (every message from before this feature, and any
    new message where the user gave no time range) this is None and
    behaves exactly as before.

    (EVIDENCE-BUDGET FEATURE) The ONLY other change in this route:
    every get_matched_signals() call that decides the primary/polling
    matched-signal pool now also passes `limit=effective_evidence_limit`
    — computed once, right after `msg` is fetched, from
    `msg.get("evidence_required")`, clamped between MIN_ANALYSIS_EVIDENCE
    and MAX_ANALYSIS_EVIDENCE exactly like index.py's own
    `_complete_message_answer_and_results()` / `_timeout_fallback_answer()`
    do — and the merge_matched_and_google_results() call now also passes
    `max_total=effective_evidence_limit`, so a streamed answer's evidence
    pool can never exceed (or be capped differently than) the
    non-streaming path's. For every message with no stored
    `evidence_required` (every message predating this feature), this
    resolves to MIN_ANALYSIS_EVIDENCE exactly as before — zero behavior
    change for old/non-search messages.

    (BUG FIX 2b) The results-gating decision inside event_generator() now
    goes through the shared _finalize_answer_and_results() helper
    (imported from index.py) instead of its own separate inline
    "no_data format -> hide results" check, applied BEFORE the answer is
    paced out — so a streamed answer and the cached/re-rendered version
    of it can never disagree on whether real matched posts get shown.

    (GOOGLE-FALLBACK POLLING FIX) The very FIRST message of any new chat
    is always served by THIS route, never by _fill_in_message_outputs()
    (view_chat() reserves it via skip_topic_key) — so before this fix,
    if the initial get_matched_signals() call above found nothing, this
    route answered immediately from an empty list, with no waiting, no
    RESPONSE_TIMEOUT check, and no Google-search fallback ever
    triggered. Because the answer got cached right away,
    _fill_in_message_outputs() would see claude_answer already set on
    every later reload and skip the message entirely — so the Google
    fallback logic could never run for a chat's first message at all.
    Now, if the initial call finds nothing, event_generator() polls
    get_matched_signals() again every ~2 seconds (checking
    should_trigger_google_fallback() on each iteration, exactly like
    _fill_in_message_outputs() already does) until either real signals
    appear or RESPONSE_TIMEOUT is reached — at which point it falls back
    to whatever Google-search stub results are already stored, mirroring
    _timeout_fallback_answer()'s own behavior exactly, so the streamed
    answer stays consistent with the non-streaming path. If the initial
    call already found something, none of this polling ever runs — zero
    change to that already-working case.

    (DUPLICATE-REFRESH FIX) Before doing any of its own work,
    event_generator() now checks `_is_owner_busy(_busy_key)`. If a
    Claude call for this SAME owner is already in flight — e.g. this
    exact SSE connection got dropped and the browser's EventSource
    reconnected, or the chat page was refreshed while the very first
    stream request for this message was still running — this does NOT
    start a second, independent `analyze_with_claude()` call. Instead it
    waits (bounded by RESPONSE_TIMEOUT) for the in-flight call to finish
    and cache the answer, then replays that cached answer exactly like
    the existing `claude_answer already truthy` branch above does. Only
    if the in-flight call never finishes within that window does this
    fall through to running its own call, so a genuine stall can never
    hang the page forever. See event_generator()'s own comment below for
    the full rationale.

    (SCAN FIX, STEP 4 — NON-BLOCKING STREAM) When
    config.NONBLOCKING_STREAM_ENABLED is on (default), the
    get_evidence_with_topup() scan no longer runs synchronously BEFORE
    the StreamingResponse is returned. It is started in the background
    from inside event_generator() via logics.acquire_scan() (single-flight
    per (chat_id, topic_key) when config.SINGLE_FLIGHT_SCAN_ENABLED is
    on), so the browser gets its first bytes (retry + progress 0%)
    immediately, the Google fallback trigger and search-progress thread
    start alongside the scan instead of after it, and the RESPONSE_TIMEOUT
    (strict: min(RESPONSE_TIMEOUT, STRICT_WAIT_SECONDS)) deadline is
    actually enforced while the scan is still running. handle.release()
    runs in the generator's finally, so a client disconnect cancels the
    scan unless another request is still waiting on it. With the flag
    off, the old synchronous call is used, exactly as before."""
    owner_key, _owner_type = get_owner(request)
    chat = get_chat_session(chat_id, owner_key)

    if not chat:
        def _no_chat():
            yield f"data: {json.dumps({'error': 'chat not found'})}\n\n"
        return StreamingResponse(_no_chat(), media_type="text/event-stream")

    msg = next(
        (m for m in reversed(chat.get("messages") or []) if m.get("topic_key") == topic_key),
        None,
    )
    if not msg:
        def _no_msg():
            yield f"data: {json.dumps({'error': 'message not found'})}\n\n"
        return StreamingResponse(_no_msg(), media_type="text/event-stream")

    # (EVIDENCE-BUDGET FEATURE) Computed once, right after `msg` is
    # resolved, and reused for every get_matched_signals()/
    # merge_matched_and_google_results() call below — mirrors index.py's
    # own non-streaming _complete_message_answer_and_results()/
    # _timeout_fallback_answer() clamp exactly, so a streaming and a
    # non-streaming answer for the same message can never end up with a
    # different evidence budget. Messages with no stored
    # "evidence_required" (every message predating this feature) fall
    # back to MIN_ANALYSIS_EVIDENCE here, then get clamped against
    # MAX_ANALYSIS_EVIDENCE like any other value.
    effective_evidence_limit = min(
        msg.get("evidence_required") or MIN_ANALYSIS_EVIDENCE,
        MAX_ANALYSIS_EVIDENCE,
    )
    _gk = guest_gate.gate_owner(owner_key, msg)      # (GUEST GATE) the identity the gate knows this search by
    _busy_key = busy_scope_key(owner_key, chat_id)   # (CONCURRENT CHATS) this chat's busy flag, not the owner's
    _turn_id = msg.get("request_id") or f"topic:{topic_key}"     # (STOP) which running turn a stop signal is for

    # Already generated/cached earlier (via the normal blocking path, or
    # a previous call to this same route) — replay it instead of ever
    # re-calling Claude for it again.
    if msg.get("claude_answer"):
        cached_answer = msg["claude_answer"]

        def _cached():
            # (SSE RECONNECT-LOOP FIX) Sent as the very first line, before any
            # data payload — tells the browser's EventSource to wait 24 hours
            # before attempting any reconnection to this URL, per the SSE
            # spec's "retry:" field. This does not change what data is sent or
            # how the client processes it (the client's own source.close() on
            # "done" is unchanged and still the primary mechanism) — it is a
            # pure safety net against the browser's native auto-reconnect
            # racing ahead of that client-side close() call, which is
            # especially likely for a response this fast (no Claude call
            # needed on this branch).
            yield "retry: 86400000\n\n"
            yield f"data: {json.dumps({'delta': cached_answer})}\n\n"
            # (FRONTEND CLOSEST-MATCHES FEATURE — additive only) Includes
            # this message's already-saved matched results in the "done"
            # payload, exactly like the main completion path below, so a
            # replayed/cached answer can render its "closest matches"
            # post cards the same way a freshly-streamed one does. New
            # field only — the existing "done": true contract is
            # untouched for any client that doesn't read it.
            yield f"data: {json.dumps({'done': True, 'results': msg.get('results') or [], **_guest_done_extra(_gk, chat_id)})}\n\n"
        return StreamingResponse(_cached(), media_type="text/event-stream")

    # (STOP) A turn the user already stopped is never worked on again — not by a reload, a reconnect or a second tab. It
    # answers at once with the stopped event; nothing is scanned, no model is called, nothing is saved.
    # A turn whose analysis genuinely FAILED is not silently run again by a refresh: the stream reports the stored state.
    if msg.get("failed_at") and not msg.get("claude_answer") and not msg.get("cancelled_at"):
        def _failed_turn():
            yield "retry: 86400000\n\n"
            yield f"data: {json.dumps({'error': 'analysis failed'})}\n\n"
        return StreamingResponse(_failed_turn(), media_type="text/event-stream")

    if msg.get("cancelled_at"):
        def _stopped_turn():
            yield "retry: 86400000\n\n"
            yield f"data: {json.dumps({'cancelled': True})}\n\n"
        return StreamingResponse(_stopped_turn(), media_type="text/event-stream")

    # (STOP) helpers shared by both generators below
    def _make_stop_checker(stop_evt):
        last = {"t": 0.0}

        def stopped():
            if stop_evt.is_set():
                return True
            now = time.monotonic()
            if now - last["t"] >= _STOP_POLL_SECONDS:          # a stop that arrived through another request / process
                last["t"] = now
                if is_turn_cancelled(chat_id, owner_key, topic_key, msg.get("request_id")) is True:   # strictly True: never a truthy stub
                    stop_evt.set()
                    return True
            return False
        return stopped

    def _stopped_events():
        """The stopped notice. A stopped search is an INCOMPLETE one for the guest gate (the visitor keeps the allowance
        unless the answer was already counted), exactly like a dropped connection."""
        guest_gate.on_search_incomplete(_gk, msg.get("request_id"))
        yield f"data: {json.dumps({'cancelled': True})}\n\n"

    _lease_hb = {}                      # the heartbeat of THIS stream's busy flag + slot (stopped in _release_busy)

    def _release_busy(stop_evt):
        """End of a generator: give this chat's busy flag back — unless the turn was stopped. The stop route already cleared
        it so that a retry can start at once, and the retry may own the flag now; this (older) generator must not clear it."""
        try:
            if _lease_hb.get("stop"):
                _lease_hb["stop"]()                      # no more heartbeats once this generator ends (completion, stop, failure)
            stopped = stop_evt.is_set() or is_turn_cancelled(chat_id, owner_key, topic_key, msg.get("request_id")) is True
            if not stopped:
                _clear_owner_busy(_busy_key)
        finally:
            turn_control.discard(owner_key, chat_id, _turn_id, stop_evt)

    # (WEBSITE INTELLIGENCE) A website-only message (BEHAVIOR 1 in
    # search()) never goes through signal matching at all — it is served
    # entirely from its own stored `website_evidence`, via a dedicated
    # generator. Placed right after the cached-answer replay above and
    # BEFORE the normal get_evidence_with_topup()/`matched` computation
    # below, so this branch never triggers any of that normal-path work.

    # (STREAM LEASE) While this stream works on the turn it holds the turn's
    # lease in the turn-finisher queue, so the background worker never
    # processes the same turn at the same time. token: held; None: a worker
    # is on this turn right now (wait for its answer, below); False: queue
    # unavailable (proceed exactly as before). Released in finally — normal
    # end, error or client disconnect — which hands a dropped turn straight
    # to the worker.
    turn_lease = {"token": False}

    def _with_turn_lease(gen):
        turn_lease["token"] = turn_finisher.hold_for_stream(chat_id, owner_key, topic_key)
        try:
            yield from gen
        finally:
            turn_finisher.release_stream(chat_id, owner_key, topic_key, turn_lease["token"])

    if msg.get("website_only"):
        def _website_only_generator():
            # (SSE RECONNECT-LOOP FIX) Same safety net as the _cached()
            # branch above.
            yield "retry: 86400000\n\n"

            # (DUPLICATE-REFRESH GUARD) Same shape as the main
            # event_generator()'s own guard below: if a Claude call for
            # this SAME owner is already in flight (e.g. a reconnected
            # EventSource for the same message), don't start a second,
            # independent build_website_insight_answer() call — wait
            # (bounded by RESPONSE_TIMEOUT) for the in-flight call to
            # finish and cache the answer, then replay it.
            if _is_owner_busy(_busy_key) or turn_lease["token"] is None:   # (STREAM LEASE) or a worker is on it
                wait_deadline = time.time() + RESPONSE_TIMEOUT
                resolved_answer = None
                resolved_results = None
                while time.time() < wait_deadline:
                    try:
                        fresh_chat = get_chat_session(chat_id, owner_key)
                        fresh_msg = next(
                            (m for m in reversed((fresh_chat or {}).get("messages") or []) if m.get("topic_key") == topic_key),
                            None,
                        )
                    except Exception as exc:
                        log.warning(f"Polling for in-flight website-only answer failed for topic_key={topic_key}: {exc}")
                        fresh_msg = None
                    if fresh_msg and fresh_msg.get("cancelled_at") and not fresh_msg.get("claude_answer"):   # (STOP) the turn being waited for was stopped
                        yield f"data: {json.dumps({'cancelled': True})}\n\n"
                        return
                    if fresh_msg and fresh_msg.get("claude_answer"):
                        resolved_answer = fresh_msg["claude_answer"]
                        resolved_results = fresh_msg.get("results") or []
                        break
                    if not _is_owner_busy(_busy_key) and not turn_finisher.worker_holds(chat_id, owner_key, topic_key):
                        # Owner no longer busy but still no answer saved —
                        # the in-flight call likely failed/cleared without
                        # saving; stop waiting and fall through to running
                        # this request's own call below.
                        break
                    time.sleep(1)

                if resolved_answer is not None:
                    yield f"data: {json.dumps({'delta': resolved_answer})}\n\n"
                    yield f"data: {json.dumps({'done': True, 'results': resolved_results, **_guest_done_extra(_gk, chat_id)})}\n\n"
                    return
                # else: fall through to the normal path below.
                if turn_lease["token"] is None:   # (STREAM LEASE) the worker let go (or stalled): take the turn
                    turn_lease["token"] = turn_finisher.hold_for_stream(chat_id, owner_key, topic_key, force=True)

            _set_owner_busy(_busy_key)
            _lease_hb["stop"] = start_lease_heartbeat(_busy_key)       # a live search keeps its lease however long it runs
            stop_evt = turn_control.register(owner_key, chat_id, _turn_id)       # (STOP)
            _stopped = _make_stop_checker(stop_evt)
            _lease = {}                                      # (GUEST GATE) this runner's work lease (see guest_gate)
            try:
                if _stopped():                               # (STOP) stopped before any work started
                    yield from _stopped_events()
                    return
                # (GUEST GATE) ask the gate BEFORE any model call: a background retry or a superseded search
                # produces nothing while another search of this visitor is admitted
                _verdict = guest_gate.on_work_start(_gk, msg.get("request_id"), topic_key, chat_id, _lease)
                if _verdict != guest_gate.PROCEED:
                    yield from _guest_stop_events(chat_id, owner_key, topic_key, _verdict, _gk, msg.get("request_id"))
                    return
                # Fire the SAME Google-fallback pattern used elsewhere in
                # this route (fire-once guard + background thread), so
                # broader Reddit-evidence collection for this topic keeps
                # running in the background even though the website-insight
                # answer itself arrives immediately. Search-progress
                # generation is deliberately NOT triggered on this branch —
                # there's no waiting/loading period here for it to fill.
                if not _stopped() and flintel.should_trigger_immediately(msg.get("google_fallback_triggered", False)):
                    mark_google_fallback_triggered(chat_id, owner_key, topic_key)
                    threading.Thread(
                        target=_trigger_google_fallback_search,
                        args=(chat_id, owner_key, msg),
                        daemon=True,
                    ).start()
                    msg["google_fallback_triggered"] = True

                ev = msg.get("website_evidence") or {}
                if _stopped():                               # (STOP) before the model call
                    yield from _stopped_events()
                    return
                if not guest_gate.on_work_renew(_gk, msg.get("request_id"), _lease, force=True):
                    # taken over by another runner: no model call, nothing saved or shown by this one
                    yield from _guest_stop_events(chat_id, owner_key, topic_key, guest_gate.WAIT, _gk, msg.get("request_id"))
                    return
                try:
                    answer = website_intelligence.build_website_insight_answer(
                        url=ev.get("url") or msg["query"],
                        query=msg["query"],
                        structured_evidence=ev.get("structured_evidence"),
                        evidence_quality=ev.get("evidence_quality", "thin"),
                        call_claude_fn=_call_claude,
                    )
                except Exception as exc:
                    log.warning(f"Website-insight answer generation failed for topic_key={topic_key}: {exc}")
                    guest_gate.on_search_incomplete(_gk, msg.get("request_id"))   # (GUEST GATE) not completed
                    mark_turn_failed(chat_id, owner_key, topic_key, msg.get("request_id"))   # a refresh shows this state, it does not re-run
                    yield f"data: {json.dumps({'error': 'analysis failed'})}\n\n"
                    return

                answer = (answer or "").strip()

                if _stopped():                               # (STOP) the model call finished after the stop: discard its answer
                    yield from _stopped_events()
                    return

                # (GUEST GATE) counting is the commit: only the reservation's owner may save / show the answer
                if answer:
                    _verdict = guest_gate.on_answer_ready(_gk, chat_id, topic_key, msg.get("request_id"), answer,
                                                          lease=_lease)
                    if _verdict != guest_gate.DELIVER:
                        yield from _guest_stop_events(chat_id, owner_key, topic_key, _verdict, _gk, msg.get("request_id"))
                        return

                # (GUEST GATE) The winning answer is selected and SAVED (compare-and-set) BEFORE the first chunk is
                # sent, so only the stored answer can reach a browser; a runner that lost replays the stored one.
                answer_saved_first = False
                if answer and _guest_is_gated(_gk, msg.get("request_id")):
                    try:
                        _won = save_answer_for_gate(chat_id, owner_key, topic_key, answer, _gk, msg.get("request_id"))
                    except Exception as exc:
                        log.warning(f"Saving the website-only guest answer failed for topic_key={topic_key}: {exc}")
                        guest_gate.on_delivery_failed(_gk, msg.get("request_id"))
                        guest_gate.on_search_incomplete(_gk, msg.get("request_id"))
                        yield f"data: {json.dumps({'error': 'temporarily unavailable'})}\n\n"
                        return
                    if not _won:
                        yield from _guest_stop_events(chat_id, owner_key, topic_key, guest_gate.WAIT, _gk, msg.get("request_id"))
                        return
                    answer_saved_first = True

                # (SIMULATED-STREAM FIX, same pattern) Pace the final
                # string out in small pieces to reproduce the live-typing
                # impression.
                if answer:
                    for i in range(0, len(answer), STREAM_CHUNK_CHARS):
                        piece = answer[i:i + STREAM_CHUNK_CHARS]
                        yield f"data: {json.dumps({'delta': piece})}\n\n"
                        if STREAM_CHUNK_DELAY_SECONDS > 0:
                            time.sleep(STREAM_CHUNK_DELAY_SECONDS)

                answer_saved = answer_saved_first
                if answer:
                    try:
                        if not answer_saved_first:
                            save_claude_answer_to_chat(chat_id, owner_key, topic_key, answer)
                            answer_saved = True
                        save_signal_results_to_chat(chat_id, owner_key, topic_key, [])
                        append_to_chat_summary(chat_id, owner_key, msg["query"], answer)
                    except Exception as exc:
                        log.warning(f"Caching website-only streamed answer failed for topic_key={topic_key}: {exc}")

                # (GUEST GATE) already counted above when it was delivered; an empty answer frees the reservation
                if not answer_saved:
                    guest_gate.on_search_incomplete(_gk, msg.get("request_id"))
                yield f"data: {json.dumps({'done': True, 'results': [], **_guest_done_extra(_gk, chat_id)})}\n\n"
            finally:
                guest_gate.on_work_end(_gk, msg.get("request_id"), _lease)    # give the work lease back (any exit)
                _release_busy(stop_evt)

        return StreamingResponse(_with_turn_lease(_website_only_generator()), media_type="text/event-stream")

    # (SCAN FIX, STEP 4) Flag is read live on every request, so flipping the
    # env var + restarting is enough to roll back.
    nonblocking = bool(getattr(config, "NONBLOCKING_STREAM_ENABLED", True))

    _fresh_prov = {} if freshness_enabled() else None     # (FRESHNESS) per-request provenance; None = feature off

    # (ACTIVE INTENT) Inert (does nothing at all) unless enabled AND this is an eligible active-lead search. If it is, the recent
    # window is put on THIS request's in-memory message here - the same `time_range` a typed range uses - before any retrieval.
    _ai = active_intent.Run.prepare(msg, owner_key=owner_key, chat_id=chat_id, mode="stream", owner_type=_owner_type)

    _mode_ctx = search_mode_scope(msg["search_mode"]) if msg.get("search_mode") else contextlib.nullcontext()   # (SEARCH MODES)
    _mode_info = getattr(_mode_ctx, "info", None)

    def _topup(cancel_event=None):
        """The one place get_evidence_with_topup() is called for this
        message — used by the sync (flag-off) path, the background scan
        (scan_fn for acquire_scan) and the polling loop, so all three
        always use identical arguments. cancel_event is only passed when
        one exists, so the flag-off path calls it exactly like before."""
        kwargs = dict(
            chat_id=chat_id,
            owner_key=owner_key,
            topic_key=topic_key,
            keywords=msg.get("keywords", []),
            evidence_required=effective_evidence_limit,
            matcher_fn=matcher_for_kind(msg.get("request_kind"), msg.get("subject"), get_matched_signals),   # (REQUEST KIND)
            match_phrases=msg.get("match_phrases"),
            targeting_platform=msg.get("targeting_platform", "all"),
            since_days=msg.get("time_window_days"),
            unfiltered=msg.get("unfiltered", False),
            user_query=msg.get("query"),
        )
        if msg.get("time_range"):
            kwargs["time_range"] = msg["time_range"]   # (DATE/TIME) the message's own publication range
        if cancel_event is not None:
            kwargs["cancel_event"] = cancel_event
        if _fresh_prov is not None:
            kwargs["provenance_out"] = _fresh_prov     # (FRESHNESS) write-only record of what this call did
        with _usage_attribution(chat_id=chat_id, owner_key=owner_key, topic_key=topic_key,
                                request_id=msg.get("request_id")), _mode_ctx:
            return get_evidence_with_topup(**kwargs)

    _rid = msg.get("request_id")

    def _run_state():
        """What this turn's own message (MongoDB, shared by every worker) says about work already done; {} if unknown."""
        st = read_run_state(chat_id, owner_key, topic_key, _rid)
        return st if isinstance(st, dict) else {}

    def _reusable_scan_result():
        """The evidence of a scan that already finished for this turn, read back from the durable per-chat topic cache. None when
        the cache cannot vouch for it (then the turn simply scans)."""
        try:
            with _mode_ctx:
                cached = get_cached_topic_evidence(chat_id, topic_key)
            if not cached:
                return None
            return usable_cached_posts(cached, msg.get("targeting_platform"), msg.get("time_window_days"),
                                       msg.get("time_range"))[:effective_evidence_limit]
        except Exception as exc:
            log.warning(f"Reusing the finished scan failed for topic_key={topic_key}: {exc}")
            return None

    _scan_lease_id = {}                 # the id of the scan lease THIS stream claimed (None: unknown / not claimed here)

    def _scan_job(cancel_event):
        """The background scan of this turn, with its lease on the turn's message: renewed while it runs (by a thread of its
        own, so it outlives the stream that started it), cleared if it fails or is cancelled, replaced by scan_done_at on success.
        A refresh served by ANOTHER worker waits for / reuses it through that message."""
        _lid = _scan_lease_id.get("v")
        stop_hb = start_scan_lease_heartbeat(chat_id, owner_key, topic_key, _rid, _lid)
        ok = False
        try:
            result = _topup(cancel_event)
            ok = not cancel_event.is_set()
            return result
        finally:
            try:
                stop_hb()
            finally:
                if ok:
                    mark_scan_done(chat_id, owner_key, topic_key, _rid, _lid)
                else:
                    clear_scan_lease(chat_id, owner_key, topic_key, _rid, _lid)

    matched = []
    if not nonblocking:
        # Flag off: old synchronous path, exactly as before.
        try:
            matched = _topup()
        except Exception as exc:
            log.warning(f"Signal matching failed for streaming topic_key={topic_key}: {exc}")
            matched = []

    def event_generator():
        # (GOOGLE-FALLBACK POLLING FIX) This generator reassigns `matched`
        # (during the polling loop below, and again if the
        # RESPONSE_TIMEOUT/Google-stub-fallback branch runs) — `nonlocal`
        # is required so those reassignments update the SAME `matched`
        # from the enclosing stream_answer() scope (the one already set,
        # once, by the initial get_matched_signals() call above) instead
        # of Python treating it as a brand-new local variable for this
        # entire function, which would make the very first `if not
        # matched:` check below raise UnboundLocalError.
        nonlocal matched

        # (DUPLICATE-REFRESH FIX) If this SAME owner already has a
        # Claude call in flight (e.g. the original stream request that
        # opened this SSE connection is still running its
        # analyze_with_claude() call, and the browser reconnected/
        # refreshed and opened a SECOND stream for the exact same
        # topic_key), do NOT start a second, independent
        # analyze_with_claude() call here — that would double-bill
        # Claude and race with the original call over which one's
        # answer gets saved/cached last (last-write-wins on
        # save_claude_answer_to_chat()).
        #
        # Instead, this connection waits (bounded by RESPONSE_TIMEOUT,
        # same ceiling used everywhere else in this route) for the
        # in-flight call to finish and cache the answer, polling
        # get_chat_session() every ~1s. The moment claude_answer shows
        # up on the message (saved by whichever request actually owns
        # the busy flag), this replays it exactly like the existing
        # `claude_answer already truthy` branch above does — same
        # delta/done event shape, so the frontend needs no changes to
        # handle this path.
        #
        # If the in-flight call somehow never finishes within
        # RESPONSE_TIMEOUT (a genuine stall/crash on the owning
        # request), this falls through to running its OWN
        # analyze_with_claude() call below rather than hanging forever —
        # the busy flag itself is also self-healing via
        # BUSY_FLAG_TIMEOUT_SECONDS in _is_owner_busy(), so a truly
        # abandoned flag clears on its own regardless.
        if _is_owner_busy(_busy_key) or turn_lease["token"] is None:   # (STREAM LEASE) or a worker is on it
            wait_deadline = time.time() + RESPONSE_TIMEOUT
            resolved_answer = None
            resolved_results = None
            while time.time() < wait_deadline:
                try:
                    fresh_chat = get_chat_session(chat_id, owner_key)
                    fresh_msg = next(
                        (m for m in reversed((fresh_chat or {}).get("messages") or []) if m.get("topic_key") == topic_key),
                        None,
                    )
                except Exception as exc:
                    log.warning(f"Polling for in-flight answer failed for topic_key={topic_key}: {exc}")
                    fresh_msg = None
                if fresh_msg and fresh_msg.get("cancelled_at") and not fresh_msg.get("claude_answer"):   # (STOP) the turn being waited for was stopped
                    yield f"data: {json.dumps({'cancelled': True})}\n\n"
                    return
                if fresh_msg and fresh_msg.get("claude_answer"):
                    resolved_answer = fresh_msg["claude_answer"]
                    resolved_results = fresh_msg.get("results") or []
                    break
                if not _is_owner_busy(_busy_key) and not turn_finisher.worker_holds(chat_id, owner_key, topic_key):
                    # Owner is no longer busy but still no answer saved —
                    # the in-flight call likely failed/cleared without
                    # saving; stop waiting and fall through to running
                    # this request's own call below instead of waiting
                    # out the full deadline for nothing.
                    break
                time.sleep(1)

            if resolved_answer is not None:
                yield "retry: 86400000\n\n"
                yield f"data: {json.dumps({'delta': resolved_answer})}\n\n"
                yield f"data: {json.dumps({'done': True, 'results': resolved_results, **_guest_done_extra(_gk, chat_id)})}\n\n"
                return
            if turn_lease["token"] is None:   # (STREAM LEASE) the worker let go (or stalled): take the turn
                turn_lease["token"] = turn_finisher.hold_for_stream(chat_id, owner_key, topic_key, force=True)
            # else: fall through to the normal path below, which will
            # itself set the busy flag and run its own Claude call —
            # this only happens if the original in-flight call never
            # actually completed/saved anything within the wait window.

        # (SCAN FIX, STEP 4) Scan handle state — declared BEFORE the busy
        # flag/try below so the finally can always release it, whichever
        # way this generator ends (normal finish, error, or client
        # disconnect closing the generator).
        handle = None
        handle_released = False
        scan_timed_out = False

        # (PER-USER BUSY LOCK) Set right at the start of the whole
        # generator, cleared in the finally below — covers every exit
        # path (the early error-return, and the normal completion path
        # after the answer is saved) exactly once, so the flag is never
        # left set no matter how this generator ends.
        _set_owner_busy(_busy_key)
        _lease_hb["stop"] = start_lease_heartbeat(_busy_key)         # a live search keeps its lease however long it runs
        stop_evt = turn_control.register(owner_key, chat_id, _turn_id)       # (STOP)
        _stopped = _make_stop_checker(stop_evt)
        _lease = {}                                          # (GUEST GATE) this runner's work lease (see guest_gate)
        try:
            # (SSE RECONNECT-LOOP FIX) Same "retry:" safety net as the
            # _cached() branch above — see that branch's comment for the
            # full rationale. Sent once, immediately, before any other
            # SSE payload in this stream.
            yield "retry: 86400000\n\n"

            # (GUEST GATE) ask the gate BEFORE the scan / any model call (see the website-only branch above)
            _verdict = guest_gate.on_work_start(_gk, msg.get("request_id"), topic_key, chat_id, _lease)
            if _verdict != guest_gate.PROCEED:
                yield from _guest_stop_events(chat_id, owner_key, topic_key, _verdict, _gk, msg.get("request_id"))
                return

            if _stopped():                                   # (STOP) stopped before the scan started: start nothing
                yield from _stopped_events()
                return

            _ai.start()                                      # (ACTIVE INTENT) the separate live branch, concurrent with the scan; no-op unless eligible

            # (SCAN FIX, STEP 4 — NON-BLOCKING) Show 0% right away, then start
            # the evidence scan in the BACKGROUND via acquire_scan() instead of
            # blocking the whole response on it. The Google fallback trigger and
            # the search-progress thread below start right after this, without
            # waiting for the scan's result.
            if nonblocking:
                yield f"data: {json.dumps({'progress_percent': 0})}\n\n"
                try:
                    handle = None
                    # (WORKER-INDEPENDENT REFRESH) What the turn's message says about the scan - not this process's memory - decides
                    # whether to join a running scan, reuse a finished one, wait for another worker's, or scan.
                    if scan_in_progress_locally(chat_id, topic_key):
                        handle = acquire_scan(chat_id, topic_key, _scan_job)               # join the live scan of this process
                    else:
                        _wait_until = time.time() + RESPONSE_TIMEOUT
                        while handle is None:
                            _st = _run_state()
                            _reuse = _reusable_scan_result() if _st.get("scan_done") else None
                            if _reuse is not None:
                                handle = done_scan_handle(_reuse)                          # finished (here or on another worker)
                            elif (_claim := claim_scan_lease(chat_id, owner_key, topic_key, _rid)) is not False:
                                _scan_lease_id["v"] = _claim if isinstance(_claim, str) else None
                                handle = acquire_scan(chat_id, topic_key, _scan_job)       # this stream scans
                            elif time.time() >= _wait_until:
                                _scan_lease_id["v"] = "unclaimed"                          # scans without a lease: its run-state writes no-op
                                handle = acquire_scan(chat_id, topic_key, _scan_job)
                            else:
                                if _stopped():
                                    yield from _stopped_events()
                                    return
                                yield ": waiting for the running scan\n\n"                 # another worker's scan is running
                                stop_evt.wait(1.0)
                except Exception as exc:
                    log.warning(f"acquire_scan failed for topic_key={topic_key}: {exc}")
                    handle = None  # polling loop below still does its own top-up

            # (IMMEDIATE PARALLEL TRIGGERING) Both the Google search and
            # the search-progress UI generation now fire in PARALLEL with
            # this route's own initial get_matched_signals() call made
            # above — right away, on this very first check — instead of
            # waiting for elapsed time to reach any threshold. Each still
            # only ever fires ONCE per message (fire-once guards below,
            # marked synchronously before dispatch, unchanged). This runs
            # UNCONDITIONALLY, whether or not `matched` already has
            # something, mirroring index.py's own should_trigger_
            # immediately() usage in _fill_in_message_outputs().
            search_progress_holder = {}
            search_progress_sent = False

            def _generate_and_store_search_progress(holder, chat_id, owner_key, msg):
                # (RACE FIX) search_progress_generated is already
                # marked True synchronously by the caller below,
                # before this thread starts — this function's only
                # job is to actually generate and save the content,
                # exactly mirroring _trigger_google_fallback_search()'s
                # own post-race-fix shape.
                try:
                    if is_turn_cancelled(chat_id, owner_key, msg.get("topic_key"), msg.get("request_id")) is True:
                        return                           # (STOP) no progress copy for a stopped turn
                    with _usage_attribution(chat_id=chat_id, owner_key=owner_key, topic_key=msg.get("topic_key"),
                                            request_id=msg.get("request_id")):
                        content = flintel.generate_search_progress_content(
                            msg.get("query"),
                            msg.get("keywords", []),
                            msg.get("targeting_platform"),
                            _call_claude,
                        )
                    if content:
                        holder["content"] = content
                except Exception as exc:
                    log.warning(f"Search-progress generation failed for topic_key={topic_key}: {exc}")

            if flintel.should_trigger_immediately(msg.get("google_fallback_triggered", False)):
                mark_google_fallback_triggered(chat_id, owner_key, topic_key)
                threading.Thread(
                    target=_trigger_google_fallback_search,
                    args=(chat_id, owner_key, msg) + ((True,) if (_ai.active and _ai.intent == "demand") else ()),   # "demand" only
                    daemon=True,
                ).start()
                msg["google_fallback_triggered"] = True

            if flintel.should_trigger_immediately(msg.get("search_progress_generated", False)):
                mark_search_progress_generated(chat_id, owner_key, topic_key)
                threading.Thread(
                    target=_generate_and_store_search_progress,
                    args=(search_progress_holder, chat_id, owner_key, msg),
                    daemon=True,
                ).start()
                msg["search_progress_generated"] = True

            # (PROGRESS-PERCENTAGE STREAMING) Emitted once, immediately,
            # right here — before the bounded search-progress wait and
            # before the polling loop even starts — so the bar shows 0%
            # right away instead of only appearing after the first 2s
            # poll tick. Skipped when `matched` already has something,
            # since the `if not matched:` polling loop right below never
            # runs in that case — there is nothing to show progress for.
            # (SCAN FIX, STEP 4) In non-blocking mode the 0% was already
            # sent above, before the scan started — only the old sync path
            # still emits it here.
            if not nonblocking and len(matched) < effective_evidence_limit:
                yield f"data: {json.dumps({'progress_percent': 0})}\n\n"

            # (SEARCH-PROGRESS UI FIX) Runs UNCONDITIONALLY — whether or
            # not `matched` was already found — giving the background
            # thread started just above a short, bounded window to
            # finish before this route moves on to answering. Before
            # this fix, the check-and-yield for search_progress lived
            # ONLY inside the `if not matched:` polling loop below, so
            # once Google-fallback/search-progress started firing
            # immediately (in parallel) instead of at the old 40s mark,
            # a message whose signals resolved quickly would skip that
            # loop entirely — the search-progress content, even once
            # generated by the thread, was never checked, never yielded
            # as an SSE event, and never saved, so the richer loading UI
            # could never actually be seen. This bounded wait (checked
            # every 0.3s, up to ~3s total) gives it a real chance to
            # complete and be shown even when signals are already
            # available, without meaningfully delaying the fast-match
            # case. The longer `if not matched:` polling loop below still
            # ALSO checks on each of its own iterations (every 2s,
            # spanning up to RESPONSE_TIMEOUT) — search_progress_sent
            # prevents this from ever being sent twice.
            search_progress_wait_deadline = time.time() + 3
            while not search_progress_sent and time.time() < search_progress_wait_deadline and not stop_evt.is_set():   # (STOP)
                if search_progress_holder.get("content"):
                    try:
                        save_search_progress_to_chat(chat_id, owner_key, topic_key, search_progress_holder["content"])
                    except Exception as exc:
                        log.warning(f"Saving search_progress failed for topic_key={topic_key}: {exc}")
                    yield f"data: {json.dumps({'search_progress': search_progress_holder['content']})}\n\n"
                    search_progress_sent = True
                    break
                stop_evt.wait(0.3)                           # (STOP) same 0.3 s tick, cut short by a stop

            # (GOOGLE-FALLBACK POLLING FIX) `matched` here starts as the
            # ONE initial get_matched_signals() call already made above,
            # outside this generator. If that already found something,
            # the polling loop below never runs at all — zero change to
            # the already-working "signals matched right away" case.
            # Only if it found nothing does this poll, re-checking
            # get_matched_signals() every ~2s until either something
            # appears or RESPONSE_TIMEOUT is reached.
            tier3_triggered = False
            # (STRICT WAIT/TARGET RULE — W2 + W3) The target is an UPPER bound,
            # not a requirement. When the scan that produced `matched` is
            # complete and found qualifying posts, answer now; otherwise wait
            # at most STRICT_WAIT_SECONDS (never the full RESPONSE_TIMEOUT).
            _strict_wait = strict_intent_mode()
            _wait_started = time.time()

            def _strict_done():
                _st = get_scan_status(chat_id, topic_key) or {}
                return strict_wait_done(
                    len(matched), effective_evidence_limit,
                    time.time() - _wait_started, bool(_st.get("complete")),
                    RESPONSE_TIMEOUT,
                )

            # (SCAN FIX, STEP 4 — NON-BLOCKING SCAN WAIT) The scan is running
            # in the background. Until it finishes or the deadline passes,
            # keep the browser fed with progress / search-progress events.
            # Deadline: non-strict = RESPONSE_TIMEOUT (measured from the
            # message's requested_at); strict = min(RESPONSE_TIMEOUT,
            # STRICT_WAIT_SECONDS) (measured from the start of this wait),
            # matching strict_wait_done()'s own clock. If the deadline hits
            # first, the scan is released (cancelled unless another request
            # still waits on it) and this answers via the existing honest
            # "less evidence" path below — `matched` simply stays as it is
            # (empty), which is exactly what the old code did for an empty
            # `matched` at timeout.
            if handle is not None:
                scan_deadline = RESPONSE_TIMEOUT
                if _strict_wait:
                    scan_deadline = min(
                        RESPONSE_TIMEOUT,
                        getattr(config, "STRICT_WAIT_SECONDS", RESPONSE_TIMEOUT),
                    )
                while not handle.future.done():
                    if _stopped():                           # (STOP) release (below, in finally) cancels the scan thread
                        yield from _stopped_events()
                        return
                    waited = (
                        time.time() - _wait_started if _strict_wait
                        else _elapsed_seconds(msg.get("requested_at"))
                    )
                    if waited >= scan_deadline:
                        scan_timed_out = True
                        tier3_triggered = True
                        break

                    progress_percent = flintel.calculate_search_progress_percent(
                        _elapsed_seconds(msg.get("requested_at")),
                        trigger_seconds=0,
                        timeout_seconds=RESPONSE_TIMEOUT,
                    )
                    yield f"data: {json.dumps({'progress_percent': progress_percent})}\n\n"

                    if not search_progress_sent and search_progress_holder.get("content"):
                        try:
                            save_search_progress_to_chat(chat_id, owner_key, topic_key, search_progress_holder["content"])
                        except Exception as exc:
                            log.warning(f"Saving search_progress failed for topic_key={topic_key}: {exc}")
                        yield f"data: {json.dumps({'search_progress': search_progress_holder['content']})}\n\n"
                        search_progress_sent = True

                    guest_gate.on_work_renew(_gk, msg.get("request_id"), _lease)    # keeps a legitimate long wait leased
                    _slice_end = time.monotonic() + 1.5      # (STOP) same 1.5 s cadence, but a stop ends the wait within 0.25 s
                    while time.monotonic() < _slice_end and not handle.future.done() and not stop_evt.is_set():
                        _futures_wait([handle.future], timeout=0.25)

                if scan_timed_out:
                    log.warning(
                        f"Scan still running at deadline for topic_key={topic_key}; "
                        f"answering with less evidence"
                    )
                    if not handle_released:
                        handle_released = True
                        try:
                            _release_scan_handle(handle, True)     # the deadline passed: no grace period
                        except Exception as exc:
                            log.warning(f"handle.release() failed for topic_key={topic_key}: {exc}")
                    # Honest "less evidence" path: carry on with whatever
                    # evidence this chat/topic already has cached from earlier
                    # polls (strict mode: only evidence that was cached under
                    # strict mode). Nothing cached => `matched` stays empty,
                    # exactly what the old code did at timeout with no posts.
                    try:
                        _cached_ev = get_cached_topic_evidence(chat_id, topic_key)
                        if _cached_ev and (not _strict_wait or _cached_ev.get("strict_mode")):
                            # (PLATFORM / WINDOW) only what this request's platform selection and window allow
                            matched = usable_cached_posts(_cached_ev, msg.get("targeting_platform"), msg.get("time_window_days"),
                                                          msg.get("time_range"))[:effective_evidence_limit]
                    except Exception as exc:
                        log.warning(f"Cached-evidence fallback after scan deadline failed for topic_key={topic_key}: {exc}")
                else:
                    try:
                        matched = handle.future.result() or []
                    except Exception as exc:
                        log.warning(f"Background scan failed for topic_key={topic_key}: {exc}")
                        # `matched` stays empty — the polling loop / honest
                        # empty-evidence flow below takes over, as before.

            # (SCAN FIX, STEP 4) Skipped entirely when the scan already hit the
            # deadline. When it does run in non-blocking mode, the scan has
            # already finished (or acquire_scan failed), so these top-up
            # calls refill rather than start a competing scan; they pass the
            # handle's cancel_event so a disconnect still stops them.
            _range_search = bool(msg.get("time_range"))     # (RANGE POLL CAP) explicit range only; plain searches poll as before
            _range_polls = 0
            if (not scan_timed_out) and len(matched) < effective_evidence_limit and not (_strict_wait and _strict_done()):
                while True:
                    if _stopped():                           # (STOP) no further top-up scans
                        yield from _stopped_events()
                        return
                    elapsed = _elapsed_seconds(msg.get("requested_at"))

                    # (PROGRESS-PERCENTAGE STREAMING) Placed BEFORE the
                    # search_progress check and BEFORE the RESPONSE_TIMEOUT
                    # break check below, so the numeric percentage and the
                    # richer intro/outro/checklist text can both be present
                    # in the same polling iteration without one blocking
                    # the other. trigger_seconds=0 means this starts
                    # counting from the moment the message was requested
                    # (0%), reaching 100% exactly when elapsed >=
                    # RESPONSE_TIMEOUT — the SAME threshold that sets
                    # tier3_triggered = True a few lines below. Rides along
                    # on this loop's own existing ~2s cadence (time.sleep(2)
                    # at the bottom) — no separate, faster timer needed.
                    progress_percent = flintel.calculate_search_progress_percent(
                        elapsed, trigger_seconds=0, timeout_seconds=RESPONSE_TIMEOUT
                    )
                    yield f"data: {json.dumps({'progress_percent': progress_percent})}\n\n"

                    # (SEARCH-PROGRESS UI) Once the background thread above
                    # has filled in a result, save it (so a later
                    # non-streaming page view sees it too) and yield it to
                    # the browser exactly once, as its own SSE event type —
                    # the client's EventSource handler renders this
                    # alongside the live elapsed-time-based progress bar.
                    if not search_progress_sent and search_progress_holder.get("content"):
                        try:
                            save_search_progress_to_chat(chat_id, owner_key, topic_key, search_progress_holder["content"])
                        except Exception as exc:
                            log.warning(f"Saving search_progress failed for topic_key={topic_key}: {exc}")
                        yield f"data: {json.dumps({'search_progress': search_progress_holder['content']})}\n\n"
                        search_progress_sent = True

                    # (RESPONSE_TIMEOUT'S NEW ROLE) Still the ultimate
                    # ceiling, but since Google search now starts
                    # immediately above (rather than at the old 40s mark),
                    # this loop typically exits much sooner now, once
                    # BOTH the signals query and the Google search attempt
                    # have resolved — this is expected, not a bug.
                    if elapsed >= RESPONSE_TIMEOUT:
                        tier3_triggered = True
                        break

                    if _strict_wait and _strict_done():
                        break

                    if _range_search and _range_polls >= RANGE_SEARCH_MAX_EXTRA_POLLS:
                        break        # (RANGE POLL CAP) go on with the evidence already collected; not a timeout, tier3 is not set

                    guest_gate.on_work_renew(_gk, msg.get("request_id"), _lease)    # keeps a legitimate long wait leased
                    stop_evt.wait(2)                         # (STOP) same 2 s poll, cut short by a stop

                    if _stopped():                           # (STOP) woke because of a stop: do not start another scan
                        yield from _stopped_events()
                        return

                    try:
                        _range_polls += 1
                        matched = _topup(handle.cancel_event if handle is not None else None)
                    except Exception as exc:
                        log.warning(f"Signal matching failed while polling for streaming topic_key={topic_key}: {exc}")
                        # matched ko touch mat karo, pehle mili hui posts na khoyein

                    if len(matched) >= effective_evidence_limit:
                        break
                    if _strict_wait and _strict_done():
                        break

            # (MERGE BEFORE ANSWERING) Pulls in whatever Google-search
            # stub results exist right now — combined with `matched` via
            # merge_matched_and_google_results(), capped at
            # effective_evidence_limit total — instead of Google only
            # ever being a last-resort replacement used when signals
            # were empty.
            try:
                # STRICT: Google stubs never pad the count — don't fetch them.
                stub_docs = ([] if _strict_wait else
                             google_search.get_stub_results_for_keywords(
                                 google_posts_collection, msg.get("keywords", [])))
            except Exception as exc:
                log.warning(f"Fetching Google-fallback stubs failed for topic_key={topic_key}: {exc}")
                stub_docs = []
            google_results = flintel.format_google_stub_results(stub_docs)
            merged_pool = flintel.merge_matched_and_google_results(
                matched, google_results, max_total=effective_evidence_limit,
                **({"fill_with_stubs": False} if _strict_wait else {})
            )

            # (NO-RESULTS RACE FIX) The scan hit its time limit and there is NO evidence of any kind (no cache, no stubs). That is an
            # INCOMPLETE search, never a completed one with zero results, so no model call and no "No Results" answer is made from it.
            # First time: the turn is left unanswered (not failed) and the guest reservation is released; the late scan still writes the
            # topic cache, and a reload re-streams this turn and answers from it. A repeat: the honest "incomplete" answer is saved.
            _force_incomplete = False
            if scan_timed_out and not merged_pool:
                try:
                    _prior_timeouts = int(msg.get("scan_timeouts") or 0)
                except (TypeError, ValueError):
                    _prior_timeouts = 0
                if _prior_timeouts < SCAN_TIMEOUT_DEFERRALS and record_scan_timeout(chat_id, owner_key, topic_key, _prior_timeouts + 1):
                    log.warning(f"Scan deadline with no evidence for topic_key={topic_key}: turn left unanswered for a reload (not a no-results answer)")
                    guest_gate.on_search_incomplete(_gk, msg.get("request_id"))
                    yield f"data: {json.dumps({'error': 'search still running'})}\n\n"
                    return
                _force_incomplete = True

            # (SIMULATED-STREAM FIX) Step 1: get the COMPLETE answer first,
            # via the same blocking function every other answer path in this
            # file already uses — no raw live Claude tokens are sent to the
            # browser anymore.
            try:
                # (BUG FIX — DON'T RE-SUGGEST A DECLINED ALTERNATIVE) Same
                # continuity context as the non-streaming path in index.py's
                # _complete_message_answer_and_results() — `chat` was already
                # fetched above in this route, so no extra Mongo lookup is
                # needed here.
                chat_summary_for_answer = (chat or {}).get("summary") or ""
                continuity_ctx = None
                if chat_summary_for_answer:
                    continuity_ctx = (
                        "Conversation so far (auto-summarized, may be empty) — "
                        "see the CONVERSATION CONTINUITY instruction above for "
                        "how to use this:\n" + chat_summary_for_answer
                    )

                # (CLOSEST-MATCHES TIER-3 REMOVED — mirrors logics.py's
                # own _timeout_fallback_answer() simplification, CHANGE C)
                # The old "if not merged_pool and tier3_triggered: ...
                # loose_candidates / near_match_confidence / near_match_
                # offer ... else: ..." branching is gone. Whatever
                # merged_pool holds right now — even a handful of posts,
                # even zero — is handed straight to analyze_with_claude()
                # below, unconditionally. Zero posts still lands in
                # analyze_with_claude()'s own existing "no posts yet"
                # honest branch (untouched) — that IS the correct
                # "genuinely found nothing" outcome, never a fabricated
                # "closest match" offer. `tier3_triggered` is still set
                # above (still useful for logging/observability) but no
                # longer gates which code path runs here.
                extra_ctx_parts = []
                if msg.get("unfiltered"):
                    extra_ctx_parts.append(
                        flintel.build_unfiltered_answer_context(
                            msg["query"], msg.get("time_window_days")
                        )
                    )
                _kind_note = request_kind_note(msg.get("request_kind"), msg.get("subject"))     # (REQUEST KIND) '' for a lead request
                if _kind_note:
                    extra_ctx_parts.append(_kind_note)
                if msg.get("website_note"):
                    extra_ctx_parts.append(msg["website_note"])
                if continuity_ctx:
                    extra_ctx_parts.append(continuity_ctx)
                _rq_note = _resolved_request_note(msg.get("query"), msg.get("resolved_query"))   # (MULTI-TURN CONTEXT)
                if isinstance(_rq_note, str) and _rq_note:
                    extra_ctx_parts.append(_rq_note)
                # (MERGE BEFORE ANSWERING) Tells Claude it has a mix
                # of grounded signals and discovery-only Google posts
                # in the same batch.
                if google_results:
                    extra_ctx_parts.append(
                        flintel.build_combined_source_context(len(matched), len(google_results))
                    )
                extra_ctx = "\n\n".join(extra_ctx_parts) if extra_ctx_parts else None
                if _stopped():                               # (STOP) the last point before the model call
                    yield from _stopped_events()
                    return
                if not guest_gate.on_work_renew(_gk, msg.get("request_id"), _lease, force=True):
                    # taken over by another runner: no model call, nothing saved or shown by this one
                    yield from _guest_stop_events(chat_id, owner_key, topic_key, guest_gate.WAIT, _gk, msg.get("request_id"))
                    return
                # A stream closed right after the model call (a refresh, possibly served by another worker) leaves the model's raw
                # answer on the turn's message: finish THIS turn with it instead of paying for a second call.
                _st = _run_state()
                full_answer = _st.get("pending_answer")
                if _force_incomplete:
                    full_answer = scan_incomplete_answer_envelope()      # (NO-RESULTS RACE FIX) no model call: there is nothing to analyse
                elif not full_answer:
                    with _usage_attribution(chat_id=chat_id, owner_key=owner_key, topic_key=topic_key,
                                            request_id=msg.get("request_id")):
                        full_answer = analyze_with_claude(msg["query"], merged_pool, extra_context=extra_ctx)
                    save_pending_answer(chat_id, owner_key, topic_key, _rid, full_answer)    # durable before any post-processing
                # (REQUEST KIND) from here to the end of the post-processing the integrity layer and the empty state know what was
                # asked (set and reset within this one synchronous stretch, no yield in between)
                _kind_token = answer_integrity.set_request_kind(msg.get("request_kind"), msg.get("subject"), len(merged_pool))
                with time_scope_context(build_time_scope(msg.get("time_window_days"), msg.get("time_range"),
                                                         msg.get("requested_at"),
                                                         targeting_platform=msg.get("targeting_platform", "all"))):   # (RECENCY) the message's own window
                    full_answer = (_patch_post_urls_into_answer((full_answer or "").strip(), merged_pool,
                                                                query=msg.get("query"))
                                   if full_answer and not _force_incomplete else full_answer)
                if full_answer and not _force_incomplete and msg.get("website_context"):
                    full_answer = _inject_website_context_into_answer(full_answer, msg["website_context"])
                if full_answer and not _force_incomplete:
                    full_answer = enrich_no_results_answer(   # (NO-RESULTS UI) verified search facts + next steps
                        full_answer, msg.get("query"), msg.get("targeting_platform"), msg.get("time_range"),
                        msg.get("time_window_days"), msg.get("keywords"),
                        coverage_fn=lambda: zero_result_coverage_for(msg, chat_id))
                if full_answer and not _force_incomplete:
                    full_answer = enrich_freshness_answer(   # (FRESHNESS) stored-date / search-activity statement
                        full_answer, merged_pool, time_range=msg.get("time_range"),
                        time_window_days=msg.get("time_window_days"), provenance=_fresh_prov,
                        matched_count=len(matched), evidence_limit=effective_evidence_limit,
                        timed_out=bool(scan_timed_out), platform_note=hackernews_note(chat_id, msg.get("topic_key")))
                full_answer, results_to_save = (
                    _finalize_answer_and_results(full_answer, merged_pool, seed=msg.get("query", ""))
                    if full_answer and not _force_incomplete else (full_answer, [] if _force_incomplete else merged_pool)
                )
                answer_integrity.reset_request_kind(_kind_token)
                if full_answer and not _force_incomplete:      # (ACTIVE INTENT) after integrity: adds the labelled live block, or leaves the answer as is
                    full_answer = _ai.finish(full_answer, historical=merged_pool, historical_timed_out=bool(scan_timed_out))
                if full_answer and not _force_incomplete:      # (SIGNAL INTELLIGENCE) after integrity: class per retrieved post with exact quotes + coverage, or unchanged
                    full_answer = enrich_signal_report(
                        full_answer, results_to_save, query=msg.get("query"), mode="general" if msg.get("unfiltered") else "topic",
                        coverage=result_coverage_if_enabled(msg, results_to_save, chat_id))
                if full_answer and not _force_incomplete and _mode_info:      # (SEARCH MODES) which paths ran, what each found, provenance counts
                    full_answer = enrich_search_mode(full_answer, _mode_info, results_to_save)
                    full_answer = enrich_search_coverage(full_answer, msg, _mode_info, results_to_save, chat_id, bool(scan_timed_out))   # (SEARCH COVERAGE) period, sources, one set of counts
            except Exception as exc:
                try:
                    answer_integrity.reset_request_kind(_kind_token)
                except NameError:
                    pass
                log.warning(f"Streaming Claude analysis failed for topic_key={topic_key}: {exc}")
                guest_gate.on_search_incomplete(_gk, msg.get("request_id"))   # (GUEST GATE) not completed
                mark_turn_failed(chat_id, owner_key, topic_key, msg.get("request_id"))   # a refresh shows this state, it does not re-run
                yield f"data: {json.dumps({'error': 'analysis failed'})}\n\n"
                return

            full_answer = (full_answer or "").strip()

            if _stopped():                                   # (STOP) the model call (not abortable mid-flight) ended after the
                yield from _stopped_events()                 # stop: its answer is discarded, never counted, saved or shown
                return

            # (GUEST GATE) Counting is the commit. A scan-deadline / timeout answer is built from partial evidence
            # and is never counted (only ownership is checked); every other answer is counted HERE, before a single
            # character is shown or saved, so a superseded worker can neither save nor show its answer.
            _counts = not (scan_timed_out or tier3_triggered)
            if full_answer and not _counts:
                full_answer = guest_gate.mark_limited(_gk, msg.get("request_id"), full_answer)   # "limited results" notice
            if full_answer:
                _verdict = guest_gate.on_answer_ready(_gk, chat_id, topic_key, msg.get("request_id"), full_answer,
                                                      counted=_counts, lease=_lease)
                if _verdict != guest_gate.DELIVER:
                    yield from _guest_stop_events(chat_id, owner_key, topic_key, _verdict, _gk, msg.get("request_id"))
                    return

            # (GUEST GATE) The winning answer is selected and SAVED (compare-and-set) BEFORE the first chunk is sent,
            # so only the stored answer can reach a browser; a runner that lost replays the stored one instead.
            saved_first = False
            if full_answer and _guest_is_gated(_gk, msg.get("request_id")):
                try:
                    _won = save_answer_for_gate(chat_id, owner_key, topic_key, full_answer, _gk, msg.get("request_id"))
                except Exception as exc:
                    log.warning(f"Saving the guest answer failed for topic_key={topic_key}: {exc}")
                    if _counts:
                        guest_gate.on_delivery_failed(_gk, msg.get("request_id"))     # nothing was shown: take the count back
                    guest_gate.on_search_incomplete(_gk, msg.get("request_id"))
                    yield f"data: {json.dumps({'error': 'temporarily unavailable'})}\n\n"
                    return
                if not _won:
                    if _stopped():                           # (STOP) the compare-and-set lost to a stop, not to another runner
                        yield from _stopped_events()
                        return
                    yield from _guest_stop_events(chat_id, owner_key, topic_key, guest_gate.WAIT, _gk, msg.get("request_id"))
                    return
                saved_first = True

            # (SIMULATED-STREAM FIX) Step 3: pace the now-final string back out
            # in small pieces to reproduce the live-typing impression.
            if full_answer:
                for i in range(0, len(full_answer), STREAM_CHUNK_CHARS):
                    piece = full_answer[i:i + STREAM_CHUNK_CHARS]
                    if stop_evt.is_set():                    # (STOP) a stop while the answer is being typed out
                        break
                    yield f"data: {json.dumps({'delta': piece})}\n\n"
                    if STREAM_CHUNK_DELAY_SECONDS > 0:
                        time.sleep(STREAM_CHUNK_DELAY_SECONDS)
            if _stopped():                                   # (STOP) nothing is cached for a stopped turn (the saves are
                yield from _stopped_events()                 # also conditional on it), and no "done" is sent
                return

            # Caching — identical calls/behavior to before, just now operating
            # on the same already-patched, already-finalized string the user
            # just watched arrive.
            guest_answer_saved = saved_first
            if full_answer:
                try:
                    _lost_finalization = False
                    if not saved_first:
                        # a turn with durable pending state is finalized by compare-and-set: of two concurrent finalizers only
                        # the winner stores the answer and appends the chat summary (anything else = legacy, unconditional)
                        _fin = finalize_pending_answer(chat_id, owner_key, topic_key, msg.get("request_id"), full_answer)
                        if _fin is False:
                            _lost_finalization = True
                        elif _fin is True:
                            guest_answer_saved = True
                        else:
                            save_claude_answer_to_chat(chat_id, owner_key, topic_key, full_answer)
                            guest_answer_saved = True
                    if not _lost_finalization:
                        append_to_chat_summary(chat_id, owner_key, msg["query"], full_answer, keywords=msg.get("keywords"),
                                               resolved_query=msg.get("resolved_query"))
                except Exception as exc:
                    log.warning(f"Caching streamed answer failed for topic_key={topic_key}: {exc}")

                # (RESULTS-RECOMPUTE FIX, preserved) Save unconditionally,
                # not gated on `if matched:` — a genuinely empty result
                # set still needs its final `[]` persisted, or `results`
                # stays uncomputed forever. `results_to_save` was already
                # decided above.
                try:
                    save_signal_results_to_chat(chat_id, owner_key, topic_key, results_to_save)
                except Exception as exc:
                    log.warning(f"Saving matched results failed for topic_key={topic_key}: {exc}")

            # (GUEST GATE) A genuine search is complete only when its real answer was saved and the scan did
            # not hit its deadline: a timeout answer is built from a partial pool and is NOT proof of a
            # completed search, so the guest keeps the allowance (the reservation is released).
            if not (guest_answer_saved and _counts):
                guest_gate.on_search_incomplete(_gk, msg.get("request_id"))   # no-op once counted (slot already cleared)
            yield f"data: {json.dumps({'done': True, 'results': results_to_save, **_guest_done_extra(_gk, chat_id)})}\n\n"
        finally:
            # (SCAN FIX, STEP 4) Release the scan handle on EVERY exit path
            # (normal finish, error, client disconnect closing the generator).
            # release() cancels the scan only if no other waiter remains;
            # `handle_released` guards against a double release after the
            # deadline branch above already released it.
            if handle is not None and not handle_released:
                handle_released = True
                try:
                    # a user's Stop cancels the scan at once; a refresh / dropped connection only starts the grace period
                    _release_scan_handle(handle, bool(stop_evt.is_set() or is_turn_cancelled(chat_id, owner_key, topic_key, msg.get("request_id")) is True))
                except Exception as exc:
                    log.warning(f"handle.release() failed for topic_key={topic_key}: {exc}")
            guest_gate.on_work_end(_gk, msg.get("request_id"), _lease)    # give the work lease back (any exit)
            _release_busy(stop_evt)

    return StreamingResponse(_with_turn_lease(event_generator()), media_type="text/event-stream")


@app.post("/chat/{chat_id}/cancel")
def cancel_turn(request: Request, chat_id: str, topic_key: str = Form(None), request_id: str = Form(None)):
    """(STOP) The Stop button. Stops ONE running search of the CURRENT owner's chat `chat_id` — identified by `request_id`
    (unique per search; preferred) or, failing that, by `topic_key` (the newest message with it). No other chat is touched.

    What it does, in order:
      1. marks the message stopped, atomically and only while it has no answer yet (index.mark_turn_cancelled). From this
         moment every save onto that message is refused, a page reload / reconnect / second tab shows it as stopped instead
         of working on it again, and the turn-finisher queue drops it;
      2. signals the running stream of this turn in this process (turn_control) so it stops at its next checkpoint — within a
         fraction of a second while scanning; a stream on another process notices the durable mark on its next poll;
      3. gives this chat's busy flag back so the user can retry at once (the stopped generator will not clear it again).

    Idempotent and race-safe: stopping twice answers "already_cancelled"; stopping after the answer was saved answers
    "already_complete" and changes nothing (completion and stop are decided by one atomic update, so exactly one wins).
    NOTHING about credits is touched: a stopped search keeps the charge it already incurred (no refund, no new charge); a retry
    is a new search with its own submit_key and its own normal accounting."""
    try:
        owner_key, _owner_type = get_owner(request)
        chat = get_chat_session(chat_id, owner_key)
        if not chat:
            return JSONResponse({"status": CANCEL_NOT_FOUND}, status_code=404)
        status = mark_turn_cancelled(chat_id, owner_key, topic_key=topic_key, request_id=request_id)
        if status in (CANCEL_CANCELLED, CANCEL_ALREADY_CANCELLED):
            msgs = chat.get("messages") or []
            target = (next((m for m in reversed(msgs) if m.get("request_id") == request_id), None) if request_id
                      else next((m for m in reversed(msgs) if topic_key and m.get("topic_key") == topic_key), None)) or {}
            turn_id = target.get("request_id") or (f"topic:{topic_key}" if topic_key else None)
            if turn_id:
                turn_control.signal(owner_key, chat_id, turn_id)
            try:                                # cancel the scan itself at once, even when no stream is attached any more
                cancel_scan(chat_id, target.get("topic_key") or topic_key)
            except Exception as exc:
                log.warning(f"Cancelling the scan failed for chat_id={chat_id}: {exc}")
            if status == CANCEL_CANCELLED:
                _clear_owner_busy(busy_scope_key(owner_key, chat_id))
        return JSONResponse({"status": status, "chat_id": chat_id, "topic_key": topic_key, "request_id": request_id})
    except Exception as exc:
        log.warning(f"Stopping a search failed for chat_id={chat_id}: {exc}")
        return JSONResponse({"status": "error"}, status_code=500)


@app.post("/chat/{chat_id}/live-links")
def live_links(request: Request, chat_id: str, request_id: str = Form(None), topic_key: str = Form(None)):
    """(LIVE REDDIT LINKS) Optional, separate, UNVERIFIED Reddit links for one already-answered search of the CURRENT signed-in
    owner's chat. Additive: it never touches the answer, `results`, the evidence, credits or answer-integrity processing, and the
    stream / background answer functions do not call it. Idempotent: the database claim in reddit_live.process decides, once per
    message, whether an API attempt is ever made; repeated, concurrent or reconnecting POSTs only read the stored outcome.

    Protection: the owner always comes from the authenticated session (never from the request); guests get "ineligible"; the
    request must carry the custom header X-Flintel-Live-Links (a cross-site form or image cannot send it without a CORS
    preflight, and this app sends no CORS headers) and, when the browser sends an Origin, it must be this site (same rule as
    /api/billing/checkout). Rate limiting is the per-owner minimum interval and the daily caps, enforced atomically in the
    database. When the feature is off, no database is read and nothing is written."""
    from urllib.parse import urlparse
    if not reddit_live.is_active():
        return JSONResponse({"state": "disabled"})
    if request.headers.get("x-flintel-live-links") != "1":
        return JSONResponse({"state": "forbidden"}, status_code=403)
    origin = request.headers.get("origin")
    if origin and urlparse(origin).netloc != request.url.netloc:
        return JSONResponse({"state": "forbidden"}, status_code=403)
    if not (request_id or topic_key):
        return JSONResponse({"state": "bad_request"}, status_code=400)
    owner_key, owner_type = get_owner(request)
    try:
        result = reddit_live.process(reddit_live.default_deps(), owner_key=owner_key, owner_type=owner_type,
                                     chat_id=chat_id, request_id=request_id or None, topic_key=topic_key or None)
    except Exception as exc:
        log.warning(f"Live links failed closed for chat_id={chat_id}: {type(exc).__name__}")
        return JSONResponse({"state": "unavailable"})
    if result.get("state") == "not_found":
        return JSONResponse({"state": "not_found"}, status_code=404)
    return JSONResponse(result)


@app.post("/chat/{chat_id}/delete")
def delete_chat(request: Request, chat_id: str):
    """(v4.3) Deletes exactly ONE chat belonging to the current owner —
    never every chat for that owner, and never a chat belonging to a
    different owner (signed-in email or guest UUID)."""
    owner_key, _owner_type = get_owner(request)
    deleted = delete_chat_session(chat_id, owner_key)

    if deleted and request.session.get("active_chat_id") == chat_id:
        request.session.pop("active_chat_id", None)

    return RedirectResponse(url=chat_home_url(), status_code=303)


@app.post("/chat/{chat_id}/message-feedback")
async def message_feedback(request: Request, chat_id: str):
    """Store thumbs-up/down feedback for a specific message by array index.

    Expects JSON body: {"msg_index": int, "feedback": "up" | "down"}.
    Returns JSON {"ok": true} on success, {"ok": false, "error": "..."} on
    failure. Auth-scoped: only the owner of the chat can post feedback."""
    from fastapi.responses import JSONResponse
    owner_key, _ = get_owner(request)
    if not owner_key:
        return JSONResponse({"ok": False, "error": "not authenticated"}, status_code=401)
    try:
        data = await request.json()
        msg_index = int(data["msg_index"])
        feedback = str(data["feedback"])
        if feedback not in ("up", "down"):
            raise ValueError("invalid feedback value")
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid request body"}, status_code=400)
    chat = get_chat_session(chat_id, owner_key)
    if not chat:
        return JSONResponse({"ok": False, "error": "chat not found"}, status_code=404)
    msgs = chat.get("messages") or []
    if not (0 <= msg_index < len(msgs)):
        return JSONResponse({"ok": False, "error": "message index out of range"}, status_code=400)
    save_message_feedback(chat_id, owner_key, msg_index, feedback)
    return JSONResponse({"ok": True})


# ─────────────────────────────────────────────────────────────────────────────
# ROUTES — AUTH: GOOGLE OAUTH
# ─────────────────────────────────────────────────────────────────────────────

def _wants_json(request: Request) -> bool:
    """The sign-up modal posts with fetch() and Accept: application/json; a plain form post is unchanged."""
    return "application/json" in (request.headers.get("accept") or "").lower()


def _auth_json(payload, status_code=200):
    from fastapi.responses import JSONResponse
    return JSONResponse(payload, status_code=status_code)


def _guest_resume_chat(guest_id, resume_requested):
    """(GUEST GATE) The conversation of the guest's completed search, to reopen after sign-in. Taken from the
    SERVER-held gate record of this browser's guest id — never from the client — and only when the guest
    actually used the allowance and asked to resume. None otherwise."""
    if not resume_requested or not guest_id:
        return None
    return guest_gate.resume_chat_id(guest_id)


def _hand_over_guest_search(guest_id, email):
    """(GUEST GATE) A visitor signed in while a search of theirs is still running. The chat has just moved to the
    account, so the search will finish under the account's name; stamping its message with the guest id makes the
    pipeline keep reporting to the SAME reservation (counted on success, released by its own token on failure). The
    account is not charged and the search is not run again. Best effort - never blocks the sign-in."""
    try:
        live = guest_gate.on_guest_authenticated(guest_id)
        if live and live.get("chat_id") and live.get("topic_key"):
            _set_on_latest_message(live["chat_id"], email, live["topic_key"], {"guest_gate_owner": guest_id})
    except Exception as exc:
        log.warning(f"Handing the running guest search over failed (sign-in still succeeded): {exc}")


def _post_auth_target(request: Request, resume_chat, email) -> str:
    """Where to land after signing in: that conversation if (and only if) it now belongs to the signed-in
    account, otherwise the normal home page. Idempotent: a duplicate callback lands on the same place."""
    _next = request.session.pop("post_login_next", None)      # (LEAD MVP) the /leads page the visitor tried to open before signing in
    _safe = post_login.safe_next(_next)                         # exact allowlist (/leads pages, /report/<id>/claim, /onboarding)
    if _safe:
        return _safe
    if resume_chat:
        try:
            if get_chat_session(resume_chat, email):
                request.session["active_chat_id"] = resume_chat
                return f"/chat/{resume_chat}"
        except Exception as exc:
            log.warning(f"Resuming the guest conversation failed (using the home page): {exc}")
    return "/"


def _oauth_redirect_uri(request: Request) -> str:
    """The Google OAuth redirect_uri. With SITE_URL set it is built from that trusted value and the route path only, so no request
    header (Host, X-Forwarded-Host/Proto) can steer where Google sends the authorisation code. Without SITE_URL (local development)
    it is derived from the request, as before."""
    site = (getattr(config, "SITE_URL", "") or "").strip().rstrip("/")
    if site:
        return site + request.app.url_path_for("google_callback")
    if not getattr(config, "TRUSTED_HOSTS", ""):
        host = (request.url.hostname or "").lower()
        if host not in ("localhost", "127.0.0.1", "::1", "testserver") and not getattr(_oauth_redirect_uri, "_warned", False):
            _oauth_redirect_uri._warned = True
            log.warning("OAuth redirect_uri is derived from the request Host because SITE_URL and TRUSTED_HOSTS are not set; "
                        "set SITE_URL (and TRUSTED_HOSTS) on any deployed instance")
    return str(request.url_for("google_callback"))


@app.get("/auth/google/login")
async def google_login(request: Request, resume: str = None, choose: str = None):
    # (GUEST GATE) remembered in the signed session across the Google round trip; honoured only if the
    # server-side gate record says this guest really used the allowance
    if resume == "1":
        request.session["guest_resume"] = True
    else:
        request.session.pop("guest_resume", None)
    if choose == "1":       # (GET-LEADS AUTH) only the /get-leads sign-up page asks Google to show its account chooser; every other button is unchanged
        return await oauth.google.authorize_redirect(request, _oauth_redirect_uri(request), prompt="select_account")
    return await oauth.google.authorize_redirect(request, _oauth_redirect_uri(request))


@app.get("/auth/google/callback")
async def google_callback(request: Request):
    resume_requested = bool(request.session.pop("guest_resume", False))      # (GUEST GATE) one-shot flag
    guest_id = peek_guest_id(request)
    resume_chat = _guest_resume_chat(guest_id, resume_requested)
    try:
        token = await oauth.google.authorize_access_token(request)
    except Exception as exc:
        log.warning(f"Google OAuth callback failed: {exc}")
        if resume_chat:
            try:
                if get_chat_session(resume_chat, guest_id):
                    # (GUEST GATE) back to the SAME conversation with a useful message; nothing was lost
                    return RedirectResponse(url=f"/chat/{resume_chat}?auth_error=google_failed", status_code=303)
            except Exception as lookup_exc:
                log.warning(f"Guest conversation lookup failed after a Google error: {lookup_exc}")
        return templates.TemplateResponse(
            request,
            "index.html",
            {"error": "Google sign-in failed. Please try again.", "user": None},
        )

    userinfo = token.get("userinfo")
    if not userinfo:
        userinfo = await oauth.google.parse_id_token(request, token)

    google_id = userinfo["sub"]
    email = userinfo["email"]
    name = userinfo.get("name") or email
    picture = userinfo.get("picture")

    # Capture the guest UUID (if any) BEFORE login overwrites how get_owner()
    # resolves this request, so we can migrate any guest chats onto the
    # account being signed into — same as v2's existing linking behavior,
    # just extended to chat history too.
    anon_id = guest_id

    created = {}
    user_doc = upsert_google_user(google_id=google_id, email=email, name=name, picture=picture, created_out=created)
    if created.get("created"):                               # (GUEST CREDITS) only a brand-new account takes over guest usage
        guest_gate.handover_to_account(anon_id, email)
    _log_user_in(request, user_doc)
    try:
        migrate_anon_chats_to_owner(anon_id, email)
    except Exception as exc:
        log.warning(f"Guest chat migration failed for {email} (sign-in still succeeded): {exc}")
    _hand_over_guest_search(anon_id, email)                 # (GUEST GATE) a running search keeps its reservation
    log.info(f"Google sign-in | email={email}")

    return RedirectResponse(url=_post_auth_target(request, resume_chat, email))


# ─────────────────────────────────────────────────────────────────────────────
# ROUTES — AUTH: EMAIL + PASSWORD
# ─────────────────────────────────────────────────────────────────────────────

def _client_ip(request: Request) -> str:
    """The client address for the per-address limits. Behind `config.TRUSTED_PROXY_HOPS` proxies you control, it is the Nth X-Forwarded-For entry
    counted from the RIGHT (each of your proxies appends one; everything to the left is client-supplied and forgeable). 0 = ignore the header
    (app directly exposed). Falls back to the socket peer when the header is shorter than the hop count."""
    peer = request.client.host if request.client else "unknown"
    hops = int(getattr(config, "TRUSTED_PROXY_HOPS", 1))
    if hops <= 0:
        return peer
    parts = [p.strip() for p in (request.headers.get("x-forwarded-for") or "").split(",") if p.strip()]
    return parts[-hops] if len(parts) >= hops else peer


def _login_throttle():
    """The failed-login throttle, or None when disabled (config.LOGIN_RATE_LIMIT_ENABLED=false) or its store is unavailable."""
    if not getattr(config, "LOGIN_RATE_LIMIT_ENABLED", True):
        return None
    try:
        import database
        from login_throttle import LoginThrottle
        return LoginThrottle(database.email_codes_collection, config.LOGIN_RATE_WINDOW_SECONDS,
                             config.LOGIN_MAX_FAILURES_PER_ACCOUNT_IP, config.LOGIN_MAX_FAILURES_PER_IP)
    except Exception as exc:
        log.warning(f"login throttle unavailable (login continues unthrottled): {exc}")
        return None


_CODE_MESSAGES = {
    email_verification.INVALID: "That code isn't right. Check it and try again.",
    email_verification.EXPIRED: "That code has expired. Request a new one.",
    email_verification.LOCKED: "Too many wrong attempts. Request a new code.",
}


_GENERIC_SIGNUP_ERROR = "We couldn't complete your sign-up. If you already have an account, sign in instead."


def _record_email_delivery(email_id, to_email, purpose):
    """Remember the Resend id of an accepted email so webhooks can be matched to it. Diagnostics only: a failure here never affects sign-up."""
    if not isinstance(email_id, str) or not email_id:
        return
    try:
        email_delivery.default_store().record_accepted(email_id, to_email, purpose)
    except Exception as exc:
        log.warning(f"Could not record the delivery of email {email_id} ({type(exc).__name__})")


@app.post("/signup/code")
def signup_send_code(request: Request, email: str = Form(...)):
    """Step 1 of email sign-up: email the address something. Creates nothing. The answer is IDENTICAL whether or not the address already
    has an account (no 409, same cooldown / limits / attempt counting, one email either way): a new address gets its 6-digit code, an
    existing one gets a "you already have an account" notice and an unusable decoy code record. So the response cannot be used to find
    out who is registered; the real owner learns it from their inbox."""
    email_norm = email_verification.normalise_email(email)
    if not email_norm:
        return _auth_json({"ok": False, "error": "Enter a valid email address."}, 400)
    already_registered = users_collection.find_one({"email": email_norm}) is not None
    try:
        store = email_verification.default_store()
        status, code, retry = store.issue(email_norm, email_verification.client_key(_client_ip(request)), decoy=already_registered)
    except Exception as exc:
        log.warning(f"Verification code store unavailable: {exc}")
        return _auth_json({"ok": False, "error": "We couldn't send a code right now. Please try again shortly."}, 503)
    if status == email_verification.COOLDOWN:
        return _auth_json({"ok": False, "reason": "cooldown", "retry_after": retry,
                           "error": f"Please wait {retry} seconds before requesting another code."}, 429)
    if status == email_verification.LIMITED:
        return _auth_json({"ok": False, "reason": "limited", "retry_after": retry,
                           "error": "Too many codes requested. Please try again later."}, 429)
    try:
        if already_registered:
            email_id = email_verification.send_account_exists_notice(email_norm)
        else:
            email_id = email_verification.send_code(email_norm, code)
    except email_verification.EmailNotConfigured as exc:
        store.discard(email_norm)
        log.error(f"Email sign-up is not available: {exc}")
        return _auth_json({"ok": False, "reason": "unavailable", "error": "Email sign-up is temporarily unavailable. Please use Google instead."}, 503)
    except email_verification.EmailSendFailed:
        store.discard(email_norm)
        return _auth_json({"ok": False, "reason": "send_failed", "error": "We couldn't send the email. Check the address and try again."}, 502)
    _record_email_delivery(email_id, email_norm, "signup_exists_notice" if already_registered else "signup_code")
    request.session.pop("signup_verified", None)           # a new code invalidates any earlier verification
    return _auth_json({"ok": True, "email": email_norm, "retry_after": retry, "expires_in": email_verification.CODE_TTL_SECONDS})


@app.post("/signup/verify")
def signup_verify_code(request: Request, email: str = Form(...), code: str = Form(...)):
    """Step 2: check the emailed code. On success the signed session remembers that THIS browser verified THIS address."""
    email_norm = email_verification.normalise_email(email)
    if not email_norm:
        return _auth_json({"ok": False, "error": "Enter a valid email address."}, 400)
    try:
        result = email_verification.default_store().verify(email_norm, code)
    except Exception as exc:
        log.warning(f"Verification code check failed: {exc}")
        return _auth_json({"ok": False, "error": "We couldn't check the code right now. Please try again."}, 503)
    if result != email_verification.OK:
        return _auth_json({"ok": False, "reason": result, "error": _CODE_MESSAGES.get(result, _CODE_MESSAGES[email_verification.INVALID])},
                          429 if result == email_verification.LOCKED else 400)
    request.session["signup_verified"] = email_verification.verified_marker(email_norm)
    return _auth_json({"ok": True, "email": email_norm})


_SIGNUP_REPEAT_WINDOW_SECONDS = 120


def _is_repeat_of_signup(user, password) -> bool:
    """True when `user` is the email/password account a request with the SAME verified address and the SAME password just created
    (a double click, a retry, or the losing half of two parallel submits). The caller already proved the address by code, and the
    password must match the stored hash, so this grants nothing a fresh sign-in would not."""
    try:
        created = user.get("created_at")
        if created is not None and created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        return bool(user.get("provider") == "email" and user.get("password_hash") and created
                    and datetime.now(timezone.utc) - created <= timedelta(seconds=_SIGNUP_REPEAT_WINDOW_SECONDS)
                    and pwd_context.verify(password, user["password_hash"]))
    except Exception:
        return False


@app.post("/signup")
def signup(
    request: Request,
    password: str = Form(...),
    confirm_password: str = Form(...),
    resume: str = Form(None),    # (GUEST GATE) "1" = reopen the conversation of my completed guest search
):
    """Step 3: set the password for the address this browser just verified (the address is taken from the signed
    session, never from the request), create the account and sign the visitor in."""
    email_norm = email_verification.verified_email(request.session)
    if not email_norm:
        if _wants_json(request):
            return _auth_json({"ok": False, "reason": "verification_required", "error": "Verify your email first."}, 403)
        return templates.TemplateResponse(request, "index.html", {"error": "Verify your email first.", "user": None})

    if password != confirm_password:
        if _wants_json(request):
            return _auth_json({"ok": False, "error": "Passwords do not match."}, 400)
        return templates.TemplateResponse(
            request,
            "index.html",
            {"error": "Passwords do not match.", "user": None},
        )

    if len(password) < 8:
        if _wants_json(request):
            return _auth_json({"ok": False, "error": "Password must be at least 8 characters."}, 400)
        return templates.TemplateResponse(
            request,
            "index.html",
            {"error": "Password must be at least 8 characters.", "user": None},
        )

    anon_id = peek_guest_id(request)
    resume_chat = _guest_resume_chat(anon_id, resume == "1")

    def _already_registered():
        request.session.pop("signup_verified", None)
        _existing = users_collection.find_one({"email": email_norm})
        if _existing and _is_repeat_of_signup(_existing, password):      # same request repeated: the account exists, just sign in
            _log_user_in(request, _existing)
            _t = _post_auth_target(request, resume_chat, email_norm)
            if _wants_json(request):
                return _auth_json({"ok": True, "redirect": _t})
            return RedirectResponse(url=_t, status_code=303)
        if _wants_json(request):
            return _auth_json({"ok": False, "reason": "signup_failed", "error": _GENERIC_SIGNUP_ERROR}, 400)     # never a 409 "exists"
        return templates.TemplateResponse(
            request,
            "index.html",
            {"error": _GENERIC_SIGNUP_ERROR, "user": None},
        )

    if users_collection.find_one({"email": email_norm}):
        return _already_registered()

    password_hash = pwd_context.hash(password)
    try:
        user_doc = create_email_user(email_norm, password_hash)
    except DuplicateKeyError as exc:
        _kp = (getattr(exc, "details", None) or {}).get("keyPattern") or {}
        if "email" in _kp or (not _kp and "email" in str(exc)):          # the unique email index: a parallel sign-up won
            log.warning("Email signup lost a race for an address that now has an account")
            if _wants_json(request):
                return _already_registered()
            request.session.pop("signup_verified", None)
            return RedirectResponse(url=chat_home_url(), status_code=303)
        # any OTHER unique index (e.g. google_id) is a server fault, never "you already have an account"
        log.error(f"Email signup failed on a unique index other than email (keyPattern={_kp}); no account was created")
        if _wants_json(request):
            return _auth_json({"ok": False, "error": "We couldn't create your account right now. Please try again in a moment."}, 500)
        return RedirectResponse(url=chat_home_url(), status_code=303)
    except Exception as exc:
        log.error(f"Email signup could not create the account ({type(exc).__name__}): {exc}")
        if _wants_json(request):
            return _auth_json({"ok": False, "error": "We couldn't create your account right now. Please try again in a moment."}, 500)
        return RedirectResponse(url=chat_home_url(), status_code=303)
    request.session.pop("signup_verified", None)              # single use
    guest_gate.handover_to_account(anon_id, email_norm)      # (GUEST CREDITS) a NEW account: the guest's usage reduces its first free grant, once
    _log_user_in(request, user_doc)
    try:
        migrate_anon_chats_to_owner(anon_id, email_norm)
    except Exception as exc:
        log.warning(f"Guest chat migration failed for {email_norm} (signup still succeeded): {exc}")
    _hand_over_guest_search(anon_id, email_norm)            # (GUEST GATE) a running search keeps its reservation
    log.info(f"New email signup | email={email_norm}")

    target = _post_auth_target(request, resume_chat, email_norm)
    if _wants_json(request):
        return _auth_json({"ok": True, "redirect": target})
    return RedirectResponse(url=target, status_code=303)


@app.post("/login")
def login(request: Request, email: str = Form(...), password: str = Form(...), resume: str = Form(None)):
    email_norm = email.strip().lower()
    _throttle = _login_throttle()
    _ip = _client_ip(request)
    _wait = _throttle.retry_after(_ip, email_norm) if _throttle else 0
    if _wait:
        _msg = f"Too many failed sign-in attempts. Try again in {max(1, (_wait + 59) // 60)} minute(s)."
        if _wants_json(request):
            _r = _auth_json({"ok": False, "error": _msg}, 429)
            _r.headers["Retry-After"] = str(_wait)
            return _r
        _r = templates.TemplateResponse(request, "index.html", {"error": _msg, "query": None, "user": None}, status_code=429)
        _r.headers["Retry-After"] = str(_wait)
        return _r
    user = users_collection.find_one({"email": email_norm})

    if not user or not user.get("password_hash") or not pwd_context.verify(password, user["password_hash"]):
        if _throttle:
            _throttle.record_failure(_ip, email_norm)
        if _wants_json(request):
            return _auth_json({"ok": False, "error": "Invalid email or password."}, 401)
        return templates.TemplateResponse(
            request,
            "index.html",
            {"error": "Invalid email or password.", "query": None, "user": None},
        )

    if _throttle:
        _throttle.clear(_ip, email_norm)
    anon_id = peek_guest_id(request)
    resume_chat = _guest_resume_chat(anon_id, resume == "1")

    users_collection.update_one(
        {"_id": user["_id"]}, {"$set": {"last_login_at": datetime.now(timezone.utc)}}
    )
    _log_user_in(request, user)
    try:
        migrate_anon_chats_to_owner(anon_id, email_norm)
    except Exception as exc:
        log.warning(f"Guest chat migration failed for {email_norm} (login still succeeded): {exc}")
    _hand_over_guest_search(anon_id, email_norm)            # (GUEST GATE) a running search keeps its reservation
    log.info(f"Email login | email={email_norm}")

    target = _post_auth_target(request, resume_chat, email_norm)
    if _wants_json(request):
        return _auth_json({"ok": True, "redirect": target})
    return RedirectResponse(url=target, status_code=303)


def _clear_session_and_go_home(request: Request):
    request.session.clear()
    return RedirectResponse(url="/", status_code=303)


@app.post("/logout")
def logout_post(request: Request):
    """State-changing logout. Protected like every unsafe method by the same-origin guard (origin_guard.py)."""
    return _clear_session_and_go_home(request)


@app.get("/logout")
def logout(request: Request):
    # Kept as GET so existing links and bookmarks work. A request a browser itself marks as cross-site or same-site-but-not-same-origin
    # (Sec-Fetch-Site) is NOT honoured: it goes home without touching the session, so another site cannot log a user out with a link or <img>.
    if (request.headers.get("sec-fetch-site") or "").lower() in ("cross-site", "same-site"):
        return RedirectResponse(url="/", status_code=303)
    # Clearing the session only drops the login cookie and the guest UUID
    # for THIS browser session — nothing is deleted from Mongo. Because
    # chats are stored keyed by email, logging back in with the same email
    # looks the chats up again via get_owner() -> get_user_chats() and
    # they're right where they were, same as Claude/ChatGPT.
    request.session.clear()
    return RedirectResponse(url="/")


@app.get("/api/health/ready")
def api_health_ready():
    """Readiness of the subsystems that depend on a required unique index (index_guard.py). Always 200 so the app stays
    reachable for diagnostics and recovery; `status` is "degraded" while a subsystem is refusing credit operations. No keys,
    counts or other data: only a coarse state per subsystem."""
    from fastapi.responses import JSONResponse
    import index_guard
    snap = index_guard.snapshot()

    def coarse(name):
        state = snap.get(name, "unmanaged")
        return state if state in index_guard.OK_STATES else "unavailable"
    subsystems = {"credits": coarse("flintel_credit_usage"), "billing_plans": coarse("flintel_plans")}
    reasons = {label: snap[name] for label, name in (("credits", "flintel_credit_usage"), ("billing_plans", "flintel_plans"))
               if name in snap and subsystems[label] == "unavailable"}
    body = {"status": "degraded" if reasons else "ok", "subsystems": subsystems}
    if reasons:
        body["reasons"] = reasons
    return JSONResponse(body)


@app.get("/api/me/status")
def api_me_status(request: Request):
    """(GET-LEADS AUTH) Read-only sign-in state for the static /get-leads page: {"signed_in": false} or {"signed_in": true, "name": ...}.
    Reads the signed session and the user record only; no credits, no guest hand-over, no writes. Never cached."""
    from fastapi.responses import JSONResponse
    user = get_current_user(request)
    body = {"signed_in": False}
    if user and user.get("email"):
        body = {"signed_in": True, "name": user.get("name") or user["email"]}
    return JSONResponse(body, headers={"Cache-Control": "no-store", "X-Robots-Tag": "noindex"})


@app.get("/api/me/usage")
def api_me_usage(request: Request):
    """Returns the current user's lifetime message count. 401 if not logged in."""
    from fastapi.responses import JSONResponse
    user = get_current_user(request)
    if not user:
        return JSONResponse({"error": "not_authenticated"}, status_code=401)
    try:                                                  # (GUEST CREDITS) finish an interrupted handover of THIS account, if any
        guest_gate.reconcile_handover(peek_guest_id(request), user.get("email"))
    except Exception as exc:
        log.warning(f"Guest handover reconcile skipped: {type(exc).__name__}")
    from bson import ObjectId
    doc = users_collection.find_one({"_id": ObjectId(user["id"])}, {"message_count": 1})
    count = int((doc or {}).get("message_count", 0))
    # (SEARCH CREDITS) additive: the server-side balance for this month.
    credits = {"enforced": False, "status": "disabled"}
    try:
        store = _credit_store()
        if store is not None:
            _owner_key, _owner_type = get_owner(request)
            credits = store.status(_owner_key, _owner_type)
    except Exception as exc:
        log.warning(f"Credit status failed: {exc}")
        credits = {"enforced": True, "status": "unavailable"}
    plan_name = str(credits.get("plan") or "free").capitalize() if isinstance(credits, dict) else "Free"
    return JSONResponse({"message_count": count, "plan": plan_name, "credits": credits})


def _billing_stores():
    """(subscriptions, processed webhook events, plan records) collections. A function so tests can swap them."""
    import database
    return database.subscriptions_collection, database.billing_events_collection, database.plans_collection


def _billing_json(payload, status=200):
    from fastapi.responses import JSONResponse
    return JSONResponse(payload, status_code=status)


def _billing_checkout_enabled() -> bool:
    """New checkouts need billing configured AND the unique flintel_plans.owner_key index (database.py sets
    plans_owner_index_ok=False when it could not be built). Existing subscriptions and incoming webhooks are
    NOT affected by this gate: a paid event is never discarded because the index is missing."""
    if not billing.configured():
        return False
    try:
        import index_guard
        if index_guard.is_registered("flintel_plans"):          # verified at startup and re-verified while it is refused
            return index_guard.check("flintel_plans")[0]
        import database
        return getattr(database, "plans_owner_index_ok", True) is not False
    except Exception:
        return False


@app.get("/billing/upgrade")
def billing_upgrade(request: Request):
    """Pricing page. Paid plans start a Lemon Squeezy hosted checkout (POST /api/billing/checkout); the
    plan only becomes active when the verified webhook has been processed, never on this page's success redirect."""
    user = get_current_user(request)
    state = None
    if user and user.get("email"):
        try:
            subs, _events, plans = _billing_stores()
            state = billing.status_for_owner(subs, plans, user["email"])
        except Exception as exc:
            log.warning(f"Billing status unavailable for the pricing page: {type(exc).__name__}")
    return templates.TemplateResponse(
        request,
        "pricing.html",
        {"user": user, "plans": billing.plan_catalog(), "billing_enabled": _billing_checkout_enabled(), "billing": state,
         "free_credits": billing.free_monthly_credits(),
         "canonical_url": _site_base_url(request) + "/billing/upgrade", "og_image_url": _site_base_url(request) + "/og-card.png"},
    )


@app.post("/api/billing/checkout")
def billing_checkout(request: Request, plan: str = Form("")):
    """Create a hosted checkout for the signed-in user. The browser sends only a plan NAME; price, variant,
    credits and the account the subscription belongs to are all decided here."""
    from urllib.parse import urlparse
    user = get_current_user(request)
    if not user or not user.get("email"):
        return _billing_json({"error": "not_authenticated"}, 401)
    origin = request.headers.get("origin")
    if origin and urlparse(origin).netloc != request.url.netloc:
        return _billing_json({"error": "forbidden"}, 403)
    if plan not in billing.PAID_PLANS:
        return _billing_json({"error": "invalid_plan"}, 400)
    if not _billing_checkout_enabled():
        return _billing_json({"error": "billing_unavailable"}, 503)
    owner = user["email"]
    try:
        subs, _events, _plans = _billing_stores()
        existing = billing.has_live_subscription(subs, owner)
    except Exception as exc:
        log.warning(f"Checkout refused, subscription lookup failed: {type(exc).__name__}")
        return _billing_json({"error": "billing_unavailable"}, 503)
    if existing:
        return _billing_json({"error": "already_subscribed"}, 409)
    try:
        url = billing.create_checkout(owner, plan, f"{_site_base_url(request)}/billing/upgrade?checkout=success")
    except billing.BillingError as exc:
        return _billing_json({"error": "checkout_failed", "message": exc.public}, 503)
    except ValueError:
        return _billing_json({"error": "invalid_plan"}, 400)
    return _billing_json({"url": url})


@app.get("/api/billing/status")
def billing_status(request: Request):
    """The signed-in user's own subscription state (never another user's). Used by the pricing page after checkout."""
    user = get_current_user(request)
    if not user or not user.get("email"):
        return _billing_json({"error": "not_authenticated"}, 401)
    try:
        subs, _events, plans = _billing_stores()
        try:                       # bounded, rate-limited retry opportunity for a deferred first activation (no sweep exists)
            billing.resume_activation(subs, plans, user["email"], _billing_credit_store())
        except Exception as exc:
            log.warning(f"Activation resume skipped: {type(exc).__name__}")
        return _billing_json(billing.status_for_owner(subs, plans, user["email"]))
    except Exception as exc:
        log.warning(f"Billing status failed: {type(exc).__name__}")
        return _billing_json({"error": "billing_unavailable"}, 503)


@app.get("/api/billing/portal")
def billing_portal(request: Request):
    """A freshly fetched customer-portal URL for the signed-in user's own subscription. The provider's link is
    pre-signed and valid for 24 hours, so it is requested when the user clicks and never stored or cached."""
    user = get_current_user(request)
    if not user or not user.get("email"):
        return _billing_json({"error": "not_authenticated"}, 401)
    if not billing.configured():
        return _billing_json({"error": "billing_unavailable"}, 503)
    try:
        subs, _events, _plans = _billing_stores()
        url = billing.fresh_portal_url(subs, user["email"])
    except Exception as exc:
        log.warning(f"Billing portal link unavailable: {type(exc).__name__}")
        return _billing_json({"error": "billing_unavailable"}, 503)
    if not url:
        return _billing_json({"error": "no_subscription"}, 404)
    return _billing_json({"url": url})


def _billing_credit_store():
    """The credit store the billing webhook hands to billing.handle_webhook for the first-paid carryover (None while credit
    enforcement is switched off). Resolved by billing, not here: the pages, the stream and reloads must never read the
    credit store (a test pins that to search() and /api/me/usage); the webhook is neither of those."""
    return billing.default_credit_store()


@app.post("/webhooks/lemonsqueezy")
async def lemonsqueezy_webhook(request: Request):
    """Lemon Squeezy webhook. No session or login: the HMAC-SHA256 signature over the RAW body is the only
    credential. 2xx = processed or safely ignored (do not retry); 401 bad signature; 409 / 5xx = retry later."""
    from starlette.concurrency import run_in_threadpool
    length = request.headers.get("content-length")
    if length and length.isdigit() and int(length) > billing.MAX_BODY_BYTES:
        return _billing_json({"error": "too_large"}, 413)
    raw = await request.body()
    try:
        subs, events, plans = _billing_stores()
        try:
            credits = _billing_credit_store()            # (CARRYOVER) None while credit enforcement is switched off
        except Exception as exc:
            log.warning(f"Credit store unavailable for the billing webhook (no carryover this time): {type(exc).__name__}")
            credits = None
        result = await run_in_threadpool(billing.handle_webhook, raw, request.headers.get("x-signature"),
                                         request.headers.get("x-event-name"), subs, events, plans, None, None, credits)
    except billing.WebhookRejected as rejected:
        return _billing_json({"error": rejected.reason}, rejected.http_status)
    except billing.WebhookBusy:
        return _billing_json({"error": "busy"}, 409)
    except Exception as exc:
        log.error(f"Lemon Squeezy webhook failed: {type(exc).__name__}")
        return _billing_json({"error": "processing_failed"}, 500)
    return _billing_json({"status": result.get("status")})


_email_cfg_missing = email_delivery.config_problems()
if _email_cfg_missing and (os.getenv("EMAIL_BACKEND") or "").strip().lower() != "console":
    log.warning("Email delivery is not fully configured; missing settings (names only): " + ", ".join(_email_cfg_missing))


@app.post("/webhooks/resend")
async def resend_webhook(request: Request):
    """Resend delivery webhook. No session or login: the Svix signature over the RAW body (RESEND_WEBHOOK_SECRET) is the only credential.
    2xx = processed or safely ignored (do not retry); 400 malformed; 401 bad/missing signature; 409 / 5xx = deliver again later."""
    from starlette.concurrency import run_in_threadpool
    length = request.headers.get("content-length")
    if length and length.isdigit() and int(length) > email_delivery.MAX_BODY_BYTES:
        return _auth_json({"error": "too_large"}, 413)
    raw = await request.body()
    try:
        result = await run_in_threadpool(email_delivery.handle_webhook, raw, request.headers, email_delivery.default_store())
    except email_delivery.WebhookRejected as rejected:
        if rejected.http_status == 401:
            log.warning(f"Resend webhook rejected: {rejected.reason}")
        return _auth_json({"error": rejected.reason}, rejected.http_status)
    except email_delivery.WebhookRetry:
        return _auth_json({"error": "retry_later"}, 409)
    except Exception as exc:
        log.error(f"Resend webhook failed: {type(exc).__name__}")
        return _auth_json({"error": "processing_failed"}, 500)
    return _auth_json({"status": result.get("status")})


# ─────────────────────────────────────────────────────────────────────────────
# (FAVICON) Public brand-icon routes. No auth, no session, no DB, no credits.
# Absolute paths from __file__ so they resolve in production whatever the CWD.
# Responses carry their own "public" Cache-Control, which index.py's global
# no-store middleware leaves untouched.
# ─────────────────────────────────────────────────────────────────────────────
from pathlib import Path as _IconPath
from fastapi.responses import FileResponse as _IconFileResponse

_LOGO_DIR = _IconPath(__file__).resolve().parent / "logo"
_ICON_CACHE = {"Cache-Control": "public, max-age=86400"}
_ICON_ROUTES = {
    "/favicon.ico":          ("flintel.ico",     "image/x-icon"),
    "/favicon-48x48.png":    ("flintel-48.png",  "image/png"),
    "/favicon-96x96.png":    ("flintel-96.png",  "image/png"),
    "/favicon-192x192.png":  ("flintel-192.png", "image/png"),
    "/apple-touch-icon.png": ("flintel-180.png", "image/png"),
}


def _register_icon_route(path, filename, media_type):
    @app.api_route(path, methods=["GET", "HEAD"], include_in_schema=False)
    def _icon():
        return _IconFileResponse(_LOGO_DIR / filename, media_type=media_type, headers=_ICON_CACHE)
    _icon.__name__ = "icon_" + filename.replace(".", "_").replace("-", "_")
    return _icon


for _p, (_f, _m) in _ICON_ROUTES.items():
    _register_icon_route(_p, _f, _m)


# (OG IMAGE) The 512x512 logo, public, for og:image / the JSON-LD logo. Same
# pattern and cache header as the icon routes above. Square, so the page uses
# twitter:card "summary" (not a large preview).
_register_icon_route("/og-image.png", "flintel-512.png", "image/png")

# (OG CARD) 1200x630 social-preview card: the same logo artwork, unmodified, centred on the app's dark background.
# /og-image.png above is kept as it is (it is also the Organization logo in the JSON-LD).
_register_icon_route("/og-card.png", "og-card.png", "image/png")


# ─────────────────────────────────────────────────────────────────────────────
# (SEO) robots.txt, sitemap.xml and the home page's canonical / Open Graph /
# JSON-LD values. Public: no auth, no session, no DB, no credits. The site URL
# is NOT hardcoded: config.SITE_URL when set, otherwise this request's own base
# URL (behind a TLS-terminating proxy that can be http:// — set SITE_URL).
# Responses carry their own "public" Cache-Control, which index.py's global
# no-store middleware leaves untouched.
# ─────────────────────────────────────────────────────────────────────────────
from fastapi.responses import PlainTextResponse as _SeoPlainTextResponse
from fastapi.responses import Response as _SeoResponse
from xml.sax.saxutils import escape as _seo_xml_escape

_SEO_CACHE = {"Cache-Control": "public, max-age=3600"}
# Every user-specific, POST or streaming route (chat pages and their stream/
# delete/feedback, the chat list and new-chat, /search, the auth routes, login/
# signup/logout, /api/*). "/", "/billing/upgrade", the icon routes and the SEO
# routes themselves stay allowed.
_SITEMAP_PATHS = ("/", "/billing/upgrade", "/find-buyers-on-reddit", "/discover")
_ROBOTS_DISALLOW = ("/chat/", "/chats", "/search", "/auth/", "/login", "/logout", "/signup", "/api/")


def _site_base_url(request: Request) -> str:
    configured = (getattr(config, "SITE_URL", "") or "").strip().rstrip("/")
    return configured or str(request.base_url).rstrip("/")


def _seo_context(request: Request) -> dict:
    """The four extra values the home page's <head> needs (index.html)."""
    base = _site_base_url(request)
    org = {
        "@context": "https://schema.org",
        "@type": "Organization",
        "name": "Flintel",
        "url": base + "/",
        "logo": base + "/og-image.png",
    }
    # json.dumps for correct escaping; "<", ">" and "&" are written as \u escapes so the
    # value can never close the <script> element (no "</script>" injection).
    org_jsonld = (json.dumps(org, separators=(",", ":"))
                  .replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026"))
    return {
        "canonical_url": base + "/",
        "og_image_url": base + "/og-card.png",
        "google_site_verification": (getattr(config, "GOOGLE_SITE_VERIFICATION", "") or "").strip(),
        "org_jsonld": org_jsonld,
    }


@app.get("/find-buyers-on-reddit", include_in_schema=False)
def find_buyers_on_reddit(request: Request):
    """(SEO) Public use-case page. Static content: no session, no user, no database, no credits."""
    base = _site_base_url(request)
    return templates.TemplateResponse(
        request, "find-buyers-on-reddit.html",
        {"canonical_url": base + "/find-buyers-on-reddit", "og_image_url": base + "/og-card.png"},
        headers=_SEO_CACHE)


@app.get("/discover", include_in_schema=False)
def discover(request: Request):
    """Public editorial page: written guides and example searches (discover_content.py). Static: no session, no user,
    no database, no credits, no stored conversation data."""
    import discover_content
    base = _site_base_url(request)
    return templates.TemplateResponse(
        request, "discover.html",
        {"canonical_url": base + "/discover", "og_image_url": base + "/og-card.png",
         "categories": discover_content.CATEGORIES, "feed": discover_content.build_feed(),
         "related_searches": discover_content.build_related_searches(), "guides": discover_content.GUIDES,
         "sources_note": discover_content.SOURCES_NOTE},
        headers=_SEO_CACHE)


@app.api_route("/robots.txt", methods=["GET", "HEAD"], include_in_schema=False)
def robots_txt(request: Request):
    lines = ["User-agent: *", "Allow: /"] 
    lines += [f"Disallow: {path}" for path in _ROBOTS_DISALLOW]
    lines.append(f"Sitemap: {_site_base_url(request)}/sitemap.xml")
    return _SeoPlainTextResponse("\n".join(lines) + "\n", headers=_SEO_CACHE)


@app.api_route("/sitemap.xml", methods=["GET", "HEAD"], include_in_schema=False)
def sitemap_xml(request: Request):
    # Public pages only: the home page and the pricing page. No <lastmod> (there is no real date to state).
    base = _site_base_url(request)
    body = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        + "".join(f"<url><loc>{_seo_xml_escape(base + path)}</loc></url>" for path in _SITEMAP_PATHS)
        + "</urlset>\n"
    )
    return _SeoResponse(body, media_type="application/xml", headers=_SEO_CACHE)
