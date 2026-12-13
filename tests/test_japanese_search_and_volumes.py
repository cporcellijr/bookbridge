"""Tests for CJK catalog search, Japanese title scoring, and volume pattern handling."""

import unittest

from src.services.suggestions_service import SuggestionsService
from src.utils.string_utils import catalog_search_score, isbn13, same_volume


class TestJapaneseCatalogSearch(unittest.TestCase):
    def test_cjk_substring_and_spacing_insensitive_search(self):
        self.assertGreater(catalog_search_score("転生", "無職転生", "理不尽な孫の手"), 0.0)
        self.assertGreater(catalog_search_score("村上春樹", "1Q84", "村上 春樹"), 0.0)
        # Exact compact-field match ranks above substring match
        exact_compact = catalog_search_score("村上春樹", "1Q84", "村上 春樹")
        substr_match = catalog_search_score("村上春樹", "村上春樹論", "別の著者")
        self.assertGreater(exact_compact, substr_match)
        self.assertEqual(catalog_search_score("存在しない語", "無職転生", "理不尽な孫の手"), 0.0)

    def test_cjk_digit_and_latin_boundary_tokenization(self):
        # Spaced CJK + digit query matches unspaced title
        self.assertGreater(catalog_search_score("無職転生 12", "無職転生12"), 0.0)
        self.assertGreater(catalog_search_score("Re:ゼロ", "Reゼロから始める異世界生活"), 0.0)
        self.assertGreater(catalog_search_score("銀河英雄伝説 Ⅲ", "銀河英雄伝説Ⅲ"), 0.0)
        self.assertGreater(catalog_search_score("foo bar", "foo＿bar"), 0.0)
        # Whole-number matching preserved even when digits touch CJK characters
        self.assertEqual(catalog_search_score("無職転生1", "無職転生12"), 0.0)
        self.assertEqual(catalog_search_score("無職転生 1巻", "無職転生 11巻"), 0.0)
        # Iteration mark 々 (U+3005) stays part of CJK words
        self.assertEqual(catalog_search_score("日々", "一日と時々"), 0.0)
        self.assertEqual(catalog_search_score("佐々木", "佐伯と木下 時々"), 0.0)
        self.assertGreater(catalog_search_score("佐々木", "佐々木小次郎"), 0.0)

    def test_fullwidth_isbn13_and_same_volume(self):
        self.assertEqual(isbn13("９７８－４－１０－１０１００１－４"), "9784101010014")
        self.assertEqual(isbn13("０３０６４０６１５２"), "9780306406157")
        self.assertGreater(
            catalog_search_score("９７８－４－１０－１０１００１－４", "人間失格", isbn="978-4-10-101001-4"),
            0.9,
        )
        self.assertTrue(same_volume("無職転生 1", "無職転生 １"))
        self.assertTrue(same_volume("無職転生 第1巻", "無職転生 1"))
        self.assertFalse(same_volume("無職転生 1巻", "無職転生 2巻"))
        self.assertFalse(same_volume("無職転生（1）", "無職転生（2）"))
        self.assertTrue(same_volume("Dune", "Dune (Dune, #1)"))
        # 4-digit publication years are not treated as volumes; lenticular brackets and decimals work
        self.assertTrue(same_volume("Dune (1965)", "Dune"))
        self.assertTrue(same_volume("Dune (1965)", "Dune (2020)"))
        self.assertFalse(same_volume("無職転生 1【特装版】", "無職転生 2【特装版】"))
        self.assertFalse(same_volume("無職転生（１）(角川スニーカー文庫)", "無職転生（２）(角川スニーカー文庫)"))
        self.assertFalse(same_volume("無職転生 (1) [特装版]", "無職転生 (2) [特装版]"))
        self.assertFalse(same_volume("無職転生【1】", "無職転生【2】"))
        self.assertFalse(same_volume("リゼロ 2.5", "リゼロ 5"))
        self.assertFalse(same_volume("リゼロ 2.5", "リゼロ 1.5"))

    def test_latin_search_behavior_unchanged(self):
        self.assertEqual(catalog_search_score("dune", "Dune", "Frank Herbert"), 1.0)
        self.assertEqual(catalog_search_score("3", "Room 302", "Author"), 0.0)
        self.assertGreater(catalog_search_score("herbrt", "Dune", "Frank Herbert"), 0.0)


