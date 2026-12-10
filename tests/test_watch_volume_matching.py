"""Saved Phase 3 and 4B evidence; no provider requests or live data."""
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

import src.web_server  # noqa: F401
from src.services.suggestions_service import SuggestionsService
from src.services.acquisition_service import AcquisitionService
from src.services.shelf_watch_service import ShelfWatchService
from src.api.bookorbit_client import BookOrbitClient
from src.services.audio_source_adapters import BookOrbitAudioSourceAdapter
from src.services.ebook_discovery import _audio_pool_fingerprint
from src.web import suggestions_audio_catalog


def service():
    return SuggestionsService(
        database_service=MagicMock(), container=MagicMock(), manager=MagicMock(),
        get_audiobooks_conditionally=MagicMock(side_effect=AssertionError("provider call")),
        get_searchable_ebooks=MagicMock(side_effect=AssertionError("provider call")),
        audiobook_matches_search=lambda _ab, _q: False,
        get_abs_author=lambda _ab: "", logger=MagicMock(),
    )


def audio(id_, title, author, subtitle="", series="", sequence=None):
    return {
        "audio_source": "BookOrbit", "audio_source_id": str(id_),
        "bridge_key": f"bookorbit:{id_}", "audio_title": title,
        "audio_author": author, "audio_subtitle": subtitle,
        "audio_series_name": series or None, "audio_series_sequence": sequence,
        "audio_series": f"{series} #{sequence}" if series and sequence is not None else "",
    }


AUTHOR = "Virgil Knightley"
ESOTERICA = [
    audio(5387, "Esoterica", AUTHOR, "Part 1: Liam's Awakening", "Esoterica Chronicles", 1),
    audio(5388, "Esoterica", AUTHOR, "Part 2: Esoterica Chronicles", "Esoterica Chronicles", 2),
    audio(5391, "Esoterica", AUTHOR, "Part 3: Esoterica Chronicles, Book 3", "Esoterica Chronicles", 3),
    audio(5389, "Esoterica", AUTHOR, "Part 4: Esoterica Chronicles, Book 4", "Esoterica Chronicles", 4),
    audio(5407, "Fertile Valley 1", AUTHOR),
    audio(5861, "Coven King 1", AUTHOR),
]

CASES = {
    "esoterica": ("Esoterica 1", AUTHOR, ESOTERICA),
    "single": ("Dear Edward", "Ann Napolitano", [audio(1, "Dear Edward", "Ann Napolitano")]),
    "unnumbered": ("Esoterica", AUTHOR, ESOTERICA[:4]),
    "other_author": ("Dear Edward", "Ann Napolitano", [audio(1, "Dear Edward", "Jane Doe")]),
    "edition": ("Master Class 4", "Annabelle Hawthorne", [
        audio(1, "Master Class 4 (Unabridged)", "Annabelle Hawthorne"),
        audio(2, "Master Class 4 (Dramatized Adaptation)", "Annabelle Hawthorne"),
    ]),
    "missing_volume": ("Esoterica 1", AUTHOR, [audio(1, "Esoterica", AUTHOR)]),
    "unrelated_series": ("Esoterica 1", AUTHOR, [
        audio(1, "Esoterica", AUTHOR, series="Knightley Universe", sequence=7),
    ]),
    "subtitle_only": ("Esoterica 1", AUTHOR, [
        audio(1, "Esoterica", AUTHOR, "Book 1"),
        audio(2, "Esoterica", AUTHOR, "Book 2"),
    ]),
    "series_only": ("Esoterica 1", AUTHOR, [
        audio(1, "Esoterica", AUTHOR, series="Esoterica Chronicles", sequence=1),
        audio(2, "Esoterica", AUTHOR, series="Esoterica Chronicles", sequence=2),
    ]),
}


def scores(case, *, structured_volume=True):
    title, author, candidates = CASES[case]
    svc = service()
    anchor = {"title": title, "author": author, "source": "BookOrbit", "source_id": "2680"}
    pool = svc._build_audiobook_candidate_pool(candidates)
    watch = (svc.scan_ebook_candidates(anchor, pool, structured_volume=structured_volume) or {}).get("matches", [])
    ebooks = svc._prepare_candidate_pool([SimpleNamespace(
        title=title, authors=author, name=f"{title}.epub", source="BookOrbit",
        source_id="2680", path=None,
    )])
    discover = {}
    for ab in candidates:
        matches = (svc._scan_single_audiobook(ab, ebooks) or {}).get("matches", [])
        discover[ab["audio_source_id"]] = matches[0]["score"] if matches else None
    return {m["audio_source_id"]: m["score"] for m in watch}, discover


# Scores captured on b4d49f46 before changing any matching code.
BASELINE = {
    "esoterica": ({"5387": 89.0, "5388": 89.0, "5391": 89.0, "5389": 89.0, "5407": 61.1, "5861": 60.4},
                 {"5387": 93.0, "5388": 89.0, "5391": None, "5389": None, "5407": None, "5861": None}),
    "single": ({"1": 100.0}, {"1": 100.0}),
    "unnumbered": (dict.fromkeys(("5387", "5388", "5391", "5389"), 100.0),
                   dict.fromkeys(("5387", "5388", "5391", "5389"), 100.0)),
    "other_author": ({"1": 70.0}, {"1": 70.0}),
    "edition": ({"1": 100.0, "2": 100.0}, {"1": 100.0, "2": 100.0}),
    "missing_volume": ({"1": 89.0}, {"1": 89.0}),
    "unrelated_series": ({"1": 89.0}, {"1": 89.0}),
    "subtitle_only": ({"1": 89.0, "2": 89.0}, {"1": 93.0, "2": None}),
    "series_only": ({"1": 89.0, "2": 89.0}, {"1": 93.0, "2": 89.0}),
}


EXPECTED_WATCH = {
    **{case: watch for case, (watch, _) in BASELINE.items()},
    "esoterica": {"5387": 89.0, "5407": 61.1, "5861": 60.4},
    "subtitle_only": {"1": 89.0},
    "series_only": {"1": 89.0},
}


@pytest.mark.parametrize("case", CASES)
def test_saved_score_fixture(case):
    assert scores(case, structured_volume=False) == BASELINE[case]
    watch, discover = scores(case)
    assert watch == EXPECTED_WATCH[case]
    assert discover == BASELINE[case][1]


def test_pool_keeps_subtitle_without_provider_lookup():
    svc = service()
    candidate = svc._build_audiobook_candidate_pool(ESOTERICA)[0]
    assert candidate["audio_subtitle"] == "Part 1: Liam's Awakening"
    assert candidate["audio_series_sequence"] == 1


