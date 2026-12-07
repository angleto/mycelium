"""Explicit optimistic concurrency (docs/adr/0002).

UPDATE ... WHERE id AND version = expected; 0 rows -> ConflictError
(adapters map it to HTTP 409). No implicit ORM magic. The service
layer is the only place that mutates versioned state.

:func:`raise_stale_version` is that conflict's shape, exported because
a caller that short-circuits before reaching the funnel still owes the
caller the same reply.
"""

from __future__ import annotations

import uuid
from typing import Any, NoReturn

from sqlalchemy import inspect, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy.orm.attributes import set_committed_value

from mycelium_core.errors import ConflictError, UnprocessableError
from mycelium_core.i18n import MessageCode


async def optimistic_update(
    session: AsyncSession,
    model: type[DeclarativeBase],
    *,
    pk: uuid.UUID,
    expected_version: int,
    values: dict[str, Any],
) -> int:
    """Apply the update only if the version matches; return the new
    version. Raise ConflictError if the row is stale or missing.

    Tenant isolation is guaranteed by RLS (primary defense,
    docs/adr/0002): the UPDATE can only touch rows visible in the
    current tenant context, so pk + version is sufficient here.
    """
    table = model.__table__
    # An explicit ``null`` for a NOT NULL column can only ever end as an
    # IntegrityError, i.e. a 500 for what is a client mistake. Both PATCH
    # surfaces can produce one: a field typed ``T | None = None`` accepts a
    # stated null and ``exclude_unset`` / ``model_fields_set`` keep it, which
    # is how ``{"index_scope": null}`` and ``{"necessity": null}`` reach here.
    # Refused once, in the single funnel for versioned writes, rather than
    # per field on each surface. Nothing legitimate is lost: the write could
    # not have succeeded.
    nulled = sorted(
        k for k, v in values.items() if v is None and k in table.c and not table.c[k].nullable
    )
    if nulled:
        raise UnprocessableError(MessageCode.FIELD_NOT_NULLABLE, field=nulled[0])
    # The row's columns this write sets, read back by the database, and
    # copied onto the instance the session holds, if any: callers read the
    # task they hold after the write. The ORM's own synchronisation did the
    # same, but after a write a trigger refused, the next run of this
    # statement on the same connection returned the row's id where the
    # version belongs, and the revision written from it failed (measured in
    # the ninth correction of task f17b0650; why the ORM does so was not
    # established). Reading the columns by name, with the synchronisation
    # off, does not depend on their order.
    #
    # "The columns this write sets" are more than ``values``: a column with
    # an ``onupdate`` (``updated_at``, on every versioned model through
    # ``TimestampMixin``) or a ``server_onupdate`` is set by the same
    # statement without being named, and copying back only ``values`` left
    # it stale on the held instance (tenth verification: the PATCH of an
    # assistant answered with the old ``updated_at``).
    mapper = inspect(model)
    named = [table.c[k] for k in values if k in table.c and k != "version"]
    set_by_the_write = [
        c
        for c in table.c
        if (c.onupdate is not None or c.server_onupdate is not None)
        and c.key not in values
        and c.key != "version"
    ]
    written = [table.c.version, *named, *set_by_the_write]
    stmt = (
        update(model)
        .where(
            table.c.id == pk,
            table.c.version == expected_version,
        )
        .values(**values, version=table.c.version + 1)
        .returning(*written)
        .execution_options(synchronize_session=False)
    )
    result = await session.execute(stmt)
    row = result.first()
    if row is None:
        # Stale (version mismatch) or missing (RLS/deleted). Surface the
        # CURRENT version so the caller can re-read and reconcile instead of
        # failing blind: a human+agent co-editing one comment hit this, and an
        # opaque "can't save" read as a permissions problem (task 515e13fb).
        # An extra param is ignored by the (field-less) message template.
        current = (
            await session.execute(select(table.c.version).where(table.c.id == pk))
        ).scalar_one_or_none()
        raise_stale_version(current)
    fresh = row._mapping
    held = session.sync_session.identity_map.get(session.identity_key(model, pk))
    if held is not None:
        for col in written:
            set_committed_value(held, mapper.get_property_by_column(col).key, fresh[col])
    return int(fresh[table.c.version])


def raise_stale_version(current: int | None) -> NoReturn:
    """What a stale optimistic write means, stated once.

    ``optimistic_update`` is the funnel for versioned writes and would
    be the only site that needs this, except that a caller which
    short-circuits BEFORE reaching the funnel still owes the caller the
    same answer. ``note_parts.update_part`` is one: a re-sent identical
    body is not a write, but a stale ``expected_version`` on it is
    still a conflict. Spelling the raise there too would put the shape
    of the reply -- the code, and the current version attached to it --
    in two places, and they would drift.

    ``current`` is None when the row is gone (deleted, or invisible
    under RLS); the message template is field-less, so the extra param
    is simply absent rather than wrong.
    """
    if current is None:
        raise ConflictError(MessageCode.CONFLICT_STALE_VERSION)
    raise ConflictError(MessageCode.CONFLICT_STALE_VERSION, current_version=int(current))
