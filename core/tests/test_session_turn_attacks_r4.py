"""Adversarial checks on a session's turns (docs/adr/0079, amendment of
2026-12-08), fourth round, written by a verifier who did not write the
feature.

The round-4 fix: a keyless prompt absorbs the delivered turn only if it is
not itself a delivery. These tests drive the sequences that rule touches:
the released CLI (2.6.4, attention only, deduplicated on the machine),
a keyless host that reports prompts and answers, a keyed host, a typed
prompt equal to a page message, the delivered message deleted under the
row, and two texts that become equal once redacted.
"""

from __future__ import annotations

import uuid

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
from test_session_turn_attacks_r3 import (  # type: ignore[import-not-found]  # sibling module
    _exchange,
)
from test_session_turn_identity_attacks import (  # type: ignore[import-not-found]  # sibling module
    _claim,
    _delivered,
)

from mycelium_core.db import tenant_session
from mycelium_core.models.agent_session import Attention
from mycelium_core.services import agent_workers as workers_svc


async def test_three_identical_page_messages_with_the_released_cli_are_three_turns(
    _embedder: None,  # noqa: F811  # the imported fixture, requested by name
) -> None:
    """2.6.4: the hook sends working at UserPromptSubmit and your_turn at
    Stop, never a prompt or a key. "continua" three times from the page:
    each turn starts later than the one before, lists only what it touched,
    and ends your_turn."""
    org, user = await _org()
    states = await _stations(org, user)
    hooks, agent = str(uuid.uuid4()), str(uuid.uuid4())
    sid, key = await _open(org, user, hooks)
    async with _token(org, user, agent) as s:
        w = await workers_svc.open_worker(s, org_id=org, actor_id=user, label="cc", join_key=key)

    starts = []
    touched: list[uuid.UUID] = []
    for i in range(3):
        await _page_message(org, user, hooks, sid, "continua")
        await _turn(org, user, hooks, sid, ends=False)
        row = await _row(org, user, sid)
        assert row is not None and row.turn is not None
        assert row.attention is Attention.WORKING
        starts.append(row.turn.started_at)
        touched.append(await _deliver(org, user, agent, w.id, states, f"turn {i}"))
        await _turn(org, user, hooks, sid, ends=True)
        row = await _row(org, user, sid)
        assert row is not None and row.turn is not None
        assert row.attention is Attention.YOUR_TURN, i
        assert row.turn.prompt == "continua"
        assert {t.task_id for t in row.touched} == {touched[i]}, i
        ex = await _exchange(org, user, sid)
        assert ex is not None and ex["prompts_unanswered"] == 0, ex
    assert starts[0] < starts[1] < starts[2]


async def test_a_page_message_delivered_mid_turn_with_the_released_cli_ends_your_turn(
    _embedder: None,  # noqa: F811
) -> None:
    """2.6.4, the person writes "continua" again while the first turn runs.
    The relay delivers it (Claude Code queues it). The first Stop is one of
    two open turns and is dropped; the hook then reports working for the
    queued message and your_turn at its Stop, which must end the row."""
    org, user = await _org()
    hooks = str(uuid.uuid4())
    sid, _ = await _open(org, user, hooks)
    await _page_message(org, user, hooks, sid, "continua")
    await _turn(org, user, hooks, sid, ends=False)
    await _page_message(org, user, hooks, sid, "continua")
    await _turn(org, user, hooks, sid, ends=True)
    row = await _row(org, user, sid)
    assert row is not None
    assert row.attention is Attention.WORKING
    await _turn(org, user, hooks, sid, ends=False)
    await _turn(org, user, hooks, sid, ends=True)
    row = await _row(org, user, sid)
    assert row is not None and row.turn is not None
    assert row.attention is Attention.YOUR_TURN
    assert row.turn.prompt == "continua"


async def test_three_identical_page_messages_with_a_keyless_host_keep_each_answer(
    _embedder: None,  # noqa: F811
) -> None:
    org, user = await _org()
    hooks = str(uuid.uuid4())
    sid, _ = await _open(org, user, hooks)
    for answer in ("uno", "due", "tre"):
        await _page_message(org, user, hooks, sid, "continua")
        await _turn(org, user, hooks, sid, prompt="continua")
        await _turn(org, user, hooks, sid, reply=answer)
        row = await _row(org, user, sid)
        assert row is not None and row.turn is not None
        assert (row.turn.prompt, row.turn.reply) == ("continua", answer)
        assert row.attention is Attention.YOUR_TURN
        ex = await _exchange(org, user, sid)
        assert ex is not None
        assert ex["delivered_message_id"] is None
        assert ex["prompts_unanswered"] == 0


