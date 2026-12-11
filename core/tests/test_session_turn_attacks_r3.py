"""Adversarial checks on a session's turns (docs/adr/0079, amendment of
2026-12-08), third round, written by a verifier who did not write the
feature.

The round-3 fix recognises the host's report of a page message by its text
while the row names the delivered message (``delivered_message_id``). These
tests try what that rule does not name: the released CLI (2.6.4), which
never reports a prompt and so never clears the name; identical prompts;
the delivery racing a keyed hook; the message deleted under the row; and
the schema stepped down below 0085 with rows in it and back up.
"""

from __future__ import annotations

import asyncio
import os
import uuid

import pytest
import sqlalchemy as sa
from sqlalchemy import text
from test_session_row import (  # type: ignore[import-not-found]  # a sibling test module, on the path pytest sets
    _deliver,
    _embedder,  # noqa: F401  # a fixture, used by name
    _open,
    _org,
    _page_message,
    _row,
    _stations,
    _token,
    _turn,
)

from mycelium_core.db import tenant_session
from mycelium_core.models.agent_session import Attention
from mycelium_core.services import agent_workers as workers_svc


async def _exchange(org: uuid.UUID, user: uuid.UUID, sid: uuid.UUID) -> dict | None:  # type: ignore[type-arg]  # a raw row
    async with tenant_session(str(org), str(user)) as s:
        row = (
            (
                await s.execute(
                    text(
                        "SELECT prompt, reply, prompts_unanswered, delivered_message_id,"
                        " turn_started_at FROM agent_session_exchanges WHERE session_id = :sid"
                    ),
                    {"sid": sid},
                )
            )
            .mappings()
            .one_or_none()
        )
    return dict(row) if row is not None else None


async def test_the_released_cli_shows_a_repeated_page_message_as_a_turn_of_its_own(
    _embedder: None,  # noqa: F811  # the imported fixture, requested by name
) -> None:
    """CLI 2.6.4 reports no prompt, so nothing clears the name the delivery
    left on the row. The person writes "continua" from the page, the turn
    ends, and later writes "continua" again: that is a new turn. The row
    must show it as begun now and list only what the session touched in it,
    not what it touched in the turn before (acceptance: "al turno dopo
    mostra solo il nuovo")."""
    org, user = await _org()
    states = await _stations(org, user)
    hooks, agent = str(uuid.uuid4()), str(uuid.uuid4())
    sid, key = await _open(org, user, hooks)
    async with _token(org, user, agent) as s:
        w = await workers_svc.open_worker(s, org_id=org, actor_id=user, label="cc", join_key=key)

    await _page_message(org, user, hooks, sid, "continua")
    await _turn(org, user, hooks, sid, ends=False)
    first_task = await _deliver(org, user, agent, w.id, states, "touched in turn one")
    await _turn(org, user, hooks, sid, ends=True)
    one = await _row(org, user, sid)
    assert one is not None and one.turn is not None
    assert first_task in {t.task_id for t in one.touched}

    await _page_message(org, user, hooks, sid, "continua")
    await _turn(org, user, hooks, sid, ends=False)
    two = await _row(org, user, sid)
    assert two is not None and two.turn is not None
    wrong = []
    if not two.turn.started_at > one.turn.started_at:
        wrong.append("the second turn kept the first's start")
    if first_task in {t.task_id for t in two.touched}:
        wrong.append("the second turn lists a task touched only in the first")
    assert not wrong, wrong


async def test_a_keyless_host_keeps_each_answer_to_two_identical_page_messages(
    _embedder: None,  # noqa: F811
) -> None:
    """A host that reports prompts and answers without a key: the same text
    written twice from the page, each delivery reported by the relay then by
    the hook, each answered. Both answers are kept, under their own turn."""
    org, user = await _org()
    hooks = str(uuid.uuid4())
    sid, _ = await _open(org, user, hooks)
    for answer in ("risposta uno", "risposta due"):
        await _page_message(org, user, hooks, sid, "continua")
        await _turn(org, user, hooks, sid, prompt="continua")
        await _turn(org, user, hooks, sid, reply=answer)
        row = await _row(org, user, sid)
        assert row is not None and row.turn is not None
        assert (row.turn.prompt, row.turn.reply) == ("continua", answer)
        assert row.attention is Attention.YOUR_TURN
        ex = await _exchange(org, user, sid)
        assert ex is not None and ex["delivered_message_id"] is None


async def test_a_typed_prompt_with_the_text_of_an_absorbed_page_message_is_a_new_turn(
    _embedder: None,  # noqa: F811
) -> None:
    org, user = await _org()
    hooks = str(uuid.uuid4())
    sid, _ = await _open(org, user, hooks)
    await _page_message(org, user, hooks, sid, "vai avanti")
    await _turn(org, user, hooks, sid, prompt="vai avanti")
    await _turn(org, user, hooks, sid, reply="fatto uno")
    await _turn(org, user, hooks, sid, prompt="vai avanti")
    row = await _row(org, user, sid)
    assert row is not None and row.turn is not None
    assert (row.turn.prompt, row.turn.reply) == ("vai avanti", None)
    assert row.attention is Attention.WORKING
    await _turn(org, user, hooks, sid, reply="fatto due")
    row = await _row(org, user, sid)
    assert row is not None and row.turn is not None
    assert (row.turn.prompt, row.turn.reply) == ("vai avanti", "fatto due")
    assert row.attention is Attention.YOUR_TURN


