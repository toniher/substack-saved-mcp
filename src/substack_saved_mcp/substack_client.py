"""Playwright client for Substack authentication, saved post extractions, and write operations."""

import concurrent.futures
import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from substack_saved_mcp.config import (
    get_browser_dir,
    get_saved_posts_source,
    get_storage_state_path,
)
from substack_saved_mcp.content_utils import note_body_to_text
from substack_saved_mcp.models import SavedNote, SavedPost
from substack_saved_mcp.url_utils import canonicalize_url

logger = logging.getLogger(__name__)

# Matches a note permalink's Substack comment id, e.g.
# https://substack.com/@handle/note/c-300984381 -> "300984381"
_NOTE_URL_ID_PATTERN = re.compile(r"/note/c-(\d+)")

# Anti-bot evasion for the two headful browser flows (login, inspect-network):
# a real Chrome UA/viewport plus disabling the automation-controlled flag.
STEALTH_LAUNCH_ARGS = ["--disable-blink-features=AutomationControlled"]
STEALTH_CONTEXT_KWARGS: dict[str, Any] = {
    "user_agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "viewport": {"width": 1280, "height": 800},
}


def _extract_note_id(url: str) -> str | None:
    match = _NOTE_URL_ID_PATTERN.search(url)
    return match.group(1) if match else None


def _run_playwright_sync(func, *args, **kwargs):
    """Execute a function using Playwright Sync API safely, dispatching to a worker thread if an asyncio loop is active."""
    try:
        import asyncio

        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None

    if loop and loop.is_running():
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(func, *args, **kwargs)
            return future.result()
    return func(*args, **kwargs)


def _with_playwright(playwright_instance: Any, fn):
    """Run fn(p) using an injected Playwright instance (test double) if given,
    else spin up a real one. Shared by every ``_*_impl`` method's playwright
    dispatch instead of each repeating the same instance-or-launch branch."""
    if playwright_instance is not None:
        return fn(playwright_instance)
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        raise SubstackClientError("Playwright is not installed.") from None
    with sync_playwright() as p:
        return fn(p)


class SubstackClientError(Exception):
    """Base exception for Substack client operations."""

    pass


class AuthRequiredError(SubstackClientError):
    """Raised when Substack session is expired, invalid, or unauthenticated."""

    pass


def _enrich_reader_posts(data: dict[str, Any]) -> None:
    """Attach each legacy reader-API post's ``publication`` object (from the
    response's ``publications`` array, by ``publication_id``) and ``author_name``
    (from ``publishedBylines``) in place, so parse_remote_post can read them."""
    pubs_by_id = {pub.get("id"): pub for pub in (data.get("publications") or [])}
    for post in data.get("posts") or []:
        pub = pubs_by_id.get(post.get("publication_id"))
        if pub:
            post["publication"] = pub
        bylines = post.get("publishedBylines") or []
        if bylines and isinstance(bylines[0], dict) and bylines[0].get("name"):
            post.setdefault("author_name", bylines[0]["name"])


def _require_https(url: str) -> None:
    """Reject non-HTTPS URLs before an authenticated Playwright page navigates to
    them, closing the file:// and internal-http(s) SSRF path a caller-supplied
    URL (CLI arg or MCP tool input) could otherwise reach.

    ponytail: scheme-only, not a domain allowlist — Substack publications can
    live on custom domains, so a hard `*.substack.com` allowlist would reject
    legitimate saves. Upgrade to a domain allowlist if custom-domain support
    is ever dropped.
    """
    if urlparse(url).scheme != "https":
        raise SubstackClientError(f"Refusing to navigate to non-HTTPS URL: {url}")


def perform_interactive_login(browser_dir: Path | None = None) -> Path:
    """Launch a visible browser window for the user to log in to Substack.

    Saves storage state (cookies, local storage) to storage_state.json once complete.
    """
    return _run_playwright_sync(
        _perform_interactive_login_impl, browser_dir=browser_dir
    )


def _perform_interactive_login_impl(browser_dir: Path | None = None) -> Path:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        raise SubstackClientError(
            "Playwright is not installed. Please run 'pip install playwright && playwright install'"
        ) from None

    from substack_saved_mcp.config import ensure_app_dirs

    ensure_app_dirs()
    target_dir = browser_dir or get_browser_dir()
    state_file = target_dir / "storage_state.json"

    print("Opening Substack sign-in window...")
    print("Please log in to your Substack account in the opened browser window.")
    print(
        "Once logged in and viewing your feed or saved posts, press ENTER in this terminal to save session.\n"
    )

    with sync_playwright() as p:
        # Launch visible browser with anti-bot evasion flags
        browser = p.chromium.launch(headless=False, args=STEALTH_LAUNCH_ARGS)
        context_kwargs = dict(STEALTH_CONTEXT_KWARGS)
        if state_file.exists():
            context_kwargs["storage_state"] = str(state_file)

        context = browser.new_context(**context_kwargs)
        page = context.new_page()
        page.goto("https://substack.com/sign-in")

        input(
            "--> Press ENTER here AFTER you have successfully completed sign-in in the browser window: "
        )

        # Verify navigation to saved page or authenticated state
        try:
            if page.is_closed():
                pages = [p for p in context.pages if not p.is_closed()]
                if pages:
                    page = pages[0]
                else:
                    page = context.new_page()
            page.goto(
                "https://substack.com/saved",
                wait_until="domcontentloaded",
                timeout=10000,
            )
        except Exception as err:
            logger.warning(f"Notice during login verification: {err}")

        # Pre-create the credentials file with owner-only permissions so the
        # write below never leaves a world/group-readable window (umask would
        # otherwise apply to Playwright's own file creation). A no-op open on
        # an already-existing file, since O_CREAT's mode is ignored then.
        if os.name == "posix":
            os.close(os.open(str(state_file), os.O_CREAT | os.O_WRONLY, 0o600))

        try:
            context.storage_state(path=str(state_file))
        except Exception as err:
            logger.warning(f"Notice saving storage state: {err}")

        try:
            browser.close()
        except Exception:
            pass

    # Belt-and-suspenders: re-assert restrictive permissions even though the
    # file was pre-created 0o600 above.
    if os.name == "posix" and state_file.exists():
        try:
            state_file.chmod(0o600)
        except Exception as err:
            logger.warning(f"Could not restrict permissions on {state_file}: {err}")

    print(f"--> Authentication state saved successfully to {state_file}")
    return state_file


