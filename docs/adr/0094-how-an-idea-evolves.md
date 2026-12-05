# ADR-0094: How an idea evolves: two planes and a bridge, a typed temporal graph, and stage, trajectory and fitness computed from it

Status: Accepted in principle (2026-12-04: Angelo approved the map of relations
in note 3d45c2db part 12 and asked for a mathematical formalisation). The
definitions below are proposed until the first implementation measures them.
Supersedes: ADR-0029 D2 (maturity as recency of edits). Revises: ADR-0040 D3
(restores "is part of" as a relation distinct from "derives from"). Keeps
ADR-0029's stage names and its rule that a person's move wins.
Relates to: ADR-0077 (one way to connect two things), ADR-0004 (subtasks and
dependencies), ADR-0073 (written references), ADR-0043 (what a model writes is
a proposal), the Humus boundary (note d262bb22: a proposition with its
evidence belongs to Humus).

This record decides what it means for an idea to evolve in Mycelium. A person,
or the agent writing, only connects things: ideas to ideas, ideas to tasks,
tasks to tasks. Everything else (the stage of an idea, the trajectory of a line
of thought, which ideas compete and which converge, how fertile an idea has
been) is a function of those connections and of the events that wrote them,
computed and never set by hand.

## Context

ADR-0029 D2 made maturity a function of the recency of edits. Measured in
production on 2026-12-04:

| Measure | Value |
|---|---|
| Maturity of the notes | over 200 `seed`, 1 `growing`, 2 `mature`, 0 `dormant`, 0 `transplanted` |
| Recent notes (200) with more than one version | 31 |
| Recent notes (200) linked to any task | 68 |
| Typed links among the eight notes of the Humus plan chain (1 to 3 Dec) | 0 |
| Tasks of the humus project updated between 1 and 3 Dec, while those eight notes were written after benches, a diagnosis and a build | 0 of 8 |
| Relation for "is part of" between notes | none: ADR-0040 D3 folded `atom_of` into `hypha_of` ("derives from") |

The person's account of how they work (2026-12-04) fixes what the model must
express:

- An idea is improved in place, and its versions are the same idea. A new note
  is a radically different idea, not a variant.
- A note can grow out of a note: the mycelium spreads.
- A task grows out of an idea as a mushroom out of hyphae, and the result of a
  task is a new idea, as spores become new hyphae.
- A task breaks into a cluster of smaller tasks, and tasks have an order and a
  grouping: task management needs these whatever the metaphor says.
- Things can belong together without resembling each other: an engine, a tin
  box and an armchair make a car.
- Whether two ideas are similar or opposite has to be understood, and it is not
  the same as whether one comes from the other.

The last point is the one a pairwise measure cannot meet. Similar and opposite
are relative to a question (an electric motor and a combustion engine are
opposite answers to "how is the car driven", similar answers to "what fills
the bonnet"), and complementary is relative to a purpose (an engine and an
armchair share nothing until the purpose is carrying people). The link
proposer of the garden compares pairs with no question and no purpose, which is
the root of the noise measured in task e4eb9104.

## Decision

### 1. The objects

Let `N` be the notes and `T` the tasks of a workspace, `V = N ∪ T`, and let
`τ(v)` be the creation time of `v`. Every write is an event `e = (t_e, rule,
items)`. The state at time `t` is the typed graph `G_t` obtained by applying,
in order, every event with `t_e ≤ t`. **Evolution is this sequence**: the
workspace is a typed graph rewritten by a small grammar of rules (point 3), and
every indicator below is a function `f(G_t)`, so its history is the series
`t ↦ f(G_t)`, recomputable for any past instant from the event log.

### 2. The relations, on two planes and a bridge

