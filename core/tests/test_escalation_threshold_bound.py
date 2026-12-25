"""A workflow's threshold of send-backs is 1 to 100, wherever it is given and
where it is stored (task 30a95707).

Seen on 983e654b: ``set_threshold`` and a raw UPDATE took 101, and the
document exported from that workflow was refused by the import, as an
"invalid workflow: exactly one initial state is required". Each of the three
doors, tried apart on b5b723a3, fails its own case.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy.exc import DBAPIError
from test_escalation import _threshold, _workflow  # type: ignore[import-not-found]
from test_task_close_check import (  # type: ignore[import-not-found]
    PERSON,
    _embedder,  # noqa: F401 - the fixture, used by name
    _Org,
    _org,
)
from test_workflow_io import _normalize  # type: ignore[import-not-found]

from mycelium_core.errors import DomainError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.workflow import WorkflowDefinition
from mycelium_core.services import workflow_io as wf_io

_CFG = Config(str(Path(__file__).resolve().parents[2] / "core" / "alembic.ini"))


async def _set(o: _Org, failures: int) -> None:
    await _threshold(o, failures)


async def _import(o: _Org, failures: int) -> None:
    _normalize(escalate_after_failures=failures)


@pytest.mark.usefixtures("_embedder")
@pytest.mark.parametrize("failures", [0, 101])
@pytest.mark.parametrize("door", [_set, _import])
async def test_a_threshold_past_the_bound_is_refused_with_the_range(
    door: Callable[[_Org, int], Awaitable[None]], failures: int
) -> None:
    with pytest.raises(DomainError) as refused:
        await door(await _org(), failures)
    assert refused.value.code == MessageCode.TASK_ESCALATION_INVALID
    assert refused.value.params == {"reason": "threshold_out_of_range"}


@pytest.mark.usefixtures("_embedder")
@pytest.mark.parametrize("failures", [0, 101])
async def test_the_database_holds_no_threshold_past_the_bound(failures: int) -> None:
    o = await _org()
    with pytest.raises(DBAPIError, match="escalate_after_failures_range"):
        async with o.session(PERSON) as s:
            await s.execute(
                sa.update(WorkflowDefinition)
                .where(WorkflowDefinition.id == await _workflow(o))
                .values(escalate_after_failures=failures)
            )


@pytest.mark.usefixtures("_embedder")
async def test_the_highest_threshold_travels_with_the_workflow() -> None:
    o = await _org()
    await _threshold(o, 100)
    async with o.session(PERSON) as s:
        doc = await wf_io.export_workflow(s, workflow_id=await _workflow(o))
        assert doc.escalate_after_failures == 100
        # Read back as an import reads a file, which is where it was refused.
        made = await wf_io.import_as_new_workflow(
            s,
            org_id=o.org,
            actor_id=o.user,
            doc=wf_io.normalize(
                kind=wf_io.DOC_KIND,
                version=wf_io.DOC_VERSION,
                name="Delivered elsewhere",
                description=doc.description,
                states=doc.states,
                transitions=doc.transitions,
                escalate_after_failures=doc.escalate_after_failures,
            ),
        )
        again = await wf_io.export_workflow(s, workflow_id=made.id)
    assert again.escalate_after_failures == 100


def _revision() -> tuple[str, str]:
    """The revision that sets the bound, and the one under it."""
    for script in ScriptDirectory.from_config(_CFG).walk_revisions():
        if script.doc.startswith("The send-backs that bring a task back"):
            assert isinstance(script.down_revision, str)
            return script.revision, script.down_revision
    raise AssertionError("no such migration")


def test_the_migration_lowers_what_is_above_the_bound(own_migrated_database: str) -> None:
    revision, below = _revision()
    engine = sa.create_engine(own_migrated_database, future=True)
    org = uuid.uuid4()

    def thresholds() -> dict[str, tuple[int, int]]:
        with engine.begin() as conn:
            return {
                name: (failures, version)
                for name, failures, version in conn.execute(
                    sa.text(
                        "SELECT name, escalate_after_failures, version FROM workflow_defs"
                        " WHERE org_id = :o"
                    ),
                    {"o": org},
                )
            }

    try:
        command.downgrade(_CFG, below)
        with engine.begin() as conn:
            conn.execute(
                sa.text("INSERT INTO organizations (id, name) VALUES (:o, 'bound')"), {"o": org}
            )
            for name, failures in (("low", 1), ("top", 100), ("past", 101), ("far", 5000)):
                conn.execute(
                    sa.text(
                        "INSERT INTO workflow_defs (id, org_id, name, escalate_after_failures,"
                        " version) VALUES (:i, :o, :n, :f, 1)"
                    ),
                    {"i": uuid.uuid4(), "o": org, "n": name, "f": failures},
                )
        command.upgrade(_CFG, revision)
        # A row it changed is a new version, so a page opened before it does
        # not write the old number back unseen.
        assert thresholds() == {"low": (1, 1), "top": (100, 1), "past": (100, 2), "far": (100, 2)}
    finally:
        engine.dispose()
