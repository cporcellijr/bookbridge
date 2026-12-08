"""Typed-search matching against BookOrbit's cached listing.

BookOrbit's own search wants the words as one phrase from one field, so a search
like "bruce sentar dungeon 302" (author + title + number) came back empty on the
live library while the book was in the cache. The word matcher fills that gap for
searches a person types; automatic pairing never opts in.
"""

import os
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import flask

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from src.api.bookorbit_client import BookOrbitClient
from src.utils.string_utils import catalog_search_score, isbn13

_FIELDS = ("Dungeon Diving 302", "", "Bruce Sentar", "Dungeon Diving", "10")


def test_author_title_and_number_in_any_order_match():
    assert catalog_search_score("bruce sentar dungeon 302", *_FIELDS) == 1.0
    assert catalog_search_score("302 dungeon sentar", *_FIELDS) == 1.0


def test_numbers_match_only_whole():
    assert catalog_search_score("dungeon 3", *_FIELDS) == 0.0
    assert catalog_search_score("dungeon diving 10", *_FIELDS) == 1.0  # series number


def test_partial_words_and_typos_match_but_rank_below_exact():
    partial = catalog_search_score("dung sent", *_FIELDS)
    typo = catalog_search_score("sentr dungen", *_FIELDS)
    assert 0 < typo < partial < 1.0


def test_every_word_must_match():
    assert catalog_search_score("bruce sentar dragon", *_FIELDS) == 0.0
    assert catalog_search_score("", *_FIELDS) == 0.0


def test_punctuation_and_apostrophes_are_ignored():
    assert catalog_search_score("dragons justice", "Dragon's Justice 2") == 1.0
    assert catalog_search_score("dungeon-diving: 302", *_FIELDS) == 1.0


def test_isbn_searches_match_only_that_isbn():
    assert catalog_search_score("978-1-7054-8382-4", *_FIELDS, isbn="9781705483824") == 1.0
    assert catalog_search_score("9781705483824", *_FIELDS, isbn="9798362797218") == 0.0
    assert isbn13("0-306-40615-2") == "9780306406157"
    assert catalog_search_score("0306406152", "Other", isbn="9780306406157") == 1.0
    assert isbn13("1984") == ""


def _client_with_cached_book():
    client = BookOrbitClient()
    row = {
        "id": 77, "title": "Dungeon Diving 302", "authors": [{"name": "Bruce Sentar"}],
        "seriesName": "Dungeon Diving", "seriesIndex": "10", "isbn13": "9781705483824",
        "files": [{"id": 5, "format": "epub", "filename": "Dungeon Diving 302.epub"},
                  {"id": 6, "format": "m4b", "filename": "Dungeon Diving 302.m4b"}],
    }
    info = client._build_light_info(row)
    client._book_cache = {77: info}
    client._cache_timestamp = 9e12  # keep _ensure_cache from refreshing
    client._search_raw = MagicMock(return_value=[])  # BookOrbit's live answer to this query
    client._enrich_ebook = lambda book_id, light: {"id": book_id, "title": light["title"]}
    client.get_audiobook_info = MagicMock(return_value={"tracks": []})
    client.get_book_detail = MagicMock(return_value={})
    return client


def test_cached_listing_keeps_isbn_for_search():
    assert _client_with_cached_book()._book_cache[77]["isbn13"] == "9781705483824"


def test_fuzzy_ebook_search_finds_what_bookorbit_search_misses():
    client = _client_with_cached_book()
    assert client.search_ebooks("bruce sentar dungeon 302") == []
    assert [b["id"] for b in client.search_ebooks("bruce sentar dungeon 302", fuzzy=True)] == [77]
    assert [b["id"] for b in client.search_ebooks("9781705483824", fuzzy=True)] == [77]


def test_fuzzy_audiobook_search_finds_what_bookorbit_search_misses():
    client = _client_with_cached_book()
    assert client.search_audiobooks("bruce sentar dungeon 302") == []
    assert [b["id"] for b in client.search_audiobooks("bruce sentar dungeon 302", fuzzy=True)] == [77]


def test_strict_search_ignores_fuzzy():
    """Acquisition and pairing verification use strict; word matches never widen it."""
    client = _client_with_cached_book()
    assert client.search_ebooks("bruce sentar dungeon 302", strict=True, fuzzy=True) == []
    assert client.search_audiobooks("bruce sentar dungeon 302", strict=True, fuzzy=True) == []


def test_server_hits_stay_first_and_are_not_repeated():
    client = _client_with_cached_book()
    client._search_raw = MagicMock(return_value=[
        {"id": 77, "title": "Dungeon Diving 302", "authors": "Bruce Sentar", "formats": ["epub"]},
    ])
    assert [b["id"] for b in client.search_ebooks("dungeon diving", fuzzy=True)] == [77]


def _client_with_trailer_and_thriller():
    client = _client_with_cached_book()
    for book_id, title, subtitle in ((80, "Trailer Park Elves", ""), (81, "Black Swan", "A Thriller")):
        client._book_cache[book_id] = client._build_light_info({
            "id": book_id, "title": title, "subtitle": subtitle, "authors": [{"name": "Someone"}],
            "files": [{"id": book_id * 10, "format": "epub", "filename": f"{title}.epub"}],
        })
    return client


def test_word_search_does_not_add_typo_lookalikes():
    """Searching "trailer" listed every "A Thriller" next to the Trailer Park books."""
    client = _client_with_trailer_and_thriller()
    assert [b["id"] for b in client.search_ebooks("trailer", fuzzy=True)] == [80]


def test_typos_still_match_when_nothing_matches_as_typed():
    client = _client_with_trailer_and_thriller()
    assert [b["id"] for b in client.search_ebooks("sentr dungen 302", fuzzy=True)] == [77]
    assert [b["id"] for b in client.search_ebooks("thrillr", fuzzy=True)] == [81]


def _unconfigured():
    return MagicMock(is_configured=MagicMock(return_value=False))


def test_forge_searches_opt_bookorbit_into_word_matching():
    from src.web.routes import forge

    bookorbit = MagicMock()
    bookorbit.is_configured.return_value = True
    bookorbit.search_ebooks.return_value = []
    bookorbit.search_audiobooks.return_value = []
    clients = SimpleNamespace(
        booklore_client=_unconfigured(), bookorbit_client=bookorbit, kavita_client=_unconfigured(),
        bookfusion_client=_unconfigured(), abs_client=_unconfigured(), cwa_client=_unconfigured(),
    )
    app = flask.Flask(__name__)
    with patch("src.web_server.uc", return_value=clients), \
            app.test_request_context("/?q=bruce sentar dungeon 302"):
        forge.forge_search_text()
        forge.forge_search_audio()
    bookorbit.search_ebooks.assert_called_once_with("bruce sentar dungeon 302", fuzzy=True)
    bookorbit.search_audiobooks.assert_called_once_with("bruce sentar dungeon 302", fuzzy=True)
