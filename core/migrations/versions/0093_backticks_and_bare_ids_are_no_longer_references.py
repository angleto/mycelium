"""Backticks and bare ids are no longer references (task 17013870, point 6).

The migration of task 17013870 rewrote every reference written as a chip
(a UUID prefix in backticks) or a bare id into the ``@`` form, in
production on 2026-12-14: 2,822 bodies, none naming less than before. From
this revision the projection reads only ``at`` and ``mention``
(``reference_extract.extract_references``), so a commit hash in backticks
or in prose is text.

The rows the projection recorded under the old rule go here, and the CHECK
narrows so none is written again. No recomputation would have removed
them: a projection is redone when its body changes, and these bodies did
not. What they named is named by the ``@`` rows the rewrite projected;
what is left is the chips of bodies the migration could not write (a note
in the bin, left as it is by Angelo's decision of 2026-12-14) and chips
that named nothing.

Revision ID: 0093
Revises: 0092
Create Date: 2026-12-14
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0093"
down_revision: str | None = "0092"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("DELETE FROM body_reference WHERE syntax IN ('chip', 'bare')")
    op.drop_constraint("ck_body_reference_syntax", "body_reference", type_="check")
    op.create_check_constraint(
        "ck_body_reference_syntax",
        "body_reference",
        "syntax IN ('at', 'mention')",
    )


def downgrade() -> None:
    # The deleted rows are not restored: the code of the previous revision
    # projects them again when their bodies are next written.
    op.drop_constraint("ck_body_reference_syntax", "body_reference", type_="check")
    op.create_check_constraint(
        "ck_body_reference_syntax",
        "body_reference",
        "syntax IN ('at', 'mention', 'chip', 'bare')",
    )
