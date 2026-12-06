"""F7 electronic invoicing (DB-backed), ADR-0009/0010/0011 + FR-9.

The legally load-bearing invariants: concurrency-safe progressive
numbering (no gaps/dups, allocated only at transmit), immutability
after emission, deterministic FatturaPA XML + arithmetic, TD04 credit
note linkage, AdE-conservation coverage, SdI receipt correlation,
cross-org isolation.
"""

from __future__ import annotations

import asyncio
import uuid
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from decimal import Decimal

import pytest
from sqlalchemy import select

from mycelium_core.db import admin_session, tenant_session
from mycelium_core.errors import ConflictError, DomainError, NotFoundError
from mycelium_core.models.client_profile import ClientProfile
from mycelium_core.models.invoice import (
    ConservationStatus,
    InvoiceState,
    IssuerProfile,
    SdiStatus,
)
from mycelium_core.sdi_channel import IntermediaryIdentity, TransmitResult, set_channel_override
from mycelium_core.services import invoice as inv
from mycelium_core.services.auth import signup
from mycelium_core.services.taxonomy import ClientInput, create_client


def _email() -> str:
    return f"{uuid.uuid4().hex[:10]}@example.test"


async def _org() -> tuple[uuid.UUID, uuid.UUID]:
    async with admin_session() as s:
        r = await signup(s, email=_email(), password="pw-strong-123", org_name="INV")
    return r.org_id, r.user_id


async def _setup(s, org: uuid.UUID, user: uuid.UUID) -> uuid.UUID:
    await inv.create_issuer_profile(
        s,
        org_id=org,
        actor_id=user,
        label="Principale",
        legal_name="Acme Srl",
        vat_number="01234567890",
        address="Via Roma 1",
        postal_code="00100",
        city="Roma",
        is_default=True,
    )
    client = await create_client(
        s,
        org_id=org,
        actor_id=user,
        name="Client SpA",
        profile=ClientInput(
            legal_name="Client SpA",
            country_code="IT",
            vat_number="09876543210",
            sdi_code="ABCDEFG",
            address="Via Milano 2",
            postal_code="20100",
            city="Milano",
            province="MI",
        ),
    )
    return client.id


async def test_numbering_is_concurrency_safe_and_allocated_at_transmit() -> None:
    org, user = await _org()
    async with tenant_session(str(org), str(user)) as s:
        client_id = await _setup(s, org, user)
        ids: list[uuid.UUID] = []
        for _ in range(5):
            d = await inv.create_draft(
                s, org_id=org, actor_id=user, client_tag_id=client_id, year=2026
            )
            await inv.add_line(
                s,
                org_id=org,
                actor_id=user,
                invoice_id=d.id,
                expected_version=d.version,
                description="svc",
                unit_price=Decimal(100),
            )
            assert d.number is None  # not allocated until transmit
            ids.append(d.id)

    async def _tx(iid: uuid.UUID) -> int:
        async with tenant_session(str(org), str(user)) as s2:
            inv2 = await inv.transmit(
                s2,
                org_id=org,
                actor_id=user,
                invoice_id=iid,
                expected_version=(
                    await inv.get_invoice(
                        s2, org_id=org, actor_id=user, invoice_id=iid, include_deleted=True
                    )
                ).version,
            )
            assert inv2.number is not None
            return inv2.number

    numbers = await asyncio.gather(*[_tx(i) for i in ids])
    assert sorted(numbers) == [1, 2, 3, 4, 5]  # no gaps, no duplicates


async def test_numbering_counter_is_keyed_per_issuer() -> None:
    # The progressive number belongs to the cedente (DPR 633/72 art.21): two
    # issuer profiles draw INDEPENDENT sequences (both start at 1), where a
    # single org-wide counter would have interleaved them. Exercised at the
    # allocation seam directly so it neither depends on nor (by emitting two
    # invoices that share a number) collides with the per-issuer invoice-number
    # unique constraint.
    org, user = await _org()
    issuer_a, issuer_b = uuid.uuid4(), uuid.uuid4()
    async with tenant_session(str(org), str(user)) as s:
        a1 = await inv._allocate_number(
            s, org_id=org, issuer_profile_id=issuer_a, series="A", year=2026
        )
        b1 = await inv._allocate_number(
            s, org_id=org, issuer_profile_id=issuer_b, series="A", year=2026
        )
        a2 = await inv._allocate_number(
            s, org_id=org, issuer_profile_id=issuer_a, series="A", year=2026
        )
        # a different series for the same issuer is its own sezionale
        a_sb = await inv._allocate_number(
            s, org_id=org, issuer_profile_id=issuer_a, series="B", year=2026
        )
    assert (a1, b1, a2, a_sb) == (1, 1, 2, 1)


