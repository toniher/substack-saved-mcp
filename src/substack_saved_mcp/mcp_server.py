"""FastMCP server exposing tools and resources for searching, retrieving, saving, and unsaving Substack posts."""

import json
from typing import Any

from fastmcp import FastMCP

from substack_saved_mcp.database import (
    get_note,
    get_post,
    get_status,
    list_notes,
    list_posts,
    search_notes,
    search_posts,
    soft_delete_note,
    soft_delete_post,
    upsert_note,
    upsert_post,
)
from substack_saved_mcp.database import (
    list_audiences as db_list_audiences,
)
from substack_saved_mcp.database import (
    list_publications as db_list_publications,
)
from substack_saved_mcp.models import (
    AudienceSummary,
    NoteSummary,
    PostSummary,
    PublicationSummary,
    SavedNote,
    SavedPost,
    SavedPostsStatus,
    SyncRun,
)
from substack_saved_mcp.substack_client import (
    AuthRequiredError,
    SubstackSavedPostsClient,
)
from substack_saved_mcp.sync import (
    ContentUnavailableError,
    load_note_content,
    load_post_content,
)
from substack_saved_mcp.sync import sync_reading_history as run_sync_history
from substack_saved_mcp.sync import sync_saved_notes as run_sync_notes
from substack_saved_mcp.sync import sync_saved_posts as run_sync

# Initialize FastMCP Server
mcp = FastMCP("Substack Saved Posts")


@mcp.tool()
def search_saved_posts(
    query: str,
    publication: str | None = None,
    audience: str | None = None,
    published_after: str | None = None,
    published_before: str | None = None,
    saved_after: str | None = None,
    saved_before: str | None = None,
    read_state: str | None = None,
    limit: int = 20,
    history: bool = False,
) -> list[PostSummary]:
    """Perform full-text FTS5 search across cached saved posts.

    history=True searches the reading history instead: posts viewed on Substack
    (seen_at set), saved or not (is_saved tells which).

    Searches title, excerpt, publication name, author, and content text (content
    is only present for posts fetched via get_post_content). query uses SQLite
    FTS5 syntax; a malformed query falls back to a substring match. Date filters
    take ISO 8601 strings (e.g. "2026-01-31").
    Allows filtering by publication name, audience tier (see list_audiences for
    cached values, e.g. "everyone", "only_paid"), original post date
    (published_at), saved date (saved_at), and read_state ('unread',
    'in_progress', 'finished', 'unfinished' (unread + in_progress), or
    'started' — a post is 'finished' once its
    high-water reading progress crosses a threshold, default 0.95).
    """
    return search_posts(
        query=query,
        publication=publication,
        audience=audience,
        published_after=published_after,
        published_before=published_before,
        saved_after=saved_after,
        saved_before=saved_before,
        read_state=read_state,
        limit=limit,
        is_saved_only=not history,
        seen_only=history,
    )


@mcp.tool()
def list_saved_posts(
    limit: int = 20,
    offset: int = 0,
    publication: str | None = None,
    audience: str | None = None,
    read_state: str | None = None,
    sort_by: str | None = None,
    history: bool = False,
) -> list[PostSummary]:
    """List cached saved posts with pagination and optional publication/audience filters.

    history=True lists the reading history instead: posts viewed on Substack
    (seen_at set), saved or not (is_saved tells which), newest view first.
    sort_by can be 'saved_at' (default), 'published_at', 'read_progress',
    'minutes_remaining', or 'seen_at' (default with history=True).
    audience filters by tier (see list_audiences for cached values, e.g. "everyone", "only_paid").
    read_state filters by reading progress: 'unread', 'in_progress', 'finished',
    'unfinished' (unread + in_progress), or 'started' — a post is 'finished' once its high-water reading progress
    crosses a threshold, default 0.95.
    """
    return list_posts(
        limit=limit,
        offset=offset,
        publication=publication,
        audience=audience,
        read_state=read_state,
        sort_by=sort_by or ("seen_at" if history else "saved_at"),
        is_saved_only=not history,
        seen_only=history,
    )


