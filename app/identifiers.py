"""Deterministic identifier checks: EU VAT IDs, IBAN, BIC, NIP, NIF/CIF/NIE, SIREN/SIRET, Leitweg-ID.

Every function is pure, takes a string, and never raises on bad input.
"""

from __future__ import annotations

import re

ISO_3166_ALPHA2: frozenset[str] = frozenset(
    """AD AE AF AG AI AL AM AO AQ AR AS AT AU AW AX AZ BA BB BD BE BF BG BH BI BJ BL BM BN BO BQ BR BS
    BT BV BW BY BZ CA CC CD CF CG CH CI CK CL CM CN CO CR CU CV CW CX CY CZ DE DJ DK DM DO DZ EC EE EG
    EH ER ES ET FI FJ FK FM FO FR GA GB GD GE GF GG GH GI GL GM GN GP GQ GR GS GT GU GW GY HK HM HN HR
    HT HU ID IE IL IM IN IO IQ IR IS IT JE JM JO JP KE KG KH KI KM KN KP KR KW KY KZ LA LB LC LI LK LR
    LS LT LU LV LY MA MC MD ME MF MG MH MK ML MM MN MO MP MQ MR MS MT MU MV MW MX MY MZ NA NC NE NF NG
    NI NL NO NP NR NU NZ OM PA PE PF PG PH PK PL PM PN PR PS PT PW PY QA RE RO RS RU RW SA SB SC SD SE
    SG SH SI SJ SK SL SM SN SO SR SS ST SV SX SY SZ TC TD TF TG TH TJ TK TL TM TN TO TR TT TV TW TZ UA
    UG UM US UY UZ VA VC VE VG VI VN VU WF WS XK YE YT ZA ZM ZW""".split()
)

# VAT prefixes are ISO 3166-1 alpha-2 except Greece ("EL") and Northern Ireland ("XI").
VAT_PREFIXES: frozenset[str] = ISO_3166_ALPHA2 | {"EL", "XI"}

EU_VAT_PATTERNS: dict[str, re.Pattern[str]] = {
    code: re.compile(pattern)
    for code, pattern in {
        "AT": r"U\d{8}",
        "BE": r"[01]\d{9}",
        "BG": r"\d{9,10}",
        "CY": r"\d{8}[A-Z]",
        "CZ": r"\d{8,10}",
        "DE": r"\d{9}",
        "DK": r"\d{8}",
        "EE": r"\d{9}",
        "EL": r"\d{9}",
        "ES": r"[A-Z0-9]\d{7}[A-Z0-9]",
        "FI": r"\d{8}",
        "FR": r"[A-HJ-NP-Z0-9]{2}\d{9}",
        "HR": r"\d{11}",
        "HU": r"\d{8}",
        "IE": r"\d{7}[A-W][A-I]?|\d[A-Z+*]\d{5}[A-W]",
        "IT": r"\d{11}",
        "LT": r"\d{9}|\d{12}",
        "LU": r"\d{8}",
        "LV": r"\d{11}",
        "MT": r"\d{8}",
        "NL": r"\d{9}B\d{2}",
        "PL": r"\d{10}",
        "PT": r"\d{9}",
        "RO": r"\d{2,10}",
        "SE": r"\d{10}01",
        "SI": r"\d{8}",
        "SK": r"\d{10}",
        "XI": r"\d{9}|\d{12}|GD\d{3}|HA\d{3}",
    }.items()
}

# ISO 13616 IBAN lengths (EU/EEA + common SEPA members).
IBAN_LENGTHS: dict[str, int] = {
    "AD": 24, "AT": 20, "BE": 16, "BG": 22, "CH": 21, "CY": 28, "CZ": 24, "DE": 22, "DK": 18,
    "EE": 20, "ES": 24, "FI": 18, "FO": 18, "FR": 27, "GB": 22, "GI": 23, "GL": 18, "GR": 27,
    "HR": 21, "HU": 28, "IE": 22, "IS": 26, "IT": 27, "LI": 21, "LT": 20, "LU": 20, "LV": 21,
    "MC": 27, "MT": 31, "NL": 18, "NO": 15, "PL": 28, "PT": 25, "RO": 24, "SE": 24, "SI": 19,
    "SK": 24, "SM": 27, "VA": 22,
}

