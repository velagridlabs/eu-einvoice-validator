"""T-029: offline official XSD + Schematron engine — bundle integrity, verdicts, pointers, isolation."""

from __future__ import annotations

import hashlib
import json
import re
import socket
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from lxml import etree

from app import official
from app.samples import FACTURX_BROKEN, XRECHNUNG_VALID
from app.validator import validate_document
from tests.conftest import FACTURAE_VALID, VERIFACTU_VALID
from tests.pdf_fixtures import FACTURX_VALID
from tests.test_t039_accuracy import KSEF_VALID, NS_FA3

SCHEMAS = Path(official.SCHEMAS_DIR)
KSEF3_VALID = (KSEF_VALID.replace("http://crd.gov.pl/wzor/2023/06/29/12648/", NS_FA3)
               .replace('kodSystemowy="FA (2)"', 'kodSystemowy="FA (3)"').replace("<WariantFormularza>2<", "<WariantFormularza>3<")
               .replace("</Adres>\n  </Podmiot2>", "</Adres>\n    <JST>2</JST>\n    <GV>2</GV>\n  </Podmiot2>"))
UBL_EN16931 = XRECHNUNG_VALID.replace("urn:cen.eu:en16931:2017#compliant#urn:xeinkauf.de:kosit:xrechnung_3.0", "urn:cen.eu:en16931:2017")


def run(xml, profile="auto"):
    status, result = validate_document(xml, profile)
    assert status == 200, result["errors"]
    return result


def ids(result, key="errors"):
    return sorted(i["rule_id"] for i in result[key])


def official_errors(result):
    return [i for i in result["errors"] if i.get("source", "").startswith(("xsd:", "schematron:"))]


# ---------------------------------------------------------------- bundle


def test_manifest_lists_every_bundled_file_with_matching_hash():
    manifest = json.loads((SCHEMAS / "SCHEMA_MANIFEST.json").read_text())
    on_disk = {p.relative_to(SCHEMAS).as_posix() for p in SCHEMAS.rglob("*") if p.is_file()} - {"SCHEMA_MANIFEST.json", "LICENSES.md"}
    assert on_disk == set(manifest["files"])
    assert official.verify_bundle() == []
    for rel, meta in manifest["files"].items():
        assert hashlib.sha256((SCHEMAS / rel).read_bytes()).hexdigest() == meta["sha256"]
    assert manifest["profiles"]["en16931"] == "CEN EN 16931 validation artefacts 1.3.16"
    assert "XRechnung 3.0.2" in manifest["profiles"]["xrechnung"]
    for source in manifest["sources"].values():
        assert source["licenses"] and source["url"]


def test_no_bundled_artefact_points_at_the_network():
    for path in SCHEMAS.rglob("*"):
        if path.suffix in (".xsd", ".xsl", ".xml"):
            text = path.read_text(encoding="utf-8-sig", errors="replace")
            assert not re.search(r'schemaLocation="(https?|ftp):', text), path
            assert not re.search(r'<xsl:(import|include)[^>]+href="(https?|ftp):', text), path


def test_engine_loads_all_artefacts_and_reports_versions(client):
    engine = official.get_engine()
    assert engine.available and engine.error is None
    assert len(engine.rule_ids()) > 600  # CEN UBL + CII + XRechnung Schematron asserts
    body = client.get("/api/v1/health").json()
    eng = body["validation_engine"]
    assert eng["status"] == "ok" and eng["bundle_version"] == "2026-12-11" and eng["bundle_intact"] is True
    assert eng["versions"]["saxonche"] and eng["versions"]["libxml2"] and eng["versions"]["lxml"]
    assert eng["profiles"]["en16931"].endswith("1.3.16")


def test_resolver_refuses_non_bundled_schema_imports(tmp_path):
    evil = tmp_path / "evil.xsd"
    evil.write_text('<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema"><xs:import namespace="urn:x" '
                    'schemaLocation="http://127.0.0.1:9/x.xsd"/></xs:schema>')
    with pytest.raises((official.OfficialEngineError, etree.XMLSchemaParseError, etree.XMLSyntaxError)):
        etree.XMLSchema(etree.parse(str(evil), official._schema_parser()))


