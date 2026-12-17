"""Verified non-destructive repair of renamed legacy Grimmory EPUBs."""
import shutil
import zipfile
from unittest.mock import MagicMock

import pytest

from src.db.database_service import DatabaseService
from src.db.models import Book, BookAlignment, KosyncDocument, State
from src.services.grimmory_relink import repair_grimmory_mapping, relink_candidates
from src.utils.ebook_utils import EbookParser

OLD = "05. Murtagh - Christopher Paolini (2023).epub"
NEW = "01. Murtagh - Christopher Paolini (2023).epub"


def make_epub(path, title="Murtagh", body="Original text", spine_id="chapter"):
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("mimetype", "application/epub+zip")
        archive.writestr("META-INF/container.xml", '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles><rootfile full-path="book.opf"/></rootfiles></container>')
        archive.writestr("book.opf", f'<package xmlns="http://www.idpf.org/2007/opf" xmlns:dc="http://purl.org/dc/elements/1.1/" unique-identifier="id"><metadata><dc:identifier id="id">original-id</dc:identifier><dc:title>{title}</dc:title></metadata><manifest><item id="{spine_id}" href="chapter.xhtml" media-type="application/xhtml+xml"/></manifest><spine><itemref idref="{spine_id}"/></spine></package>')
        archive.writestr("chapter.xhtml", f'<html xmlns="http://www.w3.org/1999/xhtml"><body><p>{body}</p></body></html>')


@pytest.fixture
def setup(tmp_path, request):
    db = DatabaseService(str(tmp_path / "relink.db"))
    user = db.create_user("reader", "password")
    cache = tmp_path / "cache"
    cache.mkdir()
    old = cache / OLD
    remote = tmp_path / "remote.epub"
    if getattr(request, "param", None) == "probe":
        make_probe_epub(old, _PROBE_BEFORE)
        make_probe_epub(remote, _PROBE_AFTER)
    else:
        make_epub(old)
        make_epub(remote, title="Murtagh updated")
    parser = EbookParser(tmp_path / "library", cache)
    parser.hash_method = "content"
    doc_hash = parser.get_kosync_content_id(old)
    db.save_book(Book(abs_id="a1", abs_title="Murtagh", ebook_source="Grimmory",
                      ebook_filename=OLD, kosync_doc_id=doc_hash, status="active",
                      transcript_file="DB_MANAGED", transcript_source="whisper", user_id=user.id))
    db.save_state(State("a1", "kosync", percentage=0.42, xpath="/body/p.2", user_id=user.id))
    db.save_kosync_document(KosyncDocument(doc_hash, linked_abs_id="a1", filename=OLD, user_id=user.id))
    with db.get_session() as session:
        session.add(BookAlignment("a1", '[{"char": 12, "time": 34}]', align_method="lexical"))
    client = MagicMock()
    client._make_request.return_value.status_code = 200
    client._parse_json_response.return_value = {
        "id": 4, "primaryFile": {"id": 44, "fileName": NEW},
    }
    client.download_ebook_to_path.side_effect = lambda sid, name, target, **kw: bool(shutil.copyfile(remote, target))
    try:
        yield db, user, parser, client, old, remote
    finally:
        db.db_manager.close()


@pytest.mark.parametrize("setup", ["murtagh", "probe"], indirect=True)
def test_metadata_rename_preserves_alignment_progress_and_original_cache(setup):
    db, user, parser, client, old, remote = setup
    before = db.get_book("a1")
    success, _ = repair_grimmory_mapping(db, parser, client, before, "4", NEW, actor_id=user.id)
    assert success
    after = db.get_book("a1")
    assert (after.ebook_source_id, after.ebook_filename, after.original_ebook_filename) == ("4", NEW, OLD)
    assert after.status == before.status == "active"
    assert after.transcript_file == "DB_MANAGED"
    assert after.kosync_doc_id == before.kosync_doc_id
    assert db.has_alignment("a1")
    assert db.get_state("a1", "kosync", user_id=user.id).percentage == 0.42
    assert db.get_kosync_document(before.kosync_doc_id).linked_abs_id == "a1"
    assert old.is_file()
    client.download_ebook_to_path.assert_called_once()


