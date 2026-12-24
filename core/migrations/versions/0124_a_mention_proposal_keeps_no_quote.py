"""A proposal of an unlinked mention keeps the part it read, not the part's
words (task ef7d062d, docs/adr/0106 point 12).

The built-in mention proposer stored, in ``link_proposal.evidence``, the
target's title and up to 80 characters of the citing note on each side of
it. Merged into a host, a note's part is quoted by a proposal between the
host and the target, which both stay, so the erasure of the merged note took
the part and left the quote, readable by every member of the workspace in
``GET /garden/link-proposals`` (fifth check of task ef7d062d). The queue now
reads the passage from the part named in ``evidence_ref`` each time it is
shown (``link_proposals._mention_evidence``), and the proposer stores no
words.

Upgrade: the evidence of every proposal of that proposer, open or decided,
is emptied; ``evidence_ref`` keeps the part. Downgrade: nothing to restore,
the quotes are not kept anywhere, and a proposal shown after the downgrade
quotes nothing until the proposer runs again.

Revision ID: 0124
Revises: 0123
Create Date: 2026-12-22
"""

from __future__ import annotations

import logging
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0124"
down_revision: str | None = "0123"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: Read by ``core/tests/test_link_proposals.py``, which runs it on a row of
#: the old shape.
_FORGET_QUOTES = (
    "UPDATE link_proposal SET evidence = '{}'::jsonb"
    " WHERE proposer = 'builtin:unlinked_mention' AND evidence <> '{}'::jsonb"
)


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    emptied = op.get_bind().execute(sa.text(_FORGET_QUOTES)).rowcount
    logging.getLogger("alembic.runtime.migration").info(
        "0124: the evidence of %s mention proposal(s) emptied", emptied
    )


def downgrade() -> None:
    """Nothing to restore: see the module docstring."""
