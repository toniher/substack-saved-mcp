"""Unit tests for SubstackSavedPostsClient's remote save/unsave confirmation logic."""

from pathlib import Path

import pytest

from substack_saved_mcp.substack_client import (
    SubstackClientError,
    SubstackSavedPostsClient,
)


class MockButton:
    """Simulates a bookmark/save toggle button whose attributes may change on click."""

    def __init__(
        self, present=True, attrs_before=None, attrs_after=None, raise_on_click=False
    ):
        self._present = present
        self._attrs_before = attrs_before or {
            "aria-label": "Save",
            "aria-pressed": "false",
            "class": "btn",
        }
        self._attrs_after = (
            attrs_after if attrs_after is not None else dict(self._attrs_before)
        )
        self._raise_on_click = raise_on_click
        self._clicked = False

    @property
    def first(self):
        return self

    def count(self):
        return 1 if self._present else 0

    def get_attribute(self, attr):
        attrs = self._attrs_after if self._clicked else self._attrs_before
        return attrs.get(attr)

    def click(self, timeout=None):
        if self._raise_on_click:
            raise Exception("click failed")
        self._clicked = True


class MockPage:
    """Minimal page double for _click_bookmark_toggle unit tests."""

    def __init__(self, button):
        self._button = button

    def locator(self, sel):
        return self._button

    def wait_for_timeout(self, ms):
        pass


class MockPageForImpl(MockPage):
    """Page double that also satisfies _save_post_impl/_unsave_post_impl's needs."""

    url = "https://pub.substack.com/p/some-post"

    def __init__(self, button, preloads=None):
        super().__init__(button)
        self._preloads = preloads

    def goto(self, url, **kwargs):
        pass

    def title(self):
        return "Some Post Title | Some Pub"

    def evaluate(self, script):
        return self._preloads


class MockContextForImpl:
    def __init__(self, page):
        self._page = page

    def new_page(self):
        return self._page

    def storage_state(self, path=None):
        pass


class MockBrowserForImpl:
    def __init__(self, context):
        self._context = context

    def new_context(self, storage_state=None):
        return self._context

    def close(self):
        pass


class MockChromium:
    def __init__(self, page):
        self._page = page

    def launch(self, headless=True):
        return MockBrowserForImpl(MockContextForImpl(self._page))


class MockApiResponse:
    def __init__(self, ok=True):
        self.ok = ok


class MockApiRequestContext:
    def __init__(self, ok=True, delete_ok=None):
        self._ok = ok
        self._delete_ok = ok if delete_ok is None else delete_ok

    def post(self, url, data=None):
        return MockApiResponse(ok=self._ok)

    def delete(self, url, data=None):
        return MockApiResponse(ok=self._delete_ok)


class MockRequest:
    def __init__(self, ok=True, delete_ok=None):
        self._ok = ok
        self._delete_ok = delete_ok

    def new_context(self, storage_state=None):
        return MockApiRequestContext(ok=self._ok, delete_ok=self._delete_ok)


class MockPlaywrightForImpl:
    def __init__(self, page, api_ok=True, delete_ok=None):
        self.chromium = MockChromium(page)
        self.request = MockRequest(ok=api_ok, delete_ok=delete_ok)


def _client(tmp_path: Path) -> SubstackSavedPostsClient:
    state_file = tmp_path / "storage_state.json"
    state_file.write_text('{"cookies": [], "origins": []}')
    return SubstackSavedPostsClient(storage_state_path=state_file)


def test_click_bookmark_toggle_confirmed_on_attribute_change(tmp_path: Path):
    client = _client(tmp_path)
    button = MockButton(
        attrs_before={"aria-label": "Save", "aria-pressed": "false", "class": "btn"},
        attrs_after={
            "aria-label": "Saved",
            "aria-pressed": "true",
            "class": "btn active",
        },
    )
    assert client._click_bookmark_toggle(MockPage(button)) == "confirmed"


def test_click_bookmark_toggle_unconfirmed_when_state_unchanged(tmp_path: Path):
    client = _client(tmp_path)
    button = MockButton()  # attrs_after defaults to a copy identical to attrs_before
    assert client._click_bookmark_toggle(MockPage(button)) == "unconfirmed"


def test_click_bookmark_toggle_not_found(tmp_path: Path):
    client = _client(tmp_path)
    button = MockButton(present=False)
    assert client._click_bookmark_toggle(MockPage(button)) == "not_found"


def test_click_bookmark_toggle_click_failed(tmp_path: Path):
    client = _client(tmp_path)
    button = MockButton(raise_on_click=True)
    assert client._click_bookmark_toggle(MockPage(button)) == "click_failed"


def test_save_post_impl_confirmed_via_button_state_change(tmp_path: Path):
    client = _client(tmp_path)
    button = MockButton(
        attrs_before={"aria-label": "Save", "aria-pressed": "false", "class": "btn"},
        attrs_after={
            "aria-label": "Saved",
            "aria-pressed": "true",
            "class": "btn active",
        },
    )
    pw = MockPlaywrightForImpl(MockPageForImpl(button), api_ok=False)

    post, confirmation = client._save_post_impl(
        url="https://pub.substack.com/p/some-post", playwright_instance=pw
    )
    assert confirmation == "confirmed"
    assert post.url == "https://pub.substack.com/p/some-post"
    assert post.is_saved == 1