def test_esoterica_ranks_correct_volume_but_remains_a_suggestion(monkeypatch):
    monkeypatch.delenv("BOOKORBIT_SHELF_WATCH_THRESHOLD", raising=False)
    svc = service()
    pool = svc._build_audiobook_candidate_pool(ESOTERICA)
    shelf = ShelfWatchService(MagicMock(), MagicMock(), MagicMock(),
                              source_name="BookOrbit", env_prefix="BOOKORBIT")
    shelf._same_entry_audio_match = MagicMock(return_value=None)
    shelf._get_suggestions_service = lambda: svc
    shelf._create_pending_suggestion = MagicMock(return_value=True)
    shelf._create_audio_mapping_and_move = MagicMock()
    outcome = shelf._process_one_book(
        {"title": "Esoterica 1", "authors": AUTHOR}, "Esoterica 1.epub", "2680",
        pool, shelf._threshold(), "Up Next", "Kobo",
    )
    assert outcome == "suggested"
    matches = shelf._create_pending_suggestion.call_args.args[3]
    assert [m["audio_source_id"] for m in matches] == ["5387", "5407", "5861"]
    assert shelf._unique_top(matches, "Esoterica 1.epub", "test")
    shelf._create_audio_mapping_and_move.assert_not_called()


def test_unnumbered_ebook_stays_ambiguous(monkeypatch):
    monkeypatch.delenv("BOOKORBIT_SHELF_WATCH_THRESHOLD", raising=False)
    svc = service()
    shelf = ShelfWatchService(MagicMock(), MagicMock(), MagicMock(),
                              source_name="BookOrbit", env_prefix="BOOKORBIT")
    shelf._same_entry_audio_match = MagicMock(return_value=None)
    shelf._get_suggestions_service = lambda: svc
    shelf._create_pending_suggestion = MagicMock(return_value=True)
    shelf._create_audio_mapping_and_move = MagicMock()
    outcome = shelf._process_one_book(
        {"title": "Esoterica", "authors": AUTHOR}, "Esoterica.epub", "2680",
        svc._build_audiobook_candidate_pool(ESOTERICA[:4]), shelf._threshold(), "Up Next", "Kobo",
    )
    assert outcome == "suggested"
    assert len(shelf._create_pending_suggestion.call_args.args[3]) == 4
    shelf._create_audio_mapping_and_move.assert_not_called()


@pytest.mark.parametrize("reading", [False, True])
def test_watch_passes_ebook_series_metadata(reading):
    svc = service()
    shelf = ShelfWatchService(MagicMock(), MagicMock(), MagicMock(),
                              source_name="BookOrbit", env_prefix="BOOKORBIT")
    shelf._same_entry_audio_match = MagicMock(return_value=None)
    shelf._get_suggestions_service = lambda: svc
    shelf._create_audio_mapping_and_move = MagicMock()
    shelf._create_ebook_only_and_move = MagicMock()
    shelf._create_pending_suggestion = MagicMock(return_value=True)
    ebook = {"title": "Esoterica", "authors": AUTHOR,
             "seriesName": "Esoterica Chronicles", "seriesIndex": 1}
    pool = svc._build_audiobook_candidate_pool(ESOTERICA[:4])
    if reading:
        outcome = shelf._process_one_reading_book(ebook, "Esoterica.epub", "2680", pool)
    else:
        outcome = shelf._process_one_book(
            ebook, "Esoterica.epub", "2680", pool, 95, "Up Next", "Kobo")
    assert outcome == "suggested"
    assert [m["audio_source_id"] for m in shelf._create_pending_suggestion.call_args.args[3]] == ["5387"]
    shelf._create_audio_mapping_and_move.assert_not_called()


def test_series_label_fallback_survives_pool_preparation():
    svc = service()
    candidate = audio(2, "Esoterica", AUTHOR)
    candidate["audio_series"] = "Esoterica Chronicles #2"
    pool = svc._build_audiobook_candidate_pool([candidate])
    anchor = {"title": "Esoterica 1", "author": AUTHOR}
    assert svc.scan_ebook_candidates(anchor, pool, structured_volume=False)["matches"][0]["score"] == 89
    assert svc.scan_ebook_candidates(anchor, pool) is None


def test_same_folder_does_not_override_conflicting_subtitle():
    svc = service()
    pool = svc._build_audiobook_candidate_pool([
        {**audio(2, "Esoterica", AUTHOR, "Book 2"), "audio_path": "/books/esoterica/audio.m4b"},
    ])
    anchor = {"title": "Esoterica 1", "author": AUTHOR, "path": "/books/esoterica/book.epub"}
    assert svc.scan_ebook_candidates(anchor, pool, structured_volume=False)["matches"][0]["score"] == 100
    assert svc.scan_ebook_candidates(anchor, pool) is None


def test_acquisition_conflicting_arrival_never_auto_pairs():
    svc = service()
    shelf = ShelfWatchService(MagicMock(), MagicMock(), MagicMock(),
                              source_name="BookOrbit", env_prefix="BOOKORBIT")
    shelf._build_candidate_pool = lambda _client: svc._build_audiobook_candidate_pool(ESOTERICA[:2])
    shelf._get_suggestions_service = lambda: svc
    shelf._threshold = lambda: 95
    shelf._create_pending_suggestion = MagicMock(return_value=True)
    acquisition = AcquisitionService(MagicMock(), MagicMock(), shelf)
    acquisition._auto_pair = MagicMock()
    row = {"id": 1, "media_kind": "audiobook", "title": "Esoterica", "authors": AUTHOR,
           "partner_source": "BookOrbit", "partner_source_id": "2680", "partner_filename": "Esoterica.epub",
           "series_name": "Esoterica Chronicles", "series_index": 1}
    candidates = [{"id": 5387}, {"id": 5388}]
    # The correct volume is newly unique at 100, but acquisition previously saw a tie.
    assert acquisition._hand_off(1, row, MagicMock(), candidates) == "review"
    acquisition._auto_pair.assert_not_called()
    assert [m["audio_source_id"] for m in shelf._create_pending_suggestion.call_args.args[3]] == ["5387"]
    assert shelf._create_pending_suggestion.call_args.kwargs["volume_conflicts_excluded"] == 1
    # If only the wrong arrival is eligible, never pair it.
    assert acquisition._hand_off(1, row, MagicMock(), [{"id": 5388}]) is None
    acquisition._auto_pair.assert_not_called()


def test_acquisition_cannot_auto_pair_after_skipping_an_earlier_legacy_anchor():
    svc = service()
    shelf = ShelfWatchService(MagicMock(), MagicMock(), MagicMock(),
                              source_name="BookOrbit", env_prefix="BOOKORBIT")
    shelf._build_candidate_pool = lambda _client: svc._build_audiobook_candidate_pool(ESOTERICA[:1])
    shelf._get_suggestions_service = lambda: svc
    shelf._threshold = lambda: 95
    shelf._create_pending_suggestion = MagicMock(return_value=True)
    acquisition = AcquisitionService(MagicMock(), MagicMock(), shelf)
    acquisition._auto_pair = MagicMock()
    row = {"id": 1, "media_kind": "ebook", "title": "Esoterica", "authors": AUTHOR,
           "partner_source": "BookOrbit", "partner_source_id": "5387"}
    candidates = [
        {"id": 2681, "title": "Esoterica", "authors": AUTHOR, "fileName": "wrong.epub",
         "seriesName": "Esoterica Chronicles", "seriesIndex": 2},
        {"id": 2680, "title": "Esoterica", "authors": AUTHOR, "fileName": "correct.epub",
         "seriesName": "Esoterica Chronicles", "seriesIndex": 1},
    ]
    # The earlier candidate had a legacy match; do not newly auto-pair a later ebook.
    assert acquisition._hand_off(1, row, MagicMock(), candidates) == "review"
    acquisition._auto_pair.assert_not_called()
    assert shelf._create_pending_suggestion.call_args.args[2] == "2680"


