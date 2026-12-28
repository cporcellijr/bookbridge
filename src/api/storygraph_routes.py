import logging
import re
import time

from flask import Blueprint, flash, g, jsonify, redirect, request, url_for

from src.api.hardcover_routes import MOVE_FAILED
from src.api.storygraph_client import shelf_lock
from src.db.models import StorygraphDetails
from src.utils.ebook_utils import resolve_ebook_identifiers
from src.utils.user_config import global_fallback_allowed

logger = logging.getLogger(__name__)

storygraph_bp = Blueprint("storygraph", __name__)

_database_service = None
_container = None


def init_storygraph_routes(database_service, container):
    global _database_service, _container
    _database_service = database_service
    _container = container


def _get_dependencies():
    if _database_service is None or _container is None:
        logger.error("StoryGraph routes not initialized")
        return (
            None,
            None,
            (
                jsonify({"found": False, "message": "StoryGraph routes not initialized"}),
                500,
            ),
        )
    return _database_service, _container, None


def _active_user_clients(container):
    user = getattr(g, "current_user", None)
    if user is None:
        return None
    try:
        return container.user_client_registry().get_clients(user.id)
    except Exception as exc:
        # A user whose per-user bundle can't be built must NOT silently fall
        # through to the global (admin) client — that would land their StoryGraph
        # write on the primary admin's account. Only the primary admin shares
        # the global config, so only for them is the fallback safe.
        if global_fallback_allowed(_database_service, user):
            logger.debug("Falling back to global StoryGraph route clients for the primary admin: %s", exc)
            return None
        logger.error(
            "Could not build per-user StoryGraph clients for user %s: %s",
            getattr(user, "id", "?"), exc, exc_info=True,
        )
        raise


def _storygraph_client(container):
    clients = _active_user_clients(container)
    return clients.storygraph_client if clients is not None else container.storygraph_client()


def _abs_client(container):
    clients = _active_user_clients(container)
    return clients.abs_client if clients is not None else container.abs_client()


def _booklore_client(container):
    clients = _active_user_clients(container)
    return clients.booklore_client if clients is not None else container.booklore_client()


def _bookorbit_client(container):
    clients = _active_user_clients(container)
    return clients.bookorbit_client if clients is not None else container.bookorbit_client()


def _kavita_client(container):
    clients = _active_user_clients(container)
    if clients is not None:
        return getattr(clients, "kavita_client", None)
    provider = getattr(container, "kavita_client", None)
    return provider() if provider else None


def _user_may_modify_book(database_service, abs_id: str) -> bool:
    user = getattr(g, "current_user", None)
    if user is None:
        return True
    if getattr(user, "is_admin", False):
        return True
    try:
        return database_service.is_user_linked(user.id, abs_id)
    except Exception:
        return False


def _forbidden_book_response():
    return jsonify({"found": False, "error": "Forbidden: you have not claimed this book"}), 403


def _get_abs_metadata(abs_id: str, database_service, container):
    book = database_service.get_book(abs_id)
    if not book:
        return None, None

    item = _abs_client(container).get_item_details(abs_id)
    if item:
        return book, item.get("media", {}).get("metadata", {}) or {}

    # Ebook-only book (no ABS item): fall back to the EPUB's embedded metadata
    # (downloaded from the hosting library when not on local disk), normalized to
    # the ABS metadata shape the caller expects.
    try:
        ebook_meta = resolve_ebook_identifiers(
            container.ebook_parser(), book,
            _booklore_client(container), _bookorbit_client(container),
            _kavita_client(container),
        )
    except Exception as exc:
        logger.warning("Failed to read EPUB metadata for %s: %s", abs_id, exc, exc_info=True)
        ebook_meta = {}

    if ebook_meta.get("title") or book.abs_title:
        return book, {
            "title": ebook_meta.get("title") or book.abs_title or "",
            "authorName": ebook_meta.get("author") or "",
            "isbn": ebook_meta.get("isbn") or "",
            "asin": ebook_meta.get("asin") or "",
        }

    return book, None


def _match_strategy(meta: dict) -> str:
    if meta.get("isbn"):
        return "isbn"
    if meta.get("asin"):
        return "asin"
    if meta.get("title") and meta.get("authorName"):
        return "title_author"
    return "title"


