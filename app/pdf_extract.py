"""Safe extraction of the embedded e-invoice XML from Factur-X / ZUGFeRD / Order-X / XRechnung PDF/A-3 files.

Defense in depth — every limit fails closed with a structured `PdfRejected` (HTTP status + rule ID):

* PDF payload ≤ 5 MiB (413), `%PDF-` magic header within the first 1 KiB (422).
* Embedded XML ≤ 4 MiB (the same cap as a raw XML upload; tag and line guards then apply in the validator).
* Encrypted, corrupt or attachment-less PDFs → 422 with a precise diagnostic.
* At most 20 file specifications are inspected (`/Names/EmbeddedFiles` name tree + catalog `/AF`).
* Only the chosen attachment is decoded, by our own bounded inflater (never pypdf's 75 MB default):
  extracted XML ≤ 4 MiB hard cap, and ≤ max(256 KiB, 25 × PDF size) — a compression-bomb ratio guard (413).
* pypdf's own internal limits are tightened for the duration of the parse (`apply_configuration`).
* Parsing runs in a short-lived forkserver child process with a wall-clock timeout and an address-space
  rlimit, so a pathological PDF can neither hang the event loop nor exhaust the web worker's memory. The child
  raises its own OOM score, so if the container ever hits its memory limit the kernel kills the extractor (→ 422)
  rather than the web worker. At most two extractions run at once.

The extracted bytes are *not* parsed here: callers hand them to `validator.validate_document`, which applies
the defusedxml policy (`forbid_dtd`, `forbid_entities`, `forbid_external`). An XXE payload hidden inside a PDF
attachment is therefore rejected with HTTP 400 exactly like a raw XML upload.
"""

from __future__ import annotations

import asyncio
import io
import logging
import multiprocessing
import os
import threading
import zlib
from dataclasses import asdict, dataclass
from typing import Any

from app.limits import MAX_PDF_BYTES, MAX_XML_BYTES, human_bytes

log = logging.getLogger(__name__)

MAX_EMBEDDED_XML_BYTES = MAX_XML_BYTES  # same cap as a raw XML upload
RATIO_FLOOR_BYTES = 256 * 1024
MAX_EXPANSION_RATIO = 25
MAX_ATTACHMENTS_INSPECTED = 20
MAX_NAME_TREE_DEPTH = 8
MAGIC_SEARCH_BYTES = 1024
DEFAULT_TIMEOUT_S = 5.0
DEFAULT_CHILD_MEMORY_MB = 768  # address space (not RSS): pypdf's child stays far below it, see README memory notes
MAX_CONCURRENT_EXTRACTIONS = 2

# Lower-case → priority (lower wins). Names from Factur-X 1.0, ZUGFeRD 1.x/2.x, Order-X and XRechnung-in-PDF.
STANDARD_FILENAMES: dict[str, int] = {
    "factur-x.xml": 0,
    "zugferd-invoice.xml": 1,
    "xrechnung.xml": 2,
    "order-x.xml": 3,
}  # matched case-insensitively, so ZUGFeRD-invoice.xml (ZUGFeRD 1.x/2.x casing) maps to priority 1
XML_SUBTYPES = {"text/xml", "application/xml"}
FLATE_NAMES = {"/FlateDecode", "/Fl"}


