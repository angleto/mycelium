# ADR-0116: A closed topic becomes a sediment, written by the agent that did the work and approved by a person

Status: Proposed (2026-12-07; task 3283dad0, project mycelium, epic 35614570,
design in note 3d45c2db part 2 point 9). Amends
[ADR-0039](0039-fungal-decomposition-pipeline.md) (its internal-model paths
are removed) and [ADR-0043](0043-human-gated-review-state-for-ai-generated-nodes.md)
(how a person approves a sediment). Relates to:
[ADR-0094](0094-how-an-idea-evolves.md) (the evolution of an idea, whose
lineage a sediment closes), [ADR-0102](0102-a-model-closes-work-it-did-not-author.md)
(a person's decision as a structured act), [ADR-0049](0049-working-memory-delegated-to-the-caller.md)
(what an agent keeps here and what it keeps itself).

This record decides when knowledge is distilled from the work, who writes
it, what it must contain, who makes it effective and how it comes back.

## Context

Nothing in Mycelium turns finished work into knowledge at a moment of the
work. Measured on 2026-12-04 in production (note 3d45c2db, part 1), and on
the code at 6f6c35d5:

| Measurement | Value |
|---|---|
| Garden loop | `garden_loop_enabled = False` by default; last health snapshot 2026-11-10 |
| Distillation candidates (`list_distillation_candidates`, inert or dormant notes) | 9, mostly noise: one pattern joined a shopping list and a deploy log |
| Notes whose linked work is all closed (`work_closed`, `services/note_inert.py`) | 30, every one a real topic |
| Task diaries | 22 of 30 Sep-Oct tasks have a long comment diary, about 2.25 times the description (task 17079f0a, 2026-11-26) |
| `prompt_version` in the Python sources | 0 occurrences (2026-11-18, and again at 6f6c35d5) |
| `distill_note` | already accepts `distilled_text` and `origin_model_id` from the caller; the result is born `proposed`, the source is untouched until approval |
| `distill_note`, `extract_cluster_pattern`, `synthesize_season` | still call `resolve_llm` for the workspace's own model when no text is passed (`services/decomposition.py:145,250,431`) |

Two things follow. The good signal already exists: a note whose work is
over is a topic someone finished, and the candidates computed from
inactivity are not. And the writer is wrong: summaries by the workspace's
deployed models were judged by Angelo and rejected (ADR-0043 amendment of
2026-11-12), and the memory boundary of 2026-11-23 (note d262bb22) keeps
autonomous internal generation off. The agent that has just done the work
has the whole context and the strongest model in the loop.

The boundary with Humus holds: Mycelium curates the person's material
(selects, orders, links, compacts, proposes); Humus produces propositions
one can believe or act on. A sediment is compaction of the person's work.
It asserts nothing the sources do not.

## Decision

### 1. The unit is a closed topic

A topic is the set of notes and tasks the caller names. It has no table of
its own: the sediment's links record it. A topic is closed in one of two
ways.

- **Explicitly.** The person says the topic is done in a session; the agent
  calls `topic_close`.
- **Offered.** A transition that leaves a note's linked work all closed
  (the `work_closed` fold of `services/note_inert.py`) answers with
  `topic_close_offered: [note ids]`. The server instructions tell the agent
  to distil it then, while it has the context. A task with a long diary and
  no note is offered the same way when it closes.

### 2. Two operations, one registry

Both are operations of the registry, on REST and MCP alike (ADR-0068).

- **`topic_material`** (read). Given notes and tasks, it returns what the
  agent must read: note bodies, task descriptions, comments, decisions and
  links. The limit is a read budget in characters. Each item is charged its
  own length, and the rest is reached by cursor, never truncated silently.
- **`topic_close`** (write). It takes the sediment and its provenance and,
  in one transaction, does three things:
  - it creates the sediment note;
  - it creates the tasks for the open points that do not exist yet;
  - it writes the links.

  It accepts an idempotency key, because it creates several rows and a
  retry must not double them.

### 3. Only the agent's model writes

The server calls no model on these paths. The text arrives in the call.
These internal paths are removed, which amends ADR-0039:
- the branches of `distill_note`, `extract_cluster_pattern` and
  `synthesize_season` that call `resolve_llm`;
- the revision labeller on Ollama (tasks 160c6565, ff2bc466).

The external path of `distill_note` stays, and it stops requiring the
`ai:generate` scope, since no server model runs on it.

### 4. The shape is fixed and checked

A sediment is a note with `humus_kind = 'sediment'` and four sections, in
this order:

1. **Decided**: what was decided, and why.
2. **Measured**: each figure with the revision or date it was measured at.
3. **Open**: each item is a reference to a task. An item with no task gets
   a task created by the same call.
4. **Evidence**: references to the notes, tasks and comments it rests on.

The server checks structure, not meaning:
- the four headings are present;
- every Open item resolves to a task the caller can read;
- every Evidence reference resolves.

Each source note gets a `hypha_of` link, and each source task a
note-task link of kind `derived_from`.

Provenance is required on every sediment:
- `origin_model_id`, namespaced `external:<id>`;
- `prompt_version`, the revision of the agent protocol the agent followed.

With both on the sediment, an approval or a rejection can be attributed to
what produced the text.

### 5. Born proposed, made effective by a person's act

A sediment is born `review_state = 'proposed'`, as every synthesis is since
2026-11-12. It stays proposed even when the person asked for it in the same
session. Asking for a summary is not vouching for it.

A person approves or rejects it with a structured act, the same kind
ADR-0102 introduced for a `wontfix` decision (`person_decisions`). The
person sees the sources beside it (ADR-0075), and the act is not read out
of a comment's text. Approval is the moment the sources become humus, as
`approve_node` does today.

### 6. How it comes back

Approved sediments of the project rank ahead of their sources in the
`whoami` recall and in search, but only after a measurement passes.

- **The measurement.** A pre-registered set of questions, each answerable
  from a closed topic. Each question is answered twice, once from the
  sediment and once from its sources, and the sediment must answer no
  worse.
- **If it fails.** The ranking setting stays off, and the sediment is
  still found like any note.

### 7. "To close" replaces the inactivity candidates

The notes list gains a "to close" filter, made of `work_closed` notes with
no sediment. The Today page (task dae41bb8) shows the same set. Each
entry has three actions:
- distil, which hands the topic to an agent;
- archive;
- keep as reference.

`list_distillation_candidates`, and the inactivity criterion behind it,
are retired.

## Consequences

- Before any code, §4 and §5 are proved in the theory, in the evolution
  slice next to ADR-0094's lineage (task 1b2ed8d2). The definitional model
  has no domain axiom, so no domain assumption is admitted without proof.
  Two properties are proved there:
  - after `topic_close`, every Open item resolves to a task;
  - no sequence of a model's operations makes a sediment effective.

  A proof that does not close amends this record before the code exists.
- An agent session ends a topic with one read and one write. The person
  approves with one act. The next session on the project finds the result.
- No path in this record calls the workspace's model. A test asserts it
  for each operation.
- A sediment is the material Humus will read when Mycelium becomes one of
  its sources. Its origin is "agent's model, approved by the person": the
  approval is a signal, not a new origin.
- The `garden_review_approve_on_decision` and
  `garden_review_reject_on_decision` routes still read a person's verdict
  out of comment text. ADR-0102 removed that pattern for `wontfix` because
  text parsing kept failing under attack, and the same class applies
  here. They move to the structured act in the same change.

### What this does not cover

- **Fidelity.** The server checks the shape, not whether the text is
  faithful to the sources or asserts something new. That is measured
  afterwards, by the fidelity evaluation of task 17737fcc:
  - a held-out window;
  - default "keep the current prompt";
  - a deterministic gate of zero changes to human writing.

  It is not prevented at write time.
- **Topics nobody closes.** A topic whose notes carry no task link, and
  that the person never declares closed, produces no offer. The "to close"
  filter reaches only linked work.
- **Lessons across projects.** Those are Humus's, not a sediment's.

## Alternatives rejected

- **The workspace's model writes the sediment, perhaps in the background.**
  Rejected on Angelo's judgement of the deployed models' summaries
  (2026-11-12), and on the boundary of 2026-11-23. A small model working
  without context writes exactly the summary the person does not want.
- **Candidates from inactivity, ranked by centrality.** This is what runs
  today, and it measured as noise (9 candidates, one pattern joining a
  shopping list and a deploy log). Inactivity says a note was left
  alone. It does not say its topic was finished.
- **A sediment requested in session is born approved.** Asking is not
  vouching. The approval is the only point where a person reads what the
  model wrote before it changes recall.
- **A `topics` table.** A topic has no life of its own beyond the
  sediment that closes it. A table would add state that nothing reads,
  and the sediment's links already record the set.
- **One operation for reading and writing.** The read is large, and it is
  paged under a budget. The write must be atomic and idempotent. Joined,
  a retry of the write would re-read, and a paged read could not belong to
  a transaction.
