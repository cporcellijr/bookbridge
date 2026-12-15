import pytest
import os
import tempfile
import urllib.parse
import zipfile
from unittest.mock import patch

from src.services.alignment_service import AlignmentService
from src.utils.smil_extractor import SmilExtractor


def _build_epub(path: str, entries: dict[str, str], manifest_items: list[str], spine_refs: list[str]) -> str:
    container = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
        '<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles>'
        '</container>'
    )
    opf = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<package xmlns="http://www.idpf.org/2007/opf" version="3.0">'
        f'<manifest>{"".join(manifest_items)}</manifest>'
        f'<spine>{"".join(spine_refs)}</spine>'
        '</package>'
    )
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("META-INF/container.xml", container)
        zf.writestr("OEBPS/content.opf", opf)
        for name, content in entries.items():
            zf.writestr(name, content)
    return path


def test_percent_encoded_japanese_smil_href_in_opf():
    """Percent-encoded non-ASCII/space SMIL hrefs in OPF must resolve to decoded ZIP entries."""
    smil_name = "SMIL/第1章 冒頭.smil"
    encoded_href = urllib.parse.quote(smil_name, safe="/")
    html = '<html><body><p><span id="s1">吾輩は猫である。</span></p></body></html>'
    smil = (
        '<smil xmlns="http://www.w3.org/ns/SMIL" version="3.0"><body>'
        '<par><text src="../Text/ch1.xhtml#s1"/><audio src="../Audio/book.m4b" clipBegin="0s" clipEnd="5s"/></par>'
        '</body></smil>'
    )
    with tempfile.TemporaryDirectory() as tmp:
        epub = _build_epub(
            os.path.join(tmp, "jp_encoded.epub"),
            entries={f"OEBPS/{smil_name}": smil, "OEBPS/Text/ch1.xhtml": html},
            manifest_items=[
                '<item id="ch1" href="Text/ch1.xhtml" media-type="application/xhtml+xml" media-overlay="mo1"/>',
                f'<item id="mo1" href="{encoded_href}" media-type="application/smil+xml"/>',
            ],
            spine_refs=['<itemref idref="ch1"/>'],
        )
        extractor = SmilExtractor()
        assert extractor.has_media_overlays(epub) is True
        segs = extractor.extract_transcript(epub)
        assert len(segs) == 1
        assert segs[0]["text"] == "吾輩は猫である。"
        assert segs[0]["start"] == 0.0
        assert segs[0]["end"] == 5.0


def test_relative_chapters_never_rematch_previous_abs_chapter():
    """Multi-chapter audio-less SMIL with similar chapter lengths must advance monotonically across ABS chapters."""
    entries = {}
    manifest = []
    spine = []
    durations = [600.0, 599.0, 601.0, 598.0, 600.0]
    for i, dur in enumerate(durations, 1):
        entries[f"OEBPS/Text/ch{i}.xhtml"] = f'<html><body><span id="s1">第{i}章の本文です。</span></body></html>'
        entries[f"OEBPS/SMIL/ch{i}.smil"] = (
            '<smil xmlns="http://www.w3.org/ns/SMIL" version="3.0"><body>'
            f'<par><text src="../Text/ch{i}.xhtml#s1"/>'
            f'<audio src="../Audio/ch{i}.mp3" clipBegin="0s" clipEnd="{dur}s"/></par>'
            '</body></smil>'
        )
        manifest.append(
            f'<item id="t{i}" href="Text/ch{i}.xhtml" media-type="application/xhtml+xml" media-overlay="m{i}"/>'
        )
        manifest.append(
            f'<item id="m{i}" href="SMIL/ch{i}.smil" media-type="application/smil+xml"/>'
        )
        spine.append(f'<itemref idref="t{i}"/>')

    # 6 ABS chapters (15s intro + 5 matching ~600s chapters) so one-file-per-chapter is skipped
    abs_chapters = [
        {"start": 0.0, "end": 15.0},
        {"start": 15.0, "end": 615.0},
        {"start": 615.0, "end": 1214.0},
        {"start": 1214.0, "end": 1815.0},
        {"start": 1815.0, "end": 2413.0},
        {"start": 2413.0, "end": 3013.0},
    ]

    with tempfile.TemporaryDirectory() as tmp:
        epub = _build_epub(os.path.join(tmp, "multi_ch.epub"), entries, manifest, spine)
        segs = SmilExtractor().extract_transcript(epub, abs_chapters=abs_chapters)

    assert len(segs) == 5
    assert [s["start"] for s in segs] == [15.0, 615.0, 1214.0, 1815.0, 2413.0]
    assert segs[-1]["end"] == 3013.0


