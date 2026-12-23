"""Measure the router of inbound connectors (docs/adr/0107) on one workspace.

The thresholds in ``mycelium_core.services.ingest_routing.CALIBRATIONS`` are
measured with this script, and re-measured with it whenever the vectors, the
centroid or the corpus change. It reproduces what the router computes, with
the router's own pieces: the head chunk of each part (``HEAD_CHUNKS``, cut by
``chunker.pick_chunker(namespace="note")`` from the text
``note_search.render_part_for_search`` indexes), the note vector as the
normalised mean of those chunks' vectors, a project's centroid as the mean of
its notes' vectors with at least ``MIN_NOTES`` of them, the cosine as the
score, and ``ingest_routing.decide`` for the decision.

Three steps, each writing what the next one reads:

``embed``
    From a notes file (a JSON list as the notes API returns them: ``id``,
    ``kind``, ``title``, ``tags`` as ``[kind, name, id]`` triples, ``parts`` with
    ``title`` and ``body``), chunk and embed with the production embedder,
    ``LocalEmbedder``, at the window it runs with
    (``embedder_max_seq_tokens``). Needs the ``local-embedder`` extra::

        uv run --extra local-embedder python scripts/eval_ingest_routing.py \\
            embed --notes notes.json --out run/

``export``
    Instead of ``embed``: read the vectors production already stores, for one
    workspace, in a READ ONLY transaction (nothing is written)::

        uv run python scripts/eval_ingest_routing.py export \\
            --database-url postgresql+psycopg://... --org <uuid> --out run/

``evaluate``
    Leave-one-out over every note with a project: each note is scored against
    centroids built without it, as the router scores a new note against the
    notes already there. Reports the shipped thresholds' coverage and
    precision with a 95% Wilson interval; the pair of thresholds a sweep
    would choose; the same choice made on one half of the notes and measured
    on the other, over 20 random splits each way; and the prediction for the
    notes named with ``--show``::

        uv run python scripts/eval_ingest_routing.py evaluate --run run/ \\
            --fallback-project General --show 949d00a5 b4e0215b

The truth is the project each note is in when exported. A move counts only
when ``decide`` would move the note: above both thresholds and not into the
fallback project named with ``--fallback-project`` (where the connector put
it). Every project counts as allowed, which is the widest a connector can be.

What it does not measure: the labels' own quality (a note filed in the wrong
project is a wrong truth), several workspaces, and notes the router itself
placed (none existed when the thresholds were measured; the router leaves
them out of its centroids, and so does this script, since they are not in a
corpus exported before routing was switched on).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import uuid
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from mycelium_core.models.ingest_connector import RoutingState
from mycelium_core.services import ingest_routing as routing

_META = "notes.json"
_VECTORS = "vectors.npz"


# --- the corpus ------------------------------------------------------------------


@dataclass
class Corpus:
    """One row per note; ``vectors`` holds the head chunks' vectors and
    ``owner`` the index of the note each belongs to."""

    notes: list[dict[str, Any]]
    vectors: np.ndarray
    owner: np.ndarray
    model_id: str

    def save(self, out: Path) -> None:
        out.mkdir(parents=True, exist_ok=True)
        (out / _META).write_text(json.dumps({"model_id": self.model_id, "notes": self.notes}))
        np.savez_compressed(out / _VECTORS, vectors=self.vectors, owner=self.owner)

    @classmethod
    def load(cls, run: Path) -> Corpus:
        meta = json.loads((run / _META).read_text())
        arrays = np.load(run / _VECTORS)
        return cls(meta["notes"], arrays["vectors"], arrays["owner"], meta["model_id"])


def _project(note: dict[str, Any]) -> tuple[str, str] | None:
    for kind, name, tag_id in note.get("tags", []):
        if kind == "project":
            return str(tag_id), str(name)
    return None


def head_chunks(parts: list[dict[str, Any]], note_title: str | None = None) -> list[str]:
    """The texts the router reads for a note: the first ``HEAD_CHUNKS``
    chunks of every part, cut as the indexer cuts them, the note's title with
    the first part as the indexer puts it."""
    from mycelium_core.models.note_part import NotePart
    from mycelium_core.services.chunker import pick_chunker
    from mycelium_core.services.note_search import render_part_for_search

    out: list[str] = []
    for i, p in enumerate(parts):
        part = NotePart(title=p.get("title"), body=p.get("body") or "")
        text = render_part_for_search(part, note_title if i == 0 else None)
        if not text:
            continue
        for chunk in pick_chunker(namespace="note", text=text).chunks(text):
            if chunk.index < routing.HEAD_CHUNKS:
                out.append(chunk.text)
    return out


async def _embed(raw: list[dict[str, Any]], out: Path) -> None:
    from mycelium_core.embedder import EmbedSide, LocalEmbedder

    notes: list[dict[str, Any]] = []
    texts: list[str] = []
    owner: list[int] = []
    for i, n in enumerate(raw):
        project = _project(n)
        notes.append({"id": n["id"], "kind": n.get("kind"), "project": project})
        for t in head_chunks(n.get("parts", []), n.get("title")):
            texts.append(t)
            owner.append(i)
    embedder = LocalEmbedder()
    results = await embedder.embed_batch(texts, side=EmbedSide.document)
    model_ids = {r.model_id for r in results}
    if len(model_ids) != 1:
        raise SystemExit(f"expected one model, got {sorted(model_ids)}")
    Corpus(
        notes,
        np.asarray([r.vector for r in results], dtype=np.float32),
        np.asarray(owner, dtype=np.int32),
        model_ids.pop(),
    ).save(out)


_EXPORT_SQL = """
SELECT n.id, n.kind, t.id, t.name, p.chunk_index, b.embedding::text
  FROM notes n
  JOIN note_part_index_pointer p ON p.note_id = n.id AND p.org_id = n.org_id
  JOIN memory_blobs b ON b.id = p.blob_id AND b.org_id = p.org_id
  LEFT JOIN note_tags nt ON nt.note_id = n.id
       AND nt.tag_id IN (SELECT id FROM tags WHERE kind = 'project' AND org_id = n.org_id)
  LEFT JOIN tags t ON t.id = nt.tag_id
 WHERE n.org_id = :org
   AND n.deleted_at IS NULL
   AND p.chunk_index < :head
   AND b.embedding IS NOT NULL
   AND b.model_id = :model
 ORDER BY n.id
