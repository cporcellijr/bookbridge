import json
import unicodedata
import zipfile
from pathlib import Path
from urllib.parse import quote

from src.utils.smil_extractor import AUDIO_DURATIONS_ENTRY, SmilExtractor


def _build_epub(tmp_path: Path, name: str, chapters, extra_files=None) -> Path:
    """Build a minimal EPUB3 with SMIL overlays.

    ``chapters`` is a list of ``(id_base, xhtml_body, smil_pars)`` where
    ``smil_pars`` is a list of ``(text_id, audio_src, clip_begin, clip_end)``.
    ``text_id`` or ``clip_end`` may be ``None`` to omit the corresponding element/attribute.
    """
    epub_path = tmp_path / name
    manifest_items = []
    spine_items = []

    with zipfile.ZipFile(epub_path, "w") as zf:
        zf.writestr(
            "META-INF/container.xml",
            '<?xml version="1.0"?>'
            '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
            '<rootfiles><rootfile full-path="OEBPS/content.opf" '
            'media-type="application/oebps-package+xml"/></rootfiles></container>',
        )
        for ch_id, xhtml_body, smil_pars in chapters:
            xhtml_href = f"text/{ch_id}.xhtml"
            smil_href = f"smil/{ch_id}.smil"
            manifest_items.append(
                f'<item id="{ch_id}" href="{xhtml_href}" '
                f'media-type="application/xhtml+xml" media-overlay="{ch_id}_smil"/>'
            )
            manifest_items.append(
                f'<item id="{ch_id}_smil" href="{smil_href}" media-type="application/smil+xml"/>'
            )
            spine_items.append(f'<itemref idref="{ch_id}"/>')

            zf.writestr(
                f"OEBPS/{xhtml_href}",
                f'<html xmlns="http://www.w3.org/1999/xhtml"><body>{xhtml_body}</body></html>',
            )
            par_chunks = []
            for tid, asrc, cb, ce in smil_pars:
                text_tag = f'<text src="../{xhtml_href}#{tid}"/>' if tid is not None else ""
                audio_attrs = []
                if asrc is not None:
                    audio_attrs.append(f'src="{asrc}"')
                if cb is not None:
                    audio_attrs.append(f'clipBegin="{cb}"')
                if ce is not None:
                    audio_attrs.append(f'clipEnd="{ce}"')
                audio_tag = f'<audio {" ".join(audio_attrs)}/>' if audio_attrs else ""
                par_chunks.append(f"<par>{text_tag}{audio_tag}</par>")
            zf.writestr(
                f"OEBPS/{smil_href}",
                '<smil xmlns="http://www.w3.org/ns/SMIL" version="3.0">'
                f'<body><seq>{"".join(par_chunks)}</seq></body></smil>',
            )

        opf = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<package xmlns="http://www.idpf.org/2007/opf" version="3.0">'
            f'<manifest>{"".join(manifest_items)}</manifest>'
            f'<spine>{"".join(spine_items)}</spine>'
            "</package>"
        )
        zf.writestr("OEBPS/content.opf", opf)

        for entry_name, content in (extra_files or {}).items():
            zf.writestr(entry_name, content)

    return epub_path


def test_audio_file_offsets_preserves_smil_spine_order_for_non_sequential_names(tmp_path):
    # Alphabetical/natural sort would put epilogue.mp3 before prologue.mp3!
    chapters = [
        (
            "ch_prologue",
            '<p><span id="s1">Prologue line</span></p>',
            [("s1", "../audio/prologue.mp3", "0s", "95s")],
        ),
        (
            "ch_main",
            '<p><span id="s2">Main chapter line</span></p>',
            [("s2", "../audio/main_story.mp3", "0s", "195s")],
        ),
        (
            "ch_epilogue",
            '<p><span id="s3">Epilogue line</span></p>',
            [("s3", "../audio/epilogue.mp3", "0s", "45s")],
        ),
    ]
    epub_path = _build_epub(tmp_path, "nonseq.epub", chapters)
    abs_chapters = [
        {"start": 0.0, "end": 100.0},
        {"start": 100.0, "end": 300.0},
        {"start": 300.0, "end": 350.0},
    ]

    extractor = SmilExtractor()
    transcript = extractor.extract_transcript(str(epub_path), abs_chapters=abs_chapters)

    assert [(s["text"], s["start"], s["end"]) for s in transcript] == [
        ("Prologue line", 0.0, 95.0),
        ("Main chapter line", 100.0, 295.0),
        ("Epilogue line", 300.0, 345.0),
    ]


