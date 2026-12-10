"""
Pytest configuration and fixtures for Borg UI tests

This is the main conftest.py that configures pytest and imports
fixtures from the fixtures/ directory.
"""

import pytest
import asyncio
import atexit
import os
import shutil
import sys
import tempfile
import warnings

# Suppress asyncio ResourceWarning for unclosed transports during test cleanup
# This is a known issue in Python 3.9+ where subprocess transports may not be
# fully cleaned up before the event loop closes
warnings.filterwarnings(
    "ignore", message="unclosed transport", category=ResourceWarning
)
warnings.filterwarnings(
    "ignore", message="unclosed", category=ResourceWarning, module="asyncio"
)

# Set up test environment variables BEFORE importing app modules
os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="borg-test-data-")
os.environ["DATABASE_URL"] = f"sqlite:///{os.environ['DATA_DIR']}/test.db"
os.environ["SECRET_KEY"] = "test-secret-key-for-testing-only"
os.environ["ENVIRONMENT"] = "test"
os.environ["ACTIVATION_SERVICE_URL"] = ""
os.environ["ENABLE_STARTUP_LICENSE_SYNC"] = "false"
os.environ["ERROR_REPORTING_ENABLED"] = "false"
os.environ["BORG_UNKNOWN_UNENCRYPTED_REPO_ACCESS_IS_OK"] = "yes"
os.environ["BORG_RELOCATED_REPO_ACCESS_IS_OK"] = "yes"
os.environ["HOME"] = os.path.join(os.environ["DATA_DIR"], "home")


def _remove_data_dir(path, owner_pid):
    """Delete the data directory when the process that created it exits.

    Every pytest process, xdist workers included, creates its own. A forked
    child inherits this hook but must leave its parent's directory alone.
    """
    if os.getpid() == owner_pid:
        shutil.rmtree(path, ignore_errors=True)


# At exit rather than in a pytest hook: application threads can still use the
# directory until then, and an aborted run gets here too.
atexit.register(_remove_data_dir, os.environ["DATA_DIR"], os.getpid())

_borg_base_dir = os.path.join(os.environ["DATA_DIR"], "borg")
_borg_config_dir = os.path.join(_borg_base_dir, "config")
_borg_cache_dir = os.path.join(_borg_base_dir, "cache")
_borg_security_dir = os.path.join(_borg_base_dir, "security")
_borg_keys_dir = os.path.join(_borg_base_dir, "keys")
_user_borg_keys_dir = os.path.join(os.environ["HOME"], ".config", "borg", "keys")

os.makedirs(_borg_config_dir, exist_ok=True)
os.makedirs(_borg_cache_dir, exist_ok=True)
os.makedirs(_borg_security_dir, exist_ok=True)
os.makedirs(_borg_keys_dir, exist_ok=True)
os.makedirs(_user_borg_keys_dir, exist_ok=True)

os.environ["BORG_BASE_DIR"] = _borg_base_dir
os.environ["BORG_CONFIG_DIR"] = _borg_config_dir
os.environ["BORG_CACHE_DIR"] = _borg_cache_dir
os.environ["BORG_SECURITY_DIR"] = _borg_security_dir
os.environ["BORG_KEYS_DIR"] = _borg_keys_dir


def _give_xdist_worker_its_own_databases():
    """Point each pytest-xdist worker at Redis and Postgres databases of its own.

    Postgres tests reset the public schema of BORG_TEST_POSTGRES_URL and the
    cache's clear() flushes its Redis database, so workers sharing either
    would wipe each other's state mid-test. Settings and test modules read
    these variables at import, which happens after this runs.
    """
    worker = os.environ.get("PYTEST_XDIST_WORKER")
    if not worker:
        return
    # ponytail: Redis has 16 databases; past 16 workers two would share one.
    redis_db = str(int(worker.removeprefix("gw")) % 16)
    os.environ["REDIS_DB"] = redis_db
    # A REDIS_URL, from the shell or .env, wins over REDIS_DB in the cache
    # service, and redis://, unix:// and ?db= all pick the database
    # differently. An exported empty value beats .env and sends every worker
    # to REDIS_HOST/REDIS_PORT with its own REDIS_DB.
    os.environ["REDIS_URL"] = ""

    url = os.environ.get("BORG_TEST_POSTGRES_URL")
    if not url:
        return

    from sqlalchemy import create_engine, text
    from sqlalchemy.engine import make_url

    base = make_url(url)
    name = f"{base.database}_{worker}"
    admin = create_engine(base, isolation_level="AUTOCOMMIT")
    try:
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
            conn.execute(text(f'CREATE DATABASE "{name}"'))
    finally:
        admin.dispose()
    os.environ["BORG_TEST_POSTGRES_URL"] = base.set(database=name).render_as_string(
        hide_password=False
    )


_give_xdist_worker_its_own_databases()

# Add parent directory to path so we can import from app/
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

# tests/manual holds live-server scripts driven by the smoke runners and by
# hand; a bare `pytest` must not collect them. An explicit path still runs.
collect_ignore = ["manual"]

