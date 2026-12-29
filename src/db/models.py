"""
SQLAlchemy ORM models for abs-kosync-bridge database.
"""

import logging
import os
import zlib

from sqlalchemy import create_engine, event, Column, Integer, BigInteger, String, Float, Text, DateTime, ForeignKey, Numeric, Index, Boolean, UniqueConstraint, JSON, text
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import sessionmaker, relationship
from sqlalchemy.types import TypeDecorator
from datetime import datetime
from typing import Optional

from src.utils.time_utils import utcnow

logger = logging.getLogger(__name__)

Base = declarative_base()


class CompressedText(TypeDecorator):
    """Text stored zlib-compressed as a BLOB; reads return str either way.

    Alignment maps are JSON lists that compress ~5x. Rows written before
    compression (plain TEXT) still read back unchanged.
    """
    impl = Text
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if isinstance(value, str):
            return zlib.compress(value.encode("utf-8"), 6)
        return value

    def process_result_value(self, value, dialect):
        if isinstance(value, (bytes, bytearray, memoryview)):
            return zlib.decompress(bytes(value)).decode("utf-8")
        return value


class KosyncDocument(Base):
    """
    Model for raw KOSync documents (mirroring the official server's schema).
    This allows syncing unlinked documents between devices.
    """
    __tablename__ = 'kosync_documents'

    document_hash = Column(String(32), primary_key=True)  # MD5 Hash from KOReader
    progress = Column(String(512), nullable=True)         # XPath / CFI
    percentage = Column(Numeric(10, 6), default=0)        # Decimal precision
    device = Column(String(128), nullable=True)
    device_id = Column(String(64), nullable=True)
    timestamp = Column(DateTime, nullable=True)
    
    # Bridge specific fields
    linked_abs_id = Column(String(255), ForeignKey('books.abs_id'), nullable=True, index=True)
    first_seen = Column(DateTime, default=utcnow)
    last_updated = Column(DateTime, default=utcnow, onupdate=utcnow)
    # Multi-user: device-progress cache is per-user (the hash->book link stays
    # shared; authoritative per-user KoSync progress lives in State). Nullable
    # during rollout; backfilled in Phase 3.
    user_id = Column(Integer, ForeignKey('users.id'), nullable=True, index=True)

    # Hash cache replacement fields
    filename = Column(String(500), nullable=True)
    source = Column(String(50), nullable=True)
    booklore_id = Column(String(255), nullable=True, index=True)
    mtime = Column(Float, nullable=True)
    # Which KOSYNC_HASH_METHOD ('content' | 'filename') produced document_hash when
    # this row was cached; NULL for rows that carry no cached filename.
    hash_method = Column(String(16), nullable=True)

    # Relationship to Book (optional)
    linked_book = relationship("Book", backref="kosync_documents")

    def __init__(self, document_hash: str, progress: str = None, percentage: float = 0,
                 device: str = None, device_id: str = None, timestamp: datetime = None,
                 linked_abs_id: str = None, filename: str = None, source: str = None,
                 booklore_id: str = None, mtime: float = None, user_id: int = None,
                 hash_method: str = None):
        self.document_hash = document_hash
        self.progress = progress
        self.percentage = percentage
        self.device = device
        self.device_id = device_id
        self.timestamp = timestamp
        self.linked_abs_id = linked_abs_id
        self.filename = filename
        self.source = source
        self.booklore_id = booklore_id
        self.mtime = mtime
        self.hash_method = hash_method
        self.user_id = user_id
        self.first_seen = utcnow()
        self.last_updated = utcnow()

    def __repr__(self):
        return f"<KosyncDocument(hash='{self.document_hash}', pct={self.percentage})>"


class KosyncUserProgress(Base):
    """Per-user KOReader device progress for a document hash.

    ``KosyncDocument`` is keyed by ``document_hash`` alone and carries the SHARED
    facts (filename/md5 cache + hash->book link). Device PROGRESS is per-user, so
    it lives here keyed by ``(document_hash, user_id)``. For LINKED books the
    authoritative per-user progress is in ``State``; this table is the per-user
    progress store for UNLINKED documents synced device-to-device, and the
    per-user source for furthest-wins and sibling-hash GET resolution — so two
    users reading the same EPUB (identical md5) no longer overwrite each other.
    """
    __tablename__ = 'kosync_user_progress'

    document_hash = Column(String(32), primary_key=True)
    user_id = Column(Integer, ForeignKey('users.id'), primary_key=True)
    progress = Column(String(512), nullable=True)         # XPath / CFI
    percentage = Column(Numeric(10, 6), default=0)        # Decimal precision
    device = Column(String(128), nullable=True)
    device_id = Column(String(64), nullable=True)
    timestamp = Column(DateTime, nullable=True)
    last_updated = Column(DateTime, default=utcnow, onupdate=utcnow)

    def __init__(self, document_hash: str, user_id: int, progress: str = None,
                 percentage: float = 0, device: str = None, device_id: str = None,
                 timestamp: datetime = None):
        self.document_hash = document_hash
        self.user_id = user_id
        self.progress = progress
        self.percentage = percentage
        self.device = device
        self.device_id = device_id
        self.timestamp = timestamp
        self.last_updated = utcnow()

    def __repr__(self):
        return (f"<KosyncUserProgress(hash='{self.document_hash}', "
                f"user_id={self.user_id}, pct={self.percentage})>")


class KosyncDeviceReport(Base):
    """The position each KOReader device last reported on a hash, per reader: a re-send is
    recognised from it once the reader's KosyncUserProgress row no longer shows it."""
    __tablename__ = 'kosync_device_reports'

    document_hash = Column(String(32), primary_key=True)
    user_id = Column(Integer, ForeignKey('users.id'), primary_key=True)
    device_id = Column(String(64), primary_key=True)
    progress = Column(String(512), nullable=False)  # the locator as text, "" when none was sent
    percentage = Column(Float, nullable=False)


class DashboardSession(Base):
    """A server-side record of one signed-in dashboard browser; logout deletes it."""
    __tablename__ = 'dashboard_sessions'

    sid = Column(String(64), primary_key=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False, index=True)
    created_at = Column(DateTime, nullable=False, default=utcnow)
    last_seen_at = Column(DateTime, nullable=False, default=utcnow)


class KosyncXpathOrderCache(Base):
    """
    Persistent cache of already-resolved XPath <-> character-index pairs for one EPUB.

    This table is a pure cache: every row is derivable by re-parsing the EPUB, and
    nothing here is a source of truth. The cache is used to keep the KoSync GET path
    from re-parsing the book on every request.

    `file_key` binds a row to one exact EPUB version (path + mtime + size, hashed),
    so a replaced or edited book misses the cache rather than returning stale indices.
    """
    __tablename__ = 'kosync_xpath_order_cache'

    id = Column(Integer, primary_key=True, autoincrement=True)
    key_hash = Column(String(64), nullable=False)
    document_hash = Column(String(32), nullable=False)
    filename = Column(String(500), nullable=False)
    device_xpath = Column(Text, nullable=False)
    synced_xpath = Column(Text, nullable=False)
    device_index = Column(Integer, nullable=False)
    synced_index = Column(Integer, nullable=False)
    file_key = Column(String(64), nullable=False)
    updated_at = Column(Float, nullable=False)

    __table_args__ = (
        UniqueConstraint('key_hash', name='uq_kosync_xpath_order_cache_key'),
        Index('ix_kosync_xpath_order_cache_document_hash', 'document_hash'),
        Index('ix_kosync_xpath_order_cache_updated_at', 'updated_at'),
    )

    def __init__(
        self,
        key_hash: str,
        document_hash: str,
        filename: str,
        device_xpath: str,
        synced_xpath: str,
        device_index: int,
        synced_index: int,
        file_key: str,
        updated_at: float,
    ):
        self.key_hash = key_hash
        self.document_hash = document_hash
        self.filename = filename
        self.device_xpath = device_xpath
        self.synced_xpath = synced_xpath
        self.device_index = device_index
        self.synced_index = synced_index
        self.file_key = file_key
        self.updated_at = updated_at

    def __repr__(self):
        return (f"<KosyncXpathOrderCache(key_hash='{self.key_hash[:12]}...', "
                f"doc_hash='{self.document_hash}', file_key='{self.file_key[:12]}...')>")


