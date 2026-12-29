# Hardcover Routes - Flask Blueprint for Hardcover API endpoints
import logging
import re

from flask import Blueprint, jsonify, request, redirect, url_for, flash, g

from src.api.hardcover_client import shelf_lock
from src.utils.ebook_utils import resolve_ebook_identifiers
from src.utils.user_config import global_fallback_allowed

logger = logging.getLogger(__name__)

MOVE_FAILED = (
    "Your reading history could not be moved off the old book, so the link was not changed. "
    "Try again, or remove the old book there yourself and link again."
)

# Create Blueprint for Hardcover endpoints
hardcover_bp = Blueprint("hardcover", __name__)

# Module-level references - set via init_hardcover_routes()
_database_service = None
_container = None


def init_hardcover_routes(database_service, container):
    """Initialize Hardcover routes with required dependencies."""
    global _database_service, _container
    _database_service = database_service
    _container = container


def _get_dependencies():
    if _database_service is None or _container is None:
        logger.error("❌ Hardcover routes not initialized")
        return (
            None,
            None,
            (
                jsonify(
                    {"found": False, "message": "Hardcover routes not initialized"}
                ),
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
        # through to the global (admin) client — that would land their Hardcover
        # write on the primary admin's account. Only the primary admin shares
        # the global config, so only for them is the fallback safe.
        if global_fallback_allowed(_database_service, user):
            logger.debug("Falling back to global Hardcover route clients for the primary admin: %s", exc)
            return None
        logger.error(
            "Could not build per-user Hardcover clients for user %s: %s",
            getattr(user, "id", "?"), exc, exc_info=True,
        )
        raise


def _hardcover_client(container):
    clients = _active_user_clients(container)
    return clients.hardcover_client if clients is not None else container.hardcover_client()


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


def _search_results(hardcover_client, text: str) -> list[dict]:
    """Books for typed text, best match first. A bare ID or slug comes before the title matches."""
    results = hardcover_client.search_books(text)
    exact = None if " " in text else hardcover_client.resolve_book_from_input(text)
    if not exact:
        return results
    book_id = exact["book_id"]
    listed = next((book for book in results if book["book_id"] == book_id), None) or {
        "book_id": book_id,
        "title": exact.get("title"),
        "author": hardcover_client.get_book_author(book_id) or "",
        "slug": exact.get("slug"),
    }
    return [listed] + [book for book in results if book["book_id"] != book_id]


def _replace_wrong_book(database_service, hardcover_client, abs_id: str, old_details, book_id, edition_id) -> bool:
    """When a link will name another book, move the reader's shelf entry to it and drop the wrong one.

    False means the wrong book is still there; the link should then stay as it is, so a new try can finish this.
    """
    old_id = old_details.hardcover_book_id if old_details else None
    user_id = getattr(getattr(g, "current_user", None), "id", None)
    if not old_id or str(old_id) == str(book_id) or not hardcover_client.is_configured():
        return True
    if database_service.get_hardcover_blocked(abs_id, user_id) is True:
        return True
    if not database_service.is_readers_only_link("hardcover", old_id, abs_id, user_id):
        logger.info("Hardcover: keeping book %s on the shelf; it isn't only linked to this reader's %s", old_id, abs_id)
        return True
    try:
        if hardcover_client.replace_user_book(old_id, book_id, edition_id):
            logger.info("Hardcover: link corrected, book %s replaced by %s", old_id, book_id)
            return True
        logger.warning("⚠️ Hardcover: could not replace book %s by %s; the link stays as it is", old_id, book_id)
    except Exception as e:
        logger.warning(f"⚠️ Failed to replace Hardcover book {old_id}: {e}", exc_info=True)
    return False


def _save_link(database_service, hardcover_client, details, old_details) -> None:
    """Save a link; one to another book forgets the position posted to the old one, so the next sync posts it again."""
    database_service.save_hardcover_details(details)
    if old_details and str(old_details.hardcover_book_id) != str(details.hardcover_book_id):
        database_service.delete_state(details.abs_id, "hardcover")
    user_id = getattr(getattr(g, "current_user", None), "id", None)
    if not hardcover_client.adds_on_link() or database_service.get_hardcover_blocked(details.abs_id, user_id) is True:
        return
    # Preserve the reader's existing shelf status.
    try:
        hardcover_client.get_or_add_user_book(
            int(details.hardcover_book_id), int(details.hardcover_edition_id) if details.hardcover_edition_id else None
        )
    except Exception as e:
        logger.warning(f"⚠️ Failed to set Hardcover status: {e}", exc_info=True)


@hardcover_bp.route("/api/hardcover/block/<abs_id>", methods=["GET", "POST"])
def api_hardcover_block(abs_id: str):
    """Read or set whether this reader keeps a book off Hardcover. JSON ``{"blocked": true|false}``."""
    database_service, _, error_response = _get_dependencies()
    if error_response:
        return error_response
    user_id = getattr(getattr(g, "current_user", None), "id", None)
    if request.method == "POST":
        payload = request.get_json(silent=True)
        blocked = payload.get("blocked") if isinstance(payload, dict) else None
        if not isinstance(blocked, bool):
            return jsonify({"error": "blocked must be true or false"}), 400
        if not database_service.set_hardcover_blocked(abs_id, blocked, user_id):
            return jsonify({"error": "Not found"}), 404
        logger.info("Hardcover: %s is %s Hardcover for user %s", abs_id, "kept off" if blocked else "allowed on", user_id)
        return jsonify({"blocked": blocked})
    blocked = database_service.get_hardcover_blocked(abs_id, user_id)
    if blocked is None:
        return jsonify({"error": "Not found"}), 404
    return jsonify({"blocked": blocked})


@hardcover_bp.route("/api/hardcover/resolve", methods=["GET"])
def api_hardcover_resolve():
    """
    Resolve a Hardcover book and return all editions.
    Auto-matches using book metadata if neither input nor book_id is provided.
    Typed text that fits several books returns them as "results" to pick from.

    GET /api/hardcover/resolve?abs_id={abs_id}&input={optional_text_url_or_id}&book_id={optional_picked_id}
    """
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

    hardcover_client = _hardcover_client(container)
    if not hardcover_client.is_configured():
        return jsonify({"found": False, "message": "Hardcover not configured"}), 400

    book_data = None
    author = None
    existing_details = database_service.get_hardcover_details(abs_id)

    if picked_id or "/books/" in manual_input:
        book_data = hardcover_client.resolve_book_from_input(picked_id or manual_input)
    elif manual_input:
        results = _search_results(hardcover_client, manual_input)
        if len(results) > 1:
            return jsonify({"found": False, "results": results})
        book_data = results[0] if results else None
    else:
        # Check if there's an existing Hardcover link for this ABS book
        if existing_details and existing_details.hardcover_book_id:
            # Use the existing linked book instead of auto-matching
            book_data = hardcover_client.resolve_book_from_input(
                existing_details.hardcover_book_id
            )

        if not book_data:
            # No existing link (or fetch failed) - fall back to auto-match from metadata
            book = database_service.get_book(abs_id)
            if not book:
                return jsonify({"found": False, "message": "Book not found"}), 404

            # Get metadata from ABS; for ebook-only books (no ABS item), fall back to the
            # EPUB's embedded identifiers (downloaded from the hosting library if needed).
            item = _abs_client(container).get_item_details(abs_id)
            isbn = asin = title = author = None
            if item:
                meta = item.get("media", {}).get("metadata", {})
                isbn = meta.get("isbn")
                asin = meta.get("asin")
                title = meta.get("title")
                author = meta.get("authorName")
            if not isbn:
                ebook_meta = resolve_ebook_identifiers(
                    container.ebook_parser(), book,
                    _booklore_client(container), _bookorbit_client(container),
                    _kavita_client(container),
                )
                title = title or ebook_meta.get("title") or book.abs_title
                author = author or ebook_meta.get("author")
                isbn = isbn or ebook_meta.get("isbn")
                asin = asin or ebook_meta.get("asin")

            if not title:
                return jsonify(
                    {
                        "found": False,
                        "message": "Could not fetch book metadata",
                    }
                ), 502

            # Try match cascade: ISBN -> ASIN -> title+author -> title only
            if isbn:
                book_data = hardcover_client.search_by_isbn(isbn)

            if not book_data and asin:
                book_data = hardcover_client.search_by_isbn(asin)

            if not book_data and title and author:
                book_data = hardcover_client.search_by_title_author(title, author)

            if not book_data and title:
                book_data = hardcover_client.search_by_title_author(title, "")

    if not book_data:
        return jsonify(
            {
                "found": False,
                "message": "Could not find book. Please enter a Hardcover URL, book ID, or search text.",
            }
        ), 404

    # Fetch all editions for this book
    book_id = book_data["book_id"]
    editions = hardcover_client.get_book_editions(book_id)

    # Get author from Hardcover (prefer over ABS since we're linking to Hardcover)
    hardcover_author = hardcover_client.get_book_author(book_id)

    # Only show linked_edition_id if we're displaying the same book that's linked
    linked_edition_id = None
    if existing_details and str(existing_details.hardcover_book_id) == str(book_id):
        linked_edition_id = existing_details.hardcover_edition_id

    return jsonify(
        {
            "found": True,
            "book_id": book_id,
            "title": book_data.get("title"),
            "author": hardcover_author or author or "",
            "slug": book_data.get("slug"),
            "editions": editions,
            "linked_edition_id": linked_edition_id,
        }
    )


@hardcover_bp.route("/link-hardcover/<abs_id>", methods=["POST"])
@shelf_lock()
def link_hardcover(abs_id):
    """
    Link a book to Hardcover with a specific edition.
    Supports both JSON (new modal flow) and form data (legacy flow).
    """
    from src.db.models import HardcoverDetails

    database_service, container, error_response = _get_dependencies()
    if error_response:
        return error_response
    if not _user_may_modify_book(database_service, abs_id):
        if request.is_json:
            return jsonify({"success": False, "error": "Forbidden: you have not claimed this book"}), 403
        return "Forbidden: you have not claimed this book", 403

    # Check if JSON request (new flow) or form data (legacy flow)
    if request.is_json:
        data = request.get_json()
        book_id = data.get("book_id")
        edition_id = data.get("edition_id")
        pages = data.get("pages")
        audio_seconds = data.get("audio_seconds")
        title = data.get("title")
        slug = data.get("slug")

        if not re.fullmatch(r"\s*\d+\s*", str(book_id or "")):
            return jsonify({"error": "Missing book_id"}), 400
        book_id = int(book_id)

        try:
            # Use pages if available, otherwise use -1 for audiobooks (indicates no page count)
            hardcover_pages = (
                pages if pages is not None else (-1 if audio_seconds else None)
            )

            hardcover_details = HardcoverDetails(
                abs_id=abs_id,
                hardcover_book_id=str(book_id),
                hardcover_slug=slug,
                hardcover_edition_id=str(edition_id) if edition_id else None,
                hardcover_pages=hardcover_pages,
                hardcover_audio_seconds=audio_seconds if audio_seconds else None,
                matched_by="manual",
            )

            hardcover_client = _hardcover_client(container)
            old_details = database_service.get_hardcover_details(abs_id)
            if not _replace_wrong_book(database_service, hardcover_client, abs_id, old_details, book_id, edition_id):
                return jsonify({"error": MOVE_FAILED, "not_moved": True}), 502
            _save_link(database_service, hardcover_client, hardcover_details, old_details)
            return jsonify({"success": True, "title": title})
        except Exception as e:
            logger.error(f"❌ Failed to save hardcover details: {e}", exc_info=True)
            return jsonify({"error": "Database update failed"}), 500

    # Legacy form data flow
    url = request.form.get("hardcover_url", "").strip()
    if not url:
        return redirect(url_for("index"))

    # Resolve book
    hardcover_client = _hardcover_client(container)
    book_data = hardcover_client.resolve_book_from_input(url)
    if not book_data:
        flash(f"Could not find book for: {url}", "error")
        return redirect(url_for("index"))

    try:
        hardcover_details = HardcoverDetails(
            abs_id=abs_id,
            hardcover_book_id=book_data["book_id"],
            hardcover_slug=book_data.get("slug"),
            hardcover_edition_id=book_data.get("edition_id"),
            hardcover_pages=book_data.get("pages"),
            matched_by="manual",
        )

        old_details = database_service.get_hardcover_details(abs_id)
        if not _replace_wrong_book(database_service, hardcover_client, abs_id, old_details,
                                   book_data["book_id"], book_data.get("edition_id")):
            flash(MOVE_FAILED, "error")
            return redirect(url_for("index"))
        _save_link(database_service, hardcover_client, hardcover_details, old_details)
        flash(f"Linked Hardcover: {book_data.get('title')}", "success")
    except Exception as e:
        logger.error(f"❌ Failed to save hardcover details: {e}", exc_info=True)
        flash("Database update failed", "error")

    return redirect(url_for("index"))
