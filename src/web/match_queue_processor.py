"""C26 helpers extracted from web_server with no behavior change."""

from importlib import import_module

from src.services import kindle_discovery
from src.utils.audio_duration import mapping_audio_duration
from src.web.kosync_ebook_identity import hash_watch_review_ebook, same_pinned_watch_ebook

_WEB_MODULE = None

def _web_server():
    if _WEB_MODULE is not None:
        return _WEB_MODULE
    return import_module("src.web_server")


def _hash_watched_queue_ebook(item):
    return hash_watch_review_ebook(
        item.get('ebook_filename'), item.get('ebook_source'),
        item.get('ebook_source_id'), item.get('ebook_source_file_id'),
    )


def _library_check_blocks_queue_item(item, clients, *, watch=False) -> str | None:
    """Drop a confirmed outside book; retry unverified books without losing queue ownership."""
    web = _web_server()
    from src.web.shelf_watch_service import bookorbit_queue_library_status
    from src.utils.logging_utils import get_persistent_condition_logger

    state = bookorbit_queue_library_status(item, clients)
    if state == "allowed":
        return None
    key = item.get('watch_review_source_id') if watch else item.get('bridge_key')
    if state == "outside":
        if watch:
            web.logger.warning("Watch queue rejected book outside BookOrbit discovery libraries: %s", key)
        else:
            web.logger.warning("Discover queue rejected book outside BookOrbit discovery libraries: %s", key)
        return "The selected book is outside your BookOrbit discovery libraries."

    # The draining action has already removed this reader's queued items. An
    # unreadable detail is not a confirmed library change; retain exactly this
    # queue record, including its original reader and watch-approval identities.
    with web.MATCH_QUEUE_LOCK:
        queued = web._read_match_queue_unlocked()
        identity = (item.get('user_id'), item.get('bridge_key'), item.get('watch_review_source_id'))
        if not any((current.get('user_id'), current.get('bridge_key'),
                    current.get('watch_review_source_id')) == identity for current in queued):
            if not web._write_match_queue_unlocked([*queued, dict(item)]):
                web.logger.warning("BookOrbit library verification retry could not restore queue item: %s", key)
    get_persistent_condition_logger().warn(
        web.logger, f"bookorbit_queue_library_unavailable:{item.get('user_id')}:{key}",
        "BookOrbit library verification unavailable; queued item retained for retry: %s",
        key, every=1000000000,
    )
    return "BookOrbit library verification is unavailable. Retry when BookOrbit is reachable."


def _process_watch_queue_item(item, mode, forge_stage_mode=None):
    """Revalidate the originating approval in the processing reader's scope."""
    web = _web_server()
    from src.web.match_queue_store import _match_queue_scope, _match_queue_item_visible
    from src.web.shelf_watch_service import watch_queue_ebook, watch_mapping_matches, finish_watch_approval

    db = web.database_service
    uid, include_legacy = _match_queue_scope()
    key = item.get('watch_review_source_id')
    def shelve_reading(book) -> None:
        shelf_filename = book.original_ebook_filename or book.ebook_filename
        if shelf_filename and not web._is_storyteller_artifact_filename(shelf_filename):
            web._shelve_matched_ebook(shelf_filename, book.ebook_source, book.ebook_source_id,
                                      book=book, strict_selection=True)

    try:
        # The lock covers only revalidation (and finish_watch_approval's own checks);
        # onboarding downloads and hashes run unlocked so dismissals and scans proceed.
        with db.watch_approval_lock():
            if not _match_queue_item_visible(item, uid, include_legacy):
                web.logger.warning('Watch queue rejected item outside reader scope: %s', key)
                return None, "This approval is not owned by the current reader."
            uid = db._resolve_uid(uid)
            pending = db.get_watch_suggestion(key, user_id=uid)
            if (not pending or pending.status != 'pending'
                    or pending.id != item.get('watch_review_id')
                    or pending.action_source_id != key
                    or not watch_queue_ebook(item, web._watch_suggestion_review(key, enrich=False))):
                web.logger.warning('Watch queue rejected stale or changed approval: %s', key)
                return None, "The watched-book approval is stale. Review the current suggestion."
        reason = _library_check_blocks_queue_item(item, web.uc(), watch=True)
        if reason:
            return None, reason
        item = dict(item, ebook_source_path="")
        with db.watch_approval_scope():
            if mode == 'forge_only':
                _process_forge_only_queue([item], forge_stage_mode, _watch_validated=True)
                return
            # A retry after a successful mapping but failed shelf move must
            # not replace that mapping by approving a different audio candidate.
            held = db.get_book_by_ebook_source(item['ebook_source'], item['ebook_source_id'])
            if (held and held.audio_source_id
                    and str(held.ebook_source_file_id or '') == str(item.get('ebook_source_file_id') or '')
                    and not watch_mapping_matches(held, item)):
                web.logger.warning('Watch queue rejected ebook already mapped to another audiobook: %s', key)
                return None, "This ebook is already linked to another audiobook. The existing link was not changed."
            existing = db.get_book(item['bridge_key'])
            if existing is None and item['audio_source'] in web._LIBRARY_AUDIO_SOURCES:
                existing = db.get_book_by_audio_source(item['audio_source'], item['audio_source_id'])
            if existing and existing.ebook_filename:
                if not watch_mapping_matches(existing, item):
                    web.logger.warning('Watch queue rejected conflicting mapping: %s', key)
                    return None, "The existing mapping conflicts with the selected pair."
                if existing.status == 'forging':
                    return None, "This mapping is already forging. Retry when it finishes."
                if existing.status != 'error' and existing.kosync_doc_id and not existing.kosync_doc_id.startswith('forging_'):
                    web._claim_book_for_user_id(uid, existing.abs_id)
                    web._set_bookorbit_link_for_current_user(existing, existing.audio_source)
                    finish_watch_approval(db, pending, item, existing, uid, web.uc(), shelve_reading)
                    return existing, None
            # Forge completion must consume the suggestion only after the final mapping
            # is saved; persist its approval before starting a worker.
            if mode == 'forge_match' and not item.get('storyteller_uuid'):
                if existing and existing.user_id not in (None, uid):
                    web.logger.warning("Watch queue rejected forge on another reader's mapping: %s", key)
                    return
                try:
                    _process_forge_match_queue([item], _watch_validated=True)
                except Exception:
                    failed = db.get_book(item['bridge_key'])
                    if failed and failed.status == 'forging' and watch_mapping_matches(failed, item):
                        failed.status = 'error'
                        db.save_book(failed)
                    raise
                return
            processor = _process_batch_queue if mode == 'match' else _process_forge_match_queue
            book = processor([item], _watch_validated=True)
            if book:
                finish_watch_approval(db, pending, item, book, uid, web.uc(), shelve_reading)
                return book, None
            return None, "The watched-book mapping could not be saved. Review its source and existing links."
    except Exception:
        web.logger.warning('Watch queue approval failed; suggestion remains retryable: %s', key, exc_info=True)
        return None, "The watched-book approval failed. Review the suggestion and retry."


