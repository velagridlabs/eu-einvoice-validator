"""T-056: official Factur-X / ZUGFeRD profile rules, and the Spanish, KSeF, date and checksum edge cases of the
round-2 field benchmark. Fixtures are synthetic (tests/facturx_fixtures.py), no benchmark data."""

from __future__ import annotations

import re

import pytest

from app import official
from app.samples import XRECHNUNG_VALID
from app.validator import parse_iso_date, validate_document
from tests.conftest import FACTURAE_VALID, VERIFACTU_VALID
from tests.facturx_fixtures import URN, facturx_invoice, rule_breaking_lines
from tests.large_invoice import attachment_invoice, line_invoice
from tests.pdf_fixtures import make_pdf
from tests.test_t039_accuracy import KSEF_VALID, _rehash

PROFILES = {"minimum": "MINIMUM", "basicwl": "BASIC WL", "basic": "BASIC", "extended": "EXTENDED"}


def run(xml, profile="auto"):
    status, result = validate_document(xml, profile)
    assert status == 200, result["errors"]
    return result


def ids(result, key="errors"):
    return sorted({i["rule_id"] for i in result[key]})


def issue(result, rule_id, key="errors"):
    return next(i for i in result[key] if i["rule_id"] == rule_id)


# ---------------------------------------------------------------- Factur-X / ZUGFeRD profiles


@pytest.mark.parametrize("profile", PROFILES)
def test_valid_profile_file_runs_its_own_xsd_and_schematron(profile):
    r = run(facturx_invoice(profile))
    ov = r["official_validation"]
    assert r["valid"] is True and ov["status"] == "passed", r["errors"]
    assert ov["scenario"] == f"Factur-X / ZUGFeRD {PROFILES[profile]}" and ov["scenario_source"] == "ferd"
    assert ov["xsd_valid"] is True and ov["schematron_run"] is True
    assert {a["version"] for a in ov["artefacts"]} == {f"Factur-X 1.10.0 {PROFILES[profile]}"}


def test_en16931_profile_keeps_the_cen_rules():
    ov = run(facturx_invoice("en16931"))["official_validation"]
    assert ov["scenario"] == "EN16931 (CII)" and "CEN EN 16931 validation artefacts 1.3.16" in {a["version"] for a in ov["artefacts"]}


@pytest.mark.parametrize("urn,name", [
    ("urn:zugferd.de:2p0:minimum", "MINIMUM"),
    ("urn:zugferd.de:2p0:basicwl", "BASIC WL"),
    ("urn:cen.eu:en16931:2017#compliant#urn:zugferd.de:2p0:basic", "BASIC"),
    ("urn:cen.eu:en16931:2017#conformant#urn:zugferd.de:2p0:extended", "EXTENDED"),
    ("urn:cen.eu:en16931:2017:compliant:factur-x.eu:1p0:basic", "BASIC"),
])
def test_older_guideline_urns_reach_the_same_profile(urn, name):
    profile = next(key for key, value in PROFILES.items() if value == name)
    assert run(facturx_invoice(profile).replace(URN[profile], urn))["official_validation"]["scenario"] == f"Factur-X / ZUGFeRD {name}"


def test_extended_ctc_fr_says_which_rules_are_not_run():
    r = run(facturx_invoice("extended").replace(URN["extended"], "urn:cen.eu:en16931:2017#conformant#urn.cpro.gouv.fr:1p0:extended-ctc-fr"))
    scenario = r["official_validation"]["scenario"]
    assert scenario.startswith("Factur-X / ZUGFeRD EXTENDED") and "EXTENDED-CTC-FR rules (XP Z12-012) are not run" in scenario
    assert "FX-PROFILE-01" not in ids(r) + ids(r, "warnings")


@pytest.mark.parametrize("profile", ["minimum", "basicwl"])
def test_lines_are_refused_in_the_profiles_without_lines(profile):
    """The CII D16B schema used before T-056 accepts this: one of the benchmark's false accepts."""
    line = re.search(r"<ram:IncludedSupplyChainTradeLineItem>.*?</ram:IncludedSupplyChainTradeLineItem>", facturx_invoice("basic"), re.S)
    xml = facturx_invoice(profile).replace("<ram:ApplicableHeaderTradeAgreement>", line.group(0) + "<ram:ApplicableHeaderTradeAgreement>", 1)
    r = run(xml)
    assert r["valid"] is False and "XSD-01" in ids(r)
    assert issue(r, "XSD-01")["source"] == f"xsd:Factur-X 1.10.0 {PROFILES[profile]}"


@pytest.mark.parametrize("profile", PROFILES)
def test_missing_seller_country_is_found_in_every_profile(profile):
    r = run(facturx_invoice(profile).replace("<ram:CountryID>FR</ram:CountryID>", "", 1))
    assert r["valid"] is False and any(i["source"].startswith("schematron:Factur-X 1.10.0") or i["source"].startswith("xsd:Factur-X 1.10.0")
                                       for i in r["errors"])


