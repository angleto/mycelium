"""The ``fields`` argument of the list tools: which columns of a row a caller keeps.

One rule for every list that takes it (task 41a8d1f3): a name the list does not
serve is refused with the names it does. Each list used to drop an unknown name
without a word, so a caller asking ``list_tasks`` for ``offered``, which
``get_task`` answers, read the missing key as "not set": a column that does not
exist, one that is not served and one that is empty looked the same.

What a list serves is declared once, as the typed shape of its row, and never
listed again here.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from typing import Any

from mycelium_core.errors import UnprocessableError
from mycelium_core.i18n import MessageCode


def check_fields(fields: Collection[str] | None, served: Collection[str]) -> None:
    """Refuse the names of ``fields`` the list does not serve."""
    unknown = [f for f in fields or () if f not in served]
    if unknown:
        raise UnprocessableError(
            MessageCode.LIST_FIELD_UNKNOWN,
            unknown=", ".join(unknown),
            served=", ".join(served),
        )


def project(row: Mapping[str, Any], fields: Collection[str]) -> dict[str, Any]:
    """``row`` with the columns named, and ``id`` always, which is the handle of
    every follow-up call. A column asked for by name is there even when it is
    empty, null and not absent, except in an answer that says it leaves empty
    fields out (``list_notes``)."""
    keep = {"id", *fields}
    return {k: v for k, v in row.items() if k in keep}


__all__ = ["check_fields", "project"]
