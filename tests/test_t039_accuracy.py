"""T-039 regression tests: field-benchmark accuracy fixes (2026-12-09 benchmark, fixes 3-7) and honest copy.

Each test names the benchmark finding it pins down. Fixtures are synthetic and built from the shipped samples.
"""

from __future__ import annotations

import hashlib
import re

import pytest

from app.main import MAX_REQUEST_BODY_BYTES, PROXY_BODY_CAP_BYTES
from app.pdf_extract import MAX_EMBEDDED_XML_BYTES, MAX_PDF_BYTES
from app.rules import RULES_BY_ID
from app.samples import FACTURX_BROKEN, KSEF_BROKEN, XRECHNUNG_VALID
from app.validator import MAX_XML_BYTES, MAX_XML_TAGS, validate_document, verifactu_alta_hash_input
from tests.conftest import FACTURAE_VALID, VERIFACTU_VALID
from tests.pdf_fixtures import FACTURX_VALID, XXE_CII, make_pdf


def ids(result, key="errors"):
    return sorted(i["rule_id"] for i in result[key])


def run(xml, profile="auto"):
    status, result = validate_document(xml, profile)
    assert status == 200, result["errors"]
    return result


# ---------------------------------------------------------------- severities (fix 3)


@pytest.mark.parametrize("rule_id", ["VAT-FMT-01", "IBAN-MOD97", "BIC-FMT-01", "ES-NIF-01", "ES-NIF-02", "CALC-LINE-01", "FX-SIRET-01"])
def test_checksum_and_line_rules_are_warnings(rule_id):
    assert RULES_BY_ID[rule_id].severity == "warning"


@pytest.mark.parametrize("rule_id", ["VF-HASH-02", "PDF-XML-02", "BR-CO-15", "BR-CO-16", "BR-S-09", "ES-SUM-01"])
def test_new_and_arithmetic_rules_are_errors(rule_id):
    assert RULES_BY_ID[rule_id].severity == "error"


def test_placeholder_ids_from_official_suites_warn_but_pass():
    """XRechnung suite placeholders (DE123456789, ATU123456789, BIC '[BIC]') must not reject a valid invoice."""
    xml = (XRECHNUNG_VALID.replace("DE812345673", "DE123456789").replace("DE298765435", "ATU123456789")
           .replace("DE89370400440532013000", "DE12123456789012345678").replace("COBADEFFXXX", "[BIC]"))
    r = run(xml)
    assert r["valid"] is True and r["status"] == "WARN" and r["errors"] == []
    # VelaGrid checksum advisories + the official XRechnung BR-DE-19 warning (IBAN check digits).
    assert set(ids(r, "warnings")) == {"VAT-FMT-01", "IBAN-MOD97", "BIC-FMT-01", "BR-DE-19"}


def test_rounded_unit_price_only_warns():
    """Stratum J 'unit_price_shown_rounded': CALC-LINE-01 is advisory, BR-CO-10 still holds."""
    r = run(XRECHNUNG_VALID.replace('<cbc:PriceAmount currencyID="EUR">49.90', '<cbc:PriceAmount currencyID="EUR">49.9'
                                     ).replace('<cbc:PriceAmount currencyID="EUR">125.00', '<cbc:PriceAmount currencyID="EUR">124.99'))
    # CALC-LINE-01 (VelaGrid) and the official Peppol-derived PEPPOL-EN16931-R120 line-amount warning.
    assert r["valid"] is True and ids(r, "warnings") == ["CALC-LINE-01", "PEPPOL-EN16931-R120"]


# ---------------------------------------------------------------- BR-49 (fix 3)


def test_br49_not_required_without_payment_instructions():
    """Stratum J 'en16931_without_payment_means': EN 16931 does not require BG-16."""
    xml = re.sub(r"\s*<cac:PaymentMeans>.*?</cac:PaymentMeans>", "", XRECHNUNG_VALID, flags=re.S)
    plain = xml.replace("urn:cen.eu:en16931:2017#compliant#urn:xeinkauf.de:kosit:xrechnung_3.0</cbc:CustomizationID>",
                        "urn:cen.eu:en16931:2017</cbc:CustomizationID>")
    r = run(plain)
    assert r["valid"] is True and "BR-49" not in ids(r), r["errors"]
    # XRechnung (unlike core EN 16931) does require BG-16: the official BR-DE-1 rule fires.
    assert ids(run(xml)) == ["BR-DE-1"]