def test_save_post_impl_unconfirmed_when_no_signal_confirms_it(tmp_path: Path):
    client = _client(tmp_path)
    button = MockButton()  # unchanged attributes after click
    pw = MockPlaywrightForImpl(MockPageForImpl(button), api_ok=False)

    _, confirmation = client._save_post_impl(
        url="https://pub.substack.com/p/some-post", playwright_instance=pw
    )
    assert confirmation == "unconfirmed"


def test_save_post_impl_confirmed_via_api_response_when_button_missing(tmp_path: Path):
    """The DOM button and the direct post_id-keyed API POST are independent
    confirmation channels — either can confirm, and the API call only fires
    once window._preloads has yielded a numeric post_id."""
    client = _client(tmp_path)
    button = MockButton(present=False)
    preloads = {
        "post": {"id": 207627976, "title": "Some Post", "audience": "everyone"},
        "pub": {"name": "Some Pub"},
    }
    pw = MockPlaywrightForImpl(MockPageForImpl(button, preloads=preloads), api_ok=True)

    post, confirmation = client._save_post_impl(
        url="https://pub.substack.com/p/some-post", playwright_instance=pw
    )
    assert confirmation == "confirmed"
    assert post.substack_post_id == "207627976"
    assert post.title == "Some Post"
    assert post.publication_name == "Some Pub"


def test_save_post_impl_skips_dom_click_when_api_confirms(tmp_path: Path):
    """The bookmark button toggles, so it must not be clicked once the API save
    has confirmed — clicking an already-saved post would unsave it."""
    client = _client(tmp_path)
    button = MockButton()
    preloads = {"post": {"id": 207627976}, "pub": {"name": "Some Pub"}}
    pw = MockPlaywrightForImpl(MockPageForImpl(button, preloads=preloads), api_ok=True)

    _, confirmation = client._save_post_impl(
        url="https://pub.substack.com/p/some-post", playwright_instance=pw
    )
    assert confirmation == "confirmed"
    assert button._clicked is False


def test_save_post_impl_skips_api_call_when_post_id_unknown(tmp_path: Path):
    """Without a numeric post_id from window._preloads, the direct API call is
    never attempted (there's nothing correct to key it on) — only the DOM
    click can confirm."""
    client = _client(tmp_path)
    button = MockButton(present=False)
    pw = MockPlaywrightForImpl(MockPageForImpl(button), api_ok=True)

    post, confirmation = client._save_post_impl(
        url="https://pub.substack.com/p/some-post", playwright_instance=pw
    )
    assert confirmation == "not_found"
    assert post.substack_post_id is None


def test_unsave_post_impl_confirmed_via_button_state_change(tmp_path: Path):
    client = _client(tmp_path)
    button = MockButton(
        attrs_before={
            "aria-label": "Saved",
            "aria-pressed": "true",
            "class": "btn active",
        },
        attrs_after={"aria-label": "Save", "aria-pressed": "false", "class": "btn"},
    )
    pw = MockPlaywrightForImpl(MockPageForImpl(button))

    status = client._unsave_post_impl(
        url="https://pub.substack.com/p/some-post", playwright_instance=pw
    )
    assert status == "confirmed"


def test_unsave_post_impl_not_found(tmp_path: Path):
    client = _client(tmp_path)
    button = MockButton(present=False)
    pw = MockPlaywrightForImpl(MockPageForImpl(button))

    status = client._unsave_post_impl(
        url="https://pub.substack.com/p/some-post", playwright_instance=pw
    )
    assert status == "not_found"


def test_unsave_post_impl_confirmed_via_direct_api_when_post_id_known(tmp_path: Path):
    """When the numeric post_id is known, the real DELETE endpoint is used
    directly and the DOM is never touched — no browser/page interaction needed."""
    client = _client(tmp_path)
    button = MockButton(
        present=False
    )  # would report "not_found" if the DOM path were reached
    pw = MockPlaywrightForImpl(MockPageForImpl(button), delete_ok=True)

    status = client._unsave_post_impl(
        url="https://pub.substack.com/p/some-post",
        post_id=200489572,
        playwright_instance=pw,
    )
    assert status == "confirmed"


def test_fetch_post_content_impl_returns_body_html_from_preloads(tmp_path: Path):
    client = _client(tmp_path)
    preloads = {
        "post": {
            "body_html": "<p>Full content.</p>",
            "title": "Some Post",
            "audience": "everyone",
        }
    }
    pw = MockPlaywrightForImpl(
        MockPageForImpl(MockButton(present=False), preloads=preloads)
    )

    result = client._fetch_post_content_impl(
        url="https://pub.substack.com/p/some-post", playwright_instance=pw
    )
    assert result["body_html"] == "<p>Full content.</p>"
    assert result["title"] == "Some Post"
    assert result["audience"] == "everyone"