class TestJapaneseTitleScoringAndVolumes(unittest.TestCase):
    def test_cjk_spacing_insensitive_title_score_and_exact_match(self):
        score, stripped = SuggestionsService._title_score("ノルウェイの森", "ノルウェイの森", "ノルウェイ の 森")
        self.assertEqual(score, 100.0)
        self.assertFalse(stripped)
        self.assertTrue(SuggestionsService._same_words_in_order("ノルウェイの森", "ノルウェイ の 森"))
        self.assertFalse(SuggestionsService._reordered_title(score, True))

    def test_title_score_does_not_strip_distinct_candidate_subtitle_when_full_title_has_subtitle(self):
        score, stripped = SuggestionsService._title_score("Dune", "Dune: Messiah", "Dune: Children of Dune")
        self.assertFalse(stripped)
        self.assertLess(score, 100.0)

    def test_comparable_title_dedups_unspaced_cjk_repeating_subtitle(self):
        self.assertEqual(SuggestionsService._comparable_title("無職転生12：無職転生"), "無職転生")

    def test_japanese_volume_extraction_precedence_and_edge_cases(self):
        self.assertEqual(SuggestionsService._volume_number("無職転生 第3巻"), 3)
        self.assertEqual(SuggestionsService._volume_number("無職転生 12巻"), 12)
        self.assertEqual(SuggestionsService._volume_number("無職転生（2）"), 2)
        self.assertEqual(SuggestionsService._volume_number("無職転生【4】"), 4)
        self.assertEqual(SuggestionsService._volume_number("無職転生12"), 12)
        self.assertEqual(SuggestionsService._volume_number("リゼロ２．５"), 2.5)
        self.assertEqual(SuggestionsService._volume_number("銀河英雄伝説Ⅲ"), 3)
        self.assertEqual(SuggestionsService._volume_number("銀河英雄伝説 ＩＩ"), 2)
        # Explicit volume/split takes precedence over embedded title numbers
        self.assertEqual(SuggestionsService._volume_number("ゴルゴ13 (1)"), 1)
        self.assertEqual(SuggestionsService._volume_number("銀河鉄道999 (2)"), 2)
        self.assertEqual(SuggestionsService._volume_number("三体2 (下)"), -3)
        # Split volumes use negative codes compatible with 2-part and 3-part numbering
        self.assertEqual(SuggestionsService._volume_number("ノルウェイの森 上"), -1)
        self.assertEqual(SuggestionsService._volume_number("ノルウェイの森 下"), -3)
        self.assertEqual(SuggestionsService._volume_number("三体【後編】"), -3)
        self.assertFalse(SuggestionsService._volumes_conflict(-3, 2))
        self.assertFalse(SuggestionsService._volumes_conflict(-3, 3))
        self.assertTrue(SuggestionsService._volumes_conflict(-3, 1))
        self.assertTrue(SuggestionsService._volumes_conflict(-1, -3))
        # Omnibus and bare ASCII letters I/V/X must not trigger false volume numbers
        self.assertIsNone(SuggestionsService._volume_number("無職転生 全3巻"))
        self.assertIsNone(SuggestionsService._volume_number("無職転生 全 3巻"))
        self.assertIsNone(SuggestionsService._volume_number("ノルウェイの森 上下巻"))
        self.assertIsNone(SuggestionsService._volume_number("ノルウェイの森 上 下巻"))
        # Split-volume sentinel codes reconcile across _ebook_audio_pair_score as well
        self.assertEqual(
            SuggestionsService._ebook_audio_pair_score("ノルウェイの森 上", ["村上春樹"], "ノルウェイの森 (1)", "村上春樹"),
            100.0,
        )
        self.assertEqual(
            SuggestionsService._ebook_audio_pair_score("ノルウェイの森 下", ["村上春樹"], "ノルウェイの森 (2)", "村上春樹"),
            100.0,
        )
        self.assertIsNone(
            SuggestionsService._ebook_audio_pair_score("ノルウェイの森 下", ["村上春樹"], "ノルウェイの森 (1)", "村上春樹")
        )
        # _watch_volume_conflict.record_agreement must not record same_volume/same_series when a number is None
        svc = SuggestionsService.__new__(SuggestionsService)
        ev1 = {}
        self.assertFalse(svc._watch_volume_conflict(
            {"title": "Dune", "series_name": "Dune", "series_sequence": 1},
            {"audio_title": "Dune", "audio_subtitle": ""},
            evidence=ev1,
        ))
        self.assertEqual(ev1, {})
        ev2 = {}
        self.assertFalse(svc._watch_volume_conflict(
            {"title": "Dune, Book 1", "series_name": "Dune", "series_sequence": None},
            {"audio_title": "Dune, Book 1", "audio_subtitle": "", "audio_series_name": "Dune", "audio_series_sequence": None},
            evidence=ev2,
        ))
        self.assertEqual(ev2.get("volume_reason"), "same_volume")
        self.assertIsNone(SuggestionsService._volume_number("三体 前後編"))
        self.assertIsNone(SuggestionsService._volume_number("プロジェクトX"))
        self.assertIsNone(SuggestionsService._volume_number("ドラゴンクエストX"))
        self.assertIsNone(SuggestionsService._volume_number("ソードアート・オンラインi"))

    def test_japanese_title_normalization_and_no_double_strip(self):
        self.assertEqual(SuggestionsService._normalize_title_for_match("無職転生 第3巻"), "無職転生")
        self.assertEqual(SuggestionsService._normalize_title_for_match("無職転生12 (MFブックス)"), "無職転生")
        self.assertEqual(SuggestionsService._normalize_title_for_match("ﾘｾﾞﾛ12"), "ﾘｾﾞﾛ")
        self.assertEqual(SuggestionsService._normalize_title_for_match("リゼロ２．５"), "リゼロ")
        # Must not double-strip embedded title digits after stripping explicit volume
        self.assertEqual(SuggestionsService._normalize_title_for_match("ゴルゴ13 (1)"), "ゴルゴ13")
        self.assertEqual(SuggestionsService._normalize_title_for_match("ゴルゴ13 1巻"), "ゴルゴ13")
        self.assertEqual(SuggestionsService._normalize_title_for_match("三体2 (下)"), "三体2")
        # Omnibus / bare ASCII letters preserved
        self.assertEqual(SuggestionsService._normalize_title_for_match("プロジェクトX"), "プロジェクトX")
        self.assertEqual(SuggestionsService._normalize_title_for_match("無職転生 全 3巻"), "無職転生 全 3巻")
        self.assertEqual(SuggestionsService._normalize_title_for_match("ノルウェイの森 上下巻"), "ノルウェイの森 上下巻")
        # strip_volume=False preserves Japanese volume parens while stripping metadata tags
        self.assertEqual(
            SuggestionsService._normalize_title_for_match("無職転生（２）(角川スニーカー文庫)", strip_volume=False),
            "無職転生（２）",
        )


if __name__ == "__main__":
    unittest.main()
