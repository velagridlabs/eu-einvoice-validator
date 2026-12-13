"""Deterministic, offline execution of the official XSD and Schematron validation artefacts.

Bundle: ``app/schemas/`` (pinned, hashed in ``SCHEMA_MANIFEST.json``; rebuild with ``scripts/vendor_schemas.py``).

* **XSD** — lxml / libxml2 ``XMLSchema``. Schemas are loaded from the bundle only: every ``schemaLocation`` is a
  relative path (enforced by a test), the schema parser has ``no_network=True`` and a resolver that refuses any
  non-bundle URL, and ``xsi:schemaLocation`` hints inside invoices are never followed.
* **Schematron** — the officially compiled XSLT 2.0 stylesheets (CEN EN 16931 1.3.16, XRechnung 3.0.2 Schematron
  2.6.0, Factur-X 1.10.0 per profile) are run by Saxon-HE (``saxonche``). Saxon receives a re-serialised copy of a tree that
  defusedxml *and* a hardened lxml parser already accepted, so it never sees a DTD, an entity or an XInclude.
* **Scenario selection** mirrors the KoSIT Validator: the bundled ``scenarios.xml`` is read at start-up, its
  ``<match>`` XPath picks the scenario, and its ``customLevel`` severity overrides are applied. UBL / CII documents
  that no KoSIT scenario matches get the XSD and Schematron of their Factur-X / ZUGFeRD profile (MINIMUM, BASIC WL,
  BASIC, EXTENDED; published by FeRD / FNFE-MPE) or else the CEN EN 16931 core scenario (Peppol BIS and others). The
  Factur-X EN 16931 profile uses the plain EN 16931 URN, so KoSIT's EN 16931 scenario judges it.

Verdict model: XSD violations and Schematron ``fatal`` / ``error`` asserts are errors; ``warning`` asserts are
warnings; ``information`` asserts are dropped (as in KoSIT's report). Every issue carries the official rule ID,
the artefact that raised it, an XPath and, where the node exists in the uploaded document, its line number.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import tempfile
import threading
import time
from dataclasses import dataclass, field, replace
from functools import lru_cache
from pathlib import Path
from typing import IO, Any

from lxml import etree

log = logging.getLogger(__name__)

SCHEMAS_DIR = Path(__file__).resolve().parent / "schemas"
KOSIT_DIR = SCHEMAS_DIR / "kosit-xrechnung"
MANIFEST_PATH = SCHEMAS_DIR / "SCHEMA_MANIFEST.json"

NS_SCEN = "http://www.xoev.de/de/validator/framework/1/scenarios"
NS_SVRL = "http://purl.oclc.org/dsdl/svrl"
NS_UBL_INVOICE = "urn:oasis:names:specification:ubl:schema:xsd:Invoice-2"
NS_UBL_CREDIT = "urn:oasis:names:specification:ubl:schema:xsd:CreditNote-2"
NS_CII = "urn:un:unece:uncefact:data:standard:CrossIndustryInvoice:100"
NS_KSEF = {"http://crd.gov.pl/wzor/2023/06/29/12648/": "2", "http://crd.gov.pl/wzor/2025/06/25/13775/": "3"}
NS_FACTURAE = {
    "http://www.facturae.es/Facturae/2009/v3.2/Facturae": ("3.2", "facturae/Facturaev3_2.xsd"),
    "http://www.facturae.es/Facturae/2014/v3.2.1/Facturae": ("3.2.1", "facturae/Facturaev3_2_1.xsd"),
    "http://www.facturae.gob.es/formato/Versiones/Facturaev3_2_2.xml": ("3.2.2", "facturae/Facturaev3_2_2.xsd"),
}
NS_VF_INFO = "https://www2.agenciatributaria.gob.es/static_files/common/internet/dep/aplicaciones/es/aeat/tike/cont/ws/SuministroInformacion.xsd"
NS_VF_LR = "https://www2.agenciatributaria.gob.es/static_files/common/internet/dep/aplicaciones/es/aeat/tike/cont/ws/SuministroLR.xsd"

PREFIXES = {
    "urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2": "cbc",
    "urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2": "cac",
    "urn:oasis:names:specification:ubl:schema:xsd:CommonExtensionComponents-2": "ext",
    NS_UBL_INVOICE: "ubl", NS_UBL_CREDIT: "cn", NS_CII: "rsm",
    "urn:un:unece:uncefact:data:standard:ReusableAggregateBusinessInformationEntity:100": "ram",
    "urn:un:unece:uncefact:data:standard:UnqualifiedDataType:100": "udt",
    "urn:un:unece:uncefact:data:standard:QualifiedDataType:100": "qdt",
}
# Profile part of a Factur-X / ZUGFeRD guideline URN (BT-24), old ZUGFeRD 2.0 and colon-separated spellings included.
# The French CTC extension (XP Z12-012) builds on EXTENDED and is checked against it.
FACTURX_URN = re.compile(r"(?:factur-x\.eu|zugferd\.de|cpro\.gouv\.fr):[12]p0:(minimum|basicwl|basic|extended)(-ctc-fr)?$", re.I)
# libxml2 schema-validity error types that mean "value not allowed by the type / code list" (rule XSD-02).
XSD_VALUE_ERRORS = re.compile(r"ENUMERATION|DATATYPE|PATTERN|FACET|LENGTH|MININCLUSIVE|MAXINCLUSIVE|MINEXCLUSIVE|"
                              r"MAXEXCLUSIVE|TOTALDIGITS|FRACTIONDIGITS|VALUE_VALID|CVC_TYPE_3_1_2")
MAX_ISSUES_PER_ARTEFACT = 200
LOCATION_STEP = re.compile(r"Q\{([^}]*)\}([^\[/]+)(?:\[(\d+)\])?|@(?:Q\{([^}]*)\})?([\w.-]+)")
# The Factur-X stylesheets write locations as /*:Name[namespace-uri()='ns'][1]/@attr: same steps, other spelling.
SKELETON_STEP = re.compile(r"\*:([\w.-]+)\[namespace-uri\(\)='([^']*)'\]")


class OfficialEngineError(RuntimeError):
    pass


# --------------------------------------------------------------------------- hardened XML plumbing


class _BundleOnlyResolver(etree.Resolver):
    """Refuse any URL outside app/schemas/ (http, ftp, file:// elsewhere): imports must hit the bundle."""

    def resolve(self, url, pubid, context):  # noqa: D401 - lxml API
        target = url or ""
        if target.startswith("file://"):
            target = target[7:]
        if "://" in target:
            raise OfficialEngineError(f"schema tried to load a non-bundled URL: {url!r}")
        path = Path(target).resolve()
        if not path.is_relative_to(SCHEMAS_DIR):
            raise OfficialEngineError(f"schema tried to load a file outside the bundle: {url!r}")
        return None  # default loader reads the bundled file (network stays disabled by no_network)


def _schema_parser() -> etree.XMLParser:
    parser = etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False, huge_tree=False)
    parser.resolvers.add(_BundleOnlyResolver())
    return parser


