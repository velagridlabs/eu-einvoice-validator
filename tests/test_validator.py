from __future__ import annotations

from decimal import Decimal

import pytest

from app.rules import RULES, RULES_BY_ID
from app.samples import FACTURX_BROKEN, KSEF_BROKEN, SAMPLES, XRECHNUNG_VALID
from app.validator import MAX_XML_BYTES, q2, validate_document
from tests.conftest import FACTURAE_VALID, VERIFACTU_VALID

RESULT_KEYS = {"valid", "score", "status", "detected_profile", "format_family", "summary", "checks_passed",
               "errors", "warnings", "info", "elapsed_ms"}


def ids(result, key="errors"):
    return sorted(i["rule_id"] for i in result[key])


# ---------------------------------------------------------------- samples / standards


def test_xrechnung_sample_passes_100():
    status, r = validate_document(XRECHNUNG_VALID)
    assert status == 200
    assert RESULT_KEYS <= r.keys()
    assert (r["valid"], r["status"], r["score"]) == (True, "PASS", 100)
    assert r["errors"] == [] and r["warnings"] == []
    assert r["profile_key"] == "xrechnung" and r["format_family"] == "UBL 2.1"
    assert {"BR-DE-15", "XR-LEITWEG-01", "XR-EADDR-01", "XR-EADDR-02", "BR-CO-15", "IBAN-MOD97"} <= set(r["passed_rules"])


def test_facturx_sample_has_two_errors_and_iban_warning():
    status, r = validate_document(FACTURX_BROKEN)
    assert status == 200
    assert r["status"] == "FAIL" and r["valid"] is False
    # Official CEN Schematron decides the verdict; VelaGrid's BT-10 routing hint is advisory since T-029.
    assert ids(r) == ["BR-CO-15"]
    assert ids(r, "warnings") == ["FX-BT10-01", "IBAN-MOD97"]  # checksum failures are advisory since T-039
    assert r["profile_key"] == "facturx"
    br = next(e for e in r["errors"] if e["rule_id"] == "BR-CO-15")
    assert br["source"].startswith("schematron:CEN EN 16931") and br["line"] and br["xpath"] == "/rsm:CrossIndustryInvoice[1]"
    assert r["official_validation"]["status"] == "failed" and r["official_validation"]["scenario"] == "EN16931 (CII)"


def test_ksef_sample_fails_nip_and_p15():
    status, r = validate_document(KSEF_BROKEN)
    assert status == 200
    assert ids(r) == ["KSEF-NIP-01", "KSEF-SUM-01"]
    assert r["profile_key"] == "ksef" and r["format_family"] == "KSeF FA(2)/FA(3)"
    p15 = next(e for e in r["errors"] if e["rule_id"] == "KSEF-SUM-01")
    assert (p15["expected"], p15["actual"]) == ("1230.00", "1320.00")


def test_ksef_fixed_sample_passes():
    fixed = KSEF_BROKEN.replace("<NIP>5260314518</NIP>", "<NIP>5260314519</NIP>").replace("<P_15>1320.00</P_15>", "<P_15>1230.00</P_15>")
    _, r = validate_document(fixed)
    assert r["status"] == "PASS", r["errors"]


def test_ksef_vat_rate_and_line_math():
    broken = KSEF_BROKEN.replace("<NIP>5260314518</NIP>", "<NIP>5260314519</NIP>").replace(
        "<P_14_1>230.00</P_14_1>", "<P_14_1>203.00</P_14_1>").replace("<P_11>1000.00</P_11>", "<P_11>900.00</P_11>")
    _, r = validate_document(broken)
    assert {"KSEF-VAT-01", "KSEF-LINE-01", "KSEF-SUM-01"} <= set(ids(r))


def test_ksef_header_and_buyer_nip():
    broken = KSEF_BROKEN.replace('kodSystemowy="FA (2)"', 'kodSystemowy="FA (1)"').replace("<NIP>7700123412</NIP>", "<NIP>7700123413</NIP>")
    _, r = validate_document(broken)
    assert {"KSEF-HDR-01", "KSEF-NIP-02"} <= set(ids(r))


def test_facturx_fixed_sample_passes():
    fixed = (FACTURX_BROKEN.replace("<ram:GrandTotalAmount>1318.20", "<ram:GrandTotalAmount>1381.20")
             .replace("<ram:DuePayableAmount>1318.20", "<ram:DuePayableAmount>1381.20")
             .replace("M02607", "M02606")
             .replace("<ram:SellerTradeParty>", "<ram:BuyerReference>SERVICE-ACHATS-042</ram:BuyerReference><ram:SellerTradeParty>"))
    _, r = validate_document(fixed)
    assert r["status"] == "PASS", r["errors"]


