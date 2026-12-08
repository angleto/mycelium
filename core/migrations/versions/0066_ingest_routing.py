"""Routing by content for what an inbound connector delivers (docs/adr/0107).

``ingest_connectors.routing_enabled``
    Off by default. On, a note the connector creates without a project named
    by the sender is queued for the router, which may move it out of the
    fallback project into one of the projects the connector allows.

``ingest_connector_route_projects``
    The projects a connector may route into: an explicit list, one row per
    (connector, project). A join table, like ``ingest_connector_tags``, so a
    deleted project leaves the list by the cascade instead of lingering as an
    id nobody can resolve. FORCE row-level security. Both keys are composite
    with ``org_id`` (``(project_tag_id, org_id)`` to ``tags``,
    ``(connector_id, org_id)`` to ``ingest_connectors``), so the table itself
    refuses a project or a connector of another workspace: row-level security
    checks only the row's own ``org_id``, and the service's check is one
    caller's. That needs ``UNIQUE (id, org_id)`` on both parents, added here.

``ingest_items.routing_*``
    The router's queue and its decision, on the item it decided about:
    ``routing_state`` (``pending`` while queued, then ``routed``, ``kept`` or
    ``skipped``), the reason, the score and the margin, the classifier that
    decided, the project it suggested and the fallback the note was in. The
    queue is the partial index on ``routing_due_at``; the partial index on
    ``note_id`` (every item with a routing state) is what a later move of the
    note, and the centroid's choice of labels, look the item up by.

``ingest_items.routing_model`` and ``classification_feedback.model_version``
are ``text``. The first holds ``ingest_routing.Calibration.version``, the
calibration's prefix followed by ``memory_blobs.model_id`` (up to 160
characters), and the second copies it into the feedback a later move writes.
A ``varchar(64)`` would refuse every decision of a model whose id is longer
than 46 characters. Widening ``varchar`` to ``text`` rewrites no row.

``ingest_items.routing_suggested_project_id`` and
``routing_fallback_project_id`` reference ``tags`` on ``(id, org_id)``, like
the routing list, so a decision cannot name a project of another workspace
whoever writes the row. Their ``ON DELETE SET NULL`` names the project
column alone (PostgreSQL 15 and later): a deleted project leaves the decision
readable without it, and the item keeps its ``org_id``.

``classification_feedback.suggestion_type`` admits ``project``: a move of a
note a routing connector delivered, by anybody but that connector and the
system, is recorded there as feedback.

Nothing is backfilled: no connector routed before this revision, and the
notes delivered before it stay where they are.

Revision ID: 0066
Revises: 0063
Create Date: 2026-12-08
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID as PG_UUID

from mycelium_core.migration_rls import create_owner_session_policy

revision: str = "0066"
down_revision: str | None = "0063"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ORG_PRED = "org_id = (NULLIF(current_setting('app.current_org'::text, true), ''::text))::uuid"

_FEEDBACK_TYPES_OLD = "'tag', 'link', 'maturity', 'cluster', 'humus'"
_FEEDBACK_TYPES_NEW = "'tag', 'link', 'maturity', 'cluster', 'humus', 'project'"
_FEEDBACK_CK = "ck_classification_feedback_suggestion_type"


def _replace_feedback_check(types: str) -> None:
    # By SQL: the baseline named this constraint outside the naming
    # convention, which ``op.drop_constraint`` would apply to the name.
    op.execute(f"ALTER TABLE classification_feedback DROP CONSTRAINT {_FEEDBACK_CK}")
    op.execute(
        f"ALTER TABLE classification_feedback ADD CONSTRAINT {_FEEDBACK_CK} "
        f"CHECK (suggestion_type IN ({types}))"
    )


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.add_column(
        "ingest_connectors",
        sa.Column("routing_enabled", sa.Boolean(), nullable=False, server_default=sa.false()),
    )

    # The targets of the composite keys below. Each is implied by the primary
    # key, so it never refuses a row; it exists because a foreign key can only
    # reference a unique set of columns.
    op.create_unique_constraint("uq_tags_id_org_id", "tags", ["id", "org_id"])
    op.create_unique_constraint(
        "uq_ingest_connectors_id_org_id", "ingest_connectors", ["id", "org_id"]
    )
    op.create_table(
        "ingest_connector_route_projects",
        sa.Column("org_id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column("connector_id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column("project_tag_id", PG_UUID(as_uuid=True), nullable=False),
        sa.PrimaryKeyConstraint(
            "connector_id", "project_tag_id", name="pk_ingest_connector_route_projects"
        ),
        sa.ForeignKeyConstraint(
            ["org_id"],
            ["organizations.id"],
            name="fk_ingest_connector_route_projects_org_id_organizations",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["connector_id", "org_id"],
            ["ingest_connectors.id", "ingest_connectors.org_id"],
            name="fk_ingest_connector_route_projects_connector_id",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["project_tag_id", "org_id"],
            ["tags.id", "tags.org_id"],
            name="fk_ingest_connector_route_projects_project_tag_id",
            ondelete="CASCADE",
        ),
    )
    # The cascade from tags looks rows up by tag.
    op.create_index(
        "ix_ingest_connector_route_projects_tag_id",
        "ingest_connector_route_projects",
        ["project_tag_id"],
    )
    op.create_index(
        "ix_ingest_connector_route_projects_org_id", "ingest_connector_route_projects", ["org_id"]
    )
    op.execute("ALTER TABLE ingest_connector_route_projects ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE ingest_connector_route_projects FORCE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY p_ingest_connector_route_projects ON ingest_connector_route_projects "
        f"USING ({_ORG_PRED}) WITH CHECK ({_ORG_PRED})"
    )
    create_owner_session_policy(op.get_bind(), "ingest_connector_route_projects")
    op.execute(
        "GRANT SELECT, INSERT, DELETE ON TABLE ingest_connector_route_projects TO mycelium_app"
    )

    op.add_column("ingest_items", sa.Column("routing_state", sa.String(16), nullable=True))
    op.add_column("ingest_items", sa.Column("routing_reason", sa.String(32), nullable=True))
    op.add_column("ingest_items", sa.Column("routing_score", sa.Float(), nullable=True))
    op.add_column("ingest_items", sa.Column("routing_margin", sa.Float(), nullable=True))
    op.add_column("ingest_items", sa.Column("routing_model", sa.Text(), nullable=True))
    op.add_column(
        "ingest_items",
        sa.Column("routing_suggested_project_id", PG_UUID(as_uuid=True), nullable=True),
    )
    op.add_column(
        "ingest_items",
        sa.Column("routing_fallback_project_id", PG_UUID(as_uuid=True), nullable=True),
    )
    op.add_column(
        "ingest_items", sa.Column("routing_due_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column(
        "ingest_items", sa.Column("routing_decided_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column(
        "ingest_items",
        sa.Column("routing_attempts", sa.SmallInteger(), nullable=False, server_default="0"),
    )
    # Composite with org_id, like the routing list: the table refuses a
    # project of another workspace whoever writes the row. SET NULL names the
    # project column only: a project deleted later leaves the decision
    # readable, with the project gone, and the item keeps its org_id (a bare
    # SET NULL would null org_id too, which is NOT NULL).
    for col in ("routing_suggested_project_id", "routing_fallback_project_id"):
        op.create_foreign_key(
            f"fk_ingest_items_{col}",
            "ingest_items",
            "tags",
            [col, "org_id"],
            ["id", "org_id"],
            ondelete=f"SET NULL ({col})",
        )
    op.create_check_constraint(
        "routing_state",
        "ingest_items",
        "routing_state IS NULL OR routing_state IN ('pending', 'routed', 'kept', 'skipped')",
    )
    # A queued item has a due time and no decision yet; a decided one has the
    # time it was decided. Only notes are routed.
    op.create_check_constraint(
        "routing_shape",
        "ingest_items",
        "routing_state IS NULL "
        "OR (kind = 'note' AND routing_state = 'pending' AND routing_due_at IS NOT NULL "
        "AND routing_decided_at IS NULL) "
        "OR (kind = 'note' AND routing_state <> 'pending' AND routing_decided_at IS NOT NULL "
        "AND routing_reason IS NOT NULL)",
    )
    op.create_index(
        "ix_ingest_items_routing_due",
        "ingest_items",
        ["routing_due_at"],
        postgresql_where=sa.text("routing_state = 'pending'"),
    )
    op.create_index(
        "ix_ingest_items_routing_note",
        "ingest_items",
        ["note_id"],
        postgresql_where=sa.text("routing_state IS NOT NULL"),
    )

    _replace_feedback_check(_FEEDBACK_TYPES_NEW)
    # A project move copies the item's routing_model here (see the docstring).
    op.alter_column(
        "classification_feedback",
        "model_version",
        type_=sa.Text(),
        existing_type=sa.String(64),
        existing_nullable=False,
    )
    # The router reads the latest project move of each note it compares with
    # (services.routing_feedback.labelled_by_person).
    op.create_index(
        "ix_classification_feedback_project_node",
        "classification_feedback",
        ["node_id", sa.text("ts DESC")],
        postgresql_where=sa.text("suggestion_type = 'project'"),
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.drop_index("ix_classification_feedback_project_node", table_name="classification_feedback")
    op.execute("DELETE FROM classification_feedback WHERE suggestion_type = 'project'")
    # The routing rows, the ones that carry a model id, are gone above. A row
    # of another type longer than 64 characters can only have been written
    # after this revision (garden_apply takes the caller's version): the old
    # column cannot hold it, so it is cut rather than failing the downgrade.
    op.alter_column(
        "classification_feedback",
        "model_version",
        type_=sa.String(64),
        existing_type=sa.Text(),
        existing_nullable=False,
        postgresql_using="left(model_version, 64)",
    )
    _replace_feedback_check(_FEEDBACK_TYPES_OLD)
    op.drop_index("ix_ingest_items_routing_note", table_name="ingest_items")
    op.drop_index("ix_ingest_items_routing_due", table_name="ingest_items")
    op.drop_constraint("routing_shape", "ingest_items", type_="check")
    op.drop_constraint("routing_state", "ingest_items", type_="check")
    op.drop_constraint(
        "fk_ingest_items_routing_fallback_project_id", "ingest_items", type_="foreignkey"
    )
    op.drop_constraint(
        "fk_ingest_items_routing_suggested_project_id", "ingest_items", type_="foreignkey"
    )
    for col in (
        "routing_attempts",
        "routing_decided_at",
        "routing_due_at",
        "routing_fallback_project_id",
        "routing_suggested_project_id",
        "routing_model",
        "routing_margin",
        "routing_score",
        "routing_reason",
        "routing_state",
    ):
        op.drop_column("ingest_items", col)
    op.drop_table("ingest_connector_route_projects")
    op.drop_constraint("uq_ingest_connectors_id_org_id", "ingest_connectors", type_="unique")
    op.drop_constraint("uq_tags_id_org_id", "tags", type_="unique")
    op.drop_column("ingest_connectors", "routing_enabled")