def test_audio_file_offsets_interleaves_unreferenced_when_naturally_ordered(tmp_path):
    chapters = [
        ("ch1", '<p><span id="s1">Part one</span></p>', [("s1", "../audio/01.mp3", "0s", "95s")]),
        ("ch3", '<p><span id="s3">Part three</span></p>', [("s3", "../audio/03.mp3", "0s", "95s")]),
    ]
    durations = {
        "OEBPS/audio/01.mp3": 100.0,
        "OEBPS/audio/02.mp3": 50.0,
        "OEBPS/audio/03.mp3": 100.0,
    }
    epub_path = _build_epub(
        tmp_path,
        "interleave.epub",
        chapters,
        extra_files={
            "OEBPS/audio/01.mp3": b"",
            "OEBPS/audio/02.mp3": b"",
            "OEBPS/audio/03.mp3": b"",
            AUDIO_DURATIONS_ENTRY: json.dumps(durations),
        },
    )

    extractor = SmilExtractor()
    transcript = extractor.extract_transcript(str(epub_path))
    assert [(s["text"], s["start"], s["end"]) for s in transcript] == [
        ("Part one", 0.0, 95.0),
        ("Part three", 150.0, 245.0),
    ]


def test_audio_file_offsets_audioless_epub_includes_unreferenced_recorded_tracks(tmp_path):
    # Audio-less EPUB (no audio files inside zip) with an unreferenced track in AUDIO_DURATIONS_ENTRY.
    chapters = [
        ("ch1", '<p><span id="s1">Part one</span></p>', [("s1", "../audio/01.mp3", "0s", "95s")]),
        ("ch3", '<p><span id="s3">Part three</span></p>', [("s3", "../audio/03.mp3", "0s", "95s")]),
    ]
    durations = {
        "OEBPS/audio/01.mp3": 100.0,
        "OEBPS/audio/02.mp3": 50.0,
        "OEBPS/audio/03.mp3": 100.0,
    }
    epub_path = _build_epub(
        tmp_path,
        "audioless_interleave.epub",
        chapters,
        extra_files={AUDIO_DURATIONS_ENTRY: json.dumps(durations)},
    )

    extractor = SmilExtractor()
    transcript = extractor.extract_transcript(str(epub_path))
    assert [(s["text"], s["start"], s["end"]) for s in transcript] == [
        ("Part one", 0.0, 95.0),
        ("Part three", 150.0, 245.0),
    ]


def test_audio_file_offsets_non_natural_order_appends_unreferenced_tracks(tmp_path):
    # prologue -> epilogue is NOT naturally sorted, so unreferenced bonus.mp3 must be appended.
    chapters = [
        ("ch_pro", '<p><span id="s1">Prologue</span></p>', [("s1", "../audio/prologue.mp3", "0s", "40s")]),
        ("ch_epi", '<p><span id="s2">Epilogue</span></p>', [("s2", "../audio/epilogue.mp3", "0s", "30s")]),
    ]
    durations = {
        "OEBPS/audio/prologue.mp3": 50.0,
        "OEBPS/audio/bonus.mp3": 25.0,
        "OEBPS/audio/epilogue.mp3": 40.0,
    }
    epub_path = _build_epub(
        tmp_path,
        "non_natural_extra.epub",
        chapters,
        extra_files={AUDIO_DURATIONS_ENTRY: json.dumps(durations)},
    )

    extractor = SmilExtractor()
    transcript = extractor.extract_transcript(str(epub_path))
    # Epilogue starts right after prologue (50s), not shifted by bonus.mp3.
    assert [(s["text"], s["start"], s["end"]) for s in transcript] == [
        ("Prologue", 0.0, 40.0),
        ("Epilogue", 50.0, 80.0),
    ]


