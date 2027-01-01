"""F7 forfettario (regime RF19) correctness, end-to-end (DB-backed).

Mirrors the two real reference invoices the product owner provided
(IT01112223334_UQ6IZ.xml pre-send / _X3RtZ.xml signed): a forfettario
issuer emits 0%-IVA + Natura N2.2 lines, the mandatory statutory
causale, virtual stamp duty (DatiBollo / BolloVirtuale SI) of EUR 2.00
when the taxable reaches the legal threshold, and
ImportoTotaleDocumento = taxable + stamp_duty. Also covers IBAN precedence
(invoice > client > issuer), the live XML/PDF/JSON previews of a draft
(no transmit), and a non-forfettario (RF01) regression that ordinary
behaviour is untouched.
"""

from __future__ import annotations

import uuid

from _pdf_text import pdf_text
from httpx import ASGITransport, AsyncClient

from mycelium_api.main import app
from mycelium_core.services.invoice_format import (
    BOLLO_DICITURA,
    FORFETTARIO_CAUSALE,
    FORFETTARIO_RIFERIMENTO_NORMATIVO,
)

_FORFETTARIO_CAUSALE = FORFETTARIO_CAUSALE


def _email() -> str:
    return f"{uuid.uuid4().hex[:10]}@example.test"


async def _owner(c: AsyncClient) -> dict[str, str]:
    a = (
        await c.post(
            "/auth/signup",
            json={"email": _email(), "password": "testp4ssw0rd", "workspace_name": "F"},
        )
    ).json()
    # Issuer-profile / client writes need the effective role admin;
    # X-Workspace-Role is clamped to the membership (owner here).
    return {
        "Authorization": f"Bearer {a['token']}",
        "X-Workspace-Id": a["workspace_id"],
        "X-Workspace-Role": "owner",
    }