| Symbol | Relation, direction from the later thing to its origin | Plane |
|---|---|---|
| `D ⊆ N×N` | note `a` derives from note `b` (the mycelium spreads) | ideas |
| `S ⊆ N×N` | note `a` supersedes note `b` | ideas |
| `P` | `w` is a whole and `parts(w) ⊆ N` are its parts; `w` is a note (a system) or a task | ideas |
| `Π ⊆ N×N×A×{+,−}` | notes `a` and `b` answer the anchor `q ∈ A ⊆ N ∪ T` alike (`+`) or opposite (`−`) | ideas |
| `F ⊆ T×N` | task `t` was born from note `n` (fruiting) | bridge |
| `R ⊆ N×T` | note `n` is a result of task `t` (spores) | bridge |
| `W ⊆ T×N` | task `t` works on note `n` | bridge |
| `C ⊆ T×T` | task `a` is a subtask of task `b` (the cluster) | work |
| `O ⊆ T×T` | task `a` comes after task `b` (dependency, with its lag) | work |
| `X ⊆ N×N` | a person judged notes `a` and `b` distinct: neither the same idea nor connected (symmetric) | ideas |

`related` stays as a loose affinity: it enters the centrality of the dominant
ideas (point 6) and none of the genealogical computations. `X` is a judgement,
not a connection: it enters no computation and only stops a pair from being
proposed again (point 5).

**Genealogy** is the directed graph `Γ = (V, D ∪ S ∪ F ∪ R ∪ C)`. It must be
acyclic: a write that would close a cycle is refused. `W` is not genealogy (a
task that works on a note grows that note, it is not its origin) and `O` is not
genealogy (an order is not a descent; letting it in would fuse unrelated ideas
through one dependency chain). A cluster is one fruit: `Γ̂` is `Γ` with every
subtask tree contracted to its root, and generations are counted on `Γ̂`.

Most of this exists. What is new: `P` (restored, revising ADR-0040 D3), the
anchor of `Π` (today `contradicts` has none, and alike has no relation at all),
and the rule that `D`, `F` and `R` are written when the work happens (point 5).

### 3. The grammar of events

Each write is exactly one rule, and each rule is a rewrite of `G`:

| Rule | Rewrite | Metaphor |
|---|---|---|
| germinate | add an isolated note | a spore lands |
| grow | add a version to a note or a part | the hypha thickens |
| spread | add `(a,b) ∈ D` with `a` new | the mycelium spreads |
| fruit | add a task `t` and `(t,n) ∈ F` | a mushroom |
| split | add `(a,b) ∈ C` | the cluster |
| order | add `(a,b) ∈ O` | (none: task management) |
| sporulate | add `(n,t) ∈ R` | spores become hyphae |
| fuse | add `n` to `parts(w)` | anastomosis |
| compare | add `(a,b,q,σ) ∈ Π` | two hyphae meet in one niche |
| supersede | add `(a,b) ∈ S` | the new form replaces the old |
| close | a task reaches a terminal state, or a sediment is approved | the fruit is spent |

### 4. What is computed

**Head and line.** A head is a note or an open task with no successor in
`Γ`. The line of a head `h` is `L(h) = {h} ∪ anc_Γ(h)`, its ancestors, as a
lineage is in phylogenetics: lines overlap where they share ancestors. A line
has no table, no name and no editor. A first draft took weakly connected
components instead; simulated (note 8f161866 part 6), the largest component
held 39 to 72% of all items even without epics, because work concentrates on
what is already being worked, while the largest line held 1 to 2%.

**Vitality.** For an item `v`, `λ_v(t) = Σ exp(−(t − t_e)/κ)` over the grow,
spread, fruit, sporulate, fuse and compare events touching `v`, and over the
state changes of the open tasks in `F⁻¹(v) ∪ W⁻¹(v)`. `κ` and a threshold `ε`
are per workspace, with defaults chosen so that a single event keeps an item
active for 14 days and calibrated on the corpus in the first implementation.
Recency (ADR-0029) is the special case of one event. A part edit counts, which
`updated_at` never did.

**Stage** of a note `n`, in this order, the first that holds:

| Stage | Condition |
|---|---|
| pinned | a person set the stage: it stays until they unpin it |
| `transplanted` | some `(a,n) ∈ S`, or `n` was merged |
| `mature` | some later note continues it, `(a,n) ∈ D` or `n →F t →R a`; or its line closed with an approved sediment |
| `growing` | an open task in `F⁻¹(n) ∪ W⁻¹(n)`, or `λ_n(t) ≥ ε` |
| `dormant` | it was worked at least once (a version written after its creation by anyone but the task that produced it, a task born from it or working on it) and stopped: an idea left half way |
| `seed` | never worked: it waits, as a seed bank does; a result note nobody took up is a spore and waits too |

A first draft made any note untouched for 60 days dormant; simulated, 405 of
545 notes came out dormant, mixing interrupted ideas with captures that were
never started. With the rule above, 57. The kanban shows the heads that are
not seeds: 52 cards for 545 simulated notes.

**Trajectory.** On the acyclic `Γ̂` directed from origin to descendant, the
search path count of an edge is the number of source-to-sink paths through it;
the main path of a line follows the edges of highest count. It is the line
along which the idea became what it is.

**Keystone.** The item of highest PageRank on `Γ̂` directed from descendant to
origin: the step most of the line rests on, the one to read first.

**Foundation and solidity.** An idea that stopped changing is not abandoned
when others build on it: it stays `mature`, which ranks before `dormant` (on
the real corpus 12 of the 15 mature notes are quiet). How much rests on it is
`fond(v)`, the number of items `v` dominates in `Γ`: every line reaching them
passes through `v`, so they are what would fall with it. It is not the number
of descendants, since a descendant with an independent second origin does not
fall. Measured: the founding manifesto note dominates 11 of its 12
descendants. Its solidity is the number of verifications it passed: tasks
born from `v` closed with a result compared `+` to `v`. A `−` on a
foundation changes no stage; it marks everything `v` dominates for review.
Superseding is for a form valid nowhere any more: an idea that became the
limit case of a newer one (Newton under relativity) stays, compared with it
on different anchors.

**Fitness.** `Φ(v) = Σ_{u ∈ {v} ∪ desc(v)} γ^{g(v,u)} · o(u)`, where `g` is the
number of generations on `Γ̂`, `γ = 1/2`, and `o(u) = 1` when `u` is a task
closed with a result (`R⁻¹(u) ≠ ∅`) or a note approved as a sediment, else 0.
An idea is fertile when what grew from it reached outcomes. `v` itself counts,
so an idea that closes its problem without descendants is a success, which is
where the biological analogy (no offspring, no fitness) would mislead.

**Niche and balance.** For an anchor `q`, `Σ_q` is the signed graph of the
notes compared on `q`. By structural balance (Cartwright and Harary), `Σ_q` is
balanced exactly when its notes split into two camps with `+` inside each and
`−` across. Its frustration index `φ(Σ_q)`, the fewest signs to flip to make it
balanced, measures how incoherent the positions on `q` are: `φ = 0` with two
non-empty camps is a clean decision between two answers; `φ > 0` names the
comparisons to revisit. Computed exactly by enumerating bipartitions up to 20
notes, which covers every niche a person keeps. A competition is decided by a
supersede from the winner, which moves the loser to `transplanted`; a note
that derives from both camps is a synthesis.

**Convergence.** A `+` comparison `(a,b,q,+)` is a convergence when
`anc(a) ∩ anc(b) = ∅` in `Γ` (ancestors including the item itself): two
independent lines reached the same answer, which confirms the question more
than another step of one line does. With a shared ancestor it is inheritance
and says little.

**Recombination.** For a whole `w`, readiness `r(w)` is the share of
`parts(w)` that are `mature`, and its recombination `k(w)` is the number of
distinct lines its parts come from. The engine, the tin box and the armchair
come from three lines: `k = 3`.

### 5. Who writes what