@pytest.mark.parametrize("change", ["text", "spine", "ambiguous", "claimed", "hash-conflict", "concurrent", "unauthorized"])
def test_repair_refuses_incompatible_or_conflicting_selection(setup, change):
    db, user, parser, client, old, remote = setup
    snapshot = db.get_book("a1")
    if change == "text":
        make_epub(remote, body="Different text")
    elif change == "spine":
        make_epub(remote, spine_id="other")
    elif change == "ambiguous":
        client._parse_json_response.return_value["alternativeFormats"] = [{"id": 45, "fileName": "another.epub"}]
    elif change == "claimed":
        db.save_book(Book(abs_id="other", ebook_source="BookLore", ebook_source_id="4", ebook_filename="other.epub", user_id=user.id))
    elif change == "hash-conflict":
        db.save_book(Book(abs_id="other", kosync_doc_id=parser.get_kosync_content_id(remote), ebook_filename="other.epub", user_id=user.id))
    elif change == "concurrent":
        db.update_book_fields("a1", ebook_filename="changed.epub")
    elif change == "unauthorized":
        user = db.create_user("stranger", "password")
    success, reason = repair_grimmory_mapping(db, parser, client, snapshot, "4", NEW, actor_id=user.id)
    assert not success and reason
    assert db.get_book("a1").ebook_source_id is None
    assert db.get_book("a1").status == "active"
    assert db.has_alignment("a1")


def test_search_shows_distinct_candidates_without_claiming():
    client = MagicMock()
    client.search_books.return_value = [
        {"id": 4, "fileName": NEW, "title": "Murtagh"},
        {"id": 5, "fileName": NEW, "title": "Murtagh"},
    ]
    assert [row["id"] for row in relink_candidates(client, "Murtagh")] == ["4", "5"]
    client.download_ebook_to_path.assert_not_called()


# Exact package structures observed before and after Grimmory v3.6.0 metadata persistence.
_PROBE_BEFORE = '''<?xml version="1.0" encoding="utf-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="uid">
 <metadata xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:opf="http://www.idpf.org/2007/opf">
  <dc:identifier id="uid">urn:uuid:bb-probe-0001</dc:identifier>
  <dc:title>BB Probe Relink Book</dc:title>
  <dc:creator>Probe Author</dc:creator>
  <dc:language>en</dc:language>
  <dc:date>2020-01-01</dc:date>
  <meta property="dcterms:modified">2020-01-01T00:00:00Z</meta>
  <meta name="calibre:series" content="BB Probe Series"/>
  <meta name="calibre:series_index" content="5"/>
  <meta name="cover" content="cover-img"/>
 </metadata>
 <manifest>
  <item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>
  <item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>
  <item id="cover-img" href="cover.png" media-type="image/png" properties="cover-image"/>
  <item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>
 </manifest>
 <spine toc="ncx"><itemref idref="c1"/></spine>
</package>'''

