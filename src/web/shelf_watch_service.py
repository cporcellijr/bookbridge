"""C20 helpers extracted from web_server with no behavior change."""

from collections.abc import Callable
from dataclasses import dataclass
from importlib import import_module
from typing import Any

from src.services.audio_source_adapters import AudioResult
from src.services.aligned_shelf import add_grimmory_shelf_assignment, shared_grimmory_shelf_configured


@dataclass
class _WatchAudioResult(AudioResult):
    ai_pick: dict | None = None


_WEB_MODULE = None

def _web_server():
    if _WEB_MODULE is not None:
        return _WEB_MODULE
    return import_module("src.web_server")


def _shelf_watch_clients_for(meta: dict, *, clients=None, credentials=None):
    """Resolve the originating shelf, destination, and reader-specific library client."""
    web = _web_server()
    from src.utils.user_config import resolve_setting
    source = _watch_library_key(meta.get('source_name') or 'BookLore')
    if clients is None:
        clients = web.uc()
    client_name, prefix, setting, default = {
        'bookorbit': ('bookorbit_client', 'BOOKORBIT', 'BOOKORBIT_SHELF_NAME', 'Kobo'),
        'booklore': ('booklore_client', 'BOOKLORE', 'BOOKLORE_SHELF_NAME', ''),
        'kavita': ('kavita_client', 'KAVITA', 'KAVITA_COLLECTION_NAME', 'BookBridge'),
    }[source]
    destination = (web.user_setting(setting, default) if credentials is None
                   else resolve_setting(credentials, setting, default))
    watch = (meta.get('watch_shelf') or web.os.environ.get(f'{prefix}_SHELF_WATCH_NAME') or '').strip() or 'Up Next'
    if source == 'booklore':
        return getattr(clients, client_name), watch, (destination or '').strip()
    return getattr(clients, client_name), watch, (meta.get('destination_shelf') or destination or '').strip() or default


def _watch_library_key(source: str) -> str:
    """Grimmory's ebook cards say 'Grimmory'/'Booklore'; its watch metadata says 'BookLore'."""
    key = str(source or '').strip().lower()
    return 'booklore' if key == 'grimmory' else key


def _enrich_watch_audio_result(audio: object) -> None:
    """Fill missing display metadata from the exact saved provider book."""
    if audio.source not in ('BookOrbit', 'BookLore') or (audio.subtitle and audio.series_label and audio.series_name and audio.series_sequence is not None and audio.cover_url and audio.language):
        return
    web = _web_server()
    from src.services.audio_source_adapters import _series_label
    from src.utils.series_metadata import extract_series_from_library_detail

    book_id = str(audio.provider_book_id or audio.source_id)
    try:
        clients = web._scan_user_clients()
        client = getattr(clients, 'bookorbit_client' if audio.source == 'BookOrbit' else 'booklore_client', None)
        if not client or not client.is_configured():
            return
        detail = (client.get_book_detail(book_id) if audio.source == 'BookOrbit'
                  else client.get_book_by_id(book_id))
        if not isinstance(detail, dict) or str(detail.get('id')) != book_id:
            raise ValueError('Provider detail missing or returned a different book')
        metadata = detail.get('metadata') or detail
        name, sequence = extract_series_from_library_detail(detail)
        subtitle = str(metadata.get('subtitle') or detail.get('subtitle') or '').strip()
        language = str(metadata.get('language') or detail.get('language') or '').strip()
        series_name = audio.series_name or name
        series_sequence = audio.series_sequence if audio.series_sequence is not None else sequence
        series_label = _series_label(series_name, series_sequence, audio.title)
        cover = f"/api/{audio.source.lower()}/audiobook-cover/{book_id}"
        audio.subtitle = audio.subtitle or subtitle
        audio.series_name = series_name
        audio.series_sequence = series_sequence
        audio.series_label = audio.series_label or series_label
        audio.cover_url = audio.cover_url or cover
        audio.language = audio.language or language
    except Exception:
        web.logger.warning('Watch review: could not enrich audiobook %s:%s', audio.source, book_id, exc_info=True)