def _storygraph_rating_fields(storygraph_client, book_id: str) -> dict:
    try:
        rating_info = storygraph_client.get_book_rating(book_id) or {}
    except Exception as exc:
        logger.warning("Failed to fetch StoryGraph rating for %s: %s", book_id, exc, exc_info=True)
        rating_info = {}
    if not isinstance(rating_info, dict):
        rating_info = {}

    rating = rating_info.get("rating")
    review_count = rating_info.get("review_count")
    return {
        "storygraph_rating": rating,
        "storygraph_review_count": review_count,
        "storygraph_rating_updated_at": time.time() if rating is not None or review_count is not None else None,
    }


def _is_book_reference(text: str) -> bool:
    """Whether typed text is a StoryGraph link or book ID rather than words to search for."""
    return "/books/" in text or bool(re.fullmatch(r"[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", text))


@storygraph_bp.route("/api/storygraph/resolve", methods=["GET"])
def api_storygraph_resolve():
    database_service, container, error_response = _get_dependencies()
    if error_response:
        return error_response

    abs_id = request.args.get("abs_id", "").strip()
    manual_input = request.args.get("input", "").strip()
    picked_id = request.args.get("book_id", "").strip()

    if not abs_id:
        return jsonify({"found": False, "message": "Missing abs_id parameter"}), 400
    if not _user_may_modify_book(database_service, abs_id):
        return _forbidden_book_response()

    storygraph_client = _storygraph_client(container)
    if not storygraph_client.is_configured():
        return jsonify({"found": False, "message": "StoryGraph not configured"}), 400

    existing_details = database_service.get_storygraph_details(abs_id)
    match = None
    author = ""

    if picked_id or _is_book_reference(manual_input):
        match = storygraph_client.resolve_book_from_input(picked_id or manual_input)
    elif manual_input:
        results = storygraph_client.search_books(manual_input)
        if len(results) > 1:
            return jsonify({"found": False, "results": results})
        match = results[0] if results else None
    elif existing_details and existing_details.storygraph_book_id:
        match = storygraph_client.resolve_book_from_input(existing_details.storygraph_book_id)

    if not match and not (picked_id or manual_input):
        book, meta = _get_abs_metadata(abs_id, database_service, container)
        if not book:
            return jsonify({"found": False, "message": "Book not found"}), 404
        if meta is None:
            return jsonify({"found": False, "message": "Could not fetch book metadata from ABS"}), 502

        title = meta.get("title") or book.abs_title or ""
        author = meta.get("authorName") or ""
        isbn = meta.get("isbn") or meta.get("asin") or ""
        match = storygraph_client.resolve_book(title=title, author=author, isbn=isbn)

    if not match:
        blocked = storygraph_client.block_message()
        return jsonify(
            {
                "found": False,
                "message": blocked or "Could not find book. Please enter a StoryGraph URL, book ID, or search text.",
            }
        ), 502 if blocked else 404

    book_id = str(match.get("book_id") or "").strip()
    if not book_id:
        return jsonify({"found": False, "message": "StoryGraph did not return a book id"}), 502

    rating_fields = _storygraph_rating_fields(storygraph_client, book_id)
    if existing_details and str(existing_details.storygraph_book_id) == book_id and (
        rating_fields.get("storygraph_rating") is not None
        or rating_fields.get("storygraph_review_count") is not None
    ):
        try:
            database_service.save_storygraph_rating(
                abs_id, book_id, rating_fields.get("storygraph_rating"),
                rating_fields.get("storygraph_review_count"), rating_fields.get("storygraph_rating_updated_at"))
        except Exception as exc:
            logger.warning("Failed to save StoryGraph rating for %s: %s", abs_id, exc, exc_info=True)

    edition_page = _fetch_edition_page(storygraph_client, book_id, 1)
    if edition_page is None:
        return jsonify({
            "found": False,
            "message": storygraph_client.block_message() or "Failed to load StoryGraph editions",
        }), 502

    linked = bool(existing_details and str(existing_details.storygraph_book_id) == book_id)
    return jsonify(
        {
            "found": True,
            "book_id": book_id,
            "title": match.get("title") or "",
            "author": match.get("author") or author or "",
            "url": match.get("url") or storygraph_client.book_url(book_id),
            "rating": rating_fields.get("storygraph_rating"),
            "review_count": rating_fields.get("storygraph_review_count"),
            "linked": linked,
            "linked_edition_id": existing_details.storygraph_edition_id if linked else None,
            **edition_page,
        }
    )


