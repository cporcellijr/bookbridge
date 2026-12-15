"""Tests for CJK (Japanese/Chinese) SMIL validation and lexical alignment (issue #665)."""

import json
import math
import time
import unicodedata
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from bs4 import BeautifulSoup

from src.services.alignment_service import AlignmentService, ContentMatchRejected
from src.services.map_quality import score_map
from src.services.segment_fit import fit_segments
from src.utils.ebook_dom_map import content_string_nodes, joined_text, runs_from_nodes
from src.utils.polisher import Polisher, compact_nfkc, has_cjk_chars, is_cjk_dominant
from src.utils.smil_extractor import SmilExtractor
from src.utils.transcriber import AudioTranscriber

# ---------------------------------------------------------------------------
# Synthetic CJK fixtures (original sentences, no external book text)
# ---------------------------------------------------------------------------

JAPANESE_SENTENCES = [
    "早朝の港町には、白い霧が静かに立ち込めていた。",
    "古い灯台の階段を一段ずつ登ると、潮風が頬をなでた。",
    "水平線の向こうから、小さな漁船のエンジン音が微かに聞こえてくる。",
    "鞄の中から手帳を取り出し、今日の航路と予定を丁寧に書き留めた。",
    "商店街のパン屋では、焼きたてのクロワッサンとコーヒーの香りが漂っている。",
    "駅前の時計台が七時の鐘を鳴らすと、通勤客の足音が急に増えた。",
    "石畳の坂道を下りた先に、レンガ造りの小さな図書館が建っている。",
    "司書の青年は眼鏡を直しながら、新しい地図の棚を案内してくれた。",
    "午後になると雲が晴れ、青い海面に太陽の光が眩しく反射した。",
    "夕暮れ時、港のベンチに座って日記を閉じ、明日の出発に備えた。",
]

UNRELATED_JAPANESE_SENTENCES = [
    "宇宙探査機のアンテナが、遠い惑星からの微弱な信号を受信した。",
    "研究室のモニターには、複雑な軌道計算のグラフが次々と表示された。",
    "博士はキーボードを叩き、燃料消費率の誤差を修正するプログラムを走らせた。",
    "冷却装置のファンが低い唸り声を上げ、室内の温度を一定に保っている。",
    "観測チームは交代で仮眠を取りながら、次の通信ウィンドウを待ち続けた。",
    "太陽電池パネルの展開が完了し、電力供給が安定値に達した。",
    "望遠鏡のレンズを調整すると、氷に覆われた衛星の輪郭が鮮明に映った。",
    "データ解析の結果、地下に液体の海が存在する可能性が浮上した。",
    "会議室では、国際協力プロジェクトの次期予算案が議論されていた。",
    "深夜になってようやく報告書が完成し、全員が安堵の息をついた。",
]

CHINESE_SENTENCES = [
    "清晨的山谷里飘着一层薄雾，远处的松林若隐若现。",
    "沿着青石铺成的小路向上走，溪水撞击岩石的声音清脆悦耳。",
    "山腰的茶馆刚刚开门，炉火上的铜壶已经开始冒出白气。",
    "旅人放下沉重的背包，在木桌旁坐下来休息片刻。",
    "窗外的阳光穿过竹叶洒在地面上，映出斑驳的光影。",
    "掌柜端来一壶热茶和几块桂花糕，笑着聊起山里的天气。",
    "午后微风吹过山坡，野花的香气随风飘散在空气中。",
    "登上山顶的观景台，整个盆地的田野与河流尽收眼底。",
]


def _make_transcriber(tmp_path: Path) -> AudioTranscriber:
    return AudioTranscriber(tmp_path, MagicMock(), Polisher())


def _make_alignment_service() -> AlignmentService:
    return AlignmentService(MagicMock(), Polisher())


# ---------------------------------------------------------------------------
# Polisher CJK detection, normalization, tokenization, and sentence rebuilding
# ---------------------------------------------------------------------------


def test_is_cjk_dominant_detection():
    assert is_cjk_dominant("早朝の港町には、白い霧が静かに立ち込めていた。") is True
    assert is_cjk_dominant("清晨的山谷里飘着一层薄雾，远处的松林若隐若现。") is True
    assert is_cjk_dominant("EPUB3のMedia Overlaysを使って日本語の音声を同期する。") is True

    # Non-CJK or space-delimited scripts must stay False
    assert is_cjk_dominant("") is False
    assert is_cjk_dominant("The quick brown fox jumps over the lazy dog.") is False
    assert is_cjk_dominant("Hello world with a tiny quote: こんにちは and many more English words here.") is False
    assert is_cjk_dominant("한국어는 단어 사이에 공백을 사용합니다.") is False
    assert is_cjk_dominant("Быстрая коричневая лиса прыгает через ленивую собаку.") is False

    # Non-word CJK punctuation/combining marks must not count as CJK letters
    assert has_cjk_chars("・・・\u3099\u309a") is False
    assert is_cjk_dominant("A・B・C・D・E") is False
    # Special Japanese word characters (〆, 〇, Extension G) are recognized as CJK
    assert has_cjk_chars("〆切") is True
    assert has_cjk_chars("二〇二六") is True
    assert has_cjk_chars("\U00030000") is True


def test_tokenize_cjk_with_offsets_preserves_positions_and_embedded_latin():
    polisher = Polisher()
    text = "第１章：Hello世界、時々コーヒー2026。"
    pairs = polisher.tokenize_cjk_with_offsets(text)

    tokens = [tok for tok, _ in pairs]
    assert tokens == ["第", "1", "章", "hello", "世", "界", "時", "々", "コ", "ー", "ヒ", "ー", "2026"]

    # Every offset must point to the exact start position in the original string
    for tok, offset in pairs:
        if len(tok) == 1 and tok not in ("1",):
            assert text[offset] == tok
    assert text[pairs[3][1]:pairs[3][1] + 5] == "Hello"
    assert text[pairs[-1][1]:pairs[-1][1] + 4] == "2026"


