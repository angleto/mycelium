"""The list of places that could keep a note's text is the schema's, both
ways (``note_erasure_places``, docs/adr/0106 point 12).

Read from the live database, not from the models: a table a migration made
and no model maps is still a place. Every table with a column that can hold
text (text, character, JSON, bytes, a search vector, an embedding, an array
of them), partitions folded into their table, and every ``uuid`` column with
no foreign key, must be declared once; a declared one the schema no longer
has fails too. Then what each entry claims is checked where it can be: a
``CASCADE`` table is reached from ``notes`` by foreign keys that delete on
delete, an ``ERASED`` entry names a test that exists, a ``LIMIT`` entry is
named in the Limits of docs/adr/0106.

Observed failing on 575de057 (branch gdpr-derivatives-r3), with this file
and the declaration as delivered: ``reference_migration_ledger.doc_id`` is
not declared (a uuid with no foreign key), ``reference_migration_ledger`` is
not reached from ``notes`` by a cascade, and the Limits do not name
``link_proposal`` and the other tables declared ``LIMIT`` there.
"""

from __future__ import annotations

import ast
import os
import re
from collections import Counter
from collections.abc import Iterator
from pathlib import Path

import pytest
import sqlalchemy as sa
from sqlalchemy import text

from mycelium_core.services.note_erasure_places import PLACES, UNKEYED, Keeps

ROOT = Path(__file__).resolve().parents[2]
ADR = ROOT / "docs" / "adr" / "0106-erasure-reaches-what-was-written-from-the-note.md"

# Types a column can hold text in, by their element type for an array.
_TEXT_TYPES = (
    "text",
    "varchar",
    "bpchar",
    "json",
    "jsonb",
    "bytea",
    "tsvector",
    "vector",
    "halfvec",
    "citext",
    "xml",
)


@pytest.fixture
def catalogue() -> Iterator[sa.Connection]:
    engine = sa.create_engine(os.environ["MYCELIUM_DATABASE_URL_SYNC"], future=True)
    try:
        with engine.connect() as c:
            yield c
    finally:
        engine.dispose()


def _tables_with_text(c: sa.Connection) -> set[str]:
    return set(
        c.execute(
            text(
                "SELECT DISTINCT cl.relname FROM pg_class cl"
                " JOIN pg_namespace n ON n.oid = cl.relnamespace AND n.nspname = 'public'"
                " JOIN pg_attribute a ON a.attrelid = cl.oid AND a.attnum > 0"
                " AND NOT a.attisdropped"
                " JOIN pg_type t ON t.oid = a.atttypid"
                " LEFT JOIN pg_type e ON e.oid = t.typelem AND t.typcategory = 'A'"
                " WHERE cl.relkind IN ('r', 'p') AND NOT cl.relispartition"
                " AND coalesce(e.typname, t.typname) = ANY(:types)"
            ),
            {"types": list(_TEXT_TYPES)},
        ).scalars()
    )


def _unkeyed_uuids(c: sa.Connection) -> set[str]:
    rows = c.execute(
        text(
            "SELECT cl.relname, a.attname FROM pg_class cl"
            " JOIN pg_namespace n ON n.oid = cl.relnamespace AND n.nspname = 'public'"
            " JOIN pg_attribute a ON a.attrelid = cl.oid AND a.attnum > 0 AND NOT a.attisdropped"
            " WHERE cl.relkind IN ('r', 'p') AND NOT cl.relispartition"
            " AND a.atttypid = 'uuid'::regtype"
            " AND NOT EXISTS (SELECT 1 FROM pg_constraint k WHERE k.contype = 'f'"
            "   AND k.conrelid = cl.oid AND a.attnum = ANY(k.conkey))"
            " AND NOT EXISTS (SELECT 1 FROM pg_constraint k WHERE k.contype = 'p'"
            "   AND k.conrelid = cl.oid AND k.conkey = ARRAY[a.attnum])"
        )
    ).all()
    return {f"{t}.{col}" for t, col in rows}


def _cascaded_from_notes(c: sa.Connection) -> set[str]:
    return set(
        c.execute(
            text(
                "WITH RECURSIVE r(rel) AS ("
                " SELECT 'notes'::regclass::oid"
                " UNION SELECT k.conrelid FROM pg_constraint k JOIN r ON k.confrelid = r.rel"
                " WHERE k.contype = 'f' AND k.confdeltype = 'c')"
                " SELECT rel::regclass::text FROM r"
            )
        ).scalars()
    )


def _limits() -> str:
    body = ADR.read_text()
    return body[body.index("\n## Limits") :]


def _test_exists(proof: str) -> bool:
    path, _, name = proof.partition("::")
    file = ROOT / path
    if not name or not file.is_file():
        return False
    tree = ast.parse(file.read_text())
    return any(
        isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name == name
        for node in tree.body
    )


def _twice(names: list[str]) -> list[str]:
    return sorted(n for n, k in Counter(names).items() if k > 1)


def test_every_table_that_can_hold_text_is_declared_once(catalogue: sa.Connection) -> None:
    declared = [p.name for p in PLACES]
    assert _twice(declared) == [], "declared twice"
    live = _tables_with_text(catalogue)
    assert sorted(live - set(declared)) == [], "in the schema, not declared"
    assert sorted(set(declared) - live) == [], "declared, not in the schema"


def test_every_reference_with_no_foreign_key_is_declared_once(
    catalogue: sa.Connection,
) -> None:
    declared = [p.name for p in UNKEYED]
    assert _twice(declared) == [], "declared twice"
    live = _unkeyed_uuids(catalogue)
    assert sorted(live - set(declared)) == [], "in the schema, not declared"
    assert sorted(set(declared) - live) == [], "declared, not in the schema"
    assert [p.name for p in UNKEYED if p.keeps is Keeps.CASCADE] == [], (
        "a column with no foreign key cannot cascade"
    )


def test_a_cascade_is_the_catalogue_s(catalogue: sa.Connection) -> None:
    reached = _cascaded_from_notes(catalogue)
    claimed = {p.name for p in PLACES if p.keeps is Keeps.CASCADE}
    assert sorted(claimed - reached) == [], "declared CASCADE, not reached from notes"


def test_an_erased_place_names_the_test_that_sees_it_go() -> None:
    erased = [p for p in (*PLACES, *UNKEYED) if p.keeps is Keeps.ERASED]
    assert erased
    assert [p.name for p in erased if not _test_exists(p.proof)] == []


def test_a_limit_is_written_in_the_adr() -> None:
    limits = _limits()
    named = set(re.findall(r"`([a-z_]+)`", limits))
    missing = [
        p.name
        for p in (*PLACES, *UNKEYED)
        if p.keeps is Keeps.LIMIT and p.name.split(".")[0] not in named
    ]
    assert missing == [], "declared LIMIT, not in the Limits of docs/adr/0106"


def test_every_entry_says_why() -> None:
    assert [p.name for p in (*PLACES, *UNKEYED) if not p.why.strip()] == []
