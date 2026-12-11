"""Deterministic generation of EN 16931 invoices from a neutral invoice model.

Two syntaxes, both built with lxml's element API (every value is escaped by the serializer, never templated):

* ``xrechnung-ubl`` — UBL 2.1 Invoice, CIUS XRechnung 3.0 (``urn:cen.eu:en16931:2017#compliant#urn:xeinkauf.de:kosit:xrechnung_3.0``)
* ``en16931-ubl``  — UBL 2.1 Invoice, plain EN 16931 (``urn:cen.eu:en16931:2017``)
* ``facturx-cii``  — UN/CEFACT CII D16B, Factur-X / ZUGFeRD EN 16931 profile (``urn:cen.eu:en16931:2017``)

Money is ``Decimal`` quantised to cents with ROUND_HALF_UP. VAT breakdowns group lines by (category, rate); the tax
amount per group is the sum of the source system's per-line tax (what the customer was actually charged), which the
official BR-CO-17 / BR-S-09 rounding tolerance accepts. The generated document is then validated by the official
engine before anything is stored or returned.
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from lxml import etree

CENT = Decimal("0.01")
ZERO = Decimal("0")

FORMATS = {
    "xrechnung-ubl": ("ubl", "urn:cen.eu:en16931:2017#compliant#urn:xeinkauf.de:kosit:xrechnung_3.0", "XRechnung 3.0 · UBL 2.1"),
    "en16931-ubl": ("ubl", "urn:cen.eu:en16931:2017", "EN 16931 · UBL 2.1"),
    "facturx-cii": ("cii", "urn:cen.eu:en16931:2017", "Factur-X / ZUGFeRD EN 16931 · CII D16B"),
}
PEPPOL_PROFILE = "urn:fdc:peppol.eu:2017:poacc:billing:01:1.0"

NS_INV = "urn:oasis:names:specification:ubl:schema:xsd:Invoice-2"
NS_CAC = "urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2"
NS_CBC = "urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2"
NS_RSM = "urn:un:unece:uncefact:data:standard:CrossIndustryInvoice:100"
NS_RAM = "urn:un:unece:uncefact:data:standard:ReusableAggregateBusinessInformationEntity:100"
NS_UDT = "urn:un:unece:uncefact:data:standard:UnqualifiedDataType:100"
NS_QDT = "urn:un:unece:uncefact:data:standard:QualifiedDataType:100"

EXEMPTION = {  # category -> (VATEX code, reason text) required by BR-AE-10 / BR-E-10 / BR-K-10 / BR-G-10 / BR-O-10
    "AE": ("VATEX-EU-AE", "Reverse charge"),
    "E": (None, "Exempt from VAT"),
    "K": ("VATEX-EU-IC", "Intra-community supply"),
    "G": ("VATEX-EU-G", "Export outside the EU"),
    "O": ("VATEX-EU-O", "Not subject to VAT"),
}


def money(value: Decimal) -> str:
    return format(value.quantize(CENT, rounding=ROUND_HALF_UP), "f")


def num(value: Decimal) -> str:
    text = format(value.normalize(), "f")
    return text if text not in ("-0", "") else "0"


@dataclass
class Party:
    name: str
    country: str
    street: str | None = None
    street2: str | None = None
    city: str | None = None
    postcode: str | None = None
    vat_id: str | None = None
    legal_id: str | None = None
    email: str | None = None
    phone: str | None = None
    contact_name: str | None = None


@dataclass
class Line:
    id: str
    name: str
    quantity: Decimal
    net: Decimal  # line net amount BT-131 (after line discounts, excluding VAT)
    category: str  # UNCL 5305 subset: S, Z, E, AE, K, G, O
    rate: Decimal
    tax: Decimal  # VAT actually charged on this line by the source system
    unit_code: str = "C62"
    sku: str | None = None

    def __post_init__(self) -> None:
        if self.quantity == 0:
            raise ValueError(f"line {self.id}: quantity must not be zero")
        if self.net and (self.net < 0) != (self.quantity < 0):
            raise ValueError(f"line {self.id}: quantity and net amount must have the same sign")


@dataclass
class Payment:
    code: str  # UNTDID 4461: 58 SEPA credit transfer, 30 credit transfer, 68 online payment service, ...
    iban: str | None = None
    bic: str | None = None
    account_name: str | None = None
    reference: str | None = None


@dataclass
class Invoice:
    number: str
    issue_date: date
    currency: str
    seller: Party
    buyer: Party
    lines: list[Line]
    payment: Payment
    buyer_reference: str | None = None
    due_date: date | None = None
    payment_terms: str | None = None
    prepaid: Decimal = ZERO
    notes: list[str] = field(default_factory=list)
    type_code: str = "380"
    order_reference: str | None = None

    # ---------------------------------------------------------------- derived totals
    def breakdown(self) -> "OrderedDict[tuple[str, Decimal], dict[str, Decimal]]":
        groups: OrderedDict[tuple[str, Decimal], dict[str, Decimal]] = OrderedDict()
        for ln in self.lines:
            key = (ln.category, ln.rate)
            g = groups.setdefault(key, {"base": ZERO, "tax": ZERO})
            g["base"] += ln.net
            g["tax"] += ln.tax
        return groups

    @property
    def line_total(self) -> Decimal:
        return sum((ln.net for ln in self.lines), ZERO)

    @property
    def tax_total(self) -> Decimal:
        return sum((g["tax"] for g in self.breakdown().values()), ZERO)

    @property
    def grand_total(self) -> Decimal:
        return self.line_total + self.tax_total

    @property
    def payable(self) -> Decimal:
        return self.grand_total - self.prepaid


# --------------------------------------------------------------------------- UBL


def _sub(parent: etree._Element, ns: str, name: str, text: str | None = None, **attrs: str) -> etree._Element:
    el = etree.SubElement(parent, f"{{{ns}}}{name}", {k: v for k, v in attrs.items() if v is not None})
    if text is not None:
        el.text = text
    return el


def _cbc(parent, name, text=None, **attrs):
    return _sub(parent, NS_CBC, name, text, **attrs)


def _cac(parent, name):
    return _sub(parent, NS_CAC, name)


def _ubl_party(parent: etree._Element, wrapper: str, p: Party) -> None:
    party = _cac(_cac(parent, wrapper), "Party")
    if p.email:
        _cbc(party, "EndpointID", p.email, schemeID="EM")
    _cbc(_cac(party, "PartyName"), "Name", p.name)
    addr = _cac(party, "PostalAddress")
    if p.street:
        _cbc(addr, "StreetName", p.street)
    if p.street2:
        _cbc(addr, "AdditionalStreetName", p.street2)
    if p.city:
        _cbc(addr, "CityName", p.city)
    if p.postcode:
        _cbc(addr, "PostalZone", p.postcode)
    _cbc(_cac(addr, "Country"), "IdentificationCode", p.country)
    if p.vat_id:
        pts = _cac(party, "PartyTaxScheme")
        _cbc(pts, "CompanyID", p.vat_id)
        _cbc(_cac(pts, "TaxScheme"), "ID", "VAT")
    legal = _cac(party, "PartyLegalEntity")
    _cbc(legal, "RegistrationName", p.name)
    if p.legal_id:
        _cbc(legal, "CompanyID", p.legal_id)
    if p.contact_name or p.phone or p.email:
        contact = _cac(party, "Contact")
        if p.contact_name:
            _cbc(contact, "Name", p.contact_name)
        if p.phone:
            _cbc(contact, "Telephone", p.phone)
        if p.email:
            _cbc(contact, "ElectronicMail", p.email)


def _ubl_category(parent: etree._Element, wrapper: str, category: str, rate: Decimal, *, with_reason: bool) -> None:
    cat = _cac(parent, wrapper)
    _cbc(cat, "ID", category)
    _cbc(cat, "Percent", num(rate))
    if with_reason and category in EXEMPTION:
        code, reason = EXEMPTION[category]
        if code:
            _cbc(cat, "TaxExemptionReasonCode", code)
        _cbc(cat, "TaxExemptionReason", reason)
    _cbc(_cac(cat, "TaxScheme"), "ID", "VAT")


def to_ubl(inv: Invoice, customization: str) -> etree._Element:
    cur = inv.currency
    root = etree.Element(f"{{{NS_INV}}}Invoice", nsmap={None: NS_INV, "cac": NS_CAC, "cbc": NS_CBC})
    _cbc(root, "CustomizationID", customization)
    _cbc(root, "ProfileID", PEPPOL_PROFILE)
    _cbc(root, "ID", inv.number)
    _cbc(root, "IssueDate", inv.issue_date.isoformat())
    if inv.due_date:
        _cbc(root, "DueDate", inv.due_date.isoformat())
    _cbc(root, "InvoiceTypeCode", inv.type_code)
    for note in inv.notes:
        _cbc(root, "Note", note)
    _cbc(root, "DocumentCurrencyCode", cur)
    if inv.buyer_reference:
        _cbc(root, "BuyerReference", inv.buyer_reference)
    if inv.order_reference:
        _cbc(_cac(root, "OrderReference"), "ID", inv.order_reference)
    _ubl_party(root, "AccountingSupplierParty", inv.seller)
    _ubl_party(root, "AccountingCustomerParty", inv.buyer)
    pm = _cac(root, "PaymentMeans")
    _cbc(pm, "PaymentMeansCode", inv.payment.code)
    if inv.payment.reference:
        _cbc(pm, "PaymentID", inv.payment.reference)
    if inv.payment.iban:
        acct = _cac(pm, "PayeeFinancialAccount")
        _cbc(acct, "ID", inv.payment.iban)
        if inv.payment.account_name:
            _cbc(acct, "Name", inv.payment.account_name)
        if inv.payment.bic:
            _cbc(_cac(acct, "FinancialInstitutionBranch"), "ID", inv.payment.bic)
    if inv.payment_terms:
        _cbc(_cac(root, "PaymentTerms"), "Note", inv.payment_terms)
    tt = _cac(root, "TaxTotal")
    _cbc(tt, "TaxAmount", money(inv.tax_total), currencyID=cur)
    for (category, rate), g in inv.breakdown().items():
        st = _cac(tt, "TaxSubtotal")
        _cbc(st, "TaxableAmount", money(g["base"]), currencyID=cur)
        _cbc(st, "TaxAmount", money(g["tax"]), currencyID=cur)
        _ubl_category(st, "TaxCategory", category, rate, with_reason=True)
    lmt = _cac(root, "LegalMonetaryTotal")
    _cbc(lmt, "LineExtensionAmount", money(inv.line_total), currencyID=cur)
    _cbc(lmt, "TaxExclusiveAmount", money(inv.line_total), currencyID=cur)
    _cbc(lmt, "TaxInclusiveAmount", money(inv.grand_total), currencyID=cur)
    if inv.prepaid:
        _cbc(lmt, "PrepaidAmount", money(inv.prepaid), currencyID=cur)
    _cbc(lmt, "PayableAmount", money(inv.payable), currencyID=cur)
    for ln in inv.lines:
        il = _cac(root, "InvoiceLine")
        _cbc(il, "ID", ln.id)
        _cbc(il, "InvoicedQuantity", num(ln.quantity), unitCode=ln.unit_code)
        _cbc(il, "LineExtensionAmount", money(ln.net), currencyID=cur)
        item = _cac(il, "Item")
        _cbc(item, "Name", ln.name)
        if ln.sku:
            _cbc(_cac(item, "SellersItemIdentification"), "ID", ln.sku)
        _ubl_category(item, "ClassifiedTaxCategory", ln.category, ln.rate, with_reason=False)
        price = _cac(il, "Price")
        # Price = |line net| for |quantity| units, so BT-131 = BT-129 × BT-146 ÷ BT-149 holds exactly with no rounding;
        # a negative line (refund, discount fee) carries its sign on the quantity because BR-27 forbids a negative price.
        _cbc(price, "PriceAmount", money(abs(ln.net)), currencyID=cur)
        _cbc(price, "BaseQuantity", num(abs(ln.quantity)), unitCode=ln.unit_code)
    return root


# --------------------------------------------------------------------------- CII


def _ram(parent, name, text=None, **attrs):
    return _sub(parent, NS_RAM, name, text, **attrs)


def _cii_date(parent: etree._Element, name: str, value: date) -> None:
    _sub(_ram(parent, name), NS_UDT, "DateTimeString", value.strftime("%Y%m%d"), format="102")


def _cii_party(parent: etree._Element, wrapper: str, p: Party) -> None:
    party = _ram(parent, wrapper)
    _ram(party, "Name", p.name)
    if p.legal_id:
        _ram(_ram(party, "SpecifiedLegalOrganization"), "ID", p.legal_id)
    if p.contact_name or p.phone or p.email:
        contact = _ram(party, "DefinedTradeContact")
        if p.contact_name:
            _ram(contact, "PersonName", p.contact_name)
        if p.phone:
            _ram(_ram(contact, "TelephoneUniversalCommunication"), "CompleteNumber", p.phone)
        if p.email:
            _ram(_ram(contact, "EmailURIUniversalCommunication"), "URIID", p.email)
    addr = _ram(party, "PostalTradeAddress")
    if p.postcode:
        _ram(addr, "PostcodeCode", p.postcode)
    if p.street:
        _ram(addr, "LineOne", p.street)
    if p.street2:
        _ram(addr, "LineTwo", p.street2)
    if p.city:
        _ram(addr, "CityName", p.city)
    _ram(addr, "CountryID", p.country)
    if p.email:
        _ram(_ram(party, "URIUniversalCommunication"), "URIID", p.email, schemeID="EM")
    if p.vat_id:
        _ram(_ram(party, "SpecifiedTaxRegistration"), "ID", p.vat_id, schemeID="VA")


def to_cii(inv: Invoice, guideline: str) -> etree._Element:
    cur = inv.currency
    root = etree.Element(f"{{{NS_RSM}}}CrossIndustryInvoice",
                         nsmap={"rsm": NS_RSM, "ram": NS_RAM, "udt": NS_UDT, "qdt": NS_QDT})
    ctx = _sub(root, NS_RSM, "ExchangedDocumentContext")
    _ram(_ram(ctx, "GuidelineSpecifiedDocumentContextParameter"), "ID", guideline)
    doc = _sub(root, NS_RSM, "ExchangedDocument")
    _ram(doc, "ID", inv.number)
    _ram(doc, "TypeCode", inv.type_code)
    _cii_date(doc, "IssueDateTime", inv.issue_date)
    for note in inv.notes:
        _ram(_ram(doc, "IncludedNote"), "Content", note)
    tx = _sub(root, NS_RSM, "SupplyChainTradeTransaction")
    for ln in inv.lines:
        item = _ram(tx, "IncludedSupplyChainTradeLineItem")
        _ram(_ram(item, "AssociatedDocumentLineDocument"), "LineID", ln.id)
        product = _ram(item, "SpecifiedTradeProduct")
        if ln.sku:
            _ram(product, "SellerAssignedID", ln.sku)
        _ram(product, "Name", ln.name)
        price = _ram(_ram(item, "SpecifiedLineTradeAgreement"), "NetPriceProductTradePrice")
        _ram(price, "ChargeAmount", money(abs(ln.net)))
        _ram(price, "BasisQuantity", num(abs(ln.quantity)), unitCode=ln.unit_code)
        _ram(_ram(item, "SpecifiedLineTradeDelivery"), "BilledQuantity", num(ln.quantity), unitCode=ln.unit_code)
        settle = _ram(item, "SpecifiedLineTradeSettlement")
        tax = _ram(settle, "ApplicableTradeTax")
        _ram(tax, "TypeCode", "VAT")
        _ram(tax, "CategoryCode", ln.category)
        _ram(tax, "RateApplicablePercent", num(ln.rate))
        _ram(_ram(settle, "SpecifiedTradeSettlementLineMonetarySummation"), "LineTotalAmount", money(ln.net))
    agreement = _ram(tx, "ApplicableHeaderTradeAgreement")
    if inv.buyer_reference:
        _ram(agreement, "BuyerReference", inv.buyer_reference)
    _cii_party(agreement, "SellerTradeParty", inv.seller)
    _cii_party(agreement, "BuyerTradeParty", inv.buyer)
    if inv.order_reference:
        _ram(_ram(agreement, "BuyerOrderReferencedDocument"), "IssuerAssignedID", inv.order_reference)
    _ram(tx, "ApplicableHeaderTradeDelivery")
    settlement = _ram(tx, "ApplicableHeaderTradeSettlement")
    if inv.payment.reference:
        _ram(settlement, "PaymentReference", inv.payment.reference)
    _ram(settlement, "InvoiceCurrencyCode", cur)
    pm = _ram(settlement, "SpecifiedTradeSettlementPaymentMeans")
    _ram(pm, "TypeCode", inv.payment.code)
    if inv.payment.iban:
        acct = _ram(pm, "PayeePartyCreditorFinancialAccount")
        _ram(acct, "IBANID", inv.payment.iban)
        if inv.payment.account_name:
            _ram(acct, "AccountName", inv.payment.account_name)
        if inv.payment.bic:
            _ram(_ram(pm, "PayeeSpecifiedCreditorFinancialInstitution"), "BICID", inv.payment.bic)
    for (category, rate), g in inv.breakdown().items():
        tax = _ram(settlement, "ApplicableTradeTax")
        _ram(tax, "CalculatedAmount", money(g["tax"]))
        _ram(tax, "TypeCode", "VAT")
        code, reason = EXEMPTION.get(category, (None, None))
        if reason:
            _ram(tax, "ExemptionReason", reason)
        _ram(tax, "BasisAmount", money(g["base"]))
        _ram(tax, "CategoryCode", category)
        if code:
            _ram(tax, "ExemptionReasonCode", code)
        _ram(tax, "RateApplicablePercent", num(rate))
    if inv.payment_terms or inv.due_date:
        terms = _ram(settlement, "SpecifiedTradePaymentTerms")
        if inv.payment_terms:
            _ram(terms, "Description", inv.payment_terms)
        if inv.due_date:
            _cii_date(terms, "DueDateDateTime", inv.due_date)
    sums = _ram(settlement, "SpecifiedTradeSettlementHeaderMonetarySummation")
    _ram(sums, "LineTotalAmount", money(inv.line_total))
    _ram(sums, "TaxBasisTotalAmount", money(inv.line_total))
    _ram(sums, "TaxTotalAmount", money(inv.tax_total), currencyID=cur)
    _ram(sums, "GrandTotalAmount", money(inv.grand_total))
    if inv.prepaid:
        _ram(sums, "TotalPrepaidAmount", money(inv.prepaid))
    _ram(sums, "DuePayableAmount", money(inv.payable))
    return root


def render(inv: Invoice, fmt: str) -> bytes:
    """Serialise `inv` in output format `fmt` (a FORMATS key) as UTF-8 XML bytes."""
    syntax, customization, _label = FORMATS[fmt]
    root = to_ubl(inv, customization) if syntax == "ubl" else to_cii(inv, customization)
    return etree.tostring(root, xml_declaration=True, encoding="UTF-8", pretty_print=True)