def test_tokenize_and_normalize_handle_dakuten_nfd_and_word_joiners():
    polisher = Polisher()

    # Halfwidth katakana with voiced/semi-voiced marks compose into single fullwidth tokens
    hw = "ｶﾞｷﾞﾊﾟ"
    assert [tok for tok, _ in polisher.tokenize_cjk_with_offsets(hw)] == ["ガ", "ギ", "パ"]

    # NFD decomposed hiragana/katakana (base + U+3099) survives normalize() and tokenize()
    nfd = unicodedata.normalize("NFD", "がぎぐげご")
    assert polisher.normalize(nfd) == "がぎぐげご"
    assert [tok for tok, _ in polisher.tokenize_cjk_with_offsets(nfd)] == ["が", "ぎ", "ぐ", "げ", "ご"]

    # Word-internal apostrophes, soft hyphens, and INLINE_TEXT_JOINER stay glued inside Latin runs
    mixed = "彼はdon'tとhel\u2063loとco\u00adopと言った"
    tokens = [tok for tok, _ in polisher.tokenize_cjk_with_offsets(mixed)]
    assert "dont" in tokens
    assert "hello" in tokens
    assert "coop" in tokens


def test_compact_nfkc_ignores_whitespace_and_normalizes_width():
    assert compact_nfkc("第１章 始まり ました") == "第1章始まりました"
    assert compact_nfkc("EP⁣UB­3 ｶﾞ") == "EPUB3ガ"


def test_rebuild_fragmented_sentences_preserves_cjk_sentence_boundaries():
    polisher = Polisher()
    ebook_text = "".join(JAPANESE_SENTENCES)
    segments = [
        {"start": i * 5.0, "end": (i + 1) * 5.0, "text": sent}
        for i, sent in enumerate(JAPANESE_SENTENCES)
    ]

    rebuilt = polisher.rebuild_fragmented_sentences(segments, ebook_text)

    # Each Japanese sentence ends with '。', so it must not be collapsed into one giant segment
    assert len(rebuilt) == len(JAPANESE_SENTENCES)
    assert rebuilt[0]["text"] == JAPANESE_SENTENCES[0]

    # Split fragments without terminal punctuation should merge without inserting an ASCII space
    fragments = [
        {"start": 0.0, "end": 2.0, "text": "早朝の港町には、"},
        {"start": 2.0, "end": 4.0, "text": "白い霧が静かに立ち込めていた。"},
    ]
    merged = polisher.rebuild_fragmented_sentences(fragments, ebook_text)
    assert len(merged) == 1
    assert merged[0]["text"] == "早朝の港町には、白い霧が静かに立ち込めていた。"


# ---------------------------------------------------------------------------
# SMIL validation & low-quality / fallback lookup (AudioTranscriber)
# ---------------------------------------------------------------------------


def test_validate_smil_accepts_matching_japanese_book(tmp_path: Path):
    transcriber = _make_transcriber(tmp_path)
    ebook_text = "".join(JAPANESE_SENTENCES)
    smil_segments = [
        {"start": i * 5.0, "end": (i + 1) * 5.0, "text": sent}
        for i, sent in enumerate(JAPANESE_SENTENCES)
    ]

    is_valid, score = transcriber.validate_smil(smil_segments, ebook_text)

    assert is_valid is True
    assert score >= 0.95


def test_validate_smil_accepts_matching_chinese_book(tmp_path: Path):
    transcriber = _make_transcriber(tmp_path)
    ebook_text = "".join(CHINESE_SENTENCES)
    smil_segments = [
        {"start": i * 4.0, "end": (i + 1) * 4.0, "text": sent}
        for i, sent in enumerate(CHINESE_SENTENCES)
    ]

    is_valid, score = transcriber.validate_smil(smil_segments, ebook_text)

    assert is_valid is True
    assert score >= 0.95


def test_validate_smil_rejects_mismatched_japanese_book(tmp_path: Path):
    transcriber = _make_transcriber(tmp_path)
    ebook_text = "".join(JAPANESE_SENTENCES)
    wrong_smil = [
        {"start": i * 5.0, "end": (i + 1) * 5.0, "text": sent}
        for i, sent in enumerate(UNRELATED_JAPANESE_SENTENCES)
    ]

    is_valid, score = transcriber.validate_smil(wrong_smil, ebook_text)

    assert is_valid is False
    assert score < 0.15


def test_validate_smil_rejects_language_mismatch(tmp_path: Path):
    transcriber = _make_transcriber(tmp_path)
    ebook_text = "".join(JAPANESE_SENTENCES)
    english_smil = [
        {"start": 0.0, "end": 5.0, "text": "The harbor town was quiet in the early morning mist."},
        {"start": 5.0, "end": 10.0, "text": "Climbing the old lighthouse stairs felt brisk in the breeze."},
    ]

    is_valid, score = transcriber.validate_smil(english_smil, ebook_text)

    assert is_valid is False
    assert score == 0.0


def test_validate_smil_rejects_boilerplate_flood_and_short_stub(tmp_path: Path):
    transcriber = _make_transcriber(tmp_path)
    ebook_text = "".join(JAPANESE_SENTENCES)

    # 1 genuine sentence + 200x repeated bogus page marker must fail frequency-weighted containment
    flood_smil = [{"start": 0.0, "end": 5.0, "text": JAPANESE_SENTENCES[0]}] + [
        {"start": 5.0 + i, "end": 6.0 + i, "text": "ページ番号"}
        for i in range(200)
    ]
    is_valid, score = transcriber.validate_smil(flood_smil, ebook_text)
    assert is_valid is False
    assert score < 0.10

    # A < 4 char SMIL stub against a full book must not pass on substring match
    stub_smil = [
        {"start": 0.0, "end": 1.0, "text": "早"},
        {"start": 1.0, "end": 2.0, "text": "朝"},
    ]
    is_valid_stub, score_stub = transcriber.validate_smil(stub_smil, ebook_text)
    assert is_valid_stub is False
    assert score_stub == 0.0

    # Short NFKC-shrinking text ("ｶﾞｷﾞ" -> "ガギ", 2 chars) must match equal short ebook
    hw_valid, hw_score = transcriber.validate_smil(
        [
            {"start": 0.0, "end": 1.0, "text": "ｶﾞ"},
            {"start": 1.0, "end": 2.0, "text": "ｷﾞ"},
        ],
        "ガギ",
    )
    assert hw_valid is True
    assert hw_score == 1.0

    # NFD dakuten in SMIL must match NFC ebook
    nfd_smil = [
        {"start": i * 5.0, "end": (i + 1) * 5.0, "text": unicodedata.normalize("NFD", sent)}
        for i, sent in enumerate(JAPANESE_SENTENCES)
    ]
    nfd_valid, nfd_score = transcriber.validate_smil(nfd_smil, ebook_text)
    assert nfd_valid is True
    assert nfd_score >= 0.95