async def test_forfettario_draft_lines_causale_bollo_and_xml_preview() -> None:
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://t") as c:
        h = await _owner(c)

        # Forfettario issuer (RF19) with a fallback IBAN.
        prof = (
            await c.post(
                "/issuer-profiles",
                headers=h,
                json={
                    "label": "Ditta individuale",
                    "legal_name": "Mario Rossi",
                    "tax_code": "RSSMRA80A01H501U",
                    "vat_number": "01112223334",
                    "tax_regime": "RF19",
                    "address": "Via Giuseppe Verdi 77",
                    "postal_code": "10154",
                    "city": "Torino",
                    "province": "TO",
                    "default_iban": "IT60X0542811101000000123456",
                },
            )
        ).json()
        assert prof["tax_regime"] == "RF19"
        assert prof["default_iban"] == "IT60X0542811101000000123456"

        client = (
            await c.post(
                "/clients",
                headers=h,
                json={
                    "name": "Acme",
                    "legal_name": "EXAMPLE S.R.L.",
                    "country_code": "IT",
                    "vat_number": "02223334448",
                    "tax_code": "02223334448",
                    "address": "Via Esempio 1",
                    "postal_code": "00142",
                    "city": "Roma",
                    "province": "RM",
                    "sdi_code": "WXYZ123",
                },
            )
        ).json()

        # No purpose passed -> none stored: the statutory wording is added
        # where the document is built, so a draft never holds a copy of it.
        inv = (
            await c.post(
                "/invoices",
                headers=h,
                # Pin series "A": this test asserts on the Numero (A1), it is not
                # exercising the per-client sezionale default.
                json={"client_tag_id": client["id"], "series": "A"},
            )
        ).json()
        assert inv["purpose"] is None
        assert inv["issuer_profile_id"] == prof["id"]
        # IBAN precedence: only issuer.default_iban set -> invoice gets it.
        assert inv["payment_iban"] == "IT60X0542811101000000123456"

        # Line with NO vat_rate / vat_nature passed -> forfettario defaults.
        ln = (
            await c.post(
                f"/invoices/{inv['id']}/lines",
                headers=h,
                json={
                    "expected_version": inv["version"],
                    "description": "Attività di consulenza Tecnologica Aprile 2026",
                    "unit_price": "3731.00",
                    "quantity": "1",
                },
            )
        ).json()
        assert ln["vat_rate"] == "0.00"
        assert ln["vat_nature"] == "N2.2"

        # Totals: taxable 3731, vat 0, stamp_duty 2.00 (>= 77.47), total 3733.
        got = (await c.get(f"/invoices/{inv['id']}", headers=h)).json()
        assert got["taxable"] == "3731.00"
        assert got["vat"] == "0.00"
        assert got["stamp_duty"] == "2.00"
        assert got["total"] == "3733.00"  # taxable + stamp_duty

        # XML preview BEFORE transmit (never 404 for a valid draft).
        xml = (await c.get(f"/invoices/{inv['id']}/xml", headers=h)).json()["xml"]
        assert "<RegimeFiscale>RF19</RegimeFiscale>" in xml
        assert "<DatiBollo><BolloVirtuale>SI</BolloVirtuale>" in xml
        assert "<ImportoBollo>2.00</ImportoBollo></DatiBollo>" in xml
        assert "<ImportoTotaleDocumento>3733.00</ImportoTotaleDocumento>" in xml
        # DatiRiepilogo carries Natura after AliquotaIVA, before Imponibile.
        assert (
            "<DatiRiepilogo><AliquotaIVA>0.00</AliquotaIVA><Natura>N2.2</Natura>"
            "<ImponibileImporto>3731.00</ImponibileImporto>"
            "<Imposta>0.00</Imposta>" in xml
        )
        assert "<RiferimentoNormativo>" in xml  # forfettario default (#1)
        assert _FORFETTARIO_CAUSALE in xml
        # ANTEPRIMA progressivo + would-be number, no allocation.
        assert "<ProgressivoInvio>ANTEPRIMA</ProgressivoInvio>" in xml
        assert "<Numero>A-1</Numero>" in xml
        still = (await c.get(f"/invoices/{inv['id']}", headers=h)).json()
        assert still["number"] is None  # preview did not allocate

        # PDF preview: 200 application/pdf, %PDF magic.
        pdf = await c.get(f"/invoices/{inv['id']}/pdf", headers=h)
        assert pdf.status_code == 200
        assert pdf.headers["content-type"] == "application/pdf"
        assert pdf.content[:4] == b"%PDF"
        assert pdf_text(pdf.content).count(_FORFETTARIO_CAUSALE) == 1

        # JSON preview exposes the SdI address + effective IBAN + regime.
        prev = (await c.get(f"/invoices/{inv['id']}/preview", headers=h)).json()
        assert prev["is_forfettario"] is True
        assert prev["purpose"] is None
        assert prev["causali"] == [_FORFETTARIO_CAUSALE]
        assert prev["client"]["sdi_code"] == "WXYZ123"
        assert prev["client"]["pec"] is None
        assert prev["effective_iban"] == "IT60X0542811101000000123456"
        assert prev["iban_source"] == "issuer"
        assert prev["totals"]["stamp_duty"] == "2.00"
        assert prev["totals"]["total"] == "3733.00"
        assert prev["number"] == "A-1"

        # Transmit freezes the same conformant document.
        tx = await c.post(
            f"/invoices/{inv['id']}/transmit",
            headers=h,
            json={
                "expected_version": (await c.get(f"/invoices/{inv['id']}", headers=h)).json()[
                    "version"
                ]
            },
        )
        assert tx.status_code == 200
        body = tx.json()
        assert body["state"] == "transmitted"
        assert body["stamp_duty"] == "2.00"
        assert body["total"] == "3733.00"
        sent = (await c.get(f"/invoices/{inv['id']}/xml", headers=h)).json()["xml"]
        assert "<Numero>A-1</Numero>" in sent
        assert "ANTEPRIMA" not in sent  # real progressivo now


async def test_forfettario_bollo_below_threshold_is_zero() -> None:
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://t") as c:
        h = await _owner(c)
        prof = (
            await c.post(
                "/issuer-profiles",
                headers=h,
                json={
                    "label": "DI",
                    "legal_name": "Mario Rossi",
                    "tax_code": "RSSMRA80A01H501U",
                    "vat_number": "01112223334",
                    "tax_regime": "RF19",
                    "address": "Via X 1",
                    "postal_code": "10100",
                    "city": "Torino",
                },
            )
        ).json()
        assert prof["tax_regime"] == "RF19"
        client = (
            await c.post(
                "/clients",
                headers=h,
                json={
                    "name": "C",
                    "legal_name": "C SRL",
                    "country_code": "IT",
                    "vat_number": "02223334448",
                    "sdi_code": "WXYZ123",
                    "address": "Via Cliente 5",
                    "postal_code": "20100",
                    "city": "Milano",
                },
            )
        ).json()
        inv = (await c.post("/invoices", headers=h, json={"client_tag_id": client["id"]})).json()
        # 50.00 < 77.47 threshold -> no stamp_duty.
        await c.post(
            f"/invoices/{inv['id']}/lines",
            headers=h,
            json={
                "expected_version": inv["version"],
                "description": "small",
                "unit_price": "50.00",
                "quantity": "1",
            },
        )
        got = (await c.get(f"/invoices/{inv['id']}", headers=h)).json()
        assert got["taxable"] == "50.00"
        assert got["stamp_duty"] == "0.00"
        assert got["total"] == "50.00"  # taxable + stamp_duty(0)
        xml = (await c.get(f"/invoices/{inv['id']}/xml", headers=h)).json()["xml"]
        assert "<DatiBollo>" not in xml
        assert "<Natura>N2.2</Natura>" in xml  # still 0% + Natura
        assert "<RiferimentoNormativo>" in xml  # forfettario default (#1)


