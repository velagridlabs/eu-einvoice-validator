"""XXE-safe, deterministic e-invoice validation engine.

* Parsing: defusedxml with DTDs, entity declarations and external references forbidden.
* Money: decimal.Decimal only, ROUND_HALF_UP to 2 places. Document totals (BR-CO-10/13/14/15/16) must match
  exactly, as in the CEN EN 16931 Schematron; VAT category amounts (BR-S-09) use the official "< 1.00" rounding
  tolerance; line and national arithmetic keep a ±0.01 rounding tolerance.
* Syntaxes: UBL 2.1, UN/CEFACT CII, KSeF FA(2)/FA(3), Facturae 3.2.x, AEAT Veri*factu.

Layered verdict:

1. **Official layer** (`app.official`): the bundled official XSD and compiled Schematron artefacts (CEN EN 16931
   1.3.16, XRechnung 3.0.2, UBL 2.1, CII D16B, KSeF FA(2)/FA(3), Facturae 3.2.x, AEAT Veri*factu) run offline.
   For UBL / CII the Schematron result is authoritative: hand-written checks that duplicate an evaluated official
   rule are dropped, and hand-written errors that are not official rules become advisory warnings (except
   calendar-date and decimal-lexical defects, which the CII Schematron cannot see).
2. **VelaGrid layer** (this module): exact Decimal arithmetic for KSeF / Facturae / Veri*factu (their XSDs cannot
   check sums), the Veri*factu Huella chain hash, identifier checksums (advisory), PDF/A-3 packaging checks.
"""

from __future__ import annotations

import hashlib
import logging
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Iterable
from xml.etree.ElementTree import Element, ParseError

import defusedxml.ElementTree as SafeET
from defusedxml import DefusedXmlException

from app import official
from app.engine_worker import EngineBudgetExceeded
from app.limits import (
    ENGINE_HEAP_MB,
    ENGINE_TIMEOUT_S,
    MAX_INVOICE_LINES,
    MAX_XML_BYTES,
    MAX_XML_TAGS,
    VALIDATION_CONCURRENCY,
    human_bytes,
)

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

# Size guards (bytes, markup tags, invoice lines) live in app.limits; see there for the 512 MiB measurements.
# Invoice-line start tags of every supported syntax, with or without a namespace prefix.
LINE_START_RE = re.compile(
    rb"<(?:[A-Za-z_][\w.-]*:)?(?:InvoiceLine|CreditNoteLine|IncludedSupplyChainTradeLineItem|FaWiersz)[\s/>]")
TOLERANCE = Decimal("0.01")
EXACT = Decimal("0")
CENT = Decimal("0.01")
ONE = Decimal("1.00")

NS_UBL_INVOICE = "urn:oasis:names:specification:ubl:schema:xsd:Invoice-2"
NS_UBL_CREDIT = "urn:oasis:names:specification:ubl:schema:xsd:CreditNote-2"
NS_CII = "urn:un:unece:uncefact:data:standard:CrossIndustryInvoice:100"
NS_KSEF_FA2 = "http://crd.gov.pl/wzor/2023/06/29/12648/"
NS_KSEF_FA3 = "http://crd.gov.pl/wzor/2025/06/25/13775/"
KSEF_NAMESPACES = {NS_KSEF_FA2: "2", NS_KSEF_FA3: "3"}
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
    "ksef": "KSeF FA(2) / FA(3) · Poland",
    "facturae": "Facturae 3.2.x · Spain",
    "verifactu": "Veri*factu RegistroAlta · Spain",
}
PROFILE_FAMILY = {
    "en16931-ubl": "ubl", "en16931-cii": "cii", "xrechnung": "ubl|cii", "zugferd": "cii",
    "facturx": "cii", "ksef": "ksef", "facturae": "facturae", "verifactu": "verifactu",
}
FAMILY_LABEL = {
    "ubl": "UBL 2.1", "cii": "UN/CEFACT CII D16B", "ksef": "KSeF FA(2)/FA(3)",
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
    # Factur-X 1.0 / ZUGFeRD 2.1+
    "urn:factur-x.eu:1p0:minimum": "MINIMUM",
    "urn:factur-x.eu:1p0:basicwl": "BASIC WL",
    "urn:cen.eu:en16931:2017#compliant#urn:factur-x.eu:1p0:basic": "BASIC",
    "urn:cen.eu:en16931:2017": "EN 16931",
    "urn:cen.eu:en16931:2017#conformant#urn:factur-x.eu:1p0:extended": "EXTENDED",
    # ZUGFeRD 2.0 (2p0) profile URNs
    "urn:zugferd.de:2p0:minimum": "MINIMUM",
    "urn:zugferd.de:2p0:basicwl": "BASIC WL",
    "urn:cen.eu:en16931:2017#compliant#urn:zugferd.de:2p0:basic": "BASIC",
    "urn:cen.eu:en16931:2017#conformant#urn:zugferd.de:2p0:extended": "EXTENDED",
    # French CTC extension (XP Z12-012), built on EXTENDED
    "urn:cen.eu:en16931:2017#conformant#urn.cpro.gouv.fr:1p0:extended-ctc-fr": "EXTENDED",
    # ZUGFeRD 2.1+ XRECHNUNG profile (XRechnung 2.x and 3.x CIUS URNs)
    "urn:cen.eu:en16931:2017#compliant#urn:xeinkauf.de:kosit:xrechnung_3.0": "XRECHNUNG",
}
FACTURX_XRECHNUNG_RE = re.compile(r"^urn:cen\.eu:en16931:2017#compliant#urn:(?:xeinkauf\.de|xoev-de):kosit:(?:standard:)?xrechnung_[23](?:\.\d+)?$")
NO_LINE_TIERS = ("MINIMUM", "BASIC WL")
# Payment means codes (UNTDID 4461) whose payee account BT-84 must be an IBAN: SEPA credit transfer.
SEPA_CREDIT_TRANSFER = frozenset({"58"})
IBAN_SHAPE_RE = re.compile(r"^[A-Z]{2}\d{2}[A-Z0-9]{10,30}$")
XRECHNUNG_URN_RE = re.compile(r"urn:xeinkauf\.de:kosit:xrechnung_3\.\d")
XRECHNUNG_EXTENSION_RE = re.compile(r"#conformant#urn:xeinkauf\.de:kosit:extension:xrechnung_3\.\d")
# xs:decimal lexical space: "64.", ".5", "+1.00" are all valid.
DECIMAL_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)$")
KSEF_NO_LINE_TYPES = frozenset({"KOR", "ZAL", "KOR_ZAL", "KOR_ROZ"})
KSEF_CORRECTION_TYPES = frozenset({"KOR", "KOR_ZAL", "KOR_ROZ"})
KSEF_SIMPLIFIED_TYPES = frozenset({"UPR"})
KSEF_RATES = {"1": (Decimal("23"), Decimal("22")), "2": (Decimal("8"), Decimal("7")), "3": (Decimal("5"),)}


