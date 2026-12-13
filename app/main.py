"""EuroInvoice Shield by VelaGrid — FastAPI app: SSR UI, REST API, pSEO rule reference."""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
import logging
import posixpath
import re
import time
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape as xml_escape

import jinja2
from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app import __version__, bridge, official
from app.bridge_samples import SAMPLES as BRIDGE_SAMPLES, sample_json
from app.api_keys import bootstrap_key, verify_key
from app.config import DEFAULT_SALT, Settings, get_settings
from app.db import Database, TokenBucketRateLimiter, hash_ip
from app.limits import (
    MAX_INVOICE_LINES,
    MAX_XML_TAGS,
    VALIDATION_INFLIGHT_MAX,
    VALIDATION_QUEUE_TIMEOUT_S,
    human_bytes,
    public_limits,
)
from app.mandates import LAST_REVIEWED, MANDATES, get_mandate
from app.models import LeadRequest
from app.pdf_extract import MAX_PDF_BYTES, PdfRejected, extract_embedded_xml_isolated, looks_like_pdf
from app.rules import CLUSTERS, RULES, RULES_BY_ID, get_rule, rules_by_cluster
from app.samples import SAMPLES, SYNTHETIC_LABEL, get_sample
from app.validator import (
    MAX_XML_BYTES,
    SUPPORTED_PROFILES,
    DocumentRejected,
    busy_result,
    rejected_result,
    validate_document,
)

BASE_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = BASE_DIR / "templates"
STATIC_DIR = BASE_DIR / "static"

# The reverse proxy (deploy/Caddyfile.einvoice) caps bodies at 6 MB = 6,000,000 bytes. Every app cap stays below it so
# oversized uploads always get the app's structured JSON 413, never a bare proxy error.
PROXY_BODY_CAP_BYTES = 6_000_000
# XML (≤ 4 MiB) and PDF (≤ 5 MiB) uploads share one body cap: 5 MiB + room for JSON escaping / multipart framing.
MAX_REQUEST_BODY_BYTES = 5_900_000
MAX_PDF_REQUEST_BYTES = MAX_REQUEST_BODY_BYTES
# Batch: the whole JSON body is capped at 5 MB.
MAX_BATCH_BODY_BYTES = 5 * 1024 * 1024
BATCH_FREE_MAX = 3
BATCH_PRO_MAX = 25
PDF_PATHS = ("/api/v1/validate-pdf", "/validate")
BATCH_PATH = "/api/v1/validate/batch"
# Webhook deliveries are JSON documents, far below the XML cap; 2 MB leaves room for a 500-line Stripe invoice.
MAX_WEBHOOK_BODY_BYTES = 2 * 1024 * 1024
WEBHOOK_PATHS = ("/api/v1/webhooks/stripe", "/api/v1/webhooks/woocommerce", "/api/v1/webhooks/dry-run",
                 "/integrations/webhooks")
# POST paths that parse and validate a document (official engine). They share one admission gate (see below).
VALIDATION_PATHS = frozenset({"/api/v1/validate", "/api/v1/validate-pdf", BATCH_PATH, "/validate", *WEBHOOK_PATHS})

STRICT_CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; font-src 'self'; "
    "connect-src 'self'; object-src 'none'; base-uri 'self'; frame-ancestors 'none'; form-action 'self'"
)
DOCS_CSP = (
    "default-src 'self'; script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
    "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; img-src 'self' data: https://fastapi.tiangolo.com; "
    "font-src 'self' https://cdn.jsdelivr.net; connect-src 'self'; object-src 'none'; base-uri 'self'; frame-ancestors 'none'"
)
XML_CSP = "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'"

log = logging.getLogger("einvoice")

VERDICT_SCOPE = (
    "Public Beta. Official CEN EN 16931 and XRechnung XSD + Schematron run for UBL and CII; KSeF FA(2)/FA(3), Facturae "
    "and Veri*factu get their official XSD plus VelaGrid arithmetic and hash checks; Factur-X / ZUGFeRD MINIMUM, BASIC WL, "
    "BASIC and EXTENDED get the FeRD / FNFE-MPE Factur-X 1.10.0 XSD + Schematron of their profile, and the EN 16931 profile "
    "the CEN rules. Everything runs offline from a pinned bundle. Verify independently before regulatory submission while field QA of this engine is in progress."
)


def engine_health() -> dict[str, Any]:
    engine = official.get_engine()
    ok = engine.available
    manifest = official.manifest()
    return {
        "status": "ok" if ok else "unavailable",
        "error": None if ok else engine.error,
        "bundle_version": official.bundle_version(),
        "bundle_intact": official.bundle_intact(),
        "profiles": manifest.get("profiles", {}),
        "versions": official.engine_versions(),
        "official_rules": len(engine.rule_ids()) if ok else 0,
        "load_ms": engine.load_ms,
        "isolation": engine.isolation(),
    }


# --------------------------------------------------------------------------- templates & static hashing


def hash_static_files() -> dict[str, str]:
    root = STATIC_DIR.resolve()
    return {
        p.relative_to(STATIC_DIR).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()[:10]
        for p in sorted(STATIC_DIR.rglob("*"))
        if p.is_file() and p.resolve().is_relative_to(root)
    }


def build_templates() -> Jinja2Templates:
    env = jinja2.Environment(
        loader=jinja2.FileSystemLoader(str(TEMPLATES_DIR)),
        autoescape=jinja2.select_autoescape(default=True, default_for_string=True),
        trim_blocks=True,
        lstrip_blocks=True,
    )
    hashes = hash_static_files()

    def static_url(path: str) -> str:
        clean = posixpath.normpath("/" + path.lstrip("/")).lstrip("/")
        digest = hashes.get(clean)
        return f"/static/{clean}?v={digest}" if digest else f"/static/{clean}"

    env.globals.update(static_url=static_url, year=date.today().year, synthetic_label=SYNTHETIC_LABEL)
    return Jinja2Templates(env=env)


# --------------------------------------------------------------------------- middleware


def structured_size_error(path: str = "") -> dict[str, Any]:
    if path in WEBHOOK_PATHS:
        return {"detail": f"Webhook body exceeds {MAX_WEBHOOK_BODY_BYTES:,} bytes (2 MB).", "status": "FAIL", "valid": False}
    if path == BATCH_PATH:
        message = (f"Batch request body exceeds {MAX_BATCH_BODY_BYTES:,} bytes ({human_bytes(MAX_BATCH_BODY_BYTES)}). "
                   "Split it into smaller batches.")
        return {"valid": False, "status": "FAIL", "summary": message, "detail": message, "errors": [], "results": []}
    if path in PDF_PATHS:
        return rejected_result(DocumentRejected(413, "PDF-SIZE-01", f"Upload exceeds {MAX_PDF_REQUEST_BYTES:,} bytes; PDFs are "
                                                f"limited to {MAX_PDF_BYTES:,} bytes ({human_bytes(MAX_PDF_BYTES)})."))
    return rejected_result(
        DocumentRejected(413, "XML-SIZE-01", f"Request body exceeds {MAX_REQUEST_BODY_BYTES:,} bytes; XML is limited to "
                                             f"{MAX_XML_BYTES:,} bytes ({human_bytes(MAX_XML_BYTES)}).")
    )


