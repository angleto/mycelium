"""Test-only defaults and async-engine isolation.

CI/explicit env always wins (setdefault). The app keeps a process-wide
async engine; pytest-asyncio uses one event loop per test, so we
dispose and reset the engine after each test (engine-per-loop in
tests). Production pooling is unchanged.
"""

from __future__ import annotations

import os

os.environ.setdefault("MYCELIUM_JWT_SECRET", "test-only-secret-min-32-bytes-aaaaaaaaaa")
# Valid Fernet key (urlsafe-b64 of 32 zero bytes); test-only.
os.environ.setdefault("MYCELIUM_SECRET_KEY", "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=")
# Dedicated pepper for the issuer-API-key keyed hash (>=32 chars); test-only.
os.environ.setdefault("MYCELIUM_ISSUER_KEY_PEPPER", "test-only-issuer-key-pepper-aaaaaaaaaaaa")
# The suite has no proxy chain to anchor and drives the issuer through
# X-Forwarded-Host, so it runs the open OAuth strategies through their explicit
# opt-out rather than with MYCELIUM_PUBLIC_BASE_URL / trusted proxies (which
# would change what other suites assert). Tests of the gate itself set these
# variables explicitly (api/tests/test_oauth_open_endpoints_gate.py).
os.environ.setdefault("MYCELIUM_OAUTH_UNATTRIBUTED_ORIGINS_OK", "true")

import logging
import pathlib
from collections.abc import AsyncIterator, Generator, Iterator
from typing import Any

import pytest

import mycelium_core.db as _db
from mycelium_cli.cmds._common import set_step_key
from mycelium_cli.ui import set_json_mode
from mycelium_core.attachment_store import set_attachment_store_override
from mycelium_core.services.mailer import LogMailer, set_mailer

_HARDEN_ACLS_SQL = pathlib.Path(__file__).parent / "deploy" / "local" / "harden_function_acls.sql"
_MARK_TEST_DB_SQL = pathlib.Path(__file__).parent / "deploy" / "local" / "mark_test_database.sql"


# One database per pytest-xdist worker.
#
# The suite assumes one process per database, and several tests rest on it:
# a fixture purges every S3-form attachment after each test, the admin user
# list is asserted over every user, the migration tests step the schema down
# and back up and lift row level security from every table, and the
# function ACL script is applied by each process at start. With several
# workers on one database each of those broke another worker's tests
# (measured on 2026-11-26: 2298 errors and failures at -n 8, all from these
# four). Rather than teach each one about its neighbours, every worker gets
# the situation they were written for: a database of its own. A serial run
# (no xdist) is unchanged and uses the database it was given.
#
# The xdist controller, which configures before any worker starts, migrates
# one template database from nothing to head and prepares it like the
# shared one (the test-database marker; the function ACLs are applied by the
# session fixture below, in every process, as before). Each worker clones
# it with CREATE DATABASE ... TEMPLATE, which copies files and runs no
# migration: eight workers migrating at once exhausted the server's lock
# table ("out of shared memory"), and a copy is also much faster. The
# controller drops the template at the end, each worker its own copy.
#
# The database the suite was pointed at must already be a test database:
# the guard runs on it before anything is created next to it, so the suite
# never creates databases on a server nobody declared disposable.
def _sibling_url(url: str, suffix: str) -> str:
    from sqlalchemy.engine import make_url

    u = make_url(url)
    return u.set(database=f"{u.database}_{suffix}"[:63]).render_as_string(hide_password=False)


def _on_server(sync_url: str, *statements: str) -> None:
    import sqlalchemy as sa

    # CREATE / DROP DATABASE cannot run inside a transaction nor inside the
    # database they name; the maintenance database serves for both.
    admin = sa.create_engine(
        sa.engine.make_url(sync_url).set(database="postgres"), isolation_level="AUTOCOMMIT"
    )
    try:
        with admin.connect() as conn:
            for statement in statements:
                conn.exec_driver_sql(statement)
    finally:
        admin.dispose()