def test_single_smil_with_multiple_audio_srcs_switches_per_clip(tmp_path):
    # A single SMIL file spans part1.mp3 and part2.mp3 with relative clip times.
    chapters = [
        (
            "ch1",
            (
                '<p><span id="s1">First part start</span>'
                '<span id="s2">First part end</span>'
                '<span id="s3">Second part start</span>'
                '<span id="s4">Second part end</span></p>'
            ),
            [
                ("s1", "../audio/part1.mp3", "0s", "60s"),
                ("s2", "../audio/part1.mp3", "60s", "120s"),
                ("s3", "../audio/part2.mp3", "0s", "45s"),
                ("s4", "../audio/part2.mp3", "45s", "90s"),
            ],
        )
    ]
    epub_path = _build_epub(tmp_path, "multi_src_single_smil.epub", chapters)

    extractor = SmilExtractor()
    transcript = extractor.extract_transcript(str(epub_path))

    assert [(s["text"], s["start"], s["end"]) for s in transcript] == [
        ("First part start", 0.0, 60.0),
        ("First part end", 60.0, 120.0),
        ("Second part start", 120.0, 165.0),
        ("Second part end", 165.0, 210.0),
    ]


def test_multi_src_single_smil_with_book_wide_absolute_timestamps_stays_absolute(tmp_path):
    # Multiple <audio src> in one SMIL whose timestamps continue monotonically (no reset)
    # must stay in absolute mode and not have part1's end double-added to part2.
    chapters = [
        (
            "ch1",
            '<p><span id="s1">Part one</span><span id="s2">Part two</span></p>',
            [
                ("s1", "../audio/part1.mp3", "0s", "100s"),
                ("s2", "../audio/part2.mp3", "105s", "200s"),
            ],
        )
    ]
    epub_path = _build_epub(tmp_path, "multi_src_abs.epub", chapters)

    extractor = SmilExtractor()
    transcript = extractor.extract_transcript(str(epub_path))
    assert [(s["text"], s["start"], s["end"]) for s in transcript] == [
        ("Part one", 0.0, 100.0),
        ("Part two", 105.0, 200.0),
    ]


def test_auto_sequence_absorbs_trailing_silence_drift_via_abs_chapters(tmp_path):
    # Two SMILs share part1.mp3 (forcing auto mode), then part2.mp3 and part3.mp3
    # each have 5s of trailing silence after their last spoken clip.
    chapters = [
        ("ch1", '<p><span id="s1">Ch1</span></p>', [("s1", "../audio/part1.mp3", "0s", "45s")]),
        ("ch2", '<p><span id="s2">Ch2</span></p>', [("s2", "../audio/part1.mp3", "50s", "95s")]),
        ("ch3", '<p><span id="s3">Ch3</span></p>', [("s3", "../audio/part2.mp3", "0s", "95s")]),
        ("ch4", '<p><span id="s4">Ch4</span></p>', [("s4", "../audio/part3.mp3", "0s", "95s")]),
    ]
    epub_path = _build_epub(tmp_path, "auto_drift.epub", chapters)
    abs_chapters = [
        {"start": 0.0, "end": 50.0},
        {"start": 50.0, "end": 100.0},
        {"start": 100.0, "end": 200.0},
        {"start": 200.0, "end": 300.0},
    ]

    extractor = SmilExtractor()
    transcript = extractor.extract_transcript(str(epub_path), abs_chapters=abs_chapters)

    assert [(s["text"], s["start"], s["end"]) for s in transcript] == [
        ("Ch1", 0.0, 45.0),
        ("Ch2", 50.0, 95.0),
        ("Ch3", 100.0, 195.0),
        ("Ch4", 200.0, 295.0),
    ]