def test_acquisition_dismissed_unchanged_earlier_suggestion_does_not_block_later_pair():
    svc = service()
    shelf = ShelfWatchService(MagicMock(), MagicMock(), MagicMock(),
                              source_name="BookOrbit", env_prefix="BOOKORBIT")
    shelf._build_candidate_pool = lambda _client: svc._build_audiobook_candidate_pool(ESOTERICA[:1])
    shelf._get_suggestions_service = lambda: svc
    shelf._threshold = lambda: 95
    shelf._create_pending_suggestion = MagicMock(return_value=False)
    acquisition = AcquisitionService(MagicMock(), MagicMock(), shelf)
    acquisition._auto_pair = MagicMock(return_value={"status": "paired"})
    row = {"id": 1, "media_kind": "ebook", "title": "Esoterica", "authors": AUTHOR,
           "partner_source": "BookOrbit", "partner_source_id": "5387"}
    candidates = [
        {"id": 2681, "title": "Esoterica 1", "authors": AUTHOR, "fileName": "review.epub"},
        {"id": 2680, "title": "Esoterica", "authors": AUTHOR, "fileName": "exact.epub"},
    ]
    assert acquisition._hand_off(1, row, MagicMock(), candidates) == {"status": "paired"}
    assert shelf._create_pending_suggestion.call_args.args[2] == "2681"
    assert acquisition._auto_pair.call_args.args[5] == "2680"


def test_unrelated_ebook_series_index_does_not_override_audio_title_volume():
    svc = service()
    pool = svc._build_audiobook_candidate_pool([audio(1, "Esoterica 1", AUTHOR)])
    anchor = {"title": "Esoterica", "author": AUTHOR,
              "series_name": "Knightley Universe", "series_sequence": 7}
    assert svc.scan_ebook_candidates(anchor, pool, structured_volume=False)["matches"][0]["score"] == 89
    assert svc.scan_ebook_candidates(anchor, pool)["matches"][0]["score"] == 89


@pytest.mark.parametrize("sequence", ["1", "unknown", None])
def test_equal_or_missing_structured_sequence_is_not_a_conflict(sequence):
    svc = service()
    pool = svc._build_audiobook_candidate_pool([
        audio(1, "Esoterica", AUTHOR, series="Esoterica Chronicles", sequence=sequence),
    ])
    result = svc.scan_ebook_candidates({
        "title": "Esoterica", "author": AUTHOR,
        "series_name": "Esoterica Chronicles", "series_sequence": 1,
    }, pool)
    assert result["matches"][0]["score"] == 100



# Phase 4B: use the actual client projections, not pre-enriched audio dictionaries.


def _phase4b_raw_audio(id_, title, author, subtitle="", series="", sequence=None):
    return {"id": id_, "title": title, "authors": [{"name": author}],
            "subtitle": subtitle, "seriesName": series, "seriesIndex": sequence,
            "files": [{"id": id_ + 10000, "format": "m4b", "role": "primary"}]}


def _phase4b_audio_records(client, rows):
    response = MagicMock(status_code=201)
    response.json.return_value = {"items": rows, "total": len(rows)}
    adapter = BookOrbitAudioSourceAdapter(client, Path("."))
    with patch.object(client, "is_configured", return_value=True), \
         patch.object(client, "_make_request", return_value=response) as request, \
         patch.object(client, "get_book_detail", side_effect=AssertionError("detail request")) as detail:
        listing = client.search_audiobooks("")
        results = adapter.search("")
        with patch.object(suggestions_audio_catalog, "get_searchable_audiobooks", return_value=results):
            records = suggestions_audio_catalog.get_suggestion_audiobooks()
        request.assert_called_once_with("POST", "/api/v1/books/query",
                                        {"pagination": {"page": 0, "size": 200}})
        detail.assert_not_called()
    return listing, records


def _phase4b_card(client, title, author, series=None, sequence=None, *, reading=False):
    raw = {"id": 2680, "title": title, "authors": [{"name": author}], "readingProgress": 10}
    detail = {**raw, "seriesName": series, "seriesIndex": sequence,
              "files": [{"id": 99, "format": "epub", "filename": "book.epub", "role": "primary"}]}
    response = MagicMock(status_code=200)
    response.json.return_value = {"books" if reading else "items": [raw]}
    with patch.object(client, "_get_collection_id", return_value=1), \
         patch.object(client, "_make_request", return_value=response) as request, \
         patch.object(client, "get_book_detail", return_value=detail) as get_detail:
        cards = (client.list_continue_reading_books() if reading
                 else client.list_books_on_shelf("Up Next"))
        get_detail.assert_called_once_with(2680)
        assert request.call_count == 1
    return cards[0]


PHASE4B_CASES = {
    "volume": ("Sorcerer 1", "D. Kensington", "Sorcerer", 1, [
        _phase4b_raw_audio(1, "Sorcerer", "D. Kensington", "Book 1", "Sorcerer", 1),
        _phase4b_raw_audio(2, "Sorcerer", "D. Kensington", "Book 2", "Sorcerer", 2),
    ]),
    "tagline": ("A Long Journey", "A. Author", None, None, [
        _phase4b_raw_audio(1, "A Long Journey", "A. Author", "A Novel of Hope"),
    ]),
    "edition_subtitle": ("A Long Journey", "A. Author", None, None, [
        _phase4b_raw_audio(1, "A Long Journey", "A. Author", "(Unabridged)"),
    ]),
    "single": ("Dear Edward", "Ann Napolitano", None, None, [
        _phase4b_raw_audio(1, "Dear Edward", "Ann Napolitano"),
    ]),
    "esoterica": ("Esoterica 1", AUTHOR, "Esoterica Chronicles", 1, [
        _phase4b_raw_audio(int(a["audio_source_id"]), a["audio_title"], AUTHOR,
                           a["audio_subtitle"], a["audio_series_name"], a["audio_series_sequence"])
        for a in ESOTERICA[:4]
    ]),
    "warlock": ("Warlock", "Daniel Kensington", "Warlock", 1, [
        _phase4b_raw_audio(1, "Warlock", "Daniel Kensington", "Book One", "Warlock", 1),
        _phase4b_raw_audio(2, "Warlock", "Daniel Kensington", "Book Two", "Warlock", 2),
    ]),
    "nevermore": ("Nevermore", "A. Author", "Echoes", 1, [
        _phase4b_raw_audio(1, "Nevermore: Echoes, Book 1 (Unabridged)", "A. Author",
                           "Echoes, Book 1", "Echoes", 1),
    ]),
    "unnumbered": ("Esoterica", AUTHOR, None, None, [
        _phase4b_raw_audio(int(a["audio_source_id"]), a["audio_title"], AUTHOR,
                           a["audio_subtitle"], a["audio_series_name"], a["audio_series_sequence"])
        for a in ESOTERICA[:4]
    ]),
}