"""


def _export(database_url: str, org: uuid.UUID, model_id: str, out: Path) -> None:
    from sqlalchemy import create_engine, text

    engine = create_engine(database_url)
    notes: list[dict[str, Any]] = []
    index: dict[str, int] = {}
    vectors: list[list[float]] = []
    owner: list[int] = []
    with engine.connect() as conn:
        conn.execute(text("SET TRANSACTION READ ONLY"))
        rows = conn.execute(
            text(_EXPORT_SQL), {"org": org, "head": routing.HEAD_CHUNKS, "model": model_id}
        )
        for note_id, kind, tag_id, tag_name, _chunk, emb in rows:
            key = str(note_id)
            if key not in index:
                index[key] = len(notes)
                project = (str(tag_id), str(tag_name)) if tag_id is not None else None
                notes.append({"id": key, "kind": str(kind), "project": project})
            vectors.append(json.loads(emb))
            owner.append(index[key])
        conn.rollback()
    Corpus(
        notes,
        np.asarray(vectors, dtype=np.float32),
        np.asarray(owner, dtype=np.int32),
        model_id,
    ).save(out)


# --- the router, on arrays --------------------------------------------------------


def note_vectors(c: Corpus) -> tuple[np.ndarray, np.ndarray]:
    """Each note's vector (normalised mean of its head chunks) and whether
    it has one."""
    dim = c.vectors.shape[1]
    out = np.zeros((len(c.notes), dim), dtype=np.float64)
    has = np.zeros(len(c.notes), dtype=bool)
    for i in range(len(c.notes)):
        rows = c.vectors[c.owner == i]
        if len(rows):
            v = rows.astype(np.float64).mean(0)
            out[i] = v / np.linalg.norm(v)
            has[i] = True
    return out, has


@dataclass(frozen=True)
class Outcome:
    """One labelled note, scored leave-one-out: its truth and the two best
    candidates, which is all ``decide`` reads."""

    index: int
    truth: uuid.UUID
    top: tuple[routing.Candidate, ...]


def leave_one_out(c: Corpus) -> list[Outcome]:
    v, has = note_vectors(c)
    labels = [uuid.UUID(n["project"][0]) if n["project"] else None for n in c.notes]
    members: dict[uuid.UUID, list[int]] = defaultdict(list)
    for i, label in enumerate(labels):
        if label is not None and has[i]:
            members[label].append(i)
    sums = {p: v[idx].sum(0) for p, idx in members.items()}
    out: list[Outcome] = []
    for i, truth in enumerate(labels):
        if truth is None or not has[i]:
            continue
        cands: list[routing.Candidate] = []
        for p, idx in members.items():
            own = p == truth
            n = len(idx) - (1 if own else 0)
            if n < routing.MIN_NOTES:
                continue
            centroid = (sums[p] - v[i]) / n if own else sums[p] / n
            score = float(centroid @ v[i] / np.linalg.norm(centroid))
            cands.append(routing.Candidate(p, score, n))
        cands.sort(key=lambda k: (-k.score, str(k.project_id)))
        out.append(Outcome(i, truth, tuple(cands[:2])))
    return out


def decision(
    o: Outcome, calibration: routing.Calibration, fallback: uuid.UUID | None
) -> routing.Decision:
    """The shipped rule, with every project allowed."""
    return routing.decide(
        o.top,
        calibration=calibration,
        allowed=frozenset(k.project_id for k in o.top),
        fallback_project_id=fallback,
    )


def tally(
    outcomes: list[Outcome], calibration: routing.Calibration, fallback: uuid.UUID | None
) -> tuple[int, int]:
    """Moves, and moves into the note's own project."""
    moves = right = 0
    for o in outcomes:
        d = decision(o, calibration, fallback)
        if d.state is RoutingState.routed:
            moves += 1
            right += d.suggested_project_id == o.truth
    return moves, right


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if n == 0:
        return (math.nan, math.nan)
    p = k / n
    d = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / d
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return (round(centre - half, 3), round(centre + half, 3))


