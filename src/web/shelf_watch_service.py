"""C20 helpers extracted from web_server with no behavior change."""

from importlib import import_module

_WEB_MODULE = None

def _web_server():
    if _WEB_MODULE is not None:
        return _WEB_MODULE
    return import_module("src.web_server")


def _shelf_watch_clients_for(meta: dict):
    """Resolve (library_client, watch_shelf, kobo_shelf) for a shelf-watch
    suggestion based on its origin source (Grimmory vs BookOrbit)."""
    web = _web_server()
    source = (meta or {}).get('source_name') or 'BookLore'
    clients = web.uc()
    if source == 'BookOrbit':
        return (
            clients.bookorbit_client,
            (web.os.environ.get('BOOKORBIT_SHELF_WATCH_NAME') or '').strip() or 'Up Next',
            (web.user_setting('BOOKORBIT_SHELF_NAME', 'Kobo') or '').strip() or 'Kobo',
        )
    if source == 'Kavita':
        return (
            clients.kavita_client,
            (web.os.environ.get('KAVITA_SHELF_WATCH_NAME') or '').strip() or 'Up Next',
            (web.user_setting('KAVITA_COLLECTION_NAME', 'BookBridge') or '').strip() or 'BookBridge',
        )
    return (
        clients.booklore_client,
        (web.os.environ.get('BOOKLORE_SHELF_WATCH_NAME') or '').strip() or 'Up Next',
        (web.user_setting('BOOKLORE_SHELF_NAME', 'Kobo') or '').strip() or 'Kobo',
    )


def _queue_item_shelf_watch_metadata(item: dict) -> "dict | None":
    """Detach shelf-watch origin metadata before mapping helpers dismiss it."""
    web = _web_server()
    keys = []
    for raw_key in (item.get('bridge_key'), item.get('abs_id')):
        key = str(raw_key or '').strip()
        if key and key not in keys:
            keys.append(key)

    for key in keys:
        try:
            pending = web.database_service.get_pending_suggestion(key, user_id=web.get_current_user_id())
        except Exception as exc:
            web.logger.warning("Shelf-watch approval lookup failed for '%s': %s", key, exc, exc_info=True)
            continue
        if pending and getattr(pending, 'origin', None) == 'shelf_watch':
            metadata = pending.origin_metadata or {}
            if not isinstance(metadata, dict):
                return None
            if _is_other_book_in_watched_library(item, metadata):
                web.logger.info(
                    "Shelf-watch approval: queued ebook %s:%s is not the watched book %s; leaving '%s' on the shelf",
                    item.get('ebook_source'), item.get('ebook_source_id'),
                    metadata.get('grimmory_id'), web.sanitize_log_data(metadata.get('grimmory_filename') or ''),
                )
                return None
            return dict(metadata)
    return None


def _watch_library_key(source: str) -> str:
    """Grimmory's ebook cards say 'Grimmory'/'Booklore'; its watch metadata says 'BookLore'."""
    key = str(source or '').strip().lower()
    return 'booklore' if key == 'grimmory' else key


def _is_other_book_in_watched_library(item: dict, metadata: dict) -> bool:
    """True when the queued ebook is a different book from the watched book's own library.

    A copy from another library (a BookFusion edition, say) still completes the
    watch, but a second book from the same library is a different pairing.
    """
    watched_id = str(metadata.get('grimmory_id') or '').strip()
    queued_id = str(item.get('ebook_source_id') or '').strip()
    if not watched_id or not queued_id:
        return False
    same_library = (_watch_library_key(item.get('ebook_source'))
                    == _watch_library_key(metadata.get('source_name') or 'BookLore'))
    return same_library and queued_id != watched_id


def _watch_suggestion_review(source_id: str) -> "tuple[list, list, str] | None":
    """Return the acting reader's saved candidates and exact watched ebook."""
    web = _web_server()
    from src.utils.provider_ebook_files import ebook_files, provider_book_detail, select_ebook_file

    pending = web.database_service.get_pending_suggestion(source_id, user_id=web.get_current_user_id())
    if not pending or getattr(pending, 'origin', None) not in ('shelf_watch', 'reading_watch'):
        return None
    metadata = pending.origin_metadata
    matches = pending.matches
    if not isinstance(metadata, dict) or not isinstance(matches, list):
        return None
    audiobooks = []
    for match in matches:
        if not isinstance(match, dict):
            return None
        audio_source = match.get('audio_source')
        audio_id = match.get('audio_source_id')
        if audio_source not in ('ABS', 'BookLore', 'BookOrbit') or not audio_id:
            return None
        title = match.get('audio_title') or (pending.title if web._build_bridge_key(audio_source, audio_id) == source_id else None) or str(audio_id)
        audiobooks.append(web.AudioResult(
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
        ))
    if not any(web._build_bridge_key(ab.source, ab.source_id) == source_id for ab in audiobooks):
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
                    ebooks.append(web.EbookResult(
                        selected['filename'], title=title,
                        authors=web._coerce_author_display(detail.get('authors') or book_metadata.get('authors')),
                        language=detail.get('language') or book_metadata.get('language'),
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
                ebooks.append(web.EbookResult(
                    selected['fileName'], title=title,
                    authors=selected.get('authors'), language=selected.get('language'),
                    source=source, source_id=book_id, source_file_id=selected.get('file_id'),
                    watch_only_ebook=True,
                ))
    return audiobooks, ebooks, title.lower()


def _complete_shelf_watch_approval(meta: dict, *, remove_only: bool = False, book=None) -> bool:
    """Finish the recorded shelf-watch move without failing a saved mapping."""
    web = _web_server()
    if not meta:
        return False
    filename = meta.get('grimmory_filename')
    if not filename:
        return False
    try:
        library_client, watch_shelf, kobo_shelf = _shelf_watch_clients_for(meta)
        if not library_client or not library_client.is_configured():
            return False
        source = _watch_library_key(meta.get('source_name') or 'BookLore')
        book_id = meta.get('grimmory_id')
        if book_id:
            # Exact provider book identity takes priority over filename.
            same_shelf = (library_client._shelf_key(watch_shelf) == library_client._shelf_key(kobo_shelf)
                          if source in ('bookorbit', 'kavita') else watch_shelf == kobo_shelf)
            if same_shelf:
                return True
            if not remove_only and not web.defer_shelf_add(web.database_service, book, web.get_current_user_id()):
                if not library_client.add_book_id_to_shelf(book_id, kobo_shelf):
                    web.logger.warning("Shelf-watch approval failed to add %s:%s to '%s'", source, book_id, kobo_shelf)
                    return False
            if not library_client.remove_book_id_from_shelf(book_id, watch_shelf):
                web.logger.warning("Shelf-watch approval failed to remove %s:%s from '%s'", source, book_id, watch_shelf)
                return False
            return True
        if source == 'kavita':
            return False
        if watch_shelf == kobo_shelf:
            return True
        if remove_only or web.defer_shelf_add(web.database_service, book, web.get_current_user_id()):
            success = library_client.remove_from_shelf(filename, watch_shelf)
            action = f"remove from '{watch_shelf}'"
        else:
            success = library_client.move_between_shelves(filename, watch_shelf, kobo_shelf)
            action = f"move from '{watch_shelf}' to '{kobo_shelf}'"
        if success is False:
            web.logger.warning(
                "Shelf-watch approval failed to %s for '%s'",
                action,
                web.sanitize_log_data(filename),
            )
            return False
        return True
    except Exception as exc:
        web.logger.warning(
            "Shelf-watch approval failed for '%s': %s",
            web.sanitize_log_data(filename),
            exc,
            exc_info=True,
        )
        return False