def _watch_suggestion_review(source_id: str, *, enrich: bool = True,
                             review_metadata: dict | None = None) -> "tuple[list, list, str] | None":
    """Return the acting reader's saved candidates and exact watched ebook."""
    web = _web_server()
    from src.utils.provider_ebook_files import ebook_files, provider_book_detail, select_ebook_file
    from src.utils.series_metadata import extract_series_from_library_detail

    pending = web.database_service.get_watch_suggestion(source_id, user_id=web.get_current_user_id())
    if not pending or pending.status != 'pending':
        return None
    metadata = pending.origin_metadata
    matches = pending.matches
    if not isinstance(metadata, dict) or not isinstance(matches, list):
        return None
    audiobooks = []
    for index, match in enumerate(matches):
        if not isinstance(match, dict):
            return None
        audio_source = match.get('audio_source')
        audio_id = match.get('audio_source_id')
        if audio_source not in ('ABS', 'BookLore', 'BookOrbit') or not audio_id:
            return None
        title = match.get('audio_title') or (pending.title if index == 0 else None) or str(audio_id)
        audio = _WatchAudioResult(
            source=audio_source,
            source_id=str(audio_id),
            title=title,
            subtitle=match.get('audio_subtitle') or '',
            series_label=match.get('audio_series_label') or '',
            series_name=match.get('audio_series_name'),
            series_sequence=match.get('audio_series_sequence'),
            authors=match.get('audio_author') or '',
            language=match.get('audio_language') or '',
            cover_url=match.get('audio_cover_url') or '',
            duration=match.get('audio_duration'),
            display_name=title,
            provider_book_id=match.get('audio_provider_book_id') or None,
            provider_file_id=match.get('audio_provider_file_id') or None,
            score=match.get('score'),
            match_reason=match.get('match_reason'),
            ai_pick=match.get('ai_pick'),
        )
        if enrich:
            _enrich_watch_audio_result(audio)
        audiobooks.append(audio)
    if not audiobooks:
        return None

    filename = metadata.get('grimmory_filename') or ''
    title = metadata.get('grimmory_title') or ''
    if not isinstance(filename, str) or not isinstance(title, str):
        return None
    title = title or web.Path(filename).stem
    book_id = str(metadata.get('grimmory_id') or '').strip()
    source = web.normalize_ebook_source(metadata.get('source_name') or 'BookLore')
    expected_file_id = web._first_not_none(
        metadata.get('ebook_file_id'), metadata.get('source_file_id'),
        metadata.get('grimmory_file_id'),
    )
    ebooks = []
    if source in ('BookOrbit', 'Booklore') and book_id.isdecimal() and filename:
        clients = web._scan_user_clients()
        client = clients.bookorbit_client if source == 'BookOrbit' else clients.booklore_client
        if client and client.is_configured():
            try:
                detail = provider_book_detail(client, source, book_id)
            except Exception:
                web.logger.warning("Watch review: could not read watched ebook %s:%s", source, book_id, exc_info=True)
                detail = None
            if isinstance(detail, dict) and str(detail.get('id')) == book_id:
                selected = select_ebook_file(detail, source, filename, expected_file_id)
                if selected:
                    book_metadata = detail.get('metadata') or {}
                    series_name, series_sequence = extract_series_from_library_detail(detail)
                    ebooks.append(web.EbookResult(
                        selected['filename'], title=title,
                        authors=web._coerce_author_display(detail.get('authors') or book_metadata.get('authors')),
                        language=detail.get('language') or book_metadata.get('language'),
                        series_name=series_name, series_sequence=series_sequence,
                        source=source, source_id=book_id, source_file_id=selected['id'],
                        watch_only_ebook=len(ebook_files(detail, source)) == 1,
                    ))
    elif source == 'Kavita' and book_id.isdecimal() and filename:
        clients = web._scan_user_clients()
        client = getattr(clients, 'kavita_client', None)
        if client and client.is_configured():
            try:
                selected = client.get_exact_ebook(book_id, filename, expected_file_id)
            except Exception:
                web.logger.warning("Watch review: could not read watched Kavita chapter %s", book_id, exc_info=True)
                selected = None
            if selected:
                series_name, series_sequence = extract_series_from_library_detail(selected)
                ebooks.append(web.EbookResult(
                    selected['fileName'], title=title,
                    series_name=series_name, series_sequence=series_sequence,
                    authors=selected.get('authors'), language=selected.get('language'),
                    source=source, source_id=book_id, source_file_id=selected.get('file_id'),
                    watch_only_ebook=True,
                ))
    if review_metadata is not None:
        count = metadata.get("volume_conflicts_excluded")
        if type(count) is int and count > 0:
            review_metadata["volume_conflicts_excluded"] = count
    return audiobooks, ebooks, title.lower()


