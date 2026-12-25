# ADR-0114: A project filter admits the project's members

Status: Accepted (2026-12-08, by Angelo; task ba568e20, project mycelium, branch
memory-project-membership-2.6; analysis in note 6f8309d1). Amended 2026-12-09
by the correction of task ba568e20 after its verification: the rule that a
blob names one project moved into the database (decision 3), the blobs written
before it are realigned once (decision 5), blobs derived from a task follow it
(decision 6), and a blob no source can place stops the migration (decision 7);
the filter's cost is measured. Amended 2026-12-11 by the correction of the
same task after the second verification: the rule of decision 3 holds for an
UPDATE of any column of `memory_blob_tags`, not only of the tag. Amended
2026-12-12 after the third verification: the checks read under the row's own
workspace, not under the one the caller's session names at commit. Amended
2026-12-15 by [ADR-0123](0123-a-memory-has-an-origin-and-a-reach.md): the
project is a memory's origin, and the filter also admits every memory whose
reach is the workspace. Amends
[ADR-0050](0050-structural-tag-cardinality.md) (a blob's perimeter) and
[ADR-0056](0056-index-scope-opt-out-from-automatic-indexing.md) (task blobs at
the NULL perimeter). Relates to: [ADR-0101](0101-a-workspace-can-be-marked-personal.md)
(a project is not a reading boundary), [ADR-0003](0003-tag-unified-typed-satellite-profiles.md)
(one project per task and note).

This record decides what a memory search filtered on a project returns: the
blobs that belong to the project, whether the project is their scalar
perimeter or their tag. It decides that a blob names at most one project, that
the database holds that rule, and that a blob's project follows its source:
the task or note it indexes, or the tasks it was derived from.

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

The first delivery (5f785844) fixed these in the services. Its verification
(2026-12-09, `core/tests/test_verify_ba568e20_attacks.py`) found that this was
not enough:

- The one-project rule was a read of the blob's tags followed by an insert, with
  no lock and no constraint. Two overlapping `attach_blob_tag` calls both read
  "no project" and left a blob in two projects; a hand tag written while its
  note moved into another project left the scalar naming one project and the
  tag another.
- Blobs written before the delivery were never realigned: a task moved earlier
  stayed filed under the project it had left, and a blob already carrying two
  project tags blocked every later tagging of it, a facet included.
- A blob derived from a task (`write_blob(sources=[task])`, the agent runtime's
  memory) inherits the task's project tag, and did not follow the task when it
  moved.
- The filter made every project-filtered search read the whole NULL perimeter:
  on 20 000 blobs, 4.5 ms became 65-80 ms on the exact lexical branch.

## Decision

1. **A named project admits its members.** `memory._project_pred(X)` is
   `project_id = X OR id = ANY(the blobs tagged X)`. A project tag id is the
   project id, so the tag clause reads `memory_blob_tags` by tag alone, once,
   as an array. It carries no `project_id IS NULL` guard, because decision 3
   makes it redundant: a project tag on a blob with a scalar names the same
   project. `None` keeps its meaning, the NULL perimeter, tagged or not;
   `ANY_PROJECT` still applies no clause. A blob with a scalar is a member of
   that project only.
2. **One definition.** Every reader takes the perimeter from `_project_pred`.
   The task branch of the unified search passes the project as its perimeter
   instead of ANDing the tag. The baselines of `eval_baselines` are built on
   `_project_pred`. The graph-proximity stage, which injects the blobs of
   notes reached by a link, applies it too.
3. **A blob names at most one project, and the database holds the rule**
   (migration 0081), for every write to `memory_blob_tags` whatever columns
   it names and whatever role issues it:
   - `memory_blob_tags.tag_kind` is the tag's kind. A BEFORE trigger fills it
     when a write leaves it out, as every service write does, and never
     overwrites it; a foreign key on `(tag_id, tag_kind)` into
     `tags(id, kind)` refuses a row that states another kind, on INSERT and
     on any UPDATE. A tag keeps its kind (a trigger on `tags` refuses a
     change, and the same key refuses changing the kind of a tag a blob
     carries), so the copy cannot drift from the tag either way.
   - A partial unique index allows one `project` row per blob, keyed on
     `(org_id, blob_id)`, which is a blob's identity: `memory_blobs` has the
     primary key `(id, org_id)` and is partitioned by `org_id`, so two
     workspaces can hold blobs with the same id. The first key, `blob_id`
     alone, tied those blobs together: a project tag on one refused a
     project tag on the other, the index could not be built over such data,
     and, because a unique index is checked on insert before the foreign
     key, a row naming another workspace's blob was refused as a duplicate
     when that blob had a project and as a missing reference when it had
     none, which told the writer which (task bb7f1e6c). The BEFORE
     trigger, on INSERT and on any UPDATE, refuses a second project tag
     first, naming both; whether the row is a project tag is read from the
     tag, not from the kind the row states.
   - Two constraint triggers, deferred to commit, refuse a project tag naming
     another project than the blob's scalar, on INSERT and on any UPDATE of
     the tag row (moving it to another blob included), and a scalar set
     against the blob's project tag; each reads the other side under the
     blob's row lock, so the two cannot both pass by missing each other. On
     `memory_blobs` only `project_id` is listened to: its `id` and `org_id`
     are the key `memory_blob_tags` refers to, which refuses changing them
     while a tag points at the blob.
   - The two deferred checks read under the row's own workspace: each
     sets `app.current_org` to the row's `org_id` for its own reads, and
     its `SET app.current_org` clause gives the caller its value back on
     exit. The setting is the caller's to choose, and the deferred checks
     run at COMMIT: the third verification
     (`core/tests/test_verify_ba568e20_r3_attacks.py`) pointed it at another
     workspace, or cleared it, between the write and the commit, the checks
     saw no blob under the tenant policy and passed, and a blob committed
     with scalar P and tag Q. There the row's `org_id` is trustworthy: a
     constraint trigger fires after the policy's `WITH CHECK` bound it to
     the statement's workspace. The BEFORE trigger does not pin: it fires
     before the `WITH CHECK`, so its `org_id` is still what the caller
     wrote, and the fourth verification showed a pinned one reading another
     workspace's tags and naming them in its refusal. It reads under the
     statement's workspace, and the `WITH CHECK` refuses the row.

   No trigger on `memory_blob_tags` takes a column list. The first version
   of 0081 listened to `UPDATE OF tag_id`, and the second verification
   (`core/tests/test_verify_ba568e20_r2_attacks.py`) walked past it with an
   UPDATE of `tag_kind` and one of `blob_id`, as the app role. The refusal is
   SQLSTATE MW006, and the unique index's violation under its own name;
   `db._refusal_from_trigger` turns both into `memory.project_tag_mismatch`
   (422); a stated kind that is not the tag's is a foreign-key violation.
   The services keep their own check, `write_blob` and
   `attach_blob_tag`, so the ordinary caller gets the error with the
   projects named; the database is what holds when two writes overlap or a
   door forgets. Agreement is accepted, and so is a tag alone at the NULL
   perimeter, the shape of task and email blobs. The tag is not turned into
   the scalar: that would move the blob out of the NULL perimeter, which the
   org-wide task search reads, and would be a second rule for where a blob
   lives.
4. **A blob's structural tags follow its source; its other tags are only
   added.** The structural tags are a task's or a note's client and project,
   the kinds it carries exactly one of (`STRUCTURAL_TAG_KINDS`, one
   definition in `models/tag.py`); the project tag is where a NULL-perimeter
   blob lives, so they are exact. Every other tag is a facet, and a facet may
   have been attached by hand (`attach_blob_tag`), which the tag row does not
   record; a resync that made the set equal the source's would delete what
   was curated. Concretely:
   - `task_search.sync_task_blob_tags`, called from every writer of
     `task_tags` (`set_structural`, `attach_generic`, `detach_generic`,
     `rebind_project_client`, all in `tag_assignment`), removes from a task's
     blob the structural tags the task no longer carries and adds the task's
     tags, set-based.
   - `note_search.sync_note_blob_tags` does the same for a note's blobs and
     structural tags, on every structural change of a note (through
     `rescope_note_blobs` when the project changes), on
     `rebind_project_client`, and when a part is merged into another note.
   - Every writer of a blob's project, `attach_blob_tag` and the syncs, holds
     the blob's row lock before it reads (`services/blob_locks`; a note's
     rescope holds it through its UPDATE). Two of them on one blob run one
     after the other: a hand tag written while a note or a source task moves
     is seen and removed by the move, or waits, sees the move, and is
     refused. Without the lock the database would still refuse the
     contradiction, but it would refuse whichever committed second, the move
     included.