def test_facturx_bad_siren_and_profile_urn():
    broken = FACTURX_BROKEN.replace('schemeID="0002">123456782', 'schemeID="0002">123456789').replace(
        "<ram:ID>urn:cen.eu:en16931:2017</ram:ID>", "<ram:ID>urn:factur-x.eu:1p0:en16931</ram:ID>")
    _, r = validate_document(broken, "facturx")
    assert "FX-PROFILE-01" in ids(r, "warnings") and "FX-SIRET-01" in ids(r, "warnings")


def test_zugferd_detected_for_german_seller():
    de = FACTURX_BROKEN.replace("<ram:CountryID>FR</ram:CountryID>", "<ram:CountryID>DE</ram:CountryID>", 1)
    _, r = validate_document(de)
    assert r["profile_key"] == "zugferd" and r["detected_profile"].startswith("ZUGFeRD")


def test_plain_en16931_cii_without_national_rules():
    other = FACTURX_BROKEN.replace("<ram:CountryID>FR</ram:CountryID>", "<ram:CountryID>BE</ram:CountryID>", 1)
    _, r = validate_document(other)
    assert r["profile_key"] == "en16931-cii"
    assert "FX-BT10-01" not in ids(r)


def test_xrechnung_missing_buyer_reference_and_endpoints():
    xml = (XRECHNUNG_VALID.replace("<cbc:BuyerReference>04011000-1234512345-06</cbc:BuyerReference>", "")
           .replace('<cbc:EndpointID schemeID="EM">rechnung@nordlicht-synthetic.example</cbc:EndpointID>', ""))
    _, r = validate_document(xml)
    assert "BR-DE-15" in ids(r) and "XR-EADDR-01" in ids(r, "warnings")
    assert {"PEPPOL-EN16931-R020"} <= set(ids(r))  # official XRechnung: seller electronic address is mandatory


def test_xrechnung_leitweg_check_digit_is_warning():
    xml = XRECHNUNG_VALID.replace("<cbc:BuyerReference>04011000-1234512345-06", "<cbc:BuyerReference>04011000-1234512345-07")
    _, r = validate_document(xml)
    assert r["status"] == "WARN" and ids(r, "warnings") == ["XR-LEITWEG-01"] and r["score"] == 95


def test_forced_xrechnung_profile_on_plain_en16931_ubl_warns_on_urn():
    xml = XRECHNUNG_VALID.replace("urn:cen.eu:en16931:2017#compliant#urn:xeinkauf.de:kosit:xrechnung_3.0", "urn:cen.eu:en16931:2017")
    _, auto = validate_document(xml)
    assert auto["profile_key"] == "en16931-ubl" and auto["status"] == "PASS"
    _, forced = validate_document(xml, "xrechnung")
    assert "BR-DE-21" in ids(forced, "warnings")


def test_ubl_credit_note_detected():
    credit = (XRECHNUNG_VALID.replace("Invoice-2", "CreditNote-2").replace("<Invoice ", "<CreditNote ").replace("</Invoice>", "</CreditNote>")
              .replace("<cbc:InvoiceTypeCode>380</cbc:InvoiceTypeCode>", "<cbc:CreditNoteTypeCode>381</cbc:CreditNoteTypeCode>")
              .replace("cac:InvoiceLine", "cac:CreditNoteLine").replace("cbc:InvoicedQuantity", "cbc:CreditedQuantity")
              # UBL 2.1 CreditNote has no cbc:DueDate (the official XSD rejects it); the due date moves to PaymentMeans.
              .replace("  <cbc:DueDate>2026-02-14</cbc:DueDate>\n", ""))
    _, r = validate_document(credit)
    assert r["format_family"] == "UBL 2.1" and r["status"] == "PASS", r["errors"]


def test_facturae_valid_and_broken():
    _, ok = validate_document(FACTURAE_VALID)
    assert ok["status"] == "PASS" and ok["profile_key"] == "facturae", ok["errors"]
    broken = (FACTURAE_VALID.replace("<TaxIdentificationNumber>B87654323", "<TaxIdentificationNumber>B87654324")
              .replace("<TotalAmount>168.00</TotalAmount>", "<TotalAmount>186.00</TotalAmount>")
              .replace("<InvoiceTotal>968.00", "<InvoiceTotal>986.00"))
    _, bad = validate_document(broken)
    assert {"ES-VAT-01", "ES-SUM-01"} <= set(ids(bad)) and "ES-NIF-01" in ids(bad, "warnings")


