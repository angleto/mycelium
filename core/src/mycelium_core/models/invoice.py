"""Italian electronic invoicing (docs/adr/0009, 0010, 0011, FR-9).

An invoice is immutable after emission (only ``draft`` mutable;
correction is a TD04 credit note linked via ``parent_invoice_id``).
The progressive number per (issuer_profile, series, year) is allocated
concurrency-safe only at draft -> transmitted via ``invoice_counters``
and never reused (it belongs to the cedente, DPR 633/72 art.21).
``identificativo_sdi`` is a first-class indexed column for correlating
SdI receipts to the tenant (ADR-0011).
"""

from __future__ import annotations

import datetime
import enum
import uuid
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    Numeric,
    PrimaryKeyConstraint,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy import Enum as SAEnum
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from mycelium_core.models.base import (
    Base,
    OrgScopedMixin,
    TimestampMixin,
    UUIDPKMixin,
    VersionMixin,
)


class ConservationAdhesion(enum.StrEnum):
    none = "none"
    requested = "requested"
    active = "active"


class InvoiceKind(enum.StrEnum):
    invoice = "invoice"
    credit_note = "credit_note"


class DocumentType(enum.StrEnum):
    TD01 = "TD01"
    TD04 = "TD04"


class InvoiceState(enum.StrEnum):
    draft = "draft"
    transmitted = "transmitted"
    delivered = "delivered"
    accepted = "accepted"
    rejected = "rejected"


class SdiStatus(enum.StrEnum):
    none = "none"
    RC = "RC"  # ricevuta di consegna
    MC = "MC"  # mancata consegna
    NS = "NS"  # notifica di scarto
    AT = "AT"  # attestazione trasmissione (impossibilita recapito)
    NE = "NE"  # notifica esito (committente accept/reject relayed)
    DT = "DT"  # decorrenza termini (15-day buyer window expired)


class BuyerVerdict(enum.StrEnum):
    none = "none"
    accepted = "accepted"
    rejected = "rejected"
    deemed_accepted = "deemed_accepted"  # DT timeout


class TaxRegime(enum.StrEnum):
    """FatturaPA ``RegimeFiscaleType``, as the schema lists it: there is no
    RF03. The column stays a varchar, because a new regime arrives with a new
    schema and a PostgreSQL enum would ask a migration for it as well."""

    RF01 = "RF01"
    RF02 = "RF02"
    RF04 = "RF04"
    RF05 = "RF05"
    RF06 = "RF06"
    RF07 = "RF07"
    RF08 = "RF08"
    RF09 = "RF09"
    RF10 = "RF10"
    RF11 = "RF11"
    RF12 = "RF12"
    RF13 = "RF13"
    RF14 = "RF14"
    RF15 = "RF15"
    RF16 = "RF16"
    RF17 = "RF17"
    RF18 = "RF18"
    RF19 = "RF19"
    RF20 = "RF20"


class PaymentStatus(enum.StrEnum):
    unpaid = "unpaid"
    paid = "paid"


class ConservationStatus(enum.StrEnum):
    out_of_coverage = "out_of_coverage"
    ade_pending = "ade_pending"
    ade_covered = "ade_covered"


