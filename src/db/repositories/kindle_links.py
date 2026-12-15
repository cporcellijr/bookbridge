"""Per-reader Kindle document links (see ``UserKindleLink``)."""
from typing import Optional

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from ..models import Book, State, UserBook, UserCredential, UserKindleLink
from src.utils.time_utils import utcnow

KINDLE_LINK_STATUSES = ("linked", "suggested", "dismissed")


class KindleLinksMixin:
    """Database operations for a reader's Kindle document links.

    A row counts only while the reader still claims the book and still has the
    device it was found through connected: reads skip other rows, and writes
    for another device or an unclaimed book are refused inside the same
    transaction, so a disconnect or unlink racing a discovery run wins.
    """

    @staticmethod
    def _serialize_kindle_link(link: UserKindleLink, book_title: Optional[str] = None) -> dict:
        return {
            "doc_id": link.doc_id, "abs_id": link.abs_id, "device_serial": link.device_serial,
            "status": link.status, "title": link.title, "author": link.author, "book_title": book_title,
        }

    def _kindle_write_allowed(self, session, user_id: int, abs_id: str, device_serial: str) -> bool:
        serial = session.query(UserCredential).filter(
            UserCredential.user_id == user_id, UserCredential.key == "KINDLE_DEVICE_SERIAL",
        ).first()
        if serial is None or self._read_value(serial.key, serial.value) != device_serial:
            return False
        return session.query(UserBook.id).filter(
            UserBook.user_id == user_id, UserBook.abs_id == abs_id,
        ).first() is not None

    @staticmethod
    def _other_linked_doc(session, user_id: int, abs_id: str, doc_id: str) -> bool:
        return session.query(UserKindleLink.id).filter(
            UserKindleLink.user_id == user_id, UserKindleLink.abs_id == abs_id,
            UserKindleLink.status == "linked", UserKindleLink.doc_id != doc_id,
        ).first() is not None

    def get_kindle_links(self, user_id: int, device_serial: str) -> list[dict]:
        """This reader's link rows through ``device_serial`` for books they still claim, with the book title."""
        with self.get_session() as session:
            rows = session.query(UserKindleLink, Book.abs_title).join(
                UserBook, (UserBook.user_id == UserKindleLink.user_id) & (UserBook.abs_id == UserKindleLink.abs_id),
            ).join(Book, Book.abs_id == UserKindleLink.abs_id).filter(
                UserKindleLink.user_id == user_id, UserKindleLink.device_serial == device_serial,
            ).order_by(UserKindleLink.id).all()
            return [self._serialize_kindle_link(row, title) for row, title in rows]

    def get_linked_kindle_doc(self, user_id: int, abs_id: str, device_serial: str) -> Optional[dict]:
        """The document synced with ``abs_id`` for this reader and device, if any."""
        return next((link for link in self.get_kindle_links(user_id, device_serial)
                     if link["abs_id"] == abs_id and link["status"] == "linked"), None)

    def save_kindle_link(self, user_id: int, doc_id: str, abs_id: str, device_serial: str, status: str,
                         title: Optional[str] = None, author: Optional[str] = None, *,
                         sent_state: Optional[State] = None,
                         expected_files: Optional[tuple] = None) -> Optional[dict]:
        """Create or replace the row for one document; None when refused.

        Refused (nothing written) unless ``device_serial`` is the reader's connected
        Kindle and the reader claims ``abs_id``. A book syncs with at most one
        document per reader: a ``linked`` discovery request for a book that already
        has another linked document is saved as ``suggested``. For a send, validate
        the mapping and commit the unopened state together with the link.
        """
        if status not in KINDLE_LINK_STATUSES:
            raise ValueError(f"unknown Kindle link status {status!r}")
        try:
            return self._save_kindle_link(user_id, doc_id, abs_id, device_serial, status, title, author,
                                          sent_state, expected_files)
        except IntegrityError:
            if status != "linked" or sent_state is not None:
                raise
            # Another writer linked this book first.
            return self._save_kindle_link(user_id, doc_id, abs_id, device_serial, "suggested", title, author)

    def _save_kindle_link(self, user_id, doc_id, abs_id, device_serial, status, title, author,
                          sent_state=None, expected_files=None) -> Optional[dict]:
        with self.get_session() as session:
            if sent_state is not None:
                session.execute(text("BEGIN IMMEDIATE"))
                files = session.query(Book.original_ebook_filename, Book.ebook_filename).filter(
                    Book.abs_id == abs_id
                ).first()
                if files is None or tuple(files) != expected_files:
                    return None
            if not self._kindle_write_allowed(session, user_id, abs_id, device_serial):
                return None
            if status == "linked" and self._other_linked_doc(session, user_id, abs_id, doc_id):
                if sent_state is not None:
                    return None
                status = "suggested"
            row = session.query(UserKindleLink).filter(
                UserKindleLink.user_id == user_id, UserKindleLink.doc_id == doc_id,
            ).first()
            if sent_state is not None and row is not None and (row.abs_id != abs_id or row.device_serial != device_serial):
                return None
            now = utcnow()
            if row is None:
                row = UserKindleLink(user_id=user_id, doc_id=doc_id, created_at=now)
                session.add(row)
            row.abs_id, row.device_serial, row.status = abs_id, device_serial, status
            row.title, row.author, row.updated_at = title, author, now
            session.flush()
            if sent_state is not None:
                self._save_state_in_session(session, sent_state)
            return self._serialize_kindle_link(row)

    def update_kindle_link_status(self, user_id: int, doc_id: str, device_serial: str, status: str) -> Optional[dict]:
        """Change the status of an existing row; None when there is no usable row.

        Never creates a row. Confirming a document for a book that already syncs with
        another document leaves the row unchanged (the returned status says so).
        """
        if status not in KINDLE_LINK_STATUSES:
            raise ValueError(f"unknown Kindle link status {status!r}")
        try:
            with self.get_session() as session:
                row = session.query(UserKindleLink).filter(
                    UserKindleLink.user_id == user_id, UserKindleLink.doc_id == doc_id,
                    UserKindleLink.device_serial == device_serial,
                ).first()
                if row is None or not self._kindle_write_allowed(session, user_id, row.abs_id, device_serial):
                    return None
                if not (status == "linked" and self._other_linked_doc(session, user_id, row.abs_id, doc_id)):
                    row.status, row.updated_at = status, utcnow()
                session.flush()
                return self._serialize_kindle_link(row)
        except IntegrityError:
            if status != "linked":
                raise
            # Another writer linked this book first: report the row as it now stands.
            return next((link for link in self.get_kindle_links(user_id, device_serial)
                         if link["doc_id"] == doc_id), None)

    def forget_kindle_book(self, abs_id: str) -> int:
        """Delete every reader's Kindle links and Kindle position for ``abs_id``; returns the links deleted."""
        with self.get_session() as session:
            session.query(State).filter(State.abs_id == abs_id, State.client_name == "kindle").delete(
                synchronize_session=False)
            return int(session.query(UserKindleLink).filter(UserKindleLink.abs_id == abs_id).delete(
                synchronize_session=False) or 0)

    def delete_kindle_links(self, user_id: int, device_serial: Optional[str] = None,
                            keep_device_serial: Optional[str] = None) -> int:
        """Delete this reader's links: only those through ``device_serial`` when given,
        and never those through ``keep_device_serial``."""
        with self.get_session() as session:
            query = session.query(UserKindleLink).filter(UserKindleLink.user_id == user_id)
            if device_serial is not None:
                query = query.filter(UserKindleLink.device_serial == device_serial)
            if keep_device_serial is not None:
                query = query.filter(UserKindleLink.device_serial != keep_device_serial)
            return int(query.delete(synchronize_session=False) or 0)