def _db_name(url: str) -> str:
    from sqlalchemy.engine import make_url

    name = make_url(url).database
    if not name:
        raise pytest.UsageError(f"the test database URL names no database: {url!r}")
    return name


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        "uncursored_cut: the test cuts a text with no cursor on purpose and reads the "
        "warning itself (the uncursored_cuts fixture), so the gate does not fail it",
    )
    config.addinivalue_line(
        "markers",
        "over_budget: the test makes an MCP answer longer than the read budget on purpose "
        "and reads the warning itself (the over_budget_answers fixture), so the gate does "
        "not fail it",
    )
    sync_url = os.environ.get("MYCELIUM_DATABASE_URL_SYNC")
    async_url = os.environ.get("MYCELIUM_DATABASE_URL")
    if not sync_url or not async_url:
        return
    worker = getattr(config, "workerinput", {}).get("workerid")
    template = _db_name(_sibling_url(sync_url, "template"))
    if worker is None:
        if not getattr(config.option, "numprocesses", None):
            return  # a serial run: the database it was given
        import sqlalchemy as sa
        from _test_db_guard import assert_test_database
        from alembic import command
        from alembic.config import Config

        assert_test_database(sync_url=sync_url, async_url=async_url)
        _on_server(
            sync_url,
            f'DROP DATABASE IF EXISTS "{template}" WITH (FORCE)',
            f'CREATE DATABASE "{template}"',
        )
        config.stash[_OWN_DB] = (sync_url, template)
        template_url = _sibling_url(sync_url, "template")
        os.environ["MYCELIUM_DATABASE_URL_SYNC"] = template_url
        try:
            command.upgrade(
                Config(str(pathlib.Path(__file__).parent / "core" / "alembic.ini")), "head"
            )
        finally:
            os.environ["MYCELIUM_DATABASE_URL_SYNC"] = sync_url
        engine = sa.create_engine(template_url)
        try:
            with engine.begin() as conn:
                conn.exec_driver_sql(_MARK_TEST_DB_SQL.read_text())
        finally:
            engine.dispose()
        return
    own_sync = _sibling_url(sync_url, worker)
    own = _db_name(own_sync)
    _on_server(
        sync_url,
        f'DROP DATABASE IF EXISTS "{own}" WITH (FORCE)',
        f'CREATE DATABASE "{own}" TEMPLATE "{template}"',
    )
    config.stash[_OWN_DB] = (sync_url, own)
    os.environ["MYCELIUM_DATABASE_URL_SYNC"] = own_sync
    os.environ["MYCELIUM_DATABASE_URL"] = _sibling_url(async_url, worker)
    from mycelium_core.config import get_settings

    get_settings.cache_clear()