# AEAT "Validaciones y errores Veri*Factu" 1.2.2, sections 16 and 17: AEAT lets CuotaTotal and ImporteTotal differ from
# the breakdown by up to 10.00 EUR, and does not compare them at all under these special regimes (REBU margin scheme 03, travel
# agencies 05, entity groups 06, IPSI/IGIC 08, agencies acting for others 09).
VF_SUM_TOLERANCE = Decimal("10.00")
VF_UNSUMMED_REGIMES = frozenset({"03", "05", "06", "08", "09"})
VF_OSS_REGIME = "17"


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


# xs:date, the type of UBL, KSeF and Facturae dates: YYYY-MM-DD plus an optional timezone (Z or ±hh:mm up to 14:00).
XS_DATE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})(?:Z|[+-](?:0\d|1[0-3]):[0-5]\d|[+-]14:00)?", re.ASCII)


def parse_iso_date(raw: str | None) -> date | None:
    m = XS_DATE_RE.fullmatch(raw or "")
    if m is None:
        return None
    try:
        return date.fromisoformat(m.group(1))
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
        severity: str | None = None,
    ) -> None:
        """Record an issue. `severity` overrides the rule's own level where an official tolerance applies."""
        rule = RULES_BY_ID[rule_id]
        self.rules_seen.add(rule_id)
        self.issues.append(
            {
                "rule_id": rule_id,
                "severity": severity or rule.severity,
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
        *,
        tolerance: Decimal = TOLERANCE,
        strict: bool = False,
    ) -> None:
        """Compare two amounts. `strict` means |diff| < tolerance (EN 16931 BR-S-09 style), else |diff| <= tolerance."""
        if stated is None or computed is None:
            return
        diff = abs(stated - computed)
        self.check(
            rule_id,
            diff < tolerance if strict else diff <= tolerance,
            f"{label} is {fmt(stated)} but {formula} = {fmt(computed)} (off by {fmt(diff)})",
            location=label,
            expected=fmt(computed),
            actual=fmt(stated),
        )


def _required(ctx: Ctx, rule_id: str, value: str | None, label: str) -> bool:
    return ctx.check(rule_id, bool(value), f"{label} is missing", location=label)


# --------------------------------------------------------------------------- parsing


def payload_bytes(data: bytes | str) -> bytes:
    """The exact bytes both parsers see: UTF-8 for text payloads, BOM and leading whitespace stripped."""
    raw = data.encode("utf-8") if isinstance(data, str) else data
    return raw.lstrip(b"\xef\xbb\xbf").lstrip()


def check_size(raw: bytes) -> None:
    """Pre-parse memory guards: byte size, markup tags and invoice lines, counted on the raw bytes (no tree built)."""
    if len(raw) > MAX_XML_BYTES:
        raise DocumentRejected(413, "XML-SIZE-01", f"XML is {len(raw):,} bytes; the limit is {MAX_XML_BYTES:,} bytes "
                                                   f"({human_bytes(MAX_XML_BYTES)}).")
    tags = raw.count(b"<")
    if tags > MAX_XML_TAGS:
        raise DocumentRejected(413, "XML-SIZE-01", f"XML has {tags:,} markup tags; the limit is {MAX_XML_TAGS:,} "
                                                   "(validation-memory guard).")
    lines = 0
    for lines, _match in enumerate(LINE_START_RE.finditer(raw), 1):
        if lines > MAX_INVOICE_LINES:
            break
    if lines > MAX_INVOICE_LINES:
        raise DocumentRejected(413, "XML-SIZE-02", f"The invoice has more than {MAX_INVOICE_LINES:,} lines; the limit "
                                                   f"is {MAX_INVOICE_LINES:,} lines per document (validation-memory guard).")


def parse_xml(data: bytes | str) -> Element:
    raw = data.encode("utf-8") if isinstance(data, str) else data
    check_size(raw)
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
    if ns in KSEF_NAMESPACES and name == "Faktura":
        return "ksef"
    if name == "Facturae" and "facturae" in ns.lower():
        return "facturae"
    if find_verifactu_record(root) is not None:
        return "verifactu"
    return None


def find_verifactu_record(root: Element) -> Element | None:
    name = local(root.tag)
    if name == "Envelope":  # SOAP submission: <soapenv:Envelope><soapenv:Body><sum:RegFactuSistemaFacturacion>
        body = lchild(root, "Body")
        payload = next(iter(body), None) if body is not None else None
        return find_verifactu_record(payload) if payload is not None and local(payload.tag) != "Envelope" else None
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
            "iban_element": False,  # UBL BT-84 is a generic account identifier (IBAN or proprietary)
            "bic": ntext(pm, "cac:PayeeFinancialAccount/cac:FinancialInstitutionBranch/cbc:ID"),
        }
        for pm in root.findall("cac:PaymentMeans", NS)
    ]
    lmt = root.find("cac:LegalMonetaryTotal", NS)
    # XRechnung Extension third-party payments (BG-DEX-09, BT-DEX-002) are added to the amount due (BR-DEX-09).
    third_party = [ntext(pp, "cbc:PaidAmount") for pp in root.findall("cac:PrepaidPayment", NS)]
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
        "third_party": third_party,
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
                    "status": ntext(item, "ram:AssociatedDocumentLineDocument/ram:LineStatusReasonCode"),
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
                    "iban_element": True,  # CII <IBANID> carries an IBAN by definition (others use ProprietaryID)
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


