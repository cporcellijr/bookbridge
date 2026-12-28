import gc
import os
import shutil
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parent.parent
TESTS = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(TESTS) not in sys.path:
    sys.path.insert(0, str(TESTS))

from src.db.database_service import DatabaseService
from suite_lock import SYSTEM_TEMP_DIR, SuiteLock, SuiteLockBusy

TEST_SUITE_LOCK_PATH = SYSTEM_TEMP_DIR / "bookbridge-pytest-controller.lock"
TEST_TEMP_PARENT = SYSTEM_TEMP_DIR / "bookbridge-pytest-tmp"
_WORKER_TEMP_ROOT_KEY = "bookbridge_test_temp_root"


def _create_temp_dir(parent: Path, prefix: str) -> Path:
    """Create an isolated pytest scratch directory below a low-cardinality parent."""
    parent.mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix=prefix, dir=parent))


def _restore_tempdir(previous: str | None, owned_root: Path | None = None) -> None:
    """Restore tempfile state and remove only a root created by this controller."""
    tempfile.tempdir = previous
    if owned_root is not None:
        if os.name == "nt":
            # Release unreachable SQLite pools before removing their scratch files.
            gc.collect()
        shutil.rmtree(owned_root, ignore_errors=True)


def pytest_sessionstart(session: pytest.Session) -> None:
    """Prevent two pytest controllers from running the suite at once."""
    config = session.config
    if hasattr(config, "workerinput"):
        # xdist workers receive the controller-owned root through workerinput. Fake
        # worker configs in lock tests have no root and preserve their no-op behavior.
        root = config.workerinput.get(_WORKER_TEMP_ROOT_KEY)
        if root is not None:
            previous = tempfile.tempdir
            worker_dir = _create_temp_dir(
                Path(root), f"w_{config.workerinput.get('workerid', 'xdist')}_"
            )
            tempfile.tempdir = str(worker_dir)
            config.add_cleanup(lambda: _restore_tempdir(previous))
        return

    # Lock acquisition must use the stable real OS temp path, before redirection.
    lock = SuiteLock(TEST_SUITE_LOCK_PATH)
    config.add_cleanup(lock.close)
    try:
        lock.acquire()
    except SuiteLockBusy as exc:
        raise pytest.UsageError(
            "Another BookBridge pytest controller is already running "
            f"(lock: {exc}). Wait for it to finish before retrying."
        ) from exc

    previous = tempfile.tempdir
    owned_root = _create_temp_dir(TEST_TEMP_PARENT, "controller_")
    config._bookbridge_temp_root = owned_root
    config.add_cleanup(lambda: _restore_tempdir(previous, owned_root))
    tempfile.tempdir = str(owned_root)


@pytest.hookimpl(optionalhook=True)
def pytest_configure_node(node) -> None:
    """Give xdist workers the controller-owned root without changing their env."""
    root = getattr(node.config, "_bookbridge_temp_root", None)
    if root is not None:
        node.workerinput[_WORKER_TEMP_ROOT_KEY] = str(root)

# Env keys the per-module restore must NOT rewind (see restore_environ_after_module).
_ENVIRON_CARRY_OVER = ("DATA_DIR",)


@pytest.fixture(scope="module", autouse=True)
def restore_environ_after_module():
    """Contain each module's os.environ writes so the suite passes in any order.

    `create_app()` runs `ConfigLoader.load_settings()`, which mirrors every DB
    setting into `os.environ` (DB wins over compose env, by design). Sixteen test
    modules call `create_app()`, and that write used to outlive them and
    reconfigure every later module in the same process — it left
    `BOOKORBIT_ENABLED='false'` with blank credentials, so `is_configured()`
    returned False and `test_bookorbit_client` / `test_booklore_client` failed
    whenever they ran after one of those modules. Only file order hid it.

    Snapshotting at module setup (not import) keeps every module's own
    import-time env setup intact, because pytest imports all modules during
    collection before any test runs. Restoring at module teardown leaves
    behavior *within* a module untouched.
    """
    snapshot = dict(os.environ)
    try:
        yield
    finally:
        # DATA_DIR is test-harness plumbing, not a service setting: modules set it
        # at import to point at their own temp dir, and rewinding it would retarget
        # a DatabaseService/log path that a module is still holding open (on Windows
        # that surfaces as a PermissionError in a test's own rmtree cleanup). Leave
        # it exactly as it behaved before this fixture existed.
        carry_over = {k: os.environ[k] for k in _ENVIRON_CARRY_OVER if k in os.environ}
        os.environ.clear()
        os.environ.update(snapshot)
        os.environ.update(carry_over)