def test_br49_fires_when_payment_instruction_lacks_code():
    xml = XRECHNUNG_VALID.replace("<cbc:PaymentMeansCode>58</cbc:PaymentMeansCode>", "")
    assert "BR-49" in ids(run(xml))


def test_br49_cii_without_payment_means_passes():
    xml = re.sub(r"\s*<ram:SpecifiedTradeSettlementPaymentMeans>.*?</ram:SpecifiedTradeSettlementPaymentMeans>", "", FACTURX_VALID, flags=re.S)
    r = run(xml)
    assert "BR-49" not in ids(r) and r["valid"] is True


# ---------------------------------------------------------------- FX-BT10-01 scope (fix 3)


def _german(xml: str) -> str:
    return xml.replace("<ram:CountryID>FR</ram:CountryID>", "<ram:CountryID>DE</ram:CountryID>")


def test_fx_bt10_never_fires_on_german_zugferd():
    r = run(_german(FACTURX_BROKEN))
    assert r["profile_key"] == "zugferd" and "FX-BT10-01" not in ids(r)


def test_fx_bt10_never_fires_on_generic_en16931_cii():
    xml = FACTURX_BROKEN.replace("<ram:CountryID>FR</ram:CountryID>", "<ram:CountryID>NL</ram:CountryID>")
    r = run(xml)
    assert r["profile_key"] == "en16931-cii" and "FX-BT10-01" not in ids(r)


def test_fx_bt10_still_fires_on_french_facturx():
    """French routing hint stays visible, as an advisory: EN 16931 / Factur-X do not require BT-10."""
    r = run(FACTURX_BROKEN)
    assert r["profile_key"] == "facturx" and "FX-BT10-01" in ids(r, "warnings") and "FX-BT10-01" not in ids(r)


# ---------------------------------------------------------------- IBAN-FMT-01 (fix 7)


def test_sepa_credit_transfer_with_non_iban_text_is_flagged():
    """Benchmark mutant 'id_iban_not_an_iban'. Official EN 16931 accepts any account ID and XRechnung's own BR-DE-19
    is a warning, so since T-029 IBAN-FMT-01 is an advisory next to the official verdict (CEN example
    BIS3_Invoice_positive.XML carries '1234567891234' with code 58 and is officially valid)."""
    r = run(XRECHNUNG_VALID.replace("DE89370400440532013000", "1234567890"))
    assert r["valid"] is True and {"IBAN-FMT-01", "BR-DE-19"} <= set(ids(r, "warnings"))
    # T-052: the catalog says what the user gets — a warning, like IBAN-MOD97 / VAT-FMT-01 / BIC-FMT-01.
    assert {RULES_BY_ID[r].severity for r in ("IBAN-FMT-01", "IBAN-MOD97", "VAT-FMT-01", "BIC-FMT-01")} == {"warning"}


def test_cii_sepa_iban_garbage_is_flagged():
    r = run(FACTURX_VALID.replace("FR7630006000011234567890189", "not an iban"))
    assert "IBAN-FMT-01" in ids(r, "warnings")


def test_non_sepa_credit_transfer_accepts_proprietary_account():
    xml = XRECHNUNG_VALID.replace("<cbc:PaymentMeansCode>58", "<cbc:PaymentMeansCode>30").replace("DE89370400440532013000", "1234567890")
    r = run(xml)
    assert r["valid"] is True and "IBAN-FMT-01" not in ids(r)


def test_cii_ibanid_garbage_without_sepa_is_a_warning():
    xml = FACTURX_VALID.replace("<ram:TypeCode>58</ram:TypeCode>", "<ram:TypeCode>30</ram:TypeCode>").replace("FR7630006000011234567890189", "XX")
    r = run(xml)
    assert r["valid"] is True and "IBAN-MOD97" in ids(r, "warnings")


# ---------------------------------------------------------------- BR-S-09 tolerance & exact totals (fixes 3 + 7)


@pytest.mark.parametrize("amount,ok", [("265.94", True), ("266.01", True), ("266.44", True), ("266.93", True),
                                       ("266.94", False), ("264.94", False), ("270.00", False)])