class SubstackSavedPostsClient:
    """Client for fetching and managing saved Substack posts via storage_state.json."""

    def __init__(self, storage_state_path: Path | None = None):
        self.state_path = storage_state_path or get_storage_state_path()
        self._dom_cache: list[dict[str, Any]] | None = None
        self._api_cache: list[dict[str, Any]] | None = None
        self._api_failed: bool = False
        self._api_truncated: bool = False
        self._unified_api_cache: list[dict[str, Any]] | None = None
        self._unified_api_failed: bool = False
        self._unified_api_truncated: bool = False
        self._notes_api_cache: list[dict[str, Any]] | None = None
        self._notes_api_failed: bool = False
        self._notes_api_truncated: bool = False
        self._history_api_cache: list[dict[str, Any]] | None = None
        self._history_api_failed: bool = False
        self._history_api_truncated: bool = False
        self._history_api_capped: bool = False

    def reset_cache(self) -> None:
        """Reset cached posts and notes extraction (reader API and DOM fallback).

        Notes and posts caches are kept separate so a sync of one entity can
        never poison the other's mid-run cache. The legacy and unified posts
        caches are likewise separate, so one source's failure can't poison the
        other's mid-run cache either.
        """
        self._dom_cache = None
        self._api_cache = None
        self._api_failed = False
        self._api_truncated = False
        self._unified_api_cache = None
        self._unified_api_failed = False
        self._unified_api_truncated = False
        self._notes_api_cache = None
        self._notes_api_failed = False
        self._notes_api_truncated = False
        self._history_api_cache = None
        self._history_api_failed = False
        self._history_api_truncated = False
        self._history_api_capped = False

    def is_posts_fetch_truncated(self) -> bool:
        """True if the currently cached saved-posts source only got a partial
        list because a persistent failure (e.g. a 429 that survived every
        retry) cut its pagination short, rather than a clean "no more pages"
        termination. A --force sync must not reconcile (soft-delete) against a
        truncated list: a post absent only because it couldn't be fetched would
        look identical to one genuinely unsaved on Substack.

        Uses getattr() defaults rather than reading the instance attributes
        directly so a test double that overrides __init__ without calling
        super().__init__() (the established pattern in this repo's sync tests)
        safely reports "not truncated" instead of raising AttributeError.
        """
        if getattr(self, "_api_cache", None) is not None:
            return getattr(self, "_api_truncated", False)
        if getattr(self, "_unified_api_cache", None) is not None:
            return getattr(self, "_unified_api_truncated", False)
        return False

    def is_notes_fetch_truncated(self) -> bool:
        """Notes counterpart of is_posts_fetch_truncated(); see its docstring."""
        if getattr(self, "_notes_api_cache", None) is not None:
            return getattr(self, "_notes_api_truncated", False)
        return False

    def is_history_fetch_truncated(self) -> bool:
        """Reading-history counterpart of is_posts_fetch_truncated(). Also true
        when the fetch stopped at its ``max_posts`` cap with pages remaining
        (see is_history_fetch_capped())."""
        if getattr(self, "_history_api_cache", None) is not None:
            return getattr(self, "_history_api_truncated", False)
        return False

    def is_history_fetch_capped(self) -> bool:
        """True if the history fetch stopped at its ``max_posts`` cap while
        Substack still reported more pages, rather than because of a failure."""
        if getattr(self, "_history_api_cache", None) is not None:
            return getattr(self, "_history_api_capped", False)
        return False

    def _ensure_authenticated(self) -> None:
        """Check if storage state exists."""
        if not self.state_path.exists():
            raise AuthRequiredError(
                f"No saved Substack session found at {self.state_path}. "
                "Please run 'substack-saved-mcp login' first to authenticate."
            )

    def fetch_saved_posts_page(
        self, limit: int = 50, offset: int = 0
    ) -> list[dict[str, Any]]:
        """Fetch a page of saved posts from Substack using Playwright request context."""
        return _run_playwright_sync(
            self._fetch_saved_posts_page_impl, limit=limit, offset=offset
        )

    def _fetch_saved_posts_page_impl(
        self, limit: int = 50, offset: int = 0, playwright_instance: Any = None
    ) -> list[dict[str, Any]]:
        self._ensure_authenticated()
        source = get_saved_posts_source()

        # Serve already-fetched pages without starting Playwright: a start/stop
        # cycle that does no work leaks a pending task on Playwright 1.62+, which
        # prints "Task was destroyed but it is pending!" once per page.
        cached = next(
            (
                c
                for c in (self._unified_api_cache, self._api_cache, self._dom_cache)
                if c is not None
            ),
            None,
        )
        if cached is not None:
            return cached[offset : offset + limit]

        def _do_fetch(p):
            api_context_box: dict[str, Any] = {}

            def api_context() -> Any:
                if "ctx" not in api_context_box:
                    api_context_box["ctx"] = p.request.new_context(
                        storage_state=str(self.state_path)
                    )
                return api_context_box["ctx"]

            # Try unified, then legacy, then DOM scraping (PLAN.md § Evidence has
            # why unified goes first). Each source is fetched once, cached, and
            # sliced by offset; SUBSTACK_SAVED_POSTS_SOURCE forces a single one.
            try:
                if (
                    source in ("auto", "unified")
                    and self._unified_api_cache is None
                    and not self._unified_api_failed
                ):
                    self._unified_api_cache = (
                        self._fetch_all_saved_posts_via_unified_api(api_context())
                    )
                    if self._unified_api_cache is None:
                        self._unified_api_failed = True
                        logger.warning(
                            "Unified reader API unavailable; trying next source."
                        )

                if self._unified_api_cache is not None:
                    return self._unified_api_cache[offset : offset + limit]

                if (
                    source in ("auto", "legacy")
                    and self._api_cache is None
                    and not self._api_failed
                ):
                    self._api_cache = self._fetch_all_saved_via_reader_api(
                        api_context()
                    )
                    if self._api_cache is None:
                        self._api_failed = True
                        logger.warning(
                            "Legacy reader inbox API unavailable; falling back to DOM extraction."
                        )

                if self._api_cache is not None:
                    return self._api_cache[offset : offset + limit]

                # Fallback: headless DOM extraction on https://substack.com/saved
                return self._fetch_via_dom(
                    offset=offset, limit=limit, playwright_instance=p
                )
            finally:
                ctx = api_context_box.get("ctx")
                if ctx is not None:
                    try:
                        ctx.dispose()
                    except Exception:
                        pass

        return _with_playwright(playwright_instance, _do_fetch)

    @staticmethod
    def _retry_after_seconds(res: Any, attempt: int, cap: float = 30.0) -> float:
        """Compute how long to wait before retrying a throttled/failed reader-API request.

        Honors the ``Retry-After`` response header when it's an integer number of
        seconds (the form Substack/most APIs send), clamped to ``cap`` so a hostile
        or absurd value can't hang the sync. Falls back to capped exponential
        backoff (0.5s, 1s, 2s, ...) when the header is absent or unparseable.
        """
        headers = getattr(res, "headers", None) or {}
        raw = headers.get("retry-after")
        if raw is not None:
            try:
                return min(float(int(str(raw).strip())), cap)
            except (ValueError, TypeError):
                pass  # Not an integer (possibly an HTTP-date); use backoff instead.
        return min(0.5 * (2**attempt), cap)

    def _reader_api_get(
        self, api_context: Any, url: str, max_retries: int = 5, sleep_func=time.sleep
    ) -> Any:
        """GET a reader-API URL, retrying on 429/5xx with Retry-After-aware backoff.

        Only transient statuses (429 Too Many Requests and 5xx server errors) are
        retried. Auth failures (401/403) and other 4xx are returned unretried so the
        caller's existing handling (raise ``AuthRequiredError`` / fall back) applies.
        """
        res = api_context.get(url)
        attempts = 0
        while (res.status == 429 or 500 <= res.status < 600) and attempts < max_retries:
            delay = self._retry_after_seconds(res, attempts)
            logger.warning(
                f"Reader inbox API returned {res.status}; backing off {delay}s "
                f"before retry {attempts + 1}/{max_retries}."
            )
            sleep_func(delay)
            attempts += 1
            res = api_context.get(url)
        return res

    def _fetch_all_saved_via_reader_api(
        self,
        api_context: Any,
        page_size: int = 20,
        max_posts: int = 2000,
        max_retries: int = 5,
        sleep_func=time.sleep,
    ) -> list[dict[str, Any]] | None:
        """Fetch the full saved list from the reader inbox API via cursor pagination.

        Returns a list of enriched post dicts (each carrying its real ``saved_at``,
        ISO ``post_date``, and an attached ``publication`` object), or ``None`` if the
        endpoint is unavailable so the caller can fall back to DOM extraction. Raises
        ``AuthRequiredError`` when the session is expired. Transient 429/5xx responses
        are retried with ``Retry-After``-aware backoff (see ``_reader_api_get``); a
        429 that survives all retries is treated as "unavailable" (partial list or
        DOM fallback) rather than as silent success.
        """
        from urllib.parse import quote

        self._api_truncated = False
        all_posts: list[dict[str, Any]] = []
        seen_urls = set()
        # "after=X" returns posts saved before X (newest first); a far-future sentinel
        # yields the first (most recently saved) page. Substack always sends this param.
        cursor: str = "2999-01-01T00:00:00.000Z"

        while len(all_posts) < max_posts:
            url = f"https://substack.com/api/v1/reader/posts?inboxType=saved&limit={page_size}&after={quote(cursor)}"

            res = self._reader_api_get(
                api_context, url, max_retries=max_retries, sleep_func=sleep_func
            )
            if res.status in (401, 403) or "sign-in" in res.url:
                raise AuthRequiredError(
                    "Substack session has expired or is invalid. Please run 'substack-saved-mcp login'."
                )
            if not res.ok:
                # Unavailable on the first page → signal fallback; mid-stream →
                # keep what we have, but flag it as a partial/truncated list so
                # the caller never treats it as the complete remote saved set
                # (see is_posts_fetch_truncated()).
                if all_posts:
                    self._api_truncated = True
                return all_posts if all_posts else None

            try:
                data = res.json()
            except Exception as e:
                logger.warning(f"JSON parsing error from reader inbox API: {e}.")
                if all_posts:
                    self._api_truncated = True
                return all_posts if all_posts else None

            posts = data.get("posts") or []
            if not posts:
                break

            _enrich_reader_posts(data)
            before_len = len(all_posts)
            page_min_saved: str | None = None

            for post in posts:
                saved_at = post.get("saved_at")
                if saved_at and (page_min_saved is None or saved_at < page_min_saved):
                    page_min_saved = saved_at

                clean = canonicalize_url(post.get("canonical_url") or "")
                if clean and clean not in seen_urls:
                    seen_urls.add(clean)
                    all_posts.append(post)

            # Stop when the server says there is no more, we made no progress, or the
            # cursor did not advance (guards against an inclusive-boundary infinite loop).
            if (
                not data.get("more")
                or not page_min_saved
                or len(all_posts) == before_len
            ):
                break
            if page_min_saved == cursor:
                break
            cursor = page_min_saved

        return all_posts

    def _fetch_all_saved_posts_via_unified_api(
        self,
        api_context: Any,
        max_posts: int = 2000,
        max_retries: int = 5,
        sleep_func=time.sleep,
    ) -> list[dict[str, Any]] | None:
        """Fetch the full saved-posts list via Substack's unified reader/saved
        endpoint (``GET /api/v1/reader/saved?filter=posts``) — the same endpoint
        notes uses with ``filter=notes``.

        Structurally a sibling of ``_fetch_all_saved_notes_via_api``, not a
        generalization of the legacy ``_fetch_all_saved_via_reader_api``: pagination
        here is driven by an opaque server-issued ``nextCursor`` rather than an
        ``after=<ISO saved_at>`` cursor, and there is no controllable page size.
        Each returned item is the raw ``{"post": {...}, "publication": {...}}``
        shape ``parse_remote_post`` already resolves via ``raw_data.get("post")``.
        Returns ``None`` if the endpoint is unavailable on the first page so the
        caller can fall back to another source.
        """
        from urllib.parse import quote

        self._unified_api_truncated = False
        all_posts: list[dict[str, Any]] = []
        seen_urls: set[str] = set()
        cursor: str | None = None

        while len(all_posts) < max_posts:
            url = "https://substack.com/api/v1/reader/saved?filter=posts"
            if cursor:
                url += f"&cursor={quote(cursor)}"

            res = self._reader_api_get(
                api_context, url, max_retries=max_retries, sleep_func=sleep_func
            )
            if res.status in (401, 403) or "sign-in" in res.url:
                raise AuthRequiredError(
                    "Substack session has expired or is invalid. Please run 'substack-saved-mcp login'."
                )
            if not res.ok:
                # Unavailable on the first page → signal fallback; mid-stream →
                # keep what we have, but flag it as truncated (see
                # is_posts_fetch_truncated()) so a --force sync never mistakes
                # "couldn't fetch the rest" for "the rest was unsaved".
                if all_posts:
                    self._unified_api_truncated = True
                return all_posts if all_posts else None

            try:
                data = res.json()
            except Exception as e:
                logger.warning(f"JSON parsing error from unified saved-posts API: {e}.")
                if all_posts:
                    self._unified_api_truncated = True
                return all_posts if all_posts else None

            items = data.get("items") or []
            if not items:
                break

            before_len = len(all_posts)
            for item in items:
                post_obj = item.get("post") or {}
                clean = canonicalize_url(
                    post_obj.get("canonical_url") or post_obj.get("url") or ""
                )
                if not clean or clean in seen_urls:
                    continue
                seen_urls.add(clean)
                all_posts.append(item)

            next_cursor = data.get("nextCursor")
            if not next_cursor or len(all_posts) == before_len or next_cursor == cursor:
                break
            cursor = next_cursor

        return all_posts

    def probe_api_get(self, url: str) -> Any:
        """Fetch a raw Substack API URL with the saved session; no browser page.

        Verification tool, complementing ``inspect-network`` (which discovers
        unknown endpoints by watching a live browsing session): this queries a
        URL already known, headlessly, for parity comparisons and endpoint
        rediscovery checks (``cli.py``'s ``probe-api`` command).
        """
        return _run_playwright_sync(self._probe_api_get_impl, url=url)

    def _probe_api_get_impl(self, url: str, playwright_instance: Any = None) -> Any:
        self._ensure_authenticated()

        def _do_fetch(p):
            api_context = p.request.new_context(storage_state=str(self.state_path))
            try:
                res = self._reader_api_get(api_context, url)
                if res.status in (401, 403) or "sign-in" in res.url:
                    raise AuthRequiredError(
                        "Substack session has expired or is invalid. Please run 'substack-saved-mcp login'."
                    )
                if not res.ok:
                    raise SubstackClientError(
                        f"Probe request to {url} failed with status {res.status}."
                    )
                try:
                    return res.json()
                except Exception:
                    text = None
                    try:
                        text = res.text()
                    except Exception:
                        pass
                    return {"_status": res.status, "_raw_text": text}
            finally:
                try:
                    api_context.dispose()
                except Exception:
                    pass

        return _with_playwright(playwright_instance, _do_fetch)

    def fetch_history_page(
        self, limit: int = 50, offset: int = 0
    ) -> list[dict[str, Any]]:
        """Fetch a page of the reading history (posts opened, saved or not)."""
        return _run_playwright_sync(
            self._fetch_history_page_impl, limit=limit, offset=offset
        )

    def _fetch_history_page_impl(
        self, limit: int = 50, offset: int = 0, playwright_instance: Any = None
    ) -> list[dict[str, Any]]:
        self._ensure_authenticated()

        if self._history_api_cache is not None:
            return self._history_api_cache[offset : offset + limit]

        def _do_fetch(p):
            if self._history_api_cache is None and not self._history_api_failed:
                api_context = p.request.new_context(storage_state=str(self.state_path))
                try:
                    self._history_api_cache = self._fetch_all_history_via_reader_api(
                        api_context
                    )
                finally:
                    try:
                        api_context.dispose()
                    except Exception:
                        pass
                if self._history_api_cache is None:
                    self._history_api_failed = True

            if self._history_api_cache is not None:
                return self._history_api_cache[offset : offset + limit]

            # No DOM fallback: history rows are only useful with their seen_at,
            # which DOM cards don't expose.
            raise SubstackClientError(
                "Could not fetch reading history from Substack's reader API. Run "
                "'substack-saved-mcp inspect-network --url https://substack.com/inbox' "
                "and open the History tab so the endpoint can be re-diagnosed."
            )

        return _with_playwright(playwright_instance, _do_fetch)

    def _fetch_all_history_via_reader_api(
        self,
        api_context: Any,
        max_posts: int = 2000,
        max_retries: int = 5,
        sleep_func=time.sleep,
    ) -> list[dict[str, Any]] | None:
        """Fetch the reading history (inbox History tab) via
        ``GET /api/v1/reader/posts?inboxType=seen``.

        Same payload shape as the legacy saved list (``posts``/``publications``/
        ``more``), but paginated by resubmitting the server's opaque ``cursor``
        rather than an ``after=`` timestamp. Each post's view time is at
        ``post.inboxItem.seen_at``; items are not strictly ordered by it.
        Returns ``None`` if the first page fails; a partial list (with
        ``_history_api_truncated`` set) if a later page fails.
        """
        from urllib.parse import quote

        self._history_api_truncated = False
        self._history_api_capped = False
        all_posts: list[dict[str, Any]] = []
        seen_urls: set[str] = set()
        cursor: str | None = None

        while len(all_posts) < max_posts:
            url = "https://substack.com/api/v1/reader/posts?inboxType=seen&limit=20"
            if cursor:
                url += f"&cursor={quote(cursor)}"

            res = self._reader_api_get(
                api_context, url, max_retries=max_retries, sleep_func=sleep_func
            )
            if res.status in (401, 403) or "sign-in" in res.url:
                raise AuthRequiredError(
                    "Substack session has expired or is invalid. Please run 'substack-saved-mcp login'."
                )
            if not res.ok:
                if all_posts:
                    self._history_api_truncated = True
                return all_posts if all_posts else None

            try:
                data = res.json()
            except Exception as e:
                logger.warning(f"JSON parsing error from reading-history API: {e}.")
                if all_posts:
                    self._history_api_truncated = True
                return all_posts if all_posts else None

            posts = data.get("posts") or []
            if not posts:
                break

            _enrich_reader_posts(data)
            before_len = len(all_posts)
            for post in posts:
                clean = canonicalize_url(post.get("canonical_url") or "")
                if clean and clean not in seen_urls:
                    seen_urls.add(clean)
                    all_posts.append(post)

            next_cursor = data.get("cursor")
            if (
                not data.get("more")
                or not next_cursor
                or next_cursor == cursor
                or len(all_posts) == before_len
            ):
                break
            cursor = next_cursor
        else:
            # Loop ended on the max_posts cap while Substack still had pages:
            # older history wasn't fetched, so report it rather than stay silent.
            self._history_api_truncated = True
            self._history_api_capped = True

        return all_posts

    def fetch_saved_notes_page(
        self, limit: int = 50, offset: int = 0
    ) -> list[dict[str, Any]]:
        """Fetch a page of saved notes from Substack using Playwright's API request context."""
        return _run_playwright_sync(
            self._fetch_saved_notes_page_impl, limit=limit, offset=offset
        )

    def _fetch_saved_notes_page_impl(
        self, limit: int = 50, offset: int = 0, playwright_instance: Any = None
    ) -> list[dict[str, Any]]:
        self._ensure_authenticated()

        # Same as posts: don't start Playwright just to slice a cached list.
        if self._notes_api_cache is not None:
            return self._notes_api_cache[offset : offset + limit]

        def _do_fetch(p):
            if self._notes_api_cache is None and not self._notes_api_failed:
                api_context = p.request.new_context(storage_state=str(self.state_path))
                try:
                    self._notes_api_cache = self._fetch_all_saved_notes_via_api(
                        api_context
                    )
                finally:
                    try:
                        api_context.dispose()
                    except Exception:
                        pass
                if self._notes_api_cache is None:
                    self._notes_api_failed = True

            if self._notes_api_cache is not None:
                return self._notes_api_cache[offset : offset + limit]

            # Unlike posts, notes have no DOM fallback: the notes card markup is
            # entirely uncaptured, and (since the note id is its identity) a DOM
            # scrape could never reconcile. A loud failure beats silent junk rows.
            raise SubstackClientError(
                "Could not fetch saved notes from Substack's reader API. Run "
                "'substack-saved-mcp inspect-network' while browsing "
                "https://substack.com/saved with the Notes tab open so the "
                "endpoint can be re-diagnosed."
            )

        return _with_playwright(playwright_instance, _do_fetch)

    def _fetch_all_saved_notes_via_api(
        self,
        api_context: Any,
        max_notes: int = 2000,
        max_retries: int = 5,
        sleep_func=time.sleep,
    ) -> list[dict[str, Any]] | None:
        """Fetch the full saved-notes list via Substack's unified reader/saved endpoint.

        Confirmed live: ``GET /api/v1/reader/saved?filter=notes`` returns
        ``{"items": [...], "nextCursor": <opaque server-issued token> | null}``.
        Unlike the posts reader API there is no controllable page size and no
        explicit bookmark timestamp per item — pagination is driven purely by
        re-submitting the server's own ``nextCursor`` value (an opaque base64
        JSON blob), not by an ``after=<ISO timestamp>`` cursor as posts uses,
        so this is a standalone paginator rather than a shared abstraction with
        ``_fetch_all_saved_via_reader_api``. Returns ``None`` if the endpoint is
        unavailable on the first page so the caller can raise a clear error.
        """
        from urllib.parse import quote

        self._notes_api_truncated = False
        all_notes: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        cursor: str | None = None

        while len(all_notes) < max_notes:
            url = "https://substack.com/api/v1/reader/saved?filter=notes"
            if cursor:
                url += f"&cursor={quote(cursor)}"

            res = self._reader_api_get(
                api_context, url, max_retries=max_retries, sleep_func=sleep_func
            )
            if res.status in (401, 403) or "sign-in" in res.url:
                raise AuthRequiredError(
                    "Substack session has expired or is invalid. Please run 'substack-saved-mcp login'."
                )
            if not res.ok:
                # Unavailable on the first page → signal fallback (raise, per
                # the no-DOM-fallback rule); mid-stream → keep what we have,
                # but flag it as truncated (see is_notes_fetch_truncated()) so
                # a --force sync never mistakes "couldn't fetch the rest" for
                # "the rest was unsaved".
                if all_notes:
                    self._notes_api_truncated = True
                return all_notes if all_notes else None

            try:
                data = res.json()
            except Exception as e:
                logger.warning(f"JSON parsing error from saved-notes API: {e}.")
                if all_notes:
                    self._notes_api_truncated = True
                return all_notes if all_notes else None

            items = data.get("items") or []
            if not items:
                break

            before_len = len(all_notes)
            for item in items:
                note_id = (item.get("comment") or {}).get("id")
                if note_id is None or str(note_id) in seen_ids:
                    continue
                seen_ids.add(str(note_id))
                all_notes.append(item)

            next_cursor = data.get("nextCursor")
            if not next_cursor or len(all_notes) == before_len or next_cursor == cursor:
                break
            cursor = next_cursor

        return all_notes

    def _fetch_via_dom(
        self, offset: int = 0, limit: int = 20, playwright_instance: Any = None
    ) -> list[dict[str, Any]]:
        """Fallback method: Render https://substack.com/saved in headless browser and extract post cards."""
        if playwright_instance is not None:
            return self._fetch_via_dom_impl(
                offset=offset, limit=limit, playwright_instance=playwright_instance
            )
        return _run_playwright_sync(
            self._fetch_via_dom_impl,
            offset=offset,
            limit=limit,
            playwright_instance=playwright_instance,
        )

    def _fetch_via_dom_impl(
        self, offset: int = 0, limit: int = 20, playwright_instance: Any = None
    ) -> list[dict[str, Any]]:
        self._ensure_authenticated()

        def _do_fetch(p):
            browser = p.chromium.launch(headless=True)
            context = browser.new_context(storage_state=str(self.state_path))
            page = context.new_page()

            page.goto(
                "https://substack.com/saved",
                wait_until="domcontentloaded",
                timeout=15000,
            )

            if "sign-in" in page.url or page.locator("text=Sign in").count() > 0:
                browser.close()
                raise AuthRequiredError(
                    "Substack session has expired or is invalid. Please run 'substack-saved-mcp login'."
                )

            # Extract post elements from DOM with infinite scrolling
            seen_urls = set()
            results: list[dict[str, Any]] = []
            target_count = max(offset + limit, 1000)
            max_stale_scrolls = 6
            stale_scrolls = 0

            while len(results) < target_count and stale_scrolls < max_stale_scrolls:
                prev_count = len(results)
                cards = page.locator("div.reader2-post-container").all()

                for card in cards:
                    try:
                        link = card.locator("a[href*='/p/']").first
                        if link.count() == 0:
                            continue
                        href = link.get_attribute("href")
                        if not href or "/p/" not in href:
                            continue

                        clean = canonicalize_url(href)
                        if clean in seen_urls:
                            continue
                        seen_urls.add(clean)

                        parsed = urlparse(clean)

                        def _card_text(card: Any, selector: str) -> str | None:
                            loc = card.locator(selector).first
                            if loc.count() > 0:
                                text = loc.inner_text().strip()
                                return text or None
                            return None

                        title = _card_text(card, ".reader2-post-title")
                        pub_name = _card_text(card, ".pub-name")
                        excerpt = _card_text(card, ".reader2-paragraph")
                        # Localized relative display string (e.g. "1 de jul.", "3h");
                        # Substack does not expose a machine-readable ISO date here.
                        published_display = _card_text(card, ".inbox-item-timestamp")

                        # ".reader2-item-meta" reads like "Author∙8 min read"; take the author part.
                        meta_text = _card_text(card, ".reader2-item-meta")
                        author = meta_text.split("∙")[0].strip() if meta_text else None

                        fallback_pub = parsed.netloc.split(".")[0].capitalize()

                        results.append(
                            {
                                "_dom": True,
                                "canonical_url": clean,
                                "title": title or pub_name or fallback_pub,
                                "publication_name": pub_name or fallback_pub,
                                "publication_url": f"{parsed.scheme}://{parsed.netloc}",
                                "author_name": author,
                                "excerpt": excerpt,
                                "saved_at": None,
                                "published_at": published_display,
                            }
                        )
                    except Exception:
                        continue

                if len(results) >= target_count:
                    break

                if len(results) == prev_count:
                    stale_scrolls += 1
                else:
                    stale_scrolls = 0

                # Scroll down and attempt clicking any load/more buttons
                try:
                    more_btn = page.locator(
                        "button:has-text('Load more'), button:has-text('Show more'), button:has-text('More')"
                    ).first
                    if more_btn.count() > 0 and more_btn.is_visible():
                        more_btn.click(timeout=1000)
                except Exception:
                    pass

                page.evaluate("window.scrollBy(0, -100)")
                page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                page.wait_for_timeout(1500)

            browser.close()
            return results

        if self._dom_cache is None:
            self._dom_cache = _with_playwright(playwright_instance, _do_fetch)

        return self._dom_cache[offset : offset + limit]

    def _click_bookmark_toggle(self, page: Any) -> str:
        """Click the save/bookmark toggle button on a post page and report confidence.

        Substack's bookmark button markup isn't officially documented (unlike the
        saved-list card markup captured from a real page for DOM extraction), so
        this can only detect whether *something* about the button's rendered
        state changed after the click — not that the intended direction (save
        vs. unsave) is what actually happened.

        Returns "confirmed" (button found, clicked, and its aria-label/aria-pressed/
        class fingerprint changed), "unconfirmed" (found and clicked but no change
        was detectable), "not_found" (no matching button on the page), or
        "click_failed" (found but the click itself raised).
        """
        btn = page.locator(
            "button[aria-label*='bookmark' i], button[aria-label*='save' i]"
        ).first
        if btn.count() == 0:
            return "not_found"

        def _fingerprint():
            try:
                return (
                    btn.get_attribute("aria-label"),
                    btn.get_attribute("aria-pressed"),
                    btn.get_attribute("class"),
                )
            except Exception:
                return None

        before = _fingerprint()
        try:
            btn.click(timeout=3000)
        except Exception:
            return "click_failed"

        try:
            page.wait_for_timeout(300)
        except Exception:
            pass

        after = _fingerprint()
        if before is not None and after is not None and before != after:
            return "confirmed"
        return "unconfirmed"

    def save_post(self, url: str) -> tuple[SavedPost, str]:
        """Bookmark a post on Substack remotely and return (extracted metadata, confirmation status).

        Extracts the post's numeric ID and rich metadata from ``window._preloads``
        (server-rendered into every post page) and, when found, calls the real
        endpoint captured via `inspect-network` (``POST
        https://substack.com/api/v1/posts/saved`` with body ``{"post_id": ...}``)
        directly. Falls back to the best-effort DOM click (see
        ``_click_bookmark_toggle``) if the ID can't be extracted or that call
        doesn't confirm; confirmation is "confirmed", "unconfirmed", "not_found",
        or "click_failed".
        """
        return _run_playwright_sync(self._save_post_impl, url=url)

    def _save_post_impl(
        self, url: str, playwright_instance: Any = None
    ) -> tuple[SavedPost, str]:
        self._ensure_authenticated()
        clean_url = canonicalize_url(url)
        _require_https(clean_url)

        def _do_save(p):
            browser = p.chromium.launch(headless=True)
            context = browser.new_context(storage_state=str(self.state_path))
            page = context.new_page()

            page.goto(clean_url, wait_until="domcontentloaded")

            if "sign-in" in page.url:
                browser.close()
                raise AuthRequiredError(
                    "Session expired during save. Please run 'substack-saved-mcp login'."
                )

            preloads = None
            try:
                preloads = page.evaluate("() => window._preloads")
            except Exception:
                pass

            post_obj = (preloads or {}).get("post") or {}
            pub_obj = (preloads or {}).get("pub") or {}
            post_id = post_obj.get("id")

            parsed = urlparse(clean_url)
            title = (
                post_obj.get("title")
                or page.title().split("|")[0].strip()
                or "Substack Post"
            )
            pub_name = pub_obj.get("name") or parsed.netloc.split(".")[0].capitalize()
            excerpt = post_obj.get("description") or post_obj.get("subtitle")
            published_at = post_obj.get("post_date")
            audience = post_obj.get("audience")

            # Direct API call, keyed by the real numeric post_id, first. The DOM
            # click is only a fallback: it toggles, so clicking an already-saved
            # post's button would unsave it.
            api_confirmed = False
            if post_id is not None:
                try:
                    api_context = p.request.new_context(
                        storage_state=str(self.state_path)
                    )
                    api_response = api_context.post(
                        "https://substack.com/api/v1/posts/saved",
                        data={"post_id": post_id},
                    )
                    api_confirmed = bool(getattr(api_response, "ok", False))
                except Exception:
                    pass

            confirmation = (
                "confirmed" if api_confirmed else self._click_bookmark_toggle(page)
            )

            # Save updated storage state
            context.storage_state(path=str(self.state_path))
            browser.close()

            saved_post = SavedPost(
                substack_post_id=str(post_id) if post_id is not None else None,
                url=clean_url,
                title=title,
                publication_name=pub_name,
                publication_url=f"{parsed.scheme}://{parsed.netloc}",
                excerpt=excerpt,
                published_at=published_at,
                audience=audience,
                is_paywalled=1 if audience == "only_paid" else 0,
                is_saved=1,
            )
            return saved_post, confirmation

        return _with_playwright(playwright_instance, _do_save)

    def fetch_post_content(self, url: str) -> dict[str, Any]:
        """Fetch a post's full body HTML by visiting its page.

        Reads ``window._preloads.post.body_html`` (the same server-rendered
        blob already relied on by ``save_post`` for title/audience/description),
        which is Substack's field name for full post content — ``parse_remote_post``
        already expects a ``body_html`` key from the API for this reason. Returns a
        dict with ``body_html`` (``None`` if not found on the page, e.g. the embed
        format changed or the post is paywalled beyond this account's access) plus
        the post's ``title`` and ``audience`` as read from the same blob.
        """
        return _run_playwright_sync(self._fetch_post_content_impl, url=url)

    def _fetch_post_content_impl(
        self, url: str, playwright_instance: Any = None
    ) -> dict[str, Any]:
        self._ensure_authenticated()
        clean_url = canonicalize_url(url)
        _require_https(clean_url)

        def _do_fetch(p):
            browser = p.chromium.launch(headless=True)
            context = browser.new_context(storage_state=str(self.state_path))
            page = context.new_page()

            page.goto(clean_url, wait_until="domcontentloaded")

            if "sign-in" in page.url:
                browser.close()
                raise AuthRequiredError(
                    "Session expired while fetching content. Please run 'substack-saved-mcp login'."
                )

            preloads = None
            try:
                preloads = page.evaluate("() => window._preloads")
            except Exception:
                pass

            browser.close()

            post_obj = (preloads or {}).get("post") or {}
            return {
                "body_html": post_obj.get("body_html"),
                "title": post_obj.get("title"),
                "audience": post_obj.get("audience"),
            }

        return _with_playwright(playwright_instance, _do_fetch)

    def unsave_post(self, url: str, post_id: int | None = None) -> str:
        """Unbookmark a post on Substack remotely; returns a confirmation status.

        When ``post_id`` (Substack's numeric post ID, i.e. ``SavedPost.substack_post_id``)
        is known — normally the case for any post that has been through a `sync` —
        this calls the real endpoint captured via `inspect-network`
        (``DELETE https://substack.com/api/v1/posts/saved`` with body
        ``{"post_id": ...}``) directly, without touching the DOM, and returns
        "confirmed" on an ok response. If that's unavailable or fails, or
        ``post_id`` is unknown, this falls back to the previous best-effort DOM
        click — see ``_click_bookmark_toggle`` for the meaning of its statuses.
        """
        return _run_playwright_sync(self._unsave_post_impl, url=url, post_id=post_id)

    def _unsave_post_impl(
        self, url: str, post_id: int | None = None, playwright_instance: Any = None
    ) -> str:
        self._ensure_authenticated()
        clean_url = canonicalize_url(url)
        _require_https(clean_url)

        def _do_unsave(p):
            if post_id is not None:
                try:
                    api_context = p.request.new_context(
                        storage_state=str(self.state_path)
                    )
                    response = api_context.delete(
                        "https://substack.com/api/v1/posts/saved",
                        data={"post_id": post_id},
                    )
                    if getattr(response, "ok", False):
                        return "confirmed"
                except Exception:
                    pass
                # Falls through to the DOM click below if the direct API call didn't confirm.

            browser = p.chromium.launch(headless=True)
            context = browser.new_context(storage_state=str(self.state_path))
            page = context.new_page()

            page.goto(clean_url, wait_until="domcontentloaded")

            if "sign-in" in page.url:
                browser.close()
                raise AuthRequiredError(
                    "Session expired during unsave. Please run 'substack-saved-mcp login'."
                )

            toggle_status = self._click_bookmark_toggle(page)

            # Save updated state
            context.storage_state(path=str(self.state_path))
            browser.close()
            return toggle_status

        return _with_playwright(playwright_instance, _do_unsave)

    def save_note(self, url: str) -> tuple[SavedNote, str]:
        """Save/bookmark a Substack note by URL.

        Unlike posts, a note's numeric id is parseable straight out of its
        permalink (``.../note/c-<id>``), and both the bookmark and read
        endpoints are plain authenticated API calls — no browser page
        navigation or ``window._preloads`` needed at all.
        """
        return _run_playwright_sync(self._save_note_impl, url=url)

    def _save_note_impl(
        self, url: str, playwright_instance: Any = None
    ) -> tuple[SavedNote, str]:
        self._ensure_authenticated()
        clean_url = canonicalize_url(url)
        note_id = _extract_note_id(clean_url)
        if not note_id:
            raise SubstackClientError(
                f"Could not extract a note id from '{url}'. Expected a permalink "
                "shaped like https://substack.com/@handle/note/c-<id>."
            )

        def _do_save(p):
            api_context = p.request.new_context(storage_state=str(self.state_path))
            response = api_context.post(
                f"https://substack.com/api/v1/note/c-{note_id}/save"
            )
            confirmation = (
                "confirmed" if getattr(response, "ok", False) else "unconfirmed"
            )

            comment: dict[str, Any] = {}
            try:
                content_res = api_context.get(
                    f"https://substack.com/api/v1/reader/comment/{note_id}"
                )
                if getattr(content_res, "ok", False):
                    comment = (content_res.json().get("item") or {}).get(
                        "comment"
                    ) or {}
            except Exception:
                pass

            body_json = comment.get("body_json")
            body_text, body_format = note_body_to_text(
                body_json or comment.get("body") or ""
            )
            note = SavedNote(
                substack_note_id=note_id,
                url=clean_url,
                body_text=body_text,
                body_raw=json.dumps(body_json) if body_json else comment.get("body"),
                body_format=body_format,
                author_name=comment.get("name"),
                author_handle=comment.get("handle"),
                author_id=(
                    str(comment.get("user_id")) if comment.get("user_id") else None
                ),
                posted_at=comment.get("date"),
                is_saved=1,
            )
            return note, confirmation

        return _with_playwright(playwright_instance, _do_save)

    def unsave_note(self, url: str, note_id: str | None = None) -> str:
        """Unsave/unbookmark a Substack note; returns a confirmation status.

        Notes are API-only, with no DOM-click fallback: the note-page button
        selector Substack uses is uncaptured, and `_click_bookmark_toggle`
        targets a *post* page's markup — pointing it at a note page would be
        exactly the kind of unverified guesswork this codebase avoids (see
        CLAUDE.md on save_post/unsave_post's original discovery process).
        """
        return _run_playwright_sync(self._unsave_note_impl, url=url, note_id=note_id)

    def _unsave_note_impl(
        self,
        url: str,
        note_id: str | None = None,
        playwright_instance: Any = None,
    ) -> str:
        self._ensure_authenticated()
        resolved_id = note_id or _extract_note_id(url)
        if not resolved_id:
            return "not_found"

        def _do_unsave(p):
            try:
                api_context = p.request.new_context(storage_state=str(self.state_path))
                response = api_context.delete(
                    f"https://substack.com/api/v1/note/c-{resolved_id}/save"
                )
                if getattr(response, "ok", False):
                    return "confirmed"
            except Exception:
                pass
            return "unconfirmed"

        return _with_playwright(playwright_instance, _do_unsave)

    def fetch_note_content(self, url: str) -> dict[str, Any]:
        """Fetch a saved note's full content directly, without a browser page.

        Uses the same ``GET /api/v1/reader/comment/{id}`` endpoint the notes
        list relies on for enrichment — there is no need for a note-page
        navigation or ``window._preloads`` lookup as posts require.
        """
        return _run_playwright_sync(self._fetch_note_content_impl, url=url)

    def _fetch_note_content_impl(
        self, url: str, playwright_instance: Any = None
    ) -> dict[str, Any]:
        self._ensure_authenticated()
        note_id = _extract_note_id(url)
        if not note_id:
            raise SubstackClientError(
                f"Could not extract a note id from '{url}'. Expected a permalink "
                "shaped like https://substack.com/@handle/note/c-<id>."
            )

        def _do_fetch(p):
            api_context = p.request.new_context(storage_state=str(self.state_path))
            response = api_context.get(
                f"https://substack.com/api/v1/reader/comment/{note_id}"
            )
            if response.status in (401, 403) or "sign-in" in response.url:
                raise AuthRequiredError(
                    "Substack session has expired or is invalid. Please run 'substack-saved-mcp login'."
                )
            if not getattr(response, "ok", False):
                return {
                    "body_raw": None,
                    "body_format": None,
                    "body_text": None,
                    "author_name": None,
                    "posted_at": None,
                }

            comment = (response.json().get("item") or {}).get("comment") or {}
            body_json = comment.get("body_json")
            body_text, body_format = note_body_to_text(
                body_json or comment.get("body") or ""
            )
            return {
                "body_raw": json.dumps(body_json) if body_json else comment.get("body"),
                "body_format": body_format,
                "body_text": body_text,
                "author_name": comment.get("name"),
                "posted_at": comment.get("date"),
            }

        return _with_playwright(playwright_instance, _do_fetch)
