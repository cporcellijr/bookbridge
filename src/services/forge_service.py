import logging
import threading
import shutil
import tempfile
import time
import os
import html
import uuid
from pathlib import Path
from urllib.parse import urljoin
import requests

from src.services.aligned_shelf import defer_shelf_add, add_grimmory_shelf_assignment, shared_grimmory_shelf_configured
from src.services.audio_cache_ownership import remove_owned, valid_cache_id
from src.utils.user_config import resolve_setting
from src.services.alignment_service import ingest_storyteller_transcripts
from src.services.transcription_preflight import metadata_duration, record_preflight
from src.utils.cache_paths import safe_library_path
from src.utils.file_transfers import copy_file_to_path, hardlink_file_to_path
from src.utils.storyteller_transcript import StorytellerTranscript
from src.utils.transcriber import AudioRejected
from src.utils.transcription_providers import ebook_language_hint

logger = logging.getLogger(__name__)
AUDIO_EXTENSIONS = {'.mp3', '.m4b', '.m4a', '.flac', '.ogg', '.opus', '.wma', '.wav', '.aac'}


def _extract_series_from_abs_meta(metadata: dict, booklore_mode: bool = False) -> tuple:
    """Return (series_name, series_sequence) from ABS or BookLore metadata dict."""
    if not isinstance(metadata, dict):
        return None, None
    if booklore_mode:
        name = (metadata.get("seriesName") or "").strip() or None
        raw_seq = metadata.get("seriesNumber") or metadata.get("seriesSequence")
    else:
        series_list = metadata.get("series") or []
        if isinstance(series_list, list) and series_list:
            first = series_list[0]
            name = (first.get("name") if isinstance(first, dict) else str(first)).strip() or None
            raw_seq = first.get("sequence") if isinstance(first, dict) else None
        else:
            name = (metadata.get("seriesName") or "").strip() or None
            raw_seq = None
    sequence = None
    if raw_seq is not None:
        try:
            sequence = float(raw_seq)
        except (TypeError, ValueError):
            pass
    return name, sequence
DEFAULT_STAGE_MODE = "cleanup"
HARDLINK_STAGE_MODE = "hardlink"
VALID_STAGE_MODES = {DEFAULT_STAGE_MODE, HARDLINK_STAGE_MODE}

