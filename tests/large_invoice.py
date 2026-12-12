"""Deterministic synthetic XRechnung 3.0 UBL invoices of any size (SYNTHETIC EXAMPLE, no benchmark data).

``line_invoice(n)`` reproduces the shape of the round-2 field benchmark's HH-014 request: a plain, arithmetically
exact XRechnung 3.0 UBL invoice whose lines repeat. ``n = 9_594`` gives ~4.56 MB and ~250,000 markup tags, i.e. under
the old 5 MiB / 300,000-tag limits, which is what OOM-killed the 512 MiB container. ``attachment_invoice(size)`` is
the opposite shape: one line plus a large base64 attachment (few elements, many bytes), like the official XRechnung
test-suite examples that carry PDFs.

Also runnable as a script for the Docker stress proof: ``python -m tests.large_invoice lines 9594 > big.xml``.
"""

from __future__ import annotations

import base64
import hashlib
import sys
from decimal import ROUND_HALF_UP, Decimal

NS_CAC = "urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2"
NS_CBC = "urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2"
XRECHNUNG_30 = "urn:cen.eu:en16931:2017#compliant#urn:xeinkauf.de:kosit:xrechnung_3.0"
HH014_LINES = 9_594


def _money(tag: str, value: Decimal) -> str:
    return f'<cbc:{tag} currencyID="EUR">{value:.2f}</cbc:{tag}>'


def _party(role: str, name: str, vat: str | None, contact: str) -> str:
    tax = (f"<cac:PartyTaxScheme><cbc:CompanyID>{vat}</cbc:CompanyID><cac:TaxScheme><cbc:ID>VAT</cbc:ID></cac:TaxScheme>"
           "</cac:PartyTaxScheme>") if vat else ""
    return (f'<cac:{role}><cac:Party><cbc:EndpointID schemeID="EM">billing@example.de</cbc:EndpointID>\n'
            "<cac:PostalAddress><cbc:StreetName>Hafenweg 1</cbc:StreetName><cbc:CityName>Hamburg</cbc:CityName>"
            "<cbc:PostalZone>20095</cbc:PostalZone><cac:Country><cbc:IdentificationCode>DE</cbc:IdentificationCode>"
            f"</cac:Country></cac:PostalAddress>\n{tax}\n<cac:PartyLegalEntity><cbc:RegistrationName>{name}"
            f"</cbc:RegistrationName></cac:PartyLegalEntity>{contact}</cac:Party></cac:{role}>")


def _invoice(lines_xml: str, net: Decimal, extra: str = "") -> bytes:
    tax = (net * Decimal("0.19")).quantize(Decimal("0.01"), ROUND_HALF_UP)
    contact = ("<cac:Contact><cbc:Name>Erika Muster</cbc:Name><cbc:Telephone>+49 40 123456</cbc:Telephone>"
               "<cbc:ElectronicMail>erika@example.de</cbc:ElectronicMail></cac:Contact>")
    cat = "<cbc:ID>S</cbc:ID><cbc:Percent>19</cbc:Percent><cac:TaxScheme><cbc:ID>VAT</cbc:ID></cac:TaxScheme>"
    xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<!-- SYNTHETIC EXAMPLE -->