def check_iban_bic(ctx: Ctx, iban: str | None, bic: str | None, iban_path: str, bic_path: str,
                   *, iban_required: str | None = None, iban_element: bool = False) -> None:
    """IBAN/BIC checks. Checksum failures are warnings (IBAN-MOD97, BIC-FMT-01): official validators do not run
    them and test suites use placeholders. A value that is not an IBAN at all is IBAN-FMT-01 (also a warning, as
    XRechnung's BR-DE-19) when `iban_required` names the reason the account must be an IBAN (SEPA credit transfer),
    and IBAN-MOD97 when the element is merely named IBAN (`iban_element`: CII IBANID, Facturae IBAN)."""
    if iban:
        compact = re.sub(r"\s", "", iban).upper()
        if IBAN_SHAPE_RE.fullmatch(compact):
            ok, reason = iban_is_valid(compact)
            ctx.check("IBAN-MOD97", ok, f"IBAN {compact} is invalid: {reason}", location=iban_path, actual=compact)
        elif iban_required:
            ctx.check("IBAN-FMT-01", False, f"{iban_required}, but '{iban.strip()[:60]}' is not an IBAN "
                      "(two-letter country code, two check digits, 10–30 letters/digits)", location=iban_path,
                      expected="IBAN, e.g. DE75512108001245126199", actual=iban.strip()[:60])
        elif iban_element:
            ctx.check("IBAN-MOD97", False, f"{iban_path} holds '{iban.strip()[:60]}', which is not an IBAN; "
                      "use a proprietary account element for non-IBAN accounts", location=iban_path, actual=iban.strip()[:60])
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


def run_en16931(ctx: Ctx, inv: dict[str, Any], *, lines_required: bool = True, tier: str | None = None) -> None:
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

    # BR-49 applies only when payment instructions (BG-16) are present: an invoice without them is valid.
    payments = inv["payments"]
    if payments:
        ctx.check("BR-49", all(p.get("code") for p in payments),
                  "A payment instruction (BG-16) has no payment means type code (BT-81)", location="PaymentMeans")
    for p in payments:
        code = (p.get("code") or "").strip()
        required = f"Payment means {code} (SEPA credit transfer) requires an IBAN in BT-84" if code in SEPA_CREDIT_TRANSFER else None
        check_iban_bic(ctx, p.get("iban"), p.get("bic"), paths["iban"], paths["bic"], iban_required=required,
                       iban_element=bool(p.get("iban_element")))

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
        if tier == "EXTENDED" and ln.get("status") in ("GROUP", "INFORMATION"):
            continue  # Factur-X sub-lines: the amount is already in the DETAIL lines, or only informative
        line_sum += net
        if qty is not None and price is not None and base_qty != 0:
            computed = q2(qty * price / base_qty + sum((c for c in charges if c is not None), Decimal("0"))
                          - sum((a for a in allowances if a is not None), Decimal("0")))
            # Advisory (warning): EN 16931 has no core rule for BT-131 = BT-129 × BT-146 and suppliers may round prices.
            ctx.money_eq("CALC-LINE-01", net, computed, f"{label} net amount", f"{fmt(qty)} × {fmt(price)}" + (f" ÷ {fmt(base_qty)}" if base_qty != 1 else ""))

    t = {k: ctx.dec(v, f"{k} ({paths.get(k, k)})") for k, v in inv["totals"].items()}
    zero = Decimal("0")
    # Document totals: exact equality after rounding to 2 decimals, as in the CEN EN 16931 Schematron.
    if lines and line_sum_ok:
        ctx.money_eq("BR-CO-10", t["line"], q2(line_sum), f"Sum of line net amounts BT-106 ({paths['line']})", "Σ line net amounts",
                     tolerance=EXACT)
    if t["line"] is not None and t["tax_excl"] is not None:
        computed = t["line"] - (t["allow"] or zero) + (t["charge"] or zero)
        ctx.money_eq("BR-CO-13", t["tax_excl"], q2(computed), f"Total without VAT BT-109 ({paths['tax_excl']})", "BT-106 − BT-107 + BT-108",
                     tolerance=EXACT)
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
            # EN 16931 BR-S-09 (and BR-AA-09 & co.): |BT-117| must be within < 1.00 of round(|BT-116| × BT-119 %).
            # A zero rate (Z, E, AE, K, G, O) requires an exact 0 tax amount (BR-Z-09, BR-E-09, …).
            computed = q2(abs(base) * rate / Decimal("100"))
            if rate == 0:
                ctx.money_eq("BR-S-09", abs(amount), computed, f"VAT category {cat} {fmt(rate)}% amount",
                             f"{fmt(base)} × {fmt(rate)}%", tolerance=EXACT)
            else:
                ctx.money_eq("BR-S-09", abs(amount), computed, f"VAT category {cat} {fmt(rate)}% amount",
                             f"{fmt(base)} × {fmt(rate)}% (official tolerance: under 1.00)", tolerance=ONE, strict=True)
    if sub_ok and t["tax"] is not None:
        ctx.money_eq("BR-CO-14", t["tax"], q2(sub_sum), f"Total VAT BT-110 ({paths['tax']})", "Σ VAT category amounts",
                     tolerance=EXACT)
    if t["tax_excl"] is not None and t["tax_incl"] is not None:
        ctx.money_eq("BR-CO-15", t["tax_incl"], q2(t["tax_excl"] + (t["tax"] or zero)),
                     f"Total with VAT BT-112 ({paths['tax_incl']})", f"{fmt(t['tax_excl'])} + {fmt(t['tax'] or zero)}",
                     tolerance=EXACT)
    if tier == "MINIMUM":  # MINIMUM carries no paid amount (BT-113) or rounding (BT-114), so BR-CO-16 cannot apply
        ctx.info.append("MINIMUM profile has no paid / rounding amounts (BT-113, BT-114); BR-CO-16 skipped.")
    elif t["tax_incl"] is not None and t["payable"] is not None:
        formula = "BT-112 − BT-113 + BT-114"
        extra = zero
        if XRECHNUNG_EXTENSION_RE.search(inv["customization"] or "") and inv.get("third_party"):
            amounts = [ctx.dec(a, "PrepaidPayment/PaidAmount (BT-DEX-002)") for a in inv["third_party"]]
            extra = sum((a for a in amounts if a is not None), zero)
            formula += " + Σ third-party payments BT-DEX-002 (XRechnung Extension BR-DEX-09)"
        ctx.money_eq("BR-CO-16", t["payable"], q2(t["tax_incl"] - (t["prepaid"] or zero) + (t["rounding"] or zero) + extra),
                     f"Amount due BT-115 ({paths['payable']})", formula, tolerance=EXACT)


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


