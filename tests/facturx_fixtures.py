"""Synthetic Factur-X / ZUGFeRD CII invoices per profile, valid under the official FeRD / FNFE-MPE XSD and Schematron.

``facturx_invoice(profile, n)`` gives MINIMUM, BASIC WL, BASIC, EN 16931 or EXTENDED; the last three carry ``n`` lines
(SYNTHETIC EXAMPLE, no benchmark data). ``sub_lines=True`` adds an EXTENDED-only construct: a GROUP line whose amount is
already in its DETAIL lines, which the CEN core rules (BR-CO-10, BR-S-08) reject and the EXTENDED rules accept.

Runnable for the Docker stress proof: ``python -m tests.facturx_fixtures extended 2500 > big.xml``.
"""

from __future__ import annotations

import sys
from decimal import ROUND_HALF_UP, Decimal

URN = {
    "minimum": "urn:factur-x.eu:1p0:minimum",
    "basicwl": "urn:factur-x.eu:1p0:basicwl",
    "basic": "urn:cen.eu:en16931:2017#compliant#urn:factur-x.eu:1p0:basic",
    "en16931": "urn:cen.eu:en16931:2017",
    "extended": "urn:cen.eu:en16931:2017#conformant#urn:factur-x.eu:1p0:extended",
}
NO_LINES = ("minimum", "basicwl")


def _line(n: int, *, net: str = "100.00", parent: int | None = None, kind: str | None = None) -> str:
    hierarchy = (f"<ram:ParentLineID>{parent}</ram:ParentLineID>" if parent else "") + (
        f"<ram:LineStatusReasonCode>{kind}</ram:LineStatusReasonCode>" if kind else "")
    return (f"<ram:IncludedSupplyChainTradeLineItem><ram:AssociatedDocumentLineDocument><ram:LineID>{n}</ram:LineID>{hierarchy}"
            f"</ram:AssociatedDocumentLineDocument><ram:SpecifiedTradeProduct><ram:Name>Bauteil {n}</ram:Name></ram:SpecifiedTradeProduct>"
            f"<ram:SpecifiedLineTradeAgreement><ram:NetPriceProductTradePrice><ram:ChargeAmount>{net}</ram:ChargeAmount>"
            "</ram:NetPriceProductTradePrice></ram:SpecifiedLineTradeAgreement><ram:SpecifiedLineTradeDelivery>"
            '<ram:BilledQuantity unitCode="C62">1</ram:BilledQuantity></ram:SpecifiedLineTradeDelivery>'
            "<ram:SpecifiedLineTradeSettlement><ram:ApplicableTradeTax><ram:TypeCode>VAT</ram:TypeCode><ram:CategoryCode>S</ram:CategoryCode>"
            "<ram:RateApplicablePercent>20.00</ram:RateApplicablePercent></ram:ApplicableTradeTax>"
            f"<ram:SpecifiedTradeSettlementLineMonetarySummation><ram:LineTotalAmount>{net}</ram:LineTotalAmount>"
            "</ram:SpecifiedTradeSettlementLineMonetarySummation></ram:SpecifiedLineTradeSettlement></ram:IncludedSupplyChainTradeLineItem>\n")


