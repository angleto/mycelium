"""Lexical FTS stage: dual-dictionary tsvector on ``memory_blobs.fts``
(``simple``, exact terms) and ``fts_lang`` (stemmed in the row's OWN
language, migrations 0007 + 0066).

Emitted as TWO separate signals so fusion can weight them apart:

- ``lexical_exact``: blobs that match the query terms VERBATIM (the
  ``simple`` dictionary does no stemming). The strongest signal.
- ``lexical_stem``: blobs that match only after stemming with the row's
  ``fts_language`` dictionary (task b1baaf52 -- an English row stems with
  ``english``, a French row with ``french``, not everything with Italian).
  Useful for morphology ('gatti' -> 'gatto') but it also conflates a short
  proper noun with a common word -- e.g. 'marzia' and 'marzo' share the
  Italian stem, so an essay dated 'marzo 2025' spuriously matches a search
  for the name Marzia. Weighted DOWN in fusion (near the semantic tier) so
  a stem-only hit never masquerades as an exact hit; the relative floor
  then drops it when a genuine exact match set a high top score.

Each signal's per-blob value is its 1-based rank in that dictionary's
ts_rank-sorted oversample list."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy import CTE, ColumnElement, Text, cast, column, func, literal_column, select, table
from sqlalchemy.dialects.postgresql import REGCONFIG

from mycelium_core.models.memory_blob import MemoryBlob
from mycelium_core.services.fts_language import SUPPORTED_CONFIGS
from mycelium_core.services.retrieval.types import (
    Candidate,
    RetrievalContext,
    Stage,
    merge_candidates,
)

_FTS: ColumnElement[Any] = literal_column("memory_blobs.fts")
_FTS_LANG: ColumnElement[Any] = literal_column("memory_blobs.fts_lang")
_PG_TS_CONFIG = table("pg_ts_config", column("oid"), column("cfgname"), schema="pg_catalog")


def _stemmed(query: str) -> CTE:
    """The query as each dictionary a row may name reads it, one row each.

    Written as ``plainto_tsquery(fts_language::regconfig, ...)`` it was made
    again for every row, and no index could serve a query that changes with
    the row: the slowest statement of a search, 59 to 189 ms on 12,683 rows,
    20 to 43 ms this way, with the same rows in the same order (task
    65eced25)."""
    dictionary = _PG_TS_CONFIG.c
    return (
        select(
            cast(dictionary.cfgname, Text).label("language"),
            func.plainto_tsquery(cast(dictionary.oid, REGCONFIG), query).label("asked"),
        )
        # Those the server has, by the name a row's own cast resolves.
        .where(
            dictionary.cfgname.in_(sorted(SUPPORTED_CONFIGS)),
            func.pg_ts_config_is_visible(dictionary.oid),
        )
        .cte("stemmed")
        .prefix_with("MATERIALIZED")
    )


@dataclass
class LexicalFTSStage(Stage):
    name: str = "lexical"
    oversample: int = 50
    # Emit ONLY the verbatim signal. Set for an entity-code lookup, where
    # stemming has nothing to contribute and can only introduce a
    # near-match: an id is either present in the text or it is not.
    exact_only: bool = False

    async def _ranked(
        self,
        ctx: RetrievalContext,
        words: ColumnElement[Any],
        asked: ColumnElement[Any],
        *where: ColumnElement[bool],
        key: str,
    ) -> list[Candidate]:
        stmt = (
            select(MemoryBlob.id)
            .where(
                MemoryBlob.org_id == ctx.org_id,
                ctx.project_pred,
                *where,
                words.op("@@")(asked),
                *ctx.tag_clauses,
            )
            # id as a final tiebreak so tied ts_rank rows get a STABLE rank
            # across calls -- otherwise the RRF rank (and thus the fused
            # score) shuffles between identical queries, making the order
            # non-deterministic and offset pagination unreliable.
            .order_by(func.ts_rank(words, asked).desc(), MemoryBlob.id)
            .limit(self.oversample)
        )
        rows = (await ctx.session.execute(stmt)).scalars().all()
        return [
            Candidate(blob_id=bid, scores_by_stage={key: float(i + 1)})
            for i, bid in enumerate(rows)
        ]

    async def run(
        self,
        query: str,
        ctx: RetrievalContext,
        candidates: list[Candidate],
    ) -> list[Candidate]:
        exact = await self._ranked(
            ctx, _FTS, func.plainto_tsquery("simple", query), key="lexical_exact"
        )
        if self.exact_only:
            return merge_candidates(candidates, exact)
        # Stem in the ROW's own language (task b1baaf52): fts_lang is a
        # per-row tsvector (migration 0066), so the matching tsquery must be of
        # the same config; 'simple'-tagged rows simply don't stem.
        stemmed = _stemmed(query).c
        stem = await self._ranked(
            ctx,
            _FTS_LANG,
            stemmed.asked,
            MemoryBlob.fts_language == stemmed.language,
            key="lexical_stem",
        )
        return merge_candidates(candidates, exact + stem)