def _record_watch_forge_job(item: dict, book, job) -> bool:
    """Bind the pending approval to the actual saved Forge & Match job."""
    web = _web_server()
    db = web.database_service
    job_id = getattr(job, 'id', None)
    if job_id is not None and db.record_watch_forge(
        item['watch_review_source_id'], dict(item, watch_job_id=job_id),
        user_id=web.get_current_user_id(),
    ):
        return True
    book.status = 'error'
    db.save_book(book)
    web.logger.warning("Watch approval could not record Forge & Match job for %s", book.abs_id)
    return False


def _process_forge_only_queue(queue_items, forge_stage_mode=None, *, _watch_validated=False):
    """Background processor for the Add Book 'Forge only' action.

    Builds the Storyteller edition for each forge-eligible item (audio + a standard
    ebook) without creating a sync mapping — the same work as forge_process(), driven
    from queued items instead of a single JSON request.
    """
    web = _web_server()
    clients = web.uc()
    for item in queue_items:
        if item.get('watch_review_source_id') and not _watch_validated:
            _process_watch_queue_item(item, 'forge_only', forge_stage_mode)
            continue
        if not _watch_validated and _library_check_blocks_queue_item(item, clients):
            continue
        if item.get('audio_only'):
            web._create_audio_only_mapping_from_queue_item(item)
            continue
        audio_source = item.get('audio_source')
        if audio_source and web._normalize_text_source_type(item.get('ebook_source')) == "BookFusion" and item.get('ebook_source_id'):
            saved_book, err_msg, _err_code = web._create_or_update_bookfusion_progress_mapping(
                audio_source=audio_source,
                audio_source_id=item.get('audio_source_id') or item.get('abs_id'),
                audio_title=item.get('audio_title') or item.get('abs_title'),
                audio_cover_url=item.get('audio_cover_url') or item.get('cover_url'),
                audio_duration=web._parse_audio_duration(item.get('audio_duration') or item.get('duration')),
                audio_provider_book_id=item.get('audio_provider_book_id'),
                audio_provider_file_id=item.get('audio_provider_file_id'),
                bookfusion_id=item.get('ebook_source_id'),
                bookfusion_title=item.get('ebook_display_name') or item.get('ebook_filename'),
                storyteller_uuid=item.get('storyteller_uuid'),
            )
            if err_msg:
                web.logger.warning(
                    "Forge only skipped BookFusion link for '%s': %s",
                    web.sanitize_log_data(item.get('audio_title') or item.get('abs_title') or item.get('abs_id')),
                    err_msg,
                )
            elif saved_book:
                web._claim_book_for_user_id(web.get_current_user_id(), saved_book.abs_id)
            continue
        # Forge-only requires audio + a standard ebook (never a Storyteller edition).
        if not audio_source or item.get('storyteller_uuid') or not item.get('ebook_filename'):
            web.logger.info(
                "Forge only: skipping non-forge-eligible item '%s'",
                web.sanitize_log_data(item.get('abs_title') or item.get('abs_id')),
            )
            continue

        original_filename = (item.get('ebook_filename') or '').strip()
        source_type = web._normalize_text_source_type(item.get('ebook_source'))
        source_id = str(item.get('ebook_source_id') or '').strip()
        source_path = str(item.get('ebook_source_path') or '').strip()
        if not source_type:
            source_type = 'Booklore' if source_id else 'Local File'
        if source_type == 'Local File' and not source_path:
            resolved_path = web.find_ebook_file(original_filename)
            source_path = str(resolved_path) if resolved_path else ''
        text_item = web._build_forge_text_item(source_type, source_id, source_path, original_filename)
        if item.get('ebook_source_file_id'):
            text_item['ebook_source_file_id'] = item['ebook_source_file_id']

        if audio_source in web._LIBRARY_AUDIO_SOURCES:
            audio_source_id = (item.get('audio_source_id') or '').strip()
            abs_id = web._build_bridge_key(audio_source, audio_source_id)
        else:
            audio_source = 'ABS'
            abs_id = item.get('abs_id')
            audio_source_id = item.get('audio_source_id') or abs_id

        # Best-effort title/author for Storyteller folder naming (mirrors forge_process).
        title = item.get('audio_title') or 'Unknown'
        author = 'Unknown'
        try:
            if audio_source == 'BookLore':
                book_detail = clients.booklore_client.get_book_by_id(audio_source_id)
                if book_detail:
                    metadata = book_detail.get('metadata') or {}
                    title = metadata.get('title') or book_detail.get('title') or title
                    author = (
                        web._coerce_author_display(book_detail.get('authors'))
                        or web._coerce_author_display(metadata.get('authors'))
                        or author
                    )
            elif audio_source == 'BookOrbit':
                book_detail = clients.bookorbit_client.get_book_by_id(audio_source_id)
                if book_detail:
                    title = book_detail.get('title') or title
                    author = web._coerce_author_display(book_detail.get('authors')) or author
            else:
                item_details = clients.abs_client.get_item_details(abs_id)
                if item_details:
                    metadata = item_details.get('media', {}).get('metadata', {})
                    title = metadata.get('title') or title
                    author = metadata.get('authorName', '') or web.get_abs_author(item_details) or author
        except Exception as e:
            web.logger.warning("Forge only: metadata lookup failed for '%s': %s", web.sanitize_log_data(abs_id), e, exc_info=True)

        forge_kwargs = {}
        if audio_source in web._LIBRARY_AUDIO_SOURCES:
            forge_kwargs['audio_source'] = audio_source
            forge_kwargs['audio_source_id'] = audio_source_id
        if forge_stage_mode:
            forge_kwargs['stage_mode'] = forge_stage_mode
        try:
            web.container.forge_service().start_manual_forge(
                abs_id, text_item, title, author, **forge_kwargs, **web._client_bundle_kwargs(clients)
            )
        except Exception as e:
            web.logger.error("❌ Forge only failed for '%s': %s", web.sanitize_log_data(title), e, exc_info=True)