def test_validate_smil_preserves_english_behavior(tmp_path: Path):
    transcriber = _make_transcriber(tmp_path)
    ebook_text = (
        "Morning mist drifted quietly over the harbor town. "
        "Climbing the old lighthouse steps brought a cool sea breeze."
    )
    matching = [
        {"start": 0.0, "end": 4.0, "text": "Morning mist drifted quietly over the harbor town."},
        {"start": 4.0, "end": 8.0, "text": "Climbing the old lighthouse steps brought a cool sea breeze."},
    ]
    mismatched = [
        {"start": 0.0, "end": 4.0, "text": "Deep space probes receive faint telemetry signals."},
        {"start": 4.0, "end": 8.0, "text": "Orbital mechanics require precise thruster burns."},
    ]

    ok, ok_score = transcriber.validate_smil(matching, ebook_text)
    bad, bad_score = transcriber.validate_smil(mismatched, ebook_text)

    assert ok is True
    assert ok_score == pytest.approx(1.0)
    assert bad is False
    assert bad_score < 0.2


def test_is_low_quality_text_handles_cjk_without_spaces(tmp_path: Path):
    transcriber = _make_transcriber(tmp_path)

    assert transcriber._is_low_quality_text("早朝の港町には、白い霧が静かに立ち込めていた。") is False
    assert transcriber._is_low_quality_text("はい") is True
    assert transcriber._is_low_quality_text("第一章") is True  # 3 CJK chars < min_word_count + 1
    assert transcriber._is_low_quality_text("♪ 音楽 ♪") is True
    # Mixed CJK + English (< 30% CJK, < 3 whitespace words) must not hit a dominance cliff
    assert is_cjk_dominant("Synchronizationで同期") is False
    assert transcriber._is_low_quality_text("Synchronizationで同期") is False
    assert transcriber._is_low_quality_text("APIで同期する") is False
    assert transcriber._is_low_quality_text("One two three four") is False
    assert transcriber._is_low_quality_text("Too short") is True


def test_find_time_for_text_handles_cjk_fallback(tmp_path: Path):
    transcriber = _make_transcriber(tmp_path)
    transcript_file = tmp_path / "jp_transcript.json"
    # Build 30 segments (window_size=12, stride=6) so segment 20 sits past window 0
    prefix = [
        {"start": i * 5.0, "end": (i + 1) * 5.0, "text": UNRELATED_JAPANESE_SENTENCES[i % len(UNRELATED_JAPANESE_SENTENCES)]}
        for i in range(18)
    ]
    target_block = [
        {"start": (18 + i) * 5.0, "end": (19 + i) * 5.0, "text": sent}
        for i, sent in enumerate(JAPANESE_SENTENCES)
    ]
    segments = prefix + target_block
    transcript_file.write_text(json.dumps(segments, ensure_ascii=False), encoding="utf-8")

    ts = transcriber.find_time_for_text(str(transcript_file), "石畳の坂道を下りた先に、レンガ造りの小さな図書館")
    assert ts is not None
    assert 90.0 <= ts <= 125.0


# ---------------------------------------------------------------------------
# Lexical alignment (AlignmentService)
# ---------------------------------------------------------------------------


def test_lexical_alignment_anchors_japanese_smil_segments():
    service = _make_alignment_service()
    ebook_text = "\n".join(["".join(JAPANESE_SENTENCES[:5]), "".join(JAPANESE_SENTENCES[5:])])
    segments = [
        {"start": i * 6.0, "end": (i + 1) * 6.0, "text": sent, "timed_bounds": True}
        for i, sent in enumerate(JAPANESE_SENTENCES)
    ]

    alignment_map, method, map_segments = service._generate_alignment_map_with_method(segments, ebook_text)

    assert method == "lexical"
    assert map_segments is None
    assert len(alignment_map) > 50

    chars = [pt["char"] for pt in alignment_map]
    times = [pt["ts"] for pt in alignment_map]
    assert chars == sorted(chars)
    assert all(times[i] <= times[i + 1] for i in range(len(times) - 1))

    target_idx = 6
    expected_char = ebook_text.index(JAPANESE_SENTENCES[target_idx])
    expected_ts = target_idx * 6.0
    nearest = min(alignment_map, key=lambda pt: abs(pt["char"] - expected_char))
    assert abs(nearest["char"] - expected_char) <= 2
    assert abs(nearest["ts"] - expected_ts) <= 1.0


def test_lexical_alignment_anchors_chinese_smil_segments():
    service = _make_alignment_service()
    ebook_text = "".join(CHINESE_SENTENCES)
    segments = [
        {"start": i * 5.0, "end": (i + 1) * 5.0, "text": sent, "timed_bounds": True}
        for i, sent in enumerate(CHINESE_SENTENCES)
    ]

    alignment_map, method, _ = service._generate_alignment_map_with_method(segments, ebook_text)

    assert method == "lexical"
    assert len(alignment_map) > 50
    target_char = ebook_text.index(CHINESE_SENTENCES[4])
    nearest = min(alignment_map, key=lambda pt: abs(pt["char"] - target_char))
    assert abs(nearest["char"] - target_char) <= 2
    assert abs(nearest["ts"] - 20.0) <= 1.0


def test_lexical_alignment_supports_word_timed_and_subword_japanese_segments():
    service = _make_alignment_service()
    ebook_text = "".join(JAPANESE_SENTENCES[:4])
    segments = []
    for i, sent in enumerate(JAPANESE_SENTENCES[:4]):
        start = i * 5.0
        mid = start + 2.5
        end = start + 5.0
        split_at = len(sent) // 2
        segments.append({
            "start": start,
            "end": end,
            "text": sent,
            "words": [
                {"word": sent[:split_at], "start": start, "end": mid},
                {"word": sent[split_at:], "start": mid, "end": end},
            ],
        })

    alignment_map, method, _ = service._generate_alignment_map_with_method(segments, ebook_text)

    assert method == "lexical_timed"
    assert len(alignment_map) > 20

    # Overhang within WORD_SEGMENT_TOLERANCE_S (0.5s) and subword-split digits ("20"+"26" == "2026")
    seg_subword = {
        "start": 10.0,
        "end": 12.0,
        "text": "2026年の計画",
        "words": [
            {"word": "20", "start": 9.8, "end": 10.4},
            {"word": "26", "start": 10.4, "end": 10.8},
            {"word": "年の計画", "start": 10.8, "end": 12.2},
        ],
    }
    timed = service._timed_segment_tokens(seg_subword, use_cjk=True)
    assert [w["word"] for w in timed] == ["2026", "年", "の", "計", "画"]


