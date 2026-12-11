"""Factur-X / ZUGFeRD PDF/A-3 extraction: security limits, attachment selection and POST /api/v1/validate-pdf."""

from __future__ import annotations

import os

import pytest

from app.pdf_extract import (
    MAX_ATTACHMENTS_INSPECTED,
    MAX_EMBEDDED_XML_BYTES,
    MAX_PDF_BYTES,
    PdfRejected,
    expansion_limit,
    extract_embedded_xml,
    run_isolated,
)
from app.rules import RULES_BY_ID
from app.samples import FACTURX_BROKEN, KSEF_BROKEN
from tests.pdf_fixtures import FACTURX_VALID, XXE_CII, make_pdf

PDF_RULES = ("PDF-SIZE-01", "PDF-FMT-01", "PDF-XML-01", "PDF-BOMB-01", "PDF-TIME-01")


def rejected(data: bytes) -> PdfRejected:
    with pytest.raises(PdfRejected) as info:
        extract_embedded_xml(data)
    return info.value


def post_pdf(client, data: bytes, name: str = "invoice.pdf", **form):
    return client.post("/api/v1/validate-pdf", files={"file": (name, data, "application/pdf")}, data=form or None)


# ---------------------------------------------------------------- extraction unit tests


def test_pdf_rules_are_in_the_catalog():
    for rid in PDF_RULES:
        assert rid in RULES_BY_ID and RULES_BY_ID[rid].cluster == "xml"


def test_fixture_is_a_pdfa3_facturx_hybrid():
    pdf = make_pdf([("factur-x.xml", FACTURX_VALID)])
    assert pdf.startswith(b"%PDF-") and b"pdfaid:part>3<" in pdf and b"/AF" in pdf and b"/AFRelationship" in pdf


def test_extracts_standard_facturx_attachment():
    result = extract_embedded_xml(make_pdf([("factur-x.xml", FACTURX_VALID)]))
    assert result.xml == FACTURX_VALID.encode()
    assert result.embedded_xml_filename == "factur-x.xml"
    assert result.embedded_xml_bytes == len(FACTURX_VALID.encode())
    assert result.af_relationship == "Alternative" and result.attachments_inspected == 1


def test_standard_filename_beats_other_xml_attachments():
    pdf = make_pdf([("notes.xml", "<notes/>"), ("readme.txt", b"hi"), ("ZUGFeRD-invoice.xml", FACTURX_BROKEN)])
    assert extract_embedded_xml(pdf).embedded_xml_filename == "ZUGFeRD-invoice.xml"
    pdf = make_pdf([("zugferd-invoice.xml", FACTURX_BROKEN), ("factur-x.xml", FACTURX_VALID)])
    assert extract_embedded_xml(pdf).embedded_xml_filename == "factur-x.xml"


def test_falls_back_to_any_xml_attachment():
    pdf = make_pdf([("scan.png", b"\x89PNG", ), ("rechnung-4711.xml", FACTURX_VALID)])
    assert extract_embedded_xml(pdf).embedded_xml_filename == "rechnung-4711.xml"


def test_af_only_and_uncompressed_streams():
    pdf = make_pdf([("xrechnung.xml", FACTURX_VALID)], in_names=False, compress=False)
    result = extract_embedded_xml(pdf)
    assert result.source == "AF" and result.embedded_xml_filename == "xrechnung.xml"


def test_pdf_without_attachments_is_422():
    exc = rejected(make_pdf([]))
    assert (exc.status_code, exc.rule_id) == (422, "PDF-XML-01")


def test_pdf_with_only_non_xml_attachments_is_422():
    exc = rejected(make_pdf([("terms.txt", b"payment terms")], subtype="/text#2Fplain"))
    assert (exc.status_code, exc.rule_id) == (422, "PDF-XML-01") and "terms.txt" in exc.message


@pytest.mark.parametrize("data", [b"", b"PK\x03\x04 a zip file", b"<?xml version='1.0'?><Invoice/>", b"\x00" * 2048 + b"%PDF-1.7"])
def test_non_pdf_bytes_are_422(data):
    exc = rejected(data)
    assert (exc.status_code, exc.rule_id) == (422, "PDF-FMT-01")


def test_corrupt_pdf_is_422():
    exc = rejected(b"%PDF-1.7\n" + b"1 0 obj << /Type /Catalog " + os.urandom(4000))
    assert (exc.status_code, exc.rule_id) == (422, "PDF-FMT-01")