def test_verifactu_valid_and_broken():
    _, ok = validate_document(VERIFACTU_VALID)
    assert ok["status"] == "PASS" and ok["profile_key"] == "verifactu", ok["errors"]
    broken = (VERIFACTU_VALID.replace("12-02-2026", "2026-02-12").replace("<sum1:ImporteTotal>968.00", "<sum1:ImporteTotal>986.00")
              .replace("<sum1:NIF>12345678Z", "<sum1:NIF>12345678A").replace("6DA2227A081D6195E8C6E70084D9338D7AE7FD667D56F387F7BE943227CAA0D5", "abc"))
    _, bad = validate_document(broken)
    assert {"ES-DATE-01", "ES-SUM-01"} <= set(ids(bad))
    assert {"VF-HASH-01", "ES-NIF-02"} <= set(ids(bad, "warnings"))


def test_profile_mismatch_reports_profile_01():
    _, r = validate_document(XRECHNUNG_VALID, "ksef")
    assert "PROFILE-01" in ids(r)


# ---------------------------------------------------------------- Decimal math


def test_decimal_math_has_no_float_drift():
    # 3 × 0.10 is 0.30000000000000004 in binary floats; exact Decimal must match 0.30 precisely.
    xml = (XRECHNUNG_VALID.replace('unitCode="H87">3</cbc:InvoicedQuantity>', 'unitCode="H87">3</cbc:InvoicedQuantity>')
           .replace("<cbc:PriceAmount currencyID=\"EUR\">49.90</cbc:PriceAmount>", "<cbc:PriceAmount currencyID=\"EUR\">0.10</cbc:PriceAmount>")
           .replace(">149.70<", ">0.30<").replace(">1399.70<", ">1250.30<").replace(">265.94<", ">237.56<")
           .replace(">1665.64<", ">1487.86<"))
    _, r = validate_document(xml)
    assert r["status"] == "PASS", r["errors"]


def test_round_half_up_not_bankers():
    assert q2(Decimal("0.125")) == Decimal("0.13")
    assert q2(Decimal("2.675")) == Decimal("2.68")  # float(2.675) rounds to 2.67
    assert q2(Decimal("1399.70") * Decimal("19") / 100) == Decimal("265.94")


@pytest.mark.parametrize("payable,expected_ok", [("1665.64", True), ("1665.640", True), ("1665.65", False), ("1665.63", False),
                                                 ("1665.66", False), ("1665.00", False)])
def test_br_co_16_requires_exact_equality(payable, expected_ok):
    xml = XRECHNUNG_VALID.replace('<cbc:PayableAmount currencyID="EUR">1665.64', f'<cbc:PayableAmount currencyID="EUR">{payable}')
    _, r = validate_document(xml)
    assert ("BR-CO-16" not in ids(r)) is expected_ok


def test_vat_category_and_line_math_errors():
    xml = (XRECHNUNG_VALID.replace('<cbc:LineExtensionAmount currencyID="EUR">149.70', '<cbc:LineExtensionAmount currencyID="EUR">149.00')
           .replace("<cbc:TaxAmount currencyID=\"EUR\">265.94</cbc:TaxAmount>\n    <cac:TaxSubtotal>", "<cbc:TaxAmount currencyID=\"EUR\">266.00</cbc:TaxAmount>\n    <cac:TaxSubtotal>"))
    _, r = validate_document(xml)
    assert {"BR-CO-10", "BR-CO-14"} <= set(ids(r)) and "CALC-LINE-01" in ids(r, "warnings")


def test_br_s_09_category_amount():
    xml = XRECHNUNG_VALID.replace('<cbc:TaxAmount currencyID="EUR">265.94</cbc:TaxAmount>\n      <cac:TaxCategory>',
                                  '<cbc:TaxAmount currencyID="EUR">279.94</cbc:TaxAmount>\n      <cac:TaxCategory>')
    _, r = validate_document(xml)
    assert "BR-S-09" in ids(r)