5. **The blobs written before this record are realigned once**, by migration
   0081, before it creates the constraint: each note blob takes its note's
   project as scalar and its note's structural tags; each task blob takes its
   task's tags; each derived blob follows decision 6; any other blob with a
   scalar loses a project tag naming another project, which the predicate
   already ignored, so no search result changes. The statements are those the
   sync functions issue, frozen in the migration; a test runs both on the same
   stale state and asserts the same result
   (`test_memory_one_project_migration`). The migration logs the blobs that
   contradict themselves before and after, and what each step changed.
6. **A blob derived from tasks follows them**, structural tags only (it was
   written by somebody, and its facets are theirs). It takes the client tags
   of its source tasks, and their project tag when they agree on one and the
   blob has no scalar. When its sources name two projects, which `write_blob`
   refuses but a later move of one source produces, it names no project tag:
   the move is not refused for a blob it did not write, and the blob does not
   stay in a project its source left. A scalar set by the writer is left alone
   and decides.
7. **A blob that no source can place is refused, not guessed.** After the
   realignment, a blob still in two projects has neither a task nor a note to
   decide between them (an agent blob tagged twice by hand before the rule,
   for instance). Migration 0081 stops, naming the count and the first twenty
   ids; a person removes one tag from each (`memory_detach_tag`) and runs it
   again. Picking one of the two would file a memory under a project nobody
   chose, and keeping both is what the constraint exists to forbid. Before
   deploying, the candidates are one query:

   ```sql
   SELECT bt.blob_id
     FROM memory_blob_tags bt
     JOIN tags t ON t.id = bt.tag_id AND t.kind = 'project'
    GROUP BY bt.blob_id HAVING count(*) > 1;
   ```

   A blob listed there that indexes a task or a note, or derives from tasks,
   is resolved by the migration and does not stop it; one that does neither
   stops it.