- **A person connects, and so does the agent writing**, at the moment of the
  work. The server's instructions require it: work an agent starts from a note
  is a task with `F` to that note; a note an agent writes as the result of a
  task carries `R` to it; a note that continues, replaces or refutes another
  says so. When a new note cites a note of its project, or the project has
  heads that moved recently, the response of `create_note` lists them and asks
  which relation holds. Nothing is written until the writer answers.
- **A person orders the map one pair at a time.** On a pair of items there
  are three answers, all recorded: the same idea (merge, or a version of the
  other), connected (a typed relation of point 2), or distinct (`X`). Without
  the third, every proposer offers the same pairs again. Pairs are offered in
  order of evidence: an explicit citation in the text of one of the other, a
  `related` link without a type, then content similarity between an isolated
  note and a live head that share no ancestor. The system proposes the pair,
  never a genealogical type it inferred.
- **Only one relation is ever proposed by the system: the comparison.** A
  candidate needs an anchor both notes are already connected to (the same
  task, or the same question), content similarity above a threshold, and, for
  a convergence, disjoint ancestry. Opposition is not inferred from embeddings,
  which place opposite statements close together; a model reading both notes
  against the anchor may propose `−`, as a proposal (ADR-0043).
- **Every prompt and every proposer earns its place.** After the first 50
  answered prompts, and before the comparison proposer is switched on, Angelo
  judges a sample of 30. Above one error in five, it is removed and this point
  is revisited.

### 6. The views

- **Kanban**: the heads, by stage, each with its keystone and its fitness.
- **Mindmap**: readings of one graph. Genealogy over time, with each line's
  main path in bold. Composition, wholes with their parts and readiness.
  Niches, the signed graph of each anchor with its two camps or its frustrated
  comparisons. Affinity, as today, only from the sources task e4eb9104 admits,
  with fresh clusters and centrality.
- **Where to put attention** (replacing Advisory): dormant heads ranked by
  `A(h) = |{u ∈ anc(h) \ R⁻¹(h) : o(u) = 1}|`, the outcomes their line
  reached before it stopped. The tasks that produced `h` are excluded: a first
  draft counted them, and on the real corpus all 7 dormant heads it ranked
  were result notes credited with their own producer (0 once excluded).
  Open competitions;
  niches with `φ > 0`; convergences not yet looked at; wholes close to ready.
  None of it needs an effort estimate, and the weight of `A` is calibrated on
  the person's judgements.
- **Dominant ideas**: PageRank over the whole graph (notes, tasks, subtasks,
  every relation including `related`), today and 30 days ago. One snapshot
  measures the state of the network, how much each idea matters now: which
  ideas the work rests on, to question them when they are poor. Evolution is
  the difference between two snapshots, taken over the items present in both:
  a new idea that connects to mature ones and rises can come to supplant them,
  and is seen rising before any supersede is written. Items born inside the
  window are ranked by the centrality they reach at birth, not by their rise,
  which would only measure the birth (on the real corpus, 4 of the first 5
  "rising" notes were born in the window). Distinct from the keystone,
  which is internal to one line. Most of the centrality comes from the work
  linked to a note, so it ranks investment, not quality.

### 7. Existing data

The existing lineage is reconstructed once, as a proposal: an agent reads the
notes of a project in creation order, proposes `D`, `S`, `F` and `R` only where
the text supports them, and the person approves the batch before any link is
written. A reference from an older note to a newer one is an index entry added
later, not descent. The Humus plan chain is the first case (note 3d45c2db,
part 7).

## Measured on the Humus chain, 2026-12-04

Eight notes and one task, with the eleven relations proposed in note 3d45c2db part 7, computed with the definitions of point 4:

| Indicator | Result |
|---|---|
| Stages | one head, the adversarial review, `growing` because the open task fixing T2 and U15 was born from it; the pre-registration `transplanted`; the other six `mature` (before: eight `seed`) |
| The review against the conclusions | derived and opposite: it continues them and contests their noise and cost figures, which one axis could not say (it had to choose between "refutes" and "replaces") |
| Main path | org2 bench, diagnosis, pre-registration, conclusions, review |
| Keystone | the diagnosis (PageRank 0.21; betweenness 0.74) |
| PageRank over written references, for comparison | the plan, an index note, first; neither head in the top five, which is why a centrality is not the stage |
| Time-decayed PageRank, decay 12 h | the review, the live head, only fourth: nothing points at the newest item yet |
| Fitness | 0 for every note: no task linked, so no outcome to count |

The last row is the main finding: on the one chain measured, the model is
starved of the bridge, not of mathematics.

## Measured on the real corpus, 2026-12-05

All projects of the workspace, read-only: 240 notes, 1722 tasks (1210 roots
after contracting subtasks), 110 note-to-note and 183 note-to-task relations.
Events are not logged yet, so a grow is approximated by an edit more than one
hour after creation. Details and figures in note 8f161866 part 8.

| Indicator | Result |
|---|---|
| Tasks linked to any note | 163 of 1722 (9.5%); 442 of 467 open task roots have no note in their line |
| Notes with no genealogical relation | 126 of 240 |
| Relations in `Γ` | 81 `R`, 39 `F`, 35 `D`, 1 `S`; plus 74 `related` without a type, 0 `contradicts` |
| Largest weakly connected component, largest line | 14 items (1.0%), 7 items (0.5%): on data this sparse the two definitions do not differ |
| Note-task pairs cited in task descriptions but not linked | 338 (287 tasks cite a note's id), twice the existing note-task relations |
| Stages | 147 seed, 42 growing, 35 dormant, 15 mature, 1 transplanted (stored today: 236 seed) |
| Kanban | 66 cards, 27.5% of the notes: 114 of 240 notes were written since November |
| Fitness | `Φ > 0` for 1 note; 33 task roots closed with a result, one of them born from a note |
| Dominant ideas | the ten most central notes date from May to July and rose 3 to 10% in 30 days |
| Centrality change over 30 days, 127 notes present in both snapshots | median by stage: growing +0.25, mature +0.16, seed +0.07, dormant +0.06; partly by construction, since the links that make a note growing also raise its centrality |

The bridge is empty, as on the Humus chain, now across the whole workspace.
The first implementation step is therefore the bridge, not the computation:
agents writing `F` and `R` with their work, and the 338 cited pairs offered as
the first batch of point 5.

## Consequences

- Stage becomes a computation over `Γ` and the event log, run on events and by
  the garden loop. A pin (who, when) on the note needs a migration; stored
  stage values stay valid.
- `P` and the anchor of `Π` need schema: a part-of relation between a note and
  a whole, and an anchor on a comparison. `contradicts` becomes a comparison
  with sign `−` and, for the existing rows, no anchor until one is given.
- Agents write two more connections per unit of work (`F` at the start, `R` at
  the end). Point 5 bounds the cost of the prompt.
- **Lines instead of components** removes the giant-thread risk the
  simulation showed. On the real corpus, measured above, neither is large
  yet: the choice rests on the definition and on the simulation, and is
  measured again once the bridge is filled.
- `X` needs schema: a symmetric note-to-note judgement, never shown as a
  connection.

## Alternatives rejected

- **Keep maturity as recency of edits (ADR-0029 D2).** Measured flat.
- **Use one PageRank snapshot, or a time-decayed PageRank, as the measure of
  evolution.** Measured above: a snapshot is the state of the network, it
  ranks what is cited and cannot reach the newest item. Kept for the keystone,
  and as the difference between two snapshots for the dominant ideas.
- **Infer lineage or opposition from text similarity or search co-retrieval.**
  Similarity without a question or a purpose is the noise of task e4eb9104, it
  cannot see composition, and embeddings do not separate opposite statements.
- **One graph for everything, dependencies included.** An order is not a
  descent, and one dependency chain would fuse unrelated ideas.
- **Make the line an explicit object with a name and an editor.** Declined on
  2026-12-04: the connections already carry it.
