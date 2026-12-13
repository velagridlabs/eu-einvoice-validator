"""T-052: memory-safe input limits (round-2 benchmark HH-014 OOM), admission control and pre-promotion claim fixes.

HH-014 was a *valid* 4.56 MB / 9,594-line XRechnung 3.0 UBL invoice, under the old 5 MiB / 300,000-tag limits, that
OOM-killed the 512 MiB container. The tests below rebuild it synthetically (tests/large_invoice.py, no benchmark data).
"""

from __future__ import annotations

import asyncio
import os
import re
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from lxml import etree
from starlette.responses import JSONResponse

from app import limits, official
from app.engine_worker import EngineBudgetExceeded, WorkerEngine
from app.main import VALIDATION_PATHS, ValidationAdmissionMiddleware
from app.rules import RULES_BY_ID
from app.samples import XRECHNUNG_VALID
from app.validator import LINE_START_RE, VALIDATION_SLOTS, DocumentRejected, check_size, validate_document
from tests.large_invoice import HH014_LINES, attachment_invoice, line_invoice, rule_breaking_invoice
from tests.pdf_fixtures import FACTURX_VALID, make_pdf

ROOT = Path(__file__).resolve().parent.parent
HH014 = line_invoice(HH014_LINES)


def ids(result: dict, key: str = "errors") -> list[str]:
    return [i["rule_id"] for i in result[key]]


# ---------------------------------------------------------------- limits


def test_enforced_limits():
    assert limits.MAX_XML_BYTES == 4 * 1024 * 1024
    assert limits.MAX_XML_TAGS == 100_000
    assert limits.MAX_INVOICE_LINES == 2_500
    assert limits.MAX_PDF_BYTES == 5 * 1024 * 1024
    assert limits.VALIDATION_CONCURRENCY == 1 and limits.VALIDATION_INFLIGHT_MAX == 3
    assert limits.ENGINE_HEAP_MB == 160 and limits.ENGINE_TIMEOUT_S == 10


def test_hh014_reproduction_has_the_benchmark_shape():
    assert 4_500_000 < len(HH014) < 5 * 1024 * 1024  # under the old 5 MiB cap
    assert 200_000 < HH014.count(b"<") < 300_000  # under the old 300,000-tag cap
    assert len(LINE_START_RE.findall(HH014)) == HH014_LINES


def test_hh014_is_refused_fast_with_structured_413():
    started = time.perf_counter()
    status, result = validate_document(HH014)
    elapsed = time.perf_counter() - started
    assert status == 413 and ids(result) == ["XML-SIZE-01"] and "4 MiB" in result["errors"][0]["message"]
    assert result["valid"] is False and result["official_validation"] is None
    assert elapsed < 0.5, elapsed  # counted on raw bytes: no tree is built


def test_hh014_shape_under_the_byte_cap_is_refused_by_the_tag_guard():
    doc = line_invoice(8_000)  # ~3.8 MB: fits the byte cap, ~208,000 tags
    assert len(doc) < limits.MAX_XML_BYTES and doc.count(b"<") > limits.MAX_XML_TAGS
    started = time.perf_counter()
    status, result = validate_document(doc)
    assert status == 413 and ids(result) == ["XML-SIZE-01"] and "markup tags" in result["errors"][0]["message"]
    assert time.perf_counter() - started < 0.5


@pytest.mark.parametrize("transport", ["raw", "json", "multipart"])
def test_hh014_over_http_is_413_for_every_transport(client, transport):
    kwargs = {
        "raw": {"content": HH014, "headers": {"Content-Type": "application/xml"}},
        "json": {"json": {"xml": HH014.decode()}},
        "multipart": {"files": {"file": ("hh014.xml", HH014, "application/xml")}},
    }[transport]
    started = time.perf_counter()
    r = client.post("/api/v1/validate", **kwargs)
    assert r.status_code == 413 and r.json()["errors"][0]["rule_id"] == "XML-SIZE-01"
    assert time.perf_counter() - started < 2.0