def test_encrypted_pdf_is_422():
    exc = rejected(make_pdf([("factur-x.xml", FACTURX_VALID)], encrypt=True))
    assert (exc.status_code, exc.rule_id) == (422, "PDF-FMT-01") and "encrypted" in exc.message


def test_oversized_pdf_is_413():
    exc = rejected(b"%PDF-1.7\n" + b"0" * MAX_PDF_BYTES)
    assert (exc.status_code, exc.rule_id) == (413, "PDF-SIZE-01")


def test_expansion_limit_math():
    assert expansion_limit(3_000) == 256 * 1024  # floor applies to small PDFs
    assert expansion_limit(20_000) == 500_000  # 25× ratio
    assert expansion_limit(4_000_000) == MAX_EMBEDDED_XML_BYTES  # hard cap


def test_decompression_ratio_guard_rejects_bomb():
    xml = FACTURX_VALID.replace("<rsm:ExchangedDocument>", "<rsm:ExchangedDocument>" + " " * 700_000, 1)
    pdf = make_pdf([("factur-x.xml", xml)])
    assert len(pdf) < 10_000  # ~700 KB hidden in a few KB
    exc = rejected(pdf)
    assert (exc.status_code, exc.rule_id) == (413, "PDF-BOMB-01")


def test_bomb_rejected_even_when_params_size_lies():
    xml = " " * 900_000 + FACTURX_VALID
    exc = rejected(make_pdf([("factur-x.xml", xml)], declared_size=120))
    assert (exc.status_code, exc.rule_id) == (413, "PDF-BOMB-01")


def test_hard_cap_applies_even_when_ratio_would_allow():
    xml = " " * (MAX_EMBEDDED_XML_BYTES + 10) + FACTURX_VALID
    pdf = make_pdf([("factur-x.xml", xml)], padding=220_000, declared_size=50)
    assert expansion_limit(len(pdf)) == MAX_EMBEDDED_XML_BYTES
    exc = rejected(pdf)
    assert (exc.status_code, exc.rule_id) == (413, "PDF-BOMB-01")


def test_attachment_inspection_is_bounded():
    many = [(f"doc-{i:02d}.txt", b"x") for i in range(MAX_ATTACHMENTS_INSPECTED + 5)]
    exc = rejected(make_pdf(many + [("factur-x.xml", FACTURX_VALID)], subtype="/text#2Fplain"))
    assert exc.rule_id == "PDF-XML-01" and f"among {MAX_ATTACHMENTS_INSPECTED} embedded" in exc.message


def test_isolated_extraction_matches_inline():
    pdf = make_pdf([("factur-x.xml", FACTURX_VALID)])
    assert run_isolated(pdf, timeout=10).metadata() == extract_embedded_xml(pdf).metadata()


def test_isolated_extraction_reports_child_rejections():
    with pytest.raises(PdfRejected) as info:
        run_isolated(make_pdf([]), timeout=10)
    assert info.value.rule_id == "PDF-XML-01"


def test_timeout_guard_kills_slow_parse():
    with pytest.raises(PdfRejected) as info:
        run_isolated(make_pdf([("factur-x.xml", FACTURX_VALID)]), timeout=0.0001)
    assert (info.value.status_code, info.value.rule_id) == (422, "PDF-TIME-01")


# ---------------------------------------------------------------- POST /api/v1/validate-pdf


def test_api_valid_facturx_pdf(client):
    pdf = make_pdf([("factur-x.xml", FACTURX_VALID)])
    r = post_pdf(client, pdf)
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    body = r.json()
    assert body["status"] == "PASS" and body["score"] == 100 and body["profile_key"] == "facturx"
    assert body["pdf_extraction"]["pdf_bytes"] == len(pdf)
    assert body["pdf_extraction"]["embedded_xml_filename"] == "factur-x.xml"
    assert body["pdf_extraction"]["embedded_xml_bytes"] == len(FACTURX_VALID.encode())


def test_api_invalid_zugferd_pdf_reports_rule_errors(client):
    r = post_pdf(client, make_pdf([("zugferd-invoice.xml", FACTURX_BROKEN)]))
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "FAIL"
    assert sorted(e["rule_id"] for e in body["errors"]) == ["BR-CO-15"]
    assert sorted(w["rule_id"] for w in body["warnings"]) == ["FX-BT10-01", "IBAN-MOD97"]