_SCORES = [round(0.50 + 0.01 * i, 3) for i in range(40)]
_MARGINS = [round(0.005 * i, 3) for i in range(40)]


def choose(
    outcomes: list[Outcome],
    model_id: str,
    fallback: uuid.UUID | None,
    target: float,
    min_moves: int = 10,
) -> routing.Calibration | None:
    """The pair of thresholds with the most moves whose precision on
    ``outcomes`` reaches ``target``."""
    best: tuple[routing.Calibration, int] | None = None
    for s in _SCORES:
        for m in _MARGINS:
            cal = routing.Calibration(model_id, min_score=s, min_margin=m)
            moves, right = tally(outcomes, cal, fallback)
            if moves < min_moves or right / moves < target:
                continue
            if best is None or moves > best[1]:
                best = (cal, moves)
    return best[0] if best else None


def held_out(
    outcomes: list[Outcome],
    model_id: str,
    fallback: uuid.UUID | None,
    target: float,
    splits: int = 20,
    seed: int = 7,
) -> dict[str, Any]:
    """Thresholds chosen on one half of the notes and measured on the other,
    both ways, over ``splits`` random halvings. The interval is the pooled
    count's, which is narrower than one fold's: the folds share notes."""
    rng = np.random.default_rng(seed)
    total = moves = right = 0
    picks: list[routing.Calibration] = []
    for _ in range(splits):
        perm = rng.permutation(len(outcomes))
        half = len(outcomes) // 2
        for a, b in ((perm[:half], perm[half:]), (perm[half:], perm[:half])):
            pick = choose([outcomes[i] for i in a], model_id, fallback, target)
            if pick is None:
                continue
            picks.append(pick)
            test = [outcomes[i] for i in b]
            mv, rt = tally(test, pick, fallback)
            total += len(test)
            moves += mv
            right += rt
    folds = len(picks)
    one_fold = (round(right / folds), round(moves / folds)) if folds else (0, 0)
    return {
        "target": target,
        "folds_with_a_choice": folds,
        "coverage": round(moves / total, 3) if total else None,
        "precision": round(right / moves, 3) if moves else None,
        "wilson_at_one_fold_size": wilson(*one_fold),
        "median_min_score": float(np.median([p.min_score for p in picks])) if picks else None,
        "median_min_margin": float(np.median([p.min_margin for p in picks])) if picks else None,
    }