def test_hh014_is_refused_even_while_every_validation_slot_is_busy():
    """Size guards run before a slot is taken: an oversized document never waits behind (or blocks) real work."""
    held = 0
    while VALIDATION_SLOTS.acquire(blocking=False):
        held += 1
    try:
        assert held == limits.VALIDATION_CONCURRENCY
        started = time.perf_counter()
        status, result = validate_document(HH014)
        assert status == 413 and ids(result) == ["XML-SIZE-01"] and time.perf_counter() - started < 0.5
    finally:
        for _ in range(held):
            VALIDATION_SLOTS.release()


def test_line_guard_trips_below_the_tag_cap():
    doc = line_invoice(limits.MAX_INVOICE_LINES + 1)
    assert doc.count(b"<") < limits.MAX_XML_TAGS and len(doc) < limits.MAX_XML_BYTES
    status, result = validate_document(doc)
    assert status == 413 and ids(result) == ["XML-SIZE-02"]
    assert "2,500 lines" in result["errors"][0]["message"] and RULES_BY_ID["XML-SIZE-02"].severity == "error"


def test_near_limit_valid_invoice_passes():
    """Exactly 2,500 lines (~1.2 MB, ~65k tags) is in scope and validated by the official engine."""
    doc = line_invoice(limits.MAX_INVOICE_LINES)
    status, result = validate_document(doc)
    assert status == 200 and result["valid"] is True and result["status"] == "PASS", ids(result)
    assert result["official_validation"]["schematron_run"] is True


def test_attachment_heavy_invoice_under_the_byte_cap_passes():
    """Official XRechnung / CEN examples carry base64 PDFs (~3.3 MB, ~200 tags): few elements, so memory-cheap."""
    doc = attachment_invoice(limits.MAX_XML_BYTES - 50_000)
    status, result = validate_document(doc)
    assert status == 200 and result["valid"] is True, ids(result)


def test_byte_cap_is_413():
    status, result = validate_document(attachment_invoice(limits.MAX_XML_BYTES + 10_000))
    assert status == 413 and ids(result) == ["XML-SIZE-01"] and "4 MiB" in result["errors"][0]["message"]


@pytest.mark.parametrize("tag", ["cac:InvoiceLine", "InvoiceLine", "cac:CreditNoteLine",
                                 "ram:IncludedSupplyChainTradeLineItem", "FaWiersz", "tns:FaWiersz"])
def test_line_guard_covers_every_syntax(tag):
    body = f"<{tag}><x/></{tag}>".encode() * (limits.MAX_INVOICE_LINES + 1)
    with pytest.raises(DocumentRejected) as exc:
        check_size(b"<r>" + body + b"</r>")
    assert exc.value.status_code == 413 and exc.value.rule_id == "XML-SIZE-02"
    check_size(b"<r>" + f"<{tag}><x/></{tag}>".encode() * limits.MAX_INVOICE_LINES + b"</r>")  # at the limit: fine


def test_line_guard_ignores_lookalike_elements():
    body = b"<cbc:InvoiceLineReference/><cac:InvoiceLines/><FaWierszCtrl/>" * (limits.MAX_INVOICE_LINES + 1)
    check_size(b"<r>" + body + b"</r>")


def _cii_with_lines(n: int) -> str:
    block = re.search(r"\s*<ram:IncludedSupplyChainTradeLineItem>.*?</ram:IncludedSupplyChainTradeLineItem>",
                      FACTURX_VALID, re.S).group(0)
    return FACTURX_VALID.replace(block, block * n, 1)


def test_pdf_embedded_xml_gets_the_same_line_guard(client):
    xml = _cii_with_lines(limits.MAX_INVOICE_LINES + 1)
    assert len(xml.encode()) < limits.MAX_XML_BYTES and xml.count("<") < limits.MAX_XML_TAGS
    pdf = make_pdf([("factur-x.xml", xml)], compress=False)  # stored: repeated lines would trip the bomb-ratio guard
    r = client.post("/api/v1/validate-pdf", content=pdf, headers={"Content-Type": "application/pdf"})
    assert r.status_code == 413 and r.json()["errors"][0]["rule_id"] == "XML-SIZE-02"


