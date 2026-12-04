"""Tests for reading-history (inboxType=seen) fetching, syncing, and listing."""

import sqlite3
from pathlib import Path
from typing import Any

from click.testing import CliRunner

from substack_saved_mcp.cli import cli
from substack_saved_mcp.database import (
    get_post,
    init_db,
    list_posts,
    search_posts,
    upsert_post,
)
from substack_saved_mcp.models import SavedPost
from substack_saved_mcp.substack_client import SubstackSavedPostsClient
from substack_saved_mcp.sync import sync_reading_history


def _post(pid: int, seen_at: str, is_saved: bool = False, pub_id: int = 7) -> dict:
    return {
        "id": pid,
        "title": f"Post {pid}",
        "canonical_url": f"https://pub.substack.com/p/post-{pid}",
        "publication_id": pub_id,
        "is_saved": is_saved,
        "saved_at": "2026-10-01T00:00:00Z" if is_saved else None,
        "read_progress": 0.5,
        "max_read_progress": 0.5,
        "is_viewed": True,
        "publishedBylines": [{"name": "Author"}],
        "inboxItem": {"seen_at": seen_at},
    }


class _Res:
    def __init__(self, payload=None, status=200):
        self._payload = payload
        self.status = status
        self.ok = 200 <= status < 300
        self.url = "https://substack.com/"
        self.headers: dict = {}

    def json(self):
        return self._payload


class _Ctx:
    def __init__(self, responses: list[_Res]):
        self.responses = responses
        self.urls: list[str] = []

    def get(self, url):
        self.urls.append(url)
        return self.responses[len(self.urls) - 1]


def _client(tmp_path: Path) -> SubstackSavedPostsClient:
    state = tmp_path / "storage_state.json"
    state.write_text('{"cookies": [], "origins": []}')
    return SubstackSavedPostsClient(storage_state_path=state)


def _page(posts, more, cursor):
    return {
        "posts": posts,
        "publications": [{"id": 7, "name": "Pub Seven", "subdomain": "pub"}],
        "more": more,
        "cursor": cursor,
    }


def test_history_paginator_follows_cursor_and_enriches(tmp_path: Path):
    ctx = _Ctx(
        [
            _Res(_page([_post(1, "2026-10-30T00:00:00Z")], True, "abc=")),
            _Res(_page([_post(2, "2026-10-29T00:00:00Z")], False, None)),
        ]
    )
    posts = _client(tmp_path)._fetch_all_history_via_reader_api(ctx)
    assert [p["id"] for p in posts] == [1, 2]
    assert "inboxType=seen" in ctx.urls[0] and "cursor" not in ctx.urls[0]
    assert ctx.urls[1].endswith("&cursor=abc%3D")
    assert posts[0]["publication"]["name"] == "Pub Seven"
    assert posts[0]["author_name"] == "Author"


def test_history_paginator_first_page_failure_returns_none(tmp_path: Path):
    client = _client(tmp_path)
    assert client._fetch_all_history_via_reader_api(_Ctx([_Res(status=404)])) is None


def test_history_paginator_mid_stream_failure_is_truncated(tmp_path: Path):
    client = _client(tmp_path)
    ctx = _Ctx(
        [
            _Res(_page([_post(1, "2026-10-30T00:00:00Z")], True, "c1")),
            _Res(status=404),
        ]
    )
    posts = client._fetch_all_history_via_reader_api(ctx)
    assert [p["id"] for p in posts] == [1]
    assert client._history_api_truncated is True


def test_history_paginator_cap_with_more_pages_is_truncated_and_capped(
    tmp_path: Path,
):
    client = _client(tmp_path)
    ctx = _Ctx(
        [
            _Res(_page([_post(1, "2026-10-30T00:00:00Z")], True, "c1")),
            _Res(_page([_post(2, "2026-10-29T00:00:00Z")], True, "c2")),
        ]
    )
    posts = client._fetch_all_history_via_reader_api(ctx, max_posts=2)
    client._history_api_cache = posts
    assert len(posts) == 2
    assert client.is_history_fetch_truncated() and client.is_history_fetch_capped()


def test_history_paginator_last_page_at_cap_is_not_capped(tmp_path: Path):
    client = _client(tmp_path)
    ctx = _Ctx([_Res(_page([_post(1, "2026-10-30T00:00:00Z")], False, None))])
    client._history_api_cache = client._fetch_all_history_via_reader_api(
        ctx, max_posts=1
    )
    assert not client.is_history_fetch_truncated()


