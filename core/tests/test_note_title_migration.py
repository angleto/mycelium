"""Stepping the title index back takes the titles' own blobs and nothing else
(task c0fe1545, docs/adr/0133)."""

from __future__ import annotations

import uuid
from pathlib import Path

import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory

_CFG = Config(str(Path(__file__).resolve().parents[2] / "core" / "alembic.ini"))


def _below() -> str:
    """The revision under the one that makes the pointer table."""
    for script in ScriptDirectory.from_config(_CFG).walk_revisions():
        if script.doc.startswith("A note is found by its title"):
            assert isinstance(script.down_revision, str)
            return script.down_revision
    raise AssertionError("no such migration")


def test_the_downgrade_keeps_a_memory_that_cites_more_than_a_title(
    own_migrated_database: str,
) -> None:
    engine = sa.create_engine(own_migrated_database, future=True)
    org, note = uuid.uuid4(), str(uuid.uuid4())
    sources = {
        "a title": ["note_title"],
        "a memory of a title": ["note_title", "note"],
        "a text": ["note_part"],
    }
    blobs = {text: uuid.uuid4() for text in sources}
    try:
        with engine.begin() as conn:
            conn.execute(sa.text("SELECT set_config('app.current_org', :o, true)"), {"o": str(org)})
            conn.execute(
                sa.text("INSERT INTO organizations (id, name) VALUES (:o, 'titles')"), {"o": org}
            )
            for text, kinds in sources.items():
                conn.execute(
                    sa.text(
                        "INSERT INTO memory_blobs (id, org_id, namespace, tier, text)"
                        " VALUES (:b, :o, 'note', 'hot', :t)"
                    ),
                    {"b": blobs[text], "o": org, "t": text},
                )
                for kind in kinds:
                    conn.execute(
                        sa.text(
                            "INSERT INTO blob_sources"
                            " (blob_id, org_id, source_kind, source_id, chunk_index)"
                            " VALUES (:b, :o, :k, :n, 0)"
                        ),
                        {"b": blobs[text], "o": org, "k": kind, "n": note},
                    )
        command.downgrade(_CFG, _below())
        with engine.begin() as conn:
            conn.execute(sa.text("SELECT set_config('app.current_org', :o, true)"), {"o": str(org)})
            left = conn.execute(
                sa.text(
                    "SELECT b.text, s.source_kind FROM memory_blobs b"
                    " LEFT JOIN blob_sources s ON s.blob_id = b.id WHERE b.org_id = :o"
                ),
                {"o": org},
            ).all()
        assert {tuple(row) for row in left} == {
            ("a memory of a title", "note"),
            ("a text", "note_part"),
        }
    finally:
        engine.dispose()