def test_lexical_alignment_bilingual_asymmetric_activates_cjk():
    service = _make_alignment_service()
    english_notes = ("Reference commentary on maritime navigation and coastal lighthouses. " * 20)
    jp_body = "".join(JAPANESE_SENTENCES)
    ebook_text = english_notes + jp_body
    # Ebook is <30% CJK overall, but SMIL transcript is 100% Japanese
    assert is_cjk_dominant(ebook_text) is False

    segments = [
        {"start": i * 5.0, "end": (i + 1) * 5.0, "text": sent}
        for i, sent in enumerate(JAPANESE_SENTENCES)
    ]
    alignment_map, method, _ = service._generate_alignment_map_with_method(segments, ebook_text)

    assert method == "lexical"
    assert len(alignment_map) > 50


def test_lexical_alignment_backfills_early_japanese_intro():
    service = _make_alignment_service()
    filler_ebook = "静かな夜が遠く続く。"
    filler_audio = "穏やかな風をずっと待つ。"
    unique_core = "琥珀色の懐中時計"  # 8 chars: < 12 (Pass 1), == 8 (Pass 2)
    # Keep intro between _CJK_BACKFILL_MIN_CHARS (300) and non-CJK 1000-char floor (~608 chars)
    intro_ebook = (filler_ebook * 30) + unique_core + (filler_ebook * 30)
    assert 300 < len(intro_ebook) < 1000
    body_text = "".join(JAPANESE_SENTENCES)
    ebook_text = intro_ebook + body_text

    segments = [
        {"start": 0.0, "end": 20.0, "text": filler_audio * 30},
        {"start": 20.0, "end": 22.0, "text": unique_core},
        {"start": 22.0, "end": 45.0, "text": filler_audio * 30},
    ] + [
        {"start": 45.0 + i * 5.0, "end": 45.0 + (i + 1) * 5.0, "text": sent}
        for i, sent in enumerate(JAPANESE_SENTENCES)
    ]

    alignment_map, method, _ = service._generate_alignment_map_with_method(segments, ebook_text)

    assert method == "lexical"
    intro_char = ebook_text.index(unique_core)
    recovered = [pt for pt in alignment_map if abs(pt["char"] - intro_char) <= 2]
    assert recovered, "Expected Pass 2 (N=8) backfill to anchor 8-char unique phrase inside intro"
    assert abs(recovered[0]["ts"] - 20.0) <= 1.0


def test_lexical_alignment_handles_overlapping_and_trailing_empty_segments():
    service = _make_alignment_service()
    ebook_text = "".join(JAPANESE_SENTENCES) + "最後の短い後書き。"
    segments = [
        {"start": i * 5.0, "end": (i + 1) * 5.0, "text": sent}
        for i, sent in enumerate(JAPANESE_SENTENCES)
    ] + [
        {"start": 40.0, "end": 42.0, "text": "   "},  # trailing empty with earlier end timestamp
    ]

    alignment_map, method, _ = service._generate_alignment_map_with_method(segments, ebook_text)
    assert method == "lexical"
    times = [pt["ts"] for pt in alignment_map]
    assert all(times[i] <= times[i + 1] for i in range(len(times) - 1))


def test_large_japanese_book_thins_anchors_and_preserves_high_quality():
    service = _make_alignment_service()
    # Build ~10,000 unique chars (each sentence carries a unique section prefix)
    sentences = [
        f"第{i + 1}節：" + JAPANESE_SENTENCES[i % len(JAPANESE_SENTENCES)]
        for i in range(300)
    ]
    ebook_text = "".join(sentences)
    segments = [
        {"start": i * 5.0, "end": (i + 1) * 5.0, "text": sent}
        for i, sent in enumerate(sentences)
    ]

    alignment_map, method, _ = service._generate_alignment_map_with_method(segments, ebook_text)
    quality = score_map(alignment_map)

    assert method == "lexical"
    assert quality.backwards_fraction == 0.0
    assert quality.score >= 0.90
    # Thinned from ~900+ raw anchors down to ~380-450 (min_char_step=25)
    assert 200 <= len(alignment_map) <= 500


def test_slow_cjk_narration_accepted_by_fit_segments():
    # Slow Japanese narration at ~1.5 chars/sec across 300 chars / 200 seconds
    anchors = [{"char": i * 10, "ts": i * (200.0 / 30.0)} for i in range(31)]
    segs = fit_segments(anchors, boundaries=[(0, 300)], total_chars=300, min_chars_per_sec=0.5)
    assert len(segs) == 1
    assert segs[0].char_start == 0
    assert segs[0].char_end == 300


@pytest.mark.parametrize("cjk, expected_floor", [(True, 0.5), (False, 2.0)])
def test_alignment_passes_script_floor_to_fit_segments(monkeypatch, cjk, expected_floor):
    import src.services.alignment_service as alignment_module

    monkeypatch.setattr(AlignmentService, "segmented_maps_enabled", staticmethod(lambda: True))
    seen = []

    def spy(anchors, boundaries, total_chars, **kwargs):
        seen.append(kwargs.get("min_chars_per_sec"))
        return []

    monkeypatch.setattr(alignment_module, "fit_segments", spy)
    if cjk:
        sentences = JAPANESE_SENTENCES
    else:
        sentences = [
            f"Sentence {i} mentions item{i} beside place{i} near river{i} under sky{i} with friend{i} today."
            for i in range(10)
        ]
    ebook_text = ("" if cjk else " ").join(sentences)
    segments = [
        {"start": i * 5.0, "end": (i + 1) * 5.0, "text": sent}
        for i, sent in enumerate(sentences)
    ]
    service = _make_alignment_service()
    service._generate_alignment_map_with_method(
        segments, ebook_text, spine_chapters=[{"start": 0, "end": len(ebook_text)}],
    )

    assert seen == [expected_floor]


