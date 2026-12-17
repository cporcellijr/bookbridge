"""C04 helpers extracted from web_server with no behavior change."""

import atexit
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from importlib import import_module

_BG_EXECUTOR_LOCK = threading.Lock()
_BG_EXECUTOR: ThreadPoolExecutor | None = None


def _shutdown_background_executor() -> None:
    global _BG_EXECUTOR
    with _BG_EXECUTOR_LOCK:
        ex = _BG_EXECUTOR
        _BG_EXECUTOR = None
    if ex is not None:
        try:
            ex.shutdown(wait=False, cancel_futures=True)
        except Exception:
            pass


atexit.register(_shutdown_background_executor)


def _get_background_executor() -> ThreadPoolExecutor:
    global _BG_EXECUTOR
    with _BG_EXECUTOR_LOCK:
        if _BG_EXECUTOR is None:
            try:
                limit = max(1, int(os.environ.get("BOOKBRIDGE_MAX_BACKGROUND_THREADS", "4") or 4))
            except (TypeError, ValueError):
                limit = 4
            _BG_EXECUTOR = ThreadPoolExecutor(max_workers=limit, thread_name_prefix="bg-task")
        return _BG_EXECUTOR

_WEB_MODULE = None

def _web_server():
    if _WEB_MODULE is not None:
        return _WEB_MODULE
    return import_module("src.web_server")


def _tracker_automatch_worker():
    web = _web_server()
    while True:
        sync_clients, book = web._TRACKER_AUTOMATCH_QUEUE.get()
        try:
            abs_id = getattr(book, "abs_id", "?")
            hardcover = sync_clients.get("Hardcover")
            if hardcover and hardcover.is_configured():
                try:
                    hardcover._automatch_hardcover(book)
                except Exception as e:
                    web.logger.warning("Deferred Hardcover automatch failed for '%s': %s", abs_id, e, exc_info=True)
            storygraph = sync_clients.get("StoryGraph")
            if storygraph and storygraph.is_configured():
                try:
                    storygraph._automatch_storygraph(book)
                except Exception as e:
                    web.logger.warning("Deferred StoryGraph automatch failed for '%s': %s", abs_id, e, exc_info=True)
            goodreads = sync_clients.get("Goodreads")
            if goodreads and goodreads.is_configured():
                try:
                    goodreads._automatch(book)
                except Exception as e:
                    web.logger.warning("Deferred Goodreads automatch failed for '%s': %s", abs_id, e, exc_info=True)
            fable = sync_clients.get("Fable")
            if fable and fable.is_configured():
                try:
                    fable._automatch(book)
                except Exception as e:
                    web.logger.warning("Deferred Fable automatch failed for '%s': %s", abs_id, e, exc_info=True)
        except Exception as e:
            web.logger.error("Deferred tracker automatch worker error: %s", e, exc_info=True)
        finally:
            web._TRACKER_AUTOMATCH_QUEUE.task_done()


def _visible_batch_items(items, token):
    """Expose which submitted batch item is being handed off to a worker."""
    web = _web_server()
    for idx, item in enumerate(items):
        with web._VISIBLE_BATCH_LOCK:
            if token in web._VISIBLE_BATCHES:
                web._VISIBLE_BATCHES[token]['current'] = idx
        yield item


