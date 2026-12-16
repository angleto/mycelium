"""Measure where the write-time deduplication threshold sits (docs/adr/0123).

``memory.DEDUP_MIN_SIMILARITY`` is the cosine at or above which a memory
write updates an existing memory instead of inserting a second one. This
script produces the two measurements that number is read from, both
read-only and both reproducible from what is written here.

``docs-history`` (the measurement the constant cites): a public sample built
from this repository's own decision records, so anyone can rebuild it from a
commit. Paragraphs of ``docs/adr/*.md`` across every revision git holds are
paired into four classes, each the shape of a pair the deduplication must
merge or must keep apart:

- ``edit``: one paragraph in two consecutive revisions, differing by exactly
  one sentence (replaced, added or removed). The same memory, rewritten by a
  writer who knew one thing more: must merge.
- ``revision``: one paragraph in two consecutive revisions (sentence-level
  match ratio at least 0.5) differing by two sentences or more. Reported,
  not decided: the newer revision of one text is the same memory restated,
  and a cosine cannot tell it from an edit (measured: the two overlap).
- ``containment``: a paragraph against the whole section that contains it,
  at the named revision. Must stay two.
- ``neighbour``: two consecutive paragraphs of one section, at the named
  revision: two memories on one subject. Must stay two.

Pairs whose longer side exceeds 4 000 characters are left out, and each
class is sampled to its first ``--per-class`` pairs by content hash.

Each pair is embedded with the production embedder (``LocalEmbedder``,
bge-m3, the checkpoint pinned by ``--model-revision``), and the script
prints, per class, the count and the similarity quantiles, how many pairs sit
at or above each candidate threshold, and the ten highest pairs of every
class that must stay two (file, revision pair, paragraph heads). Texts are
the repository's, which is public; nothing from a workspace is read.

``db`` (the population the threshold acts on, to be run where the database
is): every free memory (``memory.is_free_memory``: not the index of a task, a
note part or a comment) with a stored embedding of the configured model,
paired within one workspace and one namespace, as the deduplication pairs
them. It runs in a READ ONLY transaction and prints counts per namespace and
every pair at or above ``--floor`` by id and similarity, never a text. Run it
in the backend pod, where the database is reached by the role the
deployment already holds:

    kubectl -n <namespace> exec -i deploy/<backend> -- \\
      python - db --floor 0.9 < scripts/measure_dedup_threshold.py

    uv run python scripts/measure_dedup_threshold.py docs-history --rev HEAD
"""

from __future__ import annotations

import argparse
import asyncio
import difflib
import hashlib
import itertools
import re
import statistics
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

_REPO = Path(__file__).resolve().parents[1]
_ADR_DIR = "docs/adr"
_MIN_PARAGRAPH_CHARS = 200
# A pair whose longer side exceeds this is left out: a text that long is a
# document rather than a memory, and it costs most of the run on a CPU.
_MAX_PAIR_CHARS = 4000
_THRESHOLDS = (0.94, 0.95, 0.96, 0.97, 0.98, 0.99)
_SENTENCE = re.compile(r"(?<=[.!?])\s+(?=[A-Z`(*\"'])")


@dataclass(frozen=True)
class Pair:
    klass: str
    where: str
    a: str
    b: str


