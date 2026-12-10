"""Saved Phase 3 evidence; no provider requests or live data."""
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import src.web_server  # noqa: F401
from src.services.suggestions_service import SuggestionsService
from src.services.acquisition_service import AcquisitionService
from src.services.shelf_watch_service import ShelfWatchService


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