class PdfRejected(Exception):
    """The PDF cannot be processed safely; carries the HTTP status and rule ID to report."""

    def __init__(self, status_code: int, rule_id: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.rule_id = rule_id
        self.message = message


@dataclass(frozen=True)
class PdfExtraction:
    xml: bytes
    pdf_bytes: int
    embedded_xml_filename: str
    embedded_xml_bytes: int
    attachments_inspected: int
    af_relationship: str | None
    source: str  # "EmbeddedFiles" | "AF"
    standard_filename: bool = True  # factur-x.xml / zugferd-invoice.xml / xrechnung.xml / order-x.xml
    invoice_attachments: int = 1  # attachments carrying a standard invoice filename

    def conformance_issues(self) -> list[tuple[str, str]]:
        """(rule_id, message) for hybrid-PDF packaging defects that do not stop the XML from being validated."""
        issues = []
        if not self.standard_filename:
            issues.append(("PDF-XML-02", f"The invoice XML is embedded as '{self.embedded_xml_filename}'. Factur-X / ZUGFeRD 2.x "
                           "receivers only look for factur-x.xml, zugferd-invoice.xml or xrechnung.xml."))
        if self.invoice_attachments > 1:
            issues.append(("PDF-XML-02", f"The PDF embeds {self.invoice_attachments} invoice XML files (for example ZUGFeRD 1 and 2 side by "
                           f"side); a hybrid invoice must carry exactly one. Validated '{self.embedded_xml_filename}'."))
        return issues

    def metadata(self) -> dict[str, Any]:
        meta = asdict(self)
        meta.pop("xml")
        return meta


def expansion_limit(pdf_size: int) -> int:
    """Largest XML we accept from a PDF of `pdf_size` bytes (ratio guard bounded by the 1 MB hard cap)."""
    return min(MAX_EMBEDDED_XML_BYTES, max(RATIO_FLOOR_BYTES, MAX_EXPANSION_RATIO * max(pdf_size, 0)))


def looks_like_pdf(head: bytes) -> bool:
    return b"%PDF-" in head[:MAGIC_SEARCH_BYTES]


def check_envelope(data: bytes) -> None:
    if len(data) > MAX_PDF_BYTES:
        raise PdfRejected(413, "PDF-SIZE-01", f"PDF is {len(data):,} bytes; the limit is {MAX_PDF_BYTES:,} bytes "
                                              f"({human_bytes(MAX_PDF_BYTES)}).")
    if not data:
        raise PdfRejected(422, "PDF-FMT-01", "The PDF payload is empty.")
    if not looks_like_pdf(data):
        raise PdfRejected(422, "PDF-FMT-01", "Not a PDF: the %PDF- header is missing. Upload a Factur-X / ZUGFeRD PDF/A-3 file.")


# --------------------------------------------------------------------------- pypdf walking (runs in the sandbox)


def _text(value: Any) -> str:
    try:
        return str(value)[:255]
    except Exception:  # pragma: no cover - exotic string objects
        return ""


def _filespec_name(spec: Any) -> str:
    for key in ("/UF", "/F"):
        name = spec.get(key)
        if name is not None:
            text = _text(name).replace("\\", "/").rsplit("/", 1)[-1].strip()
            if text:
                return text
    return ""


def _collect_filespecs(reader: Any) -> tuple[list[tuple[Any, str, str]], int]:
    """Return up to MAX_ATTACHMENTS_INSPECTED (filespec, fallback_name, source) tuples and the number seen."""
    from pypdf.generic import ArrayObject, DictionaryObject, IndirectObject

    root = reader.trailer["/Root"].get_object()
    found: list[tuple[Any, str, str]] = []
    seen_ids: set[int] = set()
    seen_nodes: set[int] = set()
    total = 0

    def add(spec: Any, fallback: str, source: str) -> bool:
        nonlocal total
        ref = spec.idnum if isinstance(spec, IndirectObject) else None
        spec = spec.get_object() if spec is not None else None
        if not isinstance(spec, DictionaryObject):
            return True
        key = ref if ref is not None else id(spec)
        if key in seen_ids:
            return True
        seen_ids.add(key)
        total += 1
        if len(found) >= MAX_ATTACHMENTS_INSPECTED:
            return False
        found.append((spec, fallback, source))
        return True

    def walk(node: Any, depth: int) -> bool:
        if node is None or depth > MAX_NAME_TREE_DEPTH:
            return True
        marker = node.idnum if isinstance(node, IndirectObject) else None
        node = node.get_object()
        if not isinstance(node, DictionaryObject):
            return True
        if marker is not None:
            if marker in seen_nodes:
                return True
            seen_nodes.add(marker)
        names = node.get("/Names")
        if names is not None:
            names = names.get_object()
            if isinstance(names, ArrayObject):
                for i in range(0, len(names) - 1, 2):
                    if not add(names[i + 1], _text(names[i].get_object()), "EmbeddedFiles"):
                        return False
        kids = node.get("/Kids")
        if kids is not None:
            kids = kids.get_object()
            if isinstance(kids, ArrayObject):
                for kid in kids[: MAX_ATTACHMENTS_INSPECTED * 2]:
                    if not walk(kid, depth + 1):
                        return False
        return True

    names_dict = root.get("/Names")
    if names_dict is not None:
        names_dict = names_dict.get_object()
        if isinstance(names_dict, DictionaryObject):
            walk(names_dict.get("/EmbeddedFiles"), 0)
    af = root.get("/AF")
    if af is not None:
        af = af.get_object()
        if isinstance(af, ArrayObject):
            for spec in af[: MAX_ATTACHMENTS_INSPECTED * 2]:
                if not add(spec, "", "AF"):
                    break
    return found, total


def _rank(spec: Any, name: str) -> int | None:
    lower = name.lower()
    if lower in STANDARD_FILENAMES:
        return STANDARD_FILENAMES[lower]
    ef = spec.get("/EF")
    subtype = ""
    try:
        stream = (ef.get_object().get("/F") or ef.get_object().get("/UF")).get_object() if ef is not None else None
        subtype = _text(stream.get("/Subtype", "")).lstrip("/").replace("#2F", "/").lower() if stream is not None else ""
    except Exception:
        subtype = ""
    if lower.endswith(".xml"):
        return 10
    if subtype in XML_SUBTYPES:
        return 20
    return None


def _inflate(raw: bytes, limit: int) -> bytes:
    decomp = zlib.decompressobj()
    try:
        out = decomp.decompress(raw, limit + 1)
    except zlib.error:
        raise PdfRejected(422, "PDF-FMT-01", "The embedded XML stream is corrupt (FlateDecode failed).") from None
    if len(out) > limit:
        raise PdfRejected(413, "PDF-BOMB-01", _bomb_message(limit))
    return out


def _bomb_message(limit: int) -> str:
    return (f"Embedded XML expands beyond {limit:,} bytes (limit: {human_bytes(MAX_EMBEDDED_XML_BYTES)} hard cap, "
            "or 25× the PDF size above 256 KB). "
            "Rejected as a potential decompression bomb.")


def _decode_embedded(spec: Any, limit: int) -> bytes:
    from pypdf.generic import ArrayObject, DictionaryObject, NullObject

    ef = spec.get("/EF")
    ef = ef.get_object() if ef is not None else None
    if not isinstance(ef, DictionaryObject):
        raise PdfRejected(422, "PDF-XML-01", "The XML file specification has no embedded stream (/EF).")
    stream = ef.get("/F") or ef.get("/UF")
    stream = stream.get_object() if stream is not None else None
    if stream is None or not hasattr(stream, "_data"):
        raise PdfRejected(422, "PDF-XML-01", "The XML file specification has no embedded stream (/EF /F).")
    params = stream.get("/Params")
    params = params.get_object() if params is not None else None
    if isinstance(params, DictionaryObject):
        declared = params.get("/Size")
        try:
            declared_size = int(declared) if declared is not None else None
        except (TypeError, ValueError):
            declared_size = None
        if declared_size is not None and declared_size > limit:
            raise PdfRejected(413, "PDF-BOMB-01", _bomb_message(limit))
    raw: bytes = stream._data  # encoded bytes; we never call pypdf's unbounded get_data()
    filters = stream.get("/Filter")
    filters = filters.get_object() if filters is not None else None
    if filters is None or isinstance(filters, NullObject):
        names: list[str] = []
    elif isinstance(filters, ArrayObject):
        names = [_text(f.get_object()) for f in filters]
    else:
        names = [_text(filters)]
    if len(names) > 1 or (names and names[0] not in FLATE_NAMES):
        raise PdfRejected(422, "PDF-FMT-01", f"Unsupported stream filter for the embedded XML: {', '.join(names)} (only FlateDecode).")
    parms = stream.get("/DecodeParms")
    parms = parms.get_object() if parms is not None else None
    if isinstance(parms, DictionaryObject) and int(parms.get("/Predictor", 1) or 1) > 1:
        raise PdfRejected(422, "PDF-FMT-01", "Predictor-encoded XML streams are not supported.")
    if names:
        return _inflate(raw, limit)
    if len(raw) > limit:
        raise PdfRejected(413, "PDF-BOMB-01", _bomb_message(limit))
    return raw


def extract_embedded_xml(data: bytes) -> PdfExtraction:
    """Synchronous extraction. Prefer `extract_embedded_xml_isolated` from request handlers."""
    check_envelope(data)
    try:
        from pypdf import PdfReader, apply_configuration
        from pypdf.errors import FileNotDecryptedError, PdfReadError
    except ImportError:  # pragma: no cover - dependency missing
        raise PdfRejected(503, "PDF-FMT-01", "PDF support is not installed on this server.") from None

    limit = expansion_limit(len(data))
    tight = dict(
        zlib_maximum_output_length=8 * MAX_PDF_BYTES,
        zlib_maximum_recovery_input_length=MAX_PDF_BYTES,
        maximum_declared_stream_length=2 * MAX_PDF_BYTES,
        array_maximum_element_count=50_000,
        dictionary_maximum_element_count=10_000,
        stream_decoding_work_maximum_length=64 * MAX_PDF_BYTES,
        embedded_files_maximum_count=MAX_ATTACHMENTS_INSPECTED,
        embedded_files_maximum_output_length=MAX_EMBEDDED_XML_BYTES,
        xmp_maximum_input_length=MAX_EMBEDDED_XML_BYTES,
    )
    try:
        with apply_configuration(**tight):
            reader = PdfReader(io.BytesIO(data), strict=False, root_object_recovery_limit=2_000,
                               xref_stream_maximum_entries=200_000, xref_rebuild_maximum_entries=200_000)
            if reader.is_encrypted:
                raise PdfRejected(422, "PDF-FMT-01", "The PDF is encrypted. PDF/A-3 (Factur-X / ZUGFeRD) forbids encryption; export it unencrypted.")
            specs, total = _collect_filespecs(reader)
            if not specs:
                raise PdfRejected(422, "PDF-XML-01", "The PDF has no embedded files. A Factur-X / ZUGFeRD PDF must embed factur-x.xml or zugferd-invoice.xml.")
            ranked = sorted(
                ((rank, i, spec, name, source) for i, (spec, fallback, source) in enumerate(specs)
                 for name in [_filespec_name(spec) or fallback] for rank in [_rank(spec, name)] if rank is not None),
                key=lambda t: (t[0], t[1]),
            )
            if not ranked:
                listed = ", ".join(sorted({(_filespec_name(s) or f or "unnamed") for s, f, _ in specs})[:5])
                raise PdfRejected(422, "PDF-XML-01", f"No XML attachment found among {len(specs)} embedded file(s) ({listed}).")
            _rank_value, _i, spec, name, source = ranked[0]
            invoice_names = {n.lower() for r, _, _, n, _ in ranked if r < 3}  # factur-x / zugferd-invoice / xrechnung
            xml = _decode_embedded(spec, limit)
            if not xml.strip():
                raise PdfRejected(422, "PDF-XML-01", f"The embedded '{name}' attachment is empty.")
            rel = spec.get("/AFRelationship")
            return PdfExtraction(
                xml=xml, pdf_bytes=len(data), embedded_xml_filename=name or "embedded.xml",
                embedded_xml_bytes=len(xml), attachments_inspected=min(total, MAX_ATTACHMENTS_INSPECTED),
                af_relationship=_text(rel).lstrip("/") if rel is not None else None, source=source,
                standard_filename=(name or "").lower() in STANDARD_FILENAMES, invoice_attachments=max(1, len(invoice_names)),
            )
    except PdfRejected:
        raise
    except FileNotDecryptedError:
        raise PdfRejected(422, "PDF-FMT-01", "The PDF is encrypted and cannot be read.") from None
    except (PdfReadError, ValueError, KeyError, TypeError, AttributeError, IndexError, RecursionError,
            zlib.error, OSError, LookupError, UnicodeError, AssertionError) as exc:
        raise PdfRejected(422, "PDF-FMT-01", f"The PDF is corrupt or unreadable ({type(exc).__name__}).") from None
    except MemoryError:
        raise PdfRejected(413, "PDF-BOMB-01", "The PDF exceeded the extraction memory budget.") from None
    except Exception as exc:  # pypdf raises a variety of LimitReachedError & co.
        name = type(exc).__name__
        if "Limit" in name:
            raise PdfRejected(413, "PDF-BOMB-01", f"The PDF exceeded a structural safety limit ({name}).") from None
        log.warning("unexpected PDF extraction failure: %s", name)
        raise PdfRejected(422, "PDF-FMT-01", f"The PDF could not be processed ({name}).") from None


# --------------------------------------------------------------------------- process sandbox


def raise_own_oom_score() -> None:
    """Called in child processes: under memory pressure the kernel ends the child, never the web process.
    Raising one's own score needs no privilege."""
    try:
        with open("/proc/self/oom_score_adj", "w", encoding="ascii") as fh:
            fh.write("1000")
    except OSError:
        pass


def _child_main(data: bytes, conn: Any, memory_mb: int) -> None:  # pragma: no cover - runs in a subprocess
    raise_own_oom_score()
    if memory_mb > 0:
        try:
            import resource

            cap = memory_mb * 1024 * 1024
            resource.setrlimit(resource.RLIMIT_AS, (cap, cap))
        except (ImportError, ValueError, OSError):
            pass
    try:
        result = extract_embedded_xml(data)
        conn.send(("ok", result))
    except PdfRejected as exc:
        conn.send(("err", exc.status_code, exc.rule_id, exc.message))
    except MemoryError:
        conn.send(("err", 413, "PDF-BOMB-01", "The PDF exceeded the extraction memory budget."))
    except BaseException as exc:  # noqa: BLE001
        conn.send(("err", 422, "PDF-FMT-01", f"The PDF could not be processed ({type(exc).__name__})."))
    finally:
        conn.close()


_ctx_lock = threading.Lock()
_ctx: Any = None


def mp_context() -> Any:
    global _ctx
    with _ctx_lock:
        if _ctx is None:
            method = "forkserver" if "forkserver" in multiprocessing.get_all_start_methods() else "spawn"
            ctx = multiprocessing.get_context(method)
            if method == "forkserver":
                ctx.set_forkserver_preload(["app.pdf_extract", "pypdf"])
            _ctx = ctx
        return _ctx


def run_isolated(data: bytes, timeout: float = DEFAULT_TIMEOUT_S, memory_mb: int = DEFAULT_CHILD_MEMORY_MB) -> PdfExtraction:
    """Run extraction in a child process; kill it on timeout. Blocking — call from a worker thread."""
    check_envelope(data)
    ctx = mp_context()
    parent, child = ctx.Pipe(duplex=False)
    proc = ctx.Process(target=_child_main, args=(data, child, memory_mb), daemon=True)
    proc.start()
    child.close()
    try:
        if not parent.poll(timeout):
            raise PdfRejected(422, "PDF-TIME-01", f"PDF parsing exceeded the {timeout:g}s time budget and was aborted.")
        try:
            message = parent.recv()
        except (EOFError, OSError):
            raise PdfRejected(422, "PDF-FMT-01", "The isolated PDF parser terminated unexpectedly (memory or resource limit).") from None
    finally:
        parent.close()
        if proc.is_alive():
            proc.kill()
        proc.join(1.0)
    if message[0] == "ok":
        return message[1]
    _tag, status, rule_id, text = message
    raise PdfRejected(status, rule_id, text)


def isolation_mode() -> str:
    return (os.getenv("PDF_EXTRACT_ISOLATION") or "process").strip().lower()


_slots = threading.BoundedSemaphore(MAX_CONCURRENT_EXTRACTIONS)


def _guarded(data: bytes, timeout: float, memory_mb: int) -> PdfExtraction:
    if not _slots.acquire(timeout=timeout):
        raise PdfRejected(503, "PDF-TIME-01", "The PDF extractor is busy; retry in a few seconds.")
    try:
        if isolation_mode() == "thread":
            return extract_embedded_xml(data)
        try:
            return run_isolated(data, timeout, memory_mb)
        except (OSError, RuntimeError) as exc:  # sandbox unavailable (e.g. no /dev/shm) → bounded in-thread fallback
            log.warning("PDF sandbox unavailable (%s); extracting in-thread", type(exc).__name__)
            return extract_embedded_xml(data)
    finally:
        _slots.release()


async def extract_embedded_xml_isolated(data: bytes, timeout: float = DEFAULT_TIMEOUT_S,
                                        memory_mb: int = DEFAULT_CHILD_MEMORY_MB) -> PdfExtraction:
    """Async entry point: envelope checks inline, parsing off the event loop with a hard time budget."""
    check_envelope(data)
    try:
        return await asyncio.wait_for(asyncio.to_thread(_guarded, data, timeout, memory_mb), timeout + 3.0)
    except TimeoutError:
        raise PdfRejected(422, "PDF-TIME-01", f"PDF parsing exceeded the {timeout:g}s time budget and was aborted.") from None
