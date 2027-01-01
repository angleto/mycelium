"""An issued invoice keeps its stamp-duty wording, and a draft's purpose is only
what somebody typed (task 2f46331f, docs/adr/0054 points 2 and 6).

Creating a draft used to copy the issuer's first statutory causale into
``purpose``. The serializer adds the wording in force unless the document
carries it already, so once the wording changed the copy was read as a causale
of the operator's and both were emitted: a draft prepared in 2026 cited the
repealed law beside the new one. Drafts are no longer written that way, and the
ones already written are corrected here.

Upgrade:

* ``purpose`` is emptied on a draft where it is, byte for byte, one of the two
  built-in wordings a release has written there: the L. 190/2014 one, and the
  D.Lgs. 117/2026 one that replaced it. The document loses nothing, because the
  serializer and the courtesy PDF add the wording in force. Every other draft
  keeps its purpose, and a document that is not a draft is not read at all.
  ``version`` and ``updated_at`` are not touched, so no document moves in the
  integrators' change feed and a connector still recognises its own drafts;
* ``invoices.emitted_stamp_duty_wording``, the stamp-duty wording of the
  courtesy PDF, recorded when the XML is frozen. It is NULL on a draft and on
  the documents issued before this revision, whose PDF goes on reading the
  issuer's profile: what they were printed with was never recorded;
* a check that it is not blank, and one that it stands only beside a frozen
  XML, so a document sent back to draft cannot keep the wording of the
  transmission that failed.

What it does not correct: a draft created under a wording the issuer had
CONFIGURED (possible since 0143) may hold a copy of it. Nothing in the row tells
that copy from the same words typed by a person, and deleting a person's text is
the worse error, so it stays. If the configured wording has changed since, that
draft carries both until somebody empties its Causale field.

Downgrade: the column goes, and with it the recorded wording. The purposes are
not written back: the release before emits the same document without them.

Revision ID: 0145
Revises: 0144
Create Date: 2027-01-01
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0145"
down_revision: str | None = "0144"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: Written out and not imported: they are what those releases wrote, whatever
#: the default is by the time this runs.
_WRITTEN_BY_A_RELEASE = (
    "Operazione effettuata in regime forfettario ai sensi dell'articolo 1, "
    "commi da 54 a 89, della Legge n. 190/2014 e successive modificazioni",
    "Operazione effettuata in regime forfetario ai sensi degli artt. 232-243 "
    "del D.Lgs. 19 giugno 2026, n. 117, senza applicazione dell'IVA ai sensi "
    "dell'art. 234, comma 1, lett. a)",
)


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.get_bind().execute(
        sa.text(
            "UPDATE invoices SET purpose = NULL WHERE state = 'draft' AND purpose IN :written"
        ).bindparams(sa.bindparam("written", _WRITTEN_BY_A_RELEASE, expanding=True))
    )
    op.add_column(
        "invoices", sa.Column("emitted_stamp_duty_wording", sa.String(300), nullable=True)
    )
    op.create_check_constraint(
        op.f("ck_invoices_emitted_stamp_duty_wording_nonblank"),
        "invoices",
        "emitted_stamp_duty_wording IS NULL OR btrim(emitted_stamp_duty_wording) <> ''",
    )
    op.create_check_constraint(
        op.f("ck_invoices_emitted_stamp_duty_wording_with_xml"),
        "invoices",
        "emitted_stamp_duty_wording IS NULL OR xml IS NOT NULL",
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.drop_constraint(
        op.f("ck_invoices_emitted_stamp_duty_wording_with_xml"), "invoices", type_="check"
    )
    op.drop_constraint(
        op.f("ck_invoices_emitted_stamp_duty_wording_nonblank"), "invoices", type_="check"
    )
    op.drop_column("invoices", "emitted_stamp_duty_wording")