def test_invoice_schema_hints_never_trigger_a_network_fetch():
    """xsi:schemaLocation / XInclude in an upload must not make libxml2 or Saxon open a socket."""
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(5)
    server.settimeout(0.5)
    port = server.getsockname()[1]
    hits = []

    def accept():
        try:
            conn, _ = server.accept()
            hits.append(conn)
        except OSError:
            pass

    t = threading.Thread(target=accept)
    t.start()
    url = f"http://127.0.0.1:{port}/evil.xsd"
    xml = XRECHNUNG_VALID.replace(
        '<Invoice xmlns="urn:oasis:names:specification:ubl:schema:xsd:Invoice-2"',
        f'<Invoice xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" xmlns:xi="http://www.w3.org/2001/XInclude" '
        f'xsi:schemaLocation="urn:oasis:names:specification:ubl:schema:xsd:Invoice-2 {url}" '
        f'xmlns="urn:oasis:names:specification:ubl:schema:xsd:Invoice-2"',
    ).replace("<cbc:Note>SYNTHETIC EXAMPLE</cbc:Note>", f'<cbc:Note>SYNTHETIC EXAMPLE</cbc:Note><xi:include href="{url}"/>')
    validate_document(xml)
    t.join()
    server.close()
    assert hits == []


# ---------------------------------------------------------------- verdicts & pointers


def test_xrechnung_runs_kosit_scenario_with_three_artefacts():
    r = run(XRECHNUNG_VALID)
    ov = r["official_validation"]
    assert r["valid"] is True and ov["status"] == "passed" and ov["scenario"] == "EN16931 XRechnung (UBL Invoice)"
    assert [a["kind"] for a in ov["artefacts"]] == ["xsd", "schematron", "schematron"]
    assert {a["version"] for a in ov["artefacts"]} == {"OASIS UBL 2.1", "CEN EN 16931 validation artefacts 1.3.16",
                                                        "XRechnung 3.0.2 Schematron 2.6.0"}
    assert ov["xsd_valid"] is True and ov["schematron_run"] is True and ov["scenario_source"] == "kosit"
    assert r["checks_passed"] > 300  # official asserts evaluated + VelaGrid checks


def test_cen_core_fallback_for_non_kosit_cii():
    ov = run(FACTURX_VALID)["official_validation"]
    assert ov["scenario"] == "EN16931 (CII)" and ov["status"] == "passed"


def test_peppol_customization_uses_cen_core_scenario():
    xml = XRECHNUNG_VALID.replace("urn:cen.eu:en16931:2017#compliant#urn:xeinkauf.de:kosit:xrechnung_3.0",
                                  "urn:cen.eu:en16931:2017#compliant#urn:fdc:peppol.eu:2017:poacc:billing:3.0")
    ov = run(xml)["official_validation"]
    assert ov["scenario"] == "EN16931 core (UBL Invoice)" and ov["scenario_source"] == "velagrid-fallback"


def test_facturx_minimum_profile_gets_xsd_only():
    xml = FACTURX_VALID.replace("<ram:ID>urn:cen.eu:en16931:2017</ram:ID>", "<ram:ID>urn:factur-x.eu:1p0:minimum</ram:ID>")
    ov = run(xml)["official_validation"]
    assert ov["scenario"].startswith("Factur-X / ZUGFeRD MINIMUM or BASIC WL") and ov["schematron_run"] is False
    assert [a["kind"] for a in ov["artefacts"]] == ["xsd"]


def test_schematron_issue_carries_rule_id_xpath_line_and_source():
    r = run(FACTURX_BROKEN)
    issue = next(i for i in r["errors"] if i["rule_id"] == "BR-CO-15")
    assert issue["source"] == "schematron:CEN EN 16931 validation artefacts 1.3.16" and issue["flag"] == "fatal"
    # libxml2 reports the line where the (multi-line) start tag closes: the root tag spans lines 3-5.
    assert issue["xpath"] == "/rsm:CrossIndustryInvoice[1]" and issue["line"] == 5
    assert issue["bt"] == "BT-112, BT-109, BT-110" and issue["url"] == "/rules/official/BR-CO-15"


def test_xsd_issue_carries_line_and_xpath():
    xml = XRECHNUNG_VALID.replace("<cbc:Note>SYNTHETIC EXAMPLE</cbc:Note>", "<cbc:Note>SYNTHETIC EXAMPLE</cbc:Note><cbc:Bogus>1</cbc:Bogus>")
    r = run(xml)
    issue = official_errors(r)[0]
    assert issue["rule_id"] == "XSD-01" and issue["line"] == 12 and issue["xpath"].startswith("/ubl:Invoice/cbc:Bogus")
    assert issue["source"] == "xsd:OASIS UBL 2.1" and "SCHEMAV_ELEMENT_CONTENT" in issue["message"]
    assert r["official_validation"]["schematron_run"] is False  # KoSIT: no Schematron on schema-invalid input


