"""What a model wrote from a note is recorded as a fact, so the note's erasure
reaches it (task ef7d062d, docs/adr/0106).

The erasure of a note left every note a model had generated from it: a
distillation, a pattern, a season, a revision. The independent verification
measured it on 2.6.3 (eval scenario ``erasure_propagation``, 3 events out of
3): after ``gdpr_erase_note`` of the source the distillation was still the
first hit of the query that found the source. The lineage existed only as a
``hypha_of`` row of ``note_note_link``, which is a person's assertion: anyone
holding the link scope may remove it, a person may draw it between two notes
nobody generated, and the erasure did not read it.

``note_derivation``
    One row per (source, derived) pair, written in the transaction that
    creates the derived note. The application inserts and reads the rows and
    neither updates nor deletes one: a derivation is what happened, not an
    opinion about two notes. The foreign keys' actions run as the table's
    owner, so the delete of either note still removes the row. A trigger
    refuses a pair whose notes are not both in the row's workspace (under
    row-level security a note of another workspace reads as absent, so the
    row is refused either way). Row-level security binds a row to its
    workspace, FORCE, like every table of tenant data.

``notes_generated_have_a_source`` (constraint trigger, deferred)
    A note carrying ``origin_model_id`` (ADR-0043: a model wrote it) must
    have at least one derivation row when its transaction commits. This is
    what keeps a new generator from forgetting the row: the generator that
    forgets is refused at its first commit, in its first test. It fires on
    the insert and on a write of ``origin_model_id``, not on other updates,
    so a generated note whose source was later deleted for good stays
    editable.

Backfill: one row for every ``hypha_of`` link whose child a model wrote
(``origin_model_id`` set, both notes in one workspace), and one from every
revised proposal to its revision (``revises_note_id``). A generated note
whose source is already gone has no row and cannot get one: what its source
was is not recorded anywhere. The upgrade counts them per workspace and
declares them in its log as a warning; the query that finds them is in the
ADR, and an erasure of such a note reaches the note and what was written from
it, not the source that is already gone.

``generation_source`` also gets a row for every part that came out of another
note (``moved_part_id``) and for every note that received such a part
(``host_note_id``): from ``merged_from_note_id`` of the live and the binned
parts, which names the last merge, and from the revisions of every note that
held a part, read in the order of each note's first photograph, which tell
the earlier ones, also of a part since deleted for good. Both tables hold the
whole lineage of a text and not its last step, so the backfill then adds to
every row what its source itself came from; and to every free memory that
cites a note or a part, every fact read in a note (``kg_edge_id``) and every
entity linked to a note, the notes that note came from. Without that, a
memory or a fact read in a distillation stopped naming the source once the
distillation was purged (verification of d154ad98).

``entity_revision_no_update_sealed`` lets a sealed revision lose the pointer to
the revision it restored, once that one is gone. The foreign key sets it to
null and the trigger refused it, so deleting a revision that somebody had
restored failed: an erasure that takes the revisions of a host, and the
retention that thins them.

``ingest_items.last_outcome`` gains ``erased``: the erasure leaves the row of
the reference the note came from as a tombstone with no content, so a
connector delivering the same reference again does not bring the note back.

``email_messages.erased_at``: the copy of a message a note was made from
becomes a tombstone when the note is erased (no content, the provider's id
kept), so the next sync does not store it again.

``activity_log_open_erasure(notes, parts, tasks, comments)`` and
``activity_log_redact_erasure(erasure)`` (SECURITY DEFINER)
    (the first also takes the tasks whose text the erasure empties and the
    task comments it deletes: their rows are redacted the same way, and a
    declared task must read as a tombstone, no title and no description,
    when the redaction runs)
    The log is append-only and the application holds no UPDATE on it. A row
    about an erased note (its subject, or a mention in its ``diff``) can hold
    the note's text: the edit of a part logged the words it wrote, until the
    revision that made it log the names of the fields. The first function
    also finds the parts of the declared notes already deleted for good,
    which the application cannot name, from the notes' revisions, the log's
    own record of the parts created in them and the record of the parts
    written or moved out of them. The
    redaction replaces the ``diff`` of those rows with a marker, and only of
    those. The application can write any row it likes into the log, so the
    ids are not taken on its word: the erasure declares them to
    ``activity_log_open_erasure`` before it deletes anything, which checks
    that they are notes and parts of the caller's workspace and records them
    against the current transaction in ``activity_log_erasure_pending`` (no
    grant to the application). ``activity_log_redact_erasure`` then takes the
    ``gdpr_erase`` row the erasure wrote, and refuses unless the row was
    written in this transaction, every id in it is a whole uuid, none of
    them exists any more, and they are exactly the ones declared; it
    consumes the declaration, so a second call is refused. A row is matched
    by an id as a whole value: its subject, or a quoted uuid in its
    ``diff``. The append-only trigger lets an UPDATE through only inside it,
    only on ``diff``, and only to the marker; a DELETE is refused as before.

``generation_source``
    What a model read when it wrote something that is not a note derived
    from a note: a note written from an email message, a Telegram
    assistant's reply, a drafted email reply, a task or a task comment the
    assistant wrote. One row per (output, source), exactly one output
    (``derived_note_id``, ``telegram_job_id``, ``email_job_id``, ``task_id``,
    ``comment_id``) and one source (``source_note_id``,
    ``source_email_message_id``); a note written from a note stays in
    ``note_derivation``, and a check refuses the pair here. Inserted and read
    by the application, never updated nor deleted; the foreign keys take the
    rows with either side. A trigger refuses an output and a source of
    different workspaces. ``notes_generated_have_a_source`` accepts a row
    here as the source of a generated note.

``email_responder_jobs.status`` gains ``erased``: a reply drafted from a
message or a note an erasure reached stays as a tombstone with no draft,
so the message it answers is not drafted again.

``telegram_assistant_jobs.unbound_at``, ``telegram_conversations.user_id``
and ``unbound_at``: when the chat binding a reply or a conversation was
written under was removed or moved to another chat, which makes them
deleted content; a binding restored clears it. A trigger on
``telegram_links`` keeps them; the backfill marks the replies and the
conversations of chats bound to nobody now as unbound now. The conversation
names the user of its chat, so it goes with the user; a trigger on the jobs
takes from the conversation the turns of a job that goes, so a workspace
deleted takes its turns too. The worker purges what is deleted after the
retention window (docs/adr/0106).

``email_responder_jobs.on_demand``: the draft was asked for by a member
(``enqueue_draft``), as opposed to queued by the mailbox's sync. A sync
draft is the mailbox's, whoever the sync ran as; an on-demand draft is the
member's. Every insert states it (no default). The rows before this
revision cannot be told apart -- the sync runs as an owner or as whoever
started it, the same ``user_id`` an on-demand job records -- so they count
as the mailbox's, the reading that never deletes a valid draft.

``telegram_assistant_jobs.membership_ended_at`` and
``email_responder_jobs.membership_ended_at``: when the membership of the
job's user in the job's workspace ended, which makes the reply, and an
on-demand draft, deleted content; a membership made again clears it. A
trigger on ``memberships`` keeps them; the backfill marks the replies of
users who are no longer members as ended now.

``notifications.subject_task_id``: the task a notification's text quotes
(a coordination offer, claim, decline or handoff), which dispatch does not
read, unlike ``task_id``; backfilled from ``dedupe_key``. The erasure deletes
the notifications quoting a task it turns into a tombstone.

``email_messages.erased_message_id_sha256``: the tombstone keeps the
SHA-256 of the message's ``Message-ID`` header, not the header, so a sync
that lists the message under another provider id (an IMAP mailbox whose
UIDVALIDITY was reset) recognises it and stores nothing.

The downgrade is lossy by design: the code before this revision has no
column for an email tombstone, an erased draft or an erased reference. It
keeps every row and drops the markers: an erased reference reads as
``target_deleted``, which that code does not bring back either; an erased
draft reads as ``rejected``; an email tombstone, whose content was emptied
by the erasure, reads as an empty message, and an upgrade again does not
make it a tombstone. Nothing erased comes back through the round trip; the
marker does not either.

Revision ID: 0120
Revises: 0119
Create Date: 2026-12-07
"""

