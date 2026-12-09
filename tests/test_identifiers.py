from __future__ import annotations

import pytest

from app.identifiers import (
    bic_is_valid,
    de_vat_is_valid,
    es_nif_kind,
    fr_vat_key,
    iban_check_digits,
    iban_is_valid,
    leitweg_check,
    leitweg_check_digits,
    nip_check_digit,
    nip_is_valid,
    siren_siret_is_valid,
    vat_id_check,
)


@pytest.mark.parametrize("iban", ["DE89370400440532013000", "FR1420041010050500013M02606", "PL61109010140000071219812874",
                                  "ES9121000418450200051332", "de89 3704 0044 0532 0130 00"])
def test_iban_mod97_valid(iban):
    assert iban_is_valid(iban)[0] is True


def test_iban_single_digit_typo_fails_mod97():
    ok, reason = iban_is_valid("FR1420041010050500013M02607")
    assert ok is False and "mod-97" in reason


def test_iban_wrong_country_length_fails():
    ok, reason = iban_is_valid("DE8937040044053201300")
    assert ok is False and "22 characters" in reason


def test_iban_check_digit_generator_roundtrips():
    digits = iban_check_digits("PL", "109010140000071219812874")
    assert iban_is_valid(f"PL{digits}109010140000071219812874")[0]


@pytest.mark.parametrize("bic,ok", [("COBADEFFXXX", True), ("DEUTDEFF", True), ("COBADEF", False), ("COBAZZFF", False), ("1OBADEFF", False)])
def test_bic_iso9362(bic, ok):
    assert bic_is_valid(bic)[0] is ok


def test_nip_mod11_valid_and_invalid():
    assert nip_is_valid("5260314519")
    assert nip_is_valid("PL 526-031-45-19")
    assert not nip_is_valid("5260314518")
    assert not nip_is_valid("52603145")


def test_nip_checksum_ten_is_never_valid():
    # Find a 9-digit prefix whose weighted sum mod 11 == 10: no 10th digit can make it valid.
    prefix = next(f"{n:09d}" for n in range(100000000, 100001000) if nip_check_digit(f"{n:09d}") is None)
    assert not any(nip_is_valid(prefix + str(d)) for d in range(10))


@pytest.mark.parametrize("value,kind", [("12345678Z", "DNI"), ("X1234567L", "NIE"), ("B87654323", "CIF"), ("A58818501", "CIF"),
                                        ("ESB87654323", "CIF"), ("12345678A", None), ("B87654324", None), ("P1234567X", None)])
def test_spanish_nif_cif_nie(value, kind):
    assert es_nif_kind(value) == kind


def test_siren_siret_luhn():
    assert siren_siret_is_valid("123456782") == (True, "SIREN")
    assert siren_siret_is_valid("12345678200002") == (True, "SIRET")
    assert siren_siret_is_valid("123456789")[0] is False
    assert siren_siret_is_valid("1234")[1] == "format"


def test_eu_vat_formats_and_check_digits():
    assert de_vat_is_valid("812345673")
    assert vat_id_check("DE812345673")[0]
    assert not vat_id_check("DE812345674")[0]
    assert fr_vat_key("123456782") == 11
    assert vat_id_check("FR11123456782")[0]
    assert not vat_id_check("FR12123456782")[0]
    assert vat_id_check("NL123456789B01")[0]
    assert not vat_id_check("NL123456789")[0]
    assert vat_id_check("PL5260314519")[0]
    assert not vat_id_check("PL5260314518")[0]
    assert vat_id_check("ATU12345678")[0]
    assert vat_id_check("ESB87654323")[0]
    assert vat_id_check("CHE123456789")[0]  # non-EU prefix: format not enforced


def test_leitweg_id_mod97_10():
    assert leitweg_check("04011000-1234512345-06") == (True, True)
    assert leitweg_check("04011000-1234512345-07") == (True, False)
    assert leitweg_check("not-a-leitweg") == (False, False)
    assert leitweg_check(f"991-12345-{leitweg_check_digits('991', '12345')}") == (True, True)