class IssuerProfile(UUIDPKMixin, OrgScopedMixin, TimestampMixin, VersionMixin, Base):
    """A billing identity the org issues invoices under (the invoice
    "intestazione"). An org can hold several (e.g. ditta individuale vs
    a controlled SRL); exactly one is the default (partial unique index
    ``uq_issuer_profiles_default``), pre-selected at draft creation. AdE
    free-conservation adhesion is per identity (it is per P.IVA), so it
    lives here, not org-wide. An emitted invoice's header is frozen in
    ``Invoice.xml`` at transmit, so editing/removing a profile later
    never mutates an already-emitted document (ADR-0009)."""

    __tablename__ = "issuer_profiles"

    label: Mapped[str] = mapped_column(String(120), nullable=False, server_default="Principale")
    tax_regime: Mapped[str] = mapped_column(String(4), nullable=False, server_default="RF01")
    country_code: Mapped[str] = mapped_column(String(2), nullable=False, server_default="IT")
    vat_number: Mapped[str | None] = mapped_column(String(28), nullable=True)
    tax_code: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # Anagrafica is a FatturaPA choice: Denominazione (legal_name) for a legal
    # entity OR Nome+Cognome for a persona fisica. legal_name is nullable so a
    # persona-fisica issuer can be saved with only first/last; the "exactly one
    # naming mode complete" invariant is enforced in the service (_valid_anagrafica).
    legal_name: Mapped[str | None] = mapped_column(String(200), nullable=True)
    # Persona fisica: when both set, FatturaPA emits Anagrafica/Nome+Cognome
    # instead of Denominazione (AnagraficaType is a choice; max 60 latin).
    first_name: Mapped[str | None] = mapped_column(String(60), nullable=True)
    last_name: Mapped[str | None] = mapped_column(String(60), nullable=True)
    address: Mapped[str] = mapped_column(String(200), nullable=False, server_default="")
    # Optional FatturaPA NumeroCivico (Sede), emitted between Indirizzo and CAP
    # when set; additive to the inline civic number in ``address``. XSD max 8.
    civic_number: Mapped[str | None] = mapped_column(String(8), nullable=True)
    postal_code: Mapped[str] = mapped_column(String(10), nullable=False, server_default="")
    city: Mapped[str] = mapped_column(String(120), nullable=False, server_default="")
    province: Mapped[str | None] = mapped_column(String(4), nullable=True)
    country: Mapped[str] = mapped_column(String(2), nullable=False, server_default="IT")
    rea: Mapped[str | None] = mapped_column(String(40), nullable=True)
    # IANA zone in which the issuer's documents take their calendar date
    # (docs/adr/0132). The country's default is applied on write
    # (``issuer_calendar.default_timezone``), so the row always names one.
    timezone: Mapped[str] = mapped_column(String(64), nullable=False, server_default="Europe/Rome")
    # Fallback payment IBAN, used by an invoice when neither the invoice
    # nor the client carries one (IBAN precedence: invoice > client >
    # issuer). NULL until the issuer sets one.
    default_iban: Mapped[str | None] = mapped_column(String(34), nullable=True)
    # Free-text legal reference for the VAT exemption, emitted in
    # DatiRiepilogo/RiferimentoNormativo for lines carrying a Natura (max 100
    # latin chars, XSD String100LatinType). NULL -> default for RF19
    # (D.Lgs. 117/2026).
    legal_reference: Mapped[str | None] = mapped_column(String(100), nullable=True)
    # Ordered statutory <Causale> entries emitted on every invoice for this
    # issuer (each <= 200 FatturaPA Latin-1 chars, emitted as a distinct
    # <Causale> element). NULL -> regime default ([FORFETTARIO_CAUSALE] for
    # RF19, empty for other regimes).
    statutory_causali: Mapped[list[str] | None] = mapped_column(ARRAY(Text()), nullable=True)
    # Free-text stamp-duty wording printed on the courtesy PDF when virtual
    # stamp duty applies. NULL -> default BOLLO_DICITURA (DM MEF 17/06/2014).
    stamp_duty_wording: Mapped[str | None] = mapped_column(String(300), nullable=True)
    # Contact channels. PEC is printed on the courtesy PDF; the others go
    # in optional CedentePrestatore/Contatti (XSD: Telefono/Fax/Email).
    # All facoltative; none are emitted when NULL.
    pec: Mapped[str | None] = mapped_column(String(320), nullable=True)
    email: Mapped[str | None] = mapped_column(String(320), nullable=True)
    phone: Mapped[str | None] = mapped_column(String(20), nullable=True)
    fax: Mapped[str | None] = mapped_column(String(20), nullable=True)
    # Per-contact "show on the invoice" toggles (the user decides which of its
    # own contacts to expose). They gate BOTH the FatturaPA Contatti block
    # (phone/email) AND the courtesy PDF (phone/email/pec; the cedente PEC is
    # PDF-only, not a FatturaPA field). Default true: a set contact is shown
    # unless explicitly hidden, so enabling the toggles never silently drops
    # data already emitted in the XML today.
    show_phone: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="true")
    show_email: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="true")
    show_pec: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="true")
    # Issuer-level defaults for payment metadata; the resolver falls back
    # to these only when the client (and the invoice itself) carry none.
    # Resolution precedence: invoice > client > issuer > system default
    # (TP02 for CondizioniPagamento, MP05 for ModalitaPagamento).
    default_payment_conditions_code: Mapped[str | None] = mapped_column(String(4), nullable=True)
    default_payment_method_code: Mapped[str | None] = mapped_column(String(4), nullable=True)
    default_payment_terms_days: Mapped[int | None] = mapped_column(Integer, nullable=True)
    is_default: Mapped[bool] = mapped_column(nullable=False, server_default="false")
    # Recipient CodiceDestinatario AdE assigns at accreditamento Ricezione
    # (7 alphanumeric). When set, this issuer is reachable as cessionario:
    # SdI delivers any incoming FatturaElettronica with this codice to our
    # /sdi/notification endpoint (services/sdi_passive.ingest_passive_invoice).
    # NULL = the issuer is accredited only as transmitter (active cycle).
    sdi_code: Mapped[str | None] = mapped_column(String(7), nullable=True, unique=True)
    conservation_adhesion: Mapped[ConservationAdhesion] = mapped_column(
        SAEnum(
            ConservationAdhesion,
            name="conservation_adhesion",
            native_enum=True,
            create_type=False,
        ),
        nullable=False,
        server_default="none",
    )
    # --- letterhead (the graphic header printed at the top of the
    # courtesy PDF). Free-text ``letterhead`` (a multi-line block, e.g.
    # tagline / web / contacts) and an optional raster logo. Both are
    # courtesy-only: the FatturaPA XML carries none of this. The logo
    # bytes live in a DEFERRED column so the many issuer-profile list/get
    # queries never pull them; the PDF path and the logo endpoint load
    # them explicitly (an undeferred column-select). Same "bytes in the
    # row, atomic with it" model as ``attachments.data`` on the pg store.
    letterhead: Mapped[str | None] = mapped_column(Text, nullable=True)
    logo_mime: Mapped[str | None] = mapped_column(String(64), nullable=True)
    logo_filename: Mapped[str | None] = mapped_column(String(255), nullable=True)
    logo_data: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True, deferred=True)
    # How the stored logo was produced: a plain uploaded "image", the user's
    # "avatar" (pure mycelium), or "avatar_qr" (the scannable mycelium-QR). The
    # bytes are always a PNG in ``logo_data``; ``logo_kind`` drives the PDF box
    # (a QR needs a bigger square than the 58x22 landmark band) and lets the UI
    # show which source is active. ``logo_position`` places the logo relative to
    # the letterhead title: left (default), right, or above.
    logo_kind: Mapped[str] = mapped_column(String(16), nullable=False, server_default="image")
    logo_position: Mapped[str] = mapped_column(String(8), nullable=False, server_default="left")
    # The "avatar + QR" recipe, so the logo card restores the exact saved
    # configuration on reload (not the defaults): which vCard fields are encoded
    # (a comma-separated key list, e.g. "name,org,vat") and the QR error
    # correction level. Only meaningful when ``logo_kind == 'avatar_qr'``.
    logo_qr_fields: Mapped[str] = mapped_column(String(128), nullable=False, server_default="")
    logo_qr_ecc: Mapped[str] = mapped_column(String(1), nullable=False, server_default="H")