def _git(*args: str) -> str:
    return subprocess.run(  # noqa: S603  -- argv list, no shell; args are git refs and paths
        ["git", *args],  # noqa: S607  -- git from PATH, as every script here runs it
        cwd=_REPO,
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def _paragraphs(markdown: str) -> list[tuple[str, str]]:
    """``(section heading, paragraph)`` for every prose paragraph long enough
    to be a memory: not a heading, a fenced block, a table or a list of
    links."""
    out: list[tuple[str, str]] = []
    heading = ""
    in_fence = False
    for block in re.split(r"\n\s*\n", markdown):
        stripped = block.strip()
        if stripped.count("```") % 2 == 1:
            in_fence = not in_fence
            continue
        if in_fence or not stripped or stripped.startswith("```"):
            continue
        if stripped.startswith("#"):
            heading = stripped.splitlines()[0]
            continue
        if stripped.startswith("|") or len(stripped) < _MIN_PARAGRAPH_CHARS:
            continue
        out.append((heading, " ".join(stripped.split())))
    return out


def _sentences(paragraph: str) -> list[str]:
    return [s for s in _SENTENCE.split(paragraph) if s]


def _changed_sentences(old: list[str], new: list[str]) -> int:
    """Sentences replaced, added or removed between two versions, counting a
    replacement once."""
    changed = 0
    matcher = difflib.SequenceMatcher(a=old, b=new, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag != "equal":
            changed += max(i2 - i1, j2 - j1)
    return changed


def _key(*parts: str) -> str:
    return hashlib.sha256("\x00".join(parts).encode()).hexdigest()


def docs_history_pairs(rev: str, per_class: int) -> list[Pair]:
    pairs: dict[str, dict[str, Pair]] = {
        k: {} for k in ("edit", "revision", "containment", "neighbour")
    }
    files = sorted(_git("ls-tree", "--name-only", rev, f"{_ADR_DIR}/").split())
    for path in files:
        if not path.endswith(".md"):
            continue
        commits = _git("log", "--format=%H", "--reverse", rev, "--", path).split()
        texts = [(c, _git("show", f"{c}:{path}")) for c in commits]
        for (c_old, t_old), (c_new, t_new) in itertools.pairwise(texts):
            old = [p for _, p in _paragraphs(t_old)]
            new = [p for _, p in _paragraphs(t_new)]
            old_set = set(old)
            for p_new in new:
                if p_new in old_set:
                    continue
                s_new = _sentences(p_new)
                best, best_ratio = None, 0.0
                for p_old in old:
                    ratio = difflib.SequenceMatcher(
                        a=_sentences(p_old), b=s_new, autojunk=False
                    ).ratio()
                    if ratio > best_ratio:
                        best, best_ratio = p_old, ratio
                if best is None:
                    continue
                changed = _changed_sentences(_sentences(best), s_new)
                where = f"{path} {c_old[:8]}..{c_new[:8]}"
                if changed == 1 and best_ratio > 0:
                    pairs["edit"][_key(best, p_new)] = Pair("edit", where, best, p_new)
                elif changed >= 2 and best_ratio >= 0.5:
                    pairs["revision"][_key(best, p_new)] = Pair("revision", where, best, p_new)
        head = _git("show", f"{rev}:{path}")
        sections: dict[str, list[str]] = {}
        for heading, para in _paragraphs(head):
            sections.setdefault(heading, []).append(para)
        for heading, paras in sections.items():
            where = f"{path} {rev} {heading[:40]}"
            if len(paras) >= 3:
                whole = "\n\n".join(paras)
                for p in paras:
                    pairs["containment"][_key(p, whole)] = Pair("containment", where, p, whole)
            for a, b in itertools.pairwise(paras):
                pairs["neighbour"][_key(a, b)] = Pair("neighbour", where, a, b)
    for klass in pairs.values():
        for k in [k for k, p in klass.items() if max(len(p.a), len(p.b)) > _MAX_PAIR_CHARS]:
            del klass[k]
    chosen: list[Pair] = []
    for klass in pairs.values():
        # Deterministic sample: the first ``per_class`` by content hash.
        chosen.extend(klass[k] for k in sorted(klass)[:per_class])
    return chosen


async def _embed(texts: list[str], model_revision: str) -> dict[str, list[float]]:
    from mycelium_core.embedder import EmbedSide, LocalEmbedder

    unique = sorted(set(texts))
    results = await LocalEmbedder("BAAI/bge-m3", revision=model_revision).embed_batch(
        unique, side=EmbedSide.document
    )
    return {t: r.vector for t, r in zip(unique, results, strict=True)}


def _cos(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b, strict=True))


async def docs_history(rev: str, per_class: int, model_revision: str) -> int:
    resolved = _git("rev-parse", rev).strip()
    pairs = docs_history_pairs(resolved, per_class)
    print(f"{len(pairs)} pairs built, embedding", file=sys.stderr, flush=True)
    vectors = await _embed([t for p in pairs for t in (p.a, p.b)], model_revision)
    print(f"revision {resolved}, model BAAI/bge-m3@{model_revision}, {len(pairs)} pairs")
    by_class: dict[str, list[tuple[float, Pair]]] = {}
    for p in pairs:
        by_class.setdefault(p.klass, []).append((_cos(vectors[p.a], vectors[p.b]), p))
    header = "class        n    min    p05    p50    p95    max  " + "  ".join(
        f">={t:.2f}" for t in _THRESHOLDS
    )
    print(header)
    for klass in ("edit", "revision", "containment", "neighbour"):
        rows = sorted(s for s, _ in by_class.get(klass, []))
        if not rows:
            print(f"{klass:<11} 0")
            continue
        q = statistics.quantiles(rows, n=20, method="inclusive") if len(rows) > 1 else rows * 19
        counts = "  ".join(f"{sum(1 for s in rows if s >= t):>6}" for t in _THRESHOLDS)
        print(
            f"{klass:<11} {len(rows):>4} {rows[0]:.4f} {q[0]:.4f} {statistics.median(rows):.4f}"
            f" {q[-1]:.4f} {rows[-1]:.4f}  {counts}"
        )
    for klass in ("revision", "containment", "neighbour", "edit"):
        ranked = sorted(by_class.get(klass, []), key=lambda r: -r[0])
        shown = ranked[:10] if klass != "edit" else ranked[::-1][:10]
        label = "highest" if klass != "edit" else "lowest"
        print(f"\n{label} {klass} pairs:")
        for sim, p in shown:
            print(f"  {sim:.4f}  {p.where}  {p.a[:60]!r} | {p.b[:60]!r}")
    return 0


async def db(floor: float, model_id: str | None = None) -> int:
    from sqlalchemy import func, select
    from sqlalchemy import text as sa_text
    from sqlalchemy.orm import aliased

    from mycelium_core.config import get_settings
    from mycelium_core.db import admin_session, tenant_session
    from mycelium_core.models.membership import Membership, Role
    from mycelium_core.models.memory_blob import MemoryBlob
    from mycelium_core.services.memory import is_free_memory

    model_id = model_id or get_settings().embed_model
    # memory_blobs is read under row-level security, so each workspace is
    # read as its owner, the way scripts/memory_merge_duplicate.py finds one.
    async with admin_session() as s:
        rows = (
            await s.execute(
                select(Membership.org_id, Membership.user_id)
                .where(Membership.role == Role.owner)
                .order_by(Membership.org_id, Membership.user_id)
            )
        ).all()
    first_owner: dict[object, object] = {}
    for org, user in rows:
        first_owner.setdefault(org, user)
    owners = list(first_owner.items())
    counts: dict[str, int] = {}
    pairs: list[tuple[float, str, object, object]] = []
    pair_total = 0
    for org_id, owner in owners:
        async with tenant_session(str(org_id), str(owner)) as s:
            await s.execute(sa_text("SET TRANSACTION READ ONLY"))
            free = (
                select(MemoryBlob.id, MemoryBlob.org_id, MemoryBlob.namespace, MemoryBlob.embedding)
                .where(
                    MemoryBlob.org_id == org_id,
                    MemoryBlob.embedding.is_not(None),
                    MemoryBlob.model_id == model_id,
                    is_free_memory(),
                )
                .subquery()
            )
            for namespace, n in (
                await s.execute(select(free.c.namespace, func.count()).group_by(free.c.namespace))
            ).all():
                counts[namespace] = counts.get(namespace, 0) + int(n)
                pair_total += int(n) * (int(n) - 1) // 2
            a, b = aliased(free), aliased(free)
            sim = -a.c.embedding.max_inner_product(b.c.embedding)
            for namespace, id_a, id_b, value in (
                await s.execute(
                    select(a.c.namespace, a.c.id, b.c.id, sim).where(
                        a.c.namespace == b.c.namespace, a.c.id < b.c.id, sim >= floor
                    )
                )
            ).all():
                pairs.append((float(value), namespace, id_a, id_b))
            await s.rollback()
    print(f"model {model_id}; {len(owners)} workspaces; free memories per namespace:")
    for namespace in sorted(counts):
        print(f"  {namespace}: {counts[namespace]}")
    print(f"pairs at or above {floor}: {len(pairs)} of {pair_total} pairs")
    for value, namespace, id_a, id_b in sorted(pairs, key=lambda r: (-r[0], str(r[2]))):
        print(f"  {value:.4f}  {namespace}  {id_a}  {id_b}")
    return 0


def main(argv: list[str]) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="mode", required=True)
    h = sub.add_parser("docs-history")
    h.add_argument("--rev", default="HEAD")
    h.add_argument("--per-class", type=int, default=300)
    h.add_argument("--model-revision", default="5617a9f61b028005a4858fdac845db406aefb181")
    d = sub.add_parser("db")
    d.add_argument("--floor", type=float, default=0.9)
    d.add_argument("--model", default=None, help="Default: the deployment's embed model.")
    a = p.parse_args(argv)
    if a.mode == "docs-history":
        return asyncio.run(docs_history(a.rev, a.per_class, a.model_revision))
    return asyncio.run(db(a.floor, a.model))


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
