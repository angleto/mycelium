"""What an email or a note became is written once (task 638b8b73).

``email_messages_link_written_once()`` and ``trg_email_messages_link_written_once``
    ``email_messages.linked_note_id`` and ``linked_task_id`` say which note
    and which task the message was turned into. ``email_to_note`` and
    ``email_to_task`` used to create a fresh target on every call and
    overwrite the link with it, leaving the earlier one orphaned. The
    service now locks the message and answers with the target it already
    has; this trigger is what holds the same line for a path that does not:
    a link may be set on a message that has none, and cleared (the
    ``ON DELETE SET NULL`` of a purged target), but never moved from one
    target to another. The one move it admits is the one ``merge_notes``
    makes: from a note in the trash to the note that ``supersedes`` it,
    which is where the merged note's content went. Without it the email
    kept pointing at the emptied source, and once the source was purged
    the cleared link let the email become a second note. Because the target is created in the same
    transaction that writes the link, the refused UPDATE rolls the would-be
    duplicate back with it.

``uq_note_task_link_one_promotion``
    A note is promoted into one task at most: ``promote_note_to_task``
    marks the note read-only and ``promoted_task_id_for_note`` reads the
    link with ``scalar_one_or_none``. The refusal of a second promotion was
    a read of ``notes.promoted_at`` taken before any lock, so two concurrent
    promotions both passed it and each made a task. The service now locks
    the note; the partial unique index is the database's own statement of
    the rule.

    The index is built plainly rather than CONCURRENTLY: it covers only the
    ``promoted_from`` rows and takes the lock an ordinary build takes. If a
    note already carries two promotions the build would fail on a
    constraint name; the check before it fails instead with the count and
    the query that lists them, because which of the two tasks is the
    promotion is a person's decision, not a migration's.

The links that merges left behind
    A merge made before this revision left the email on the emptied source in
    the trash. Such a link is moved to the note that superseded it, through
    as many merges as there were, stopping at the first note that is out of
    the trash or that holds text. Two targets of one source (a race the
    service now closes) resolve to the one that holds a part of it. The
    downgrade leaves them moved: they name the note that holds the text.

What this does NOT cover: a merge whose source was purged, which cleared the
link and left nothing to follow; a writer that clears a link and sets another in
two statements (the trigger sees two allowed moves; only the service's
lock and its reading of the link keep that from happening), and a note made
from an email by any path other than these two calls (``create_note`` with
the email's text pasted in is a new note, as it should be).

Revision ID: 0113
Revises: 0112
Create Date: 2026-12-08
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0113"
down_revision: str | None = "0112"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_LINK_WRITTEN_ONCE = """
CREATE FUNCTION email_messages_link_written_once() RETURNS trigger
LANGUAGE plpgsql SET search_path = public, pg_temp AS $fn$
BEGIN
    IF OLD.linked_note_id IS NOT NULL AND NEW.linked_note_id IS NOT NULL
       AND NEW.linked_note_id <> OLD.linked_note_id
       AND NOT EXISTS (
           SELECT 1 FROM notes n
           JOIN note_note_link l
             ON l.child_note_id = n.id AND l.parent_note_id = NEW.linked_note_id
            AND l.kind = 'supersedes'
           WHERE n.id = OLD.linked_note_id AND n.deleted_at IS NOT NULL
       ) THEN
        RAISE EXCEPTION 'email_messages.linked_note_id is written once: % already became note %',
            OLD.id, OLD.linked_note_id
            USING ERRCODE = 'check_violation';
    END IF;
    IF OLD.linked_task_id IS NOT NULL AND NEW.linked_task_id IS NOT NULL
       AND NEW.linked_task_id <> OLD.linked_task_id THEN
        RAISE EXCEPTION 'email_messages.linked_task_id is written once: % already became task %',
            OLD.id, OLD.linked_task_id
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END
$fn$
"""

# Its own name so a test runs it against real rows.
FOLLOW_MERGES = """
WITH RECURSIVE moved AS (
    SELECT e.id AS email_id, e.linked_note_id AS note_id, ARRAY[e.linked_note_id] AS seen
    FROM email_messages e
    WHERE e.linked_note_id IS NOT NULL
    UNION ALL
    SELECT m.email_id, t.note_id, m.seen || t.note_id
    FROM moved m
    JOIN notes n ON n.id = m.note_id AND n.deleted_at IS NOT NULL
    CROSS JOIN LATERAL (
        SELECT l.parent_note_id AS note_id
        FROM note_note_link l
        WHERE l.child_note_id = m.note_id AND l.kind = 'supersedes'
        ORDER BY EXISTS (
                     SELECT 1 FROM note_part p
                     WHERE p.note_id = l.parent_note_id AND p.merged_from_note_id = m.note_id
                 ) DESC,
                 l.created_at DESC, l.id
        LIMIT 1
    ) t
    WHERE NOT EXISTS (SELECT 1 FROM note_part p WHERE p.note_id = m.note_id)
      AND t.note_id <> ALL (m.seen)
)
UPDATE email_messages e
SET linked_note_id = last.note_id, version = e.version + 1
FROM (
    SELECT DISTINCT ON (email_id) email_id, note_id
    FROM moved
    ORDER BY email_id, cardinality(seen) DESC
) last
WHERE e.id = last.email_id AND e.linked_note_id <> last.note_id
"""

_DUPLICATED_NOTES = (
    "SELECT note_id FROM note_task_link WHERE kind = 'promoted_from' "
    "GROUP BY note_id HAVING count(*) > 1"
)


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    # Before the trigger, which admits one step of a chain and not two.
    op.execute(FOLLOW_MERGES)
    op.execute(_LINK_WRITTEN_ONCE)
    op.execute(
        "CREATE TRIGGER trg_email_messages_link_written_once "
        "BEFORE UPDATE OF linked_note_id, linked_task_id ON email_messages "
        "FOR EACH ROW EXECUTE FUNCTION email_messages_link_written_once()"
    )
    duplicated = op.get_bind().execute(sa.text(_DUPLICATED_NOTES)).scalars().all()
    if duplicated:
        raise RuntimeError(
            f"{len(duplicated)} note(s) carry more than one 'promoted_from' link, so "
            "uq_note_task_link_one_promotion cannot be built. Which task is the promotion "
            f"is a person's call: list the notes with `{_DUPLICATED_NOTES}`, keep one link "
            "per note, and run the migration again"
        )
    op.create_index(
        "uq_note_task_link_one_promotion",
        "note_task_link",
        ["note_id"],
        unique=True,
        postgresql_where=sa.text("kind = 'promoted_from'"),
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.drop_index("uq_note_task_link_one_promotion", table_name="note_task_link")
    op.execute("DROP TRIGGER trg_email_messages_link_written_once ON email_messages")
    op.execute("DROP FUNCTION email_messages_link_written_once()")