class Book(Base):
    """
    Book model storing book metadata and mapping information.
    """
    __tablename__ = 'books'

    abs_id = Column(String(255), primary_key=True)
    abs_title = Column(String(500))
    audio_source = Column(String(32), nullable=True, index=True)
    audio_source_id = Column(String(255), nullable=True, index=True)
    audio_title = Column(String(500), nullable=True)
    audio_cover_url = Column(String(1000), nullable=True)
    audio_duration = Column(Float, nullable=True)
    audio_provider_book_id = Column(String(255), nullable=True)
    audio_provider_file_id = Column(String(255), nullable=True)
    ebook_filename = Column(String(500))
    synopsis_text = Column(Text, nullable=True)
    synopsis_checked_at = Column(Float, nullable=True)  # epoch of the last lookup; empty results are retried
    ebook_source = Column(String(32), nullable=True)
    ebook_source_id = Column(String(255), nullable=True)
    ebook_source_file_id = Column(String(255), nullable=True)
    original_ebook_filename = Column(String(500))
    kosync_doc_id = Column(String(255), index=True)
    transcript_file = Column(String(500))
    status = Column(String(50), default='active')
    # Pending alignment order; NULL books follow positioned books in existing order.
    alignment_queue_position = Column(Float, nullable=True)
    duration = Column(Float)  # Duration in seconds from AudioBookShelf
    sync_mode = Column(String(20), default='audiobook')  # 'audiobook', 'audiobook_only', or 'ebook_only'
    transcript_source = Column(String(32), nullable=True)  # 'storyteller', 'smil', 'whisper'
    storyteller_uuid = Column(String(36), index=True, nullable=True)
    bookfusion_id = Column(String(255), nullable=True, index=True)
    abs_ebook_item_id = Column(String(255), nullable=True)  # Tracks the ebook item separately.
    series_name = Column(String(500), nullable=True, index=True)
    series_sequence = Column(Float, nullable=True)
    # Read-along EPUB generation intent: set when a NEW match is queued with
    # the "generate read-along" option checked, since generation needs a
    # finished alignment map that does not
    # exist until forging completes. Consumed (cleared) by the post-forge hook
    # the first time it fires for this book, regardless of outcome, so a later
    # re-forge never regenerates from a stale flag. Written only through
    # DatabaseService.set_readalong_epub_requested/consume_readalong_epub_intent
    # -- deliberately NOT part of save_book's update whitelist, so an unrelated
    # field save elsewhere can never silently clear or set it as a side effect.
    readalong_epub_requested = Column(Boolean, nullable=False, default=False)
    # Story so far for this book: True on, False off, NULL follows STORY_RECAP_ALL_BOOKS.
    # Set only through DatabaseService.set_story_recap, never by save_book.
    story_recap = Column(Boolean, nullable=True)
    # Multi-user: the user who created this match. The catalog row is shared at
    # the schema level, but visibility/serving is scoped to the owner. NULL = the
    # default (admin) user (backfilled at migration time).
    user_id = Column(Integer, ForeignKey('users.id'), nullable=True, index=True)

    # Relationships
    states = relationship("State", back_populates="book", cascade="all, delete-orphan")
    jobs = relationship("Job", back_populates="book", cascade="all, delete-orphan")
    hardcover_details = relationship("HardcoverDetails", back_populates="book", cascade="all, delete-orphan", uselist=False)
    storygraph_details = relationship("StorygraphDetails", back_populates="book", cascade="all, delete-orphan", uselist=False)
    goodreads_details = relationship("GoodreadsDetails", back_populates="book", cascade="all, delete-orphan", uselist=False)
    tracker_match_misses = relationship("TrackerMatchMiss", cascade="all, delete-orphan")
    fable_details = relationship("FableDetails", back_populates="book", cascade="all, delete-orphan", uselist=False)
    alignment = relationship("BookAlignment", back_populates="book", uselist=False, cascade="all, delete-orphan")
    reading_sessions = relationship("ReadingSession", back_populates="book", passive_deletes="all")

    def __init__(self, abs_id: str, abs_title: str = None, ebook_filename: str = None,
                 audio_source: str = None, audio_source_id: str = None,
                 audio_title: str = None, audio_cover_url: str = None,
                 audio_duration: float = None, audio_provider_book_id: str = None,
                 audio_provider_file_id: str = None,
                 ebook_source: str = None, ebook_source_id: str = None,
                 original_ebook_filename: str = None,
                 kosync_doc_id: str = None, transcript_file: str = None,
                 status: str = 'active', duration: float = None, sync_mode: str = 'audiobook',
                 transcript_source: str = None,
                 storyteller_uuid: str = None, bookfusion_id: str = None, abs_ebook_item_id: str = None,
                 series_name: str = None, series_sequence: float = None,
                 user_id: int = None, alignment_queue_position: float = None,
                 ebook_source_file_id: str = None):
        self.abs_id = abs_id
        self.abs_title = abs_title
        self.audio_source = audio_source
        self.audio_source_id = audio_source_id
        self.audio_title = audio_title
        self.audio_cover_url = audio_cover_url
        self.audio_duration = audio_duration
        self.audio_provider_book_id = audio_provider_book_id
        self.audio_provider_file_id = audio_provider_file_id
        self.ebook_filename = ebook_filename
        self.ebook_source = ebook_source
        self.ebook_source_id = ebook_source_id
        self.ebook_source_file_id = ebook_source_file_id
        self.original_ebook_filename = original_ebook_filename
        self.kosync_doc_id = kosync_doc_id
        self.transcript_file = transcript_file
        self.status = status
        self.duration = duration
        self.sync_mode = sync_mode
        self.transcript_source = transcript_source
        self.storyteller_uuid = storyteller_uuid
        self.bookfusion_id = bookfusion_id
        self.abs_ebook_item_id = abs_ebook_item_id
        self.series_name = series_name
        self.series_sequence = series_sequence
        self.user_id = user_id
        self.alignment_queue_position = alignment_queue_position

    def __repr__(self):
        return f"<Book(abs_id='{self.abs_id}', title='{self.abs_title}')>"


class TrackerMatchMiss(Base):
    """A catalog-level negative tracker match."""
    __tablename__ = "tracker_match_misses"

    tracker = Column(String(32), primary_key=True)
    abs_id = Column(String(255), ForeignKey("books.abs_id", ondelete="CASCADE"), primary_key=True)
    fingerprint = Column(String(64), nullable=False)
    missed_at = Column(Float, nullable=False)
    attempts = Column(Integer, nullable=False)


class HardcoverDetails(Base):
    """
    HardcoverDetails model storing hardcover book matching information.
    """
    __tablename__ = 'hardcover_details'

    abs_id = Column(String(255), ForeignKey('books.abs_id', ondelete='CASCADE'), primary_key=True)
    hardcover_book_id = Column(String(255))
    hardcover_slug = Column(String(255))
    hardcover_edition_id = Column(String(255))
    hardcover_pages = Column(Integer)
    hardcover_audio_seconds = Column(Integer)
    isbn = Column(String(255))
    asin = Column(String(255))
    matched_by = Column(String(50))  # 'isbn', 'asin', 'title_author', 'title'

    # Relationship
    book = relationship("Book", back_populates="hardcover_details")

    def __init__(self, abs_id: str, hardcover_book_id: str = None, hardcover_slug: str = None,
                 hardcover_edition_id: str = None,
                 hardcover_pages: int = None, hardcover_audio_seconds: int = None,
                 isbn: str = None, asin: str = None, matched_by: str = None):
        self.abs_id = abs_id
        self.hardcover_book_id = hardcover_book_id
        self.hardcover_slug = hardcover_slug
        self.hardcover_edition_id = hardcover_edition_id
        self.hardcover_pages = hardcover_pages
        self.hardcover_audio_seconds = hardcover_audio_seconds
        self.isbn = isbn
        self.asin = asin
        self.matched_by = matched_by

    def __repr__(self):
        return f"<HardcoverDetails(abs_id='{self.abs_id}', hardcover_book_id='{self.hardcover_book_id}')>"


class StorygraphDetails(Base):
    """
    StorygraphDetails model storing StoryGraph book matching information.
    """
    __tablename__ = 'storygraph_details'

    abs_id = Column(String(255), ForeignKey('books.abs_id', ondelete='CASCADE'), primary_key=True)
    storygraph_book_id = Column(String(255))
    storygraph_url = Column(String(1000))
    storygraph_edition_id = Column(String(255), nullable=True)
    storygraph_pages = Column(Integer, nullable=True)
    storygraph_rating = Column(Float, nullable=True)
    storygraph_review_count = Column(Integer, nullable=True)
    storygraph_rating_updated_at = Column(Float, nullable=True)
    isbn = Column(String(255))
    asin = Column(String(255))
    matched_by = Column(String(50))  # 'isbn', 'asin', 'title_author', 'title', 'manual'

    book = relationship("Book", back_populates="storygraph_details")

    def __init__(
        self,
        abs_id: str,
        storygraph_book_id: str = None,
        storygraph_url: str = None,
        storygraph_edition_id: str = None,
        storygraph_pages: int = None,
        storygraph_rating: float = None,
        storygraph_review_count: int = None,
        storygraph_rating_updated_at: float = None,
        isbn: str = None,
        asin: str = None,
        matched_by: str = None,
    ):
        self.abs_id = abs_id
        self.storygraph_book_id = storygraph_book_id
        self.storygraph_url = storygraph_url
        self.storygraph_edition_id = storygraph_edition_id
        self.storygraph_pages = storygraph_pages
        self.storygraph_rating = storygraph_rating
        self.storygraph_review_count = storygraph_review_count
        self.storygraph_rating_updated_at = storygraph_rating_updated_at
        self.isbn = isbn
        self.asin = asin
        self.matched_by = matched_by

    def __repr__(self):
        return f"<StorygraphDetails(abs_id='{self.abs_id}', storygraph_book_id='{self.storygraph_book_id}')>"


class GoodreadsDetails(Base):
    """A BookBridge book's Goodreads match and cached metadata."""

    __tablename__ = 'goodreads_details'

    abs_id = Column(String(255), ForeignKey('books.abs_id', ondelete='CASCADE'), primary_key=True)
    goodreads_book_id = Column(String(255), nullable=False)
    goodreads_url = Column(String(1000))
    goodreads_pages = Column(Integer)
    goodreads_rating = Column(Float)
    goodreads_review_count = Column(Integer)
    goodreads_rating_updated_at = Column(Float)
    isbn = Column(String(255))
    asin = Column(String(255))
    matched_by = Column(String(50))
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)

    book = relationship("Book", back_populates="goodreads_details")

    def __init__(self, abs_id: str, goodreads_book_id: str, goodreads_url: str = None,
                 goodreads_pages: int = None, goodreads_rating: float = None,
                 goodreads_review_count: int = None,
                 goodreads_rating_updated_at: float = None, isbn: str = None,
                 asin: str = None, matched_by: str = None):
        self.abs_id = abs_id
        self.goodreads_book_id = goodreads_book_id
        self.goodreads_url = goodreads_url
        self.goodreads_pages = goodreads_pages
        self.goodreads_rating = goodreads_rating
        self.goodreads_review_count = goodreads_review_count
        self.goodreads_rating_updated_at = goodreads_rating_updated_at
        self.isbn = isbn
        self.asin = asin
        self.matched_by = matched_by


