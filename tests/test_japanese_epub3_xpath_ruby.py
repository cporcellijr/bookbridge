import logging
from unittest.mock import MagicMock

from bs4 import BeautifulSoup
from lxml import html

from src.utils.ebook_utils import EbookParser
from src.utils.grimmory_cfi import GrimmoryCFIResolver


def _parser_for_single_spine(html_content: str, start: int = 0, spine_index: int = 1):
    parser = EbookParser.__new__(EbookParser)
    soup = BeautifulSoup(html_content, "html.parser")
    chapter_text = EbookParser._extract_text_from_soup(soup)
    full_text = ("x" * start) + chapter_text + " tail"
    spine_map = [
        {
            "spine_index": spine_index,
            "start": start,
            "end": start + len(chapter_text),
            "content": html_content,
        }
    ]
    parser.resolve_book_path = MagicMock(return_value="book.epub")
    parser.extract_text_and_map = MagicMock(return_value=(full_text, spine_map))
    return parser, full_text, chapter_text


def test_split_xpath_text_node_offset_preserves_index_and_offset():
    assert EbookParser._split_xpath_text_node_offset("/body/p[1]/text()[2].5") == ("/body/p[1]", 2, 5)
    assert EbookParser._split_xpath_text_node_offset("/body/p[1]/text().5") == ("/body/p[1]", 1, 5)
    assert EbookParser._split_xpath_text_node_offset("/body/p[1]/text()[3]") == ("/body/p[1]", 3, 0)
    assert EbookParser._split_xpath_text_node_offset("/body/p[1]/text()") == ("/body/p[1]", 1, 0)
    assert EbookParser._split_xpath_text_node_offset("/body/p[1]/text()[0].5") == ("/body/p[1]", None, 5)
    assert EbookParser._split_xpath_text_node_offset("/body/p[1].0") == ("/body/p[1]", None, 0)
    assert EbookParser._split_xpath_text_node_offset("/body/p[1]") == ("/body/p[1]", None, 0)
    # Backwards-compatible 2-tuple helper stays unchanged
    assert EbookParser._split_xpath_char_offset("/body/p[1]/text()[2].5") == ("/body/p[1]", 5)


def test_split_xpath_text_node_offset_rejects_malformed_suffixes():
    # Trailing newline must not match (\Z instead of $)
    assert EbookParser._split_xpath_text_node_offset("/body/p[1]/text().5\n") == ("/body/p[1]/text().5\n", None, 0)
    # Malformed /text()[...] or bare /text() garbage must not lose trailing .N
    assert EbookParser._split_xpath_text_node_offset("/body/p[1]/text()[abc].5") == ("/body/p[1]/text()[abc].5", None, 0)
    assert EbookParser._split_xpath_text_node_offset("/body/p[1]/text()[-1].5") == ("/body/p[1]/text()[-1].5", None, 0)
    assert EbookParser._split_xpath_text_node_offset("/body/p[1]/text() .5") == ("/body/p[1]/text() .5", None, 0)
    assert EbookParser._split_xpath_text_node_offset("/body/p[1]/text()/text().5") == (
        "/body/p[1]/text()/text().5", None, 0
    )
    # Double dot and chained offsets must not be stripped
    assert EbookParser._split_xpath_text_node_offset("/body/p[1]..5") == ("/body/p[1]..5", None, 0)
    assert EbookParser._split_xpath_text_node_offset("/body/p[1]/text().5.6") == ("/body/p[1]/text().5.6", None, 0)
    assert EbookParser._split_xpath_text_node_offset("/body/p[1].5.6") == ("/body/p[1].5.6", None, 0)
    # Non-ASCII digits and oversized digit strings are rejected safely
    assert EbookParser._split_xpath_text_node_offset("/body/p[1]/text().٢") == ("/body/p[1]/text().٢", None, 0)
    huge = "/body/p[1]/text()." + ("9" * 5000)
    assert EbookParser._split_xpath_text_node_offset(huge) == (huge, None, 0)


def test_normalize_ascii_whitespace_preserves_u3000():
    assert EbookParser._normalize_ascii_whitespace("  東京\u3000  大阪\n\t京都\u3000 ") == "東京\u3000 大阪 京都\u3000"