def test_single_m4b_absolute_smil_with_short_front_matter_is_detected_as_absolute():
    """Short front-matter SMILs starting <30s on a single M4B must not be misclassified as relative."""
    ranges = [
        ("cover", 0.0, 5.0, "表紙"),
        ("title", 5.0, 12.0, "扉"),
        ("ch1", 12.0, 1500.0, "第一章の本文"),
        ("ch2", 1500.0, 3600.0, "第二章の本文"),
    ]
    entries, manifest, spine = {}, [], []
    for name, start, end, text in ranges:
        entries[f"OEBPS/Text/{name}.xhtml"] = f'<html><body><span id="s1">{text}</span></body></html>'
        entries[f"OEBPS/SMIL/{name}.smil"] = (
            '<smil xmlns="http://www.w3.org/ns/SMIL" version="3.0"><body>'
            f'<par><text src="../Text/{name}.xhtml#s1"/>'
            f'<audio src="../Audio/book.m4b" clipBegin="{start}s" clipEnd="{end}s"/></par>'
            '</body></smil>'
        )
        manifest.append(
            f'<item id="t_{name}" href="Text/{name}.xhtml" media-type="application/xhtml+xml" media-overlay="m_{name}"/>'
        )
        manifest.append(
            f'<item id="m_{name}" href="SMIL/{name}.smil" media-type="application/smil+xml"/>'
        )
        spine.append(f'<itemref idref="t_{name}"/>')

    abs_chapters = [
        {"start": 0.0, "end": 1500.0},
        {"start": 1500.0, "end": 3600.0},
    ]

    with tempfile.TemporaryDirectory() as tmp:
        epub = _build_epub(os.path.join(tmp, "single_m4b.epub"), entries, manifest, spine)
        segs = SmilExtractor().extract_transcript(epub, abs_chapters=abs_chapters)

    assert [(s["start"], s["end"], s["text"]) for s in segs] == [
        (0.0, 5.0, "表紙"),
        (5.0, 12.0, "扉"),
        (12.0, 1500.0, "第一章の本文"),
        (1500.0, 3600.0, "第二章の本文"),
    ]


def test_auto_sequence_keeps_distinct_folders_with_same_audio_basename():
    """Parts in disc1/01.mp3 and disc2/01.mp3 must stack instead of colliding on basename."""
    specs = [
        ("ch1", "../Audio/disc1/01.mp3", 0.0, 600.0, "第一部前半"),
        ("ch2", "../Audio/disc1/01.mp3", 600.0, 1200.0, "第一部後半"),
        ("ch3", "../Audio/disc2/01.mp3", 0.0, 600.0, "第二部前半"),
        ("ch4", "../Audio/disc2/01.mp3", 600.0, 1200.0, "第二部後半"),
    ]
    entries, manifest, spine = {}, [], []
    for name, audio_src, start, end, text in specs:
        entries[f"OEBPS/Text/{name}.xhtml"] = f'<html><body><span id="s1">{text}</span></body></html>'
        entries[f"OEBPS/SMIL/{name}.smil"] = (
            '<smil xmlns="http://www.w3.org/ns/SMIL" version="3.0"><body>'
            f'<par><text src="../Text/{name}.xhtml#s1"/>'
            f'<audio src="{audio_src}" clipBegin="{start}s" clipEnd="{end}s"/></par>'
            '</body></smil>'
        )
        manifest.append(
            f'<item id="t_{name}" href="Text/{name}.xhtml" media-type="application/xhtml+xml" media-overlay="m_{name}"/>'
        )
        manifest.append(
            f'<item id="m_{name}" href="SMIL/{name}.smil" media-type="application/smil+xml"/>'
        )
        spine.append(f'<itemref idref="t_{name}"/>')

    with tempfile.TemporaryDirectory() as tmp:
        epub = _build_epub(os.path.join(tmp, "two_discs.epub"), entries, manifest, spine)
        segs = SmilExtractor().extract_transcript(epub)

    assert [(s["start"], s["end"]) for s in segs] == [
        (0.0, 600.0),
        (600.0, 1200.0),
        (1200.0, 1800.0),
        (1800.0, 2400.0),
    ]


