"""Limits and budgets: the single source of truth for what is enforced and what the API, UI, README and llms.txt state.

Why these numbers (T-052, measured in the production image under ``--memory=512m --cpus=1.0``): a valid 4.56 MB /
9,594-line XRechnung (round-2 benchmark HH-014) was inside the old limits (5 MiB, 300,000 tags) and OOM-killed the
container. Three layers now bound the work:

1. Input size, counted on the raw bytes before any parser builds a tree: XML bytes, markup tags, invoice lines.
   Memory and CPU grow with *elements*, not bytes: base64 attachments are cheap (official examples reach ~3.3 MB with
   ~200 tags), invoice lines are not. Over a limit: structured HTTP 413 in milliseconds.
2. Budget per document: the official engine runs in a separate process with a capped heap and a time limit
   (``app.engine_worker``). Size alone cannot bound it: a 1 MB invoice that breaks a dozen rules on every line needs
   several times the memory of a valid one. Over budget: structured HTTP 413, only the worker restarts.
3. Admission: how many validations are in flight at once (``app.main``). No slot in time: structured HTTP 503.
"""

from __future__ import annotations

import os

MIB = 1024 * 1024

# XML payload (raw upload, JSON/multipart field, or the XML embedded in a Factur-X / ZUGFeRD PDF).
MAX_XML_BYTES = 4 * MIB
# Markup tags = occurrences of "<" (start, end, empty, comments, PIs); ~26 per plain UBL line, ~34 per CII line.
MAX_XML_TAGS = 100_000
# Invoice lines (UBL InvoiceLine / CreditNoteLine, CII IncludedSupplyChainTradeLineItem, KSeF FaWiersz,
# Facturae InvoiceLine). 2,500 lines ≈ 1.2 MB of plain UBL; ~0.8 s at 1 vCPU.
MAX_INVOICE_LINES = 2_500
# Factur-X / ZUGFeRD PDF/A-3 upload.
MAX_PDF_BYTES = 5 * MIB


def _env_int(name: str, default: int, low: int, high: int) -> int:
    raw = (os.getenv(name) or "").strip()
    try:
        value = int(raw) if raw else default
    except ValueError:
        value = default
    return max(low, min(value, high))


# Documents validated at the same time (parse trees in memory). The engine worker takes one document at a time, so a
# second slot would only hold a second set of trees.
VALIDATION_CONCURRENCY = _env_int("VALIDATION_CONCURRENCY", 1, 1, 4)
# Validation requests in flight at once (body buffered + queued + validating). Beyond this, requests wait for a slot
# without their body being read, and get a structured 503 after VALIDATION_QUEUE_TIMEOUT_S.
VALIDATION_INFLIGHT_MAX = _env_int("VALIDATION_INFLIGHT_MAX", 3, 1, 16)
VALIDATION_QUEUE_TIMEOUT_S = _env_int("VALIDATION_QUEUE_TIMEOUT_S", 15, 1, 60)

# Budget of the official-engine worker process for one document (app.engine_worker). ENGINE_HEAP_MB is Saxon's maximum
# Java heap; 160 MiB validates every document shape we tried at the size limits, including one or two errors per line.
ENGINE_HEAP_MB = _env_int("ENGINE_HEAP_MB", 160, 96, 4096)
ENGINE_TIMEOUT_S = float(_env_int("ENGINE_TIMEOUT_S", 10, 1, 120))


def human_bytes(n: int) -> str:
    return f"{n // MIB} MiB" if n % MIB == 0 else f"{n:,} bytes"


def public_limits() -> dict[str, int | str]:
    """What /api/v1/health advertises (and what the UI, README and llms.txt state)."""
    return {
        "max_xml_bytes": MAX_XML_BYTES,
        "max_xml_tags": MAX_XML_TAGS,
        "max_invoice_lines": MAX_INVOICE_LINES,
        "max_pdf_bytes": MAX_PDF_BYTES,
        "summary": (f"XML ≤ {human_bytes(MAX_XML_BYTES)}, ≤ {MAX_XML_TAGS:,} markup tags and ≤ {MAX_INVOICE_LINES:,} "
                    f"invoice lines; PDF ≤ {human_bytes(MAX_PDF_BYTES)}. Larger inputs, and documents whose "
                    f"validation needs over {ENGINE_TIMEOUT_S:g} s or {ENGINE_HEAP_MB} MiB, get a structured HTTP 413."),
    }