def test_fetch_post_content_impl_returns_none_when_preloads_lacks_body(tmp_path: Path):
    client = _client(tmp_path)
    preloads = {"post": {"title": "Some Post"}}
    pw = MockPlaywrightForImpl(
        MockPageForImpl(MockButton(present=False), preloads=preloads)
    )

    result = client._fetch_post_content_impl(
        url="https://pub.substack.com/p/some-post", playwright_instance=pw
    )
    assert result["body_html"] is None


def test_unsave_post_impl_falls_back_to_dom_when_api_delete_fails(tmp_path: Path):
    """If the direct DELETE call doesn't confirm, fall back to the DOM click."""
    client = _client(tmp_path)
    button = MockButton(
        attrs_before={
            "aria-label": "Saved",
            "aria-pressed": "true",
            "class": "btn active",
        },
        attrs_after={"aria-label": "Save", "aria-pressed": "false", "class": "btn"},
    )
    pw = MockPlaywrightForImpl(MockPageForImpl(button), delete_ok=False)

    status = client._unsave_post_impl(
        url="https://pub.substack.com/p/some-post",
        post_id=200489572,
        playwright_instance=pw,
    )
    assert status == "confirmed"  # confirmed via the DOM fallback, not the API


@pytest.mark.parametrize(
    "method", ["_save_post_impl", "_unsave_post_impl", "_fetch_post_content_impl"]
)
@pytest.mark.parametrize(
    "url",
    ["file:///etc/shadow", "http://169.254.169.254/", "http://localhost:8000/admin"],
)
def test_impl_rejects_non_https_url(tmp_path: Path, method: str, url: str):
    """SSRF guard: a non-HTTPS URL must be rejected before any Playwright
    navigation happens. playwright_instance is left unset (None) so a page
    double is never even needed if the guard fires first."""
    client = _client(tmp_path)
    with pytest.raises(SubstackClientError, match="non-HTTPS"):
        getattr(client, method)(url=url)


class MockNoteApiResponse:
    """API response double for notes: no browser page needed at all, so this
    is the only mock notes' save/unsave/fetch tests require."""

    def __init__(
        self, ok=True, status=200, json_data=None, url="https://substack.com/"
    ):
        self.ok = ok
        self.status = status
        self._json_data = json_data or {}
        self.url = url

    def json(self):
        return self._json_data


class MockNoteApiRequestContext:
    def __init__(self, get_responses=None, post_ok=True, delete_ok=True):
        self._get_responses = get_responses or {}
        self._post_ok = post_ok
        self._delete_ok = delete_ok
        self.posted_urls: list[str] = []
        self.deleted_urls: list[str] = []

    def get(self, url):
        for prefix, response in self._get_responses.items():
            if url.startswith(prefix):
                return response
        return MockNoteApiResponse(ok=False, status=404)

    def post(self, url, data=None):
        self.posted_urls.append(url)
        return MockNoteApiResponse(ok=self._post_ok)

    def delete(self, url, data=None):
        self.deleted_urls.append(url)
        return MockNoteApiResponse(ok=self._delete_ok)


class MockNoteRequest:
    def __init__(self, api_context):
        self._api_context = api_context

    def new_context(self, storage_state=None):
        return self._api_context


class MockPlaywrightForNotes:
    """Notes never need a browser page — only the API request context."""

    def __init__(self, api_context):
        self.request = MockNoteRequest(api_context)


_NOTE_URL = "https://substack.com/@nathanbaugh/note/c-300984381"
_COMMENT_ENDPOINT = "https://substack.com/api/v1/reader/comment/300984381"


def _comment_item(**overrides) -> dict:
    comment = {
        "id": 300984381,
        "name": "Nathan Baugh",
        "handle": "nathanbaugh",
        "user_id": 12345,
        "body": "Steinbeck's writing advice",
        "body_json": None,
        "date": "2026-07-24T16:44:59.938Z",
    }
    comment.update(overrides)
    return {"item": {"comment": comment}}


def test_save_note_impl_confirmed(tmp_path: Path):
    client = _client(tmp_path)
    api_context = MockNoteApiRequestContext(
        get_responses={
            _COMMENT_ENDPOINT: MockNoteApiResponse(json_data=_comment_item())
        },
        post_ok=True,
    )
    pw = MockPlaywrightForNotes(api_context)

    note, confirmation = client._save_note_impl(url=_NOTE_URL, playwright_instance=pw)
    assert confirmation == "confirmed"
    assert note.substack_note_id == "300984381"
    assert note.author_handle == "nathanbaugh"
    assert note.body_text == "Steinbeck's writing advice"
    assert api_context.posted_urls == [
        "https://substack.com/api/v1/note/c-300984381/save"
    ]


def test_save_note_impl_unconfirmed(tmp_path: Path):
    client = _client(tmp_path)
    api_context = MockNoteApiRequestContext(
        get_responses={
            _COMMENT_ENDPOINT: MockNoteApiResponse(json_data=_comment_item())
        },
        post_ok=False,
    )
    pw = MockPlaywrightForNotes(api_context)

    _, confirmation = client._save_note_impl(url=_NOTE_URL, playwright_instance=pw)
    assert confirmation == "unconfirmed"