## Consequences

- `memory_search` with `project_id` returns the project's notes, tasks, email
  and tagged blobs in one call. Its MCP description says what the perimeter
  is, and that omitting `project_id` searches the blobs written in no project
  (every task, no note of a project).
- A writer that sends contradictory project tags gets an error instead of a
  blob nobody can place, through any door. Every caller of `write_blob` was
  checked on 2026-12-08: the email ingest passes the mailbox's default tags,
  whose structural rule (at most one project) is checked when they are
  configured; the agent runtime inherits one task's tags; consolidation and
  the bench write the scalar. Consolidation now also refuses members whose
  project tags differ, as it refused members whose scalars differ
  (`memory.cross_subject`): the concept takes the union of their tags.
- The unified search no longer returns a task's or a note's own blob as an
  opaque `blob` row when that kind was asked for: the typed branch decides
  whether it shows, so an archived task stays hidden in a project-scoped
  search as in an unscoped one.
- Cost, measured on 2026-12-09 with the verification's scripts
  (`core/tests/verify_ba568e20_perf`: 20 000 blobs in one workspace, 8 000
  with a scalar, 8 000 with a tag only, 4 000 with neither; ten projects of
  2 000 members each). Milliseconds of execution, `EXPLAIN ANALYZE` of each
  branch as `memory.retrieve` issues it; the columns of one run are on the
  same data:

  | branch | scalar only (before ADR-0114) | correlated `EXISTS` (5f785844) | this record, project of scalars | this record, project of tags |
  |---|---|---|---|---|
  | lexical exact, run 1 | 4.5-4.7 | 65-80 | 4.5 | 12.0 |
  | lexical stem, run 1 | 12.7-17.9 | 116-144 | 12.7 | 19.8 |
  | dense, run 1 | 21-32 | 78-144 | 21.6 | 28.5 |
  | lexical exact, run 2 | 2.6-3.5 | | 2.4-2.8 | 6.3-6.6 |
  | lexical stem, run 2 | 6.2-8.4 | | 6.2-6.8 | 9.6-10.3 |
  | dense, run 2 | 11.1-12.7 | | 11.3-12.0 | 15.2-19.3 |

  Run 1 is before migration 0081 on that database, run 2 after it (the
  rewrite of `memory_blob_tags` lowers every figure, the old predicate's
  too). The correlated form bitmap-scanned the whole NULL perimeter and
  filtered it; keeping the `IS NULL` guard with the array form still cost
  33 ms on a project of tags.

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
- **Keep the rule in the services and lock the blob there only.** It holds for
  the doors that take the lock and for nobody else, which is the defect the
  verification found; the lock is kept (decision 4), for the outcome, not as
  the rule.
