"""Tests for CJK (Japanese/Chinese) SMIL validation and lexical alignment (issue #665)."""

import tempfile
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from src.services.alignment_service import AlignmentService
from src.utils.polisher import Polisher, char_ngrams, is_cjk_dominant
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
# Polisher CJK detection & tokenization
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


def test_char_ngrams_ignores_whitespace_and_normalizes_nfkc():
    g1 = char_ngrams("第１章 始まり ました", n=4)
    g2 = char_ngrams("第1章始まりました", n=4)
    assert g1 == g2
    assert "第1章始" in g1


# ---------------------------------------------------------------------------
# SMIL validation (AudioTranscriber.validate_smil)
# ---------------------------------------------------------------------------


def test_validate_smil_accepts_matching_japanese_book():
    with tempfile.TemporaryDirectory() as tmp:
        transcriber = _make_transcriber(Path(tmp))
        # Ebook text has continuous paragraphs without spaces between sentences,
        # while SMIL splits each sentence into its own timed segment.
        ebook_text = "".join(JAPANESE_SENTENCES)
        smil_segments = [
            {"start": i * 5.0, "end": (i + 1) * 5.0, "text": sent}
            for i, sent in enumerate(JAPANESE_SENTENCES)
        ]

        is_valid, score = transcriber.validate_smil(smil_segments, ebook_text)

    assert is_valid is True
    assert score >= 0.95


def test_validate_smil_accepts_matching_chinese_book():
    with tempfile.TemporaryDirectory() as tmp:
        transcriber = _make_transcriber(Path(tmp))
        ebook_text = "".join(CHINESE_SENTENCES)
        smil_segments = [
            {"start": i * 4.0, "end": (i + 1) * 4.0, "text": sent}
            for i, sent in enumerate(CHINESE_SENTENCES)
        ]

        is_valid, score = transcriber.validate_smil(smil_segments, ebook_text)

    assert is_valid is True
    assert score >= 0.95


def test_validate_smil_rejects_mismatched_japanese_book():
    with tempfile.TemporaryDirectory() as tmp:
        transcriber = _make_transcriber(Path(tmp))
        ebook_text = "".join(JAPANESE_SENTENCES)
        wrong_smil = [
            {"start": i * 5.0, "end": (i + 1) * 5.0, "text": sent}
            for i, sent in enumerate(UNRELATED_JAPANESE_SENTENCES)
        ]

        is_valid, score = transcriber.validate_smil(wrong_smil, ebook_text)

    assert is_valid is False
    assert score < 0.15


def test_validate_smil_rejects_language_mismatch():
    with tempfile.TemporaryDirectory() as tmp:
        transcriber = _make_transcriber(Path(tmp))
        ebook_text = "".join(JAPANESE_SENTENCES)
        english_smil = [
            {"start": 0.0, "end": 5.0, "text": "The harbor town was quiet in the early morning mist."},
            {"start": 5.0, "end": 10.0, "text": "Climbing the old lighthouse stairs felt brisk in the breeze."},
        ]

        is_valid, score = transcriber.validate_smil(english_smil, ebook_text)

    assert is_valid is False
    assert score == 0.0


def test_validate_smil_preserves_english_behavior():
    with tempfile.TemporaryDirectory() as tmp:
        transcriber = _make_transcriber(Path(tmp))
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


def test_is_low_quality_text_handles_cjk_without_spaces():
    with tempfile.TemporaryDirectory() as tmp:
        transcriber = _make_transcriber(Path(tmp))

        assert transcriber._is_low_quality_text("早朝の港町には、白い霧が静かに立ち込めていた。") is False
        assert transcriber._is_low_quality_text("はい") is True
        assert transcriber._is_low_quality_text("♪ 音楽 ♪") is True
        assert transcriber._is_low_quality_text("One two three four") is False
        assert transcriber._is_low_quality_text("Too short") is True


# ---------------------------------------------------------------------------
# Lexical alignment (AlignmentService._generate_alignment_map_with_method)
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
    # Must produce real anchors across the book, not a 2-point linear fallback
    assert len(alignment_map) > 50

    # Verify monotonicity and positional accuracy against a known mid-book sentence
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


def test_lexical_alignment_supports_word_timed_japanese_segments():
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


def test_lexical_alignment_backfills_early_japanese_intro():
    service = _make_alignment_service()
    # Create an intro > 1000 chars & > 30s where surrounding characters differ
    # between ebook and transcript so no 12-char window matches in Pass 1,
    # while an 8-char unique core phrase inside the intro is recovered by Pass 2 (N=6).
    filler_ebook = "静かな夜が遠く続く。"
    filler_audio = "穏やかな風をずっと待つ。"
    unique_core = "琥珀色の懐中時計"  # 8 chars: < 12 (Pass 1), >= 6 (Pass 2)
    intro_ebook = (filler_ebook * 45) + unique_core + (filler_ebook * 60)
    body_text = "".join(JAPANESE_SENTENCES)
    ebook_text = intro_ebook + body_text

    segments = [
        {"start": 0.0, "end": 20.0, "text": filler_audio * 45},
        {"start": 20.0, "end": 22.0, "text": unique_core},
        {"start": 22.0, "end": 45.0, "text": filler_audio * 60},
    ] + [
        {"start": 45.0 + i * 5.0, "end": 45.0 + (i + 1) * 5.0, "text": sent}
        for i, sent in enumerate(JAPANESE_SENTENCES)
    ]

    alignment_map, method, _ = service._generate_alignment_map_with_method(segments, ebook_text)

    assert method == "lexical"
    intro_char = ebook_text.index(unique_core)
    recovered = [pt for pt in alignment_map if abs(pt["char"] - intro_char) <= 2]
    assert recovered, "Expected Pass 2 (N=6) backfill to anchor 8-char unique phrase inside intro"
    assert abs(recovered[0]["ts"] - 20.0) <= 1.0


def test_japanese_alignment_map_scores_high_quality():
    from src.services.map_quality import score_map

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
