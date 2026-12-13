"""Rebuild app/schemas/ (the offline official validation bundle) from pinned upstream sources.

Usage:
    python -I scripts/vendor_schemas.py <sources_dir> [app/schemas]
    python -I scripts/vendor_schemas.py <sources_dir> app/schemas --only factur-x   # refresh that folder, keep the rest

<sources_dir> must contain the upstream artefacts exactly as published (see SOURCES below):

    kosit/xrechnung-3.0.2-validator-configuration-2026-08-31.zip   (GitHub release, KoSIT)
    ksef-docs/                                                      (git checkout of CIRFMF/ksef-docs)
    facturae/Facturaev3_2.xml Facturaev3_2_1.xml Facturaev3_2_2.xml (facturae.gob.es)
    verifactu/SuministroInformacion.xsd SuministroLR.xsd            (sede.agenciatributaria.gob.es)
    w3c/xmldsig-core-schema.xsd                                     (w3.org)
    mustang/                                                        (git checkout of ZUGFeRD/mustangproject, commit below)

The only edits made to upstream files are `schemaLocation` rewrites from absolute http(s) URLs to the bundled
relative copy, so libxml2 never has a reason to touch the network. Every rewrite is recorded in the manifest.
The script is deterministic: same inputs -> byte-identical bundle and manifest.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import sys
import zipfile
from pathlib import Path

KOSIT_ZIP = "kosit/xrechnung-3.0.2-validator-configuration-2026-08-31.zip"
KOSIT_KEEP = re.compile(
    r"^(scenarios\.xml|CHANGELOG\.md|README\.md"
    r"|resources/ubl/2\.1/xsd/common/[^/]+\.xsd"
    r"|resources/ubl/2\.1/xsd/maindoc/UBL-(Invoice|CreditNote)-2\.1\.xsd"
    r"|resources/cii/16b/xsd/[^/]+\.xsd"
    r"|resources/ubl/2\.1/xsl/EN16931-UBL-validation\.xsl"
    r"|resources/cii/16b/xsl/EN16931-CII-validation\.xsl"
    r"|resources/xrechnung/3\.0\.2/xsl/XRechnung-(UBL|CII)-validation\.xsl)$"
)
# Factur-X / ZUGFeRD profiles with their own FeRD / FNFE-MPE rules. EN 16931 (COMFORT) is not listed: its guideline is
# the plain EN 16931 URN, which the KoSIT scenario judges with the CEN artefacts.
FACTURX_PROFILES = ("MINIMUM", "BASIC-WL", "BASIC", "EXTENDED")
FACTURX_NOTICE = """Factur-X 1.10.0 / ZUGFeRD XML Schemas and Schematron rules (compiled XSLT and code lists)

Published by FeRD (Forum elektronische Rechnung Deutschland) and FNFE-MPE (Forum National de la Facture
Electronique et des Marches Publics Electroniques).
Licensed under the Apache License, Version 2.0 (see LICENSE in this folder);
FeRD terms: https://ferd-net.de/en/ueber-uns/ressourcen-1/veroeffentlichungen/disclaimer-and-rights-of-use-zugferd

