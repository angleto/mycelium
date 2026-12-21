"""0081's two deferred functions give the caller back its settings.

Since b2c57122 (task cea8c325) the functions no longer carry
``SET app.current_project = '' SET app.current_org = ''`` in their
definition, which only a superuser may write. They read the caller's
``app.current_org`` and ``app.current_project`` on entry, pin them with
``set_config(..., true)`` for their own reads, and put them back before
returning. With the definition-level ``SET`` PostgreSQL restored them by
itself; now the body does, and nothing else checks that it does.

Each test arms both settings to values the function would not choose (an org
id that is not the row's, a project id), fires the deferred trigger with
``SET CONSTRAINTS ALL IMMEDIATE`` and reads the settings back in the same
transaction. It runs as the owner, whose policy admits every row, so the
armed values decide nothing about what the statements see.

Observed failing on 2026-12-15 against a body without the two restoring
``set_config`` calls, one test per function: the caller's project read back
as ``''`` and its org as the row's.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator

import pytest
import sqlalchemy as sa
from _fake_embedder import FakeEmbedder
from test_verify_ba568e20_attacks import (  # type: ignore[import-not-found]
    _org,
    _project,
    _write,
)

from mycelium_core.config import get_settings
from mycelium_core.embedder import set_embedder_override


@pytest.fixture
def _embedder() -> Iterator[None]:
    set_embedder_override(FakeEmbedder)
    try:
        yield
    finally:
        set_embedder_override(None)


def _fire_and_read(org: uuid.UUID, statement: str, **params: object) -> None:
    """Arm the caller's settings, run ``statement``, fire the deferred
    triggers now, and assert the caller reads back the settings it armed."""
    caller_org, caller_project = str(uuid.uuid4()), str(uuid.uuid4())
    engine = sa.create_engine(get_settings().database_url_sync)
    try:
        with engine.begin() as conn:
            conn.execute(
                sa.text(
                    "SELECT set_config('app.current_org', :o, true),"
                    " set_config('app.current_project', :p, true)"
                ),
                {"o": caller_org, "p": caller_project},
            )
            conn.execute(sa.text(statement), {"org": org, **params})
            conn.execute(sa.text("SET CONSTRAINTS ALL IMMEDIATE"))
            got = conn.execute(
                sa.text(
                    "SELECT current_setting('app.current_org', true),"
                    " current_setting('app.current_project', true)"
                )
            ).one()
            conn.rollback()
    finally:
        engine.dispose()
    assert (got[0], got[1]) == (caller_org, caller_project)


async def test_the_tag_check_gives_the_caller_its_settings_back(_embedder: None) -> None:
    org, user = await _org()
    project = await _project(org, user, "p")
    blob = await _write(org, user, "a blob with no project", project=None, tags=[])
    _fire_and_read(
        org,
        "INSERT INTO memory_blob_tags (blob_id, org_id, tag_id, tag_kind)"
        " VALUES (:b, :org, :t, 'project')",
        b=blob,
        t=project,
    )


async def test_the_scalar_check_gives_the_caller_its_settings_back(_embedder: None) -> None:
    org, user = await _org()
    project = await _project(org, user, "p")
    blob = await _write(org, user, "a blob tagged with its project", project=None, tags=[project])
    _fire_and_read(
        org,
        "UPDATE memory_blobs SET project_id = :t WHERE id = :b AND org_id = :org",
        b=blob,
        t=project,
    )