async def test_an_identical_delivery_before_the_hosts_report_of_the_first(
    _embedder: None,  # noqa: F811
) -> None:
    """Keyless host. m1 and m2 ("continua") both delivered before the
    host's report of m1. The host then reports m1, answers it, reports m2
    and answers it. Whatever happens in between, the last answer is the
    row's, and the row ends your_turn."""
    org, user = await _org()
    hooks = str(uuid.uuid4())
    sid, _ = await _open(org, user, hooks)
    await _page_message(org, user, hooks, sid, "continua")
    await _page_message(org, user, hooks, sid, "continua")
    await _turn(org, user, hooks, sid, prompt="continua")
    await _turn(org, user, hooks, sid, reply="risposta uno")
    await _turn(org, user, hooks, sid, prompt="continua")
    await _turn(org, user, hooks, sid, reply="risposta due")
    row = await _row(org, user, sid)
    assert row is not None and row.turn is not None
    assert (row.turn.prompt, row.turn.reply) == ("continua", "risposta due")
    assert row.attention is Attention.YOUR_TURN
    ex = await _exchange(org, user, sid)
    assert ex is not None and ex["delivered_message_id"] is None
    assert ex["prompts_unanswered"] == 0


async def test_a_keyed_host_reporting_a_repeated_page_message(
    _embedder: None,  # noqa: F811
) -> None:
    """Keyed host, "continua" three times, the delivery and the keyed
    prompt in both orders: each turn ends with its own answer."""
    org, user = await _org()
    hooks = str(uuid.uuid4())
    sid, _ = await _open(org, user, hooks)
    prev = None
    for i, delivery_first in enumerate((True, False, True)):
        mid = await _claim(org, user, hooks, sid, "continua")
        k = f"pk{i}"
        if delivery_first:
            await _delivered(org, user, hooks, mid)
            await _turn(org, user, hooks, sid, prompt="continua", turn=k)
        else:
            await _turn(org, user, hooks, sid, prompt="continua", turn=k)
            await _delivered(org, user, hooks, mid)
        await _turn(org, user, hooks, sid, reply=f"risposta {i}", turn=k)
        row = await _row(org, user, sid)
        assert row is not None and row.turn is not None
        assert (row.turn.prompt, row.turn.reply) == ("continua", f"risposta {i}"), i
        assert row.attention is Attention.YOUR_TURN
        if prev is not None:
            assert row.turn.started_at > prev
        prev = row.turn.started_at
        ex = await _exchange(org, user, sid)
        assert ex is not None and ex["delivered_message_id"] is None


async def test_a_page_message_equal_to_a_typed_prompt_is_its_own_turn(
    _embedder: None,  # noqa: F811
) -> None:
    """Keyless host. The person types "continua" in the terminal, it is
    answered; then writes "continua" from the page: a new turn, reported by
    the host, answered."""
    org, user = await _org()
    hooks = str(uuid.uuid4())
    sid, _ = await _open(org, user, hooks)
    await _turn(org, user, hooks, sid, prompt="continua")
    await _turn(org, user, hooks, sid, reply="dal terminale")
    first = await _row(org, user, sid)
    assert first is not None and first.turn is not None
    await _page_message(org, user, hooks, sid, "continua")
    row = await _row(org, user, sid)
    assert row is not None and row.turn is not None
    assert (row.turn.prompt, row.turn.reply) == ("continua", None)
    assert row.turn.started_at > first.turn.started_at
    await _turn(org, user, hooks, sid, prompt="continua")
    await _turn(org, user, hooks, sid, reply="dalla pagina")
    row = await _row(org, user, sid)
    assert row is not None and row.turn is not None
    assert (row.turn.prompt, row.turn.reply) == ("continua", "dalla pagina")
    assert row.attention is Attention.YOUR_TURN


