# ADR-0114: A project filter admits the project's members

Status: Accepted (2026-12-08, by Angelo; task ba568e20, project mycelium, branch
memory-project-membership-2.6; analysis in note 6f8309d1). Amends
[ADR-0050](0050-structural-tag-cardinality.md) (a blob's perimeter) and
[ADR-0056](0056-index-scope-opt-out-from-automatic-indexing.md) (task blobs at
the NULL perimeter). Relates to: [ADR-0101](0101-personal-data-lives-in-a-personal-workspace.md)
(a project is not a reading boundary), [ADR-0003](0003-tag-unified-typed-satellite-profiles.md)
(one project per task and note).

This record decides what a memory search filtered on a project returns: the
blobs that belong to the project, whether the project is their scalar
perimeter or a tag at the NULL perimeter. It also decides that a blob names at
most one project, and that a task's blob follows its tags when they change.

## Context

Measured in production on 2026-12-08 through `memory_search`. Filtered on the
engineering-handbook project and queried with the exact title of the task
e27cdce3, the search returned five note and agent blobs and not the task.
Without the filter the task came first. With `tag_ids` set to the project, it
returned the project's tasks and none of its notes. No single call returned
what belongs to the project.

The cause is two representations of one fact. A note blob carries its project
in the scalar `memory_blobs.project_id` (`services/note_search`). A task blob is
written at the NULL perimeter on purpose, so that a task hit stays org-wide
(ADR-0056), and carries its project as a tag copied from the task. Email blobs
are written the same way, with the mailbox's default tags. ADR-0050 made the
scalar "a blob's authoritative perimeter ... not its tag rows", and
`memory._project_pred` read the scalar only. The unified search worked around
this for tasks by ANDing the project tag into its task branch: a second
implementation of "belongs to this project", in one caller.

Two further defects sat behind the first:

- `write_blob` accepted a project tag in `tag_ids` that disagreed with
  `project_id`, or two project tags, without a check. An agent wrote a blob
  tagged engineering-handbook at the NULL perimeter on 2026-12-08, and the
  filtered search could not find it.
- A task's blob copied the task's tags once, at creation. A tag change leaves
  the rendered text unchanged, so the content hash matches and the resync
  returns before it reaches the blob. A task moved to another project kept the
  old project's tag on its blob (observed failing on 2.6 at 8d8d3452 by
  `test_a_task_moved_to_another_project_leaves_the_old_one`).

## Decision

1. **A named project admits its members.** `memory._project_pred(X)` is
   `project_id = X OR (project_id IS NULL AND the blob carries tag X)`. A
   project tag id is the project id, so the clause is one correlated `EXISTS`
   on `memory_blob_tags`, served by its primary key. `None` keeps its meaning,
   the NULL perimeter, tagged or not; `ANY_PROJECT` still applies no clause.
   The scalar stays authoritative wherever it is set: a blob with a scalar is a
   member of that project only.
2. **One definition.** Every reader takes the perimeter from `_project_pred`.
   The task branch of the unified search passes the project as its perimeter
   instead of ANDing the tag. The baselines of `eval_baselines`, which spelled
   the scalar-only rule out in SQL text, are built on `_project_pred`.
3. **A blob names at most one project.** `write_blob` and `attach_blob_tag`,
   the two doors that write a blob's tags, refuse with
   `memory.project_tag_mismatch` a blob that would end up with two project
   tags, or with a project tag naming another project than its `project_id`.
   Agreement is accepted, and so is a tag alone at the NULL perimeter, the
   shape of task and email blobs. The tag is not turned into the scalar: that
   would move the blob out of the NULL perimeter, which the org-wide task
   search reads, and would be a second rule for where a blob lives.
4. **A blob's structural tags follow its source; its other tags are only
   added.** The structural tags are a task's or a note's client and project,
   the kinds it carries exactly one of (`STRUCTURAL_TAG_KINDS`, one
   definition in `models/tag.py`); the project tag is where a NULL-perimeter
   blob lives, so they are exact. Every other tag is a facet, and a facet may
   have been attached by hand (`attach_blob_tag`), which the tag row does not
   record; a resync that made the set equal the source's would delete what
   was curated. This is the rule the note indexer already followed for
   facets. Concretely:
   - `task_search.sync_task_blob_tags`, called from every writer of
     `task_tags` (`set_structural`, `attach_generic`, `detach_generic`,
     `rebind_project_client`, all in `tag_assignment`), removes from a task's
     blob the structural tags the task no longer carries and adds the task's
     tags, set-based.
   - `note_search.sync_note_blob_tags` does the same for a note's blobs and
     structural tags. It runs on every structural change of a note
     (`set_structural`, through `rescope_note_blobs` when the project
     changes) and on `rebind_project_client`. Without it a note taken out of
     its project went back to the personal perimeter still carrying the tag,
     and so stayed a member of the project it had left (`test_f6b_notes`,
     unshare test, observed failing on this branch before the fix).

## Consequences

- `memory_search` with `project_id` returns the project's notes, tasks, email
  and tagged blobs in one call. Its MCP description says what the perimeter
  is, and that omitting `project_id` searches the blobs written in no project
  (every task, no note of a project).
- A writer that sends contradictory project tags now gets an error instead of
  a blob nobody can place. Every caller of `write_blob` was checked on
  2026-12-08: the email ingest passes the mailbox's default tags, whose
  structural rule (at most one project) is checked when they are configured;
  the agent runtime inherits one task's tags; consolidation and the bench
  write the scalar. The legacy re-chunk job passes a legacy blob's tags back
  unchanged, so a legacy blob that already contradicts itself now stops that
  job with the error naming it, which is the defect surfacing rather than a
  new one.
- Blobs written before this record with two project tags still exist and are
  members of both projects. `whoami` names both, as before.
- The filter costs one `EXISTS` per candidate blob on the project-filtered
  path. Not measured against production volumes.

## Alternatives rejected

- **Move task blobs to the scalar perimeter of their project.** It undoes
  ADR-0056: the unscoped search reads the NULL perimeter, and every task would
  leave it. It would also need a migration of every task blob and a rescope on
  every move, for the same result the predicate gives.
- **Leave the predicate and document two calls.** It keeps the defect as an
  obligation on every caller, and the measurement shows that callers, an agent
  included, do not make the second call.
- **Derive `project_id` from a lone project tag on write.** See decision 3.
- **Refuse a lone tag at the NULL perimeter.** It is the shape the task and
  email indexers write by design.

## Limits

- **An open defect this record does not fix: task 116e6167.** The
  row-level security policy `p_memory_blobs` admits only
  `project_id = app.current_project` when a request arms the project
  (`tenant_session(..., project_id)`, the HTTP header `X-Project-Id`). Under an
  armed project, NULL-perimeter blobs, every task among them, are invisible
  whatever this predicate says: a probe on 2026-12-08 found a task blob once
  with no project armed and zero times with its own project armed. That is
  the symptom this record removes, on the surface where the person works, and
  it was already there before, for the unified search's task branch too. It is
  not folded in here because it changes a security policy, with a migration,
  and the choice between moving membership into the policy and removing the
  project term (ADR-0101: a project is not a reading boundary) is a decision of
  its own. The MCP surface does not arm the project, so the measurement that
  opened this record is fixed by it.
- A blob tagged with a project that is later deleted loses the tag by cascade
  and falls back to the NULL perimeter; nothing here changes that.
- A facet detached from a task or a note stays on its blobs, so a facet
  filter can still return the blob. It was already so for notes; it is the
  price of decision 4 until a blob tag records whether it was inherited or
  curated, which needs a column and a migration.