def _phase4b_scores(case):
    title, author, series, sequence, rows = PHASE4B_CASES[case]
    client = BookOrbitClient()
    _, records = _phase4b_audio_records(client, rows)
    card = _phase4b_card(client, title, author, series, sequence)
    svc = service()
    pool = svc._build_audiobook_candidate_pool(records)
    shelf = ShelfWatchService(MagicMock(), MagicMock(), MagicMock(),
                              source_name="BookOrbit", env_prefix="BOOKORBIT")
    shelf._same_entry_audio_match = MagicMock(return_value=None)
    shelf._get_suggestions_service = lambda: svc
    shelf._create_pending_suggestion = MagicMock(return_value=True)
    shelf._create_audio_mapping_and_move = MagicMock()
    shelf._create_ebook_only_and_move = MagicMock()
    with patch.object(svc, "_scan_single_ebook", wraps=svc._scan_single_ebook) as scan:
        outcome = shelf._process_one_book(card, card["fileName"], "2680", pool, 95, "Up Next", "Kobo")
    anchor = scan.call_args.args[0]
    watch = svc.scan_ebook_candidates(anchor, pool) or {}
    # Discover Pairs classifies in the ebook->audio direction without the Phase 3 filter.
    discover = svc.scan_ebook_candidates(anchor, pool, structured_volume=False) or {}
    ebooks = svc._prepare_candidate_pool([SimpleNamespace(
        title=title, authors=author, name=f"{title}.epub", source="BookOrbit",
        source_id="2680", path=None,
    )])
    reverse = {}
    for ab in records:
        matches = (svc._scan_single_audiobook(ab, ebooks) or {}).get("matches", [])
        reverse[ab["audio_source_id"]] = matches[0]["score"] if matches else None
    old_pool = [dict(candidate, audio_subtitle="") for candidate in pool]
    return ({m["audio_source_id"]: m["score"] for m in watch.get("matches", [])},
            {m["audio_source_id"]: m["score"] for m in discover.get("matches", [])},
            reverse, outcome, _audio_pool_fingerprint(pool) != _audio_pool_fingerprint(old_pool))


# Captured on 89fed5c4, before either projection changed.
_ONE = {"1": 100.0}
_FOUR = dict.fromkeys(("5387", "5388", "5391", "5389"), 100.0)
_ESOTERICA_LEGACY = dict.fromkeys(_FOUR, 89.0)
PHASE4B_BASELINE = {
    "volume": ({"1": 89.0}, {"1": 89.0, "2": 89.0}, {"1": 89.0, "2": 89.0}, "suggested"),
    "tagline": (_ONE, _ONE, _ONE, "auto_matched"),
    "edition_subtitle": (_ONE, _ONE, _ONE, "auto_matched"),
    "single": (_ONE, _ONE, _ONE, "auto_matched"),
    "esoterica": ({"5387": 89.0}, _ESOTERICA_LEGACY,
                  {**_ESOTERICA_LEGACY, "5387": 93.0}, "suggested"),
    "warlock": ({"1": 100.0, "2": 100.0}, {"1": 100.0, "2": 100.0},
                {"1": 100.0, "2": 100.0}, "suggested"),
    "nevermore": ({"1": 89.0}, {"1": 89.0}, {"1": 89.0}, "suggested"),
    "unnumbered": (_FOUR, _FOUR, _FOUR, "suggested"),
}


@pytest.mark.parametrize("case", PHASE4B_CASES)
def test_phase4b_score_snapshot(case):
    watch, discover, reverse, outcome, fingerprint_changed = _phase4b_scores(case)
    old_watch, old_discover, old_reverse, old_outcome = PHASE4B_BASELINE[case]
    assert watch == ({"1": 100.0} if case == "warlock" else old_watch)
    assert discover == old_discover
    # Existing reverse matcher now sees Book N credits: reject known conflicts,
    # improve the matching numbered title, and cap unconfirmed volumes.
    assert reverse == {
        "volume": {"1": 92.2, "2": None},
        "esoterica": {"5387": 93.0, "5388": 89.0, "5391": None, "5389": None},
        "warlock": {"1": 89.0, "2": 89.0},
    }.get(case, old_reverse)
    assert outcome == old_outcome
    assert fingerprint_changed == (case != "single")


def test_phase4b_cached_subtitle_reaches_audio_pool_without_more_requests():
    rows = [
        _phase4b_raw_audio(1, "Sorcerer", "D. Kensington", "Book 1"),
        _phase4b_raw_audio(2, "Single", "D. Kensington"),
    ]
    listing, records = _phase4b_audio_records(BookOrbitClient(), rows)
    assert [row["subtitle"] for row in listing] == ["Book 1", ""]
    pool = service()._build_audiobook_candidate_pool(records)
    assert [row["audio_subtitle"] for row in pool] == ["Book 1", ""]


@pytest.mark.parametrize("reading", [False, True])
@pytest.mark.parametrize("sequence", [0, 1, None])
def test_phase4b_card_series_reaches_watch_anchor(reading, sequence):
    client = BookOrbitClient()
    series = "Esoterica Chronicles" if sequence is not None else None
    card = _phase4b_card(client, "Esoterica", AUTHOR, series, sequence, reading=reading)
    assert card["seriesName"] == series
    assert card["seriesIndex"] == sequence
    shelf = ShelfWatchService(MagicMock(), MagicMock(), MagicMock(),
                              source_name="BookOrbit", env_prefix="BOOKORBIT")
    svc = service()
    shelf._get_suggestions_service = lambda: svc
    shelf._same_entry_audio_match = MagicMock(return_value=None)
    shelf._create_pending_suggestion = MagicMock(return_value=True)
    shelf._create_audio_mapping_and_move = MagicMock()
    shelf._create_ebook_only_and_move = MagicMock()
    _, records = _phase4b_audio_records(client, PHASE4B_CASES["esoterica"][4])
    pool = svc._build_audiobook_candidate_pool(records)
    with patch.object(svc, "_scan_single_ebook", wraps=svc._scan_single_ebook) as scan:
        if reading:
            outcome = shelf._process_one_reading_book(card, card["fileName"], "2680", pool)
        else:
            outcome = shelf._process_one_book(card, card["fileName"], "2680", pool, 95, "Up Next", "Kobo")
    anchor = scan.call_args.args[0]
    assert anchor["series_name"] == series
    assert anchor["series_sequence"] == sequence
    shelf._create_audio_mapping_and_move.assert_not_called()
    if sequence == 0:
        assert outcome == "ebook_only"
    else:
        assert outcome == "suggested"
        matches = shelf._create_pending_suggestion.call_args.args[3]
        assert [m["audio_source_id"] for m in matches] == (
            ["5387"] if sequence == 1 else ["5387", "5388", "5391", "5389"])