def test_relative_sequential_fallback_preserves_leading_silence_and_front_matter():
    """Sequential fallback with 1-chapter M4B must preserve start_raw leading silence and narrated front matter."""
    specs = [
        ("preface", 5.0, 105.0, "まえがき"),
        ("ch1", 5.0, 605.0, "第一章"),
        ("ch2", 5.0, 605.0, "第二章"),
    ]
    entries, manifest, spine = {}, [], []
    for name, start, end, text in specs:
        entries[f"OEBPS/Text/{name}.xhtml"] = f'<html><body><span id="s1">{text}</span></body></html>'
        entries[f"OEBPS/SMIL/{name}.smil"] = (
            '<smil xmlns="http://www.w3.org/ns/SMIL" version="3.0"><body>'
            f'<par><text src="../Text/{name}.xhtml#s1"/>'
            f'<audio src="../Audio/{name}.mp3" clipBegin="{start}s" clipEnd="{end}s"/></par>'
            '</body></smil>'
        )
        manifest.append(
            f'<item id="t_{name}" href="Text/{name}.xhtml" media-type="application/xhtml+xml" media-overlay="m_{name}"/>'
        )
        manifest.append(
            f'<item id="m_{name}" href="SMIL/{name}.smil" media-type="application/smil+xml"/>'
        )
        spine.append(f'<itemref idref="t_{name}"/>')

    abs_chapters = [{"start": 0.0, "end": 1315.0}]
    with tempfile.TemporaryDirectory() as tmp:
        epub = _build_epub(os.path.join(tmp, "leading_silence.epub"), entries, manifest, spine)
        segs = SmilExtractor().extract_transcript(epub, abs_chapters=abs_chapters)

    assert [(s["start"], s["end"], s["text"]) for s in segs] == [
        (5.0, 105.0, "まえがき"),
        (110.0, 710.0, "第一章"),
        (715.0, 1315.0, "第二章"),
    ]


def test_ctc_supports_text_gates_non_english_on_quartznet():
    """QuartzNet must reject Japanese text before downloading audio, while mms_fa allows it."""
    jp_text = "吾輩は猫である。名前はまだ無い。どこで生れたかとんと見当がつかぬ。" * 50
    en_text = "The quick brown fox jumps over the lazy dog and he was in the house for a while. " * 50

    with patch.dict(os.environ, {"CTC_MODEL": "quartznet"}):
        assert AlignmentService.ctc_supports_text(jp_text) is False
        assert AlignmentService.ctc_supports_text(en_text) is True

    with patch.dict(os.environ, {"CTC_MODEL": "mms_fa"}):
        assert AlignmentService.ctc_supports_text(jp_text) is True
        assert AlignmentService.ctc_supports_text(en_text) is True


def test_empty_front_matter_smil_does_not_consume_short_abs_chapter(tmp_path):
    """An empty/text-only cover SMIL (end_raw == 0) must not match a <15s ABS intro chapter."""
    epub_path = tmp_path / "empty_cover.epub"
    cover_xhtml = "<html><body><p id='c1'>表紙</p></body></html>"
    ch1_xhtml = "<html><body><p id='p1'>第一章の本文です。</p></body></html>"
    cover_smil = """<?xml version="1.0" encoding="utf-8"?>
<smil xmlns="http://www.w3.org/ns/SMIL"><body>
  <par id="par0"><text src="cover.xhtml#c1"/></par>
</body></smil>"""
    ch1_smil = """<?xml version="1.0" encoding="utf-8"?>
<smil xmlns="http://www.w3.org/ns/SMIL"><body>
  <par id="par1"><text src="ch1.xhtml#p1"/><audio src="ch1.mp3" clipBegin="0s" clipEnd="10s"/></par>
</body></smil>"""
    with zipfile.ZipFile(epub_path, "w") as zf:
        zf.writestr("OEBPS/cover.xhtml", cover_xhtml)
        zf.writestr("OEBPS/ch1.xhtml", ch1_xhtml)
        zf.writestr("OEBPS/cover.smil", cover_smil)
        zf.writestr("OEBPS/ch1.smil", ch1_smil)

    abs_chapters = [
        {"title": "Intro", "start": 0.0, "end": 10.0},
        {"title": "Ch1", "start": 10.0, "end": 20.0},
    ]
    extractor = SmilExtractor()
    with zipfile.ZipFile(epub_path, "r") as zf:
        segs = extractor._process_relative_with_chapters(
            zf, ["OEBPS/cover.smil", "OEBPS/ch1.smil"], abs_chapters
        )
    assert len(segs) == 1
    assert segs[0]["start"] == pytest.approx(0.0)
    assert segs[0]["end"] == pytest.approx(10.0)


