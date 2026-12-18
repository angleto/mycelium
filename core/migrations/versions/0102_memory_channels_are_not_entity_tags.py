"""Memory channels belong to memory blobs, not to notes or tasks (task eb9bec38).

Until this revision, ``tag_assignment._FREEFORM_KINDS`` admitted
``TagKind.memory_channel`` on notes and tasks, and the search indexers
inherited every tag of the entity onto its index blobs. A note tagged with the
``agent`` memory channel therefore placed its index chunks in the agent memory
lane, where ``whoami`` served them ahead of real agent memories (measured in
production on 2026-12-16 and 2026-12-17: 3 to 4 of 5 ``whoami`` recall entries
came from note ``f8983562`` in another project).

This migration:
1. Removes every ``memory_channel`` row from ``note_tags`` and ``task_tags``.
2. Removes every non-system ``memory_channel`` tag from ``memory_blob_tags`` on
   index blobs (keeping only ``system_key = 'note'`` on note-part and
   note-comment index blobs, and ``system_key = 'task'`` on task and
   task-comment index blobs; free memories are untouched).
3. Installs ``BEFORE INSERT OR UPDATE OF tag_id`` triggers on ``note_tags`` and
   ``task_tags`` so no path that bypasses ``tag_assignment`` can re-introduce a
   ``memory_channel`` tag on a note or a task.

What this does not cover: rows written directly into ``memory_blob_tags`` on an
index blob by a future caller with table privileges; the agent lane separately
filters by ``memory.is_free_memory()`` at retrieval time so index blobs never
enter agent recall regardless of their tags.

Revision ID: 0102
Revises: 0101
Create Date: 2026-12-17
"""

from __future__ import annotations

import logging
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0102"
down_revision: str | None = "0101"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_log = logging.getLogger("alembic.runtime.migration")

_TRIGGER_FN = """
CREATE FUNCTION public.assert_no_memory_channel_entity_tag() RETURNS trigger
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $$
DECLARE
  v_kind tag_kind;
BEGIN
  SELECT t.kind INTO v_kind FROM tags t WHERE t.id = NEW.tag_id;
  IF v_kind = 'memory_channel' THEN
    RAISE EXCEPTION
      'channel.not_entity_tag: memory_channel tag % cannot be attached to %',
      NEW.tag_id, TG_TABLE_NAME
      USING ERRCODE = '23514';
  END IF;
  RETURN NEW;
END;
$$
"""


def cleanup(conn: sa.Connection) -> dict[str, int]:
    """Strip ``memory_channel`` tags from ``note_tags``, ``task_tags``, and
    their search-index blobs (keeping each index's own system channel and
    leaving every free memory untouched). Returns the per-table deleted counts.
    """
    note_tags = (
        conn.execute(
            sa.text(
                """
                DELETE FROM note_tags nt
                USING tags t
                WHERE nt.tag_id = t.id AND t.kind = 'memory_channel'
                """
            )
        ).rowcount
        or 0
    )
    task_tags = (
        conn.execute(
            sa.text(
                """
                DELETE FROM task_tags tt
                USING tags t
                WHERE tt.tag_id = t.id AND t.kind = 'memory_channel'
                """
            )
        ).rowcount
        or 0
    )
    note_blob_tags = (
        conn.execute(
            sa.text(
                """
                DELETE FROM memory_blob_tags mbt
                USING tags t
                WHERE mbt.tag_id = t.id
                  AND t.kind = 'memory_channel'
                  AND t.system_key IS DISTINCT FROM 'note'
                  AND (
                    EXISTS (
                      SELECT 1 FROM note_part_index_pointer np
                      WHERE np.blob_id = mbt.blob_id
                    )
                    OR EXISTS (
                      SELECT 1 FROM comment_index_pointer cp
                      WHERE cp.blob_id = mbt.blob_id AND cp.note_id IS NOT NULL
                    )
                  )
                """
            )
        ).rowcount
        or 0
    )
    task_blob_tags = (
        conn.execute(
            sa.text(
                """
                DELETE FROM memory_blob_tags mbt
                USING tags t
                WHERE mbt.tag_id = t.id
                  AND t.kind = 'memory_channel'
                  AND t.system_key IS DISTINCT FROM 'task'
                  AND (
                    EXISTS (
                      SELECT 1 FROM task_index_pointer tp
                      WHERE tp.blob_id = mbt.blob_id
                    )
                    OR EXISTS (
                      SELECT 1 FROM comment_index_pointer cp
                      WHERE cp.blob_id = mbt.blob_id AND cp.task_id IS NOT NULL
                    )
                  )
                """
            )
        ).rowcount
        or 0
    )
    return {
        "note_tags": note_tags,
        "task_tags": task_tags,
        "note_index_blob_tags": note_blob_tags,
        "task_index_blob_tags": task_blob_tags,
    }


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    counts = cleanup(op.get_bind())
    _log.info("migration 0102 removed memory_channel tags: %s", counts)
    op.execute(_TRIGGER_FN)
    op.execute(
        """
        CREATE TRIGGER trg_note_tags_no_memory_channel
        BEFORE INSERT OR UPDATE OF tag_id ON public.note_tags
        FOR EACH ROW
        EXECUTE FUNCTION public.assert_no_memory_channel_entity_tag()
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_task_tags_no_memory_channel
        BEFORE INSERT OR UPDATE OF tag_id ON public.task_tags
        FOR EACH ROW
        EXECUTE FUNCTION public.assert_no_memory_channel_entity_tag()
        """
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.execute("DROP TRIGGER IF EXISTS trg_task_tags_no_memory_channel ON public.task_tags")
    op.execute("DROP TRIGGER IF EXISTS trg_note_tags_no_memory_channel ON public.note_tags")
    op.execute("DROP FUNCTION IF EXISTS public.assert_no_memory_channel_entity_tag()")