def test_auto_sequence_absorbs_32s_storyalign_tail_without_jumping_short_chapter(tmp_path):
    # part1 ends at 268s with a 32s untimed tail before the 300s chapter boundary (must snap).
    # part2 ends at 315s with a short 20s chapter boundary at 320s (max snap is 10s, so 5s snaps),
    # whereas a 15s short chapter boundary at 335s when part3 ends at 325s has max snap 7.5s
    # so 10s away must NOT jump across the short chapter.
    chapters = [
        (
            "ch1",
            '<p><span id="s1">Long ch</span><span id="s2">Short ch</span><span id="s3">Next</span></p>',
            [
                ("s1", "../audio/part1.mp3", "0s", "268s"),
                ("s2", "../audio/part2.mp3", "0s", "5s"),
                ("s3", "../audio/part3.mp3", "0s", "40s"),
            ],
        )
    ]
    epub_path = _build_epub(tmp_path, "tail_and_short_ch.epub", chapters)
    abs_chapters = [
        {"start": 0.0, "end": 300.0},
        {"start": 300.0, "end": 320.0},  # 20s chapter -> max snap = 10s
        {"start": 320.0, "end": 400.0},
        {"start": 400.0, "end": 500.0},
    ]

    extractor = SmilExtractor()
    transcript = extractor.extract_transcript(str(epub_path), abs_chapters=abs_chapters)
    # part1: 268 -> snaps 32s to 300.0 (300 - 0 = 300, half=150, cap=60 -> 32 <= 60).
    # part2: 300 + 5 = 305; boundary 320 is 15s away, > min(60, 20*0.5=10) -> must NOT snap!
    assert [(s["text"], s["start"], s["end"]) for s in transcript] == [
        ("Long ch", 0.0, 268.0),
        ("Short ch", 300.0, 305.0),
        ("Next", 305.0, 345.0),
    ]


def test_auto_sequence_partial_recorded_durations_validates_bounds(tmp_path):
    # part1 has valid recorded duration (105s for 100s speech -> used).
    # part2 has too-short recorded duration (80s for 100s speech -> rejected, keeps 100s).
    # part3 has inflated recorded duration (300s for 100s speech -> rejected, keeps 100s).
    chapters = [
        (
            "ch1",
            (
                '<p><span id="s1">P1</span><span id="s2">P2</span>'
                '<span id="s3">P3</span><span id="s4">P4</span></p>'
            ),
            [
                ("s1", "../audio/part1.mp3", "0s", "100s"),
                ("s2", "../audio/part2.mp3", "0s", "100s"),
                ("s3", "../audio/part3.mp3", "0s", "100s"),
                ("s4", "../audio/part4.mp3", "0s", "50s"),
            ],
        )
    ]
    durations = {
        "OEBPS/audio/part1.mp3": 105.0,
        "OEBPS/audio/part2.mp3": 80.0,
        "OEBPS/audio/part3.mp3": 300.0,
    }
    epub_path = _build_epub(
        tmp_path,
        "partial_durations.epub",
        chapters,
        extra_files={AUDIO_DURATIONS_ENTRY: json.dumps(durations)},
    )

    extractor = SmilExtractor()
    transcript = extractor.extract_transcript(str(epub_path))
    assert [(s["text"], s["start"], s["end"]) for s in transcript] == [
        ("P1", 0.0, 100.0),
        ("P2", 105.0, 205.0),
        ("P3", 205.0, 305.0),
        ("P4", 305.0, 355.0),
    ]


def test_auto_sequence_interleaved_audio_src_preserves_offset_and_high_water(tmp_path):
    chapters = [
        (
            "ch1",
            (
                '<p><span id="s1">P1</span>'
                '<span id="s2">P2</span>'
                '<span id="s3">P1 note</span>'
                '<span id="s4">P3</span></p>'
            ),
            [
                ("s1", "../audio/part1.mp3", "0s", "100s"),
                ("s2", "../audio/part2.mp3", "0s", "80s"),
                ("s3", "../audio/part1.mp3", "50s", "60s"),
                ("s4", "../audio/part3.mp3", "0s", "40s"),
            ],
        )
    ]
    epub_path = _build_epub(tmp_path, "interleaved_src.epub", chapters)

    extractor = SmilExtractor()
    transcript = extractor.extract_transcript(str(epub_path))

    assert [(s["text"], s["start"], s["end"]) for s in transcript] == [
        ("P1", 0.0, 100.0),
        ("P1 note", 50.0, 60.0),
        ("P2", 100.0, 180.0),
        ("P3", 180.0, 220.0),
    ]