def test_kosit_custom_level_downgrades_unit_code_in_xrechnung():
    """KoSIT scenarios.xml sets BR-CL-23 (unit codes) to warning for XRechnung but CEN keeps it fatal."""
    bad = XRECHNUNG_VALID.replace('unitCode="H87">10', 'unitCode="XXX">10')
    r = run(bad)
    assert r["valid"] is True and "BR-CL-23" in ids(r, "warnings")
    r = run(bad.replace("urn:cen.eu:en16931:2017#compliant#urn:xeinkauf.de:kosit:xrechnung_3.0", "urn:cen.eu:en16931:2017"))
    assert r["valid"] is False and "BR-CL-23" in ids(r)


def test_official_rule_supersedes_duplicate_handwritten_rule():
    r = run(XRECHNUNG_VALID.replace('<cbc:PayableAmount currencyID="EUR">1665.64', '<cbc:PayableAmount currencyID="EUR">1665.65'))
    br = [i for i in r["errors"] if i["rule_id"] == "BR-CO-16"]
    assert len(br) == 1 and br[0]["source"].startswith("schematron:")


def test_cii_impossible_date_stays_an_error_although_schematron_accepts_it():
    r = run(FACTURX_VALID.replace(">20260122<", ">20260230<"))
    assert r["valid"] is False and "FMT-DATE-01" in ids(r) and r["official_validation"]["status"] == "passed"


def test_deep_nesting_is_refused_by_the_schema_parser_not_crashed():
    deep = XRECHNUNG_VALID.replace("<cbc:Note>SYNTHETIC EXAMPLE</cbc:Note>", "<cbc:Note>" + "<a>" * 400 + "x" + "</a>" * 400 + "</cbc:Note>")
    r = run(deep)
    assert r["valid"] is False and "XSD-01" in ids(r)


def test_engine_unavailable_falls_back_to_precheck(monkeypatch):
    engine = official.get_engine()
    monkeypatch.setattr(type(engine), "available", property(lambda self: False))
    monkeypatch.setattr(type(engine), "error", property(lambda self: "simulated"))
    r = run(FACTURX_BROKEN)
    assert r["official_validation"]["status"] == "unavailable" and r["verdict_source"] == "VelaGrid pre-check only"
    assert {"BR-CO-15", "FX-BT10-01"} <= set(ids(r))  # T-039 behaviour


def test_concurrent_validation_is_deterministic():
    docs = [XRECHNUNG_VALID, FACTURX_BROKEN, KSEF_VALID, FACTURAE_VALID, VERIFACTU_VALID] * 6
    expected = [ids(run(d)) for d in docs[:5]]
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda d: ids(validate_document(d)[1]), docs))
    assert results == expected * 6


# ---------------------------------------------------------------- national schemas


@pytest.mark.parametrize("xml,scenario", [
    (KSEF_VALID, "KSeF FA(2)"), (KSEF3_VALID, "KSeF FA(3)"), (FACTURAE_VALID, "Facturae 3.2.2"),
    (VERIFACTU_VALID, "AEAT Veri*factu SuministroInformacion"),
])
def test_national_fixtures_are_schema_valid(xml, scenario):
    r = run(xml)
    assert r["valid"] is True, r["errors"]
    assert r["official_validation"]["scenario"] == scenario and r["official_validation"]["xsd_valid"] is True


def test_verifactu_soap_envelope_payload_is_validated_against_suministro_lr():
    body = VERIFACTU_VALID.split("-->", 1)[1].replace('<?xml version="1.0" encoding="UTF-8"?>', "")
    lr = ("https://www2.agenciatributaria.gob.es/static_files/common/internet/dep/aplicaciones/es/aeat/tike/cont/ws/SuministroLR.xsd")
    env = (f'<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/"><soapenv:Body>'
           f'<sum:RegFactuSistemaFacturacion xmlns:sum="{lr}" xmlns:sum1="https://www2.agenciatributaria.gob.es/static_files/common/internet/dep/aplicaciones/es/aeat/tike/cont/ws/SuministroInformacion.xsd">'
           f'<sum:Cabecera><sum1:ObligadoEmision><sum1:NombreRazon>Sintética Ibérica S.L.</sum1:NombreRazon><sum1:NIF>B87654323</sum1:NIF></sum1:ObligadoEmision></sum:Cabecera>'
           f'<sum:RegistroFactura>{body.replace("sum1:RegistroAlta", "sum1:RegistroAlta", 2)}</sum:RegistroFactura>'
           f'</sum:RegFactuSistemaFacturacion></soapenv:Body></soapenv:Envelope>')
    env = env.replace('<sum1:RegistroAlta xmlns:sum1="https://www2.agenciatributaria.gob.es/static_files/common/internet/dep/aplicaciones/es/aeat/tike/cont/ws/SuministroInformacion.xsd">', "<sum1:RegistroAlta>")
    r = run(env)
    assert r["official_validation"]["scenario"] == "AEAT Veri*factu SuministroLR", r["official_validation"]
    assert r["official_validation"]["xsd_valid"] is True, r["errors"]