@pytest.fixture(scope="session")
def migrated_database_template(tmp_path_factory):
    """Build the current empty schema once for ordinary isolated DB tests."""
    template = tmp_path_factory.mktemp("database-template") / "empty.db"
    service = DatabaseService(str(template))
    service.db_manager.close()
    return template


@pytest.fixture(autouse=True)
def clone_migrated_database(request, monkeypatch, migrated_database_template):
    """Clone the migrated template instead of rerunning Alembic for every test."""
    if request.node.get_closest_marker("real_database_migrations"):
        yield
        return

    original_init = DatabaseService.__init__

    def fast_init(service, db_path):
        path = Path(db_path).resolve()
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists() or path.stat().st_size == 0:
            shutil.copyfile(migrated_database_template, path)
            with patch.object(DatabaseService, "_run_alembic_migrations"):
                original_init(service, str(path))
            return
        original_init(service, str(path))

    monkeypatch.setattr(DatabaseService, "__init__", fast_init)
    yield


@pytest.fixture(autouse=True)
def no_kosync_debounce_thread(monkeypatch):
    """Never start the real KoSync debounce loop: it outlives the test that starts it
    and its 10 s ticks finalize later tests' open sessions (fixed timestamps). Every
    PUT also finalizes stale sessions inline, so no test inherits another's either."""
    from src.api import kosync_server

    def clear_kosync_queues():
        with kosync_server._kosync_open_sessions_lock:
            kosync_server._kosync_open_sessions.clear()
        with kosync_server._kosync_debounce_lock:
            kosync_server._kosync_debounce.clear()

    monkeypatch.setattr(kosync_server, "_start_kosync_debounce_thread", lambda: None)
    clear_kosync_queues()
    yield
    clear_kosync_queues()


@pytest.fixture(autouse=True)
def fresh_llm_model_quirks():
    """Tests reuse server URLs and model names, so none may inherit another's learned model quirks."""
    from src.api.openai_compatible_client import forget_model_quirks

    forget_model_quirks()
    yield
    forget_model_quirks()


@pytest.fixture(autouse=True)
def fresh_observation_trail():
    """Tests reuse book ids, so none may inherit another's recorded rewind."""
    from src.services import observation_trail

    observation_trail.clear()
    yield
    observation_trail.clear()


@pytest.fixture(autouse=True)
def fresh_koreader_refusals(monkeypatch):
    """Tests reuse BookOrbit sync logins, so none may inherit another's refusal."""
    from src.api import bookorbit_client

    monkeypatch.setattr(bookorbit_client, "_koreader_refused_until", {})


@pytest.fixture(autouse=True)
def fresh_grimmory_logins():
    """Tests reuse Grimmory credentials, so none may inherit another's shared access token."""
    from src.api.booklore_client import forget_grimmory_logins

    forget_grimmory_logins()
    yield
    forget_grimmory_logins()


@pytest.fixture(autouse=True)
def fresh_linked_readalong_cache():
    """Tests reuse EPUB names, so no test may see another's remembered read-along answer."""
    def clear():
        web_server = sys.modules.get("src.web_server")
        if web_server is not None:
            web_server._linked_readalong_seen.clear()

    clear()
    yield
    clear()


@pytest.fixture(autouse=True)
def kindle_amazon_access(request, monkeypatch):
    """Kindle tests mock Amazon, so they run with the kill switch lifted unless they test it."""
    if not request.node.get_closest_marker("kindle_shipped_off"):
        from src.api import kindle_client

        monkeypatch.setattr(kindle_client, "AMAZON_ACCESS_ENABLED", True)
    yield


@pytest.fixture(autouse=True)
def fast_password_hashing(request, monkeypatch):
    """Use a valid low-cost password hash except in the security contract test."""
    if request.node.get_closest_marker("production_password_hash"):
        yield
        return

    from werkzeug import security

    production_hash = security.generate_password_hash

    def generate_test_hash(password, method="scrypt", salt_length=16):
        return production_hash(password, method="pbkdf2:sha256:1", salt_length=4)

    monkeypatch.setattr(security, "generate_password_hash", generate_test_hash)
    yield