def facturx_tier(guideline: str | None) -> str | None:
    """Factur-X / ZUGFeRD 2.x profile name for a BT-24 guideline URN (ZUGFeRD 2.0 `2p0` URNs included)."""
    guideline = (guideline or "").strip()
    tier = FACTURX_PROFILES.get(guideline)
    if tier is None and FACTURX_XRECHNUNG_RE.fullmatch(guideline):
        tier = "XRECHNUNG"
    return tier


def is_french_facturx(key: str, inv: dict[str, Any]) -> bool:
    """French Factur-X context (PDP / Chorus Pro routing): never German ZUGFeRD or generic EN 16931 / Peppol."""
    if key != "facturx":
        return False
    return "FR" in ((inv["seller"].get("country") or "").upper(), (inv["buyer"].get("country") or "").upper())


def run_facturx(ctx: Ctx, inv: dict[str, Any], key: str) -> str | None:
    tier = facturx_tier(inv["customization"])
    ctx.check("FX-PROFILE-01", tier is not None, f"Guideline ID '{inv['customization'] or ''}' is not a Factur-X / ZUGFeRD profile URN",
              location="GuidelineSpecifiedDocumentContextParameter/ID", actual=inv["customization"])
    seller = inv["seller"]
    if seller.get("legal_id") and (seller.get("legal_scheme") in ("0002", "0009") or (seller.get("country") == "FR")):
        ok, kind = siren_siret_is_valid(seller["legal_id"])
        ctx.check("FX-SIRET-01", ok, f"Seller {kind if kind != 'format' else 'SIREN/SIRET'} '{seller['legal_id']}' fails "
                  + ("the Luhn check" if kind != "format" else "the 9/14-digit format"),
                  location="SellerTradeParty/SpecifiedLegalOrganization/ID", actual=seller["legal_id"])
    if is_french_facturx(key, inv) and tier not in NO_LINE_TIERS:
        ctx.check("FX-BT10-01", bool(inv["buyer_reference"]),
                  "Buyer reference BT-10 is missing — French public buyers on Chorus Pro / a PDP may not be able to route the invoice",
                  location="ApplicableHeaderTradeAgreement/BuyerReference")
    return tier


# --------------------------------------------------------------------------- KSeF FA(2) / FA(3)


def ksef_variant(root: Element) -> str:
    tag = root.tag if isinstance(root.tag, str) else ""
    ns = tag[1:].split("}", 1)[0] if tag.startswith("{") else ""
    return KSEF_NAMESPACES.get(ns, "2")


def run_ksef(ctx: Ctx, root: Element) -> dict[str, Any]:
    variant = ksef_variant(root)
    hdr = lchild(root, "Naglowek")
    form = lchild(hdr, "KodFormularza")
    ctx.check("KSEF-HDR-01",
              form is not None and (form.text or "").strip() == "FA" and form.get("kodSystemowy") == f"FA ({variant})"
              and ltext(hdr, "WariantFormularza") == variant,
              f"Naglowek must declare KodFormularza FA with kodSystemowy=\"FA ({variant})\" and WariantFormularza {variant} "
              f"(the FA({variant}) namespace)",
              location="Naglowek/KodFormularza")
    p1 = lpath(root, "Podmiot1/DaneIdentyfikacyjne")
    p2 = lpath(root, "Podmiot2/DaneIdentyfikacyjne")
    seller_nip, buyer_nip = ltext(p1, "NIP"), ltext(p2, "NIP")
    fa = lchild(root, "Fa")
    kind = (ltext(fa, "RodzajFaktury") or "").upper()
    _required(ctx, "BR-06", ltext(p1, "Nazwa"), "Podmiot1/DaneIdentyfikacyjne/Nazwa")
    if kind not in KSEF_SIMPLIFIED_TYPES:  # art. 106e ust. 5 pkt 3: simplified invoices (UPR) need no buyer name
        _required(ctx, "BR-07", ltext(p2, "Nazwa"), "Podmiot2/DaneIdentyfikacyjne/Nazwa")
    # An error, unlike IBAN / VAT ID checksums: the KSeF production system itself verifies the NIP checksum
    # (CIRFMF/ksef-docs, faktury/weryfikacja-faktury.md, "Walidacja numeru NIP"; its test environment does not).
    ctx.check("KSEF-NIP-01", nip_is_valid(seller_nip), f"Seller NIP '{seller_nip or ''}' fails the mod-11 checksum, which KSeF production verifies",
              location="Podmiot1/DaneIdentyfikacyjne/NIP", actual=seller_nip)
    if buyer_nip:
        ctx.check("KSEF-NIP-02", nip_is_valid(buyer_nip), f"Buyer NIP '{buyer_nip}' fails the mod-11 checksum, which KSeF production verifies",
                  location="Podmiot2/DaneIdentyfikacyjne/NIP", actual=buyer_nip)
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
    if kind in KSEF_NO_LINE_TYPES:  # corrections and advance-payment invoices may legitimately carry no FaWiersz
        if not lines:
            ctx.info.append(f"RodzajFaktury {kind} carries no FaWiersz lines; line rules skipped.")
    else:
        ctx.check("BR-16", bool(lines), "Fa has no FaWiersz lines", location="Fa/FaWiersz")
    for ln in lines:
        nr = ltext(ln, "NrWierszaFa") or "?"
        qty = ctx.dec(ltext(ln, "P_8B"), f"FaWiersz {nr} P_8B")
        price = ctx.dec(ltext(ln, "P_9A"), f"FaWiersz {nr} P_9A")
        discount = ctx.dec(ltext(ln, "P_10"), f"FaWiersz {nr} P_10")
        value = ctx.dec(ltext(ln, "P_11"), f"FaWiersz {nr} P_11")
        if qty is not None and price is not None and value is not None:
            # P_10 ("kwoty opustów lub obniżek cen") is read as a line amount; the Ministry's own FA(2) example 4 uses
            # it per unit (20 × (1000 − 100) = 18000), so both readings are accepted.
            candidates = [(q2(qty * price), f"{fmt(qty)} × {fmt(price)}")]
            if discount:
                candidates = [(q2(qty * price - discount), f"{fmt(qty)} × {fmt(price)} − P_10 {fmt(discount)}"),
                              (q2(qty * (price - discount)), f"{fmt(qty)} × ({fmt(price)} − P_10 {fmt(discount)})")]
            computed, formula = min(candidates, key=lambda c: abs(c[0] - value))
            ctx.money_eq("KSEF-LINE-01", value, computed, f"FaWiersz {nr} P_11", formula)

    p_15 = ctx.dec(p_15_raw, "Fa/P_15")
    if p_15 is not None and (nets or vats) and None not in nets.values() and None not in vats.values():
        computed = sum(nets.values(), Decimal("0")) + sum(vats.values(), Decimal("0"))
        parts = " + ".join([f"P_13_{k}" for k in nets] + [f"P_14_{k}" for k in vats])
        ctx.money_eq("KSEF-SUM-01", p_15, computed, "Fa/P_15", parts)
    elif p_15 is not None and not (nets or vats) and kind in KSEF_CORRECTION_TYPES:
        # P_15 of a correction is the change in the amount due. Every sale has a P_13 bucket (exempt, 0 %, reverse charge
        # and margin ones too), so a change without any bucket has no basis. Only a KOR may lack them legitimately: it
        # can correct a simplified invoice (UPR), which has none.
        if p_15 == 0:
            ctx.check("KSEF-SUM-01", True)
        else:
            ctx.add("KSEF-SUM-01", f"P_15 of this {kind} correction is {fmt(p_15)}, but it has no P_13_x / P_14_x amounts "
                    "that explain the change", location="Fa/P_15", expected="0.00, or the corrected P_13_x / P_14_x amounts",
                    actual=fmt(p_15), severity="warning" if kind == "KOR" else None)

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