async def test_series_defaults_to_per_client_sezionale() -> None:
    # A draft created without an explicit series defaults to the client's own
    # sezionale (derived from the name, unique per org): each client gets an
    # independent sequence, and the code is stable across that client's drafts.
    org, user = await _org()
    async with tenant_session(str(org), str(user)) as s:
        client_id = await _setup(s, org, user)  # "Client SpA"
        other = await create_client(
            s,
            org_id=org,
            actor_id=user,
            name="Other",
            profile=ClientInput(
                legal_name="Beta Group", country_code="IT", vat_number="09876543210"
            ),
        )
        d1 = await inv.create_draft(
            s, org_id=org, actor_id=user, client_tag_id=client_id, year=2026
        )
        d2 = await inv.create_draft(s, org_id=org, actor_id=user, client_tag_id=other.id, year=2026)
        d1b = await inv.create_draft(
            s, org_id=org, actor_id=user, client_tag_id=client_id, year=2026
        )
    assert d1.series == "CLIENTSP"  # derived from "Client SpA", no longer "A"
    assert d2.series == "BETAGROU"  # distinct client -> distinct sezionale
    assert d1b.series == "CLIENTSP"  # stable: same client reuses its series


async def test_manual_export_filename_progressivo_is_max_5_alnum() -> None:
    # SdI file-name progressivo is max 5 alphanumeric chars (Specifiche SDI):
    # the self-submission path must draw the per-trasmittente sequence, never
    # a 9-char f"{year}{number}". The default ManualExportChannel discards the
    # filename, so a recording channel (intermediary=None -> manual path)
    # captures what would be sent.
    captured: dict[str, str] = {}

    class RecordingManual:
        name = "manual_export"

        @property
        def intermediary(self) -> IntermediaryIdentity | None:
            return None

        async def transmit(self, *, xml: str, invoice_id: str, filename: str) -> TransmitResult:
            captured["filename"] = filename
            return TransmitResult(
                identificativo_sdi=None,
                conservation=ConservationStatus.out_of_coverage,
                channel=self.name,
            )

    set_channel_override(RecordingManual)
    try:
        org, user = await _org()
        async with tenant_session(str(org), str(user)) as s:
            client_id = await _setup(s, org, user)
            d = await inv.create_draft(
                s, org_id=org, actor_id=user, client_tag_id=client_id, year=2026
            )
            await inv.add_line(
                s,
                org_id=org,
                actor_id=user,
                invoice_id=d.id,
                expected_version=d.version,
                description="svc",
                unit_price=Decimal(100),
            )
            await inv.transmit(
                s,
                org_id=org,
                actor_id=user,
                invoice_id=d.id,
                expected_version=(
                    await inv.get_invoice(
                        s, org_id=org, actor_id=user, invoice_id=d.id, include_deleted=True
                    )
                ).version,
            )
    finally:
        set_channel_override(None)

    name = captured["filename"]
    assert name.endswith(".xml")
    progressivo = name.removesuffix(".xml").split("_")[-1]
    assert 1 <= len(progressivo) <= 5
    assert progressivo.isalnum()