def test_backfill_drops_early_anchor_timed_after_first_anchor():
    service = _make_alignment_service()
    unique_core = "alpha bravo charlie delta echo foxtrot"  # 6 words: Pass 2 only
    intro_ebook = ("the quiet night went on " * 25) + unique_core + " " + ("the quiet night went on " * 25)
    assert len(intro_ebook) > 1000
    body = [
        f"Sentence {i} mentions item{i} beside place{i} near river{i} under sky{i} with friend{i} today."
        for i in range(20)
    ]
    ebook_text = intro_ebook + " ".join(body)
    segments = [
        {"start": 0.0, "end": 20.0, "text": "a gentle wind kept blowing " * 25},
        # Mis-timed intro segment: listed before the body but stamped after it starts.
        {"start": 100.0, "end": 102.0, "text": unique_core},
        {"start": 22.0, "end": 45.0, "text": "a gentle wind kept blowing " * 25},
    ] + [
        {"start": 45.0 + i * 5.0, "end": 45.0 + (i + 1) * 5.0, "text": sent}
        for i, sent in enumerate(body)
    ]

    alignment_map, method, _ = service._generate_alignment_map_with_method(segments, ebook_text)

    assert method == "lexical"
    times = [pt["ts"] for pt in alignment_map]
    assert all(times[i] <= times[i + 1] for i in range(len(times) - 1)), times[:6]


def test_japanese_alignment_map_scores_high_quality():
    service = _make_alignment_service()
    ebook_text = "".join(JAPANESE_SENTENCES)
    segments = [
        {"start": i * 6.0, "end": (i + 1) * 6.0, "text": sent, "timed_bounds": True}
        for i, sent in enumerate(JAPANESE_SENTENCES)
    ]

    alignment_map, method, _ = service._generate_alignment_map_with_method(segments, ebook_text)
    quality = score_map(alignment_map)

    assert method == "lexical"
    assert quality.backwards_fraction == 0.0
    assert quality.score >= 0.90


# ---------------------------------------------------------------------------
# Ruby (<ruby>/<rt>/<rp>) parity across DOM map and SMIL extractor
# ---------------------------------------------------------------------------


def test_ruby_annotations_excluded_consistently_in_dom_map_and_smil():
    xhtml = (
        '<html xmlns="http://www.w3.org/1999/xhtml"><body>'
        '<p id="p1"><ruby>早朝<rp>(</rp><rt>そうちょう</rt><rp>)</rp></ruby>の'
        '<ruby>港町<rt>みなとまち</rt></ruby>には霧が立つ。</p>'
        "</body></html>"
    )
    soup_html = BeautifulSoup(xhtml, "html.parser")
    soup_xml = BeautifulSoup(xhtml, "xml")

    nodes_html = content_string_nodes(soup_html)
    nodes_xml = content_string_nodes(soup_xml)
    text_html = joined_text(nodes_html, runs_from_nodes(nodes_html))
    text_xml = joined_text(nodes_xml, runs_from_nodes(nodes_xml))
    assert "そうちょう" not in text_html
    assert "みなとまち" not in text_html
    assert text_html == text_xml

    extractor = SmilExtractor()
    mock_zf = MagicMock()
    mock_zf.read.return_value = xhtml.encode("utf-8")
    smil_text = extractor._get_text_content(mock_zf, "OEBPS", "ch1.xhtml#p1")
    assert smil_text is not None
    assert "そうちょう" not in smil_text
    assert "みなとまち" not in smil_text
    assert "早朝" in smil_text
    assert "港町" in smil_text


# ---------------------------------------------------------------------------
# Round 2 regression tests
# ---------------------------------------------------------------------------


def test_polisher_svs_zwj_nfd_diacritics_and_10_window_sampling():
    polisher = Polisher()

    # BMP SVS (U+FE00), ZWNJ (U+200C), ZWJ (U+200D), and BOM (U+FEFF) are stripped
    assert compact_nfkc("﻿葛︀城‌と‍海") == "葛城と海"

    # Word-final NFD combining diacritic stays attached to the Latin token
    nfd_tokens = polisher.tokenize_cjk("彼はcaféに行った")
    nfc_tokens = polisher.tokenize_cjk("彼はcaféに行った")
    assert nfd_tokens == nfc_tokens
    assert "café" in nfd_tokens

    # 10-window sampling catches CJK blocks that avoid the start/middle/end thirds
    en_block = "English reference commentary on maritime navigation. " * 35
    jp_block = "".join(JAPANESE_SENTENCES) * 6
    structured = en_block + jp_block + en_block + jp_block + en_block
    assert len(structured) > 8000
    assert is_cjk_dominant(structured) is True


def test_rebuild_fragmented_sentences_mixed_script_boundaries_and_linear_speed():
    polisher = Polisher()

    # Adjacent Latin or Hangul words must keep a space even inside a CJK-dominant sentence
    latin_frags = [
        {"start": 0.0, "end": 1.0, "text": "日本語のMedia"},
        {"start": 1.0, "end": 2.0, "text": "Overlaysを使う。"},
    ]
    rebuilt_latin = polisher.rebuild_fragmented_sentences(latin_frags, "")
    assert len(rebuilt_latin) == 1
    assert rebuilt_latin[0]["text"] == "日本語のMedia Overlaysを使う。"

    hangul_frags = [
        {"start": 0.0, "end": 1.0, "text": "社會의"},
        {"start": 1.0, "end": 2.0, "text": "변화는 크다."},
    ]
    rebuilt_hangul = polisher.rebuild_fragmented_sentences(hangul_frags, "")
    assert len(rebuilt_hangul) == 1
    assert rebuilt_hangul[0]["text"] == "社會의 변화는 크다."

    # Fullwidth period (U+FF0E) terminates a CJK sentence
    fw_period = [
        {"start": 0.0, "end": 1.0, "text": "第一文が終わる．"},
        {"start": 1.0, "end": 2.0, "text": "第二文が始まる．"},
    ]
    rebuilt_fw = polisher.rebuild_fragmented_sentences(fw_period, "")
    assert len(rebuilt_fw) == 2

    # O(N) performance on 2,000 unpunctuated CJK fragments (must finish well under 1s)
    unpunctuated = [
        {"start": float(i), "end": float(i + 1), "text": "静かな港町の朝"}
        for i in range(2000)
    ]
    t0 = time.perf_counter()
    collapsed = polisher.rebuild_fragmented_sentences(unpunctuated, "")
    elapsed = time.perf_counter() - t0
    assert len(collapsed) == 1
    assert elapsed < 1.0