class ForgeService:
    def __init__(self, database_service, abs_client, booklore_client, storyteller_client, library_service, ebook_parser, transcriber, alignment_service, bookorbit_client=None, kavita_client=None, sync_clients=None):
        self.database_service = database_service
        self.abs_client = abs_client
        self.booklore_client = booklore_client
        self.bookorbit_client = bookorbit_client
        self.kavita_client = kavita_client
        self.sync_clients = sync_clients
        self.storyteller_client = storyteller_client
        self.library_service = library_service
        self.ebook_parser = ebook_parser
        self.transcriber = transcriber
        self.alignment_service = alignment_service
        self.active_tasks = set()
        self.lock = threading.Lock()
        self.readalong_epub_worker = None
        self.readalong_generation_admitter = None
        self.readalong_generation_releaser = None
        
        # Load environment variables
        self.ABS_API_TOKEN = os.environ.get("ABS_KEY")
        self.ABS_API_URL = os.environ.get("ABS_SERVER")
        self.ABS_AUDIO_ROOT = Path(os.environ.get("AUDIOBOOKS_DIR", "/audiobooks"))
        self.storyteller_cleanup_grace_seconds = self._safe_int_env("STORYTELLER_CLEANUP_GRACE_SECONDS", 120)
        self.storyteller_recovery_max_wait_seconds = self._safe_int_env("STORYTELLER_RECOVERY_MAX_WAIT_MINUTES", 360) * 60
        self.storyteller_recovery_poll_interval_seconds = max(
            30, self._safe_int_env("STORYTELLER_RECOVERY_POLL_INTERVAL_MINUTES", 2) * 60
        )

    @staticmethod
    def safe_folder_name(name: str) -> str:
        invalid = '<>:"/\\|?*'
        name = html.escape(str(name).strip())[:150]
        for c in invalid:
            name = name.replace(c, '_')
        return name.strip() or "Unknown"

    @staticmethod
    def _safe_int_env(name: str, default: int) -> int:
        raw = os.environ.get(name, str(default))
        try:
            return max(0, int(raw))
        except Exception:
            return default

    @staticmethod
    def _local_source_path(text_item, context: str = "Forge") -> Path | None:
        """Return the payload's local ebook path, contained to the library roots.

        The path travels in a client-supplied forge payload, so it is confined to
        BOOKS_DIR / EXTRA_EBOOK_DIRS / the epub cache before anything reads it.
        Returns None when absent or outside those roots.
        """
        if not isinstance(text_item, dict):
            return None
        raw = str(text_item.get('path') or "").strip()
        if not raw:
            return None
        if "://" in raw:
            # A provider download_url (CWA), not a local file — never a staging source.
            return None
        safe_path = safe_library_path(raw)
        if safe_path is None:
            logger.warning(
                "%s: refused local source outside the configured library roots: %s",
                context,
                raw,
            )
            return None
        # A directory or special file inside a root is still not a stageable source.
        # A missing path is left to the caller's own exists() check so its
        # "Local file not found" diagnostic is preserved.
        if safe_path.exists() and not safe_path.is_file():
            logger.warning(
                "%s: refused local source that is not a regular file: %s",
                context,
                raw,
            )
            return None
        return safe_path

    @staticmethod
    def _safe_resolve(path: Path) -> Path:
        try:
            return path.resolve()
        except Exception:
            return path

    @staticmethod
    def _normalize_stage_mode(stage_mode: str) -> str:
        normalized = str(stage_mode or DEFAULT_STAGE_MODE).strip().lower()
        if normalized not in VALID_STAGE_MODES:
            return DEFAULT_STAGE_MODE
        return normalized

    @staticmethod
    def _normalize_text_source(source: str) -> str:
        normalized = str(source or "").strip()
        if not normalized:
            return ""

        source_map = {
            "grimmory": "Booklore",
            "booklore": "Booklore",
            "bookorbit": "BookOrbit",
            "kavita": "Kavita",
            "abs": "ABS",
            "cwa": "CWA",
            "local file": "Local File",
        }
        return source_map.get(normalized.lower(), normalized)

    def _for_client_bundle(self, client_bundle=None):
        """Return a worker service using the supplied per-user clients.

        Forge work runs in background threads. Rather than mutating this global
        singleton for each request, create a lightweight service that shares the
        durable collaborators and active task set while using the request user's
        API/sync clients.
        """
        if client_bundle is None:
            return self

        worker = ForgeService(
            database_service=self.database_service,
            abs_client=getattr(client_bundle, "abs_client", self.abs_client),
            booklore_client=getattr(client_bundle, "booklore_client", self.booklore_client),
            storyteller_client=getattr(client_bundle, "storyteller_client", self.storyteller_client),
            library_service=getattr(client_bundle, "library_service", self.library_service) or self.library_service,
            ebook_parser=self.ebook_parser,
            transcriber=self.transcriber,
            alignment_service=self.alignment_service,
            bookorbit_client=getattr(client_bundle, "bookorbit_client", self.bookorbit_client),
            kavita_client=getattr(client_bundle, "kavita_client", self.kavita_client),
            sync_clients=getattr(client_bundle, "sync_clients", self.sync_clients),
        )
        worker._watch_user_id = getattr(client_bundle, "user_id", None)
        worker.active_tasks = self.active_tasks
        worker.lock = self.lock
        worker.readalong_epub_worker = self.readalong_epub_worker
        worker.readalong_generation_admitter = self.readalong_generation_admitter
        worker.readalong_generation_releaser = self.readalong_generation_releaser
        worker.ABS_API_TOKEN = getattr(worker.abs_client, "token", self.ABS_API_TOKEN)
        worker.ABS_API_URL = getattr(worker.abs_client, "base_url", self.ABS_API_URL)
        return worker

    def _finish_watch_forge_approval(self, abs_id: str, book, job_id: int | None, shelf_filename: str) -> bool:
        """Return whether this Forge job originated from an explicit watch approval.

        Only that job and its reader may finish it. A later ordinary Forge job
        on the same catalog pair must not inherit an old failed approval.
        """
        from src.web.shelf_watch_service import finish_watch_approval, watch_mapping_matches
        rows = self.database_service.get_watch_forge_suggestions(abs_id)
        if job_id is None:
            return False
        rows = [row for row in rows if row.origin_metadata['watch_forge'].get('watch_job_id') == job_id]
        if not rows:
            return False
        from src.db.models import JOB_KIND_ALIGNMENT
        latest = self.database_service.get_latest_job(abs_id, kind=JOB_KIND_ALIGNMENT)
        if latest is None or latest.id != job_id:
            return True
        worker_uid = getattr(self, '_watch_user_id', None)
        if worker_uid is None:
            worker_uid = self.database_service._default_user_id()
        for row in rows:
            item = row.origin_metadata['watch_forge']
            if (book and row.user_id == worker_uid
                    and (book.user_id is None or book.user_id == worker_uid)
                    and watch_mapping_matches(book, item)):
                finish_watch_approval(self.database_service, row, item, book, worker_uid, self,
                                      lambda matched: self._shelve_forged_ebook(matched, shelf_filename))
        return True

    def _shelve_forged_ebook(self, book, shelf_filename: str) -> None:
        """Add the forged book's ebook to the Kobo shelf on whichever library
        hosts it (BookOrbit or Grimmory), skipping unconfigured clients."""
        ebook_source = (getattr(book, 'ebook_source', None) or '').strip().lower() if book else ''
        # The shelf name resolves per-user from each client's own credentials (the
        # forge worker holds the matching user's bundle), so the book lands on that
        # user's destination shelf rather than the global one.
        if ebook_source == 'bookorbit':
            if self.bookorbit_client and self.bookorbit_client.is_configured():
                ebook_source_id = getattr(book, 'ebook_source_id', None)
                if ebook_source_id and hasattr(self.bookorbit_client, 'add_book_id_to_shelf'):
                    added = self.bookorbit_client.add_book_id_to_shelf(ebook_source_id)
                else:
                    added = self.bookorbit_client.add_to_shelf(shelf_filename)
                if added is False:
                    logger.warning(
                        "Auto-Forge: failed to add '%s' to the BookOrbit shelf",
                        shelf_filename,
                    )
        elif ebook_source == 'kavita':
            if self.kavita_client and self.kavita_client.is_configured():
                ebook_source_id = getattr(book, 'ebook_source_id', None)
                if ebook_source_id:
                    added = self.kavita_client.add_book_id_to_shelf(ebook_source_id)
                else:
                    added = self.kavita_client.add_to_shelf(shelf_filename)
                if added is False:
                    logger.warning(
                        "Auto-Forge: failed to add '%s' to the Kavita collection",
                        shelf_filename,
                    )
        elif self.booklore_client and self.booklore_client.is_configured():
            client = self.booklore_client
            shelf = (resolve_setting(client._creds, "BOOKLORE_SHELF_NAME", "") or "").strip()
            uid = getattr(book, 'user_id', None)
            shared = shared_grimmory_shelf_configured()
            if (shelf or shared) and defer_shelf_add(self.database_service, book, uid):
                return
            if not shelf:
                return
            source_id = getattr(book, "ebook_source_id", None)
            if source_id:
                added = add_grimmory_shelf_assignment(self.database_service, client, book, source_id, shelf, uid, uid)
            else:
                added = client.add_to_shelf(shelf_filename, shelf)
            if added is False:
                logger.warning(
                    "Auto-Forge: failed to add '%s' to the Grimmory shelf",
                    shelf_filename,
                )

    def _automatch_progress_trackers(self, book) -> None:
        """Run Hardcover/StoryGraph auto-match after a successful forge,
        mirroring the regular match path in web_server."""
        try:
            sync_clients = dict(self.sync_clients) if self.sync_clients else {}
        except Exception:
            return
        hardcover = sync_clients.get('Hardcover')
        if hardcover and hardcover.is_configured():
            try:
                hardcover._automatch_hardcover(book)
            except Exception as e:
                logger.warning(f"Auto-Forge: Hardcover automatch failed for '{book.abs_id}': {e}", exc_info=True)
        storygraph = sync_clients.get('StoryGraph')
        if storygraph and storygraph.is_configured():
            try:
                storygraph._automatch_storygraph(book)
            except Exception as e:
                logger.warning(f"Auto-Forge: StoryGraph automatch failed for '{book.abs_id}': {e}", exc_info=True)
        goodreads = sync_clients.get('Goodreads')
        if goodreads and goodreads.is_configured():
            try:
                goodreads._automatch(book)
            except Exception as e:
                logger.warning("Auto-Forge: Goodreads automatch failed for '%s': %s", book.abs_id, e, exc_info=True)
        fable = sync_clients.get('Fable')
        if fable and fable.is_configured():
            try:
                fable._automatch(book)
            except Exception as e:
                logger.warning("Auto-Forge: Fable automatch failed for '%s': %s", book.abs_id, e, exc_info=True)

    def generate_readalong_if_requested(self, book) -> None:
        """Start read-along generation for ``book`` if it was matched with that
        request, and consume the request.

        The single dispatcher for both ways a book finishes aligning: this
        service's own forge completion, and ``SyncManager``'s background
        alignment job, which is the Storyteller-free Match All path. See
        ``_maybe_generate_readalong_epub``.
        """
        self._maybe_generate_readalong_epub(book)

    def _maybe_generate_readalong_epub(self, book) -> None:
        """Fire read-along EPUB generation if `book` was queued with that intent.

        Generation needs a
        finished alignment map, which does not exist at match time, so a new match
        only records an intent (``Book.readalong_epub_requested``) and this
        post-forge hook is where it actually fires. The intent lives in a DB
        column rather than in-memory state specifically because forging can take
        a long time and the container can restart in between match and forge
        completion; ``consume_readalong_epub_intent`` reads and clears it in the
        same atomic UPDATE, so it fires **exactly once** -- a later re-forge of
        the same book (manual re-forge, a restart-triggered resume) never
        regenerates from a stale flag, regardless of whether generation itself
        goes on to succeed or fail.

        Never lets a problem here reach the caller: this runs from
        ``_run_forge_match_completion`` right after the forge's own DB write, and
        a read-along failure must never be mistaken for the forge itself failing,
        nor touch the mapping the forge just built (see
        ``_readalong_epub_worker``'s own docstring for that guarantee -- this
        method is a thin, user-scoped dispatcher onto it, not a second
        implementation).

        The actual work is handed to its own daemon thread rather than run
        inline: this method is called from inside ``_auto_forge_background_task``
        before its ``finally`` clears ``self.active_tasks`` and removes the temp
        staging dir, and read-along generation can take minutes (the same reason
        the interactive dashboard action is async). Blocking here would leave the
        book showing as "still forging" long after it is actually active.

        User-scoped: this executes on ForgeService's own worker thread (started
        by a plain ``threading.Thread`` in ``_auto_forge_background_task``),
        which -- like every plain thread in this codebase -- starts with no
        ambient contextvars, regardless of whether the forge was triggered from
        a request or from a queued background batch (CLAUDE.md failure mode #5;
        confirmed by reading the call chain rather than assumed: neither
        ``start_auto_forge_match`` nor ``_spawn_user_background`` copies
        contextvars across the thread boundary they each introduce). BookOrbit
        credentials are per-user, so ``book.user_id`` -- set via
        ``_claim_book_for_user_id`` at queue time, long before forging started --
        is the only reliable source for which user's clients/credentials to bind
        for the duration of the call, mirroring
        ``ClientPoller._run_shelf_watch_for_user``'s own copy of this pattern.
        """
        abs_id = getattr(book, "abs_id", None)
        if not abs_id or not self.database_service:
            return

        admit = self.readalong_generation_admitter
        release = self.readalong_generation_releaser
        if admit is None or release is None:
            logger.error(
                "Read-along EPUB: runtime admission callbacks are not configured for '%s'",
                abs_id,
            )
            return
        if not admit(abs_id):
            logger.info("Read-along EPUB: generation already active for '%s'; skipping duplicate post-forge request", abs_id)
            return

        try:
            if not self.database_service.consume_readalong_epub_intent(abs_id):
                release(abs_id)
                return
        except Exception as e:
            logger.error(
                "Read-along EPUB: could not read/consume generation intent for '%s': %s",
                abs_id, e, exc_info=True,
            )
            release(abs_id)
            return

        if getattr(book, "audio_source", None) != "BookOrbit":
            # Shouldn't happen -- the intent is only ever recorded for a
            # BookOrbit-audio queue item -- but the book row can change between
            # match and forge completion, so refuse rather than generate against
            # the wrong audio source.
            logger.warning(
                "Read-along EPUB: intent found for '%s' but audio_source is '%s', not BookOrbit; skipping",
                abs_id, getattr(book, "audio_source", None),
            )
            release(abs_id)
            return

        align_method = None
        try:
            align_method = self.database_service.get_alignment_method(abs_id)
        except Exception as e:
            logger.warning(
                "Read-along EPUB: could not read alignment method for '%s': %s", abs_id, e, exc_info=True,
            )
        if (align_method or "") not in ("ctc", "lexical", "lexical_timed"):
            logger.info(
                "Read-along EPUB: skipping '%s' -- forge produced alignment method '%s', not eligible",
                abs_id, align_method or "none",
            )
            release(abs_id)
            return

        logger.info("📖 Read-along EPUB: generation intent consumed for '%s'; starting", abs_id)

        job_id = None
        try:
            from src.db.models import Job, JOB_KIND_READALONG
            # Must carry the read-along kind. Untagged it defaults to
            # 'alignment', which breaks this row twice over: a normal sync's
            # _promote_alignment_backed_book would mark it complete without the
            # worker ever running, and the worker's own kind-scoped
            # update_latest_job calls would not find it, so its real progress
            # and failures would silently no-op.
            job = self.database_service.save_job(
                Job(
                    abs_id=abs_id, last_attempt=time.time(), retry_count=0,
                    progress=0.0, last_error=None, kind=JOB_KIND_READALONG,
                )
            )
            # Keep the row id so progress writes stay bound to this attempt.
            job_id = getattr(job, "id", None)
        except Exception as e:
            logger.warning(
                "Read-along EPUB: could not record a job row for '%s'; proceeding without status tracking: %s",
                abs_id, e, exc_info=True,
            )

        user_id = getattr(book, "user_id", None)
        try:
            threading.Thread(
                target=self._run_readalong_epub_after_forge,
                args=(abs_id, user_id, job_id),
                daemon=True,
                name=f"readalong-epub-{abs_id}",
            ).start()
        except Exception as e:
            if job_id is not None:
                try:
                    self.database_service.update_job_by_id(
                        job_id, last_error=f"Read-along generation failed to start: {e}",
                    )
                except Exception as update_error:
                    logger.debug("Read-along: could not record start failure for '%s': %s", abs_id, update_error)
            release(abs_id)
            logger.error(
                "Read-along EPUB: could not start generation for '%s': %s",
                abs_id, e, exc_info=True,
            )

    def _run_readalong_epub_after_forge(self, abs_id: str, user_id, job_id=None) -> None:
        """Worker thread body: bind the owning user's context, then run the
        existing Phase 6a worker. See ``_maybe_generate_readalong_epub`` for why
        this needs its own thread and its own ambient-context binding.

        ``job_id`` is forwarded straight through to ``_readalong_epub_worker``;
        it is ``None`` when
        ``_maybe_generate_readalong_epub``'s own best-effort ``save_job`` call
        failed, in which case the worker skips every job-state write rather
        than guessing at an ambiguous "latest" row."""
        uid_token = None
        creds_token = None
        worker_started = False

        def _mark_failure(message: str) -> None:
            if job_id is None:
                return
            try:
                self.database_service.update_job_by_id(job_id, last_error=message)
            except Exception as update_error:
                logger.debug("Read-along: could not record worker failure for '%s': %s", abs_id, update_error)

        try:
            from src.utils.user_context import (
                set_current_user_id, reset_current_user_id,
                set_current_user_credentials, reset_current_user_credentials,
            )
            if user_id is not None:
                try:
                    uid_token = set_current_user_id(user_id)
                except Exception as e:
                    logger.debug("Read-along EPUB: could not bind ambient user id for '%s': %s", abs_id, e)
                try:
                    from src.utils.user_config import _ALLOW_GLOBAL_FALLBACK_KEY, global_fallback_allowed
                    creds = dict(self.database_service.get_user_credentials(user_id) or {})
                    user = self.database_service.get_user(user_id)
                    creds[_ALLOW_GLOBAL_FALLBACK_KEY] = global_fallback_allowed(self.database_service, user)
                    creds_token = set_current_user_credentials(creds)
                except Exception as e:
                    logger.debug("Read-along EPUB: could not bind ambient credentials for '%s': %s", abs_id, e)
            else:
                logger.warning(
                    "Read-along EPUB: '%s' has no owning user_id; generation will run against "
                    "the global/admin client bundle",
                    abs_id,
                )

            worker = self.readalong_epub_worker
            if worker is None:
                logger.error(
                    "Read-along EPUB: runtime worker callback is not configured for '%s'",
                    abs_id,
                )
                _mark_failure("Read-along generation worker is not configured")
                return
            worker_started = True
            worker(abs_id, job_id)
        except Exception as e:
            logger.error(
                "❌ Read-along EPUB: post-forge generation failed for '%s': %s", abs_id, e, exc_info=True,
            )
            _mark_failure(f"Unexpected error: {e}")
        finally:
            release = self.readalong_generation_releaser
            # The web worker owns the reservation once handed the job. This
            # wrapper only owns cleanup before handoff.
            if not worker_started and release is not None:
                release(abs_id)
            elif not worker_started:
                logger.error(
                    "Read-along EPUB: runtime release callback is not configured for '%s'",
                    abs_id,
                )
            if creds_token is not None:
                reset_current_user_credentials(creds_token)
            if uid_token is not None:
                reset_current_user_id(uid_token)

    def _update_forge_match_job(self, abs_id: str, progress: float = None, last_error: str = None) -> None:
        """Best-effort durable progress marker for Forge & Match waits."""
        if not abs_id or not self.database_service:
            return
        updates = {"last_attempt": time.time()}
        if progress is not None:
            updates["progress"] = max(0.0, min(float(progress), 1.0))
        if last_error is not None:
            updates["last_error"] = last_error
        try:
            from src.db.models import Job, JOB_KIND_ALIGNMENT
            updated = self.database_service.update_latest_job(abs_id, kind=JOB_KIND_ALIGNMENT, **updates)
            if not updated:
                self.database_service.save_job(
                    Job(
                        abs_id=abs_id,
                        last_attempt=updates["last_attempt"],
                        retry_count=0,
                        last_error=last_error,
                        progress=updates.get("progress", 0.0),
                    )
                )
        except Exception as exc:
            logger.debug("Auto-Forge: failed to update job state for '%s': %s", abs_id, exc)

    def _persist_forge_match_storyteller_uuid(self, abs_id: str, book_uuid: str) -> None:
        """Persist Storyteller UUID once upload succeeds, before long processing waits."""
        if not abs_id or not book_uuid or not self.database_service:
            return
        try:
            book = self.database_service.get_book(abs_id)
            if book:
                book.storyteller_uuid = book_uuid
                book.status = "forging"
                self.database_service.save_book(book)
        except Exception as exc:
            logger.debug("Auto-Forge: failed to persist Storyteller UUID for '%s': %s", abs_id, exc)

    def _stage_local_file(self, src_path: Path, dest_path: Path, stage_mode: str, context: str) -> str:
        src_path = Path(src_path)
        dest_path = Path(dest_path)
        normalized_mode = self._normalize_stage_mode(stage_mode)

        if not src_path.exists():
            raise FileNotFoundError(f"Source file not found: {src_path}")

        dest_path.parent.mkdir(parents=True, exist_ok=True)

        if dest_path.exists():
            try:
                if dest_path.samefile(src_path):
                    logger.debug(f"{context}: Staged file already in place: '{dest_path}'")
                    return "existing"
            except Exception:
                pass

        # Both modes stage beside the destination and replace it only on success, so
        # a failed re-stage leaves the previously staged file usable.
        if normalized_mode == HARDLINK_STAGE_MODE:
            try:
                hardlink_file_to_path(src_path, dest_path)
                logger.info(f"{context}: Hardlinked local source '{src_path.name}'")
                return HARDLINK_STAGE_MODE
            except Exception as link_err:
                logger.warning(
                    f"{context}: Hardlink failed for '{src_path}' -> '{dest_path}' ({link_err}); "
                    "falling back to copy",
                    exc_info=True
                )

        copy_file_to_path(src_path, dest_path)
        logger.info(f"{context}: Copied local source '{src_path.name}'")
        return "copy"

    def _stage_provider_ebook(self, client, book_id, text_item, output_path, fallback_filename=None):
        file_id = text_item.get("ebook_source_file_id")
        if file_id:
            filename = self._extract_original_filename(text_item, fallback_filename)
            return client.download_ebook_to_path(book_id, filename, output_path, ebook_file_id=file_id)
        if client is self.bookorbit_client:
            return client.download_ebook_to_path(book_id, None, output_path)
        content = client.download_book(book_id)
        if not content:
            return False
        output_path.write_bytes(content)
        return True

    @staticmethod
    def _extract_original_filename(text_item, fallback_filename=None):
        """
        Resolve the user's source EPUB filename from forge payload data.
        """
        if not isinstance(text_item, dict):
            return fallback_filename

        original_name = (
            text_item.get('original_ebook_filename')
            or text_item.get('ebook_filename')
            or text_item.get('filename')
        )
        return original_name or fallback_filename

    @staticmethod
    def _storyteller_link_ready(link_info) -> bool:
        """Return True when Storyteller reports a linked asset with a usable filepath."""
        if not isinstance(link_info, dict):
            return False

        filepath = str(link_info.get("filepath") or "").strip()
        missing = link_info.get("missing", 0)
        try:
            missing_flag = int(missing or 0) != 0
        except Exception:
            missing_flag = bool(missing)

        return bool(filepath) and not missing_flag

    def _get_storyteller_processing_state(self, st_client, book_uuid: str):
        """
        Return (details, ready, reason) for processing trigger readiness.

        A book is considered ready only when Storyteller exposes it via
        /api/v2/books/{uuid} and both the ebook and audiobook links are present.
        """
        if not book_uuid or not hasattr(st_client, "get_book_details"):
            return None, False, "details_unavailable"

        try:
            details = st_client.get_book_details(book_uuid)
        except Exception as details_err:
            logger.debug(f"Forge: get_book_details failed for {book_uuid}: {details_err}")
            return None, False, "details_error"

        if not isinstance(details, dict):
            return None, False, "not_visible"

        if not self._storyteller_link_ready(details.get("ebook")):
            return details, False, "ebook_unlinked"

        if not self._storyteller_link_ready(details.get("audiobook")):
            return details, False, "audiobook_unlinked"

        return details, True, "ready"

    @staticmethod
    def _normalize_storyteller_readaloud_state(details) -> dict:
        """Extract completion/error state from Storyteller book details."""
        readaloud = details.get("readaloud") if isinstance(details, dict) else None
        if not isinstance(readaloud, dict):
            readaloud = {}

        status = readaloud.get("status")
        aligned_at = details.get("alignedAt") if isinstance(details, dict) else None
        current_stage = readaloud.get("currentStage")
        stage_progress = readaloud.get("stageProgress")

        return {
            "status": status,
            "aligned": status == "ALIGNED" and bool(aligned_at),
            "errored": status == "ERROR",
            "aligned_at": aligned_at,
            "current_stage": current_stage,
            "stage_progress": stage_progress,
        }

    def _poll_auto_forge_completion(
        self,
        st_client,
        book_uuid: str,
        title: str,
        chapters: list,
        epub_cache: Path,
        processing_triggered: bool,
        poll_count: int,
    ):
        """
        Execute one completion-poll cycle for auto-forge.
        UUID is always known (pre-generated before TUS upload).
        """
        completion_method = None

        details, processing_ready, processing_state = self._get_storyteller_processing_state(
            st_client, book_uuid
        )
        readaloud_state = self._normalize_storyteller_readaloud_state(details)

        if not processing_triggered and processing_ready:
            try:
                st_client.trigger_processing(book_uuid)
                processing_triggered = True
            except Exception as trigger_err:
                logger.debug(f"Auto-Forge: trigger retry failed for {book_uuid}: {trigger_err}")
        elif not processing_triggered and poll_count % 4 == 0:
            logger.debug(
                f"Auto-Forge: delaying processing trigger for {book_uuid} "
                f"(Storyteller state={processing_state})"
            )

        if readaloud_state["errored"]:
            logger.warning(
                "Auto-Forge: Storyteller reported ERROR for %s (stage=%s progress=%s alignedAt=%s)",
                book_uuid,
                readaloud_state["current_stage"],
                readaloud_state["stage_progress"],
                readaloud_state["aligned_at"],
            )
        elif readaloud_state["aligned"]:
            completion_method = "storyteller_aligned"
        elif poll_count % 4 == 0:
            logger.info(
                "Auto-Forge: waiting for Storyteller alignment for %s "
                "(status=%s stage=%s progress=%s alignedAt=%s)",
                book_uuid,
                readaloud_state["status"],
                readaloud_state["current_stage"],
                readaloud_state["stage_progress"],
                readaloud_state["aligned_at"],
            )

        return {
            "processing_triggered": processing_triggered,
            "completion_method": completion_method,
            "readaloud_status": readaloud_state["status"],
            "aligned_at": readaloud_state["aligned_at"],
            "terminal_error": readaloud_state["errored"],
            "terminal_error_reason": "readaloud_error" if readaloud_state["errored"] else None,
            "storyteller_title": details.get("title") if isinstance(details, dict) else None,
        }

    def _copy_audio_files(self, abs_id: str, dest_folder: Path, stage_mode: str = DEFAULT_STAGE_MODE):
        """Copy audiobook files from ABS - Book Linker version"""
        normalized_stage_mode = self._normalize_stage_mode(stage_mode)
        try:
            item = self.abs_client.get_item_details(abs_id) or {}
            audio_files = item.get("media", {}).get("audioFiles", [])
            if not audio_files:
                logger.warning(f"⚠️ No audio files found for ABS '{abs_id}'")
                return False

            dest_folder.mkdir(parents=True, exist_ok=True)
            copied = 0

            for f in audio_files:
                meta = f.get("metadata", {})
                full_path = meta.get("path", "")
                filename = meta.get("filename", "")

                src_path = None
                # 1. Try exact path (rarely works across containers)
                if full_path and Path(full_path).exists():
                    src_path = Path(full_path)

                # 2. Smart Suffix Matching
                if not src_path and full_path:
                    parts = Path(full_path).parts
                    for i in range(4, 0, -1):
                        if len(parts) < i: continue
                        suffix = Path(*parts[-i:])
                        candidate = self.ABS_AUDIO_ROOT / suffix
                        if candidate.exists():
                            src_path = candidate
                            break

                # 3. Filename fallback
                if not src_path and filename:
                    matches = list(self.ABS_AUDIO_ROOT.glob(f"**/{filename}"))
                    if matches:
                        src_path = matches[0]

                if src_path and src_path.exists():
                    self._stage_local_file(
                        src_path=src_path,
                        dest_path=dest_folder / src_path.name,
                        stage_mode=normalized_stage_mode,
                        context="Forge audio",
                    )
                    copied += 1
                else:
                    # 4. API Download Fallback
                    logger.info(f"⚡ Local file not found, downloading via API: '{filename}'")
                    stream_url = (
                        f"{self.abs_client.base_url}/api/items/{abs_id}/file/{f.get('ino')}"
                        f"?token={self.abs_client.token}"
                    )
                    dest_path = dest_folder / filename
                    # Use the ABS Client
                    if self.abs_client.download_file(stream_url, dest_path):
                        copied += 1
                    else:
                        logger.error(f"❌ Could not find or download audio file: '{filename}'")
            
            if copied == len(audio_files):
                return True
            else:
                logger.error(f"❌ Forge Strict Check Failed: Expected {len(audio_files)} files, copied {copied} — Aborting")
                return False
        except Exception as e:
            logger.error(f"❌ Failed to copy ABS '{abs_id}': {e}", exc_info=True)
            return False

    def _iter_booklore_audio_candidates(self, book_detail) -> list[dict]:
        if not isinstance(book_detail, dict):
            return []

        candidates = []
        for entry in [book_detail.get("primaryFile")]:
            if isinstance(entry, dict):
                candidates.append(entry)

        for key in ("bookFiles", "alternativeFormats", "supplementaryFiles"):
            entries = book_detail.get(key) or []
            if isinstance(entries, list):
                candidates.extend(entry for entry in entries if isinstance(entry, dict))

        audio_candidates = []
        for candidate in candidates:
            file_name = str(candidate.get("fileName") or candidate.get("filename") or "").strip()
            file_path = str(candidate.get("filePath") or candidate.get("filepath") or "").strip()
            suffix = Path(file_name or file_path).suffix.lower()
            book_type = str(candidate.get("bookType") or "").upper()
            if book_type != "AUDIOBOOK" and suffix not in AUDIO_EXTENSIONS:
                continue
            audio_candidates.append(
                {
                    **candidate,
                    "fileName": file_name,
                    "filePath": file_path,
                }
            )
        return audio_candidates

    def _resolve_booklore_local_path(self, file_info: dict) -> Path | None:
        if not isinstance(file_info, dict):
            return None

        raw_path = str(file_info.get("filePath") or file_info.get("filepath") or "").strip()
        file_name = str(file_info.get("fileName") or file_info.get("filename") or "").strip()

        if raw_path:
            candidate = Path(raw_path)
            if candidate.exists():
                return candidate

            parts = Path(raw_path).parts
            for i in range(4, 0, -1):
                if len(parts) < i:
                    continue
                suffix = Path(*parts[-i:])
                candidate = self.ABS_AUDIO_ROOT / suffix
                if candidate.exists():
                    return candidate

        if file_name:
            matches = list(self.ABS_AUDIO_ROOT.glob(f"**/{Path(file_name).name}"))
            if matches:
                return matches[0]

        return None

    def _resolve_booklore_local_audio_files(self, book_id: str, info: dict) -> list[dict]:
        book_detail = self.booklore_client.get_book_by_id(book_id)
        candidates = self._iter_booklore_audio_candidates(book_detail)
        resolved = []
        seen = set()

        for candidate in candidates:
            local_path = self._resolve_booklore_local_path(candidate)
            if not local_path:
                continue

            resolved_path = self._safe_resolve(local_path)
            if resolved_path in seen:
                continue
            seen.add(resolved_path)

            resolved.append(
                {
                    **candidate,
                    "local_path": local_path,
                    "resolved_name": Path(local_path).name,
                }
            )

        return resolved

    @staticmethod
    def _track_sort_key(idx: int, track: dict):
        raw_index = track.get("index")
        if isinstance(raw_index, int):
            return (raw_index, idx)
        return (idx, idx)

    def _stage_booklore_local_file(self, src_path: Path, dest_path: Path, stage_mode: str) -> str:
        result = self._stage_local_file(src_path, dest_path, stage_mode, "Grimmory audio")
        if result == HARDLINK_STAGE_MODE:
            logger.info("Grimmory audio: staged local file via hardlink '%s' -> '%s'", src_path.name, dest_path.name)
        elif result == "copy":
            logger.info("Grimmory audio: staged local file via copy '%s' -> '%s'", src_path.name, dest_path.name)
        else:
            logger.info("Grimmory audio: staged local file already present '%s'", dest_path.name)
        return result

    def _copy_booklore_audio_files(self, book_id: str, dest_folder: Path, stage_mode: str = DEFAULT_STAGE_MODE) -> bool:
        """Stage audiobook tracks from Grimmory into dest_folder."""
        def infer_ext(track: dict, info: dict) -> str:
            allowed = {"mp3", "m4a", "m4b", "flac", "ogg", "opus", "aac", "wav"}
            raw_ext = str(track.get("extension") or track.get("ext") or "").lower().strip().lstrip(".")
            if raw_ext in allowed:
                return raw_ext
            file_name = str(track.get("fileName") or "").strip()
            if "." in file_name:
                from_name = file_name.rsplit(".", 1)[-1].lower().lstrip(".")
                if from_name in allowed:
                    return from_name
            mime = str(track.get("mimeType") or info.get("mimeType") or info.get("contentType") or "").lower()
            codec = str(track.get("codec") or info.get("codec") or "").lower()
            descriptor = f"{mime} {codec}"
            if "mp3" in descriptor or "mpeg" in descriptor:
                return "mp3"
            if any(token in descriptor for token in ("mp4", "m4a", "m4b", "aac", "mp4a")):
                return "m4b"
            return "mp3"

        try:
            normalized_stage_mode = self._normalize_stage_mode(stage_mode)
            info = self.booklore_client.get_audiobook_info(book_id)
            if not info:
                logger.warning(f"No audiobook info found for Grimmory book '{book_id}'")
                return False

            logger.debug(f"Grimmory audiobook info keys for '{book_id}': {list(info.keys())}")
            tracks = info.get("tracks") or []
            track_mode = "tracks"
            if not tracks:
                chapters = info.get("chapters") or []
                if chapters:
                    # Chapter markers are not guaranteed to map 1:1 to stream indexes.
                    # Use a single-stream fallback when tracks are missing.
                    tracks = [
                        {
                            "index": 0,
                            "title": "Audiobook",
                            "codec": info.get("codec"),
                            "mimeType": info.get("mimeType") or info.get("contentType"),
                            "extension": infer_ext({}, info),
                        }
                    ]
                    track_mode = "chapter_markers_single_stream"
            if not tracks:
                logger.warning(
                    f"No audio tracks found for Grimmory book '{book_id}' "
                    f"(info keys: {list(info.keys())})"
                )
                return False
            logger.info(
                f"Grimmory audio mode for '{book_id}': {track_mode} ({len(tracks)} stream item(s))"
            )

            dest_folder.mkdir(parents=True, exist_ok=True)
            local_files = self._resolve_booklore_local_audio_files(book_id, info)
            book_detail = self.booklore_client.get_book_by_id(book_id, allow_refresh=False)
            local_candidate_count = len(self._iter_booklore_audio_candidates(book_detail))

            if local_files:
                should_use_single_stream_local = (
                    track_mode == "chapter_markers_single_stream"
                    or local_candidate_count == 1
                    or (len(local_files) == 1 and len(tracks) <= 1)
                )
                if should_use_single_stream_local:
                    local_file = local_files[0]
                    local_path = Path(local_file["local_path"])
                    ext = local_path.suffix.lstrip(".").lower() or infer_ext({}, info)
                    dest_path = dest_folder / f"track_000.{ext}"
                    logger.info("Grimmory audio: using single-stream local file '%s'", local_path.name)
                    self._stage_booklore_local_file(local_path, dest_path, normalized_stage_mode)
                    return True

                track_names_present = all(
                    str(track.get("fileName") or track.get("filename") or "").strip()
                    for track in tracks
                )
                if track_names_present:
                    by_name = {}
                    by_name_lower = {}
                    for local_file in local_files:
                        for name in {
                            str(local_file.get("fileName") or "").strip(),
                            str(local_file.get("resolved_name") or "").strip(),
                        }:
                            if not name:
                                continue
                            by_name.setdefault(name, local_file)
                            by_name_lower.setdefault(name.lower(), local_file)

                    matched_files = []
                    used_paths = set()
                    ordered_tracks = sorted(enumerate(tracks), key=lambda item: self._track_sort_key(item[0], item[1]))
                    for _, track in ordered_tracks:
                        track_name = str(track.get("fileName") or track.get("filename") or "").strip()
                        local_file = by_name.get(track_name) or by_name_lower.get(track_name.lower())
                        local_path = Path(local_file["local_path"]) if local_file else None
                        resolved_key = self._safe_resolve(local_path) if local_path else None
                        if not local_file or resolved_key in used_paths:
                            matched_files = []
                            break
                        used_paths.add(resolved_key)
                        matched_files.append((track, local_file))

                    if matched_files and len(matched_files) == len(tracks):
                        logger.info("Grimmory audio: using filename-based local track mapping")
                        for idx, (track, local_file) in enumerate(matched_files):
                            local_path = Path(local_file["local_path"])
                            ext = local_path.suffix.lstrip(".").lower() or infer_ext(track, info)
                            dest_path = dest_folder / f"track_{idx:03d}.{ext}"
                            self._stage_booklore_local_file(local_path, dest_path, normalized_stage_mode)
                        return True

                if len(local_files) == len(tracks):
                    logger.info("Grimmory audio: using positional track mapping")
                    ordered_tracks = [track for _, track in sorted(
                        enumerate(tracks), key=lambda item: self._track_sort_key(item[0], item[1])
                    )]
                    ordered_local_files = sorted(
                        local_files,
                        key=lambda item: str(
                            item.get("fileName") or item.get("resolved_name") or ""
                        ).lower(),
                    )
                    for idx, (track, local_file) in enumerate(zip(ordered_tracks, ordered_local_files)):
                        local_path = Path(local_file["local_path"])
                        ext = local_path.suffix.lstrip(".").lower() or infer_ext(track, info)
                        dest_path = dest_folder / f"track_{idx:03d}.{ext}"
                        self._stage_booklore_local_file(local_path, dest_path, normalized_stage_mode)
                    return True

                logger.info(
                    "Grimmory audio: local resolution incomplete, falling back to download "
                    "(resolved=%s expected=%s)",
                    len(local_files),
                    len(tracks),
                )

            downloaded = 0

            for idx, track in enumerate(tracks):
                ext = infer_ext(track, info)
                dest_path = dest_folder / f"track_{idx:03d}.{ext}"

                if track_mode == "chapter_markers_single_stream":
                    # For single M4B files with only chapter markers, the Grimmory
                    # /track/{index}/stream endpoint uses the M4B's container stream
                    # index, where stream 0 is often the cover art (mjpeg), not the
                    # audio. Download the whole file instead.
                    logger.info(
                        f"Grimmory audio (single-file): downloading whole file -> '{dest_path.name}'"
                    )
                    if self.booklore_client.download_book_to_path(
                        book_id, dest_path,
                        expected_size=int(info.get("totalSizeBytes") or 0),
                    ):
                        downloaded += 1
                    else:
                        logger.error(
                            f"Failed to download Grimmory whole-file audio for book '{book_id}'"
                        )
                else:
                    download_index = track.get("index") if isinstance(track.get("index"), int) else idx
                    logger.info(
                        f"Grimmory audio: downloading stream index {download_index} -> '{dest_path.name}'"
                    )
                    if self.booklore_client.download_audiobook_track(book_id, download_index, dest_path):
                        downloaded += 1
                    else:
                        logger.error(
                            f"Failed to download Grimmory track index {download_index} for book '{book_id}'"
                        )

            if downloaded == len(tracks):
                logger.info(f"Grimmory audio: downloaded all {downloaded} tracks for book '{book_id}'")
                return True
            else:
                logger.error(
                    f"Grimmory audio: expected {len(tracks)} tracks, downloaded {downloaded} — Aborting"
                )
                return False
        except Exception as e:
            logger.error(f"Failed to copy Grimmory audio for book '{book_id}': {e}", exc_info=True)
            return False

    def _copy_bookorbit_audio_files(self, book_id: str, dest_folder: Path, stage_mode: str = DEFAULT_STAGE_MODE) -> bool:
        """Stage audiobook tracks from BookOrbit into dest_folder.

        Each BookOrbit track is its own file with a per-file download endpoint,
        so this is far simpler than the Grimmory stream-index dance: stage from
        the shared /books mount when the file resolves locally, else download.
        """
        if not self.bookorbit_client:
            return False
        try:
            normalized_stage_mode = self._normalize_stage_mode(stage_mode)
            info = self.bookorbit_client.get_audiobook_info(book_id)
            tracks = (info or {}).get("tracks") or []
            if not tracks:
                logger.warning(f"No audio tracks found for BookOrbit book '{book_id}'")
                return False

            dest_folder.mkdir(parents=True, exist_ok=True)
            staged = 0
            for idx, track in enumerate(tracks):
                ext = str(track.get("format") or "mp3").strip().lstrip(".") or "mp3"
                dest_path = dest_folder / f"track_{idx:03d}.{ext}"

                local_candidate = str(track.get("absolute_path") or "").strip()
                local_path = Path(local_candidate) if local_candidate else None
                if local_path and local_path.is_file():
                    self._stage_local_file(local_path, dest_path, normalized_stage_mode, "BookOrbit audio")
                    staged += 1
                    continue

                logger.info(f"BookOrbit audio: downloading file {track.get('id')} -> '{dest_path.name}'")
                if self.bookorbit_client.download_file_to_path(track.get("id"), dest_path):
                    staged += 1
                else:
                    logger.error(
                        f"Failed to download BookOrbit file {track.get('id')} for book '{book_id}'"
                    )

            if staged == len(tracks):
                logger.info(f"BookOrbit audio: staged all {staged} track(s) for book '{book_id}'")
                return True
            logger.error(f"BookOrbit audio: expected {len(tracks)} tracks, staged {staged} — Aborting")
            return False
        except Exception as e:
            logger.error(f"Failed to copy BookOrbit audio for book '{book_id}': {e}", exc_info=True)
            return False

    @staticmethod
    def _collect_audio_files(root_dir) -> list[Path]:
        if not root_dir:
            return []
        root_dir = Path(root_dir)
        if not root_dir.exists():
            return []
        audio_files = []
        for candidate in sorted(root_dir.rglob("*")):
            if candidate.is_file() and candidate.suffix.lower() in AUDIO_EXTENSIONS:
                audio_files.append(candidate)
        return audio_files

    @staticmethod
    def _build_local_audio_inputs(audio_files: list[Path]) -> list[dict]:
        return [
            {
                "local_path": str(path),
                "ext": path.suffix.lstrip("."),
            }
            for path in audio_files
        ]

    @property
    def _whisper_source_root(self) -> Path:
        return self.ebook_parser.epub_cache_dir / "whisper_source_audio"

    def _whisper_source_cache(self, audio_source: str | None, audio_source_id: str | None) -> Path | None:
        """Where a library provider's audio is kept for the Whisper fallback.

        None for ABS audio and for an id that is not one plain folder name of its own.
        """
        if audio_source not in ("BookLore", "BookOrbit") or not valid_cache_id(audio_source_id):
            return None
        # BookOrbit cache keys are namespaced so they can't collide with a
        # same-numbered Grimmory book; legacy Grimmory keys stay bare.
        cache_key = str(audio_source_id)
        if audio_source == "BookOrbit":
            cache_key = f"bookorbit_{cache_key}"
        elif cache_key.lower().startswith("bookorbit_"):
            return None
        return self._whisper_source_root / cache_key

    def _known_audio_seconds(self, book, item_details, audio_source, audio_source_id) -> float | None:
        """The runtime the audio must cover, or None when the library reports none.

        The stored runtime can be wrong or out of date. When every track the provider lists
        has a length and they add up to less, that total is what complete audio measures.
        """
        known = metadata_duration(book, item_details) if book else None
        client, key, per_second = {
            "BookLore": (self.booklore_client, "durationMs", 1000),
            "BookOrbit": (self.bookorbit_client, "duration_seconds", 1),
        }.get(audio_source, (None, "", 1))
        if not known or not client or not audio_source_id:
            return known
        try:
            tracks = (client.get_audiobook_info(audio_source_id) or {}).get("tracks") or []
            lengths = [float(track.get(key) or 0) / per_second for track in tracks]
        except Exception:
            logger.warning("Auto-Forge: could not read the track lengths of the audiobook", exc_info=True)
            return known
        if not lengths or not min(lengths) > 0 or not sum(lengths) < known:
            return known
        logger.info("Auto-Forge: stored runtime is %.0fs but the %d listed track(s) add up to %.0fs; "
                    "checking the audio against the tracks", known, len(lengths), sum(lengths))
        return sum(lengths)

    def _get_whisper_audio_inputs(
        self,
        course_dir: Path,
        abs_id: str,
        audio_source: str | None,
        audio_source_id: str | None,
    ) -> list[dict]:
        staged_audio = self._collect_audio_files(course_dir)
        if staged_audio:
            logger.info("Auto-Forge: Whisper fallback using staged source audio")
            return self._build_local_audio_inputs(staged_audio)

        if audio_source in ("BookLore", "BookOrbit") and audio_source_id:
            source_label = "Grimmory" if audio_source == "BookLore" else "BookOrbit"
            cache_root = self._whisper_source_cache(audio_source, audio_source_id)
            if not cache_root:
                logger.warning("Auto-Forge: refused %s audio id '%s': not a usable folder name",
                               source_label, audio_source_id)
                return []
            cache_root.mkdir(parents=True, exist_ok=True)
            cached_audio = self._collect_audio_files(cache_root)
            if not cached_audio:
                if audio_source == "BookLore":
                    copied = self._copy_booklore_audio_files(audio_source_id, cache_root, stage_mode=DEFAULT_STAGE_MODE)
                else:
                    copied = self._copy_bookorbit_audio_files(audio_source_id, cache_root, stage_mode=DEFAULT_STAGE_MODE)
                if not copied:
                    # The next try would take the tracks that did arrive for the whole book.
                    remove_owned(cache_root, self._whisper_source_root, direct_child=True)
                    return []
                cached_audio = self._collect_audio_files(cache_root)
            if cached_audio:
                logger.info("Auto-Forge: Whisper fallback using %s audio source", source_label)
                return self._build_local_audio_inputs(cached_audio)
            return []

        logger.info("Auto-Forge: Whisper fallback using ABS audio source")
        return self.abs_client.get_audio_files(abs_id) or []

    def start_manual_forge(
        self,
        abs_id,
        text_item,
        title,
        author,
        audio_source: str = None,
        audio_source_id: str = None,
        stage_mode: str = DEFAULT_STAGE_MODE,
        client_bundle=None,
    ):
        """
        Start manual forge process in background thread.
        """
        normalized_stage_mode = self._normalize_stage_mode(stage_mode)
        thread_kwargs = {}
        thread_options = {}
        if audio_source:
            thread_options["audio_source"] = audio_source
        if audio_source_id:
            thread_options["audio_source_id"] = audio_source_id
        if normalized_stage_mode != DEFAULT_STAGE_MODE:
            thread_options["stage_mode"] = normalized_stage_mode
        if thread_options:
            thread_kwargs["kwargs"] = thread_options
        worker = self._for_client_bundle(client_bundle)
        thread = threading.Thread(
            target=worker._forge_background_task,
            args=(abs_id, text_item, title, author),
            daemon=True,
            **thread_kwargs
        )
        thread.start()

    def _forge_background_task(
        self,
        abs_id,
        text_item,
        title,
        author,
        audio_source: str = None,
        audio_source_id: str = None,
        stage_mode: str = DEFAULT_STAGE_MODE,
    ):
        """
        Background thread: stage files locally, upload to Storyteller via TUS,
        trigger processing, extract alignment.
        """
        logger.info(f"🔨 Forge: Starting background task for '{title}'")
        stage_mode = self._normalize_stage_mode(stage_mode)
        logger.info(f"Forge: Staging mode '{stage_mode}'")

        with self.lock:
            self.active_tasks.add(title)

        temp_dir = None
        try:
            st_client = self.storyteller_client
            if not st_client or not st_client.is_configured():
                logger.info(f"Forge: Storyteller is not configured; skipping '{title}'")
                return

            safe_title = self.safe_folder_name(title) if title else "Unknown"
            temp_dir = Path(tempfile.mkdtemp(prefix=".forge_tus_"))

            # Step 1: Copy audio files to temp staging dir
            if audio_source == "BookLore" and audio_source_id:
                audio_ok = self._copy_booklore_audio_files(audio_source_id, temp_dir, stage_mode=stage_mode)
            elif audio_source == "BookOrbit" and audio_source_id:
                audio_ok = self._copy_bookorbit_audio_files(audio_source_id, temp_dir, stage_mode=stage_mode)
            else:
                audio_ok = self._copy_audio_files(abs_id, temp_dir, stage_mode=stage_mode)
            if not audio_ok:
                logger.error(f"❌ Forge: Failed to copy audio files for '{abs_id}'")
                return
            logger.info(f"⚡ Forge: Audio files staged for '{title}'")

            # Step 2: Acquire text source (epub)
            epub_path = temp_dir / f"{safe_title}.epub"
            source = self._normalize_text_source(text_item.get('source', ''))
            text_success = False

            if source == 'Local File':
                src_path = self._local_source_path(text_item, "Forge")
                if src_path is None:
                    logger.error(
                        f"❌ Forge: Local file not usable: '{text_item.get('path', '')}'"
                    )
                elif src_path.exists():
                    self._stage_local_file(src_path, epub_path, stage_mode, "Forge")
                    text_success = True
                    logger.info(f"⚡ Forge: Local epub copied: {src_path.name}")
                else:
                    logger.error(f"❌ Forge: Local file not found: '{src_path}'")
            elif source == 'Booklore':
                booklore_id = text_item.get('booklore_id')
                if booklore_id:
                    if self._stage_provider_ebook(self.booklore_client, booklore_id, text_item, epub_path):
                        text_success = True
                        logger.info(f"⚡ Forge: Grimmory epub downloaded")
                    else:
                        logger.error(f"❌ Forge: Grimmory download failed for '{booklore_id}'")
            elif source == 'BookOrbit':
                bookorbit_id = text_item.get('bookorbit_id') or text_item.get('source_id')
                if bookorbit_id and self.bookorbit_client:
                    if self._stage_provider_ebook(self.bookorbit_client, bookorbit_id, text_item, epub_path):
                        text_success = True
                        logger.info("⚡ Forge: BookOrbit epub downloaded")
                    else:
                        logger.error(f"❌ Forge: BookOrbit download failed for '{bookorbit_id}'")
                else:
                    logger.error(f"❌ Forge: BookOrbit client/id unavailable for '{bookorbit_id}'")
            elif source == 'Kavita':
                kavita_id = text_item.get('kavita_id') or text_item.get('source_id')
                content = self.kavita_client.download_book(kavita_id) if self.kavita_client and kavita_id else None
                if content:
                    epub_path.write_bytes(content)
                    text_success = True
                    logger.info("Forge: Kavita epub downloaded")
                else:
                    logger.error("Forge: Kavita download failed for '%s'", kavita_id or 'unknown')
            elif source == 'ABS':
                abs_item_id = text_item.get('abs_id')
                if abs_item_id:
                    ebook_files = self.abs_client.get_ebook_files(abs_item_id)
                    if ebook_files:
                        stream_url = ebook_files[0].get('stream_url', '')
                        if stream_url and self.abs_client.download_file(stream_url, epub_path):
                            text_success = True
                            logger.info(f"⚡ Forge: ABS epub downloaded")
                        else:
                            logger.error(f"❌ Forge: ABS download failed for '{abs_item_id}'")
            elif source == 'CWA':
                download_url = text_item.get('download_url', '')
                cwa_id = text_item.get('cwa_id')
                cwa_client = self.library_service.cwa_client
                if download_url and cwa_client:
                    if cwa_client.download_ebook(download_url, epub_path):
                        text_success = True
                        logger.info(f"⚡ Forge: CWA epub downloaded")
                elif cwa_id and cwa_client:
                    book_info = cwa_client.get_book_by_id(cwa_id)
                    if book_info and book_info.get('download_url'):
                        if cwa_client.download_ebook(book_info['download_url'], epub_path):
                            text_success = True
                            logger.info(f"⚡ Forge: CWA epub downloaded via ID lookup")
                if not text_success:
                    logger.error(f"❌ Forge: CWA download failed")
            else:
                logger.error(f"❌ Forge: Unknown text source: '{source}'")

            if not text_success:
                logger.error(f"❌ Forge: Text acquisition failed — Aborting")
                return

            # Step 3: Upload to Storyteller via TUS
            book_uuid = str(uuid.uuid4())

            logger.info(f"Forge: Uploading epub to Storyteller ({book_uuid})...")
            if not st_client.upload_epub(str(epub_path), book_uuid):
                raise Exception("Failed to upload epub to Storyteller via TUS")

            audio_files = self._collect_audio_files(temp_dir)
            for audio_file in audio_files:
                logger.info(f"Forge: Uploading audio '{audio_file.name}' to Storyteller...")
                if not st_client.upload_audio_file(str(audio_file), book_uuid):
                    raise Exception(f"Failed to upload audio file '{audio_file.name}' to Storyteller via TUS")

            logger.info(f"⚡ Forge: All files uploaded to Storyteller ({book_uuid})")

            # Step 4: Wait for readiness and trigger processing
            ready = False
            ready_state = "not_visible"
            for ready_poll in range(120):
                _details, ready, ready_state = self._get_storyteller_processing_state(st_client, book_uuid)
                if ready:
                    break
                if ready_poll and ready_poll % 12 == 0:
                    logger.debug(f"Forge: Storyteller book {book_uuid} not ready yet (state={ready_state})")
                time.sleep(5)

            if ready:
                logger.info(f"⚡ Forge: Triggering processing for {book_uuid}...")
                st_client.trigger_processing(book_uuid)
            else:
                logger.warning(
                    f"⚠️ Forge: Storyteller book {book_uuid} never became API-ready (state={ready_state}); "
                    "processing may start automatically"
                )

            # Step 5: Wait for completion (poll for readaloud via API)
            MAX_WAIT = 3600
            POLL_INTERVAL = 30
            elapsed = 0
            completed = False

            logger.info(f"⚡ Forge: Waiting for processing to complete (polling every {POLL_INTERVAL}s, max {MAX_WAIT}s)")

            while elapsed < MAX_WAIT:
                time.sleep(POLL_INTERVAL)
                elapsed += POLL_INTERVAL

                try:
                    details = st_client.get_book_details(book_uuid)
                    if not isinstance(details, dict):
                        continue

                    readaloud_meta = details.get("readaloud", {})
                    readaloud_filepath = readaloud_meta.get("filepath") if isinstance(readaloud_meta, dict) else None
                    if not readaloud_filepath:
                        if elapsed % 120 == 0:
                            logger.debug(f"Forge: Still waiting for readaloud artifact ({book_uuid})")
                        continue

                    epub_cache = self.ebook_parser.epub_cache_dir
                    epub_cache.mkdir(parents=True, exist_ok=True)
                    completed_epub_path = epub_cache / f".forge_readaloud_{book_uuid}.epub"

                    if st_client.download_slim_book(book_uuid, completed_epub_path, polling=True):
                        if completed_epub_path.exists() and completed_epub_path.stat().st_size > 0:
                            logger.info(f"⚡ Forge: Readaloud downloaded for {book_uuid}")

                            logger.info("⚡ Forge: Safety delay (60s) to allow Storyteller to finalize...")
                            time.sleep(60)

                            try:
                                logger.info("⚡ Forge: Extracting SMIL transcript from readaloud...")
                                chapters = []
                                if audio_source not in ("BookLore", "BookOrbit"):
                                    item_details = self.abs_client.get_item_details(abs_id)
                                    chapters = item_details.get('media', {}).get('chapters', []) if item_details else []
                                book_text, _ = self.ebook_parser.extract_text_and_map(completed_epub_path)
                                raw_transcript = self.transcriber.transcribe_from_smil(
                                    abs_id, completed_epub_path, chapters, full_book_text=book_text
                                )
                                if not raw_transcript:
                                    logger.error(f"❌ Forge: SMIL extraction returned no transcript for '{abs_id}'")
                                else:
                                    success = self.alignment_service.align_and_store(abs_id, raw_transcript, book_text, chapters)
                                    if not success:
                                        logger.error(f"❌ Forge: align_and_store failed for '{abs_id}'")
                                    else:
                                        logger.info(f"✅ Forge: Alignment map stored for '{abs_id}'")
                            except Exception as e:
                                logger.error(f"❌ Forge: Alignment extraction failed: {e}", exc_info=True)
                            finally:
                                try:
                                    completed_epub_path.unlink(missing_ok=True)
                                except Exception:
                                    pass

                            completed = True
                            break
                except Exception as e:
                    logger.warning(f"⚠️ Forge: Completion polling error: {e}", exc_info=True)

            if not completed:
                logger.warning(f"⚠️ Forge: Processing timed out after {MAX_WAIT}s for '{title}'")

        except Exception as e:
            logger.error(f"❌ Forge: Background task failed for '{title}': {e}", exc_info=True)
        finally:
            if temp_dir and temp_dir.exists():
                shutil.rmtree(temp_dir, ignore_errors=True)
            with self.lock:
                self.active_tasks.discard(title)

    def start_auto_forge_match(self, abs_id, text_item, title, author, original_filename, original_hash,
                               audio_source: str = None, audio_source_id: str = None,
                               stage_mode: str = DEFAULT_STAGE_MODE, client_bundle=None):
        """
        Start Auto-Forge & Match pipeline in background thread.
        Links forged artifact to DB after completion.
        """
        normalized_stage_mode = self._normalize_stage_mode(stage_mode)
        thread_kwargs = {}
        if normalized_stage_mode != DEFAULT_STAGE_MODE:
            thread_kwargs["kwargs"] = {"stage_mode": normalized_stage_mode}
        worker = self._for_client_bundle(client_bundle)
        thread = threading.Thread(
            target=worker._auto_forge_background_task,
            args=(abs_id, text_item, title, author, original_filename, original_hash,
                  audio_source, audio_source_id),
            daemon=True,
            **thread_kwargs
        )
        thread.start()

    def _auto_forge_background_task(self, abs_id, text_item, title, author, original_filename, original_hash,
                                    audio_source: str = None, audio_source_id: str = None,
                                    stage_mode: str = DEFAULT_STAGE_MODE):
        """
        Background task for Auto-Forge & Match pipeline.
        Stage locally -> TUS upload -> Trigger -> Wait -> Download -> Align -> Update DB
        """
        logger.info(f"🔨 Auto-Forge: Starting pipeline for '{title}' (ABS {abs_id})")

        with self.lock:
            self.active_tasks.add(title)
        self._update_forge_match_job(abs_id, progress=0.05, last_error="Starting Forge & Match")

        stage_mode = self._normalize_stage_mode(stage_mode)
        logger.info(f"Auto-Forge: Staging mode '{stage_mode}'")

        temp_dir = None

        try:
            st_client = self.storyteller_client
            if not st_client or not st_client.is_configured():
                message = "Storyteller is not configured"
                logger.info(f"Auto-Forge: {message}; skipping '{title}'")
                try:
                    book = self.database_service.get_book(abs_id)
                    if book:
                        book.status = "error"
                        self.database_service.save_book(book)
                    self._update_forge_match_job(abs_id, last_error=message)
                except Exception as exc:
                    logger.debug("Auto-Forge: failed to record unavailable Storyteller: %s", exc)
                return

            original_ebook_filename = self._extract_original_filename(text_item, original_filename)
            safe_title = self.safe_folder_name(title) if title else "Unknown"
            temp_dir = Path(tempfile.mkdtemp(prefix=".forge_tus_"))

            # --- STAGE LOCALLY & UPLOAD VIA TUS ---

            # Copy Audio
            if audio_source == 'BookLore' and audio_source_id:
                if not self._copy_booklore_audio_files(audio_source_id, temp_dir, stage_mode=stage_mode):
                    raise Exception("Failed to copy Grimmory audio files")
            elif audio_source == 'BookOrbit' and audio_source_id:
                if not self._copy_bookorbit_audio_files(audio_source_id, temp_dir, stage_mode=stage_mode):
                    raise Exception("Failed to copy BookOrbit audio files")
            else:
                if not self._copy_audio_files(abs_id, temp_dir, stage_mode=stage_mode):
                    raise Exception("Failed to copy audio files")

            # Copy Text
            epub_path = temp_dir / f"{safe_title}.epub"
            source = self._normalize_text_source(text_item.get('source'))
            if source == 'Local File':
                src_path = self._local_source_path(text_item, "Auto-Forge")
                if src_path is None:
                    raise Exception(
                        f"Local file not usable: '{text_item.get('path', '')}'"
                    )
                self._stage_local_file(src_path, epub_path, stage_mode, "Auto-Forge")
            elif source == 'Booklore':
                if not self._stage_provider_ebook(self.booklore_client, text_item.get('booklore_id'), text_item, epub_path, original_ebook_filename):
                    raise Exception("Failed to download selected Grimmory ebook")
            elif source == 'BookOrbit':
                bookorbit_id = text_item.get('bookorbit_id') or text_item.get('source_id')
                if not (self.bookorbit_client and bookorbit_id and self._stage_provider_ebook(self.bookorbit_client, bookorbit_id, text_item, epub_path, original_ebook_filename)):
                    logger.error(f"❌ Auto-Forge: BookOrbit download failed for '{bookorbit_id or 'unknown'}'")
            elif source == 'Kavita':
                kavita_id = text_item.get('kavita_id') or text_item.get('source_id')
                content = self.kavita_client.download_book(kavita_id) if self.kavita_client and kavita_id else None
                if content:
                    epub_path.write_bytes(content)
                else:
                    logger.error("Auto-Forge: Kavita download failed for '%s'", kavita_id or 'unknown')
            elif source == 'ABS':
                ebook_files = self.abs_client.get_ebook_files(text_item.get('abs_id'))
                if ebook_files: self.abs_client.download_file(ebook_files[0]['stream_url'], epub_path)
            elif source == 'CWA':
                cwa_client = getattr(self.library_service, 'cwa_client', None)
                download_url = text_item.get('download_url')
                cwa_id = text_item.get('cwa_id')
                text_downloaded = False
                if download_url and cwa_client:
                    text_downloaded = bool(cwa_client.download_ebook(download_url, epub_path))
                elif cwa_id and cwa_client:
                    book_info = cwa_client.get_book_by_id(cwa_id)
                    if book_info and book_info.get('download_url'):
                        text_downloaded = bool(cwa_client.download_ebook(book_info['download_url'], epub_path))
                if not text_downloaded:
                    logger.error(f"❌ Auto-Forge: CWA download failed for '{cwa_id or download_url or 'unknown'}'")
            else:
                raise Exception(f"Unknown or missing text source type: '{source}'")

            if not epub_path.exists():
                raise Exception("Failed to acquire text source")

            # Upload to Storyteller via TUS
            book_uuid = str(uuid.uuid4())

            logger.info(f"Auto-Forge: Uploading epub to Storyteller ({book_uuid})...")
            if not st_client.upload_epub(str(epub_path), book_uuid):
                raise Exception("Failed to upload epub to Storyteller via TUS")

            audio_files = self._collect_audio_files(temp_dir)
            for audio_file in audio_files:
                logger.info(f"Auto-Forge: Uploading audio '{audio_file.name}' to Storyteller...")
                if not st_client.upload_audio_file(str(audio_file), book_uuid):
                    raise Exception(f"Failed to upload audio file '{audio_file.name}' to Storyteller via TUS")

            logger.info(f"⚡ Auto-Forge: All files uploaded to Storyteller ({book_uuid})")
            self._persist_forge_match_storyteller_uuid(abs_id, book_uuid)
            self._update_forge_match_job(abs_id, progress=0.25, last_error="Uploaded to Storyteller")

            # Wait for readiness and trigger processing
            item_details = None
            chapters = []
            try:
                item_details = self.abs_client.get_item_details(abs_id)
            except Exception as item_err:
                logger.debug(f"Auto-Forge: failed to fetch item details for chapters ({abs_id}): {item_err}")
            if item_details:
                chapters = item_details.get("media", {}).get("chapters", []) or []

            processing_triggered = False
            ready = False
            ready_state = "not_visible"
            for ready_poll in range(120):
                _ready_details, ready, ready_state = self._get_storyteller_processing_state(
                    st_client, book_uuid
                )
                if ready:
                    break
                if ready_poll and ready_poll % 12 == 0:
                    logger.debug(
                        f"Auto-Forge: Storyteller book {book_uuid} not ready yet (state={ready_state})"
                    )
                time.sleep(5)

            if ready:
                logger.info(f"Auto-Forge: Triggering processing for {book_uuid}")
                try:
                    st_client.trigger_processing(book_uuid)
                    processing_triggered = True
                    self._update_forge_match_job(abs_id, progress=0.32, last_error="Storyteller processing started")
                except Exception as trigger_err:
                    logger.warning(f"Auto-Forge: Failed to trigger processing for {book_uuid}: {trigger_err}", exc_info=True)
            else:
                logger.warning(
                    f"Auto-Forge: Storyteller book {book_uuid} never became API-ready (state={ready_state}); "
                    "continuing with recovery polling"
                )

            # Poll Storyteller to completion, download the artifact, build the
            # alignment map, and finalize the DB row. Extracted so a restart can
            # re-attach this watcher (the thread does not survive a process
            # restart) — see resume_pending_forge_matches().
            self._run_forge_match_completion(
                abs_id=abs_id,
                book_uuid=book_uuid,
                title=title,
                text_item=text_item,
                item_details=item_details,
                chapters=chapters,
                original_filename=original_filename,
                original_ebook_filename=original_ebook_filename,
                original_hash=original_hash,
                audio_source=audio_source,
                audio_source_id=audio_source_id,
                temp_dir=temp_dir,
                processing_triggered=processing_triggered,
            )

        except Exception as e:
            logger.error(f"❌ Auto-Forge: Pipeline failed: {e}", exc_info=True)
            try:
                book = self.database_service.get_book(abs_id)
                if book:
                    book.status = 'error'
                    self.database_service.save_book(book)
                self._update_forge_match_job(abs_id, last_error=str(e))
            except: pass

        finally:
            if temp_dir and temp_dir.exists():
                shutil.rmtree(temp_dir, ignore_errors=True)
            with self.lock:
                self.active_tasks.discard(title)


    def _run_forge_match_completion(
        self,
        abs_id,
        book_uuid,
        title,
        text_item,
        item_details,
        chapters,
        original_filename,
        original_ebook_filename,
        original_hash,
        audio_source: str = None,
        audio_source_id: str = None,
        temp_dir=None,
        processing_triggered: bool = False,
    ):
        """Poll Storyteller for alignment completion, then download the
        artifact, build the alignment map, finalize the DB row, and shelve.

        Extracted from _auto_forge_background_task so the completion watcher
        can be re-attached after a restart (the background thread does not
        survive a process restart). On the resume path temp_dir is None (the
        staged audio is gone; the Whisper fallback re-fetches from source) and
        processing_triggered is True (Storyteller was already triggered, so an
        in-flight/aligned book is never re-triggered)."""
        st_client = self.storyteller_client
        try:
            from src.db.models import JOB_KIND_ALIGNMENT
            forge_job = self.database_service.get_latest_job(abs_id, kind=JOB_KIND_ALIGNMENT)
            forge_job_id = getattr(forge_job, 'id', None)
            # --- WAIT FOR COMPLETION ---
            MAX_WAIT = 3600
            POLL_INTERVAL = 30
            elapsed = 0
            poll_count = 0
            completion_method = None
            last_readaloud_status = None
            last_aligned_at = None
            storyteller_title = None

            epub_cache = self.ebook_parser.epub_cache_dir
            if not epub_cache.exists():
                epub_cache.mkdir(parents=True, exist_ok=True)
            self._update_forge_match_job(abs_id, progress=0.35, last_error="Waiting for Storyteller alignment")

            while elapsed < MAX_WAIT:
                time.sleep(POLL_INTERVAL)
                elapsed += POLL_INTERVAL
                poll_count += 1

                poll_result = self._poll_auto_forge_completion(
                    st_client=st_client,
                    book_uuid=book_uuid,
                    title=title,
                    chapters=chapters,
                    epub_cache=epub_cache,
                    processing_triggered=processing_triggered,
                    poll_count=poll_count,
                )
                processing_triggered = poll_result["processing_triggered"]
                completion_method = poll_result["completion_method"]
                last_readaloud_status = poll_result["readaloud_status"]
                last_aligned_at = poll_result["aligned_at"]
                storyteller_title = poll_result.get("storyteller_title") or storyteller_title
                if poll_count % 4 == 0:
                    self._update_forge_match_job(
                        abs_id,
                        progress=0.35,
                        last_error=f"Waiting for Storyteller ({last_readaloud_status or 'unknown'})",
                    )
                if poll_result["terminal_error"]:
                    logger.warning(
                        "Auto-Forge: aborting because Storyteller reported %s for %s "
                        "(reason=%s alignedAt=%s)",
                        last_readaloud_status,
                        book_uuid,
                        poll_result["terminal_error_reason"],
                        last_aligned_at,
                    )
                    book = self.database_service.get_book(abs_id)
                    if book:
                        book.status = "error"
                        self.database_service.save_book(book)
                    self._update_forge_match_job(
                        abs_id,
                        progress=0.35,
                        last_error=f"Storyteller reported {last_readaloud_status or 'error'}",
                    )
                    return
                if completion_method:
                    break

            if not completion_method:
                timeout_reason = []
                if last_readaloud_status:
                    timeout_reason.append(f"readaloud_{last_readaloud_status}")
                else:
                    timeout_reason.append("readaloud_unknown")
                reason_str = ",".join(timeout_reason) if timeout_reason else "unknown"

                logger.warning(
                    f"Auto-Forge timeout: abs_id={abs_id} elapsed={elapsed}s polls={poll_count} reason={reason_str} "
                    f"book_uuid={book_uuid} alignedAt={last_aligned_at}"
                )
                book = self.database_service.get_book(abs_id)
                if book:
                    book.status = "forging"
                    self.database_service.save_book(book)
                logger.info(
                    f"Auto-Forge: entering extended recovery polling for {self.storyteller_recovery_max_wait_seconds}s "
                    f"(interval={self.storyteller_recovery_poll_interval_seconds}s)"
                )
                self._update_forge_match_job(
                    abs_id,
                    progress=0.35,
                    last_error=f"Storyteller wait exceeded {elapsed}s; continuing recovery",
                )

                recovery_elapsed = 0
                while recovery_elapsed < self.storyteller_recovery_max_wait_seconds and not completion_method:
                    time.sleep(self.storyteller_recovery_poll_interval_seconds)
                    recovery_elapsed += self.storyteller_recovery_poll_interval_seconds
                    poll_count += 1

                    poll_result = self._poll_auto_forge_completion(
                        st_client=st_client,
                        book_uuid=book_uuid,
                        title=title,
                        chapters=chapters,
                        epub_cache=epub_cache,
                        processing_triggered=processing_triggered,
                        poll_count=poll_count,
                    )
                    processing_triggered = poll_result["processing_triggered"]
                    completion_method = poll_result["completion_method"]
                    last_readaloud_status = poll_result["readaloud_status"]
                    last_aligned_at = poll_result["aligned_at"]
                    storyteller_title = poll_result.get("storyteller_title") or storyteller_title
                    self._update_forge_match_job(
                        abs_id,
                        progress=0.35,
                        last_error=f"Recovery wait for Storyteller ({last_readaloud_status or 'unknown'})",
                    )
                    if poll_result["terminal_error"]:
                        logger.warning(
                            "Auto-Forge: aborting during recovery because Storyteller reported %s for %s "
                            "(reason=%s alignedAt=%s)",
                            last_readaloud_status,
                            book_uuid,
                            poll_result["terminal_error_reason"],
                            last_aligned_at,
                        )
                        book = self.database_service.get_book(abs_id)
                        if book:
                            book.status = "error"
                            self.database_service.save_book(book)
                        self._update_forge_match_job(
                            abs_id,
                            progress=0.35,
                            last_error=f"Storyteller reported {last_readaloud_status or 'error'} during recovery",
                        )
                        return

                if not completion_method:
                    logger.warning(
                        f"Auto-Forge: extended recovery timed out for abs_id={abs_id} "
                        f"elapsed={recovery_elapsed}s; keeping status='forging'"
                    )
                    self._update_forge_match_job(
                        abs_id,
                        progress=0.35,
                        last_error="Still waiting for Storyteller after recovery timeout",
                    )
                    return

            logger.info("Auto-Forge: Completion confirmed via %s", completion_method)
            self._update_forge_match_job(abs_id, progress=0.65, last_error="Storyteller complete; preparing artifact")

            # Grace wait before download to let Storyteller finish internal writes.
            if self.storyteller_cleanup_grace_seconds > 0:
                logger.info(
                    f"Auto-Forge: Grace wait before download: {self.storyteller_cleanup_grace_seconds}s"
                )
                time.sleep(self.storyteller_cleanup_grace_seconds)

            # --- DOWNLOAD ---
            from src.utils.config_loader import env_truthy
            no_epub_cache = env_truthy("STORYTELLER_NO_EPUB_CACHE")
            target_filename = f"storyteller_{book_uuid}.epub"
            target_path = epub_cache / target_filename

            if no_epub_cache:
                original_name = Path(str(original_ebook_filename or original_filename or "")).name
                nocache_candidates = []
                if original_name:
                    nocache_candidates.append(self.ebook_parser.epub_cache_dir / original_name)
                source_path = self._local_source_path(text_item, "Auto-Forge")
                if source_path:
                    nocache_candidates.append(source_path)
                try:
                    nocache_candidates.append(self.ebook_parser.resolve_book_path(original_name))
                except Exception:
                    pass

                resolved = None
                for c in nocache_candidates:
                    try:
                        if c and Path(c).exists():
                            resolved = Path(c)
                            break
                    except Exception:
                        continue

                if resolved:
                    logger.info(
                        "⚡ Auto-Forge: STORYTELLER_NO_EPUB_CACHE=true; using original EPUB '%s'",
                        resolved.name,
                    )
                    target_path = resolved
                    target_filename = resolved.name
                else:
                    logger.warning(
                        "⚡ Auto-Forge: STORYTELLER_NO_EPUB_CACHE=true but no original EPUB found; "
                        "falling back to Storyteller ReadAloud download"
                    )
                    no_epub_cache = False

            if not no_epub_cache:
                logger.info("Auto-Forge: Processing complete. Downloading artifact...")
                self._update_forge_match_job(abs_id, progress=0.75, last_error="Downloading Storyteller artifact")
                try:
                    if not st_client.download_slim_book(book_uuid, target_path):
                        raise Exception("API download returned False")
                except Exception as api_err:
                    raise Exception(f"Failed to download Storyteller artifact: {api_err}")

            # --- RECALCULATE HASH ---
            if original_hash:
                logger.info(f"⚡ Auto-Forge: Preserving Original Hash: {original_hash}")
                new_hash = original_hash
            else:
                new_hash = self.ebook_parser.get_kosync_id(target_path)
                logger.info(f"⚡ Auto-Forge: Generated New Hash (Artifact): {new_hash}")

            # --- EXTRACT TEXT ---
            text_source_path = target_path
            if original_filename:
                original_candidates = []
                original_name = Path(str(original_ebook_filename or original_filename)).name
                if original_name:
                    original_candidates.append(self.ebook_parser.epub_cache_dir / original_name)

                source_path = self._local_source_path(text_item, "Auto-Forge")
                if source_path:
                    original_candidates.append(source_path)

                try:
                    resolved_path = self.ebook_parser.resolve_book_path(original_name)
                    original_candidates.append(resolved_path)
                except Exception:
                    pass

                for candidate in original_candidates:
                    try:
                        if candidate and Path(candidate).exists():
                            text_source_path = Path(candidate)
                            break
                    except Exception:
                        continue

            book_text, _ = self.ebook_parser.extract_text_and_map(text_source_path)
            self._update_forge_match_job(abs_id, progress=0.82, last_error="Building alignment")

            # --- INGEST STORYTELLER TRANSCRIPT (PRIMARY) ---
            storyteller_manifest = ingest_storyteller_transcripts(
                abs_id,
                title,
                chapters,
                storyteller_title=storyteller_title,
            )
            storyteller_alignment_ok = False
            transcript_source = None
            if storyteller_manifest:
                logger.info(f"Auto-Forge: Storyteller transcript ingested for '{abs_id}'")
                try:
                    st_transcript = StorytellerTranscript(storyteller_manifest)
                    if self.alignment_service.align_storyteller_and_store(abs_id, st_transcript, ebook_text=book_text):
                        storyteller_alignment_ok = True
                        transcript_source = "storyteller"
                        logger.info(f"Auto-Forge: Storyteller-anchored alignment map stored for '{abs_id}'")
                    else:
                        logger.warning(f"Auto-Forge: Storyteller alignment failed, falling back to SMIL for '{abs_id}'")
                except Exception as st_err:
                    logger.warning(f"Auto-Forge: Storyteller alignment error ({st_err}), falling back to SMIL for '{abs_id}'", exc_info=True)
            else:
                logger.info(f"Auto-Forge: No Storyteller transcript files found for '{abs_id}'")

            # --- SMIL FALLBACK (LAST RESORT) ---
            if not storyteller_alignment_ok:
                logger.info("Auto-Forge: Falling back to SMIL transcript extraction...")
                raw_transcript = self.transcriber.transcribe_from_smil(
                    abs_id, target_path, chapters, full_book_text=book_text
                )
                if raw_transcript:
                    transcript_source = "smil"
                if not raw_transcript:
                    # A failed Storyteller/SMIL alternative may need Whisper.
                    # Measure from existing text and catalog metadata first.
                    preflight_book = self.database_service.get_book(abs_id)
                    try:
                        if preflight_book:
                            advisory = record_preflight(
                                self.database_service, preflight_book, book_text, item_details,
                            )
                            logger.info(
                                "Auto-Forge pre-flight for '%s': %s EPUB tokens, %s tokens/audio-hour (%s)",
                                abs_id, advisory["token_count"],
                                advisory["epub_tokens_per_audio_hour"], advisory["assessment"],
                            )
                    except Exception:
                        logger.warning("Auto-Forge pre-flight evidence could not be recorded", exc_info=True)
                    logger.info("Auto-Forge: SMIL unavailable/rejected. Falling back to Whisper transcription...")
                    whisper_audio = self._get_whisper_audio_inputs(temp_dir, abs_id, audio_source, audio_source_id)
                    if not whisper_audio:
                        source_name = audio_source if audio_source in ("BookLore", "BookOrbit") and audio_source_id else "ABS"
                        raise Exception(
                            f"Auto-Forge: no audio files available for Whisper fallback (source={source_name})."
                        )
                    try:
                        raw_transcript = self.transcriber.process_audio(
                            abs_id, whisper_audio, full_book_text=book_text,
                            expected_duration=self._known_audio_seconds(
                                preflight_book, item_details, audio_source, audio_source_id),
                            language=ebook_language_hint(text_source_path),
                        )
                    except AudioRejected:
                        # Fetch it again on the next try, if the rejected audio was the cached copy.
                        cached_source = self._whisper_source_cache(audio_source, audio_source_id)
                        if cached_source and any(
                            cached_source in Path(item.get("local_path") or "").parents for item in whisper_audio
                        ):
                            remove_owned(cached_source, self._whisper_source_root, direct_child=True)
                        raise
                    if raw_transcript:
                        transcript_source = "whisper"
                if not raw_transcript:
                    raise Exception("Auto-Forge: Failed to generate transcript from both SMIL and Whisper.")
                success = self.alignment_service.align_and_store(abs_id, raw_transcript, book_text, chapters)
                if not success:
                    raise Exception('Auto-Forge: align_and_store failed to generate a valid alignment map.')
                logger.info(f"Auto-Forge: {transcript_source.upper()} alignment map stored for '{abs_id}'")

            # --- UPDATE DATABASE ---
            saved_book = None
            book = self.database_service.get_book(abs_id)
            if book:
                book.ebook_filename = target_filename
                book.original_ebook_filename = original_ebook_filename
                book.storyteller_uuid = book_uuid
                book.kosync_doc_id = new_hash
                book.status = 'active'
                if storyteller_manifest and transcript_source == "storyteller":
                    book.transcript_file = storyteller_manifest
                    book.transcript_source = "storyteller"
                elif transcript_source:
                    book.transcript_source = transcript_source
                if not book.series_name:
                    try:
                        if audio_source != "BookLore" and item_details:
                            _meta = item_details.get("media", {}).get("metadata", {})
                            _sname, _sseq = _extract_series_from_abs_meta(_meta)
                            book.series_name = _sname
                            book.series_sequence = _sseq
                        elif audio_source == "BookLore" and audio_source_id and self.booklore_client:
                            _bl_detail = self.booklore_client.get_book_by_id(audio_source_id)
                            if _bl_detail:
                                _raw = _bl_detail.get("metadata") or _bl_detail
                                _sname, _sseq = _extract_series_from_abs_meta(_raw, booklore_mode=True)
                                book.series_name = _sname
                                book.series_sequence = _sseq
                    except Exception as _se:
                        logger.debug(f"Auto-Forge: could not capture series metadata: {_se}")
                if not getattr(book, 'ebook_source', None):
                    text_source = self._normalize_text_source(text_item.get('source'))
                    source_id_key = {
                        'BookOrbit': 'bookorbit_id',
                        'Kavita': 'kavita_id',
                        'Booklore': 'booklore_id',
                        'ABS': 'abs_id',
                        'CWA': 'cwa_id',
                    }.get(text_source)
                    if source_id_key and text_item.get(source_id_key):
                        book.ebook_source = text_source
                        book.ebook_source_id = str(text_item.get(source_id_key))
                saved_book = self.database_service.save_book(book)
                self._update_forge_match_job(abs_id, progress=1.0, last_error=None)
                logger.info(f"✅ Auto-Forge: Book {abs_id} updated successfully!")
                self._automatch_progress_trackers(book)
                self._maybe_generate_readalong_epub(book)
            else:
                logger.error(f"❌ Auto-Forge: Book {abs_id} not found in DB to update!")

            # --- ADD TO COLLECTIONS/SHELVES ---
            try:
                from src.utils.user_config import resolve_setting, user_setting
                # This runs on a plain thread with no ambient user, so read the owner's choice directly.
                owner_id = getattr(book, "user_id", None) if book else None
                if owner_id is not None:
                    abs_collection_name = resolve_setting(
                        self.database_service.get_user_credentials(owner_id),
                        "ABS_COLLECTION_NAME", "Synced with KOReader",
                    )
                else:
                    abs_collection_name = user_setting("ABS_COLLECTION_NAME", "Synced with KOReader")
                shelf_filename = original_filename if original_filename else target_filename
                # Finalize only the explicit watch approval attached to this job.
                # A normal Forge job retains its existing collection/shelf order.
                handled_watch = self._finish_watch_forge_approval(abs_id, saved_book, forge_job_id, shelf_filename)
                if not str(abs_id).startswith('booklore:'):
                    self.abs_client.add_to_collection(abs_id, abs_collection_name)
                if not handled_watch:
                    self._shelve_forged_ebook(book, shelf_filename)

                if self.storyteller_client:
                    if book_uuid and hasattr(self.storyteller_client, 'add_to_collection_by_uuid'):
                        self.storyteller_client.add_to_collection_by_uuid(book_uuid)
                    else:
                        self.storyteller_client.add_to_collection(target_filename)

            except Exception as e:
                logger.warning(f"⚠️ Auto-Forge: Failed to add to collections/shelves: {e}", exc_info=True)
        except Exception as e:
            logger.error(f"❌ Auto-Forge: Pipeline failed: {e}", exc_info=True)
            try:
                book = self.database_service.get_book(abs_id)
                if book:
                    book.status = 'error'
                    self.database_service.save_book(book)
                self._update_forge_match_job(abs_id, last_error=str(e))
            except Exception:
                pass

    def _reconstruct_forge_text_item(self, book) -> dict:
        """Rebuild a forge text_item from a persisted Book.

        The original request payload is gone after a restart, so resume/
        re-forge reconstructs it from the durable Book columns (mirrors
        web_server._build_forge_text_item)."""
        source = self._normalize_text_source(getattr(book, 'ebook_source', None) or '')
        source_id = str(getattr(book, 'ebook_source_id', None) or '').strip()
        original = getattr(book, 'original_ebook_filename', None) or getattr(book, 'ebook_filename', None)
        text_item = {
            'source': source or 'Local File',
            'filename': original,
            'original_ebook_filename': original,
            'booklore_id': source_id,
            'bookorbit_id': source_id,
            'kavita_id': source_id,
            'cwa_id': source_id,
            'abs_id': source_id,
            'source_id': source_id,
        }
        if not source or source == 'Local File':
            text_item['source'] = 'Local File'
            if original:
                try:
                    resolved = self.ebook_parser.resolve_book_path(original)
                    if resolved:
                        text_item['path'] = str(resolved)
                except Exception:
                    pass
        return text_item

    def _resume_worker_for_book(self, book, user_client_registry):
        """Resolve the ForgeService whose clients belong to this book's owner.

        Forge uploads to the owner's Storyteller (and downloads/aligns through
        the owner's clients), so the completion watcher / re-forge must run on
        the SAME user's bundle — the global/admin clients can't see another
        user's book on their Storyteller account. Books with no owner
        (user_id NULL = default/admin) use the global bundle, unchanged."""
        if user_client_registry is None:
            return self
        user_id = getattr(book, 'user_id', None)
        if user_id is None:
            return self
        try:
            bundle = user_client_registry.get_clients(user_id)
        except Exception as exc:
            logger.warning(
                "Forge & Match resume: could not load clients for user %s (book %s); using global bundle: %s",
                user_id, getattr(book, 'abs_id', '?'), exc, exc_info=True,
            )
            return self
        return self._for_client_bundle(bundle)

    @staticmethod
    def sweep_orphaned_staging() -> int:
        """Remove staging folders a previous process left behind (startup only, no forge is running yet)."""
        tmp = Path(tempfile.gettempdir())
        removed = 0
        try:
            for entry in tmp.glob(".forge_tus_*"):
                if entry.is_dir():
                    shutil.rmtree(entry, ignore_errors=True)
                    removed += 1
        except OSError as exc:
            logger.warning("Forge & Match: could not sweep leftover staging folders: %s", exc, exc_info=True)
        if removed:
            logger.info("Forge & Match: removed %d leftover staging folder(s) from a previous run", removed)
        return removed

    def resume_pending_forge_matches(self, user_client_registry=None) -> int:
        """Re-attach Forge & Match work left behind by a previous run.

        The completion watcher lives only in a background thread, so a restart
        orphans every book stuck at status='forging'. Books already uploaded
        to Storyteller (storyteller_uuid set) get just the completion watcher
        re-attached; books that never finished uploading are fully re-forged.

        Each book resumes on its owner's client bundle (resolved from
        ``book.user_id`` via ``user_client_registry``) so multi-user forges
        poll/download through the account that started them; books with no
        owner fall back to the global/admin bundle."""
        try:
            forging = self.database_service.get_books_by_status('forging') or []
        except Exception as exc:
            logger.warning("Forge & Match resume: could not list forging books: %s", exc, exc_info=True)
            return 0

        # Full re-forges each stage a large audio file and TUS-upload it to
        # Storyteller. Starting every pending book at once saturates the network
        # and Storyteller's worker, so they all time out. Bound how many run
        # concurrently. Restart recovery is intentionally serialized.
        # Completion watchers (books already uploaded) are cheap polling loops and
        # stay unbounded.
        reforge_semaphore = threading.Semaphore(1)

        resumed = 0
        re_forged = 0
        for book in forging:
            abs_id = getattr(book, 'abs_id', None)
            if not abs_id:
                continue
            title = getattr(book, 'abs_title', None) or abs_id
            if title in self.active_tasks:
                # Already being worked (e.g. resume invoked twice) — don't double up.
                continue
            worker = self._resume_worker_for_book(book, user_client_registry)
            book_uuid = getattr(book, 'storyteller_uuid', None)
            if book_uuid:
                threading.Thread(
                    target=worker._resume_forge_match_background_task,
                    args=(abs_id, book_uuid),
                    daemon=True,
                ).start()
                resumed += 1
            elif worker._reforge_pending_book(book, semaphore=reforge_semaphore):
                re_forged += 1

        if resumed or re_forged:
            logger.info(
                "🔁 Forge & Match resume: re-attached %d completion watcher(s), re-started %d full forge(s)",
                resumed,
                re_forged,
            )
        return resumed + re_forged

    def _reforge_pending_book(self, book, semaphore=None) -> bool:
        """Re-run the full forge for a book whose Storyteller upload never finished.

        When ``semaphore`` is provided the heavy pipeline blocks on it before
        running, so a batch of restart re-forges execute up to N-at-a-time
        instead of all racing to upload simultaneously."""
        abs_id = getattr(book, 'abs_id', None)
        if not abs_id:
            return False
        title = getattr(book, 'abs_title', None) or abs_id
        original_ebook_filename = getattr(book, 'original_ebook_filename', None)
        original_filename = original_ebook_filename or getattr(book, 'ebook_filename', None)
        raw_hash = getattr(book, 'kosync_doc_id', None)
        original_hash = raw_hash if raw_hash and not str(raw_hash).startswith('forging_') else None
        text_item = self._reconstruct_forge_text_item(book)
        kwargs = {}
        audio_source = getattr(book, 'audio_source', None)
        audio_source_id = getattr(book, 'audio_source_id', None)
        if audio_source:
            kwargs['audio_source'] = audio_source
        if audio_source_id:
            kwargs['audio_source_id'] = audio_source_id
        logger.info(
            "🔁 Forge & Match resume: re-running full forge for '%s' (no Storyteller upload to resume)",
            abs_id,
        )

        args = (abs_id, text_item, title, None, original_filename, original_hash)

        def _run():
            # Serialize heavy re-forges behind the shared semaphore so concurrent
            # restart recovery doesn't overwhelm Storyteller / the network.
            if semaphore is not None:
                semaphore.acquire()
            try:
                self._auto_forge_background_task(*args, **kwargs)
            finally:
                if semaphore is not None:
                    semaphore.release()

        threading.Thread(target=_run, daemon=True).start()
        return True

    def _resume_forge_match_background_task(self, abs_id, book_uuid):
        """Resume only the completion phase for a book already uploaded to
        Storyteller, reconstructing the inputs from the persisted Book."""
        book = self.database_service.get_book(abs_id)
        if not book:
            logger.warning("Forge & Match resume: book '%s' vanished before completion resume", abs_id)
            return
        title = getattr(book, 'abs_title', None) or abs_id
        audio_source = getattr(book, 'audio_source', None)
        audio_source_id = getattr(book, 'audio_source_id', None)
        original_ebook_filename = getattr(book, 'original_ebook_filename', None)
        original_filename = original_ebook_filename or getattr(book, 'ebook_filename', None)
        raw_hash = getattr(book, 'kosync_doc_id', None)
        original_hash = raw_hash if raw_hash and not str(raw_hash).startswith('forging_') else None
        text_item = self._reconstruct_forge_text_item(book)

        item_details = None
        chapters = []
        if audio_source not in ('BookLore', 'BookOrbit'):
            try:
                item_details = self.abs_client.get_item_details(abs_id)
            except Exception as exc:
                logger.debug("Forge & Match resume: chapter fetch failed for '%s': %s", abs_id, exc)
            if item_details:
                chapters = item_details.get('media', {}).get('chapters', []) or []

        with self.lock:
            self.active_tasks.add(title)
        self._update_forge_match_job(abs_id, progress=0.35, last_error="Resumed after restart; waiting for Storyteller")
        logger.info("🔁 Forge & Match resume: re-attaching completion watcher for '%s' (uuid=%s)", abs_id, book_uuid)
        try:
            self._run_forge_match_completion(
                abs_id=abs_id,
                book_uuid=book_uuid,
                title=title,
                text_item=text_item,
                item_details=item_details,
                chapters=chapters,
                original_filename=original_filename,
                original_ebook_filename=original_ebook_filename,
                original_hash=original_hash,
                audio_source=audio_source,
                audio_source_id=audio_source_id,
                temp_dir=None,
                processing_triggered=True,
            )
        finally:
            with self.lock:
                self.active_tasks.discard(title)