def spanish_resident(party: Element | None, tax_id: str | None) -> bool:
    """Facturae ResidenceTypeCode: R = resident in Spain, U = EU resident, E = non-EU. A foreign VAT prefix
    (e.g. FR…, PT…) on a party with no residence code also marks it as non-Spanish."""
    code = ltext(party, "TaxIdentification/ResidenceTypeCode")
    if code is not None:
        return code.upper() == "R"
    compact = re.sub(r"[\s.\-]", "", tax_id or "").upper()
    return not (len(compact) > 2 and compact[:2].isalpha() and compact[:2] != "ES" and compact[:2] in VAT_PREFIXES)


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
    # Spanish NIF rules only for Spanish residents (ResidenceTypeCode R); E/U parties carry foreign tax IDs.
    if spanish_resident(seller, seller_nif):
        ctx.check("ES-NIF-01", es_nif_kind(seller_nif) is not None, f"Seller NIF '{seller_nif or ''}' has a wrong control character",
                  location="SellerParty/TaxIdentification/TaxIdentificationNumber", actual=seller_nif)
    if buyer_nif and spanish_resident(buyer, buyer_nif):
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
    surcharge_sum = Decimal("0")
    for idx, tax in enumerate(lchildren(lchild(invoice, "TaxesOutputs"), "Tax"), start=1):
        rate = ctx.dec(ltext(tax, "TaxRate"), f"TaxesOutputs/Tax[{idx}]/TaxRate")
        base = ctx.dec(ltext(tax, "TaxableBase/TotalAmount"), f"Tax[{idx}]/TaxableBase")
        amount = ctx.dec(ltext(tax, "TaxAmount/TotalAmount"), f"Tax[{idx}]/TaxAmount")
        # Recargo de equivalencia: part of TotalTaxOutputs (Facturae 3.2.x InvoiceTotals definition).
        surcharge = ctx.dec(ltext(tax, "EquivalenceSurchargeAmount/TotalAmount"), f"Tax[{idx}]/EquivalenceSurchargeAmount")
        _check_es_tax(ctx, base, rate, amount, f"Tax[{idx}] TaxAmount")
        if amount is None:
            tax_ok = False
        else:
            tax_sum += amount
        surcharge_sum += surcharge or Decimal("0")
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
        ctx.money_eq("ES-SUM-01", outputs, tax_sum + surcharge_sum, "TotalTaxOutputs",
                     "Σ TaxesOutputs amounts" + (f" + Σ equivalence surcharge {fmt(surcharge_sum)}" if surcharge_sum else ""))
    if before is not None and outputs is not None and total is not None:
        computed = before + outputs - withheld
        outstanding = ctx.dec(ltext(totals, "TotalOutstandingAmount"), "InvoiceTotals/TotalOutstandingAmount")
        on_account = ctx.dec(ltext(totals, "TotalPaymentsOnAccount"), "InvoiceTotals/TotalPaymentsOnAccount") or Decimal("0")
        subsidies = sum((ctx.dec(ltext(s, "SubsidyAmount"), "Subsidy/SubsidyAmount") or Decimal("0")
                         for s in lchildren(lchild(totals, "Subsidies"), "Subsidy")), Decimal("0"))
        formula = "TotalGrossAmountBeforeTaxes + TotalTaxOutputs − TotalTaxesWithheld"
        # TotalPaymentsOnAccount may or may not already contain the subsidies.
        due = (computed - on_account, computed - on_account - subsidies)
        if (withheld and abs(total - before - outputs) <= TOLERANCE and outstanding is not None
                and min(abs(outstanding - d) for d in due) <= TOLERANCE):
            # Some generators leave the withholding (IRPF) out of InvoiceTotal and deduct it only from the amount due.
            # The amount to pay is right; only the split differs from the schema's definition of InvoiceTotal.
            ctx.add("ES-SUM-01", f"InvoiceTotal is {fmt(total)} but {formula} = {fmt(computed)}. The withholding of "
                    f"{fmt(withheld)} is deducted only in TotalOutstandingAmount ({fmt(outstanding)}), so the amount due is right",
                    location="InvoiceTotal", expected=fmt(computed), actual=fmt(total), severity="warning")
        else:
            ctx.money_eq("ES-SUM-01", total, computed, "InvoiceTotal", formula)
    for acct in root.iter():
        if local(acct.tag) == "AccountToBeCredited":
            check_iban_bic(ctx, ltext(acct, "IBAN"), ltext(acct, "BIC"), "AccountToBeCredited/IBAN", "AccountToBeCredited/BIC",
                           iban_element=True)
    return {"id": number, "issue_date": issue, "currency": currency, "seller": party_name(seller),
            "buyer": party_name(buyer), "payable": fmt(total)}


