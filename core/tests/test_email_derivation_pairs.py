"""Every pair of writes that touch an email's note, run at the same time
(task 638b8b73, third check): merge, purge, promotion, trash, restore, a tag
written on the note, and repeats of the email. None may deadlock or fail as a
fault, and afterwards the email names the note that holds its text, or
nothing once that text is purged."""

from __future__ import annotations

import asyncio
import itertools
import uuid
from collections.abc import Awaitable, Callable

import pytest
from sqlalchemy import select
from test_email_derivation_once import (  # type: ignore[import-not-found]
    _message,
    _workspace,
)

from mycelium_core.db import tenant_session
from mycelium_core.errors import DomainError
from mycelium_core.models.email import EmailMessage
from mycelium_core.models.note import Note, NoteKind
from mycelium_core.models.note_part import NotePart
from mycelium_core.models.tag import TagKind
from mycelium_core.services import email as svc
from mycelium_core.services import note_links, note_parts, tag_assignment, taxonomy, trash
from mycelium_core.services import notes as notes_svc

Op = Callable[[], Awaitable[object]]
OPS = ("merge", "purge", "promote", "trash", "restore", "tag", "repeat_note", "repeat_task")


async def _round(a: str, b: str) -> list[str]:
    org, user = await _workspace()
    subject = f"Pair {uuid.uuid4().hex[:8]}"
    mid = await _message(org, user, subject)
    async with tenant_session(str(org), str(user)) as s:
        source = await svc.email_to_note(s, org_id=org, actor_id=user, message_id=mid)
        await svc.email_to_task(s, org_id=org, actor_id=user, message_id=mid)
        target = (
            await notes_svc.create_note(
                s, org_id=org, actor_id=user, kind=NoteKind.text, title="T", text="t"
            )
        ).id
        tag = (
            await taxonomy.create_tag(
                s, org_id=org, actor_id=user, kind=TagKind.generic, name=uuid.uuid4().hex
            )
        ).id
    if "restore" in (a, b) or "purge" in (a, b):
        async with tenant_session(str(org), str(user)) as s:
            v = (await s.execute(select(Note.version).where(Note.id == source))).scalar_one()
            await notes_svc.soft_delete_note(
                s, org_id=org, actor_id=user, note_id=source, expected_version=v
            )

    async def run(name: str) -> object:
        async with tenant_session(str(org), str(user)) as s:
            if name == "merge":
                return await note_parts.merge_notes(
                    s, org_id=org, actor_id=user, source_note_id=source, target_note_id=target
                )
            if name == "purge":
                return await trash.empty_trash(s, org_id=org, actor_id=user)
            if name == "promote":
                return await note_links.promote_note_to_task(
                    s, org_id=org, actor_id=user, note_id=source
                )
            if name in ("trash", "restore"):
                n = (
                    await s.execute(select(Note.version).where(Note.id == source))
                ).scalar_one_or_none()
                fn = notes_svc.soft_delete_note if name == "trash" else notes_svc.restore_note
                return await fn(
                    s, org_id=org, actor_id=user, note_id=source, expected_version=n or 1
                )
            if name == "tag":
                await tag_assignment.attach_generic(
                    s, org_id=org, actor_id=user, entity="note", entity_id=source, tag_id=tag
                )
                return None
            if name == "repeat_note":
                return await svc.email_to_note(
                    s, org_id=org, actor_id=user, message_id=mid, tag_ids=[tag]
                )
            return await svc.email_to_task(
                s, org_id=org, actor_id=user, message_id=mid, tag_ids=[tag], assignee_ids=[user]
            )

    results = await asyncio.gather(run(a), run(b), return_exceptions=True)
    bad = [
        f"{n}: {type(r).__name__}: {str(r)[:160]}"
        for n, r in zip((a, b), results, strict=True)
        if isinstance(r, BaseException) and not isinstance(r, DomainError)
    ]
    async with tenant_session(str(org), str(user)) as s:
        link = (
            await s.execute(select(EmailMessage.linked_note_id).where(EmailMessage.id == mid))
        ).scalar_one()
        holders = set(
            (
                await s.execute(
                    select(NotePart.note_id).where(NotePart.body == f"body of {subject}")
                )
            ).scalars()
        )
    if link is None and holders:
        bad.append(f"link cleared while the text lives in {holders}")
    if link is not None and holders and link not in holders:
        bad.append(f"link {link} but the text is in {holders} (source {source}, target {target})")
    return [f"{a}+{b} -> {x}" for x in bad]


@pytest.mark.parametrize(
    "pair", list(itertools.combinations_with_replacement(OPS, 2)), ids="+".join
)
async def test_a_pair_of_writes_on_an_email_note(pair: tuple[str, str]) -> None:
    bad: list[str] = []
    for _ in range(3):
        bad += await _round(*pair)
    assert not bad, bad