def document_parser() -> etree.XMLParser:
    """Parser for user documents (they already passed defusedxml's DTD/entity/external ban)."""
    return etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False, dtd_validation=False,
                           huge_tree=False, remove_blank_text=False, collect_ids=False)


def parse_document(raw: bytes) -> etree._Element:
    root = etree.fromstring(raw, document_parser())
    if root.getroottree().docinfo.doctype:  # defence in depth: defusedxml already refuses these
        raise OfficialEngineError("DOCTYPE present")
    return root


# --------------------------------------------------------------------------- scenarios


@dataclass(frozen=True)
class Artefact:
    kind: str  # "xsd" | "schematron"
    name: str
    location: str  # bundle-relative path
    version: str

    def to_dict(self) -> dict[str, str]:
        return {"kind": self.kind, "name": self.name, "location": self.location, "version": self.version}


@dataclass(frozen=True)
class Scenario:
    name: str
    source: str  # "kosit" | "ferd" | "velagrid" | "velagrid-fallback"
    namespaces: tuple[tuple[str, str], ...] = ()
    match: str | None = None
    xsd: Artefact | None = None
    schematrons: tuple[Artefact, ...] = ()
    custom_levels: tuple[tuple[str, str], ...] = ()

    @property
    def levels(self) -> dict[str, str]:
        return dict(self.custom_levels)


def _version_for(location: str) -> str:
    if "EN16931-" in location:
        return "CEN EN 16931 validation artefacts 1.3.16"
    if "/xrechnung/3.0.2/" in location:
        return "XRechnung 3.0.2 Schematron 2.6.0"
    if "/ubl/2.1/" in location:
        return "OASIS UBL 2.1"
    if "/cii/16b/" in location:
        return "UN/CEFACT CII D16B"
    return "bundled"


def load_kosit_scenarios() -> list[Scenario]:
    tree = etree.parse(str(KOSIT_DIR / "scenarios.xml"), _schema_parser())
    scenarios = []
    q = f"{{{NS_SCEN}}}"
    for sc in tree.getroot().iter(f"{q}scenario"):
        def res(el: etree._Element, kind: str) -> Artefact:
            loc = el.findtext(f"{q}resource/{q}location").strip()
            name = " ".join(el.findtext(f"{q}resource/{q}name").split())
            return Artefact(kind, name, f"kosit-xrechnung/{loc}", _version_for(loc))

        xsd_el = sc.find(f"{q}validateWithXmlSchema")
        scenarios.append(Scenario(
            name=" ".join(sc.findtext(f"{q}name").split()),
            source="kosit",
            namespaces=tuple((ns.get("prefix"), ns.text.strip()) for ns in sc.findall(f"{q}namespace")),
            match=" ".join(sc.findtext(f"{q}match").split()),
            xsd=res(xsd_el, "xsd") if xsd_el is not None else None,
            schematrons=tuple(res(el, "schematron") for el in sc.findall(f"{q}validateWithSchematron")),
            custom_levels=tuple((cl.text.strip(), cl.get("level")) for cl in sc.iter(f"{q}customLevel")),
        ))
    return scenarios