def verifactu_alta_hash_input(record: Element, idf: Element | None) -> str | None:
    """AEAT 'huella' input for a RegistroAlta (Orden HAC/1177/2024 hash spec): `key=value` pairs joined by `&`,
    values trimmed, `Huella=` holding the previous record's hash (empty for the first record)."""
    gen = ltext(record, "FechaHoraHusoGenRegistro")
    if gen is None:
        return None
    previous = ltext(record, "Encadenamiento/RegistroAnterior/Huella") or ""
    fields = (
        ("IDEmisorFactura", ltext(idf, "IDEmisorFactura")), ("NumSerieFactura", ltext(idf, "NumSerieFactura")),
        ("FechaExpedicionFactura", ltext(idf, "FechaExpedicionFactura")), ("TipoFactura", ltext(record, "TipoFactura")),
        ("CuotaTotal", ltext(record, "CuotaTotal")), ("ImporteTotal", ltext(record, "ImporteTotal")),
        ("Huella", previous), ("FechaHoraHusoGenRegistro", gen),
    )
    return "&".join(f"{k}={v or ''}" for k, v in fields)


def check_verifactu_huella(ctx: Ctx, record: Element, idf: Element | None, huella: str) -> None:
    upper = huella.upper()
    if len(set(upper)) == 1:
        ctx.add("VF-HASH-02", f"Huella {upper[:8]}… is a degenerate placeholder (one repeated character), not a real "
                "SHA-256 chain hash", location="Huella", actual=huella)
        return
    data = verifactu_alta_hash_input(record, idf)
    if data is None:
        ctx.info.append("Huella integrity not recomputed: FechaHoraHusoGenRegistro is missing.")
        return
    expected = hashlib.sha256(data.encode("utf-8")).hexdigest().upper()
    ctx.check("VF-HASH-02", upper == expected,
              f"Huella does not match the AEAT SHA-256 of this record's IDEmisorFactura, NumSerieFactura, "
              f"FechaExpedicionFactura, TipoFactura, CuotaTotal, ImporteTotal, previous Huella and "
              f"FechaHoraHusoGenRegistro — a field changed after hashing, or the hash is wrong",
              location="Huella", expected=expected, actual=upper)


def check_verifactu_sums(ctx: Ctx, regimes: set[str], cuota_total: Decimal | None, cuota_sum: Decimal,
                         importe_total: Decimal | None, importe_sum: Decimal) -> None:
    """ES-SUM-01 with AEAT's own scope. Stricter than AEAT on the amount: totals must match to the cent, and the message
    says when AEAT's margin would let the record through."""
    if unsummed := sorted(regimes & VF_UNSUMMED_REGIMES):
        ctx.info.append(f"CuotaTotal and ImporteTotal not compared with the breakdown: AEAT excludes ClaveRegimen "
                        f"{', '.join(unsummed)} (special regime) from this check.")
        return
    # One-stop-shop sales (regime 17): the destination country's VAT is in both totals, but a non-subject line may not
    # carry a CuotaRepercutida, so the breakdown cannot show it. AEAT accepts the record with a notice.
    oss_vat = (cuota_total - cuota_sum if VF_OSS_REGIME in regimes and cuota_total is not None and importe_total is not None
               and cuota_total - cuota_sum == importe_total - importe_sum else None)
    for label, stated, computed, formula in (
            ("CuotaTotal", cuota_total, cuota_sum, "Σ CuotaRepercutida + Σ CuotaRecargoEquivalencia"),
            ("ImporteTotal", importe_total, importe_sum, "Σ bases + Σ cuotas")):
        if stated is None:
            continue
        diff = abs(stated - computed)
        if diff <= TOLERANCE:
            ctx.check("ES-SUM-01", True)
            continue
        message, severity = f"{label} is {fmt(stated)} but {formula} = {fmt(computed)} (off by {fmt(diff)})", None
        if oss_vat is not None:
            message, severity = (f"{message}; both totals include the same {fmt(oss_vat)} of destination-country VAT (one-stop "
                                 "shop, ClaveRegimen 17). AEAT accepts such a record with a notice"), "warning"
        elif diff <= VF_SUM_TOLERANCE:
            message += ". AEAT tolerates differences up to 10.00, but the record does not add up"
        ctx.add("ES-SUM-01", message, location=label, expected=fmt(computed), actual=fmt(stated), severity=severity)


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
    regimes: set[str] = set()
    for idx, det in enumerate(lchildren(desglose, "DetalleDesglose"), start=1):
        rate = ctx.dec(ltext(det, "TipoImpositivo"), f"DetalleDesglose[{idx}]/TipoImpositivo")
        base = ctx.dec(ltext(det, "BaseImponibleOimporteNoSujeto"), f"DetalleDesglose[{idx}]/BaseImponibleOimporteNoSujeto")
        cuota = ctx.dec(ltext(det, "CuotaRepercutida"), f"DetalleDesglose[{idx}]/CuotaRepercutida")
        # Recargo de equivalencia is part of CuotaTotal and ImporteTotal.
        recargo = ctx.dec(ltext(det, "CuotaRecargoEquivalencia"), f"DetalleDesglose[{idx}]/CuotaRecargoEquivalencia")
        regimes.add(ltext(det, "ClaveRegimen") or "")
        # Entity groups (regime 06) are taxed on the cost base (AEAT section 15.7).
        at_cost = ctx.dec(ltext(det, "BaseImponibleACoste"), f"DetalleDesglose[{idx}]/BaseImponibleACoste")
        _check_es_tax(ctx, base if at_cost is None else at_cost, rate, cuota, f"DetalleDesglose[{idx}]/CuotaRepercutida")
        if base is None:
            sums_ok = False
        else:
            base_sum += base
        cuota_sum += (cuota or Decimal("0")) + (recargo or Decimal("0"))
    cuota_total = ctx.dec(ltext(record, "CuotaTotal"), "CuotaTotal")
    importe_total = ctx.dec(ltext(record, "ImporteTotal"), "ImporteTotal")
    if sums_ok:
        check_verifactu_sums(ctx, regimes, cuota_total, cuota_sum, importe_total, base_sum + cuota_sum)
    huella = ltext(record, "Huella")
    if ctx.check("VF-HASH-01", bool(huella and re.fullmatch(r"[0-9A-Fa-f]{64}", huella)),
                 "Huella is missing or not a 64-character SHA-256 hex digest", location="Huella", actual=huella):
        check_verifactu_huella(ctx, record, idf, huella or "")
    return {"id": number, "issue_date": issued, "currency": "EUR", "seller": ltext(record, "NombreRazonEmisor"),
            "buyer": ltext(dest, "NombreRazon"), "payable": fmt(importe_total)}


