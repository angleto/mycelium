"""Every function a migration creates can be created by the production owner.

In production the migrations run as the database owner, which is neither a
superuser nor granted anything on parameters. In dev and CI they run as a
superuser, so a definition that only a superuser may write passes every test
and stops the release in production. 0081 did exactly that on the 2.6.5
release: its two deferred functions carried ``SET app.current_project = ''``,
and PostgreSQL lets only a superuser attach a setting that no extension
defines to a function ("permission denied to set parameter").

This replays every ``CREATE FUNCTION`` written in a migration module as a
NOSUPERUSER role, in a schema of its own, inside a transaction that is rolled
back. A definition that fails for another reason (a template with a
placeholder, a function that already exists) says nothing about privileges
and is not counted; a privilege refusal (SQLSTATE 42501) fails the test,
except "must be owner of", which here means the function belongs to the
superuser who migrated the test database.
"""

from __future__ import annotations

import ast
import os
import re
from collections.abc import Iterator
from pathlib import Path

import pytest
import sqlalchemy as sa
import sqlalchemy.exc

_VERSIONS = Path(__file__).resolve().parents[1] / "migrations" / "versions"
_ROLE = "fn_probe_owner"
_PASSWORD = "fn-probe-not-a-secret"  # a throwaway role on the disposable test database
_CREATE = re.compile(r"^\s*CREATE\s+(OR\s+REPLACE\s+)?FUNCTION\b", re.IGNORECASE)


def _definitions() -> list[tuple[str, str]]:
    """(module:constant-or-line, sql) for every string literal that defines a function."""
    found: list[tuple[str, str]] = []
    for path in sorted(_VERSIONS.glob("*.py")):
        tree = ast.parse(path.read_text(), filename=str(path))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and _CREATE.match(node.value)
            ):
                found.append((f"{path.stem}:{node.lineno}", node.value))
    return found


def _url() -> sa.URL:
    raw = os.environ.get("MYCELIUM_DATABASE_URL_SYNC")
    if not raw:
        pytest.skip("MYCELIUM_DATABASE_URL_SYNC non impostata")
    return sa.engine.make_url(raw)


def _admin(statements: list[str]) -> None:
    engine = sa.create_engine(_url(), future=True)
    try:
        with engine.begin() as conn:
            for statement in statements:
                conn.execute(sa.text(statement))
    finally:
        engine.dispose()


@pytest.fixture
def owner() -> Iterator[sa.Engine]:
    """A NOSUPERUSER, NOBYPASSRLS role with a schema of its own, as in production."""
    # DROP OWNED takes the schema and the grant on public with it; a role
    # still named in an ACL cannot be dropped.
    drop = [
        "DO $$ BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'fn_probe_owner') "
        "THEN EXECUTE 'DROP OWNED BY fn_probe_owner'; END IF; END $$",
        f"DROP ROLE IF EXISTS {_ROLE}",
    ]
    _admin(drop)
    _admin(
        [
            # A utility statement takes no bind parameters; both are constants.
            f"CREATE ROLE {_ROLE} LOGIN NOSUPERUSER NOBYPASSRLS PASSWORD '{_PASSWORD}'",
            f"CREATE SCHEMA fn_probe AUTHORIZATION {_ROLE}",
            # The production owner creates in public; a definition that names
            # public.f explicitly needs it.
            f"GRANT USAGE, CREATE ON SCHEMA public TO {_ROLE}",
        ]
    )
    engine = sa.create_engine(_url().set(username=_ROLE, password=_PASSWORD), future=True)
    try:
        yield engine
    finally:
        engine.dispose()
        _admin(drop)


def test_the_definitions_are_found() -> None:
    """The scan reads the migrations it is meant to read, 0081's two included."""
    names = {where for where, _ in _definitions()}
    assert len(names) > 20
    assert any(where.startswith("0081_") for where in names)


def test_the_production_owner_can_create_every_migration_function(owner: sa.Engine) -> None:
    refused: list[str] = []
    created = 0
    with owner.connect() as conn:
        tx = conn.begin()
        try:
            conn.execute(sa.text("SET LOCAL search_path = fn_probe, public"))
            for where, sql in _definitions():
                savepoint = conn.begin_nested()
                try:
                    # Created unqualified, so in fn_probe, the first schema on the
                    # path: nothing in public is replaced, and the rollback below
                    # takes all of it away.
                    conn.exec_driver_sql(sql.replace("%", "%%"))
                except sa.exc.DBAPIError as exc:
                    savepoint.rollback()
                    message = str(exc.orig).splitlines()[0]
                    # "must be owner": a CREATE OR REPLACE of a function that
                    # here belongs to the superuser who migrated the test
                    # database, and in production to this owner. Not a
                    # privilege the owner lacks.
                    if getattr(exc.orig, "sqlstate", None) == "42501" and not message.startswith(
                        "must be owner of"
                    ):
                        refused.append(f"{where}: {message}")
                else:
                    savepoint.commit()
                    created += 1
        finally:
            tx.rollback()
    assert refused == [], "a function only a superuser may create:\n" + "\n".join(refused)
    # Most definitions must actually run, or the scan proves nothing.
    assert created > 20, f"only {created} definitions were created as the owner"