async def test_iban_precedence_invoice_over_client_over_issuer() -> None:
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://t") as c:
        h = await _owner(c)
        prof = (
            await c.post(
                "/issuer-profiles",
                headers=h,
                json={
                    "label": "DI",
                    "legal_name": "Mario Rossi",
                    "tax_code": "RSSMRA80A01H501U",
                    "vat_number": "01112223334",
                    "tax_regime": "RF19",
                    "address": "Via X 1",
                    "postal_code": "10100",
                    "city": "Torino",
                    "default_iban": "IT00ISSUER000000000000000000000",
                },
            )
        ).json()
        assert prof["default_iban"] == "IT00ISSUER000000000000000000000"

        # 1) Only issuer.default_iban -> invoice gets the issuer IBAN.
        c1 = (
            await c.post(
                "/clients",
                headers=h,
                json={
                    "name": "NoIban",
                    "legal_name": "No Iban SRL",
                    "country_code": "IT",
                    "vat_number": "02223334448",
                    "sdi_code": "WXYZ123",
                },
            )
        ).json()
        i1 = (await c.post("/invoices", headers=h, json={"client_tag_id": c1["id"]})).json()
        assert i1["payment_iban"] == "IT00ISSUER000000000000000000000"
        prev1 = (await c.get(f"/invoices/{i1['id']}/preview", headers=h)).json()
        assert prev1["iban_source"] == "issuer"

        # 2) client.payment_iban overrides the issuer default.
        c2 = (
            await c.post(
                "/clients",
                headers=h,
                json={
                    "name": "CliIban",
                    "legal_name": "Cli Iban SRL",
                    "country_code": "IT",
                    "vat_number": "02223334448",
                    "sdi_code": "WXYZ123",
                    "payment_iban": "IT11CLIENT000000000000000000000",
                },
            )
        ).json()
        # POST /clients returns a TagOut; the invoicing card (with
        # payment_iban) is on ClientOut, surfaced by GET /clients.
        listed = (await c.get("/clients", headers=h)).json()
        c2_full = next(x for x in listed if x["id"] == c2["id"])
        assert c2_full["payment_iban"] == "IT11CLIENT000000000000000000000"
        i2 = (await c.post("/invoices", headers=h, json={"client_tag_id": c2["id"]})).json()
        assert i2["payment_iban"] == "IT11CLIENT000000000000000000000"
        prev2 = (await c.get(f"/invoices/{i2['id']}/preview", headers=h)).json()
        assert prev2["iban_source"] == "client"

        # 3) An explicit invoice IBAN wins over both.
        patched = await c.patch(
            f"/invoices/{i2['id']}",
            headers=h,
            json={
                "expected_version": i2["version"],
                "payment_iban": "IT22INVOICE00000000000000000000",
            },
        )
        assert patched.status_code == 200
        assert patched.json()["payment_iban"] == "IT22INVOICE00000000000000000000"
        prev3 = (await c.get(f"/invoices/{i2['id']}/preview", headers=h)).json()
        assert prev3["effective_iban"] == "IT22INVOICE00000000000000000000"
        assert prev3["iban_source"] == "invoice"