class FableDetails(Base):
    """A BookBridge book's Fable match and cached metadata."""

    __tablename__ = 'fable_details'

    abs_id = Column(String(255), ForeignKey('books.abs_id', ondelete='CASCADE'), primary_key=True)
    fable_book_id = Column(String(255), nullable=False)
    fable_url = Column(String(1000))
    fable_pages = Column(Integer)
    fable_rating = Column(Float)
    fable_review_count = Column(Integer)
    fable_rating_updated_at = Column(Float)
    isbn = Column(String(255))
    asin = Column(String(255))
    matched_by = Column(String(50))
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)

    book = relationship("Book", back_populates="fable_details")

    def __init__(self, abs_id: str, fable_book_id: str, fable_url: str = None,
                 fable_pages: int = None, fable_rating: float = None,
                 fable_review_count: int = None,
                 fable_rating_updated_at: float = None, isbn: str = None,
                 asin: str = None, matched_by: str = None):
        self.abs_id = abs_id
        self.fable_book_id = fable_book_id
        self.fable_url = fable_url
        self.fable_pages = fable_pages
        self.fable_rating = fable_rating
        self.fable_review_count = fable_review_count
        self.fable_rating_updated_at = fable_rating_updated_at
        self.isbn = isbn
        self.asin = asin
        self.matched_by = matched_by


class State(Base):
    """
    State model storing sync state per book and client.
    """
    __tablename__ = 'states'

    id = Column(Integer, primary_key=True, autoincrement=True)
    abs_id = Column(String(255), ForeignKey('books.abs_id'), nullable=False)
    client_name = Column(String(50), nullable=False)
    # Multi-user: progress is per-user. Nullable during rollout (Phase 1/2);
    # scoped + backfilled to a real user in Phase 3.
    user_id = Column(Integer, ForeignKey('users.id'), nullable=True, index=True)
    last_updated = Column(Float)
    percentage = Column(Float)
    timestamp = Column(Float)
    xpath = Column(Text)
    cfi = Column(Text)
    # Rich progress metadata (capture-only; see src/utils/progress_metadata.py).
    # service_updated_at = when the REMOTE SERVICE says the position changed
    # (epoch seconds), not when the bridge observed it.
    service_updated_at = Column(Float, nullable=True)
    status = Column(String(32), nullable=True)
    locator_source = Column(String(32), nullable=True)
    locator_json = Column(Text, nullable=True)

    # Relationship
    book = relationship("Book", back_populates="states")

    def __init__(self, abs_id: str, client_name: str, last_updated: float = None,
                 percentage: float = None, timestamp: float = None,
                 xpath: str = None, cfi: str = None, user_id: int = None,
                 service_updated_at: float = None, status: str = None,
                 locator_source: str = None, locator_json: str = None):
        self.abs_id = abs_id
        self.client_name = client_name
        self.user_id = user_id
        self.last_updated = last_updated
        self.percentage = percentage
        self.timestamp = timestamp
        self.xpath = xpath
        self.cfi = cfi
        self.service_updated_at = service_updated_at
        self.status = status
        self.locator_source = locator_source
        self.locator_json = locator_json

    def __repr__(self):
        return f"<State(abs_id='{self.abs_id}', client='{self.client_name}', pct={self.percentage})>"


# Job.kind values. 'alignment' is the pre-existing, undifferentiated kind:
# every Job row created before this column existed (alignment-build/retry
# tracking in sync_manager.py, and Forge & Match via
# `web_server._record_forge_match_job`) belongs to it, and it stays the
# default so those call sites need no change. 'readalong' isolates read-along
# EPUB generation jobs so alignment-repair logic
# (`SyncManager._promote_alignment_backed_book`) can never see or complete
# them (CLAUDE.md-adjacent finding: a normal sync cycle was falsely marking
# an in-flight read-along job as done).
JOB_KIND_ALIGNMENT = "alignment"
JOB_KIND_READALONG = "readalong"
JOB_KIND_AUDIO_LINK = "audio_link"


class Job(Base):
    """
    Job model storing job execution data for books.
    """
    __tablename__ = 'jobs'

    id = Column(Integer, primary_key=True, autoincrement=True)
    abs_id = Column(String(255), ForeignKey('books.abs_id'), nullable=False)
    last_attempt = Column(Float)
    retry_count = Column(Integer, default=0)
    last_error = Column(Text)
    progress = Column(Float, default=0.0)
    kind = Column(String(50), nullable=False, default=JOB_KIND_ALIGNMENT, server_default=JOB_KIND_ALIGNMENT)
    # Free-text label for the current stage of a long-running job (e.g.
    # 'transcoding_audio' for read-along generation). Nullable and additive: a
    # job that never reports a stage (every kind but 'readalong' today) simply
    # leaves it NULL, and callers treat
    # None the same as "no stage recorded" rather than an error.
    stage = Column(String(50), nullable=True)
    audio_link_user_id = Column(Integer, nullable=True)
    audio_link_inputs = Column(JSON, nullable=True)
    recovery_identity = Column(String(64), nullable=True)
    # Remote alignment worker lease (see src/services/alignment_workers.py). Set
    # only on the job row a remote worker claimed; every later job row for the
    # book (success, failure, expiry) is written without them, which ends the
    # lease. lease_id fences stale workers; queue_position_at_claim is where the
    # book goes back in the pending queue if the lease expires.
    lease_owner = Column(String(100), nullable=True)
    lease_id = Column(String(64), nullable=True, index=True)
    lease_expires_at = Column(Float, nullable=True)
    queue_position_at_claim = Column(Float, nullable=True)
    # Inputs the main instance resolved for the worker (EPUB and audio paths).
    lease_inputs_json = Column(Text, nullable=True)

    # Relationship
    book = relationship("Book", back_populates="jobs")

    def __init__(self, abs_id: str, last_attempt: float = None,
                 retry_count: int = 0, last_error: str = None, progress: float = 0.0,
                 kind: str = JOB_KIND_ALIGNMENT, stage: Optional[str] = None,
                 recovery_identity: Optional[str] = None,
                 lease_owner: Optional[str] = None, lease_id: Optional[str] = None,
                 lease_expires_at: Optional[float] = None,
                 queue_position_at_claim: Optional[float] = None):
        self.abs_id = abs_id
        self.last_attempt = last_attempt
        self.retry_count = retry_count
        self.last_error = last_error
        self.progress = progress
        self.kind = kind
        self.stage = stage
        self.recovery_identity = recovery_identity
        self.lease_owner = lease_owner
        self.lease_id = lease_id
        self.lease_expires_at = lease_expires_at
        self.queue_position_at_claim = queue_position_at_claim

    def __repr__(self):
        return f"<Job(abs_id='{self.abs_id}', kind='{self.kind}', stage='{self.stage}', retries={self.retry_count})>"




class TranscriptionPreflight(Base):
    """Read-only length evidence and optional acknowledgement per user and pair."""
    __tablename__ = "transcription_preflights"

    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    abs_id = Column(String(255), ForeignKey("books.abs_id", ondelete="CASCADE"), primary_key=True)
    pairing_key = Column(String(64), nullable=False)
    identity = Column(String(64), nullable=False)
    evidence_json = Column(Text, nullable=False)
    acknowledged_at = Column(Float, nullable=True)
    updated_at = Column(Float, nullable=False)


class BookSyncMarker(Base):
    """Leader and time of the last sync that reached a follower, per user and book.

    Reading sessions close late and record history, so the library card's glow
    reads this instead."""
    __tablename__ = "book_sync_markers"

    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    abs_id = Column(String(255), ForeignKey("books.abs_id", ondelete="CASCADE"), primary_key=True)
    leader_client = Column(String(50), nullable=False)
    synced_at = Column(Float, nullable=False)


