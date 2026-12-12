import epubcfi
from lxml import html
import os
import tempfile
import zipfile
from src.services.readalong_segments import split_sentences
from src.utils.bookfusion_offsets import BookFusionOffsetMapper
from src.utils.ebook_utils import EbookParser
from src.utils.sentence_range import sentence_range


def _make_japanese_epub(path: str, xhtml_body: str) -> str:
    container = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
        '<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles>'
        '</container>'
    )
    opf = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<package xmlns="http://www.idpf.org/2007/opf" version="3.0">'
        '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:identifier id="id">1</dc:identifier><dc:title>テスト</dc:title><dc:language>ja</dc:language></metadata>'
        '<manifest>'
        '<item id="ch1" href="ch1.xhtml" media-type="application/xhtml+xml"/>'
        '</manifest>'
        '<spine><itemref idref="ch1"/></spine>'
        '</package>'
    )
    xhtml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>テスト書籍タイトル</title></head>'
        f'<body>{xhtml_body}</body></html>'
    )
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("META-INF/container.xml", container)
        zf.writestr("OEBPS/content.opf", opf)
        zf.writestr("OEBPS/ch1.xhtml", xhtml)
    return path


def test_generate_and_resolve_cfi_roundtrip_with_ruby_and_smil_spans():
    """Generated CFIs must include odd text-node steps + UTF-16 offsets and round-trip within 0 chars."""
    body = (
        '<div id="main">'
        '<p class="p1"><span id="s1">吾輩は<ruby>猫<rp>（</rp><rt>ねこ</rt><rp>）</rp></ruby>である。名前はまだ無い。どこで生れたかとんと見当がつかぬ。</span></p>'
        '<p id="p1"><span id="s2">　何でも薄暗いじめじめした所で<ruby>泣<rt>な</rt></ruby>いていた事だけは記憶している。</span></p>'
        '<p id="p2"><span id="s3">\n      彼は𠮟𠮟𠮟と三回も𠮟られたので驚いた。</span></p>'
        '</div>'
    )
    with tempfile.TemporaryDirectory() as tmp:
        epub = _make_japanese_epub(os.path.join(tmp, "jp_ruby.epub"), body)
        parser = EbookParser(books_dir=tmp)
        full_text, spine_map = parser.extract_text_and_map(epub)
        item = spine_map[0]

        for target in (0, 5, 10, 18, 30, 45, 58, 75, 85):
            if target >= len(full_text):
                continue
            cfi = parser._generate_cfi(item["spine_index"] - 1, item["content"], target)
            # Spec-compliant: must end with odd text step /N:offset
            step_part = cfi.rsplit("/", 1)[-1].rstrip(")")
            step_num = int(step_part.split(":")[0])
            assert step_num % 2 == 1, f"CFI {cfi} must end on odd text-node step"

            resolved = parser.resolve_cfi_to_index(epub, cfi)
            assert resolved == target, f"Round-trip drift for target={target}: cfi={cfi} resolved={resolved}"


