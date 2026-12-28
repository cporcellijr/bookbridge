"""Cover extraction must not load read-aloud audio or publish partial images."""

import os
import zipfile
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.utils.ebook_utils import EbookParser


def make_epub(path, manifest, metadata='', image_name='OPS/images/art.jpg', image=b'cover bytes'):
    with zipfile.ZipFile(path, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr('META-INF/container.xml', '''
            <container xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
            <rootfiles><rootfile full-path="OPS/package.opf"/></rootfiles></container>''')
        archive.writestr('OPS/package.opf', f'''
            <package xmlns="http://www.idpf.org/2007/opf">
            <metadata>{metadata}</metadata><manifest>{manifest}
            <item id="audio" href="audio.mp3" media-type="audio/mpeg"/>
            <item id="chapter" href="chapter.xhtml" media-type="application/xhtml+xml"/>
            </manifest></package>''')
        archive.writestr(image_name, image)
        archive.writestr('OPS/audio.mp3', b'audio' * 10000)
        archive.writestr('OPS/chapter.xhtml', '<html><body>Text</body></html>')


@pytest.mark.parametrize(('manifest', 'metadata'), [
    ('<item id="art" href="images/art.jpg" media-type="image/jpeg" properties="nav cover-image"/>', ''),
    ('<item id="art" href="images/art.jpg" media-type="image/jpeg"/>', '<meta name="cover" content="art"/>'),
    ('<item id="art" href="images/cover.jpg" media-type="image/jpeg"/>', ''),
    ('<item id="art" href="images/my%20art.jpg#fragment" media-type="image/jpeg" properties="cover-image"/>', ''),
])
def test_reads_only_metadata_and_cover(tmp_path, monkeypatch, manifest, metadata):
    image_name = 'OPS/images/art.jpg'
    if 'cover.jpg' in manifest:
        image_name = 'OPS/images/cover.jpg'
    elif 'my%20art' in manifest:
        image_name = 'OPS/images/my art.jpg'
    source, target = tmp_path / 'book.epub', tmp_path / 'cover.jpg'
    make_epub(source, manifest, metadata, image_name)
    opened = []
    original_open = zipfile.ZipFile.open

    def guarded_open(archive, name, *args, **kwargs):
        assert name in ('META-INF/container.xml', 'OPS/package.opf', image_name)
        opened.append(name)
        return original_open(archive, name, *args, **kwargs)

    monkeypatch.setattr(zipfile.ZipFile, 'open', guarded_open)
    monkeypatch.setattr('src.utils.ebook_utils._read_epub', Mock(side_effect=AssertionError('whole-book read')))
    assert EbookParser(str(tmp_path)).extract_cover(source, target)
    assert target.read_bytes() == b'cover bytes'
    assert opened == ['META-INF/container.xml', 'OPS/package.opf', image_name]


def test_declared_cover_precedes_filename_heuristic(tmp_path):
    source, target = tmp_path / 'book.epub', tmp_path / 'cover.jpg'
    make_epub(source, '''
        <item id="wrong" href="back-cover.jpg" media-type="image/jpeg"/>
        <item id="art" href="images/art.jpg" media-type="image/jpeg" properties="cover-image"/>''')
    with zipfile.ZipFile(source, 'a') as archive:
        archive.writestr('OPS/back-cover.jpg', b'wrong')
    assert EbookParser(str(tmp_path)).extract_cover(source, target)
    assert target.read_bytes() == b'cover bytes'


@pytest.mark.parametrize('failure', ['missing', 'malformed', 'oversized_metadata', 'oversized_image', 'no_cover'])
def test_failures_preserve_existing_cover(tmp_path, monkeypatch, failure):
    source, target = tmp_path / 'book.epub', tmp_path / 'cover.jpg'
    target.write_bytes(b'existing')
    manifest = '<item id="art" href="images/art.jpg" media-type="image/jpeg" properties="cover-image"/>'
    if failure == 'no_cover':
        manifest = ''
    if failure != 'missing':
        make_epub(source, manifest, image=b'x' * (33 * 1024 * 1024) if failure == 'oversized_image' else b'cover')
    if failure in ('malformed', 'oversized_metadata'):
        source.unlink()
        with zipfile.ZipFile(source, 'w') as archive:
            archive.writestr('META-INF/container.xml', b'<' if failure == 'malformed' else b'x' * (2 * 1024 * 1024 + 1))
    opened = []
    original_open = zipfile.ZipFile.open

    def guarded_open(archive, name, *args, **kwargs):
        opened.append(name)
        return original_open(archive, name, *args, **kwargs)

    monkeypatch.setattr(zipfile.ZipFile, 'open', guarded_open)
    assert not EbookParser(str(tmp_path)).extract_cover(source, target)
    if failure == 'oversized_metadata':
        assert 'META-INF/container.xml' not in opened
    if failure == 'oversized_image':
        assert 'OPS/images/art.jpg' not in opened
    assert target.read_bytes() == b'existing'
    assert sorted(p.name for p in tmp_path.iterdir()) == (['cover.jpg'] if failure == 'missing' else ['book.epub', 'cover.jpg'])


def test_atomic_publication_failure_cleans_temporary_file(tmp_path, monkeypatch):
    source, target = tmp_path / 'book.epub', tmp_path / 'cover.jpg'
    make_epub(source, '<item id="art" href="images/art.jpg" media-type="image/jpeg" properties="cover-image"/>')
    target.write_bytes(b'existing')

    def fail_replace(temporary, destination):
        assert target.read_bytes() == b'existing'
        assert os.path.dirname(temporary) == str(tmp_path)
        raise OSError('simulated replace failure')

    monkeypatch.setattr(os, 'replace', fail_replace)
    assert not EbookParser(str(tmp_path)).extract_cover(source, target)
    assert target.read_bytes() == b'existing'
    assert sorted(p.name for p in tmp_path.iterdir()) == ['book.epub', 'cover.jpg']


def test_concurrent_requests_extract_once(tmp_path, monkeypatch):
    import src.web_server as web

    source, target = tmp_path / 'book.epub', tmp_path / 'abc.jpg'
    make_epub(source, '<item id="art" href="images/art.jpg" media-type="image/jpeg" properties="cover-image"/>')
    parser = EbookParser(str(tmp_path))
    entered, release, second_started = Event(), Event(), Event()
    original_extract = parser.extract_cover

    def slow_extract(*args):
        entered.set()
        assert release.wait(10)
        return original_extract(*args)

    parser.extract_cover = Mock(side_effect=slow_extract)
    parser.resolve_book_path = Mock(return_value=source)
    monkeypatch.setattr(web, 'COVERS_DIR', tmp_path, raising=False)
    monkeypatch.setattr(web, 'database_service', SimpleNamespace(
        get_book_by_kosync_id=lambda _: SimpleNamespace(ebook_filename='book.epub')), raising=False)
    monkeypatch.setattr(web, 'container', SimpleNamespace(ebook_parser=lambda: parser), raising=False)
    monkeypatch.setattr(web, '_cover_fresh_until', {})
    monkeypatch.setattr(web, '_schedule_cover_recheck', lambda _: None)
    monkeypatch.setattr(web, '_send_cover_cached', lambda _: target.read_bytes())

    def second_request():
        second_started.set()
        return web.serve_cover('abc.jpg')

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(web.serve_cover, 'abc.jpg')
        assert entered.wait(10)
        second = pool.submit(second_request)
        assert second_started.wait(10)
        release.set()
        assert first.result(timeout=10) == second.result(timeout=10) == b'cover bytes'
    assert parser.extract_cover.call_count == 1


def test_cover_falls_back_to_original_epub_filename_after_rename(tmp_path, monkeypatch):
    import src.web_server as web

    source, target = tmp_path / 'original.epub', tmp_path / 'abc.jpg'
    make_epub(source, '<item id="art" href="images/art.jpg" media-type="image/jpeg" properties="cover-image"/>')
    parser = EbookParser(str(tmp_path))
    monkeypatch.setattr(web, 'COVERS_DIR', tmp_path, raising=False)
    monkeypatch.setattr(web, 'database_service', SimpleNamespace(
        get_book_by_kosync_id=lambda _: SimpleNamespace(
            ebook_filename='renamed.epub', original_ebook_filename='original.epub')), raising=False)
    monkeypatch.setattr(web, 'container', SimpleNamespace(ebook_parser=lambda: parser), raising=False)
    monkeypatch.setattr(web, '_cover_fresh_until', {})
    monkeypatch.setattr(web, '_send_cover_cached', lambda _: target.read_bytes())

    assert web.serve_cover('abc.jpg') == b'cover bytes'


def test_cached_cover_does_not_wait_for_colliding_cold_request(tmp_path, monkeypatch):
    from src.web.routes import covers

    filename = 'cached.jpg'
    (tmp_path / filename).write_bytes(b'cached cover')
    monkeypatch.setattr(covers, '_WEB_MODULE', SimpleNamespace(
        COVERS_DIR=tmp_path,
        _schedule_cover_recheck=lambda _: None,
        _send_cover_cached=lambda _: b'cached cover',
    ))
    locks = covers._cover_request_locks
    cold = next(f'cold-{i}.jpg' for i in range(10000)
                if hash(f'cold-{i}.jpg') % len(locks) == hash(filename) % len(locks))
    lock = locks[hash(cold) % len(locks)]
    with ThreadPoolExecutor(max_workers=1) as pool:
        lock.acquire()
        try:
            response = pool.submit(covers.serve_cover, filename).result(timeout=1)
        finally:
            lock.release()
    assert response == b'cached cover'


@pytest.mark.parametrize('content', ['not_zip', 'no_container'])
def test_an_invalid_epub_is_a_warning_not_an_error(tmp_path, caplog, content):
    """Diagnostics findings 10536/10632: '❌ Error extracting cover from ...: File is not
    a zip file' and a bare KeyError for a missing META-INF/container.xml logged at ERROR."""
    source, target = tmp_path / 'book.epub', tmp_path / 'cover.jpg'
    if content == 'not_zip':
        source.write_bytes(b'<html>not an epub</html>')
    else:
        with zipfile.ZipFile(source, 'w') as archive:
            archive.writestr('OPS/chapter.xhtml', '<html/>')
    with caplog.at_level('WARNING'):
        assert not EbookParser(str(tmp_path)).extract_cover(source, target)
    assert not [r for r in caplog.records if r.levelname == 'ERROR']
    assert "⚠️ Error extracting cover from" in caplog.text
    assert not target.exists()


@pytest.mark.parametrize('name', ['comic.cbz', 'document.PDF'])
def test_a_comic_or_pdf_is_not_reported_as_a_broken_epub(tmp_path, caplog, name):
    """Fleet 10816: '⚠️ Error extracting cover from ...: not a valid EPUB archive (BadZipFile: no
    META-INF/container.xml entry)' for healthy files that are not EPUBs at all."""
    source, target = tmp_path / name, tmp_path / 'cover.jpg'
    with zipfile.ZipFile(source, 'w') as archive:
        archive.writestr('001.jpg', b'page')
    with caplog.at_level('WARNING'):
        assert not EbookParser(str(tmp_path)).extract_cover(source, target)
    assert not caplog.records
    assert not target.exists()


def test_a_repaired_epub_warns_again_if_it_breaks_again(tmp_path, caplog):
    """The not-an-EPUB warning resets once the file reads cleanly, so a later break is not hidden at DEBUG."""
    source, target = tmp_path / 'book.epub', tmp_path / 'cover.jpg'
    parser = EbookParser(str(tmp_path))
    with caplog.at_level('WARNING'):
        source.write_bytes(b'not an epub')
        parser.extract_cover(source, target)
        make_epub(source, '<item id="c" href="images/art.jpg" media-type="image/jpeg" properties="cover-image"/>')
        assert parser.extract_cover(source, target)
        source.write_bytes(b'not an epub')
        parser.extract_cover(source, target)
    assert caplog.text.count("not a valid EPUB archive") == 2


def test_corrupt_cover_member_does_not_resolve_persistent_epub_warning(tmp_path, caplog):
    """Independent review of e169c011: resolve() ran before the image read, so a corrupt
    cover entry logged a false recovery and a fresh warning on every scan."""
    import struct
    from src.utils.logging_utils import get_persistent_condition_logger
    source = tmp_path / "synthetic-corrupt-cover.epub"
    target = tmp_path / "cover.jpg"
    manifest = (
        '<item id="art" href="images/art.jpg" media-type="image/jpeg" '
        'properties="cover-image"/>'
    )
    with zipfile.ZipFile(source, "w", compression=zipfile.ZIP_STORED) as archive:
        archive.writestr(
            "META-INF/container.xml",
            '<container><rootfiles><rootfile full-path="OPS/package.opf"/>'
            '</rootfiles></container>',
        )
        archive.writestr(
            "OPS/package.opf",
            f'<package><metadata/><manifest>{manifest}</manifest></package>',
        )
        archive.writestr("OPS/images/art.jpg", b"synthetic-image-payload")

    with zipfile.ZipFile(source) as archive:
        cover_info = archive.getinfo("OPS/images/art.jpg")
    raw = bytearray(source.read_bytes())
    filename_length, extra_length = struct.unpack_from("<HH", raw, cover_info.header_offset + 26)
    payload_offset = cover_info.header_offset + 30 + filename_length + extra_length
    raw[payload_offset] ^= 0x01
    source.write_bytes(raw)

    conditions = get_persistent_condition_logger()
    conditions.reset()
    parser = EbookParser(str(tmp_path))
    try:
        with caplog.at_level("INFO", logger="src.utils.ebook_utils"):
            assert not parser.extract_cover(source, target)
            assert not parser.extract_cover(source, target)

        warnings = [record for record in caplog.records if record.levelname == "WARNING"]
        assert len(warnings) == 1
        assert "not a valid EPUB archive" in warnings[0].getMessage()
        assert "can read" not in caplog.text
        assert not target.exists()
    finally:
        conditions.reset()
