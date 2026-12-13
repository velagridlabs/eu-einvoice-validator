"""Machine-readable rule catalog. Every check the validator runs references one entry here.

Rule IDs that mirror official EN 16931 / XRechnung identifiers keep their official meaning.
VelaGrid-specific checks use their own prefixes (XML-, FMT-, CALC-, XR-, FX-, KSEF-, ES-, VF-).
"""

from __future__ import annotations

from dataclasses import asdict, dataclass

from app.limits import (
    ENGINE_HEAP_MB,
    ENGINE_TIMEOUT_S,
    MAX_INVOICE_LINES,
    MAX_PDF_BYTES,
    MAX_XML_BYTES,
    MAX_XML_TAGS,
    human_bytes,
)

EN = "EN 16931"
XR = "XRechnung"
ZF = "ZUGFeRD"
FX = "Factur-X"
KS = "KSeF FA(2)/FA(3)"
FE = "Facturae"
VF = "Veri*factu"
ALL_EU = (EN, XR, ZF, FX, KS, FE, VF)

CLUSTERS: dict[str, str] = {
    "xml": "XML & PDF safety, detection",
    "structure": "Structure & Business Terms",
    "math": "Decimal VAT & total math",
    "identifiers": "Identifiers & checksums",
    "national": "National profiles",
}


@dataclass(frozen=True)
class Rule:
    id: str
    title: str
    severity: str  # "error" | "warning"
    cluster: str
    scopes: tuple[str, ...]
    bt: str
    trigger: str
    fix: str
    broken: str
    fixed: str

    def to_dict(self) -> dict:
        data = asdict(self)
        data["scopes"] = list(self.scopes)
        data["url"] = f"/rules/{self.id}"
        return data


_R = Rule