async def test_immutable_after_emission_and_xml_is_valid() -> None:
    org, user = await _org()
    async with tenant_session(str(org), str(user)) as s:
        client_id = await _setup(s, org, user)
        d = await inv.create_draft(s, org_id=org, actor_id=user, client_tag_id=client_id, year=2026)
        await inv.add_line(
            s,
            org_id=org,
            actor_id=user,
            invoice_id=d.id,
            expected_version=d.version,
            description="consulting",
            unit_price=Decimal("100.00"),
            quantity=Decimal(2),
            vat_rate=Decimal(22),
        )
        await inv.add_line(
            s,
            org_id=org,
            actor_id=user,
            invoice_id=d.id,
            expected_version=d.version,
            description="setup",
            unit_price=Decimal("50.00"),
            quantity=Decimal(1),
            vat_rate=Decimal(10),
        )
        tx = await inv.transmit(
            s,
            org_id=org,
            actor_id=user,
            invoice_id=d.id,
            expected_version=(
                await inv.get_invoice(
                    s, org_id=org, actor_id=user, invoice_id=d.id, include_deleted=True
                )
            ).version,
        )
        # Arithmetic: 200 @22 + 50 @10 -> taxable 250, vat 49, total 299.
        assert tx.taxable == Decimal("250.00")
        assert tx.vat == Decimal("49.00")
        assert tx.total == Decimal("299.00")
        assert tx.state is InvoiceState.transmitted
        # Manual export => outside AdE free conservation (ADR-0010).
        assert tx.conservation_status is ConservationStatus.out_of_coverage
        # Immutable after emission (ADR-0009).
        with pytest.raises(ConflictError):
            await inv.add_line(
                s,
                org_id=org,
                actor_id=user,
                invoice_id=d.id,
                expected_version=d.version,
                description="late",
                unit_price=Decimal(1),
            )
        with pytest.raises(ConflictError):
            await inv.delete_draft(
                s, org_id=org, actor_id=user, invoice_id=d.id, expected_version=d.version
            )
        root = ET.fromstring(tx.xml or "")  # noqa: S314 (our own generated XML)
        assert root.tag.endswith("FatturaElettronica")
        assert root.attrib["versione"] == "FPR12"
        assert root.findtext(".//FormatoTrasmissione") == "FPR12"
        assert root.findtext(".//CedentePrestatore//Denominazione") == "Acme Srl"
        assert root.findtext(".//ImportoTotaleDocumento") == "299.00"
        assert len(root.findall(".//DettaglioLinee")) == 2
        assert len(root.findall(".//DatiRiepilogo")) == 2


async def test_td04_credit_note_links_parent() -> None:
    org, user = await _org()
    async with tenant_session(str(org), str(user)) as s:
        client_id = await _setup(s, org, user)
        d = await inv.create_draft(s, org_id=org, actor_id=user, client_tag_id=client_id, year=2026)
        await inv.add_line(
            s,
            org_id=org,
            actor_id=user,
            invoice_id=d.id,
            expected_version=d.version,
            description="svc",
            unit_price=Decimal(100),
        )
        parent = await inv.transmit(
            s,
            org_id=org,
            actor_id=user,
            invoice_id=d.id,
            expected_version=(
                await inv.get_invoice(
                    s, org_id=org, actor_id=user, invoice_id=d.id, include_deleted=True
                )
            ).version,
        )
        note = await inv.create_credit_note(
            s, org_id=org, actor_id=user, parent_invoice_id=parent.id
        )
        assert note.document_type.value == "TD04"
        assert note.parent_invoice_id == parent.id
        lines = await inv.list_lines(s, org_id=org, actor_id=user, invoice_id=note.id)
        assert len(lines) == 1
        ntx = await inv.transmit(
            s,
            org_id=org,
            actor_id=user,
            invoice_id=note.id,
            expected_version=(
                await inv.get_invoice(
                    s, org_id=org, actor_id=user, invoice_id=note.id, include_deleted=True
                )
            ).version,
        )
        assert ntx.number == 2  # shares the parent's (issuer, series, year) sequence
        assert "TD04" in (ntx.xml or "")
        # DatiFattureCollegate links the parent by its FISCAL number + date,
        # never the internal UUID (the bug this guards against).
        assert "<DatiFattureCollegate>" in (ntx.xml or "")
        assert f"<IdDocumento>{parent.series}-{parent.number}</IdDocumento>" in (ntx.xml or "")
        assert str(parent.id) not in (ntx.xml or "")


async def test_credit_note_refused_on_draft_or_scarto_parent(_sdicoop: None) -> None:
    # A TD04 corrects an EMITTED invoice. A draft (not issued) and a scartato
    # (rejected -> never issued, use reopen) parent are both refused.
    org, user = await _org()
    async with tenant_session(str(org), str(user)) as s:
        client_id = await _setup(s, org, user)
        d = await inv.create_draft(s, org_id=org, actor_id=user, client_tag_id=client_id, year=2026)
        await inv.add_line(
            s,
            org_id=org,
            actor_id=user,
            invoice_id=d.id,
            expected_version=d.version,
            description="svc",
            unit_price=Decimal(100),
        )
        # Draft parent -> refused.
        raised = False
        try:
            await inv.create_credit_note(s, org_id=org, actor_id=user, parent_invoice_id=d.id)
        except ConflictError:
            raised = True
        assert raised
        from mycelium_core.services import sdi_mandate

        issuer = await inv.get_default_issuer_profile(s, org_id=org, actor_id=user)
        assert issuer is not None
        await sdi_mandate.grant_mandate(s, org_id=org, actor_id=user, issuer_profile_id=issuer.id)
        tx = await inv.transmit(
            s,
            org_id=org,
            actor_id=user,
            invoice_id=d.id,
            expected_version=(
                await inv.get_invoice(
                    s, org_id=org, actor_id=user, invoice_id=d.id, include_deleted=True
                )
            ).version,
        )
        await inv.ingest_receipt(
            s, org_id=org, actor_id=user, identificativo_sdi=tx.identificativo_sdi, outcome="NS"
        )
        # Scartato (rejected) parent -> refused (use reopen, not a credit note).
        raised = False
        try:
            await inv.create_credit_note(s, org_id=org, actor_id=user, parent_invoice_id=d.id)
        except ConflictError:
            raised = True
        assert raised