def _process_batch_queue(queue_items, *, _watch_validated=False, report=None):
    """Process each selected item independently; report the actual onboarding result."""
    web = _web_server()
    for item in queue_items:
        try:
            book, reason = _process_batch_item(item, _watch_validated=_watch_validated)
        except Exception:
            web.logger.exception("Batch Match failed for '%s'", web.sanitize_log_data(item.get('abs_id')))
            if _watch_validated:
                raise
            book, reason = None, "Matching failed unexpectedly. Check the selected sources and retry."
        if _watch_validated:
            return book
        if report is not None:
            state = ("rejected" if reason or not book else
                     "processing" if getattr(book, 'status', None) in ('pending', 'processing', 'forging', 'error', 'failed')
                     else "completed")
            report(item, state, reason)


def _process_batch_item(item: dict, *, _watch_validated: bool = False) -> tuple:
    """Return the saved mapping or a user-facing reason that it was not saved."""
    web = _web_server()
    from src.db.models import Book
    clients = web.uc()
    if item.get('watch_review_source_id') and not _watch_validated:
        return _process_watch_queue_item(item, 'match')
    if not _watch_validated:
        reason = _library_check_blocks_queue_item(item, clients)
        if reason:
            return None, reason
    if not item.get('audio_source'):
        # No audio: ebook-only / storyteller-only item — match only.
        saved_book = web._create_ebook_only_mapping_from_queue_item(item)
        if saved_book:
            web._shelve_saved_ebook(saved_book)
        return saved_book, None if saved_book else "Ebook mapping could not be saved. Verify the selected ebook and existing links."
    if item.get('audio_only'):
        saved_book = web._create_audio_only_mapping_from_queue_item(item)
        return saved_book, None if saved_book else "Audiobook mapping could not be saved. Verify the selected audiobook and existing links."
    audio_source = item.get('audio_source') or 'ABS'
    if web._normalize_text_source_type(item.get('ebook_source')) == "BookFusion" and item.get('ebook_source_id'):
        saved_book, err_msg, _err_code = web._create_or_update_bookfusion_progress_mapping(
            audio_source=audio_source,
            audio_source_id=item.get('audio_source_id') or item.get('abs_id'),
            audio_title=item.get('audio_title') or item.get('abs_title'),
            audio_cover_url=item.get('audio_cover_url') or item.get('cover_url'),
            audio_duration=web._parse_audio_duration(item.get('audio_duration') or item.get('duration')),
            audio_provider_book_id=item.get('audio_provider_book_id'),
            audio_provider_file_id=item.get('audio_provider_file_id'),
            bookfusion_id=item.get('ebook_source_id'),
            bookfusion_title=item.get('ebook_display_name') or item.get('ebook_filename'),
            storyteller_uuid=item.get('storyteller_uuid'),
        )
        if err_msg:
            web.logger.warning(
                "⚠️ Batch Match skipped BookFusion link for '%s': %s",
                web.sanitize_log_data(item.get('audio_title') or item.get('abs_title') or item.get('abs_id')),
                err_msg,
            )
        elif saved_book:
            web._claim_book_for_user_id(web.get_current_user_id(), saved_book.abs_id)
        return saved_book, err_msg or (None if saved_book else "BookFusion mapping could not be saved.")
    if audio_source in web._LIBRARY_AUDIO_SOURCES:
        saved_book, err_msg, _err_code = web._create_or_update_library_audio_mapping(
            audio_source=audio_source,
            audio_source_id=item.get('audio_source_id'),
            audio_title=item.get('audio_title'),
            audio_cover_url=item.get('audio_cover_url'),
            audio_duration=web._parse_audio_duration(item.get('audio_duration')),
            audio_provider_book_id=item.get('audio_provider_book_id'),
            audio_provider_file_id=item.get('audio_provider_file_id'),
            ebook_filename=item.get('ebook_filename'),
            ebook_source=item.get('ebook_source'),
            ebook_source_id=item.get('ebook_source_id'),
            storyteller_uuid=item.get('storyteller_uuid'),
            ebook_source_path=item.get('ebook_source_path'),
            ebook_source_file_id=item.get('ebook_source_file_id'),
            **({'watch_review': True} if item.get('watch_review_source_id') else {}),
        )
        if err_msg:
            web.logger.warning(
                "⚠️ Batch Match skipped %s audiobook '%s': %s",
                web._audio_source_display_name(audio_source),
                web.sanitize_log_data(item.get('audio_title') or item.get('audio_source_id')),
                err_msg,
            )
        elif saved_book:
            web._claim_book_for_user_id(web.get_current_user_id(), saved_book.abs_id)
            if audio_source == 'BookOrbit' and item.get('readalong_epub_requested'):
                web._record_readalong_intent_for_match(saved_book.abs_id)
        return saved_book, err_msg or (None if saved_book else "Library audiobook mapping could not be saved.")

    ebook_filename = item['ebook_filename']
    storyteller_uuid = item.get('storyteller_uuid', '')
    original_ebook_filename = item['ebook_filename']
    duration = item['duration']
    booklore_id = None
    watch_review = bool(item.get('watch_review_source_id'))
    kosync_doc_id = _hash_watched_queue_ebook(item) if watch_review else None
    if watch_review and not kosync_doc_id:
        web.logger.warning(
            "Batch Match skipped unavailable watched ebook for '%s' (%s:%s)",
            web.sanitize_log_data(item.get('abs_title') or item.get('abs_id')),
            item.get('ebook_source'), item.get('ebook_source_id'),
        )
        return None, "The selected watched ebook is unavailable. Review its current file and retry."

    if storyteller_uuid:
        # Storyteller Tri-Link Logic (mirrors match POST handler)
        try:
            web.logger.info(f"🔍 Batch Match: Using Storyteller Artifact '{storyteller_uuid}' for '{item['abs_title']}'")

            target_filename, _target_path = web._download_storyteller_artifact(
                storyteller_uuid,
                item.get('abs_title'),
                original_ebook_filename=ebook_filename,
                **({'strict_selection': True} if watch_review else {}),
            )
            if target_filename:
                original_ebook_filename = ebook_filename  # Preserve original (may be empty for storyteller-only)
                ebook_filename = target_filename  # Override filename (artifact or original under NO_EPUB_CACHE)

                if not watch_review:
                    kosync_doc_id = web._compute_storyteller_trilink_kosync_id(
                        original_ebook_filename,
                        target_filename,
                        "Batch Match Tri-Link",
                    )
            else:
                web.logger.warning(f"⚠️ Failed to obtain Storyteller artifact '{storyteller_uuid}' for '{item['abs_title']}', skipping")
                return None, "Storyteller could not provide the selected edition."
        except Exception as e:
            web.logger.error(f"❌ Storyteller Tri-Link failed for '{item['abs_title']}': {e}", exc_info=True)
            return None, "Storyteller edition download failed. Check the connection and retry."
    elif not watch_review:
        # Standard path: Get booklore_id if available for API-based hash computation
        if clients.booklore_client.is_configured():
            book = clients.booklore_client.find_book_by_filename(ebook_filename)
            if book:
                booklore_id = book.get('id')

        # Compute KOSync ID (Grimmory API first, filesystem fallback)
        _item_ebook_source = (item.get('ebook_source') or '').strip() or None
        kosync_doc_id = web.get_kosync_id_for_ebook(
            ebook_filename,
            item.get('ebook_source_id') if web.is_grimmory_source(_item_ebook_source) else booklore_id,
            bookorbit_id=item.get('ebook_source_id') if _item_ebook_source == 'BookOrbit' else None,
            kavita_id=item.get('ebook_source_id') if _item_ebook_source == 'Kavita' else None,
            source_path=item.get('ebook_source_path'),
            ebook_source_file_id=item.get('ebook_source_file_id'),
        )

    if not kosync_doc_id:
        web.logger.warning(f"⚠️ Could not compute KOSync ID for {web.sanitize_log_data(ebook_filename)}, skipping")
        return None, "Could not identify the ebook file. Check that the selected edition is available."

    # Hash Preservation for Batch Match: respect existing hash
    # (including manual overrides) to prevent re-match from reverting.
    current_book_entry = web.database_service.get_book(item['abs_id'])
    from src.utils.provider_ebook_files import same_ebook_selection
    same_selection = same_pinned_watch_ebook if watch_review else same_ebook_selection
    if current_book_entry and current_book_entry.kosync_doc_id and same_selection(
        current_book_entry, original_ebook_filename or ebook_filename, item.get('ebook_source'), item.get('ebook_source_id'), item.get('ebook_source_file_id'),
    ):
        web.logger.info(f"🔄 Preserving existing hash '{current_book_entry.kosync_doc_id}' for '{item['abs_id']}' instead of new hash '{kosync_doc_id}'")
        kosync_doc_id = current_book_entry.kosync_doc_id
    access = web._existing_mapping_access(
        current_book_entry,
        ebook_filename=ebook_filename,
        audio_source_id=item['abs_id'],
        storyteller_uuid=storyteller_uuid or None,
        ebook_source=item.get('ebook_source'),
        ebook_source_id=item.get('ebook_source_id'),
        ebook_source_file_id=item.get('ebook_source_file_id'),
    )
    if access == "deny":
        return None, "The existing mapping is not accessible for this selection."
    if access == "join":
        web._claim_book_for_user_id(web.get_current_user_id(), item['abs_id'])
        web._set_bookorbit_link_for_current_user(current_book_entry, "ABS")
        return current_book_entry, None

    if web._conflicting_audio_mapping(web.database_service.get_book_by_kosync_id(kosync_doc_id), item['abs_id']):
        web.logger.warning("Batch Match skipped '%s': %s", web.sanitize_log_data(item['abs_id']), web._AUDIO_MATCH_CONFLICT)
        return None, web._AUDIO_MATCH_CONFLICT

    item_details = clients.abs_client.get_item_details(item['abs_id'])
    chapters = item_details.get('media', {}).get('chapters', []) if item_details else []
    storyteller_manifest = web.ingest_storyteller_transcripts(
        item['abs_id'],
        item.get('abs_title', ''),
        chapters
    )
    transcript_source = web._storyteller_transcript_source(storyteller_uuid, storyteller_manifest)

    resolved_status = "pending"
    if current_book_entry is not None:
        web._preserve_or_reset_mapping_status(
            current_book_entry,
            kosync_doc_id=kosync_doc_id,
            ebook_filename=ebook_filename,
            audio_source_id=item['abs_id'],
            storyteller_uuid=storyteller_uuid or None,
            ebook_source=item.get('ebook_source'),
            ebook_source_id=item.get('ebook_source_id'),
        )
        resolved_status = current_book_entry.status or "pending"
        if resolved_status == "active":
            storyteller_manifest = storyteller_manifest or current_book_entry.transcript_file
            transcript_source = transcript_source or current_book_entry.transcript_source
            storyteller_uuid = storyteller_uuid or current_book_entry.storyteller_uuid

    # Create Book object and save to database service
    book = Book(
        abs_id=item['abs_id'],
        abs_title=item['abs_title'],
        audio_source="ABS",
        audio_source_id=item['abs_id'],
        audio_title=item['abs_title'],
        audio_cover_url=item.get('cover_url'),
        audio_duration=duration,
        audio_provider_book_id=item['abs_id'],
        ebook_filename=ebook_filename,
        kosync_doc_id=kosync_doc_id,
        transcript_file=storyteller_manifest,
        status=resolved_status,
        duration=duration,
        transcript_source=transcript_source,
        storyteller_uuid=storyteller_uuid or None,
        original_ebook_filename=original_ebook_filename,
        ebook_source=item.get('ebook_source'),
        ebook_source_id=item.get('ebook_source_id'),
        ebook_source_file_id=item.get('ebook_source_file_id'),
    )

    saved_book = web.database_service.save_book(book)
    if not saved_book:
        return None, "The mapping could not be saved. Verify the selected sources and existing links."
    try:
        kindle_discovery.forget_replaced_ebook(web.database_service, current_book_entry, book)
        web._claim_book_for_user_id(web.get_current_user_id(), book.abs_id)
        web._set_bookorbit_link_for_current_user(book, book.audio_source)

        # Trigger Hardcover/StoryGraph automatch in the background.
        web._enqueue_tracker_automatch(clients.sync_clients, book)

        if not str(item['abs_id']).startswith('booklore:'):
            clients.abs_client.add_to_collection(item['abs_id'], web.user_setting("ABS_COLLECTION_NAME", "Synced with KOReader"))
        shelf_filename = original_ebook_filename or ebook_filename
        if not watch_review and shelf_filename:
            web._shelve_matched_ebook(shelf_filename, item.get('ebook_source'),
                                  item.get('ebook_source_id'), book=book)
        if clients.storyteller_client.is_configured():
            if book.storyteller_uuid:
                clients.storyteller_client.add_to_collection_by_uuid(book.storyteller_uuid)

        # Auto-dismiss any pending suggestion
        web.database_service.dismiss_suggestion(item['abs_id'])
        web.database_service.dismiss_suggestion(kosync_doc_id)

        # Robust dismissal
        try:
            device_doc = web.database_service.get_kosync_doc_by_filename(ebook_filename)
            if device_doc and device_doc.document_hash != kosync_doc_id:
                 web.database_service.dismiss_suggestion(device_doc.document_hash)
        except Exception: pass
    except Exception:
        web.logger.warning("Mapping saved but a follow-up action failed for '%s'", web.sanitize_log_data(item.get('abs_id')), exc_info=True)
    return saved_book, None