class _HistoryClient(SubstackSavedPostsClient):
    def __init__(
        self,
        items: list[dict[str, Any]],
        truncated: bool = False,
        capped: bool = False,
    ):
        self.items = items
        self.truncated = truncated
        self.capped = capped
        self.calls = 0

    def reset_cache(self) -> None:
        pass

    def fetch_history_page(self, limit: int = 50, offset: int = 0):
        self.calls += 1
        return self.items[offset : offset + limit]

    def is_history_fetch_truncated(self) -> bool:
        return self.truncated

    def is_history_fetch_capped(self) -> bool:
        return self.capped


def test_sync_history_inserts_unsaved_and_preserves_saved_state(tmp_path: Path):
    db = tmp_path / "h.sqlite"
    init_db(db)
    saved = upsert_post(
        SavedPost(
            url="https://pub.substack.com/p/post-2",
            title="Post 2",
            publication_name="Pub",
            is_saved=1,
        ),
        db_path=db,
    )
    gone = upsert_post(
        SavedPost(
            url="https://pub.substack.com/p/post-3",
            title="Post 3",
            publication_name="Pub",
            is_saved=0,
            unsaved_at="2026-09-01T00:00:00Z",
        ),
        db_path=db,
    )
    items = [
        _post(1, "2026-10-31T00:00:00Z"),
        _post(2, "2026-10-30T00:00:00Z", is_saved=False),  # payload disagrees
        _post(3, "2026-10-29T00:00:00Z", is_saved=True),  # payload disagrees
        _post(4, "2026-10-28T00:00:00Z", is_saved=True),
    ]
    run = sync_reading_history(db_path=db, client=_HistoryClient(items))
    assert run.status == "success" and run.entity == "history"
    assert run.upserted_count == 4

    p1 = get_post("https://pub.substack.com/p/post-1", db_path=db)
    assert p1.is_saved == 0 and p1.seen_at == "2026-10-31T00:00:00Z"
    assert p1.max_read_progress == 0.5
    p2 = get_post(saved.id, db_path=db)
    assert p2.is_saved == 1 and p2.seen_at == "2026-10-30T00:00:00Z"
    p3 = get_post(gone.id, db_path=db)
    assert p3.is_saved == 0 and p3.unsaved_at == "2026-09-01T00:00:00Z"
    assert get_post("https://pub.substack.com/p/post-4", db_path=db).is_saved == 1


def test_sync_history_incremental_stops_on_unchanged_views(tmp_path: Path):
    db = tmp_path / "h.sqlite"
    items = [_post(i, f"2026-10-{30 - i:02d}T00:00:00Z") for i in range(1, 9)]
    sync_reading_history(db_path=db, client=_HistoryClient(items))
    newer = [_post(99, "2026-10-31T12:00:00Z"), *items]
    run = sync_reading_history(db_path=db, client=_HistoryClient(newer))
    assert run.upserted_count == 3  # new one + two matches before the third stops it
    run = sync_reading_history(db_path=db, force=True, client=_HistoryClient(newer))
    assert run.upserted_count == 9


def test_sync_history_truncated_is_partial(tmp_path: Path):
    db = tmp_path / "h.sqlite"
    client = _HistoryClient([_post(1, "2026-10-31T00:00:00Z")], truncated=True)
    run = sync_reading_history(db_path=db, client=client)
    assert run.status == "partial" and run.error_message


def test_sync_history_capped_is_partial_with_cap_message(tmp_path: Path):
    db = tmp_path / "h.sqlite"
    client = _HistoryClient(
        [_post(1, "2026-10-31T00:00:00Z")], truncated=True, capped=True
    )
    run = sync_reading_history(db_path=db, client=client)
    assert run.status == "partial"
    assert "older history was not synced" in run.error_message


def test_sync_history_early_stop_ignores_truncation(tmp_path: Path):
    db = tmp_path / "h.sqlite"
    items = [_post(i, f"2026-10-{30 - i:02d}T00:00:00Z") for i in range(1, 6)]
    sync_reading_history(db_path=db, client=_HistoryClient(items))
    run = sync_reading_history(
        db_path=db, client=_HistoryClient(items, truncated=True, capped=True)
    )
    assert run.status == "success" and run.error_message is None