async def test_two_secrets_that_redact_equal_from_the_page_are_two_turns(
    _embedder: None,  # noqa: F811
) -> None:
    """Two different page messages that redact to the same stored text
    (``token=[redacted]``). With the released CLI each is a turn of its own;
    with a keyless host each report is absorbed by its own delivery."""
    a = "usa token=ghp_" + "A" * 36
    b = "usa token=ghp_" + "B" * 36
    org, user = await _org()
    hooks = str(uuid.uuid4())
    sid, _ = await _open(org, user, hooks)
    await _page_message(org, user, hooks, sid, a)
    await _turn(org, user, hooks, sid, ends=False)
    await _turn(org, user, hooks, sid, ends=True)
    one = await _row(org, user, sid)
    await _page_message(org, user, hooks, sid, b)
    two = await _row(org, user, sid)
    assert one is not None and one.turn is not None
    assert two is not None and two.turn is not None
    assert two.turn.prompt == "usa token=[redacted]"
    assert "AAAA" not in (two.turn.prompt or "") and "BBBB" not in (two.turn.prompt or "")
    assert two.turn.started_at > one.turn.started_at
    await _turn(org, user, hooks, sid, prompt=b)
    await _turn(org, user, hooks, sid, reply="fatto")
    row = await _row(org, user, sid)
    assert row is not None and row.turn is not None
    assert (row.turn.prompt, row.turn.reply) == ("usa token=[redacted]", "fatto")
    assert row.attention is Attention.YOUR_TURN
    ex = await _exchange(org, user, sid)
    assert ex is not None and ex["delivered_message_id"] is None


async def test_deleting_the_delivered_message_before_the_hosts_report(
    _embedder: None,  # noqa: F811
) -> None:
    """The message is deleted (FK SET NULL) after delivery and before the
    keyless host's report of it. The row must never show an answer under
    another prompt. Measured on 972438a5: the host's report becomes a second
    open turn, so its answer and its your_turn are dropped and the row
    stays (continua, None, working) until the next report."""
    org, user = await _org()
    hooks = str(uuid.uuid4())
    sid, _ = await _open(org, user, hooks)
    await _page_message(org, user, hooks, sid, "continua")
    ex = await _exchange(org, user, sid)
    assert ex is not None and ex["delivered_message_id"] is not None
    async with tenant_session(str(org), str(user)) as s:
        await s.execute(
            text("DELETE FROM agent_session_messages WHERE id = :m"),
            {"m": ex["delivered_message_id"]},
        )
    ex = await _exchange(org, user, sid)
    assert ex is not None and ex["delivered_message_id"] is None
    assert ex["prompt"] == "continua"
    await _turn(org, user, hooks, sid, prompt="continua")
    await _turn(org, user, hooks, sid, reply="risposta")
    row = await _row(org, user, sid)
    ex = await _exchange(org, user, sid)
    assert row is not None and row.turn is not None
    assert row.turn.prompt == "continua"
    assert row.turn.reply in (None, "risposta")


async def test_a_keyless_host_with_a_page_message_queued_mid_turn(
    _embedder: None,  # noqa: F811
) -> None:
    """Keyless host. m1 delivered and reported; m2 ("continua" again)
    delivered while turn one runs; the host answers turn one, then reports
    m2 and answers it. Measured, not acceptance: two turns crossed, and
    docs/adr/0079 says a host without a key loses answers then. Measured on
    972438a5: (continua, None, your_turn), the second answer dropped too,
    because the dropped first end set the count to 0 and the absorbed
    report of m2 does not count again."""
    org, user = await _org()
    hooks = str(uuid.uuid4())
    sid, _ = await _open(org, user, hooks)
    await _page_message(org, user, hooks, sid, "continua")
    await _turn(org, user, hooks, sid, prompt="continua")
    await _page_message(org, user, hooks, sid, "continua")
    await _turn(org, user, hooks, sid, reply="risposta uno")
    await _turn(org, user, hooks, sid, prompt="continua")
    await _turn(org, user, hooks, sid, reply="risposta due")
    row = await _row(org, user, sid)
    ex = await _exchange(org, user, sid)
    assert row is not None and row.turn is not None
    assert ex is not None
    assert row.turn.reply != "risposta uno"
    assert row.attention is Attention.YOUR_TURN