def test_save_note_impl_rejects_url_without_note_id(tmp_path: Path):
    client = _client(tmp_path)
    pw = MockPlaywrightForNotes(MockNoteApiRequestContext())
    with pytest.raises(SubstackClientError):
        client._save_note_impl(
            url="https://substack.com/not-a-note-url", playwright_instance=pw
        )


def test_unsave_note_impl_confirmed_via_api(tmp_path: Path):
    client = _client(tmp_path)
    api_context = MockNoteApiRequestContext(delete_ok=True)
    pw = MockPlaywrightForNotes(api_context)

    status = client._unsave_note_impl(url=_NOTE_URL, playwright_instance=pw)
    assert status == "confirmed"
    assert api_context.deleted_urls == [
        "https://substack.com/api/v1/note/c-300984381/save"
    ]


def test_unsave_note_impl_without_id_returns_not_found(tmp_path: Path):
    """Proves the no-DOM-fallback decision: with no extractable note id, the
    call returns 'not_found' rather than attempting a DOM click."""
    client = _client(tmp_path)
    pw = MockPlaywrightForNotes(MockNoteApiRequestContext())

    status = client._unsave_note_impl(
        url="https://substack.com/not-a-note-url", playwright_instance=pw
    )
    assert status == "not_found"


def test_fetch_note_content_impl_returns_body_and_format(tmp_path: Path):
    client = _client(tmp_path)
    api_context = MockNoteApiRequestContext(
        get_responses={
            _COMMENT_ENDPOINT: MockNoteApiResponse(json_data=_comment_item())
        }
    )
    pw = MockPlaywrightForNotes(api_context)

    result = client._fetch_note_content_impl(url=_NOTE_URL, playwright_instance=pw)
    assert result["body_text"] == "Steinbeck's writing advice"
    assert result["body_format"] == "text"
    assert result["author_name"] == "Nathan Baugh"


def test_reset_cache_clears_notes_caches(tmp_path: Path):
    client = _client(tmp_path)
    client._notes_api_cache = [{"comment": {"id": 1}}]
    client._notes_api_failed = True

    client.reset_cache()

    assert client._notes_api_cache is None
    assert client._notes_api_failed is False


def test_fetch_saved_notes_page_slices_cache(tmp_path: Path):
    client = _client(tmp_path)
    items = [_comment_item(id=i)["item"] for i in range(1, 4)]
    api_context = MockNoteApiRequestContext(
        get_responses={
            "https://substack.com/api/v1/reader/saved?filter=notes": MockNoteApiResponse(
                json_data={"items": items, "nextCursor": None}
            )
        }
    )
    pw = MockPlaywrightForNotes(api_context)

    page = client._fetch_saved_notes_page_impl(
        limit=2, offset=0, playwright_instance=pw
    )
    assert len(page) == 2

    page2 = client._fetch_saved_notes_page_impl(
        limit=2, offset=2, playwright_instance=pw
    )
    assert len(page2) == 1


def test_notes_api_unavailable_raises_clear_error(tmp_path: Path):
    client = _client(tmp_path)
    api_context = MockNoteApiRequestContext()  # every .get() returns 404
    pw = MockPlaywrightForNotes(api_context)

    with pytest.raises(SubstackClientError, match="inspect-network"):
        client._fetch_saved_notes_page_impl(limit=10, offset=0, playwright_instance=pw)


class MockReaderApiResponse:
    """Reader-posts-API response double: status/ok/url/json(), like the notes one."""

    def __init__(self, payload, status=200, ok=True):
        self._payload = payload
        self.status = status
        self.ok = ok
        self.url = "https://substack.com/api/v1/reader/posts"

    def json(self):
        return self._payload


class MockReaderApiRequestContext:
    def __init__(self, payload):
        self._payload = payload

    def get(self, url):
        return MockReaderApiResponse(self._payload)


class MockPlaywrightForReaderApi:
    """Only the API request context is needed for the reader-posts cache path."""

    def __init__(self, api_context):
        self.request = MockRequestForReaderApi(api_context)


class MockRequestForReaderApi:
    def __init__(self, api_context):
        self._api_context = api_context

    def new_context(self, storage_state=None):
        return self._api_context


def test_fetch_saved_posts_page_slices_cache(tmp_path: Path, monkeypatch):
    """Mirrors test_fetch_saved_notes_page_slices_cache: the caching/slicing
    branch of _fetch_saved_posts_page_impl previously had no test coverage at
    all because the method couldn't accept a Playwright double. Forces the
    legacy source explicitly: the mock context below is URL-agnostic (it
    returns the legacy-shaped payload for any request), and 'auto' now tries
    the unified endpoint first, which would otherwise see this same payload,
    find no "items" key, and silently resolve to an empty page."""
    monkeypatch.setenv("SUBSTACK_SAVED_POSTS_SOURCE", "legacy")
    client = _client(tmp_path)
    payload = {
        "posts": [
            {
                "id": i,
                "canonical_url": f"https://pub.substack.com/p/post-{i}",
                "title": f"Post {i}",
                "saved_at": f"2026-01-0{i}T00:00:00Z",
            }
            for i in range(1, 4)
        ],
        "publications": [],
        "more": False,
    }
    api_context = MockReaderApiRequestContext(payload)
    pw = MockPlaywrightForReaderApi(api_context)

    page = client._fetch_saved_posts_page_impl(
        limit=2, offset=0, playwright_instance=pw
    )
    assert len(page) == 2

    page2 = client._fetch_saved_posts_page_impl(
        limit=2, offset=2, playwright_instance=pw
    )
    assert len(page2) == 1