def test_find_time_for_text_avoids_short_window_hijack_and_normalizes_punctuation(tmp_path: Path):
    transcriber = _make_transcriber(tmp_path)
    transcript_file = tmp_path / "jp_short_tail.json"
    segments = [
        {"start": i * 5.0, "end": (i + 1) * 5.0, "text": UNRELATED_JAPANESE_SENTENCES[i % len(UNRELATED_JAPANESE_SENTENCES)]}
        for i in range(12)
    ] + [
        {"start": 60.0, "end": 65.0, "text": "「早朝の港町には、白い霧が静かに立ち込めていた。」"},
        {"start": 65.0, "end": 70.0, "text": "APIのMedia Overlaysを使って同期する。"},
    ] + [
        {"start": (14 + i) * 5.0, "end": (15 + i) * 5.0, "text": UNRELATED_JAPANESE_SENTENCES[i % len(UNRELATED_JAPANESE_SENTENCES)]}
        for i in range(10)
    ] + [
        {"start": 120.0, "end": 121.0, "text": "いた。"},
    ]
    transcript_file.write_text(json.dumps(segments, ensure_ascii=False), encoding="utf-8")

    # 1-char ASR variation ('こ' vs '込') makes window 1 score ~95.2%, so an unguarded
    # partial_ratio would let the trailing "いた。" (100% substring) hijack the match at 120s.
    ts = transcriber.find_time_for_text(str(transcript_file), "早朝の港町には白い霧が静かに立ちこめていた")
    assert ts is not None
    assert 30.0 <= ts <= 70.0

    # Mixed-case Latin embedded in CJK matches case-insensitively
    ts_mixed = transcriber.find_time_for_text(str(transcript_file), "apiのmedia overlaysを使って同期する")
    assert ts_mixed is not None
    assert 30.0 <= ts_mixed <= 75.0

    # hint_percentage path narrows search and still finds the passage
    ts_hint = transcriber.find_time_for_text(
        str(transcript_file), "早朝の港町には白い霧が静かに立ち込めていた", hint_percentage=0.5
    )
    assert ts_hint is not None
    assert 30.0 <= ts_hint <= 70.0


def test_timed_segment_tokens_clamps_end_overhang_and_rejects_malformed_bounds():
    service = _make_alignment_service()

    # End-side overhang within WORD_SEGMENT_TOLERANCE_S must clamp ts <= seg_end
    overhang_seg = {
        "start": 10.0,
        "end": 12.0,
        "text": "港町の朝",
        "words": [
            {"word": "港町", "start": 10.0, "end": 11.9},
            {"word": "の朝", "start": 12.05, "end": 12.15},
        ],
    }
    tokens = service._timed_segment_tokens(overhang_seg, use_cjk=True)
    assert [t["word"] for t in tokens] == ["港", "町", "の", "朝"]
    assert all(10.0 <= t["ts"] <= 12.0 for t in tokens)

    # Malformed segment bounds return [] instead of raising or propagating NaN
    assert service._timed_segment_tokens(
        {"start": 12.0, "end": 10.0, "text": "港町", "words": [{"word": "港町", "start": 10.0, "end": 11.0}]},
        use_cjk=True,
    ) == []
    assert service._timed_segment_tokens(
        {"start": float("nan"), "end": 12.0, "text": "港町", "words": [{"word": "港町", "start": 10.0, "end": 11.0}]},
        use_cjk=True,
    ) == []
    assert service._timed_segment_tokens(
        {"start": 10.0, "end": "bad", "text": "港町", "words": [{"word": "港町", "start": 10.0, "end": 11.0}]},
        use_cjk=True,
    ) == []
    assert service._interpolate_tokens(["港", "町"], float("nan"), 12.0) == []

    # Force-end tolerates non-finite / malformed segment end timestamps
    ebook_text = "".join(JAPANESE_SENTENCES) + "短い後書き。"
    segments = [
        {"start": i * 5.0, "end": (i + 1) * 5.0, "text": sent}
        for i, sent in enumerate(JAPANESE_SENTENCES)
    ] + [
        {"start": 50.0, "end": float("nan"), "text": "ノイズ"},
        {"start": 51.0, "end": "invalid", "text": "ノイズ"},
    ]
    alignment_map, method, _ = service._generate_alignment_map_with_method(segments, ebook_text)
    assert method == "lexical"
    assert all(math.isfinite(pt["ts"]) for pt in alignment_map)


def test_find_anchors_stride1_rejects_teaser_duplicates_and_matches_phase_shifted_cjk():
    service = _make_alignment_service()

    # Place `repeated` at char 0 (before any other anchors) so a leaked 0.0s teaser anchor
    # would survive monotonic LIS (0.0 < 105.0) if duplicate rejection were broken.
    repeated = "古い灯台の白い階段を登る"
    sentences = [
        f"第{i + 1}話：" + JAPANESE_SENTENCES[i % len(JAPANESE_SENTENCES)]
        for i in range(90)
    ]
    ebook_text = repeated + "".join(sentences)
    # 14-token teaser + unmatched filler segments shift body_segs by a non-multiple of 4
    teaser_seg = {"start": 0.0, "end": 2.0, "text": "予告：" + repeated}
    filler_segs = [
        {"start": 5.0 + i * 5.0, "end": 5.0 + (i + 1) * 5.0, "text": UNRELATED_JAPANESE_SENTENCES[i % len(UNRELATED_JAPANESE_SENTENCES)]}
        for i in range(18)
    ]
    real_rep_seg = {"start": 100.0, "end": 103.0, "text": repeated}
    body_segs = [
        {"start": 105.0 + i * 5.0, "end": 105.0 + (i + 1) * 5.0, "text": sent}
        for i, sent in enumerate(sentences)
    ]
    alignment_map, method, _ = service._generate_alignment_map_with_method(
        [teaser_seg] + filler_segs + [real_rep_seg] + body_segs, ebook_text
    )
    assert method == "lexical"
    # Phase-shifted body sentences must still anchor cleanly across the whole book
    assert len(alignment_map) > 50
    # The repeated phrase at char 0 must NOT anchor to the 0.0s teaser (excluding forced start=0 if added)
    matched_near_start = [pt for pt in alignment_map if pt["char"] <= len(repeated) and pt["ts"] > 0.0]
    assert all(pt["ts"] >= 100.0 for pt in matched_near_start)
    # Specifically, the first real anchor after char 0 must be at >= 100s (not 0.0s..5.0s from teaser)
    first_body_anchors = [pt for pt in alignment_map if 0 < pt["char"] < 100]
    assert first_body_anchors
    assert all(pt["ts"] >= 100.0 for pt in first_body_anchors)


