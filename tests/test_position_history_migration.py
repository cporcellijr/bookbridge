"""The `position_history` migration creates its table once and matches the model."""

import importlib.util
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from src.db.models import Base, PositionHistory

_MIGRATION = Path(__file__).resolve().parents[1] / "alembic/versions/p34a20261223_position_history.py"


@pytest.fixture
def migration():
    spec = importlib.util.spec_from_file_location("position_history_migration", _MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def engine():
    engine = sa.create_engine("sqlite:///:memory:")
    yield engine
    engine.dispose()


def _run(engine, migration, fn):
    with engine.begin() as conn:
        old_op = migration.op
        try:
            migration.op = Operations(MigrationContext.configure(conn))
            fn()
        finally:
            migration.op = old_op


def _shape(engine) -> tuple:
    inspector = sa.inspect(engine)
    return (
        {c["name"]: (str(c["type"]), c["nullable"]) for c in inspector.get_columns("position_history")},
        {i["name"]: i["column_names"] for i in inspector.get_indexes("position_history")},
        {(f["constrained_columns"][0], f["referred_table"], f["options"].get("ondelete"))
         for f in inspector.get_foreign_keys("position_history")},
    )


def test_the_migrated_table_matches_the_model(engine, migration):
    _run(engine, migration, migration.upgrade)
    model_engine = sa.create_engine("sqlite:///:memory:")
    try:
        Base.metadata.create_all(model_engine)
        assert _shape(engine) == _shape(model_engine)
    finally:
        model_engine.dispose()


def test_upgrade_keeps_a_table_the_app_already_created(engine, migration):
    """The first version of the feature had no revision: start-up made the table."""
    Base.metadata.create_all(engine)
    with engine.begin() as conn:
        conn.execute(PositionHistory.__table__.insert().values(
            user_id=1, abs_id="book", kind="sync", started_at=1.0, recorded_at=1.0, percentage=0.4))

    _run(engine, migration, migration.upgrade)

    with engine.connect() as conn:
        assert conn.execute(sa.select(PositionHistory.__table__.c.percentage)).scalars().all() == [0.4]


def test_downgrade_drops_the_table_and_tolerates_a_missing_one(engine, migration):
    _run(engine, migration, migration.upgrade)
    _run(engine, migration, migration.downgrade)
    _run(engine, migration, migration.downgrade)

    assert "position_history" not in sa.inspect(engine).get_table_names()
