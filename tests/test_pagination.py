"""
Tests for Immich v4 search pagination and filter payloads.

Immich v4 pages POST /search/metadata with an opaque cursor: each response
carries assets.nextCursor, and the next request sends it back as `cursor`.
Filters live in the `filter` object. The deprecated top-level filters
(takenAfter, personIds, ...) cannot be combined with `cursor` and never
return a nextCursor, so the client must use `filter` or results silently
stop at the first page.

To run these tests:

    pytest tests/test_pagination.py -v
"""
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

# Add src directory to Python path for imports
sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from immich_client import ImmichClient


def _make_response(items, next_cursor, next_page=None):
    """Build a mock requests response for /search/metadata (v4 shape)."""
    response = Mock()
    response.raise_for_status = Mock()
    response.json.return_value = {
        "assets": {
            "count": len(items),
            "items": items,
            "nextPage": next_page,
            "nextCursor": next_cursor,
        }
    }
    return response


def _client():
    return ImmichClient("https://immich.test/api", "test-key", max_requests_per_second=0)


def _payloads(client):
    return [call.kwargs["json"] for call in client.session.post.call_args_list]


class TestSearchAssetsCursorPagination:
    """search_assets follows nextCursor until it is exhausted."""

    def test_follows_cursor_across_pages(self):
        client = _client()
        client.session.post = Mock(side_effect=[
            _make_response([{"id": "a1", "type": "IMAGE"}], next_cursor="c1"),
            _make_response([{"id": "a2", "type": "IMAGE"}], next_cursor="c2"),
            _make_response([{"id": "a3", "type": "IMAGE"}], next_cursor=None),
        ])

        asset_ids = client.search_assets(created_after="2026-01-01T00:00:00.000Z")

        assert asset_ids == {"a1", "a2", "a3"}
        payloads = _payloads(client)
        assert len(payloads) == 3
        assert "cursor" not in payloads[0]
        assert payloads[1]["cursor"] == "c1"
        assert payloads[2]["cursor"] == "c2"
        for payload in payloads:
            assert "page" not in payload

    def test_ignores_legacy_next_page_when_cursor_is_null(self):
        """v4 still returns nextPage on deprecated queries; only nextCursor drives paging."""
        client = _client()
        client.session.post = Mock(side_effect=[
            _make_response([{"id": "a1", "type": "IMAGE"}], next_cursor=None, next_page="2"),
        ])

        assert client.search_assets(taken_after="2026-01-01T00:00:00.000Z") == {"a1"}
        assert client.session.post.call_count == 1

    def test_empty_first_page_stops(self):
        client = _client()
        client.session.post = Mock(side_effect=[_make_response([], next_cursor=None)])

        assert client.search_assets(taken_after="2026-01-01T00:00:00.000Z") == set()
        assert client.session.post.call_count == 1

    def test_repeated_cursor_raises_instead_of_looping(self):
        client = _client()
        client.session.post = Mock(side_effect=[
            _make_response([{"id": "a1", "type": "IMAGE"}], next_cursor="same"),
            _make_response([{"id": "a2", "type": "IMAGE"}], next_cursor="same"),
        ])

        with pytest.raises(RuntimeError, match="already returned"):
            client.search_assets(taken_after="2026-01-01T00:00:00.000Z")

    def test_cursor_cycle_raises(self):
        """A cursor seen earlier (not just the previous one) stops the loop."""
        client = _client()
        client.session.post = Mock(side_effect=[
            _make_response([{"id": "a1", "type": "IMAGE"}], next_cursor="c1"),
            _make_response([{"id": "a2", "type": "IMAGE"}], next_cursor="c2"),
            _make_response([{"id": "a3", "type": "IMAGE"}], next_cursor="c1"),
        ])

        with pytest.raises(RuntimeError, match="already returned"):
            client.search_assets(taken_after="2026-01-01T00:00:00.000Z")
        assert client.session.post.call_count == 3

    def test_empty_page_with_cursor_stops(self):
        client = _client()
        client.session.post = Mock(side_effect=[
            _make_response([{"id": "a1", "type": "IMAGE"}], next_cursor="c1"),
            _make_response([], next_cursor="c2"),
        ])

        assert client.search_assets(taken_after="2026-01-01T00:00:00.000Z") == {"a1"}
        assert client.session.post.call_count == 2

    def test_page_cap_raises_clear_error(self, monkeypatch):
        import immich_client
        monkeypatch.setattr(immich_client, "MAX_SEARCH_PAGES", 3)
        client = _client()
        client.session.post = Mock(side_effect=[
            _make_response([{"id": f"a{i}", "type": "IMAGE"}], next_cursor=f"c{i}") for i in range(10)
        ])

        with pytest.raises(RuntimeError, match="exceeded 3 pages"):
            client.search_assets(taken_after="2026-01-01T00:00:00.000Z")
        assert client.session.post.call_count == 3

    def test_page_size_capped_at_server_max(self):
        client = _client()
        client.session.post = Mock(side_effect=[_make_response([], next_cursor=None)])

        client.search_assets(taken_after="2026-01-01T00:00:00.000Z", page_size=5000)

        assert _payloads(client)[0]["size"] == 1000

    def test_type_filter_applied_across_pages(self):
        client = _client()
        client.session.post = Mock(side_effect=[
            _make_response([{"id": "i1", "type": "IMAGE"}, {"id": "v1", "type": "VIDEO"}], next_cursor="c1"),
            _make_response([{"id": "v2", "type": "VIDEO"}, {"id": "i2", "type": "IMAGE"}], next_cursor=None),
        ])

        assert client.search_assets(taken_after="2026-01-01T00:00:00.000Z") == {"i1", "i2"}


