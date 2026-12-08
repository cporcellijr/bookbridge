"""#638: Discover Search finds ABS audiobooks by author and by series, not only by title."""

import base64
from unittest.mock import MagicMock

from src.api.api_clients import ABSClient
from src.services.audio_source_adapters import ABSAudioSourceAdapter


class Response:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code

    def json(self):
        return self._payload


def _item(item_id, title, author, series=""):
    """Minified library item, as the items endpoint returns it."""
    return {
        "id": item_id, "libraryId": "lib1", "mediaType": "book", "path": f"/audiobooks/{item_id}",
        "media": {"numAudioFiles": 3, "duration": 3600.0,
                  "metadata": {"title": title, "authorName": author, "seriesName": series}},
    }


def _series_book(item_id, title):
    """Book embedded in a search series hit: live ABS sends empty authors/series lists."""
    return {"id": item_id, "libraryId": "lib1", "mediaType": "book",
            "media": {"audioFiles": [{"ino": "1"}], "metadata": {"title": title, "authors": [], "series": []}}}


def _filter(group, entity_id):
    return f"{group}.{base64.b64encode(entity_id.encode()).decode()}"


def _client(search_payload, filtered=None):
    client = ABSClient(credentials={"ABS_ENABLED": "true", "ABS_SERVER": "http://abs.test", "ABS_KEY": "token"})
    filtered = filtered or {}

    def get(url, params=None, timeout=None):
        if url.endswith("/api/libraries"):
            return Response({"libraries": [{"id": "lib1", "name": "Audio", "mediaType": "book"}]})
        if url.endswith("/api/libraries/lib1/search"):
            return Response(search_payload)
        if url.endswith("/api/libraries/lib1/items") and params["filter"] in filtered:
            assert (params["minified"], params["limit"]) == (1, 0)
            return filtered[params["filter"]]
        raise AssertionError(f"unexpected GET {url} {params}")

    client.session.get = MagicMock(side_effect=get)
    client.get_cover_url = MagicMock(return_value="")
    return client


EMPTY = {"book": [], "narrators": [], "tags": [], "genres": [], "series": [], "authors": []}


def test_author_search_returns_the_authors_audiobooks():
    # Live ABS 2.x shape for an author-name query: no book hits, one author hit.
    client = _client(
        {**EMPTY, "authors": [{"id": "au1", "name": "Jane Author", "numBooks": 2}]},
        {_filter("authors", "au1"): Response({"results": [
            _item("b1", "Book One", "Jane Author"), _item("b2", "Book Two", "Jane Author")]})},
    )

    results = ABSAudioSourceAdapter(client).search("Author")

    assert [(r.source_id, r.authors) for r in results] == [("b1", "Jane Author"), ("b2", "Jane Author")]


def test_series_search_returns_the_series_books_once_with_their_authors():
    client = _client(
        {**EMPTY, "book": [{"libraryItem": _item("b1", "Book One", "Jane Author", "Example Saga #1")}],
         "series": [{"series": {"id": "s1", "name": "Example Saga"},
                     "books": [_series_book("b1", "Book One"), _series_book("b2", "Book Two")]}]},
        {_filter("series", "s1"): Response({"results": [
            _item("b1", "Book One", "Jane Author", "Example Saga #1"),
            _item("b2", "Book Two", "Jane Author", "Example Saga #2")]})},
    )

    results = ABSAudioSourceAdapter(client).search("Example Saga")

    assert [(r.source_id, r.authors, r.series_name, r.series_sequence) for r in results] == [
        ("b1", "Jane Author", "Example Saga", 1.0), ("b2", "Jane Author", "Example Saga", 2.0)]


def test_strict_search_stays_on_book_hits():
    client = _client({**EMPTY, "authors": [{"id": "au1", "name": "Jane Author"}]})

    assert client.search_audiobooks("Author", strict=True) == []


def test_failed_filter_lookup_keeps_other_hits():
    client = _client({**EMPTY, "book": [{"libraryItem": _item("b1", "Book One", "X")}],
                      "authors": [{"id": "au-missing", "name": "X"}]},
                     {_filter("authors", "au-missing"): Response({}, 500)})

    assert [i["id"] for i in client.search_audiobooks("X")] == ["b1"]
