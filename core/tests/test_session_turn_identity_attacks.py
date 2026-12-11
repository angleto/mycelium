"""Adversarial checks on the identity of a session's turn (docs/adr/0079,
amendment of 2026-12-08), second round, written by a verifier who did not
write the feature.

The turn key pairs an answer with its prompt. These tests try the cases the
key does not name: a turn nobody began, a key taken from another session,
and the hosts that send no key at all, including the CLI already released,
whose relay delivers messages from the page and whose hook ends a turn with
``your_turn`` and no answer.
"""

from __future__ import annotations

import uuid

from test_session_row import (  # type: ignore[import-not-found]  # a sibling test module, on the path pytest sets
    _embedder,  # noqa: F401  # a fixture, used by name
    _open,
    _org,
    _person,
    _row,
    _token,
    _turn,
)

from mycelium_core.models.agent_session import Attention
from mycelium_core.services import session_messages as messages_svc

#: A credential shape the redaction recognises (``ghp_`` + 36).
GITHUB_PAT = "ghp_" + "Q" * 36


async def _claim(
    org: uuid.UUID, user: uuid.UUID, hooks: str, sid: uuid.UUID, body: str
) -> uuid.UUID:
    async with _person(org, user) as s:
        await messages_svc.send(s, org_id=org, actor_id=user, session_id=sid, body=body)
    async with _token(org, user, hooks) as s:
        claimed = await messages_svc.claim(s, org_id=org, actor_id=user, session_id=sid)
    assert claimed is not None
    return claimed.id


async def _delivered(org: uuid.UUID, user: uuid.UUID, hooks: str, message_id: uuid.UUID) -> None:
    async with _token(org, user, hooks) as s:
        await messages_svc.record_outcome(
            s, org_id=org, actor_id=user, message_id=message_id, delivered=True
        )


async def test_keyed_turns_crossing_keep_each_answer_under_its_own_prompt(
    _embedder: None,  # noqa: F811  # the imported fixture, requested by name
) -> None:
    """P1, P2, then turn 1's answer late, then turn 2's: the row ends as
    (P2, R2), and the late R1 neither shows nor ends turn 2."""
    org, user = await _org()
    hooks = str(uuid.uuid4())
    sid, _ = await _open(org, user, hooks)
    await _turn(org, user, hooks, sid, prompt="uno", turn="k1")
    await _turn(org, user, hooks, sid, prompt="due", turn="k2")
    await _turn(org, user, hooks, sid, reply="risposta uno", turn="k1")
    row = await _row(org, user, sid)
    assert row is not None and row.turn is not None
    assert (row.turn.prompt, row.turn.reply) == ("due", None)
    assert row.attention is Attention.WORKING
    await _turn(org, user, hooks, sid, reply="risposta due", turn="k2")
    row = await _row(org, user, sid)
    assert row is not None and row.turn is not None
    assert (row.turn.prompt, row.turn.reply) == ("due", "risposta due")
    assert row.attention is Attention.YOUR_TURN


async def test_an_answer_naming_a_turn_that_never_began_is_dropped_with_its_attention(
    _embedder: None,  # noqa: F811
) -> None:
    org, user = await _org()
    hooks = str(uuid.uuid4())
    sid, _ = await _open(org, user, hooks)
    await _turn(org, user, hooks, sid, prompt="vero", turn="real")
    await _turn(org, user, hooks, sid, reply="inventata", turn="never-was")
    row = await _row(org, user, sid)
    assert row is not None and row.turn is not None
    assert (row.turn.prompt, row.turn.reply) == ("vero", None)
    assert row.attention is Attention.WORKING


async def test_a_key_taken_from_another_session_does_not_end_this_one(
    _embedder: None,  # noqa: F811
) -> None:
    """The key is unique only within a session; one session's key, sent
    against another, must not pair with anything there."""
    org, user = await _org()
    hooks = str(uuid.uuid4())
    a, _ = await _open(org, user, hooks)
    b, _ = await _open(org, user, hooks)
    await _turn(org, user, hooks, a, prompt="in a", turn="ka")
    await _turn(org, user, hooks, b, prompt="in b", turn="kb")
    await _turn(org, user, hooks, b, reply="risposta con la chiave di a", turn="ka")
    row_b = await _row(org, user, b)
    assert row_b is not None and row_b.turn is not None
    assert (row_b.turn.prompt, row_b.turn.reply) == ("in b", None)
    row_a = await _row(org, user, a)
    assert row_a is not None and row_a.turn is not None
    assert row_a.turn.reply is None