class TestSearchAssetsFilterPayload:
    """Filters are sent in the v4 `filter` object, never as deprecated top-level fields."""

    DEPRECATED_TOP_LEVEL = {
        "takenAfter", "takenBefore", "createdAfter", "createdBefore",
        "isFavorite", "make", "model", "personIds", "page",
    }

    def _search(self, **kwargs):
        client = _client()
        client.session.post = Mock(side_effect=[_make_response([], next_cursor=None)])
        client.search_assets(**kwargs)
        payload = _payloads(client)[0]
        assert not (self.DEPRECATED_TOP_LEVEL & payload.keys())
        search_filter = dict(payload["filter"])
        assert search_filter.pop("trashedAt") == {"eq": None}
        return search_filter

    def test_trash_excluded_on_every_page(self):
        """v4 filter searches include trash unless trashedAt is null is sent."""
        client = _client()
        client.session.post = Mock(side_effect=[
            _make_response([{"id": "a1", "type": "IMAGE"}], next_cursor="c1"),
            _make_response([{"id": "a2", "type": "IMAGE"}], next_cursor=None),
        ])
        client.search_assets(taken_after="2026-01-01T00:00:00.000Z")
        for payload in _payloads(client):
            assert payload["filter"]["trashedAt"] == {"eq": None}

    def test_caller_trashed_filter_wins(self):
        client = _client()
        client.session.post = Mock(side_effect=[_make_response([], next_cursor=None)])
        list(client._iter_search_assets({"trashedAt": {"ne": None}}))
        assert _payloads(client)[0]["filter"] == {"trashedAt": {"ne": None}}

    def test_taken_range_is_inclusive_date_filter(self):
        f = self._search(taken_after="2025-12-25T05:00:00.000Z", taken_before="2025-12-26T05:00:00.000Z")
        assert f == {"takenAt": {"gte": "2025-12-25T05:00:00.000Z", "lte": "2025-12-26T05:00:00.000Z"}}

    def test_created_range_open_ended(self):
        f = self._search(created_after="2026-01-04T00:00:00.000Z")
        assert f == {"createdAt": {"gte": "2026-01-04T00:00:00.000Z"}}

    def test_people_use_all_semantics(self):
        f = self._search(include_people_ids=["p1", "p2"])
        assert f == {"personIds": {"all": ["p1", "p2"]}}

    def test_favorite_and_camera(self):
        f = self._search(is_favorite=False, camera_make="Apple", camera_model="iPhone 15 Pro")
        assert f == {
            "isFavorite": {"eq": False},
            "make": {"eq": "Apple"},
            "model": {"eq": "iPhone 15 Pro"},
        }

    def test_no_criteria_sends_empty_filter(self):
        assert self._search() == {}


class TestGetAlbumAssets:
    """v4 album responses carry no asset list; album membership comes from search."""

    def test_searches_by_album_id_and_follows_cursor(self):
        client = _client()
        client.session.post = Mock(side_effect=[
            _make_response([{"id": "a1", "type": "IMAGE"}], next_cursor="c1"),
            _make_response([{"id": "a2", "type": "VIDEO"}], next_cursor=None),
        ])

        assert client.get_album_assets("album-1") == {"a1", "a2"}
        payloads = _payloads(client)
        assert payloads[0]["filter"] == {"trashedAt": {"eq": None}, "albumIds": {"any": ["album-1"]}}
        assert payloads[1]["cursor"] == "c1"


class TestGetAllPeoplePagination:
    """GET /people returns 500 per page by default; every page must be read."""

    @staticmethod
    def _people_response(people, has_next):
        response = Mock()
        response.raise_for_status = Mock()
        response.json.return_value = {
            "total": 3, "hidden": 0, "people": people, "hasNextPage": has_next,
        }
        return response

    def test_reads_every_page(self):
        client = _client()
        client.session.get = Mock(side_effect=[
            self._people_response([{"id": "p1", "name": "Oma"}, {"id": "p2", "name": "Opa"}], True),
            self._people_response([{"id": "p3", "name": "Ethan"}], False),
        ])

        people = client.get_all_people()

        assert [p["id"] for p in people] == ["p1", "p2", "p3"]
        pages = [call.kwargs["params"]["page"] for call in client.session.get.call_args_list]
        assert pages == [1, 2]

    def test_stops_once_total_reached(self):
        client = _client()
        client.session.get = Mock(side_effect=[
            self._people_response([{"id": "p1"}, {"id": "p2"}], True),
            self._people_response([{"id": "p3"}], True),
            self._people_response([{"id": "never"}], False),
        ])

        assert [p["id"] for p in client.get_all_people()] == ["p1", "p2", "p3"]
        assert client.session.get.call_count == 2

    def test_stops_on_empty_page_even_if_flag_set(self):
        client = _client()
        client.session.get = Mock(side_effect=[
            self._people_response([{"id": "p1", "name": "Oma"}], True),
            self._people_response([], True),
        ])

        assert [p["id"] for p in client.get_all_people()] == ["p1"]
        assert client.session.get.call_count == 2