def test_pdf_embedding_hh014_is_refused(client):
    r = client.post("/api/v1/validate-pdf", content=make_pdf([("factur-x.xml", HH014)]),
                    headers={"Content-Type": "application/pdf"})
    assert r.status_code == 413 and r.json()["errors"][0]["rule_id"] in {"PDF-BOMB-01", "XML-SIZE-01"}


# ---------------------------------------------------------------- admission control (structured 503, never a 5xx crash)


def test_admission_gate_returns_structured_503_when_saturated():
    release = asyncio.Event()

    async def slow_app(scope, receive, send):
        if scope["method"] == "POST":
            await release.wait()
        await JSONResponse({"ok": True})(scope, receive, send)

    gate = ValidationAdmissionMiddleware(slow_app, VALIDATION_PATHS, max_inflight=1, timeout_s=0.2)

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gate), base_url="http://t") as c:
            first = asyncio.create_task(c.post("/api/v1/validate", content=b"<x/>"))
            await asyncio.sleep(0.05)
            busy = await c.post("/api/v1/validate", content=b"<x/>")
            other = await asyncio.wait_for(c.get("/api/v1/health"), 1)  # GETs never queue
            release.set()
            return await first, busy, other

    first, busy, other = asyncio.run(scenario())
    assert first.status_code == 200 and other.status_code == 200
    assert busy.status_code == 503 and busy.headers["retry-after"] == "5"
    body = busy.json()
    assert body["valid"] is False and body["errors"][0]["rule_id"] == "SRV-BUSY-01" and "nothing was processed" in body["detail"]


def test_admission_gate_covers_every_validating_path():
    assert {"/api/v1/validate", "/api/v1/validate-pdf", "/api/v1/validate/batch", "/validate",
            "/api/v1/webhooks/stripe", "/api/v1/webhooks/woocommerce", "/api/v1/webhooks/dry-run"} <= VALIDATION_PATHS
    assert "/api/v1/leads" not in VALIDATION_PATHS


# ---------------------------------------------------------------- engine worker (memory and time budget per document)


@pytest.fixture
def worker():
    engine = WorkerEngine()
    assert engine.load(), engine.error
    yield engine
    engine.close()


def wait_until_dead(proc) -> None:
    proc.join(10)
    assert not proc.is_alive()


def test_worker_engine_matches_the_in_process_engine(worker):
    raw = XRECHNUNG_VALID.encode()
    report = worker.validate_raw(raw, "ubl")
    assert report.status == "passed" and report.schematron_run and report.xsd_valid
    assert worker.rule_ids() == official.get_engine().rule_ids() and len(worker.rule_ids()) > 1_600
    assert worker.isolation()["mode"] == "process" and worker.isolation()["time_budget_s"] == limits.ENGINE_TIMEOUT_S


def test_web_process_never_loads_saxon():
    code = ("import sys; from app.validator import validate_document; from app.samples import XRECHNUNG_VALID\n"
            "if __name__ == '__main__':\n"
            "    status, r = validate_document(XRECHNUNG_VALID); assert r['official_validation']['schematron_run']\n"
            "    from app import official; assert official.get_engine().rule_detail('BR-01')\n"
            "    assert 'saxonche' not in sys.modules; print('clean')")
    out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=90)
    assert out.stdout.strip() == "clean", out.stderr


def test_time_budget_stops_the_document_and_the_next_one_is_served(worker):
    worker.timeout_s = 0.02
    with pytest.raises(EngineBudgetExceeded) as exc:
        worker.validate_raw(line_invoice(2_000), "ubl")
    assert exc.value.kind == "time" and worker.restarts == 1
    worker.timeout_s = limits.ENGINE_TIMEOUT_S
    assert worker.validate_raw(XRECHNUNG_VALID.encode(), "ubl").status == "passed"