@mcp.tool()
def get_saved_post(url_or_id: str) -> SavedPost | None:
    """Retrieve full cached post details, timestamps (published_at and saved_at), and content by URL or local ID.

    An all-digit value is always treated as the local ID, so a numeric Substack
    post ID will not match; pass the post URL instead.
    content_text is empty until get_post_content has fetched the post.
    """
    return get_post(url_or_id)


@mcp.tool()
def save_post(url: str) -> dict[str, Any]:
    """Bookmark a Substack post remotely on Substack and save it to the local cache.

    Requires an active authenticated Substack session (run 'substack-saved-mcp login' if expired).
    Confirmation comes from Substack's save API (keyed by the post's numeric ID,
    read from the page) or, failing that, from a best-effort bookmark-button
    click whose rendered state is checked. remote_confirmed=False means the post is
    still cached locally, but the tool could not verify the bookmark was
    actually created on Substack's side — a subsequent 'sync --force' will
    correct the local cache if the remote save didn't actually happen.
    """
    client = SubstackSavedPostsClient()
    saved_model, confirmation = client.save_post(url)
    updated_db_post = upsert_post(saved_model)
    result: dict[str, Any] = {
        "success": True,
        "post": updated_db_post,
        "remote_confirmed": confirmation == "confirmed",
    }
    if confirmation != "confirmed":
        result["warning"] = (
            f"Could not confirm the bookmark toggle on Substack's page (status: {confirmation})."
        )
    return result


@mcp.tool()
def unsave_post(url_or_id: str) -> dict[str, Any]:
    """Unbookmark a Substack post remotely and soft-delete it in local cache.

    Soft-deletion preserves post history while removing it from active search/list outputs.
    When the post's Substack ID is known (normally true after a sync), this calls
    Substack's real unsave endpoint directly and is reliably confirmed; otherwise
    it falls back to a best-effort DOM click (see save_post). remote_confirmed=False
    means the post was still soft-deleted locally, but the tool could not
    verify the unbookmark on Substack's side.
    """
    post = get_post(url_or_id)
    if not post:
        return {
            "success": False,
            "message": f"Post '{url_or_id}' not found in local cache.",
        }

    client = SubstackSavedPostsClient()
    confirmation = "click_failed"
    try:
        post_id = int(post.substack_post_id) if post.substack_post_id else None
        confirmation = client.unsave_post(post.url, post_id=post_id)
    except AuthRequiredError as e:
        return {"success": False, "message": str(e)}
    except Exception:
        confirmation = (
            "click_failed"  # Continue soft deletion locally even if remote unsave fails
        )

    updated_post = soft_delete_post(post.url)
    message = f"Successfully unsaved post '{post.title}' locally."
    if confirmation != "confirmed":
        message += f" Warning: could not confirm the removal on Substack's page (status: {confirmation})."
    return {
        "success": True,
        "message": message,
        "post": updated_post,
        "remote_confirmed": confirmation == "confirmed",
    }


@mcp.tool()
def get_post_content(url_or_id: str, force_refetch: bool = False) -> dict[str, Any]:
    """Fetch a saved post's full content, cleaned and formatted for LLM consumption.

    Returns the cached content_text if a previous fetch already stored it, unless
    force_refetch is set. Otherwise fetches the post via Substack's direct JSON
    API (GET /api/v1/posts/by-id/{id} or /api/v1/posts/{slug}, falling back to
    headless page load reading window._preloads / script#preloads-json), converts
    body_html to plain text (headings, list items, and links kept readable), and
    caches the result. Requires an active authenticated Substack session. If the
    content can't be retrieved (e.g. Substack changed its format, or the post is
    paywalled beyond this account's access), returns success=False with a message
    suggesting the caller run 'substack-saved-mcp inspect-network' while opening
    the post so the real content source can be captured.
    """
    post = get_post(url_or_id)
    if not post:
        return {
            "success": False,
            "message": f"Post '{url_or_id}' not found in local cache.",
        }
    try:
        post, content, cached = load_post_content(
            post, SubstackSavedPostsClient, force_refetch=force_refetch
        )
    except AuthRequiredError as e:
        return {"success": False, "message": str(e)}
    except ContentUnavailableError as e:
        return {"success": False, "post": post, "message": str(e)}
    return {"success": True, "post": post, "content": content, "cached": cached}