def test_multipart_m4b_with_12_smils_in_part1_not_misclassified_as_absolute(tmp_path):
    """Multi-part M4B where part1 has >=10 SMILs and part2 resets to 0s must NOT be 'absolute'."""
    epub_path = tmp_path / "multipart.epub"
    smil_names = []
    with zipfile.ZipFile(epub_path, "w") as zf:
        for i in range(12):
            name = f"OEBPS/ch{i:02d}.smil"
            smil_names.append(name)
            start = i * 10
            end = start + 10
            zf.writestr(
                name,
                f'<?xml version="1.0"?><smil xmlns="http://www.w3.org/ns/SMIL"><body>'
                f'<par><text src="ch.xhtml#p{i}"/><audio src="part1.m4b" clipBegin="{start}s" clipEnd="{end}s"/></par>'
                f'</body></smil>',
            )
        # part2 resets to 0s
        name2 = "OEBPS/ch12.smil"
        smil_names.append(name2)
        zf.writestr(
            name2,
            '<?xml version="1.0"?><smil xmlns="http://www.w3.org/ns/SMIL"><body>'
            '<par><text src="ch.xhtml#p12"/><audio src="part2.m4b" clipBegin="0s" clipEnd="60s"/></par>'
            '</body></smil>',
        )
    extractor = SmilExtractor()
    with zipfile.ZipFile(epub_path, "r") as zf:
        mode = extractor._detect_timestamp_mode(zf, smil_names)
    assert mode == "auto"


def test_zero_duration_nonzero_timestamp_smil_does_not_consume_short_abs_chapter(tmp_path):
    """A degenerate SMIL with clipBegin==clipEnd>0 (duration 0) must not consume a <15s ABS chapter."""
    epub_path = tmp_path / "zero_dur.epub"
    with zipfile.ZipFile(epub_path, "w") as zf:
        zf.writestr("OEBPS/cover.xhtml", "<html><body><p id='c1'>表紙</p></body></html>")
        zf.writestr("OEBPS/ch1.xhtml", "<html><body><p id='p1'>本文</p></body></html>")
        zf.writestr(
            "OEBPS/cover.smil",
            '<?xml version="1.0"?><smil xmlns="http://www.w3.org/ns/SMIL"><body>'
            '<par><text src="cover.xhtml#c1"/><audio src="a.mp3" clipBegin="2s" clipEnd="2s"/></par>'
            '</body></smil>',
        )
        zf.writestr(
            "OEBPS/ch1.smil",
            '<?xml version="1.0"?><smil xmlns="http://www.w3.org/ns/SMIL"><body>'
            '<par><text src="ch1.xhtml#p1"/><audio src="b.mp3" clipBegin="0s" clipEnd="10s"/></par>'
            '</body></smil>',
        )
    abs_chapters = [
        {"title": "Intro", "start": 0.0, "end": 10.0},
        {"title": "Ch1", "start": 10.0, "end": 20.0},
    ]
    extractor = SmilExtractor()
    with zipfile.ZipFile(epub_path, "r") as zf:
        segs = extractor._process_relative_with_chapters(
            zf, ["OEBPS/cover.smil", "OEBPS/ch1.smil"], abs_chapters
        )
    assert len(segs) == 1
    assert segs[0]["start"] == pytest.approx(0.0)


def test_detect_timestamp_mode_single_m4b_with_front_matter_and_overlap(tmp_path):
    """Single-file M4B with short front-matter SMILs and >1s chapter overlap must stay absolute."""
    epub_path = tmp_path / "single_overlap.epub"
    smils = [
        ("OEBPS/cover.smil", "book.m4b", "0s", "5s"),
        ("OEBPS/title.smil", "book.m4b", "5s", "12s"),
        ("OEBPS/ch1.smil", "book.m4b", "12s", "1501.5s"),
        ("OEBPS/ch2.smil", "book.m4b", "1500s", "3600s"),
    ]
    with zipfile.ZipFile(epub_path, "w") as zf:
        for path, audio, b, e in smils:
            zf.writestr(
                path,
                f'<?xml version="1.0"?><smil xmlns="http://www.w3.org/ns/SMIL"><body>'
                f'<par><text src="t.xhtml#p1"/><audio src="{audio}" clipBegin="{b}" clipEnd="{e}"/></par>'
                f'</body></smil>',
            )
    extractor = SmilExtractor()
    with zipfile.ZipFile(epub_path, "r") as zf:
        assert extractor._detect_timestamp_mode(zf, [s[0] for s in smils]) == "absolute"