def busy_body(path: str) -> dict[str, Any]:
    """Structured 503 for a validation request that could not get an admission slot in time."""
    message = (f"The validator is at capacity ({VALIDATION_INFLIGHT_MAX} validations in flight); nothing was processed. "
               f"Retry in a few seconds.")
    if path in WEBHOOK_PATHS:
        return {"detail": message, "status": "FAIL", "valid": False}
    return busy_result(message)


class ValidationAdmissionMiddleware:
    """Bound how many validation requests hold a body, parse trees and engine time at once.

    It wraps the body-size middleware, so a request waiting for a slot has not had its body read yet: queued requests
    cost a coroutine, not megabytes. A request that cannot get a slot within `timeout_s` gets a structured 503 with
    Retry-After instead of piling up behind slow documents (T-052: memory stays bounded under any concurrency)."""

    def __init__(self, app: ASGIApp, paths: frozenset[str], max_inflight: int, timeout_s: float,
                 max_declared_xml_bytes: int | None = None) -> None:
        self.app = app
        self.paths = paths
        self.timeout_s = timeout_s
        self.max_inflight = max_inflight
        self.max_declared_xml_bytes = max_declared_xml_bytes
        self._sem: asyncio.Semaphore | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

    def _declares_oversized_xml(self, scope: Scope) -> int | None:
        headers = dict(scope["headers"])
        ctype = headers.get(b"content-type", b"").split(b";")[0].strip().lower()
        declared = headers.get(b"content-length", b"")
        if self.max_declared_xml_bytes is None or ctype not in (b"application/xml", b"text/xml") or not declared.isdigit():
            return None
        return int(declared) if int(declared) > self.max_declared_xml_bytes else None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] != "POST" or scope.get("path", "") not in self.paths:
            await self.app(scope, receive, send)
            return
        oversized = self._declares_oversized_xml(scope)
        if oversized is not None:  # answered from the header alone, also when every slot is taken
            exc = DocumentRejected(413, "XML-SIZE-01", f"XML is {oversized:,} bytes; the limit is {MAX_XML_BYTES:,} "
                                                       f"bytes ({human_bytes(MAX_XML_BYTES)}).")
            await JSONResponse(rejected_result(exc), status_code=413)(scope, receive, send)
            return
        loop = asyncio.get_running_loop()
        if self._sem is None or self._loop is not loop:  # one semaphore per event loop (tests run several loops)
            self._sem, self._loop = asyncio.Semaphore(self.max_inflight), loop
        sem = self._sem
        try:
            await asyncio.wait_for(sem.acquire(), self.timeout_s)
        except TimeoutError:
            response = JSONResponse(busy_body(scope.get("path", "")), status_code=503,
                                    headers={"Retry-After": "5", "Cache-Control": "no-store"})
            await response(scope, receive, send)
            return
        try:
            await self.app(scope, receive, send)
        finally:
            sem.release()


class BodySizeLimitMiddleware:
    """Reject oversized bodies before any parser buffers them. Limits are per path (default `max_bytes`)."""

    def __init__(self, app: ASGIApp, max_bytes: int, path_limits: dict[str, int] | None = None) -> None:
        self.app = app
        self.max_bytes = max_bytes
        self.path_limits = path_limits or {}

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] in ("GET", "HEAD", "OPTIONS"):
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "")
        limit = self.path_limits.get(path, self.max_bytes)
        too_large = JSONResponse(structured_size_error(path), status_code=413)
        declared = dict(scope["headers"]).get(b"content-length", b"")
        if declared.isdigit() and int(declared) > limit:
            await too_large(scope, receive, send)
            return
        body = bytearray()
        more = True
        while more:
            message = await receive()
            if message["type"] != "http.request":
                return
            body.extend(message.get("body", b""))
            more = message.get("more_body", False)
            if len(body) > limit:
                await too_large(scope, receive, send)
                return
        replayed = False

        async def replay() -> Message:
            nonlocal replayed
            if replayed:
                return await receive()
            replayed = True
            return {"type": "http.request", "body": bytes(body), "more_body": False}

        await self.app(scope, replay, send)


def client_ip(request: Request, cfg: Settings) -> str:
    peer = request.client.host if request.client else "unknown"
    if cfg.trust_proxy_headers:
        try:
            peer_ip = ipaddress.ip_address(peer)
            trusted = peer_ip.is_private or peer_ip.is_loopback
        except ValueError:
            trusted = False
        if trusted:
            for hop in reversed(",".join(request.headers.getlist("x-forwarded-for")).split(",")):
                try:
                    addr = ipaddress.ip_address(hop.strip())
                except ValueError:
                    break
                peer = str(addr)
                if not (addr.is_private or addr.is_loopback):
                    break
    return peer


# --------------------------------------------------------------------------- view helpers


def gauge_offset(score: int) -> str:
    return f"{100 - max(0, min(100, score)):.1f}"


def status_class(status: str | None) -> str:
    return {"PASS": "is-pass", "WARN": "is-warn"}.get(status or "", "is-fail")


def scenario_label(sample_id: str, result: dict[str, Any]) -> str:
    n = len(result["errors"])
    if sample_id == "facturx-broken":
        return f"Factur-X · {n} Error{'s' if n != 1 else ''}"
    return SAMPLES[sample_id].tab_label


def build_scenarios() -> list[dict[str, Any]]:
    scenarios = []
    for sample in SAMPLES.values():
        _status, result = validate_document(sample.xml)
        scenarios.append(
            {
                "id": sample.id,
                "label": scenario_label(sample.id, result),
                "sample": sample,
                "result": result,
                "offset": gauge_offset(result["score"]),
                "status_class": status_class(result["status"]),
            }
        )
    return scenarios


def api_error(status_code: int, message: str, headers: dict[str, str] | None = None, **extra: Any) -> JSONResponse:
    payload = {"valid": False, "status": "FAIL", "summary": message, "detail": message, "errors": [], **extra}
    return JSONResponse(payload, status_code=status_code, headers={"Cache-Control": "no-store", **(headers or {})})


def empty_pdf_meta(pdf_bytes: int) -> dict[str, Any]:
    return {"pdf_bytes": pdf_bytes, "embedded_xml_filename": None, "embedded_xml_bytes": 0}


def validate_batch_item(index: int, item: Any) -> dict[str, Any]:
    """Validate one batch entry. Bad entries become per-item rejections; nothing here raises."""
    item_id = f"inv-{index + 1}"
    if isinstance(item, dict) and isinstance(item.get("id"), (str, int)) and not isinstance(item.get("id"), bool):
        item_id = str(item["id"])[:64] or item_id
    xml = item.get("xml") if isinstance(item, dict) else None
    if not isinstance(xml, str) or not xml.strip():
        exc = DocumentRejected(422, "XML-WF-01", "Batch item must be an object with a non-empty string field 'xml'.")
        return {"id": item_id, "http_status": 422, **rejected_result(exc)}
    profile = item.get("profile", "auto")
    status_code, result = validate_document(xml, (profile if isinstance(profile, str) else "auto")[:32])
    return {"id": item_id, "http_status": status_code, **result}


# --------------------------------------------------------------------------- app factory