def test_extended_sub_lines_pass_extended_and_fail_the_core_rules():
    """GROUP lines repeat the sum of their DETAIL lines. Judged by CEN core rules, such files were false rejects."""
    xml = facturx_invoice("extended", 3, sub_lines=True)
    r = run(xml)
    assert r["valid"] is True, r["errors"]
    assert not [w for w in r["warnings"] if w["source"] == "velagrid"]  # our own line sums know sub-lines too
    core = run(xml.replace(URN["extended"], URN["en16931"]))
    assert "BR-CO-10" in ids(core)


def test_finding_points_at_the_exact_element_and_line():
    xml = facturx_invoice("extended", 3)
    second = xml.index("<ram:LineID>2</ram:LineID>")
    xml = xml[:second] + xml[second:].replace("<ram:CategoryCode>S</ram:CategoryCode>", "", 1)
    r = run(xml)
    found = [i for i in r["errors"] if "IncludedSupplyChainTradeLineItem[2]" in (i["xpath"] or "")]
    assert found, r["errors"]
    assert found[0]["xpath"].startswith("/rsm:CrossIndustryInvoice") and found[0]["line"] == xml[:second].count("\n") + 1


def test_hybrid_pdf_uses_the_profile_rules(client):
    pdf = make_pdf([("factur-x.xml", facturx_invoice("basicwl"))])
    body = client.post("/api/v1/validate-pdf", content=pdf, headers={"Content-Type": "application/pdf"}).json()
    assert body["official_validation"]["scenario"] == "Factur-X / ZUGFeRD BASIC WL" and body["valid"] is True, body["errors"]


def test_official_rule_page_exists_for_a_profile_rule(client):
    """FX-SCH-* rules exist only in the Factur-X artefacts."""
    rule_id = next(r for r in sorted(official.get_engine().rule_ids()) if r.startswith("FX-SCH-A"))
    body = client.get(f"/api/v1/rules/official/{rule_id}").json()
    assert any("Factur-X" in d["version"] for d in body["definitions"])
    assert client.get(f"/rules/official/{rule_id}").status_code == 200


# ---------------------------------------------------------------- memory and time bounds


@pytest.fixture
def engine():
    eng = official.OfficialEngine()
    assert eng.load(), eng.error
    return eng


def test_profile_stylesheets_compile_on_demand_and_extended_never_stacks(engine):
    """Every stylesheet at once needs about 200 MiB of heap, the cap is 160: residency is what keeps T-052's limit."""
    assert not official.FACTURX_SHEETS & engine.resident() and set(engine._families) == {"ubl", "cii"}
    for profile, families in (("basic", {"ubl", "cii", "basic"}), ("minimum", {"ubl", "cii", "minimum"}), ("extended", {"cii", "extended"})):
        assert engine.validate_raw(facturx_invoice(profile).encode(), "cii").status == "passed"
        assert set(engine._families) == families and len(official.FACTURX_SHEETS & engine.resident()) == 1
    assert engine.validate_raw(XRECHNUNG_VALID.encode(), "ubl").status == "passed"
    assert set(engine._families) == {"ubl", "cii"}


@pytest.mark.parametrize("name,doc,syntax,expected", [
    ("600 UBL lines", line_invoice(600), "ubl", {"ubl", "cii"}),
    ("2 MB attachment, few tags", attachment_invoice(2 * 2**20), "ubl", {"ubl", "cii"}),
    ("600 CII lines", facturx_invoice("en16931", 600).encode(), "cii", {"cii"}),
    ("600 BASIC lines", facturx_invoice("basic", 600).encode(), "cii", {"basic"}),
    ("600 EXTENDED lines", facturx_invoice("extended", 600).encode(), "cii", {"extended"}),
])
def test_room_for_a_large_document_is_made_before_it_is_parsed(engine, monkeypatch, name, doc, syntax, expected):
    """Found under load: a big tree parsed on top of the previous document's EXTENDED rules overran the heap."""
    assert engine.validate_raw(facturx_invoice("extended").encode(), "cii").status == "passed"
    make_room, at_parse = engine._make_room, []

    def spy(family, *, large):
        result = make_room(family, large=large)
        at_parse.append((large, set(engine._families)))
        return result

    monkeypatch.setattr(engine, "_make_room", spy)
    assert engine.validate_raw(doc, syntax).status == "passed"
    assert len(at_parse) == 1 and at_parse[0][0] is True
    assert at_parse[0][1] <= expected | {"cii"} and (syntax != "cii" or at_parse[0][1] == expected)