def bookorbit_queue_library_status(item: dict, clients: Any, *,
                                   record: dict | None = None, fresh: bool = True) -> str:
    """Check both BookOrbit identities; preserve transient uncertainty for retry."""
    if not item:
        return "allowed"
    ids = []
    if str(item.get("ebook_source") or "").lower() == "bookorbit":
        ids.append(("ebook", item.get("ebook_source_id")))
    if str(item.get("audio_source") or "").lower() == "bookorbit":
        ids.append(("audio", item.get("audio_provider_book_id") or item.get("audio_source_id")))
    if not ids:
        return "allowed"
    client = getattr(clients, "bookorbit_client", None)
    if client is None:
        return "unavailable"
    state = "allowed"
    for kind, book_id in dict.fromkeys(ids):
        hint = None
        if isinstance(record, dict):
            candidate = record
            if kind == "ebook" and isinstance(record.get("matches"), list):
                candidate = next((m for m in record["matches"]
                                  if isinstance(m, dict)
                                  and str(m.get("source_id") or m.get("sourceId") or "") == str(book_id)), {})
            library = candidate.get("libraryId", candidate.get("library_id"))
            if kind == "audio":
                library = (record.get("audio_library_id")
                           or record.get("audioLibraryId") or record.get("libraryId"))
            if library is not None:
                hint = {"id": book_id, "libraryId": library}
        check = getattr(client, "discovery_book_library_status", None)
        result = check(book_id, cached=hint, fresh=fresh) if callable(check) else None
        if result not in ("allowed", "outside", "unavailable"):
            # Older test clients expose only the original Boolean contract.
            result = "allowed" if client.discovery_book_allowed(book_id) else "outside"
        if result == "outside":
            return "outside"
        if result == "unavailable":
            state = "unavailable"
    return state


def bookorbit_queue_library_allowed(item: dict, clients: Any) -> bool:
    """Refuse approvals outside the current reader's BookOrbit scope."""
    return bookorbit_queue_library_status(item, clients) == "allowed"


def watch_queue_ebook(item: dict, review: tuple[list, list, str] | None) -> object | None:
    """Validate the chosen audio and ebook against the saved watch review."""
    web = _web_server()
    if not review or not review[1] or not item or item.get('audio_only'):
        return None
    ebook = review[1][0]
    if (web.normalize_ebook_source(item.get('ebook_source')) != ebook.source
            or str(item.get('ebook_source_id') or '') != str(ebook.source_id)
            or item.get('ebook_filename') != ebook.name
            or str(item.get('ebook_source_file_id') or '') != str(ebook.source_file_id or '')):
        return None
    for audio in review[0]:
        bridge_key = web._build_bridge_key(audio.source, audio.source_id)
        if (item.get('bridge_key') == item.get('abs_id') == bridge_key
                and item.get('audio_source') == audio.source
                and str(item.get('audio_source_id') or '') == str(audio.source_id)
                and str(item.get('audio_provider_book_id') or '') == str(audio.provider_book_id or audio.source_id)
                and str(item.get('audio_provider_file_id') or '') == str(audio.provider_file_id or '')):
            return ebook
    return None


def watch_mapping_matches(book: object, item: dict) -> bool:
    """Require the persisted mapping to contain the exact reviewed pair."""
    from src.utils.ebook_sources import normalize_ebook_source
    return bool(book and book.audio_source == item.get('audio_source')
                and str(book.audio_source_id or '') == str(item.get('audio_source_id') or '')
                and str(book.audio_provider_book_id or book.audio_source_id or '') == str(item.get('audio_provider_book_id') or '')
                and str(book.audio_provider_file_id or '') == str(item.get('audio_provider_file_id') or '')
                and normalize_ebook_source(book.ebook_source) == normalize_ebook_source(item.get('ebook_source'))
                and str(book.ebook_source_id or '') == str(item.get('ebook_source_id') or '')
                and str(book.ebook_source_file_id or '') == str(item.get('ebook_source_file_id') or '')
                and (book.original_ebook_filename or book.ebook_filename) == item.get('ebook_filename'))


