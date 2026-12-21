"""Independent verification of task 06283377 (docs/adr/0115), round 2, in
core.

Attacks written by a verifier who did not write the feature, on 2.6 at
b44ec976. Each test states what it attacks. A red test is a defect; the
others pin a boundary that held.
"""

from __future__ import annotations

import json
from collections.abc import Iterator

import pytest
from _fake_embedder import FakeEmbedder
from sqlalchemy import func, select
from test_verify_attribution_attacks import (  # type: ignore[import-not-found]
    _dispatched,
    _org,
    _Script,
)

from mycelium_core.ai_providers import set_llm_override
from mycelium_core.db import tenant_session
from mycelium_core.embedder import set_embedder_override
from mycelium_core.models.agent_worker import AgentWorker
from mycelium_core.services import agent_runtime as runtime
from mycelium_core.services import agent_workers as workers_svc


@pytest.fixture(autouse=True)
def _embedder() -> Iterator[None]:
    set_embedder_override(FakeEmbedder)
    try:
        yield
    finally:
        set_embedder_override(None)
        set_llm_override(None)


@pytest.mark.parametrize(
    ("args", "raised"),
    [({"state_id": "not-a-state"}, ValueError), ({}, KeyError)],
    ids=["bad-state-id", "missing-state-id"],
)
async def test_a_run_whose_tool_raises_closes_its_worker(
    args: dict[str, str], raised: type[BaseException]
) -> None:
    """Defect 3 of round 1, both exceptions ``_run_tool`` raises on bad
    arguments: a ``state_id`` that is not a uuid (ValueError) and a missing
    one (KeyError). The dispatch loop catches and commits, so the session
    is left to commit here as it does."""
    org, user = await _org()
    task_id, _target = await _dispatched(org, user)
    set_llm_override(lambda: _Script([json.dumps({"tool": "set_task_state", "args": args})]))
    async with tenant_session(str(org), str(user)) as s:
        with pytest.raises(raised):
            await runtime.start_run(s, org_id=org, actor_id=user, task_id=task_id)
    async with tenant_session(str(org), str(user)) as s:
        minted, still_open = (
            await s.execute(
                select(
                    func.count(),
                    func.count().filter(AgentWorker.closed_at.is_(None)),
                ).where(AgentWorker.hosted_kind == workers_svc.HOSTED_RUN)
            )
        ).one()
    assert minted == 1, minted
    assert still_open == 0, "a run that ended in an exception left its minted worker open"