def _spawn_user_background(fn, *args, label="background"):
    """Run `fn(*args)` on a daemon thread with the request's user context re-bound.

    Batch-match processing (artifact downloads, hash, transcript ingest, save,
    collection/shelf) is slow and N×, but none of it needs the response. We capture
    the active bundle + ambient user id/credentials in the request and re-bind them in
    the worker so `uc()` / `user_setting` / DB ownership resolve for the same user
    off-thread (a worker thread has no Flask request context). Errors are logged.

    In test mode (`create_app(test_container=...)`) it runs inline so integration
    tests observe the side effects right after the request — the request context is
    still active there, so `uc()` resolves normally without the re-bind.
    """
    web = _web_server()
    batch_token = None
    report_match = label == "batch-match-process" and fn is web._process_batch_queue
    kwargs = {}
    submitted_items = None
    if label in web._VISIBLE_BATCH_LABELS and args and isinstance(args[0], list) and args[0]:
        submitted_items = args[0]
        owner = web.current_user()
        batch_token = web.uuid.uuid4().hex
        # Only retain display metadata, never file paths or service credentials.
        safe_items = [
            {key: item.get(key) for key in (
                'abs_id', 'abs_title', 'audio_title', 'title', 'readalong_epub_requested'
            )} for item in args[0]
        ]
        with web._VISIBLE_BATCH_LOCK:
            web._VISIBLE_BATCHES[batch_token] = {
                'user_id': owner.id if owner else web.get_current_user_id(),
                'label': web._VISIBLE_BATCH_LABELS[label],
                'items': safe_items,
                'current': -1,
                'submitted_at': web.time.time(),
            }
        args = (_visible_batch_items(args[0], batch_token), *args[1:])

    if report_match and batch_token is not None:
        from src.web.match_queue_store import _retain_rejected_match

        def report(item: dict, state: str, reason: str | None) -> None:
            if state == "rejected":
                reason = reason or "The selected mapping could not be saved."
                try:
                    if not _retain_rejected_match(item, reason):
                        web.logger.warning("Batch Match could not restore rejected queue item")
                except Exception:
                    web.logger.warning("Batch Match could not restore rejected queue item", exc_info=True)
            with web._VISIBLE_BATCH_LOCK:
                batch = web._VISIBLE_BATCHES.get(batch_token)
                if batch is not None and batch['current'] >= 0:
                    batch['items'][batch['current']].update(outcome=state, reason=reason)
        kwargs["report"] = report

    def finish_visible_batch():
        if batch_token is not None:
            if report_match and submitted_items is not None:
                with web._VISIBLE_BATCH_LOCK:
                    active = web._VISIBLE_BATCHES.get(batch_token)
                    unfinished = [i for i, item in enumerate(active['items']) if not item.get('outcome')] if active else []
                for index in unfinished:
                    reason = "The batch stopped before this selection could be confirmed. Check your Library and retry."
                    with web._VISIBLE_BATCH_LOCK:
                        active['current'] = index
                    report(submitted_items[index], "rejected", reason)
            with web._VISIBLE_BATCH_LOCK:
                batch = web._VISIBLE_BATCHES.pop(batch_token, None)
                if report_match and batch:
                    previous = web._LAST_MATCH_BATCHES.get(batch['user_id'])
                    if not previous or previous['submitted_at'] <= batch['submitted_at']:
                        web._LAST_MATCH_BATCHES[batch['user_id']] = batch

    if web._BACKGROUND_TASKS_SYNCHRONOUS:
        try:
            fn(*args, **kwargs)
        except Exception as e:
            web.logger.error("%s failed: %s", label, e, exc_info=True)
        finally:
            finish_visible_batch()
        return

    bundle = web.uc()
    try:
        user = web.current_user()
        user_id = user.id if user is not None else None
    except Exception:
        user_id = None
    if user_id is None:
        user_id = web.get_current_user_id()
    creds = web.get_current_user_credentials()

    def runner():
        tok_bundle = web._active_bundle.set(bundle)
        tok_uid = web.set_current_user_id(user_id)
        tok_creds = web.set_current_user_credentials(creds)
        try:
            fn(*args, **kwargs)
        except Exception as e:
            web.logger.error("%s failed: %s", label, e, exc_info=True)
        finally:
            try:
                finish_visible_batch()
            finally:
                web.reset_current_user_credentials(tok_creds)
                web.reset_current_user_id(tok_uid)
                web._active_bundle.reset(tok_bundle)

    try:
        _get_background_executor().submit(runner)
    except Exception:
        finish_visible_batch()
        raise


def match_batch_summary(user_id: int | None) -> dict | None:
    """Return the latest actual Match All outcomes for this reader."""
    web = _web_server()
    with web._VISIBLE_BATCH_LOCK:
        candidates = [
            batch for batch in web._VISIBLE_BATCHES.values()
            if batch['user_id'] == user_id and batch['label'] == 'Match batch'
            and 'submitted_at' in batch
        ]
        previous = web._LAST_MATCH_BATCHES.get(user_id)
        if previous:
            candidates.append(previous)
        if not candidates:
            return None
        latest = max(candidates, key=lambda batch: batch['submitted_at'])
        if latest is previous:
            web._LAST_MATCH_BATCHES.pop(user_id, None)
        counts = {"completed": 0, "processing": 0, "rejected": 0, "waiting": 0}
        for item in latest["items"]:
            counts[item.get("outcome") or "waiting"] += 1
        counts["rejections"] = [
            {"title": item.get("abs_title") or item.get("audio_title") or item.get("title") or item.get("abs_id"),
             "reason": item.get("reason")}
            for item in latest["items"] if item.get("outcome") == "rejected"
        ]
        return counts