UBL_XSD = {
    NS_UBL_INVOICE: Artefact("xsd", "XML Schema for UBL 2.1 Invoice", "kosit-xrechnung/resources/ubl/2.1/xsd/maindoc/UBL-Invoice-2.1.xsd", "OASIS UBL 2.1"),
    NS_UBL_CREDIT: Artefact("xsd", "XML Schema for UBL 2.1 CreditNote", "kosit-xrechnung/resources/ubl/2.1/xsd/maindoc/UBL-CreditNote-2.1.xsd", "OASIS UBL 2.1"),
}
CII_XSD = Artefact("xsd", "XML Schema for UN/CEFACT CII D16B (SCRDM uncoupled)", "kosit-xrechnung/resources/cii/16b/xsd/CrossIndustryInvoice_100pD16B.xsd", "UN/CEFACT CII D16B")
CEN_UBL = Artefact("schematron", "Schematron rules for EN16931 (UBL)", "kosit-xrechnung/resources/ubl/2.1/xsl/EN16931-UBL-validation.xsl", "CEN EN 16931 validation artefacts 1.3.16")
CEN_CII = Artefact("schematron", "Schematron rules for EN16931 (CII)", "kosit-xrechnung/resources/cii/16b/xsl/EN16931-CII-validation.xsl", "CEN EN 16931 validation artefacts 1.3.16")


def _facturx_scenario(name: str, folder: str) -> Scenario:
    version = f"Factur-X {FACTURX_VERSION} {name}"
    return Scenario(
        f"Factur-X / ZUGFeRD {name}", "ferd",
        xsd=Artefact("xsd", f"Factur-X XML Schema, profile {name}", f"factur-x/{folder}/Factur-X_{folder.replace('-', '')}.xsd", version),
        schematrons=(Artefact("schematron", f"Factur-X Schematron rules, profile {name}", f"factur-x/{folder}/FACTUR-X_{folder}.xslt", version),))


FACTURX_VERSION = "1.10.0"
FACTURX_SCENARIOS = {"minimum": _facturx_scenario("MINIMUM", "MINIMUM"), "basicwl": _facturx_scenario("BASIC WL", "BASIC-WL"),
                     "basic": _facturx_scenario("BASIC", "BASIC"), "extended": _facturx_scenario("EXTENDED", "EXTENDED")}


FACTURX_SHEETS = frozenset(art.location for sc in FACTURX_SCENARIOS.values() for art in sc.schematrons)
LARGE_DOCUMENT_TAGS = 15_000  # about 440 CII or 580 UBL lines
LARGE_DOCUMENT_CHARS = 1_000_000  # few tags but a big embedded attachment
# Imports the official stylesheet unchanged and replaces only how it writes a finding's location: same text, but the
# position comes from xsl:number (cached by Saxon) instead of counting all preceding siblings again for every finding,
# which takes quadratic time on an invoice that breaks a rule on every line.
FACTURX_WRAPPER = """<xsl:stylesheet version="2.0" xmlns:xsl="http://www.w3.org/1999/XSL/Transform">
<xsl:import href="{}"/>
<xsl:template match="*" mode="schematron-get-full-path">
<xsl:apply-templates mode="schematron-get-full-path" select="parent::*"/>
<xsl:variable name="position"><xsl:number/></xsl:variable>
<xsl:value-of select="concat('/*:', local-name(), '[namespace-uri()=''', namespace-uri(), '''][', $position, ']')"/>
</xsl:template>
</xsl:stylesheet>"""


def fallback_scenario(root: etree._Element) -> Scenario | None:
    ns = etree.QName(root).namespace
    if ns in UBL_XSD:
        kind = "Invoice" if ns == NS_UBL_INVOICE else "CreditNote"
        return Scenario(f"EN16931 core (UBL {kind})", "velagrid-fallback", xsd=UBL_XSD[ns], schematrons=(CEN_UBL,))
    if ns == NS_CII:
        guideline = root.findtext(f"{{{NS_CII}}}ExchangedDocumentContext/{{{PREFIXES_REV['ram']}}}GuidelineSpecifiedDocumentContextParameter/{{{PREFIXES_REV['ram']}}}ID") or ""
        if m := FACTURX_URN.search(guideline.strip()):
            scenario = FACTURX_SCENARIOS[m.group(1).lower()]
            if m.group(2):
                return replace(scenario, name=f"{scenario.name}; the extra EXTENDED-CTC-FR rules (XP Z12-012) are not run")
            return scenario
        return Scenario("EN16931 core (CII)", "velagrid-fallback", xsd=CII_XSD, schematrons=(CEN_CII,))
    return None


PREFIXES_REV = {v: k for k, v in PREFIXES.items()}