class PositionHistory(Base):
    """One place a reader's book has been, which they can go back to.

    ``positions_json`` holds each app's own locator at that moment, keyed by State
    client name. ``hold_json`` is set on restores only: the apps the restore could not
    move, and what each KOReader device had last reported before it."""
    __tablename__ = "position_history"
    __table_args__ = (Index("ix_position_history_user_book", "user_id", "abs_id", "id"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    abs_id = Column(String(255), ForeignKey("books.abs_id", ondelete="CASCADE"), nullable=False)
    kind = Column(String(20), nullable=False)  # 'sync', 'restore', 'restoring', 'clear' or 'complete'
    leader_client = Column(String(50), nullable=True)  # State client name; NULL when the reader acted here
    started_at = Column(Float, nullable=False)  # when the entry opened; later small moves are merged into it
    recorded_at = Column(Float, nullable=False)
    percentage = Column(Float, nullable=False)
    audio_ts = Column(Float, nullable=True)
    positions_json = Column(Text, nullable=False, default="{}")
    hold_json = Column(Text, nullable=True)


class CalibreLibraryFile(Base):
    """The Calibre book an EPUB file name was found as in a Calibre library.

    Mappings store only a file name, and editing a book's title in Calibre or CWA
    renames its file. The book id survives the rename, so the parser can follow a
    name that no longer exists to the book's current file. A NULL id means the
    parser found two Calibre books under this name and never follows it.
    """
    __tablename__ = "calibre_library_files"

    filename = Column(String(500), primary_key=True)
    calibre_book_id = Column(String(64), nullable=True)
    updated_at = Column(Float, nullable=False)


class AcquisitionRequest(Base):
    """A book a reader asked a service (BookOrbit) to fetch, with the book it was asked for."""
    __tablename__ = 'acquisition_requests'

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False, index=True)
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)
    last_checked_at = Column(DateTime, nullable=True)
    service = Column(String(30), nullable=False)
    media_kind = Column(String(20), nullable=False)
    remote_kind = Column(String(20), nullable=True)
    remote_id = Column(String(255), nullable=True)
    title = Column(String(500), nullable=False)
    authors = Column(String(500), nullable=True)
    isbn13 = Column(String(20), nullable=True)
    series_name = Column(String(500), nullable=True)
    series_index = Column(Integer, nullable=True)
    status = Column(String(20), nullable=False, default='waiting', server_default='waiting')
    remote_status = Column(String(50), nullable=True)
    status_detail = Column(Text, nullable=True)
    partner_source = Column(String(50), nullable=True)
    partner_source_id = Column(String(255), nullable=True)
    partner_filename = Column(String(500), nullable=True)
    group_key = Column(String(64), nullable=True)
    arrived_source = Column(String(50), nullable=True)
    arrived_source_id = Column(String(255), nullable=True)
    arrived_filename = Column(String(500), nullable=True)
    linked_abs_id = Column(String(255), nullable=True)
    dismissed = Column(Boolean, nullable=False, default=False, server_default='0')
    adopted = Column(Boolean, nullable=False, default=False, server_default='0')
    progress_mark = Column(String(64), nullable=True)
    progress_changed_at = Column(DateTime, nullable=True)
    decision_code = Column(String(100), nullable=True)
    decision_action = Column(String(40), nullable=True)
    # First seen delivered; updated_at moves on every poll, so it cannot date a delivery.
    delivered_at = Column(DateTime, nullable=True)


@event.listens_for(AcquisitionRequest, "before_insert")
@event.listens_for(AcquisitionRequest, "before_update")
def _stamp_acquisition_delivery(_mapper, _connection, row: AcquisitionRequest) -> None:
    """Stamp ``delivered_at`` the first time any write path saves a delivered request."""
    if row.delivered_at is None and (
        row.status in ("arrived", "paired") or row.remote_status in ("complete", "available")
    ):
        row.delivered_at = utcnow()


class AcquisitionJob(Base):
    """A reader's acquisition intent, saved before provider requests."""
    __tablename__ = 'acquisition_jobs'

    id = Column(String(32), primary_key=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False, index=True)
    title = Column(String(500), nullable=False)
    authors = Column(String(500), nullable=True)
    isbn13 = Column(String(20), nullable=True)
    series_name = Column(String(500), nullable=True)
    series_index = Column(Integer, nullable=True)
    requested_ebook = Column(Boolean, nullable=False, default=False, server_default='0')
    requested_audiobook = Column(Boolean, nullable=False, default=False, server_default='0')
    ebook_source = Column(String(50), nullable=True)
    ebook_source_id = Column(String(255), nullable=True)
    ebook_filename = Column(String(500), nullable=True)
    audio_source = Column(String(50), nullable=True)
    audio_source_id = Column(String(255), nullable=True)
    ebook_submission_state = Column(String(30), nullable=True)
    audio_submission_state = Column(String(30), nullable=True)
    ebook_submission_reason = Column(String(100), nullable=True)
    audio_submission_reason = Column(String(100), nullable=True)
    ebook_library_state = Column(String(30), nullable=True)
    audio_library_state = Column(String(30), nullable=True)
    ebook_library_reason = Column(String(255), nullable=True)
    audio_library_reason = Column(String(255), nullable=True)
    ebook_review_candidates = Column(Text, nullable=True)
    audio_review_candidates = Column(Text, nullable=True)
    pairing_state = Column(String(30), nullable=True)
    pairing_reason = Column(String(255), nullable=True)
    linked_abs_id = Column(String(255), nullable=True)
    audio_delivered_at = Column(DateTime, nullable=True)
    scan_library_id = Column(String(50), nullable=True)
    scan_scope = Column(String(500), nullable=True)
    scan_job_id = Column(String(100), nullable=True)
    scan_state = Column(String(30), nullable=True)
    scan_reason = Column(String(255), nullable=True)
    scan_attempts = Column(Integer, nullable=False, default=0, server_default='0')
    scan_claimed_at = Column(DateTime, nullable=True)
    scan_completed_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)
    dismissed = Column(Boolean, nullable=False, default=False, server_default='0')


class PendingSuggestion(Base):
    """
    Model for progress-triggered ebook suggestions.
    """
    __tablename__ = 'pending_suggestions'

    id = Column(Integer, primary_key=True, autoincrement=True)
    source = Column(String(50), default='abs')
    source_id = Column(String(255))
    title = Column(String(500))
    author = Column(String(500))
    cover_url = Column(String(500))
    matches_json = Column(Text)
    status = Column(String(20), default='pending')
    created_at = Column(DateTime, default=utcnow)
    origin = Column(String(50), nullable=True, index=True)
    origin_metadata_json = Column(Text, nullable=True)
    user_id = Column(Integer, nullable=True)

    __table_args__ = (Index('ix_pending_suggestions_user_source', 'user_id', 'source_id'),)

    def __init__(self, source_id: str, title: str, author: str = None,
                 cover_url: str = None, matches_json: str = "[]", status: str = 'pending',
                 source: str = None, origin: str = None, origin_metadata_json: str = None,
                 user_id: Optional[int] = None):
        self.user_id = user_id
        self.source = source or 'abs'
        self.source_id = source_id
        self.title = title
        self.author = author
        self.cover_url = cover_url
        self.matches_json = matches_json
        self.status = status
        self.created_at = utcnow()
        self.origin = origin
        self.origin_metadata_json = origin_metadata_json

    @property
    def matches(self):
        import json
        try:
            return json.loads(self.matches_json) if self.matches_json else []
        except json.JSONDecodeError:
            return []

    @property
    def origin_metadata(self):
        import json
        try:
            return json.loads(self.origin_metadata_json) if self.origin_metadata_json else {}
        except json.JSONDecodeError:
            return {}

    @property
    def watch_key(self) -> str | None:
        from src.utils.ebook_sources import WATCH_SUGGESTION_ORIGINS, watch_suggestion_key
        if self.origin not in WATCH_SUGGESTION_ORIGINS:
            return None
        metadata = self.origin_metadata
        if isinstance(metadata, dict):
            return watch_suggestion_key(metadata.get('source_name') or 'BookLore', metadata.get('grimmory_id'))
        return None

    @property
    def approval_consumed(self) -> bool:
        """True for a watch row retired by an approved mapping, as opposed to a user dismissal."""
        return (self.status == 'dismissed' and self.watch_key is not None
                and isinstance(self.origin_metadata, dict) and 'watch_approval' in self.origin_metadata)

    @property
    def action_source_id(self) -> str:
        return self.watch_key or self.source_id

    @property
    def audiobook_count(self):
        """Count only audiobook matches, excluding ebook entries."""
        return sum(1 for m in self.matches if m.get('source') != 'ebook')

    def __repr__(self):
        return f"<PendingSuggestion(id={self.id}, title='{self.title}', status='{self.status}')>"


class AudioAutolinkRemoval(Base):
    """A reader's intentional removal of an audiobook, independent of catalog lifetime."""

    __tablename__ = "audio_autolink_removals"

    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    audio_source = Column(String(50), primary_key=True)
    audio_source_id = Column(String(255), primary_key=True)
    progress_fraction_at_removal = Column(Float, nullable=True)
    removed_at = Column(DateTime, nullable=False, default=utcnow)


class ShelfWatchScan(Base):
    """
    Throttle / history row for the Grimmory "Up Next" shelf watcher.
    One row per Grimmory book that has been considered for auto-matching.
    """
    __tablename__ = 'shelf_watch_scans'

    grimmory_book_id = Column(String(255), primary_key=True)
    grimmory_filename = Column(String(500), nullable=False)
    last_scan_at = Column(DateTime, nullable=False, index=True)
    last_top_score = Column(Float, nullable=True)
    last_status = Column(String(50), nullable=True)

    def __init__(self, grimmory_book_id: str, grimmory_filename: str,
                 last_scan_at: datetime = None, last_top_score: float = None,
                 last_status: str = None):
        self.grimmory_book_id = grimmory_book_id
        self.grimmory_filename = grimmory_filename
        self.last_scan_at = last_scan_at or utcnow()
        self.last_top_score = last_top_score
        self.last_status = last_status

    def __repr__(self):
        return f"<ShelfWatchScan(book_id='{self.grimmory_book_id}', status='{self.last_status}')>"


class Setting(Base):
    """
    Setting model storing application configuration.
    """
    __tablename__ = 'settings'

    key = Column(String(255), primary_key=True)
    value = Column(Text, nullable=True)

    def __init__(self, key: str, value: str = None):
        self.key = key
        self.value = value

    def __repr__(self):
        return f"<Setting(key='{self.key}', value='{self.value}')>"