def test_br_s_09_uses_official_under_one_tolerance(amount, ok):
    xml = XRECHNUNG_VALID.replace('<cbc:TaxAmount currencyID="EUR">265.94</cbc:TaxAmount>\n      <cac:TaxCategory>',
                                  f'<cbc:TaxAmount currencyID="EUR">{amount}</cbc:TaxAmount>\n      <cac:TaxCategory>')
    assert ("BR-S-09" not in ids(run(xml))) is ok


def test_zero_rate_category_must_be_exactly_zero():
    xml = (XRECHNUNG_VALID.replace("<cbc:Percent>19</cbc:Percent>\n        <cac:TaxScheme>", "<cbc:Percent>0</cbc:Percent>\n        <cac:TaxScheme>")
           .replace('<cbc:TaxAmount currencyID="EUR">265.94</cbc:TaxAmount>\n      <cac:TaxCategory>',
                    '<cbc:TaxAmount currencyID="EUR">0.50</cbc:TaxAmount>\n      <cac:TaxCategory>'))
    r = run(xml)
    assert r["valid"] is False and {"BR-CO-14", "BR-CO-17"} <= set(ids(r))  # official CEN rules, exact to the cent


@pytest.mark.parametrize("grand,ok", [("1381.20", True), ("1381.21", False), ("1381.19", False), ("1382.20", False)])
def test_br_co_15_is_exact(grand, ok):
    """Benchmark J-015 'incl_total_off_by_0.01' was accepted at cb5af52."""
    xml = FACTURX_VALID.replace("<ram:GrandTotalAmount>1381.20", f"<ram:GrandTotalAmount>{grand}").replace(
        "<ram:DuePayableAmount>1381.20", f"<ram:DuePayableAmount>{grand}")
    assert ("BR-CO-15" not in ids(run(xml))) is ok


def test_br_co_16_off_by_one_cent_is_rejected():
    r = run(XRECHNUNG_VALID.replace('<cbc:PayableAmount currencyID="EUR">1665.64', '<cbc:PayableAmount currencyID="EUR">1665.65'))
    assert ids(r) == ["BR-CO-16"]


def test_xrechnung_extension_third_party_payments_count_toward_amount_due():
    """XRechnung suite 05.01a (BR-DEX-09): BT-115 = BT-112 − BT-113 + BT-114 + Σ BT-DEX-002."""
    ext = XRECHNUNG_VALID.replace(
        "urn:cen.eu:en16931:2017#compliant#urn:xeinkauf.de:kosit:xrechnung_3.0</cbc:CustomizationID>",
        "urn:cen.eu:en16931:2017#compliant#urn:xeinkauf.de:kosit:xrechnung_3.0#conformant#urn:xeinkauf.de:kosit:extension:xrechnung_3.0</cbc:CustomizationID>",
    ).replace("</cac:PaymentTerms>", '</cac:PaymentTerms>\n  <cac:PrepaidPayment><cbc:ID>MobilesBezahlen</cbc:ID><cbc:PaidAmount currencyID="EUR">19.96</cbc:PaidAmount>'
              "<cbc:InstructionID>Fremdleistung</cbc:InstructionID></cac:PrepaidPayment>"
              ).replace('<cbc:PayableAmount currencyID="EUR">1665.64', '<cbc:PayableAmount currencyID="EUR">1685.60')
    assert run(ext)["valid"] is True, run(ext)["errors"]
    assert "BR-DEX-09" in ids(run(ext.replace("1685.60", "1685.61")))  # official XRechnung Extension rule


def test_xs_decimal_trailing_dot_is_a_number():
    """CEN huf_example_cii.xml uses '64.' (valid xs:decimal)."""
    r = run(XRECHNUNG_VALID.replace('unitCode="H87">10<', 'unitCode="H87">10.<'))
    assert "FMT-DEC-01" not in ids(r) and r["valid"] is True


# ---------------------------------------------------------------- ZUGFeRD 2.0 URNs (fix 3)


@pytest.mark.parametrize("urn,tier", [
    ("urn:cen.eu:en16931:2017#compliant#urn:zugferd.de:2p0:basic", "BASIC"),
    ("urn:cen.eu:en16931:2017#conformant#urn:zugferd.de:2p0:extended", "EXTENDED"),
    ("urn:zugferd.de:2p0:basicwl", "BASIC WL"),
    ("urn:cen.eu:en16931:2017#compliant#urn:xoev-de:kosit:standard:xrechnung_2.2", "XRECHNUNG"),
])
def test_zugferd_2p0_profile_urns_are_recognised(urn, tier):
    r = run(_german(FACTURX_VALID).replace("<ram:ID>urn:cen.eu:en16931:2017</ram:ID>", f"<ram:ID>{urn}</ram:ID>"))
    assert "FX-PROFILE-01" not in ids(r) and tier in r["detected_profile"]