async def test_ordinary_regime_rf01_is_untouched() -> None:
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://t") as c:
        h = await _owner(c)
        # Default regime RF01 (ordinary): no forfettario behaviour.
        prof = (
            await c.post(
                "/issuer-profiles",
                headers=h,
                json={
                    "label": "Srl",
                    "legal_name": "Acme Srl",
                    "vat_number": "01234567890",
                    "address": "Via Roma 1",
                    "postal_code": "00100",
                    "city": "Roma",
                },
            )
        ).json()
        assert prof["tax_regime"] == "RF01"
        client = (
            await c.post(
                "/clients",
                headers=h,
                json={
                    "name": "Cli",
                    "legal_name": "Cli SpA",
                    "country_code": "IT",
                    "vat_number": "09876543210",
                    "sdi_code": "ABCDEFG",
                    "address": "Via Cliente 5",
                    "postal_code": "20100",
                    "city": "Milano",
                },
            )
        ).json()
        inv = (await c.post("/invoices", headers=h, json={"client_tag_id": client["id"]})).json()
        # No forfettario purpose defaulted for an ordinary issuer.
        assert inv["purpose"] is None
        # No vat_rate passed -> ordinary default 22%, no Natura.
        ln = (
            await c.post(
                f"/invoices/{inv['id']}/lines",
                headers=h,
                json={
                    "expected_version": inv["version"],
                    "description": "consulting",
                    "unit_price": "100.00",
                    "quantity": "2",
                },
            )
        ).json()
        assert ln["vat_rate"] == "22.00"
        assert ln["vat_nature"] is None
        got = (await c.get(f"/invoices/{inv['id']}", headers=h)).json()
        assert got["taxable"] == "200.00"
        assert got["vat"] == "44.00"
        assert got["stamp_duty"] == "0.00"
        assert got["total"] == "244.00"  # 200 + 22%, no stamp_duty
        xml = (await c.get(f"/invoices/{inv['id']}/xml", headers=h)).json()["xml"]
        assert "<DatiBollo>" not in xml
        assert "<Natura>" not in xml
        assert "<ImportoTotaleDocumento>244.00</ImportoTotaleDocumento>" in xml
        assert "RF01" in xml