def test_auto_sequence_does_not_snap_across_distant_chapter_boundary(tmp_path):
    chapters = [
        (
            "ch1",
            '<p><span id="s1">P1</span><span id="s2">P2</span></p>',
            [
                ("s1", "../audio/part1.mp3", "0s", "100s"),
                ("s2", "../audio/part2.mp3", "0s", "100s"),
            ],
        )
    ]
    epub_path = _build_epub(tmp_path, "no_oversnap.epub", chapters)
    abs_chapters = [{"start": 0.0, "end": 250.0}]

    extractor = SmilExtractor()
    transcript = extractor.extract_transcript(str(epub_path), abs_chapters=abs_chapters)
    assert [(s["text"], s["start"], s["end"]) for s in transcript] == [
        ("P1", 0.0, 100.0),
        ("P2", 100.0, 200.0),
    ]


def test_auto_sequence_applies_audio_offset(tmp_path):
    chapters = [
        (
            "ch1",
            '<p><span id="s1">P1</span><span id="s2">P2</span></p>',
            [
                ("s1", "../audio/part1.mp3", "0s", "50s"),
                ("s2", "../audio/part2.mp3", "0s", "40s"),
            ],
        )
    ]
    epub_path = _build_epub(tmp_path, "auto_offset.epub", chapters)

    extractor = SmilExtractor()
    transcript = extractor.extract_transcript(str(epub_path), audio_offset=12.5)
    assert [(s["text"], s["start"], s["end"]) for s in transcript] == [
        ("P1", 12.5, 62.5),
        ("P2", 62.5, 102.5),
    ]


def test_percent_encoded_and_nfd_nfc_japanese_audio_filenames_normalize(tmp_path):
    # "が" in NFD vs NFC and percent-encoded in SMIL src.
    nfc_name = unicodedata.normalize("NFC", "第1章_がくせい.mp3")
    nfd_name = unicodedata.normalize("NFD", "第1章_がくせい.mp3")
    encoded_nfd = quote(nfd_name)

    chapters = [
        (
            "ch1",
            '<p><span id="s1">日本語テスト</span><span id="s2">次</span></p>',
            [
                ("s1", f"../audio/{encoded_nfd}", "0s", "95s"),
                ("s2", "../audio/part2.mp3", "0s", "40s"),
            ],
        )
    ]
    durations = {
        f"OEBPS/audio/{nfc_name}": 100.0,
        "OEBPS/audio/part2.mp3": 45.0,
    }
    epub_path = _build_epub(
        tmp_path,
        "jp_unicode.epub",
        chapters,
        extra_files={AUDIO_DURATIONS_ENTRY: json.dumps(durations)},
    )

    extractor = SmilExtractor()
    transcript = extractor.extract_transcript(str(epub_path))
    assert [(s["text"], s["start"], s["end"]) for s in transcript] == [
        ("日本語テスト", 0.0, 95.0),
        ("次", 100.0, 140.0),
    ]


def test_resolve_path_normalizes_root_relative_dot_segments():
    extractor = SmilExtractor()
    assert extractor._resolve_path("", "./audio/ch1.mp3") == "audio/ch1.mp3"
    assert extractor._resolve_path("", "audio//./ch1.mp3") == "audio/ch1.mp3"
    assert extractor._resolve_path("OEBPS/smil", "../audio/./ch1.mp3") == "OEBPS/audio/ch1.mp3"