class BookAlignment(Base):
    """
    Model for storing the computed alignment map for a book.
    Replaces legacy JSON files in transcripts/ directory.
    """
    __tablename__ = 'book_alignments'

    abs_id = Column(String(255), ForeignKey('books.abs_id', ondelete='CASCADE'), primary_key=True)
    alignment_map_json = Column(CompressedText, nullable=False)  # JSON-encoded list of dicts or optimized structure
    last_updated = Column(DateTime, default=utcnow, onupdate=utcnow)
    # How the map was built: 'lexical', 'llm_anchor', 'linear', 'storyteller',
    # 'storyteller_linear'. NULL = pre-provenance (built before LLM alignment shipped).
    align_method = Column(String(32), nullable=True)
    # Length of the ebook text the map was built against. The denominator for
    # converting an audio timestamp to a text fraction: the map's last anchor is
    # not the end of the book, so using it over-reports every position. NULL =
    # built before this was recorded; callers fall back to the last anchor.
    total_chars = Column(Integer, nullable=True)
    # `map_quality.score_map(...).score` (0.0-1.0, higher is better) computed at
    # publish time. NULL = scored before this column existed; backfilled lazily
    # (`DatabaseService.backfill_alignment_quality`), not all at once.
    quality_score = Column(Float, nullable=True)
    # JSON-encoded `MapQuality` fields (anchors, span_chars, max_gap_fraction,
    # anchor_density, density_spread, backwards_fraction) for diagnostics. NULL
    # alongside `quality_score` for the same reason.
    quality_detail = Column(Text, nullable=True)
    # JSON-encoded list of `{char_start, char_end, ts_start, ts_end}` placements
    # (issue #426 phase 1), one per ebook section independently fit to the audio
    # timeline so out-of-order narration (e.g. an EPUB's acknowledgements spined
    # first but narrated last) doesn't force every anchor into one global
    # monotonic chain. NULL = flat monotonic map, legacy path — every map built
    # before this shipped, and every map without out-of-order narration.
    segments_json = Column(Text, nullable=True)

    # Relationship
    book = relationship("Book", back_populates="alignment")

    def __init__(self, abs_id: str, alignment_map_json: str, align_method: str = None,
                 total_chars: int = None, quality_score: float = None,
                 quality_detail: str = None, segments_json: str = None):
        self.abs_id = abs_id
        self.alignment_map_json = alignment_map_json
        self.align_method = align_method
        self.total_chars = total_chars
        self.quality_score = quality_score
        self.quality_detail = quality_detail
        self.segments_json = segments_json


class BookAlignmentBackup(Base):
    """The alignment map a book had immediately before its last CTC overwrite.

    CTC forced alignment (issue #426) replaces a book's map in place. A map that
    passes the acceptance gate can still be worse in positioning than the one it
    replaced (the gate cannot judge that from density alone), so the prior map is
    copied here first, making a bad remap instantly reversible
    (``AlignmentService.restore_previous_alignment``). One row per book: the most
    recent pre-overwrite map only.
    """
    __tablename__ = 'book_alignment_backups'

    abs_id = Column(String(255), ForeignKey('books.abs_id', ondelete='CASCADE'), primary_key=True)
    alignment_map_json = Column(CompressedText, nullable=False)
    align_method = Column(String(32), nullable=True)
    total_chars = Column(Integer, nullable=True)
    # JSON-encoded segment placement index, mirroring `BookAlignment.segments_json`
    # (issue #426 phase 1). Travels with `alignment_map_json` as one inseparable
    # unit: the two describe the same map, and restoring one without the other
    # pairs a map's flat points with a different map's segment boundaries,
    # silently mis-resolving every lookup. NULL for a flat monotonic map, same
    # as the live column.
    segments_json = Column(Text, nullable=True)
    backed_up_at = Column(DateTime, default=utcnow, onupdate=utcnow)

    def __init__(self, abs_id: str, alignment_map_json: str, align_method: str = None,
                 total_chars: int = None, segments_json: str = None):
        self.abs_id = abs_id
        self.alignment_map_json = alignment_map_json
        self.align_method = align_method
        self.total_chars = total_chars
        self.segments_json = segments_json


class ReadingSessionBuffer(Base):
    """Open estimates and durable delivery to Grimmory and BookOrbit; user 0 is the default scope."""
    __tablename__ = 'reading_session_buffers'

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, nullable=False, default=0, server_default='0', index=True)
    abs_id = Column(String(255), ForeignKey('books.abs_id', ondelete='CASCADE'), nullable=False)
    session_type = Column(String(20), nullable=False)
    leader_client = Column(String(50), nullable=False)
    started_at = Column(Float, nullable=False)
    last_event_at = Column(Float, nullable=False)
    accumulated_seconds = Column(Float, nullable=False)
    start_progress = Column(Float, nullable=False)
    end_progress = Column(Float, nullable=False)
    end_location = Column(Text, nullable=True)
    grimmory_book_id = Column(Integer, nullable=True)
    grimmory_status = Column(String(20), nullable=False, default='disabled', server_default='disabled')
    bookorbit_book_id = Column(Integer, nullable=True)
    bookorbit_candidate_ids = Column(Text, nullable=True)
    bookorbit_status = Column(String(20), nullable=False, default='disabled', server_default='disabled')
    delivery_attempts = Column(Integer, nullable=False, default=0, server_default='0')
    closed_at = Column(Float, nullable=True)

    __table_args__ = (
        Index('uq_reading_session_buffer_open', user_id, abs_id, session_type,
              unique=True, sqlite_where=closed_at.is_(None)),
    )


class BookOrbitSessionEvent(Base):
    """User-scoped session receipts and a durable outbox, independent of progress."""
    __tablename__ = 'bookorbit_session_events'

    event_id = Column(String(64), primary_key=True)
    account_scope = Column(String(64), nullable=False, index=True)
    user_id = Column(Integer, nullable=False, index=True)
    abs_id = Column(String(255), nullable=False)
    bookorbit_book_id = Column(Integer, nullable=False)
    direction = Column(String(20), nullable=False)
    origin = Column(String(32), nullable=False, default='bridge')
    status = Column(String(20), nullable=False)
    payload_json = Column(Text, nullable=False)
    local_session_id = Column(Integer, nullable=True)
    created_at = Column(Float, nullable=False)


class BookOrbitPageStatExport(Base):
    """Durable raw-event delivery receipts; independent of progress and local sessions."""
    __tablename__ = 'bookorbit_page_stat_exports'

    event_id = Column(String(64), primary_key=True)
    account_scope = Column(String(64), nullable=False, index=True)
    user_id = Column(Integer, nullable=False, index=True)
    page_stat_id = Column(Integer, nullable=False, index=True)
    last_attempt_at = Column(Float, nullable=False, default=0)
    status = Column(String(20), nullable=False)
    payload_json = Column(Text, nullable=False)
    created_at = Column(Float, nullable=False)


class ReadingSession(Base):
    """
    Local reading session tracking for dashboard stats.
    Recorded when a progress-derived session closes or device telemetry is uploaded.
    """
    __tablename__ = 'reading_sessions'

    id = Column(Integer, primary_key=True, autoincrement=True)
    abs_id = Column(String(255), ForeignKey('books.abs_id', ondelete='CASCADE'), nullable=False, index=True)
    session_type = Column(String(20), nullable=False)   # 'AUDIOBOOK', 'EPUB', 'PDF', 'EBOOK'
    start_time = Column(Float, nullable=False)           # Unix timestamp
    end_time = Column(Float, nullable=False)             # Unix timestamp
    duration_seconds = Column(Integer, nullable=False)   # Capped/estimated
    start_progress = Column(Float, nullable=True)        # 0-1 fraction
    end_progress = Column(Float, nullable=True)          # 0-1 fraction
    leader_client = Column(String(50), nullable=True)    # e.g. 'ABS', 'BookLoreAudio', 'KoSync', 'BookLore'
    # Multi-user: stats are per-user. Nullable during rollout; backfilled in Phase 3.
    user_id = Column(Integer, ForeignKey('users.id'), nullable=True, index=True)
    # Title snapshot so history stays nameable after the book mapping is deleted.
    book_title = Column(String(500), nullable=True)

    book = relationship("Book", back_populates="reading_sessions")

    def __init__(self, abs_id: str, session_type: str, start_time: float, end_time: float,
                 duration_seconds: int, start_progress: float = None, end_progress: float = None,
                 leader_client: str = None, user_id: int = None, book_title: str = None):
        self.abs_id = abs_id
        self.session_type = session_type
        self.start_time = start_time
        self.end_time = end_time
        self.duration_seconds = duration_seconds
        self.start_progress = start_progress
        self.end_progress = end_progress
        self.leader_client = leader_client
        self.user_id = user_id
        self.book_title = book_title


class KOReaderBookStat(Base):
    """
    Raw KOReader book metadata uploaded from statistics.sqlite.
    Stored per book per device and resolved to bridge books at query time.
    """
    __tablename__ = 'koreader_book_stats'

    id = Column(Integer, primary_key=True, autoincrement=True)
    md5 = Column(String(32), nullable=False, index=True)
    device = Column(String(128), nullable=True)
    device_id = Column(String(128), nullable=True)
    device_key = Column(String(128), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey('users.id'), nullable=True, index=True)  # Multi-user (Phase 3 backfill)
    ko_book_id = Column(Integer, nullable=True)
    title = Column(String(500), nullable=True)
    authors = Column(String(500), nullable=True)
    pages = Column(Integer, nullable=True)
    total_read_pages = Column(Integer, nullable=True)
    total_read_time = Column(Integer, nullable=True)
    last_updated = Column(DateTime, default=utcnow, onupdate=utcnow, index=True)

    __table_args__ = (
        UniqueConstraint('md5', 'user_id', 'device_key', name='uq_koreader_book_stats_md5_user_device_key'),
    )

    def __init__(
        self,
        md5: str,
        device_key: str,
        device: str = None,
        device_id: str = None,
        ko_book_id: int = None,
        title: str = None,
        authors: str = None,
        pages: int = None,
        total_read_pages: int = None,
        total_read_time: int = None,
        user_id: int = None,
    ):
        self.md5 = md5
        self.device = device
        self.device_id = device_id
        self.device_key = device_key
        self.user_id = user_id
        self.ko_book_id = ko_book_id
        self.title = title
        self.authors = authors
        self.pages = pages
        self.total_read_pages = total_read_pages
        self.total_read_time = total_read_time
        self.last_updated = utcnow()