async def test_a_raw_body_delivered_after_the_hooks_redacted_prompt_does_not_replace_it(
    _embedder: None,  # noqa: F811
) -> None:
    """The relay race of round one: the hook's (redacted) prompt arrives
    first, then the relay reports the delivery with the raw body."""
    org, user = await _org()
    hooks = str(uuid.uuid4())
    sid, _ = await _open(org, user, hooks)
    body = f"usa {GITHUB_PAT} per il push"
    mid = await _claim(org, user, hooks, sid, body)
    await _turn(org, user, hooks, sid, prompt="usa [redacted] per il push", turn="kx")
    await _delivered(org, user, hooks, mid)
    row = await _row(org, user, sid)
    assert row is not None and row.turn is not None and row.turn.prompt is not None
    assert GITHUB_PAT not in row.turn.prompt


async def test_an_answer_a_host_did_not_redact_is_redacted_by_the_server(
    _embedder: None,  # noqa: F811
) -> None:
    org, user = await _org()
    hooks = str(uuid.uuid4())
    sid, _ = await _open(org, user, hooks)
    await _turn(org, user, hooks, sid, prompt=f"p {GITHUB_PAT}", turn="k")
    await _turn(org, user, hooks, sid, reply=f"password: hunter2hunter2 e {GITHUB_PAT}", turn="k")
    row = await _row(org, user, sid)
    assert row is not None and row.turn is not None
    assert row.turn.prompt is not None and GITHUB_PAT not in row.turn.prompt
    assert row.turn.reply is not None
    assert GITHUB_PAT not in row.turn.reply and "hunter2hunter2" not in row.turn.reply


async def test_the_released_cli_ends_every_turn_of_messages_written_on_the_page(
    _embedder: None,  # noqa: F811
) -> None:
    """The CLI already released (2.6.4) has the relay but sends no prompt,
    no answer and no key: its hook reports ``working`` on the prompt and
    ``your_turn`` on Stop, nothing else. The delivery of each page message
    still writes a keyless prompt on the server. Two page messages, two
    turns, each ended by the hook: the second end must still put the
    session in ``your_turn``, or the page shows it working for ever and the
    person is never told it is their turn."""
    org, user = await _org()
    hooks = str(uuid.uuid4())
    sid, _ = await _open(org, user, hooks)
    for body in ("primo messaggio dalla pagina", "secondo messaggio dalla pagina"):
        mid = await _claim(org, user, hooks, sid, body)
        await _delivered(org, user, hooks, mid)
        await _turn(org, user, hooks, sid, ends=False)
        await _turn(org, user, hooks, sid, ends=True)
        row = await _row(org, user, sid)
        assert row is not None
        assert row.attention is Attention.YOUR_TURN, body


async def test_a_keyless_host_keeps_the_answer_to_a_page_message_reported_twice(
    _embedder: None,  # noqa: F811
) -> None:
    """A host that names no turn (a Claude Code that passes no prompt_id):
    the relay reports the delivery first, then the host's prompt hook
    reports the same text. That is one turn reported twice, not two prompts
    crossing, so its answer and its ``your_turn`` must be kept."""
    org, user = await _org()
    hooks = str(uuid.uuid4())
    sid, _ = await _open(org, user, hooks)
    mid = await _claim(org, user, hooks, sid, "scrivi il test")
    await _delivered(org, user, hooks, mid)
    await _turn(org, user, hooks, sid, prompt="scrivi il test")
    await _turn(org, user, hooks, sid, reply="test scritto")
    row = await _row(org, user, sid)
    assert row is not None and row.turn is not None
    assert row.turn.reply == "test scritto"
    assert row.attention is Attention.YOUR_TURN