# ---------------------------------------------------------------- 44 schema / structure / code-list defects
# Same defect classes as the 2026-12-09 field benchmark (0/44 caught before T-029), built from in-repo fixtures.

SCHEMA_DEFECTS = [
    # UBL 2.1 / XRechnung — unknown elements
    ("ubl-unknown-header", XRECHNUNG_VALID, "<cbc:Note>SYNTHETIC EXAMPLE</cbc:Note>", "<cbc:Note>SYNTHETIC EXAMPLE</cbc:Note><cbc:Colour>red</cbc:Colour>"),
    ("ubl-unknown-party", XRECHNUNG_VALID, "<cac:PartyName><cbc:Name>Nordlicht", "<cbc:Nickname>N</cbc:Nickname><cac:PartyName><cbc:Name>Nordlicht"),
    ("ubl-unknown-line", XRECHNUNG_VALID, '<cbc:InvoicedQuantity unitCode="H87">10', '<cbc:Mood>ok</cbc:Mood><cbc:InvoicedQuantity unitCode="H87">10'),
    ("ubl-foreign-ns", XRECHNUNG_VALID, "<cbc:Note>SYNTHETIC EXAMPLE</cbc:Note>", '<cbc:Note>SYNTHETIC EXAMPLE</cbc:Note><x:Tag xmlns:x="urn:x">1</x:Tag>'),
    # UBL — wrong order / missing mandatory
    ("ubl-order-dates", XRECHNUNG_VALID, "<cbc:IssueDate>2026-01-15</cbc:IssueDate>\n  <cbc:DueDate>2026-02-14</cbc:DueDate>", "<cbc:DueDate>2026-02-14</cbc:DueDate>\n  <cbc:IssueDate>2026-01-15</cbc:IssueDate>"),
    ("ubl-order-currency", XRECHNUNG_VALID, "<cbc:Note>SYNTHETIC EXAMPLE</cbc:Note>\n  <cbc:DocumentCurrencyCode>EUR</cbc:DocumentCurrencyCode>", "<cbc:DocumentCurrencyCode>EUR</cbc:DocumentCurrencyCode>\n  <cbc:Note>SYNTHETIC EXAMPLE</cbc:Note>"),
    ("ubl-order-id", XRECHNUNG_VALID, "<cbc:ID>RE-2026-00042</cbc:ID>\n  <cbc:IssueDate>2026-01-15</cbc:IssueDate>", "<cbc:IssueDate>2026-01-15</cbc:IssueDate>\n  <cbc:ID>RE-2026-00042</cbc:ID>"),
    ("ubl-missing-issue-date", XRECHNUNG_VALID, "<cbc:IssueDate>2026-01-15</cbc:IssueDate>", ""),
    ("ubl-bad-xs-date", XRECHNUNG_VALID, "<cbc:IssueDate>2026-01-15</cbc:IssueDate>", "<cbc:IssueDate>15.01.2026</cbc:IssueDate>"),
    # UBL — code lists
    ("ubl-country-seller", XRECHNUNG_VALID, "<cbc:IdentificationCode>DE</cbc:IdentificationCode>", "<cbc:IdentificationCode>XX</cbc:IdentificationCode>"),
    ("ubl-country-lowercase", XRECHNUNG_VALID, "<cbc:IdentificationCode>DE</cbc:IdentificationCode>", "<cbc:IdentificationCode>de</cbc:IdentificationCode>"),
    ("ubl-vat-category-line", XRECHNUNG_VALID, "<cbc:ID>S</cbc:ID><cbc:Percent>19</cbc:Percent>", "<cbc:ID>Q</cbc:ID><cbc:Percent>19</cbc:Percent>"),
    ("ubl-unit-code-en16931", UBL_EN16931, 'unitCode="H87">10', 'unitCode="BOX">10'),
    ("ubl-currency-attr", XRECHNUNG_VALID, '<cbc:PayableAmount currencyID="EUR">', '<cbc:PayableAmount currencyID="EURO">'),
    # CII D16B / Factur-X — unknown elements
    ("cii-unknown-header", FACTURX_VALID, "<ram:TypeCode>380</ram:TypeCode>", "<ram:TypeCode>380</ram:TypeCode><ram:Colour>red</ram:Colour>"),
    ("cii-unknown-line", FACTURX_VALID, "<ram:LineID>1</ram:LineID>", "<ram:LineID>1</ram:LineID><ram:Mood>ok</ram:Mood>"),
    ("cii-unknown-party", FACTURX_VALID, "<ram:CountryID>FR</ram:CountryID>", "<ram:CountryID>FR</ram:CountryID><ram:Planet>Earth</ram:Planet>"),
    # CII — wrong order / missing mandatory
    ("cii-order-doc", FACTURX_VALID, "<ram:ID>FA-2026-0137</ram:ID>\n    <ram:TypeCode>380</ram:TypeCode>", "<ram:TypeCode>380</ram:TypeCode>\n    <ram:ID>FA-2026-0137</ram:ID>"),
    ("cii-unknown-root", FACTURX_VALID, "<rsm:ExchangedDocumentContext>", "<rsm:ExchangedDocument_tmp/><rsm:ExchangedDocumentContext>"),
    ("cii-missing-context", FACTURX_VALID, "<ram:GuidelineSpecifiedDocumentContextParameter>\n      <ram:ID>urn:cen.eu:en16931:2017</ram:ID>\n    </ram:GuidelineSpecifiedDocumentContextParameter>", ""),
    # CII — code lists
    ("cii-country-seller", FACTURX_VALID, "<ram:CountryID>FR</ram:CountryID>", "<ram:CountryID>XX</ram:CountryID>"),
    ("cii-country-lowercase", FACTURX_VALID, "<ram:CountryID>FR</ram:CountryID>", "<ram:CountryID>fr</ram:CountryID>"),
    ("cii-vat-category", FACTURX_VALID, "<ram:CategoryCode>S</ram:CategoryCode>", "<ram:CategoryCode>Q</ram:CategoryCode>"),
    ("cii-unit-code", FACTURX_VALID, 'unitCode="HUR"', 'unitCode="HOURS"'),
    ("cii-type-code", FACTURX_VALID, "<ram:TypeCode>380</ram:TypeCode>", "<ram:TypeCode>999</ram:TypeCode>"),
    # KSeF FA(2)
    ("ksef2-unknown", KSEF_VALID, "<P_6>2026-02-02</P_6>", "<P_6>2026-02-02</P_6><Uwagi>x</Uwagi>"),
    ("ksef2-vat-rate-99", KSEF_VALID, "<P_12>23</P_12>", "<P_12>99</P_12>"),
    ("ksef2-vat-rate-text", KSEF_VALID, "<P_12>23</P_12>", "<P_12>23%</P_12>"),
    ("ksef2-currency", KSEF_VALID, "<KodWaluty>PLN</KodWaluty>", "<KodWaluty>ZLO</KodWaluty>"),
    ("ksef2-country", KSEF_VALID, "<KodKraju>PL</KodKraju>", "<KodKraju>QQ</KodKraju>"),
    ("ksef2-order", KSEF_VALID, "<P_1>2026-02-03</P_1>\n    <P_2>FV/2026/02/0007</P_2>", "<P_2>FV/2026/02/0007</P_2>\n    <P_1>2026-02-03</P_1>"),
    ("ksef2-missing-adnotacje", KSEF_VALID, "<P_23>2</P_23>", ""),
    # KSeF FA(3)
    ("ksef3-unknown", KSEF3_VALID, "<P_6>2026-02-02</P_6>", "<P_6>2026-02-02</P_6><Uwagi>x</Uwagi>"),
    ("ksef3-vat-rate-99", KSEF3_VALID, "<P_12>23</P_12>", "<P_12>99</P_12>"),
    ("ksef3-missing-jst", KSEF3_VALID, "<JST>2</JST>", ""),
    ("ksef3-currency", KSEF3_VALID, "<KodWaluty>PLN</KodWaluty>", "<KodWaluty>ZLO</KodWaluty>"),
    ("ksef3-country", KSEF3_VALID, "<KodKraju>PL</KodKraju>", "<KodKraju>QQ</KodKraju>"),
    # Facturae 3.2.2
    ("facturae-unknown", FACTURAE_VALID, "<Modality>I</Modality>", "<Modality>I</Modality><WrongTag>x</WrongTag>"),
    ("facturae-no-seller-address", FACTURAE_VALID, "<AddressInSpain><Address>Calle Ejemplo 1</Address><PostCode>28001</PostCode><Town>Madrid</Town><Province>Madrid</Province><CountryCode>ESP</CountryCode></AddressInSpain>", ""),
    ("facturae-country", FACTURAE_VALID, "<CountryCode>ESP</CountryCode>", "<CountryCode>XXX</CountryCode>"),
    ("facturae-tax-type", FACTURAE_VALID, "<TaxTypeCode>01</TaxTypeCode>", "<TaxTypeCode>99</TaxTypeCode>"),
    # Veri*factu
    ("verifactu-no-software-block", VERIFACTU_VALID, re.search(r"\s*<sum1:SistemaInformatico>.*?</sum1:SistemaInformatico>", VERIFACTU_VALID, re.S).group(0), ""),
    ("verifactu-invoice-type", VERIFACTU_VALID, "<sum1:TipoFactura>F1</sum1:TipoFactura>", "<sum1:TipoFactura>Z9</sum1:TipoFactura>"),
    ("verifactu-unknown", VERIFACTU_VALID, "<sum1:IDVersion>1.0</sum1:IDVersion>", "<sum1:IDVersion>1.0</sum1:IDVersion><sum1:Extra>x</sum1:Extra>"),
]


