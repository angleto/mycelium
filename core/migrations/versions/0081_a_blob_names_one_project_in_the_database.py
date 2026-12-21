"""A memory blob names at most one project, and the database says so
(docs/adr/0114, amendment of 2026-12-09).

Before this revision the rule lived only in the service, as a read of the
blob's tags followed by an insert: two overlapping writes both read "no
project" and both inserted, and a hand tag written while a note moved
contradicted the scalar the move set (verification of task ba568e20, two
overlapping transactions). Blobs written before the rule, and task blobs
whose task moved before their tags followed it, were never realigned.

The upgrade runs in this order, in one transaction:

1. ``realign``: every blob that has a source is brought in line with it,
   with the statements the sync functions issue at run time
   (``note_search.rescope_note_blobs`` and ``sync_note_blob_tags``,
   ``task_search.sync_task_blob_tags``), frozen here as SQL: a migration
   replays the rule of its own revision, not whatever the services say
   later. ``test_memory_one_project_migration`` runs these statements and
   the sync functions on the same rows and asserts the same result.
   - a note's blobs take the note's project as their scalar, and the note's
     client and project tags; a structural tag the note lacks goes;
   - a task's blob takes the task's tags; a structural tag the task lacks
     goes;
   - a blob derived from tasks (``blob_sources`` of kind ``task``, not the
     task's own index blob) takes their client tags, and their project tag
     when they agree on one and the blob has no scalar; otherwise it names
     no project tag (ADR-0114, decision 6);
   - any other blob with a scalar loses a project tag naming another
     project. The predicate already ignored that tag (a blob with a scalar
     is a member of that project only), so no search result changes.
2. ``count``: the blobs that contradict themselves (two project tags, or a
   project tag against the scalar) are counted before and after, and logged
   with what each step changed. A blob still in two projects after the
   realignment has no source to decide for it: the upgrade REFUSES, naming
   the first of them, and a person removes one of the two tags
   (``memory_detach_tag``) before running it again. Nothing is guessed
   (ADR-0114, decision 7).
3. the constraint, which holds for every write to ``memory_blob_tags``,
   whatever columns it names and whatever role issues it:
   - ``memory_blob_tags.tag_kind``, the tag's kind on the row. A BEFORE
     trigger fills it when a write leaves it out, which every service
     write does; ``fk_memory_blob_tags_tag_kind``, a foreign key on
     ``(tag_id, tag_kind)`` into ``tags(id, kind)``, refuses a row that
     states another kind, on INSERT and on any UPDATE. A tag keeps its
     kind (trigger on ``tags``, and the same key refuses changing the kind
     of a tag a blob carries), so the copy cannot go stale;
   - ``uq_memory_blob_tags_one_project``: unique ``(org_id, blob_id)``
     where the kind is ``project``, a blob's identity (``memory_blobs``
     is keyed on ``(id, org_id)``), so a collision is never with another
     org's row. Two overlapping inserts serialise on it;
   - the BEFORE trigger, on INSERT and on any UPDATE, refuses a tag of
     another workspace and a second project tag, naming both;
   - two constraint triggers, deferred to commit: a project tag on a blob
     whose scalar names another project is refused, on INSERT and on any
     UPDATE of the tag row (moving it to another blob included), and so is
     a scalar set on a blob that carries another project's tag. Each locks
     the blob row (``FOR SHARE`` on the tag side, the UPDATE's own lock on
     the scalar side), so the two sides cannot both pass by missing each
     other. SQLSTATE MW006, which ``db._refusal_from_trigger`` turns into
     ``memory.project_tag_mismatch`` (422). Deferred, because the sync
     functions move a blob's scalar and its tags in two statements.
     The deferred checks read under the row's own org, never the one the
     caller's session names at commit; the BEFORE trigger reads under the
     statement's (comment above ``_SET_KIND``).

   The triggers on ``memory_blob_tags`` take no column list. The first
   version of this revision listened to ``UPDATE OF tag_id`` only, and an
   UPDATE of ``tag_kind`` or of ``blob_id`` walked past them (verification
   of task ba568e20, round 2). No service updates a row of this table, it
   deletes and inserts (``grep`` of ``core/src`` on 2026-12-11), so a
   revocation of UPDATE would have held for the app role as well; it was
   not chosen because it binds one role, where the rule is the
   database's, and because a column added later would need its own
   revocation where a trigger with no column list covers it already. On
   ``memory_blobs`` only ``project_id`` is listened to: ``id`` and
   ``org_id`` are the key ``memory_blob_tags`` refers to, which refuses
   changing them while a tag points at the blob;
4. ``ix_blob_sources_source``: ``(source_kind, source_id)``. A task move
   now finds the blobs derived from the task; without it that was a scan
   of ``blob_sources`` on every move.

The indexes are built inside the transaction, not CONCURRENTLY: the unique
one must be built after the realignment and before any write can break it,
which a build outside the transaction cannot promise. ``memory_blob_tags``
and ``blob_sources`` take writes only from memory writes, for the duration of
the build.

Revision ID: 0081
Revises: 0080
Create Date: 2026-12-09
"""