def test_segmented_cjk_map_thins_anchors_per_segment(monkeypatch):
    service = _make_alignment_service()
    monkeypatch.setattr(service, "segmented_maps_enabled", lambda: True)

    # Two chapters of ~1,200 chars each, narrated in reverse order (Ch2 then Ch1)
    ch1_sents = [f"前編第{i + 1}節：" + JAPANESE_SENTENCES[i % len(JAPANESE_SENTENCES)] for i in range(40)]
    ch2_sents = [f"後編第{i + 1}節：" + UNRELATED_JAPANESE_SENTENCES[i % len(UNRELATED_JAPANESE_SENTENCES)] for i in range(40)]
    ch1_text = "".join(ch1_sents)
    ch2_text = "".join(ch2_sents)
    ebook_text = ch1_text + ch2_text
    spine_chapters = [
        {"start": 0, "end": len(ch1_text)},
        {"start": len(ch1_text), "end": len(ebook_text)},
    ]

    # Audio narrates ch2 first (0..200s), then ch1 (200..400s)
    segments = [
        {"start": i * 5.0, "end": (i + 1) * 5.0, "text": sent}
        for i, sent in enumerate(ch2_sents)
    ] + [
        {"start": 200.0 + i * 5.0, "end": 200.0 + (i + 1) * 5.0, "text": sent}
        for i, sent in enumerate(ch1_sents)
    ]

    alignment_map, method, map_segments = service._generate_alignment_map_with_method(
        segments, ebook_text, spine_chapters=spine_chapters
    )
    assert method == "lexical"
    assert map_segments is not None
    assert len(map_segments) == 2
    # Thinned well below the ~2,400 raw character anchors while keeping both chapters dense
    assert 60 <= len(alignment_map) <= 300
    assert all("b_idx" not in pt for pt in alignment_map)


def test_recovery_content_match_accepts_cjk_and_rejects_mismatch():
    service = _make_alignment_service()
    ebook_text = "".join(JAPANESE_SENTENCES)
    matching_segs = [
        {"start": i * 5.0, "end": (i + 1) * 5.0, "text": sent}
        for i, sent in enumerate(JAPANESE_SENTENCES)
    ]
    mismatched_segs = [
        {"start": i * 5.0, "end": (i + 1) * 5.0, "text": sent}
        for i, sent in enumerate(UNRELATED_JAPANESE_SENTENCES)
    ]

    assert service._verify_content_match(
        matching_segs, ebook_text, abs_id="jp-book",
        raise_on_mismatch=True, require_lexical_overlap=True,
    ) is True

    with pytest.raises(ContentMatchRejected):
        service._verify_content_match(
            mismatched_segs, ebook_text, abs_id="jp-book",
            raise_on_mismatch=True, require_lexical_overlap=True,
        )

    # Bilingual asymmetric recovery: English-heavy ebook + Japanese transcript
    en_notes = "Reference commentary on maritime navigation and coastal lighthouses. " * 12
    assert is_cjk_dominant(en_notes + ebook_text) is False
    assert service._verify_content_match(
        matching_segs, en_notes + ebook_text, abs_id="bilingual-book",
        raise_on_mismatch=True, require_lexical_overlap=True,
    ) is True


def test_canonical_offset_of_element_excludes_ruby_annotations():
    from lxml import etree

    from src.utils.ebook_utils import EbookParser

    xhtml = (
        '<html xmlns="http://www.w3.org/1999/xhtml"><body>'
        '<p><ruby>早朝<rp>(</rp><rt>そうちょう</rt><rp>)</rp></ruby>の港町</p>'
        '<p id="target">古い灯台</p>'
        "</body></html>"
    )
    root = etree.fromstring(xhtml.encode("utf-8"))
    target = root.xpath('//*[@id="target"]')[0]

    parser = EbookParser.__new__(EbookParser)
    offset = parser._canonical_offset_of_element(root, target)

    soup = BeautifulSoup(xhtml, "xml")
    nodes = content_string_nodes(soup)
    canonical = joined_text(nodes, runs_from_nodes(nodes))
    assert offset == canonical.index("古い灯台")


# ---------------------------------------------------------------------------
# Round 3 regression tests
# ---------------------------------------------------------------------------


def test_find_time_for_text_handles_production_800_char_cjk_query(tmp_path: Path):
    transcriber = _make_transcriber(tmp_path)
    transcript_file = tmp_path / "jp_800char.json"
    segments = [
        {
            "start": i * 5.0,
            "end": (i + 1) * 5.0,
            "text": f"第{i + 1}節の場面では" + JAPANESE_SENTENCES[i % len(JAPANESE_SENTENCES)],
        }
        for i in range(60)
    ]
    transcript_file.write_text(json.dumps(segments, ensure_ascii=False), encoding="utf-8")

    book = "".join(s["text"] for s in segments)
    mid = len(book) // 2
    query_800 = book[mid - 400 : mid + 400]
    assert len(query_800) == 800

    ts = transcriber.find_time_for_text(str(transcript_file), query_800, hint_percentage=0.5)
    assert ts is not None
    assert 120.0 <= ts <= 180.0