def test_dropping_a_profile_also_drops_its_saxon_processor(engine):
    """A processor keeps about 1 MiB of each stylesheet it compiled: reusing it killed the worker after ~90 swaps."""
    assert engine.validate_raw(facturx_invoice("basic").encode(), "cii").status == "passed"
    first = engine._families["basic"].saxon
    assert first is not engine._families["cii"].saxon
    assert engine.validate_raw(facturx_invoice("minimum").encode(), "cii").status == "passed"
    assert engine.validate_raw(facturx_invoice("basic").encode(), "cii").status == "passed"
    assert engine._families["basic"].saxon is not first


def test_location_override_changes_nothing_but_whitespace(engine):
    """The shipped stylesheet and our wrapper must report the same findings at the same places."""
    from saxonche import PySaxonProcessor
    xml = facturx_invoice("basic", 4, lines_xml=rule_breaking_lines(4))
    location = official.FACTURX_SCENARIOS["basic"].schematrons[0].location
    finding = re.compile(r'<svrl:(?:failed-assert|successful-report)\b.*?</svrl:(?:failed-assert|successful-report)>', re.S)
    with PySaxonProcessor(license=False) as proc:
        node, path, xslt = proc.parse_xml(xml_text=xml), official.SCHEMAS_DIR / location, proc.new_xslt30_processor()
        plain = xslt.compile_stylesheet(stylesheet_file=str(path)).transform_to_string(xdm_node=node)
        wrapped = xslt.compile_stylesheet(stylesheet_text=official.FACTURX_WRAPPER.format(path.as_uri())).transform_to_string(xdm_node=node)
    plain, wrapped = ([re.sub(r"\s+", " ", re.sub(r">\s+<", "><", f)) for f in finding.findall(s)] for s in (plain, wrapped))
    assert len(plain) >= 8 and plain == wrapped


@pytest.mark.parametrize("profile", ["basic", "extended"])
def test_near_limit_profile_invoices_get_a_report(profile):
    assert run(facturx_invoice(profile, 2_500))["valid"] is True
    broken = run(facturx_invoice(profile, 2_500, lines_xml=rule_breaking_lines(2_500)))
    assert broken["valid"] is False and broken["official_validation"]["schematron_run"] is True


# ---------------------------------------------------------------- ES-SUM-01


def verifactu(regime="01", *, importe="968.00", cuota="168.00"):
    return _rehash(VERIFACTU_VALID.replace("<sum1:ClaveRegimen>01<", f"<sum1:ClaveRegimen>{regime}<")
                   .replace("<sum1:ImporteTotal>968.00", f"<sum1:ImporteTotal>{importe}")
                   .replace("<sum1:CuotaTotal>168.00", f"<sum1:CuotaTotal>{cuota}"))


@pytest.mark.parametrize("regime", ["03", "05", "06", "08", "09"])
def test_special_regimes_are_not_summed_as_in_aeat(regime):
    """Margin scheme, travel agencies and so on: the total holds an amount the breakdown does not show."""
    r = run(verifactu(regime, importe="1500.00"))
    assert r["valid"] is True and "ES-SUM-01" not in ids(r, "warnings"), r["errors"]
    assert any(f"ClaveRegimen {regime} (special regime)" in line for line in r["info"])


@pytest.mark.parametrize("importe", ["969.00", "977.99", "1500.00"])
def test_general_regime_totals_must_still_add_up(importe):
    r = run(verifactu("01", importe=importe))
    assert ids(r) == ["ES-SUM-01"]
    assert ("AEAT tolerates" in issue(r, "ES-SUM-01")["message"]) is (importe != "1500.00")


def test_one_stop_shop_vat_in_both_totals_is_a_warning():
    r = run(verifactu("17", importe="1008.00", cuota="208.00"))
    assert r["valid"] is True and "ES-SUM-01" in ids(r, "warnings"), r["errors"]
    assert "ES-SUM-01" in ids(run(verifactu("17", importe="1008.00")))  # only one total is off: not OSS VAT


def test_facturae_withholding_deducted_only_from_the_amount_due_is_a_warning():
    xml = FACTURAE_VALID.replace("<TotalTaxesWithheld>0.00", "<TotalTaxesWithheld>120.00")
    paid = xml.replace("<TotalOutstandingAmount>968.00</TotalOutstandingAmount><TotalExecutableAmount>968.00",
                       "<TotalOutstandingAmount>848.00</TotalOutstandingAmount><TotalExecutableAmount>848.00")
    assert paid != xml
    r = run(paid)
    assert r["valid"] is True and "ES-SUM-01" in ids(r, "warnings"), r["errors"]
    assert "ES-SUM-01" in ids(run(xml))  # the amount due ignores the withholding as well: a real error


# ---------------------------------------------------------------- KSeF


