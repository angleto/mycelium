"""Data round trip through 0111, RLS kept."""

import uuid
from pathlib import Path

import sqlalchemy as sa
from alembic import command
from alembic.config import Config

CFG = Config(str(Path(__file__).resolve().parents[2] / "core" / "alembic.ini"))

_FORCED = (
    "select relrowsecurity and relforcerowsecurity from pg_class where relname='entity_revision'"
)
_ORG = "select set_config('app.current_org', :o, true)"
_TYPES = "select count(*) from pg_type where typname='revision_label_author'"
_POLICIES = "select count(*) from pg_policies where tablename='entity_revision'"
_ROWS = (
    "INSERT INTO entity_revision (id,org_id,entity_kind,entity_id,snapshot,changed_fields,"
    "channel,actor_kind,version_from,version_to,edit_count,sealed_at,summary,summary_author)"
    " SELECT gen_random_uuid(),:o,'note',gen_random_uuid(),'{}','{title}','web','human_direct',"
    "1,1,1,case when i%5=0 then null else now() end,"
    " case when i%3=0 then null when i%3=1 then '' else 'l'||i end,"
    " case when i%3=0 then null else 'person'::revision_label_author end"
    " from generate_series(1,3000) i"
)


def test_the_comments_name_the_migration_that_added_the_author() -> None:
    """Check of task 160c6565 on d897da5f: fails there. The merge renumbered the
    migration to 0111 and left two comments naming 0109, which on 2.6 is the
    migration of problem reports."""
    root = Path(__file__).resolve().parents[2]
    api = (root / "api/src/mycelium_api/schemas.py").read_text()
    helpers = (root / "tests_helpers.py").read_text()
    assert "existed before migration 0109" not in api
    assert "once migration 0109 added a type" not in helpers


def test_round_trip(own_migrated_database: str) -> None:
    e = sa.create_engine(own_migrated_database)
    orgs = [uuid.uuid4(), uuid.uuid4()]
    snap = (
        "SELECT count(*), count(summary),"
        " count(*) filter (where (summary is null) <> (summary_author is null)),"
        " count(*) filter (where summary_author='model') FROM entity_revision"
    )
    base = (
        "SELECT md5(string_agg(id::text||coalesce(summary,'~')||version_to"
        "||coalesce(sealed_at::text,''), ',' order by id)) FROM entity_revision"
    )
    try:
        with e.begin() as c:
            for o in orgs:
                c.execute(sa.text(_ORG), {"o": str(o)})
                c.execute(sa.text("INSERT INTO organizations (id,name) VALUES (:o,'x')"), {"o": o})
                c.execute(sa.text(_ROWS), {"o": o})
            before, h = c.execute(sa.text(snap)).one(), c.execute(sa.text(base)).scalar_one()
        command.downgrade(CFG, "0110")
        with e.begin() as c:
            assert c.execute(sa.text(base)).scalar_one() == h
            assert c.execute(sa.text(_TYPES)).scalar_one() == 0
        command.upgrade(CFG, "head")
        with e.begin() as c:
            after = c.execute(sa.text(snap)).one()
            assert c.execute(sa.text(base)).scalar_one() == h
            assert after[0:2] == before[0:2] and after[2] == 0 and after[3] == after[1]
            assert c.execute(sa.text(_FORCED)).scalar_one()
            assert c.execute(sa.text(_POLICIES)).scalar_one() == 2
            c.execute(sa.text("set local role mycelium_app"))
            assert c.execute(sa.text("select count(*) from entity_revision")).scalar_one() == 0
            c.execute(sa.text(_ORG), {"o": str(orgs[0])})
            assert c.execute(sa.text("select count(*) from entity_revision")).scalar_one() == 3000
    finally:
        e.dispose()