def test_zugferd_2p0_minimum_without_lines_passes_br16_and_skips_br_co_16():
    xml = re.sub(r"\s*<ram:IncludedSupplyChainTradeLineItem>.*?</ram:IncludedSupplyChainTradeLineItem>", "", _german(FACTURX_VALID), flags=re.S)
    xml = xml.replace("<ram:ID>urn:cen.eu:en16931:2017</ram:ID>", "<ram:ID>urn:zugferd.de:2p0:minimum</ram:ID>").replace(
        "<ram:DuePayableAmount>1381.20", "<ram:DuePayableAmount>1180.20")  # prepayment not expressible in MINIMUM
    r = run(xml)
    assert r["valid"] is True, r["errors"]
    assert not {"BR-16", "BR-CO-16", "FX-PROFILE-01"} & set(ids(r))


def test_unknown_profile_urn_still_flagged():
    """Official EN 16931 rules only require BT-24 to be present, so an unknown Factur-X URN is an advisory."""
    r = run(FACTURX_VALID.replace("<ram:ID>urn:cen.eu:en16931:2017</ram:ID>", "<ram:ID>urn:factur-x.eu:1p0:en16931</ram:ID>"), "facturx")
    assert "FX-PROFILE-01" in ids(r, "warnings")


# ---------------------------------------------------------------- KSeF (fix 4)

KSEF_VALID = KSEF_BROKEN.replace("<NIP>5260314518</NIP>", "<NIP>5260314519</NIP>").replace("<P_15>1320.00", "<P_15>1230.00")
NS_FA3 = "http://crd.gov.pl/wzor/2025/06/25/13775/"


def test_ksef_valid_fixture_passes():
    r = run(KSEF_VALID)
    assert r["valid"] is True, r["errors"]


def test_ksef_fa3_namespace_is_recognised():
    fa3 = (KSEF_VALID.replace("http://crd.gov.pl/wzor/2023/06/29/12648/", NS_FA3)
           .replace('kodSystemowy="FA (2)"', 'kodSystemowy="FA (3)"').replace("<WariantFormularza>2<", "<WariantFormularza>3<")
           # FA(3) adds the mandatory JST / GV flags to Podmiot2 (official FA(3) XSD).
           .replace("</Adres>\n  </Podmiot2>", "</Adres>\n    <JST>2</JST>\n    <GV>2</GV>\n  </Podmiot2>"))
    r = run(fa3)
    assert r["valid"] is True and r["detected_profile"] == "KSeF FA(3) · Poland", r["errors"]


def test_ksef_fa3_namespace_with_fa2_header_is_flagged():
    r = run(KSEF_VALID.replace("http://crd.gov.pl/wzor/2023/06/29/12648/", NS_FA3))
    assert "KSEF-HDR-01" in ids(r)


@pytest.mark.parametrize("kind", ["KOR", "ZAL", "KOR_ZAL"])
def test_ksef_corrections_and_advances_may_have_no_lines(kind):
    xml = re.sub(r"\s*<FaWiersz>.*?</FaWiersz>", "", KSEF_VALID, flags=re.S).replace("<RodzajFaktury>VAT<", f"<RodzajFaktury>{kind}<")
    r = run(xml)
    assert "BR-16" not in ids(r) and r["valid"] is True, r["errors"]


def test_ksef_vat_invoice_without_lines_still_fails_br16():
    assert "BR-16" in ids(run(re.sub(r"\s*<FaWiersz>.*?</FaWiersz>", "", KSEF_VALID, flags=re.S)))


def test_ksef_simplified_invoice_needs_no_buyer_name():
    xml = KSEF_VALID.replace("<Nazwa>Bałtyk Handel S.A. (Synthetic)</Nazwa>", "")
    assert "BR-07" in ids(run(xml))
    r = run(xml.replace("<RodzajFaktury>VAT<", "<RodzajFaktury>UPR<"))
    assert "BR-07" not in ids(r) and r["valid"] is True


@pytest.mark.parametrize("p10,p11,ok", [("100.00", "900.00", True),   # line-amount discount: 5 × 200 − 100
                                        ("20.00", "900.00", True),    # per-unit discount (Ministry example 4): 5 × (200 − 20)
                                        ("100.00", "1000.00", False), ("100.00", "800.00", False)])