def test_schema_defect_suite_has_44_cases_and_valid_bases():
    assert len(SCHEMA_DEFECTS) == 44 and len({c[0] for c in SCHEMA_DEFECTS}) == 44
    for base in {id(c[1]): c[1] for c in SCHEMA_DEFECTS}.values():
        assert run(base)["valid"] is True


@pytest.mark.parametrize("name,base,old,new", SCHEMA_DEFECTS, ids=[c[0] for c in SCHEMA_DEFECTS])
def test_schema_and_code_list_defects_are_rejected_by_official_artefacts(name, base, old, new):
    assert old in base, name
    r = run(base.replace(old, new, 1))
    assert r["valid"] is False, name
    errs = official_errors(r)
    assert errs, (name, r["errors"])
    assert all(e["line"] is None or e["line"] > 0 for e in errs)


# --------------------------------------------------------------------------- official rule reference pages


def test_official_rule_page_shows_every_defining_artefact(client):
    response = client.get("/rules/official/BR-CO-15")
    assert response.status_code == 200
    html = response.text
    assert "Schematron rules for EN16931 (UBL)" in html and "Schematron rules for EN16931 (CII)" in html
    assert "CEN EN 16931 validation artefacts 1.3.16" in html
    assert '<meta name="robots" content="noindex, follow">' in html
    assert " style=" not in html and "<script>" not in html