# Import fixtures from fixtures directory
pytest_plugins = [
    "tests.fixtures.database",
    "tests.fixtures.api",
    "tests.fixtures.borg",
]


@pytest.fixture(autouse=True)
def _no_host_mount_table(tmp_path_factory):
    """Path checks read the process's mount table on Linux; tests get an empty
    one, so the machine they run on does not decide what is refused. Set by
    hand: asking for `monkeypatch` here would move its undo behind every
    test's own fixtures."""
    from app.utils import local_paths

    table = tmp_path_factory.getbasetemp() / "empty-mountinfo"
    table.touch()
    real, local_paths._MOUNT_TABLE = local_paths._MOUNT_TABLE, str(table)
    yield
    local_paths._MOUNT_TABLE = real


@pytest.fixture(scope="session", autouse=True)
def _no_real_analytics_posts():
    """The analytics sender posts from a daemon thread, so an event a test
    queued can still go out after that test's requests.post mock is undone
    (the 'kaboom' reports from CI on the dashboard). Tests that mock
    requests.post restore this guard, never the real function."""
    import requests

    real_post = requests.post

    def guarded(url, *args, **kwargs):
        if "borgui.com" in str(url):
            raise RuntimeError(f"tests must not post analytics to {url}")
        return real_post(url, *args, **kwargs)

    # Never restored: the sender's daemon thread can still post while the
    # interpreter shuts down after the session ends.
    requests.post = guarded
    yield


@pytest.fixture(scope="session")
def event_loop():
    """Create an event loop for the entire test session.

    This prevents 'Event loop is closed' errors by keeping a single
    event loop alive for all async tests in the session.
    """
    policy = asyncio.get_event_loop_policy()
    loop = policy.new_event_loop()
    yield loop
    # Properly shut down async generators and pending tasks
    try:
        loop.run_until_complete(loop.shutdown_asyncgens())
        loop.run_until_complete(loop.shutdown_default_executor())
    except Exception:
        pass
    loop.close()


def pytest_sessionfinish(session, exitstatus):
    """Clean up asyncio after all tests complete.

    This suppresses 'Event loop is closed' errors that occur during
    garbage collection of subprocess transports in Python 3.9+.
    """
    import gc
    import warnings

    # Temporarily suppress ResourceWarnings during cleanup
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", category=ResourceWarning)
        # Force garbage collection while we still have control
        gc.collect()

    # Set event loop to None to prevent closed loop access during final GC
    asyncio.set_event_loop(None)


def pytest_configure(config):
    """Register custom markers"""
    config.addinivalue_line(
        "markers", "unit: Unit tests that don't require external dependencies"
    )
    config.addinivalue_line(
        "markers", "integration: Integration tests that require running services"
    )
    config.addinivalue_line("markers", "slow: Tests that take a long time to run")
    config.addinivalue_line(
        "markers", "requires_borg: Tests that require borg binary to be installed"
    )
    config.addinivalue_line(
        "markers", "requires_ui: Tests that require Borg UI to be running"
    )

    _create_process_wide_schema()


def _create_process_wide_schema():
    """Give the process-wide engine its tables.

    Most tests get a per-test database through the ``test_db`` fixture, but
    application code that opens its own session (anything calling
    ``SessionLocal`` directly, because it is handed a path or an id rather than
    a session) goes to the engine built from DATABASE_URL at import time. That
    database had no tables at all, so those lookups raised OperationalError,
    and code under test saw a database failure that cannot happen in
    production, where the schema is always present.

    The tables are left empty: a lookup finds nothing, which is a real answer,
    rather than blowing up.
    """
    from app.database.database import Base, engine
    import app.database.models  # noqa: F401 - registers the tables on Base

    Base.metadata.create_all(bind=engine)


@pytest.fixture(scope="session")
def test_base_url():
    """Get the base URL for testing from environment or use default"""
    return os.environ.get("TEST_BASE_URL", "http://localhost:8082")


@pytest.fixture(scope="session")
def test_directory():
    """Get the test directory path"""
    return os.environ.get("TEST_DIRECTORY", "/tmp/borg-ui-tests")


@pytest.fixture(scope="session")
def admin_credentials():
    """Default admin credentials for testing"""
    return {
        "username": os.environ.get("TEST_ADMIN_USER", "admin"),
        "password": os.environ.get("TEST_ADMIN_PASSWORD", "admin123"),
    }


@pytest.fixture
def borg_available():
    """Check if borg is available on the system"""
    import shutil

    return shutil.which("borg") is not None


@pytest.fixture
def skip_if_no_borg(borg_available):
    """Skip test if borg is not available"""
    if not borg_available:
        pytest.skip("Borg binary not found. Install borgbackup to run this test.")


@pytest.fixture
def temp_test_dir(tmp_path):
    """Create a temporary test directory"""
    test_dir = tmp_path / "borg-test"
    test_dir.mkdir()
    return str(test_dir)