def test_resolve_cfi_odd_text_step_after_ruby_and_exact_id_assertion():
    """Odd text-node steps (/3, /5) after <ruby> and exact [id] assertions must not drift or match @class/substrings."""
    body = (
        '<div>'
        '<p class="p1" id="p10-intro"><span id="s0">　これは序文の段落です。</span></p>'
        '<p id="p1"><span id="s1">吾輩は<ruby>猫<rt>ねこ</rt></ruby>である。<ruby>名前<rt>なまえ</rt></ruby>はまだ無い。</span></p>'
        '<p id="p2"><span id="s2">　彼は𠮟𠮟𠮟と三回も𠮟られたので驚いた。</span></p>'
        '</div>'
    )
    with tempfile.TemporaryDirectory() as tmp:
        epub = _make_japanese_epub(os.path.join(tmp, "jp_assertions.epub"), body)
        parser = EbookParser(books_dir=tmp)
        full_text, _ = parser.extract_text_and_map(epub)

        # Exact [id] assertion on p1 must NOT hijack to <p class="p1" id="p10-intro">
        idx_p1 = parser.resolve_cfi_to_index(epub, "epubcfi(/6/2!/4/2/4[p1]/2[s1]/1:0)")
        assert full_text[idx_p1:idx_p1 + 3] == "吾輩は"

        # Odd step /3 after <ruby>猫<rt>ねこ</rt></ruby> -> "である。"
        idx_after_first_ruby = parser.resolve_cfi_to_index(epub, "epubcfi(/6/2!/4/2/4[p1]/2[s1]/3:0)")
        assert full_text[idx_after_first_ruby:idx_after_first_ruby + 4] == "である。"

        # Odd step /5 after second <ruby>名前<rt>なまえ</rt></ruby> -> "はまだ無い。"
        idx_after_second_ruby = parser.resolve_cfi_to_index(epub, "epubcfi(/6/2!/4/2/4[p1]/2[s1]/5:0)")
        assert full_text[idx_after_second_ruby:idx_after_second_ruby + 5] == "はまだ無い"

        # Leading fullwidth U+3000 indent must be subtracted from DOM char offset
        # DOM text: "　これは序文の段落です。" -> DOM offset 4 is "序"
        idx_u3000 = parser.resolve_cfi_to_index(epub, "epubcfi(/6/2!/4/2/2[p10-intro]/2[s0]/1:4)")
        assert full_text[idx_u3000:idx_u3000 + 2] == "序文"

        # UTF-16 surrogate pairs: "　彼は𠮟𠮟𠮟と三回も𠮟られたので驚いた。"
        # UTF-16 offset of '驚': 1(　)+2(彼は)+6(𠮟𠮟𠮟)+4(と三回も)+2(𠮟)+5(られたので) = 20
        idx_surrogate = parser.resolve_cfi_to_index(epub, "epubcfi(/6/2!/4/2/6[p2]/2[s2]/1:20)")
        assert full_text[idx_surrogate:idx_surrogate + 3] == "驚いた"


def test_sentence_range_and_xpath_exclude_ruby_rt_rp():
    """sentence_range() and resolve_xpath_to_index() must exclude <rt>/<rp> ruby furigana."""
    body = (
        '<p>これは<ruby>漢字<rp>（</rp><rt>かんじ</rt><rp>）</rp></ruby>のテストです。次の文です。</p>'
        '<p>二番目の段落では<ruby>猫<rt>ねこ</rt></ruby>が鳴く。</p>'
    )
    with tempfile.TemporaryDirectory() as tmp:
        epub = _make_japanese_epub(os.path.join(tmp, "jp_bookmark.epub"), body)
        parser = EbookParser(books_dir=tmp)
        full_text, spine_map = parser.extract_text_and_map(epub)

        # BookFusionOffsetMapper excludes <rt>/<rp>
        mapper = BookFusionOffsetMapper(1, spine_map[0]["content"])
        joined = "".join(s.text for s in mapper.spans)
        assert "かんじ" not in joined
        assert "ねこ" not in joined

        # sentence_range succeeds on <ruby> chapter and splits on Japanese 。
        rng = sentence_range(parser, epub, 0)
        assert rng is not None
        assert rng["text"] == "これは漢字のテストです。"

        # resolve_xpath_to_index resolves p[2] accurately without <title>/<rt> drift
        p2_start = full_text.index("二番目の段落")
        resolved_p2 = parser.resolve_xpath_to_index(epub, "/body/DocFragment[1]/body/p[2]/text().0")
        assert resolved_p2 == p2_start


def test_split_sentences_supports_cjk_terminators():
    """CJK sentence terminators (。！？) with optional closing quotes must split sentences."""
    text = "吾輩は猫である。「名前はまだ無い。」どこで生れたか？見当がつかぬ！"
    spans = split_sentences(text)
    sentences = [text[s:e] for s, e in spans]
    assert sentences == [
        "吾輩は猫である。",
        "「名前はまだ無い。」",
        "どこで生れたか？",
        "見当がつかぬ！",
    ]


def test_cfi_round_trip_with_comment_split_text_nodes(tmp_path):
    """Comments splitting text nodes must not crash with NameError or drift offsets."""
    body = '''
  <p id="c1">foo<!--comment-->bar</p>
  <p id="c2">hello<!-- c -->   world</p>
'''
    epub_path = _make_japanese_epub(str(tmp_path / "comments.epub"), body)
    parser = EbookParser(books_dir=tmp_path)
    full_text, spine_map = parser.extract_text_and_map(str(epub_path))
    item = spine_map[0]

    for needle in ("bar", "world"):
        idx = full_text.index(needle)
        cfi = parser._generate_cfi(item["spine_index"] - 1, item["content"], idx)
        assert cfi is not None
        resolved = parser.resolve_cfi_to_index(str(epub_path), cfi)
        assert resolved == idx, f"Drift for {needle}: expected {idx}, got {resolved} (cfi={cfi})"


