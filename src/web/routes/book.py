"""Book HTTP routes registered without endpoint namespaces."""

from io import BytesIO
from typing import Any

from src.api.llm_client import create_llm_client
from src.services.story_recap import (
    StoryRecapService,
    has_recap_text,
    recap_enabled,
    recap_on_for_book,
)
from src.services.highlights_markdown import (
    book_document_md5s,
    highlight_groups,
    ordered_highlights,
    render_document,
    safe_filename,
)


_WEB_MODULE = None


def _web_server():
    """Return the registering web module (``__main__`` in production)."""
    if _WEB_MODULE is not None:
        return _WEB_MODULE
    from importlib import import_module

    return import_module("src.web_server")


def register(app: Any, web_module: Any) -> None:
    """Register Book endpoints without changing their Flask names."""
    global _WEB_MODULE
    _WEB_MODULE = web_module
    rules = (
        ('/book/<abs_id>', 'book_page', book_page, ['GET']),
        ('/api/library/hero/<abs_id>', 'api_library_hero', api_library_hero, None),
        ('/api/book/<abs_id>/synopsis', 'api_book_synopsis', api_book_synopsis, None),
        ('/api/book/<abs_id>/recap', 'api_book_recap', api_book_recap, None),
        ('/api/book/<abs_id>/recap/switch', 'api_book_recap_switch', api_book_recap_switch, ['POST']),
        ('/api/book/<abs_id>/highlights.md', 'api_book_highlights_markdown', api_book_highlights_markdown, ['GET']),
    )
    for rule, endpoint, view, methods in rules:
        if methods is None:
            app.add_url_rule(rule, endpoint, view)
        else:
            app.add_url_rule(rule, endpoint, view, methods=methods)


def _book_highlight_rows(web, user_id, book) -> list:
    """This reader's live highlights for every file of the book, in reading order."""
    try:
        md5s = book_document_md5s(web.database_service, book)
        return ordered_highlights(web.database_service.get_user_annotations_for_md5s(user_id, md5s))
    except Exception as exc:
        web.logger.warning("Highlights unavailable for %s: %s", getattr(book, "abs_id", "?"), exc, exc_info=True)
        return []


def book_page(abs_id: str) -> object:
    """Show one reader-owned dashboard mapping, optionally as a drawer fragment."""
    web = _web_server()
    user_id = web.get_current_user_id()
    if user_id is None:
        return web.jsonify({"error": "authentication required"}), 401
    book = web.database_service.get_book(abs_id)
    if book is None:
        return web.jsonify({"error": "book not found"}), 404
    if not web.database_service.is_user_linked(user_id, abs_id):
        return web.jsonify({"error": "book not available for this user"}), 403
    states = web.database_service.get_states_for_book(abs_id, user_id=user_id)
    integrations = web._build_dashboard_integrations()
    mappings, _progress = web._build_dashboard_mappings(
        [book], states, integrations,
        all_hardcover=web.database_service.get_all_hardcover_details(),
        all_storygraph=web.database_service.get_all_storygraph_details(),
        all_goodreads=web.database_service.get_all_goodreads_details(),
        all_fable=web.database_service.get_all_fable_details(),
        reading_stats_by_book={abs_id: web.database_service.get_reading_stats(abs_id, user_id=user_id) or {}},
        cached_booklore_by_filename=web._viewer_booklore_index(integrations),
        claim_times_by_book=web.database_service.get_book_claim_times(user_id=user_id),
    )
    highlight_rows = _book_highlight_rows(web, user_id, book)
    return web.render_template(
        'next/_book_drawer.html' if web.request.args.get('fragment') == '1' else 'next/book.html',
        mapping=mappings[0], integrations=integrations,
        highlights=highlight_groups(highlight_rows),
        highlight_count=len(highlight_rows),
        synopsis=web.database_service.get_user_book_synopsis_cache(user_id, abs_id)[1],
        book_states={state.client_name: state for state in states},
        kosync_devices=web.database_service.get_user_kosync_progress_for_book(abs_id, user_id=user_id),
        recent_syncs=sorted(states, key=lambda state: state.last_updated or 0, reverse=True),
        show_diagnostics_modal=False,
        story_recap_switch=recap_enabled() and has_recap_text(book),
        story_recap=recap_enabled() and has_recap_text(book) and recap_on_for_book(book),
    )