from __future__ import annotations

import logging
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ENUM

revision: str = "0081"
down_revision: str | None = "0080"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_log = logging.getLogger("alembic.runtime.migration")

# A source id of kind ``task`` is ``str(task.id)`` when the service wrote it,
# but ``memory_write`` takes sources from its caller: the guard keeps a
# malformed one from failing the cast, and keeps the join index-driven.
_TASK_OF_SOURCE = (
    "CASE WHEN bs.source_id ~ '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$' "
    "THEN bs.source_id::uuid END"
)

# A blob derived from a task is one that names it as a source and is not
# itself the index blob of a task or of a note part: those follow their own
# source, above.
_NOT_AN_INDEX_BLOB = (
    "NOT EXISTS (SELECT 1 FROM task_index_pointer p WHERE p.blob_id = bs.blob_id) "
    "AND NOT EXISTS (SELECT 1 FROM note_part_index_pointer p WHERE p.blob_id = bs.blob_id)"
)

# Statement order matters only for the unique index, which does not exist
# yet: deletes run before inserts anyway, as in the services.
REALIGN: tuple[tuple[str, str], ...] = (
    (
        "note blobs: scalar from the note's project",
        """
        UPDATE memory_blobs b
           SET project_id = np.project_id
          FROM (SELECT p.blob_id, p.org_id,
                       (SELECT nt.tag_id FROM note_tags nt
                          JOIN tags t ON t.id = nt.tag_id AND t.kind = 'project'
                         WHERE nt.note_id = p.note_id) AS project_id
                  FROM note_part_index_pointer p
                 WHERE (SELECT count(*) FROM note_tags nt
                          JOIN tags t ON t.id = nt.tag_id AND t.kind = 'project'
                         WHERE nt.note_id = p.note_id) <= 1) np
         WHERE b.id = np.blob_id AND b.org_id = np.org_id
           AND b.project_id IS DISTINCT FROM np.project_id
        """,
    ),
    (
        "note blobs: structural tags the note lacks",
        """
        DELETE FROM memory_blob_tags bt
         USING note_part_index_pointer p, tags t
         WHERE bt.blob_id = p.blob_id AND t.id = bt.tag_id
           AND t.kind IN ('client', 'project')
           AND NOT EXISTS (SELECT 1 FROM note_tags nt
                            WHERE nt.note_id = p.note_id AND nt.tag_id = bt.tag_id)
        """,
    ),
    (
        "note blobs: the note's structural tags",
        """
        INSERT INTO memory_blob_tags (blob_id, org_id, tag_id)
        SELECT p.blob_id, p.org_id, nt.tag_id
          FROM note_part_index_pointer p
          JOIN note_tags nt ON nt.note_id = p.note_id
          JOIN tags t ON t.id = nt.tag_id AND t.kind IN ('client', 'project')
        ON CONFLICT DO NOTHING
        """,
    ),
    (
        "task blobs: structural tags the task lacks",
        """
        DELETE FROM memory_blob_tags bt
         USING task_index_pointer p, tags t
         WHERE bt.blob_id = p.blob_id AND t.id = bt.tag_id
           AND t.kind IN ('client', 'project')
           AND NOT EXISTS (SELECT 1 FROM task_tags tt
                            WHERE tt.task_id = p.task_id AND tt.tag_id = bt.tag_id)
        """,
    ),
    (
        "task blobs: the task's tags",
        """
        INSERT INTO memory_blob_tags (blob_id, org_id, tag_id)
        SELECT p.blob_id, p.org_id, tt.tag_id
          FROM task_index_pointer p
          JOIN task_tags tt ON tt.task_id = p.task_id
        ON CONFLICT DO NOTHING
        """,
    ),
    (
        "blobs derived from tasks: structural tags their tasks do not give them",
        f"""
        WITH owned AS (
            SELECT bs.blob_id, tt.tag_id, t.kind
              FROM blob_sources bs
              JOIN task_tags tt ON tt.task_id = {_TASK_OF_SOURCE}
              JOIN tags t ON t.id = tt.tag_id AND t.kind IN ('client', 'project')
             WHERE bs.source_kind = 'task'
               AND {_NOT_AN_INDEX_BLOB}
        ),
        desired AS (
            SELECT o.blob_id, o.tag_id FROM owned o WHERE o.kind = 'client'
            UNION
            SELECT o.blob_id, o.tag_id FROM owned o
             WHERE o.kind = 'project'
               AND (SELECT count(DISTINCT o2.tag_id) FROM owned o2
                     WHERE o2.blob_id = o.blob_id AND o2.kind = 'project') = 1
        )
        DELETE FROM memory_blob_tags bt
         USING tags t, memory_blobs b
         WHERE t.id = bt.tag_id AND t.kind IN ('client', 'project')
           AND b.id = bt.blob_id AND b.org_id = bt.org_id
           AND NOT (t.kind = 'project' AND b.project_id IS NOT NULL)
           AND bt.blob_id IN (SELECT bs.blob_id FROM blob_sources bs
                               WHERE bs.source_kind = 'task' AND {_NOT_AN_INDEX_BLOB})
           AND (bt.blob_id, bt.tag_id) NOT IN (SELECT d.blob_id, d.tag_id FROM desired d)
        """,
    ),
    (
        "blobs derived from tasks: the structural tags their tasks give them",
        f"""
        WITH owned AS (
            SELECT bs.blob_id, bs.org_id, tt.tag_id, t.kind
              FROM blob_sources bs
              JOIN task_tags tt ON tt.task_id = {_TASK_OF_SOURCE}
              JOIN tags t ON t.id = tt.tag_id AND t.kind IN ('client', 'project')
             WHERE bs.source_kind = 'task'
               AND {_NOT_AN_INDEX_BLOB}
        )
        INSERT INTO memory_blob_tags (blob_id, org_id, tag_id)
        SELECT DISTINCT o.blob_id, o.org_id, o.tag_id
          FROM owned o
          JOIN memory_blobs b ON b.id = o.blob_id AND b.org_id = o.org_id
         WHERE o.kind = 'client'
            OR (b.project_id IS NULL
                AND (SELECT count(DISTINCT o2.tag_id) FROM owned o2
                      WHERE o2.blob_id = o.blob_id AND o2.kind = 'project') = 1)
        ON CONFLICT DO NOTHING
        """,
    ),
    (
        "any blob with a scalar: a project tag naming another project",
        """
        DELETE FROM memory_blob_tags bt
         USING memory_blobs b, tags t
         WHERE b.id = bt.blob_id AND b.org_id = bt.org_id
           AND t.id = bt.tag_id AND t.kind = 'project'
           AND b.project_id IS NOT NULL AND bt.tag_id <> b.project_id
        """,
    ),
)