def test_ksef_p10_line_discount(p10, p11, ok):
    xml = KSEF_VALID.replace("<P_11>1000.00</P_11>", f"<P_10>{p10}</P_10>\n      <P_11>{p11}</P_11>")
    assert ("KSEF-LINE-01" not in ids(run(xml))) is ok


# ---------------------------------------------------------------- Facturae (fixes 3 + 6)


def test_facturae_equivalence_surcharge_counts_toward_tax_outputs():
    """Benchmark G-file: 'TotalTaxOutputs … off by' exactly the recargo de equivalencia."""
    xml = (FACTURAE_VALID.replace("<TaxAmount><TotalAmount>168.00</TotalAmount></TaxAmount></Tax>",
                                  "<TaxAmount><TotalAmount>168.00</TotalAmount></TaxAmount><EquivalenceSurcharge>5.20</EquivalenceSurcharge>"
                                  "<EquivalenceSurchargeAmount><TotalAmount>41.60</TotalAmount></EquivalenceSurchargeAmount></Tax>")
           .replace("<TotalTaxOutputs>168.00", "<TotalTaxOutputs>209.60").replace("<InvoiceTotal>968.00", "<InvoiceTotal>1009.60"))
    r = run(xml)
    assert "ES-SUM-01" not in ids(r) and r["valid"] is True, r["errors"]
    assert "ES-SUM-01" in ids(run(xml.replace("<TotalTaxOutputs>209.60", "<TotalTaxOutputs>168.00")))


def test_facturae_withholding_is_subtracted_from_invoice_total():
    xml = FACTURAE_VALID.replace("<TotalTaxesWithheld>0.00", "<TotalTaxesWithheld>120.00").replace("<InvoiceTotal>968.00", "<InvoiceTotal>848.00")
    assert run(xml)["valid"] is True
    assert "ES-SUM-01" in ids(run(xml.replace("<InvoiceTotal>848.00", "<InvoiceTotal>968.00")))


@pytest.mark.parametrize("residence,tax_id", [("U", "FR11123456782"), ("E", "US123456789"), (None, "FR11123456782")])
def test_spanish_nif_rules_skip_foreign_sellers(residence, tax_id):
    seller = '<ResidenceTypeCode>R</ResidenceTypeCode><TaxIdentificationNumber>B87654323</TaxIdentificationNumber>'
    new = (f"<ResidenceTypeCode>{residence}</ResidenceTypeCode>" if residence else "") + f"<TaxIdentificationNumber>{tax_id}</TaxIdentificationNumber>"
    r = run(FACTURAE_VALID.replace(seller, new))
    assert "ES-NIF-01" not in ids(r) + ids(r, "warnings")


def test_spanish_resident_bad_nif_is_a_warning():
    r = run(FACTURAE_VALID.replace("<TaxIdentificationNumber>B87654323", "<TaxIdentificationNumber>B87654324"))
    assert r["valid"] is True and ids(r, "warnings") == ["ES-NIF-01"]


# ---------------------------------------------------------------- Veri*factu (fixes 2 + 5)


def _rehash(xml: str) -> str:
    """Recompute the AEAT Huella of a fixture after editing a hashed field."""
    import defusedxml.ElementTree as SafeET

    from app.validator import lchild
    root = SafeET.fromstring(xml.encode())
    expected = hashlib.sha256(verifactu_alta_hash_input(root, lchild(root, "IDFactura")).encode()).hexdigest().upper()
    return re.sub(r"<sum1:Huella>[^<]*</sum1:Huella>", f"<sum1:Huella>{expected}</sum1:Huella>", xml)


def test_verifactu_fixture_uses_aeat_element_name():
    assert "BaseImponibleOimporteNoSujeto" in VERIFACTU_VALID and "BaseImponibleOImporteNoSujeto" not in VERIFACTU_VALID


def test_aeat_spec_hash_example_reproduces():
    """AEAT 'huella' spec worked example (first record, empty previous hash)."""
    data = ("IDEmisorFactura=89890001K&NumSerieFactura=12345678/G33&FechaExpedicionFactura=01-01-2024&TipoFactura=F1"
            "&CuotaTotal=12.35&ImporteTotal=123.45&Huella=&FechaHoraHusoGenRegistro=2024-01-01T19:20:30+01:00")
    assert hashlib.sha256(data.encode()).hexdigest().upper() == "3C464DAF61ACB827C65FDA19F352A4E3BDC2C640E9E9FC4CC058073F38F12F60"