@pytest.mark.parametrize("reading", [False, True])
def test_phase4b_same_series_index_takes_precedence_over_subseries_subtitle(reading):
    client = BookOrbitClient()
    card = _phase4b_card(client, "Shadow Arc", AUTHOR, "Big Saga", 8, reading=reading)
    _, records = _phase4b_audio_records(client, [
        _phase4b_raw_audio(1, "Shadow Arc", AUTHOR, "Shadow Arc, Book 1", "Big Saga", 8),
        _phase4b_raw_audio(2, "Shadow Arc", AUTHOR, "Shadow Arc, Book 8", "Big Saga", 9),
    ])
    svc = service()
    pool = svc._build_audiobook_candidate_pool(records)
    shelf = ShelfWatchService(MagicMock(), MagicMock(), MagicMock(),
                              source_name="BookOrbit", env_prefix="BOOKORBIT")
    shelf._same_entry_audio_match = MagicMock(return_value=None)
    shelf._get_suggestions_service = lambda: svc
    shelf._create_pending_suggestion = MagicMock(return_value=True)
    shelf._create_audio_mapping_and_move = MagicMock()
    shelf._create_ebook_only_and_move = MagicMock()
    with patch.object(svc, "_scan_single_ebook", wraps=svc._scan_single_ebook) as scan:
        if reading:
            outcome = shelf._process_one_reading_book(card, card["fileName"], "2680", pool)
        else:
            outcome = shelf._process_one_book(card, card["fileName"], "2680", pool, 95, "Up Next", "Kobo")
    assert outcome == "suggested"
    assert [m["audio_source_id"] for m in shelf._create_pending_suggestion.call_args.args[3]] == ["1"]
    shelf._create_audio_mapping_and_move.assert_not_called()
    anchor = scan.call_args.args[0]
    legacy = svc.scan_ebook_candidates({**anchor, "series_name": None, "series_sequence": None},
                                       [dict(c, audio_subtitle="") for c in pool])
    assert [m["audio_source_id"] for m in legacy["matches"]] == ["1", "2"]
    assert not shelf._unique_top(legacy["matches"], card["fileName"], "test")
    # Preserve explicit title volume conflicts and the unfiltered Discover ranking.
    assert svc._watch_volume_conflict({**anchor, "title": "Shadow Arc 8"},
                                      dict(pool[0], audio_title="Shadow Arc 9"))
    assert [m["audio_source_id"] for m in svc.scan_ebook_candidates(
        anchor, pool, structured_volume=False)["matches"]] == ["1", "2"]


@pytest.mark.parametrize("reading", [False, True])
def test_phase5_saves_evidence_for_both_watch_modes(reading):
    svc = service()
    shelf = ShelfWatchService(MagicMock(), MagicMock(), MagicMock(),
                              source_name="BookOrbit", env_prefix="BOOKORBIT")
    shelf._same_entry_audio_match = MagicMock(return_value=None)
    shelf._get_suggestions_service = lambda: svc
    shelf._create_audio_mapping_and_move = MagicMock()
    shelf.database_service.save_watch_suggestion.return_value = True
    card = {"title": "Esoterica", "authors": AUTHOR, "seriesName": "Esoterica Chronicles",
            "seriesIndex": 1, "sourceFileId": 26801}
    pool = svc._build_audiobook_candidate_pool(ESOTERICA[:4])
    if reading:
        outcome = shelf._process_one_reading_book(card, "Esoterica.epub", "2680", pool)
    else:
        outcome = shelf._process_one_book(card, "Esoterica.epub", "2680", pool, 95, "Up Next", "Kobo")
    assert outcome == "suggested"
    shelf._create_audio_mapping_and_move.assert_not_called()
    saved = shelf.database_service.save_watch_suggestion.call_args.args[0]
    assert [(m["audio_source_id"], m["score"], m["match_reason"]) for m in saved.matches] == [
        ("5387", 100.0, "same_series")]
    assert saved.origin_metadata["volume_conflicts_excluded"] == 3


@pytest.mark.parametrize("case, reasons", [
    ("esoterica", ["same_volume", "title_author", "title_author"]),
    ("single", ["title_author"]),
    ("other_author", ["author_conflict"]),
    ("edition", ["same_volume", "edition"]),
    ("missing_volume", ["title_author"]),
    ("unrelated_series", ["title_author"]),
    ("subtitle_only", ["same_volume"]),
    ("series_only", ["same_volume"]),
])
def test_phase5_saved_reasons_without_score_changes(case, reasons):
    svc = service()
    title, author, candidates = CASES[case]
    result = svc.scan_ebook_candidates({"title": title, "author": author},
                                       svc._build_audiobook_candidate_pool(candidates))
    assert [(m["audio_source_id"], m["score"]) for m in result["matches"]] == list(EXPECTED_WATCH[case].items())
    assert [m["match_reason"] for m in result["matches"]] == reasons
    assert result.get("volume_conflicts_excluded", 0) == len(BASELINE[case][0]) - len(EXPECTED_WATCH[case])
    legacy = svc.scan_ebook_candidates({"title": title, "author": author},
                                       svc._build_audiobook_candidate_pool(candidates), structured_volume=False)
    assert all("match_reason" not in m for m in legacy["matches"])
    assert "volume_conflicts_excluded" not in legacy


def test_phase5_review_api_returns_saved_evidence_and_legacy_rows(monkeypatch):
    from flask import Flask
    from src.api import suggestions_redesign
    from src.db.models import PendingSuggestion
    from src.web import shelf_watch_service as review_service
    from src.web import suggestions_discovery
    import src.web_server as web

    db = MagicMock()
    bo = MagicMock()
    bo.get_book_detail.side_effect = lambda book_id, **kw: (
        {"id": 2680, "title": "Esoterica 1", "authors": [AUTHOR],
         "files": [{"id": 26801, "filename": "Esoterica 1.epub", "role": "primary"}]}
        if str(book_id) == "2680" else {"id": int(book_id)})
    clients = SimpleNamespace(bookorbit_client=bo, storyteller_client=MagicMock())
    clients.storyteller_client.is_configured.return_value = False
    monkeypatch.setattr(web, "database_service", db)
    monkeypatch.setattr(web, "_scan_user_clients", lambda: clients)
    monkeypatch.setattr(web, "_browser_cover_url", lambda *a, **kw: "")
    monkeypatch.setattr(web, "get_current_user_id", lambda: 7)
    for module in (suggestions_redesign, suggestions_discovery, review_service):
        monkeypatch.setattr(module, "_WEB_MODULE", web)
    import json
    app = Flask(__name__)
    match = {**audio(5387, "Esoterica", AUTHOR), "score": 89.0}
    metadata = {"source_name": "BookOrbit", "grimmory_id": "2680",
                "grimmory_title": "Esoterica 1", "grimmory_filename": "Esoterica 1.epub",
                "ebook_file_id": 26801}
    for reason in ("same_volume", None):
        row = PendingSuggestion(
            source_id="watch:bookorbit:2680", title="Esoterica", status="pending",
            matches_json=json.dumps([dict(match, match_reason=reason,
                                          ai_pick={"confidence": 90, "reason": "Same work"}) if reason else match]),
            origin_metadata_json=json.dumps(dict(metadata, volume_conflicts_excluded=3) if reason else metadata))
        db.get_watch_suggestion.return_value = row
        with app.test_request_context("/api/suggestions/search?review=watch:bookorbit:2680"):
            body = suggestions_redesign.suggestions_search().get_json()
        assert body["audiobooks"][0]["match_reason"] == reason
        if reason:
            assert body["audiobooks"][0]["ai_pick"] == {"confidence": 90, "reason": "Same work"}
        else:
            assert "ai_pick" not in body["audiobooks"][0]
        assert body["audiobooks"][0]["score"] == 89.0
        assert body.get("volume_conflicts_excluded") == (3 if reason else None)
        assert body["ebooks"][0]["source_file_id"] == 26801


