"""XXE-safe, deterministic e-invoice validation engine.

* Parsing: defusedxml with DTDs, entity declarations and external references forbidden.
* Money: decimal.Decimal only, ROUND_HALF_UP to 2 places, ±0.01 tolerance.
* Syntaxes: UBL 2.1, UN/CEFACT CII, KSeF FA(2), Facturae 3.2.x, AEAT Veri*factu.
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Iterable
from xml.etree.ElementTree import Element, ParseError

import defusedxml.ElementTree as SafeET
from defusedxml import DefusedXmlException

from app.identifiers import (
    VAT_PREFIXES,
    bic_is_valid,
    es_nif_kind,
    iban_is_valid,
    leitweg_check,
    nip_is_valid,
    siren_siret_is_valid,
    vat_id_check,
)
from app.rules import RULES_BY_ID

log = logging.getLogger(__name__)

MAX_XML_BYTES = 1_048_576
TOLERANCE = Decimal("0.01")
CENT = Decimal("0.01")

NS_UBL_INVOICE = "urn:oasis:names:specification:ubl:schema:xsd:Invoice-2"
NS_UBL_CREDIT = "urn:oasis:names:specification:ubl:schema:xsd:CreditNote-2"
NS_CII = "urn:un:unece:uncefact:data:standard:CrossIndustryInvoice:100"
NS_KSEF_FA2 = "http://crd.gov.pl/wzor/2023/06/29/12648/"
NS = {
    "cbc": "urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2",
    "cac": "urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2",
    "rsm": NS_CII,
    "ram": "urn:un:unece:uncefact:data:standard:ReusableAggregateBusinessInformationEntity:100",
    "udt": "urn:un:unece:uncefact:data:standard:UnqualifiedDataType:100",
}

SUPPORTED_PROFILES: dict[str, str] = {
    "auto": "Auto-detect",
    "en16931-ubl": "EN 16931 · UBL 2.1",
    "en16931-cii": "EN 16931 · UN/CEFACT CII",
    "xrechnung": "XRechnung 3.0 (UBL or CII)",
    "zugferd": "ZUGFeRD 2.x (CII)",
    "facturx": "Factur-X 1.0 (CII)",
    "ksef": "KSeF FA(2) · Poland",
    "facturae": "Facturae 3.2.x · Spain",
    "verifactu": "Veri*factu RegistroAlta · Spain",
}
PROFILE_FAMILY = {
    "en16931-ubl": "ubl", "en16931-cii": "cii", "xrechnung": "ubl|cii", "zugferd": "cii",
    "facturx": "cii", "ksef": "ksef", "facturae": "facturae", "verifactu": "verifactu",
}
FAMILY_LABEL = {
    "ubl": "UBL 2.1", "cii": "UN/CEFACT CII D16B", "ksef": "KSeF FA(2)",
    "facturae": "Facturae 3.2.x", "verifactu": "AEAT Veri*factu",
}

ISO_4217 = frozenset(
    """AED AFN ALL AMD ANG AOA ARS AUD AWG AZN BAM BBD BDT BGN BHD BIF BMD BND BOB BRL BSD BTN BWP BYN
    BZD CAD CDF CHF CLP CNY COP CRC CUP CVE CZK DJF DKK DOP DZD EGP ERN ETB EUR FJD FKP GBP GEL GHS GIP
    GMD GNF GTQ GYD HKD HNL HTG HUF IDR ILS INR IQD IRR ISK JMD JOD JPY KES KGS KHR KMF KPW KRW KWD KYD
    KZT LAK LBP LKR LRD LSL LYD MAD MDL MGA MKD MMK MNT MOP MRU MUR MVR MWK MXN MYR MZN NAD NGN NIO NOK
    NPR NZD OMR PAB PEN PGK PHP PKR PLN PYG QAR RON RSD RUB RWF SAR SBD SCR SDG SEK SGD SHP SLE SOS SRD
    SSP STN SVC SYP SZL THB TJS TMT TND TOP TRY TTD TWD TZS UAH UGX USD UYU UZS VES VND VUV WST XAF XCD
    XOF XPF YER ZAR ZMW ZWG""".split()
)
UNTDID_1001_EN16931 = frozenset(
    """71 80 81 82 83 84 102 130 202 203 204 211 218 219 261 262 295 296 308 325 326 331 380 381 382 383
    384 385 386 387 388 389 390 393 394 395 396 420 456 457 458 527 532 553 575 623 633 751 780 817 870
    875 876 877 935""".split()
)
FACTURX_PROFILES: dict[str, str] = {
    "urn:factur-x.eu:1p0:minimum": "MINIMUM",
    "urn:factur-x.eu:1p0:basicwl": "BASIC WL",
    "urn:cen.eu:en16931:2017#compliant#urn:factur-x.eu:1p0:basic": "BASIC",
    "urn:cen.eu:en16931:2017": "EN 16931",
    "urn:cen.eu:en16931:2017#conformant#urn:factur-x.eu:1p0:extended": "EXTENDED",
    "urn:cen.eu:en16931:2017#compliant#urn:xeinkauf.de:kosit:xrechnung_3.0": "XRECHNUNG",
}
XRECHNUNG_URN_RE = re.compile(r"urn:xeinkauf\.de:kosit:xrechnung_3\.\d")
DECIMAL_RE = re.compile(r"^[+-]?\d+(?:\.\d+)?$")
KSEF_RATES = {"1": (Decimal("23"), Decimal("22")), "2": (Decimal("8"), Decimal("7")), "3": (Decimal("5"),)}


class DocumentRejected(Exception):
    """Raised when a payload cannot be parsed safely; carries the HTTP status to return."""

    def __init__(self, status_code: int, rule_id: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.rule_id = rule_id
        self.message = message


# --------------------------------------------------------------------------- helpers


def q2(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def fmt(value: Decimal | None) -> str | None:
    return None if value is None else format(value, "f")


def local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def lchild(el: Element | None, name: str) -> Element | None:
    if el is None:
        return None
    for child in el:
        if local(child.tag) == name:
            return child
    return None


def lchildren(el: Element | None, name: str) -> list[Element]:
    return [] if el is None else [c for c in el if local(c.tag) == name]


def lpath(el: Element | None, path: str) -> Element | None:
    for part in path.split("/"):
        el = lchild(el, part)
        if el is None:
            return None
    return el


def ltext(el: Element | None, path: str | None = None) -> str | None:
    node = lpath(el, path) if path else el
    if node is None or node.text is None:
        return None
    text = node.text.strip()
    return text or None


def ntext(el: Element | None, path: str) -> str | None:
    if el is None:
        return None
    node = el.find(path, NS)
    if node is None or node.text is None:
        return None
    text = node.text.strip()
    return text or None


def parse_iso_date(raw: str | None) -> date | None:
    if not raw or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError:
        return None


def parse_compact_date(raw: str | None) -> date | None:
    if not raw or not re.fullmatch(r"\d{8}", raw):
        return None
    try:
        return date(int(raw[:4]), int(raw[4:6]), int(raw[6:]))
    except ValueError:
        return None


def parse_dmy_date(raw: str | None) -> date | None:
    if not raw or not re.fullmatch(r"\d{2}-\d{2}-\d{4}", raw):
        return None
    try:
        return date(int(raw[6:]), int(raw[3:5]), int(raw[:2]))
    except ValueError:
        return None


# --------------------------------------------------------------------------- result context


@dataclass
class Ctx:
    issues: list[dict[str, Any]] = field(default_factory=list)
    info: list[str] = field(default_factory=list)
    checks_passed: int = 0
    rules_seen: set[str] = field(default_factory=set)
    rules_passed: set[str] = field(default_factory=set)

    def check(
        self,
        rule_id: str,
        ok: bool,
        message: str = "",
        *,
        location: str | None = None,
        expected: str | None = None,
        actual: str | None = None,
    ) -> bool:
        self.rules_seen.add(rule_id)
        if ok:
            self.checks_passed += 1
            self.rules_passed.add(rule_id)
            return True
        self.add(rule_id, message, location=location, expected=expected, actual=actual)
        return False

    def add(
        self,
        rule_id: str,
        message: str,
        *,
        location: str | None = None,
        expected: str | None = None,
        actual: str | None = None,
    ) -> None:
        rule = RULES_BY_ID[rule_id]
        self.rules_seen.add(rule_id)
        self.issues.append(
            {
                "rule_id": rule_id,
                "severity": rule.severity,
                "title": rule.title,
                "message": message or rule.title,
                "bt": rule.bt,
                "location": location,
                "expected": expected,
                "actual": actual,
                "url": f"/rules/{rule_id}",
            }
        )

    def dec(self, raw: str | None, label: str) -> Decimal | None:
        """Parse a decimal; a present-but-malformed value records FMT-DEC-01."""
        if raw is None:
            return None
        cleaned = raw.strip()
        if not DECIMAL_RE.fullmatch(cleaned):
            self.add("FMT-DEC-01", f"{label} is not a plain decimal number", location=label, actual=raw)
            return None
        try:
            return Decimal(cleaned)
        except InvalidOperation:  # pragma: no cover - regex already guarantees validity
            self.add("FMT-DEC-01", f"{label} is not a plain decimal number", location=label, actual=raw)
            return None

    def money_eq(
        self,
        rule_id: str,
        stated: Decimal | None,
        computed: Decimal | None,
        label: str,
        formula: str,
    ) -> None:
        if stated is None or computed is None:
            return
        diff = abs(stated - computed)
        self.check(
            rule_id,
            diff <= TOLERANCE,
            f"{label} is {fmt(stated)} but {formula} = {fmt(computed)} (off by {fmt(diff)})",
            location=label,
            expected=fmt(computed),
            actual=fmt(stated),
        )


def _required(ctx: Ctx, rule_id: str, value: str | None, label: str) -> bool:
    return ctx.check(rule_id, bool(value), f"{label} is missing", location=label)


# --------------------------------------------------------------------------- parsing


def parse_xml(data: bytes | str) -> Element:
    raw = data.encode("utf-8") if isinstance(data, str) else data
    if len(raw) > MAX_XML_BYTES:
        raise DocumentRejected(413, "XML-SIZE-01", f"XML is {len(raw):,} bytes; the limit is {MAX_XML_BYTES:,} bytes (1 MB).")
    raw = raw.lstrip(b"\xef\xbb\xbf").lstrip()
    if not raw:
        raise DocumentRejected(422, "XML-WF-01", "The XML payload is empty.")
    try:
        return SafeET.fromstring(raw, forbid_dtd=True, forbid_entities=True, forbid_external=True)
    except DefusedXmlException as exc:
        raise DocumentRejected(
            400, "XML-SEC-01", f"Rejected for security: {type(exc).__name__} (DOCTYPE/ENTITY/external references are not allowed)."
        ) from None
    except ParseError as exc:
        raise DocumentRejected(422, "XML-WF-01", f"Malformed XML: {exc}") from None
    except (ValueError, LookupError, UnicodeError, RecursionError) as exc:
        raise DocumentRejected(422, "XML-WF-01", f"Malformed XML: {type(exc).__name__}") from None


def detect_family(root: Element) -> str | None:
    tag = root.tag if isinstance(root.tag, str) else ""
    ns = tag[1:].split("}", 1)[0] if tag.startswith("{") else ""
    name = local(tag)
    if ns in (NS_UBL_INVOICE, NS_UBL_CREDIT) and name in ("Invoice", "CreditNote"):
        return "ubl"
    if ns == NS_CII and name == "CrossIndustryInvoice":
        return "cii"
    if ns == NS_KSEF_FA2 and name == "Faktura":
        return "ksef"
    if name == "Facturae" and "facturae" in ns.lower():
        return "facturae"
    if find_verifactu_record(root) is not None:
        return "verifactu"
    return None


def find_verifactu_record(root: Element) -> Element | None:
    name = local(root.tag)
    if name in ("RegistroFacturacionAlta", "RegistroAlta"):
        return root
    if name == "RegFactuSistemaFacturacion":
        for reg in lchildren(root, "RegistroFactura"):
            alta = lchild(reg, "RegistroAlta")
            if alta is not None:
                return alta
    return None


# --------------------------------------------------------------------------- EN 16931 extraction


def _party_ubl(party: Element | None) -> dict[str, Any]:
    if party is None:
        return {}
    vat = None
    for scheme in party.findall("cac:PartyTaxScheme", NS):
        if (ntext(scheme, "cac:TaxScheme/cbc:ID") or "").upper() == "VAT":
            vat = ntext(scheme, "cbc:CompanyID")
    endpoint = party.find("cbc:EndpointID", NS)
    legal = party.find("cac:PartyLegalEntity/cbc:CompanyID", NS)
    return {
        "name": ntext(party, "cac:PartyLegalEntity/cbc:RegistrationName") or ntext(party, "cac:PartyName/cbc:Name"),
        "vat": vat,
        "legal_id": ntext(party, "cac:PartyLegalEntity/cbc:CompanyID"),
        "legal_scheme": legal.get("schemeID") if legal is not None else None,
        "identifier": ntext(party, "cac:PartyIdentification/cbc:ID"),
        "endpoint": ntext(party, "cbc:EndpointID"),
        "endpoint_scheme": endpoint.get("schemeID") if endpoint is not None else None,
        "country": ntext(party, "cac:PostalAddress/cac:Country/cbc:IdentificationCode"),
    }


def extract_ubl(root: Element) -> dict[str, Any]:
    is_credit = local(root.tag) == "CreditNote"
    currency = ntext(root, "cbc:DocumentCurrencyCode")
    tax_total_el = None
    for tt in root.findall("cac:TaxTotal", NS):
        amount = tt.find("cbc:TaxAmount", NS)
        if amount is not None and (tax_total_el is None or amount.get("currencyID") == currency):
            if tax_total_el is None or tt.find("cac:TaxSubtotal", NS) is not None:
                tax_total_el = tt
    subtotals = []
    if tax_total_el is not None:
        for st in tax_total_el.findall("cac:TaxSubtotal", NS):
            subtotals.append(
                {
                    "category": ntext(st, "cac:TaxCategory/cbc:ID"),
                    "rate": ntext(st, "cac:TaxCategory/cbc:Percent"),
                    "base": ntext(st, "cbc:TaxableAmount"),
                    "amount": ntext(st, "cbc:TaxAmount"),
                }
            )
    lines = []
    line_tag, qty_tag = ("cac:CreditNoteLine", "cbc:CreditedQuantity") if is_credit else ("cac:InvoiceLine", "cbc:InvoicedQuantity")
    for ln in root.findall(line_tag, NS):
        allow, charge = [], []
        for ac in ln.findall("cac:AllowanceCharge", NS):
            target = charge if (ntext(ac, "cbc:ChargeIndicator") or "").lower() == "true" else allow
            target.append(ntext(ac, "cbc:Amount"))
        lines.append(
            {
                "id": ntext(ln, "cbc:ID"),
                "qty": ntext(ln, qty_tag),
                "price": ntext(ln, "cac:Price/cbc:PriceAmount"),
                "base_qty": ntext(ln, "cac:Price/cbc:BaseQuantity"),
                "net": ntext(ln, "cbc:LineExtensionAmount"),
                "allow": allow,
                "charge": charge,
            }
        )
    payments = [
        {
            "code": ntext(pm, "cbc:PaymentMeansCode"),
            "iban": ntext(pm, "cac:PayeeFinancialAccount/cbc:ID"),
            "bic": ntext(pm, "cac:PayeeFinancialAccount/cac:FinancialInstitutionBranch/cbc:ID"),
        }
        for pm in root.findall("cac:PaymentMeans", NS)
    ]
    lmt = root.find("cac:LegalMonetaryTotal", NS)
    return {
        "syntax": "ubl",
        "customization": ntext(root, "cbc:CustomizationID"),
        "profile_id": ntext(root, "cbc:ProfileID"),
        "id": ntext(root, "cbc:ID"),
        "issue_date": ntext(root, "cbc:IssueDate"),
        "date_format": "iso",
        "type_code": ntext(root, "cbc:CreditNoteTypeCode" if is_credit else "cbc:InvoiceTypeCode"),
        "currency": currency,
        "buyer_reference": ntext(root, "cbc:BuyerReference"),
        "seller": _party_ubl(root.find("cac:AccountingSupplierParty/cac:Party", NS)),
        "buyer": _party_ubl(root.find("cac:AccountingCustomerParty/cac:Party", NS)),
        "payments": payments,
        "lines": lines,
        "subtotals": subtotals,
        "totals": {
            "line": ntext(lmt, "cbc:LineExtensionAmount"),
            "allow": ntext(lmt, "cbc:AllowanceTotalAmount"),
            "charge": ntext(lmt, "cbc:ChargeTotalAmount"),
            "tax_excl": ntext(lmt, "cbc:TaxExclusiveAmount"),
            "tax": ntext(tax_total_el, "cbc:TaxAmount"),
            "tax_incl": ntext(lmt, "cbc:TaxInclusiveAmount"),
            "prepaid": ntext(lmt, "cbc:PrepaidAmount"),
            "rounding": ntext(lmt, "cbc:PayableRoundingAmount"),
            "payable": ntext(lmt, "cbc:PayableAmount"),
        },
        "paths": {
            "id": "cbc:ID", "issue_date": "cbc:IssueDate", "type_code": "cbc:InvoiceTypeCode",
            "currency": "cbc:DocumentCurrencyCode", "line": "LegalMonetaryTotal/LineExtensionAmount",
            "tax_excl": "LegalMonetaryTotal/TaxExclusiveAmount", "tax": "TaxTotal/TaxAmount",
            "tax_incl": "LegalMonetaryTotal/TaxInclusiveAmount", "payable": "LegalMonetaryTotal/PayableAmount",
            "iban": "PaymentMeans/PayeeFinancialAccount/ID", "bic": "FinancialInstitutionBranch/ID",
            "buyer_reference": "cbc:BuyerReference",
        },
    }


def _party_cii(party: Element | None) -> dict[str, Any]:
    if party is None:
        return {}
    vat = None
    for reg in party.findall("ram:SpecifiedTaxRegistration", NS):
        node = reg.find("ram:ID", NS)
        if node is not None and node.get("schemeID") == "VA":
            vat = (node.text or "").strip() or None
    legal = party.find("ram:SpecifiedLegalOrganization/ram:ID", NS)
    uri = party.find("ram:URIUniversalCommunication/ram:URIID", NS)
    return {
        "name": ntext(party, "ram:Name"),
        "vat": vat,
        "legal_id": ntext(party, "ram:SpecifiedLegalOrganization/ram:ID"),
        "legal_scheme": legal.get("schemeID") if legal is not None else None,
        "identifier": ntext(party, "ram:ID") or ntext(party, "ram:GlobalID"),
        "endpoint": ntext(party, "ram:URIUniversalCommunication/ram:URIID"),
        "endpoint_scheme": uri.get("schemeID") if uri is not None else None,
        "country": ntext(party, "ram:PostalTradeAddress/ram:CountryID"),
    }


def extract_cii(root: Element) -> dict[str, Any]:
    trade = root.find("rsm:SupplyChainTradeTransaction", NS)
    agreement = trade.find("ram:ApplicableHeaderTradeAgreement", NS) if trade is not None else None
    settlement = trade.find("ram:ApplicableHeaderTradeSettlement", NS) if trade is not None else None
    currency = ntext(settlement, "ram:InvoiceCurrencyCode")
    summation = settlement.find("ram:SpecifiedTradeSettlementHeaderMonetarySummation", NS) if settlement is not None else None
    tax_total = None
    if summation is not None:
        for node in summation.findall("ram:TaxTotalAmount", NS):
            if tax_total is None or node.get("currencyID") in (None, currency):
                tax_total = (node.text or "").strip() or None
    lines = []
    if trade is not None:
        for item in trade.findall("ram:IncludedSupplyChainTradeLineItem", NS):
            allow, charge = [], []
            for ac in item.findall("ram:SpecifiedLineTradeSettlement/ram:SpecifiedTradeAllowanceCharge", NS):
                target = charge if (ntext(ac, "ram:ChargeIndicator/udt:Indicator") or "").lower() == "true" else allow
                target.append(ntext(ac, "ram:ActualAmount"))
            lines.append(
                {
                    "id": ntext(item, "ram:AssociatedDocumentLineDocument/ram:LineID"),
                    "qty": ntext(item, "ram:SpecifiedLineTradeDelivery/ram:BilledQuantity"),
                    "price": ntext(item, "ram:SpecifiedLineTradeAgreement/ram:NetPriceProductTradePrice/ram:ChargeAmount"),
                    "base_qty": ntext(item, "ram:SpecifiedLineTradeAgreement/ram:NetPriceProductTradePrice/ram:BasisQuantity"),
                    "net": ntext(item, "ram:SpecifiedLineTradeSettlement/ram:SpecifiedTradeSettlementLineMonetarySummation/ram:LineTotalAmount"),
                    "allow": allow,
                    "charge": charge,
                }
            )
    subtotals = []
    payments = []
    if settlement is not None:
        for tax in settlement.findall("ram:ApplicableTradeTax", NS):
            subtotals.append(
                {
                    "category": ntext(tax, "ram:CategoryCode"),
                    "rate": ntext(tax, "ram:RateApplicablePercent"),
                    "base": ntext(tax, "ram:BasisAmount"),
                    "amount": ntext(tax, "ram:CalculatedAmount"),
                }
            )
        for pm in settlement.findall("ram:SpecifiedTradeSettlementPaymentMeans", NS):
            payments.append(
                {
                    "code": ntext(pm, "ram:TypeCode"),
                    "iban": ntext(pm, "ram:PayeePartyCreditorFinancialAccount/ram:IBANID"),
                    "bic": ntext(pm, "ram:PayeeSpecifiedCreditorFinancialInstitution/ram:BICID"),
                }
            )
    return {
        "syntax": "cii",
        "customization": ntext(root, "rsm:ExchangedDocumentContext/ram:GuidelineSpecifiedDocumentContextParameter/ram:ID"),
        "profile_id": ntext(root, "rsm:ExchangedDocumentContext/ram:BusinessProcessSpecifiedDocumentContextParameter/ram:ID"),
        "id": ntext(root, "rsm:ExchangedDocument/ram:ID"),
        "issue_date": ntext(root, "rsm:ExchangedDocument/ram:IssueDateTime/udt:DateTimeString"),
        "date_format": "102",
        "type_code": ntext(root, "rsm:ExchangedDocument/ram:TypeCode"),
        "currency": currency,
        "buyer_reference": ntext(agreement, "ram:BuyerReference"),
        "seller": _party_cii(agreement.find("ram:SellerTradeParty", NS) if agreement is not None else None),
        "buyer": _party_cii(agreement.find("ram:BuyerTradeParty", NS) if agreement is not None else None),
        "payments": payments,
        "lines": lines,
        "subtotals": subtotals,
        "totals": {
            "line": ntext(summation, "ram:LineTotalAmount"),
            "allow": ntext(summation, "ram:AllowanceTotalAmount"),
            "charge": ntext(summation, "ram:ChargeTotalAmount"),
            "tax_excl": ntext(summation, "ram:TaxBasisTotalAmount"),
            "tax": tax_total,
            "tax_incl": ntext(summation, "ram:GrandTotalAmount"),
            "prepaid": ntext(summation, "ram:TotalPrepaidAmount"),
            "rounding": ntext(summation, "ram:RoundingAmount"),
            "payable": ntext(summation, "ram:DuePayableAmount"),
        },
        "paths": {
            "id": "ExchangedDocument/ID", "issue_date": "IssueDateTime/DateTimeString", "type_code": "ExchangedDocument/TypeCode",
            "currency": "InvoiceCurrencyCode", "line": "MonetarySummation/LineTotalAmount",
            "tax_excl": "MonetarySummation/TaxBasisTotalAmount", "tax": "MonetarySummation/TaxTotalAmount",
            "tax_incl": "MonetarySummation/GrandTotalAmount", "payable": "MonetarySummation/DuePayableAmount",
            "iban": "PayeePartyCreditorFinancialAccount/IBANID", "bic": "PayeeSpecifiedCreditorFinancialInstitution/BICID",
            "buyer_reference": "ram:BuyerReference",
        },
    }


# --------------------------------------------------------------------------- shared checks


def check_iban_bic(ctx: Ctx, iban: str | None, bic: str | None, iban_path: str, bic_path: str) -> None:
    if iban:
        compact = re.sub(r"\s", "", iban).upper()
        if re.fullmatch(r"[A-Z]{2}\d{2}[A-Z0-9]+", compact):
            ok, reason = iban_is_valid(compact)
            ctx.check("IBAN-MOD97", ok, f"IBAN {compact} is invalid: {reason}", location=iban_path, actual=compact)
    if bic:
        ok, reason = bic_is_valid(bic)
        ctx.check("BIC-FMT-01", ok, f"BIC {bic} is invalid: {reason}", location=bic_path, actual=bic)


def check_vat_id(ctx: Ctx, vat: str | None, who: str, bt: str) -> None:
    if not vat:
        return
    compact = re.sub(r"[\s.\-]", "", vat).upper()
    if not ctx.check(
        "BR-CO-09",
        compact[:2] in VAT_PREFIXES and compact[:2].isalpha(),
        f"{who} VAT ID {vat} has no ISO 3166-1 alpha-2 country prefix",
        location=bt,
        actual=vat,
    ):
        return
    ok, reason = vat_id_check(compact)
    ctx.check("VAT-FMT-01", ok, f"{who} VAT ID {vat}: {reason}", location=bt, actual=vat)


def run_en16931(ctx: Ctx, inv: dict[str, Any], *, lines_required: bool = True) -> None:
    paths = inv["paths"]
    _required(ctx, "BR-01", inv["customization"], "Specification identifier (BT-24)")
    _required(ctx, "BR-02", inv["id"], f"Invoice number BT-1 ({paths['id']})")
    if _required(ctx, "BR-03", inv["issue_date"], f"Issue date BT-2 ({paths['issue_date']})"):
        parsed = parse_iso_date(inv["issue_date"]) if inv["date_format"] == "iso" else parse_compact_date(inv["issue_date"])
        expected = "YYYY-MM-DD" if inv["date_format"] == "iso" else "YYYYMMDD (format 102)"
        ctx.check("FMT-DATE-01", parsed is not None, f"Issue date '{inv['issue_date']}' is not a valid {expected} date",
                  location=paths["issue_date"], expected=expected, actual=inv["issue_date"])
    ctx.check("BR-04", (inv["type_code"] or "") in UNTDID_1001_EN16931,
              f"Invoice type code '{inv['type_code'] or ''}' is missing or not in the EN 16931 UNTDID 1001 subset",
              location=paths["type_code"], actual=inv["type_code"])
    ctx.check("BR-05", (inv["currency"] or "") in ISO_4217,
              f"Currency '{inv['currency'] or ''}' is missing or not an ISO 4217 code", location=paths["currency"], actual=inv["currency"])
    seller, buyer = inv["seller"], inv["buyer"]
    _required(ctx, "BR-06", seller.get("name"), "Seller name (BT-27)")
    _required(ctx, "BR-07", buyer.get("name"), "Buyer name (BT-44)")
    ctx.check("BR-CO-26", any(seller.get(k) for k in ("vat", "legal_id", "identifier")),
              "Seller has no VAT ID (BT-31), legal registration ID (BT-30) or identifier (BT-29)", location="Seller")
    check_vat_id(ctx, seller.get("vat"), "Seller", "BT-31")
    check_vat_id(ctx, buyer.get("vat"), "Buyer", "BT-48")

    payments = inv["payments"]
    ctx.check("BR-49", bool(payments) and all(p.get("code") for p in payments),
              "No payment means type code (BT-81) was found", location="PaymentMeans")
    for p in payments:
        check_iban_bic(ctx, p.get("iban"), p.get("bic"), paths["iban"], paths["bic"])

    # ---- line math
    lines = inv["lines"]
    if lines_required:
        ctx.check("BR-16", bool(lines), "The invoice has no lines", location="InvoiceLine")
    line_sum = Decimal("0")
    line_sum_ok = True
    for idx, ln in enumerate(lines, start=1):
        label = f"Line {ln.get('id') or idx}"
        net = ctx.dec(ln.get("net"), f"{label} net amount (BT-131)")
        qty = ctx.dec(ln.get("qty"), f"{label} quantity (BT-129)")
        price = ctx.dec(ln.get("price"), f"{label} net price (BT-146)")
        base_qty = ctx.dec(ln.get("base_qty"), f"{label} base quantity (BT-149)") or Decimal("1")
        allowances = [ctx.dec(a, f"{label} allowance") for a in ln.get("allow", [])]
        charges = [ctx.dec(c, f"{label} charge") for c in ln.get("charge", [])]
        if net is None:
            line_sum_ok = False
            continue
        line_sum += net
        if qty is not None and price is not None and base_qty != 0:
            computed = q2(qty * price / base_qty + sum((c for c in charges if c is not None), Decimal("0"))
                          - sum((a for a in allowances if a is not None), Decimal("0")))
            ctx.money_eq("CALC-LINE-01", net, computed, f"{label} net amount", f"{fmt(qty)} × {fmt(price)}" + (f" ÷ {fmt(base_qty)}" if base_qty != 1 else ""))

    t = {k: ctx.dec(v, f"{k} ({paths.get(k, k)})") for k, v in inv["totals"].items()}
    zero = Decimal("0")
    if lines and line_sum_ok:
        ctx.money_eq("BR-CO-10", t["line"], line_sum, f"Sum of line net amounts BT-106 ({paths['line']})", "Σ line net amounts")
    if t["line"] is not None and t["tax_excl"] is not None:
        computed = t["line"] - (t["allow"] or zero) + (t["charge"] or zero)
        ctx.money_eq("BR-CO-13", t["tax_excl"], computed, f"Total without VAT BT-109 ({paths['tax_excl']})", "BT-106 − BT-107 + BT-108")
    sub_sum = zero
    sub_ok = bool(inv["subtotals"])
    for st in inv["subtotals"]:
        cat = st.get("category") or "?"
        base = ctx.dec(st.get("base"), f"VAT {cat} taxable amount (BT-116)")
        amount = ctx.dec(st.get("amount"), f"VAT {cat} tax amount (BT-117)")
        rate = ctx.dec(st.get("rate"), f"VAT {cat} rate (BT-119)")
        if amount is None:
            sub_ok = False
        else:
            sub_sum += amount
        if base is not None and amount is not None and rate is not None:
            ctx.money_eq("BR-S-09", amount, q2(base * rate / Decimal("100")),
                         f"VAT category {cat} {fmt(rate)}% amount", f"{fmt(base)} × {fmt(rate)}%")
    if sub_ok and t["tax"] is not None:
        ctx.money_eq("BR-CO-14", t["tax"], sub_sum, f"Total VAT BT-110 ({paths['tax']})", "Σ VAT category amounts")
    if t["tax_excl"] is not None and t["tax_incl"] is not None:
        ctx.money_eq("BR-CO-15", t["tax_incl"], t["tax_excl"] + (t["tax"] or zero),
                     f"Total with VAT BT-112 ({paths['tax_incl']})", f"{fmt(t['tax_excl'])} + {fmt(t['tax'] or zero)}")
    if t["tax_incl"] is not None and t["payable"] is not None:
        ctx.money_eq("BR-CO-16", t["payable"], t["tax_incl"] - (t["prepaid"] or zero) + (t["rounding"] or zero),
                     f"Amount due BT-115 ({paths['payable']})", "BT-112 − BT-113 + BT-114")


def run_xrechnung(ctx: Ctx, inv: dict[str, Any]) -> None:
    ctx.check("BR-DE-21", bool(inv["customization"] and XRECHNUNG_URN_RE.search(inv["customization"])),
              f"BT-24 '{inv['customization'] or ''}' is not the XRechnung 3.x URN", location="BT-24",
              expected="urn:cen.eu:en16931:2017#compliant#urn:xeinkauf.de:kosit:xrechnung_3.0", actual=inv["customization"])
    ref = inv["buyer_reference"]
    if ctx.check("BR-DE-15", bool(ref), "Buyer reference BT-10 (Leitweg-ID) is missing", location=inv["paths"]["buyer_reference"]):
        if re.fullmatch(r"\d{2,12}-.*", ref or ""):
            fmt_ok, digits_ok = leitweg_check(ref)
            ctx.check("XR-LEITWEG-01", fmt_ok and digits_ok,
                      f"Leitweg-ID '{ref}' " + ("has wrong MOD 97-10 check digits" if fmt_ok else "is not coarse[-fine]-check"),
                      location="BT-10", actual=ref)
    ctx.check("XR-EADDR-01", bool(inv["seller"].get("endpoint") and inv["seller"].get("endpoint_scheme")),
              "Seller electronic address BT-34 (with schemeID) is missing", location="Seller/EndpointID")
    ctx.check("XR-EADDR-02", bool(inv["buyer"].get("endpoint") and inv["buyer"].get("endpoint_scheme")),
              "Buyer electronic address BT-49 (with schemeID) is missing", location="Buyer/EndpointID")


def run_facturx(ctx: Ctx, inv: dict[str, Any]) -> str | None:
    tier = FACTURX_PROFILES.get(inv["customization"] or "")
    ctx.check("FX-PROFILE-01", tier is not None, f"Guideline ID '{inv['customization'] or ''}' is not a Factur-X / ZUGFeRD profile URN",
              location="GuidelineSpecifiedDocumentContextParameter/ID", actual=inv["customization"])
    seller = inv["seller"]
    if seller.get("legal_id") and (seller.get("legal_scheme") in ("0002", "0009") or (seller.get("country") == "FR")):
        ok, kind = siren_siret_is_valid(seller["legal_id"])
        ctx.check("FX-SIRET-01", ok, f"Seller {kind if kind != 'format' else 'SIREN/SIRET'} '{seller['legal_id']}' fails "
                  + ("the Luhn check" if kind != "format" else "the 9/14-digit format"),
                  location="SellerTradeParty/SpecifiedLegalOrganization/ID", actual=seller["legal_id"])
    ctx.check("FX-BT10-01", bool(inv["buyer_reference"]), "Buyer reference BT-10 is missing — PDP / Chorus Pro cannot route the invoice",
              location="ApplicableHeaderTradeAgreement/BuyerReference")
    return tier


# --------------------------------------------------------------------------- KSeF FA(2)


def run_ksef(ctx: Ctx, root: Element) -> dict[str, Any]:
    hdr = lchild(root, "Naglowek")
    form = lchild(hdr, "KodFormularza")
    ctx.check("KSEF-HDR-01",
              form is not None and (form.text or "").strip() == "FA" and form.get("kodSystemowy") == "FA (2)"
              and ltext(hdr, "WariantFormularza") == "2",
              "Naglowek must declare KodFormularza FA with kodSystemowy=\"FA (2)\" and WariantFormularza 2",
              location="Naglowek/KodFormularza")
    p1 = lpath(root, "Podmiot1/DaneIdentyfikacyjne")
    p2 = lpath(root, "Podmiot2/DaneIdentyfikacyjne")
    seller_nip, buyer_nip = ltext(p1, "NIP"), ltext(p2, "NIP")
    _required(ctx, "BR-06", ltext(p1, "Nazwa"), "Podmiot1/DaneIdentyfikacyjne/Nazwa")
    _required(ctx, "BR-07", ltext(p2, "Nazwa"), "Podmiot2/DaneIdentyfikacyjne/Nazwa")
    ctx.check("KSEF-NIP-01", nip_is_valid(seller_nip), f"Seller NIP '{seller_nip or ''}' fails the mod-11 checksum",
              location="Podmiot1/DaneIdentyfikacyjne/NIP", actual=seller_nip)
    if buyer_nip:
        ctx.check("KSEF-NIP-02", nip_is_valid(buyer_nip), f"Buyer NIP '{buyer_nip}' fails the mod-11 checksum",
                  location="Podmiot2/DaneIdentyfikacyjne/NIP", actual=buyer_nip)
    fa = lchild(root, "Fa")
    currency, p_1, p_2, p_15_raw = ltext(fa, "KodWaluty"), ltext(fa, "P_1"), ltext(fa, "P_2"), ltext(fa, "P_15")
    missing = [n for n, v in (("KodWaluty", currency), ("P_1", p_1), ("P_2", p_2), ("P_15", p_15_raw)) if not v]
    ctx.check("KSEF-FA-01", not missing, f"Fa is missing {', '.join(missing)}", location="Fa")
    if p_1:
        ctx.check("FMT-DATE-01", parse_iso_date(p_1) is not None, f"P_1 '{p_1}' is not a valid YYYY-MM-DD date",
                  location="Fa/P_1", expected="YYYY-MM-DD", actual=p_1)
    if currency:
        ctx.check("BR-05", currency in ISO_4217, f"KodWaluty '{currency}' is not ISO 4217", location="Fa/KodWaluty", actual=currency)

    nets, vats = {}, {}
    for child in (fa if fa is not None else []):
        name = local(child.tag)
        if re.fullmatch(r"P_13_\d+(?:_\d+)?", name):
            nets[name[5:]] = ctx.dec(child.text, f"Fa/{name}")
        elif re.fullmatch(r"P_14_\d+", name):
            vats[name[5:]] = ctx.dec(child.text, f"Fa/{name}")
    for bucket, rates in KSEF_RATES.items():
        net, vat = nets.get(bucket), vats.get(bucket)
        if net is None or vat is None:
            continue
        candidates = [q2(net * r / Decimal("100")) for r in rates]
        best = min(candidates, key=lambda c: abs(c - vat))
        ctx.money_eq("KSEF-VAT-01", vat, best, f"P_14_{bucket}", f"P_13_{bucket} {fmt(net)} × {fmt(rates[candidates.index(best)])}%")

    lines = lchildren(fa, "FaWiersz")
    ctx.check("BR-16", bool(lines), "Fa has no FaWiersz lines", location="Fa/FaWiersz")
    for ln in lines:
        nr = ltext(ln, "NrWierszaFa") or "?"
        qty = ctx.dec(ltext(ln, "P_8B"), f"FaWiersz {nr} P_8B")
        price = ctx.dec(ltext(ln, "P_9A"), f"FaWiersz {nr} P_9A")
        value = ctx.dec(ltext(ln, "P_11"), f"FaWiersz {nr} P_11")
        if qty is not None and price is not None and value is not None:
            ctx.money_eq("KSEF-LINE-01", value, q2(qty * price), f"FaWiersz {nr} P_11", f"{fmt(qty)} × {fmt(price)}")

    p_15 = ctx.dec(p_15_raw, "Fa/P_15")
    if p_15 is not None and (nets or vats) and None not in nets.values() and None not in vats.values():
        computed = sum(nets.values(), Decimal("0")) + sum(vats.values(), Decimal("0"))
        parts = " + ".join([f"P_13_{k}" for k in nets] + [f"P_14_{k}" for k in vats])
        ctx.money_eq("KSEF-SUM-01", p_15, computed, "Fa/P_15", parts)

    for rb in lpath(fa, "Platnosc").iter() if lpath(fa, "Platnosc") is not None else []:
        if local(rb.tag) in ("RachunekBankowy", "RachunekBankowyFaktora"):
            nrb = re.sub(r"\s", "", ltext(rb, "NrRB") or "")
            iban = f"PL{nrb}" if re.fullmatch(r"\d{26}", nrb) else nrb
            check_iban_bic(ctx, iban or None, ltext(rb, "SWIFT"), "Platnosc/RachunekBankowy/NrRB", "RachunekBankowy/SWIFT")
    return {
        "id": p_2, "issue_date": p_1, "currency": currency,
        "seller": ltext(p1, "Nazwa"), "buyer": ltext(p2, "Nazwa"), "payable": fmt(p_15),
    }


# --------------------------------------------------------------------------- Spain


def _check_es_tax(ctx: Ctx, base: Decimal | None, rate: Decimal | None, amount: Decimal | None, label: str) -> None:
    if base is not None and rate is not None and amount is not None:
        ctx.money_eq("ES-VAT-01", amount, q2(base * rate / Decimal("100")), label, f"{fmt(base)} × {fmt(rate)}%")


def run_facturae(ctx: Ctx, root: Element) -> dict[str, Any]:
    header, parties, invoices = lchild(root, "FileHeader"), lchild(root, "Parties"), lchild(root, "Invoices")
    missing = [n for n, v in (("FileHeader", header), ("Parties", parties), ("Invoices", invoices)) if v is None]
    ctx.check("ES-HDR-01", not missing, f"Facturae is missing {', '.join(missing)}", location="Facturae")
    seller, buyer = lchild(parties, "SellerParty"), lchild(parties, "BuyerParty")

    def party_name(p: Element | None) -> str | None:
        return ltext(p, "LegalEntity/CorporateName") or ltext(p, "Individual/Name")

    seller_nif = ltext(seller, "TaxIdentification/TaxIdentificationNumber")
    buyer_nif = ltext(buyer, "TaxIdentification/TaxIdentificationNumber")
    _required(ctx, "BR-06", party_name(seller), "SellerParty name")
    _required(ctx, "BR-07", party_name(buyer), "BuyerParty name")
    ctx.check("ES-NIF-01", es_nif_kind(seller_nif) is not None, f"Seller NIF '{seller_nif or ''}' has a wrong control character",
              location="SellerParty/TaxIdentification/TaxIdentificationNumber", actual=seller_nif)
    if buyer_nif and ltext(buyer, "TaxIdentification/ResidenceTypeCode") in (None, "R"):
        ctx.check("ES-NIF-02", es_nif_kind(buyer_nif) is not None, f"Buyer NIF '{buyer_nif}' has a wrong control character",
                  location="BuyerParty/TaxIdentification/TaxIdentificationNumber", actual=buyer_nif)
    invoice = lchild(invoices, "Invoice")
    number = ltext(invoice, "InvoiceHeader/InvoiceNumber")
    issue = ltext(invoice, "InvoiceIssueData/IssueDate")
    currency = ltext(invoice, "InvoiceIssueData/InvoiceCurrencyCode") or ltext(header, "Batch/InvoiceCurrencyCode")
    _required(ctx, "BR-02", number, "InvoiceHeader/InvoiceNumber")
    if _required(ctx, "BR-03", issue, "InvoiceIssueData/IssueDate"):
        ctx.check("ES-DATE-01", parse_iso_date(issue) is not None, f"IssueDate '{issue}' is not a valid YYYY-MM-DD date",
                  location="InvoiceIssueData/IssueDate", expected="YYYY-MM-DD", actual=issue)
    ctx.check("BR-05", (currency or "") in ISO_4217, f"Currency '{currency or ''}' is not ISO 4217", location="InvoiceCurrencyCode")

    tax_sum = Decimal("0")
    tax_ok = True
    for idx, tax in enumerate(lchildren(lchild(invoice, "TaxesOutputs"), "Tax"), start=1):
        rate = ctx.dec(ltext(tax, "TaxRate"), f"TaxesOutputs/Tax[{idx}]/TaxRate")
        base = ctx.dec(ltext(tax, "TaxableBase/TotalAmount"), f"Tax[{idx}]/TaxableBase")
        amount = ctx.dec(ltext(tax, "TaxAmount/TotalAmount"), f"Tax[{idx}]/TaxAmount")
        _check_es_tax(ctx, base, rate, amount, f"Tax[{idx}] TaxAmount")
        if amount is None:
            tax_ok = False
        else:
            tax_sum += amount
    lines = lchildren(lchild(invoice, "Items"), "InvoiceLine")
    ctx.check("BR-16", bool(lines), "Items has no InvoiceLine", location="Items/InvoiceLine")
    for idx, ln in enumerate(lines, start=1):
        qty = ctx.dec(ltext(ln, "Quantity"), f"InvoiceLine[{idx}]/Quantity")
        price = ctx.dec(ltext(ln, "UnitPriceWithoutTax"), f"InvoiceLine[{idx}]/UnitPriceWithoutTax")
        cost = ctx.dec(ltext(ln, "TotalCost"), f"InvoiceLine[{idx}]/TotalCost")
        if qty is not None and price is not None and cost is not None:
            ctx.money_eq("CALC-LINE-01", cost, q2(qty * price), f"InvoiceLine[{idx}]/TotalCost", f"{fmt(qty)} × {fmt(price)}")
    totals = lchild(invoice, "InvoiceTotals")
    before = ctx.dec(ltext(totals, "TotalGrossAmountBeforeTaxes"), "InvoiceTotals/TotalGrossAmountBeforeTaxes")
    outputs = ctx.dec(ltext(totals, "TotalTaxOutputs"), "InvoiceTotals/TotalTaxOutputs")
    withheld = ctx.dec(ltext(totals, "TotalTaxesWithheld"), "InvoiceTotals/TotalTaxesWithheld") or Decimal("0")
    total = ctx.dec(ltext(totals, "InvoiceTotal"), "InvoiceTotals/InvoiceTotal")
    if tax_ok and outputs is not None:
        ctx.money_eq("ES-SUM-01", outputs, tax_sum, "TotalTaxOutputs", "Σ TaxesOutputs amounts")
    if before is not None and outputs is not None and total is not None:
        ctx.money_eq("ES-SUM-01", total, before + outputs - withheld, "InvoiceTotal",
                     "TotalGrossAmountBeforeTaxes + TotalTaxOutputs − TotalTaxesWithheld")
    for acct in root.iter():
        if local(acct.tag) == "AccountToBeCredited":
            check_iban_bic(ctx, ltext(acct, "IBAN"), ltext(acct, "BIC"), "AccountToBeCredited/IBAN", "AccountToBeCredited/BIC")
    return {"id": number, "issue_date": issue, "currency": currency, "seller": party_name(seller),
            "buyer": party_name(buyer), "payable": fmt(total)}


def run_verifactu(ctx: Ctx, record: Element) -> dict[str, Any]:
    idf = lchild(record, "IDFactura")
    issuer, number, issued = ltext(idf, "IDEmisorFactura"), ltext(idf, "NumSerieFactura"), ltext(idf, "FechaExpedicionFactura")
    tipo = ltext(record, "TipoFactura")
    desglose = lchild(record, "Desglose")
    missing = [n for n, v in (("IDEmisorFactura", issuer), ("NumSerieFactura", number), ("FechaExpedicionFactura", issued),
                              ("TipoFactura", tipo), ("Desglose", desglose)) if v is None]
    ctx.check("ES-HDR-01", not missing, f"RegistroAlta is missing {', '.join(missing)}", location="RegistroAlta")
    _required(ctx, "BR-06", ltext(record, "NombreRazonEmisor"), "NombreRazonEmisor")
    dest = lpath(record, "Destinatarios/IDDestinatario")
    if tipo not in ("F2", "R5"):  # simplified invoices carry no recipient
        _required(ctx, "BR-07", ltext(dest, "NombreRazon"), "Destinatarios/IDDestinatario/NombreRazon")
    ctx.check("ES-NIF-01", es_nif_kind(issuer) is not None, f"Issuer NIF '{issuer or ''}' has a wrong control character",
              location="IDFactura/IDEmisorFactura", actual=issuer)
    buyer_nif = ltext(dest, "NIF")
    if buyer_nif:
        ctx.check("ES-NIF-02", es_nif_kind(buyer_nif) is not None, f"Recipient NIF '{buyer_nif}' has a wrong control character",
                  location="IDDestinatario/NIF", actual=buyer_nif)
    if issued:
        ctx.check("ES-DATE-01", parse_dmy_date(issued) is not None, f"FechaExpedicionFactura '{issued}' is not a valid DD-MM-YYYY date",
                  location="IDFactura/FechaExpedicionFactura", expected="DD-MM-YYYY", actual=issued)
    base_sum = cuota_sum = Decimal("0")
    sums_ok = True
    for idx, det in enumerate(lchildren(desglose, "DetalleDesglose"), start=1):
        rate = ctx.dec(ltext(det, "TipoImpositivo"), f"DetalleDesglose[{idx}]/TipoImpositivo")
        base = ctx.dec(ltext(det, "BaseImponibleOImporteNoSujeto"), f"DetalleDesglose[{idx}]/BaseImponibleOImporteNoSujeto")
        cuota = ctx.dec(ltext(det, "CuotaRepercutida"), f"DetalleDesglose[{idx}]/CuotaRepercutida")
        _check_es_tax(ctx, base, rate, cuota, f"DetalleDesglose[{idx}]/CuotaRepercutida")
        if base is None:
            sums_ok = False
        else:
            base_sum += base
        cuota_sum += cuota or Decimal("0")
    cuota_total = ctx.dec(ltext(record, "CuotaTotal"), "CuotaTotal")
    importe_total = ctx.dec(ltext(record, "ImporteTotal"), "ImporteTotal")
    if sums_ok and cuota_total is not None:
        ctx.money_eq("ES-SUM-01", cuota_total, cuota_sum, "CuotaTotal", "Σ CuotaRepercutida")
    if sums_ok and importe_total is not None:
        ctx.money_eq("ES-SUM-01", importe_total, base_sum + cuota_sum, "ImporteTotal", "Σ bases + Σ cuotas")
    huella = ltext(record, "Huella")
    ctx.check("VF-HASH-01", bool(huella and re.fullmatch(r"[0-9A-Fa-f]{64}", huella)),
              "Huella is missing or not a 64-character SHA-256 hex digest", location="Huella", actual=huella)
    return {"id": number, "issue_date": issued, "currency": "EUR", "seller": ltext(record, "NombreRazonEmisor"),
            "buyer": ltext(dest, "NombreRazon"), "payable": fmt(importe_total)}


# --------------------------------------------------------------------------- orchestration


def _base_result(started: float) -> dict[str, Any]:
    return {
        "valid": False, "score": 0, "status": "FAIL", "detected_profile": None, "profile_key": None,
        "format_family": None, "summary": "", "checks_passed": 0, "passed_rules": [], "errors": [], "warnings": [], "info": [],
        "document": None, "elapsed_ms": 0.0,
    }


def _finish(result: dict[str, Any], started: float) -> dict[str, Any]:
    result["elapsed_ms"] = round((time.perf_counter() - started) * 1000, 2)
    return result


def rejected_result(exc: DocumentRejected, started: float | None = None) -> dict[str, Any]:
    started = started if started is not None else time.perf_counter()
    rule = RULES_BY_ID[exc.rule_id]
    result = _base_result(started)
    result["errors"] = [{
        "rule_id": exc.rule_id, "severity": "error", "title": rule.title, "message": exc.message,
        "bt": rule.bt, "location": None, "expected": None, "actual": None, "url": f"/rules/{exc.rule_id}",
    }]
    result["summary"] = f"FAIL — document rejected before validation ({exc.rule_id})"
    return _finish(result, started)


def score_for(errors: int, warnings: int) -> int:
    score = max(0, 100 - 20 * errors - 5 * warnings)
    return min(score, 64) if errors else score


def _cii_profile(inv: dict[str, Any]) -> tuple[str, str]:
    guideline = inv["customization"] or ""
    country = (inv["seller"].get("country") or "").upper()
    if XRECHNUNG_URN_RE.search(guideline):
        return "xrechnung", "XRechnung 3.0 (CII)"
    tier = FACTURX_PROFILES.get(guideline)
    if "factur-x" in guideline or "zugferd" in guideline or (tier and country in ("FR", "DE")):
        if country == "DE" or "zugferd" in guideline:
            return "zugferd", f"ZUGFeRD 2.x · {tier or 'unknown profile'}"
        return "facturx", f"Factur-X 1.0 · {tier or 'unknown profile'}"
    return "en16931-cii", "EN 16931 (UN/CEFACT CII)"


def _ubl_profile(inv: dict[str, Any]) -> tuple[str, str]:
    custom = inv["customization"] or ""
    if XRECHNUNG_URN_RE.search(custom):
        return "xrechnung", "XRechnung 3.0 (UBL 2.1)"
    if "peppol" in custom or "peppol" in (inv["profile_id"] or ""):
        return "en16931-ubl", "Peppol BIS Billing 3.0 (UBL 2.1)"
    kind = "Credit Note" if inv.get("type_code") == "381" else "Invoice"
    return "en16931-ubl", f"EN 16931 (UBL 2.1 {kind})"


def validate_document(data: bytes | str, profile: str = "auto") -> tuple[int, dict[str, Any]]:
    """Validate an XML payload. Returns (http_status, result). Never raises for bad input."""
    started = time.perf_counter()
    profile = (profile or "auto").strip().lower()
    try:
        root = parse_xml(data)
    except DocumentRejected as exc:
        return exc.status_code, rejected_result(exc, started)
    try:
        return 200, _validate_tree(root, profile, started)
    except DocumentRejected as exc:
        return exc.status_code, rejected_result(exc, started)
    except Exception:  # pragma: no cover - defensive: malformed-but-parseable input must never 500
        log.exception("validator crashed on a parseable document")
        return 422, rejected_result(DocumentRejected(422, "XML-WF-01", "The document structure could not be processed."), started)


def _validate_tree(root: Element, profile: str, started: float) -> dict[str, Any]:
    family = detect_family(root)
    if family is None:
        raise DocumentRejected(422, "XML-FMT-01", f"Unrecognised root element <{local(root.tag)}>; expected UBL, CII, KSeF FA(2), Facturae or Veri*factu.")
    ctx = Ctx()
    result = _base_result(started)
    result["format_family"] = FAMILY_LABEL[family]
    if profile != "auto" and profile in PROFILE_FAMILY and family not in PROFILE_FAMILY[profile].split("|"):
        ctx.add("PROFILE-01", f"Profile '{profile}' expects {PROFILE_FAMILY[profile].upper()} but the document is {FAMILY_LABEL[family]}",
                expected=profile, actual=family)
        profile = "auto"
    elif profile not in SUPPORTED_PROFILES:
        ctx.info.append(f"Unknown profile '{profile}' ignored; auto-detection used.")
        profile = "auto"

    if family in ("ubl", "cii"):
        inv = extract_ubl(root) if family == "ubl" else extract_cii(root)
        key, label = _ubl_profile(inv) if family == "ubl" else _cii_profile(inv)
        if profile != "auto":
            key, label = profile, SUPPORTED_PROFILES[profile] + " (forced)"
        tier = FACTURX_PROFILES.get(inv["customization"] or "")
        lines_required = not (key in ("facturx", "zugferd") and tier in ("MINIMUM", "BASIC WL"))
        if not lines_required:
            ctx.info.append(f"{tier} profile carries no invoice lines; line rules skipped.")
        run_en16931(ctx, inv, lines_required=lines_required)
        if key == "xrechnung":
            run_xrechnung(ctx, inv)
        elif key in ("facturx", "zugferd"):
            run_facturx(ctx, inv)
        result["document"] = {
            "id": inv["id"], "issue_date": inv["issue_date"], "currency": inv["currency"],
            "seller": inv["seller"].get("name"), "buyer": inv["buyer"].get("name"), "payable": inv["totals"]["payable"],
        }
    elif family == "ksef":
        key, label = "ksef", "KSeF FA(2) · Poland"
        result["document"] = run_ksef(ctx, root)
    elif family == "facturae":
        key, label = "facturae", "Facturae 3.2.x · Spain"
        result["document"] = run_facturae(ctx, root)
    else:
        key, label = "verifactu", "Veri*factu RegistroAlta · Spain"
        result["document"] = run_verifactu(ctx, find_verifactu_record(root))

    errors = [i for i in ctx.issues if i["severity"] == "error"]
    warnings = [i for i in ctx.issues if i["severity"] == "warning"]
    status = "FAIL" if errors else ("WARN" if warnings else "PASS")
    score = score_for(len(errors), len(warnings))
    ctx.info.insert(0, f"Detected {label}; {len(ctx.rules_seen)} rules evaluated.")
    result.update(
        valid=not errors,
        score=score,
        status=status,
        detected_profile=label,
        profile_key=key,
        summary=f"{status} · {score}/100 — {len(errors)} error{'s' if len(errors) != 1 else ''}, "
                f"{len(warnings)} warning{'s' if len(warnings) != 1 else ''}, {ctx.checks_passed} checks passed",
        checks_passed=ctx.checks_passed,
        passed_rules=sorted(ctx.rules_passed - {i["rule_id"] for i in ctx.issues}),
        errors=errors,
        warnings=warnings,
        info=ctx.info,
    )
    return _finish(result, started)


def iter_profiles() -> Iterable[dict[str, str]]:
    return ({"key": k, "label": v} for k, v in SUPPORTED_PROFILES.items())