@pytest.mark.parametrize("field,old,new", [("ImporteTotal", "968.00", "969.00"), ("CuotaTotal", "168.00", "169.00")])
def test_verifactu_total_mutants_trigger_es_sum_01(field, old, new):
    """Benchmark 'Veri*factu total_plus_1.00 / tax_total_plus_1.00': 0/6 at cb5af52 because of the element-name typo."""
    xml = _rehash(VERIFACTU_VALID.replace(f"<sum1:{field}>{old}", f"<sum1:{field}>{new}"))
    r = run(xml)
    assert ids(r) == ["ES-SUM-01"]  # hash recomputed, so only the arithmetic fires


def test_verifactu_base_mismatch_triggers_es_sum_01():
    xml = VERIFACTU_VALID.replace("<sum1:BaseImponibleOimporteNoSujeto>800.00", "<sum1:BaseImponibleOimporteNoSujeto>801.00")
    assert "ES-SUM-01" in ids(run(xml))


def test_verifactu_recargo_equivalencia_is_part_of_cuota_total():
    xml = (VERIFACTU_VALID.replace("<sum1:CuotaRepercutida>168.00</sum1:CuotaRepercutida>",
                                   "<sum1:CuotaRepercutida>168.00</sum1:CuotaRepercutida><sum1:TipoRecargoEquivalencia>5.2</sum1:TipoRecargoEquivalencia>"
                                   "<sum1:CuotaRecargoEquivalencia>41.60</sum1:CuotaRecargoEquivalencia>")
           .replace("<sum1:CuotaTotal>168.00", "<sum1:CuotaTotal>209.60").replace("<sum1:ImporteTotal>968.00", "<sum1:ImporteTotal>1009.60"))
    r = run(_rehash(xml))
    assert r["valid"] is True, r["errors"]


def test_verifactu_zero_hash_is_rejected():
    """Benchmark 'hash_all_zeros': 0/3 detected at cb5af52."""
    r = run(re.sub(r"<sum1:Huella>[^<]*", "<sum1:Huella>" + "0" * 64, VERIFACTU_VALID))
    assert r["valid"] is False and ids(r) == ["VF-HASH-02"]


def test_verifactu_tampered_field_breaks_hash_chain():
    r = run(VERIFACTU_VALID.replace("<sum1:TipoFactura>F1", "<sum1:TipoFactura>F2"))
    assert "VF-HASH-02" in ids(r)
    assert next(e for e in r["errors"] if e["rule_id"] == "VF-HASH-02")["expected"]


def test_verifactu_lowercase_hash_is_accepted():
    lower = re.sub(r"<sum1:Huella>([^<]*)", lambda m: "<sum1:Huella>" + m.group(1).lower(), VERIFACTU_VALID)
    assert run(lower)["valid"] is True


def test_verifactu_chained_record_uses_previous_hash():
    prev = "A" * 63 + "B"
    chained = VERIFACTU_VALID.replace(
        "<sum1:Encadenamiento><sum1:PrimerRegistro>S</sum1:PrimerRegistro></sum1:Encadenamiento>",
        "<sum1:Encadenamiento><sum1:RegistroAnterior><sum1:IDEmisorFactura>B87654323</sum1:IDEmisorFactura>"
        "<sum1:NumSerieFactura>A-2026-117</sum1:NumSerieFactura><sum1:FechaExpedicionFactura>11-02-2026</sum1:FechaExpedicionFactura>"
        f"<sum1:Huella>{prev}</sum1:Huella></sum1:RegistroAnterior></sum1:Encadenamiento>")
    assert "VF-HASH-02" in ids(run(chained))  # old hash no longer matches once the chain link changes
    data = verifactu_alta_hash_input(*(lambda r: (r, r.find("{*}IDFactura")))(__import__("defusedxml.ElementTree", fromlist=["x"]).fromstring(chained.encode())))
    assert f"&Huella={prev}&" in data


# ---------------------------------------------------------------- size limits (fix 3)