@pytest.fixture
def _sdicoop() -> Iterator[None]:
    class FakeCoop:
        name = "sdicoop"

        @property
        def intermediary(self) -> IntermediaryIdentity | None:
            return IntermediaryIdentity(country_code="IT", fiscal_code="11122233344")

        async def transmit(self, *, xml: str, invoice_id: str, filename: str) -> TransmitResult:
            return TransmitResult(
                identificativo_sdi=f"SDI{invoice_id[:8].upper()}",
                conservation=ConservationStatus.ade_pending,
                channel=self.name,
            )

    set_channel_override(FakeCoop)
    try:
        yield
    finally:
        set_channel_override(None)


async def test_sdicoop_assigns_identificativo_and_receipt_correlation(
    _sdicoop: None,
) -> None:
    org, user = await _org()
    async with tenant_session(str(org), str(user)) as s:
        client_id = await _setup(s, org, user)
        d = await inv.create_draft(s, org_id=org, actor_id=user, client_tag_id=client_id, year=2026)
        await inv.add_line(
            s,
            org_id=org,
            actor_id=user,
            invoice_id=d.id,
            expected_version=d.version,
            description="svc",
            unit_price=Decimal(100),
        )
        # The SdICoop (intermediary) path requires an active mandate.
        from mycelium_core.services import sdi_mandate

        issuer = await inv.get_default_issuer_profile(s, org_id=org, actor_id=user)
        assert issuer is not None
        await sdi_mandate.grant_mandate(s, org_id=org, actor_id=user, issuer_profile_id=issuer.id)
        tx = await inv.transmit(
            s,
            org_id=org,
            actor_id=user,
            invoice_id=d.id,
            expected_version=(
                await inv.get_invoice(
                    s, org_id=org, actor_id=user, invoice_id=d.id, include_deleted=True
                )
            ).version,
        )
        assert tx.identificativo_sdi is not None
        assert tx.conservation_status is ConservationStatus.ade_pending
        # Mycelium transmitted it; it did not issue it, so the document body
        # carries no SoggettoEmittente at all (ADR-0053).
        assert "<SoggettoEmittente>" not in (tx.xml or "")
        # RC receipt: delivered + AdE-covered (it transited SdI).
        rc = await inv.ingest_receipt(
            s,
            org_id=org,
            actor_id=user,
            identificativo_sdi=tx.identificativo_sdi,
            outcome="RC",
        )
        assert rc.sdi_status is SdiStatus.RC
        assert rc.state is InvoiceState.delivered
        assert rc.conservation_status is ConservationStatus.ade_covered


