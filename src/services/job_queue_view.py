"""Read-only snapshot helpers for the Job Queue page (issue #529).

This deliberately does not schedule work: the Add Book staging list, in-process
batch handoffs and database jobs have different lifetimes and no global FIFO.
"""
from datetime import datetime, timedelta, timezone
from math import isfinite

from src.utils.time_utils import utcnow

# A delivered copy still not found this long after its request asks the reader to search for it.
_UNFOUND_DELIVERY_GRACE = timedelta(hours=1)
# A scan in flight; "scheduled" is left out because it can wait forever without a scan destination.
_SCAN_PENDING = ("claimed", "accepted", "coalesced", "waiting_scope", "uncertain")


def _title(item: dict) -> str:
    return (item.get("audio_title") or item.get("abs_title") or
            item.get("title") or item.get("abs_id") or "Untitled book")


def _percent(value: object) -> float:
    try:
        fraction = float(value)
        return round(max(0, min(100, fraction * 100)), 1) if isfinite(fraction) else 0
    except (TypeError, ValueError, OverflowError):
        return 0


def _aligning_label(alignment) -> str:
    """'Aligning', naming the remote worker when one holds the book's lease."""
    owner = getattr(alignment, "lease_owner", None) if getattr(alignment, "lease_id", None) else None
    return f"Aligning on worker {owner}" if isinstance(owner, str) and owner else "Aligning"


def _entry(title: str, operation: str, status: str, *, detail: str = "",
           epub3: bool = False, percent: float | None = None,
           timestamp: float | None = None, order: int | None = None,
           queue_key: str | None = None, can_move_up: bool = False,
           can_move_down: bool = False, queue: str = 'staged',
           alignment_rank: int | None = None, book_id: str | None = None) -> dict:
    return {
        "title": str(title),
        "operation": operation,
        "status": status,
        "detail": str(detail or ""),
        "epub3": bool(epub3),
        "percent": percent,
        "timestamp": timestamp,
        "order": order,
        "queue_key": queue_key,
        "queue": queue,
        "alignment_rank": alignment_rank,
        "book_id": book_id,
        "can_move_up": can_move_up,
        "can_move_down": can_move_down,
    }


def build_job_queue_view(staged_items: list[dict], batches: list[dict],
                         books: list, jobs: list, active_readalong_ids: set[str],
                         now: float | None = None,
                         alignment_queue: list | None = None,
                         alignment_movable_ids: set[str] | None = None,
                         preflights: dict[str, dict] | None = None) -> dict[str, list[dict]]:
    """Combine visible work sources without pretending they share a scheduler.

    `batches` contains in-process handoffs only. A restart loses those entries,
    so persisted book/job states are shown separately and incomplete read-along
    rows without a live reservation are reported as interrupted, not running.
    """
    if now is None:
        now = datetime.now(timezone.utc).timestamp()
    pending, running, recent = [], [], []
    alignment_queue = alignment_queue or []
    alignment_movable_ids = alignment_movable_ids or set()
    alignment_positions = {book.abs_id: i for i, book in enumerate(alignment_queue, 1)}
    movable_order = [book.abs_id for book in alignment_queue
                     if book.abs_id in alignment_movable_ids]

    staged_keys = [item.get('bridge_key') or item.get('abs_id') for item in staged_items]
    for idx, item in enumerate(staged_items, 1):
        key = staged_keys[idx - 1]
        # A missing or duplicate identifier cannot be safely moved by a request.
        can_reorder = bool(isinstance(key, str) and key and staged_keys.count(key) == 1)
        pending.append(_entry(
            _title(item), "Add Book", "rejected" if item.get("queue_error") else "staged",
            detail=(item.get("queue_error") or "In Add Book; not yet submitted for processing"),
            epub3=item.get("readalong_epub_requested"), order=idx,
            queue_key=key if can_reorder else None,
            can_move_up=can_reorder and idx > 1,
            can_move_down=can_reorder and idx < len(staged_items),
        ))

    for batch in batches:
        items = batch["items"]
        current = batch["current"]
        for idx, item in enumerate(items):
            # Earlier items were already handed off and no longer wait here.
            if idx < current:
                continue
            entry = _entry(
                _title(item), batch["label"], "running" if idx == current else "queued",
                detail=("Submitting this book to its worker" if idx == current
                        else "Waiting in submitted batch"),
                epub3=item.get("readalong_epub_requested"), order=idx + 1,
            )
            (running if idx == current else pending).append(entry)

    by_id = {book.abs_id: book for book in books}
    latest = {}
    for job in jobs:
        if job.abs_id not in by_id:
            continue
        key = (job.abs_id, job.kind or "alignment")
        earlier = latest.get(key)
        if earlier is None or (job.last_attempt or 0, job.id or 0) > (
                earlier.last_attempt or 0, earlier.id or 0):
            latest[key] = job

    for abs_id, book in by_id.items():
        title = book.abs_title or book.audio_title or abs_id
        status = book.status or ""
        alignment = latest.get((abs_id, "alignment"))
        epub_intent = bool(getattr(book, "readalong_epub_requested", False))
        alignment_pct = _percent(alignment.progress) if alignment else None
        if status in {"pending", "processing", "forging"}:
            position = alignment_positions.get(abs_id) if status == 'pending' else None
            own_position = (movable_order.index(abs_id)
                            if abs_id in movable_order else None)
            (pending if status == "pending" else running).append(_entry(
                title, "Forge / Alignment", "queued" if status == "pending" else "running",
                detail=(f"#{position} of {len(alignment_queue)} waiting for alignment"
                        if position is not None else
                        {"pending": "Awaiting background processing",
                         "processing": _aligning_label(alignment),
                         "forging": "Forging"}.get(status)),
                epub3=epub_intent, percent=alignment_pct,
                timestamp=getattr(alignment, "last_attempt", None),
                queue_key=abs_id if own_position is not None else None,
                can_move_up=own_position is not None and own_position > 0,
                can_move_down=own_position is not None and own_position < len(movable_order) - 1,
                queue='alignment', alignment_rank=position, book_id=abs_id,
            ))
        elif status in {"error", "failed_retry_later", "failed_permanent"}:
            recent.append(_entry(
                title, "Forge / Alignment", "failed",
                detail=(getattr(alignment, "last_error", None) or status),
                epub3=epub_intent, percent=alignment_pct,
                timestamp=getattr(alignment, "last_attempt", None), book_id=abs_id,
            ))
        elif (alignment and (alignment.progress or 0) >= 1.0
              and (alignment.last_attempt or 0) >= now - 7 * 86400):
            recent.append(_entry(
                title, "Forge / Alignment", "completed", detail="Alignment completed",
                percent=alignment_pct, timestamp=alignment.last_attempt,
            ))

        readalong = latest.get((abs_id, "readalong"))
        if epub_intent:
            pending.append(_entry(
                title, "EPUB3 Read-along", "awaiting alignment",
                detail="Requested; generation starts after alignment finishes",
                epub3=True,
            ))
        if readalong is not None:
            progress = _percent(readalong.progress)
            stamp = readalong.last_attempt
            if (readalong.progress or 0) >= 1.0:
                state = "completed"
            elif readalong.last_error:
                state = "failed"
            elif abs_id in active_readalong_ids:
                state = "running"
            else:
                state = "interrupted"
            if state == "running" or (stamp or 0) >= now - 7 * 86400:
                detail = (readalong.last_error if state in {"failed", "completed"} and readalong.last_error
                          else readalong.stage or state.capitalize())
                (running if state == "running" else recent).append(_entry(
                    title, "EPUB3 Read-along", state, detail=detail, epub3=True,
                    percent=progress, timestamp=stamp,
                ))

    # Keep the other waiting groups in place, but display pending alignments
    # in precisely the same global order that the sync worker uses.
    alignment_slots = [i for i, entry in enumerate(pending)
                       if entry['queue'] == 'alignment' and entry['alignment_rank'] is not None]
    aligned_entries = sorted((pending[i] for i in alignment_slots),
                             key=lambda entry: entry['alignment_rank'])
    for index, entry in zip(alignment_slots, aligned_entries):
        pending[index] = entry

    recent.sort(key=lambda row: row["timestamp"] or 0, reverse=True)
    sections = {"pending": pending, "running": running, "recent": recent[:25]}
    for entries in sections.values():
        for entry in entries:
            if entry.get("book_id") and (preflights or {}).get(entry["book_id"]):
                entry["preflight"] = preflights[entry["book_id"]]
    return sections