def api_library_hero(abs_id: str):
    """Load optional hero content after first paint, scoped to this reader's claims."""
    web = _web_server()
    user = web.current_user()
    if user is None:
        return web.jsonify({"error": "Authentication required"}), 401
    settings = web._display_settings_for(user)
    if web.user_setting("UI_MODE", "classic") != "new" or settings["UI_SHOW_HERO"] != "true":
        return web.jsonify({"error": "Not found"}), 404
    if abs_id not in web.database_service.get_linked_abs_ids(user.id):
        return web.jsonify({"error": "Not found"}), 404
    book = web.database_service.get_book(abs_id)
    if book is None:
        return web.jsonify({"error": "Not found"}), 404

    chosen = settings["UI_HERO_CONTENT"].split(",") if settings["UI_HERO_CONTENT"] else []
    pieces = {}
    if "synopsis" in chosen:
        try:
            description = web._hero_cached_synopsis(book, user)
            if description:
                pieces["synopsis"] = {"text": description}
        except Exception as exc:
            web.logger.warning("Hero synopsis unavailable for %s: %s", abs_id, exc, exc_info=True)
    if "stats" in chosen:
        try:
            detail = web._hero_listening_piece(book, abs_id)
            if detail:
                pieces["listened"] = detail
        except Exception as exc:
            web.logger.warning("Hero listening unavailable for %s: %s", abs_id, exc, exc_info=True)
        try:
            detail = web._hero_reading_piece(abs_id, user.id)
            if detail:
                pieces["pages"] = detail
        except Exception as exc:
            web.logger.warning("Hero reading unavailable for %s: %s", abs_id, exc, exc_info=True)
    if "streak" in chosen:
        try:
            days = web._hero_streak_days()
            if days > 0:
                pieces["streak"] = {"days": days}
        except Exception as exc:
            web.logger.warning("Hero streak unavailable: %s", exc, exc_info=True)
    return web.jsonify({"absId": abs_id, "pieces": pieces})


def api_book_synopsis(abs_id: str):
    """Return this reader's linked book synopsis (cached or looked up), or null."""
    web = _web_server()
    user = web.current_user()
    if user is None:
        return web.jsonify({"error": "Authentication required"}), 401
    book = web.database_service.get_book(abs_id)
    if book is None or not web.database_service.is_user_linked(user.id, abs_id):
        return web.jsonify({"error": "Not found"}), 404
    try:
        text = web._hero_cached_synopsis(book, user)
    except Exception as exc:
        web.logger.warning("Book synopsis unavailable for %s: %s", abs_id, exc, exc_info=True)
        text = None
    return web.jsonify({"text": text or None})


def api_book_recap(abs_id: str):
    """This reader's "story so far" and characters, up to their furthest position.

    Starts the background build when parts are missing; the page polls while it runs.
    """
    web = _web_server()
    user = web.current_user()
    if user is None:
        return web.jsonify({"error": "Authentication required"}), 401
    book = web.database_service.get_book(abs_id)
    if book is None or not web.database_service.is_user_linked(user.id, abs_id):
        return web.jsonify({"error": "Not found"}), 404
    if not recap_enabled() or not recap_on_for_book(book):
        return web.jsonify({"state": "off"}), 404
    states = web.database_service.get_states_for_book(abs_id, user_id=user.id)
    service = StoryRecapService(web.database_service, web.container.ebook_parser(), create_llm_client(),
                                getattr(web.manager, "alignment_service", None))
    try:
        view = service.reader_view(book, states)
    except Exception as exc:
        web.logger.warning("Story recap unavailable for %s: %s", abs_id, exc, exc_info=True)
        return web.jsonify({"state": "unavailable"})
    return web.jsonify(view), 200, {"Cache-Control": "private, no-store"}


def api_book_recap_switch(abs_id: str):
    """Turn Story so far on or off for one book.

    JSON ``{"enabled": true|false}``; ``null`` goes back to the STORY_RECAP_ALL_BOOKS
    default. The switch belongs to the book, so it applies to every reader of it.
    """
    web = _web_server()
    user = web.current_user()
    if user is None:
        return web.jsonify({"error": "Authentication required"}), 401
    book = web.database_service.get_book(abs_id)
    if book is None or not web.database_service.is_user_linked(user.id, abs_id):
        return web.jsonify({"error": "Not found"}), 404
    payload = web.request.get_json(silent=True)
    enabled = payload.get("enabled", ...) if isinstance(payload, dict) else ...
    if enabled is not None and not isinstance(enabled, bool):
        return web.jsonify({"error": "enabled must be true, false or null"}), 400
    if not web.database_service.set_story_recap(abs_id, enabled):
        return web.jsonify({"error": "Not found"}), 404
    book.story_recap = enabled
    return web.jsonify({"enabled": recap_on_for_book(book), "choice": enabled})


def api_book_highlights_markdown(abs_id: str):
    """Download this reader's highlights for one book as a Markdown file."""
    web = _web_server()
    user_id = web.get_current_user_id()
    if user_id is None:
        return web.jsonify({"error": "Authentication required"}), 401
    book = web.database_service.get_book(abs_id)
    if book is None or not web.database_service.is_user_linked(user_id, abs_id):
        return web.jsonify({"error": "Not found"}), 404
    title = getattr(book, "audio_title", None) or book.abs_title or ""
    author = ""
    try:
        meta = web._resolve_dashboard_display_metadata(
            book, title, "", "",
            storyteller_meta=web._get_cached_storyteller_display_metadata(book),
        ) or {}
        title = meta.get("display_title") or title
        author = meta.get("display_author") or ""
    except Exception as exc:
        web.logger.debug("Highlight download metadata unavailable for %s: %s", abs_id, exc)
    content = render_document(title, author, _book_highlight_rows(web, user_id, book))
    from flask import send_file
    response = send_file(
        BytesIO(content.encode("utf-8")),
        mimetype="text/markdown",
        as_attachment=True,
        download_name=f"{safe_filename(title)}.md",
    )
    response.cache_control.private = True
    response.cache_control.no_store = True
    return response