class KOReaderPageStat(Base):
    """
    Raw KOReader per-page timing events uploaded from statistics.sqlite.
    """
    __tablename__ = 'koreader_page_stats'

    id = Column(Integer, primary_key=True, autoincrement=True)
    md5 = Column(String(32), nullable=False, index=True)
    device = Column(String(128), nullable=True)
    device_id = Column(String(128), nullable=True)
    device_key = Column(String(128), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey('users.id'), nullable=True, index=True)  # Multi-user (Phase 3 backfill)
    page = Column(Integer, nullable=False)
    start_time = Column(Float, nullable=False, index=True)
    duration = Column(Float, nullable=False)
    total_pages = Column(Integer, nullable=True)
    uploaded_at = Column(DateTime, default=utcnow)

    __table_args__ = (
        UniqueConstraint('md5', 'user_id', 'device_key', 'page', 'start_time', name='uq_koreader_page_stats_user_replay'),
        Index('ix_koreader_page_stats_user_md5_start_time', 'user_id', 'md5', 'start_time'),
        Index('ix_koreader_page_stats_user_start_time', 'user_id', 'start_time'),
    )

    def __init__(
        self,
        md5: str,
        device_key: str,
        page: int,
        start_time: float,
        duration: float,
        device: str = None,
        device_id: str = None,
        total_pages: int = None,
        user_id: int = None,
    ):
        self.md5 = md5
        self.device = device
        self.device_id = device_id
        self.device_key = device_key
        self.user_id = user_id
        self.page = page
        self.start_time = start_time
        self.duration = duration
        self.total_pages = total_pages
        self.uploaded_at = utcnow()


class StoryRecapEntry(Base):
    """A cached LLM story-recap result for one book text (``services/story_recap.py``).

    ``kind`` 'section' holds one section's summary and characters (``idx`` = section
    number); 'rollup' holds the "story so far" written from sections ``0..idx-1``.
    Keyed by the text's hash, not a book or user, so readers of the same EPUB share it.
    """
    __tablename__ = 'story_recap_entries'

    id = Column(Integer, primary_key=True, autoincrement=True)
    text_key = Column(String(64), nullable=False)
    kind = Column(String(16), nullable=False)
    idx = Column(Integer, nullable=False)
    start_char = Column(Integer, nullable=True)
    end_char = Column(Integer, nullable=True)
    model = Column(String(128), nullable=True)
    payload = Column(Text, nullable=False)
    created_at = Column(DateTime, default=utcnow)

    __table_args__ = (
        UniqueConstraint('text_key', 'kind', 'idx', name='uq_story_recap_entry'),
    )


class KOReaderBookStatus(Base):
    """
    Per-device KOReader reading status, read from each device's ``.sdr`` sidecar.

    KOReader keeps reading status in the sidecar's ``summary`` table
    (``status`` = reading | complete | abandoned, plus a ``modified`` date), which
    no existing sync channel carries: KoSync moves position only, and the
    statistics DB has no status column. One row per (md5, user, device); the
    cross-device winner is resolved at read time by
    ``DatabaseService.resolve_koreader_book_status``.

    ``modified`` is the DEVICE's own date for the status change and is stored
    verbatim as ``YYYY-MM-DD``; ``received_at`` is the bridge's own clock. Both are
    kept because they answer different questions — see the resolver for how they
    are ordered.
    """
    __tablename__ = 'koreader_book_status'

    id = Column(Integer, primary_key=True, autoincrement=True)
    md5 = Column(String(32), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey('users.id'), nullable=True, index=True)
    device = Column(String(128), nullable=True)
    device_id = Column(String(128), nullable=True)
    device_key = Column(String(128), nullable=False, index=True)
    status = Column(String(16), nullable=False)
    modified = Column(String(10), nullable=True)      # KOReader's summary.modified, "YYYY-MM-DD"
    received_at = Column(Float, nullable=False)       # bridge clock, epoch seconds
    rating = Column(Integer, nullable=True)           # KOReader's summary.rating, 1-5 stars
    rating_synced = Column(Integer, nullable=True)    # last BookOrbit write for this user and hash
    # For a rated row, the bridge stamps only actual rating changes here.
    last_updated = Column(DateTime, default=utcnow, onupdate=utcnow, index=True)

    __table_args__ = (
        UniqueConstraint('md5', 'user_id', 'device_key', name='uq_koreader_book_status_md5_user_device'),
    )

    def __init__(
        self,
        md5: str,
        device_key: str,
        status: str,
        received_at: float,
        device: str = None,
        device_id: str = None,
        modified: str = None,
        user_id: int = None,
    ):
        self.md5 = md5
        self.device = device
        self.device_id = device_id
        self.device_key = device_key
        self.user_id = user_id
        self.status = status
        self.modified = modified
        self.received_at = received_at
        self.last_updated = utcnow()

    def __repr__(self):
        return (f"<KOReaderBookStatus(md5='{self.md5}', device_key='{self.device_key}', "
                f"status='{self.status}')>")


class KoreaderAnnotation(Base):
    """
    Canonical highlight/annotation store for the device+web annotation hub.

    One row per highlight, keyed by (user, document md5, ann_key). Anchors are
    KOReader-native xpointers plus the highlighted text (the text is the
    re-anchoring fallback when EPUB builds differ between devices/servers —
    position repair happens on the consumers, never here). ``version`` bumps on
    every content change so per-device ack state can compute adds/edits;
    deletions are tombstones so they propagate to every device before cleanup.
    """
    __tablename__ = 'koreader_annotations'
    __table_args__ = (
        UniqueConstraint('md5', 'user_id', 'ann_key', name='uq_koreader_annotation_identity'),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    md5 = Column(String(32), nullable=False, index=True)      # KOSync partial-md5 doc hash
    user_id = Column(Integer, ForeignKey('users.id'), nullable=True, index=True)
    ann_key = Column(String(32), nullable=False, index=True)  # md5(datetime|pos0) exchange key
    datetime = Column(String(19), nullable=False)             # KOReader identity "YYYY-MM-DD HH:MM:SS"
    datetime_updated = Column(String(19), nullable=True)
    pos_format = Column(String(16), nullable=False, default='xpointer')
    pos0 = Column(String(4000), nullable=False)
    pos1 = Column(String(4000), nullable=True)
    drawer = Column(String(16), nullable=True)                # lighten/underscore/strikeout/invert
    color = Column(String(30), nullable=True)
    text = Column(Text, nullable=True)
    note = Column(Text, nullable=True)
    chapter = Column(String(500), nullable=True)
    pageno = Column(Integer, nullable=True)
    source_device = Column(String(128), nullable=True)        # device_key or 'bookorbit'
    version = Column(Integer, nullable=False, default=1)
    deleted = Column(Boolean, nullable=False, default=False)
    deleted_at = Column(DateTime, nullable=True)
    # BookOrbit spoke bookkeeping (which server row mirrors this annotation)
    bookorbit_server_id = Column(Integer, nullable=True, index=True)
    bookorbit_version = Column(Integer, nullable=True)
    bookorbit_synced_at = Column(DateTime, nullable=True)
    # Grimmory / BookLore spoke bookkeeping
    booklore_server_id = Column(Integer, nullable=True, index=True)
    booklore_version = Column(Integer, nullable=True)
    booklore_synced_at = Column(DateTime, nullable=True)
    # Grimmory reader-note (book_notes_v2) id — a separate remote store with its
    # own id space; a row mirrors at most one of annotations/notes per field.
    booklore_note_id = Column(Integer, nullable=True, index=True)
    # Readest spoke bookkeeping
    readest_note_id = Column(String(32), nullable=True, index=True)
    readest_synced_at = Column(DateTime, nullable=True)
    readest_deleted_at = Column(DateTime, nullable=True)
    # Hardcover spoke bookkeeping (highlight id on hardcover.app)
    hardcover_highlight_id = Column(Integer, nullable=True, index=True)
    hardcover_synced_at = Column(DateTime, nullable=True)
    # BookFusion spoke bookkeeping
    bookfusion_highlight_id = Column(Integer, nullable=True, index=True)
    bookfusion_version = Column(Integer, nullable=True)
    bookfusion_synced_at = Column(DateTime, nullable=True)
    bookfusion_deleted_at = Column(DateTime, nullable=True)
    # Kavita spoke bookkeeping (annotation id in Kavita's own store)
    kavita_annotation_id = Column(Integer, nullable=True, index=True)
    kavita_version = Column(BigInteger, nullable=True)
    kavita_synced_at = Column(DateTime, nullable=True)
    kavita_binding = Column(String, nullable=True)
    kavita_pending = Column(String, nullable=True)  # 'create'/'update' sent, reply not yet recorded
    kindle_annotation_id = Column(String, nullable=True, index=True)
    kindle_note_id = Column(String, nullable=True)
    kindle_version = Column(BigInteger, nullable=True)
    kindle_synced_at = Column(DateTime, nullable=True)
    kindle_binding = Column(String, nullable=True)
    kindle_pending = Column(String, nullable=True)
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow, index=True)

    def __init__(self, md5: str, ann_key: str, datetime: str, pos0: str,
                 user_id: int = None, datetime_updated: str = None,
                 pos_format: str = 'xpointer', pos1: str = None,
                 drawer: str = None, color: str = None, text: str = None,
                 note: str = None, chapter: str = None, pageno: int = None,
                 source_device: str = None, version: int = 1,
                 bookorbit_server_id: int = None, bookorbit_version: int = None,
                 booklore_server_id: int = None, booklore_version: int = None):
        self.md5 = md5
        self.user_id = user_id
        self.ann_key = ann_key
        self.datetime = datetime
        self.datetime_updated = datetime_updated
        self.pos_format = pos_format
        self.pos0 = pos0
        self.pos1 = pos1
        self.drawer = drawer
        self.color = color
        self.text = text
        self.note = note
        self.chapter = chapter
        self.pageno = pageno
        self.source_device = source_device
        self.version = version
        self.deleted = False
        self.bookorbit_server_id = bookorbit_server_id
        self.bookorbit_version = bookorbit_version
        self.booklore_server_id = booklore_server_id
        self.booklore_version = booklore_version
        self.created_at = utcnow()
        self.updated_at = utcnow()