def test_detect_timestamp_mode_multipart_m4b_with_front_matter_uses_auto(tmp_path):
    """Multi-part M4B with within-part absolute front-matter SMILs must choose 'auto', not 'relative'."""
    epub_path = tmp_path / "multi_fm.epub"
    smils = [
        ("OEBPS/cover.smil", "part1.m4b", "0s", "5s"),
        ("OEBPS/title.smil", "part1.m4b", "5s", "12s"),
        ("OEBPS/ch1.smil", "part1.m4b", "12s", "600s"),
        ("OEBPS/ch2.smil", "part2.m4b", "0s", "600s"),
    ]
    with zipfile.ZipFile(epub_path, "w") as zf:
        for path, audio, b, e in smils:
            zf.writestr(
                path,
                f'<?xml version="1.0"?><smil xmlns="http://www.w3.org/ns/SMIL"><body>'
                f'<par><text src="t.xhtml#p1"/><audio src="{audio}" clipBegin="{b}" clipEnd="{e}"/></par>'
                f'</body></smil>',
            )
    extractor = SmilExtractor()
    with zipfile.ZipFile(epub_path, "r") as zf:
        assert extractor._detect_timestamp_mode(zf, [s[0] for s in smils]) == "auto"


def test_detect_timestamp_mode_multipart_part2_starting_after_30s_not_absolute(tmp_path):
    """Multi-part M4B where Part 2 starts after >=30s intro must not be classified as 'absolute'."""
    epub_path = tmp_path / "multi_part2_intro.epub"
    smils = [(f"OEBPS/ch{i}.smil", "part1.m4b", f"{i * 100}s", f"{(i + 1) * 100}s") for i in range(10)]
    smils.append(("OEBPS/part2.smil", "part2.m4b", "35s", "105s"))
    with zipfile.ZipFile(epub_path, "w") as zf:
        for path, audio, b, e in smils:
            zf.writestr(
                path,
                f'<?xml version="1.0"?><smil xmlns="http://www.w3.org/ns/SMIL"><body>'
                f'<par><text src="t.xhtml#p1"/><audio src="{audio}" clipBegin="{b}" clipEnd="{e}"/></par>'
                f'</body></smil>',
            )
    extractor = SmilExtractor()
    with zipfile.ZipFile(epub_path, "r") as zf:
        assert extractor._detect_timestamp_mode(zf, [s[0] for s in smils]) == "auto"


def test_ctc_supports_text_rejects_japanese_with_english_quotes_on_quartznet(monkeypatch):
    """A 95%-Japanese book containing occasional English quotes must still be rejected on QuartzNet."""
    ja_para = "これは日本語の小説の本文です。吾輩は猫である。名前はまだ無い。どこで生れたかとんと見当がつかぬ。"
    mixed = (ja_para * 20 + " To be or not to be, that is the question for you and me in this world. ") * 5
    monkeypatch.setenv("CTC_MODEL", "quartznet")
    assert AlignmentService.ctc_supports_text(mixed) is False
    monkeypatch.setenv("CTC_MODEL", "mms_fa")
    assert AlignmentService.ctc_supports_text(mixed) is True