class InvoiceCounter(Base):
    """Progressive invoice numbering, keyed per **issuer profile** (per VAT
    subject), not per org. The progressive number that "la identifichi in modo
    univoco" (DPR 633/72 art.21 c.2) belongs to the cedente/prestatore, so each
    issuer profile owns an independent sequence; an org holding several P.IVA
    keeps them separate (otherwise two VAT subjects would interleave one
    sequence). ``series`` is the sezionale (default "A"): per-client numbering,
    when wanted, is a series-per-client, never a separate counter dimension.
    A profile cannot be deleted while it has invoices (FK RESTRICT on
    ``invoices.issuer_profile_id``), so the profile-id key never restarts a live
    sequence. Allocated FOR UPDATE at transmit; numbers are never reused.

    ``org_id`` is retained NOT as part of the key but only to drive the table's
    RLS policy (``USING/WITH CHECK org_id = current_org``, FORCE RLS): it is
    functionally determined by ``issuer_profile_id`` and must be set on insert
    to the issuer's org so the row passes the tenant check."""

    __tablename__ = "invoice_counters"
    __table_args__ = (
        PrimaryKeyConstraint("issuer_profile_id", "series", "year", name="pk_invoice_counters"),
    )

    org_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    issuer_profile_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    series: Mapped[str] = mapped_column(String(20), nullable=False)
    year: Mapped[int] = mapped_column(Integer, nullable=False)
    last_number: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")