async def test_issuer_statutory_wordings_configurable_and_immutable_after_emit() -> None:
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://t") as c:
        h = await _owner(c)
        assert "D.Lgs. 19 giugno 2026, n. 117" in FORFETTARIO_CAUSALE
        assert "117/2026" in FORFETTARIO_RIFERIMENTO_NORMATIVO

        # Create RF19 profile with defaults: effective_* expose 2027 D.Lgs. 117/2026 wording.
        prof = (
            await c.post(
                "/issuer-profiles",
                headers=h,
                json={
                    "label": "DI",
                    "legal_name": "Mario Rossi",
                    "tax_code": "RSSMRA80A01H501U",
                    "vat_number": "01112223334",
                    "tax_regime": "RF19",
                    "address": "Via Verdi 1",
                    "postal_code": "10100",
                    "city": "Torino",
                    "province": "TO",
                },
            )
        ).json()
        assert prof["statutory_causali"] is None
        assert prof["effective_statutory_causali"] == [FORFETTARIO_CAUSALE]
        assert prof["effective_legal_reference"] == FORFETTARIO_RIFERIMENTO_NORMATIVO
        assert prof["effective_stamp_duty_wording"] == BOLLO_DICITURA

        client = (
            await c.post(
                "/clients",
                headers=h,
                json={
                    "name": "C27",
                    "legal_name": "CLIENTE SRL",
                    "country_code": "IT",
                    "vat_number": "02223334448",
                    "tax_code": "02223334448",
                    "sdi_code": "WXYZ123",
                    "address": "Via Roma 2",
                    "postal_code": "20100",
                    "city": "Milano",
                    "province": "MI",
                },
            )
        ).json()

        # Configure custom multi-entry statutory causali, legal_reference, stamp_duty_wording.
        wording_iva = (
            "Operazione effettuata senza applicazione dell'IVA ai sensi "
            "dell'art. 234, comma 1, lett. a), D.Lgs. 117/2026 (regime forfetario)."
        )
        wording_ritenuta = (
            "Compenso non soggetto a ritenuta d'acconto ai sensi dell'art. 235, "
            "comma 4, del D.Lgs. 19 giugno 2026, n. 117."
        )
        custom_ref = "Art. 234 c.1 lett. a) D.Lgs. 117/2026"
        custom_bollo = "Imposta di bollo assolta virtualmente (test)"
        patched = (
            await c.patch(
                f"/issuer-profiles/{prof['id']}",
                headers=h,
                json={
                    "statutory_causali": [wording_iva, wording_ritenuta],
                    "legal_reference": custom_ref,
                    "stamp_duty_wording": custom_bollo,
                },
            )
        ).json()
        assert patched["effective_statutory_causali"] == [wording_iva, wording_ritenuta]
        assert patched["effective_legal_reference"] == custom_ref
        assert patched["effective_stamp_duty_wording"] == custom_bollo

        # Draft created after edit inherits the custom wording and emits both <Causale> tags.
        inv = (
            await c.post(
                "/invoices",
                headers=h,
                json={"client_tag_id": client["id"], "series": "A"},
            )
        ).json()
        assert inv["purpose"] is None
        await c.post(
            f"/invoices/{inv['id']}/lines",
            headers=h,
            json={
                "expected_version": inv["version"],
                "description": "Consulenza",
                "unit_price": "100.00",
                "quantity": "1",
            },
        )
        xml_preview = (await c.get(f"/invoices/{inv['id']}/xml", headers=h)).json()["xml"]
        assert f"<Causale>{wording_iva}</Causale>" in xml_preview
        assert f"<Causale>{wording_ritenuta}</Causale>" in xml_preview
        assert f"<RiferimentoNormativo>{custom_ref}</RiferimentoNormativo>" in xml_preview

        # Transmit freezes the emitted XML.
        ver = (await c.get(f"/invoices/{inv['id']}", headers=h)).json()["version"]
        tx = await c.post(
            f"/invoices/{inv['id']}/transmit",
            headers=h,
            json={"expected_version": ver},
        )
        assert tx.status_code == 200
        sent_xml = (await c.get(f"/invoices/{inv['id']}/xml", headers=h)).json()["xml"]
        sent_page = pdf_text((await c.get(f"/invoices/{inv['id']}/pdf", headers=h)).content)
        for wording in (wording_iva, wording_ritenuta, custom_bollo):
            assert sent_page.count(wording) == 1

        # Updating all three wordings later alters neither the XML nor the page.
        updated_wording = "Nuova dicitura normativa successiva"
        upd = await c.patch(
            f"/issuer-profiles/{prof['id']}",
            headers=h,
            json={
                "statutory_causali": [updated_wording],
                "legal_reference": "Riferimento successivo",
                "stamp_duty_wording": "Bollo successivo",
            },
        )
        assert upd.status_code == 200
        frozen_xml = (await c.get(f"/invoices/{inv['id']}/xml", headers=h)).json()["xml"]
        assert frozen_xml == sent_xml
        pdf_resp = await c.get(f"/invoices/{inv['id']}/pdf", headers=h)
        assert pdf_resp.status_code == 200
        assert pdf_text(pdf_resp.content) == sent_page

        # Validation rejects entries exceeding FatturaPA Latin-1 length after EUR expansion.
        bad = await c.patch(
            f"/issuer-profiles/{prof['id']}",
            headers=h,
            json={"statutory_causali": ["€" * 70]},  # 210 chars after EUR expansion
        )
        assert bad.status_code in (400, 422)
        bad_empty = await c.patch(
            f"/issuer-profiles/{prof['id']}",
            headers=h,
            json={"statutory_causali": ["株式会社"]},
        )
        assert bad_empty.status_code in (400, 422)
        bad_ref = await c.patch(
            f"/issuer-profiles/{prof['id']}",
            headers=h,
            json={"legal_reference": "a" * 101},
        )
        assert bad_ref.status_code == 422

        # A regime outside the schema's list is refused on both verbs, and the
        # refusal leaves the profile as it was.
        for regime in ("", "rf19", "RF99", "garbage"):
            on_update = await c.patch(
                f"/issuer-profiles/{prof['id']}", headers=h, json={"tax_regime": regime}
            )
            on_create = await c.post(
                "/issuer-profiles",
                headers=h,
                json={"label": "X", "legal_name": "X", "tax_regime": regime},
            )
            assert {on_update.status_code, on_create.status_code} <= {400, 422}, regime
        listed = (await c.get("/issuer-profiles", headers=h)).json()
        assert [p["tax_regime"] for p in listed] == ["RF19"]

        # Clearing overrides restores built-in D.Lgs. 117/2026 defaults.
        cleared = (
            await c.patch(
                f"/issuer-profiles/{prof['id']}",
                headers=h,
                json={
                    "statutory_causali": [],
                    "legal_reference": "",
                    "stamp_duty_wording": "",
                },
            )
        ).json()
        assert cleared["statutory_causali"] is None
        assert cleared["legal_reference"] is None
        assert cleared["stamp_duty_wording"] is None
        assert cleared["effective_statutory_causali"] == [FORFETTARIO_CAUSALE]
        assert cleared["effective_legal_reference"] == FORFETTARIO_RIFERIMENTO_NORMATIVO
        assert cleared["effective_stamp_duty_wording"] == BOLLO_DICITURA
