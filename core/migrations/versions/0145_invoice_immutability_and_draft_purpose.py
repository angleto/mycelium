"""An issued invoice keeps its stamp-duty wording, and a draft holds no copy of
a statutory one (task 2f46331f, docs/adr/0054 points 2 and 6).

Creating a draft used to copy the issuer's first statutory causale into
``purpose``. The serializer adds the wording in force unless the document
carries it already, so once the wording changed the copy was read as a causale
of the operator's and both were emitted: a draft prepared in 2026 cited the
repealed law beside the new one. Drafts are no longer written that way, and the
ones already written are corrected here.

Upgrade:

* ``purpose`` is emptied on a draft where it is, byte for byte, a wording a
  release has written there: one of the two built-in ones (L. 190/2014, and the
  D.Lgs. 117/2026 one that replaced it), or the first one its issuer has
  configured (possible since 0143). The document loses nothing, because the
  serializer and the courtesy PDF add the wording in force; that holds for the
  configured one even where a person typed it. Every other draft keeps its
  purpose;
* a document that is not a draft keeps its purpose too, a rejected one
  included: while it has its XML, ``purpose`` tells its causali from its notes.
  The copy goes when the document returns to draft
  (``services.invoice._return_to_draft``);
* ``invoices.emitted_stamp_duty_wording``, the stamp-duty wording of the
  courtesy PDF, recorded when the XML is frozen. Every document that has an XML
  gets the one its PDF prints today: its issuer's, or the built-in one where the
  issuer has none. A draft has none;
* a check that it is not blank, and one that it stands only beside a frozen
  XML, so a document sent back to draft cannot keep the wording of the
  transmission that failed.

``version`` and ``updated_at`` are not touched, so no document moves in the
integrators' change feed and a connector still recognises its own drafts.

What it does not correct:

* a draft holding a copy of a configured wording that its issuer has replaced
  since. Nothing tells it from words a person typed, so it stays;
* a draft that release 2.9.0 creates on this schema, after this has run: that
  release still writes the copy;
* the wording of a document issued since 2.8.2, the release that made it
  configurable, by an issuer that has edited it in between: what is recorded is
  today's. Before 2.8.2 it was the built-in one for everybody, so an issuer that
  configured its own afterwards gets that one on its older documents, as their
  PDF has printed it since.

Release 2.9.0 serving on this schema, during a rollout or after a rollback
(docs/adr/0058), cannot reopen a rejected document whose stamp-duty wording is
recorded, whether this migration recorded it or a later release did. It clears
the XML and does not know the column, so the write is refused with a
``CheckViolationError`` on ``ck_invoices_emitted_stamp_duty_wording_with_xml``.
The refusal is loud and leaves the row as it was, and reopening works again once
the deployment has rolled forward. A document that 2.9.0 itself issues on this
schema has no recorded wording, and it reopens as before.

Downgrade: the column goes, and with it the recorded wordings; a later upgrade
records the ones of that moment. The purposes are not written back: the release
before emits the same document without them.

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
#: What the PDF prints where the issuer has configured nothing.
_BUILT_IN_STAMP_DUTY = "Bollo assolto ai sensi del decreto MEF 17 GIUGNO 2014 (ART. 6)"
#: The issuer of invoice ``i``: the one it names, or its workspace's default.
_ISSUER = (
    "FROM issuer_profiles p WHERE p.id = i.issuer_profile_id"
    " OR (i.issuer_profile_id IS NULL AND p.org_id = i.org_id AND p.is_default)"
)


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.get_bind().execute(
        sa.text(
            "UPDATE invoices i SET purpose = NULL WHERE i.state = 'draft'"
            f" AND (i.purpose IN :written OR i.purpose = (SELECT p.statutory_causali[1] {_ISSUER}))"
        ).bindparams(sa.bindparam("written", _WRITTEN_BY_A_RELEASE, expanding=True))
    )
    op.add_column(
        "invoices", sa.Column("emitted_stamp_duty_wording", sa.String(300), nullable=True)
    )
    op.get_bind().execute(
        sa.text(
            "UPDATE invoices i SET emitted_stamp_duty_wording ="
            f" COALESCE((SELECT p.stamp_duty_wording {_ISSUER}), :built_in)"
            " WHERE i.xml IS NOT NULL"
        ).bindparams(built_in=_BUILT_IN_STAMP_DUTY)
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