_PROBE_AFTER = '''<?xml version="1.0" encoding="utf-8" standalone="no"?>
<package xmlns="http://www.idpf.org/2007/opf" prefix="booklore: http://booklore.org/metadata/1.0/" unique-identifier="uid" version="3.0">
    <metadata xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:opf="http://www.idpf.org/2007/opf">
        <dc:identifier id="uid">urn:uuid:bb-probe-0001</dc:identifier>
        <dc:title>BB Probe Relink Book (Revised)</dc:title>
        <dc:creator id="creator-68f73152">Probe Author</dc:creator>
        <dc:language>en</dc:language>
        <dc:date>2020-01-01</dc:date>
        <opf:meta id="collection-2c91e1c9" property="belongs-to-collection">BB Probe Series</opf:meta>
        <opf:meta property="collection-type" refines="#collection-2c91e1c9">series</opf:meta>
        <opf:meta property="group-position" refines="#collection-2c91e1c9">1</opf:meta>
        <meta property="dcterms:modified">2020-01-01T00:00:00Z</meta>
        <meta content="cover-img" name="cover"/>
        <opf:meta property="file-as" refines="#creator-68f73152">Author, Probe</opf:meta>
        <opf:meta property="role" refines="#creator-68f73152" scheme="marc:relators">aut</opf:meta>
    </metadata>
    <manifest>
        <item href="toc.ncx" id="ncx" media-type="application/x-dtbncx+xml"/>
        <item href="nav.xhtml" id="nav" media-type="application/xhtml+xml" properties="nav"/>
        <item href="cover.png" id="cover-img" media-type="image/png" properties="cover-image"/>
        <item href="c1.xhtml" id="c1" media-type="application/xhtml+xml"/>
    </manifest>
    <spine toc="ncx">
        <itemref idref="c1"/>
    </spine>
</package>'''


def make_probe_epub(path, opf, change=None):
    import base64
    members = {
        "mimetype": "application/epub+zip",
        "META-INF/container.xml": '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles><rootfile full-path="OEBPS/content.opf"/></rootfiles></container>',
        "OEBPS/content.opf": opf,
        "OEBPS/toc.ncx": "<ncx><docTitle><text>Probe</text></docTitle></ncx>",
        "OEBPS/nav.xhtml": '<html xmlns="http://www.w3.org/1999/xhtml"><body><nav>Chapter</nav></body></html>',
        "OEBPS/c1.xhtml": '<html xmlns="http://www.w3.org/1999/xhtml"><body><p>Original chapter.</p></body></html>',
        "OEBPS/cover.png": base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aN1sAAAAASUVORK5CYII="),
    }
    if change:
        members[change] += b"x" if isinstance(members[change], bytes) else "\n<!-- changed -->"
    with zipfile.ZipFile(path, "w") as archive:
        for name, contents in members.items():
            archive.writestr(name, contents)


def test_real_grimmory_opf_rewrite_is_position_compatible(tmp_path):
    from src.services.grimmory_relink import _position_signature
    before, after = tmp_path / "before.epub", tmp_path / "after.epub"
    make_probe_epub(before, _PROBE_BEFORE)
    make_probe_epub(after, _PROBE_AFTER)
    assert _position_signature(before) is not None
    assert _position_signature(before) == _position_signature(after)


@pytest.mark.parametrize("old,new", [
    ('version="3.0"', 'version="2.0"'),
    ('href="c1.xhtml"', 'href="other.xhtml"'),
    ('id="c1"', 'id="other"'),
    ('properties="nav"', 'properties="scripted"'),
    ('media-type="image/png"', 'media-type="image/jpeg"'),
    ('<itemref idref="c1"/>', '<itemref idref="nav"/><itemref idref="c1"/>'),
])
def test_real_grimmory_rewrite_still_rejects_package_structure_changes(tmp_path, old, new):
    from src.services.grimmory_relink import _position_signature
    before, after = tmp_path / "before.epub", tmp_path / "after.epub"
    make_probe_epub(before, _PROBE_BEFORE)
    make_probe_epub(after, _PROBE_AFTER.replace(old, new))
    assert _position_signature(before) != _position_signature(after)


@pytest.mark.parametrize("member", ["OEBPS/c1.xhtml", "OEBPS/toc.ncx", "OEBPS/nav.xhtml", "OEBPS/cover.png"])
def test_real_grimmory_rewrite_still_rejects_other_member_changes(tmp_path, member):
    from src.services.grimmory_relink import _position_signature
    before, after = tmp_path / "before.epub", tmp_path / "after.epub"
    make_probe_epub(before, _PROBE_BEFORE)
    make_probe_epub(after, _PROBE_AFTER, change=member)
    assert _position_signature(before) != _position_signature(after)