BIC_RE = re.compile(r"^[A-Z]{4}([A-Z]{2})[A-Z0-9]{2}(?:[A-Z0-9]{3})?$")
NIF_LETTERS = "TRWAGMYFPDXBNJZSQVHLCKE"
LEITWEG_RE = re.compile(r"^(\d{2,12})(?:-([A-Za-z0-9]{1,30}))?-(\d{2})$")


def _compact(value: str | None) -> str:
    return re.sub(r"[\s.\-]", "", value or "").upper()


def _alnum_to_digits(value: str) -> str:
    return "".join(str(int(ch, 36)) for ch in value)


# --------------------------------------------------------------------------- IBAN / BIC


def iban_is_valid(value: str | None) -> tuple[bool, str]:
    """ISO 13616 IBAN: country length + mod-97 == 1. Returns (ok, reason)."""
    iban = _compact(value)
    if not re.fullmatch(r"[A-Z]{2}\d{2}[A-Z0-9]{10,30}", iban):
        return False, "not an IBAN pattern (CCkk + 10–30 alphanumerics)"
    expected = IBAN_LENGTHS.get(iban[:2])
    if expected is not None and len(iban) != expected:
        return False, f"{iban[:2]} IBANs are {expected} characters, got {len(iban)}"
    rearranged = iban[4:] + iban[:4]
    if int(_alnum_to_digits(rearranged)) % 97 != 1:
        return False, "mod-97 checksum does not equal 1"
    return True, "ok"


def iban_check_digits(country: str, bban: str) -> str:
    """Compute the two IBAN check digits for a BBAN (used to build fixtures and fixes)."""
    numeric = _alnum_to_digits(_compact(bban) + country.upper() + "00")
    return f"{98 - int(numeric) % 97:02d}"


def bic_is_valid(value: str | None) -> tuple[bool, str]:
    bic = _compact(value)
    match = BIC_RE.fullmatch(bic)
    if not match:
        return False, "BIC must be 8 or 11 characters: 4 bank letters, 2 country letters, 2 location, optional 3 branch"
    if match.group(1) not in ISO_3166_ALPHA2:
        return False, f"country code {match.group(1)} is not ISO 3166-1"
    return True, "ok"


# --------------------------------------------------------------------------- national IDs


def nip_is_valid(value: str | None) -> bool:
    """Polish NIP: 10 digits, weights 6-5-7-2-3-4-5-6-7, sum mod 11 equals the 10th digit."""
    nip = re.sub(r"[\s\-]", "", value or "")
    if nip.upper().startswith("PL"):
        nip = nip[2:]
    if not re.fullmatch(r"\d{10}", nip):
        return False
    weights = (6, 5, 7, 2, 3, 4, 5, 6, 7)
    checksum = sum(int(d) * w for d, w in zip(nip, weights)) % 11
    return checksum != 10 and checksum == int(nip[9])


def nip_check_digit(first9: str) -> int | None:
    weights = (6, 5, 7, 2, 3, 4, 5, 6, 7)
    checksum = sum(int(d) * w for d, w in zip(first9, weights)) % 11
    return None if checksum == 10 else checksum


