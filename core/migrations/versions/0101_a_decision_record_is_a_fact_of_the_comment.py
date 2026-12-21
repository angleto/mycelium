"""A comment that records a decision says so on its own row (task 8a7df3a9).

``comments.decision_recorded_at``
    When the comment became the record of a person's decision: the first
    time an agent carried out a decision citing it. Two paths cite one
    today, both through ``annotations.load_decision_comment``: accepting a
    suggestion on a decision (``accept_suggestion_on_decision``), and
    approving or rejecting a generated node on a decision
    (``garden_review.approve_node_on_decision`` /
    ``reject_node_on_decision``). Each writes this column through
    ``annotations.record_decision``, and ``annotations.ChangeRights`` reads it
    to refuse an edit or a deletion of the record, by anyone.

    Before this revision the guard read the fact back from the citing side,
    ``comments.decision_comment_id`` of an accepted suggestion. A garden
    decision is cited only on its audit row and bus event, so a comment a
    node was approved on stayed editable: measured at 92b3ee70, the person
    rewrote ``approve <atom>`` to ``reject <atom>`` after the approval
    (verification comment b00f0e5f on task 8a7df3a9). Rejected: a table of
    citations read by the guard. It would hold which decision a comment
    records, which the suggestion row and the audit row already hold; the
    guard needs only whether, and a column on the row it already loaded
    answers that with no second query.

``ck_comments_decision_record_is_a_comment``
    Only a plain comment is a decision record: a suggestion is a proposal,
    never cited as one.

``trg_comments_decision_record_kept``
    Once set, the column keeps its first value whatever a writer sends, so a
    record cannot be un-made by an UPDATE that forgets or clears it.

Backfill: every comment an accepted suggestion cites, at the suggestion's
resolution time, and every comment a ``garden_review:approve`` or
``garden_review:reject`` audit row cites, at that row's time; the earliest
wins.

What this does not cover: the database does not itself refuse a rewrite of a
record's body; the refusal is the service's (``ChangeRights``), the one gate
every surface reaches. Purge, the erasure reserved to a person admin,
removes the row and the record with it.

Revision ID: 0101
Revises: 0100
Create Date: 2026-12-16
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0101"
down_revision: str | None = "0100"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


_KEPT = """
CREATE OR REPLACE FUNCTION comments_decision_record_kept() RETURNS trigger
LANGUAGE plpgsql SET search_path = public, pg_temp AS $fn$
BEGIN
    IF OLD.decision_recorded_at IS NOT NULL THEN
        NEW.decision_recorded_at := OLD.decision_recorded_at;
    END IF;
    RETURN NEW;
END
$fn$
"""

_BACKFILL = """
WITH cited AS (
    SELECT s.org_id, s.decision_comment_id AS comment_id,
           coalesce(s.resolved_at, s.updated_at) AS at
      FROM comments s
     WHERE s.kind = 'suggestion' AND s.decision_comment_id IS NOT NULL
    UNION ALL
    SELECT a.org_id, (a.diff->>'decision_comment_id')::uuid AS comment_id, a.ts AS at
      FROM activity_log a
     WHERE a.entity = 'note'
       AND a.action IN ('garden_review:approve', 'garden_review:reject')
       AND a.diff ? 'decision_comment_id'
       AND a.diff->>'decision_comment_id' ~ '^[0-9a-fA-F-]{36}$'
), first_cited AS (
    SELECT org_id, comment_id, min(at) AS at FROM cited GROUP BY org_id, comment_id
)
UPDATE comments c
   SET decision_recorded_at = f.at
  FROM first_cited f
 WHERE c.id = f.comment_id
   AND c.org_id = f.org_id
   AND c.kind = 'comment'
   AND c.decision_recorded_at IS NULL
"""


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.add_column(
        "comments",
        sa.Column("decision_recorded_at", sa.DateTime(timezone=True), nullable=True),
    )
    # ``op.f``: the name is final; the naming convention would prefix it again.
    op.create_check_constraint(
        op.f("ck_comments_decision_record_is_a_comment"),
        "comments",
        "decision_recorded_at IS NULL OR kind = 'comment'",
    )
    op.execute(_BACKFILL)
    op.execute(_KEPT)
    op.execute("DROP TRIGGER IF EXISTS trg_comments_decision_record_kept ON comments")
    op.execute(
        "CREATE TRIGGER trg_comments_decision_record_kept BEFORE UPDATE ON comments "
        "FOR EACH ROW EXECUTE FUNCTION comments_decision_record_kept()"
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.execute("DROP TRIGGER IF EXISTS trg_comments_decision_record_kept ON comments")
    op.execute("DROP FUNCTION IF EXISTS comments_decision_record_kept()")
    op.drop_constraint(op.f("ck_comments_decision_record_is_a_comment"), "comments", type_="check")
    op.drop_column("comments", "decision_recorded_at")
