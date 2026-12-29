"""Keeping one reader's book off Hardcover: database, route and book id migration (#476)."""

from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from flask import Flask, g

from src.api import hardcover_routes
from src.db.database_service import DatabaseService
from src.db.models import Book


@pytest.fixture
def shelf(tmp_path):
    """Two readers on one book, and the block route acting as whoever `current` names."""
    db = DatabaseService(str(tmp_path / "block.db"))
    one = db.create_user("one", "password", role="user")
    two = db.create_user("two", "password", role="user")
    db.save_book(Book(abs_id="book", abs_title="Book"))
    for reader in (one, two):
        db.link_user_book(reader.id, "book")
    current = SimpleNamespace(user=one)
    app = Flask(__name__)
    app.before_request(lambda: setattr(g, "current_user", current.user))
    app.register_blueprint(hardcover_routes.hardcover_bp)
    with patch.object(hardcover_routes, "_database_service", db), patch.object(hardcover_routes, "_container", Mock()):
        yield SimpleNamespace(db=db, one=one, two=two, current=current, http=app.test_client())
    db.db_manager.close()


def test_one_readers_choice_leaves_the_other_alone(shelf):
    url = "/api/hardcover/block/book"
    assert shelf.http.get(url).get_json() == {"blocked": False}
    assert shelf.http.post(url, json={"blocked": True}).get_json() == {"blocked": True}
    assert shelf.http.get(url).get_json() == {"blocked": True}
    assert shelf.db.get_hardcover_blocked("book", shelf.two.id) is False
    shelf.current.user = shelf.two
    assert shelf.http.get(url).get_json() == {"blocked": False}
    assert shelf.http.post(url, json={"blocked": False}).status_code == 200
    assert shelf.db.get_hardcover_blocked("book", shelf.one.id) is True


def test_a_reader_without_a_claim_gets_404_and_nothing_is_stored(shelf):
    shelf.db.unlink_user_book(shelf.one.id, "book")
    url = "/api/hardcover/block/book"
    assert shelf.http.post(url, json={"blocked": True}).status_code == 404
    assert shelf.http.get(url).status_code == 404
    assert shelf.db.get_hardcover_blocked("book", shelf.one.id) is None
    assert shelf.db.get_hardcover_blocked("book", shelf.two.id) is False


@pytest.mark.parametrize("body", [{"blocked": "true"}, {"blocked": 1}, {}, [True], None])
def test_a_non_boolean_body_is_refused(shelf, body):
    assert shelf.http.post("/api/hardcover/block/book", json=body).status_code == 400
    assert shelf.db.get_hardcover_blocked("book", shelf.one.id) is False


@pytest.mark.parametrize("claimed_new", [False, True])
def test_the_choice_follows_a_migrated_book_id(shelf, claimed_new):
    shelf.db.save_book(Book(abs_id="new", abs_title="Book"))
    for reader in (shelf.one, shelf.two):
        if claimed_new:
            shelf.db.link_user_book(reader.id, "new")
        else:
            shelf.db.unlink_user_book(reader.id, "new")
    shelf.db.set_hardcover_blocked("book", True, shelf.one.id)

    shelf.db.migrate_book_data("book", "new")

    assert shelf.db.get_hardcover_blocked("new", shelf.one.id) is True
    assert shelf.db.get_hardcover_blocked("new", shelf.two.id) is False