def pytest_unconfigure(config: pytest.Config) -> None:
    held = config.stash.get(_OWN_DB, None)
    if held is not None:
        shared_sync, name = held
        _on_server(shared_sync, f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


# The database this process created, and the URL of the server to drop it on.
_OWN_DB = pytest.StashKey[tuple[str, str]]()


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Mark the adversarial cases whose input is now refused as expected to
    fail, strictly, by refusal (``pytest_runtest_call`` below); the list and
    the measurement behind each entry are in ``_adversarial_exceptions.py``.
    An entry naming no test of a suite collected whole is stale, and fails
    the collection. This runs before ``-k`` and ``-m`` deselect anything."""
    from _adversarial_exceptions import EXCEPTIONS, ExpectedRefusal

    collected = set()
    for item in items:
        collected.add(item.nodeid.split("::", 1)[0])
        entry = EXCEPTIONS.get(item.nodeid)
        if entry is not None:
            item.stash[_EXCEPTED] = entry.raises
            mark = pytest.mark.xfail(strict=True, raises=ExpectedRefusal, reason=entry.why)
            item.add_marker(mark)
    ids = {item.nodeid for item in items}
    stale = [n for n in EXCEPTIONS if n.split("::", 1)[0] in collected and n not in ids]
    if stale and not any("::" in arg for arg in config.args):
        raise pytest.UsageError(f"adversarial exceptions naming no test: {stale}")


# The exception an excepted adversarial case fails with once its input is
# refused, by name (``Refused.raises``).
_EXCEPTED = pytest.StashKey[str]()


@pytest.hookimpl(wrapper=True)
def pytest_runtest_call(item: pytest.Item) -> Generator[None, object, object]:
    """Run an excepted case recording every refusal of an image, and turn
    the exception it fails with into ``ExpectedRefusal`` only when it is the
    one its entry names and an image was refused meanwhile. The name alone
    would not tell a refusal from a leak: an upload refused answers 400 and
    fails ``assert resp.status_code == 200``, an upload stored with its
    metadata fails a leak assertion, and both are an ``AssertionError``.

    Every refusal is an ``ImageRefused`` built by ``storable``, in the test's
    thread or in the walk's pool, so the record is its constructor, replaced
    for the duration of the case and restored after it."""
    expected = item.stash.get(_EXCEPTED, None)
    if expected is None:
        return (yield)
    from _adversarial_exceptions import ExpectedRefusal

    from mycelium_core.errors import DomainError
    from mycelium_core.storable import ImageRefused

    raised: dict[str, type[BaseException]] = {
        "ImageRefused": ImageRefused,
        "AssertionError": AssertionError,
        "DomainError": DomainError,
    }
    refusals: list[ImageRefused] = []
    build = ImageRefused.__init__

    def recorded(self: ImageRefused, *args: Any, **kwargs: Any) -> None:
        build(self, *args, **kwargs)
        refusals.append(self)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(ImageRefused, "__init__", recorded)
        try:
            return (yield)
        except raised[expected] as exc:
            if not refusals:
                raise
            reasons = sorted({r.reason.value for r in refusals})
            raise ExpectedRefusal(f"refused ({', '.join(reasons)}): {exc!r}") from exc


@pytest.fixture
def own_migrated_database() -> Iterator[str]:
    """A database of the test's own, migrated from nothing to head, for the
    tests that step the schema down and back up through env.py.

    A downgrade may refuse on data by design: 0045 does not delete audit rows
    an inbound connector wrote, so narrowing the actor kinds fails once one
    has. On the shared database what is in it depends on which tests ran
    before, so the migration tests passed alone and failed after the ingest
    tests (2026-12-03, serial run, 3 failed). Stepping down a database whose
    contents the test decides makes the outcome a property of the migrations,
    not of the run order. Costs one migration from nothing (about 4 s).

    Yields the sync URL. MYCELIUM_DATABASE_URL_SYNC and MYCELIUM_DATABASE_URL
    both point at it for the test: env.py and the tests' own connections read
    the first, the application's engine the second, and a test that writes
    rows through the services before stepping the schema down needs both on
    the same database (the rollback test of the agent timers did, and failed
    once a later migration refused to step down over rows other tests had
    left on the shared database). It is dropped afterwards. The redirect has a
    MonkeyPatch of its own: a test that calls ``monkeypatch.undo()`` on its
    own patches must not send its later connections back to the shared
    database."""
    import uuid

    import sqlalchemy as sa
    from alembic import command
    from alembic.config import Config

    from mycelium_core.config import get_settings

    shared = os.environ.get("MYCELIUM_DATABASE_URL_SYNC")
    if not shared:
        pytest.skip("MYCELIUM_DATABASE_URL_SYNC not set")
    from _test_db_guard import assert_test_database

    # Never create databases next to one nobody declared disposable.
    assert_test_database(sync_url=shared, async_url=os.environ.get("MYCELIUM_DATABASE_URL", shared))
    url = _sibling_url(shared, f"mig_{uuid.uuid4().hex[:8]}")
    name = _db_name(url)
    _on_server(shared, f'CREATE DATABASE "{name}"')
    from sqlalchemy.engine import make_url

    from mycelium_core import db as _app_db

    if _app_db._engine is not None:
        # An engine already bound would keep writing to the shared database.
        raise pytest.UsageError("own_migrated_database needs no app engine open yet")
    shared_async = os.environ.get("MYCELIUM_DATABASE_URL", shared)
    async_url = make_url(shared_async).set(database=name).render_as_string(hide_password=False)
    redirect = pytest.MonkeyPatch()
    try:
        redirect.setenv("MYCELIUM_DATABASE_URL_SYNC", url)
        redirect.setenv("MYCELIUM_DATABASE_URL", async_url)
        get_settings.cache_clear()
        command.upgrade(Config(str(pathlib.Path(__file__).parent / "core" / "alembic.ini")), "head")
        engine = sa.create_engine(url)
        try:
            with engine.begin() as conn:
                conn.exec_driver_sql(_MARK_TEST_DB_SQL.read_text())
        finally:
            engine.dispose()
        yield url
    finally:
        redirect.undo()
        get_settings.cache_clear()
        _on_server(shared, f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


@pytest.fixture(scope="session", autouse=True)
def _refuse_a_database_that_is_not_for_tests() -> None:
    """Stop before the first write if the target has not been declared
    disposable. See ``_test_db_guard`` for why the check is a marker table
    and not a name or an environment variable.

    Everything below that touches the database takes this fixture as an
    argument. Declaration order between two autouse fixtures of the same
    scope is not a contract worth resting a destructive operation on; a
    parameter is an edge in the dependency graph, and pytest honours it."""
    from _test_db_guard import assert_test_database

    from mycelium_core.config import get_settings

    settings = get_settings()
    assert_test_database(sync_url=settings.database_url_sync, async_url=settings.database_url)


@pytest.fixture(scope="session", autouse=True)
def _reproduce_prod_function_acls(_refuse_a_database_that_is_not_for_tests: None) -> None:
    """Make the test DB execute-posture match production (ADR-0015).

    Production grants the runtime role ``mycelium_app`` only what is
    explicitly granted: the default PUBLIC execute on functions is revoked
    out-of-band. A dev/CI DB built straight from the migrations keeps that
    default PUBLIC execute, which silently masks a missing
    ``GRANT EXECUTE ... TO mycelium_app`` -- a function the app calls
    directly then works in tests and 500s in prod (the
    /advisory/what-now -> ``tasks_event_end`` incident, migration 0059).

    Apply the shared ``harden_function_acls.sql`` once per session, as the
    OWNER (BYPASSRLS) role -- the same ``database_url_sync`` Alembic uses --
    via a plain sync libpq connection (mirrors ``_purge_s3_only_attachments``
    and sidesteps the async engine-per-loop teardown). Idempotent. The
    posture is asserted by ``test_function_acl_posture`` so a silent skip
    here cannot reopen the gap unnoticed. If no DB is reachable (e.g. an
    offline CLI-only run) this skips: DB-backed tests would fail on their
    own connection anyway."""
    from sqlalchemy import create_engine
    from sqlalchemy.exc import OperationalError

    from mycelium_core.config import get_settings

    engine = create_engine(get_settings().database_url_sync)
    try:
        with engine.begin() as conn:
            conn.exec_driver_sql(_HARDEN_ACLS_SQL.read_text())
    except OperationalError:
        return
    finally:
        engine.dispose()


@pytest.fixture(autouse=True)
async def _dispose_engine() -> AsyncIterator[None]:
    yield
    engine = _db._engine
    if engine is not None:
        await engine.dispose()
        _db._engine = None
        _db._sessionmaker = None


@pytest.fixture(autouse=True)
def _reset_attachment_store_override() -> Iterator[None]:
    """Safety net: the attachment-store override is a process-global
    (like the engine above). A test that selects the s3/Fake backend
    must never leak it into the next test -- a leaked Fake backend makes
    later (default-pg) tests write S3-only rows (data NULL), which by
    design blocks the migration downgrade. Reset unconditionally after
    every test, independent of any per-fixture finally ordering."""
    yield
    set_attachment_store_override(None)


@pytest.fixture(autouse=True)
def _reset_mailer() -> Iterator[None]:
    """Safety net: the system mailer is a process-global (like the
    engine and the attachment-store override). Auth/W1b tests inject a
    capturing fake via ``set_mailer``; if an early assertion failure
    skipped their ``finally``, the fake would leak into later tests
    (a later auth flow would silently append to the wrong list / a
    stale fake). Reset to the default ``LogMailer`` unconditionally
    after every test, independent of per-test finally ordering. The
    real app/worker wire SMTP outside pytest (lifespan / worker main),
    so this never affects production."""
    yield
    set_mailer(LogMailer())


@pytest.fixture(autouse=True)
def _reset_cli_root_options() -> Iterator[None]:
    """Safety net: the CLI's output mode and step key are process-globals,
    set by the root command's callback and never unset, since a real process
    runs one command. A test that invokes the root app with ``--json`` leaves it on,
    and a later test that invokes a sub-app directly, which skips that
    callback, is then answered in JSON. Measured on 2026-12-20 at 579f1a66:
    test_memory_recall_projection.py run before
    test_startup_context_surfaces.py and test_task_context_surfaces.py failed
    four of their tests, which pass alone. The step key has the same life
    and would make a later write answer an earlier one; no test was seen
    failing for it. Here and not in cli/tests, because
    the api and core suites drive the CLI too."""
    yield
    set_json_mode(False)
    set_step_key(None)


@pytest.fixture(autouse=True)
def _purge_s3_only_attachments() -> Iterator[None]:
    """DB-row safety net (the row analog of the override net above).

    The suite commits to a shared DB. An attachment row left in S3
    form (``data`` NULL, bytes off-DB) is illegal under the baseline
    schema's ``data NOT NULL`` invariant (pre-squash this was migration
    0049, now folded into 0001_baseline). S3-path tests clean inline,
    but that is skipped on an early assertion failure or for
    partially-created rows.

    Unconditionally purge S3-only rows after every test. RLS hides
    org-scoped rows from a no-tenant session (``admin_session`` is
    fail-closed by design), so this connects with the **owner**
    (BYPASSRLS) role -- the same ``database_url_sync`` Alembic and the
    migrator use -- via a plain sync libpq connection, which also
    sidesteps the async engine-per-loop teardown ordering. Real data
    is never NULL-``data`` unless deliberately migrated to S3; this
    only ever runs against the test DB."""
    yield
    import psycopg

    from mycelium_core.config import get_settings

    dsn = get_settings().database_url_sync.replace("+psycopg", "").replace("+asyncpg", "")
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("DELETE FROM attachments WHERE data IS NULL")


@pytest.fixture(autouse=True)
def _empty_auth_throttle() -> Iterator[None]:
    """Each test starts with no origin or recipient charged (task 00e6eb46).

    The open /auth routes are charged per network origin, and every request
    of the in-process transport comes from the same origin, so without this
    the production budgets would be spent across tests rather than within
    one. The budgets themselves stay at their production values: a test that
    needs more requests than a person would make in an hour is measuring
    something else. Emptied before the test, unconditionally, so a test that
    failed half-way cannot leave a spent budget to the next one."""
    import psycopg

    from mycelium_core.config import get_settings

    dsn = get_settings().database_url_sync.replace("+psycopg", "").replace("+asyncpg", "")
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("DELETE FROM auth_throttle")
    yield


class _Uncursored(logging.Handler):
    """The warnings of the MCP read budget: a text cut with no cursor, as
    ``(tool, where)`` pairs in ``cuts``, and a whole answer past the budget
    and its envelope, as ``(tool, bytes)`` pairs in ``over``."""

    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.cuts: list[tuple[str | None, str]] = []
        self.over: list[tuple[str | None, int]] = []
        self.composed: list[tuple[str | None, tuple[int, int]]] = []

    def emit(self, record: logging.LogRecord) -> None:
        tool = getattr(record, "read_budget_tool", None)
        self.cuts += [(tool, w) for w in getattr(record, "read_budget_uncursored", ())]
        size = getattr(record, "read_budget_over", None)
        if size is not None:
            self.over.append((tool, size))
        past = getattr(record, "read_budget_composed_over", None)
        if past is not None:
            self.composed.append((tool, past))


@pytest.fixture
def uncursored_cuts() -> Iterator[list[tuple[str | None, str]]]:
    """What the read budget cut with no cursor during the test, for a test
    marked ``uncursored_cut`` that cuts one on purpose."""
    handler = _Uncursored()
    logger = logging.getLogger("mycelium.mcp.read_budget")
    logger.addHandler(handler)
    try:
        yield handler.cuts
    finally:
        logger.removeHandler(handler)


@pytest.fixture
def over_budget_answers() -> Iterator[list[tuple[str | None, int]]]:
    """The MCP answers longer than the read budget and its envelope during
    the test, as ``(tool, bytes)``, for a test marked ``over_budget``."""
    handler = _Uncursored()
    logger = logging.getLogger("mycelium.mcp.read_budget")
    logger.addHandler(handler)
    try:
        yield handler.over
    finally:
        logger.removeHandler(handler)


@pytest.fixture(autouse=True)
def _no_text_cut_without_a_cursor(request: pytest.FixtureRequest) -> Iterator[None]:
    """Fails a test in which any MCP tool's answer cut a text it gave no
    cursor for (``mycelium_mcp.read_budget.render`` logs each such cut,
    naming the tool and where the text stood): what was cut is lost for that
    read, which no real text may be. So every test that sends a long text
    through a tool is also a check that the tool addresses that text for
    ``read_text``, hand-written tools included, whatever the field is called.
    A test that cuts one on purpose says so with the ``uncursored_cut``
    marker and reads the cuts from the ``uncursored_cuts`` fixture.

    It fails too a test in which an MCP answer, once spent, was still longer
    than the read budget and its envelope (``render`` logs those as well):
    no text cut could have made it so, so it carries a list bounded by a
    count of rows, or by nothing, and every test that feeds a tool enough
    rows checks that the tool pages by bytes. A test that does it on purpose
    says so with the ``over_budget`` marker and reads the answers from the
    ``over_budget_answers`` fixture.

    And it fails, with no marker to say otherwise, a test in which a part an
    answer composed within a budget of its own was longer on the wire than
    the size it declares (``read_budget.Composed``): its composer spent past
    its budget, and nothing downstream cuts a composed part."""
    handler = _Uncursored()
    logger = logging.getLogger("mycelium.mcp.read_budget")
    logger.addHandler(handler)
    try:
        yield
    finally:
        logger.removeHandler(handler)
    if handler.cuts and request.node.get_closest_marker("uncursored_cut") is None:
        pytest.fail(
            "an MCP answer cut a text it gives no cursor for, so the rest is lost for that "
            f"read: {handler.cuts}. Address the text for read_text (a read_budget.Long with a "
            "kind and a ref, or a Mark on a bound tool) or shorten what the answer carries."
        )
    if handler.over and request.node.get_closest_marker("over_budget") is None:
        pytest.fail(
            "an MCP answer, once its texts were spent, was still longer than the read budget "
            f"and its envelope: {handler.over}. Page the list it carries by the bytes of its "
            "rows (mycelium_core.text_window.page) rather than by a count."
        )
    if handler.composed:
        pytest.fail(
            "an MCP answer carried a composed part longer than the size it declares, as "
            f"(tool, (bytes, declared)): {handler.composed}. Its composer must charge everything "
            "it writes against its budget."
        )