# A blob contradicts itself when it names two projects, or a project tag
# against its scalar. Read through ``tags`` so it runs before ``tag_kind``.
CONTRADICTING = """
    SELECT bt.blob_id
      FROM memory_blob_tags bt
      JOIN tags t ON t.id = bt.tag_id AND t.kind = 'project'
      JOIN memory_blobs b ON b.id = bt.blob_id AND b.org_id = bt.org_id
     GROUP BY bt.blob_id, b.project_id
    HAVING count(*) > 1
        OR (b.project_id IS NOT NULL AND bool_or(bt.tag_id <> b.project_id))
"""


def contradicting(bind: sa.Connection) -> list[str]:
    """Ids of the blobs that contradict themselves, sorted."""
    rows = bind.execute(sa.text(CONTRADICTING + " ORDER BY bt.blob_id")).scalars().all()
    return [str(r) for r in rows]


def realign(bind: sa.Connection) -> dict[str, int]:
    """Run the realignment and refuse if a blob is left in two projects.

    Returns the rows each step changed, plus the contradicting blobs
    before and after."""
    before = contradicting(bind)
    changed: dict[str, int] = {"contradicting before": len(before)}
    for label, sql in REALIGN:
        changed[label] = bind.execute(sa.text(sql)).rowcount
    after = contradicting(bind)
    changed["contradicting after"] = len(after)
    for label, n in changed.items():
        _log.info("0081 %s: %d", label, n)
    if after:
        raise RuntimeError(
            f"0081: {len(after)} memory blob(s) still name two projects after the "
            "realignment and have no task or note to decide between them; remove one "
            "project tag from each (memory_detach_tag) and run the upgrade again. "
            f"First: {', '.join(after[:20])}"
        )
    return changed