@mcp.tool()
def list_publications() -> list[PublicationSummary]:
    """List all publications in local cache with post counts."""
    return db_list_publications()


@mcp.tool()
def list_audiences() -> list[AudienceSummary]:
    """List distinct audience tiers present in local cache with post counts.

    Discovers actual values in use (e.g. "everyone", "only_paid") rather than a
    hardcoded enum, since Substack's audience values aren't officially documented
    and may vary or grow over time.
    """
    return db_list_audiences()


@mcp.tool()
def saved_posts_status() -> SavedPostsStatus:
    """Return cache statistics, database path, and last sync run status."""
    return get_status()


@mcp.tool()
def sync_saved_posts(force: bool = False) -> SyncRun:
    """Trigger incremental or full resync of saved posts from Substack account into local SQLite cache.

    Incremental (default) stops early once it reaches already-cached posts, so
    older posts' reading progress isn't refreshed. force=True fetches the whole
    list, refreshes every post, and soft-deletes local posts no longer saved on
    Substack. Returns a SyncRun whose status is 'success', 'partial' (the fetch
    was truncated, e.g. by rate limiting, and reconciliation was skipped),
    'auth_required' (run 'substack-saved-mcp login'), or 'failed'. Requires an
    active authenticated Substack session and can take minutes on large accounts.
    """
    return run_sync(force=force)


@mcp.tool()
def sync_reading_history(force: bool = False) -> SyncRun:
    """Sync the reading history (posts viewed on Substack, saved or not) into the local cache.

    Fills seen_at and reading progress; never changes a cached post's saved
    state. Unsaved viewed posts are stored with is_saved=0 and only show up via
    history=True on list_saved_posts/search_saved_posts. force=True walks the
    whole history instead of stopping at already-cached views. Status is
    'success', 'partial', 'auth_required', or 'failed'.
    """
    return run_sync_history(force=force)


@mcp.tool()
def search_saved_notes(
    query: str,
    author: str | None = None,
    posted_after: str | None = None,
    posted_before: str | None = None,
    saved_after: str | None = None,
    saved_before: str | None = None,
    limit: int = 20,
) -> list[NoteSummary]:
    """Perform full-text FTS5 search across cached saved notes.

    Searches body text, author name/handle, and (for restacks) the attached
    post's title. query uses SQLite FTS5 syntax. Allows filtering by author
    (name or handle) and original note date (posted_after/posted_before, ISO
    8601 strings). Substack exposes no bookmark time for notes, so saved_at is
    always None and saved_after/saved_before match nothing.
    """
    return search_notes(
        query=query,
        author=author,
        posted_after=posted_after,
        posted_before=posted_before,
        saved_after=saved_after,
        saved_before=saved_before,
        limit=limit,
    )


@mcp.tool()
def list_saved_notes(
    limit: int = 20,
    offset: int = 0,
    author: str | None = None,
    restacks_only: bool = False,
    sort_by: str = "saved_at",
) -> list[NoteSummary]:
    """List cached saved notes with pagination and optional author/restack filters.

    sort_by can be 'posted_at' (when the note was posted) or 'saved_at' (always
    None for notes, so it gives no meaningful order). restacks_only limits
    results to notes that restack a post.
    """
    return list_notes(
        limit=limit,
        offset=offset,
        author=author,
        is_restack=True if restacks_only else None,
        sort_by=sort_by,
        is_saved_only=True,
    )


@mcp.tool()
def get_saved_note(url_or_id: str) -> SavedNote | None:
    """Retrieve full cached note details (author, body, engagement counts) by URL or local ID."""
    return get_note(url_or_id)


@mcp.tool()
def save_note(url: str) -> dict[str, Any]:
    """Bookmark a Substack note remotely on Substack and save it to the local cache.

    Requires an active authenticated Substack session (run 'substack-saved-mcp
    login' if expired). remote_confirmed=False means the note is still cached
    locally, but the tool could not verify the bookmark was actually created on
    Substack's side — a subsequent 'sync --force' will correct the local cache
    if the remote save didn't actually happen.
    """
    client = SubstackSavedPostsClient()
    saved_model, confirmation = client.save_note(url)
    updated_db_note = upsert_note(saved_model)
    result: dict[str, Any] = {
        "success": True,
        "note": updated_db_note,
        "remote_confirmed": confirmation == "confirmed",
    }
    if confirmation != "confirmed":
        result["warning"] = (
            f"Could not confirm the save with Substack (status: {confirmation})."
        )
    return result