def test_sync_manager_skips_ctc_audio_download_for_japanese_book_on_quartznet(monkeypatch, tmp_path):
    """SyncManager._run_background_job skips CTC local-audio fetch and CTC alignment for Japanese on QuartzNet."""
    from unittest.mock import MagicMock
    from src.db.models import Book
    from src.sync_manager import SyncManager

    monkeypatch.setenv("CTC_ENABLED", "true")
    monkeypatch.setenv("CTC_MODEL", "quartznet")
    monkeypatch.setenv("SMIL_SKIP_CTC", "true")

    epub_file = tmp_path / "ja.epub"
    epub_file.write_bytes(b"PK\x05\x06" + b"\x00" * 18)

    ja_text = "これは日本語の小説の本文です。吾輩は猫である。名前はまだ無い。" * 40
    db = MagicMock()
    db.get_books_by_status.return_value = []
    db.update_latest_job.return_value = None
    db.get_latest_job.return_value = MagicMock(retry_count=0, progress=0.0)

    abs_client = MagicMock()
    abs_client.get_item_details.return_value = {
        "media": {"chapters": [{"start": 0.0, "end": 1200.0}], "duration": 1200.0}
    }

    transcriber = MagicMock()
    transcriber.transcribe_from_smil.return_value = [
        {"start": 0.0, "end": 10.0, "text": "これは日本語の小説の本文です。"}
    ]
    transcriber.process_audio.side_effect = AssertionError("Whisper fallback must not run when SMIL succeeds")

    ebook_parser = MagicMock()
    ebook_parser.resolve_book_path.return_value = epub_file
    ebook_parser.extract_text_and_map.return_value = (ja_text, [])

    alignment_service = MagicMock()
    alignment_service.ctc_supports_text.side_effect = AlignmentService.ctc_supports_text
    alignment_service.align_and_store.return_value = True
    alignment_service.align_forced_and_store.side_effect = AssertionError("align_forced_and_store must not run")

    manager = SyncManager(
        abs_client=abs_client,
        booklore_client=None,
        transcriber=transcriber,
        ebook_parser=ebook_parser,
        database_service=db,
        sync_clients={},
        alignment_service=alignment_service,
        data_dir=tmp_path,
        books_dir=tmp_path,
    )
    manager._resolve_book_ebook_path = MagicMock(return_value=(epub_file, None))
    manager._ctc_local_audio_paths = MagicMock(side_effect=AssertionError("CTC audio fetch must not run"))
    manager._try_ctc_alignment = MagicMock(side_effect=AssertionError("CTC alignment must not run"))

    book = Book(
        abs_id="ja-book-1",
        abs_title="日本語の本",
        ebook_filename="ja.epub",
        status="pending",
        duration=1200.0,
    )

    manager._run_background_job(book)

    manager._ctc_local_audio_paths.assert_not_called()
    manager._try_ctc_alignment.assert_not_called()
    transcriber.transcribe_from_smil.assert_called_once()
    alignment_service.align_and_store.assert_called_once()


def test_two_overlapping_relative_smils_not_marked_absolute(tmp_path):
    """Two overlapping relative SMILs (e.g. 0.0-600s and 0.5-600s) must not be misclassified as absolute."""
    smil1 = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<smil xmlns="http://www.w3.org/ns/SMIL" version="3.0"><body><seq>'
        '<par><text src="ch1.xhtml#p1"/><audio src="book.m4b" clipBegin="0s" clipEnd="600s"/></par>'
        '</seq></body></smil>'
    )
    smil2 = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<smil xmlns="http://www.w3.org/ns/SMIL" version="3.0"><body><seq>'
        '<par><text src="ch2.xhtml#p1"/><audio src="book.m4b" clipBegin="0.5s" clipEnd="600s"/></par>'
        '</seq></body></smil>'
    )
    epub_path = _build_epub(
        str(tmp_path / "two_rel.epub"),
        {
            "OEBPS/ch1.smil": smil1,
            "OEBPS/ch2.smil": smil2,
            "OEBPS/ch1.xhtml": "<html><body><p id='p1'>one</p></body></html>",
            "OEBPS/ch2.xhtml": "<html><body><p id='p1'>two</p></body></html>",
        },
        [
            '<item id="c1" href="ch1.xhtml" media-type="application/xhtml+xml" media-overlay="s1"/>',
            '<item id="c2" href="ch2.xhtml" media-type="application/xhtml+xml" media-overlay="s2"/>',
            '<item id="s1" href="ch1.smil" media-type="application/smil+xml"/>',
            '<item id="s2" href="ch2.smil" media-type="application/smil+xml"/>',
        ],
        ['<itemref idref="c1"/>', '<itemref idref="c2"/>'],
    )
    extractor = SmilExtractor()
    with zipfile.ZipFile(epub_path, "r") as zf:
        mode = extractor._detect_timestamp_mode(zf, ["OEBPS/ch1.smil", "OEBPS/ch2.smil"])
    assert mode == "relative"