def test_worker_that_aborts_is_a_memory_budget_error_and_is_replaced(worker):
    """Saxon out of heap aborts its process; SIGABRT stands in for that (the real thing: next test, in Docker)."""
    pid = worker._proc.pid
    threading.Timer(0.1, os.kill, (pid, signal.SIGABRT)).start()
    with pytest.raises(EngineBudgetExceeded) as exc:
        worker.validate_raw(line_invoice(2_500), "ubl")
    assert exc.value.kind == "memory" and worker.restarts == 1
    assert worker.validate_raw(XRECHNUNG_VALID.encode(), "ubl").status == "passed" and worker._proc.pid != pid


def test_heap_exhaustion_is_survived_for_real():
    """With the heap cap (production image), Saxon really runs out of memory on this document."""
    engine = WorkerEngine(heap_mb=112, timeout_s=60)
    try:
        assert engine.load(), engine.error
        if not engine.heap_capped:
            pytest.skip("heap shim not installed (it is compiled in the Docker image)")
        with pytest.raises(EngineBudgetExceeded) as exc:
            engine.validate_raw(rule_breaking_invoice(2_200), "ubl")
        assert exc.value.kind == "memory"
        assert engine.validate_raw(XRECHNUNG_VALID.encode(), "ubl").status == "passed"
    finally:
        engine.close()


def test_worker_killed_from_outside_gets_one_retry(worker):
    """SIGKILL we did not send = the kernel's OOM killer, maybe for someone else's memory: the document is retried."""
    threading.Timer(0.1, os.kill, (worker._proc.pid, signal.SIGKILL)).start()
    assert worker.validate_raw(line_invoice(2_500), "ubl").status == "passed"
    assert worker.restarts == 1


def test_worker_that_dies_while_loading_is_started_again(monkeypatch):
    engine = WorkerEngine()
    spawn, calls = engine._spawn, []

    def flaky_spawn():
        spawn()
        calls.append(engine._proc)
        if len(calls) == 1:
            engine._proc.kill()

    monkeypatch.setattr(engine, "_spawn", flaky_spawn)
    try:
        assert engine.load() is True and len(calls) == 2 and engine.error is None
    finally:
        engine.close()


def test_worker_that_died_while_idle_is_replaced_silently(worker):
    proc = worker._proc
    proc.kill()
    wait_until_dead(proc)
    assert worker.validate_raw(XRECHNUNG_VALID.encode(), "ubl").status == "passed"


@pytest.mark.parametrize("kind,text", [("memory", "160 MiB"), ("time", "10 seconds")])
def test_budget_error_is_a_structured_413(client, monkeypatch, kind, text):
    def exhausted(raw, family):
        raise EngineBudgetExceeded(kind)

    monkeypatch.setattr(official.get_engine(), "validate_raw", exhausted)
    r = client.post("/api/v1/validate", content=XRECHNUNG_VALID.encode(), headers={"Content-Type": "application/xml"})
    body = r.json()
    assert r.status_code == 413 and body["valid"] is False and ids(body) == ["XML-SIZE-03"]
    assert text in body["errors"][0]["message"] and text in RULES_BY_ID["XML-SIZE-03"].trigger


def test_invalid_near_limit_invoice_still_gets_a_report():
    """One wrong rule on every line is a realistic export bug: it must be explained, not refused."""
    doc = re.sub(rb"(<cac:InvoiceLine>\s*<cbc:ID>)[^<]*", rb"\1", line_invoice(limits.MAX_INVOICE_LINES))
    status, result = validate_document(doc)
    assert status == 200 and result["valid"] is False and "BR-21" in ids(result)