def test_auto_sequence_omitted_clip_end_and_inverted_bounds_and_audio_only_par(tmp_path):
    chapters = [
        (
            "ch1",
            '<p><span id="s1">Omitted end</span><span id="s2">Inverted</span><span id="s3">Next</span></p>',
            [
                ("s1", "../audio/part1.mp3", "10s", None),
                ("s2", "../audio/part1.mp3", "30s", "20s"),
                (None, "../audio/part1.mp3", "30s", "50s"),  # audio-only par advances part1 max_end
                ("s3", "../audio/part2.mp3", "0s", "25s"),
            ],
        )
    ]
    epub_path = _build_epub(tmp_path, "edge_clips.epub", chapters)

    extractor = SmilExtractor()
    transcript = extractor.extract_transcript(str(epub_path))
    assert [(s["text"], s["start"], s["end"]) for s in transcript] == [
        ("Omitted end", 10.0, 30.0),
        ("Inverted", 30.0, 30.0),
        ("Next", 50.0, 75.0),
    ]


def test_malformed_chapters_durations_timestamps_and_broken_smil_are_isolated(tmp_path):
    chapters = [
        (
            "ch1",
            '<p><span id="s1">Valid one</span><span id="s2">Valid two</span></p>',
            [
                ("s1", "../audio/part1.mp3", "0s", "50s"),
                ("s2", "../audio/part2.mp3", "0s", "40s"),
            ],
        ),
        (
            "ch2",
            '<p><span id="s3">Broken</span></p>',
            [("s3", "../audio/part3.mp3", "0s", "10s")],
        ),
    ]
    epub_path = _build_epub(
        tmp_path,
        "malformed.epub",
        chapters,
        extra_files={
            AUDIO_DURATIONS_ENTRY: json.dumps({
                "OEBPS/audio/part1.mp3": True,
                "OEBPS/audio/part2.mp3": -5.0,
            }),
        },
    )
    # Rewrite archive with corrupted ch2.smil XML to verify per-SMIL isolation.
    rebuilt = tmp_path / "malformed_clean.epub"
    with zipfile.ZipFile(epub_path, "r") as zin, zipfile.ZipFile(rebuilt, "w") as zout:
        for info in zin.infolist():
            if info.filename == "OEBPS/smil/ch2.smil":
                zout.writestr(info.filename, "<smil><unclosed>")
            else:
                zout.writestr(info, zin.read(info.filename))
    epub_path = rebuilt

    extractor = SmilExtractor()
    assert extractor._parse_timestamp("nan") == 0.0
    assert extractor._parse_timestamp("inf") == 0.0
    assert extractor._parse_timestamp("-5s") == 0.0
    assert extractor._parse_timestamp("bad:01:02") == 0.0

    bad_chapters = [
        "not-a-dict",
        {"start": True, "end": 55.0},
        {"start": 0.0, "end": float("nan")},
        {"start": 0.0, "end": float("inf")},
        {"start": 0.0, "end": -10.0},
        {"start": 0.0, "end": 55.0},
        {"start": 55.0, "end": 120.0},
    ]
    transcript = extractor.extract_transcript(str(epub_path), abs_chapters=bad_chapters)
    # Only the valid chapter boundary 55.0 is used -> part1 snaps 50s -> 55s.
    assert [(s["text"], s["start"], s["end"]) for s in transcript] == [
        ("Valid one", 0.0, 50.0),
        ("Valid two", 55.0, 95.0),
    ]