async def test_scarto_reopen_resends_under_same_number_and_date(_sdicoop: None) -> None:
    # FatturaPA scarto recovery: an NS (rejected) invoice reopens to draft
    # KEEPING its number + date, and the re-send reuses them (a scartato
    # document was never issued -> re-transmit within 5 days, no numbering gap).
    org, user = await _org()
    async with tenant_session(str(org), str(user)) as s:
        client_id = await _setup(s, org, user)
        d = await inv.create_draft(s, org_id=org, actor_id=user, client_tag_id=client_id, year=2026)
        await inv.add_line(
            s,
            org_id=org,
            actor_id=user,
            invoice_id=d.id,
            expected_version=d.version,
            description="svc",
            unit_price=Decimal(100),
        )
        from mycelium_core.services import sdi_mandate

        issuer = await inv.get_default_issuer_profile(s, org_id=org, actor_id=user)
        assert issuer is not None
        await sdi_mandate.grant_mandate(s, org_id=org, actor_id=user, issuer_profile_id=issuer.id)
        tx = await inv.transmit(
            s,
            org_id=org,
            actor_id=user,
            invoice_id=d.id,
            expected_version=(
                await inv.get_invoice(
                    s, org_id=org, actor_id=user, invoice_id=d.id, include_deleted=True
                )
            ).version,
        )
        n1, data1 = tx.number, tx.issued_at
        assert n1 is not None
        # SdI scarto -> rejected, with a real NS notification on the timeline.
        from mycelium_core.services.sdi_inbound import ParsedNotification

        rej = await inv.ingest_active_notification(
            s,
            org_id=org,
            actor_id=user,
            parsed=ParsedNotification(
                outcome="NS",
                identificativo_sdi=tx.identificativo_sdi,
                message_id="MSG-NS-1",
                file_name="IT_NS_001.xml",
                esito=None,
                raw_xml=b"<ns3:NotificaScarto/>",
            ),
        )
        assert rej.state is InvoiceState.rejected
        assert (
            len(await inv.list_invoice_notifications(s, org_id=org, actor_id=user, invoice_id=d.id))
            == 1
        )
        # Reopen -> draft, number + date kept, stale XML / SdI correlation cleared.
        re = await inv.reopen_rejected(
            s,
            org_id=org,
            actor_id=user,
            invoice_id=d.id,
            expected_version=(
                await inv.get_invoice(
                    s, org_id=org, actor_id=user, invoice_id=d.id, include_deleted=True
                )
            ).version,
        )
        assert re.state is InvoiceState.draft
        assert re.number == n1
        assert re.xml is None and re.identificativo_sdi is None
        assert re.sdi_status is SdiStatus.none
        # The superseded scarto notification is cleared (no stale NS lingers in
        # the timeline of the reopened+resent invoice).
        assert (
            await inv.list_invoice_notifications(s, org_id=org, actor_id=user, invoice_id=d.id)
            == []
        )
        # Re-transmit reuses the SAME numero + data.
        tx2 = await inv.transmit(
            s,
            org_id=org,
            actor_id=user,
            invoice_id=d.id,
            expected_version=(
                await inv.get_invoice(
                    s, org_id=org, actor_id=user, invoice_id=d.id, include_deleted=True
                )
            ).version,
        )
        assert tx2.state is InvoiceState.transmitted
        assert tx2.number == n1
        assert tx2.issued_at == data1
        # A transmitted (not rejected) invoice cannot be reopened.
        raised = False
        try:
            await inv.reopen_rejected(
                s,
                org_id=org,
                actor_id=user,
                invoice_id=d.id,
                expected_version=(
                    await inv.get_invoice(
                        s, org_id=org, actor_id=user, invoice_id=d.id, include_deleted=True
                    )
                ).version,
            )
        except ConflictError:
            raised = True
        assert raised


async def test_notification_signed_xml_is_retrievable(_sdicoop: None) -> None:
    # The signed SdI notification XML (the XAdES proof of the outcome) is
    # retrievable for view/download, scoped to the invoice + tenant; a wrong
    # notification id is a 404.
    from mycelium_core.services import sdi_mandate
    from mycelium_core.services.sdi_inbound import ParsedNotification

    org, user = await _org()
    async with tenant_session(str(org), str(user)) as s:
        client_id = await _setup(s, org, user)
        d = await inv.create_draft(s, org_id=org, actor_id=user, client_tag_id=client_id, year=2026)
        await inv.add_line(
            s,
            org_id=org,
            actor_id=user,
            invoice_id=d.id,
            expected_version=d.version,
            description="svc",
            unit_price=Decimal(100),
        )
        issuer = await inv.get_default_issuer_profile(s, org_id=org, actor_id=user)
        assert issuer is not None
        await sdi_mandate.grant_mandate(s, org_id=org, actor_id=user, issuer_profile_id=issuer.id)
        tx = await inv.transmit(
            s,
            org_id=org,
            actor_id=user,
            invoice_id=d.id,
            expected_version=(
                await inv.get_invoice(
                    s, org_id=org, actor_id=user, invoice_id=d.id, include_deleted=True
                )
            ).version,
        )
        assert tx.identificativo_sdi is not None
        signed = b"<ns3:RicevutaConsegna><ds:Signature/></ns3:RicevutaConsegna>"
        await inv.ingest_active_notification(
            s,
            org_id=org,
            actor_id=user,
            parsed=ParsedNotification(
                outcome="RC",
                identificativo_sdi=tx.identificativo_sdi,
                message_id="MSG-RC-1",
                file_name="IT_RC_001.xml",
                esito=None,
                raw_xml=signed,
            ),
        )
        [n] = await inv.list_invoice_notifications(s, org_id=org, actor_id=user, invoice_id=d.id)
        xml, file_name = await inv.get_invoice_notification_xml(
            s, org_id=org, actor_id=user, invoice_id=d.id, notification_id=n.id
        )
        assert xml == signed.decode()
        assert file_name == "IT_RC_001.xml"
        with pytest.raises(NotFoundError):
            await inv.get_invoice_notification_xml(
                s, org_id=org, actor_id=user, invoice_id=d.id, notification_id=uuid.uuid4()
            )