def test_cjk_split_sentences_keeps_trailing_period_after_closing_bracket():
    text = "彼は言った（本当か？）。次の文。 "
    spans = split_sentences(text)
    sentences = [text[s:e] for s, e in spans]
    assert sentences == ["彼は言った（本当か？）。", "次の文。"]


def test_cfi_roundtrip_preserves_whitespace_before_comment_and_no_head():
    """Whitespace-only text before comments/PIs and <html><body> without <head> must round-trip cleanly."""
    parser = EbookParser(books_dir=".")
    xhtml_ws = b"<html><head></head><body><p>\n      <!-- c -->hello world</p></body></html>"
    cfi = parser._generate_cfi(0, xhtml_ws, 6)  # 'w' in 'world'
    tree = html.fromstring(xhtml_ws)
    parsed = epubcfi.parse(cfi)
    el, text_step = parser._walk_cfi_steps(tree, parsed.steps[3:])
    char_off = parsed.offset.value
    assert parser._canonical_offset_in_element(tree, el, text_step, char_off) == 6

    xhtml_no_head = b"<html><body><p>First</p><p>Second</p></body></html>"
    cfi2 = parser._generate_cfi(0, xhtml_no_head, 6)
    tree2 = html.fromstring(xhtml_no_head)
    parsed2 = epubcfi.parse(cfi2)
    el2, text_step2 = parser._walk_cfi_steps(tree2, parsed2.steps[3:])
    char_off2 = parsed2.offset.value
    assert parser._canonical_offset_in_element(tree2, el2, text_step2, char_off2) == 6


def test_walk_cfi_steps_strips_assertion_params_and_prefers_direct_child():
    """EPUB CFI 1.1 ;s=b parameters are stripped and direct child @id beats nested duplicate @id."""
    parser = EbookParser(books_dir=".")
    xhtml = (
        b"<html><head></head><body>"
        b"<div><section><span id='p1'>Deep wrong</span></section></div>"
        b"<div id='p1'><p>Right target</p></div>"
        b"</body></html>"
    )
    tree = html.fromstring(xhtml)
    parsed = epubcfi.parse("epubcfi(/6/2!/4/6[p1;s=b]/2/1:0)")
    el, text_step = parser._walk_cfi_steps(tree, parsed.steps[3:])
    assert el.tag == "p"
    assert el.text == "Right target"
    assert text_step == 1


def test_split_sentences_latin_to_japanese_and_fullwidth_punctuation():
    """Latin sentence followed by Japanese text/quotes and fullwidth punctuation must split cleanly."""
    s1 = "Hello world. こんにちは。次の文。"
    assert [s1[a:b] for a, b in split_sentences(s1)] == ["Hello world.", "こんにちは。", "次の文。"]
    s2 = "Hello world. 「こんにちは。」"
    assert [s2[a:b] for a, b in split_sentences(s2)] == ["Hello world.", "「こんにちは。」"]
    s3 = "本当か⁉信じられない‼次の文．円周率は３．１４です．"
    assert [s3[a:b] for a, b in split_sentences(s3)] == ["本当か⁉", "信じられない‼", "次の文．", "円周率は３．１４です．"]


def test_cfi_roundtrip_with_xml_declaration_and_wrapped_tree():
    parser = EbookParser(books_dir=".")
    xhtml = b'<?xml version="1.0" encoding="utf-8"?><html><body><p>First</p><p>Second</p></body></html>'
    tree = html.fromstring(xhtml)
    full_text = parser._canonical_text_of_subtree(tree)
    idx = full_text.index("Second")
    cfi = parser._generate_cfi(0, xhtml, idx)
    assert cfi is not None
    parsed = epubcfi.parse(cfi)
    el, text_step = parser._walk_cfi_steps(tree, parsed.steps[3:])
    resolved = parser._canonical_offset_in_element(tree, el, text_step, parsed.offset.value)
    assert resolved == idx


def test_readalong_segments_splits_after_digit_and_fullwidth_period():
    s1 = "合計は１００．次の文．"
    assert [s1[a:b] for a, b in split_sentences(s1)] == ["合計は１００．", "次の文．"]
    s2 = "バージョン2．次の文．"
    assert [s2[a:b] for a, b in split_sentences(s2)] == ["バージョン2．", "次の文．"]
    s3 = "円周率は３．１４です。"
    assert [s3[a:b] for a, b in split_sentences(s3)] == ["円周率は３．１４です。"]