class Invoice(UUIDPKMixin, OrgScopedMixin, TimestampMixin, VersionMixin, Base):
    __tablename__ = "invoices"
    __table_args__ = (
        # Number uniqueness is per issuer (the cedente owns its sequence), not
        # per org: two VAT subjects in one org may legitimately share a number.
        UniqueConstraint(
            "issuer_profile_id", "series", "year", "number", name="uq_invoices_issuer"
        ),
        # A number this system did NOT mint gets its own uniqueness, and
        # deliberately NOT scoped by series or year: a provider's sequence is
        # global to the provider account and carries no year of ours, so
        # scoping it would let the same provider number in twice. NULL rows are
        # unconstrained (Postgres treats NULLs as distinct), so counter-numbered
        # documents are untouched by it.
        UniqueConstraint("issuer_profile_id", "number_label", name="uq_invoices_issuer_label"),
        # Client-scoped newest-first lookup ("last invoice of client X") at
        # thousands scale (task 19b7e874).
        Index("ix_invoices_org_client", "org_id", "client_tag_id"),
        # An issued document has a date, a draft never issued has none. Bare
        # name: the naming convention prefixes it.
        CheckConstraint(
            "(issued_at IS NULL) = (document_date IS NULL)", name="document_date_when_issued"
        ),
        # A computed due date is stored only once the document is issued.
        CheckConstraint(
            "NOT payment_due_date_from_terms OR payment_due_date IS NULL"
            " OR document_date IS NOT NULL",
            name="due_date_from_terms_at_issue",
        ),
        CheckConstraint(
            "stated_terms_days IS NULL OR document_date IS NOT NULL",
            name="stated_terms_days_when_issued",
        ),
        CheckConstraint(
            "(stated_payment_conditions_code IS NULL) = (stated_payment_method_code IS NULL)"
            " AND (stated_payment_method_code IS NULL OR document_date IS NOT NULL)",
            name="stated_payment_codes_when_issued",
        ),
        CheckConstraint(
            "emitted_stamp_duty_wording IS NULL OR btrim(emitted_stamp_duty_wording) <> ''",
            name="emitted_stamp_duty_wording_nonblank",
        ),
        # Recorded with the frozen XML and dropped with it. Not required beside
        # every XML: the release before may run on this schema during a rollout
        # or after a rollback (docs/adr/0058), and could then issue nothing.
        CheckConstraint(
            "emitted_stamp_duty_wording IS NULL OR xml IS NOT NULL",
            name="emitted_stamp_duty_wording_with_xml",
        ),
    )

    #: The emitted ``<Numero>`` verbatim, when the document's identity comes
    #: from OUTSIDE our counters -- a provider that already numbered the
    #: invoice, and whose number the customer is holding on a receipt. NULL for
    #: everything we number ourselves, which stays ``series``-``number``.
    #: Kept as an opaque string rather than parsed into the integer: Stripe's
    #: "4D41B1BD-0046" would come back out as "4D41B1BD-46" and stop matching
    #: the document the customer has, which is the whole reason to adopt it.
    #: String20Type in the tracciato, Basic Latin only, and SdI additionally
    #: refuses one with no digit in it (error 00425) -- both enforced on the
    #: way in, because the XSD gate cannot see the second one.
    number_label: Mapped[str | None] = mapped_column(String(20), nullable=True)
    client_tag_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    issuer_profile_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("issuer_profiles.id", ondelete="RESTRICT"),
        nullable=True,
    )
    kind: Mapped[InvoiceKind] = mapped_column(
        SAEnum(InvoiceKind, name="invoice_kind", native_enum=True, create_type=False),
        nullable=False,
        server_default="invoice",
    )
    document_type: Mapped[DocumentType] = mapped_column(
        SAEnum(DocumentType, name="document_type", native_enum=True, create_type=False),
        nullable=False,
        server_default="TD01",
    )
    parent_invoice_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("invoices.id", ondelete="RESTRICT"),
        nullable=True,
    )
    series: Mapped[str] = mapped_column(String(20), nullable=False, server_default="A")
    #: The year of the sequence the number belongs to, set with the number from
    #: ``document_date``. On a draft not issued yet it is only the year it was
    #: written in; the one it would take today is the preview's.
    year: Mapped[int] = mapped_column(Integer, nullable=False)
    number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    state: Mapped[InvoiceState] = mapped_column(
        SAEnum(InvoiceState, name="invoice_state", native_enum=True, create_type=False),
        nullable=False,
        server_default="draft",
    )
    currency: Mapped[str] = mapped_column(String(3), nullable=False, server_default="EUR")
    #: The causale somebody chose for this document: the issuer's statutory
    #: wordings are added where the document is built
    #: (``invoice_format.document_causali``), not copied here. A document issued
    #: by a release that did copy them keeps the copy while it has its XML
    #: (docs/adr/0054 point 2).
    purpose: Mapped[str | None] = mapped_column(String(200), nullable=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: Empty on a draft never issued, the document would carry its client's or
    #: its issuer's (``payment_methods.payment_iban``); once issued, it is none.
    payment_iban: Mapped[str | None] = mapped_column(String(34), nullable=True)
    #: False on a document a payment connector writes: an issuer's IBAN on it
    #: would state a card charge as a bank transfer.
    inherits_payment_iban: Mapped[bool] = mapped_column(
        nullable=False, default=True, server_default=text("true")
    )
    #: The due date the person (or a connector) set, or the one the payment
    #: terms gave when the document was issued. Read it through
    #: ``payment_methods.due_date``: on a draft whose date comes from the
    #: terms it is empty, because that date is not known until the issue.
    payment_due_date: Mapped[datetime.date | None] = mapped_column(Date, nullable=True)
    #: Whether the terms give the due date. False with no date is a document
    #: that states none, which is what a payment connector may write.
    payment_due_date_from_terms: Mapped[bool] = mapped_column(
        nullable=False, default=True, server_default=text("true")
    )
    # Per-document override of CondizioniPagamento / ModalitaPagamento /
    # GiorniTerminiPagamento. NULL = inherit from the client (then issuer,
    # then system default). Whitelisted to the SdI enums at the service
    # layer; the XML build never sees a value outside the FatturaPA tables.
    payment_conditions_code: Mapped[str | None] = mapped_column(String(4), nullable=True)
    payment_method_code: Mapped[str | None] = mapped_column(String(4), nullable=True)
    payment_terms_days: Mapped[int | None] = mapped_column(Integer, nullable=True)
    #: The days a document that has its date states, stored with it; None is
    #: "states none". ``payment_terms_days`` is then the record of its terms,
    #: which a document with a due date set by hand has and does not state.
    #: Read it through ``payment_methods.resolve_payment`` (docs/adr/0132).
    stated_terms_days: Mapped[int | None] = mapped_column(Integer, nullable=True)
    #: The conditions and the method a document that has its date states, its
    #: own or the ones it inherited that day; None is "has no payment block".
    #: Apart from the two columns above because those alone open the block, and
    #: say what the person set. Read them through ``resolve_payment``.
    stated_payment_conditions_code: Mapped[str | None] = mapped_column(String(4), nullable=True)
    stated_payment_method_code: Mapped[str | None] = mapped_column(String(4), nullable=True)
    taxable: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False, server_default="0")
    vat: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False, server_default="0")
    # Virtual stamp duty (imposta di stamp_duty): EUR 2.00 on a forfettario
    # invoice whose taxable >= 77.47, else 0. Persisted with the totals;
    # included in ``total`` and in ImportoTotaleDocumento.
    stamp_duty: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False, server_default="0")
    total: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False, server_default="0")
    identificativo_sdi: Mapped[str | None] = mapped_column(String(40), nullable=True)
    # SdI transmission filename artifacts, persisted before dispatch and reused
    # verbatim on a retry so a resend collides with SdI's own NomeFile dedupe
    # rather than double-filing (task 19b7e874, fiscal durability).
    progressivo_invio: Mapped[str | None] = mapped_column(String(10), nullable=True)
    nome_file: Mapped[str | None] = mapped_column(String(80), nullable=True)
    # Dispatch lease for the two-phase transmit (ADR-0046): stamped in the
    # pre-dispatch commit, cleared when the attempt is recorded. While fresh,
    # a concurrent transmit is refused; expired with a NULL identificativo_sdi
    # it marks the invoice retryable (crash mid-dispatch / lost ACK).
    sdi_dispatch_started_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # Persisted proof that this invoice's frozen file was RE-SENT (the retry
    # leg stamps it): the duplicate-echo guard on a same-ident NS 00002 is
    # only sound when a resend really happened (ADR-0046).
    sdi_resent_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # The SdI environment (test|production) active at the pre-dispatch commit:
    # the NomeFile dedupe only holds within one environment, so a retry under
    # a flipped runtime switch is refused (ADR-0046).
    sdi_env_used: Mapped[str | None] = mapped_column(String(16), nullable=True)
    sdi_status: Mapped[SdiStatus] = mapped_column(
        SAEnum(SdiStatus, name="sdi_status", native_enum=True, create_type=False),
        nullable=False,
        server_default="none",
    )
    payment_status: Mapped[PaymentStatus] = mapped_column(
        SAEnum(PaymentStatus, name="payment_status", native_enum=True, create_type=False),
        nullable=False,
        server_default="unpaid",
    )
    conservation_status: Mapped[ConservationStatus] = mapped_column(
        SAEnum(
            ConservationStatus,
            name="conservation_status",
            native_enum=True,
            create_type=False,
        ),
        nullable=False,
        server_default="out_of_coverage",
    )
    xml: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: The stamp-duty wording in force when ``xml`` was frozen. The XML has no
    #: element for it, so this is what keeps the courtesy PDF of an issued
    #: document from following the profile. Recorded at every issue, with or
    #: without stamp duty, and by migration 0145 on the documents issued before.
    emitted_stamp_duty_wording: Mapped[str | None] = mapped_column(String(300), nullable=True)
    issued_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    #: The calendar date of ``issued_at`` in the issuer's zone, stored when the
    #: document is issued and never computed again (docs/adr/0132). Documents
    #: issued before migration 0130 hold the UTC date they were filed with.
    document_date: Mapped[datetime.date | None] = mapped_column(Date, nullable=True)
    # Denormalized buyer outcome (NE/DT). The full audit trail of every
    # notification lives in ``invoice_notifications``; these columns carry
    # the latest derived state for fast filtering. ``deemed_accepted`` is
    # set when DT arrives without a prior NE. Stored as VARCHAR with a CHECK
    # constraint (not a native PG enum) to keep additions cheap.
    buyer_verdict: Mapped[BuyerVerdict] = mapped_column(
        SAEnum(
            BuyerVerdict,
            name="buyer_verdict",
            native_enum=False,
            create_constraint=False,
            length=20,
        ),
        nullable=False,
        server_default="none",
    )
    buyer_verdict_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    dt_received_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # Soft-delete (recycle bin) + archive (year-end filing), mirroring the
    # task/note convention: ``deleted_at`` non-NULL = trashed (reversible,
    # hidden from the active list; only a draft may then be hard-deleted,
    # a transmitted document is kept for the fiscal record); ``is_archived``
    # = filed away but valid. Both are orthogonal visibility axes, separate
    # from the SdI ``state``.
    deleted_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    is_archived: Mapped[bool] = mapped_column(nullable=False, server_default="false")
    #: Composed by a payment connector running in shadow mode (ADR-0051): every
    #: step of a real emission happened EXCEPT the transmission to SdI.
    #:
    #: A third visibility axis, and it has to be its own column rather than
    #: "an archived draft", because the question an operator asks during a
    #: parallel run is "was this not sent because we are shadowing, or for some
    #: other reason?" -- and a draft is not sent for many reasons (incomplete,
    #: waiting for review, rejected and being redone). Conflating them makes a
    #: shadow document indistinguishable from work in progress, on the one
    #: surface where mistaking the two means either filing a duplicate or
    #: never filing at all.
    #:
    #: Cleared by ``promote_dry_run`` when an operator decides a shadow should
    #: become a real document; the claim rows move to the live universe in the
    #: same transaction, so the flag and the ledger cannot disagree.
    dry_run: Mapped[bool] = mapped_column(nullable=False, server_default="false")
    #: The ``version`` a payment connector left this document at, after its own
    #: last write; NULL for a document a connector never composed. Equal to
    #: ``version`` means nobody else has written since, so the connector may
    #: still throw the document away (discarding a shadow run). Different
    #: means a person, or an agent, changed it: discarding the run keeps it.
    composed_version: Mapped[int | None] = mapped_column(BigInteger, nullable=True)