def acquisition_unfound_deliveries(job: dict) -> list[str]:
    """Halves delivered an hour ago or more that the library check still has not found."""
    unfound = []
    for kind, prefix in (("ebook", "ebook"), ("audiobook", "audio")):
        if (job.get(f"{prefix}_library_state") == "waiting_import" and not job.get(f"{prefix}_source_id")
                and not job.get("linked_abs_id")
                and not (kind == "audiobook" and job.get("scan_state") in _SCAN_PENDING)
                and any(r.get("media_kind") == kind and isinstance(r.get("delivered_at"), datetime)
                        and utcnow() - r["delivered_at"] >= _UNFOUND_DELIVERY_GRACE
                        for r in job.get("requests") or [])):
            unfound.append(kind)
    return unfound


def acquisition_job_needs_choice(job: dict) -> bool:
    """True when a saved book request waits on the reader: a release pick, an edition choice,
    a failed request or a delivered copy the library check has not found."""
    requests = job.get("requests") or []
    if acquisition_unfound_deliveries(job):
        return True
    for kind, prefix in (("ebook", "ebook"), ("audiobook", "audio")):
        if job.get(f"{prefix}_submission_state") in ("needs_release", "failed"):
            return True
        if job.get(f"{prefix}_library_state") == "needs_review" and (job.get("review_candidates") or {}).get(kind):
            return True
        half = [r for r in requests if r.get("media_kind") == kind]
        # Accepted, then the provider failed or declined it: the panel offers a new request.
        if (kind in (job.get("formats") or []) and not job.get(f"{prefix}_source_id") and half
                and all(r.get("status") in ("failed", "declined", "cancelled") for r in half)
                and any(r.get("status") in ("failed", "declined") and not r.get("dismissed") for r in half)):
            return True
    return any(
        receipt.get("decision_action") == "pick_release" and not receipt.get("dismissed")
        and receipt.get("status") not in ("cancelled", "paired", "failed", "declined")
        for receipt in requests
    )


def order_acquisition_jobs(jobs: list[dict], bridge_statuses: dict) -> list[dict]:
    """Flag each job ``needs_choice``/``done`` and order: needs a choice, in progress, done (newest first within each)."""
    for job in jobs:
        job["needs_choice"] = acquisition_job_needs_choice(job)
        job["unfound_deliveries"] = acquisition_unfound_deliveries(job)
        job["done"] = bool(job.get("linked_abs_id")) and bridge_statuses.get(job["linked_abs_id"]) == "active"
    return sorted(jobs, key=lambda job: 0 if job["needs_choice"] else 2 if job["done"] else 1)
