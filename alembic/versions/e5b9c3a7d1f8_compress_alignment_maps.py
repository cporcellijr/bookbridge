"""Compress stored alignment maps and drop maps whose book is gone.

Alignment maps are JSON lists of {char, ts} points, often several MB per book;
zlib shrinks them ~5x. `CompressedText` stores new maps compressed and still
reads plain rows, so this only converts existing rows. Deleted books also left
their backup maps behind (no ORM cascade, and SQLite does not enforce the
foreign key on established installs): one install held 283 MB of them.

Every step runs outside the migration transaction. Each row is deleted or
compressed in its own commit, so the rollback journal never holds more than
one map, and a failure (a full disk, a lock) only leaves the remaining maps
as they were, which still read. Startup is never blocked by any step.

Revision ID: e5b9c3a7d1f8
Revises: d2a6f1c8e3b4
Create Date: 2026-12-02
"""
import logging
import zlib

from alembic import op
import sqlalchemy as sa

revision = "e5b9c3a7d1f8"
down_revision = "d2a6f1c8e3b4"
branch_labels = None
depends_on = None

logger = logging.getLogger("alembic.runtime.migration")

_TABLES = ("book_alignments", "book_alignment_backups")


def _tables(bind) -> list[str]:
    present = set(sa.inspect(bind).get_table_names())
    return [t for t in _TABLES if t in present]


def _convert(bind, table: str, want_type: str, transform) -> int:
    """Rewrite every row whose map is stored as `want_type`, one row at a time."""
    ids = [r[0] for r in bind.execute(sa.text(
        f"SELECT abs_id FROM {table} WHERE typeof(alignment_map_json) = :t"), {"t": want_type})]
    for abs_id in ids:
        value = bind.execute(sa.text(
            f"SELECT alignment_map_json FROM {table} WHERE abs_id = :id"), {"id": abs_id}).scalar()
        bind.execute(sa.text(f"UPDATE {table} SET alignment_map_json = :v WHERE abs_id = :id"),
                     {"v": transform(value), "id": abs_id})
    return len(ids)


def upgrade() -> None:
    bind = op.get_bind()
    tables = _tables(bind)
    if "books" not in set(sa.inspect(bind).get_table_names()):
        return
    with op.get_context().autocommit_block():
        try:
            for table in tables:
                orphans = [r[0] for r in bind.execute(sa.text(
                    f"SELECT abs_id FROM {table} WHERE abs_id NOT IN (SELECT abs_id FROM books)"))]
                for abs_id in orphans:
                    bind.execute(sa.text(f"DELETE FROM {table} WHERE abs_id = :id"), {"id": abs_id})
                logger.info("Alignment maps: %s removed %d without a book", table, len(orphans))
        except Exception:
            logger.warning("Alignment maps: removing maps of deleted books stopped; the rest stay in the "
                           "database (needs free disk about the size of one map; not retried)", exc_info=True)
        try:
            for table in tables:
                converted = _convert(bind, table, "text", lambda v: zlib.compress(v.encode("utf-8"), 6))
                logger.info("Alignment maps: %s compressed %d", table, converted)
        except Exception:
            logger.warning("Alignment maps: compression stopped; the remaining maps stay uncompressed "
                           "and still read (needs free disk about the size of one map; not retried)",
                           exc_info=True)
            return
        try:
            bind.execute(sa.text("VACUUM"))
        except Exception:
            logger.warning("Alignment maps: VACUUM failed; the database keeps its old file size (needs free "
                           "disk about the database's size in /data and in the container's temp folder; "
                           "not retried)", exc_info=True)


def downgrade() -> None:
    bind = op.get_bind()
    for table in _tables(bind):
        _convert(bind, table, "blob", lambda v: zlib.decompress(bytes(v)).decode("utf-8"))