Copied unmodified from the Mustang project (Copyright 2014 Jochen Staerk, Apache License 2.0),
https://github.com/ZUGFeRD/mustangproject, commit 9728e23956a93bf312dfde66aaded2cd415c6484, folders
validator/src/main/resources/schema/ZF_260 and validator/src/main/resources/xslt/ZF_260.
"""
KSEF_BASE_URL = "http://crd.gov.pl/xml/schematy/dziedzinowe/mf/2022/01/05/eD/DefinicjeTypy/"
XMLDSIG_URL = "http://www.w3.org/TR/xmldsig-core/xmldsig-core-schema.xsd"

SOURCES = {
    "kosit-xrechnung": {
        "name": "KoSIT Validator Configuration XRechnung 3.0.2 (release 2026-08-31)",
        "contains": [
            "OASIS UBL 2.1 Invoice + CreditNote XSD (os-UBL-2.1)",
            "UN/CEFACT CII D16B (SCRDM uncoupled) XSD",
            "CEN EN 16931 validation artefacts 1.3.16 (compiled Schematron XSLT, UBL + CII)",
            "XRechnung 3.0.2 Schematron 2.6.0 (compiled XSLT, UBL + CII)",
            "scenarios.xml (scenario matching + customLevel severity overrides, as used by KoSIT Validator 1.6.3)",
        ],
        "url": "https://github.com/itplr-kosit/validator-configuration-xrechnung/releases/tag/release-2026-08-31",
        "licenses": {
            "configuration + XRechnung Schematron": "Apache-2.0 (KoSIT)",
            "CEN EN 16931 validation artefacts": "EUPL-1.2 (CEN/TC 434, ConnectingEurope/eInvoicing-EN16931)",
            "UBL 2.1 XSD": "OASIS IPR Policy (Copyright OASIS Open 2013; redistribution of unmodified schemas permitted)",
            "UN/CEFACT CII D16B XSD": "UNECE / UN/CEFACT (free of charge for any use)",
        },
    },
    "ksef": {
        "name": "Polish KSeF logical structures FA(2) 1-0E and FA(3) 1-0E (+ DefinicjeTypy v10-0E)",
        "url": "https://github.com/CIRFMF/ksef-docs (faktury/schemy/FA), commit 5e35900ad2a5aff16fd82a6ed63b87a92c15f38a",
        "licenses": {"all": "MIT (Copyright (c) 2025 Ministerstwo Finansów)"},
    },
    "facturae": {
        "name": "Spanish Facturae 3.2, 3.2.1 and 3.2.2 XSD",
        "url": "https://www.facturae.gob.es/content/dam/facturae/formato/versiones/ (downloaded 2026-12-11)",
        "licenses": {"all": "Official public format of the Government of Spain (Orden HAP/1650/2015); freely published"},
    },
    "verifactu": {
        "name": "Spanish AEAT Veri*factu SuministroLR / SuministroInformacion XSD",
        "url": "https://www2.agenciatributaria.gob.es/static_files/common/internet/dep/aplicaciones/es/aeat/tike/cont/ws/ (downloaded 2026-12-11)",
        "licenses": {"all": "Official public schema of the Agencia Estatal de Administración Tributaria; freely published"},
    },
    "factur-x": {
        "name": "Factur-X 1.10.0 / ZUGFeRD per-profile XSD and Schematron (MINIMUM, BASIC WL, BASIC, EXTENDED)",
        "contains": [
            "Factur-X profile XML Schemas",
            "Factur-X profile Schematron 1.10.0 (release 2026-12-08, effective 2027-01-04), compiled XSLT + code lists",
        ],
        "url": "https://github.com/ZUGFeRD/mustangproject, commit 9728e23956a93bf312dfde66aaded2cd415c6484 (validator resources ZF_260)",
        "licenses": {"all": "Apache-2.0 (FeRD / FNFE-MPE; redistributed by the Mustang project, Apache-2.0)"},
    },
    "w3c-xmldsig": {
        "name": "W3C XML Signature core schema (imported by Facturae and Veri*factu)",
        "url": XMLDSIG_URL,
        "licenses": {"all": "W3C Software and Document License"},
    },
}


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def write(out: Path, rel: str, data: bytes, files: dict, source: str, rewrites: list[str] | None = None) -> None:
    dest = out / rel
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(data)
    files[rel] = {"sha256": sha256(data), "bytes": len(data), "source": source, **({"rewrites": rewrites} if rewrites else {})}


def rewrite(data: bytes, old: str, new: str, log: list[str]) -> bytes:
    if old.encode() in data:
        log.append(f"schemaLocation {old} -> {new}")
        data = data.replace(f'schemaLocation="{old}"'.encode(), f'schemaLocation="{new}"'.encode())
    return data


def vendor_facturx(src: Path, out: Path, files: dict) -> None:
    res = src / "mustang/validator/src/main/resources"
    for profile in FACTURX_PROFILES:
        for xsd in sorted((res / "schema/ZF_260" / profile).glob("*.xsd")):
            write(out, f"factur-x/{profile}/{xsd.name}", xsd.read_bytes(), files, "factur-x")
        for name in (f"FACTUR-X_{profile}.xslt", f"FACTUR-X_{profile}_codedb.xml"):
            write(out, f"factur-x/{profile}/{name}", (res / "xslt/ZF_260" / name).read_bytes(), files, "factur-x")
    write(out, "factur-x/LICENSE", (src / "mustang/LICENSE").read_bytes(), files, "factur-x")
    write(out, "factur-x/NOTICE", FACTURX_NOTICE.encode(), files, "factur-x")


def refresh_facturx(src: Path, out: Path) -> None:
    """Rebuild factur-x/ only; every other file and its manifest entry stays as it is."""
    old = json.loads((out / "SCHEMA_MANIFEST.json").read_text(encoding="utf-8"))
    files = {rel: meta for rel, meta in old["files"].items() if meta["source"] != "factur-x"}
    shutil.rmtree(out / "factur-x", ignore_errors=True)
    vendor_facturx(src, out, files)
    write_manifest(out, files, {k: v["upstream_sha256"] for k, v in old["sources"].items() if v.get("upstream_sha256")})


def main() -> None:
    src = Path(sys.argv[1])
    out = Path(sys.argv[2] if len(sys.argv) > 2 else "app/schemas")
    if sys.argv[3:] == ["--only", "factur-x"]:
        refresh_facturx(src, out)
        return
    if out.exists():
        for child in out.iterdir():
            if child.is_dir():
                shutil.rmtree(child)
            elif child.name != "LICENSES.md":
                child.unlink()
    out.mkdir(parents=True, exist_ok=True)
    files: dict[str, dict] = {}
    upstream: dict[str, str] = {}

    kosit_zip = src / KOSIT_ZIP
    upstream["kosit-xrechnung"] = sha256(kosit_zip.read_bytes())
    with zipfile.ZipFile(kosit_zip) as zf:
        for name in sorted(zf.namelist()):
            if KOSIT_KEEP.match(name):
                write(out, f"kosit-xrechnung/{name}", zf.read(name), files, "kosit-xrechnung")

    fa = src / "ksef-docs/faktury/schemy/FA"
    for xsd in sorted((fa / "bazowe").glob("*.xsd")):
        write(out, f"ksef/bazowe/{xsd.name}", xsd.read_bytes(), files, "ksef")
    for variant in ("2", "3"):
        log: list[str] = []
        data = (fa / f"schemat_FA({variant})_v1-0E.xsd").read_bytes()
        data = rewrite(data, KSEF_BASE_URL + "StrukturyDanych_v10-0E.xsd", "bazowe/StrukturyDanych_v10-0E.xsd", log)
        write(out, f"ksef/schemat_FA({variant})_v1-0E.xsd", data, files, "ksef", log)

    dsig = (src / "w3c/xmldsig-core-schema.xsd").read_bytes()
    for folder in ("facturae", "verifactu"):
        write(out, f"{folder}/xmldsig-core-schema.xsd", dsig, files, "w3c-xmldsig")
    for name in ("Facturaev3_2.xml", "Facturaev3_2_1.xml", "Facturaev3_2_2.xml"):
        log = []
        data = rewrite((src / "facturae" / name).read_bytes(), XMLDSIG_URL, "xmldsig-core-schema.xsd", log)
        write(out, f"facturae/{name[:-4]}.xsd", data, files, "facturae", log)
    for name in ("SuministroInformacion.xsd", "SuministroLR.xsd"):
        log = []
        data = rewrite((src / "verifactu" / name).read_bytes(), XMLDSIG_URL, "xmldsig-core-schema.xsd", log)
        write(out, f"verifactu/{name}", data, files, "verifactu", log)

    vendor_facturx(src, out, files)
    write_manifest(out, files, upstream)


def write_manifest(out: Path, files: dict[str, dict], upstream: dict[str, str]) -> None:
    manifest = {
        "bundle": "EuroInvoice Shield offline official validation bundle",
        "bundle_version": "2026-12-12",
        "engine": {
            "xsd": "lxml / libxml2 XMLSchema (XSD 1.0), no_network, DTD/entities forbidden",
            "schematron": "Saxon-HE (saxonche) running the officially compiled XSLT 2.0 stylesheets",
        },
        "profiles": {
            "en16931": "CEN EN 16931 validation artefacts 1.3.16",
            "xrechnung": "XRechnung 3.0.2 Schematron 2.6.0 (KoSIT configuration 2026-08-31)",
            "ubl": "OASIS UBL 2.1",
            "cii": "UN/CEFACT CII D16B",
            "facturx": "Factur-X 1.10.0 / ZUGFeRD: MINIMUM, BASIC WL, BASIC, EXTENDED",
            "ksef": "KSeF FA(2) 1-0E, FA(3) 1-0E",
            "facturae": "Facturae 3.2 / 3.2.1 / 3.2.2",
            "verifactu": "AEAT Veri*factu SuministroLR (2026-12-11 download)",
        },
        "sources": {k: {**v, "upstream_sha256": upstream.get(k)} if k in upstream else v for k, v in SOURCES.items()},
        "files": dict(sorted(files.items())),
    }
    (out / "SCHEMA_MANIFEST.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"wrote {len(files)} files to {out}")


if __name__ == "__main__":
    main()