class KoreaderAnnotationDeviceState(Base):
    """
    Per-device delivery state for the annotation hub: which annotation version
    (and tombstone) each device has acknowledged, so the exchange can compute
    add/edit/delete deltas per device without re-sending everything.
    """
    __tablename__ = 'koreader_annotation_device_state'
    __table_args__ = (
        UniqueConstraint('annotation_id', 'device_key', name='uq_koreader_annotation_device'),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    annotation_id = Column(Integer, ForeignKey('koreader_annotations.id'), nullable=False, index=True)
    device_key = Column(String(128), nullable=False, index=True)
    acked_version = Column(Integer, nullable=False, default=0)
    ack_deleted = Column(Boolean, nullable=False, default=False)
    key_observed = Column(Boolean, nullable=False, default=False)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)

    def __init__(self, annotation_id: int, device_key: str,
                 acked_version: int = 0, ack_deleted: bool = False,
                 key_observed: bool = False):
        self.annotation_id = annotation_id
        self.device_key = device_key
        self.acked_version = acked_version
        self.ack_deleted = ack_deleted
        self.key_observed = key_observed
        self.updated_at = utcnow()


class BookloreBook(Base):
    """
    Model for caching Grimmory search results, replacing local JSON cache.
    """
    __tablename__ = 'booklore_books'

    id = Column(Integer, primary_key=True, autoincrement=True)
    filename = Column(String(500), index=True, nullable=False, unique=True)
    title = Column(String(500))
    authors = Column(String(500))
    raw_metadata = Column(Text)  # JSON blob of full booklore response
    last_updated = Column(DateTime, default=utcnow, onupdate=utcnow)

    @property
    def raw_metadata_dict(self):
        import json
        try:
            return json.loads(self.raw_metadata) if self.raw_metadata else {}
        except json.JSONDecodeError:
            return {}

    def __init__(self, filename: str, title: str = None, authors: str = None, raw_metadata: str = None):
        self.filename = filename
        self.title = title
        self.authors = authors
        self.raw_metadata = raw_metadata


class EmbeddingCache(Base):
    """
    Persistent cache of Ollama embeddings, keyed by (model, sha256 of the text).
    Lets suggestion scans skip re-embedding unchanged library titles.
    """
    __tablename__ = 'embedding_cache'

    id = Column(Integer, primary_key=True, autoincrement=True)
    model = Column(String(255), nullable=False)
    text_hash = Column(String(64), nullable=False)
    vector_json = Column(Text, nullable=False)
    created_at = Column(DateTime, default=utcnow)

    __table_args__ = (
        Index('ix_embedding_cache_model_hash', 'model', 'text_hash', unique=True),
    )

    def __init__(self, model: str, text_hash: str, vector_json: str):
        self.model = model
        self.text_hash = text_hash
        self.vector_json = vector_json


class User(Base):
    """
    A BookBridge account. Multi-user support: each user logs in and owns their
    own per-service credentials and progress (states/stats). The book catalog
    and alignments are shared across users.
    """
    __tablename__ = 'users'
    # A deleted account's id must never be reissued (sessions + stamped rows).
    __table_args__ = {'sqlite_autoincrement': True}

    id = Column(Integer, primary_key=True, autoincrement=True)
    username = Column(String(255), nullable=False, unique=True, index=True)
    password_hash = Column(String(255), nullable=True)
    role = Column(String(20), nullable=False, default='user')  # 'admin' | 'user'
    active = Column(Integer, nullable=False, default=1)  # 1=active, 0=disabled
    created_at = Column(DateTime, default=utcnow)
    last_login = Column(DateTime, nullable=True)
    # UI language (i18n). NULL = never chosen; resolve from Accept-Language, then
    # English. Deliberately not set in __init__ so existing create_user call sites
    # are untouched.
    language = Column(String(10), nullable=True)

    credentials = relationship("UserCredential", back_populates="user", cascade="all, delete-orphan")

    def __init__(self, username: str, password_hash: str = None, role: str = 'user',
                 active: int = 1):
        self.username = username
        self.password_hash = password_hash
        self.role = role
        self.active = active
        self.created_at = utcnow()

    @property
    def is_admin(self) -> bool:
        return self.role == 'admin'

    def __repr__(self):
        return f"<User(id={self.id}, username='{self.username}', role='{self.role}')>"


class UserCredential(Base):
    """
    Per-user, per-service setting/credential (a user-scoped mirror of `settings`).
    Holds the values that differ per user — ABS/Storyteller/CWA/KOReader/BookOrbit
    credentials and per-service toggles. Global engine settings stay in `settings`.
    """
    __tablename__ = 'user_credentials'

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False, index=True)
    key = Column(String(255), nullable=False)
    value = Column(Text, nullable=True)

    user = relationship("User", back_populates="credentials")

    __table_args__ = (
        Index('ix_user_credentials_user_key', 'user_id', 'key', unique=True),
    )

    def __init__(self, user_id: int, key: str, value: str = None):
        self.user_id = user_id
        self.key = key
        self.value = value

    def __repr__(self):
        return f"<UserCredential(user_id={self.user_id}, key='{self.key}')>"


class UserBook(Base):
    """Membership link: a user has matched/claimed a book.

    The `Book` catalog row (and its alignment/transcript/jobs) is shared, while
    visibility and the koplugin manifest are scoped per user. A book can be
    claimed by several users (same shared ABS item, or each user matching their
    own library copy) — one row per (user, book)."""
    __tablename__ = 'user_books'

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False, index=True)
    abs_id = Column(String(255), ForeignKey('books.abs_id', ondelete='CASCADE'), nullable=False, index=True)
    created_at = Column(DateTime, nullable=True)
    synopsis_text = Column(Text, nullable=True)
    synopsis_checked_at = Column(Float, nullable=True)
    # This reader keeps the book off Hardcover.
    hardcover_blocked = Column(Boolean, nullable=True)

    __table_args__ = (
        Index('ix_user_books_user_abs', 'user_id', 'abs_id', unique=True),
    )

    def __init__(self, user_id: int, abs_id: str):
        self.user_id = user_id
        self.abs_id = abs_id
        self.created_at = utcnow()

    def __repr__(self):
        return f"<UserBook(user_id={self.user_id}, abs_id='{self.abs_id}')>"


class UserBookFusionLink(Base):
    """Per-user link between a shared BookBridge book and a BookFusion book."""
    __tablename__ = 'user_bookfusion_links'

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False, index=True)
    abs_id = Column(String(255), ForeignKey('books.abs_id', ondelete='CASCADE'), nullable=False, index=True)
    bookfusion_id = Column(String(255), nullable=False)
    title = Column(String(500), nullable=True)
    author = Column(String(500), nullable=True)
    created_at = Column(DateTime, nullable=True)
    updated_at = Column(DateTime, nullable=True)

    __table_args__ = (
        Index('ix_user_bookfusion_links_user_abs', 'user_id', 'abs_id', unique=True),
        Index('ix_user_bookfusion_links_user_bookfusion', 'user_id', 'bookfusion_id', unique=True),
    )

    def __init__(self, user_id: int, abs_id: str, bookfusion_id: str,
                 title: str = None, author: str = None):
        self.user_id = user_id
        self.abs_id = abs_id
        self.bookfusion_id = str(bookfusion_id)
        self.title = title
        self.author = author
        now = utcnow()
        self.created_at = now
        self.updated_at = now

    def __repr__(self):
        return f"<UserBookFusionLink(user_id={self.user_id}, abs_id='{self.abs_id}', bookfusion_id='{self.bookfusion_id}')>"