def national_scenario(root: etree._Element) -> tuple[Scenario, etree._Element] | None:
    """(scenario, node to validate) for KSeF, Facturae and Veri*factu documents."""
    qn = etree.QName(root)
    if qn.namespace in NS_KSEF and qn.localname == "Faktura":
        v = NS_KSEF[qn.namespace]
        return Scenario(f"KSeF FA({v})", "velagrid", xsd=Artefact(
            "xsd", f"KSeF logical structure FA({v}) 1-0E", f"ksef/schemat_FA({v})_v1-0E.xsd", f"KSeF FA({v}) 1-0E")), root
    if qn.namespace in NS_FACTURAE and qn.localname == "Facturae":
        ver, loc = NS_FACTURAE[qn.namespace]
        return Scenario(f"Facturae {ver}", "velagrid", xsd=Artefact("xsd", f"Facturae {ver} XML Schema", loc, f"Facturae {ver}")), root
    node = root
    if qn.localname == "Envelope":  # SOAP envelope around a Veri*factu submission
        body = next((c for c in root if isinstance(c.tag, str) and etree.QName(c).localname == "Body"), None)
        node = next((c for c in body if isinstance(c.tag, str)), None) if body is not None else None
        if node is None:
            return None
    nq = etree.QName(node)
    if nq.namespace == NS_VF_LR:
        return Scenario("AEAT Veri*factu SuministroLR", "velagrid", xsd=Artefact(
            "xsd", "AEAT SuministroLR.xsd", "verifactu/SuministroLR.xsd", "AEAT Veri*factu (2026-12-11)")), node
    if nq.namespace == NS_VF_INFO:
        return Scenario("AEAT Veri*factu SuministroInformacion", "velagrid", xsd=Artefact(
            "xsd", "AEAT SuministroInformacion.xsd", "verifactu/SuministroInformacion.xsd", "AEAT Veri*factu (2026-12-11)")), node
    return None


# --------------------------------------------------------------------------- report


@dataclass
class OfficialReport:
    status: str  # "passed" | "failed" | "not_applicable" | "unavailable"
    scenario: str | None = None
    scenario_source: str | None = None
    artefacts: list[dict[str, str]] = field(default_factory=list)
    issues: list[dict[str, Any]] = field(default_factory=list)
    evaluated_rule_ids: frozenset[str] = frozenset()
    xsd_valid: bool | None = None
    schematron_run: bool = False
    note: str | None = None
    elapsed_ms: float = 0.0

    @property
    def errors(self) -> list[dict[str, Any]]:
        return [i for i in self.issues if i["severity"] == "error"]

    @property
    def warnings(self) -> list[dict[str, Any]]:
        return [i for i in self.issues if i["severity"] == "warning"]

    def summary(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "engine": engine_versions(),
            "bundle_version": bundle_version(),
            "scenario": self.scenario,
            "scenario_source": self.scenario_source,
            "artefacts": self.artefacts,
            "xsd_valid": self.xsd_valid,
            "schematron_run": self.schematron_run,
            "errors": len(self.errors),
            "warnings": len(self.warnings),
            "note": self.note,
            "elapsed_ms": self.elapsed_ms,
        }


def _issue(rule_id: str, severity: str, title: str, message: str, *, source: str, xpath: str | None, line: int | None,
           bt: str = "—", flag: str | None = None, url: str | None = None) -> dict[str, Any]:
    return {
        "rule_id": rule_id, "severity": severity, "title": title, "message": message, "bt": bt,
        "location": xpath, "expected": None, "actual": None,
        "url": url or f"/rules/official/{rule_id}",
        "source": source, "xpath": xpath, "line": line, **({"flag": flag} if flag else {}),
    }


BT_RE = re.compile(r"\b(BT-\d+|BG-\d+)\b")


def _pretty_step(ns: str | None, name: str, idx: str | None) -> str:
    prefix = PREFIXES.get(ns or "")
    step = f"{prefix}:{name}" if prefix else name
    return f"{step}[{idx}]" if idx else step


def resolve_location(root: etree._Element, location: str) -> tuple[str, int | None]:
    """Turn a SchXslt (/Q{ns}Name[1]/...) or Factur-X location into a prefixed XPath and the node's source line."""
    steps, node, line = [], None, None
    for m in LOCATION_STEP.finditer(SKELETON_STEP.sub(r"Q{\2}\1", location or "")):
        if m.group(5):  # attribute step
            steps.append("@" + m.group(5))
            continue
        ns, name, idx = m.group(1), m.group(2), m.group(3)
        steps.append(_pretty_step(ns, name, idx))
        tag = f"{{{ns}}}{name}" if ns else name
        if node is None and len(steps) == 1:
            node = root if root.tag == tag else None
        elif node is not None:
            matches = [c for c in node if c.tag == tag]
            pos = int(idx or 1) - 1
            node = matches[pos] if 0 <= pos < len(matches) else None
    if node is not None:
        line = node.sourceline
    return ("/" + "/".join(steps)) if steps else (location or None), line