def test_repeated_warnings_cannot_hide_a_later_error():
    ns = 'xmlns:svrl="http://purl.oclc.org/dsdl/svrl"'
    finding = '<svrl:failed-assert id="{}" flag="{}" location="/x"><svrl:text>[{}] text</svrl:text></svrl:failed-assert>'
    svrl = (f"<svrl:schematron-output {ns}>" + finding.format("W-1", "warning", "W-1") * 900
            + finding.format("E-1", "fatal", "E-1") * 900 + "</svrl:schematron-output>")
    engine = official.OfficialEngine()
    engine._sheet = lambda location: SimpleNamespace(clear_parameters=lambda: None,
        transform_to_file=lambda xdm_node, output_file: Path(output_file).write_text(svrl, encoding="utf-8"))
    report = official.OfficialReport("passed")
    art = official.Artefact("schematron", "test", "1", "x.xsl")
    engine._run_schematron(art, None, etree.fromstring("<x/>"), {}, report)
    cap = official.MAX_ISSUES_PER_ARTEFACT
    assert len(report.errors) == cap and len(report.issues) == 2 * cap


def test_declared_oversized_xml_is_refused_without_a_slot():
    async def never(scope, receive, send):
        raise AssertionError("the request must not reach the app")

    gate = ValidationAdmissionMiddleware(never, VALIDATION_PATHS, max_inflight=1, timeout_s=0.1,
                                         max_declared_xml_bytes=limits.MAX_XML_BYTES + 1024)

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gate), base_url="http://t") as c:
            return await c.post("/api/v1/validate", content=HH014, headers={"Content-Type": "application/xml"})

    r = asyncio.run(scenario())
    assert r.status_code == 413 and ids(r.json()) == ["XML-SIZE-01"]


def test_dockerfile_pins_the_memory_settings():
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    for setting in ("MALLOC_ARENA_MAX=2", "MALLOC_MMAP_THRESHOLD_=131072", "VALIDATION_CONCURRENCY=1",
                    "libsaxonheap.so", "assert e.heap_capped"):
        assert setting in dockerfile


# ---------------------------------------------------------------- advertised limits = enforced limits


def test_health_advertises_the_enforced_limits(client):
    h = client.get("/api/v1/health").json()
    assert h["max_xml_bytes"] == limits.MAX_XML_BYTES and h["max_pdf_bytes"] == limits.MAX_PDF_BYTES
    assert h["max_xml_tags"] == limits.MAX_XML_TAGS and h["max_invoice_lines"] == limits.MAX_INVOICE_LINES
    assert h["limits"] == limits.public_limits()
    assert "Public Beta" in h["verdict_scope"] and "Verify independently" in h["verdict_scope"]


def test_llms_txt_states_the_enforced_limits(client):
    text = client.get("/llms.txt").text
    assert limits.public_limits()["summary"] in text
    assert "XML ≤ 4 MiB, ≤ 100,000 tags, ≤ 2,500 lines" in text and "≤ 5 MB" not in text


def test_rule_pages_state_the_enforced_limits(client):
    assert "4,194,304 bytes" in client.get("/rules/XML-SIZE-01").text
    assert "100,000 markup tags" in client.get("/rules/XML-SIZE-01").text
    assert "2,500" in client.get("/rules/XML-SIZE-02").text


def test_ui_upload_hint_matches_the_limits(client):
    html = client.get("/").text
    assert "XML ≤4 MiB, PDF ≤5 MiB" in html
    js = (ROOT / "app/static/app.js").read_text(encoding="utf-8")
    assert "4 * 1024 * 1024" in js and "5 * 1024 * 1024" in js and "Over 5 MB" not in js


def test_readme_and_design_state_the_enforced_limits():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "4 MiB" in readme and "100,000 markup tags" in readme and "2,500 invoice lines" in readme
    assert "300,000" not in readme and "5 MiB or" not in readme
    assert "300k" not in (ROOT / "DESIGN.md").read_text(encoding="utf-8")


def test_compose_caps_cpu_and_memory():
    prod = (ROOT / "docker-compose.prod.yml").read_text(encoding="utf-8")
    base = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert re.search(r'^\s+cpus: "1\.0"$', prod, re.M)
    assert "mem_limit: 512m" in base and "memswap_limit: 512m" in base