def test_history_listing_and_search_filters(tmp_path: Path):
    db = tmp_path / "h.sqlite"
    init_db(db)
    sync_reading_history(
        db_path=db,
        client=_HistoryClient(
            [
                _post(1, "2026-10-29T00:00:00Z"),
                _post(2, "2026-10-31T00:00:00Z", is_saved=True),
            ]
        ),
    )
    upsert_post(
        SavedPost(
            url="https://x.substack.com/p/never-seen",
            title="Post Unseen",
            publication_name="X",
        ),
        db_path=db,
    )
    default = [p.url for p in list_posts(db_path=db)]
    assert "https://pub.substack.com/p/post-1" not in default
    history = list_posts(
        is_saved_only=False, seen_only=True, sort_by="seen_at", db_path=db
    )
    assert [p.title for p in history] == ["Post 2", "Post 1"]
    found = search_posts("Post", is_saved_only=False, seen_only=True, db_path=db)
    assert {p.title for p in found} == {"Post 1", "Post 2"}


def test_init_db_migrates_seen_at_column(tmp_path: Path):
    db = tmp_path / "old.sqlite"
    with sqlite3.connect(db) as conn:
        conn.execute(
            "CREATE TABLE posts (id INTEGER PRIMARY KEY, url TEXT NOT NULL UNIQUE, "
            "title TEXT NOT NULL, publication_name TEXT NOT NULL, "
            "is_saved INTEGER NOT NULL DEFAULT 1, saved_at TEXT, published_at TEXT, "
            "created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
        )
    init_db(db)
    with sqlite3.connect(db) as conn:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(posts)")}
    assert "seen_at" in cols


def test_cli_sync_runs_history_and_list_history(tmp_path: Path, monkeypatch):
    db = tmp_path / "cli.sqlite"
    monkeypatch.setenv("SUBSTACK_SAVED_DB_PATH", str(db))
    import substack_saved_mcp.cli as cli_mod

    client = _HistoryClient([_post(1, "2026-10-31T00:00:00Z")])
    monkeypatch.setattr(
        cli_mod,
        "run_sync_history",
        lambda force=False: sync_reading_history(
            force=force, db_path=db, client=client
        ),
    )
    result = CliRunner().invoke(cli, ["sync", "--only", "history"])
    assert result.exit_code == 0, result.output
    assert (
        "reading history" in result.output and "Fetched 1 viewed posts" in result.output
    )

    result = CliRunner().invoke(cli, ["list", "--history"])
    assert result.exit_code == 0, result.output
    assert "Reading History" in result.output and "Post 1" in result.output
    assert "Post 1" not in CliRunner().invoke(cli, ["list"]).output


def test_cli_sync_history_is_opt_in(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("SUBSTACK_SAVED_DB_PATH", str(tmp_path / "cli.sqlite"))
    import substack_saved_mcp.cli as cli_mod
    from substack_saved_mcp.models import SyncRun

    calls: list[str] = []

    def fake(name):
        def run(force=False):
            calls.append(name)
            return SyncRun(started_at="2026-10-31T00:00:00Z", status="success")

        return run

    monkeypatch.setattr(cli_mod, "run_sync", fake("posts"))
    monkeypatch.setattr(cli_mod, "run_sync_notes", fake("notes"))
    monkeypatch.setattr(cli_mod, "run_sync_history", fake("history"))
    monkeypatch.setattr(cli_mod.time, "sleep", lambda _s: None)

    result = CliRunner().invoke(cli, ["sync"])
    assert result.exit_code == 0, result.output
    assert calls == ["posts", "notes"]

    calls.clear()
    result = CliRunner().invoke(cli, ["sync", "--no-history"])
    assert result.exit_code == 0, result.output
    assert calls == ["posts", "notes"]

    calls.clear()
    result = CliRunner().invoke(cli, ["sync", "--all"])
    assert result.exit_code == 0, result.output
    assert calls == ["posts", "notes", "history"]

    calls.clear()
    result = CliRunner().invoke(cli, ["sync", "--history"])
    assert result.exit_code == 0, result.output
    assert calls == ["posts", "notes", "history"]

    for bad_args in (
        ["sync", "--all", "--only", "posts"],
        ["sync", "--all", "--no-history"],
        ["sync", "--only", "history", "--no-history"],
        ["sync", "--only", "posts", "--history"],
    ):
        result = CliRunner().invoke(cli, bad_args)
        assert result.exit_code != 0 and "contradictory" in result.output