def _xsd_xpath(path: str | None, root: etree._Element | None = None) -> str | None:
    if not path:
        return None
    if root is not None and (path == "/*" or path.startswith("/*/")):  # libxml2 writes a default-namespace root as *
        qn = etree.QName(root)
        path = "/" + _pretty_step(qn.namespace, qn.localname, None) + path[2:]
    for ns, prefix in PREFIXES.items():
        path = path.replace(f"{{{ns}}}", f"{prefix}:")
    return path


# --------------------------------------------------------------------------- engine


def family_of(location: str) -> str:
    """The stylesheets that are compiled, kept and dropped together: "ubl", "cii" or one Factur-X profile."""
    for profile, scenario in FACTURX_SCENARIOS.items():
        if any(art.location == location for art in scenario.schematrons):
            return profile
    return "ubl" if "/ubl/" in location or "-UBL-" in location else "cii"


class StylesheetFamily:
    """Compiled stylesheets with a Saxon processor of their own, which also parses the documents they check. A processor
    keeps about 1 MiB of every stylesheet it ever compiled, so dropping only the stylesheet would leak: the processor
    goes with it."""

    def __init__(self) -> None:
        from saxonche import PySaxonProcessor

        self.saxon = PySaxonProcessor(license=False)
        self.xslt = self.saxon.new_xslt30_processor()
        self.sheets: dict[str, Any] = {}