# The two deferred functions read memory_blobs and memory_blob_tags as the
# role that fired them, under the tenant policies, which key on
# app.current_org. That setting belongs to the caller, and the deferred checks
# run at COMMIT, after the caller may have pointed it at another org or
# cleared it: the blob is then invisible and the check passes (verification
# of task ba568e20, round 3: scalar P and tag Q committed). So each pins the
# org to the row's own org_id for its reads. That value is trustworthy there
# because a constraint trigger fires after the row passed the policy's WITH
# CHECK, which bound it to the statement's org. Each function reads the
# caller's two settings on entry and writes them back before it returns, so
# the ``set_config(..., true)`` inside never leaks into the caller's
# transaction; a refusal aborts the transaction, which undoes the settings
# with it.
#
# Not a ``SET app.current_org = ''`` clause on the function, which would say
# the same thing more briefly: for a setting no extension defines, PostgreSQL
# lets only a superuser (or a role granted SET on that parameter) attach it
# to a function. The production owner is neither, and the clause failed the
# 2.6.5 release there with "permission denied to set parameter
# app.current_project", after passing every test as the superuser of dev and
# CI.
#
# The BEFORE trigger (``memory_blob_tags_set_kind``) does not pin, and must
# not: a BEFORE ROW trigger fires before the WITH CHECK, so NEW.org_id is
# still whatever the caller wrote. Pinned, an insert from a session of org A
# naming org B's blob read B's tags, and its refusal (MW006 naming B's
# project tag, against a foreign-key error) told the caller which tag ids
# exist in B (verification of task ba568e20, round 4). It reads under the
# statement's org, where B's rows are invisible, and the WITH CHECK then
# refuses the row.
#
# Rejected: SECURITY DEFINER. In production the owner is neither superuser
# nor BYPASSRLS and the tables are FORCE (docs/adr/0015, amendment of
# 2026-08-22): a definer called by the app stays bound to the tenant
# policies and to the caller's setting, and stays blind. Measured on
# 2026-12-11 with the two deferred functions made SECURITY DEFINER and owned
# by a NOSUPERUSER NOBYPASSRLS role: the three round-3 attacks still commit
# a blob in two projects. In dev and CI the owner is a superuser, so that
# fix would have passed the tests and failed open in production.
_SET_KIND = """
CREATE FUNCTION memory_blob_tags_set_kind() RETURNS trigger
LANGUAGE plpgsql SET search_path = public, pg_temp AS $fn$
DECLARE
    kind tag_kind;
    other uuid;
BEGIN
    -- Read under the statement's org, not pinned (comment above _SET_KIND).
    SELECT t.kind INTO kind
      FROM tags t WHERE t.id = NEW.tag_id AND t.org_id = NEW.org_id;
    IF kind IS NULL THEN
        RAISE EXCEPTION 'a blob is tagged with a tag of its own workspace'
            USING ERRCODE = 'foreign_key_violation';
    END IF;
    -- Filled when left out, never overwritten: a row that states another
    -- kind is refused by fk_memory_blob_tags_tag_kind, not corrected.
    IF NEW.tag_kind IS NULL THEN
        NEW.tag_kind := kind;
    END IF;
    -- The tag's own kind decides, not the one the row states.
    IF kind = 'project' THEN
        -- The row being updated is excluded by its old key, both columns:
        -- an UPDATE may move it to another blob and another tag at once.
        SELECT bt.tag_id INTO other
          FROM memory_blob_tags bt
         WHERE bt.blob_id = NEW.blob_id AND bt.tag_kind = 'project'
           AND bt.tag_id <> NEW.tag_id
           AND NOT (TG_OP = 'UPDATE' AND bt.blob_id = OLD.blob_id AND bt.tag_id = OLD.tag_id)
         LIMIT 1;
        IF other IS NOT NULL THEN
            RAISE EXCEPTION 'memory_project_tag_mismatch:none:%,%', other, NEW.tag_id
                USING ERRCODE = 'MW006';
        END IF;
    END IF;
    RETURN NEW;
END
$fn$
"""