def _summary(
    outcomes: list[Outcome], cal: routing.Calibration, fallback: uuid.UUID | None
) -> dict[str, Any]:
    moves, right = tally(outcomes, cal, fallback)
    return {
        "min_score": cal.min_score,
        "min_margin": cal.min_margin,
        "moves": moves,
        "right": right,
        "coverage": round(moves / len(outcomes), 3),
        "precision": round(right / moves, 3) if moves else None,
        "wilson": wilson(right, moves),
    }


def _evaluate(args: argparse.Namespace) -> None:
    c = Corpus.load(args.run)
    shipped = routing.CALIBRATIONS.get(c.model_id)
    if shipped is None:
        raise SystemExit(f"no calibration for {c.model_id}: the router would not read these")
    names = {uuid.UUID(n["project"][0]): n["project"][1] for n in c.notes if n["project"]}
    fallback = next((p for p, name in names.items() if name == args.fallback_project), None)
    if args.fallback_project and fallback is None:
        raise SystemExit(f"no project named {args.fallback_project!r}")
    outcomes = leave_one_out(c)
    top1 = sum(bool(o.top) and o.top[0].project_id == o.truth for o in outcomes)
    report: dict[str, Any] = {
        "model_id": c.model_id,
        "notes": len(c.notes),
        "labelled_with_vector": len(outcomes),
        "fallback": args.fallback_project,
        "top1": round(top1 / len(outcomes), 3),
        "top1_wilson": wilson(top1, len(outcomes)),
        "shipped": _summary(outcomes, shipped, fallback),
        "chosen_in_sample": {},
        "held_out": [],
    }
    for target in args.targets:
        pick = choose(outcomes, c.model_id, fallback, target)
        report["chosen_in_sample"][str(target)] = (
            _summary(outcomes, pick, fallback) if pick else None
        )
        report["held_out"].append(held_out(outcomes, c.model_id, fallback, target))
    shown = []
    for o in outcomes:
        note = c.notes[o.index]
        if not any(note["id"].startswith(prefix) for prefix in args.show):
            continue
        d = decision(o, shipped, fallback)
        shown.append(
            {
                "id": note["id"],
                "kind": note["kind"],
                "truth": names.get(o.truth),
                "best": names.get(o.top[0].project_id) if o.top else None,
                "score": round(d.score, 4) if d.score is not None else None,
                "margin": round(d.margin, 4) if d.margin is not None else None,
                "decision": d.state.value,
                "reason": d.reason.value,
            }
        )
    report["shown"] = shown
    print(json.dumps(report, indent=2))


def main() -> None:
    ap = argparse.ArgumentParser(description="Measure the inbound connector router.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    e = sub.add_parser("embed", help="chunk and embed a notes file with the production embedder")
    e.add_argument("--notes", type=Path, required=True)
    e.add_argument("--out", type=Path, required=True)
    x = sub.add_parser("export", help="read the stored vectors of one workspace, read only")
    x.add_argument("--database-url", required=True)
    x.add_argument("--org", type=uuid.UUID, required=True)
    x.add_argument("--model-id", default=next(iter(routing.CALIBRATIONS)))
    x.add_argument("--out", type=Path, required=True)
    v = sub.add_parser("evaluate", help="leave-one-out over an embedded or exported run")
    v.add_argument("--run", type=Path, required=True)
    v.add_argument("--fallback-project", default=None, help="name of the connector's fallback")
    v.add_argument("--targets", type=float, nargs="+", default=[0.90, 0.95])
    v.add_argument("--show", nargs="*", default=[], help="note id prefixes to print")
    args = ap.parse_args()
    if args.cmd == "embed":
        asyncio.run(_embed(json.loads(args.notes.read_text()), args.out))
    elif args.cmd == "export":
        _export(args.database_url, args.org, args.model_id, args.out)
    else:
        _evaluate(args)


if __name__ == "__main__":
    main()