def test_reset_cache_clears_unified_cache(tmp_path: Path):
    client = _client(tmp_path)
    client._unified_api_cache = [{"post": {"id": 1}}]
    client._unified_api_failed = True

    client.reset_cache()

    assert client._unified_api_cache is None
    assert client._unified_api_failed is False


class MockCombinedApiContext:
    """Distinguishes the legacy reader-posts endpoint from the unified
    reader/saved endpoint by URL, so a single context can drive the source-chain
    fallback tests."""

    def __init__(self, legacy_ok: bool = True, unified_ok: bool = True):
        self._legacy_ok = legacy_ok
        self._unified_ok = unified_ok
        self.legacy_calls = 0
        self.unified_calls = 0

    def get(self, url):
        if "reader/posts" in url:
            self.legacy_calls += 1
            if not self._legacy_ok:
                return MockReaderApiResponseGeneric(ok=False, status=404)
            return MockReaderApiResponseGeneric(
                payload={
                    "posts": [
                        {
                            "id": 1,
                            "canonical_url": "https://a.substack.com/p/one",
                            "saved_at": "2026-06-20T00:00:00Z",
                        }
                    ],
                    "publications": [],
                    "more": False,
                }
            )
        self.unified_calls += 1
        if not self._unified_ok:
            return MockReaderApiResponseGeneric(ok=False, status=404)
        return MockReaderApiResponseGeneric(
            payload={
                "items": [
                    {
                        "post": {
                            "id": 2,
                            "canonical_url": "https://b.substack.com/p/two",
                            "saved_at": "2026-06-19T00:00:00Z",
                        },
                        "publication": {"name": "Pub B"},
                    }
                ],
                "nextCursor": None,
            }
        )


class MockReaderApiResponseGeneric:
    def __init__(self, payload=None, ok=True, status=200):
        self._payload = payload or {}
        self.ok = ok
        self.status = status
        self.url = "https://substack.com/"

    def json(self):
        return self._payload


def test_fetch_saved_posts_page_auto_prefers_unified_when_available(tmp_path: Path):
    """A live parity comparison (see CLAUDE.md) found the unified reader/saved
    endpoint a strict superset of the legacy reader-posts API (missing 95 posts
    legacy had 1 the unified endpoint lacked, saved_at on 100% of items,
    correctly ordered), so 'auto' now tries unified first and never touches
    legacy when it succeeds."""
    client = _client(tmp_path)
    api_context = MockCombinedApiContext(legacy_ok=True, unified_ok=True)
    pw = MockPlaywrightForReaderApi(api_context)

    page = client._fetch_saved_posts_page_impl(
        limit=10, offset=0, playwright_instance=pw
    )

    assert [item["post"]["id"] for item in page] == [2]
    assert api_context.legacy_calls == 0
    assert client._api_cache is None


def test_fetch_saved_posts_page_falls_back_to_legacy_when_unified_unavailable(
    tmp_path: Path,
):
    client = _client(tmp_path)
    api_context = MockCombinedApiContext(legacy_ok=True, unified_ok=False)
    pw = MockPlaywrightForReaderApi(api_context)

    page = client._fetch_saved_posts_page_impl(
        limit=10, offset=0, playwright_instance=pw
    )

    assert [item["id"] for item in page] == [1]
    assert client._unified_api_failed is True
    assert client._api_cache is not None
    assert api_context.legacy_calls >= 1


def test_fetch_saved_posts_page_falls_back_to_dom_when_both_apis_unavailable(
    tmp_path: Path, monkeypatch
):
    client = _client(tmp_path)
    api_context = MockCombinedApiContext(legacy_ok=False, unified_ok=False)
    pw = MockPlaywrightForReaderApi(api_context)

    dom_calls: list[tuple[int, int]] = []

    def fake_dom(self, offset=0, limit=20, playwright_instance=None):
        dom_calls.append((offset, limit))
        return [{"_dom": True, "canonical_url": "https://x.substack.com/p/y"}]

    monkeypatch.setattr(SubstackSavedPostsClient, "_fetch_via_dom", fake_dom)

    page = client._fetch_saved_posts_page_impl(
        limit=10, offset=0, playwright_instance=pw
    )

    assert dom_calls == [(0, 10)]
    assert page[0]["_dom"] is True
    assert client._api_failed is True
    assert client._unified_api_failed is True