def es_nif_kind(value: str | None) -> str | None:
    """Spanish tax ID check. Returns 'DNI', 'NIE' or 'CIF' when valid, otherwise None."""
    nif = _compact(value)
    if nif.startswith("ES") and len(nif) == 11:
        nif = nif[2:]
    if re.fullmatch(r"\d{8}[A-Z]", nif):
        return "DNI" if NIF_LETTERS[int(nif[:8]) % 23] == nif[8] else None
    if re.fullmatch(r"[XYZ]\d{7}[A-Z]", nif):
        number = str("XYZ".index(nif[0])) + nif[1:8]
        return "NIE" if NIF_LETTERS[int(number) % 23] == nif[8] else None
    if re.fullmatch(r"[ABCDEFGHJNPQRSUVW]\d{7}[0-9A-J]", nif):
        digits = nif[1:8]
        even = sum(int(d) for d in digits[1::2])
        odd = sum(sum(divmod(int(d) * 2, 10)) for d in digits[0::2])
        control = (10 - (even + odd) % 10) % 10
        letter = "JABCDEFGHI"[control]
        last = nif[8]
        if nif[0] in "PQRSNW":
            ok = last == letter
        elif nif[0] in "ABEH":
            ok = last == str(control)
        else:
            ok = last in (str(control), letter)
        return "CIF" if ok else None
    return None


def luhn_is_valid(digits: str) -> bool:
    if not digits.isdigit():
        return False
    total = 0
    for index, ch in enumerate(reversed(digits)):
        n = int(ch)
        if index % 2 == 1:
            n *= 2
            if n > 9:
                n -= 9
        total += n
    return total % 10 == 0


def siren_siret_is_valid(value: str | None) -> tuple[bool, str]:
    raw = re.sub(r"\s", "", value or "")
    if re.fullmatch(r"\d{9}", raw):
        return (luhn_is_valid(raw), "SIREN")
    if re.fullmatch(r"\d{14}", raw):
        return (luhn_is_valid(raw), "SIRET")
    return False, "format"


def de_vat_is_valid(nine: str) -> bool:
    """German USt-IdNr check digit (ISO 7064 MOD 11,10)."""
    product = 10
    for ch in nine[:8]:
        total = (int(ch) + product) % 10 or 10
        product = (2 * total) % 11
    check = (11 - product) % 10
    return check == int(nine[8])


def fr_vat_key(siren: str) -> int:
    return (12 + 3 * (int(siren) % 97)) % 97


def it_vat_is_valid(eleven: str) -> bool:
    return luhn_is_valid(eleven)


def vat_id_check(value: str | None) -> tuple[bool, str]:
    """EU VAT identifier format + national check digit where the algorithm is public."""
    vat = _compact(value)
    if len(vat) < 4:
        return False, "too short"
    prefix, body = vat[:2], vat[2:]
    pattern = EU_VAT_PATTERNS.get(prefix)
    if pattern is None:
        return True, f"{prefix} is not an EU member-state prefix; format not checked"
    if not pattern.fullmatch(body):
        return False, f"does not match the {prefix} VAT number format"
    if prefix == "DE" and not de_vat_is_valid(body):
        return False, "German USt-IdNr check digit (MOD 11,10) is wrong"
    if prefix == "FR" and body[:2].isdigit() and int(body[:2]) != fr_vat_key(body[2:]):
        return False, "French VAT key does not match the SIREN"
    if prefix == "PL" and not nip_is_valid(body):
        return False, "Polish NIP mod-11 checksum is wrong"
    if prefix == "IT" and not it_vat_is_valid(body):
        return False, "Italian Partita IVA check digit is wrong"
    if prefix == "ES" and es_nif_kind(body) is None:
        return False, "Spanish NIF/CIF control character is wrong"
    return True, "ok"


def leitweg_check(value: str | None) -> tuple[bool, bool]:
    """German Leitweg-ID. Returns (format_ok, check_digits_ok) using ISO 7064 MOD 97-10."""
    raw = (value or "").strip()
    match = LEITWEG_RE.fullmatch(raw)
    if not match:
        return False, False
    body = match.group(1) + (match.group(2) or "").upper()
    numeric = _alnum_to_digits(body + match.group(3))
    return True, int(numeric) % 97 == 1


def leitweg_check_digits(coarse: str, fine: str = "") -> str:
    numeric = _alnum_to_digits(coarse + fine.upper() + "00")
    return f"{98 - int(numeric) % 97:02d}"