@mcp.tool()
def unsave_note(url_or_id: str) -> dict[str, Any]:
    """Unbookmark a Substack note remotely and soft-delete it in local cache.

    Soft-deletion preserves note history while removing it from active
    search/list outputs. remote_confirmed=False means the note was still
    soft-deleted locally, but the tool could not verify the unbookmark on
    Substack's side.
    """
    note = get_note(url_or_id)
    if not note:
        return {
            "success": False,
            "message": f"Note '{url_or_id}' not found in local cache.",
        }

    client = SubstackSavedPostsClient()
    confirmation = "unconfirmed"
    try:
        confirmation = client.unsave_note(note.url or "", note_id=note.substack_note_id)
    except AuthRequiredError as e:
        return {"success": False, "message": str(e)}
    except Exception:
        confirmation = "unconfirmed"

    updated_note = soft_delete_note(note.id) if note.id is not None else None
    message = f"Successfully unsaved note by @{note.author_handle} locally."
    if confirmation != "confirmed":
        message += f" Warning: could not confirm the removal with Substack (status: {confirmation})."
    return {
        "success": True,
        "message": message,
        "note": updated_note,
        "remote_confirmed": confirmation == "confirmed",
    }


@mcp.tool()
def get_note_content(url_or_id: str, force_refetch: bool = False) -> dict[str, Any]:
    """Fetch a saved note's full content, cleaned and formatted for LLM consumption.

    Returns the cached body_text if a previous fetch already stored it, unless
    force_refetch is set. Otherwise fetches the note directly via Substack's
    reader API (no browser page needed) and caches the result. Requires an
    active authenticated Substack session.
    """
    note = get_note(url_or_id)
    if not note:
        return {
            "success": False,
            "message": f"Note '{url_or_id}' not found in local cache.",
        }
    try:
        note, content, cached = load_note_content(
            note, SubstackSavedPostsClient, force_refetch=force_refetch
        )
    except AuthRequiredError as e:
        return {"success": False, "message": str(e)}
    except ContentUnavailableError as e:
        return {"success": False, "note": note, "message": str(e)}
    return {"success": True, "note": note, "content": content, "cached": cached}


@mcp.tool()
def sync_saved_notes(force: bool = False) -> SyncRun:
    """Trigger incremental or full resync of saved notes from Substack account into local SQLite cache.

    Incremental (default) stops early once it reaches notes already saved
    locally. force=True fetches the whole list and soft-deletes local notes no
    longer saved on Substack. Returns a SyncRun whose status is 'success',
    'partial' (the fetch was truncated, e.g. by rate limiting, and
    reconciliation was skipped), 'auth_required' (run 'substack-saved-mcp
    login'), or 'failed'. Requires an active authenticated Substack session.
    """
    return run_sync_notes(force=force)


# FastMCP Resources
@mcp.resource("substack://posts/{post_id}")
def get_post_resource(post_id: str) -> str:
    """Resource returning JSON representation of a specific saved post by ID or URL."""
    post = get_post(post_id)
    if not post:
        return json.dumps({"error": f"Post '{post_id}' not found."})
    return post.model_dump_json()


@mcp.resource("substack://publications")
def get_publications_resource() -> str:
    """Resource returning JSON list of cached Substack publications."""
    pubs = db_list_publications()
    return json.dumps([p.model_dump() for p in pubs])


@mcp.resource("substack://notes/{note_id}")
def get_note_resource(note_id: str) -> str:
    """Resource returning JSON representation of a specific saved note by ID or URL."""
    note = get_note(note_id)
    if not note:
        return json.dumps({"error": f"Note '{note_id}' not found."})
    return note.model_dump_json()


def run_server() -> None:
    """Run FastMCP server over stdio transport (`serve` initializes the DB first)."""
    mcp.run(transport="stdio")