def test_resolve_xpath_to_index_uses_nth_text_node_offset():
    html_content = (
        "<html><body>"
        "<p>Lead text <em>emphasis</em> trailing text here.</p>"
        "</body></html>"
    )
    parser, full_text, _ = _parser_for_single_spine(html_content, start=10)

    idx = parser.resolve_xpath_to_index("book.epub", "/body/DocFragment[1]/body/p[1]/text()[2].5")

    # Canonical: "Lead text emphasis trailing text here."
    # " trailing text here." starts at 19; offset 5 after 1 leading space -> 19 + 4 = 23 -> "ling text here."
    assert idx == 10 + 23
    assert full_text[idx:].startswith("ling text here.")


def test_resolve_xpath_to_index_text_node_after_ruby_excludes_rt_rp_and_rtc():
    html_content = (
        "<html><head><title>章タイトル</title></head><body>"
        "<p>彼女は<ruby>東京<rp>（</rp><rt><span>とうきょう</span></rt><rp>）</rp><rtc>注釈</rtc></ruby>の空を見上げた。</p>"
        "</body></html>"
    )
    parser, full_text, chapter_text = _parser_for_single_spine(html_content, start=5)
    assert "章タイトル" not in chapter_text
    assert "とうきょう" not in chapter_text
    assert "注釈" not in chapter_text

    # Canonical chapter text: "彼女は 東京 の空を見上げた。"
    # text()[1] = "彼女は", child <ruby> = "東京", text()[2] = "の空を見上げた。"
    idx = parser.resolve_xpath_to_index("book.epub", "/body/DocFragment[1]/body/p[1]/text()[2].3")

    expected_local = chapter_text.index("見上げた。")
    assert idx == 5 + expected_local
    assert full_text[idx:].startswith("見上げた。")


def test_resolve_xpath_to_index_nested_span_inside_rt_returns_zero_offset_not_rt_text():
    html_content = (
        "<html><body>"
        "<p>本文<ruby>漢字<rt><span>かんじ</span></rt></ruby>の続き。</p>"
        "</body></html>"
    )
    parser, full_text, chapter_text = _parser_for_single_spine(html_content, start=0)

    # Zero-offset locator targeting a span inside <rt> climbs to <ruby> (offset of "漢字")
    idx = parser.resolve_xpath_to_index("book.epub", "/body/DocFragment[1]/body/p[1]/ruby/rt/span.0")
    assert idx == chapter_text.index("漢字")
    assert full_text[idx:].startswith("漢字")


def test_canonical_offset_within_element_edge_cases():
    parser = EbookParser.__new__(EbookParser)

    # Whitespace-only direct text node + zero char offset
    tree1 = html.fromstring("<html><body><p>\n  <ruby>漢字<rt>かんじ</rt></ruby>の後ろ</p></body></html>")
    p1 = tree1.xpath("//p")[0]
    assert parser._canonical_offset_within_element_for_text_node(p1, 1, 1) == 0
    assert parser._canonical_offset_within_element_for_text_node(p1, 2, 0) == len("漢字") + 1
    assert parser._canonical_offset_within_element_for_text_node(p1, 2, 1) == len("漢字") + 2

    # text_node_index is None with char_offset > 0 and leading whitespace
    tree2 = html.fromstring("<html><body><p>  abc</p></body></html>")
    p2 = tree2.xpath("//p")[0]
    assert parser._canonical_offset_within_element_for_text_node(p2, None, 3) == 1

    # Out-of-bounds text_node_index / direct_text_seen == 0 fallback
    tree3 = html.fromstring("<html><body><p><ruby>漢字<rt>かんじ</rt></ruby></p></body></html>")
    p3 = tree3.xpath("//p")[0]
    assert parser._canonical_offset_within_element_for_text_node(p3, 1, 1) == 1
    assert parser._canonical_offset_within_element_for_text_node(p3, 99, 10) == len("漢字")


def test_resolve_xpath_to_index_ruby_first_element_text_tail():
    html_content = (
        "<html><body>"
        "<p><ruby>漢字<rt>かんじ</rt></ruby>の後ろに続く本文です。</p>"
        "</body></html>"
    )
    parser, full_text, chapter_text = _parser_for_single_spine(html_content, start=0)

    # p.text is None, so ruby.tail ("の後ろに続く本文です。") is text()[1]
    idx = parser.resolve_xpath_to_index("book.epub", "/body/DocFragment[1]/body/p[1]/text().4")

    expected_local = chapter_text.index("続く本文です。")
    assert idx == expected_local
    assert full_text[idx:].startswith("続く本文です。")