<Invoice xmlns="urn:oasis:names:specification:ubl:schema:xsd:Invoice-2" xmlns:cac="{NS_CAC}" xmlns:cbc="{NS_CBC}">
<cbc:CustomizationID>{XRECHNUNG_30}</cbc:CustomizationID><cbc:ProfileID>urn:fdc:peppol.eu:2017:poacc:billing:01:1.0</cbc:ProfileID>
<cbc:ID>INV-2026-0042</cbc:ID><cbc:IssueDate>2026-01-15</cbc:IssueDate><cbc:DueDate>2026-02-14</cbc:DueDate><cbc:InvoiceTypeCode>380</cbc:InvoiceTypeCode>
<cbc:DocumentCurrencyCode>EUR</cbc:DocumentCurrencyCode><cbc:BuyerReference>04011000-1234512345-06</cbc:BuyerReference>{extra}
{_party("AccountingSupplierParty", "Nordlicht Maschinenbau GmbH", "DE123456788", contact)}{_party("AccountingCustomerParty", "Stadtwerke Beispiel AöR", None, "")}
<cac:PaymentMeans><cbc:PaymentMeansCode>58</cbc:PaymentMeansCode><cac:PayeeFinancialAccount><cbc:ID>DE89370400440532013000</cbc:ID><cac:FinancialInstitutionBranch><cbc:ID>COBADEFFXXX</cbc:ID></cac:FinancialInstitutionBranch></cac:PayeeFinancialAccount></cac:PaymentMeans>
<cac:TaxTotal>{_money("TaxAmount", tax)}<cac:TaxSubtotal>{_money("TaxableAmount", net)}{_money("TaxAmount", tax)}<cac:TaxCategory>{cat}</cac:TaxCategory></cac:TaxSubtotal></cac:TaxTotal>
<cac:LegalMonetaryTotal>{_money("LineExtensionAmount", net)}{_money("TaxExclusiveAmount", net)}{_money("TaxInclusiveAmount", net + tax)}{_money("PayableAmount", net + tax)}</cac:LegalMonetaryTotal>
{lines_xml}</Invoice>"""
    return xml.encode("utf-8")


def _line(n: int, price: Decimal) -> str:
    cat = "<cbc:ID>S</cbc:ID><cbc:Percent>19</cbc:Percent><cac:TaxScheme><cbc:ID>VAT</cbc:ID></cac:TaxScheme>"
    return (f'<cac:InvoiceLine><cbc:ID>{n}</cbc:ID><cbc:InvoicedQuantity unitCode="C62">1</cbc:InvoicedQuantity>'
            f'{_money("LineExtensionAmount", price)}<cac:Item><cbc:Name>Bauteil {n}</cbc:Name>'
            f'<cac:ClassifiedTaxCategory>{cat}</cac:ClassifiedTaxCategory></cac:Item><cac:Price>'
            f'{_money("PriceAmount", price)}</cac:Price></cac:InvoiceLine>')


def line_invoice(n_lines: int, *, pad_to: int | None = None) -> bytes:
    """Valid XRechnung 3.0 UBL invoice with `n_lines` lines at 100.00 EUR each (19% VAT, exact)."""
    price = Decimal("100.00")
    body = "".join(_line(i, price) for i in range(1, n_lines + 1))
    doc = _invoice(body, price * n_lines)
    if pad_to and len(doc) < pad_to:  # pad with a comment (no extra elements) to hit an exact byte size
        filler = b"<!-- " + b"x" * (pad_to - len(doc) - 9) + b" -->\n"
        doc = doc.replace(b"<Invoice ", filler + b"<Invoice ", 1)
    return doc


def attachment_invoice(target_bytes: int) -> bytes:
    """Valid one-line XRechnung 3.0 UBL invoice carrying a deterministic base64 PDF-like attachment."""
    head = _invoice(_line(1, Decimal("100.00")), Decimal("100.00"), extra="{ATTACHMENT}")
    room = max(0, target_bytes - len(head) - 400)
    raw_len = room * 3 // 4
    seed = hashlib.sha256(b"SYNTHETIC EXAMPLE").digest()
    blob = (seed * (raw_len // len(seed) + 1))[:raw_len]
    b64 = base64.b64encode(blob).decode("ascii")
    ref = ('<cac:AdditionalDocumentReference><cbc:ID>Anlage-1</cbc:ID><cac:Attachment>'
           f'<cbc:EmbeddedDocumentBinaryObject mimeCode="application/pdf" filename="anlage.pdf">{b64}'
           '</cbc:EmbeddedDocumentBinaryObject></cac:Attachment></cac:AdditionalDocumentReference>')
    return head.replace(b"{ATTACHMENT}", ref.encode("ascii"), 1)


def rule_breaking_invoice(n_lines: int) -> bytes:
    """Schema-valid invoice whose every line breaks many business rules at once: small input, very large rule report."""
    line = ('<cac:InvoiceLine><cbc:ID/><cbc:LineExtensionAmount currencyID="EUR">-1.234</cbc:LineExtensionAmount>'
            '<cac:AllowanceCharge><cbc:ChargeIndicator>true</cbc:ChargeIndicator>'
            '<cbc:Amount currencyID="XXX">1.234</cbc:Amount></cac:AllowanceCharge><cac:Item><cac:ClassifiedTaxCategory>'
            '<cbc:ID>Q</cbc:ID><cac:TaxScheme><cbc:ID>VAT</cbc:ID></cac:TaxScheme></cac:ClassifiedTaxCategory></cac:Item>'
            '<cac:Price><cbc:PriceAmount currencyID="EUR">-1</cbc:PriceAmount></cac:Price></cac:InvoiceLine>')
    return _invoice(line * n_lines, Decimal("100.00"))


if __name__ == "__main__":  # pragma: no cover - CLI for the Docker stress proof
    kind, size = sys.argv[1], int(sys.argv[2])
    sys.stdout.buffer.write(line_invoice(size) if kind == "lines" else attachment_invoice(size))
