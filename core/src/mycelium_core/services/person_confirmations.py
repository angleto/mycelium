"""An act reserved to a person: a model proposes it, the person confirms it
(task 6568cd4d, docs/adr/0066 amendment of 2026-12-08, migration 0077).

An MCP caller may be a person asking through a model or an agent on its
own, and the server cannot tell them apart. So an act reserved to a person,
asked for over MCP, is not done: it is written down here, with the
operation, its arguments as they will run, and the state of every object
it touches, and it waits for the person. The person reads it in the web app
and confirms it in their own session; the operation runs then, as the
person's act, and the row and the activity log keep who proposed it.

What refuses a confirmation, each checked here and the first four also by
the database:

- a session that is not a person's (an agent token, MCP, a Telegram turn);
- a person other than the one it was proposed to;
- a proposal already decided, or past its time;
- arguments other than the ones the person was shown (the digest they
  confirm must be the row's);
- an object the act touches that changed since it was proposed.

A confirmation in another workspace is not found: the row is the
workspace's (row-level security), and a person who has left the workspace
no longer opens a session in it.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core import operations as ops
from mycelium_core.errors import ConflictError, ForbiddenError, NotFoundError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.base import Base
from mycelium_core.models.person_confirmation import PersonConfirmation
from mycelium_core.services import audit, passkeys, step_up
from mycelium_core.services import caller as caller_svc
from mycelium_core.services.rbac import get_role

ENTITY = "person_confirmation"
NOTIFICATION_KIND = "person_confirmation"

#: What names an object to the person reading a confirmation, per table: the
#: words they know it by, never its id alone.
_LABELS: dict[str, str] = {
    "tasks": "t.title",
    "notes": "t.title",
    "workflow_defs": "t.name",
    "workflow_states": "t.name",
    "tags": "t.name",
    "comments": "coalesce(t.proposed_text, t.body)",
    "time_entries": (
        "coalesce(t.memo, '') || ' (' || to_char(t.started_at, 'YYYY-MM-DD HH24:MI') || ')'"
    ),
    "person_decisions": "t.reason",
    "kg_edge": "t.predicate",
    "link_proposal": (
        "(SELECT n.title FROM notes n WHERE n.id = t.source_note_id) || ' -> ' || "
        "(SELECT n.title FROM notes n WHERE n.id = t.target_note_id)"
    ),
    "delegated_decision": "t.kind || ': ' || coalesce(t.reason, '')",
    "body_reference": "t.quote_exact",
}

_LABEL_MAX = 200


def canonical(params: dict[str, Any]) -> str:
    """The JSON a digest is taken of: one spelling for one set of arguments."""
    return json.dumps(params, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def digest(params: dict[str, Any]) -> str:
    return hashlib.sha256(canonical(params).encode()).hexdigest()


def _ids(params: dict[str, Any], field: str) -> list[str]:
    """The ids at ``field`` in ``params``: an argument, or a path into one
    (``states.id``), through lists; an id not given is none."""
    values: list[Any] = [params]
    for key in field.split("."):
        values = [
            v.get(key)
            for item in values
            for v in (item if isinstance(item, list) else [item])
            if isinstance(v, dict)
        ]
    flat = [x for v in values for x in (v if isinstance(v, list) else [v])]
    return sorted({str(x) for x in flat if x is not None})


def _table(target: ops.Target, params: dict[str, Any]) -> str:
    if isinstance(target.table, str):
        table = target.table
    else:
        table = target.table[str(params[str(target.by)])]
    if table not in Base.metadata.tables:
        raise ValueError(f"target table {table!r} is not a known table")
    return table


async def state(
    session: AsyncSession, op: ops.Operation, params: dict[str, Any]
) -> list[dict[str, Any]]:
    """The state of every object ``op`` would touch with ``params``: its
    ``version`` where the table keeps one, else a hash of the whole row. An
    object that is gone, or not visible to this session, has state None."""
    out: list[dict[str, Any]] = []
    for target in op.targets:
        ids = _ids(params, target.field)
        if not ids:
            continue
        table = _table(target, params)
        expr = (
            "t.version::text"
            if "version" in Base.metadata.tables[table].c
            else "md5(row_to_json(t)::text)"
        )
        rows = (
            await session.execute(
                # The table is a declaration's, checked against the schema in
                # ``_table``; the ids are bound.
                text(f"SELECT t.id::text, {expr} FROM {table} t WHERE t.id = ANY(:ids)"),  # noqa: S608
                {"ids": [uuid.UUID(i) for i in ids]},
            )
        ).all()
        found = {r[0]: r[1] for r in rows}
        out.extend({"table": table, "id": i, "state": found.get(i)} for i in ids)
    return out


async def propose(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    op: ops.Operation,
    params: BaseModel,
) -> PersonConfirmation:
    """Write down ``op`` with ``params`` for the person ``actor_id`` to
    confirm. Who proposes (the session's kind, its token, the assistant
    behind the token), and when it expires, the database writes."""
    raw = params.model_dump(mode="json")
    row = PersonConfirmation(
        org_id=org_id,
        person_id=actor_id,
        operation=op.id,
        params=raw,
        params_digest=digest(raw),
        targets=await state(session, op, raw),
    )
    session.add(row)
    await session.flush()
    await session.refresh(row)
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity=ENTITY,
        entity_id=row.id,
        action="proposed",
        diff={"operation": op.id},
    )
    await _tell_the_person(session, row, op)
    return row


#: How many proposals an hour reach the person on a channel. Past it the
#: proposal is still written and listed in the app, and nothing is sent: a
#: model that loops does not flood the person's phone.
NOTIFY_PER_HOUR = 10


async def _tell_the_person(
    session: AsyncSession, row: PersonConfirmation, op: ops.Operation
) -> None:
    """A message on each channel that reaches the person, with the link."""
    from mycelium_core.models.notification import Notification
    from mycelium_core.services import notifications as notify_svc

    channels = await notify_svc.reachable_channels(
        session, org_id=row.org_id, user_id=row.person_id
    )
    # One order for every proposal, so two that lock the same channels never
    # wait on each other crosswise.
    for channel in sorted(channels, key=lambda c: c.value):
        # Count and send under one lock per (workspace, person, channel), held
        # to the end of the transaction that writes the notification: without
        # it, proposals made together each counted the committed rows only,
        # and 20 at once sent 16 emails against a cap of 10. The next proposal
        # waits for this one to commit and counts its row.
        await session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
            {"k": f"person_confirmation_notify:{row.org_id}:{row.person_id}:{channel.value}"},
        )
        since = (await session.execute(text("SELECT now() - interval '1 hour'"))).scalar_one()
        sent = (
            await session.execute(
                select(func.count())
                .select_from(Notification)
                .where(
                    Notification.org_id == row.org_id,
                    Notification.user_id == row.person_id,
                    Notification.kind == NOTIFICATION_KIND,
                    Notification.channel == channel,
                    Notification.created_at >= since,
                )
            )
        ).scalar_one()
        if sent >= NOTIFY_PER_HOUR:
            continue
        await notify_svc.enqueue(
            session,
            org_id=row.org_id,
            actor_id=row.person_id,
            user_id=row.person_id,
            channel=channel,
            kind=NOTIFICATION_KIND,
            title=f"To confirm: {op.summary}",
            body=(
                "Proposed over MCP; nothing happens unless you confirm it: "
                f"{confirm_url(row.id, row.org_id)}"
            ),
            dedupe_key=f"confirm:{row.id}:{channel.value}",
        )


async def _for_decision(
    session: AsyncSession, *, org_id: uuid.UUID, actor_id: uuid.UUID, confirmation_id: uuid.UUID
) -> PersonConfirmation:
    if not (await caller_svc.current(session)).is_person:
        raise ForbiddenError(MessageCode.CONFIRMATION_PERSON_ONLY)
    # Still a member of the workspace the proposal was made in.
    await get_role(session, org_id, actor_id)
    row = (
        await session.execute(
            select(PersonConfirmation)
            .where(PersonConfirmation.id == confirmation_id, PersonConfirmation.org_id == org_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if row is None:
        raise NotFoundError(MessageCode.CONFIRMATION_NOT_FOUND)
    if row.person_id != actor_id:
        raise ForbiddenError(MessageCode.CONFIRMATION_NOT_YOURS)
    if row.decided_at is not None:
        raise ConflictError(MessageCode.CONFIRMATION_DECIDED)
    expired = (
        await session.execute(text("SELECT :at <= now()"), {"at": row.expires_at})
    ).scalar_one()
    if expired:
        raise ConflictError(MessageCode.CONFIRMATION_EXPIRED)
    return row


@dataclass(frozen=True, slots=True)
class Confirmed:
    row: PersonConfirmation
    result: Any


async def shown(session: AsyncSession, row: PersonConfirmation) -> str:
    """The digest of what the confirmation's page shows of ``row``: the act,
    its arguments' digest, and every argument in the person's words with the
    objects it names by their titles. A passkey's assertion signs it
    (``passkeys.bound``), so an assertion made over one page does not confirm
    a page that shows something else."""
    fields = [
        {"name": f.name, "label": f.label, "value": f.value, "objects": f.objects}
        for f in await describe(session, row)
    ]
    page = {
        "id": str(row.id),
        "operation": row.operation,
        "params_digest": row.params_digest,
        "fields": fields,
    }
    return hashlib.sha256(
        json.dumps(page, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    ).hexdigest()


async def challenge(
    session: AsyncSession, *, org_id: uuid.UUID, actor_id: uuid.UUID, confirmation_id: uuid.UUID
) -> tuple[uuid.UUID, dict[str, Any]]:
    """The passkey challenge for confirming ``confirmation_id`` as its page
    shows it now: its id and the options the page hands the
    authenticator."""
    row = await _for_decision(
        session, org_id=org_id, actor_id=actor_id, confirmation_id=confirmation_id
    )
    return await passkeys.confirmation_challenge(
        person_id=actor_id, confirmation_id=row.id, shown=await shown(session, row)
    )


async def confirm(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    confirmation_id: uuid.UUID,
    params_digest: str,
    challenge_id: uuid.UUID | None,
    assertion: Mapping[str, Any] | None,
) -> Confirmed:
    """Run the proposed act as the person's, if the person signed it with a
    passkey over the page they were shown (``challenge_id``, ``assertion``)
    and it is still that act: the same arguments (``params_digest``) on
    objects in the same state."""
    row = await _for_decision(
        session, org_id=org_id, actor_id=actor_id, confirmation_id=confirmation_id
    )
    await passkeys.verify_confirmation(
        person_id=actor_id,
        confirmation_id=row.id,
        shown=await shown(session, row),
        challenge_id=challenge_id,
        assertion=assertion,
    )
    if params_digest != row.params_digest or digest(row.params) != row.params_digest:
        raise ConflictError(MessageCode.CONFIRMATION_ARGUMENTS_CHANGED)
    op = ops.get(row.operation)
    now = await state(session, op, row.params)
    if now != row.targets:
        changed = next(
            (b for a, b in zip(row.targets, now, strict=False) if a != b),
            now[0] if now else {"table": "?", "id": "?"},
        )
        raise ConflictError(
            MessageCode.CONFIRMATION_TARGET_CHANGED, table=changed["table"], id=changed["id"]
        )
    args = op.parse(row.params)
    # The passkey signed this very act above, so the act runs as a request
    # its person approved: a service that reserves it to a person asks for
    # no second signature (docs/adr/0112).
    approval = step_up.approve_this_request(bytes.fromhex(row.params_digest))
    try:
        result = await op(ops.OpCtx(session=session, org_id=org_id, actor_id=actor_id), args)
    finally:
        step_up.forget(approval)
    row.outcome = "confirmed"
    row.result = op.dump(result)
    await session.flush()
    await session.refresh(row)
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity=ENTITY,
        entity_id=row.id,
        action="confirmed",
        diff={
            "operation": row.operation,
            "proposed_by_kind": row.proposed_by_kind,
            "proposed_by_subject": str(row.proposed_by_subject)
            if row.proposed_by_subject
            else None,
            "proposed_by_identity_id": str(row.proposed_by_identity_id)
            if row.proposed_by_identity_id
            else None,
        },
    )
    return Confirmed(row=row, result=result)


async def decline(
    session: AsyncSession, *, org_id: uuid.UUID, actor_id: uuid.UUID, confirmation_id: uuid.UUID
) -> PersonConfirmation:
    """The person says no: nothing runs, and the proposal is spent."""
    row = await _for_decision(
        session, org_id=org_id, actor_id=actor_id, confirmation_id=confirmation_id
    )
    row.outcome = "declined"
    await session.flush()
    await session.refresh(row)
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity=ENTITY,
        entity_id=row.id,
        action="declined",
        diff={"operation": row.operation},
    )
    return row


Status = Literal["pending", "expired", "confirmed", "declined"]


async def status(session: AsyncSession, row: PersonConfirmation) -> Status:
    """pending, expired, confirmed or declined."""
    if row.outcome == "confirmed":
        return "confirmed"
    if row.outcome == "declined":
        return "declined"
    expired = (
        await session.execute(text("SELECT :at <= now()"), {"at": row.expires_at})
    ).scalar_one()
    return "expired" if expired else "pending"


async def get(
    session: AsyncSession, *, org_id: uuid.UUID, person_id: uuid.UUID, confirmation_id: uuid.UUID
) -> PersonConfirmation:
    """A proposal made for ``person_id``, by any of their credentials."""
    row = (
        await session.execute(
            select(PersonConfirmation).where(
                PersonConfirmation.id == confirmation_id,
                PersonConfirmation.org_id == org_id,
                PersonConfirmation.person_id == person_id,
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise NotFoundError(MessageCode.CONFIRMATION_NOT_FOUND)
    return row


async def pending(
    session: AsyncSession, *, org_id: uuid.UUID, person_id: uuid.UUID, limit: int = 50
) -> Sequence[PersonConfirmation]:
    """The proposals waiting for ``person_id``, newest first."""
    return (
        (
            await session.execute(
                select(PersonConfirmation)
                .where(
                    PersonConfirmation.org_id == org_id,
                    PersonConfirmation.person_id == person_id,
                    PersonConfirmation.decided_at.is_(None),
                    PersonConfirmation.expires_at > text("now()"),
                )
                .order_by(PersonConfirmation.created_at.desc())
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )


# ----- what the person reads ------------------------------------------------


@dataclass(frozen=True, slots=True)
class Field:
    name: str
    label: str
    value: str | None
    objects: list[tuple[str, str | None]]


def _humanize(name: str) -> str:
    words = name.removesuffix("_ids").removesuffix("_id").replace("_", " ")
    return words[:1].upper() + words[1:]


def _render(value: Any, names: dict[str, dict[str, str | None]] | None = None) -> str | None:
    """``value`` as the person reads it. ``names`` holds, per key of an item,
    the title of each object an id there names (``states.id`` gives the
    ``id`` of each state its name): such an id is shown by its title, or by
    its first eight hex digits when the object is gone, never whole."""
    names = names or {}
    if value is None:
        return None
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, str) and not value.strip():
        # Text that is empty or only spaces is shown quoted: an act that
        # clears a memo shows ``""``, not a label over an empty cell, which
        # reads as "nothing changes" (second verification of 6568cd4d).
        return json.dumps(value)
    if isinstance(value, list):
        if value and all(isinstance(v, dict) for v in value):
            return "; ".join(
                ", ".join(
                    f"{k}: {_object(v, names[k]) if k in names else _render(v)}"
                    for k, v in item.items()
                    if v is not None
                )
                for item in value
            )
        return ", ".join(str(_render(v)) for v in value)
    return str(value)


def _object(value: Any, titles: dict[str, str | None]) -> str:
    title = titles.get(str(value))
    return title if title is not None else str(value)[:8]


async def _labels(session: AsyncSession, table: str, ids: list[str]) -> dict[str, str | None]:
    expr = _LABELS.get(table)
    if expr is None or not ids:
        return {}
    rows = (
        await session.execute(
            # The table and the expression are this module's; the ids are bound.
            text(
                f"SELECT t.id::text, left({expr}, {_LABEL_MAX}) "  # noqa: S608
                f"FROM {table} t WHERE t.id = ANY(:ids)"
            ),
            {"ids": [uuid.UUID(i) for i in ids]},
        )
    ).all()
    return {r[0]: r[1] for r in rows}


async def describe(session: AsyncSession, row: PersonConfirmation) -> list[Field]:
    """The arguments of the act in the person's words: each field named and
    described as the operation declares it, each object it touches by its
    title or name."""
    op = ops.get(row.operation)
    by_field = {t.field: t for t in op.targets}
    # The objects named inside an argument's items (``states.id``), by the
    # argument and then by the key in each item.
    inner: dict[str, dict[str, dict[str, str | None]]] = {}
    for t in op.targets:
        if "." in t.field:
            outer, _, key = t.field.partition(".")
            ids = _ids(row.params, t.field)
            labels = await _labels(session, _table(t, row.params), ids) if ids else {}
            inner.setdefault(outer, {})[key] = labels
    out: list[Field] = []
    for name, fi in op.params.model_fields.items():
        value = row.params.get(name)
        target = by_field.get(name)
        if target is not None:
            ids = _ids(row.params, name)
            labels = await _labels(session, _table(target, row.params), ids) if ids else {}
            out.append(
                Field(
                    name=name,
                    label=fi.description or _humanize(name),
                    value=None,
                    objects=[(i, labels.get(i)) for i in ids],
                )
            )
            continue
        # None is an argument not given: the act leaves that field alone. Any
        # other value, False, 0 and "" included, is one the act runs with,
        # so it is shown: a False skipped here was a change confirmed unseen
        # (``update_time_entry(billable=False)`` showed only its memo).
        if value is None:
            continue
        out.append(
            Field(
                name=name,
                label=fi.description or _humanize(name),
                value=_render(value, inner.get(name)),
                objects=[],
            )
        )
    return out


async def proposer(session: AsyncSession, row: PersonConfirmation) -> str:
    """Who proposed it, as the person reads it."""
    who: list[str] = []
    if row.proposed_by_identity_id is not None:
        handle = (
            await session.execute(
                text("SELECT handle FROM identities WHERE id = :i"),
                {"i": row.proposed_by_identity_id},
            )
        ).scalar_one_or_none()
        if handle:
            who.append(f"assistant @{handle}")
    if row.proposed_by_subject is not None:
        name = (
            await session.execute(
                text("SELECT name FROM agent_tokens WHERE id = :i"),
                {"i": row.proposed_by_subject},
            )
        ).scalar_one_or_none()
        if name:
            who.append(f"agent token '{name}'")
    if row.proposed_by_kind == "mcp_token" and not who:
        who.append("an agent token")
    return ", ".join(who) or row.proposed_by_kind


def confirm_url(confirmation_id: uuid.UUID, org_id: uuid.UUID) -> str:
    """The page where the person reads and confirms it, in its workspace."""
    from mycelium_core.config import get_settings

    base = get_settings().frontend_base_url.rstrip("/")
    return f"{base}/confirmations/{confirmation_id}?workspace={org_id}"