def test_resolve_xpath_to_index_preserves_ideographic_space_u3000(caplog):
    html_content = (
        "<html><body>"
        "<p>東京\u3000大阪\u3000京都を巡る旅。</p>"
        "</body></html>"
    )
    parser, full_text, _ = _parser_for_single_spine(html_content, start=20)

    with caplog.at_level(logging.DEBUG, logger="src.utils.ebook_utils"):
        idx = parser.resolve_xpath_to_index("book.epub", "/body/DocFragment[1]/body/p[1]/text().3")

    assert idx == 23
    assert full_text[idx:].startswith("大阪\u3000京都")
    assert any("tier=exact_unique" in rec.message for rec in caplog.records)


def test_resolve_xpath_to_index_normalized_unique_leading_japanese_punctuation(caplog):
    # Chapter text in full_text differs in internal spacing so exact & prefix fail,
    # forcing tier=normalized_unique with leading Japanese punctuation 「.
    html_content = (
        "<html><body>"
        "<p>「東京から京都まで静かに歩いた。」</p>"
        "</body></html>"
    )
    parser = EbookParser.__new__(EbookParser)
    chapter_text = "前書き。「東京から京都まで、静かに歩いた。」"
    full_text = chapter_text + " tail"
    spine_map = [{"spine_index": 1, "start": 0, "end": len(chapter_text), "content": html_content}]
    parser.resolve_book_path = MagicMock(return_value="book.epub")
    parser.extract_text_and_map = MagicMock(return_value=(full_text, spine_map))

    with caplog.at_level(logging.DEBUG, logger="src.utils.ebook_utils"):
        idx = parser.resolve_xpath_to_index("book.epub", "/body/DocFragment[1]/body/p[1]/text().3")

    # 「東京から -> index 3 is "か" (must not double-count leading 「)
    assert idx == chapter_text.index("から京都")
    assert full_text[idx:].startswith("から京都")
    assert any("tier=normalized_unique" in rec.message for rec in caplog.records)


def test_resolve_xpath_to_index_substring_prefix_unique_with_u3000(caplog):
    # Long paragraph with U+3000 where tail differs in chapter_text so exact fails and prefix succeeds.
    prefix_part = "東京\u3000大阪\u3000京都\u3000名古屋\u3000福岡\u3000札幌\u3000仙台\u3000広島\u3000金沢\u3000長崎を巡る長い旅の記録"
    html_content = f"<html><body><p>{prefix_part}末尾A。</p></body></html>"
    parser = EbookParser.__new__(EbookParser)
    chapter_text = f"{prefix_part}末尾B。"
    full_text = chapter_text + " tail"
    spine_map = [{"spine_index": 1, "start": 0, "end": len(chapter_text), "content": html_content}]
    parser.resolve_book_path = MagicMock(return_value="book.epub")
    parser.extract_text_and_map = MagicMock(return_value=(full_text, spine_map))

    with caplog.at_level(logging.DEBUG, logger="src.utils.ebook_utils"):
        idx = parser.resolve_xpath_to_index("book.epub", "/body/DocFragment[1]/body/p[1]/text().3")

    assert idx == 3
    assert full_text[idx:].startswith("大阪\u3000京都")
    assert any("tier=substring_prefix_unique" in rec.message for rec in caplog.records)


def test_resolve_xpath_to_index_lxml_fallback_with_duplicate_ruby_paragraphs():
    para = "<p>冒頭<ruby>渋谷<rp>(</rp><rt>しぶや</rt><rp>)</rp></ruby>から歩く。</p>"
    html_content = f"<html><body>{para}{para}</body></html>"
    parser, full_text, _ = _parser_for_single_spine(html_content, start=0)

    idx = parser.resolve_xpath_to_index("book.epub", "/body/DocFragment[1]/body/p[2]/text()[2].2")

    # Second paragraph's "歩く。" starts after first paragraph ("冒頭 渋谷 から歩く。") + space + "冒頭 渋谷 " + "から"
    first_para_canonical = "冒頭 渋谷 から歩く。"
    expected = len(first_para_canonical) + 1 + len("冒頭 渋谷 から")
    assert idx == expected
    assert full_text[idx:].startswith("歩く。")


