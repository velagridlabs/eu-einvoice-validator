# Bundled official validation artefacts: licences

Everything under `app/schemas/` is redistributed unmodified from the official publishers, except `schemaLocation`
attributes rewritten from absolute `http(s)` URLs to the bundled relative copy (listed per file under `rewrites` in
`SCHEMA_MANIFEST.json`). Rebuild with `python -I scripts/vendor_schemas.py <sources_dir>`.

| Folder | Artefact | Publisher | Licence |
|---|---|---|---|
| `kosit-xrechnung/` | Validator Configuration XRechnung 3.0.2 (release 2026-08-31): `scenarios.xml`, XRechnung 3.0.2 Schematron 2.6.0 (compiled XSLT) | KoSIT (Koordinierungsstelle für IT-Standards) | Apache License 2.0 |
| `kosit-xrechnung/resources/*/xsl/EN16931-*` | CEN EN 16931 validation artefacts 1.3.16 (compiled Schematron XSLT) | CEN/TC 434 via ConnectingEurope/eInvoicing-EN16931 | EUPL 1.2 |
| `kosit-xrechnung/resources/ubl/2.1/xsd/` | OASIS UBL 2.1 Invoice / CreditNote schemas | OASIS Open | OASIS IPR Policy (unmodified redistribution permitted, copyright notices retained in each file) |
| `kosit-xrechnung/resources/cii/16b/xsd/` | UN/CEFACT Cross Industry Invoice D16B (SCRDM uncoupled) | UNECE / UN/CEFACT | Free of charge for any use |
| `factur-x/` | Factur-X 1.10.0 / ZUGFeRD profile XSDs, compiled Schematron (XSLT) and code lists for MINIMUM, BASIC WL, BASIC and EXTENDED | FeRD / FNFE-MPE; taken from the Mustang project (commit in `SCHEMA_MANIFEST.json`) | Apache License 2.0 (`factur-x/LICENSE`, `factur-x/NOTICE`) |
| `ksef/` | KSeF logical structures FA(2) 1-0E, FA(3) 1-0E and DefinicjeTypy v10-0E | Ministerstwo Finansów (CIRFMF/ksef-docs) | MIT |
| `facturae/` | Facturae 3.2, 3.2.1, 3.2.2 XML Schemas | Gobierno de España (facturae.gob.es) | Official public format, freely published |
| `verifactu/` | SuministroLR.xsd, SuministroInformacion.xsd | Agencia Estatal de Administración Tributaria | Official public schema, freely published |
| `*/xmldsig-core-schema.xsd` | XML Signature core schema | W3C | W3C Software and Document License |