def test_malformed_amount_is_fmt_dec_not_crash():
    xml = XRECHNUNG_VALID.replace('<cbc:PayableAmount currencyID="EUR">1665.64', '<cbc:PayableAmount currencyID="EUR">1.665,64')
    status, r = validate_document(xml)
    assert status == 200 and "FMT-DEC-01" in ids(r)


def test_structural_business_terms():
    xml = (XRECHNUNG_VALID.replace("<cbc:ID>RE-2026-00042</cbc:ID>", "").replace("2026-01-15</cbc:IssueDate>", "2026-02-30</cbc:IssueDate>")
           .replace("<cbc:InvoiceTypeCode>380", "<cbc:InvoiceTypeCode>999").replace("<cbc:DocumentCurrencyCode>EUR", "<cbc:DocumentCurrencyCode>EURO")
           .replace("<cbc:PaymentMeansCode>58</cbc:PaymentMeansCode>", "").replace("<cbc:CompanyID>DE298765435", "<cbc:CompanyID>298765435"))
    _, r = validate_document(xml)
    assert {"BR-02", "FMT-DATE-01", "BR-04", "BR-05", "BR-49", "BR-CO-09"} <= set(ids(r))


def test_cii_date_must_be_format_102():
    xml = FACTURX_BROKEN.replace('format="102">20260122', 'format="102">2026-01-22')
    _, r = validate_document(xml)
    assert "FMT-DATE-01" in ids(r)


def test_score_and_status_shape():
    _, r = validate_document(FACTURX_BROKEN)
    assert 0 <= r["score"] <= 64 and r["summary"].startswith("FAIL")
    assert isinstance(r["elapsed_ms"], float)


# ---------------------------------------------------------------- XML safety


XXE = """<?xml version="1.0"?>
<!DOCTYPE Invoice [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>
<Invoice xmlns="urn:oasis:names:specification:ubl:schema:xsd:Invoice-2"><ID>&xxe;</ID></Invoice>"""

BILLION_LAUGHS = """<?xml version="1.0"?>
<!DOCTYPE lolz [<!ENTITY lol "lol"><!ENTITY lol2 "&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;">
<!ENTITY lol3 "&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;">]>
<lolz>&lol3;</lolz>"""


@pytest.mark.parametrize("payload", [XXE, BILLION_LAUGHS, '<!DOCTYPE x SYSTEM "http://evil.example/x.dtd"><x/>', "<!DOCTYPE x><x/>"])
def test_dtd_entity_and_external_refs_rejected_400(payload):
    status, r = validate_document(payload)
    assert status == 400
    assert ids(r) == ["XML-SEC-01"] and r["status"] == "FAIL" and r["score"] == 0
    assert "root:" not in str(r)  # no file content leaked


def test_oversized_payload_rejected_413():
    big = "<x>" + "a" * (MAX_XML_BYTES + 1) + "</x>"
    status, r = validate_document(big)
    assert status == 413 and ids(r) == ["XML-SIZE-01"]


@pytest.mark.parametrize("payload", ["<a><b></a>", "", "   ", "not xml at all", "<a>&undefined;</a>", "﻿<a"])
def test_malformed_xml_is_422(payload):
    status, r = validate_document(payload)
    assert status in (400, 422)
    assert r["status"] == "FAIL" and r["errors"]


def test_unknown_root_is_xml_fmt():
    status, r = validate_document("<Order xmlns='urn:example'/>")
    assert status == 422 and ids(r) == ["XML-FMT-01"]


def test_leading_whitespace_and_bom_tolerated():
    status, r = validate_document(("\n\n" + XRECHNUNG_VALID).encode("utf-8-sig"))
    assert status == 200 and r["status"] == "PASS"


def test_every_issue_references_a_catalog_rule():
    for xml in [s.xml for s in SAMPLES.values()] + [FACTURAE_VALID, VERIFACTU_VALID, XXE]:
        _, r = validate_document(xml)
        for issue in r["errors"] + r["warnings"]:
            if issue.get("source", "velagrid").startswith("schematron:"):  # official rule IDs link to the official catalogue
                assert issue["url"] == f"/rules/official/{issue['rule_id']}"
                continue
            assert issue["rule_id"] in RULES_BY_ID
            assert issue["url"] == f"/rules/{issue['rule_id']}"


def test_rule_catalog_is_complete_and_unique():
    assert len(RULES) >= 45
    assert len({r.id for r in RULES}) == len(RULES)
    for rule in RULES:
        assert rule.severity in ("error", "warning")
        assert rule.trigger and rule.fix and rule.broken and rule.fixed and rule.scopes