def test_limits_stay_below_the_6mb_proxy_cap():
    # T-052: XML is capped at 4 MiB (memory-safe in 512 MiB); PDFs stay at 5 MiB, their XML at the XML cap.
    assert MAX_XML_BYTES == MAX_EMBEDDED_XML_BYTES == 4 * 1024 * 1024 and MAX_PDF_BYTES == 5 * 1024 * 1024
    assert MAX_XML_BYTES < MAX_PDF_BYTES < MAX_REQUEST_BODY_BYTES < PROXY_BODY_CAP_BYTES == 6_000_000


def test_valid_3mb_invoice_with_attachment_is_accepted(client):
    """CEN example B-018 (3.29 MB with a base64 attachment) was refused with XML-SIZE-01."""
    attachment = ('<cac:AdditionalDocumentReference><cbc:ID>Timesheet</cbc:ID><cac:Attachment>'
                  f'<cbc:EmbeddedDocumentBinaryObject mimeCode="application/pdf" filename="t.pdf">{"QUJD" * 800_000}'
                  '</cbc:EmbeddedDocumentBinaryObject></cac:Attachment></cac:AdditionalDocumentReference>\n  <cac:AccountingSupplierParty>')
    xml = XRECHNUNG_VALID.replace("<cac:AccountingSupplierParty>", attachment, 1)
    assert 3_000_000 < len(xml) < MAX_XML_BYTES
    for kwargs in ({"content": xml.encode(), "headers": {"Content-Type": "application/xml"}},
                   {"files": {"file": ("big.xml", xml.encode(), "application/xml")}},
                   {"json": {"xml": xml}}):
        r = client.post("/api/v1/validate", **kwargs)
        assert r.status_code == 200 and r.json()["valid"] is True


def test_over_4mib_xml_is_413(client):
    r = client.post("/api/v1/validate", content=b"<x>" + b"a" * MAX_XML_BYTES + b"</x>", headers={"Content-Type": "application/xml"})
    assert r.status_code == 413 and r.json()["errors"][0]["rule_id"] == "XML-SIZE-01"


def test_tag_flood_is_413_before_parsing():
    status, r = validate_document(b"<r>" + b"<a/>" * (MAX_XML_TAGS + 1) + b"</r>")
    assert status == 413 and ids(r) == ["XML-SIZE-01"] and "markup tags" in r["errors"][0]["message"]


def test_body_over_app_cap_gets_structured_413(client):
    for path in ("/api/v1/validate", "/api/v1/validate-pdf"):
        r = client.post(path, content=b"%PDF-1.7\n" + b"0" * MAX_REQUEST_BODY_BYTES, headers={"Content-Type": "application/pdf"})
        assert r.status_code == 413 and r.json()["valid"] is False


# ---------------------------------------------------------------- PDF hybrids (deliverable 3)


def test_xml_endpoint_accepts_a_facturx_pdf_upload(client):
    """Benchmark stratum E: PDFs sent to /api/v1/validate returned 422 'Malformed XML' (0/50)."""
    pdf = make_pdf([("factur-x.xml", FACTURX_VALID)])
    for kwargs in ({"files": {"file": ("invoice.pdf", pdf, "application/pdf")}},
                   {"content": pdf, "headers": {"Content-Type": "application/xml"}}):
        r = client.post("/api/v1/validate", **kwargs)
        body = r.json()
        assert r.status_code == 200 and body["valid"] is True, body["errors"]
        assert body["pdf_extraction"]["embedded_xml_filename"] == "factur-x.xml"


@pytest.mark.parametrize("name", ["factur-x.xml", "zugferd-invoice.xml", "ZUGFeRD-invoice.xml", "xrechnung.xml"])
def test_standard_attachment_names_pass(client, name):
    r = client.post("/api/v1/validate-pdf", files={"file": ("i.pdf", make_pdf([(name, FACTURX_VALID)]), "application/pdf")})
    assert r.status_code == 200 and r.json()["valid"] is True and "PDF-XML-02" not in ids(r.json())


def test_nonstandard_attachment_name_is_flagged(client):
    """ZUGFeRD corpus 'wrongFilename.pdf' (factur-y.xml) is invalid."""
    r = client.post("/api/v1/validate", files={"file": ("i.pdf", make_pdf([("factur-y.xml", FACTURX_VALID)]), "application/pdf")})
    body = r.json()
    assert r.status_code == 200 and body["valid"] is False and ids(body) == ["PDF-XML-02"]
    assert "factur-y.xml" in body["errors"][0]["message"]