def test_percent_encoded_smil_directory_works_in_per_audio_file_and_auto_modes(tmp_path):
    # per_audio_file mode with percent-encoded directory names in ZIP
    epub_per = tmp_path / "encoded_dir_per.epub"
    with zipfile.ZipFile(epub_per, "w") as zf:
        zf.writestr(
            "META-INF/container.xml",
            '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
            '<rootfiles><rootfile full-path="OEBPS/content.opf" '
            'media-type="application/oebps-package+xml"/></rootfiles></container>',
        )
        zf.writestr(
            "OEBPS/content.opf",
            '<package xmlns="http://www.idpf.org/2007/opf" version="3.0"><manifest>'
            '<item id="c1" href="%E7%AC%AC1%E7%AB%A0/c1.xhtml" media-type="application/xhtml+xml" media-overlay="s1"/>'
            '<item id="s1" href="%E7%AC%AC1%E7%AB%A0/c1.smil" media-type="application/smil+xml"/>'
            '<item id="c2" href="%E7%AC%AC2%E7%AB%A0/c2.xhtml" media-type="application/xhtml+xml" media-overlay="s2"/>'
            '<item id="s2" href="%E7%AC%AC2%E7%AB%A0/c2.smil" media-type="application/smil+xml"/>'
            '</manifest><spine><itemref idref="c1"/><itemref idref="c2"/></spine></package>',
        )
        zf.writestr(
            "OEBPS/%E7%AC%AC1%E7%AB%A0/c1.xhtml",
            '<html xmlns="http://www.w3.org/1999/xhtml"><body><p><span id="p1">第一章</span></p></body></html>',
        )
        zf.writestr(
            "OEBPS/%E7%AC%AC2%E7%AB%A0/c2.xhtml",
            '<html xmlns="http://www.w3.org/1999/xhtml"><body><p><span id="p2">第二章</span></p></body></html>',
        )
        zf.writestr(
            "OEBPS/%E7%AC%AC1%E7%AB%A0/c1.smil",
            '<smil xmlns="http://www.w3.org/ns/SMIL" version="3.0"><body><seq>'
            '<par><text src="c1.xhtml#p1"/><audio src="audio1.mp3" clipBegin="0s" clipEnd="95s"/></par>'
            '</seq></body></smil>',
        )
        zf.writestr(
            "OEBPS/%E7%AC%AC2%E7%AB%A0/c2.smil",
            '<smil xmlns="http://www.w3.org/ns/SMIL" version="3.0"><body><seq>'
            '<par><text src="c2.xhtml#p2"/><audio src="audio2.mp3" clipBegin="0s" clipEnd="95s"/></par>'
            '</seq></body></smil>',
        )
        zf.writestr(
            AUDIO_DURATIONS_ENTRY,
            json.dumps({"OEBPS/第1章/audio1.mp3": 100.0, "OEBPS/第2章/audio2.mp3": 100.0}),
        )

    extractor = SmilExtractor()
    transcript = extractor.extract_transcript(str(epub_per))
    assert [(s["text"], s["start"], s["end"]) for s in transcript] == [
        ("第一章", 0.0, 95.0),
        ("第二章", 100.0, 195.0),
    ]

    # auto mode with percent-encoded directory names in ZIP
    epub_auto = tmp_path / "encoded_dir_auto.epub"
    with zipfile.ZipFile(epub_auto, "w") as zf:
        zf.writestr(
            "META-INF/container.xml",
            '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
            '<rootfiles><rootfile full-path="OEBPS/content.opf" '
            'media-type="application/oebps-package+xml"/></rootfiles></container>',
        )
        zf.writestr(
            "OEBPS/content.opf",
            '<package xmlns="http://www.idpf.org/2007/opf" version="3.0"><manifest>'
            '<item id="c1" href="%E7%AC%AC1%E7%AB%A0/c1.xhtml" media-type="application/xhtml+xml" media-overlay="s1"/>'
            '<item id="s1" href="%E7%AC%AC1%E7%AB%A0/c1.smil" media-type="application/smil+xml"/>'
            '</manifest><spine><itemref idref="c1"/></spine></package>',
        )
        zf.writestr(
            "OEBPS/%E7%AC%AC1%E7%AB%A0/c1.xhtml",
            '<html xmlns="http://www.w3.org/1999/xhtml"><body><p>'
            '<span id="p1">前半</span><span id="p2">後半</span></p></body></html>',
        )
        zf.writestr(
            "OEBPS/%E7%AC%AC1%E7%AB%A0/c1.smil",
            '<smil xmlns="http://www.w3.org/ns/SMIL" version="3.0"><body><seq>'
            '<par><text src="c1.xhtml#p1"/><audio src="part1.mp3" clipBegin="0s" clipEnd="50s"/></par>'
            '<par><text src="c1.xhtml#p2"/><audio src="part2.mp3" clipBegin="0s" clipEnd="40s"/></par>'
            '</seq></body></smil>',
        )

    transcript_auto = extractor.extract_transcript(str(epub_auto))
    assert [(s["text"], s["start"], s["end"]) for s in transcript_auto] == [
        ("前半", 0.0, 50.0),
        ("後半", 50.0, 90.0),
    ]