def test_api_raw_application_pdf_body_with_profile_query(client):
    pdf = make_pdf([("factur-x.xml", FACTURX_VALID)])
    r = client.post("/api/v1/validate-pdf?profile=ksef", content=pdf, headers={"Content-Type": "application/pdf"})
    assert r.status_code == 200 and any(e["rule_id"] == "PROFILE-01" for e in r.json()["errors"])
    r = client.post("/api/v1/validate-pdf", content=pdf, headers={"Content-Type": "application/pdf"})
    assert r.json()["status"] == "PASS"


def test_api_xxe_hidden_in_pdf_attachment_is_400(client):
    r = post_pdf(client, make_pdf([("factur-x.xml", XXE_CII)]))
    assert r.status_code == 400
    body = r.json()
    assert body["errors"][0]["rule_id"] == "XML-SEC-01" and "root:" not in r.text
    assert body["pdf_extraction"]["embedded_xml_filename"] == "factur-x.xml"


def test_api_pdf_without_xml_is_422(client):
    r = post_pdf(client, make_pdf([]))
    assert r.status_code == 422 and r.json()["errors"][0]["rule_id"] == "PDF-XML-01"
    assert r.json()["pdf_extraction"]["embedded_xml_filename"] is None


def test_api_non_pdf_bytes_are_422(client):
    r = post_pdf(client, KSEF_BROKEN.encode(), name="ksef.xml")
    assert r.status_code == 422 and r.json()["errors"][0]["rule_id"] == "PDF-FMT-01"


def test_api_oversized_pdf_is_413(client):
    big = b"%PDF-1.7\n" + b"0" * (MAX_PDF_BYTES + 1)
    r = client.post("/api/v1/validate-pdf", content=big, headers={"Content-Type": "application/pdf"})
    assert r.status_code == 413 and r.json()["errors"][0]["rule_id"] == "PDF-SIZE-01"
    r = post_pdf(client, b"%PDF-1.7\n" + b"0" * (MAX_PDF_BYTES + 400_000))  # rejected by the body middleware
    assert r.status_code == 413 and r.json()["errors"][0]["rule_id"] == "PDF-SIZE-01"


def test_api_decompression_bomb_is_413(client):
    r = post_pdf(client, make_pdf([("factur-x.xml", " " * 800_000 + FACTURX_VALID)]))
    assert r.status_code == 413 and r.json()["errors"][0]["rule_id"] == "PDF-BOMB-01"


@pytest.mark.parametrize("kwargs,status", [
    ({"content": b"%PDF-1.7", "headers": {"Content-Type": "image/png"}}, 415),
    ({"data": {"profile": "auto"}, "files": {"other": ("a.txt", b"x", "text/plain")}}, 422),
])
def test_api_bad_pdf_requests_are_structured(client, kwargs, status):
    r = client.post("/api/v1/validate-pdf", **kwargs)
    assert r.status_code == status and r.json()["status"] == "FAIL" and r.json()["detail"]


def test_api_validate_pdf_rate_limited(make_client):
    c = make_client(rate_limit_validate_rpm=1)
    pdf = make_pdf([])
    assert [post_pdf(c, pdf).status_code for _ in range(2)] == [422, 429]


def test_existing_xml_endpoint_still_caps_at_xml_limit(client):
    r = client.post("/api/v1/validate", content=b"<x>" + b"a" * 5_300_000 + b"</x>", headers={"Content-Type": "application/xml"})
    assert r.status_code == 413 and r.json()["errors"][0]["rule_id"] == "XML-SIZE-01"


def test_no_js_form_accepts_pdf_upload(client):
    pdf = make_pdf([("zugferd-invoice.xml", FACTURX_BROKEN)])
    r = client.post("/validate", files={"file": ("invoice.pdf", pdf, "application/pdf")}, data={"profile": "auto", "xml": ""})
    assert r.status_code == 200
    assert "FX-BT10-01" in r.text and "zugferd-invoice.xml" in r.text and "POST /api/v1/validate-pdf" in r.text


def test_health_reports_pdf_and_batch_limits(client):
    body = client.get("/api/v1/health").json()
    assert body["max_pdf_bytes"] == MAX_PDF_BYTES and body["batch"]["pro_max_invoices"] == 25
