"""#638: Discover Search finds ABS audiobooks by author and by series, not only by title."""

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
    return {
        "id": item_id, "libraryId": "lib1", "mediaType": "book", "path": f"/audiobooks/{item_id}",
        "media": {"numAudioFiles": 3, "duration": 3600.0,
                  "metadata": {"title": title, "authorName": author, "seriesName": series}},
    }


def _client(search_payload, author_items=None):
    client = ABSClient(credentials={"ABS_ENABLED": "true", "ABS_SERVER": "http://abs.test", "ABS_KEY": "token"})

    def get(url, params=None, timeout=None):
        if url.endswith("/api/libraries"):
            return Response({"libraries": [{"id": "lib1", "name": "Audio", "mediaType": "book"}]})
        if url.endswith("/api/libraries/lib1/search"):
            return Response(search_payload)
        if url.endswith("/api/authors/au1"):
            assert params == {"include": "items", "library": "lib1"}
            return Response({"id": "au1", "libraryItems": author_items or []})
        raise AssertionError(f"unexpected GET {url}")

    client.session.get = MagicMock(side_effect=get)
    client.get_cover_url = MagicMock(return_value="")
    return client


EMPTY = {"book": [], "narrators": [], "tags": [], "genres": [], "series": [], "authors": []}


def test_author_search_returns_the_authors_audiobooks():
    # Live ABS 2.x shape for an author-name query: no book hits, one author hit.
    client = _client(
        {**EMPTY, "authors": [{"id": "au1", "name": "Jane Author", "numBooks": 2}]},
        author_items=[_item("b1", "Book One", "Jane Author"), _item("b2", "Book Two", "Jane Author")],
    )

    results = ABSAudioSourceAdapter(client).search("Author")

    assert [(r.source_id, r.authors) for r in results] == [("b1", "Jane Author"), ("b2", "Jane Author")]


def test_series_search_returns_the_series_books_once():
    book = _item("b1", "Book One", "Jane Author", "Example Saga #1")
    client = _client({**EMPTY, "book": [{"libraryItem": book}],
                      "series": [{"series": {"id": "s1", "name": "Example Saga"},
                                  "books": [book, _item("b2", "Book Two", "Jane Author")]}]})

    results = ABSAudioSourceAdapter(client).search("Example Saga")

    assert [r.source_id for r in results] == ["b1", "b2"]


def test_strict_search_stays_on_book_hits():
    client = _client({**EMPTY, "authors": [{"id": "au1", "name": "Jane Author"}]},
                     author_items=[_item("b1", "Book One", "Jane Author")])

    assert client.search_audiobooks("Author", strict=True) == []


def test_failed_author_lookup_keeps_other_hits():
    client = _client({**EMPTY, "book": [{"libraryItem": _item("b1", "Book One", "X")}],
                      "authors": [{"id": "au-missing", "name": "X"}]})
    base_get = client.session.get.side_effect
    client.session.get.side_effect = lambda url, **kw: (
        Response({}, 404) if url.endswith("/api/authors/au-missing") else base_get(url, **kw))

    assert [i["id"] for i in client.search_audiobooks("X")] == ["b1"]