def test_fetch_saved_posts_page_source_forced_unified_skips_legacy(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setenv("SUBSTACK_SAVED_POSTS_SOURCE", "unified")
    client = _client(tmp_path)
    api_context = MockCombinedApiContext(legacy_ok=True, unified_ok=True)
    pw = MockPlaywrightForReaderApi(api_context)

    page = client._fetch_saved_posts_page_impl(
        limit=10, offset=0, playwright_instance=pw
    )

    assert [item["post"]["id"] for item in page] == [2]
    assert api_context.legacy_calls == 0
    assert client._api_cache is None


def test_fetch_saved_posts_page_source_forced_dom_skips_both_apis(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setenv("SUBSTACK_SAVED_POSTS_SOURCE", "dom")
    client = _client(tmp_path)
    api_context = MockCombinedApiContext(legacy_ok=True, unified_ok=True)
    pw = MockPlaywrightForReaderApi(api_context)

    dom_calls: list[tuple[int, int]] = []

    def fake_dom(self, offset=0, limit=20, playwright_instance=None):
        dom_calls.append((offset, limit))
        return [{"_dom": True, "canonical_url": "https://x.substack.com/p/y"}]

    monkeypatch.setattr(SubstackSavedPostsClient, "_fetch_via_dom", fake_dom)

    page = client._fetch_saved_posts_page_impl(
        limit=10, offset=0, playwright_instance=pw
    )

    assert dom_calls == [(0, 10)]
    assert api_context.legacy_calls == 0
    assert api_context.unified_calls == 0
    assert page[0]["_dom"] is True


def test_probe_api_get_returns_json(tmp_path: Path):
    client = _client(tmp_path)

    class ProbeApiContext:
        def get(self, url):
            return MockReaderApiResponseGeneric(payload={"hello": "world"})

    pw = MockPlaywrightForReaderApi(ProbeApiContext())

    result = client._probe_api_get_impl(
        "https://substack.com/api/v1/reader/saved?filter=posts",
        playwright_instance=pw,
    )

    assert result == {"hello": "world"}


@pytest.mark.parametrize(
    "cache_attr", ["_unified_api_cache", "_api_cache", "_dom_cache"]
)
def test_cached_posts_pages_do_not_start_playwright(
    tmp_path: Path, monkeypatch, cache_attr
):
    """Each Playwright start/stop that does no work leaks a pending task on
    Playwright 1.62+ ("Task was destroyed but it is pending!"), so pages already
    in a cache must be served without starting it."""
    import substack_saved_mcp.substack_client as sc

    def _fail(*args, **kwargs):
        raise AssertionError("Playwright started for a cached page")

    monkeypatch.setattr(sc, "_with_playwright", _fail)
    client = _client(tmp_path)
    setattr(client, cache_attr, [{"n": i} for i in range(5)])
    assert client._fetch_saved_posts_page_impl(limit=2, offset=2) == [
        {"n": 2},
        {"n": 3},
    ]


def test_cached_notes_pages_do_not_start_playwright(tmp_path: Path, monkeypatch):
    import substack_saved_mcp.substack_client as sc

    def _fail(*args, **kwargs):
        raise AssertionError("Playwright started for a cached page")

    monkeypatch.setattr(sc, "_with_playwright", _fail)
    client = _client(tmp_path)
    client._notes_api_cache = [{"n": i} for i in range(3)]
    assert client._fetch_saved_notes_page_impl(limit=2, offset=2) == [{"n": 2}]


class _FailChromium:
    """Fails the test if browser launch is attempted on an API-first path."""

    def launch(self, **kwargs):
        raise AssertionError("Chromium should not launch when direct API succeeds")


class _MockPostApiContext:
    def __init__(self, get_responses: dict[str, MockNoteApiResponse], post_ok=True):
        self._get_responses = get_responses
        self._post_ok = post_ok
        self.get_urls: list[str] = []
        self.post_calls: list[tuple[str, object]] = []
        self.disposed = False

    def get(self, url):
        self.get_urls.append(url)
        return self._get_responses.get(url, MockNoteApiResponse(ok=False, status=404))

    def post(self, url, data=None):
        self.post_calls.append((url, data))
        return MockNoteApiResponse(ok=self._post_ok)

    def dispose(self):
        self.disposed = True


class _MockPlaywrightApiFirst:
    def __init__(self, api_context, chromium=None):
        self.request = MockNoteRequest(api_context)
        self.chromium = chromium or _FailChromium()


def test_fetch_post_content_uses_by_id_api_without_browser(tmp_path: Path):
    client = _client(tmp_path)
    by_id_url = "https://substack.com/api/v1/posts/by-id/224336948"
    api_ctx = _MockPostApiContext(
        {
            by_id_url: MockNoteApiResponse(
                json_data={
                    "post": {
                        "id": 224336948,
                        "title": "API Post",
                        "audience": "only_paid",
                        "body_html": "<p>Full paid body</p>",
                    }
                }
            )
        }
    )
    pw = _MockPlaywrightApiFirst(api_ctx)

    result = client._fetch_post_content_impl(
        url="https://custom.example.com/p/paid-post",
        post_id="224336948",
        playwright_instance=pw,
    )

    assert result == {
        "body_html": "<p>Full paid body</p>",
        "title": "API Post",
        "audience": "only_paid",
    }
    assert api_ctx.get_urls == [by_id_url]
    assert api_ctx.disposed is True


def test_fetch_post_content_upgrades_paid_custom_domain_slug_via_by_id(tmp_path: Path):
    """A custom-domain /api/v1/posts/{slug} call can return an unauthenticated
    teaser; when audience != 'everyone', follow up on substack.com/by-id."""
    client = _client(tmp_path)
    slug_url = "https://custom.example.com/api/v1/posts/paid-post"
    by_id_url = "https://substack.com/api/v1/posts/by-id/999"
    api_ctx = _MockPostApiContext(
        {
            slug_url: MockNoteApiResponse(
                json_data={
                    "id": 999,
                    "title": "Paid Post",
                    "audience": "only_paid",
                    "body_html": "<p>Teaser only</p>",
                }
            ),
            by_id_url: MockNoteApiResponse(
                json_data={
                    "post": {
                        "id": 999,
                        "title": "Paid Post",
                        "audience": "only_paid",
                        "body_html": "<p>Full subscriber body</p>",
                    }
                }
            ),
        }
    )
    pw = _MockPlaywrightApiFirst(api_ctx)

    result = client._fetch_post_content_impl(
        url="https://custom.example.com/p/paid-post",
        playwright_instance=pw,
    )

    assert result["body_html"] == "<p>Full subscriber body</p>"
    assert api_ctx.get_urls == [slug_url, by_id_url]


def test_save_post_resolves_reader_home_url_via_api_without_browser(tmp_path: Path):
    client = _client(tmp_path)
    by_id_url = "https://substack.com/api/v1/posts/by-id/224336948"
    api_ctx = _MockPostApiContext(
        {
            by_id_url: MockNoteApiResponse(
                json_data={
                    "post": {
                        "id": 224336948,
                        "title": "From Home Feed",
                        "canonical_url": "https://www.astralcodexten.com/p/from-home-feed",
                        "description": "Summary",
                        "post_date": "2026-11-12T17:31:44.927Z",
                        "audience": "everyone",
                        "wordcount": 1000,
                        "cover_image": "https://cdn.example.com/cover.png",
                        "publishedBylines": [{"name": "Scott Alexander"}],
                        "body_html": "<p>Not cached by save_post</p>",
                    },
                    "publication": {
                        "name": "Astral Codex Ten",
                        "custom_domain": "www.astralcodexten.com",
                        "base_url": "https://www.astralcodexten.com",
                    },
                }
            )
        },
        post_ok=True,
    )
    pw = _MockPlaywrightApiFirst(api_ctx)

    post, confirmation = client._save_post_impl(
        url="https://substack.com/home/post/p-224336948",
        playwright_instance=pw,
    )

    assert confirmation == "confirmed"
    assert post.substack_post_id == "224336948"
    assert post.url == "https://www.astralcodexten.com/p/from-home-feed"
    assert post.publication_name == "Astral Codex Ten"
    assert post.publication_url == "https://www.astralcodexten.com"
    assert post.author_name == "Scott Alexander"
    assert post.word_count == 1000
    assert post.reading_time_minutes == 5
    assert post.content_text is None
    assert api_ctx.post_calls == [
        ("https://substack.com/api/v1/posts/saved", {"post_id": 224336948})
    ]
    assert api_ctx.disposed is True


class _MockScriptLocator:
    def __init__(self, text: str | None):
        self._text = text

    @property
    def first(self):
        return self

    def count(self):
        return 1 if self._text is not None else 0

    def text_content(self):
        return self._text


class _MockPreloadsJsonPage(MockPageForImpl):
    def __init__(self, script_json: str):
        super().__init__(MockButton(present=False), preloads=None)
        self._script_json = script_json

    def locator(self, sel):
        if "preloads-json" in sel:
            return _MockScriptLocator(self._script_json)
        return super().locator(sel)


def test_fetch_post_content_falls_back_to_preloads_json_script_tag(tmp_path: Path):
    import json

    client = _client(tmp_path)
    payload = json.dumps(
        {
            "feedData": {
                "initialPost": {
                    "post": {
                        "title": "Preloads JSON Post",
                        "audience": "everyone",
                        "body_html": "<p>From script tag</p>",
                    }
                }
            }
        }
    )
    pw = MockPlaywrightForImpl(_MockPreloadsJsonPage(payload))

    result = client._fetch_post_content_impl(
        url="https://pub.substack.com/p/script-tag-post",
        playwright_instance=pw,
    )

    assert result == {
        "body_html": "<p>From script tag</p>",
        "title": "Preloads JSON Post",
        "audience": "everyone",
    }


def test_unified_posts_lazy_pagination_fetches_only_needed_pages(tmp_path: Path):
    """Incremental sync requests limit=50, offset=0 and stops after 3 matches —
    lazy pagination must not eagerly fetch later pages until requested."""
    client = _client(tmp_path)
    pages = {
        "https://substack.com/api/v1/reader/saved?filter=posts": MockNoteApiResponse(
            json_data={
                "items": [
                    {"post": {"id": 1, "canonical_url": "https://a.substack.com/p/1"}},
                    {"post": {"id": 2, "canonical_url": "https://a.substack.com/p/2"}},
                ],
                "nextCursor": "cur-2",
            }
        ),
        "https://substack.com/api/v1/reader/saved?filter=posts&cursor=cur-2": MockNoteApiResponse(
            json_data={
                "items": [
                    {"post": {"id": 3, "canonical_url": "https://a.substack.com/p/3"}},
                ],
                "nextCursor": None,
            }
        ),
    }
    api_ctx = _MockPostApiContext(pages)
    pw = _MockPlaywrightApiFirst(api_ctx)

    page1 = client._fetch_saved_posts_page_impl(
        limit=2, offset=0, playwright_instance=pw
    )
    assert [item["post"]["id"] for item in page1] == [1, 2]
    assert len(api_ctx.get_urls) == 1  # page 2 was NOT fetched yet

    page2 = client._fetch_saved_posts_page_impl(
        limit=2, offset=2, playwright_instance=pw
    )
    assert [item["post"]["id"] for item in page2] == [3]
    assert len(api_ctx.get_urls) == 2


def test_unified_posts_paginator_paces_between_pages_and_records_truncation_reason(
    tmp_path: Path,
):
    client = _client(tmp_path)
    page1_url = "https://substack.com/api/v1/reader/saved?filter=posts"
    api_ctx = _MockPostApiContext(
        {
            page1_url: MockNoteApiResponse(
                json_data={
                    "items": [
                        {
                            "post": {
                                "id": 1,
                                "canonical_url": "https://a.substack.com/p/1",
                            }
                        }
                    ],
                    "nextCursor": "cur-2",
                }
            ),
            f"{page1_url}&cursor=cur-2": MockNoteApiResponse(ok=False, status=429),
        }
    )
    slept: list[float] = []

    posts = client._fetch_all_saved_posts_via_unified_api(
        api_ctx, max_retries=1, sleep_func=slept.append, page_delay=0.25
    )

    assert [item["post"]["id"] for item in posts] == [1]
    assert slept == [0.25, 0.5]  # inter-page pause before page 2, then 1 retry backoff
    assert client._unified_api_truncated is True
    assert client.get_truncation_reason() == "HTTP 429 after 1 posts"


def test_fetch_post_content_falls_back_to_browser_when_paid_by_id_upgrade_fails(
    tmp_path: Path,
):
    """If a paid custom-domain slug returns a teaser and the authenticated by-id
    upgrade fails, do not return the teaser — fall back to Chromium instead."""
    client = _client(tmp_path)
    slug_url = "https://custom.example.com/api/v1/posts/paid-post"
    api_ctx = _MockPostApiContext(
        {
            slug_url: MockNoteApiResponse(
                json_data={
                    "id": 999,
                    "title": "Paid Post",
                    "audience": "only_paid",
                    "body_html": "<p>Teaser only</p>",
                }
            ),
            # by-id 404s by default in _MockPostApiContext
        }
    )
    preloads = {
        "post": {
            "title": "Paid Post",
            "audience": "only_paid",
            "body_html": "<p>Full body from Chromium</p>",
        }
    }
    pw = _MockPlaywrightApiFirst(
        api_ctx,
        chromium=MockChromium(MockPageForImpl(MockButton(present=False), preloads)),
    )

    result = client._fetch_post_content_impl(
        url="https://custom.example.com/p/paid-post",
        playwright_instance=pw,
    )

    assert result["body_html"] == "<p>Full body from Chromium</p>"


def test_lazy_resumption_preserves_inter_page_delay(tmp_path: Path):
    """Resuming a lazy cursor fetch with items already buffered must still pace
    before requesting the next remote page."""
    client = _client(tmp_path)
    page1_url = "https://substack.com/api/v1/reader/saved?filter=posts"
    api_ctx = _MockPostApiContext(
        {
            page1_url: MockNoteApiResponse(
                json_data={
                    "items": [
                        {
                            "post": {
                                "id": 1,
                                "canonical_url": "https://a.substack.com/p/1",
                            }
                        }
                    ],
                    "nextCursor": "cur-2",
                }
            ),
            f"{page1_url}&cursor=cur-2": MockNoteApiResponse(
                json_data={
                    "items": [
                        {
                            "post": {
                                "id": 2,
                                "canonical_url": "https://a.substack.com/p/2",
                            }
                        }
                    ],
                    "nextCursor": None,
                }
            ),
        }
    )
    state = {"items": [], "seen": set(), "cursor": None, "done": False}
    slept: list[float] = []

    client._fetch_all_saved_posts_via_unified_api(
        api_ctx, target_count=1, state=state, sleep_func=slept.append, page_delay=0.25
    )
    assert slept == []  # no delay before the very first page

    client._fetch_all_saved_posts_via_unified_api(
        api_ctx, target_count=2, state=state, sleep_func=slept.append, page_delay=0.25
    )
    assert slept == [0.25]  # resumed batch paces before its first remote request
