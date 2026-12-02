"""Focused coverage for audio bookmark sentence to KOReader range mapping."""

from src.utils.bookfusion_offsets import BookFusionOffsetMapper
from src.utils.grimmory_cfi import GrimmoryCFIResolver
from src.utils.sentence_range import sentence_range


def _xhtml(body: str) -> str:
    return ('<html xmlns="http://www.w3.org/1999/xhtml"><body>'
            f'{body}</body></html>')


class _Parser:
    CRENGINE_FRAGILE_INLINE_TAGS = set()

    def __init__(self, text: str, content: str):
        self.text = text
        self.content = content

    def resolve_book_path(self, filename: str) -> str:
        return filename

    def extract_text_and_map(self, _path):
        return self.text, [{"start": 0, "end": len(self.text), "content": self.content,
                            "spine_index": 1}]

    @staticmethod
    def _split_xpath_char_offset(path):
        return BookFusionOffsetMapper._split_char_offset(path)

    def _resolve_xpath_target_node(self, _filename, spine_map, spine_index, xpath):
        from lxml import html
        item = next(row for row in spine_map if row["spine_index"] == spine_index)
        tree = html.fromstring(item["content"])
        return item, tree, tree.xpath(xpath)[0]

    @staticmethod
    def _build_xpath(element):
        parts = []
        while element is not None and element.tag != "html":
            parts.insert(0, element.tag)
            element = element.getparent()
        return "/".join(parts)


def test_repeated_sentence_uses_its_character_rank_near_sentence_end():
    sentence = "Echo sentence appears here."
    text = f"{sentence} Then a long passage fills the middle. {sentence}"
    parser = _Parser(text, _xhtml(f"<p>{text}</p>"))

    rng = sentence_range(parser, "book.epub", text.rfind("here.") + 3)

    assert rng is not None
    assert rng["text"] == sentence
    mapper = BookFusionOffsetMapper(0, parser.content)
    start = mapper.xpointer_to_offset(rng["pos0"])
    end = mapper.xpointer_to_offset(rng["pos1"])
    assert mapper.text_between(start, end) == sentence
    assert start == len(sentence) + len(" Then a long passage fills the middle. ")
    resolver = GrimmoryCFIResolver(parser, "book.epub")
    cfi = resolver.xpointer_range_to_cfi(rng["pos0"], rng["pos1"])
    assert resolver.split_cfi_range(cfi) == (
        f"epubcfi(/6/2!/2/2/1:{start})",
        f"epubcfi(/6/2!/2/2/1:{start + len(sentence)})",
    )
    assert resolver.cfi_range_to_xpointers(cfi) == (rng["pos0"], rng["pos1"])


def test_close_repeats_near_end_use_selected_sentence_when_dom_whitespace_differs():
    sentence = "Echo sentence appears here."
    text = "Opening. " + ("middle words. " * 90) + sentence + " Gap. " + sentence
    dom_text = text.replace(" Gap. ", " " + (" " * 500) + "Gap. ")
    parser = _Parser(text, _xhtml(f"<p>{dom_text}</p>"))
    selected = text.index(sentence, text.index("middle words."))

    rng = sentence_range(parser, "book.epub", selected + 3)

    assert rng is not None
    assert rng["text"] == sentence
    mapper = BookFusionOffsetMapper(0, parser.content)
    start = mapper.xpointer_to_offset(rng["pos0"])
    assert mapper.text_between(start, start + len(sentence)) == sentence
    assert start == dom_text.index(sentence)


def test_inline_joiner_is_removed_and_supplementary_final_character_is_in_range():
    spoken = "A café opens 😀."
    extracted = "A ca\u2063fé opens 😀."
    # The content's text nodes concatenate to the joiner-free extracted form.
    parser = _Parser(extracted, _xhtml("<p>A ca<em>fé opens 😀.</em></p>"))

    rng = sentence_range(parser, "book.epub", extracted.index("😀") + 1)

    assert rng is not None
    assert rng["text"].replace(" ", "") == spoken.replace(" ", "")
    mapper = BookFusionOffsetMapper(0, parser.content)
    start = mapper.xpointer_to_offset(rng["pos0"])
    end = mapper.xpointer_to_offset(rng["pos1"])
    assert mapper.text_between(start, end).replace(" ", "") == spoken.replace(" ", "")
    assert rng["pos1"].endswith("text().11")
    resolver = GrimmoryCFIResolver(parser, "book.epub")
    cfi = resolver.xpointer_range_to_cfi(rng["pos0"], rng["pos1"])
    assert cfi == "epubcfi(/6/2!/2/2,/1:0,/2/1:12)"
    assert resolver.cfi_range_to_xpointers(cfi) == (rng["pos0"], rng["pos1"])


def test_different_substantive_chapter_text_is_skipped():
    sentence = "The quiet room waited."
    parser = _Parser(sentence, _xhtml("<p>The noisy room waited.</p>"))

    assert sentence_range(parser, "book.epub", 5) is None


def test_matching_phrase_is_skipped_when_full_chapter_text_differs():
    text = "Intro. The quiet room waited."
    parser = _Parser(text, _xhtml("<p>Replacement. The quiet room waited.</p>"))

    assert sentence_range(parser, "book.epub", text.index("quiet")) is None


def test_repeated_whitespace_before_endpoint_is_skipped_for_crengine_offsets():
    text = "Intro.      Selected sentence."
    parser = _Parser(text, _xhtml(f"<p>{text}</p>"))

    assert sentence_range(parser, "book.epub", text.index("Selected") + 2) is None


def test_repeated_whitespace_after_selected_endpoint_does_not_block_range():
    text = "Intro. Selected sentence.      Trailing text."
    parser = _Parser(text, _xhtml(f"<p>{text}</p>"))

    rng = sentence_range(parser, "book.epub", text.index("Selected") + 2)

    assert rng is not None
    assert rng["text"] == "Selected sentence."


def test_long_sentence_clip_contains_target_without_splitting_boundary_words():
    sentence = " ".join(f"word{i}" for i in range(150)) + "."
    parser = _Parser(sentence, _xhtml(f"<p>{sentence}</p>"))
    offset = sentence.index("word110") + 2

    rng = sentence_range(parser, "book.epub", offset)

    assert rng is not None
    assert "word110" in rng["text"]
    assert len(rng["text"]) <= 620
    start = parser.content.index(rng["text"])
    end = start + len(rng["text"])
    assert start == parser.content.index("<p>") + 3 or parser.content[start - 1].isspace()
    assert end >= len(parser.content) or parser.content[end].isspace() or rng["text"].endswith(".")


def test_long_word_clip_keeps_the_bookmarked_character():
    sentence = "A " + "x" * 480 + " " + "tail " * 150 + "ends."
    parser = _Parser(sentence, _xhtml(f"<p>{sentence}</p>"))
    offset = 403

    rng = sentence_range(parser, "book.epub", offset)

    assert rng is not None
    mapper = BookFusionOffsetMapper(0, parser.content)
    assert mapper.xpointer_to_offset(rng["pos0"]) <= offset < mapper.xpointer_to_offset(rng["pos1"])
    assert len(rng["text"]) <= 600


def test_long_sentence_clipping_translates_inline_joiner_offset():
    prefix = "example " * 350
    extracted_prefix = "ex\u2063ample " * 350
    tail = "Spoken " + "tail " * 150 + "ends."
    parser = _Parser(extracted_prefix + tail, _xhtml(f"<p>{prefix}{tail}</p>"))

    rng = sentence_range(parser, "book.epub", len(extracted_prefix))

    assert rng is not None
    assert "Spoken" in rng["text"]