class UserKindleLink(Base):
    """A reader's Send-to-Kindle document paired with a shared BookBridge book.

    One row per reader and Amazon document. ``status`` is ``linked`` (synced),
    ``suggested`` (waiting for the reader to confirm) or ``dismissed`` (the reader
    said no; discovery does not offer this pair again). ``device_serial`` is the
    Kindle device the document was found through: a document id belongs to one
    Amazon account, so a row from another device is never used.
    """
    __tablename__ = 'user_kindle_links'

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False, index=True)
    abs_id = Column(String(255), ForeignKey('books.abs_id', ondelete='CASCADE'), nullable=False, index=True)
    doc_id = Column(String(255), nullable=False)
    device_serial = Column(String(64), nullable=False)
    status = Column(String(16), nullable=False)
    title = Column(String(500), nullable=True)
    author = Column(String(500), nullable=True)
    created_at = Column(DateTime, nullable=True)
    updated_at = Column(DateTime, nullable=True)

    __table_args__ = (
        Index('ix_user_kindle_links_user_doc', 'user_id', 'doc_id', unique=True),
        Index('ix_user_kindle_links_user_book_linked', 'user_id', 'abs_id', unique=True,
              sqlite_where=text("status = 'linked'")),
    )


class UserCompanionAudio(Base):
    """Verified audio links per user and provider, bound to the primary item."""

    __tablename__ = 'user_companion_audio'
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), primary_key=True)
    abs_id = Column(String(255), ForeignKey('books.abs_id', ondelete='CASCADE'), primary_key=True)
    provider = Column(String(32), primary_key=True)
    item_id = Column(String(255), nullable=False)
    primary_provider = Column(String(32), nullable=False)
    primary_item_id = Column(String(255), nullable=False)
    __table_args__ = (Index('ix_user_companion_audio_item', 'user_id', 'provider', 'item_id', unique=True),)


class AudioBookmarkLink(Base):
    """Tracks which hub highlight mirrors one remote audio bookmark.

    One row per (user, provider, direction, remote bookmark). ``state`` is
    'active', 'retired' (the remote bookmark was deleted) or 'dismissed' (the
    reader deleted the highlight; never recreated).
    """
    __tablename__ = 'audio_bookmark_links'
    __table_args__ = (
        UniqueConstraint('user_id', 'provider', 'direction', 'remote_bookmark_id',
                         name='uq_audio_bookmark_link_identity'),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False, index=True)
    provider = Column(String(32), nullable=False)
    direction = Column(String(32), nullable=False)
    remote_book_id = Column(String(255), nullable=False, index=True)
    remote_bookmark_id = Column(String(255), nullable=False)
    abs_id = Column(String(255), nullable=True)
    doc_md5 = Column(String(32), nullable=True)
    ann_key = Column(String(32), nullable=True)
    position_ms = Column(Integer, nullable=True)
    title = Column(String(500), nullable=True)
    note = Column(Text, nullable=True)
    state = Column(String(16), nullable=False, default='active')
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)


class UserBookOrbitLink(Base):
    """Per-user link between a shared BookBridge book and BookOrbit remote IDs.

    Carries both optional per-user BookOrbit identities (ebook_id and audio_id)
    plus useful title/author metadata and timestamps.  One link per
    ``(user_id, abs_id)``; provider IDs are NOT globally unique because the same
    remote identity may legitimately be shared across users.
    """
    __tablename__ = 'user_bookorbit_links'

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False, index=True)
    abs_id = Column(String(255), ForeignKey('books.abs_id', ondelete='CASCADE'), nullable=False, index=True)
    ebook_id = Column(String(255), nullable=True)
    audio_id = Column(String(255), nullable=True)
    title = Column(String(500), nullable=True)
    author = Column(String(500), nullable=True)
    created_at = Column(DateTime, nullable=True)
    updated_at = Column(DateTime, nullable=True)

    __table_args__ = (
        Index('ix_user_bookorbit_links_user_abs', 'user_id', 'abs_id', unique=True),
    )

    def __init__(self, user_id: int, abs_id: str, ebook_id: str = None,
                 audio_id: str = None, title: str = None, author: str = None):
        self.user_id = user_id
        self.abs_id = abs_id
        self.ebook_id = str(ebook_id) if ebook_id else None
        self.audio_id = str(audio_id) if audio_id else None
        self.title = title
        self.author = author
        now = utcnow()
        self.created_at = now
        self.updated_at = now

    def __repr__(self):
        return f"<UserBookOrbitLink(user_id={self.user_id}, abs_id='{self.abs_id}', ebook_id='{self.ebook_id}', audio_id='{self.audio_id}')>"


# Database configuration
class DatabaseManager:
    """
    Database manager handling SQLAlchemy engine and session management.
    """

    # WAL mode needs a shared-memory index (mmap) and proper byte-range locking.
    # Network / passthrough filesystems don't provide them, and on those WAL
    # silently breaks durability: the -wal/-shm sidecars never reach the backing
    # store and the main db file is only updated by a checkpoint that never
    # lands. Use a rollback journal there so each commit writes straight to the
    # db file. 9p is the Docker Desktop (Windows/macOS) bind-mount filesystem.
    _WAL_UNSAFE_FILESYSTEMS = {
        "9p", "v9fs", "nfs", "nfs4", "cifs", "smb3", "smbfs",
        "fuse", "fuseblk", "vboxsf", "drvfs", "msdos", "vfat", "exfat",
    }

    def __init__(self, db_path: str):
        self.db_path = os.path.abspath(db_path)
        self._filesystem_type = self._filesystem_type_for_path(self.db_path)
        self._journal_mode_logged = False
        self._journal_mode_warned = False
        # Give blocked writers a bounded chance to outlive ordinary lock
        # contention. This is an internal database safety policy, not a runtime
        # setting: the settings database is unavailable until this engine exists.
        self._busy_timeout_ms = 60_000
        # Increase timeout to reduce lock errors, allow multi-thread access.
        # Using 4 slashes guarantees an absolute path in SQLAlchemy
        self.engine = create_engine(
            f'sqlite:///{self.db_path}',
            echo=False,
            connect_args={'timeout': self._busy_timeout_ms / 1000, 'check_same_thread': False}
        )

        journal_mode = self._resolve_journal_mode()
        unsafe_filesystem = (
            self._filesystem_type
            and self._filesystem_type.lower() in self._WAL_UNSAFE_FILESYSTEMS
        )

        from sqlalchemy import event
        @event.listens_for(self.engine, "connect")
        def set_sqlite_pragma(dbapi_connection, connection_record):
            cursor = dbapi_connection.cursor()
            cursor.execute(f"PRAGMA journal_mode={journal_mode}")
            actual_journal_mode = (cursor.fetchone() or [""])[0]
            cursor.execute("PRAGMA synchronous=NORMAL")
            # Apply the busy timeout to every connection (not just the primary
            # pool) so blocked writers wait rather than failing immediately.
            cursor.execute(f"PRAGMA busy_timeout={self._busy_timeout_ms}")
            if not self._journal_mode_logged:
                logger.info(
                    "SQLite journal mode for '%s': requested=%s actual=%s filesystem=%s",
                    self.db_path,
                    journal_mode,
                    actual_journal_mode,
                    self._filesystem_type or "unknown",
                )
                self._journal_mode_logged = True
            # On a WAL-unsafe filesystem (e.g. 9p) the DELETE journal must take, or writes
            # can silently fail to persist. Log loudly rather than crash — a noisy DB beats
            # a connection that raises on every attempt (which would take the app down).
            if (
                unsafe_filesystem
                and journal_mode.upper() == "DELETE"
                and str(actual_journal_mode).lower() != "delete"
                and not self._journal_mode_warned
            ):
                logger.error(
                    "⚠️ Database '%s' is on '%s', but SQLite reported journal_mode=%r after "
                    "requesting DELETE. WAL is unsafe here — writes may not persist. "
                    "Set DB_JOURNAL_MODE=DELETE or move the DB off this filesystem.",
                    self.db_path, self._filesystem_type, actual_journal_mode,
                )
                self._journal_mode_warned = True
            cursor.close()

        self.SessionLocal = sessionmaker(bind=self.engine)

        # Note: Schema creation is handled by Alembic migrations
        # No longer calling Base.metadata.create_all() here

    def _resolve_journal_mode(self) -> str:
        """Pick a SQLite journal mode safe for the db's filesystem.

        Honors a `DB_JOURNAL_MODE` env override; otherwise uses WAL on local
        filesystems and a DELETE rollback journal on filesystems that can't
        support WAL (see `_WAL_UNSAFE_FILESYSTEMS`)."""
        override = os.environ.get("DB_JOURNAL_MODE", "").strip().upper()
        if override:
            return override

        fstype = self._filesystem_type_for_path(self.db_path)
        if fstype and fstype.lower() in self._WAL_UNSAFE_FILESYSTEMS:
            logger.warning(
                "⚠️ Database '%s' is on a '%s' filesystem that does not support "
                "SQLite WAL; using DELETE journal mode so writes persist.",
                self.db_path, fstype,
            )
            return "DELETE"
        return "WAL"

    @staticmethod
    def _filesystem_type_for_path(path: str) -> Optional[str]:
        """Best-effort fstype of the mount containing `path` (Linux/proc)."""
        try:
            # `path` is already absolute (DatabaseManager stores an abspath);
            # avoid re-running abspath so the matching is OS-independent.
            target = path
            best_mount = ""
            best_fstype = None
            with open("/proc/mounts", "r") as handle:
                for line in handle:
                    parts = line.split()
                    if len(parts) < 3:
                        continue
                    mount_point = parts[1].replace("\\040", " ")
                    fstype = parts[2]
                    if (target == mount_point or target.startswith(mount_point.rstrip("/") + "/")) \
                            and len(mount_point) >= len(best_mount):
                        best_mount = mount_point
                        best_fstype = fstype
            return best_fstype
        except Exception:
            return None

    def get_session(self):
        """Get a new database session."""
        return self.SessionLocal()

    def close(self):
        """Close the database engine."""
        self.engine.dispose()