@pytest.mark.parametrize("delivery_first", [True, False])
async def test_a_page_message_racing_a_keyed_hook_is_one_turn_with_its_answer(
    _embedder: None,  # noqa: F811
    delivery_first: bool,
) -> None:
    """The current CLI names the turn (prompt_id). Whichever of the relay's
    report and the hook's keyed prompt arrives first, the row ends with the
    page text, the keyed answer and your_turn, and no name left on it."""
    from test_session_turn_identity_attacks import (  # type: ignore[import-not-found]  # sibling module
        _claim,
        _delivered,
    )

    org, user = await _org()
    hooks = str(uuid.uuid4())
    sid, _ = await _open(org, user, hooks)
    mid = await _claim(org, user, hooks, sid, "rileggi il diff")
    if delivery_first:
        await _delivered(org, user, hooks, mid)
        await _turn(org, user, hooks, sid, prompt="rileggi il diff", turn="pk1")
    else:
        await _turn(org, user, hooks, sid, prompt="rileggi il diff", turn="pk1")
        await _delivered(org, user, hooks, mid)
    await _turn(org, user, hooks, sid, reply="riletto", turn="pk1")
    row = await _row(org, user, sid)
    assert row is not None and row.turn is not None
    assert (row.turn.prompt, row.turn.reply) == ("rileggi il diff", "riletto")
    assert row.attention is Attention.YOUR_TURN
    ex = await _exchange(org, user, sid)
    assert ex is not None and ex["delivered_message_id"] is None


async def test_deleting_the_delivered_message_keeps_the_turn_and_clears_its_name(
    _embedder: None,  # noqa: F811
) -> None:
    """``delivered_message_id`` is ON DELETE SET NULL: deleting the message
    under RLS, as the application role, keeps the exchange and only drops
    the name."""
    org, user = await _org()
    hooks = str(uuid.uuid4())
    sid, _ = await _open(org, user, hooks)
    await _page_message(org, user, hooks, sid, "messaggio da cancellare")
    ex = await _exchange(org, user, sid)
    assert ex is not None and ex["delivered_message_id"] is not None
    mid = ex["delivered_message_id"]
    async with tenant_session(str(org), str(user)) as s:
        gone = await s.execute(text("DELETE FROM agent_session_messages WHERE id = :m"), {"m": mid})
        assert gone.rowcount == 1
    ex = await _exchange(org, user, sid)
    assert ex is not None
    assert ex["delivered_message_id"] is None
    assert ex["prompt"] == "messaggio da cancellare"
    row = await _row(org, user, sid)
    assert row is not None and row.turn is not None
    assert row.turn.prompt == "messaggio da cancellare"


def _alembic(direction: str, rev: str) -> None:
    from pathlib import Path

    from alembic import command
    from alembic.config import Config

    cfg = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    getattr(command, direction)(cfg, rev)


@pytest.mark.usefixtures("own_migrated_database")
async def test_the_schema_steps_down_below_0085_with_rows_and_back_up(
    _embedder: None,  # noqa: F811
) -> None:
    sync_url = os.environ.get("MYCELIUM_DATABASE_URL_SYNC")
    if not sync_url:
        pytest.skip("MYCELIUM_DATABASE_URL_SYNC not set")
    org, user = await _org()
    hooks = str(uuid.uuid4())
    sid, _ = await _open(org, user, hooks)
    await _page_message(org, user, hooks, sid, "prima del downgrade")
    ex = await _exchange(org, user, sid)
    assert ex is not None and ex["delivered_message_id"] is not None

    engine = sa.create_engine(sync_url, future=True)
    try:
        await asyncio.to_thread(_alembic, "downgrade", "0083")
        with engine.connect() as conn:
            assert (
                conn.execute(sa.text("SELECT version_num FROM alembic_version")).scalar_one()
                == "0083"
            )
            cols = (
                conn.execute(
                    sa.text(
                        "SELECT column_name FROM information_schema.columns"
                        " WHERE table_name = 'agent_session_exchanges'"
                    )
                )
                .scalars()
                .all()
            )
            assert "delivered_message_id" not in cols
            kept = conn.execute(
                sa.text("SELECT prompt FROM agent_session_exchanges WHERE session_id = :s"),
                {"s": sid},
            ).scalar_one()
            assert kept == "prima del downgrade"
        await asyncio.to_thread(_alembic, "upgrade", "head")
        with engine.connect() as conn:
            fk = conn.execute(
                sa.text(
                    "SELECT confdeltype FROM pg_constraint"
                    " WHERE conname = 'fk_agent_session_exchanges_delivered_message'"
                )
            ).scalar_one()
            assert fk == "n"  # ON DELETE SET NULL
    finally:
        engine.dispose()
    ex = await _exchange(org, user, sid)
    assert ex is not None and ex["delivered_message_id"] is None
    # The session goes on after the round trip: the delivered turn ends,
    # then a keyless turn of its own.
    await _turn(org, user, hooks, sid, ends=True)
    await _turn(org, user, hooks, sid, prompt="dopo")
    await _turn(org, user, hooks, sid, reply="risposta dopo")
    row = await _row(org, user, sid)
    assert row is not None and row.turn is not None
    assert (row.turn.prompt, row.turn.reply) == ("dopo", "risposta dopo")