def finish_watch_approval(db: Any, pending: Any, item: dict, book: object, uid: int | None, clients: Any,
                          shelve_reading: Callable[[object], None] | None = None) -> bool:
    """Consume only an exact saved mapping, keeping failed shelf moves retryable.

    The approval lock covers only the revalidation and the final status change; shelf
    moves run between them. ``shelve_reading`` shelves the matched ebook for a
    Continue Reading approval (which has no watch-shelf move of its own).
    """
    def current_row():
        current = db.get_watch_suggestion(pending.action_source_id, user_id=uid)
        if (not current or current.id != pending.id or current.status != 'pending'
                or current.id != item.get('watch_review_id')):
            return None
        return current

    with db.watch_approval_lock():
        current = current_row()
        book = db.get_book(book.abs_id) if book else None
        if (not current
                or not watch_mapping_matches(book, item)
                or book.status in ('error', 'forging')
                or not book.kosync_doc_id or book.kosync_doc_id.startswith('forging_')
                or (uid is not None and not db.is_user_linked(uid, book.abs_id))):
            return False
        metadata = current.origin_metadata
        origin = current.origin
    if origin == 'shelf_watch':
        # Forge workers have no ambient reader. Use their explicitly bound clients
        # and settings rather than re-resolving the global client's credentials.
        from src.utils.user_config import global_fallback_allowed
        credentials = dict(db.get_user_credentials(uid) or {}) if uid is not None else {}
        if uid is not None:
            credentials["__allow_global_fallback__"] = global_fallback_allowed(db, db.get_user(uid))
        if not _complete_shelf_watch_approval(metadata, book=book,
                                              db=db, uid=uid, clients=clients,
                                              credentials=credentials):
            return False
    approval = {field: item.get(field) for field in (
        'bridge_key', 'audio_source', 'audio_source_id', 'audio_provider_book_id',
        'audio_provider_file_id', 'ebook_source', 'ebook_source_id', 'ebook_source_file_id', 'ebook_filename')}
    with db.watch_approval_lock():
        if not (current_row() and db.set_watch_suggestion_status(
                pending.action_source_id, 'dismissed', user_id=uid, approved=approval, expect_id=pending.id)):
            return False
    if origin == 'reading_watch' and shelve_reading is not None:
        shelve_reading(book)
    return True


def _complete_shelf_watch_approval(meta: dict, *, book: object = None, db: Any = None, uid: int | None = None,
                                   clients: Any = None, credentials: dict | None = None) -> bool:
    """Finish the recorded shelf-watch move without failing a saved mapping."""
    web = _web_server()
    if not meta:
        return False
    filename = meta.get('grimmory_filename')
    if not filename:
        return False
    try:
        if db is None:
            db, uid = web.database_service, web.get_current_user_id()
        if clients is None:
            library_client, watch_shelf, kobo_shelf = _shelf_watch_clients_for(meta)
        else:
            library_client, watch_shelf, kobo_shelf = _shelf_watch_clients_for(
                meta, clients=clients, credentials=credentials)
        source = _watch_library_key(meta.get('source_name') or 'BookLore')
        if source == 'booklore' and not kobo_shelf and shared_grimmory_shelf_configured():
            web.defer_shelf_add(db, book, uid, watch_client=library_client, watch_shelf=watch_shelf)
            return False
        if not library_client or not kobo_shelf or not library_client.is_configured():
            return False
        book_id = meta.get('grimmory_id')
        if book_id:
            # Exact provider book identity takes priority over filename.
            same_shelf = (library_client._shelf_key(watch_shelf) == library_client._shelf_key(kobo_shelf)
                          if source in ('bookorbit', 'kavita') else watch_shelf == kobo_shelf)
            if same_shelf:
                return True
            if web.defer_shelf_add(db, book, uid, watch_client=library_client, watch_shelf=watch_shelf):
                return False
            if source == 'booklore':
                added = add_grimmory_shelf_assignment(
                    db, library_client, book, book_id, kobo_shelf, uid, uid
                )
            else:
                added = library_client.add_book_id_to_shelf(book_id, kobo_shelf)
            if not added:
                web.logger.warning("Shelf-watch approval failed to add %s:%s to '%s'", source, book_id, kobo_shelf)
                return False
            if not library_client.remove_book_id_from_shelf(book_id, watch_shelf):
                web.logger.warning("Shelf-watch approval failed to remove %s:%s from '%s'", source, book_id, watch_shelf)
                return False
            return True
        return False
    except Exception as exc:
        web.logger.warning(
            "Shelf-watch approval failed for '%s': %s",
            web.sanitize_log_data(filename),
            exc,
            exc_info=True,
        )
        return False