# Deferred to commit: the row may be gone by then, and the scalar is read
# under a share lock, so a concurrent UPDATE of the scalar waits for this
# transaction or is waited for. The project GUC is cleared for the read:
# under an armed project the policy on memory_blobs hides a blob of
# another perimeter, and the check would pass by not seeing it.
_TAG_AGREES = """
CREATE FUNCTION memory_blob_tags_agree_with_scalar() RETURNS trigger
LANGUAGE plpgsql SET search_path = public, pg_temp AS $fn$
DECLARE
    caller_org text := current_setting('app.current_org', true);
    caller_project text := current_setting('app.current_project', true);
    scalar uuid;
BEGIN
    IF NEW.tag_kind <> 'project' THEN
        RETURN NULL;
    END IF;
    -- The row's org, never the caller's (comment above _SET_KIND).
    PERFORM set_config('app.current_org', NEW.org_id::text, true);
    PERFORM set_config('app.current_project', '', true);
    PERFORM 1 FROM memory_blob_tags bt
     WHERE bt.blob_id = NEW.blob_id AND bt.tag_id = NEW.tag_id;
    IF FOUND THEN
        SELECT b.project_id INTO scalar
          FROM memory_blobs b
         WHERE b.id = NEW.blob_id AND b.org_id = NEW.org_id
           FOR SHARE;
        IF scalar IS NOT NULL AND scalar <> NEW.tag_id THEN
            RAISE EXCEPTION 'memory_project_tag_mismatch:%:%', scalar, NEW.tag_id
                USING ERRCODE = 'MW006';
        END IF;
    END IF;
    PERFORM set_config('app.current_org', coalesce(caller_org, ''), true);
    PERFORM set_config('app.current_project', coalesce(caller_project, ''), true);
    RETURN NULL;
END
$fn$
"""

_SCALAR_AGREES = """
CREATE FUNCTION memory_blobs_scalar_agrees_with_tags() RETURNS trigger
LANGUAGE plpgsql SET search_path = public, pg_temp AS $fn$
DECLARE
    caller_org text := current_setting('app.current_org', true);
    caller_project text := current_setting('app.current_project', true);
    scalar uuid;
    others text;
BEGIN
    -- The row's org, never the caller's (comment above _SET_KIND).
    PERFORM set_config('app.current_org', NEW.org_id::text, true);
    PERFORM set_config('app.current_project', '', true);
    SELECT b.project_id INTO scalar
      FROM memory_blobs b WHERE b.id = NEW.id AND b.org_id = NEW.org_id;
    IF scalar IS NOT NULL THEN
        SELECT string_agg(bt.tag_id::text, ',' ORDER BY bt.tag_id) INTO others
          FROM memory_blob_tags bt
         WHERE bt.blob_id = NEW.id AND bt.tag_kind = 'project' AND bt.tag_id <> scalar;
        IF others IS NOT NULL THEN
            RAISE EXCEPTION 'memory_project_tag_mismatch:%:%', scalar, others
                USING ERRCODE = 'MW006';
        END IF;
    END IF;
    PERFORM set_config('app.current_org', coalesce(caller_org, ''), true);
    PERFORM set_config('app.current_project', coalesce(caller_project, ''), true);
    RETURN NULL;
END
$fn$
"""