@pytest.mark.parametrize("title, author, candidate, expected", [
    ("Dear Edward", "Ann Napolitano", audio(1, "Dear Edward", ""), "author_missing"),
    ("Dear Edward", "Ann Napolitano", audio(1, "Edward Dear", "Ann Napolitano"), "subtitle_only"),
    ("Dear Edward", "Ann Napolitano",
     {**audio(1, "Dear Edward", "Ann Napolitano"), "audio_path": "/books/same/a.m4b"}, "same_folder"),
    ("Dear Edward", "Ann Napolitano",
     {**audio(1, "Something Else", "Jane Doe"), "audio_path": "/books/same/a.m4b"}, "same_folder_ambiguous"),
])
def test_phase5_existing_reason_vocabulary(title, author, candidate, expected):
    svc = service()
    result = svc.scan_ebook_candidates(
        {"title": title, "author": author, "path": "/books/same/b.epub"},
        svc._build_audiobook_candidate_pool([candidate]))
    assert result["matches"][0]["match_reason"] == expected


def test_phase5_authoritative_reason_is_unchanged():
    svc = service()
    svc.database_service.get_book.return_value = None
    svc.database_service.get_book_by_audio_source.return_value = None
    result = svc.scan_ebook_candidates(
        {"title": "Dear Edward", "author": "Ann Napolitano", "edition_audio_ids": ["1"]},
        svc._build_audiobook_candidate_pool([audio(1, "Dear Edward", "Ann Napolitano")]))
    assert result["matches"][0]["match_reason"] == "authoritative"
    assert result["matches"][0]["score"] == 100.0


def test_phase5_partial_title_reason_retained_despite_series_agreement():
    svc = service()
    anchor = {"title": "Shadow Arc", "author": AUTHOR, "series_name": "Big Saga", "series_sequence": 1}
    pool = svc._build_audiobook_candidate_pool([
        audio(1, "Arc Shadow", AUTHOR, series="Big Saga", sequence=1)])
    result = svc.scan_ebook_candidates(anchor, pool)
    assert result["matches"][0]["score"] == 89.0
    assert result["matches"][0]["match_reason"] == "subtitle_only"


def test_phase5_below_floor_does_not_compute_edition_reason():
    svc = service()
    evidence = {}
    with patch.object(svc.__class__, "_has_edition_credit", side_effect=AssertionError("below floor")):
        score = svc._ebook_audio_pair_score("Dear Edward", svc._author_names(AUTHOR),
                                            "Completely Unrelated", AUTHOR, evidence=evidence)
    assert score is not None and score < 60
    assert evidence == {}


@pytest.fixture
def watch_judge(monkeypatch):
    """Real matching/judge prompt, mocked transport and persistence."""
    for key in ("JUDGE_SUGGESTIONS", "JUDGE_MARGIN", "JUDGE_CONFIDENCE_MIN"):
        for prefix in ("OLLAMA_", "LLM_"):
            monkeypatch.delenv(prefix + key, raising=False)
    monkeypatch.setenv("OLLAMA_JUDGE_SUGGESTIONS", "on")
    monkeypatch.setenv("BOOKORBIT_SHELF_WATCH_THRESHOLD", "95")
    scanner = service()
    scanner.ollama_client = MagicMock()
    scanner.ollama_client.is_configured.return_value = True
    scanner.ollama_client.judge.return_value = {"choice": 1, "confidence": 85, "reason": "x" * 150}
    client, db = MagicMock(), MagicMock()
    db.get_watch_suggestion.return_value = None
    db.save_watch_suggestion.return_value = True
    db.promote_watch_suggestion.return_value = False
    shelf = ShelfWatchService(client, db, MagicMock(), lambda: scanner,
                              source_name="BookOrbit", env_prefix="BOOKORBIT")
    shelf._same_entry_audio_match = MagicMock(return_value=None)
    shelf._is_already_mapped = MagicMock(return_value=False)
    shelf._is_throttled = MagicMock(return_value=False)
    shelf._create_audio_mapping_and_move = MagicMock()
    shelf._create_ebook_only_and_move = MagicMock()
    shelf._create_ebook_only_for_reading = MagicMock()
    return scanner, shelf, db


def judge_matches():
    return [dict(m, score=score) for m, score in zip(ESOTERICA[:4], (94, 89, 88, 87))]


def save_judged(shelf, db, matches, **kwargs):
    assert shelf._create_pending_suggestion(
        {"title": "Esoterica 2", "authors": AUTHOR, "seriesName": "Esoterica Chronicles",
         "seriesIndex": 2}, "Esoterica 2.epub", "2681", matches, **kwargs)
    return db.save_watch_suggestion.call_args.args[0].matches


@pytest.mark.parametrize("origin,request_id", [("shelf_watch", None), ("reading_watch", None),
                                                ("reading_watch", 12)])
def test_watch_judge_records_only_chosen_candidate(watch_judge, origin, request_id):
    scanner, shelf, db = watch_judge
    matches = judge_matches()
    saved = save_judged(shelf, db, matches, origin=origin, acquisition_request_id=request_id)
    assert saved == [dict(matches[1], ai_pick={"confidence": 85, "reason": "x" * 120}),
                     matches[0], matches[2], matches[3]]
    assert all("ai_pick" not in m for m in matches)
    scanner.ollama_client.judge.assert_called_once()
    prompt = scanner.ollama_client.judge.call_args.args[0]
    assert "Ebook: title: Esoterica 2" in prompt
    assert "series: Esoterica Chronicles | series index: 2" in prompt
    assert "Part 2: Esoterica Chronicles" in prompt
    assert "author: Virgil Knightley" in prompt
    assert "Part 4:" not in prompt
    from src.services.llm_matching import JUDGE_SCHEMA
    assert scanner.ollama_client.judge.call_args.kwargs == {"schema": JUDGE_SCHEMA}


@pytest.mark.parametrize("mode", ["off", "absent", "clear_top", "single", "pending",
                                  "arrival_merge", "unconfigured", "missing_client"])