def test_resolve_xpath_to_index_clamps_huge_offset_in_lxml_fallback():
    para = "<p>同じ段落。</p>"
    html_content = f"<html><body>{para}{para}</body></html>"
    parser, full_text, chapter_text = _parser_for_single_spine(html_content, start=0)

    idx = parser.resolve_xpath_to_index("book.epub", "/body/DocFragment[1]/body/p[1]/text().9999")
    # Must clamp to end of p[1] ("同じ段落。"), not overshoot into p[2]
    assert idx == len("同じ段落。")
    assert idx < len(chapter_text)


def test_compute_xpath_at_position_skips_rt_duplicate_and_roundtrips_leading_ruby():
    html_content = (
        "<html><body>"
        "<p><ruby>明日<rp>（</rp><rt>あした</rt><rp>）</rp></ruby>の朝。</p>"
        "<p>\u3000<ruby>昨日<rt>きのう</rt></ruby>の夜。</p>"
        "<p><em>斜体のみの段落です。</em>\n</p>"
        "<p>あした</p>"
        "</body></html>"
    )
    parser, full_text, chapter_text = _parser_for_single_spine(html_content, start=0)

    # Target "あした" in p[4] — must NOT match <rt>あした</rt> in p[1]
    pos_p4 = chapter_text.index("あした")
    xpath_p4 = parser._compute_xpath_at_position("book.epub", pos_p4)
    assert xpath_p4 == "/body/DocFragment[1]/body/p[4]/text().0"

    # Target "明日" inside leading <ruby> in p[1] — must emit element-boundary .0
    pos_ruby1 = chapter_text.index("明日")
    xpath_ruby1 = parser._compute_xpath_at_position("book.epub", pos_ruby1)
    assert xpath_ruby1 == "/body/DocFragment[1]/body/p[1].0"
    assert parser.resolve_xpath_to_index("book.epub", xpath_ruby1) == pos_ruby1

    # Target "昨日" after whitespace-only leading U+3000 in p[2] — also element-boundary .0
    pos_ruby2 = chapter_text.index("昨日")
    xpath_ruby2 = parser._compute_xpath_at_position("book.epub", pos_ruby2)
    assert xpath_ruby2 == "/body/DocFragment[1]/body/p[2].0"
    assert parser.resolve_xpath_to_index("book.epub", xpath_ruby2) == pos_ruby2

    # Target leading <em> with trailing whitespace-only tail in p[3] — must round-trip to start of p[3]
    pos_em = chapter_text.index("斜体のみの段落です。")
    xpath_em = parser._compute_xpath_at_position("book.epub", pos_em)
    assert xpath_em == "/body/DocFragment[1]/body/p[3].0"
    assert parser.resolve_xpath_to_index("book.epub", xpath_em) == pos_em


def test_has_leading_non_empty_direct_text_ignores_comments_in_bs4_and_lxml():
    sample = "<html><body><p><!-- note --><ruby>明日<rt>あした</rt></ruby>の朝。</p></body></html>"
    p_bs4 = BeautifulSoup(sample, "html.parser").find("p")
    p_lxml = html.fromstring(sample).xpath("//p")[0]
    assert EbookParser._has_leading_non_empty_direct_text(p_bs4) is False
    assert EbookParser._has_leading_non_empty_direct_text(p_lxml) is False


def test_compute_xpath_at_position_child_tail_order():
    html_content = (
        "<html><body>"
        "<p><ruby><rb>同じ</rb><rt>おなじ</rt></ruby>同じ</p>"
        "</body></html>"
    )
    parser, _, chapter_text = _parser_for_single_spine(html_content, start=0)
    # Occurrence 0 ("同じ" inside <rb>) -> element-boundary .0
    first_pos = chapter_text.index("同じ")
    assert parser._compute_xpath_at_position("book.epub", first_pos) == "/body/DocFragment[1]/body/p.0"
    # Occurrence 1 ("同じ" in ruby.tail, matched on child.tail with matched_el=p) -> /text().0
    second_pos = chapter_text.rindex("同じ")
    assert parser._compute_xpath_at_position("book.epub", second_pos) == "/body/DocFragment[1]/body/p/text().0"