def test_single_smil_whole_file_omitted_clip_end_detects_auto_and_stacks(tmp_path):
    chapters = [
        (
            "ch1",
            '<p><span id="s1">Part one</span><span id="s2">Part two</span></p>',
            [
                ("s1", "../audio/part1.mp3", None, None),
                ("s2", "../audio/part2.mp3", None, None),
            ],
        )
    ]
    durations = {
        "OEBPS/audio/part1.mp3": 100.0,
        "OEBPS/audio/part2.mp3": 80.0,
    }
    epub_path = _build_epub(
        tmp_path,
        "whole_file_omitted_end.epub",
        chapters,
        extra_files={AUDIO_DURATIONS_ENTRY: json.dumps(durations)},
    )

    extractor = SmilExtractor()
    transcript = extractor.extract_transcript(str(epub_path))
    assert [(s["text"], s["start"], s["end"]) for s in transcript] == [
        ("Part one", 0.0, 100.0),
        ("Part two", 100.0, 180.0),
    ]


def test_parse_timestamp_rejects_colon_overflow_and_negative_components():
    extractor = SmilExtractor()
    assert extractor._parse_timestamp("1:" * 180 + "0") == 0.0
    assert extractor._parse_timestamp("1:-30") == 0.0
    assert extractor._parse_timestamp("-1:90") == 0.0
    assert extractor._parse_timestamp("1:2:3:4") == 0.0


def test_auto_sequence_handles_none_audio_offset_and_trailing_malformed_chapter(tmp_path):
    chapters = [
        (
            "ch1",
            '<p><span id="s1">P1</span><span id="s2">P2</span></p>',
            [
                ("s1", "../audio/part1.mp3", "0s", "50s"),
                ("s2", "../audio/part2.mp3", "0s", "40s"),
            ],
        )
    ]
    epub_path = _build_epub(tmp_path, "none_offset_bad_tail_ch.epub", chapters)
    abs_chapters = [
        {"start": 0.0, "end": 55.0},
        {"start": 55.0, "end": 120.0},
        {"start": 120.0, "end": 180.0},
        "not-a-dict",
    ]

    extractor = SmilExtractor()
    transcript = extractor.extract_transcript(
        str(epub_path), abs_chapters=abs_chapters, audio_offset=None
    )
    assert [(s["text"], s["start"], s["end"]) for s in transcript] == [
        ("P1", 0.0, 50.0),
        ("P2", 55.0, 95.0),
    ]


def test_auto_mode_omitted_clip_end_runs_to_the_next_clip_of_the_same_file(tmp_path):
    """Codex P2-4: in auto mode an omitted clipEnd with no recorded length became 0-0."""
    chapters = [
        (
            "ch1",
            '<p><span id="s1">One</span><span id="s2">Two</span><span id="s3">Three</span></p>',
            [
                ("s1", "../audio/a.mp3", "0s", None),
                ("s2", "../audio/a.mp3", "10s", "20s"),
                ("s3", "../audio/b.mp3", "0s", "8s"),
            ],
        )
    ]
    epub_path = _build_epub(tmp_path, "omitted_end_multi_src.epub", chapters)

    transcript = SmilExtractor().extract_transcript(str(epub_path))

    assert [(s["text"], s["start"], s["end"]) for s in transcript] == [
        ("One", 0.0, 10.0),
        ("Two", 10.0, 20.0),
        ("Three", 20.0, 28.0),
    ]
