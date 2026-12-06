"""The local embedder loads its model once and runs one encode at a time,
whatever its callers' deadlines do.

The write path embeds under a 2 s budget (``asyncio.wait_for``) and a thread
cannot be interrupted, so a caller that gives up leaves its work running.
Measured on the 2026-12-06 production sample of the reference migration (20
documents, one process): six loads of the model and fourteen overlapping
encodes of 15 to 78 s each. These tests put callers with a deadline shorter
than the work in front of a model whose load and encode take known times, and
count what actually ran in the threads.

The model is a double with the one method the embedder calls; the threads,
the deadlines and the guards are the real ones.
"""

from __future__ import annotations

import asyncio
import threading
import time

import pytest

from mycelium_core.embed_dims import EMBED_DIM
from mycelium_core.embedder import EmbedSide, LocalEmbedder

LOAD_S = 0.4
ENCODE_S = 0.3
DEADLINE_S = 0.05


class _Model:
    def __init__(self, counts: _Counts) -> None:
        self.counts = counts
        # A symmetric checkpoint: no prompt on either side.
        self.prompts: dict[str, str] = {}

    def encode(self, _text: object, **_kw: object) -> list[float]:
        with self.counts.lock:
            self.counts.encodes += 1
            self.counts.running += 1
            self.counts.peak = max(self.counts.peak, self.counts.running)
        time.sleep(ENCODE_S)
        with self.counts.lock:
            self.counts.running -= 1
        return [1.0] + [0.0] * (EMBED_DIM - 1)


class _Counts:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.loads = 0
        self.encodes = 0
        self.running = 0
        self.peak = 0


class _Slow(LocalEmbedder):
    def __init__(self, counts: _Counts) -> None:
        super().__init__("double")
        self.counts = counts

    def _load_locked(self) -> object:
        if self._model is None:
            with self.counts.lock:
                self.counts.loads += 1
            time.sleep(LOAD_S)
            self._model = _Model(self.counts)
        return self._model


async def _hurried(emb: LocalEmbedder, n: int) -> int:
    """n callers at once, each giving up after DEADLINE_S; how many timed out."""

    async def one(i: int) -> bool:
        try:
            await asyncio.wait_for(emb.embed(f"text {i}", side=EmbedSide.document), DEADLINE_S)
        except TimeoutError:
            return True
        return False

    return sum(await asyncio.gather(*(one(i) for i in range(n))))


async def _settle() -> None:
    # Long enough for whatever was left running to end.
    await asyncio.sleep(LOAD_S + 2 * ENCODE_S)


@pytest.mark.parametrize("waves", [1, 3])
async def test_callers_that_give_up_during_the_load_load_it_once(waves: int) -> None:
    counts = _Counts()
    emb = _Slow(counts)
    for _ in range(waves):
        assert await _hurried(emb, 5) == 5
    await _settle()
    # And a caller with time gets the model they loaded.
    result = await emb.embed("now", side=EmbedSide.document)
    assert len(result.vector) == EMBED_DIM
    assert counts.loads == 1


async def test_encodes_whose_callers_gave_up_while_waiting_never_run() -> None:
    counts = _Counts()
    emb = _Slow(counts)
    await emb.embed("warm", side=EmbedSide.document)
    assert counts.encodes == 1

    timed_out = await _hurried(emb, 10)
    await _settle()
    assert timed_out == 10
    # One got the slot and ran to its end (a thread cannot be stopped); the
    # nine behind it gave the work up instead of queueing it.
    assert counts.encodes == 2
    assert counts.peak == 1


async def test_callers_with_time_all_get_their_vector_one_after_the_other() -> None:
    counts = _Counts()
    emb = _Slow(counts)
    results = await asyncio.gather(*(emb.embed(f"t{i}", side=EmbedSide.document) for i in range(4)))
    assert all(len(r.vector) == EMBED_DIM for r in results)
    assert counts.encodes == 4
    assert counts.peak == 1
