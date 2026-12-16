"""
lead_connectors.py — the thin adapters between lead_engine and the retrieval code that already exists. Each connector has
`key`, `label`, `retrieval_path` and `fetch(concepts, since_days, limit) -> {"status", "records", "detail"}` and NEVER invents records.

Statuses use the existing vocabulary (ok | empty | partial | failed | rate_limited | unavailable | skipped); lead_engine.coverage_of turns them
into the six user-facing states. A connector that cannot tell whether it finished must not say "ok" for a partial run.

  hackernews  LIVE Algolia search of Hacker News STORIES (comments are not searched), via hackernews_live.fetch (honest per-request status).
  reddit      STORED Reddit conversations from the application's own database via the existing matcher (`search` callable, injected by the
              route). It is a historical store, not a live search; it needs the production database and embedding service, so it is
              exercised in tests only through an injected fake.
"""
from datetime import datetime, timezone

import hackernews_live
import platforms


def _queries(concepts, n=6):
    out, seen = [], set()
    for c in concepts or []:
        q = c.get("query")
        if q and q.lower() not in seen:
            seen.add(q.lower())
            out.append(q)
        if len(out) >= n:
            break
    return out


class HackerNewsConnector:
    key, label, retrieval_path = "hackernews", "Hacker News", "live"

    def __init__(self, http_get=None, now=None):
        self.http_get, self.now = http_get, now

    max_queries = 6                                # a guest report raises it on its own instances (report_job); every other caller keeps 6

    def fetch(self, concepts, since_days, limit):
        now = self.now or datetime.now(timezone.utc)
        start, end = hackernews_live.window_bounds(since_days, None, now)
        records, status = hackernews_live.fetch(_queries(concepts, self.max_queries), pool_n=int(limit), start=start, end=end, by_date=True,
                                                http_get=self.http_get, now=now)
        state = status.get("state") or "failed"
        detail = {"ok": "Live search of Hacker News stories (comments are not searched).",
                  "empty": "Live search of Hacker News stories found nothing in the period.",
                  "partial": "Some Hacker News requests failed or timed out.", "failed": "The Hacker News search failed.",
                  "rate_limited": "Hacker News rate-limited the search.", "skipped": "No usable search terms."}.get(state, "")
        return {"status": state, "records": records, "detail": detail}


EMBEDDING_UNAVAILABLE = "embedding_unavailable"
EMBEDDING_DETAIL = "The stored conversations could not be searched because the search could not be embedded (embedding_unavailable)."


class StoredSearchUnavailable(Exception):
    """The stored search could not run at all (the reason code is `.reason`). It is a FAILED source, never an answer of "no matches"."""

    def __init__(self, reason=EMBEDDING_UNAVAILABLE):
        super().__init__(reason)
        self.reason = reason


def embedding_unusable(records, scan_state) -> bool:
    """True when get_matched_signals() gave back NOTHING because the query embeddings were missing or unusable, as opposed to scoring every
    stored post and finding no match. It reads the scan_state dict that call filled in (the existing in/out argument): the core writes
    scan_state["sims"] only at the very end of a scan that reached scoring, so an empty result WITHOUT it never scored anything. (Its own
    _register_scan_status(..., scored=False) records the same fact, but only when a chat_id is given, which a guest scan has not.)
    A cancelled scan (scan_state["complete"] is False) is a different condition and is not reported as this one."""
    if records or not isinstance(scan_state, dict):
        return False
    return "sims" not in scan_state and scan_state.get("complete") is not False


class StoredRedditConnector:
    key, label, retrieval_path = "reddit", "Reddit", "historical"

    max_queries = 6                                # a guest report raises it on its own instances (report_job); every other caller keeps 6

    def __init__(self, search):
        self.search = search                       # search(queries, since_days, limit) -> list of stored post dicts; may raise

    def fetch(self, concepts, since_days, limit):
        queries = _queries(concepts, self.max_queries)
        if not queries:
            return {"status": "skipped", "records": [], "detail": "No usable search terms."}
        try:
            records = list(self.search(queries, since_days, limit) or [])
        except StoredSearchUnavailable as exc:
            return {"status": "failed", "records": [], "reason": exc.reason,
                    "detail": EMBEDDING_DETAIL if exc.reason == EMBEDDING_UNAVAILABLE else "The stored Reddit conversations could not be read."}
        except Exception:
            return {"status": "failed", "records": [], "detail": "The stored Reddit conversations could not be read."}
        return {"status": "ok" if records else "empty", "records": records,
                "detail": "Stored Reddit conversations (a historical archive, not a live search)."}


def available_sources() -> list:
    """What the registry says is enabled right now: [{"key","label","kind"}]. Only these may be offered to the user."""
    kind = {"reddit": "Stored conversations (historical)", "hackernews": "Live stories (comments not searched)"}
    return [{"key": k, "label": platforms.label(k, k), "kind": kind[k]} for k in platforms.enabled_keys() if k in kind]