def facturx_invoice(profile: str, n: int = 2, *, sub_lines: bool = False, lines_xml: str | None = None) -> str:
    """A valid invoice of the given profile with ``n`` lines of 100.00 EUR net (20 % VAT)."""
    net = Decimal("100.00") * n
    tax = (net * Decimal("0.20")).quantize(Decimal("0.01"), ROUND_HALF_UP)
    gross = net + tax
    if lines_xml is None:
        lines_xml = "".join(_line(i) for i in range(1, n + 1))
        if sub_lines:
            lines_xml = _line(1, net=str(net), kind="GROUP") + "".join(_line(i + 1, parent=1, kind="DETAIL") for i in range(1, n + 1))
    if profile in NO_LINES:
        lines_xml = ""
    full = profile != "minimum"
    address = ("<ram:PostcodeCode>{}</ram:PostcodeCode><ram:LineOne>12 rue de l'Exemple</ram:LineOne><ram:CityName>{}</ram:CityName>"
               if full else "")
    buyer_address = (f"<ram:PostalTradeAddress>{address.format('33000', 'Bordeaux')}<ram:CountryID>FR</ram:CountryID></ram:PostalTradeAddress>"
                     if full else "")
    breakdown = (f"<ram:ApplicableTradeTax><ram:CalculatedAmount>{tax}</ram:CalculatedAmount><ram:TypeCode>VAT</ram:TypeCode>"
                 f"<ram:BasisAmount>{net}</ram:BasisAmount><ram:CategoryCode>S</ram:CategoryCode>"
                 "<ram:RateApplicablePercent>20.00</ram:RateApplicablePercent></ram:ApplicableTradeTax><ram:SpecifiedTradePaymentTerms>"
                 '<ram:DueDateDateTime><udt:DateTimeString format="102">20260221</udt:DateTimeString></ram:DueDateDateTime>'
                 "</ram:SpecifiedTradePaymentTerms>" if full else "")
    line_total = f"<ram:LineTotalAmount>{net}</ram:LineTotalAmount>" if full else ""
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!-- SYNTHETIC EXAMPLE -->
<rsm:CrossIndustryInvoice xmlns:rsm="urn:un:unece:uncefact:data:standard:CrossIndustryInvoice:100" xmlns:ram="urn:un:unece:uncefact:data:standard:ReusableAggregateBusinessInformationEntity:100" xmlns:udt="urn:un:unece:uncefact:data:standard:UnqualifiedDataType:100">
<rsm:ExchangedDocumentContext><ram:GuidelineSpecifiedDocumentContextParameter><ram:ID>{URN[profile]}</ram:ID></ram:GuidelineSpecifiedDocumentContextParameter></rsm:ExchangedDocumentContext>
<rsm:ExchangedDocument><ram:ID>FA-2026-0137</ram:ID><ram:TypeCode>380</ram:TypeCode><ram:IssueDateTime><udt:DateTimeString format="102">20260122</udt:DateTimeString></ram:IssueDateTime></rsm:ExchangedDocument>
<rsm:SupplyChainTradeTransaction>
{lines_xml}<ram:ApplicableHeaderTradeAgreement><ram:BuyerReference>SERVICE-ACHATS-42</ram:BuyerReference>
<ram:SellerTradeParty><ram:Name>Atelier Exemple SAS (Synthetic)</ram:Name><ram:SpecifiedLegalOrganization><ram:ID schemeID="0002">123456782</ram:ID></ram:SpecifiedLegalOrganization><ram:PostalTradeAddress>{address.format('69002', 'Lyon')}<ram:CountryID>FR</ram:CountryID></ram:PostalTradeAddress><ram:SpecifiedTaxRegistration><ram:ID schemeID="VA">FR11123456782</ram:ID></ram:SpecifiedTaxRegistration></ram:SellerTradeParty>
<ram:BuyerTradeParty><ram:Name>Cooperative Exemple (Synthetic)</ram:Name>{buyer_address}</ram:BuyerTradeParty></ram:ApplicableHeaderTradeAgreement>
<ram:ApplicableHeaderTradeDelivery/>
<ram:ApplicableHeaderTradeSettlement><ram:InvoiceCurrencyCode>EUR</ram:InvoiceCurrencyCode>{breakdown}<ram:SpecifiedTradeSettlementHeaderMonetarySummation>{line_total}<ram:TaxBasisTotalAmount>{net}</ram:TaxBasisTotalAmount><ram:TaxTotalAmount currencyID="EUR">{tax}</ram:TaxTotalAmount><ram:GrandTotalAmount>{gross}</ram:GrandTotalAmount><ram:DuePayableAmount>{gross}</ram:DuePayableAmount></ram:SpecifiedTradeSettlementHeaderMonetarySummation></ram:ApplicableHeaderTradeSettlement>
</rsm:SupplyChainTradeTransaction></rsm:CrossIndustryInvoice>
"""


def rule_breaking_lines(n: int) -> str:
    """Schema-valid lines that each break several business rules: small input, very large rule report."""
    line = (_line(1, net="-1.234").replace("<ram:LineID>1<", "<ram:LineID><").replace("<ram:Name>Bauteil 1<", "<ram:Name><")
            .replace("<ram:CategoryCode>S<", "<ram:CategoryCode>Q<").replace('unitCode="C62"', 'unitCode="XXX"'))
    return line * n


if __name__ == "__main__":  # pragma: no cover - CLI for the Docker stress proof
    what, size = sys.argv[1], int(sys.argv[2])
    broken = what.endswith("-broken")
    what = what.removesuffix("-broken")
    sys.stdout.write(facturx_invoice(what, size, lines_xml=rule_breaking_lines(size) if broken else None))