# ---------------------------------------------------------------- round-2 §2 claim fixes


def test_webhooks_are_not_presented_as_live_when_unconfigured(client):
    llms = client.get("/llms.txt").text
    for source, env in (("stripe", "STRIPE_WEBHOOK_SECRET"), ("woocommerce", "WOOCOMMERCE_WEBHOOK_SECRET")):
        line = next(ln for ln in llms.splitlines() if f"/api/v1/webhooks/{source}:" in ln)
        assert "self-hosted only" in line and "503" in line and env in line and "waitlist" in line
        assert client.post(f"/api/v1/webhooks/{source}", content=b"{}").status_code == 503
    home = client.get("/").text
    assert '{stripe,<wbr>woocommerce}</a><span class="ep-tag">self-hosted</span>' in home
    assert "Live webhooks are not enabled on this hosted server" in client.get("/integrations/webhooks").text
    assert "not enabled on this hosted server" in client.get("/openapi.json").json()["info"]["description"] or \
        "no webhook secret configured" in client.get("/openapi.json").json()["info"]["description"]


def test_webhooks_are_presented_as_enabled_when_configured(make_client):
    c = make_client(stripe_webhook_secret="whsec_test", woocommerce_webhook_secret="wc_test")
    llms = c.get("/llms.txt").text
    assert "/api/v1/webhooks/stripe: enabled on this server" in llms
    assert "self-hosted only" not in llms
    assert 'class="ep-tag"' not in c.get("/").text
    assert "not enabled on this hosted server" not in c.get("/integrations/webhooks").text


def test_no_blanket_schematron_claim_for_facturx_ksef_verifactu(client):
    pages = [client.get(p).text for p in ("/", "/llms.txt", "/rules", "/integrations/webhooks")]
    pages.append((ROOT / "README.md").read_text(encoding="utf-8"))
    for text in pages:
        assert "Official XSD + Schematron for XRechnung, Factur-X" not in text
        assert "Official XSD &amp; Schematron for XRechnung, Factur-X" not in text
    llms = client.get("/llms.txt").text
    # T-056: the FeRD profile rules run now, so the claim names the profiles covered and what still is not.
    assert "Schematron for the Factur-X / ZUGFeRD profiles MINIMUM, BASIC WL, BASIC and EXTENDED" in llms
    assert "Not run: the extra EXTENDED-CTC-FR rules and the Peppol BIS Schematron" in llms
    assert "official XSD plus VelaGrid rule checks for KSeF FA(2)/FA(3)" in llms


def test_iban_fmt_documented_as_warning():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "is an error (`IBAN-FMT-01`)" not in readme
    assert re.search(r"`IBAN-FMT-01`[^.]*warning", readme)


def test_latency_claim_is_size_dependent():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "~5–35 ms" not in readme and "5-35 ms" not in readme
    assert "~10–45 ms" in readme and "2,500-line" in readme


def test_landing_demo_badge_separates_official_xsd_from_the_verdict(client):
    html = client.get("/").text
    badges = [re.sub(r"<[^>]+>", "", b) for b in re.findall(r'<p class="official-src mono">(.*?)</p>', html)]
    assert "KSeF FA(2) · Official XSD passed · Overall FAIL" in " | ".join(badges)
    assert all("Overall " in b for b in badges) and not any(re.search(r"· (passed|failed)( ·|$)", b) for b in badges)
    js = (ROOT / "app/static/app.js").read_text(encoding="utf-8")
    assert '"Overall " + result.status' in js


def test_no_npm_registry_claim_or_stale_fa2_only_text(client):
    for text in (client.get("/").text, (ROOT / "README.md").read_text(encoding="utf-8")):
        assert "npmjs.com" not in text and "npx -y eu-einvoice-mcp" not in text
    assert "KSeF FA(2)," not in client.get("/rules").text  # rule index meta now says FA(2)/FA(3)
