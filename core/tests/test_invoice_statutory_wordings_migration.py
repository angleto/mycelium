"""Migration 0143 adds configurable statutory invoice wordings on issuer_profiles."""

from __future__ import annotations

import pathlib
import uuid

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config

CFG = str(pathlib.Path(__file__).resolve().parents[1] / "alembic.ini")
BEFORE, AFTER = "0142", "0143"


def test_issuer_statutory_wordings_migration_and_constraints(
    own_migrated_database: str,
) -> None:
    cfg = Config(CFG)
    command.downgrade(cfg, BEFORE)
    engine = sa.create_engine(own_migrated_database)
    org_id = uuid.uuid4()
    profile_id = uuid.uuid4()
    try:
        with engine.begin() as conn:
            conn.execute(sa.text("SET LOCAL session_replication_role = replica"))
            conn.execute(
                sa.text(
                    "INSERT INTO issuer_profiles (id, org_id, label, is_default, tax_regime)"
                    " VALUES (:id, :org, 'Main', true, 'RF19')"
                ),
                {"id": profile_id, "org": org_id},
            )
        command.upgrade(cfg, AFTER)
        with engine.connect() as conn:
            row = conn.execute(
                sa.text(
                    "SELECT statutory_causali, stamp_duty_wording FROM issuer_profiles"
                    " WHERE id = :id"
                ),
                {"id": profile_id},
            ).one()
            assert row.statutory_causali is None
            assert row.stamp_duty_wording is None

        with engine.begin() as conn:
            conn.execute(
                sa.text(
                    "UPDATE issuer_profiles"
                    " SET statutory_causali = ARRAY['Dicitura IVA', 'Dicitura ritenuta'],"
                    " stamp_duty_wording = 'Bollo virtuale'"
                    " WHERE id = :id"
                ),
                {"id": profile_id},
            )

        with (
            pytest.raises(
                sa.exc.IntegrityError, match="ck_issuer_profiles_statutory_causali_bounds"
            ),
            engine.begin() as conn,
        ):
            conn.execute(
                sa.text(
                    "UPDATE issuer_profiles SET statutory_causali = ARRAY[]::text[] WHERE id = :id"
                ),
                {"id": profile_id},
            )

        with (
            pytest.raises(
                sa.exc.IntegrityError, match="ck_issuer_profiles_stamp_duty_wording_nonblank"
            ),
            engine.begin() as conn,
        ):
            conn.execute(
                sa.text("UPDATE issuer_profiles SET stamp_duty_wording = '   ' WHERE id = :id"),
                {"id": profile_id},
            )

        command.downgrade(cfg, BEFORE)
        with engine.connect() as conn:
            cols = {
                r[0]
                for r in conn.execute(
                    sa.text(
                        "SELECT column_name FROM information_schema.columns"
                        " WHERE table_name = 'issuer_profiles'"
                    )
                )
            }
            assert "statutory_causali" not in cols
            assert "stamp_duty_wording" not in cols
    finally:
        engine.dispose()