def _process_forge_match_queue(queue_items, *, _watch_validated=False):
    """Background processor for the batch-match 'Forge & Match' action.

    Like _process_batch_queue but for the forge path; runs off the request thread
    via _spawn_user_background so the page redirects immediately.
    """
    web = _web_server()
    from src.db.models import Book
    clients = web.uc()
    for item in queue_items:
        if item.get('watch_review_source_id') and not _watch_validated:
            _process_watch_queue_item(item, 'forge_match')
            continue
        if not _watch_validated and _library_check_blocks_queue_item(item, clients):
            continue
        if item.get('audio_only'):
            web._create_audio_only_mapping_from_queue_item(item)
            continue
        if not item.get('audio_source'):
            # No audio: ebook-only / storyteller-only item — match only (nothing to forge).
            saved_book = web._create_ebook_only_mapping_from_queue_item(item)
            if saved_book:
                web._shelve_saved_ebook(saved_book)
            continue
        audio_source = item.get('audio_source') or 'ABS'
        storyteller_uuid = item.get('storyteller_uuid', '')
        if web._normalize_text_source_type(item.get('ebook_source')) == "BookFusion" and item.get('ebook_source_id'):
            saved_book, err_msg, _err_code = web._create_or_update_bookfusion_progress_mapping(
                audio_source=audio_source,
                audio_source_id=item.get('audio_source_id') or item.get('abs_id'),
                audio_title=item.get('audio_title') or item.get('abs_title'),
                audio_cover_url=item.get('audio_cover_url') or item.get('cover_url'),
                audio_duration=web._parse_audio_duration(item.get('audio_duration') or item.get('duration')),
                audio_provider_book_id=item.get('audio_provider_book_id'),
                audio_provider_file_id=item.get('audio_provider_file_id'),
                bookfusion_id=item.get('ebook_source_id'),
                bookfusion_title=item.get('ebook_display_name') or item.get('ebook_filename'),
                storyteller_uuid=item.get('storyteller_uuid'),
            )
            if err_msg:
                web.logger.warning(
                    "Batch Forge skipped BookFusion link for '%s': %s",
                    web.sanitize_log_data(item.get('audio_title') or item.get('abs_title') or item.get('abs_id')),
                    err_msg,
                )
            elif saved_book:
                web._claim_book_for_user_id(web.get_current_user_id(), saved_book.abs_id)
            continue

        # If Storyteller is selected, keep the current direct-match path.
        if storyteller_uuid:
            if audio_source in web._LIBRARY_AUDIO_SOURCES:
                saved_book, err_msg, _err_code = web._create_or_update_library_audio_mapping(
                    audio_source=audio_source,
                    audio_source_id=item.get('audio_source_id'),
                    audio_title=item.get('audio_title'),
                    audio_cover_url=item.get('audio_cover_url'),
                    audio_duration=web._parse_audio_duration(item.get('audio_duration')),
                    audio_provider_book_id=item.get('audio_provider_book_id'),
                    audio_provider_file_id=item.get('audio_provider_file_id'),
                    ebook_filename=item.get('ebook_filename'),
                    ebook_source=item.get('ebook_source'),
                    ebook_source_id=item.get('ebook_source_id'),
                    storyteller_uuid=storyteller_uuid,
                    ebook_source_path=item.get('ebook_source_path'),
                    ebook_source_file_id=item.get('ebook_source_file_id'),
                    **({'watch_review': True} if item.get('watch_review_source_id') else {}),
                )
                if err_msg:
                    web.logger.warning(
                        "Batch Forge skipped %s audiobook '%s': %s",
                        web._audio_source_display_name(audio_source),
                        web.sanitize_log_data(item.get('audio_title') or item.get('audio_source_id')),
                        err_msg,
                    )
                elif saved_book:
                    web._claim_book_for_user_id(web.get_current_user_id(), saved_book.abs_id)
                    if _watch_validated:
                        return saved_book
                continue

            ebook_filename = item['ebook_filename']
            original_ebook_filename = item['ebook_filename']
            duration = item['duration']
            watch_review = bool(item.get('watch_review_source_id'))
            kosync_doc_id = _hash_watched_queue_ebook(item) if watch_review else None
            if watch_review and not kosync_doc_id:
                web.logger.warning(
                    "Batch Forge skipped unavailable watched ebook for '%s' (%s:%s)",
                    web.sanitize_log_data(item.get('abs_title') or item.get('abs_id')),
                    item.get('ebook_source'), item.get('ebook_source_id'),
                )
                continue

            try:
                web.logger.info(
                    "Batch Forge: Using Storyteller Artifact '%s' for '%s'",
                    web.sanitize_log_data(storyteller_uuid),
                    web.sanitize_log_data(item.get('abs_title')),
                )

                target_filename, _target_path = web._download_storyteller_artifact(
                    storyteller_uuid,
                    item.get('abs_title'),
                    original_ebook_filename=ebook_filename,
                    **({'strict_selection': True} if watch_review else {}),
                )
                if target_filename:
                    original_ebook_filename = ebook_filename
                    ebook_filename = target_filename

                    if not watch_review:
                        kosync_doc_id = web._compute_storyteller_trilink_kosync_id(
                            original_ebook_filename,
                            target_filename,
                            "Batch Forge Tri-Link",
                        )
                else:
                    web.logger.warning(
                        "Batch Forge: Failed to obtain Storyteller artifact '%s' for '%s', skipping",
                        web.sanitize_log_data(storyteller_uuid),
                        web.sanitize_log_data(item.get('abs_title')),
                    )
                    continue
            except Exception as e:
                web.logger.error(
                    "Batch Forge: Storyteller Tri-Link failed for '%s': %s",
                    web.sanitize_log_data(item.get('abs_title')),
                    e,
                    exc_info=True,
                )
                continue

            if not kosync_doc_id:
                web.logger.warning(
                    "Batch Forge: Could not compute KOSync ID for %s, skipping",
                    web.sanitize_log_data(ebook_filename),
                )
                continue

            current_book_entry = web.database_service.get_book(item['abs_id'])
            if current_book_entry and current_book_entry.kosync_doc_id and (
                not watch_review or same_pinned_watch_ebook(
                    current_book_entry, original_ebook_filename, item.get('ebook_source'),
                    item.get('ebook_source_id'), item.get('ebook_source_file_id'),
                )
            ):
                kosync_doc_id = current_book_entry.kosync_doc_id
            access = web._existing_mapping_access(
                current_book_entry,
                ebook_filename=ebook_filename,
                audio_source_id=item['abs_id'],
                storyteller_uuid=storyteller_uuid or None,
                ebook_source=item.get('ebook_source'),
                ebook_source_id=item.get('ebook_source_id'),
                ebook_source_file_id=item.get('ebook_source_file_id'),
            )
            if access == "deny":
                continue
            if access == "join":
                web._claim_book_for_user_id(web.get_current_user_id(), item['abs_id'])
                web._set_bookorbit_link_for_current_user(current_book_entry, "ABS")
                if _watch_validated:
                    return current_book_entry
                continue

            item_details = clients.abs_client.get_item_details(item['abs_id'])
            chapters = item_details.get('media', {}).get('chapters', []) if item_details else []
            storyteller_manifest = web.ingest_storyteller_transcripts(
                item['abs_id'],
                item.get('abs_title', ''),
                chapters
            )
            transcript_source = web._storyteller_transcript_source(storyteller_uuid, storyteller_manifest)

            book = Book(
                abs_id=item['abs_id'],
                abs_title=item['abs_title'],
                audio_source="ABS",
                audio_source_id=item['abs_id'],
                audio_title=item['abs_title'],
                audio_cover_url=item.get('cover_url'),
                audio_duration=duration,
                audio_provider_book_id=item['abs_id'],
                ebook_filename=ebook_filename,
                kosync_doc_id=kosync_doc_id,
                transcript_file=storyteller_manifest,
                status="pending",
                duration=duration,
                transcript_source=transcript_source,
                storyteller_uuid=storyteller_uuid or None,
                original_ebook_filename=original_ebook_filename,
                ebook_source=item.get('ebook_source'),
                ebook_source_id=item.get('ebook_source_id'),
                ebook_source_file_id=item.get('ebook_source_file_id'),
            )

            saved_book = web.database_service.save_book(book)
            if watch_review and not saved_book:
                continue
            kindle_discovery.forget_replaced_ebook(web.database_service, current_book_entry, book)
            web._claim_book_for_user_id(web.get_current_user_id(), book.abs_id)
            web._set_bookorbit_link_for_current_user(book, book.audio_source)

            web._enqueue_tracker_automatch(clients.sync_clients, book)

            if not str(item['abs_id']).startswith('booklore:'):
                clients.abs_client.add_to_collection(item['abs_id'], web.user_setting("ABS_COLLECTION_NAME", "Synced with KOReader"))
            shelf_filename = original_ebook_filename or ebook_filename
            if not watch_review and shelf_filename:
                web._shelve_matched_ebook(
                    shelf_filename, item.get('ebook_source'), item.get('ebook_source_id'), book=book,
                )
            if clients.storyteller_client.is_configured() and book.storyteller_uuid:
                clients.storyteller_client.add_to_collection_by_uuid(book.storyteller_uuid)

            web.database_service.dismiss_suggestion(item['abs_id'])
            web.database_service.dismiss_suggestion(kosync_doc_id)

            try:
                device_doc = web.database_service.get_kosync_doc_by_filename(ebook_filename)
                if device_doc and device_doc.document_hash != kosync_doc_id:
                    web.database_service.dismiss_suggestion(device_doc.document_hash)
            except Exception:
                pass
            if _watch_validated:
                return saved_book
            continue

        original_filename = (item.get('ebook_filename') or '').strip()
        if not original_filename:
            web.logger.warning(
                "Batch Forge skipped '%s': missing ebook filename",
                web.sanitize_log_data(item.get('audio_title') or item.get('abs_title') or item.get('abs_id')),
            )
            continue

        source_type = web._normalize_text_source_type(item.get('ebook_source'))
        source_id = str(item.get('ebook_source_id') or '').strip()
        source_path = str(item.get('ebook_source_path') or '').strip()

        if not source_type:
            if source_id:
                source_type = 'Booklore'
            else:
                source_type = 'Local File'
        if source_type == 'Local File' and not source_path:
            resolved_path = web.find_ebook_file(original_filename)
            source_path = str(resolved_path) if resolved_path else ''

        if source_type in ('ABS', 'Booklore', 'BookOrbit', 'Kavita', 'CWA') and not source_id:
            web.logger.warning(
                "Batch Forge skipped '%s': missing source id for source type '%s'",
                web.sanitize_log_data(item.get('audio_title') or item.get('abs_title') or item.get('abs_id')),
                web.sanitize_log_data(source_type),
            )
            continue
        if source_type == 'Local File' and not source_path:
            web.logger.warning(
                "Batch Forge skipped '%s': local file path unavailable",
                web.sanitize_log_data(item.get('audio_title') or item.get('abs_title') or item.get('abs_id')),
            )
            continue

        text_item = web._build_forge_text_item(source_type, source_id, source_path, original_filename)
        if item.get('ebook_source_file_id'):
            text_item['ebook_source_file_id'] = item['ebook_source_file_id']
        if item.get('watch_review_source_id'):
            kosync_doc_id = _hash_watched_queue_ebook(item)
            if not kosync_doc_id:
                web.logger.warning(
                    "Batch Forge skipped unavailable watched ebook for '%s' (%s:%s)",
                    web.sanitize_log_data(item.get('abs_title') or item.get('abs_id')),
                    item.get('ebook_source'), item.get('ebook_source_id'),
                )
                continue
        else:
            initial_booklore_id = source_id if text_item.get('source') == 'Booklore' else None
            kosync_doc_id = web.get_kosync_id_for_ebook(
                original_filename,
                initial_booklore_id,
                bookorbit_id=source_id if text_item.get('source') == 'BookOrbit' else None,
                kavita_id=source_id if text_item.get('source') == 'Kavita' else None,
                ebook_source_file_id=item.get('ebook_source_file_id'),
                source_path=source_path,
            )
        if not kosync_doc_id:
            web.logger.warning(
                "Batch Forge: Could not compute KOSync ID for '%s', continuing with forge fallback hash",
                web.sanitize_log_data(original_filename),
            )

        audio_duration = web._parse_audio_duration(item.get('audio_duration'))
        if audio_duration is None:
            audio_duration = web._parse_audio_duration(item.get('duration'))

        if audio_source in web._LIBRARY_AUDIO_SOURCES:
            audio_source_id = (item.get('audio_source_id') or '').strip()
            forge_id = web._build_bridge_key(audio_source, audio_source_id)
            if not forge_id:
                web.logger.warning(
                    "Batch Forge skipped '%s': missing %s source id",
                    web.sanitize_log_data(item.get('audio_title') or item.get('abs_title') or item.get('abs_id')),
                    web._audio_source_display_name(audio_source),
                )
                continue

            if not web._may_replace_mapping(forge_id):
                continue
            forge_title = item.get('audio_title') or item.get('abs_title') or web.Path(original_filename).stem
            audio_duration = mapping_audio_duration(audio_duration, audio_source, audio_source_id,
                                                    lambda: web.uc().bookorbit_client)
            book = Book(
                abs_id=forge_id,
                abs_title=forge_title,
                ebook_filename=original_filename,
                original_ebook_filename=original_filename,
                kosync_doc_id=kosync_doc_id or f"forging_{forge_id}",
                status="forging",
                duration=audio_duration or 0.0,
                audio_source=audio_source,
                audio_source_id=audio_source_id,
                audio_provider_book_id=item.get('audio_provider_book_id') or audio_source_id,
                audio_provider_file_id=item.get('audio_provider_file_id'),
                audio_title=forge_title,
                audio_cover_url=item.get('audio_cover_url') or item.get('cover_url'),
                audio_duration=audio_duration,
                ebook_source=item.get('ebook_source'),
                ebook_source_id=item.get('ebook_source_id'),
                ebook_source_file_id=item.get('ebook_source_file_id'),
            )
            saved_book = web.database_service.save_book(book)
            if item.get('watch_review_source_id') and not saved_book:
                continue
            web._claim_book_for_user_id(web.get_current_user_id(), book.abs_id)
            web._set_bookorbit_link_for_current_user(book, book.audio_source)
            # Phase 6b: read-along generation needs a finished alignment map, which
            # doesn't exist until this forge completes, so only the intent is
            # recorded here -- ForgeService._maybe_generate_readalong_epub consumes
            # it from the post-forge completion hook. BookOrbit-audio only (the
            # queue item is already gated to that; re-check here too since this
            # branch also covers BookLore).
            if audio_source == 'BookOrbit' and item.get('readalong_epub_requested'):
                web.database_service.set_readalong_epub_requested(forge_id, True)
            job = web._record_forge_match_job(forge_id, progress=0.02, last_error="Queued Forge & Match")
            if item.get('watch_review_source_id') and not _record_watch_forge_job(item, book, job):
                continue

            web.container.forge_service().start_auto_forge_match(
                abs_id=forge_id,
                text_item=text_item,
                title=forge_title,
                author=None,
                original_filename=original_filename,
                original_hash=kosync_doc_id,
                audio_source=audio_source,
                audio_source_id=audio_source_id,
                **web._client_bundle_kwargs(clients),
            )
        else:
            forge_id = item.get('abs_id')
            if not forge_id:
                web.logger.warning(
                    "Batch Forge skipped '%s': missing ABS id",
                    web.sanitize_log_data(item.get('audio_title') or item.get('abs_title')),
                )
                continue

            if not web._may_replace_mapping(forge_id):
                continue
            forge_title = item.get('abs_title') or item.get('audio_title') or forge_id
            book = Book(
                abs_id=forge_id,
                abs_title=forge_title,
                ebook_filename=original_filename,
                original_ebook_filename=original_filename,
                kosync_doc_id=kosync_doc_id or f"forging_{forge_id}",
                status="forging",
                duration=audio_duration or 0.0,
                audio_source='ABS',
                audio_source_id=forge_id,
                audio_provider_book_id=item.get('audio_provider_book_id') or forge_id,
                audio_provider_file_id=item.get('audio_provider_file_id'),
                audio_title=forge_title,
                audio_cover_url=item.get('audio_cover_url') or item.get('cover_url'),
                audio_duration=audio_duration,
                ebook_source=item.get('ebook_source'),
                ebook_source_id=item.get('ebook_source_id'),
                ebook_source_file_id=item.get('ebook_source_file_id'),
            )
            saved_book = web.database_service.save_book(book)
            if item.get('watch_review_source_id') and not saved_book:
                continue
            web._claim_book_for_user_id(web.get_current_user_id(), book.abs_id)
            web._set_bookorbit_link_for_current_user(book, book.audio_source)
            job = web._record_forge_match_job(forge_id, progress=0.02, last_error="Queued Forge & Match")
            if item.get('watch_review_source_id') and not _record_watch_forge_job(item, book, job):
                continue

            web.container.forge_service().start_auto_forge_match(
                abs_id=forge_id,
                text_item=text_item,
                title=forge_title,
                author=None,
                original_filename=original_filename,
                original_hash=kosync_doc_id,
                **web._client_bundle_kwargs(clients),
            )

        web.database_service.dismiss_suggestion(forge_id)
        if kosync_doc_id:
            web.database_service.dismiss_suggestion(kosync_doc_id)