def test_recovery_proof_rejects_short_cjk_stub_and_accepts_30_to_50_pct_bilingual():
    service = _make_alignment_service()
    jp_sents = [f"第{i + 1}話、港町の古い灯台へ続く石畳の坂道を静かに歩き始めた。" for i in range(25)]
    matching_segs = [
        {"start": i * 5.0, "end": (i + 1) * 5.0, "text": sent}
        for i, sent in enumerate(jp_sents)
    ]

    # A 4-char CJK stub must NOT pass recovery content proof
    with pytest.raises(ContentMatchRejected):
        service._verify_content_match(
            matching_segs, "古い灯台", abs_id="jp-stub",
            raise_on_mismatch=True, require_lexical_overlap=True,
        )

    # 30%-50% CJK bilingual book (where ASR drops Japanese punctuation) must pass
    # BOTH require_lexical_overlap=True AND the non-LLM lexical guard
    book_parts, bi_segs = [], []
    for i in range(30):
        en = f"Chapter {i + 1} note about sea. "
        book_parts.append(en + f"第{i + 1}章、港町の古い灯台と静かな海辺の物語。")
        bi_segs.append({
            "start": i * 5.0,
            "end": (i + 1) * 5.0,
            "text": en + f"第{i + 1}章港町の古い灯台と静かな海辺の物語",
        })
    bi_book = "".join(book_parts)
    assert is_cjk_dominant(bi_book) is True
    assert service._verify_content_match(
        bi_segs, bi_book, abs_id="bi-40",
        raise_on_mismatch=True, require_lexical_overlap=True,
    ) is True


def test_bilingual_cjk_ebook_rejects_unrelated_english_smil_and_recovery(tmp_path: Path):
    transcriber = _make_transcriber(tmp_path)
    service = _make_alignment_service()

    # Bilingual ebook (~40% CJK, 60% English)
    en_book_words = [
        "harbor", "lighthouse", "morning", "vessel", "compass", "lantern",
        "sailor", "horizon", "breeze", "current", "anchor", "voyage",
    ]
    en_book = " ".join(
        f"Chapter {i} " + " ".join(en_book_words[(i + j) % len(en_book_words)] for j in range(12)) + "."
        for i in range(40)
    )
    jp_book = "".join(JAPANESE_SENTENCES) * 8
    bilingual_ebook = en_book + " " + jp_book
    assert is_cjk_dominant(bilingual_ebook) is True

    # Completely unrelated English audio/SMIL with different vocabulary
    en_other_words = [
        "orbital", "telemetry", "thruster", "capsule", "antenna", "reactor",
        "gravity", "station", "module", "payload", "eclipse", "telemetry",
    ]
    unrelated_en_segs = [
        {
            "start": i * 5.0,
            "end": (i + 1) * 5.0,
            "text": f"Section {i} " + " ".join(en_other_words[(i + j) % len(en_other_words)] for j in range(12)) + ".",
        }
        for i in range(40)
    ]

    ok, score = transcriber.validate_smil(unrelated_en_segs, bilingual_ebook)
    assert ok is False
    assert score < 0.05

    with pytest.raises(ContentMatchRejected):
        service._verify_content_match(
            unrelated_en_segs, bilingual_ebook, abs_id="bilingual-wrong-en",
            raise_on_mismatch=True, require_lexical_overlap=True,
        )

    # Matching English-only audio paired with the same 30%-50% CJK bilingual ebook
    # must pass both the main content-match guard and lexical recovery proof
    # (not fail due to 1-char-per-CJK vs 1-word-per-Latin token inflation).
    matching_en_segs = [
        {
            "start": i * 5.0,
            "end": (i + 1) * 5.0,
            "text": f"Chapter {i} " + " ".join(en_book_words[(i + j) % len(en_book_words)] for j in range(12)) + ".",
        }
        for i in range(40)
    ]
    ok_match, score_match = transcriber.validate_smil(matching_en_segs, bilingual_ebook)
    assert ok_match is True
    assert score_match > 0.8

    assert service._verify_content_match(
        matching_en_segs, bilingual_ebook, abs_id="bilingual-match-en",
        raise_on_mismatch=True, require_lexical_overlap=False,
    ) is True
    assert service._verify_content_match(
        matching_en_segs, bilingual_ebook, abs_id="bilingual-match-en",
        raise_on_mismatch=True, require_lexical_overlap=True,
    ) is True


def test_rebuild_fragmented_sentences_true_linear_scaling_and_closing_brackets():
    polisher = Polisher()

    # CJK closing brackets/quotes terminate sentences cleanly
    bracketed = [
        {"start": 0.0, "end": 1.0, "text": "【第一章】"},
        {"start": 1.0, "end": 2.0, "text": "《序幕》"},
        {"start": 2.0, "end": 3.0, "text": "本文が始まる。"},
    ]
    assert len(polisher.rebuild_fragmented_sentences(bracketed, "")) == 3

    # 10,000 unpunctuated CJK segments must complete in true O(N) time (< 0.5s)
    unpunctuated = [
        {"start": i * 0.5, "end": i * 0.5 + 0.4, "text": "静かな港町の朝"}
        for i in range(10000)
    ]
    t0 = time.perf_counter()
    collapsed = polisher.rebuild_fragmented_sentences(unpunctuated, "")
    elapsed = time.perf_counter() - t0
    assert len(collapsed) == 1
    assert len(collapsed[0]["text"]) == 70000
    assert elapsed < 0.5

    # Interspersed empty/whitespace segments must not break CJK or Latin merge chains
    cjk_with_blank = [
        {"start": 0.0, "end": 1.0, "text": "早朝の"},
        {"start": 1.0, "end": 1.5, "text": "   "},
        {"start": 1.5, "end": 2.5, "text": "港町。"},
    ]
    merged_cjk = polisher.rebuild_fragmented_sentences(cjk_with_blank, "")
    assert merged_cjk == [{"start": 0.0, "end": 2.5, "text": "早朝の港町。"}]
    assert cjk_with_blank[0]["end"] == 1.0  # caller dict not mutated

    latin_with_blank = [
        {"start": 0.0, "end": 1.0, "text": "Hello"},
        {"start": 1.0, "end": 1.4, "text": ""},
        {"start": 1.4, "end": 2.2, "text": "world."},
    ]
    assert polisher.rebuild_fragmented_sentences(latin_with_blank, "") == [
        {"start": 0.0, "end": 2.2, "text": "Hello world."}
    ]
