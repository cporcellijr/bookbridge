"""Tests for SMIL 3.0 clock values, single-quoted xmlns stripping, omitted clipEnd, and <rtc> exclusion."""

import zipfile
import io
import tempfile
from pathlib import Path

import json
import math
import unittest
import xml.etree.ElementTree as ET
from unittest.mock import MagicMock

from bs4.element import NavigableString, Tag

from src.utils.smil_extractor import AUDIO_DURATIONS_ENTRY, SmilExtractor

class _DummyTag(Tag):
    """Minimal Tag stand-in compatible with both real bs4 and lightweight test stubs."""

    def __init__(self, name, contents=None, attrs=None):
        self.name = name
        self.contents = list(contents or [])
        self._attrs = dict(attrs or {})
        self.interesting_string_types = (NavigableString,)
        self.MAIN_CONTENT_STRING_TYPES = (NavigableString,)

    def get(self, key, default=None):
        return self._attrs.get(key, default)

class TestSmilParserEdgeCases(unittest.TestCase):
    def setUp(self):
        self.extractor = SmilExtractor()

    def test_strip_namespaces_supports_single_quotes_complex_prefixes_and_preserves_attr_values(self):
        xml = (
            "<smil xmlns='http://www.w3.org/ns/SMIL' "
            "xmlns:epub_ops='http://www.idpf.org/2007/ops' version='3.0'>"
            "<body><par title=\"note xmlns='keep'\">"
            "<epub_ops:text epub_ops:type='bodymatter' src='ch1.xhtml#p1'>hi</epub_ops:text>"
            "</par></body></smil>"
        )
        stripped = self.extractor._strip_namespaces(xml)
        root = ET.fromstring(stripped)
        self.assertEqual(root.tag, "smil")
        par = root.find(".//par")
        self.assertIsNotNone(par)
        self.assertEqual(par.get("title"), "note xmlns='keep'")
        text_elem = par.find("text")
        self.assertIsNotNone(text_elem)
        self.assertEqual(text_elem.get("type"), "bodymatter")
        self.assertEqual(text_elem.get("src"), "ch1.xhtml#p1")

    def test_parse_timestamp_supports_smil_clock_units_and_colon_with_s(self):
        self.assertAlmostEqual(self.extractor._parse_timestamp("500ms"), 0.5)
        self.assertAlmostEqual(self.extractor._parse_timestamp("12.5s"), 12.5)
        self.assertAlmostEqual(self.extractor._parse_timestamp("2.5min"), 150.0)
        self.assertAlmostEqual(self.extractor._parse_timestamp("1.5h"), 5400.0)
        self.assertAlmostEqual(self.extractor._parse_timestamp("01:02:03.5"), 3723.5)
        self.assertAlmostEqual(self.extractor._parse_timestamp("0:01:23.4s"), 83.4)
        self.assertAlmostEqual(self.extractor._parse_timestamp("02:30"), 150.0)

    def test_parse_timestamp_and_optional_reject_malformed_or_negative_values(self):
        for bad in ("bad:time", "1:2:3:4", "01:-30", "-1:90", "-5s", "nan", "inf"):
            self.assertIsNone(self.extractor._parse_optional_timestamp(bad))
            self.assertEqual(self.extractor._parse_timestamp(bad), 0.0)

        neg_zero = self.extractor._parse_timestamp("-0s")
        self.assertEqual(neg_zero, 0.0)
        self.assertFalse(math.copysign(1.0, neg_zero) < 0)

    def test_omitted_clip_end_uses_next_clip_begin_and_recorded_audio_duration(self):
        smil = b"""<?xml version='1.0' encoding='utf-8'?>
        <smil xmlns='http://www.w3.org/ns/SMIL' version='3.0'>
            <body>
                <par>
                    <text src='ch1.xhtml#p1'/>
                    <audio src='audio/ch1.mp3' clipBegin='10s'/>
                </par>
                <par>
                    <text src='ch1.xhtml#p2'/>
                    <audio src='audio/ch1.mp3' clipBegin='25s' clipEnd='40s'/>
                </par>
                <par>
                    <text src='ch1.xhtml#p3'/>
                    <audio src='audio/ch1.mp3' clipBegin='40s'/>
                </par>
                <par>
                    <text src='ch1.xhtml#p4'/>
                    <audio src='audio/ch2.mp3' clipBegin='0s'/>
                </par>
            </body>
        </smil>
        """
        durations = json.dumps({"OEBPS/audio/ch1.mp3": 60.0, "OEBPS/audio/ch2.mp3": 45.0}).encode("utf-8")
        mock_zf = MagicMock()
        mock_zf.read.side_effect = lambda p: durations if p == AUDIO_DURATIONS_ENTRY else smil
        self.extractor._get_text_content = lambda zf, d, src: f"text-{src.split('#')[-1]}"

        segments = self.extractor._process_smil_absolute(mock_zf, "OEBPS/ch1.smil")
        self.assertEqual(len(segments), 4)
        self.assertEqual((segments[0]["start"], segments[0]["end"]), (10.0, 25.0))
        self.assertEqual((segments[1]["start"], segments[1]["end"]), (25.0, 40.0))
        # Boundary before switching to ch2.mp3 uses ch1.mp3's recorded duration, not ch2's clipBegin
        self.assertEqual((segments[2]["start"], segments[2]["end"]), (40.0, 60.0))
        self.assertEqual((segments[3]["start"], segments[3]["end"]), (0.0, 45.0))

    def test_process_smil_with_offset_resolves_omitted_clip_end(self):
        smil = b"""<smil xmlns="http://www.w3.org/ns/SMIL"><body>
            <par><text src="ch1.xhtml#p1"/><audio src="audio/ch1.mp3" clipBegin="5s"/></par>
            <par><text src="ch1.xhtml#p2"/><audio src="audio/ch1.mp3" clipBegin="15s" clipEnd="20s"/></par>
        </body></smil>"""
        mock_zf = MagicMock()
        mock_zf.read.side_effect = lambda p: (_ for _ in ()).throw(KeyError(p)) if p == AUDIO_DURATIONS_ENTRY else smil
        self.extractor._get_text_content = lambda zf, d, src: f"text-{src.split('#')[-1]}"

        segments = self.extractor._process_smil_with_offset(mock_zf, "OEBPS/ch1.smil", offset=100.0)
        self.assertEqual([(s["start"], s["end"]) for s in segments], [(105.0, 115.0), (115.0, 120.0)])

    def test_detect_timestamp_mode_ignores_omitted_clip_end_zero(self):
        # Both files omit clipEnd on absolute timestamps; unfixed code adds 0.0 to both and misclassifies as relative
        smil1 = b"""<smil xmlns="http://www.w3.org/ns/SMIL"><body>
            <par><audio src="a.mp3" clipBegin="100s"/></par>
        </body></smil>"""
        smil2 = b"""<smil xmlns="http://www.w3.org/ns/SMIL"><body>
            <par><audio src="a.mp3" clipBegin="200s"/></par>
        </body></smil>"""
        mock_zf = MagicMock()
        mock_zf.read.side_effect = lambda p: smil1 if p == "s1.smil" else smil2

        mode = self.extractor._detect_timestamp_mode(mock_zf, ["s1.smil", "s2.smil"])
        self.assertEqual(mode, "absolute")

    def test_audio_file_offsets_accepts_omitted_clip_end_without_false_untimed_tail(self):
        smil1 = b"""<smil xmlns="http://www.w3.org/ns/SMIL"><body>
            <par><audio src="audio/part1.mp3" clipBegin="0s"/></par>
        </body></smil>"""
        smil2 = b"""<smil xmlns="http://www.w3.org/ns/SMIL"><body>
            <par><audio src="audio/part2.mp3" clipBegin="0s"/></par>
        </body></smil>"""
        durations = json.dumps({"audio/part1.mp3": 180.0, "audio/part2.mp3": 120.0}).encode("utf-8")
        mock_zf = MagicMock()
        mock_zf.namelist.return_value = ["s1.smil", "s2.smil", AUDIO_DURATIONS_ENTRY]
        mock_zf.read.side_effect = lambda p: {"s1.smil": smil1, "s2.smil": smil2, AUDIO_DURATIONS_ENTRY: durations}[p]

        offsets = self.extractor._audio_file_offsets(mock_zf, ["s1.smil", "s2.smil"], abs_chapters=None)
        self.assertEqual(offsets, {"audio/part1.mp3": 0.0, "audio/part2.mp3": 180.0})

    def test_own_strings_excludes_rtc_ruby_container(self):
        ruby = _DummyTag(
            "ruby",
            contents=[
                _DummyTag("rb", contents=[NavigableString("漢字")]),
                _DummyTag("rtc", contents=[NavigableString("かんじ")]),
                _DummyTag("rt", contents=[NavigableString("よみ")]),
                _DummyTag("rp", contents=[NavigableString("(")]),
            ],
        )
        root = _DummyTag("p", contents=[NavigableString("前"), ruby, NavigableString("後")])
        pieces = self.extractor._own_strings(root, set())
        self.assertEqual(pieces, ["前", "漢字", "後"])


    def test_strip_namespaces_is_linear_on_adversarial_inputs(self):
        import time
        for payload in ("<" * 20000, "<smil" + " " * 20000 + ">", "<smil a" + " " * 20000 + ">"):
            t0 = time.monotonic()
            self.extractor._strip_namespaces(payload)
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 0.5)

    def test_parse_optional_timestamp_rejects_fractional_hours_or_minutes(self):
        self.assertIsNone(self.extractor._parse_optional_timestamp("1.5:30"))
        self.assertIsNone(self.extractor._parse_optional_timestamp("0:1.5:30"))
        self.assertAlmostEqual(self.extractor._parse_optional_timestamp("0:01:23.4s"), 83.4, places=3)

    def test_non_trailing_omitted_clip_end_does_not_bypass_untimed_tail_check(self):
        smil_1 = '''<smil xmlns="http://www.w3.org/ns/SMIL"><body>
            <par><text src="ch1.xhtml#p1"/><audio src="audio/p1.mp3" clipBegin="0s"/></par>
            <par><text src="ch1.xhtml#p2"/><audio src="audio/p1.mp3" clipBegin="10s" clipEnd="30s"/></par>
        </body></smil>'''
        smil_2 = '''<smil xmlns="http://www.w3.org/ns/SMIL"><body>
            <par><text src="ch2.xhtml#p1"/><audio src="audio/p2.mp3" clipBegin="0s" clipEnd="300s"/></par>
        </body></smil>'''
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("OEBPS/ch1.smil", smil_1)
            zf.writestr("OEBPS/ch2.smil", smil_2)
        buf.seek(0)
        chapters = [
            {"start": 0.0, "end": 300.0},
            {"start": 300.0, "end": 600.0},
        ]
        with zipfile.ZipFile(buf, "r") as zf:
            offsets = self.extractor._audio_file_offsets(zf, ["OEBPS/ch1.smil", "OEBPS/ch2.smil"], chapters)
        # p1.mp3 ends explicitly at 30s inside a 300s chapter -> untimed tail guard must reject placement
        self.assertEqual(offsets, {})

    def test_one_file_per_chapter_resolves_trailing_omitted_clip_end_without_recorded_durations(self):
        opf = '''<?xml version="1.0" encoding="utf-8"?>
        <package xmlns="http://www.idpf.org/2007/opf" version="3.0">
          <manifest>
            <item id="ch1" href="ch1.xhtml" media-type="application/xhtml+xml" media-overlay="smil1"/>
            <item id="ch2" href="ch2.xhtml" media-type="application/xhtml+xml" media-overlay="smil2"/>
            <item id="smil1" href="ch1.smil" media-type="application/smil+xml"/>
            <item id="smil2" href="ch2.smil" media-type="application/smil+xml"/>
          </manifest>
          <spine><itemref idref="ch1"/><itemref idref="ch2"/></spine>
        </package>'''
        container = '''<?xml version="1.0"?>
        <container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
          <rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles>
        </container>'''
        smil_1 = '''<smil xmlns="http://www.w3.org/ns/SMIL"><body>
            <par><text src="ch1.xhtml#p1"/><audio src="audio/p1.mp3" clipBegin="0s"/></par>
        </body></smil>'''
        smil_2 = '''<smil xmlns="http://www.w3.org/ns/SMIL"><body>
            <par><text src="ch2.xhtml#p1"/><audio src="audio/p2.mp3" clipBegin="0s"/></par>
        </body></smil>'''
        xhtml_1 = '<html xmlns="http://www.w3.org/1999/xhtml"><body><p id="p1">Chapter one text</p></body></html>'
        xhtml_2 = '<html xmlns="http://www.w3.org/1999/xhtml"><body><p id="p1">Chapter two text</p></body></html>'
        with tempfile.NamedTemporaryFile(suffix=".epub", delete=False) as tf:
            epub_path = tf.name
        try:
            with zipfile.ZipFile(epub_path, "w") as zf:
                zf.writestr("META-INF/container.xml", container)
                zf.writestr("OEBPS/content.opf", opf)
                zf.writestr("OEBPS/ch1.smil", smil_1)
                zf.writestr("OEBPS/ch2.smil", smil_2)
                zf.writestr("OEBPS/ch1.xhtml", xhtml_1)
                zf.writestr("OEBPS/ch2.xhtml", xhtml_2)
            chapters = [
                {"start": 0.0, "end": 120.0},
                {"start": 120.0, "end": 300.0},
            ]
            segments = self.extractor.extract_transcript(epub_path, abs_chapters=chapters)
            self.assertEqual(len(segments), 2)
            self.assertEqual((segments[0]["start"], segments[0]["end"]), (0.0, 120.0))
            self.assertEqual((segments[1]["start"], segments[1]["end"]), (120.0, 300.0))
        finally:
            Path(epub_path).unlink(missing_ok=True)

if __name__ == "__main__":
    unittest.main()