async def test_sdicoop_preview_names_the_channel_as_trasmittente_only(
    _sdicoop: None,
) -> None:
    # The downloadable ANTEPRIMA must be byte-faithful to the emitted document.
    # When Mycelium transmits for a different tenant (channel id != cedente VAT)
    # its identity appears in IdTrasmittente and nowhere else: 1.5/1.6 would
    # declare it the EMITTER of the document, which the transmission mandate
    # does not authorise (ADR-0053).
    org, user = await _org()
    async with tenant_session(str(org), str(user)) as s:
        client_id = await _setup(s, org, user)  # cedente VAT 01234567890
        d = await inv.create_draft(s, org_id=org, actor_id=user, client_tag_id=client_id, year=2026)
        await inv.add_line(
            s,
            org_id=org,
            actor_id=user,
            invoice_id=d.id,
            expected_version=d.version,
            description="svc",
            unit_price=Decimal(100),
        )
        xml = await inv.get_xml_preview(s, org_id=org, actor_id=user, invoice_id=d.id)
        assert "<ProgressivoInvio>ANTEPRIMA</ProgressivoInvio>" in xml
        assert "<TerzoIntermediarioOSoggettoEmittente>" not in xml
        assert "<SoggettoEmittente>" not in xml
        # Trasmittente is the accredited channel holder, not the cedente.
        assert "<IdCodice>11122233344</IdCodice>" in xml


@pytest.fixture
def _sdicoop_self() -> Iterator[None]:
    """Accredited channel whose holder IS the cedente (VAT 01234567890, the
    default issuer in ``_setup``): self-transmission, no third-party emitter."""

    class FakeSelfCoop:
        name = "sdicoop"

        @property
        def intermediary(self) -> IntermediaryIdentity | None:
            return IntermediaryIdentity(country_code="IT", fiscal_code="01234567890")

        async def transmit(self, *, xml: str, invoice_id: str, filename: str) -> TransmitResult:
            return TransmitResult(
                identificativo_sdi=f"SDI{invoice_id[:8].upper()}",
                conservation=ConservationStatus.ade_pending,
                channel=self.name,
            )

    set_channel_override(FakeSelfCoop)
    try:
        yield
    finally:
        set_channel_override(None)


async def test_self_transmission_uses_the_cedente_as_trasmittente(
    _sdicoop_self: None,
) -> None:
    # Cedente VAT == channel id: the cedente is its own trasmittente, and the
    # IdTrasmittente carries the cedente's CODICE FISCALE rather than the
    # channel's configured P.IVA. That branch is what ``_payload_intermediary``
    # exists for and is the only thing pinning it -- a P.IVA in IdTrasmittente
    # is scartata 00300 when the channel holder is a physical person.
    # The two "no emitter block" assertions below are now true of every
    # document (ADR-0053) and are kept only as belt-and-braces; the guard that
    # discriminates lives in test_sdi_mandate.
    org, user = await _org()
    async with tenant_session(str(org), str(user)) as s:
        client_id = await _setup(s, org, user)  # cedente VAT 01234567890 == channel id
        d = await inv.create_draft(s, org_id=org, actor_id=user, client_tag_id=client_id, year=2026)
        await inv.add_line(
            s,
            org_id=org,
            actor_id=user,
            invoice_id=d.id,
            expected_version=d.version,
            description="svc",
            unit_price=Decimal(100),
        )
        # Preview (ANTEPRIMA): no phantom intermediary block.
        preview_xml = await inv.get_xml_preview(s, org_id=org, actor_id=user, invoice_id=d.id)
        assert "<TerzoIntermediarioOSoggettoEmittente>" not in preview_xml
        assert "<SoggettoEmittente>" not in preview_xml
        # The intermediary path still requires an active mandate to actually send.
        from mycelium_core.services import sdi_mandate

        issuer = await inv.get_default_issuer_profile(s, org_id=org, actor_id=user)
        assert issuer is not None
        await sdi_mandate.grant_mandate(s, org_id=org, actor_id=user, issuer_profile_id=issuer.id)
        tx = await inv.transmit(
            s,
            org_id=org,
            actor_id=user,
            invoice_id=d.id,
            expected_version=(
                await inv.get_invoice(
                    s, org_id=org, actor_id=user, invoice_id=d.id, include_deleted=True
                )
            ).version,
        )
        # Emitted document agrees with the preview: no TZ block, cedente as
        # trasmittente (IdCodice 01234567890, not a separate channel identity).
        assert "<TerzoIntermediarioOSoggettoEmittente>" not in (tx.xml or "")
        assert "<SoggettoEmittente>" not in (tx.xml or "")
        idt = (tx.xml or "").split("<IdTrasmittente>")[1].split("</IdTrasmittente>")[0]
        assert "<IdCodice>01234567890</IdCodice>" in idt