def create_app(*, settings: Settings | None = None, db: Database | None = None,
               rate_limiter: TokenBucketRateLimiter | None = None) -> FastAPI:
    cfg = settings or get_settings()
    logging.basicConfig(level=getattr(logging, cfg.log_level, logging.INFO),
                        format="%(asctime)s %(levelname)s [%(name)s] %(message)s")
    database = db or Database(cfg.database_path)
    limiter = rate_limiter or TokenBucketRateLimiter()
    templates = build_templates()
    official.get_engine().load()  # before the landing samples run, so their shown validation time excludes the start-up
    scenarios = build_scenarios()
    if cfg.ip_hash_salt == DEFAULT_SALT:
        log.warning("IP_HASH_SALT is the public default; set a random value in production.")
    if cfg.bootstrap_pro_api_key:
        if bootstrap_key(database, cfg.bootstrap_pro_api_key):
            log.info("Registered the BOOTSTRAP_PRO_API_KEY hash in api_keys.")

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        # Compile the official XSD + Schematron bundle before the first request (~1 s, once per process).
        engine = official.get_engine()
        if not await run_in_threadpool(engine.load):
            log.error("Official validation engine unavailable: %s", engine.error)
        yield
        await run_in_threadpool(engine.close)
        if db is None:
            database.close()

    app = FastAPI(
        title="EuroInvoice Shield API",
        description=(
            "Public Beta. XXE-safe, deterministic validation for EN 16931 UBL/CII, XRechnung, ZUGFeRD, Factur-X, "
            "KSeF FA(2)/FA(3), Facturae and Veri*factu. The official XSD and Schematron artefacts (CEN EN 16931 1.3.16, "
            "XRechnung 3.0.2, Factur-X 1.10.0 profiles, KSeF, Facturae and AEAT schemas) run offline from a pinned bundle; every issue names its "
            "rule ID, artefact version, XPath and line. While the engine is in field QA a PASS is not a certified "
            "compliance verdict: verify independently before regulatory submission. "
            f"Input limits: {public_limits()['summary']} "
            "Self-hosted bridge: with STRIPE_WEBHOOK_SECRET / WOOCOMMERCE_WEBHOOK_SECRET set, signed Stripe "
            "(invoice.finalized) and WooCommerce (order) webhooks generate XRechnung 3.0 UBL or Factur-X CII, validate "
            "it with the same engine and store a receipt plus the XML (auth-gated download); without a secret the "
            "endpoint answers 503 'not configured'. "
            + ("This server has the bridge configured." if (cfg.stripe_webhook_secret or cfg.woocommerce_webhook_secret)
               else "This server has no webhook secret configured (hosted bridge: waitlist).")
        ),
        version=__version__,
        docs_url="/docs",
        redoc_url=None,
        swagger_ui_parameters={"validatorUrl": None},
        lifespan=lifespan,
    )
    app.state.settings = cfg
    app.state.db = database
    app.state.rate_limiter = limiter
    app.state.templates = templates

    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
    app.add_middleware(
        BodySizeLimitMiddleware,
        max_bytes=MAX_REQUEST_BODY_BYTES,
        path_limits={**{p: MAX_PDF_REQUEST_BYTES for p in PDF_PATHS}, BATCH_PATH: MAX_BATCH_BODY_BYTES,
                     **{p: MAX_WEBHOOK_BODY_BYTES for p in WEBHOOK_PATHS}},
    )
    app.add_middleware(
        ValidationAdmissionMiddleware,
        paths=VALIDATION_PATHS,
        max_inflight=VALIDATION_INFLIGHT_MAX,
        timeout_s=float(VALIDATION_QUEUE_TIMEOUT_S),
        max_declared_xml_bytes=MAX_XML_BYTES + 1024,  # slack: BOM and surrounding whitespace are not counted
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cfg.cors_origins,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["Content-Type", "Accept", "X-API-Key"],
        allow_credentials=False,
        max_age=600,
    )
    if cfg.allowed_hosts:
        app.add_middleware(TrustedHostMiddleware, allowed_hosts=list(cfg.allowed_hosts))

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        path = request.url.path
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=(), payment=()"
        response.headers["Cross-Origin-Opener-Policy"] = "same-origin"
        if path.startswith("/docs"):
            response.headers["Content-Security-Policy"] = DOCS_CSP
        elif path == "/sitemap.xml":
            response.headers["Content-Security-Policy"] = XML_CSP
        else:
            response.headers["Content-Security-Policy"] = STRICT_CSP
        if path.startswith("/static/") and response.status_code == 200:
            if request.query_params.get("v") or path.startswith("/static/fonts/"):
                response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
            else:
                response.headers["Cache-Control"] = "public, max-age=300"
        return response

    def enforce_rate_limit(request: Request, bucket: str, rpm: int, key: str | None = None) -> None:
        allowed, retry_after = limiter.check(bucket, key or client_ip(request, cfg), rpm)
        if not allowed:
            raise HTTPException(429, "Rate limit exceeded. Please retry shortly.", headers={"Retry-After": str(retry_after)})

    def page_context(**extra: Any) -> dict[str, Any]:
        return {"base_url": cfg.public_base_url, "rule_count": len(RULES),
                "bridge_live": bool(cfg.stripe_webhook_secret or cfg.woocommerce_webhook_secret), **extra}

    def render_home(request: Request, *, active: str = "xrechnung-valid", xml_value: str = "",
                    user_result: dict[str, Any] | None = None, user_status: int = 200,
                    lead_state: str | None = None, status_code: int = 200) -> HTMLResponse:
        user_pdf = (user_result or {}).get("pdf_extraction")
        grouped = rules_by_cluster()
        return templates.TemplateResponse(
            request=request,
            name="index.html",
            context=page_context(
                scenarios=scenarios,
                active=active,
                xml_value=xml_value,
                user_result=user_result,
                user_status=user_status,
                user_pdf=user_pdf,
                user_offset=gauge_offset(user_result["score"]) if user_result else "100.0",
                user_status_class=status_class(user_result["status"]) if user_result else "",
                grouped=grouped,
                clusters=CLUSTERS,
                lead_state=lead_state,
                canonical_url=f"{cfg.public_base_url}/",
                sample_xml=SAMPLES["facturx-broken"].xml,
            ),
            status_code=status_code,
        )

    # ----------------------------------------------------------------- error handlers

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException):
        if request.url.path.startswith("/api/"):
            response = api_error(exc.status_code, str(exc.detail))
            for key, value in (exc.headers or {}).items():
                response.headers[key] = value
            return response
        title = "Page not found" if exc.status_code == 404 else "Request failed"
        return templates.TemplateResponse(
            request=request, name="error.html",
            context=page_context(status_code=exc.status_code, title=title, message=str(exc.detail), canonical_url=None),
            status_code=exc.status_code, headers=exc.headers,
        )

    @app.exception_handler(RequestValidationError)
    async def request_validation_error(request: Request, exc: RequestValidationError):
        return api_error(422, "Request validation failed.", issues=[e.get("msg", "") for e in exc.errors()])

    # ----------------------------------------------------------------- API

    @app.api_route("/healthz", methods=["GET", "HEAD"], include_in_schema=False)
    async def healthz() -> PlainTextResponse:
        """Cheap liveness probe for Docker / reverse proxy (no DB, no templates)."""
        return PlainTextResponse("ok\n", headers={"Cache-Control": "no-store"})

    @app.get("/api/v1/health")
    async def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "version": __version__,
            "rule_count": len(RULES),
            "supported_profiles": [{"key": k, "label": v} for k, v in SUPPORTED_PROFILES.items()],
            "max_xml_bytes": MAX_XML_BYTES,
            "max_xml_tags": MAX_XML_TAGS,
            "max_invoice_lines": MAX_INVOICE_LINES,
            "max_request_body_bytes": MAX_REQUEST_BODY_BYTES,
            "limits": public_limits(),
            "verdict_scope": VERDICT_SCOPE,
            "max_pdf_bytes": MAX_PDF_BYTES,
            "batch": {"free_max_invoices": BATCH_FREE_MAX, "pro_max_invoices": BATCH_PRO_MAX, "max_body_bytes": MAX_BATCH_BODY_BYTES},
            "database": "ok" if database.ping() else "error",
            "validation_engine": engine_health(),
            "webhook_bridge": bridge_status(),
        }

    @app.get("/api/v1/rules")
    async def api_rules() -> dict[str, Any]:
        return {"count": len(RULES), "clusters": CLUSTERS, "rules": [r.to_dict() for r in RULES]}

    @app.get("/api/v1/rules/{rule_id}")
    async def api_rule(rule_id: str) -> dict[str, Any]:
        rule = get_rule(rule_id)
        if rule is None:
            raise HTTPException(404, f"Unknown rule '{rule_id}'.")
        return rule.to_dict()

    @app.get("/api/v1/rules/official/{rule_id}")
    async def api_official_rule(rule_id: str) -> dict[str, Any]:
        detail = official.get_engine().rule_detail(rule_id[:64])
        if detail is None:
            raise HTTPException(404, f"No bundled official rule '{rule_id[:64]}'.")
        return detail

    @app.get("/api/v1/samples")
    async def api_samples() -> dict[str, Any]:
        return {"label": SYNTHETIC_LABEL, "samples": [s.summary() for s in SAMPLES.values()]}

    @app.get("/api/v1/samples/{sample_id}")
    async def api_sample(sample_id: str) -> dict[str, Any]:
        sample = get_sample(sample_id)
        if sample is None:
            raise HTTPException(404, f"Unknown sample '{sample_id}'.")
        return {**sample.summary(), "xml": sample.xml}

    async def read_validate_payload(request: Request) -> tuple[bytes | str, str] | JSONResponse:
        ctype = request.headers.get("content-type", "").split(";")[0].strip().lower()
        profile = request.query_params.get("profile", "auto")
        if ctype in ("application/json", ""):
            raw = await request.body()
            if not raw:
                return api_error(400, "Send JSON {\"xml\": \"...\"}, an application/xml body, or a multipart 'file'.")
            try:
                data = json.loads(raw)
            except (ValueError, UnicodeDecodeError):
                return api_error(400, "Request body is not valid JSON.")
            if not isinstance(data, dict) or not isinstance(data.get("xml"), str) or not data["xml"].strip():
                return api_error(422, "JSON body must contain a non-empty string field 'xml'.")
            prof = data.get("profile", profile)
            return data["xml"], prof if isinstance(prof, str) else "auto"
        if ctype in ("application/xml", "text/xml"):
            return await request.body(), profile
        if ctype in ("multipart/form-data", "application/x-www-form-urlencoded"):
            try:
                form = await request.form(max_files=1, max_fields=10, max_part_size=MAX_REQUEST_BODY_BYTES)
            except Exception:
                return api_error(400, "Malformed form body.")
            upload = form.get("file")
            prof = form.get("profile") or profile
            prof = prof if isinstance(prof, str) else "auto"
            if isinstance(upload, UploadFile):
                content = await upload.read(max(MAX_XML_BYTES, MAX_PDF_BYTES) + 1)
                if content:
                    return content, prof
            text = form.get("xml")
            if isinstance(text, str) and text.strip():
                return text, prof
            return api_error(422, "Form must contain an XML 'file' upload or an 'xml' text field.")
        return api_error(415, f"Unsupported Content-Type '{ctype}'. Use application/json, application/xml or multipart/form-data.")

    @app.post("/api/v1/validate")
    async def api_validate(request: Request) -> Response:
        enforce_rate_limit(request, "validate", cfg.rate_limit_validate_rpm)
        payload = await read_validate_payload(request)
        if isinstance(payload, JSONResponse):
            return payload
        xml, profile = payload
        if isinstance(xml, bytes) and looks_like_pdf(xml[:1024]):  # a Factur-X / ZUGFeRD PDF sent to the XML endpoint
            status_code, result = await validate_pdf_bytes(xml, profile)
        else:
            status_code, result = await run_in_threadpool(validate_document, xml, profile[:32])
        return JSONResponse(result, status_code=status_code, headers={"Cache-Control": "no-store"})

    async def validate_pdf_bytes(data: bytes, profile: str) -> tuple[int, dict[str, Any]]:
        try:
            extraction = await extract_embedded_xml_isolated(data, timeout=cfg.pdf_extract_timeout_s)
        except PdfRejected as exc:
            result = rejected_result(DocumentRejected(exc.status_code, exc.rule_id, exc.message))
            result["pdf_extraction"] = empty_pdf_meta(len(data))
            return exc.status_code, result
        status_code, result = await run_in_threadpool(
            lambda: validate_document(extraction.xml, (profile or "auto")[:32],
                                      hybrid_pdf_issues=extraction.conformance_issues()))
        result["pdf_extraction"] = extraction.metadata()
        return status_code, result

    @app.post("/api/v1/validate-pdf")
    async def api_validate_pdf(request: Request) -> Response:
        """Validate the XML embedded in a Factur-X / ZUGFeRD / XRechnung PDF/A-3 (multipart `file` or raw application/pdf)."""
        enforce_rate_limit(request, "validate-pdf", cfg.rate_limit_validate_rpm)
        ctype = request.headers.get("content-type", "").split(";")[0].strip().lower()
        profile = request.query_params.get("profile", "auto")
        if ctype in ("application/pdf", "application/octet-stream"):
            data = await request.body()
        elif ctype == "multipart/form-data":
            try:
                form = await request.form(max_files=1, max_fields=10, max_part_size=MAX_REQUEST_BODY_BYTES)
            except Exception:
                return api_error(400, "Malformed multipart body.")
            upload = form.get("file")
            prof = form.get("profile")
            profile = prof if isinstance(prof, str) and prof.strip() else profile
            data = await upload.read(MAX_PDF_BYTES + 1) if isinstance(upload, UploadFile) else b""
            if not data:
                return api_error(422, "Form must contain a non-empty PDF 'file' upload.", pdf_extraction=empty_pdf_meta(0))
        else:
            return api_error(415, f"Unsupported Content-Type '{ctype}'. Use multipart/form-data (field 'file') or application/pdf.")
        status_code, result = await validate_pdf_bytes(data, profile)
        return JSONResponse(result, status_code=status_code, headers={"Cache-Control": "no-store"})

    @app.post("/api/v1/validate/batch")
    async def api_validate_batch(request: Request) -> Response:
        """Validate up to 3 invoices per call (free) or 25 with a Pro `X-API-Key`."""
        raw_key = request.headers.get("x-api-key")
        record = None
        if raw_key is not None:
            record = await run_in_threadpool(verify_key, database, raw_key.strip())
            if record is None:
                return api_error(401, "Invalid or revoked X-API-Key.", headers={"WWW-Authenticate": 'ApiKey header="X-API-Key"'})
        tier = "pro" if record else "free"
        max_items = BATCH_PRO_MAX if record else BATCH_FREE_MAX
        if record:
            enforce_rate_limit(request, "batch-pro", cfg.rate_limit_batch_pro_rpm, key=record.key_prefix)
        else:
            enforce_rate_limit(request, "batch-free", cfg.rate_limit_batch_free_rpm)
        ctype = request.headers.get("content-type", "").split(";")[0].strip().lower()
        if ctype not in ("application/json", ""):
            return api_error(415, f"Unsupported Content-Type '{ctype}'. Send application/json {{\"invoices\": [...]}}.")
        try:
            data = json.loads(await request.body() or b"null")
        except (ValueError, UnicodeDecodeError):
            return api_error(400, "Request body is not valid JSON.")
        invoices = data.get("invoices") if isinstance(data, dict) else None
        if not isinstance(invoices, list) or not invoices:
            return api_error(422, "JSON body must contain a non-empty array 'invoices' of {id, xml, profile} objects.")
        if len(invoices) > BATCH_PRO_MAX:
            return api_error(422, f"A batch holds at most {BATCH_PRO_MAX} invoices; got {len(invoices)}. Split it into several requests.",
                             tier=tier, max_invoices=max_items, requested=len(invoices))
        if len(invoices) > max_items:
            return api_error(
                403, f"The free tier validates up to {BATCH_FREE_MAX} invoices per batch; got {len(invoices)}. "
                     f"Send a Pro X-API-Key for up to {BATCH_PRO_MAX}.",
                tier=tier, max_invoices=max_items, requested=len(invoices), upgrade_url=f"{cfg.public_base_url}/#pricing",
            )
        results = await run_in_threadpool(lambda: [validate_batch_item(i, item) for i, item in enumerate(invoices)])
        valid_count = sum(1 for r in results if r["valid"])
        body = {
            "tier": tier, "total": len(results), "valid_count": valid_count, "invalid_count": len(results) - valid_count,
            "max_invoices": max_items, "results": results,
        }
        return JSONResponse(body, status_code=200, headers={"Cache-Control": "no-store"})

    @app.post("/api/v1/leads")
    async def api_leads(request: Request) -> Response:
        enforce_rate_limit(request, "leads", cfg.rate_limit_leads_rpm)
        ctype = request.headers.get("content-type", "").split(";")[0].strip().lower()
        is_form = ctype in ("application/x-www-form-urlencoded", "multipart/form-data")
        try:
            if is_form:
                form = await request.form(max_files=0, max_fields=12)
                raw = {k: v for k, v in form.items() if isinstance(v, str)}
            else:
                raw = json.loads(await request.body() or b"{}")
                if not isinstance(raw, dict):
                    raise ValueError
        except Exception:
            return api_error(400, "Malformed request body.")
        try:
            lead = LeadRequest.model_validate(raw)
        except ValidationError as exc:
            message = exc.errors()[0].get("msg", "Invalid input.").removeprefix("Value error, ")
            if is_form:
                return RedirectResponse("/?lead=invalid#pro", status_code=303)
            return JSONResponse({"ok": False, "message": message}, status_code=422)
        if not lead.website:  # honeypot filled → pretend success, store nothing
            database.insert_lead(
                email=lead.email, company=lead.company, interest=lead.interest, volume=lead.volume,
                message=lead.message, source=lead.source, ip_hash=hash_ip(client_ip(request, cfg), cfg.ip_hash_salt),
            )
        if is_form:
            return RedirectResponse("/?lead=ok#pro", status_code=303)
        return JSONResponse({"ok": True, "message": "Thanks — we reply within one business day."}, status_code=201)

    # ----------------------------------------------------------------- webhook bridge

    seller_cfg = dict(cfg.bridge_seller)

    def bridge_format(request: Request) -> str | None:
        fmt = (request.query_params.get("format") or cfg.bridge_default_format).strip().lower()
        return fmt if fmt in bridge.FORMATS else None

    def bridge_status() -> dict[str, Any]:
        return {
            "stripe": "configured" if cfg.stripe_webhook_secret else "not_configured",
            "woocommerce": "configured" if cfg.woocommerce_webhook_secret else "not_configured",
            "seller_configured": bool(seller_cfg.get("name") and seller_cfg.get("country")),
            "default_format": cfg.bridge_default_format,
            "formats": {k: v[2] for k, v in bridge.FORMATS.items()},
            "retention": {"days": cfg.bridge_retention_days, "max_receipts": cfg.bridge_retention_max},
        }

    def stored_receipt(row: Any, *, duplicate: bool) -> dict[str, Any]:
        receipt = json.loads(row["receipt_json"])
        receipt["duplicate"] = duplicate
        return receipt

    async def deliver(request: Request, source: str, payload: dict[str, Any], event_type: str, event_id: str) -> Response:
        fmt = bridge_format(request)
        if fmt is None:
            return api_error(422, f"Unknown format. Use one of: {', '.join(bridge.FORMATS)}.")
        key = bridge.dedupe_key(source, payload)
        existing = await run_in_threadpool(database.bridge_find, key)
        if existing is not None and existing["status"] == "valid":
            # Retries, replays and later updates of the same invoice / order return the original receipt unchanged.
            return JSONResponse(stored_receipt(existing, duplicate=True), headers={"Cache-Control": "no-store"})
        receipt_id = bridge.new_receipt_id()
        received = datetime.now(timezone.utc).isoformat(timespec="seconds")
        receipt, xml = await run_in_threadpool(
            bridge.convert, source, payload, fmt=fmt, seller_cfg=seller_cfg, zero_category=cfg.bridge_zero_vat_category,
            verdict_scope=VERDICT_SCOPE, event_type=event_type, event_id=event_id, received_at=received,
            receipt_id=receipt_id,
        )
        expires = (datetime.fromisoformat(received) + timedelta(days=cfg.bridge_retention_days)).isoformat(timespec="seconds")
        receipt["receipt_url"] = f"{cfg.public_base_url}/api/v1/webhooks/receipts/{receipt_id}"
        if xml is not None:
            receipt["artifact"] = {"id": receipt_id, "media_type": "application/xml", "expires_at": expires,
                                   "download_url": f"{cfg.public_base_url}/api/v1/webhooks/artifacts/{receipt_id}",
                                   "auth": "X-API-Key (Pro)"}
        await run_in_threadpool(
            lambda: database.bridge_store(
                receipt_id=receipt_id, source=source, dedupe_key=key, event_id=event_id, status=receipt["status"],
                output_format=fmt, created_at=received, receipt_json=bridge.receipt_json(receipt), xml=xml,
                retention_days=cfg.bridge_retention_days, retention_max=cfg.bridge_retention_max,
            )
        )
        log.info("bridge %s %s → %s (%s)", source, event_id or "-", receipt["status"], receipt_id)
        return JSONResponse(receipt, status_code=200, headers={"Cache-Control": "no-store"})

    def parse_json_object(body: bytes) -> dict[str, Any] | None:
        try:
            data = json.loads(body)
        except (ValueError, UnicodeDecodeError):
            return None
        return data if isinstance(data, dict) else None

    @app.post("/api/v1/webhooks/stripe")
    async def webhook_stripe(request: Request) -> Response:
        """Stripe `invoice.finalized` → EN 16931 XML + compliance receipt. Requires a valid `Stripe-Signature`."""
        enforce_rate_limit(request, "webhook", cfg.rate_limit_webhook_rpm)
        if not cfg.stripe_webhook_secret:
            return api_error(503, "The Stripe bridge is not configured on this server (STRIPE_WEBHOOK_SECRET).")
        body = await request.body()
        try:
            bridge.verify_stripe(cfg.stripe_webhook_secret, request.headers.get("stripe-signature"), body,
                                 tolerance_s=cfg.stripe_signature_tolerance_s)
        except bridge.SignatureError as exc:
            return api_error(400, str(exc))
        event = parse_json_object(body)
        if event is None or event.get("object") != "event":
            return api_error(400, "Body is not a Stripe event object.")
        event_type = str(event.get("type") or "")
        if event_type != bridge.STRIPE_EVENT:
            return JSONResponse({"received": True, "ignored": True,
                                 "reason": f"Event type '{event_type[:80]}' is not handled; subscribe to {bridge.STRIPE_EVENT}."})
        return await deliver(request, "stripe", event, event_type, str(event.get("id") or "")[:80])

    @app.post("/api/v1/webhooks/woocommerce")
    async def webhook_woocommerce(request: Request) -> Response:
        """WooCommerce order webhook → EN 16931 XML + receipt for paid orders. Requires `X-WC-Webhook-Signature`."""
        enforce_rate_limit(request, "webhook", cfg.rate_limit_webhook_rpm)
        if not cfg.woocommerce_webhook_secret:
            return api_error(503, "The WooCommerce bridge is not configured on this server (WOOCOMMERCE_WEBHOOK_SECRET).")
        body = await request.body()
        signature = request.headers.get("x-wc-webhook-signature")
        if signature is None and bridge.is_woocommerce_ping(body):
            return JSONResponse({"received": True, "ping": True})
        try:
            bridge.verify_woocommerce(cfg.woocommerce_webhook_secret, signature, body)
        except bridge.SignatureError as exc:
            return api_error(400, str(exc))
        if bridge.is_woocommerce_ping(body):
            return JSONResponse({"received": True, "ping": True})
        order = parse_json_object(body)
        if order is None:
            return api_error(400, "Body is not a JSON order object.")
        topic = (request.headers.get("x-wc-webhook-topic") or "order.updated").strip()[:60]
        if not topic.startswith("order."):
            return JSONResponse({"received": True, "ignored": True, "reason": f"Topic '{topic}' is not an order topic."})
        status = str(order.get("status") or "")
        if status not in bridge.WOO_INVOICE_STATUSES:
            return JSONResponse({"received": True, "ignored": True,
                                 "reason": f"Order status '{status[:40]}' is not invoiced; waiting for processing or completed."})
        delivery = (request.headers.get("x-wc-webhook-delivery-id") or "").strip()[:80]
        return await deliver(request, "woocommerce", order, topic, delivery)

    async def require_bridge_key(request: Request) -> JSONResponse | None:
        raw_key = (request.headers.get("x-api-key") or "").strip()
        record = await run_in_threadpool(verify_key, database, raw_key) if raw_key else None
        if record is None or (cfg.bridge_owner_key_prefix and record.key_prefix != cfg.bridge_owner_key_prefix):
            return api_error(401, "A valid Pro X-API-Key authorised for this bridge is required.",
                             headers={"WWW-Authenticate": 'ApiKey header="X-API-Key"'})
        return None

    @app.get("/api/v1/webhooks/artifacts/{receipt_id}")
    async def webhook_artifact(request: Request, receipt_id: str) -> Response:
        """Download the generated EN 16931 XML for a receipt (Pro `X-API-Key`)."""
        denied = await require_bridge_key(request)
        if denied is not None:
            return denied
        row = await run_in_threadpool(database.bridge_get, receipt_id[:64])
        if row is None or row["xml"] is None:
            return api_error(404, "No artifact with that ID (it may have expired under the retention policy).")
        receipt = json.loads(row["receipt_json"])
        number = ((receipt.get("invoice") or {}).get("number") or receipt_id)
        filename = re.sub(r"[^A-Za-z0-9._-]+", "_", f"{number}-{row['output_format']}")[:100] + ".xml"
        xml = bytes(row["xml"])
        return Response(xml, media_type="application/xml", headers={
            "Content-Disposition": f'attachment; filename="{filename}"', "Cache-Control": "no-store",
            "X-Content-SHA256": hashlib.sha256(xml).hexdigest(), "X-Receipt-Status": row["status"],
        })

    @app.get("/api/v1/webhooks/receipts/{receipt_id}")
    async def webhook_receipt(request: Request, receipt_id: str) -> Response:
        """Fetch a stored compliance receipt (Pro `X-API-Key`)."""
        denied = await require_bridge_key(request)
        if denied is not None:
            return denied
        row = await run_in_threadpool(database.bridge_get, receipt_id[:64])
        if row is None:
            return api_error(404, "No receipt with that ID (it may have expired under the retention policy).")
        return JSONResponse(stored_receipt(row, duplicate=False), headers={"Cache-Control": "no-store"})

    async def dry_run(source: str, body: bytes, fmt: str) -> tuple[int, dict[str, Any]]:
        payload = parse_json_object(body)
        if payload is None:
            return 400, {"detail": "Body is not a JSON object."}
        event_type = str(payload.get("type") or "") if source == "stripe" else "order.updated"
        receipt, xml = await run_in_threadpool(
            bridge.convert, source, payload, fmt=fmt, seller_cfg=bridge.DEMO_SELLER,
            zero_category=cfg.bridge_zero_vat_category, verdict_scope=VERDICT_SCOPE, event_type=event_type,
            event_id=str(payload.get("id") or "")[:80], received_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
            receipt_id=None,
        )
        receipt["dry_run"] = True
        receipt["seller_note"] = "Dry run: signature not checked, nothing stored, seller = SYNTHETIC EXAMPLE demo seller."
        receipt["xml"] = xml.decode("utf-8") if xml is not None else None
        return 200, receipt

    @app.post("/api/v1/webhooks/dry-run")
    async def webhook_dry_run(request: Request) -> Response:
        """Map a Stripe event or WooCommerce order and validate the XML — no signature, nothing stored."""
        enforce_rate_limit(request, "validate", cfg.rate_limit_validate_rpm)
        source = (request.query_params.get("source") or "").strip().lower()
        if source not in bridge.SOURCES:
            return api_error(422, "Query parameter 'source' must be 'stripe' or 'woocommerce'.")
        fmt = bridge_format(request)
        if fmt is None:
            return api_error(422, f"Unknown format. Use one of: {', '.join(bridge.FORMATS)}.")
        status_code, body = await dry_run(source, await request.body(), fmt)
        if status_code != 200:
            return api_error(status_code, body["detail"])
        return JSONResponse(body, headers={"Cache-Control": "no-store"})

    def render_bridge(request: Request, *, source: str, fmt: str, payload_text: str,
                      receipt: dict[str, Any] | None = None, error: str | None = None, status_code: int = 200) -> HTMLResponse:
        return templates.TemplateResponse(
            request=request, name="webhooks.html",
            context=page_context(
                canonical_url=f"{cfg.public_base_url}/integrations/webhooks", samples=BRIDGE_SAMPLES, source=source,
                fmt=fmt, formats={k: v[2] for k, v in bridge.FORMATS.items()}, payload_text=payload_text,
                receipt=receipt, error=error, receipt_pretty=json.dumps(
                    {k: v for k, v in (receipt or {}).items() if k != "xml"}, indent=2, ensure_ascii=False) if receipt else "",
                status=bridge_status(), engine=engine_health(),
            ),
            status_code=status_code,
        )

    @app.get("/integrations/webhooks", response_class=HTMLResponse)
    async def webhooks_page(request: Request, source: str = "stripe", format: str = "") -> HTMLResponse:
        src = source if source in BRIDGE_SAMPLES else "stripe"
        fmt = format if format in bridge.FORMATS else cfg.bridge_default_format
        return render_bridge(request, source=src, fmt=fmt, payload_text=sample_json(src))

    @app.post("/integrations/webhooks", response_class=HTMLResponse)
    async def webhooks_page_run(request: Request) -> HTMLResponse:
        enforce_rate_limit(request, "validate", cfg.rate_limit_validate_rpm)
        try:
            form = await request.form(max_files=0, max_fields=5, max_part_size=MAX_WEBHOOK_BODY_BYTES)
        except Exception:
            form = {}
        src = str(form.get("source") or "stripe")
        src = src if src in BRIDGE_SAMPLES else "stripe"
        fmt = str(form.get("format") or cfg.bridge_default_format)
        fmt = fmt if fmt in bridge.FORMATS else cfg.bridge_default_format
        text = str(form.get("payload") or "")[:MAX_WEBHOOK_BODY_BYTES]
        status_code, result = await dry_run(src, text.encode("utf-8"), fmt)
        if status_code != 200:
            return render_bridge(request, source=src, fmt=fmt, payload_text=text, error=result["detail"], status_code=400)
        return render_bridge(request, source=src, fmt=fmt, payload_text=text, receipt=result)

    # ----------------------------------------------------------------- HTML

    @app.get("/", response_class=HTMLResponse)
    async def home(request: Request, sample: str | None = None, lead: str | None = None) -> HTMLResponse:
        active = sample if sample in SAMPLES else "xrechnung-valid"
        xml_value = SAMPLES[sample].xml if sample in SAMPLES else ""
        lead_state = lead if lead in ("ok", "invalid") else None
        return render_home(request, active=active, xml_value=xml_value, lead_state=lead_state)

    @app.post("/validate", response_class=HTMLResponse)
    async def validate_form(request: Request) -> HTMLResponse:
        enforce_rate_limit(request, "validate", cfg.rate_limit_validate_rpm)
        if request.headers.get("content-type", "").lower().startswith("multipart/form-data"):
            try:
                form = await request.form(max_files=1, max_fields=10, max_part_size=MAX_REQUEST_BODY_BYTES)
            except Exception:
                form = None
            upload = form.get("file") if form is not None else None
            if isinstance(upload, UploadFile):
                head = await upload.read(1024)
                await upload.seek(0)
                if looks_like_pdf(head):
                    data = await upload.read(MAX_PDF_BYTES + 1)
                    prof = form.get("profile")
                    status_code, result = await validate_pdf_bytes(data, prof if isinstance(prof, str) else "auto")
                    return render_home(request, active="user", user_result=result, user_status=status_code)
        payload = await read_validate_payload(request)
        if isinstance(payload, JSONResponse):
            body = json.loads(payload.body)
            result = rejected_result(DocumentRejected(payload.status_code, "XML-WF-01", body["detail"]))
            return render_home(request, active="user", user_result=result, user_status=payload.status_code)
        xml, profile = payload
        status_code, result = await run_in_threadpool(validate_document, xml, profile[:32])
        text = xml.decode("utf-8", "replace") if isinstance(xml, bytes) else xml
        return render_home(request, active="user", xml_value=text[:200_000], user_result=result, user_status=status_code)

    @app.get("/rules", response_class=HTMLResponse)
    async def rules_index(request: Request) -> HTMLResponse:
        return templates.TemplateResponse(
            request=request, name="rules.html",
            context=page_context(grouped=rules_by_cluster(), clusters=CLUSTERS, canonical_url=f"{cfg.public_base_url}/rules"),
        )

    @app.get("/rules/official/{rule_id}", response_class=HTMLResponse)
    async def official_rule_detail(request: Request, rule_id: str) -> Response:
        detail = official.get_engine().rule_detail(rule_id[:64])
        if detail is None:
            if rule_id in RULES_BY_ID:  # XSD-01..03 and other VelaGrid-only IDs live in the main reference
                return RedirectResponse(f"/rules/{rule_id}", status_code=301)
            raise HTTPException(404, f"No bundled official rule '{rule_id[:64]}'.")
        return templates.TemplateResponse(
            request=request, name="official_rule.html",
            context=page_context(detail=detail, canonical_url=f"{cfg.public_base_url}/rules/official/{rule_id}",
                                 velagrid_rule=get_rule(rule_id)),
        )

    @app.get("/rules/{rule_id}", response_class=HTMLResponse)
    async def rule_detail(request: Request, rule_id: str) -> Response:
        rule = get_rule(rule_id)
        if rule is None:
            raise HTTPException(404, f"No rule with ID '{rule_id}'.")
        if rule.id != rule_id:
            return RedirectResponse(f"/rules/{rule.id}", status_code=301)
        related = [r for r in RULES if r.cluster == rule.cluster and r.id != rule.id][:4]
        return templates.TemplateResponse(
            request=request, name="rule.html",
            context=page_context(rule=rule, related=related, cluster_label=CLUSTERS[rule.cluster],
                                 canonical_url=f"{cfg.public_base_url}/rules/{rule.id}"),
        )

    @app.get("/mandates", response_class=HTMLResponse)
    async def mandates_index(request: Request) -> HTMLResponse:
        return templates.TemplateResponse(
            request=request, name="mandates.html",
            context=page_context(mandates=list(MANDATES.values()), today=date.today(), last_reviewed=LAST_REVIEWED,
                                 canonical_url=f"{cfg.public_base_url}/mandates"),
        )

    @app.get("/mandates/{slug}", response_class=HTMLResponse)
    async def mandate_detail(request: Request, slug: str) -> Response:
        mandate = get_mandate(slug.lower())
        if mandate is None:
            raise HTTPException(404, f"No mandate hub for '{slug}'.")
        if mandate.slug != slug:
            return RedirectResponse(f"/mandates/{mandate.slug}", status_code=301)
        return templates.TemplateResponse(
            request=request, name="mandate.html",
            context=page_context(
                mandate=mandate, timeline=mandate.timeline(), rules=[RULES_BY_ID[r] for r in mandate.rule_ids],
                others=[m for m in MANDATES.values() if m.slug != mandate.slug], last_reviewed=LAST_REVIEWED,
                canonical_url=f"{cfg.public_base_url}/mandates/{mandate.slug}",
            ),
        )

    @app.get("/favicon.ico", include_in_schema=False)
    async def favicon() -> FileResponse:
        return FileResponse(STATIC_DIR / "favicon.svg", media_type="image/svg+xml")

    @app.get("/robots.txt", response_class=PlainTextResponse, include_in_schema=False)
    async def robots() -> str:
        return f"User-agent: *\nAllow: /\nDisallow: /api/\nDisallow: /validate\n\nSitemap: {cfg.public_base_url}/sitemap.xml\n"

    @app.get("/sitemap.xml", include_in_schema=False)
    async def sitemap() -> Response:
        base = cfg.public_base_url
        urls = ([f"{base}/", f"{base}/mandates"] + [f"{base}/mandates/{m}" for m in MANDATES]
                + [f"{base}/integrations/webhooks"]
                + [f"{base}/rules"] + [f"{base}/rules/{r.id}" for r in RULES])
        body = "".join(f"  <url><loc>{xml_escape(u)}</loc></url>\n" for u in urls)
        xml = f'<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n{body}</urlset>\n'
        return Response(xml, media_type="application/xml")

    @app.get("/llms.txt", response_class=PlainTextResponse, include_in_schema=False)
    async def llms() -> str:
        base = cfg.public_base_url
        bridge_live = bool(cfg.stripe_webhook_secret or cfg.woocommerce_webhook_secret)
        lines = [
            "# EuroInvoice Shield by VelaGrid",
            "",
            "> Public Beta. Hosted, XXE-safe validation for European B2B e-invoices: "
            "EN 16931 UBL 2.1 and CII, XRechnung 3.0, ZUGFeRD 2.x, Factur-X 1.0 (XML or PDF/A-3), Polish KSeF FA(2)/FA(3), "
            "Spanish Facturae and Veri*factu. Exact Decimal VAT math, Veri*factu hash-chain recomputation, and advisory "
            "IBAN / BIC / VAT ID / NIF checksums (warnings, as in the official validators). What runs offline from a "
            "pinned bundle: official CEN EN 16931 1.3.16 and XRechnung 3.0.2 XSD + Schematron for UBL and CII; official "
            "XSD plus VelaGrid rule checks for KSeF FA(2)/FA(3), Facturae 3.2.x and AEAT Veri*factu; the FeRD / "
            "FNFE-MPE Factur-X 1.10.0 XSD + Schematron for the Factur-X / ZUGFeRD profiles MINIMUM, BASIC WL, BASIC and "
            "EXTENDED (the EN 16931 profile uses the CEN rules). Not run: the extra EXTENDED-CTC-FR rules and the Peppol "
            "BIS Schematron. "
            "While the engine is in field QA a PASS is not a certified compliance verdict: verify independently.",
            "",
            f"Input limits: {public_limits()['summary']}",
            "",
            f"Canonical site: {base}/",
            "",
            "## Pages",
            f"- [Validator]({base}/): paste or upload an e-invoice XML or Factur-X / ZUGFeRD PDF and get a scored report with official rule IDs, XPaths and line numbers",
            f"- [Rule reference]({base}/rules): every check with its EN 16931 / national source",
            f"- [Country mandates]({base}/mandates): e-invoicing timelines, formats and rules for DE, FR, PL, ES",
            f"- [Stripe & WooCommerce webhooks]({base}/integrations/webhooks): try the mapping with a dry run (test payload, "
            "nothing stored). Live signed webhooks are " + ("enabled on this server" if bridge_live else
            "self-hosted only (set the webhook secret); not enabled on this hosted server, waitlist"),
            f"- [Sitemap]({base}/sitemap.xml)",
            "",
            "## Country mandate hubs",
        ]
        lines += [f"- [{m.country}: {m.h1.split(': ', 1)[-1]}]({base}/mandates/{m.slug}): {m.lede}" for m in MANDATES.values()]
        lines += [
            "",
            "## API",
            f"- [Health]({base}/api/v1/health): status, rule count, supported profiles, enforced input limits",
            f"- POST {base}/api/v1/validate: JSON {{\"xml\": \"...\", \"profile\": \"auto\"}}, raw application/xml, or multipart 'file' "
            f"(XML ≤ {human_bytes(MAX_XML_BYTES)}, ≤ {MAX_XML_TAGS:,} tags, ≤ {MAX_INVOICE_LINES:,} lines, else 413; "
            "a Factur-X / ZUGFeRD PDF uploaded here is routed to PDF extraction)",
            f"- POST {base}/api/v1/validate-pdf: Factur-X / ZUGFeRD PDF/A-3 (multipart 'file' or raw application/pdf, "
            f"≤ {human_bytes(MAX_PDF_BYTES)}); extracts the embedded XML safely and returns the report plus pdf_extraction metadata",
            f"- POST {base}/api/v1/validate/batch: JSON {{\"invoices\": [{{\"id\", \"xml\", \"profile\"}}]}}; "
            f"free tier up to {BATCH_FREE_MAX} invoices, Pro X-API-Key up to {BATCH_PRO_MAX}",
            f"- POST {base}/api/v1/webhooks/stripe: " + (
                "enabled on this server. " if cfg.stripe_webhook_secret else
                "self-hosted only: answers 503 'not configured' on this server until STRIPE_WEBHOOK_SECRET is set "
                "(hosted bridge: waitlist). ") +
            "Stripe invoice.finalized (Stripe-Signature HMAC-SHA256, 5-minute tolerance) → EN 16931 XML + JSON receipt",
            f"- POST {base}/api/v1/webhooks/woocommerce: " + (
                "enabled on this server. " if cfg.woocommerce_webhook_secret else
                "self-hosted only: answers 503 'not configured' on this server until WOOCOMMERCE_WEBHOOK_SECRET is set "
                "(hosted bridge: waitlist). ") +
            "WooCommerce processing / completed order webhooks (X-WC-Webhook-Signature) → EN 16931 XML + receipt",
            f"- POST {base}/api/v1/webhooks/dry-run?source=stripe|woocommerce&format=xrechnung-ubl|en16931-ubl|facturx-cii: "
            "map and validate a test payload, nothing stored",
            f"- GET {base}/api/v1/webhooks/artifacts/{{id}} and /api/v1/webhooks/receipts/{{id}}: stored XML and receipt "
            "(Pro X-API-Key)",
            f"- [Rule catalog]({base}/api/v1/rules): machine-readable rules",
            f"- [Samples]({base}/api/v1/samples): three SYNTHETIC EXAMPLE invoices",
            f"- [OpenAPI docs]({base}/docs)",
            "",
            "## Rule reference",
        ]
        lines += [f"- [{r.id}]({base}/rules/{r.id}): {r.title}" for r in RULES]
        return "\n".join(lines) + "\n"

    return app


app = create_app()