def _fetch_edition_page(storygraph_client, book_id: str, page: int) -> dict | None:
    try:
        result = storygraph_client.get_book_editions_page(book_id, page)
        if isinstance(result, dict) and isinstance(result.get("editions"), list):
            return {"editions": result["editions"], "has_more": bool(result.get("has_more"))}
    except Exception as exc:
        logger.warning("Failed to fetch StoryGraph editions for %s: %s", book_id, exc, exc_info=True)
    return None


@storygraph_bp.route("/api/storygraph/editions", methods=["GET"])
def api_storygraph_editions():
    """Fetch one additional edition page using the requesting reader's client."""
    database_service, container, error_response = _get_dependencies()
    if error_response:
        return error_response

    abs_id = request.args.get("abs_id", "").strip()
    book_id = request.args.get("book_id", "").strip()
    page = request.args.get("page", type=int)
    if not abs_id or not re.fullmatch(r"[A-Za-z0-9-]{1,128}", book_id) or page is None or page < 2:
        return jsonify({"error": "Invalid edition page request"}), 400
    if not _user_may_modify_book(database_service, abs_id):
        return _forbidden_book_response()
    if not database_service.get_book(abs_id):
        return jsonify({"error": "Book not found"}), 404

    storygraph_client = _storygraph_client(container)
    if not storygraph_client.is_configured():
        return jsonify({"error": "StoryGraph not configured"}), 400

    result = _fetch_edition_page(storygraph_client, book_id, page)
    if result is None:
        return jsonify({"error": "Failed to load StoryGraph editions"}), 502
    return jsonify(result)


def _replace_wrong_book(database_service, storygraph_client, abs_id: str, old_details, book_id: str,
                        edition_id: str = "") -> bool:
    """When a link will name another book, move the reader's status and history to it and drop the wrong one.

    False means the wrong book is still there; the link should then stay as it is, so a new try can finish this.
    """
    old_id = (old_details.storygraph_edition_id or old_details.storygraph_book_id) if old_details else None
    new_id = edition_id or book_id
    user_id = getattr(getattr(g, "current_user", None), "id", None)
    if not old_id or str(old_details.storygraph_book_id) == book_id or old_id == new_id:
        return True
    if not database_service.is_readers_only_link("storygraph", old_id, abs_id, user_id):
        logger.info("StoryGraph: keeping %s on the lists; it isn't only linked to this reader's %s", old_id, abs_id)
        return True
    try:
        if storygraph_client.replace_book(old_id, new_id):
            logger.info("StoryGraph: link corrected, %s replaced by %s", old_id, new_id)
            return True
        logger.warning("StoryGraph: could not replace %s by %s; the link stays as it is", old_id, new_id)
    except Exception as exc:
        logger.warning("Failed to replace StoryGraph book %s: %s", old_id, exc, exc_info=True)
    return False


