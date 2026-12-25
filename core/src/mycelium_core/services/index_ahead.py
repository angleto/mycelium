"""A text's vector, computed before the search index asks for it.

The index embeds a text at commit (``db._flush_indexes``). A comparison that
answers the call which wrote the text needs the same vector earlier. It
computes it here (:func:`embed`), and the index takes it (:func:`take`)
instead of embedding the text again: one text, one call to the embedder, and
the vector that was compared is the vector that is stored.

Kept on the session, so it lives as long as the transaction that wrote the
text. A failed embedding is kept too: the call had its 2 s, and the index
stores the text without a vector for the backfill, as it does for any other.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import NamedTuple

from sqlalchemy.ext.asyncio import AsyncSession

_KEY = "index_vectors_ahead"


class Embedded(NamedTuple):
    """``vector`` is None when the embedder failed or ran out of time."""

    vector: list[float] | None
    model_id: str


async def embed(
    session: AsyncSession, text: str, embedder: Callable[[str], Awaitable[Embedded]]
) -> Embedded:
    """The vector of ``text``, from ``embedder`` the first time it is asked."""
    ahead: dict[str, Embedded] = session.sync_session.info.setdefault(_KEY, {})
    if text not in ahead:
        ahead[text] = await embedder(text)
    return ahead[text]


def take(session: AsyncSession, text: str) -> Embedded | None:
    """The vector :func:`embed` left for ``text``, once; None when nobody
    asked for it."""
    ahead: dict[str, Embedded] = session.sync_session.info.get(_KEY, {})
    return ahead.pop(text, None)


__all__ = ["Embedded", "embed", "take"]