class OfficialEngine:
    """The engine itself; in production it lives in the worker process (app.engine_worker). Compiles lazily, then
    serialises validation behind one lock (Saxon and libxml2 schema objects are not safe for concurrent use)."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._loaded = False
        self._error: str | None = None
        self._saxon = None  # keeps the Saxon runtime alive while families come and go
        self._families: dict[str, StylesheetFamily] = {}
        self._xsd: dict[str, etree.XMLSchema] = {}
        self._scenarios: list[Scenario] = []
        self._catalogue: dict[str, dict[str, str]] = {}
        self._artefact_ids: dict[str, frozenset[str]] = {}
        self._rule_sources: dict[str, list[dict[str, str]]] = {}
        self.load_ms = 0.0

    # ---------------------------------------------------------------- loading
    def load(self) -> bool:
        with self._lock:
            if self._loaded:
                return self._error is None
            started = time.perf_counter()
            try:
                from saxonche import PySaxonProcessor

                self._saxon = PySaxonProcessor(license=False)
                self.load_catalogue()
                for art in self._all_schematrons():
                    if art.location not in FACTURX_SHEETS:  # those compile on first use, see _make_room
                        self._sheet(art.location)
                for loc in self._all_xsd_locations():
                    self._schema(loc)
            except Exception as exc:  # pragma: no cover - exercised only when the bundle or saxonche is broken
                self._error = f"{type(exc).__name__}: {exc}"[:300]
                log.exception("official validation engine failed to load")
            self._loaded = True
            self.load_ms = round((time.perf_counter() - started) * 1000, 1)
            if self._error is None:
                log.info("official engine loaded in %.0f ms (%d XSD, %d Schematron)", self.load_ms, len(self._xsd), len(self.resident()))
            return self._error is None

    def load_catalogue(self) -> None:
        """Scenarios and rule texts only: plain file parsing, no Saxon and no compiled schemas."""
        with self._lock:
            if self._catalogue:
                return
            self._scenarios = load_kosit_scenarios()
            for art in self._all_schematrons():
                rules = parse_catalogue(SCHEMAS_DIR / art.location, art)
                self._artefact_ids[art.location] = frozenset(rules)
                for rid, meta in rules.items():
                    self._rule_sources.setdefault(rid, []).append(meta)
                    self._catalogue.setdefault(rid, meta)

    @property
    def available(self) -> bool:
        return self.load()

    @property
    def error(self) -> str | None:
        self.load()
        return self._error

    def _all_schematrons(self) -> list[Artefact]:
        seen: dict[str, Artefact] = {CEN_UBL.location: CEN_UBL, CEN_CII.location: CEN_CII}
        for sc in (*self._scenarios, *FACTURX_SCENARIOS.values()):
            for art in sc.schematrons:
                seen.setdefault(art.location, art)
        return list(seen.values())

    def _all_xsd_locations(self) -> list[str]:
        locs = {a.location for a in UBL_XSD.values()} | {CII_XSD.location}
        locs |= {f"ksef/schemat_FA({v})_v1-0E.xsd" for v in ("2", "3")}
        locs |= {loc for _v, loc in NS_FACTURAE.values()}
        locs |= {"verifactu/SuministroLR.xsd", "verifactu/SuministroInformacion.xsd"}
        locs |= {sc.xsd.location for sc in (*self._scenarios, *FACTURX_SCENARIOS.values()) if sc.xsd}
        return sorted(locs)

    def _schema(self, location: str) -> etree.XMLSchema:
        schema = self._xsd.get(location)
        if schema is None:
            path = SCHEMAS_DIR / location
            doc = etree.parse(str(path), _schema_parser())
            schema = etree.XMLSchema(doc)
            self._xsd[location] = schema
        return schema

    def resident(self) -> set[str]:
        """Locations of the stylesheets compiled right now."""
        return {location for family in self._families.values() for location in family.sheets}

    def _make_room(self, name: str, *, large: bool) -> StylesheetFamily:
        """The stylesheet family `name`, after dropping those that would not fit into ENGINE_HEAP_MB beside it.

        Runs before the document is parsed, so its tree never lands on top of what the previous document needed.
        Measured minimum heaps (README, "Memory & CPU limits"): UBL + CII with one small Factur-X profile runs a
        2,500-line invoice in 128 MiB, but with EXTENDED on top even a two-line one needs 176 MiB. So EXTENDED shares
        the heap with CII only, and a large Factur-X document runs alone: near the cap Saxon collects garbage so often
        that a 2 s document can miss the 10 s budget. Dropped families compile again when a document needs them (README
        has the times)."""
        if name in FACTURX_SCENARIOS:
            keep = {name} if large else {"cii", name} if name == "extended" else {"ubl", "cii", name}
        else:
            keep = set(self._families) - ({"extended"} if large or name == "ubl" else set())
        for other in set(self._families) - keep:
            del self._families[other]
        return self._family(name)

    def _family(self, name: str) -> StylesheetFamily:
        if name not in self._families:
            self._families[name] = StylesheetFamily()
        return self._families[name]

    def compile_facturx(self) -> int:
        """Compile every Factur-X stylesheet once (build-time check that the bundle is complete and fits the heap)."""
        with self._lock:
            if not self.load():
                raise OfficialEngineError(self._error)
            for location in sorted(FACTURX_SHEETS):
                self._make_room(family_of(location), large=False)
                self._sheet(location)
            return len(FACTURX_SHEETS)

    def _sheet(self, location: str):
        family = self._family(family_of(location))
        sheet = family.sheets.get(location)
        if sheet is None:
            path = SCHEMAS_DIR / location
            sheet = (family.xslt.compile_stylesheet(stylesheet_text=FACTURX_WRAPPER.format(path.as_uri()))
                     if location in FACTURX_SHEETS else family.xslt.compile_stylesheet(stylesheet_file=str(path)))
            sheet.set_property("!indent", "no")
            family.sheets[location] = sheet
        return sheet

    def isolation(self) -> dict[str, Any]:
        return {"mode": "thread"}

    def close(self) -> None:
        """Nothing to end: this engine lives and dies with its process."""

    def catalogue(self) -> dict[str, dict[str, str]]:
        self.load_catalogue()
        return self._catalogue

    def rule_ids(self) -> frozenset[str]:
        return frozenset(self.catalogue())

    def rule_detail(self, rule_id: str) -> dict[str, Any] | None:
        """Every bundled Schematron artefact that defines `rule_id`, with its assertion text and flag."""
        self.load_catalogue()
        sources = self._rule_sources.get(rule_id)
        if not sources:
            return None
        return {
            "id": rule_id,
            "bt": sorted(set(BT_RE.findall(" ".join(s["text"] for s in sources))), key=lambda t: (t[:2], int(t[3:]))),
            "definitions": [{"artefact": s["artefact_name"], "location": s["artefact"], "version": s["version"],
                             "flag": s["flag"], "text": s["text"]} for s in sources],
            "bundle_version": bundle_version(),
        }

    # ---------------------------------------------------------------- scenario selection
    def _match_kosit(self, saxon: Any, node: Any) -> Scenario | None:
        for sc in self._scenarios:
            xp = saxon.new_xpath_processor()
            for prefix, uri in sc.namespaces:
                xp.declare_namespace(prefix, uri)
            xp.set_context(xdm_item=node)
            if xp.effective_boolean_value(sc.match):
                return sc
        return None

    # ---------------------------------------------------------------- validation
    def validate_raw(self, raw: bytes, family: str) -> OfficialReport:
        """Parse and validate a document that already passed defusedxml. Never raises for bad input."""
        if not self.available:
            return OfficialReport("unavailable", note=f"Official engine unavailable: {self.error}")
        try:
            root = parse_document(raw)
        except (etree.XMLSyntaxError, OfficialEngineError, ValueError) as exc:
            message = " ".join(str(exc).split())[:300]
            issue = _issue("XSD-01", "error", "Structure violates the official schema",
                           f"libxml2 refused the document before schema validation: {message}",
                           source="xsd:libxml2", xpath=None, line=None, url="/rules/XSD-01")
            return OfficialReport("failed", scenario="libxml2 parse", issues=[issue], xsd_valid=False,
                                  note="The schema engine could not parse the document within its safety limits.")
        try:
            return self.validate(root, family)
        except Exception as exc:  # pragma: no cover - defensive: never 500, fall back to the pre-check
            log.exception("official engine failed on a parseable document")
            return OfficialReport("unavailable", note=f"Official engine error ({type(exc).__name__}); verdict from the pre-check only.")

    def validate(self, root: etree._Element, family: str) -> OfficialReport:
        started = time.perf_counter()
        if not self.load():
            return OfficialReport("unavailable", note=f"Official engine unavailable ({self._error}); verdict from the pre-check only.")
        with self._lock:
            report = self._validate(root, family)
        report.elapsed_ms = round((time.perf_counter() - started) * 1000, 2)
        return report

    def _validate(self, root: etree._Element, family: str) -> OfficialReport:
        xdm = None
        if family in ("ubl", "cii"):
            scenario, node = fallback_scenario(root), root
            if scenario is None:
                return OfficialReport("not_applicable", note="No official scenario matches this document.")
            # One Saxon tree per document, shared by scenario matching and every Schematron (T-052: was one per step).
            serialized = etree.tostring(root, encoding="unicode")
            large = len(serialized) > LARGE_DOCUMENT_CHARS or serialized.count("<") > LARGE_DOCUMENT_TAGS
            saxon = self._make_room(family_of(scenario.schematrons[0].location), large=large).saxon
            xdm = saxon.parse_xml(xml_text=serialized)
            del serialized
            if scenario.source != "ferd":  # no KoSIT scenario matches a Factur-X profile URN
                scenario = self._match_kosit(saxon, xdm) or scenario
        else:
            found = national_scenario(root)
            if found is None:
                return OfficialReport("not_applicable", note="No bundled official schema covers this root element.")
            scenario, node = found

        report = OfficialReport("passed", scenario=scenario.name, scenario_source=scenario.source)
        levels = scenario.levels
        evaluated: set[str] = set()
        if scenario.xsd is not None:
            report.artefacts.append(scenario.xsd.to_dict())
            report.xsd_valid = self._run_xsd(scenario, node, report)
        if scenario.schematrons and report.xsd_valid is not False:
            for art in scenario.schematrons:
                report.artefacts.append(art.to_dict())
                evaluated |= self._artefact_ids.get(art.location, frozenset())
                self._run_schematron(art, xdm, root, levels, report)
            report.schematron_run = True
        elif scenario.schematrons:
            report.artefacts.extend(a.to_dict() for a in scenario.schematrons)
            report.note = "Schematron skipped: the document is not schema-valid (KoSIT behaviour)."
        report.evaluated_rule_ids = frozenset(evaluated)
        report.status = "failed" if report.errors else "passed"
        return report

    def _run_xsd(self, scenario: Scenario, node: etree._Element, report: OfficialReport) -> bool:
        schema = self._schema(scenario.xsd.location)
        target = node
        if node.getparent() is not None:  # SOAP-wrapped Veri*factu: validate the payload as its own document
            target = etree.fromstring(etree.tostring(node), document_parser())
        ok = schema.validate(target)
        if ok:
            return True
        extension_only = scenario.name.startswith("Facturae")
        count = 0
        for err in schema.error_log:
            count += 1
            if count > MAX_ISSUES_PER_ARTEFACT:
                break
            msg = " ".join(str(err.message).split())
            value_error = bool(XSD_VALUE_ERRORS.search(err.type_name or ""))
            # Facturae vendor <Extensions> reference schemas that are not published with the format: report, don't fail.
            if extension_only and "Extension" in (err.path or "") and "No matching global element declaration" in msg:
                report.issues.append(_issue("XSD-03", "warning", "Vendor extension not validated",
                                            f"{msg} (vendor extension schema is not part of the official Facturae bundle)",
                                            source=f"xsd:{scenario.xsd.version}", xpath=_xsd_xpath(err.path, target),
                                            line=err.line or None, url="/rules/XSD-03"))
                continue
            rid = "XSD-02" if value_error else "XSD-01"
            title = "Value not allowed by the official schema" if value_error else "Structure violates the official schema"
            report.issues.append(_issue(rid, "error", title, f"{msg} [{err.type_name}]", source=f"xsd:{scenario.xsd.version}",
                                        xpath=_xsd_xpath(err.path, target), line=err.line or None, url=f"/rules/{rid}"))
        return not any(i["severity"] == "error" for i in report.issues if i["source"].startswith("xsd:"))

    def _run_schematron(self, art: Artefact, xdm: Any, root: etree._Element, levels: dict[str, str],
                        report: OfficialReport) -> None:
        sheet = self._sheet(art.location)
        # The report of an invoice that breaks rules on every line is 10-40 MB of SVRL. Saxon writes it to an unnamed file
        # (RAM in the container: /tmp is a tmpfs) that is gone when the process ends, however it ends. As a Python string
        # it would take up to 74 MiB, because one "Σ" makes every character 2 bytes, plus an encoded copy for the parser.
        with tempfile.TemporaryFile() as svrl:
            try:
                sheet.transform_to_file(xdm_node=xdm, output_file=f"/proc/self/fd/{svrl.fileno()}")
                if not os.fstat(svrl.fileno()).st_size:
                    raise OfficialEngineError(f"{art.name} produced no SVRL")
                self._collect_findings(svrl, art, root, levels, report)
            finally:
                svrl.truncate(0)  # Saxon closes its own handle only at its next garbage collection
                sheet.clear_parameters()  # or the compiled stylesheet keeps this invoice's tree until it runs again

    @staticmethod
    def _collect_findings(svrl: IO[bytes], art: Artefact, root: etree._Element, levels: dict[str, str],
                          report: OfficialReport) -> None:
        # Streamed, not parsed into a tree (T-052). Errors and warnings are capped separately, so a repeated warning can
        # never hide a later error.
        kept = {"error": 0, "warning": 0}
        for _event, fa in etree.iterparse(svrl, events=("end",), tag=SVRL_FINDINGS, resolve_entities=False,
                                          no_network=True, load_dtd=False, huge_tree=False):
            rid = fa.get("id") or "SCH"
            flag = (fa.get("flag") or fa.get("role") or "error").lower()
            level = levels.get(rid, {"fatal": "error", "error": "error", "warning": "warning"}.get(flag, "information"))
            if kept.get(level, MAX_ISSUES_PER_ARTEFACT) < MAX_ISSUES_PER_ARTEFACT:
                kept[level] += 1
                text = " ".join("".join(fa.itertext()).split())
                xpath, line = resolve_location(root, fa.get("location") or "")
                bt = ", ".join(dict.fromkeys(BT_RE.findall(text))) or "—"
                report.issues.append(_issue(rid, level, _title(text, rid), text, source=f"schematron:{art.version}",
                                            xpath=xpath, line=line, bt=bt, flag=flag))
            if kept["error"] >= MAX_ISSUES_PER_ARTEFACT:
                break
            fa.clear()
            while fa.getprevious() is not None:
                del fa.getparent()[0]


def _title(text: str, rid: str) -> str:
    clean = re.sub(r"^\[[^\]]+\]\s*-?\s*", "", text).strip()
    return (clean[:117] + "…") if len(clean) > 120 else (clean or rid)


SVRL_FINDINGS = (f"{{{NS_SVRL}}}failed-assert", f"{{{NS_SVRL}}}successful-report")
# [^>]* would stop at a ">" inside the test expression, so quoted attribute values are skipped as units.
SVRL_ASSERT = re.compile(r'<svrl:(?:failed-assert|successful-report)\b((?:[^>"]|"[^"]*")*)>(.*?)<svrl:text>(.*?)</svrl:text>', re.S)
ATTR = re.compile(r'(\w+)="([^"]*)"')
XSL_ATTR = re.compile(r'<xsl:attribute name="(id|flag)">([^<]*)</xsl:attribute>')


def parse_catalogue(path: Path, art: Artefact) -> dict[str, dict[str, str]]:
    """Rule ID -> {flag, text, artefact} read from a compiled stylesheet (SchXslt writes id/flag as literal
    attributes, the Factur-X stylesheets as xsl:attribute)."""
    out: dict[str, dict[str, str]] = {}
    text = path.read_text(encoding="utf-8")
    for m in SVRL_ASSERT.finditer(text):
        attrs = dict(ATTR.findall(m.group(1))) | dict(XSL_ATTR.findall(m.group(2)))
        rid = attrs.get("id")
        if not rid or rid in out:
            continue
        msg = re.sub(r"<[^>]+>", "", m.group(3))
        msg = msg.replace("&lt;", "<").replace("&gt;", ">").replace("&quot;", '"').replace("&apos;", "'").replace("&amp;", "&")
        out[rid] = {"flag": attrs.get("flag", "error"), "text": " ".join(msg.split()), "artefact": art.location,
                    "artefact_name": art.name, "version": art.version}
    return out


# --------------------------------------------------------------------------- versions / manifest


@lru_cache(maxsize=1)
def manifest() -> dict[str, Any]:
    try:
        return json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):  # pragma: no cover
        return {}


def bundle_version() -> str | None:
    return manifest().get("bundle_version")


@lru_cache(maxsize=1)
def engine_versions() -> dict[str, str]:
    versions = {"libxml2": ".".join(map(str, etree.LIBXML_VERSION)), "lxml": etree.__version__}
    try:
        import importlib.metadata as md

        versions["saxonche"] = md.version("saxonche")
    except Exception:  # pragma: no cover
        versions["saxonche"] = "unavailable"
    return versions


def verify_bundle() -> list[str]:
    """Paths whose SHA-256 differs from SCHEMA_MANIFEST.json (empty list = bundle intact)."""
    bad = []
    for rel, meta in manifest().get("files", {}).items():
        path = SCHEMAS_DIR / rel
        if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != meta["sha256"]:
            bad.append(rel)
    return bad


@lru_cache(maxsize=1)
def bundle_intact() -> bool:
    """verify_bundle() once per process: the bundle is read-only inside the image, so health checks stay cheap."""
    return not verify_bundle()


_engine: Any = None
_engine_lock = threading.Lock()


def get_engine() -> Any:
    """Process-wide engine: a worker process by default, in-process with OFFICIAL_ENGINE_ISOLATION=thread."""
    global _engine
    with _engine_lock:
        if _engine is None:
            if (os.getenv("OFFICIAL_ENGINE_ISOLATION") or "process").strip().lower() == "thread":
                _engine = OfficialEngine()
            else:
                from app.engine_worker import WorkerEngine

                _engine = WorkerEngine()
        return _engine