@storygraph_bp.route("/link-storygraph/<abs_id>", methods=["POST"])
@shelf_lock()
def link_storygraph(abs_id):
    database_service, container, error_response = _get_dependencies()
    if error_response:
        return error_response
    if not _user_may_modify_book(database_service, abs_id):
        if request.is_json:
            return jsonify({"success": False, "error": "Forbidden: you have not claimed this book"}), 403
        return "Forbidden: you have not claimed this book", 403

    storygraph_client = _storygraph_client(container)
    if not storygraph_client.is_configured():
        if request.is_json:
            return jsonify({"error": "StoryGraph not configured"}), 400
        flash("StoryGraph not configured", "error")
        return redirect(url_for("index"))

    if request.is_json:
        data = request.get_json() or {}
        book_id = str(data.get("book_id") or "").strip()
        url = (data.get("url") or "").strip()
        title = (data.get("title") or "").strip()

        if not book_id and url:
            resolved = storygraph_client.resolve_book_from_input(url)
            if resolved:
                book_id = str(resolved.get("book_id") or "").strip()
                title = title or resolved.get("title") or ""
                url = url or resolved.get("url") or ""

        if not book_id:
            return jsonify({"error": "Missing book_id"}), 400

        edition_id = str(data.get("edition_id") or "").strip()
        pages = data.get("pages")
        audio_seconds = data.get("audio_seconds")
        if (pages is None or pages == 0) and audio_seconds:
            pages = -1

        # Handle edition switch if needed
        existing_details = database_service.get_storygraph_details(abs_id)
        if (existing_details and edition_id and str(existing_details.storygraph_book_id) == book_id
                and existing_details.storygraph_edition_id != edition_id):
            try:
                storygraph_client.switch_edition(existing_details.storygraph_edition_id or existing_details.storygraph_book_id, edition_id)
            except Exception as exc:
                logger.warning("Failed to switch StoryGraph edition: %s", exc, exc_info=True)
        elif not existing_details and edition_id and book_id != edition_id:
             # If new link and edition is different from parent, try to switch
             try:
                storygraph_client.switch_edition(book_id, edition_id)
             except Exception as exc:
                logger.warning("Failed to switch StoryGraph edition: %s", exc, exc_info=True)

        _, meta = _get_abs_metadata(abs_id, database_service, container)
        details = StorygraphDetails(
            abs_id=abs_id,
            storygraph_book_id=book_id,
            storygraph_url=url or storygraph_client.book_url(book_id),
            storygraph_edition_id=edition_id or None,
            storygraph_pages=pages,
            **_storygraph_rating_fields(storygraph_client, book_id),
            isbn=(meta or {}).get("isbn"),
            asin=(meta or {}).get("asin"),
            matched_by="manual",
        )

        if not _replace_wrong_book(database_service, storygraph_client, abs_id, existing_details, book_id, edition_id):
            return jsonify({"error": MOVE_FAILED, "not_moved": True}), 502
        try:
            database_service.save_storygraph_details(details)
            try:
                # To Read only for a book that isn't on your lists yet; a book you've read or are
                # reading keeps its status.
                storygraph_client.add_to_read_if_untracked(edition_id or book_id)
            except Exception as exc:
                logger.warning("Failed to set StoryGraph status: %s", exc, exc_info=True)
            return jsonify({"success": True, "title": title})
        except Exception as exc:
            logger.error("Failed to save StoryGraph details: %s", exc, exc_info=True)
            return jsonify({"error": "Database update failed"}), 500

    manual_input = request.form.get("storygraph_url", "").strip()
    if not manual_input:
        return redirect(url_for("index"))

    resolved = storygraph_client.resolve_book_from_input(manual_input)
    if not resolved or not resolved.get("book_id"):
        flash(f"Could not find StoryGraph book for: {manual_input}", "error")
        return redirect(url_for("index"))

    _, meta = _get_abs_metadata(abs_id, database_service, container)
    details = StorygraphDetails(
        abs_id=abs_id,
        storygraph_book_id=str(resolved["book_id"]),
        storygraph_url=resolved.get("url") or storygraph_client.book_url(str(resolved["book_id"])),
        **_storygraph_rating_fields(storygraph_client, str(resolved["book_id"])),
        isbn=(meta or {}).get("isbn"),
        asin=(meta or {}).get("asin"),
        matched_by="manual",
    )

    try:
        old_details = database_service.get_storygraph_details(abs_id)
        if not _replace_wrong_book(database_service, storygraph_client, abs_id, old_details, str(resolved["book_id"])):
            flash(MOVE_FAILED, "error")
            return redirect(url_for("index"))
        database_service.save_storygraph_details(details)
        try:
            storygraph_client.add_to_read_if_untracked(str(resolved["book_id"]))
        except Exception as exc:
            logger.warning("Failed to set StoryGraph status: %s", exc, exc_info=True)
        flash(f"Linked StoryGraph: {resolved.get('title') or resolved['book_id']}", "success")
    except Exception as exc:
        logger.error("Failed to save StoryGraph details: %s", exc, exc_info=True)
        flash("Database update failed", "error")

    return redirect(url_for("index"))