_KIND_IMMUTABLE = """
CREATE FUNCTION tags_kind_is_immutable() RETURNS trigger
LANGUAGE plpgsql SET search_path = public, pg_temp AS $fn$
BEGIN
    IF NEW.kind IS DISTINCT FROM OLD.kind THEN
        RAISE EXCEPTION 'a tag keeps its kind' USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END
$fn$
"""


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    bind = op.get_bind()
    # The derived-blob steps of the realignment look sources up by kind and
    # id: built first so they use it.
    op.create_index("ix_blob_sources_source", "blob_sources", ["source_kind", "source_id"])
    realign(bind)

    op.add_column(
        "memory_blob_tags",
        sa.Column(
            "tag_kind",
            ENUM(name="tag_kind", create_type=False),
            nullable=True,
        ),
    )
    op.execute(
        "UPDATE memory_blob_tags bt SET tag_kind = t.kind FROM tags t WHERE t.id = bt.tag_id"
    )
    op.alter_column("memory_blob_tags", "tag_kind", nullable=False)
    op.create_foreign_key(
        "fk_memory_blob_tags_tag_kind",
        "memory_blob_tags",
        "tags",
        ["tag_id", "tag_kind"],
        ["id", "kind"],
        ondelete="CASCADE",
    )

    op.execute(_KIND_IMMUTABLE)
    op.execute(
        "CREATE TRIGGER trg_tags_kind_is_immutable BEFORE UPDATE OF kind ON tags "
        "FOR EACH ROW EXECUTE FUNCTION tags_kind_is_immutable()"
    )
    op.execute(_SET_KIND)
    op.execute(
        "CREATE TRIGGER trg_memory_blob_tags_set_kind "
        "BEFORE INSERT OR UPDATE ON memory_blob_tags "
        "FOR EACH ROW EXECUTE FUNCTION memory_blob_tags_set_kind()"
    )
    op.create_index(
        "uq_memory_blob_tags_one_project",
        "memory_blob_tags",
        # A blob is (id, org_id): memory_blobs is partitioned by org_id and
        # two orgs can hold blobs with the same id. A key of blob_id alone
        # tied those together (a project tag on one refused one on the
        # other, and the index could not be built over such data), and,
        # being checked on insert before the foreign key, told a writer
        # whether another org's blob had a project (task bb7f1e6c).
        ["org_id", "blob_id"],
        unique=True,
        postgresql_where=sa.text("tag_kind = 'project'"),
    )
    op.execute(_TAG_AGREES)
    op.execute(
        "CREATE CONSTRAINT TRIGGER trg_memory_blob_tags_agree_with_scalar "
        "AFTER INSERT OR UPDATE ON memory_blob_tags "
        "DEFERRABLE INITIALLY DEFERRED "
        "FOR EACH ROW EXECUTE FUNCTION memory_blob_tags_agree_with_scalar()"
    )
    op.execute(_SCALAR_AGREES)
    op.execute(
        "CREATE CONSTRAINT TRIGGER trg_memory_blobs_scalar_agrees_with_tags "
        "AFTER UPDATE OF project_id ON memory_blobs "
        "DEFERRABLE INITIALLY DEFERRED "
        "FOR EACH ROW WHEN (NEW.project_id IS NOT NULL "
        "AND NEW.project_id IS DISTINCT FROM OLD.project_id) "
        "EXECUTE FUNCTION memory_blobs_scalar_agrees_with_tags()"
    )


def downgrade() -> None:
    # The realignment is not undone: it put each blob where its source is,
    # which the revision below reads the same way.
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.execute("DROP TRIGGER trg_memory_blobs_scalar_agrees_with_tags ON memory_blobs")
    op.execute("DROP FUNCTION memory_blobs_scalar_agrees_with_tags()")
    op.execute("DROP TRIGGER trg_memory_blob_tags_agree_with_scalar ON memory_blob_tags")
    op.execute("DROP FUNCTION memory_blob_tags_agree_with_scalar()")
    op.drop_index("uq_memory_blob_tags_one_project", table_name="memory_blob_tags")
    op.execute("DROP TRIGGER trg_memory_blob_tags_set_kind ON memory_blob_tags")
    op.execute("DROP FUNCTION memory_blob_tags_set_kind()")
    op.execute("DROP TRIGGER trg_tags_kind_is_immutable ON tags")
    op.execute("DROP FUNCTION tags_kind_is_immutable()")
    op.drop_constraint("fk_memory_blob_tags_tag_kind", "memory_blob_tags", type_="foreignkey")
    op.drop_column("memory_blob_tags", "tag_kind")
    op.drop_index("ix_blob_sources_source", table_name="blob_sources")