- **Revoke UPDATE on `memory_blob_tags` from the app role.** No service
  updates a row of that table: it deletes and inserts (measured by `grep` of
  `core/src` on 2026-12-11). A revocation would have closed the three
  bypasses for that role, but it binds one role where the rule is the
  database's, the owner's writes included, and a column added later would
  need its own revocation, where a trigger with no column list and a key on
  the kind already cover it.
- **Overwrite `tag_kind` from the tag on every write.** It keeps the copy
  right, but an UPDATE stating another kind succeeds and changes nothing:
  the caller is told its write took. The key refuses it instead.
- **Immediate constraint triggers.** They judge every statement, and the
  syncs move a blob's scalar and its tags in two: the order of the statements
  would become part of the rule. Deferred to commit, the end state is judged.
- **Resolve a blob in two projects by its oldest tag, or drop both.** See
  decision 7.
- **`SECURITY DEFINER` on the check functions, to read past the tenant
  policies.** In production the owner role is neither superuser nor
  `BYPASSRLS` and the tables are `FORCE` (ADR-0015, amendment of
  2026-08-22): a definer called by the app role stays bound to the tenant
  policies, which read the caller's setting, so it stays blind. Measured on
  2026-12-11 with the two deferred functions made `SECURITY DEFINER` and
  owned by a `NOSUPERUSER NOBYPASSRLS` role: the three attacks of the third
  verification still committed a blob in two projects. In the test database
  the owner is a superuser, so this change would have passed the tests and
  failed open in production.

## Limits

- **An open defect this record does not fix: task 116e6167.** The
  row-level security policy `p_memory_blobs` admits only
  `project_id = app.current_project` when a request arms the project
  (`tenant_session(..., project_id)`, the HTTP header `X-Project-Id`). Under an
  armed project, NULL-perimeter blobs, every task among them, are invisible
  whatever this predicate says. It changes a security policy, with a
  migration, and the choice between moving membership into the policy and
  removing the project term (ADR-0101: a project is not a reading boundary) is
  a decision of its own. The MCP surface does not arm the project. The
  triggers of decision 3 read the blob with the project cleared, so they are
  not blinded by it.
- The triggers and the foreign keys of decision 3 are not in force for a
  session that sets `session_replication_role = replica`. The app role
  cannot set it (`NOSUPERUSER`, `deploy/local/bootstrap_roles.sql`); a
  superuser can, the owner role included where it is one, as in the test
  database.
- The checks read under the row's workspace and nothing else. A blob and its
  tags always share one (`memory_blob_tags` refers to the blob by
  `(blob_id, org_id)`), so no check needs to see across workspaces; if one
  ever did, pinning one workspace would not be enough.
- The array of decision 1 holds every tagged member of the project, so the
  tag clause costs in proportion to the project's tasks and email, not to the
  workspace. Not measured beyond 2 000 tagged members per project.
- `purge_project` deletes what the project's tasks and notes are a source of,
  by provenance and at whatever perimeter it is (`trash.purge_rows`): their
  index blobs, those of their comments, and the memories that cite nothing
  else. Then it deletes the blobs whose scalar names the project. The members
  by tag that remain (an email, a memory with another source) lose the tag by
  cascade when the project's tag is deleted, and stay at the NULL perimeter,
  members of no project.
- A blob tagged with a project that is later deleted loses the tag by cascade
  and falls back to the NULL perimeter; nothing here changes that.
- A facet detached from a task or a note stays on its blobs, so a facet
  filter can still return the blob. It is the price of decision 4 until a blob
  tag records whether it was inherited or curated, which needs a column and a
  migration. The same is why a derived blob's facets do not follow its tasks.
- A project tag attached by hand to a task's or a note's blob is removed at
  the next structural sync of its source: the source decides the project.