from __future__ import annotations

import logging
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID as PG_UUID

from mycelium_core.migration_rls import create_owner_session_policy

revision: str = "0120"
down_revision: str | None = "0119"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ORG_PRED = "org_id = (NULLIF(current_setting('app.current_org'::text, true), ''::text))::uuid"

_T = "note_derivation"
_G = "generation_source"


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.create_table(
        _T,
        sa.Column("org_id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column("source_note_id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column("derived_note_id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("source_note_id", "derived_note_id", name=f"pk_{_T}"),
        sa.ForeignKeyConstraint(
            ["org_id"],
            ["organizations.id"],
            name=f"fk_{_T}_org_id_organizations",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["source_note_id"],
            ["notes.id"],
            name=f"fk_{_T}_source_note_id_notes",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["derived_note_id"],
            ["notes.id"],
            name=f"fk_{_T}_derived_note_id_notes",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint("source_note_id <> derived_note_id", name=f"ck_{_T}_not_itself"),
    )
    op.create_index(f"ix_{_T}_derived_note_id", _T, ["derived_note_id"])
    op.create_index(f"ix_{_T}_org_id", _T, ["org_id"])
    op.execute(f"ALTER TABLE {_T} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {_T} FORCE ROW LEVEL SECURITY")
    op.execute(f"CREATE POLICY p_{_T} ON {_T} USING ({_ORG_PRED}) WITH CHECK ({_ORG_PRED})")
    create_owner_session_policy(op.get_bind(), _T)
    # The privilege is the guarantee: neither UPDATE nor DELETE. The rows go
    # with either note, through the foreign keys, which run as the owner.
    op.execute(f"GRANT SELECT, INSERT ON TABLE {_T} TO mycelium_app")
    op.execute(_SAME_WORKSPACE)
    op.execute(
        f"CREATE TRIGGER trg_{_T}_same_workspace BEFORE INSERT ON {_T} "
        "FOR EACH ROW EXECUTE FUNCTION note_derivation_same_workspace()"
    )
    op.execute(_BACKFILL_LINKS)
    op.execute(_BACKFILL_REVISIONS)
    op.add_column(
        "notifications",
        sa.Column(
            "subject_task_id",
            PG_UUID(as_uuid=True),
            sa.ForeignKey("tasks.id", ondelete="CASCADE"),
            nullable=True,
        ),
    )
    op.create_index(
        "ix_notifications_subject_task_id",
        "notifications",
        ["subject_task_id"],
        postgresql_where=sa.text("subject_task_id IS NOT NULL"),
    )
    op.execute(_BACKFILL_SUBJECTS)
    op.execute(_BACKFILL_HANDOFF_SUBJECTS)
    op.add_column(
        "telegram_assistant_jobs",
        sa.Column("unbound_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "telegram_conversations",
        sa.Column(
            "user_id",
            PG_UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=True,
        ),
    )
    op.add_column(
        "telegram_conversations",
        sa.Column("unbound_at", sa.DateTime(timezone=True), nullable=True),
    )
    for table in ("telegram_assistant_jobs", "telegram_conversations"):
        op.create_index(
            f"ix_{table}_unbound_at",
            table,
            ["unbound_at"],
            postgresql_where=sa.text("unbound_at IS NOT NULL"),
        )
    op.create_index(
        "ix_email_responder_jobs_rejected",
        "email_responder_jobs",
        ["finished_at"],
        postgresql_where=sa.text("status = 'rejected' AND draft_reply IS NOT NULL"),
    )
    op.execute(_BACKFILL_BINDINGS)
    op.execute(_BINDING_CHANGED)
    op.execute(
        "CREATE TRIGGER trg_telegram_links_binding_changed"
        " AFTER INSERT OR DELETE OR UPDATE OF chat_id ON telegram_links"
        " FOR EACH ROW EXECUTE FUNCTION telegram_binding_changed()"
    )
    op.execute(_JOB_GONE)
    op.add_column(
        "email_responder_jobs",
        sa.Column("on_demand", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.alter_column("email_responder_jobs", "on_demand", server_default=None)
    for table in ("telegram_assistant_jobs", "email_responder_jobs"):
        op.add_column(
            table, sa.Column("membership_ended_at", sa.DateTime(timezone=True), nullable=True)
        )
        op.create_index(
            f"ix_{table}_membership_ended_at",
            table,
            ["membership_ended_at"],
            postgresql_where=sa.text("membership_ended_at IS NOT NULL"),
        )
    op.execute(_BACKFILL_MEMBERSHIPS)
    op.execute(_MEMBERSHIP_CHANGED)
    op.execute(
        "CREATE TRIGGER trg_memberships_outputs_follow"
        " AFTER INSERT OR DELETE ON memberships"
        " FOR EACH ROW EXECUTE FUNCTION membership_outputs_follow()"
    )
    op.execute(
        "CREATE TRIGGER trg_telegram_assistant_jobs_take_their_turns"
        " AFTER DELETE ON telegram_assistant_jobs"
        " FOR EACH ROW EXECUTE FUNCTION telegram_job_takes_its_turns()"
    )
    orphans = (
        op.get_bind()
        .execute(
            sa.text(
                "SELECT n.org_id, count(*) FROM notes n WHERE n.origin_model_id IS NOT NULL "
                f"AND NOT EXISTS (SELECT 1 FROM {_T} d WHERE d.derived_note_id = n.id) "
                "GROUP BY n.org_id ORDER BY n.org_id"
            )
        )
        .all()
    )
    log = logging.getLogger("alembic.runtime.migration")
    (log.warning if orphans else log.info)(
        "0120: %d generated note(s) record no source: what they were written from "
        "was deleted before the derivation was recorded",
        sum(int(n) for _, n in orphans),
    )
    for org_id, n in orphans:
        log.warning("0120: workspace %s: %d generated note(s) with no recorded source", org_id, n)
    op.execute(_GENERATED_HAVE_A_SOURCE)
    op.execute(
        "CREATE CONSTRAINT TRIGGER trg_notes_generated_have_a_source "
        "AFTER INSERT OR UPDATE OF origin_model_id ON notes "
        "DEFERRABLE INITIALLY DEFERRED FOR EACH ROW "
        "WHEN (NEW.origin_model_id IS NOT NULL) "
        "EXECUTE FUNCTION notes_generated_have_a_source()"
    )
    op.execute(
        "ALTER TABLE ingest_items DROP CONSTRAINT ck_ingest_items_ck_ingest_items_last_outcome"
    )
    op.execute(_LAST_OUTCOME.format(extra=", 'erased'"))
    op.add_column(
        "email_messages", sa.Column("erased_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column(
        "email_messages",
        sa.Column("erased_message_id_sha256", sa.LargeBinary(), nullable=True),
    )
    op.create_index(
        "ix_email_messages_erased_message_id_sha256",
        "email_messages",
        ["account_id", "erased_message_id_sha256"],
        postgresql_where=sa.text("erased_message_id_sha256 IS NOT NULL"),
    )
    op.execute(
        "ALTER TABLE email_responder_jobs "
        "DROP CONSTRAINT ck_email_responder_jobs_ck_email_responder_jobs_status"
    )
    op.execute(_JOB_STATUS.format(extra=", 'erased'"))
    op.execute(_GENERATION_SOURCE)
    # Before the trigger below, which admits a live part only: a merged part
    # may be in the bin.
    for statement in _BACKFILL_LINEAGE:
        op.execute(statement)
    op.execute(_SEALED.format(pointer=_POINTER_OF_A_GONE_REVISION))
    for col in (
        "derived_note_id",
        "telegram_job_id",
        "email_job_id",
        "task_id",
        "comment_id",
        "part_id",
        "moved_part_id",
        "host_note_id",
        "kg_edge_id",
        "source_note_id",
        "source_email_message_id",
    ):
        op.create_index(f"ix_{_G}_{col}", _G, [col], postgresql_where=sa.text(f"{col} IS NOT NULL"))
    op.create_index(f"ix_{_G}_org_id", _G, ["org_id"])
    op.execute(f"ALTER TABLE {_G} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {_G} FORCE ROW LEVEL SECURITY")
    op.execute(f"CREATE POLICY p_{_G} ON {_G} USING ({_ORG_PRED}) WITH CHECK ({_ORG_PRED})")
    create_owner_session_policy(op.get_bind(), _G)
    op.execute(f"GRANT SELECT, INSERT ON TABLE {_G} TO mycelium_app")
    op.execute(_GENERATION_SAME_WORKSPACE)
    op.execute(
        f"CREATE TRIGGER trg_{_G}_same_workspace BEFORE INSERT ON {_G} "
        "FOR EACH ROW EXECUTE FUNCTION generation_source_same_workspace()"
    )
    op.execute(_PENDING)
    op.execute(f"ALTER TABLE {_P} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {_P} FORCE ROW LEVEL SECURITY")
    op.execute(f"CREATE POLICY p_{_P} ON {_P} USING ({_ORG_PRED}) WITH CHECK ({_ORG_PRED})")
    create_owner_session_policy(op.get_bind(), _P)
    op.execute(_APPEND_ONLY)
    op.execute("DROP TRIGGER trg_activity_log_append_only ON activity_log")
    op.execute(
        "CREATE TRIGGER trg_activity_log_append_only BEFORE DELETE OR UPDATE ON activity_log "
        "FOR EACH ROW EXECUTE FUNCTION activity_log_append_only()"
    )
    for body, sig in ((_GONE, _GONE_SIG), (_OPEN, _OPEN_SIG), (_REDACT, _REDACT_SIG)):
        op.execute(body)
        op.execute(f"REVOKE ALL ON FUNCTION {sig} FROM PUBLIC")
        op.execute(f"GRANT EXECUTE ON FUNCTION {sig} TO mycelium_app")


_LAST_OUTCOME = (
    "ALTER TABLE ingest_items ADD CONSTRAINT ck_ingest_items_ck_ingest_items_last_outcome CHECK ("
    "last_outcome IN ('created', 'updated', 'unchanged', 'kept_local_edits', "
    "'target_deleted'{extra}))"
)

_JOB_STATUS = (
    "ALTER TABLE email_responder_jobs "
    "ADD CONSTRAINT ck_email_responder_jobs_ck_email_responder_jobs_status CHECK ("
    "status IN ('pending', 'running', 'drafted', 'sent', 'rejected', 'failed'{extra}))"
)

# Exactly one output and one source per row; a note written from a note is
# ``note_derivation``'s, so the erasure reads that pair in one place.
# ``part_id`` is a part a model wrote into a note that is not its own (a
# handoff in a task's work note); ``moved_part_id`` is a part a merge moved
# out of the source into another note. Neither has a foreign key: a part
# binned and restored moves between ``note_part`` and ``note_part_trash``
# under one id, and a cascade would lose the record at the first of the two.
# ``host_note_id`` is a note that received text of the source without being
# written from it (a merge into it, a handoff written into it), and keeps
# the row after the part has moved on or was deleted for good: the erasure
# finds the hosts by it, and a writer orders its locks by it. ``kg_edge_id``
# is a fact read from the source.
_GENERATION_SOURCE = f"""
CREATE TABLE {_G} (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    org_id uuid NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
    derived_note_id uuid REFERENCES notes(id) ON DELETE CASCADE,
    telegram_job_id uuid REFERENCES telegram_assistant_jobs(id) ON DELETE CASCADE,
    email_job_id uuid REFERENCES email_responder_jobs(id) ON DELETE CASCADE,
    task_id uuid REFERENCES tasks(id) ON DELETE CASCADE,
    comment_id uuid REFERENCES comments(id) ON DELETE CASCADE,
    part_id uuid,
    moved_part_id uuid,
    host_note_id uuid REFERENCES notes(id) ON DELETE CASCADE,
    kg_edge_id uuid REFERENCES kg_edge(id) ON DELETE CASCADE,
    source_note_id uuid REFERENCES notes(id) ON DELETE CASCADE,
    source_email_message_id uuid REFERENCES email_messages(id) ON DELETE CASCADE,
    created_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_{_G}_one_output
        CHECK (num_nonnulls(derived_note_id, telegram_job_id, email_job_id, task_id, comment_id,
                            part_id, moved_part_id, host_note_id, kg_edge_id) = 1),
    CONSTRAINT ck_{_G}_one_source
        CHECK (num_nonnulls(source_note_id, source_email_message_id) = 1),
    CONSTRAINT ck_{_G}_note_from_note_is_a_derivation
        CHECK (derived_note_id IS NULL OR source_note_id IS NULL),
    CONSTRAINT ck_{_G}_not_its_own_host
        CHECK (host_note_id <> source_note_id),
    CONSTRAINT uq_{_G}_pair UNIQUE NULLS NOT DISTINCT
        (derived_note_id, telegram_job_id, email_job_id, task_id, comment_id, part_id,
         moved_part_id, host_note_id, kg_edge_id, source_note_id, source_email_message_id)
)
"""

_SEALED = """
CREATE OR REPLACE FUNCTION entity_revision_no_update_sealed() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  IF OLD.sealed_at IS NOT NULL THEN
    IF ROW(NEW.entity_kind, NEW.entity_id, NEW.snapshot, NEW.changed_fields, NEW.channel,
           NEW.actor_id, NEW.actor_kind, NEW.actor_subject_id, NEW.edit_session_id,
           NEW.version_from, NEW.version_to, NEW.edit_count, NEW.started_at,
           NEW.last_edit_at, NEW.sealed_at, NEW.org_id)
       IS DISTINCT FROM
       ROW(OLD.entity_kind, OLD.entity_id, OLD.snapshot, OLD.changed_fields, OLD.channel,
           OLD.actor_id, OLD.actor_kind, OLD.actor_subject_id, OLD.edit_session_id,
           OLD.version_from, OLD.version_to, OLD.edit_count, OLD.started_at,
           OLD.last_edit_at, OLD.sealed_at, OLD.org_id)
       OR (NEW.restored_from IS DISTINCT FROM OLD.restored_from{pointer})
    THEN
      RAISE EXCEPTION 'entity_revision % is sealed and cannot be updated', OLD.id
        USING ERRCODE = 'check_violation';
    END IF;
  END IF;
  RETURN NEW;
END;
$$
"""
_POINTER_OF_A_GONE_REVISION = """
           AND NOT (NEW.restored_from IS NULL AND NOT EXISTS (
                 SELECT 1 FROM entity_revision r WHERE r.id = OLD.restored_from))"""

# The parts a merge moved, and the notes that received them. Two histories
# say where a part has been: ``merged_from_note_id`` of a live or binned part
# (the last merge), and the revisions of every note that held it, read in the
# order of each note's first photograph, the note holding it now last. Every
# note that held the part before another is a source of the part and of that
# later note, which received its text (a host). A part deleted for good is
# read from the revisions alone: its last photographer received it.
# What this cannot tell: a part merged back into a note that held it before
# keeps that note's first photograph, so the note counts as an earlier holder
# only. Measured on the checker's two histories of 21 December 2026 (task
# ef7d062d): a part merged into a host and deleted for good, and a host
# distilled with a part now in the bin.
_BACKFILL_MERGED_PARTS = f"""
INSERT INTO {_G} (org_id, moved_part_id, host_note_id, source_note_id)
WITH part AS (
    SELECT id, org_id, note_id, merged_from_note_id FROM note_part
    UNION ALL
    SELECT id, org_id, note_id, merged_from_note_id FROM note_part_trash
), photographed AS (
    SELECT r.org_id, r.entity_id AS note_id, p ->> 'id' AS part_id,
           min(r.started_at) AS first_at
    FROM entity_revision r
    CROSS JOIN LATERAL jsonb_array_elements(
        CASE WHEN jsonb_typeof(r.snapshot -> 'parts') = 'array'
             THEN r.snapshot -> 'parts' ELSE '[]'::jsonb END) p
    WHERE r.entity_kind = 'note'
      AND (p ->> 'id') ~ '^[0-9a-f]{{8}}-[0-9a-f]{{4}}-[0-9a-f]{{4}}-[0-9a-f]{{4}}-[0-9a-f]{{12}}$'
    GROUP BY r.org_id, r.entity_id, p ->> 'id'
), held AS (
    -- Every note that held the part, in the order it first did: those its
    -- revisions photographed, and the one holding it now, last.
    SELECT ph.org_id, ph.part_id::uuid AS part_id, ph.note_id, ph.first_at
    FROM photographed ph
    JOIN notes n ON n.id = ph.note_id AND n.org_id = ph.org_id
    WHERE NOT EXISTS (
        SELECT 1 FROM part WHERE part.id::text = ph.part_id AND part.note_id = ph.note_id)
    UNION ALL
    SELECT part.org_id, part.id, part.note_id, 'infinity'::timestamptz
    FROM part
), passed AS (
    -- Each note that held the part before another gave it its text.
    SELECT earlier.org_id, earlier.part_id, earlier.note_id AS source_id,
           later.note_id AS holder_id
    FROM held earlier
    JOIN held later ON later.part_id = earlier.part_id AND later.org_id = earlier.org_id
     AND (later.first_at, later.note_id::text) > (earlier.first_at, earlier.note_id::text)
    WHERE earlier.note_id <> later.note_id
    UNION
    SELECT part.org_id, part.id, part.merged_from_note_id, part.note_id
    FROM part JOIN notes n ON n.id = part.merged_from_note_id AND n.org_id = part.org_id
    WHERE part.merged_from_note_id <> part.note_id
)
SELECT org_id, part_id, NULL::uuid, source_id FROM passed
UNION
SELECT org_id, NULL::uuid, holder_id, source_id FROM passed
ON CONFLICT DO NOTHING
"""

# (note, a note its text came from), followed to the origin: what a model
# wrote it from, and what its parts came from, live or in its part bin.
_LINEAGE = f"""
CREATE TEMPORARY TABLE note_lineage_backfill ON COMMIT DROP AS
WITH RECURSIVE part AS (
    SELECT id, note_id FROM note_part
    UNION ALL
    SELECT id, note_id FROM note_part_trash
), step AS (
    SELECT derived_note_id AS note_id, source_note_id FROM {_T}
    UNION
    SELECT p.note_id, g.source_note_id
    FROM {_G} g JOIN part p ON p.id = coalesce(g.part_id, g.moved_part_id)
    WHERE g.source_note_id IS NOT NULL
), whole AS (
    SELECT note_id, source_note_id FROM step
    UNION
    SELECT w.note_id, s.source_note_id
    FROM whole w JOIN step s ON s.note_id = w.source_note_id
)
SELECT note_id, source_note_id FROM whole WHERE note_id <> source_note_id
"""

# A part, and a host, came from what their source came from.
_BACKFILL_WHOLE_PARTS = f"""
INSERT INTO {_G} (org_id, moved_part_id, host_note_id, source_note_id)
SELECT DISTINCT g.org_id, g.moved_part_id, g.host_note_id, l.source_note_id
FROM {_G} g JOIN note_lineage_backfill l ON l.note_id = g.source_note_id
WHERE (g.moved_part_id IS NOT NULL OR g.host_note_id IS NOT NULL)
  AND l.source_note_id IS DISTINCT FROM g.host_note_id
ON CONFLICT DO NOTHING
"""

_BACKFILL_WHOLE_NOTES = f"""
INSERT INTO {_T} (org_id, source_note_id, derived_note_id)
SELECT DISTINCT d.org_id, l.source_note_id, d.derived_note_id
FROM {_T} d JOIN note_lineage_backfill l ON l.note_id = d.derived_note_id
ON CONFLICT DO NOTHING
"""

# A memory citing a note, or a part of one, cites what that note came from
# (``note_lineage.cited_with_origins``). Only a free memory: the index of a
# note part cites the part alone, and goes with it.
_BACKFILL_MEMORIES = """
INSERT INTO blob_sources (blob_id, org_id, source_kind, source_id, chunk_index)
WITH cited AS (
    SELECT bs.blob_id, bs.org_id, n.id AS note_id
    FROM blob_sources bs JOIN notes n ON n.id::text = bs.source_id AND n.org_id = bs.org_id
    WHERE bs.source_kind = 'note'
    UNION
    SELECT bs.blob_id, bs.org_id, p.note_id
    FROM blob_sources bs
    JOIN (SELECT id, org_id, note_id FROM note_part
          UNION ALL SELECT id, org_id, note_id FROM note_part_trash) p
      ON p.id::text = bs.source_id AND p.org_id = bs.org_id
    WHERE bs.source_kind = 'note_part'
)
SELECT DISTINCT c.blob_id, c.org_id, 'note', o.note_id::text, 0
FROM cited c
CROSS JOIN LATERAL (
    SELECT c.note_id
    UNION SELECT l.source_note_id FROM note_lineage_backfill l WHERE l.note_id = c.note_id
) o
WHERE NOT EXISTS (SELECT 1 FROM note_part_index_pointer x WHERE x.blob_id = c.blob_id)
  AND NOT EXISTS (SELECT 1 FROM task_index_pointer x WHERE x.blob_id = c.blob_id)
  AND NOT EXISTS (SELECT 1 FROM comment_index_pointer x WHERE x.blob_id = c.blob_id)
ON CONFLICT DO NOTHING
"""

# A fact, and an entity, read from a note came from what that note came
# from (``kg.add_fact``, ``kg._link_entity_source``).
_BACKFILL_FACTS = f"""
INSERT INTO {_G} (org_id, kg_edge_id, source_note_id)
SELECT e.org_id, e.id, e.source_note_id FROM kg_edge e WHERE e.source_note_id IS NOT NULL
UNION
SELECT e.org_id, e.id, l.source_note_id
FROM kg_edge e JOIN note_lineage_backfill l ON l.note_id = e.source_note_id
ON CONFLICT DO NOTHING
"""

_BACKFILL_ENTITIES = """
INSERT INTO kg_entity_source (org_id, entity_id, source_note_id)
SELECT DISTINCT s.org_id, s.entity_id, l.source_note_id
FROM kg_entity_source s JOIN note_lineage_backfill l ON l.note_id = s.source_note_id
ON CONFLICT DO NOTHING
"""

# In this order, after ``_BACKFILL_LINKS`` and ``_BACKFILL_REVISIONS``: what
# a merge moved, the lineage of every note, then everything recorded from a
# note gets that note's lineage. The tests replay the same tuple.
_BACKFILL_LINEAGE = (
    _BACKFILL_MERGED_PARTS,
    _LINEAGE,
    _BACKFILL_WHOLE_PARTS,
    _BACKFILL_WHOLE_NOTES,
    _BACKFILL_MEMORIES,
    _BACKFILL_FACTS,
    _BACKFILL_ENTITIES,
    "DROP TABLE note_lineage_backfill",
)

# Read as the caller, like ``note_derivation_same_workspace``: under row-level
# security a row of another workspace is absent, and the pair is refused.
_GENERATION_SAME_WORKSPACE = """
CREATE FUNCTION generation_source_same_workspace() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  IF (NEW.derived_note_id IS NOT NULL AND NOT EXISTS (
        SELECT 1 FROM notes WHERE id = NEW.derived_note_id AND org_id = NEW.org_id))
     OR (NEW.telegram_job_id IS NOT NULL AND NOT EXISTS (
        SELECT 1 FROM telegram_assistant_jobs
         WHERE id = NEW.telegram_job_id AND org_id = NEW.org_id))
     OR (NEW.email_job_id IS NOT NULL AND NOT EXISTS (
        SELECT 1 FROM email_responder_jobs WHERE id = NEW.email_job_id AND org_id = NEW.org_id))
     OR (NEW.task_id IS NOT NULL AND NOT EXISTS (
        SELECT 1 FROM tasks WHERE id = NEW.task_id AND org_id = NEW.org_id))
     OR (NEW.comment_id IS NOT NULL AND NOT EXISTS (
        SELECT 1 FROM comments WHERE id = NEW.comment_id AND org_id = NEW.org_id))
     OR (NEW.part_id IS NOT NULL AND NOT EXISTS (
        SELECT 1 FROM note_part WHERE id = NEW.part_id AND org_id = NEW.org_id))
     OR (NEW.moved_part_id IS NOT NULL AND NOT EXISTS (
        SELECT 1 FROM note_part WHERE id = NEW.moved_part_id AND org_id = NEW.org_id))
     OR (NEW.host_note_id IS NOT NULL AND NOT EXISTS (
        SELECT 1 FROM notes WHERE id = NEW.host_note_id AND org_id = NEW.org_id))
     OR (NEW.kg_edge_id IS NOT NULL AND NOT EXISTS (
        SELECT 1 FROM kg_edge WHERE id = NEW.kg_edge_id AND org_id = NEW.org_id))
     OR (NEW.source_note_id IS NOT NULL AND NOT EXISTS (
        SELECT 1 FROM notes WHERE id = NEW.source_note_id AND org_id = NEW.org_id))
     OR (NEW.source_email_message_id IS NOT NULL AND NOT EXISTS (
        SELECT 1 FROM email_messages
         WHERE id = NEW.source_email_message_id AND org_id = NEW.org_id))
  THEN
    RAISE EXCEPTION 'a model writes only from what its own workspace holds'
      USING ERRCODE = 'check_violation';
  END IF;
  RETURN NEW;
END;
$$
"""

# What an erased row's ``diff`` becomes (``note_erasure.REDACTED``).
_REDACTED = '{"redacted": "gdpr_erase"}'

# The trigger of the log, which refused every UPDATE. It still does, except
# the one the function below makes: ``diff`` to the marker, every other column
# as it was. The setting is no capability: the application holds no UPDATE on
# the table, so only the function, which runs as the owner, reaches the branch.
_APPEND_ONLY = f"""
CREATE FUNCTION activity_log_append_only() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  IF TG_OP = 'DELETE'
     AND coalesce(current_setting('app.allow_org_purge', true), 'off') = 'on'
  THEN
    RETURN OLD;
  END IF;
  IF TG_OP = 'UPDATE'
     AND coalesce(current_setting('app.activity_log_redact', true), '') = 'on'
     AND (to_jsonb(NEW) - 'diff') = (to_jsonb(OLD) - 'diff')
     AND NEW.diff = '{_REDACTED}'::jsonb
  THEN
    RETURN NEW;
  END IF;
  RAISE EXCEPTION 'append-only table: % not allowed', TG_OP;
END
$$
"""

_P = "activity_log_erasure_pending"

# What an erasure declared before deleting, per transaction. Owned by the
# owner with no grant to the application: only the two functions below write
# and read it. A transaction that rolls back takes its rows with it; one that
# commits without redacting leaves rows under an xact id that never recurs.
_PENDING = f"""
CREATE TABLE {_P} (
    xact xid8 NOT NULL DEFAULT pg_current_xact_id(),
    org_id uuid NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
    kind text NOT NULL CHECK (kind IN ('note', 'part', 'gone_part', 'task', 'comment')),
    entity_id uuid NOT NULL,
    PRIMARY KEY (xact, kind, entity_id)
)
"""

_OPEN_SIG = "activity_log_open_erasure(uuid[], uuid[], uuid[], uuid[])"

# A text that is a uuid, whole: what a snapshot or a log row names may be
# anything, and only an id is cast.
_UUID_TEXT = "^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"

# The parts of these notes that no table holds any more: deleted for good.
# Named by the notes' revisions, which photographed every part they held, by
# the log's record of the parts created in them, and by the record of the
# parts written or moved out of them. The one place this is decided: the
# erasure's declaration reads it, and so does the service, for the memories
# that still cite such a part.
_GONE_SIG = "note_parts_gone(uuid, uuid[])"
_GONE = f"""
CREATE FUNCTION note_parts_gone(p_org uuid, p_notes uuid[]) RETURNS SETOF uuid
    LANGUAGE sql STABLE
    SET search_path TO 'public', 'pg_temp'
    AS $fn$
SELECT DISTINCT c.raw::uuid
  FROM (
    SELECT p ->> 'id' AS raw
      FROM entity_revision r
     CROSS JOIN LATERAL jsonb_array_elements(
           CASE WHEN jsonb_typeof(r.snapshot -> 'parts') = 'array'
                THEN r.snapshot -> 'parts' ELSE '[]'::jsonb END) p
     WHERE r.org_id = p_org AND r.entity_kind = 'note' AND r.entity_id = ANY(p_notes)
    UNION
    SELECT a.entity_id::text
      FROM activity_log a
     WHERE a.org_id = p_org AND a.entity = 'note_part' AND a.entity_id IS NOT NULL
       AND a.diff ->> 'note_id' = ANY(p_notes::text[])
    UNION
    SELECT coalesce(g.part_id, g.moved_part_id)::text
      FROM generation_source g
     WHERE g.org_id = p_org AND g.source_note_id = ANY(p_notes)
       AND coalesce(g.part_id, g.moved_part_id) IS NOT NULL
  ) c
 WHERE c.raw ~ '{_UUID_TEXT}'
   AND NOT EXISTS (SELECT 1 FROM note_part WHERE id = c.raw::uuid)
   AND NOT EXISTS (SELECT 1 FROM note_part_trash WHERE id = c.raw::uuid)
$fn$
"""

_OPEN = f"""
CREATE FUNCTION activity_log_open_erasure(
    p_notes uuid[], p_parts uuid[],
    p_tasks uuid[] DEFAULT '{{}}', p_comments uuid[] DEFAULT '{{}}'
) RETURNS void
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public', 'pg_temp'
    AS $fn$
DECLARE
  v_org uuid := NULLIF(current_setting('app.current_org', true), '')::uuid;
  v_notes uuid[] := ARRAY(SELECT DISTINCT x FROM unnest(coalesce(p_notes, '{{}}')) x);
  v_parts uuid[] := ARRAY(SELECT DISTINCT x FROM unnest(coalesce(p_parts, '{{}}')) x);
  v_tasks uuid[] := ARRAY(SELECT DISTINCT x FROM unnest(coalesce(p_tasks, '{{}}')) x);
  v_comments uuid[] := ARRAY(SELECT DISTINCT x FROM unnest(coalesce(p_comments, '{{}}')) x);
BEGIN
  IF v_org IS NULL OR cardinality(v_notes) = 0 THEN
    RAISE EXCEPTION 'an erasure names at least one note of the workspace'
      USING ERRCODE = 'check_violation';
  END IF;
  IF EXISTS (SELECT 1 FROM {_P} WHERE xact = pg_current_xact_id()) THEN
    RAISE EXCEPTION 'an erasure is already open in this transaction'
      USING ERRCODE = 'check_violation';
  END IF;
  IF (SELECT count(*) FROM notes WHERE id = ANY(v_notes) AND org_id = v_org)
       <> cardinality(v_notes)
     OR (SELECT count(*) FROM (
           SELECT id FROM note_part WHERE id = ANY(v_parts) AND org_id = v_org
           UNION
           SELECT id FROM note_part_trash WHERE id = ANY(v_parts) AND org_id = v_org
         ) found) <> cardinality(v_parts)
     OR (SELECT count(*) FROM tasks WHERE id = ANY(v_tasks) AND org_id = v_org)
       <> cardinality(v_tasks)
     OR (SELECT count(*) FROM comments WHERE id = ANY(v_comments) AND org_id = v_org)
       <> cardinality(v_comments)
  THEN
    RAISE EXCEPTION 'an erasure names a note, part, task or comment this workspace does not hold'
      USING ERRCODE = 'check_violation';
  END IF;
  INSERT INTO {_P} (org_id, kind, entity_id)
  SELECT v_org, 'note', x FROM unnest(v_notes) x
  UNION ALL
  SELECT v_org, 'part', x FROM unnest(v_parts) x
  UNION ALL
  SELECT v_org, 'task', x FROM unnest(v_tasks) x
  UNION ALL
  SELECT v_org, 'comment', x FROM unnest(v_comments) x;
  -- The parts of these notes already deleted for good, which no table holds
  -- and the application could not name: their log rows can still hold their
  -- words (an edit of a part logged its body). Found here, not taken from
  -- the caller (``note_parts_gone``).
  INSERT INTO {_P} (org_id, kind, entity_id)
  SELECT v_org, 'gone_part', x FROM note_parts_gone(v_org, v_notes) x
   WHERE x <> ALL(v_parts);
END
$fn$
"""

_REDACT_SIG = "activity_log_redact_erasure(uuid)"

# A quoted uuid in a ``diff`` rendered as text: an id as a whole JSON string,
# value or key. A uuid inside a longer string is not one.
_QUOTED_UUID = '"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})"'

# The ids come from the ``gdpr_erase`` row of the caller's workspace, and are
# taken only when they are exactly what this transaction declared before it
# deleted them. That row keeps its ids: it holds no content, and it is the
# record that the erasure happened.
_REDACT = f"""
CREATE FUNCTION activity_log_redact_erasure(p_erasure uuid) RETURNS integer
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public', 'pg_temp'
    AS $fn$
DECLARE
  v_org uuid := NULLIF(current_setting('app.current_org', true), '')::uuid;
  v_diff jsonb;
  v_ts timestamptz;
  v_notes uuid[];
  v_parts uuid[];
  v_tasks uuid[];
  v_comments uuid[];
  v_all uuid[];
  v_n integer;
BEGIN
  SELECT a.diff, a.ts INTO v_diff, v_ts
    FROM activity_log a
   WHERE a.id = p_erasure AND a.org_id = v_org
     AND a.entity = 'note' AND a.action = 'gdpr_erase';
  IF NOT FOUND THEN
    RAISE EXCEPTION 'no erasure % in this workspace', p_erasure
      USING ERRCODE = 'check_violation';
  END IF;
  BEGIN
    v_notes := ARRAY(
      SELECT DISTINCT x::uuid
        FROM jsonb_array_elements_text(coalesce(v_diff -> 'notes', '[]'::jsonb)) x
       ORDER BY 1);
    v_parts := ARRAY(
      SELECT DISTINCT x::uuid
        FROM jsonb_array_elements_text(coalesce(v_diff -> 'parts', '[]'::jsonb)) x
       ORDER BY 1);
    v_tasks := ARRAY(
      SELECT DISTINCT x::uuid
        FROM jsonb_array_elements_text(coalesce(v_diff -> 'tasks', '[]'::jsonb)) x
       ORDER BY 1);
    v_comments := ARRAY(
      SELECT DISTINCT x::uuid
        FROM jsonb_array_elements_text(coalesce(v_diff -> 'comments', '[]'::jsonb)) x
       ORDER BY 1);
  EXCEPTION WHEN invalid_text_representation OR invalid_parameter_value THEN
    RAISE EXCEPTION 'erasure % names something that is not an id', p_erasure
      USING ERRCODE = 'check_violation';
  END;
  IF cardinality(v_notes) = 0 THEN
    RAISE EXCEPTION 'no erasure % in this workspace', p_erasure
      USING ERRCODE = 'check_violation';
  END IF;
  v_all := v_notes || v_parts;
  IF EXISTS (SELECT 1 FROM notes WHERE id = ANY(v_all))
     OR EXISTS (SELECT 1 FROM note_part WHERE id = ANY(v_all))
     OR EXISTS (SELECT 1 FROM note_part_trash WHERE id = ANY(v_all))
     OR EXISTS (SELECT 1 FROM comments WHERE id = ANY(v_comments))
  THEN
    RAISE EXCEPTION 'erasure % names a note, a part or a comment that still exists',
      p_erasure
      USING ERRCODE = 'check_violation';
  END IF;
  -- A task stays, for what depends on it: only as a tombstone.
  IF EXISTS (SELECT 1 FROM tasks WHERE id = ANY(v_tasks)
              AND (title <> '' OR description IS NOT NULL))
  THEN
    RAISE EXCEPTION 'erasure % names a task that still holds its text', p_erasure
      USING ERRCODE = 'check_violation';
  END IF;
  v_all := v_all || v_tasks || v_comments || ARRAY(
    SELECT entity_id FROM {_P}
     WHERE xact = pg_current_xact_id() AND org_id = v_org AND kind = 'gone_part'
       AND NOT EXISTS (SELECT 1 FROM note_part WHERE id = entity_id)
       AND NOT EXISTS (SELECT 1 FROM note_part_trash WHERE id = entity_id));
  IF v_ts <> now()
     OR v_notes IS DISTINCT FROM ARRAY(
          SELECT entity_id FROM {_P}
           WHERE xact = pg_current_xact_id() AND org_id = v_org AND kind = 'note'
           ORDER BY 1)
     OR v_parts IS DISTINCT FROM ARRAY(
          SELECT entity_id FROM {_P}
           WHERE xact = pg_current_xact_id() AND org_id = v_org AND kind = 'part'
           ORDER BY 1)
     OR v_tasks IS DISTINCT FROM ARRAY(
          SELECT entity_id FROM {_P}
           WHERE xact = pg_current_xact_id() AND org_id = v_org AND kind = 'task'
           ORDER BY 1)
     OR v_comments IS DISTINCT FROM ARRAY(
          SELECT entity_id FROM {_P}
           WHERE xact = pg_current_xact_id() AND org_id = v_org AND kind = 'comment'
           ORDER BY 1)
  THEN
    RAISE EXCEPTION 'erasure % is not the one this transaction declared and deleted',
      p_erasure
      USING ERRCODE = 'check_violation';
  END IF;
  DELETE FROM {_P} WHERE xact = pg_current_xact_id();
  -- The contract a take froze is the task's description again, and its
  -- assertions and sections are written from it. The application cannot
  -- rewrite a revision (migration 0104), so the tombstone's are emptied here;
  -- the rows stay, for the commitments and the checks that name them.
  UPDATE task_contract_revisions
     SET assertions = '[]'::jsonb, sections = '{{}}'::jsonb,
         description_snapshot = NULL, reason = NULL
   WHERE org_id = v_org AND task_id = ANY(v_tasks);
  PERFORM set_config('app.activity_log_redact', 'on', true);
  UPDATE activity_log l
     SET diff = '{_REDACTED}'::jsonb
   WHERE l.org_id = v_org
     AND l.diff IS NOT NULL
     AND l.diff <> '{_REDACTED}'::jsonb
     AND NOT (l.entity = 'note' AND l.action = 'gdpr_erase')
     AND (l.entity_id = ANY(v_all)
          OR EXISTS (
            SELECT 1 FROM regexp_matches(l.diff::text, '{_QUOTED_UUID}', 'g') m
             WHERE m[1]::uuid = ANY(v_all)));
  GET DIAGNOSTICS v_n = ROW_COUNT;
  PERFORM set_config('app.activity_log_redact', '', true);
  RETURN v_n;
END
$fn$
"""


# Read as the caller, so under its workspace's row-level security: a note of
# another workspace is absent here, and the pair is refused as one.
_SAME_WORKSPACE = """
CREATE FUNCTION note_derivation_same_workspace() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM notes WHERE id = NEW.source_note_id AND org_id = NEW.org_id)
     OR NOT EXISTS (SELECT 1 FROM notes WHERE id = NEW.derived_note_id AND org_id = NEW.org_id)
  THEN
    RAISE EXCEPTION 'a note is derived only from a note of its own workspace'
      USING ERRCODE = 'check_violation';
  END IF;
  RETURN NEW;
END;
$$
"""

# A deleted note is not judged: the check runs at commit, and a note created
# and deleted in one transaction is gone by then.
_GENERATED_HAVE_A_SOURCE = """
CREATE FUNCTION notes_generated_have_a_source() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  IF EXISTS (SELECT 1 FROM notes WHERE id = NEW.id AND origin_model_id IS NOT NULL)
     AND NOT EXISTS (SELECT 1 FROM note_derivation WHERE derived_note_id = NEW.id)
     AND NOT EXISTS (SELECT 1 FROM generation_source WHERE derived_note_id = NEW.id)
  THEN
    RAISE EXCEPTION 'note % was written by a model and records no source it was written from',
      NEW.id
      USING ERRCODE = 'check_violation';
  END IF;
  RETURN NULL;
END;
$$
"""

_BACKFILL_LINKS = f"""
INSERT INTO {_T} (org_id, source_note_id, derived_note_id, created_at)
SELECT DISTINCT c.org_id, l.parent_note_id, l.child_note_id, l.created_at
FROM note_note_link l
JOIN notes c ON c.id = l.child_note_id
JOIN notes p ON p.id = l.parent_note_id
WHERE l.kind = 'hypha_of'
  AND c.origin_model_id IS NOT NULL
  AND p.org_id = c.org_id
ON CONFLICT DO NOTHING
"""

_BACKFILL_REVISIONS = f"""
INSERT INTO {_T} (org_id, source_note_id, derived_note_id, created_at)
SELECT r.org_id, r.revises_note_id, r.id, r.created_at
FROM notes r
JOIN notes o ON o.id = r.revises_note_id
WHERE o.org_id = r.org_id
ON CONFLICT DO NOTHING
"""


# The coordination notifications quote a task's title and name it only in
# ``dedupe_key``, whose format ``coordination`` has written unchanged since
# the history began: ``task_offer:<task>:<version>:<user>``,
# ``task_claim:<task>:<actor>``, ``task_decline:<task>:<actor>`` and
# ``task_handoff:<handoff>:<user>``, whose title quotes the predecessor. The
# ids are compared as text, so a key of another shape matches nothing.
_BACKFILL_SUBJECTS = """
UPDATE notifications n SET subject_task_id = t.id
FROM tasks t
WHERE n.kind IN ('task_offer', 'task_claimed', 'task_declined')
  AND split_part(n.dedupe_key, ':', 1) IN ('task_offer', 'task_claim', 'task_decline')
  AND t.id::text = split_part(n.dedupe_key, ':', 2)
  AND t.org_id = n.org_id
"""

_BACKFILL_HANDOFF_SUBJECTS = """
UPDATE notifications n SET subject_task_id = h.predecessor_task_id
FROM task_handoffs h
WHERE n.kind = 'task_handoff'
  AND split_part(n.dedupe_key, ':', 1) = 'task_handoff'
  AND h.id::text = split_part(n.dedupe_key, ':', 2)
  AND h.org_id = n.org_id
"""


# A conversation belongs to the user its chat is bound to. What is bound to
# nobody now was unbound before this revision, at a moment nobody recorded:
# it counts from now.
_BACKFILL_BINDINGS = """
UPDATE telegram_conversations c SET user_id = l.user_id
FROM telegram_links l WHERE l.chat_id = c.chat_id;
UPDATE telegram_conversations SET unbound_at = now() WHERE user_id IS NULL;
UPDATE telegram_assistant_jobs j SET unbound_at = now()
WHERE NOT EXISTS (
  SELECT 1 FROM telegram_links l WHERE l.user_id = j.user_id AND l.chat_id = j.chat_id
);
"""

# A binding removed, or moved to another chat, makes the replies of the old
# chat and its conversation deleted content from now; a binding made makes
# the new chat's valid again. A conversation left by another user is not
# handed to the new one: it goes now, which is within its window.
_BINDING_CHANGED = """
CREATE FUNCTION telegram_binding_changed() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public', 'pg_temp'
    AS $$
BEGIN
  IF TG_OP = 'DELETE' OR (TG_OP = 'UPDATE' AND OLD.chat_id <> NEW.chat_id) THEN
    UPDATE telegram_assistant_jobs SET unbound_at = now()
     WHERE user_id = OLD.user_id AND chat_id = OLD.chat_id AND unbound_at IS NULL;
    UPDATE telegram_conversations SET unbound_at = now()
     WHERE chat_id = OLD.chat_id AND unbound_at IS NULL;
  END IF;
  IF TG_OP = 'INSERT' OR (TG_OP = 'UPDATE' AND OLD.chat_id <> NEW.chat_id) THEN
    DELETE FROM telegram_conversations
     WHERE chat_id = NEW.chat_id AND user_id IS DISTINCT FROM NEW.user_id;
    UPDATE telegram_conversations SET unbound_at = NULL
     WHERE chat_id = NEW.chat_id;
    UPDATE telegram_assistant_jobs SET unbound_at = NULL
     WHERE user_id = NEW.user_id AND chat_id = NEW.chat_id AND unbound_at IS NOT NULL;
  END IF;
  RETURN NULL;
END;
$$
"""

# A reply that goes takes the turns that name it from its chat's
# conversation: an erasure, a workspace deleted, the retention purge.
_JOB_GONE = """
CREATE FUNCTION telegram_job_takes_its_turns() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public', 'pg_temp'
    AS $$
BEGIN
  UPDATE telegram_conversations c
     SET turns = coalesce(
           (SELECT jsonb_agg(t ORDER BY o)
              FROM jsonb_array_elements(c.turns) WITH ORDINALITY AS e(t, o)
             WHERE t ->> 'job' IS DISTINCT FROM OLD.id::text),
           '[]'::jsonb)
   WHERE c.chat_id = OLD.chat_id
     AND c.turns @> jsonb_build_array(jsonb_build_object('job', OLD.id::text));
  RETURN NULL;
END;
$$
"""


# What a member wrote through the assistant, and the drafts they asked for,
# in a workspace are theirs there: a membership that ends makes them deleted
# content, one made again valid again. A sync draft is the mailbox's and
# follows the mailbox and the workspace, not a member. The replies of users
# who are no longer members ended before this revision, at a moment nobody
# recorded: from now. No draft before it is on demand (see on_demand).
_BACKFILL_MEMBERSHIPS = """
UPDATE telegram_assistant_jobs j SET membership_ended_at = now()
WHERE NOT EXISTS (
  SELECT 1 FROM memberships m WHERE m.org_id = j.org_id AND m.user_id = j.user_id
);
"""

_MEMBERSHIP_CHANGED = """
CREATE FUNCTION membership_outputs_follow() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public', 'pg_temp'
    AS $$
BEGIN
  IF TG_OP = 'DELETE' THEN
    UPDATE telegram_assistant_jobs SET membership_ended_at = now()
     WHERE org_id = OLD.org_id AND user_id = OLD.user_id AND membership_ended_at IS NULL;
    UPDATE email_responder_jobs SET membership_ended_at = now()
     WHERE org_id = OLD.org_id AND user_id = OLD.user_id AND on_demand
       AND membership_ended_at IS NULL;
  ELSE
    UPDATE telegram_assistant_jobs SET membership_ended_at = NULL
     WHERE org_id = NEW.org_id AND user_id = NEW.user_id AND membership_ended_at IS NOT NULL;
    UPDATE email_responder_jobs SET membership_ended_at = NULL
     WHERE org_id = NEW.org_id AND user_id = NEW.user_id AND on_demand
       AND membership_ended_at IS NOT NULL;
  END IF;
  RETURN NULL;
END;
$$
"""


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.execute(_SEALED.format(pointer=""))
    op.drop_index("ix_notifications_subject_task_id", table_name="notifications")
    op.drop_column("notifications", "subject_task_id")
    op.execute("DROP TRIGGER trg_memberships_outputs_follow ON memberships")
    op.execute("DROP FUNCTION membership_outputs_follow()")
    for table in ("telegram_assistant_jobs", "email_responder_jobs"):
        op.drop_index(f"ix_{table}_membership_ended_at", table_name=table)
        op.drop_column(table, "membership_ended_at")
    op.drop_column("email_responder_jobs", "on_demand")
    op.execute(
        "DROP TRIGGER trg_telegram_assistant_jobs_take_their_turns ON telegram_assistant_jobs"
    )
    op.execute("DROP FUNCTION telegram_job_takes_its_turns()")
    op.execute("DROP TRIGGER trg_telegram_links_binding_changed ON telegram_links")
    op.execute("DROP FUNCTION telegram_binding_changed()")
    op.drop_index("ix_email_responder_jobs_rejected", table_name="email_responder_jobs")
    for table in ("telegram_assistant_jobs", "telegram_conversations"):
        op.drop_index(f"ix_{table}_unbound_at", table_name=table)
    op.drop_column("telegram_conversations", "unbound_at")
    op.drop_column("telegram_conversations", "user_id")
    op.drop_column("telegram_assistant_jobs", "unbound_at")
    op.execute(f"DROP FUNCTION {_REDACT_SIG}")
    op.execute(f"DROP FUNCTION {_OPEN_SIG}")
    op.execute(f"DROP FUNCTION {_GONE_SIG}")
    op.execute(f"DROP TABLE {_P}")
    op.execute("DROP TRIGGER trg_notes_generated_have_a_source ON notes")
    op.execute("DROP FUNCTION notes_generated_have_a_source()")
    op.drop_table(_G)
    op.execute("DROP FUNCTION generation_source_same_workspace()")
    # What the code before this revision reads as a draft nobody will send.
    op.execute("UPDATE email_responder_jobs SET status = 'rejected' WHERE status = 'erased'")
    op.execute(
        "ALTER TABLE email_responder_jobs "
        "DROP CONSTRAINT ck_email_responder_jobs_ck_email_responder_jobs_status"
    )
    op.execute(_JOB_STATUS.format(extra=""))
    op.drop_index("ix_email_messages_erased_message_id_sha256", table_name="email_messages")
    op.drop_column("email_messages", "erased_message_id_sha256")
    op.drop_column("email_messages", "erased_at")
    op.execute("DROP TRIGGER trg_activity_log_append_only ON activity_log")
    op.execute(
        "CREATE TRIGGER trg_activity_log_append_only BEFORE DELETE OR UPDATE ON activity_log "
        "FOR EACH ROW EXECUTE FUNCTION forbid_mutation()"
    )
    op.execute("DROP FUNCTION activity_log_append_only()")
    # What the code before this revision reads as "deleted, not brought back".
    op.execute(
        "UPDATE ingest_items SET last_outcome = 'target_deleted', "
        """pull_state = '{"deleted": true}'::jsonb WHERE last_outcome = 'erased'"""
    )
    op.execute(
        "ALTER TABLE ingest_items DROP CONSTRAINT ck_ingest_items_ck_ingest_items_last_outcome"
    )
    op.execute(_LAST_OUTCOME.format(extra=""))
    op.drop_table(_T)
    op.execute("DROP FUNCTION note_derivation_same_workspace()")
