"""Adversarial verification of ``sessions.reset_decision``, second round
(task ae1d48d1, docs/adr/0119 section 4): who may ask for which session.
"""

from __future__ import annotations

import uuid

import pytest
from test_session_resets import (  # type: ignore[import-not-found]  # a sibling test module, on the path pytest sets
    _agent,
    _decide,
    _embedder,
    _org,
    _person,
    _prompt,
    _ready,
    _reset,
    _resets,
    _token,
    _write_handoff,
)

from mycelium_core.errors import ForbiddenError, NotFoundError
from mycelium_core.services import agent_sessions as sessions_svc
from mycelium_core.services import session_resets as svc

__all__ = ["_embedder"]

PROMPT = "6f1c2b9e-0d4a-4c51-9a3e-1b2c3d4e5f60"


async def _ask(ctx, org: uuid.UUID, user: uuid.UUID, sid: uuid.UUID) -> svc.Decision:  # type: ignore[no-untyped-def]  # an async context manager
    async with ctx as s:
        return await svc.decide(
            s,
            org_id=org,
            actor_id=user,
            session_id=sid,
            prompt_id=PROMPT,
            head_moved=True,
            failed=False,
        )


@pytest.mark.parametrize("who", ["agent", "person", "other_token", "other_org"])
async def test_only_the_opening_credential_gets_a_decision(_embedder: None, who: str) -> None:
    """The session's own agent (its MCP token, the one that writes the
    handoff), the person on the web, another token of the same person, and a
    member of another workspace: each is refused (as absent, or, for the
    web credential that binds no session, forbidden), and nothing is
    recorded."""
    r = await _ready()
    assert (await _decide(r.org, r.user, r.hooks, r.sid)).action == "write_handoff"
    await _write_handoff(r.org, r.user, r.agent, r.worker, r.task)
    if who == "agent":
        ctx = _agent(r.org, r.user, r.agent, r.worker)
        org, user = r.org, r.user
    elif who == "person":
        ctx = _person(r.org, r.user)
        org, user = r.org, r.user
    elif who == "other_token":
        ctx = _token(r.org, r.user, str(uuid.uuid4()))
        org, user = r.org, r.user
    else:
        org, user = await _org()
        ctx = _token(org, user, r.hooks)
    # The person's web credential cannot bind a session at all: refused.
    with pytest.raises(ForbiddenError if who == "person" else NotFoundError):
        await _ask(ctx, org, user, r.sid)
    assert await _resets(r.org, r.user, r.sid) == []


async def test_a_closed_session_gets_no_decision(_embedder: None) -> None:
    r = await _ready()
    assert (await _decide(r.org, r.user, r.hooks, r.sid)).action == "write_handoff"
    await _write_handoff(r.org, r.user, r.agent, r.worker, r.task)
    async with _token(r.org, r.user, r.hooks) as s:
        await sessions_svc.close_session(s, org_id=r.org, actor_id=r.user, session_id=r.sid)
    with pytest.raises(NotFoundError):
        await _decide(r.org, r.user, r.hooks, r.sid)
    assert await _resets(r.org, r.user, r.sid) == []


async def test_a_decided_turn_asked_again_after_the_session_went_on(_embedder: None) -> None:
    """Measured, not a property the ADR denies: the replay answer for a
    decided turn is ``reset`` even after a later turn began. The successor
    is still refused (``_went_on``); only the launcher's local guard stands
    between such an answer and a typed /clear."""
    r = await _ready()
    await _reset(r)
    await _prompt(r.org, r.user, r.hooks, r.sid)
    again = await _decide(r.org, r.user, r.hooks, r.sid)
    assert again.action == "reset"
    assert await _resets(r.org, r.user, r.sid) == [PROMPT]


async def test_a_missed_reset_does_not_answer_reset_for_a_later_turn(_embedder: None) -> None:
    """A reset decided at one turn, whose order was missed (the person went
    on), says nothing about the next turn: that one is decided on its own,
    with no boundary and no handoff, so it is not a reset.

    Mutation (survived the delivered suite): the replay lookup in
    ``decide`` keyed on any reset of the session instead of on this
    ``prompt_id``; every later Stop then answers ``reset``."""
    r = await _ready()
    await _reset(r)
    await _prompt(r.org, r.user, r.hooks, r.sid)
    later = await _decide(r.org, r.user, r.hooks, r.sid, prompt=str(uuid.uuid4()), head_moved=False)
    assert later.action == "none"
    assert await _resets(r.org, r.user, r.sid) == [PROMPT]