async def test_validation_and_isolation() -> None:
    org, user = await _org()
    async with tenant_session(str(org), str(user)) as s:
        # No fiscal profile yet.
        client = await create_client(
            s,
            org_id=org,
            actor_id=user,
            name="C",
            profile=ClientInput(
                legal_name="C",
                country_code="IT",
                vat_number="11111111111",
                sdi_code="0000000",
            ),
        )
        d = await inv.create_draft(s, org_id=org, actor_id=user, client_tag_id=client.id, year=2026)
        await inv.add_line(
            s,
            org_id=org,
            actor_id=user,
            invoice_id=d.id,
            expected_version=d.version,
            description="x",
            unit_price=Decimal(1),
        )
        with pytest.raises(NotFoundError):  # fiscal profile required
            await inv.transmit(
                s,
                org_id=org,
                actor_id=user,
                invoice_id=d.id,
                expected_version=(
                    await inv.get_invoice(
                        s, org_id=org, actor_id=user, invoice_id=d.id, include_deleted=True
                    )
                ).version,
            )

    other_org, other_user = await _org()
    async with tenant_session(str(other_org), str(other_user)) as s:
        with pytest.raises(NotFoundError):
            await inv.get_invoice(s, org_id=other_org, actor_id=user, invoice_id=d.id)


async def test_mark_paid_allowed_post_emission() -> None:
    org, user = await _org()
    async with tenant_session(str(org), str(user)) as s:
        client_id = await _setup(s, org, user)
        d = await inv.create_draft(s, org_id=org, actor_id=user, client_tag_id=client_id, year=2026)
        await inv.add_line(
            s,
            org_id=org,
            actor_id=user,
            invoice_id=d.id,
            expected_version=d.version,
            description="svc",
            unit_price=Decimal(100),
        )
        await inv.transmit(
            s,
            org_id=org,
            actor_id=user,
            invoice_id=d.id,
            expected_version=(
                await inv.get_invoice(
                    s, org_id=org, actor_id=user, invoice_id=d.id, include_deleted=True
                )
            ).version,
        )
        paid = await inv.mark_paid(
            s,
            org_id=org,
            actor_id=user,
            invoice_id=d.id,
            expected_version=(
                await inv.get_invoice(
                    s, org_id=org, actor_id=user, invoice_id=d.id, include_deleted=True
                )
            ).version,
        )
    assert paid.payment_status.value == "paid"
    with pytest.raises(DomainError):
        async with tenant_session(str(org), str(user)) as s:
            await inv.ingest_receipt(
                s,
                org_id=org,
                actor_id=user,
                identificativo_sdi="nope",
                outcome="ZZ",
            )


async def test_issuer_piva_country_prefix_is_normalized() -> None:
    org, user = await _org()
    async with tenant_session(str(org), str(user)) as s:
        p = await inv.create_issuer_profile(
            s,
            org_id=org,
            actor_id=user,
            label="P",
            legal_name="Acme",
            vat_number="IT01112223334",  # VIES form: prefix glued to the number
            address="Via Roma 1",
            postal_code="00100",
            city="Roma",
            is_default=True,
        )
        # Split into IdPaese + bare IdCodice (no prefix in the number).
        assert p.country_code == "IT"
        assert p.vat_number == "01112223334"
        # A malformed code (not 11 digits after the prefix) is rejected.
        with pytest.raises(DomainError):
            await inv.create_issuer_profile(
                s,
                org_id=org,
                actor_id=user,
                label="Bad",
                legal_name="Bad",
                vat_number="IT123",
                address="Via Roma 1",
                postal_code="00100",
                city="Roma",
            )


