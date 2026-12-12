"""Country e-invoicing mandate hubs (pSEO). Facts reviewed December 2026 — informational, not legal advice.

Every rule ID listed here must exist in `app.rules.RULES_BY_ID` (asserted by the test-suite) so each hub links
straight into the rule reference.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

LAST_REVIEWED = "December 2026"


@dataclass(frozen=True)
class Milestone:
    when: date | None  # None → date depends on a pending regulation
    label: str  # short date label shown in mono
    title: str
    scope: str


@dataclass(frozen=True)
class FormatSpec:
    name: str
    syntax: str
    note: str
    validated: bool = True


@dataclass(frozen=True)
class Mandate:
    slug: str
    country: str
    code: str
    title: str  # <title> / H1
    h1: str
    lede: str
    description: str
    regime: str
    channel: str
    legal_basis: str
    milestones: tuple[Milestone, ...]
    formats: tuple[FormatSpec, ...]
    rule_ids: tuple[str, ...]
    profile: str
    sample: str | None
    pdf: bool = False
    watch: tuple[str, ...] = field(default_factory=tuple)

    def timeline(self, today: date | None = None) -> list[dict[str, object]]:
        """Milestones with a server-computed state: done / next / upcoming / pending."""
        today = today or date.today()
        out: list[dict[str, object]] = []
        # Milestones that share the next date are all "next".
        next_date = min((m.when for m in self.milestones if m.when and m.when > today), default=None)
        for m in self.milestones:
            if m.when is None:
                state = "pending"
            elif m.when <= today:
                state = "done"
            elif m.when == next_date:
                state = "next"
            else:
                state = "upcoming"
            out.append({"m": m, "state": state})
        return out

    def next_milestone(self, today: date | None = None) -> Milestone | None:
        for item in self.timeline(today):
            if item["state"] in ("next", "pending"):
                return item["m"]  # type: ignore[return-value]
        return None


MANDATES: dict[str, Mandate] = {
    m.slug: m
    for m in (
        Mandate(
            slug="germany-xrechnung",
            country="Germany",
            code="DE",
            title="Germany B2B e-invoicing mandate 2025–2028: XRechnung 3.0 & ZUGFeRD 2.x",
            h1="Germany: XRechnung & ZUGFeRD mandate",
            lede="Receive since 2025, issue by 2027–2028. EN 16931 formats only.",
            description="German B2B e-invoicing timeline 2025–2028, accepted formats (XRechnung 3.0, ZUGFeRD 2.x), BR-DE rules and a validation API.",
            regime="Post-audit · no clearance",
            channel="Any channel: e-mail, Peppol, EDI",
            legal_basis="§ 14 UStG (Wachstumschancengesetz) · BMF letter 15 Oct 2024",
            milestones=(
                Milestone(date(2020, 11, 27), "27 Nov 2020", "B2G XRechnung", "Federal public buyers require XRechnung with a Leitweg-ID (BT-10)."),
                Milestone(date(2025, 1, 1), "1 Jan 2025", "Receiving obligation", "Every domestic B2B business must be able to receive EN 16931 e-invoices."),
                Milestone(date(2027, 1, 1), "1 Jan 2027", "Issuing · turnover > €800k", "Suppliers above €800,000 prior-year turnover must issue e-invoices."),
                Milestone(date(2028, 1, 1), "1 Jan 2028", "Issuing · everyone", "All domestic B2B invoices must be EN 16931 e-invoices; legacy EDI must comply."),
            ),
            formats=(
                FormatSpec("XRechnung 3.0", "UBL 2.1 or CII", "Default for B2G; BT-10 buyer reference mandatory."),
                FormatSpec("ZUGFeRD 2.x", "PDF/A-3 + CII", "EN 16931, EXTENDED and XRECHNUNG profiles qualify. MINIMUM and BASIC WL do not."),
                FormatSpec("Peppol BIS 3.0", "UBL 2.1", "EN 16931-compliant, accepted for B2B."),
            ),
            rule_ids=("BR-DE-15", "BR-DE-21", "XR-LEITWEG-01", "XR-EADDR-01", "XR-EADDR-02", "FX-PROFILE-01", "BR-CO-15", "PDF-XML-01"),
            profile="xrechnung",
            sample="xrechnung-valid",
            pdf=True,
            watch=("Paper and plain PDF stay allowed for issuing until the 2027/2028 deadlines.",
                   "Small businesses (≤ €800k) keep transition rights until 31 Dec 2027."),
        ),
        Mandate(
            slug="france-factur-x",
            country="France",
            code="FR",
            title="France B2B e-invoicing mandate 2026–2027: Factur-X, UBL & CII via approved platforms",
            h1="France: Factur-X B2B mandate 2026–2027",
            lede="Receive from September 2026. Issue by 2026 or 2027, by company size.",
            description="French e-invoicing and e-reporting reform: 2026–2027 timeline, Factur-X / UBL / CII formats, approved platforms (PA, ex-PDP) and validation rules.",
            regime="Y-model · approved platforms + e-reporting",
            channel="Plateformes Agréées (ex-PDP) · PPF directory",
            legal_basis="CGI art. 289 bis · Finance Act 2024 art. 91, as amended",
            milestones=(
                Milestone(date(2020, 1, 1), "1 Jan 2020", "B2G via Chorus Pro", "All suppliers invoice the public sector electronically through Chorus Pro."),
                Milestone(date(2026, 9, 1), "1 Sep 2026", "Receive · large & mid-size issue", "Every business must receive e-invoices; large and mid-sized companies must issue and e-report."),
                Milestone(date(2027, 9, 1), "1 Sep 2027", "SMEs & micro issue", "Small, medium and micro-enterprises must issue e-invoices and e-report."),
            ),
            formats=(
                FormatSpec("Factur-X", "PDF/A-3 + CII", "Hybrid invoice; EN 16931 profile or higher for the mandate."),
                FormatSpec("UBL 2.1", "XML", "Part of the mandatory base set of three formats."),
                FormatSpec("UN/CEFACT CII", "XML", "Part of the mandatory base set of three formats."),
            ),
            rule_ids=("FX-PROFILE-01", "FX-SIRET-01", "FX-BT10-01", "BR-CO-26", "BR-S-09", "BR-CO-15", "VAT-FMT-01", "PDF-XML-01"),
            profile="facturx",
            sample="facturx-broken",
            pdf=True,
            watch=("New mandatory mentions: SIREN of both parties, delivery address, goods/services category.",
                   "B2C and cross-border sales are covered by e-reporting, not e-invoicing."),
        ),
        Mandate(
            slug="poland-ksef",
            country="Poland",
            code="PL",
            title="Poland KSeF mandatory e-invoicing 2026–2027: FA(2) and FA(3) structured invoices",
            h1="Poland: KSeF structured invoices 2026–2027",
            lede="Clearance through the national KSeF platform. Mandatory for most taxpayers since 2026, and for the smallest from 1 January 2027.",
            description="Polish KSeF mandate 2026–2027: phased dates, FA(2)/FA(3) structured XML, NIP mod-11 and P_13/P_14/P_15 rules, plus a validation API.",
            regime="Clearance · KSeF assigns the invoice number",
            channel="KSeF API (Ministry of Finance)",
            legal_basis="Polish VAT Act, KSeF amendments 2023 & 2025",
            milestones=(
                Milestone(date(2023, 9, 1), "1 Sep 2023", "FA(2) voluntary", "FA(2) logical structure available for voluntary KSeF invoicing."),
                Milestone(date(2026, 2, 1), "1 Feb 2026", "Large taxpayers", "Mandatory issuing for 2024 sales above PLN 200 million including VAT; all must receive via KSeF."),
                Milestone(date(2026, 4, 1), "1 Apr 2026", "Everyone except the smallest", "Mandatory issuing for all other taxpayers, except those whose invoiced sales do not exceed PLN 10,000 gross a month."),
                Milestone(date(2027, 1, 1), "1 Jan 2027", "Smallest taxpayers & cash registers", "Mandatory issuing for taxpayers with invoiced sales up to PLN 10,000 gross a month. Also covers invoices issued from cash registers and receipts up to PLN 450 with the buyer's NIP."),
            ),
            formats=(
                FormatSpec("FA(3)", "KSeF XML", "Schema required for the 2026 mandate. Validated here against the official FA(3) XSD, plus NIP, VAT, line and total arithmetic."),
                FormatSpec("FA(2)", "KSeF XML", "Previous schema; validated here against the official FA(2) XSD, plus NIP, VAT, line and total arithmetic."),
                FormatSpec("Offline / QR", "PDF visualisation", "Paper copies carry KSeF verification QR codes. Not checked here.", validated=False),
            ),
            rule_ids=("KSEF-HDR-01", "KSEF-NIP-01", "KSEF-NIP-02", "KSEF-FA-01", "KSEF-VAT-01", "KSEF-LINE-01", "KSEF-SUM-01"),
            profile="ksef",
            sample="ksef-broken",
            watch=("Fines: the start date in current law is 1 Jan 2027. Parliament has passed a bill extending the penalty-free period to the end of 2027. The bill went to the President on 27 Nov 2026 and was not yet in Dziennik Ustaw on 12 Dec 2026. The duty to use KSeF does not move.",
                   "NIP mod-11, VAT and total rules apply unchanged to FA(3).",
                   "An invoice outside KSeF is not a valid VAT invoice once the mandate applies."),
        ),
        Mandate(
            slug="spain-verifactu",
            country="Spain",
            code="ES",
            title="Spain Veri*factu & Facturae: Ley Crea y Crece B2B e-invoicing compliance",
            h1="Spain: Veri*factu & Facturae compliance",
            lede="B2B e-invoicing is mandatory from 6 October 2027 above €8 million turnover, and from 6 October 2028 for everyone else. Veri*factu software must be ready before 6 October 2028.",
            description="Spanish e-invoicing: Veri*factu RRSIF deadlines, Facturae 3.2.x, Ley Crea y Crece B2B timeline, NIF/CIF and Huella rules with a validation API.",
            regime="Real-time records (Veri*factu) + B2B e-invoice",
            channel="AEAT Veri*factu · FACe (B2G)",
            legal_basis="Ley 18/2022 Crea y Crece · RD 238/2026 · Orden HAC/1028/2026 · RD 1007/2023, as amended by RDL 43/2026",
            milestones=(
                Milestone(date(2015, 1, 15), "15 Jan 2015", "B2G Facturae via FACe", "Suppliers to public bodies send Facturae through FACe."),
                Milestone(date(2025, 7, 29), "29 Jul 2025", "Software compliance", "Billing software sold in Spain must meet the RRSIF requirements."),
                Milestone(date(2027, 10, 6), "6 Oct 2027", "B2B e-invoice · turnover > €8M", "Businesses with turnover above €8 million in the previous calendar year must exchange structured B2B e-invoices."),
                Milestone(date(2028, 10, 6), "6 Oct 2028", "B2B e-invoice · everyone else", "All other businesses and professionals must exchange structured B2B e-invoices."),
                Milestone(date(2028, 10, 6), "6 Oct 2028", "Veri*factu · all taxpayers in scope", "Invoicing software in use must meet RD 1007/2023 before this date. One deadline for companies and the self-employed."),
            ),
            formats=(
                FormatSpec("Facturae 3.2.x", "XML", "Mandatory for B2G. For B2B, RD 238/2026 (art. 7) accepts CII, UBL, EDIFACT and Facturae, on the EN 16931 data model."),
                FormatSpec("Veri*factu RegistroAlta", "AEAT XML", "Chained SHA-256 Huella per record; QR code on the invoice."),
                FormatSpec("TicketBAI", "Regional XML", "Basque Country regimes, outside Veri*factu. Not checked here.", validated=False),
            ),
            rule_ids=("ES-HDR-01", "ES-NIF-01", "ES-NIF-02", "ES-DATE-01", "ES-VAT-01", "ES-SUM-01", "VF-HASH-01"),
            profile="verifactu",
            sample=None,
            watch=("The Veri*factu date was set by Real Decreto-ley 43/2026. The decree is in force but still awaits the vote in Congress (checked 12 Dec 2026).",
                   "SII filers are exempt from Veri*factu.",
                   "Veri*factu dates in Spanish records use DD-MM-YYYY."),
        ),
    )
}


def get_mandate(slug: str) -> Mandate | None:
    return MANDATES.get(slug)