def test_official_rule_api_and_xrechnung_rule(client):
    body = client.get("/api/v1/rules/official/BR-DE-15").json()
    assert body["bt"] == ["BT-10"] and body["definitions"][0]["version"].startswith("XRechnung 3.0.2")
    assert client.get("/api/v1/rules/official/NOT-A-RULE").status_code == 404


def test_official_rule_url_of_every_reported_issue_resolves(client):
    _status, result = validate_document(FACTURX_BROKEN)
    for issue in result["errors"] + result["warnings"]:
        response = client.get(issue["url"])
        assert response.status_code == 200, issue["url"]


def test_velagrid_only_ids_redirect_and_unknown_ids_404(client):
    response = client.get("/rules/official/XSD-01", follow_redirects=False)
    assert response.status_code == 301 and response.headers["location"] == "/rules/XSD-01"
    assert client.get("/rules/official/NOPE-1").status_code == 404


def test_official_rule_pages_stay_out_of_the_sitemap_and_webhooks_page_is_in(client):
    sitemap = client.get("/sitemap.xml").text
    assert "/rules/official/" not in sitemap and "/integrations/webhooks" in sitemap
    llms = client.get("/llms.txt").text
    assert "/api/v1/webhooks/stripe" in llms and "/integrations/webhooks" in llms