# --- the write boundary refuses what the tracciato cannot carry --------------


async def test_issuer_cap_must_be_five_digits_at_the_write_boundary() -> None:
    """A six-digit CAP (a real 20129 with an extra digit) sat on a live issuer
    profile and blocked every emission with a schema message that pointed at
    nothing an operator could act on. CAPType is [0-9]{5} and 1.2.2.3 <CAP> is
    <1.1>, so this is refusable where it is typed."""
    org, user = await _org()
    async with tenant_session(str(org), str(user)) as s:
        with pytest.raises(DomainError):
            await inv.create_issuer_profile(
                s,
                org_id=org,
                actor_id=user,
                label="Bad CAP",
                legal_name="Acme Srl",
                vat_number="01234567890",
                address="Via Roma",
                postal_code="202129",
                city="Milano",
                province="MI",
            )

        profile = await inv.create_issuer_profile(
            s,
            org_id=org,
            actor_id=user,
            label="Good CAP",
            legal_name="Acme Srl",
            vat_number="01234567890",
            address="Via Roma",
            postal_code="20129",
            city="Milano",
            province="MI",
        )
        assert profile.postal_code == "20129"
        with pytest.raises(DomainError):
            await inv.update_issuer_profile(
                s,
                org_id=org,
                actor_id=user,
                profile_id=profile.id,
                values={"postal_code": "202129"},
            )


async def test_the_xml_preview_refuses_a_document_transmit_would_refuse() -> None:
    """The preview used to be byte-faithful but not validity-faithful: it
    handed back a downloadable document the gate would reject, and a connector
    dry-run called that a clean shadow run. Here the offending value can only
    reach the row through the counterpart, whose postal code is deliberately
    not constrained (a foreign one genuinely is not a CAP)."""
    org, user = await _org()
    async with tenant_session(str(org), str(user)) as s:
        client_id = await _setup(s, org, user)
        cp = (
            await s.execute(select(ClientProfile).where(ClientProfile.tag_id == client_id))
        ).scalar_one()
        cp.postal_code = "202129"
        await s.flush()
        d = await inv.create_draft(s, org_id=org, actor_id=user, client_tag_id=client_id, year=2026)
        await inv.add_line(
            s,
            org_id=org,
            actor_id=user,
            invoice_id=d.id,
            expected_version=d.version,
            description="svc",
            unit_price=Decimal(100),
        )
        with pytest.raises(DomainError) as err:
            await inv.get_xml_preview(s, org_id=org, actor_id=user, invoice_id=d.id)
        # The message names the offending element, which is the whole point of
        # running the schema here instead of handing back an unusable file.
        assert "CAP" in str(err.value.params.get("detail", ""))


async def test_self_transmission_survives_a_channel_identified_by_codice_fiscale() -> None:
    """The regression this pins was found by the operator, not by a test.

    A physical person transmitting their OWN invoices has two fiscal
    identifiers: the codice fiscale (16 chars) and the P.IVA (11 digits). The
    channel must be identified by the CODICE FISCALE -- FatturaPA 1.1.1.2 asks
    for one and SdI verifies it in Anagrafe Tributaria as such. Detecting
    self-transmission by comparing the channel against the cedente's P.IVA
    alone therefore breaks the moment the channel is configured with the value
    the tracciato actually wants: the subject is reclassified as an
    intermediary transmitting somebody else's document.
    """
    from mycelium_core.sdi_channel import IntermediaryIdentity

    issuer = IssuerProfile(
        country_code="IT",
        vat_number="01112223334",
        tax_code="VRDGPP80A01L219M",
        legal_name=None,
        first_name="Giuseppe",
        last_name="Verdi",
        tax_regime="RF19",
        address="Via Esempio 2",
        postal_code="10154",
        city="Torino",
        province="TO",
        country="IT",
    )
    by_cf = IntermediaryIdentity(country_code="IT", fiscal_code="VRDGPP80A01L219M")
    by_vat = IntermediaryIdentity(country_code="IT", fiscal_code="01112223334")
    # Either identifier names the same person, so either is self-transmission.
    assert inv._payload_intermediary(issuer, by_cf) is None
    assert inv._payload_intermediary(issuer, by_vat) is None
    # A genuinely different subject still is one.
    other = IntermediaryIdentity(country_code="IT", fiscal_code="11122233344")
    assert inv._payload_intermediary(issuer, other) is other