def test_ubl_inside_facturx_pdf_is_flagged(client):
    """ZUGFeRD corpus 'FX-With-UBL': a hybrid must embed CII."""
    r = client.post("/api/v1/validate-pdf", files={"file": ("i.pdf", make_pdf([("factur-x.xml", XRECHNUNG_VALID)]), "application/pdf")})
    assert r.status_code == 200 and ids(r.json()) == ["PDF-XML-02"]


def test_two_invoice_xmls_in_one_pdf_is_flagged(client):
    """ZUGFeRD corpus 'ZUGFeRD1and2': two invoice XMLs → which one is binding?"""
    pdf = make_pdf([("ZUGFeRD-invoice.xml", FACTURX_VALID), ("factur-x.xml", FACTURX_VALID)])
    body = client.post("/api/v1/validate-pdf", files={"file": ("i.pdf", pdf, "application/pdf")}).json()
    assert ids(body) == ["PDF-XML-02"] and body["pdf_extraction"]["embedded_xml_filename"] == "factur-x.xml"


def test_supporting_pdf_attachment_does_not_count_as_second_invoice(client):
    pdf = make_pdf([("Abrechnung 2010.pdf", b"%PDF-1.4 supporting doc"), ("xrechnung.xml", FACTURX_VALID)])
    body = client.post("/api/v1/validate-pdf", files={"file": ("i.pdf", pdf, "application/pdf")}).json()
    assert body["valid"] is True and body["pdf_extraction"]["invoice_attachments"] == 1


def test_xxe_inside_pdf_via_xml_endpoint_is_400_without_leak(client):
    r = client.post("/api/v1/validate", files={"file": ("i.pdf", make_pdf([("factur-x.xml", XXE_CII)]), "application/pdf")})
    assert r.status_code == 400 and ids(r.json()) == ["XML-SEC-01"] and "root:" not in r.text


def test_pdf_without_xml_via_xml_endpoint_is_422(client):
    r = client.post("/api/v1/validate", files={"file": ("i.pdf", make_pdf([]), "application/pdf")})
    assert r.status_code == 422 and ids(r.json()) == ["PDF-XML-01"]


def test_truncated_pdf_via_xml_endpoint_is_structured(client):
    pdf = make_pdf([("factur-x.xml", FACTURX_VALID)])
    r = client.post("/api/v1/validate", files={"file": ("i.pdf", pdf[: len(pdf) // 3], "application/pdf")})
    assert r.status_code in (200, 422) and r.json()["valid"] is False


# ---------------------------------------------------------------- honest copy (deliverable 4)

OVERCLAIMS = re.compile(r"official compliance validation|legally compliant|guaranteed compliant|certified validator|"
                        r"compliance verdict you can rely|fully compliant|100% compliant", re.I)
CHEAP_WRAPPER = re.compile(r"no browser, no proxies|lightweight wrapper|thin wrapper|simple wrapper|reads live from the free", re.I)


@pytest.mark.parametrize("path", ["/", "/rules", "/rules/BR-CO-15", "/mandates", "/mandates/germany-xrechnung", "/llms.txt", "/openapi.json"])
def test_no_official_compliance_overclaims(client, path):
    r = client.get(path)
    assert r.status_code == 200
    assert not OVERCLAIMS.search(r.text) and not CHEAP_WRAPPER.search(r.text)
    assert ("deckme" + ".io") not in r.text and ("Kkor" + "dik") not in r.text


def test_home_keeps_beta_notice_and_names_the_official_engine(client):
    """T-029: the official artefacts now run, but the Public Beta notice stays until field QA passes."""
    html = client.get("/").text
    assert "Public Beta" in html and "Verify <span class=\"nowrap\">e-invoices</span> independently" in html
    assert "Official XSD" in html and "field QA" in html
    assert "Structural pre-check only" not in html  # stale claim from before the engine existed


def test_llms_and_openapi_state_the_verdict_scope(client):
    llms = client.get("/llms.txt").text
    assert "Public Beta" in llms and "not a certified compliance verdict" in llms and "1.3.16" in llms
    assert "does not yet" not in llms
    desc = client.get("/openapi.json").json()["info"]["description"]
    assert "not a certified compliance verdict" in desc and "does not yet" not in desc
    health = client.get("/api/v1/health").json()
    assert "Verify independently" in health["verdict_scope"] and health["max_xml_bytes"] == MAX_XML_BYTES
