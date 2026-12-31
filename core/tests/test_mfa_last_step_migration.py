"""Migration 0140 up and down over accounts that exist, run by the owner role
production has, which is no superuser (task 130afcb6)."""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config

from mycelium_core.migration_rls import (
    OWNER_POLICY,
    create_owner_session_policy,
    tables_without_owner_policy,
)

CFG = str(Path(__file__).resolve().parents[1] / "alembic.ini")
BEFORE = "0139"
_HAND_OVER = """
DO $$
DECLARE t regclass;
        f regprocedure;
BEGIN
    CREATE ROLE mfa_step_owner LOGIN NOSUPERUSER NOBYPASSRLS PASSWORD 'mfa-step-owner';
    GRANT USAGE, CREATE ON SCHEMA public TO mfa_step_owner;
    FOR t IN SELECT oid FROM pg_class
              WHERE relnamespace = 'public'::regnamespace AND relkind IN ('r', 'p') LOOP
        EXECUTE format('ALTER TABLE %s OWNER TO mfa_step_owner', t);
    END LOOP;
    FOR f IN SELECT p.oid::regprocedure FROM pg_proc p
              WHERE p.pronamespace = 'public'::regnamespace AND p.prokind = 'f' LOOP
        EXECUTE format('ALTER FUNCTION %s OWNER TO mfa_step_owner', f);
    END LOOP;
END
$$
"""


#: A role outlives the database it was made for.
_TAKE_BACK = """
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mfa_step_owner') THEN
        REASSIGN OWNED BY mfa_step_owner TO CURRENT_USER;
        DROP OWNED BY mfa_step_owner;
        DROP ROLE mfa_step_owner;
    END IF;
END
$$
"""


def test_the_step_comes_and_goes_and_the_accounts_stay(
    own_migrated_database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = sa.create_engine(own_migrated_database)
    account = uuid.uuid4()
    held = sa.text("SELECT email, mfa_secret, to_jsonb(u) -> 'mfa_last_step' FROM users u")
    try:
        with engine.begin() as c:
            c.execute(
                sa.text(
                    "INSERT INTO users (id, email, password_hash, mfa_secret, mfa_last_step)"
                    " VALUES (:id, 'a@example.test', 'x', 'S', 7)"
                ),
                {"id": account},
            )
            c.execute(sa.text(_HAND_OVER))
            # Each policy of the owner's own session names the owner.
            for table in tables_without_owner_policy(c):
                c.execute(sa.text(f'DROP POLICY {OWNER_POLICY} ON public."{table}"'))
                create_owner_session_policy(c, table)
        as_owner = sa.make_url(own_migrated_database).set(
            username="mfa_step_owner", password="mfa-step-owner"
        )
        with monkeypatch.context() as owner:
            owner.setenv(
                "MYCELIUM_DATABASE_URL_SYNC", as_owner.render_as_string(hide_password=False)
            )
            command.downgrade(Config(CFG), BEFORE)
            with engine.connect() as c:
                assert [tuple(r) for r in c.execute(held)] == [("a@example.test", "S", None)]
                assert not c.scalar(
                    sa.text(
                        "SELECT count(*) FROM information_schema.columns"
                        " WHERE table_name = 'users' AND column_name = 'mfa_last_step'"
                    )
                )
            command.upgrade(Config(CFG), "0140")
        with engine.begin() as c:
            assert [tuple(r) for r in c.execute(held)] == [("a@example.test", "S", None)]
            c.execute(sa.text("UPDATE users SET mfa_last_step = 8"))
    finally:
        with engine.begin() as c:
            c.execute(sa.text(_TAKE_BACK))
        engine.dispose()