def test_watch_judge_gate(watch_judge, monkeypatch, mode):
    scanner, shelf, db = watch_judge
    client = scanner.ollama_client
    matches, kwargs = judge_matches(), {}
    if mode == "off":
        monkeypatch.setenv("OLLAMA_JUDGE_SUGGESTIONS", "false")
    elif mode == "absent":
        monkeypatch.delenv("OLLAMA_JUDGE_SUGGESTIONS")
    elif mode == "clear_top":
        matches[0]["score"] = 95
    elif mode == "single":
        matches = matches[:1]
    elif mode in ("pending", "arrival_merge"):
        db.get_watch_suggestion.return_value = SimpleNamespace(status="pending", approval_consumed=False)
        if mode == "arrival_merge":
            kwargs["acquisition_request_id"] = 12
    elif mode == "unconfigured":
        client.is_configured.return_value = False
    elif mode == "missing_client":
        scanner.ollama_client = None
    assert save_judged(shelf, db, matches, **kwargs) == matches
    client.judge.assert_not_called()


@pytest.mark.parametrize("result", [
    None, {"choice": None, "confidence": 99}, {"choice": 3, "confidence": 99},
    {"choice": -1, "confidence": 99}, {"choice": True, "confidence": 99},
    {"choice": 0, "confidence": 84}, {"choice": 0, "confidence": 101},
    {"choice": 0, "confidence": "bad"}, {"choice": 0, "confidence": True},
    RuntimeError("provider unavailable"),
])
def test_watch_judge_unusable_verdict_still_saves(watch_judge, result):
    scanner, shelf, db = watch_judge
    if isinstance(result, Exception):
        scanner.ollama_client.judge.side_effect = result
    else:
        scanner.ollama_client.judge.return_value = result
    matches = judge_matches()
    assert save_judged(shelf, db, matches) == matches
    scanner.ollama_client.judge.assert_called_once()


def test_watch_judge_reads_thresholds_per_call(watch_judge, monkeypatch):
    scanner, shelf, db = watch_judge
    matches = judge_matches()
    monkeypatch.setenv("OLLAMA_JUDGE_MARGIN", "4")
    assert save_judged(shelf, db, matches) == matches
    scanner.ollama_client.judge.assert_not_called()
    monkeypatch.setenv("OLLAMA_JUDGE_MARGIN", "5")
    monkeypatch.setenv("OLLAMA_JUDGE_CONFIDENCE_MIN", "86")
    assert save_judged(shelf, db, matches) == matches
    monkeypatch.setenv("OLLAMA_JUDGE_CONFIDENCE_MIN", "85")
    assert save_judged(shelf, db, matches)[0]["ai_pick"]["confidence"] == 85


def test_watch_judge_does_not_annotate_concurrent_acquisition_merge(watch_judge):
    scanner, shelf, db = watch_judge
    db.get_watch_suggestion.side_effect = [None, None, SimpleNamespace(status="pending")]
    matches = judge_matches()
    assert save_judged(shelf, db, matches, acquisition_request_id=12) == matches
    scanner.ollama_client.judge.assert_called_once()


@pytest.mark.parametrize("reading", [False, True])
@pytest.mark.parametrize("case", CASES)
def test_watch_judge_does_not_change_matching(watch_judge, reading, case):
    scanner, shelf, db = watch_judge
    title, author, candidates = CASES[case]
    pool = scanner._build_audiobook_candidate_pool(candidates)
    book = {"title": title, "authors": author}
    if reading:
        outcome = shelf._process_one_reading_book(book, title + ".epub", "2680", pool)
    else:
        outcome = shelf._process_one_book(book, title + ".epub", "2680", pool, 95, "Up Next", "Kobo")
    assert outcome == ("auto_matched" if case == "single" else "suggested")
    if outcome == "auto_matched":
        scanner.ollama_client.judge.assert_not_called()
        db.save_watch_suggestion.assert_not_called()
        shelf._create_audio_mapping_and_move.assert_called_once()
    else:
        shelf._create_audio_mapping_and_move.assert_not_called()
        saved = db.save_watch_suggestion.call_args.args[0].matches
        expected = list(EXPECTED_WATCH[case].items())
        if case in ("edition", "unnumbered"):
            scanner.ollama_client.judge.assert_called_once()
            assert saved[0]["ai_pick"]["confidence"] == 85
            # The pick moves first; every score stays as scored.
            expected = [expected[1], expected[0], *expected[2:]]
        else:
            scanner.ollama_client.judge.assert_not_called()
        assert [(m["audio_source_id"], m["score"]) for m in saved] == expected


@pytest.mark.parametrize("reading", [False, True])
def test_watch_judge_budget_resets_per_pass(watch_judge, monkeypatch, reading):
    scanner, shelf, db = watch_judge
    monkeypatch.setenv("BOOKORBIT_SHELF_WATCH_ENABLED", "true")
    monkeypatch.setenv("BOOKORBIT_READING_WATCH_ENABLED", "true")
    monkeypatch.setenv("BOOKORBIT_SHELF_WATCH_NAME", "Up Next")
    books = [{"id": i, "title": "Esoterica", "authors": AUTHOR, "fileName": f"{i}.epub"}
             for i in range(1, 5)]
    shelf.booklore_client.list_books_on_shelf.return_value = books
    shelf.booklore_client.list_continue_reading_books.return_value = books
    shelf._build_candidate_pool = MagicMock(return_value=scanner._build_audiobook_candidate_pool(ESOTERICA[:4]))
    run = shelf._process_reading_watch if reading else shelf._process_watch_shelf
    for _ in range(2):
        scanner.ollama_client.judge.reset_mock()
        db.save_watch_suggestion.reset_mock()
        assert run()["suggested"] == 4
        assert scanner.ollama_client.judge.call_count == 3
        saved = [call.args[0].matches for call in db.save_watch_suggestion.call_args_list]
        assert [any("ai_pick" in m for m in matches) for matches in saved] == [True, True, True, False]


def test_discover_judge_prompt_byte_identical(watch_judge):
    scanner, _, _ = watch_judge
    candidates = [{"display_name": "Book One", "author": "A. Writer"},
                  {"display_name": "Book Two", "author": "B. Writer"}]
    assert scanner._run_judge("A Book", "A. Writer", candidates) == (1, 85.0)
    prompt = scanner.ollama_client.judge.call_args.args[0]
    expected = (
        "You are matching an audiobook to its ebook edition. Decide which candidate "
        "ebook is the SAME WORK as the audiobook (same book, any edition or translation), "
        "or none of them.\n"
        "Audiobook: title: A Book | author: A. Writer\n"
        "Candidate ebooks:\n0. title: Book One | author: A. Writer\n"
        "1. title: Book Two | author: B. Writer\n"
        'Respond ONLY with JSON: {"choice": <candidate number or null>, '
        '"confidence": <integer 0-100>, "reason": "<short>"}'
    )
    assert prompt.encode("utf-8") == expected.encode("utf-8")