RULES: tuple[Rule, ...] = (
    # ------------------------------------------------------------------ XML safety & detection
    _R("XML-SEC-01", "DOCTYPE, entities and external references are refused", "error", "xml", ALL_EU, "—",
       "The document contains a <!DOCTYPE>, an <!ENTITY> declaration or an external reference. These enable XXE file disclosure and billion-laughs expansion, so the parser rejects them before reading any data.",
       "Remove the DOCTYPE block. No EN 16931 syntax needs a DTD; schemas are referenced by namespace only.",
       '<?xml version="1.0"?>\n<!DOCTYPE Invoice [\n  <!ENTITY x SYSTEM "file:///etc/passwd">\n]>\n<Invoice>&x;</Invoice>',
       '<?xml version="1.0" encoding="UTF-8"?>\n<Invoice xmlns="urn:oasis:names:specification:ubl:schema:xsd:Invoice-2">\n  ...\n</Invoice>'),
    _R("XML-WF-01", "Document must be well-formed XML", "error", "xml", ALL_EU, "—",
       "The XML parser stopped on a syntax error: an unclosed tag, a stray '&', a bad encoding declaration or text outside the root element.",
       "Escape '&' as &amp;, close every element, and save the file as UTF-8.",
       "<cbc:Note>Tom & Jerry GmbH</cbc:Note>\n<cbc:ID>INV-1</cbc:Id>",
       "<cbc:Note>Tom &amp; Jerry GmbH</cbc:Note>\n<cbc:ID>INV-1</cbc:ID>"),
    _R("XML-SIZE-01", f"Payload must not exceed {human_bytes(MAX_XML_BYTES)} or {MAX_XML_TAGS:,} tags", "error", "xml", ALL_EU, "—",
       f"The XML is larger than {MAX_XML_BYTES:,} bytes ({human_bytes(MAX_XML_BYTES)}), or has more than {MAX_XML_TAGS:,} markup tags (a validation-memory guard, checked before parsing). Real B2B invoices are typically 5–60 KB; official test invoices with embedded base64 attachments reach about 3.3 MB and ~200 tags.",
       "Move embedded attachments (BG-24) out of the XML or validate the invoice without them.",
       "<cac:AdditionalDocumentReference>\n  <cbc:EmbeddedDocumentBinaryObject>JVBERi0x… (6 MB)</cbc:EmbeddedDocumentBinaryObject>",
       "<cac:AdditionalDocumentReference>\n  <cbc:ID>Timesheet-2026-01</cbc:ID>\n  <cac:Attachment><cac:ExternalReference><cbc:URI>https://…</cbc:URI></cac:ExternalReference></cac:Attachment>"),
    _R("XML-SIZE-02", f"Invoice must not exceed {MAX_INVOICE_LINES:,} lines", "error", "xml", ALL_EU, "BG-25",
       f"The document has more than {MAX_INVOICE_LINES:,} invoice lines (UBL InvoiceLine / CreditNoteLine, CII IncludedSupplyChainTradeLineItem, KSeF FaWiersz, Facturae InvoiceLine). Validation memory grows with the number of lines, so this guard is checked before parsing. Typical B2B invoices carry 1–200 lines.",
       f"Split the billing run into several invoices of at most {MAX_INVOICE_LINES:,} lines, or aggregate repeated items into one line with a quantity.",
       "<cac:InvoiceLine><cbc:ID>1</cbc:ID>…</cac:InvoiceLine>\n…\n<cac:InvoiceLine><cbc:ID>9594</cbc:ID>…</cac:InvoiceLine>",
       "<cac:InvoiceLine>\n  <cbc:ID>1</cbc:ID>\n  <cbc:InvoicedQuantity unitCode=\"C62\">9594</cbc:InvoicedQuantity>\n  …\n</cac:InvoiceLine>"),
    _R("XML-SIZE-03", "Official validation must finish within its memory and time budget", "error", "xml", ALL_EU, "—",
       f"The document is within the size limits, but the official XSD + Schematron run needed more than the {ENGINE_HEAP_MB} MiB of memory or the {ENGINE_TIMEOUT_S:g} seconds one document may use. This happens when thousands of elements each break many rules, or when very many VAT breakdown rows meet very many lines. The run is stopped and no verdict is given.",
       "Fix the error that repeats on every line first (validate a copy with a few lines to see it), or split the invoice into smaller documents.",
       "<cac:InvoiceLine/>\n<cac:InvoiceLine/>\n… (1,700 lines that each break a dozen rules)",
       "<cac:InvoiceLine>\n  <cbc:ID>1</cbc:ID>\n  <cbc:InvoicedQuantity unitCode=\"C62\">1</cbc:InvoicedQuantity>\n  …\n</cac:InvoiceLine>"),
    _R("XML-FMT-01", "Root element must be a supported e-invoice syntax", "error", "xml", ALL_EU, "—",
       "The root element is not UBL Invoice-2/CreditNote-2, CII CrossIndustryInvoice:100, KSeF FA(2) Faktura, Facturae or a Veri*factu RegistroFacturacionAlta.",
       "Check the root element name and its namespace URI; a typo in the namespace makes the document unrecognisable.",
       '<Invoice xmlns="urn:oasis:names:specification:ubl:schema:xsd:Invoice-3">',
       '<Invoice xmlns="urn:oasis:names:specification:ubl:schema:xsd:Invoice-2">'),
    _R("PROFILE-01", "Requested profile must match the document syntax", "error", "xml", ALL_EU, "—",
       "A profile was forced (for example profile=ksef) but the uploaded document uses a different syntax family.",
       "Use profile=auto or send the document type that matches the requested profile.",
       '{"profile": "ksef", "xml": "<Invoice xmlns=\\"urn:oasis:…:Invoice-2\\">…"}',
       '{"profile": "auto", "xml": "<Invoice xmlns=\\"urn:oasis:…:Invoice-2\\">…"}'),
    _R("XSD-01", "Structure must conform to the official XML Schema", "error", "structure", ALL_EU, "—",
       "The bundled official XSD (UBL 2.1, CII D16B, the Factur-X / ZUGFeRD profile schemas, KSeF FA(2)/FA(3), Facturae 3.2.x or AEAT Veri*factu) rejected the document's structure: an unknown element, an element in the wrong order, a missing mandatory element, or a document libxml2 refused to parse within its safety limits (e.g. nesting deeper than 256 levels).",
       "Read the XPath and line in the issue, then move, rename or add the element exactly as the schema sequence requires.",
       "<cac:AccountingSupplierParty>…</cac:AccountingSupplierParty>\n<cbc:IssueDate>2026-02-12</cbc:IssueDate>   <!-- after the parties -->",
       "<cbc:IssueDate>2026-02-12</cbc:IssueDate>\n…\n<cac:AccountingSupplierParty>…</cac:AccountingSupplierParty>"),
    _R("XSD-02", "Values must be allowed by the official schema type", "error", "structure", ALL_EU, "—",
       "A value violates its schema datatype or facet: an enumeration (KSeF VAT rate P_12, Facturae code lists), a pattern, a length or an xs:date / xs:decimal lexical form.",
       "Use one of the values the schema enumerates, in the lexical form it requires.",
       "<P_12>99</P_12>", "<P_12>23</P_12>"),
    _R("XSD-03", "Vendor extensions are reported but not validated", "warning", "structure", (FE,), "—",
       "A Facturae <Extensions> block uses a vendor schema that is not part of the official format bundle, so its content cannot be validated. Everything outside the extension was validated.",
       "Nothing to fix if your receiver expects the extension; otherwise remove it.",
       "<Extensions><VendorExt xmlns=\"urn:vendor\">…</VendorExt></Extensions>", "<!-- no Extensions block -->"),
    _R("PDF-SIZE-01", f"PDF upload must not exceed {human_bytes(MAX_PDF_BYTES)}", "error", "xml", (XR, ZF, FX), "—",
       f"The uploaded Factur-X / ZUGFeRD PDF is larger than {human_bytes(MAX_PDF_BYTES)} ({MAX_PDF_BYTES:,} bytes). Hybrid invoices are usually 30–400 KB; very large files typically carry scanned images or unoptimised fonts.",
       "Re-export the PDF/A-3 with subsetted fonts and compressed images, or validate the embedded XML directly via POST /api/v1/validate.",
       "invoice-scan.pdf  (11.4 MB, 300 dpi page images)",
       "invoice.pdf  (180 KB, PDF/A-3b, subsetted fonts)"),
    _R("PDF-FMT-01", "File must be a readable, unencrypted PDF", "error", "xml", (XR, ZF, FX), "—",
       "The upload has no %PDF- header, is encrypted, uses an unsupported stream filter for the XML attachment, or its cross-reference structure is too damaged to read safely.",
       "Export a PDF/A-3 file without password protection (PDF/A forbids encryption) and store the XML attachment with FlateDecode or no filter.",
       "%PDF-1.7\n/Encrypt 12 0 R   % password-protected export",
       "%PDF-1.7\n% PDF/A-3b, no /Encrypt, /AF [ 9 0 R ]"),
    _R("PDF-XML-01", "PDF must embed the invoice XML attachment", "error", "xml", (XR, ZF, FX), "—",
       "No embedded file named factur-x.xml, zugferd-invoice.xml, ZUGFeRD-invoice.xml, xrechnung.xml or order-x.xml — and no other .xml attachment — was found in /Names/EmbeddedFiles or the catalog /AF array. A plain PDF is a picture of an invoice, not an e-invoice.",
       "Generate the hybrid with a Factur-X / ZUGFeRD library that embeds the CII XML as an associated file (/AFRelationship /Alternative or /Data).",
       "/Names << /EmbeddedFiles << /Names [ ] >> >>   % visual PDF only",
       "/Names << /EmbeddedFiles << /Names [ (factur-x.xml) 9 0 R ] >> >>\n/AF [ 9 0 R ]   % /AFRelationship /Alternative"),
    _R("PDF-XML-02", "Hybrid PDF must embed exactly one CII invoice under a standard name", "error", "xml", (XR, ZF, FX), "—",
       "The XML was found and validated, but the hybrid packaging breaks Factur-X 1.0 / ZUGFeRD 2.x: the attachment is not named factur-x.xml, zugferd-invoice.xml or xrechnung.xml (receivers will not find it), the PDF carries more than one invoice XML (which one is binding?), or the embedded XML is UBL instead of UN/CEFACT CII.",
       "Regenerate the PDF with a Factur-X / ZUGFeRD library: one CII attachment named factur-x.xml (ZUGFeRD 2.1+ / Factur-X) or zugferd-invoice.xml (ZUGFeRD 2.0). Send UBL invoices as plain XML.",
       "/Names [ (factur-y.xml) 9 0 R ]   % or two invoice XMLs, or <Invoice xmlns=\"…UBL…\">",
       "/Names [ (factur-x.xml) 9 0 R ]\n/AF [ 9 0 R ]   % one CII rsm:CrossIndustryInvoice"),
    _R("PDF-BOMB-01", "Embedded XML must stay within decompression limits", "error", "xml", (XR, ZF, FX), "—",
       "The embedded XML expands past 1 MB, or past 25× the PDF size once above 256 KB, or the PDF breaks another structural safety limit. This is how compression bombs hide gigabytes in a few kilobytes.",
       "Embed only the invoice XML (typically 5–60 KB). Move supporting documents into separate attachments or out of the invoice.",
       "factur-x.xml  /FlateDecode  4 KB → 900 MB of whitespace",
       "factur-x.xml  /FlateDecode  6 KB → 38 KB CII invoice"),
    _R("PDF-TIME-01", "PDF parsing must finish within the time budget", "error", "xml", (XR, ZF, FX), "—",
       "Reading the PDF structure took longer than the 5-second budget, so the isolated parser process was terminated. Usually caused by a deliberately malformed or extremely fragmented file.",
       "Re-save the PDF with a standard producer (linearised or with a clean cross-reference table) and upload it again.",
       "xref rebuilt from 180,000 broken object headers",
       "single clean xref table · 40 objects"),

    # ------------------------------------------------------------------ structure (EN 16931)
    _R("BR-01", "Specification identifier (BT-24) is mandatory", "error", "structure", (EN, XR, ZF, FX), "BT-24",
       "The invoice has no CustomizationID (UBL) or GuidelineSpecifiedDocumentContextParameter/ID (CII), so the receiver cannot tell which rule set applies.",
       "Add the specification identifier of the profile you implement.",
       "<cbc:UBLVersionID>2.1</cbc:UBLVersionID>\n<cbc:ID>INV-1001</cbc:ID>",
       "<cbc:CustomizationID>urn:cen.eu:en16931:2017</cbc:CustomizationID>\n<cbc:ID>INV-1001</cbc:ID>"),
    _R("BR-02", "Invoice number (BT-1) is mandatory", "error", "structure", (EN, XR, ZF, FX), "BT-1",
       "The document-level ID element is missing or empty.",
       "Add the unique sequential invoice number issued by the seller.",
       "<cbc:ID></cbc:ID>", "<cbc:ID>INV-2026-0042</cbc:ID>"),
    _R("BR-03", "Invoice issue date (BT-2) is mandatory", "error", "structure", (EN, XR, ZF, FX), "BT-2",
       "No IssueDate (UBL) or IssueDateTime/DateTimeString (CII) was found.",
       "Add the issue date.",
       "<cbc:ID>INV-2026-0042</cbc:ID>\n<cbc:InvoiceTypeCode>380</cbc:InvoiceTypeCode>",
       "<cbc:ID>INV-2026-0042</cbc:ID>\n<cbc:IssueDate>2026-01-15</cbc:IssueDate>\n<cbc:InvoiceTypeCode>380</cbc:InvoiceTypeCode>"),
    _R("FMT-DATE-01", "Dates must be real ISO calendar dates", "error", "structure", (EN, XR, ZF, FX, KS), "BT-2",
       "A date is not in the syntax-required format (UBL/KSeF: YYYY-MM-DD, CII format 102: YYYYMMDD) or does not exist (2026-02-30). A time-zone suffix, as in 2026-01-15Z or 2026-01-15+01:00, is valid xs:date and accepted in UBL and KSeF.",
       "Write dates as YYYY-MM-DD in UBL and KSeF, and as YYYYMMDD with format=\"102\" in CII.",
       "<cbc:IssueDate>15.01.2026</cbc:IssueDate>", "<cbc:IssueDate>2026-01-15</cbc:IssueDate>"),
    _R("BR-04", "Invoice type code (BT-3) must be a valid UNTDID 1001 code", "error", "structure", (EN, XR, ZF, FX), "BT-3",
       "The type code is missing or not one of the EN 16931 subset (380 invoice, 381 credit note, 384 corrected, 389 self-billed, 751, 326, 386, 875–877 …).",
       "Use 380 for a commercial invoice or 381 for a credit note.",
       "<cbc:InvoiceTypeCode>INV</cbc:InvoiceTypeCode>", "<cbc:InvoiceTypeCode>380</cbc:InvoiceTypeCode>"),
    _R("BR-05", "Invoice currency (BT-5) must be an ISO 4217 code", "error", "structure", (EN, XR, ZF, FX, KS), "BT-5",
       "DocumentCurrencyCode / InvoiceCurrencyCode / KodWaluty is missing or not an ISO 4217 alpha-3 code.",
       "Use the three-letter ISO 4217 code, e.g. EUR, PLN, SEK.",
       "<cbc:DocumentCurrencyCode>€</cbc:DocumentCurrencyCode>", "<cbc:DocumentCurrencyCode>EUR</cbc:DocumentCurrencyCode>"),
    _R("BR-06", "Seller name (BT-27) is mandatory", "error", "structure", (EN, XR, ZF, FX, KS, FE, VF), "BT-27",
       "The seller party has no registration or trading name.",
       "Add the seller's legal registration name.",
       "<cac:PartyLegalEntity>\n  <cbc:CompanyID>HRB 12345</cbc:CompanyID>\n</cac:PartyLegalEntity>",
       "<cac:PartyLegalEntity>\n  <cbc:RegistrationName>Nordlicht Maschinenbau GmbH</cbc:RegistrationName>\n  <cbc:CompanyID>HRB 12345</cbc:CompanyID>\n</cac:PartyLegalEntity>"),
    _R("BR-07", "Buyer name (BT-44) is mandatory", "error", "structure", (EN, XR, ZF, FX, KS, FE, VF), "BT-44",
       "The buyer party has no registration name.",
       "Add the buyer's legal registration name.",
       "<cac:AccountingCustomerParty><cac:Party>\n  <cac:PartyLegalEntity/>",
       "<cac:AccountingCustomerParty><cac:Party>\n  <cac:PartyLegalEntity>\n    <cbc:RegistrationName>Stadtwerke Beispiel AöR</cbc:RegistrationName>\n  </cac:PartyLegalEntity>"),
    _R("BR-CO-26", "Seller VAT ID, legal ID or identifier must be present", "error", "structure", (EN, XR, ZF, FX), "BT-29 / BT-30 / BT-31",
       "None of Seller identifier (BT-29), Seller legal registration identifier (BT-30) or Seller VAT identifier (BT-31) is present, so the buyer cannot identify the supplier automatically.",
       "Add the seller VAT identifier under PartyTaxScheme (UBL) or SpecifiedTaxRegistration schemeID=\"VA\" (CII).",
       "<cac:PartyTaxScheme>\n  <cac:TaxScheme><cbc:ID>VAT</cbc:ID></cac:TaxScheme>\n</cac:PartyTaxScheme>",
       "<cac:PartyTaxScheme>\n  <cbc:CompanyID>DE812345673</cbc:CompanyID>\n  <cac:TaxScheme><cbc:ID>VAT</cbc:ID></cac:TaxScheme>\n</cac:PartyTaxScheme>"),
    _R("BR-16", "An invoice must have at least one line", "error", "structure", (EN, XR, ZF, FX, KS, FE), "BG-25",
       "No InvoiceLine / IncludedSupplyChainTradeLineItem / FaWiersz / InvoiceLine element was found.",
       "Add at least one invoice line with quantity, net price and line net amount.",
       "</cac:LegalMonetaryTotal>\n</Invoice>",
       "</cac:LegalMonetaryTotal>\n<cac:InvoiceLine>\n  <cbc:ID>1</cbc:ID>\n  <cbc:InvoicedQuantity unitCode=\"H87\">10</cbc:InvoicedQuantity>\n  <cbc:LineExtensionAmount currencyID=\"EUR\">1250.00</cbc:LineExtensionAmount>\n  …\n</cac:InvoiceLine>\n</Invoice>"),
    _R("BR-49", "A payment instruction must carry a payment means type code (BT-81)", "error", "structure", (EN, XR, ZF, FX), "BT-81",
       "A payment instruction (BG-16: PaymentMeans / SpecifiedTradeSettlementPaymentMeans with credit transfer, direct debit or card data) is present but has no UNTDID 4461 type code (30 credit transfer, 58 SEPA credit transfer, 59 SEPA direct debit …). EN 16931 does not require payment instructions, so an invoice without them passes this rule.",
       "Add a payment instruction with a type code; use 58 for a SEPA credit transfer.",
       "<cac:PaymentMeans>\n  <cac:PayeeFinancialAccount>…</cac:PayeeFinancialAccount>\n</cac:PaymentMeans>",
       "<cac:PaymentMeans>\n  <cbc:PaymentMeansCode>58</cbc:PaymentMeansCode>\n  <cac:PayeeFinancialAccount>…</cac:PayeeFinancialAccount>\n</cac:PaymentMeans>"),
    _R("FMT-DEC-01", "Amounts and quantities must be plain decimal numbers", "error", "structure", ALL_EU, "BT-106…BT-115",
       "An amount, rate or quantity could not be read as a decimal: thousands separators, a decimal comma, a currency symbol or scientific notation.",
       "Use a dot as decimal separator and no grouping characters: 1234.50.",
       "<cbc:PayableAmount currencyID=\"EUR\">1.234,50</cbc:PayableAmount>",
       "<cbc:PayableAmount currencyID=\"EUR\">1234.50</cbc:PayableAmount>"),

    # ------------------------------------------------------------------ math
    _R("CALC-LINE-01", "Line net amount should equal quantity × net price", "warning", "math", (EN, XR, ZF, FX, FE), "BT-131",
       "Invoiced quantity (BT-129) × item net price (BT-146) ÷ base quantity (BT-149), plus line charges minus line allowances, differs from the line net amount by more than 0.01. EN 16931 has no core rule for this product, and prices may be displayed rounded, so this is an advisory warning.",
       "Recompute the line net amount with exact decimals and round half-up to 2 places.",
       "<cbc:InvoicedQuantity unitCode=\"H87\">3</cbc:InvoicedQuantity>\n<cbc:LineExtensionAmount currencyID=\"EUR\">149.00</cbc:LineExtensionAmount>\n<cac:Price><cbc:PriceAmount currencyID=\"EUR\">49.90</cbc:PriceAmount></cac:Price>",
       "<cbc:InvoicedQuantity unitCode=\"H87\">3</cbc:InvoicedQuantity>\n<cbc:LineExtensionAmount currencyID=\"EUR\">149.70</cbc:LineExtensionAmount>\n<cac:Price><cbc:PriceAmount currencyID=\"EUR\">49.90</cbc:PriceAmount></cac:Price>"),
    _R("BR-CO-10", "Sum of line net amounts = BT-106", "error", "math", (EN, XR, ZF, FX), "BT-106",
       "The sum of all invoice line net amounts (BT-131) does not equal 'Sum of Invoice line net amount' (BT-106).",
       "Set LineExtensionAmount (UBL) / LineTotalAmount (CII) to the exact sum of line amounts.",
       "<cbc:LineExtensionAmount currencyID=\"EUR\">1400.00</cbc:LineExtensionAmount>  <!-- lines sum to 1399.70 -->",
       "<cbc:LineExtensionAmount currencyID=\"EUR\">1399.70</cbc:LineExtensionAmount>"),
    _R("BR-CO-13", "Total without VAT = BT-106 − allowances + charges", "error", "math", (EN, XR, ZF, FX), "BT-109",
       "Invoice total amount without VAT (BT-109) does not equal sum of line net amounts (BT-106) − document allowances (BT-107) + document charges (BT-108).",
       "Recompute TaxExclusiveAmount / TaxBasisTotalAmount from BT-106, BT-107 and BT-108.",
       "<cbc:LineExtensionAmount currencyID=\"EUR\">1399.70</cbc:LineExtensionAmount>\n<cbc:TaxExclusiveAmount currencyID=\"EUR\">1300.00</cbc:TaxExclusiveAmount>",
       "<cbc:LineExtensionAmount currencyID=\"EUR\">1399.70</cbc:LineExtensionAmount>\n<cbc:TaxExclusiveAmount currencyID=\"EUR\">1399.70</cbc:TaxExclusiveAmount>"),
    _R("BR-CO-14", "Total VAT = sum of VAT category amounts", "error", "math", (EN, XR, ZF, FX), "BT-110",
       "Invoice total VAT amount (BT-110) does not equal sum of VAT category tax amounts (BT-117).",
       "Make TaxTotal/TaxAmount equal to the sum of the TaxSubtotal amounts.",
       "<cac:TaxTotal>\n  <cbc:TaxAmount currencyID=\"EUR\">266.00</cbc:TaxAmount>\n  <cac:TaxSubtotal>… <cbc:TaxAmount currencyID=\"EUR\">265.94</cbc:TaxAmount>",
       "<cac:TaxTotal>\n  <cbc:TaxAmount currencyID=\"EUR\">265.94</cbc:TaxAmount>\n  <cac:TaxSubtotal>… <cbc:TaxAmount currencyID=\"EUR\">265.94</cbc:TaxAmount>"),
    _R("BR-CO-15", "Total with VAT = total without VAT + total VAT", "error", "math", (EN, XR, ZF, FX), "BT-112",
       "Invoice total amount with VAT (BT-112) does not equal total without VAT (BT-109) + total VAT amount (BT-110). As in the CEN EN 16931 Schematron, the match must be exact after rounding to 2 decimals: an invoice off by 0.01 fails.",
       "Set TaxInclusiveAmount / GrandTotalAmount to BT-109 + BT-110, computed with exact decimals.",
       "<ram:TaxBasisTotalAmount>1151.00</ram:TaxBasisTotalAmount>\n<ram:TaxTotalAmount currencyID=\"EUR\">230.20</ram:TaxTotalAmount>\n<ram:GrandTotalAmount>1318.20</ram:GrandTotalAmount>",
       "<ram:TaxBasisTotalAmount>1151.00</ram:TaxBasisTotalAmount>\n<ram:TaxTotalAmount currencyID=\"EUR\">230.20</ram:TaxTotalAmount>\n<ram:GrandTotalAmount>1381.20</ram:GrandTotalAmount>"),
    _R("BR-CO-16", "Amount due = total with VAT − paid + rounding", "error", "math", (EN, XR, ZF, FX), "BT-115",
       "Amount due for payment (BT-115) does not equal BT-112 − paid amount (BT-113) + rounding amount (BT-114). The match must be exact (no ±0.01 slack), as in the CEN EN 16931 Schematron.",
       "Recompute PayableAmount / DuePayableAmount after prepayments and rounding.",
       "<cbc:TaxInclusiveAmount currencyID=\"EUR\">1665.64</cbc:TaxInclusiveAmount>\n<cbc:PayableAmount currencyID=\"EUR\">1665.00</cbc:PayableAmount>",
       "<cbc:TaxInclusiveAmount currencyID=\"EUR\">1665.64</cbc:TaxInclusiveAmount>\n<cbc:PayableAmount currencyID=\"EUR\">1665.64</cbc:PayableAmount>"),
    _R("BR-S-09", "VAT category amount = taxable base × rate", "error", "math", (EN, XR, ZF, FX), "BT-117",
       "For a VAT breakdown, taxable amount (BT-116) × rate (BT-119) ÷ 100, rounded half-up to 2 decimals, differs from the category tax amount (BT-117) by 1.00 or more — the official EN 16931 tolerance allows per-line rounding differences under 1.00. A 0% category must carry exactly 0.00.",
       "Recompute the category VAT amount from its taxable base and rate.",
       "<cbc:TaxableAmount currencyID=\"EUR\">1399.70</cbc:TaxableAmount>\n<cbc:TaxAmount currencyID=\"EUR\">279.94</cbc:TaxAmount>\n<cbc:Percent>19</cbc:Percent>",
       "<cbc:TaxableAmount currencyID=\"EUR\">1399.70</cbc:TaxableAmount>\n<cbc:TaxAmount currencyID=\"EUR\">265.94</cbc:TaxAmount>\n<cbc:Percent>19</cbc:Percent>"),

    # ------------------------------------------------------------------ identifiers
    _R("BR-CO-09", "VAT identifiers must start with an ISO 3166 country prefix", "error", "identifiers", (EN, XR, ZF, FX), "BT-31 / BT-48",
       "A Seller or Buyer VAT identifier does not begin with a two-letter ISO 3166-1 alpha-2 prefix (Greece uses EL).",
       "Prefix the VAT number with the issuing country code, e.g. DE812345673.",
       "<cbc:CompanyID>812345673</cbc:CompanyID>", "<cbc:CompanyID>DE812345673</cbc:CompanyID>"),
    _R("VAT-FMT-01", "EU VAT ID should match the member-state format and check digit", "warning", "identifiers", (EN, XR, ZF, FX, KS, FE, VF), "BT-31 / BT-48",
       "The VAT identifier does not match the member-state pattern (e.g. DE + 9 digits, FR + 2-char key + SIREN, NL + 9 digits + B + 2 digits) or fails the published check digit (DE MOD 11,10, FR key, PL NIP, IT Luhn, ES NIF). Official EN 16931 validators do not run check digits and test suites use placeholder IDs, so this is a warning: confirm the ID in VIES.",
       "Copy the VAT ID from the VIES record of the party; do not retype it.",
       "<cbc:CompanyID>DE812345674</cbc:CompanyID>", "<cbc:CompanyID>DE812345673</cbc:CompanyID>"),
    _R("IBAN-MOD97", "IBAN should pass the ISO 13616 mod-97 checksum", "warning", "identifiers", ALL_EU, "BT-84",
       "The payment account identifier looks like an IBAN but its length is wrong for the country or the mod-97 remainder is not 1 — a typical single-digit typo. Official validators do not check IBAN digits (test suites use placeholders), so this is a warning; a payment to this account would still bounce.",
       "Re-copy the IBAN from the bank statement. One wrong digit always breaks the checksum.",
       "<ram:IBANID>FR1420041010050500013M02607</ram:IBANID>", "<ram:IBANID>FR1420041010050500013M02606</ram:IBANID>"),
    _R("IBAN-FMT-01", "SEPA credit transfer account should be an IBAN", "warning", "identifiers", ALL_EU, "BT-84",
       "Payment means code 58 (SEPA credit transfer) expects the payee account BT-84 to be an IBAN (EPC SEPA rulebook), but the account field holds text that is not an IBAN at all (for example a domestic account number or a placeholder). The EN 16931 Schematron does not inspect BT-84 and XRechnung's BR-DE-19 is itself a warning, so — like IBAN-MOD97, VAT-FMT-01 and BIC-FMT-01 — this is a warning: the invoice keeps valid: true. Fix it anyway: a payment run will bounce.",
       "Put the payee's IBAN in BT-84. For a non-IBAN account use payment means 30 with ProprietaryID (CII) or a non-SEPA code.",
       "<cbc:PaymentMeansCode>58</cbc:PaymentMeansCode>\n<cac:PayeeFinancialAccount><cbc:ID>1234567890</cbc:ID></cac:PayeeFinancialAccount>",
       "<cbc:PaymentMeansCode>58</cbc:PaymentMeansCode>\n<cac:PayeeFinancialAccount><cbc:ID>DE75512108001245126199</cbc:ID></cac:PayeeFinancialAccount>"),
    _R("BIC-FMT-01", "BIC should be a valid ISO 9362 code", "warning", "identifiers", ALL_EU, "BT-86",
       "The payment service provider identifier is not 8 or 11 characters of the form BBBBCCLL[XXX] with a real ISO country code. Official validators do not check BIC structure, so this is a warning.",
       "Use the 8- or 11-character BIC published by the payee's bank.",
       "<cbc:ID>COBADEF</cbc:ID>", "<cbc:ID>COBADEFFXXX</cbc:ID>"),

    # ------------------------------------------------------------------ XRechnung
    _R("BR-DE-15", "Buyer reference (BT-10) is mandatory in XRechnung", "error", "national", (XR,), "BT-10",
       "XRechnung requires the Buyer reference, which carries the Leitweg-ID for German public buyers.",
       "Add BuyerReference with the Leitweg-ID (or the buyer's order reference for B2B).",
       "<cbc:IssueDate>2026-01-15</cbc:IssueDate>\n<cbc:DocumentCurrencyCode>EUR</cbc:DocumentCurrencyCode>",
       "<cbc:IssueDate>2026-01-15</cbc:IssueDate>\n<cbc:DocumentCurrencyCode>EUR</cbc:DocumentCurrencyCode>\n<cbc:BuyerReference>04011000-1234512345-06</cbc:BuyerReference>"),
    _R("BR-DE-21", "Specification identifier should be the XRechnung URN", "warning", "national", (XR,), "BT-24",
       "The document was validated as XRechnung but BT-24 is not urn:cen.eu:en16931:2017#compliant#urn:xeinkauf.de:kosit:xrechnung_3.0.",
       "Set CustomizationID to the XRechnung 3.0 URN.",
       "<cbc:CustomizationID>urn:cen.eu:en16931:2017</cbc:CustomizationID>",
       "<cbc:CustomizationID>urn:cen.eu:en16931:2017#compliant#urn:xeinkauf.de:kosit:xrechnung_3.0</cbc:CustomizationID>"),
    _R("XR-LEITWEG-01", "Leitweg-ID format and MOD 97-10 check digits", "warning", "national", (XR,), "BT-10",
       "BT-10 looks like a Leitweg-ID (digits and dashes) but is not 'coarse[-fine]-check' or its two check digits fail ISO 7064 MOD 97-10.",
       "Ask the public buyer for its Leitweg-ID; never construct one yourself.",
       "<cbc:BuyerReference>04011000-1234512345-07</cbc:BuyerReference>",
       "<cbc:BuyerReference>04011000-1234512345-06</cbc:BuyerReference>"),
    _R("XR-EADDR-01", "Seller electronic address (BT-34) is mandatory", "error", "national", (XR,), "BT-34",
       "XRechnung 3.0 requires the seller's electronic address with a scheme (EndpointID / URIUniversalCommunication).",
       "Add an EndpointID with schemeID, e.g. EM for e-mail or 0204 for a Leitweg-ID.",
       "<cac:AccountingSupplierParty><cac:Party>\n  <cac:PartyName>…",
       "<cac:AccountingSupplierParty><cac:Party>\n  <cbc:EndpointID schemeID=\"EM\">billing@seller.example</cbc:EndpointID>\n  <cac:PartyName>…"),
    _R("XR-EADDR-02", "Buyer electronic address (BT-49) is mandatory", "error", "national", (XR,), "BT-49",
       "XRechnung 3.0 requires the buyer's electronic address with a scheme.",
       "Add the buyer EndpointID with schemeID.",
       "<cac:AccountingCustomerParty><cac:Party>\n  <cac:PartyName>…",
       "<cac:AccountingCustomerParty><cac:Party>\n  <cbc:EndpointID schemeID=\"0204\">04011000-1234512345-06</cbc:EndpointID>\n  <cac:PartyName>…"),

    # ------------------------------------------------------------------ Factur-X / ZUGFeRD
    _R("FX-PROFILE-01", "Factur-X / ZUGFeRD profile URN must be recognised", "error", "national", (FX, ZF), "BT-24",
       "The CII guideline ID is not one of the Factur-X 1.0 / ZUGFeRD 2.x profiles (MINIMUM, BASIC WL, BASIC, EN 16931, EXTENDED, XRechnung), including the ZUGFeRD 2.0 urn:zugferd.de:2p0:* URNs.",
       "Use the exact profile URN, e.g. urn:cen.eu:en16931:2017 for the EN 16931 (COMFORT) profile.",
       "<ram:ID>urn:factur-x.eu:1p0:en16931</ram:ID>", "<ram:ID>urn:cen.eu:en16931:2017</ram:ID>"),
    _R("FX-SIRET-01", "French SIREN / SIRET should pass the Luhn check", "warning", "national", (FX,), "BT-30",
       "The seller legal registration ID (schemeID 0002 SIREN or 0009 SIRET) is not 9 / 14 digits or fails the Luhn checksum. A warning: official Factur-X validation does not run the checksum and sample files use placeholder SIRETs.",
       "Copy the SIREN/SIRET from the INSEE Sirene register.",
       "<ram:ID schemeID=\"0002\">123456789</ram:ID>", "<ram:ID schemeID=\"0002\">123456782</ram:ID>"),
    _R("FX-BT10-01", "Buyer reference (BT-10) required for PDP / Chorus Pro routing", "error", "national", (FX,), "BT-10",
       "French platforms (PDP, Chorus Pro) route invoices by the buyer's service code or order reference carried in BT-10; without it the invoice is parked or rejected by the receiving platform. Checked only for French Factur-X invoices (seller or buyer in FR, BASIC profile and above), never for German ZUGFeRD or generic EN 16931 / Peppol files.",
       "Add ram:BuyerReference with the buyer's service code or purchase order reference.",
       "<ram:ApplicableHeaderTradeAgreement>\n  <ram:SellerTradeParty>…",
       "<ram:ApplicableHeaderTradeAgreement>\n  <ram:BuyerReference>SERVICE-ACHATS-042</ram:BuyerReference>\n  <ram:SellerTradeParty>…"),

    # ------------------------------------------------------------------ KSeF FA(2)
    _R("KSEF-HDR-01", "Naglowek must declare form FA (2) / FA (3) matching the namespace", "error", "national", (KS,), "Naglowek",
       "KodFormularza is not 'FA' with kodSystemowy=\"FA (2)\" and WariantFormularza 2 (FA(2) namespace), or kodSystemowy=\"FA (3)\" and WariantFormularza 3 (FA(3) namespace, binding since 1 February 2026).",
       "Generate the header exactly as the FA(2) or FA(3) schema requires.",
       "<KodFormularza kodSystemowy=\"FA (1)\" wersjaSchemy=\"1-0E\">FA</KodFormularza>\n<WariantFormularza>1</WariantFormularza>",
       "<KodFormularza kodSystemowy=\"FA (2)\" wersjaSchemy=\"1-0E\">FA</KodFormularza>\n<WariantFormularza>2</WariantFormularza>"),
    _R("KSEF-NIP-01", "Seller NIP (Podmiot1) must pass the mod-11 checksum", "error", "national", (KS,), "Podmiot1/NIP",
       "The seller NIP is not 10 digits or its weighted sum (6,5,7,2,3,4,5,6,7) mod 11 does not equal the 10th digit. The FA XSD does not test this, but the KSeF production environment does and rejects the invoice, so it is an error here.",
       "Copy the NIP from the seller's GUS / VAT whitelist record.",
       "<Podmiot1><DaneIdentyfikacyjne>\n  <NIP>5260314518</NIP>", "<Podmiot1><DaneIdentyfikacyjne>\n  <NIP>5260314519</NIP>"),
    _R("KSEF-NIP-02", "Buyer NIP (Podmiot2) must pass the mod-11 checksum", "error", "national", (KS,), "Podmiot2/NIP",
       "A Polish buyer NIP is present but fails the mod-11 checksum. The KSeF production environment verifies it (the test environment does not), so this is an error, unlike the identifier warnings for other countries.",
       "Verify the buyer NIP in the VAT whitelist before issuing.",
       "<Podmiot2><DaneIdentyfikacyjne>\n  <NIP>7700123413</NIP>", "<Podmiot2><DaneIdentyfikacyjne>\n  <NIP>7700123412</NIP>"),
    _R("KSEF-FA-01", "Fa must carry P_1 date, P_2 number and KodWaluty", "error", "national", (KS,), "Fa",
       "One of the mandatory Fa elements is missing: P_1 (issue date), P_2 (invoice number), KodWaluty (currency) or P_15 (gross total).",
       "Add the missing element in schema order.",
       "<Fa>\n  <KodWaluty>PLN</KodWaluty>\n  <P_1>2026-02-03</P_1>\n  <P_13_1>…",
       "<Fa>\n  <KodWaluty>PLN</KodWaluty>\n  <P_1>2026-02-03</P_1>\n  <P_2>FV/2026/02/0007</P_2>\n  <P_13_1>…"),
    _R("KSEF-VAT-01", "P_14_x VAT = P_13_x net × statutory rate", "error", "national", (KS,), "P_14_1…P_14_3",
       "For the 23% / 8% / 5% buckets, P_14_x differs from P_13_x × rate (rounded half-up) by more than 0.01.",
       "Recompute the VAT amount of each rate bucket from its net base.",
       "<P_13_1>1000.00</P_13_1>\n<P_14_1>203.00</P_14_1>", "<P_13_1>1000.00</P_13_1>\n<P_14_1>230.00</P_14_1>"),
    _R("KSEF-LINE-01", "FaWiersz P_11 = P_8B quantity × P_9A unit net price − P_10 discount", "error", "national", (KS,), "FaWiersz/P_11",
       "A line's net value P_11 differs from P_8B × P_9A − P_10 (line discount, if present) by more than 0.01.",
       "Recompute P_11 for that line.",
       "<P_8B>5</P_8B>\n<P_9A>200.00</P_9A>\n<P_11>900.00</P_11>", "<P_8B>5</P_8B>\n<P_9A>200.00</P_9A>\n<P_11>1000.00</P_11>"),
    _R("KSEF-SUM-01", "P_15 gross total = Σ P_13_x net + Σ P_14_x VAT", "error", "national", (KS,), "P_15",
       "The invoice gross total P_15 does not equal the sum of all net buckets (P_13_x) plus all VAT buckets (P_14_x). Corrections (KOR, KOR_ZAL, KOR_ROZ) carry differences, so a P_15 of 0 is fine without buckets. A KOR with a P_15 but no buckets gets a warning only: it may correct a simplified invoice that never showed them.",
       "Set P_15 to the exact decimal sum of the net and VAT buckets.",
       "<P_13_1>1000.00</P_13_1>\n<P_14_1>230.00</P_14_1>\n<P_15>1320.00</P_15>",
       "<P_13_1>1000.00</P_13_1>\n<P_14_1>230.00</P_14_1>\n<P_15>1230.00</P_15>"),

    # ------------------------------------------------------------------ Spain
    _R("ES-HDR-01", "Facturae / Veri*factu mandatory structure", "error", "national", (FE, VF), "Header",
       "Facturae: FileHeader, Parties and Invoices are required. Veri*factu: IDFactura (IDEmisorFactura, NumSerieFactura, FechaExpedicionFactura), TipoFactura and Desglose are required.",
       "Add the missing block in schema order.",
       "<RegistroFacturacionAlta>\n  <IDFactura>\n    <IDEmisorFactura>B87654323</IDEmisorFactura>\n  </IDFactura>",
       "<RegistroFacturacionAlta>\n  <IDFactura>\n    <IDEmisorFactura>B87654323</IDEmisorFactura>\n    <NumSerieFactura>A-2026-118</NumSerieFactura>\n    <FechaExpedicionFactura>12-02-2026</FechaExpedicionFactura>\n  </IDFactura>"),
    _R("ES-NIF-01", "Seller NIF / CIF / NIE control character", "warning", "national", (FE, VF), "BT-31",
       "The Spanish issuer tax ID is not a valid DNI (8 digits + letter mod 23), NIE (X/Y/Z + 7 digits + letter) or CIF (letter + 7 digits + control). Only checked for Spanish-resident parties (Facturae ResidenceTypeCode R); a warning because official XSD validation does not check control characters.",
       "Copy the NIF from the AEAT census record.",
       "<IDEmisorFactura>B87654324</IDEmisorFactura>", "<IDEmisorFactura>B87654323</IDEmisorFactura>"),
    _R("ES-NIF-02", "Buyer NIF / CIF / NIE control character", "warning", "national", (FE, VF), "BT-48",
       "A Spanish buyer tax ID is present but its control character is wrong. A warning because official XSD validation does not check control characters.",
       "Verify the recipient NIF before issuing.",
       "<NIF>12345678A</NIF>", "<NIF>12345678Z</NIF>"),
    _R("ES-DATE-01", "Spanish dates must be valid (Veri*factu DD-MM-YYYY)", "error", "national", (FE, VF), "BT-2",
       "Veri*factu FechaExpedicionFactura must be DD-MM-YYYY; Facturae IssueDate must be YYYY-MM-DD. The value is malformed or not a real date.",
       "Use the date format required by the schema you send.",
       "<FechaExpedicionFactura>2026-02-12</FechaExpedicionFactura>", "<FechaExpedicionFactura>12-02-2026</FechaExpedicionFactura>"),
    _R("ES-VAT-01", "IVA cuota = base imponible × tipo", "error", "national", (FE, VF), "BT-117",
       "In a tax breakdown, the tax amount (CuotaRepercutida / TaxAmount) differs from base × rate ÷ 100 by more than 0.01.",
       "Recompute the cuota from its base and rate.",
       "<TipoImpositivo>21.00</TipoImpositivo>\n<BaseImponibleOImporteNoSujeto>800.00</BaseImponibleOImporteNoSujeto>\n<CuotaRepercutida>186.00</CuotaRepercutida>",
       "<TipoImpositivo>21.00</TipoImpositivo>\n<BaseImponibleOImporteNoSujeto>800.00</BaseImponibleOImporteNoSujeto>\n<CuotaRepercutida>168.00</CuotaRepercutida>"),
    _R("ES-SUM-01", "Spanish invoice totals must add up", "error", "national", (FE, VF), "BT-112",
       "Veri*factu: CuotaTotal does not equal Σ CuotaRepercutida or ImporteTotal does not equal Σ BaseImponibleOimporteNoSujeto + Σ cuotas. Facturae: TotalTaxOutputs does not equal Σ tax amounts + Σ equivalence surcharge (recargo de equivalencia), or InvoiceTotal does not equal TotalGrossAmountBeforeTaxes + TotalTaxOutputs − TotalTaxesWithheld. Not compared: Veri*factu records with ClaveRegimen 03, 05, 06, 08 or 09, where AEAT itself skips the check because the totals may hold amounts outside the breakdown. A warning only: a Facturae that deducts the withheld tax in TotalOutstandingAmount instead of InvoiceTotal.",
       "Recompute the totals with exact decimals.",
       "<CuotaTotal>168.00</CuotaTotal>\n<ImporteTotal>986.00</ImporteTotal>", "<CuotaTotal>168.00</CuotaTotal>\n<ImporteTotal>968.00</ImporteTotal>"),
    _R("VF-HASH-01", "Veri*factu Huella should be a SHA-256 hex digest", "warning", "national", (VF,), "Huella",
       "The record has no Huella or it is not 64 hexadecimal characters, so the hash chain (Encadenamiento) cannot be verified.",
       "Compute the SHA-256 fingerprint over the AEAT-defined field concatenation and send it in upper-case hex.",
       "<TipoHuella>01</TipoHuella>\n<Huella>abc123</Huella>",
       "<TipoHuella>01</TipoHuella>\n<Huella>3C464DAF61ACB827C65FDA19F352A4E3BDC2C640E9E9FC4CC058073F38F12F60</Huella>"),
    _R("VF-HASH-02", "Veri*factu Huella must match the record's AEAT chain hash", "error", "national", (VF,), "Huella",
       "The 64-hex Huella is a degenerate placeholder (e.g. all zeros) or differs from the SHA-256 that AEAT defines over IDEmisorFactura, NumSerieFactura, FechaExpedicionFactura, TipoFactura, CuotaTotal, ImporteTotal, the previous record's Huella and FechaHoraHusoGenRegistro — so a field was changed after the hash was computed.",
       "Recompute the Huella from the final field values: SHA-256 over 'IDEmisorFactura=…&NumSerieFactura=…&…&FechaHoraHusoGenRegistro=…' (UTF-8), upper-case hex.",
       "<ImporteTotal>986.00</ImporteTotal>   <!-- edited after hashing -->\n<Huella>0000000000000000000000000000000000000000000000000000000000000000</Huella>",
       "<ImporteTotal>968.00</ImporteTotal>\n<Huella><!-- SHA-256 of the AEAT field string, upper-case hex --></Huella>"),
)

RULES_BY_ID: dict[str, Rule] = {rule.id: rule for rule in RULES}


def get_rule(rule_id: str) -> Rule | None:
    return RULES_BY_ID.get(rule_id.upper())


def rules_by_cluster() -> dict[str, list[Rule]]:
    grouped: dict[str, list[Rule]] = {key: [] for key in CLUSTERS}
    for rule in RULES:
        grouped[rule.cluster].append(rule)
    return grouped