def test_build_xpath_treats_ruby_tags_as_fragile_inline():
    parser = EbookParser.__new__(EbookParser)
    for tag in ("ruby", "rb", "rt", "rp", "rtc"):
        assert tag in parser.CRENGINE_FRAGILE_INLINE_TAGS

    tree = html.fromstring("<html><body><p><ruby><rb>漢字</rb><rt>かんじ</rt></ruby></p></body></html>")
    rb_el = tree.xpath("//rb")[0]
    assert parser._build_xpath(rb_el) == "body/p"


def test_resolve_xpath_fallback_excludes_ruby_rt_and_preserves_internal_u3000(caplog):
    html_content = (
        "<html><head><title>頭見出し</title></head><body>"
        "<p>前文。</p>"
        "<p>東京\u3000大阪<ruby>京都<rp>（</rp><rt>きょうと</rt><rp>）</rp></ruby>へ行く。</p>"
        "</body></html>"
    )
    parser, _, _ = _parser_for_single_spine(html_content, start=0)
    # Force fallback path inside resolve_xpath by making resolve_xpath_to_index return None
    parser.resolve_xpath_to_index = MagicMock(return_value=None)

    with caplog.at_level(logging.DEBUG, logger="src.utils.ebook_utils"):
        snippet = parser.resolve_xpath("book.epub", "/body/DocFragment[1]/body/p[2]/text()[2].1")
    assert snippet is not None
    assert snippet.startswith("行く。")
    assert "きょうと" not in snippet
    assert "頭見出し" not in snippet
    assert not any("Exact text match failed" in rec.message for rec in caplog.records)


def test_resolve_xpath_lxml_fallback_when_exact_text_misses(caplog):
    html_content = (
        "<html><body>"
        "<p>前文。</p>"
        "<p>本文<ruby>大阪<rt>おおさか</rt></ruby>の旅。</p>"
        "</body></html>"
    )
    parser = EbookParser.__new__(EbookParser)
    # Slightly different chapter text in full_text forces exact match miss -> LXML fallback
    chapter_text = "前文。 本文 大阪 の旅！"
    full_text = chapter_text + " tail"
    spine_map = [{"spine_index": 1, "start": 0, "end": len(chapter_text), "content": html_content}]
    parser.resolve_book_path = MagicMock(return_value="book.epub")
    parser.extract_text_and_map = MagicMock(return_value=(full_text, spine_map))
    parser.resolve_xpath_to_index = MagicMock(return_value=None)

    with caplog.at_level(logging.DEBUG, logger="src.utils.ebook_utils"):
        snippet = parser.resolve_xpath("book.epub", "/body/DocFragment[1]/body/p[2]/text()[2].1")
    assert snippet is not None
    assert snippet.startswith("旅！")
    assert "おおさか" not in snippet
    assert any("Exact text match failed" in rec.message for rec in caplog.records)


def test_grimmory_cfi_direct_child_ruby_under_body_does_not_invent_p():
    html_content = "<html><head></head><body><ruby><rb>東京</rb><rt>とうきょう</rt></ruby></body></html>"
    parser, _, _ = _parser_for_single_spine(html_content, start=0)
    resolver = GrimmoryCFIResolver(parser, "book.epub")
    # /6/2! -> fragment 1; /4 -> body; /2 -> ruby; /2 -> rb; /1:0 -> "東京"
    xpath = resolver._cfi_point_to_xpointer("epubcfi(/6/2!/4/2/2/1:0)")
    assert xpath == "/body/DocFragment[1]/body/ruby/rb/text().0"


def test_compute_xpath_at_position_bs4_fallback_climbed_inline_emits_element_boundary(monkeypatch):
    html_content = (
        "<html><body>"
        "<p><!-- note --><ruby>明日<rt>あした</rt></ruby>の朝。</p>"
        "</body></html>"
    )
    parser, _, chapter_text = _parser_for_single_spine(html_content, start=0)
    # Force LXML hybrid anchor lookup to miss so the BS4 fallback path runs
    fake_empty_tree = html.fromstring("<html><body></body></html>")
    monkeypatch.setattr("src.utils.ebook_utils.html.fromstring", lambda _c: fake_empty_tree)

    pos_ruby = chapter_text.index("明日")
    xpath = parser._compute_xpath_at_position("book.epub", pos_ruby)
    assert xpath == "/body/DocFragment[1]/body/p[1].0"