class InvoiceLine(UUIDPKMixin, OrgScopedMixin, Base):
    __tablename__ = "invoice_lines"
    __table_args__ = (
        UniqueConstraint("invoice_id", "line_no", name="uq_invoice_lines_invoice_id"),
    )

    invoice_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("invoices.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    line_no: Mapped[int] = mapped_column(Integer, nullable=False)
    description: Mapped[str] = mapped_column(String(1000), nullable=False)
    quantity: Mapped[Decimal] = mapped_column(Numeric(12, 4), nullable=False, server_default="1")
    unit_price: Mapped[Decimal] = mapped_column(Numeric(14, 4), nullable=False)
    vat_rate: Mapped[Decimal] = mapped_column(Numeric(5, 2), nullable=False, server_default="22")
    vat_nature: Mapped[str | None] = mapped_column(String(4), nullable=True)
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class InvoiceLineAltriDati(UUIDPKMixin, OrgScopedMixin, Base):
    """One ``AltriDatiGestionali`` block of a line (FatturaPA 2.2.1.16).

    The XSD (``services/fatturapa_xsd/Schema_VFPA12_V1.2.3.xsd``) puts
    the block on ``DettaglioLinee`` with minOccurs=0 maxOccurs=unbounded,
    so it is 0..N per line and its **order matters** (the sequence is
    positional): ``ord`` persists the emission order, unique per line.
    A typed child table, not a JSONB column on ``InvoiceLine``: ADR-0003
    rejects free JSONB for fiscally sensitive data because it drops the
    constraints and validation the law requires, and these fields are
    XSD-validated before SdI ever sees them (migration 0088).

    Empty by default: no row = the line emits no block, which is the
    normal case. Rows only exist for a **draft** invoice's lines; once
    transmitted the document is immutable and its XML is frozen in
    ``Invoice.xml`` (ADR-0009, ADR-0046), so nothing here can change
    what was sent.

    ``tipo_dato`` is a LABEL naming the kind of data (INTENTO,
    N.DOC.COMM, NB3, ...), not a description; the free text goes in
    ``riferimento_testo``. No enum: the spec fixes none.
    """

    __tablename__ = "invoice_line_altri_dati"
    __table_args__ = (
        UniqueConstraint("invoice_line_id", "ord", name="uq_invoice_line_altri_dati_ord"),
        # Bare names: NAMING_CONVENTION expands "ck" to
        # ck_%(table_name)s_%(constraint_name)s (models/base.py).
        CheckConstraint(
            "length(tipo_dato) >= 1 AND length(tipo_dato) <= 10",
            name="tipo_dato_len",
        ),
        CheckConstraint(
            "riferimento_testo IS NULL"
            " OR (length(riferimento_testo) >= 1 AND length(riferimento_testo) <= 60)",
            name="riferimento_testo_len",
        ),
        CheckConstraint(
            "riferimento_numero IS NULL OR abs(riferimento_numero) < 100000000000",
            name="riferimento_numero_range",
        ),
    )

    invoice_line_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("invoice_lines.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    ord: Mapped[int] = mapped_column(Integer, nullable=False)
    # XSD String10Type: 1..10 Basic-Latin chars.
    tipo_dato: Mapped[str] = mapped_column(String(10), nullable=False)
    # XSD String60LatinType: 1..60 Latin-1 chars. NULL = element absent
    # (NB3 leaves all three optional fields empty); '' is not absent and
    # is rejected by ck_invoice_line_altri_dati_riferimento_testo_len.
    riferimento_testo: Mapped[str | None] = mapped_column(String(60), nullable=True)
    # XSD Amount8DecimalType: up to 11 integer digits and 2..8 decimals.
    riferimento_numero: Mapped[Decimal | None] = mapped_column(Numeric(21, 8), nullable=True)
    riferimento_data: Mapped[datetime.date | None] = mapped_column(Date, nullable=True)
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class SdiTransmissionCounter(Base):
    """Monotonic sequence for the SdI file name + ProgressivoInvio. These
    must be unique per *trasmittente*, so the key is the trasmittente's fiscal
    id: the accredited channel holder when Mycelium transmits as intermediary (one
    channel for many tenants, ADR-0011), or the cedente itself on
    self-submission / manual export. Platform-level (NOT OrgScoped, no RLS org
    policy). Allocated FOR UPDATE at transmit, like ``InvoiceCounter``. (The
    column keeps the name ``intermediary_id`` for migration stability.)"""

    __tablename__ = "sdi_transmission_counters"

    intermediary_id: Mapped[str] = mapped_column(String(40), primary_key=True)
    last_number: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default="0")