# --------------------------------------------------------------------------- orchestration


def _base_result(started: float) -> dict[str, Any]:
    return {
        "valid": False, "score": 0, "status": "FAIL", "detected_profile": None, "profile_key": None,
        "format_family": None, "summary": "", "checks_passed": 0, "passed_rules": [], "errors": [], "warnings": [], "info": [],
        "identifier_warnings": None, "document": None, "official_validation": None, "verdict_source": None,
        "elapsed_ms": 0.0,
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
    # Official Schematron emits many advisory warnings on valid invoices: their penalty is capped at 30 points.
    score = max(0, 100 - 20 * errors - min(30, 5 * warnings))
    return min(score, 64) if errors else score


def _cii_profile(inv: dict[str, Any]) -> tuple[str, str]:
    guideline = inv["customization"] or ""
    country = (inv["seller"].get("country") or "").upper()
    if XRECHNUNG_URN_RE.search(guideline):
        return "xrechnung", "XRechnung 3.0 (CII)"
    tier = facturx_tier(guideline)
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


# The official engine serialises Saxon / libxml2 schema runs anyway, so letting more documents than this be parsed at
# once only holds extra trees in memory while they queue. Bounding it keeps peak RSS predictable in 512 MiB.
VALIDATION_SLOTS = threading.BoundedSemaphore(VALIDATION_CONCURRENCY)


def validate_document(data: bytes | str, profile: str = "auto", *,
                      hybrid_pdf_issues: list[tuple[str, str]] | None = None) -> tuple[int, dict[str, Any]]:
    """Validate an XML payload. Returns (http_status, result). Never raises for bad input.

    `hybrid_pdf_issues` is set (possibly empty) when the XML came out of a Factur-X / ZUGFeRD PDF: packaging defects
    found by the extractor are reported, and a non-CII payload is flagged (hybrids must embed UN/CEFACT CII).

    The size guards run before a validation slot is taken, so an oversized document is refused in milliseconds even
    while other documents are being validated."""
    started = time.perf_counter()
    try:
        check_size(data.encode("utf-8") if isinstance(data, str) else data)
    except DocumentRejected as exc:
        return exc.status_code, rejected_result(exc, started)
    with VALIDATION_SLOTS:
        return _validate_document(data, profile, hybrid_pdf_issues)


def busy_result(message: str, started: float | None = None) -> dict[str, Any]:
    """Structured 503 body (SRV-BUSY-01): same shape as a report, nothing was validated."""
    started = started if started is not None else time.perf_counter()
    result = _base_result(started)
    result["errors"] = [{"rule_id": "SRV-BUSY-01", "severity": "error", "title": "Service at capacity", "message": message,
                         "bt": "—", "location": None, "expected": None, "actual": None, "url": None}]
    result["summary"] = "Not validated: the service is at capacity (SRV-BUSY-01)"
    result["detail"] = message
    return _finish(result, started)


def _validate_document(data: bytes | str, profile: str,
                       hybrid_pdf_issues: list[tuple[str, str]] | None) -> tuple[int, dict[str, Any]]:
    started = time.perf_counter()
    profile = (profile or "auto").strip().lower()
    try:
        root = parse_xml(data)
    except DocumentRejected as exc:
        return exc.status_code, rejected_result(exc, started)
    try:
        return 200, _validate_tree(root, profile, started, hybrid_pdf_issues, raw=payload_bytes(data))
    except DocumentRejected as exc:
        return exc.status_code, rejected_result(exc, started)
    except Exception:  # pragma: no cover - defensive: malformed-but-parseable input must never 500
        log.exception("validator crashed on a parseable document")
        return 422, rejected_result(DocumentRejected(422, "XML-WF-01", "The document structure could not be processed."), started)


def _validate_tree(root: Element, profile: str, started: float,
                   hybrid_pdf_issues: list[tuple[str, str]] | None = None, *, raw: bytes | None = None) -> dict[str, Any]:
    family = detect_family(root)
    if family is None:
        raise DocumentRejected(422, "XML-FMT-01", f"Unrecognised root element <{local(root.tag)}>; expected UBL, CII, KSeF FA(2)/FA(3), Facturae or Veri*factu.")
    ctx = Ctx()
    if hybrid_pdf_issues is not None:
        for rule_id, message in hybrid_pdf_issues:
            ctx.add(rule_id, message, location="PDF /EmbeddedFiles")
        ctx.check("PDF-XML-02", family == "cii", f"The PDF embeds {FAMILY_LABEL[family]} XML; Factur-X / ZUGFeRD hybrids must embed "
                  "UN/CEFACT CII (send UBL as a plain XML file instead)", location="PDF /EmbeddedFiles", actual=family)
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
        tier = facturx_tier(inv["customization"]) if family == "cii" else None
        lines_required = tier not in NO_LINE_TIERS
        if not lines_required:
            ctx.info.append(f"{tier} profile carries no invoice lines; line rules skipped.")
        run_en16931(ctx, inv, lines_required=lines_required, tier=tier)
        if key == "xrechnung":
            run_xrechnung(ctx, inv)
        elif key in ("facturx", "zugferd"):
            run_facturx(ctx, inv, key)
        result["document"] = {
            "id": inv["id"], "issue_date": inv["issue_date"], "currency": inv["currency"],
            "seller": inv["seller"].get("name"), "buyer": inv["buyer"].get("name"), "payable": inv["totals"]["payable"],
        }
    elif family == "ksef":
        key, label = "ksef", f"KSeF FA({ksef_variant(root)}) · Poland"
        result["document"] = run_ksef(ctx, root)
    elif family == "facturae":
        key, label = "facturae", "Facturae 3.2.x · Spain"
        result["document"] = run_facturae(ctx, root)
    else:
        key, label = "verifactu", "Veri*factu RegistroAlta · Spain"
        result["document"] = run_verifactu(ctx, find_verifactu_record(root))

    report = run_official(raw, family) if raw is not None else official.OfficialReport(
        "unavailable", note="Official engine not run for this call.")
    issues, official_passed = merge_official(ctx, report, family)
    errors = [i for i in issues if i["severity"] == "error"]
    warnings = [i for i in issues if i["severity"] == "warning"]
    status = "FAIL" if errors else ("WARN" if warnings else "PASS")
    score = score_for(len(errors), len(warnings))
    ctx.info.insert(0, f"Detected {label}; {len(ctx.rules_seen)} VelaGrid rules evaluated.")
    ctx.info.insert(1, official_info(report))
    result["official_validation"] = report.summary()
    result["verdict_source"] = ("official XSD + Schematron + VelaGrid checks" if report.schematron_run else
                                "official XSD + VelaGrid checks" if report.xsd_valid is not None else "VelaGrid pre-check only")
    result.update(
        valid=not errors,
        score=score,
        status=status,
        detected_profile=label,
        profile_key=key,
        summary=f"{status} · {score}/100 — {len(errors)} error{'s' if len(errors) != 1 else ''}, "
                f"{len(warnings)} warning{'s' if len(warnings) != 1 else ''}, {ctx.checks_passed + official_passed} checks passed",
        checks_passed=ctx.checks_passed + official_passed,
        passed_rules=sorted(ctx.rules_passed - {i["rule_id"] for i in issues}),
        errors=errors,
        warnings=warnings,
        identifier_warnings=identifier_warnings(warnings, valid=not errors),
        info=ctx.info,
    )
    return _finish(result, started)


# Format and check-digit tests the official XSD / Schematron do not contain. They only ever warn, and the report says so
# in one place, so a WARN over a mistyped IBAN cannot be read as a rejected invoice.
IDENTIFIER_CHECKS = {
    "IBAN-MOD97": "IBAN", "IBAN-FMT-01": "IBAN", "BIC-FMT-01": "BIC", "VAT-FMT-01": "VAT ID",
    "ES-NIF-01": "seller NIF", "ES-NIF-02": "buyer NIF", "FX-SIRET-01": "SIREN/SIRET", "XR-LEITWEG-01": "Leitweg-ID",
}


def identifier_warnings(warnings: list[dict[str, Any]], *, valid: bool) -> dict[str, Any] | None:
    hits = [w["rule_id"] for w in warnings if w["rule_id"] in IDENTIFIER_CHECKS]
    if not hits:
        return None
    names = list(dict.fromkeys(IDENTIFIER_CHECKS[rid] for rid in hits))
    listed = names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"
    note = (f"Not a rejection: check the {listed} for typos. Official validation does not test this."
            if valid else f"The {listed} warning is not why this invoice fails. Fix the errors first, then check for typos.")
    return {"rule_ids": list(dict.fromkeys(hits)), "identifiers": names, "count": len(hits), "affects_valid": False, "note": note}


# Hand-written defects that stay errors next to the official Schematron: CII dates are plain strings to the
# CII XSD/Schematron (30 February passes), decimals are lexical, and PDF / profile errors are about the request.
HARD_ERRORS = frozenset({"FMT-DATE-01", "FMT-DEC-01", "PDF-XML-02", "PROFILE-01"})
ADVISORY_NOTE = " (VelaGrid advisory: not an official EN 16931 / XRechnung rule, so it does not fail the invoice.)"


BUDGET_TEXT = {
    "memory": f"needed more than the {ENGINE_HEAP_MB} MiB of memory",
    "time": f"needed more than the {ENGINE_TIMEOUT_S:g} seconds",
}


def run_official(raw: bytes, family: str) -> official.OfficialReport:
    try:
        return official.get_engine().validate_raw(raw, family)
    except EngineBudgetExceeded as exc:
        raise DocumentRejected(413, "XML-SIZE-03", f"Official validation of this document {BUDGET_TEXT[exc.kind]} one "
                               "document may use, so there is no verdict. Split the invoice, or fix errors that repeat "
                               "on every line first.") from None


def merge_official(ctx: Ctx, report: official.OfficialReport, family: str) -> tuple[list[dict[str, Any]], int]:
    """Combine VelaGrid issues with official ones. Returns (issues, official checks passed)."""
    for issue in ctx.issues:
        issue.setdefault("source", "velagrid")
        issue.setdefault("xpath", None)
        issue.setdefault("line", None)
    if report.status not in ("passed", "failed"):
        return list(ctx.issues), 0
    issues: list[dict[str, Any]] = []
    authoritative = family in ("ubl", "cii") and report.schematron_run
    for issue in ctx.issues:
        rid = issue["rule_id"]
        if authoritative and rid in report.evaluated_rule_ids:
            continue  # the official artefact evaluated this rule: its verdict wins
        if authoritative and issue["severity"] == "error" and rid not in HARD_ERRORS:
            issue = {**issue, "severity": "warning", "message": issue["message"] + ADVISORY_NOTE}
        issues.append(issue)
    issues.extend(report.issues)
    failed = {i["rule_id"] for i in report.issues if i["source"].startswith("schematron")}
    passed = len(report.evaluated_rule_ids - failed) + (1 if report.xsd_valid else 0)
    return issues, passed


def official_info(report: official.OfficialReport) -> str:
    if report.status in ("passed", "failed"):
        arts = ", ".join(f"{a['name']} ({a['version']})" for a in report.artefacts)
        return (f"Official validation — scenario '{report.scenario}': {report.status.upper()} "
                f"({len(report.errors)} errors, {len(report.warnings)} warnings) using {arts}.")
    return f"Official validation {report.status}: {report.note or 'no official artefact applies'}"


def iter_profiles() -> Iterable[dict[str, str]]:
    return ({"key": k, "label": v} for k, v in SUPPORTED_PROFILES.items())