@pytest.mark.parametrize("good,bad,rule_id", [("5260314519", "5260314518", "KSEF-NIP-01"), ("7700123412", "7700123413", "KSEF-NIP-02")])
def test_ksef_nip_checksum_stays_an_error(good, bad, rule_id):
    """KSeF production verifies the NIP, so this one checksum is not downgraded to a warning."""
    assert good in KSEF_VALID
    r = run(KSEF_VALID.replace(good, bad))
    assert rule_id in ids(r) and "KSeF production verifies" in issue(r, rule_id)["message"]
    assert r["identifier_warnings"] is None


def correction(kind, p_15):
    xml = re.sub(r"<RodzajFaktury>[^<]*", f"<RodzajFaktury>{kind}", KSEF_VALID)
    xml = re.sub(r"\s*<P_1[34]_\d[^>]*>[^<]*</P_1[34]_\d[^>]*>", "", xml)
    xml = re.sub(r"\s*<FaWiersz>.*?</FaWiersz>", "", xml, flags=re.S)
    return re.sub(r"<P_15>[^<]*", f"<P_15>{p_15}", xml)


@pytest.mark.parametrize("kind", ["KOR", "KOR_ZAL", "KOR_ROZ"])
def test_ksef_zero_correction_needs_no_vat_buckets(kind):
    r = run(correction(kind, "0"))
    assert "KSEF-SUM-01" not in ids(r) + ids(r, "warnings")


@pytest.mark.parametrize("kind,key", [("KOR", "warnings"), ("KOR_ZAL", "errors"), ("KOR_ROZ", "errors")])
def test_ksef_correction_amount_without_buckets(kind, key):
    other = "errors" if key == "warnings" else "warnings"
    r = run(correction(kind, "-123.00"))
    assert "KSEF-SUM-01" in ids(r, key) and "KSEF-SUM-01" not in ids(r, other)


# ---------------------------------------------------------------- FMT-DATE-01


@pytest.mark.parametrize("value,ok", [
    ("2026-01-15", True), ("2026-01-15Z", True), ("2026-01-15+01:00", True), ("2026-01-15-14:00", True),
    ("2026-02-30Z", False), ("2026-01-15+14:30", False), ("2026-01-15+1:00", False), ("2026-01-15 Z", False),
    ("2026-01-15T00:00:00Z", False), ("15.01.2026", False), ("", False), (None, False),
])
def test_xs_date_accepts_a_time_zone(value, ok):
    assert (parse_iso_date(value) is not None) is ok


def test_ubl_date_with_time_zone_is_valid():
    date = re.search(r"<cbc:IssueDate>([^<]+)", XRECHNUNG_VALID).group(1)
    for suffix in ("Z", "+01:00"):
        r = run(XRECHNUNG_VALID.replace(f"<cbc:IssueDate>{date}", f"<cbc:IssueDate>{date}{suffix}"))
        assert r["valid"] is True and "FMT-DATE-01" not in ids(r), r["errors"]


# ---------------------------------------------------------------- checksum warnings


BAD_IBAN = FACTURAE_VALID.replace("ES9121000418450200051332", "ES9121000418450200051333")


def test_checksum_warning_says_it_is_not_a_rejection(client):
    body = client.post("/api/v1/validate", content=BAD_IBAN.encode(), headers={"Content-Type": "application/xml"}).json()
    assert body["valid"] is True and body["status"] == "WARN" and body["official_validation"]["status"] == "passed"
    assert body["identifier_warnings"] == {
        "rule_ids": ["IBAN-MOD97"], "identifiers": ["IBAN"], "count": 1, "affects_valid": False,
        "note": "Not a rejection: check the IBAN for typos. Official validation does not test this."}


def test_checksum_warning_beside_a_real_error_is_not_blamed_for_it():
    r = run(BAD_IBAN.replace("<InvoiceTotal>968.00", "<InvoiceTotal>969.00").replace("<BIC>CAIXESBBXXX", "<BIC>CAIXESB"))
    assert r["valid"] is False and r["identifier_warnings"]["affects_valid"] is False
    assert r["identifier_warnings"]["note"].startswith("The IBAN and BIC warning is not why this invoice fails.")


def test_no_note_without_identifier_warnings():
    assert run(FACTURAE_VALID)["identifier_warnings"] is None


def test_note_is_rendered_with_and_without_javascript(client):
    html = client.post("/validate", data={"xml": BAD_IBAN, "profile": "auto"}).text
    assert '<p class="id-note">Not a rejection: check the IBAN for typos.' in html
    js = client.get("/static/app.js").text
    assert "result.identifier_warnings.note" in js and "id-note" in js


# ---------------------------------------------------------------- claims


def test_scope_names_the_profiles_and_the_gaps(client):
    scope = client.get("/api/v1/health").json()["verdict_scope"]
    assert "MINIMUM, BASIC WL, BASIC and EXTENDED" in scope and "not yet the FeRD" not in scope
    assert "not run yet" not in client.get("/llms.txt").text