@pytest.mark.parametrize("template", ["suggestions.html", "next/_discover_scripts.html"])
def test_watch_judge_chip_in_both_interfaces(template):
    import shutil
    import subprocess
    from jinja2 import Environment
    from discover_template_source import discover_template_source

    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js required")
    source = discover_template_source(template)
    start = source.index("    function searchRowHtml(")
    end = source.index("    function searchGhostRowHtml()", start)
    # Render the real shared row function, using the same identity translation
    # and percent unescaping as the English template tests.
    env = Environment()
    env.globals["_"] = lambda value: value.replace("%%", "%")
    rendered = env.from_string(source[start:end]).render()
    script = r"""
const assert = require('node:assert/strict');
const AUDIO_BADGES = {BookOrbit: ['BookOrbit', 'bookorbit']};
const views = {search: {mode: 'review'}};
const T = {};
const WATCH_REASON_LABELS = {};
let selectedSearchIndex = null;
const esc = value => String(value ?? '');
const bbFormat = (s, vals) => s.replace(/\{(\w+)\}/g, (_, key) => vals[key]);
""" + rendered + """
const book = {source: 'BookOrbit', source_id: '1', title: 'Esoterica', score: 89};
assert.ok(!searchRowHtml(book, 0).includes('AI pick'), 'legacy row');
const advised = {...book, ai_pick: {confidence: 85, reason: 'Same volume'}};
const html = searchRowHtml(advised, 0);
assert.ok(html.includes('AI pick · 85%'), html);
assert.ok(html.includes("AI's suggestion, not a confirmed match."), html);
assert.ok(!searchRowHtml({...book, ai_pick: null}, 0).includes('AI pick'));
views.search.mode = 'search';
assert.ok(!searchRowHtml(advised, 0).includes('AI pick'), 'ordinary search');
"""
    result = subprocess.run([node, "-"], input=script, encoding="utf-8",
                            capture_output=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr

def test_watch_judge_real_scan_keeps_prompt_metadata_but_not_snapshot(watch_judge):
    scanner, shelf, db = watch_judge
    anchor = {"title": "Esoterica", "authors": AUTHOR}
    pool = scanner._build_audiobook_candidate_pool(ESOTERICA[:4])
    baseline = scanner.scan_ebook_candidates(anchor, pool)["matches"]
    matches = scanner._scan_single_ebook(anchor, pool)["matches"]
    scanner.ollama_client.judge.return_value = None
    assert save_judged(shelf, db, matches) == baseline
    prompt = scanner.ollama_client.judge.call_args.args[0]
    assert "subtitle: Part 2: Esoterica Chronicles" in prompt
    assert "series: Esoterica Chronicles | series index: 2" in prompt
    assert "Part 4:" not in prompt
    scanner.ollama_client.judge.return_value = {"choice": 1, "confidence": 90, "reason": "Same volume"}
    assert save_judged(shelf, db, matches) == [
        dict(baseline[1], ai_pick={"confidence": 90, "reason": "Same volume"}), baseline[0],
        *baseline[2:]]


@pytest.mark.parametrize("request_context", [False, True])
def test_acquisition_watch_judge_refresh_budget_and_anchor(watch_judge, request_context):
    """Real hand-off inside a refresh; never hold up the request page."""
    from contextlib import nullcontext
    from flask import Flask

    scanner, shelf, db = watch_judge
    pool = scanner._build_audiobook_candidate_pool([
        audio(5388, "Esoterica", AUTHOR, "Part 2: Esoterica Chronicles", "Esoterica Chronicles", 2),
        audio(7000, "Esoterica", AUTHOR, "Book 2", "Esoterica Chronicles", 2),
    ])
    shelf._build_candidate_pool = lambda _client: pool
    acquisition = AcquisitionService(db, MagicMock(), shelf)
    acquisition._auto_pair = MagicMock()
    acquisition._claim_adoption = MagicMock(return_value=False)
    rows = [
        {"id": n, "media_kind": "audiobook", "title": "Esoterica", "authors": AUTHOR,
         "partner_source": "BookOrbit", "partner_source_id": str(2681+n),
         "partner_filename": "Esoterica.epub", "series_name": "Esoterica Chronicles",
         "series_index": 2, "service": "BookOrbit", "last_checked_at": None}
        for n in (1, 2)
    ]
    acquisition._refreshable = MagicMock(return_value=rows)
    def refresh_row(uid, row, client, resolved):
        assert acquisition._hand_off(uid, row, client, [{"id":5388}, {"id":7000}]) == "review"
    acquisition._refresh_row = MagicMock(side_effect=refresh_row)
    acquisition._pair_groups = MagicMock()
    acquisition._reconcile_jobs = MagicMock()
    app = Flask(__name__)
    for _ in range(2):
        scanner.ollama_client.judge.reset_mock()
        db.save_watch_suggestion.reset_mock()
        with app.test_request_context("/api/acquisition/mine") if request_context else nullcontext():
            acquisition.refresh_user(1, MagicMock())
        assert scanner.ollama_client.judge.call_count == (0 if request_context else 1)
        assert db.save_watch_suggestion.call_count == 2
        acquisition._auto_pair.assert_not_called()
        snapshots = [c.args[0].matches for c in db.save_watch_suggestion.call_args_list]
        assert [any("ai_pick" in m for m in matches) for matches in snapshots] == [not request_context, False]
        if not request_context:
            prompt = scanner.ollama_client.judge.call_args.args[0]
            assert "Ebook: title: Esoterica | subtitle:  | author: Virgil Knightley | series: Esoterica Chronicles | series index: 2" in prompt


def test_watch_judge_generic_setting_precedence(watch_judge, monkeypatch):
    scanner, shelf, db = watch_judge
    matches = judge_matches()
    monkeypatch.setenv("OLLAMA_JUDGE_SUGGESTIONS", "true")
    monkeypatch.setenv("LLM_JUDGE_SUGGESTIONS", "false")
    assert save_judged(shelf, db, matches) == matches
    scanner.ollama_client.judge.assert_not_called()
    monkeypatch.setenv("OLLAMA_JUDGE_SUGGESTIONS", "false")
    monkeypatch.setenv("LLM_JUDGE_SUGGESTIONS", "on")
    assert "ai_pick" in save_judged(shelf, db, matches)[0]


def test_watch_judge_budget_counts_failed_calls_not_skipped_records(watch_judge):
    scanner, shelf, db = watch_judge
    matches = judge_matches()
    budget = [1]
    db.get_watch_suggestion.return_value = SimpleNamespace(status="pending")
    assert save_judged(shelf, db, matches, judge_budget=budget) == matches
    assert budget == [1]
    db.get_watch_suggestion.return_value = None
    scanner.ollama_client.judge.side_effect = RuntimeError("offline")
    assert save_judged(shelf, db, matches, judge_budget=budget) == matches
    assert budget == [0]
    assert save_judged(shelf, db, matches, judge_budget=budget) == matches
    scanner.ollama_client.judge.assert_called_once()


def test_watch_judge_recheck_failure_saves_plain_snapshot_under_lock(watch_judge):
    scanner, shelf, db = watch_judge
    matches = judge_matches()
    lock = db.watch_approval_lock.return_value
    def recheck():
        lock.__enter__.assert_called_once()
        raise RuntimeError("read failed")
    reads = iter([None, None])
    def get_record(*args, **kwargs):
        try:
            return next(reads)
        except StopIteration:
            return recheck()
    db.get_watch_suggestion.side_effect = get_record
    assert save_judged(shelf, db, matches, acquisition_request_id=12) == matches
    scanner.ollama_client.judge.assert_called_once()
    lock.__exit__.assert_called_once()
