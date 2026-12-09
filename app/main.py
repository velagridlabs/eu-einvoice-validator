"""EuroInvoice Shield by VelaGrid — FastAPI app: SSR UI, REST API, pSEO rule reference."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import logging
import posixpath
import time
from contextlib import asynccontextmanager
from datetime import date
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
from starlette.datastructures import UploadFile
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app import __version__
from app.config import DEFAULT_SALT, Settings, get_settings
from app.db import Database, TokenBucketRateLimiter, hash_ip
from app.models import LeadRequest
from app.rules import CLUSTERS, RULES, get_rule, rules_by_cluster
from app.samples import SAMPLES, SYNTHETIC_LABEL, get_sample
from app.validator import (
    MAX_XML_BYTES,
    SUPPORTED_PROFILES,
    DocumentRejected,
    rejected_result,
    validate_document,
)

BASE_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = BASE_DIR / "templates"
STATIC_DIR = BASE_DIR / "static"

# Raw XML is capped at 1 MiB by the validator; JSON escaping and multipart framing add overhead.
MAX_REQUEST_BODY_BYTES = MAX_XML_BYTES + 512 * 1024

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


def structured_size_error() -> dict[str, Any]:
    return rejected_result(
        DocumentRejected(413, "XML-SIZE-01", f"Request body exceeds {MAX_REQUEST_BODY_BYTES:,} bytes; XML is limited to {MAX_XML_BYTES:,} bytes (1 MB).")
    )


class BodySizeLimitMiddleware:
    """Reject oversized bodies before any parser buffers them."""

    def __init__(self, app: ASGIApp, max_bytes: int) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] in ("GET", "HEAD", "OPTIONS"):
            await self.app(scope, receive, send)
            return
        too_large = JSONResponse(structured_size_error(), status_code=413)
        declared = dict(scope["headers"]).get(b"content-length", b"")
        if declared.isdigit() and int(declared) > self.max_bytes:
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
            if len(body) > self.max_bytes:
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


def api_error(status_code: int, message: str, **extra: Any) -> JSONResponse:
    payload = {"valid": False, "status": "FAIL", "summary": message, "detail": message, "errors": [], **extra}
    return JSONResponse(payload, status_code=status_code, headers={"Cache-Control": "no-store"})


# --------------------------------------------------------------------------- app factory


def create_app(*, settings: Settings | None = None, db: Database | None = None,
               rate_limiter: TokenBucketRateLimiter | None = None) -> FastAPI:
    cfg = settings or get_settings()
    logging.basicConfig(level=getattr(logging, cfg.log_level, logging.INFO),
                        format="%(asctime)s %(levelname)s [%(name)s] %(message)s")
    database = db or Database(cfg.database_path)
    limiter = rate_limiter or TokenBucketRateLimiter()
    templates = build_templates()
    scenarios = build_scenarios()
    if cfg.ip_hash_salt == DEFAULT_SALT:
        log.warning("IP_HASH_SALT is the public default; set a random value in production.")

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        yield
        if db is None:
            database.close()

    app = FastAPI(
        title="EuroInvoice Shield API",
        description="XXE-safe deterministic validator for EN 16931 UBL/CII, XRechnung, ZUGFeRD, Factur-X, KSeF FA(2), Facturae and Veri*factu.",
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
    app.add_middleware(BodySizeLimitMiddleware, max_bytes=MAX_REQUEST_BODY_BYTES)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cfg.cors_origins,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["Content-Type", "Accept"],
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

    def enforce_rate_limit(request: Request, bucket: str, rpm: int) -> None:
        allowed, retry_after = limiter.check(bucket, client_ip(request, cfg), rpm)
        if not allowed:
            raise HTTPException(429, "Rate limit exceeded. Please retry shortly.", headers={"Retry-After": str(retry_after)})

    def page_context(**extra: Any) -> dict[str, Any]:
        return {"base_url": cfg.public_base_url, "rule_count": len(RULES), **extra}

    def render_home(request: Request, *, active: str = "xrechnung-valid", xml_value: str = "",
                    user_result: dict[str, Any] | None = None, user_status: int = 200,
                    lead_state: str | None = None, status_code: int = 200) -> HTMLResponse:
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
            "database": "ok" if database.ping() else "error",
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
                form = await request.form(max_files=1, max_fields=10)
            except Exception:
                return api_error(400, "Malformed form body.")
            upload = form.get("file")
            prof = form.get("profile") or profile
            prof = prof if isinstance(prof, str) else "auto"
            if isinstance(upload, UploadFile):
                content = await upload.read(MAX_XML_BYTES + 1)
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
        status_code, result = validate_document(xml, profile[:32])
        return JSONResponse(result, status_code=status_code, headers={"Cache-Control": "no-store"})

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
        payload = await read_validate_payload(request)
        if isinstance(payload, JSONResponse):
            body = json.loads(payload.body)
            result = rejected_result(DocumentRejected(payload.status_code, "XML-WF-01", body["detail"]))
            return render_home(request, active="user", user_result=result, user_status=payload.status_code)
        xml, profile = payload
        status_code, result = validate_document(xml, profile[:32])
        text = xml.decode("utf-8", "replace") if isinstance(xml, bytes) else xml
        return render_home(request, active="user", xml_value=text[:200_000], user_result=result, user_status=status_code)

    @app.get("/rules", response_class=HTMLResponse)
    async def rules_index(request: Request) -> HTMLResponse:
        return templates.TemplateResponse(
            request=request, name="rules.html",
            context=page_context(grouped=rules_by_cluster(), clusters=CLUSTERS, canonical_url=f"{cfg.public_base_url}/rules"),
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

    @app.get("/favicon.ico", include_in_schema=False)
    async def favicon() -> FileResponse:
        return FileResponse(STATIC_DIR / "favicon.svg", media_type="image/svg+xml")

    @app.get("/robots.txt", response_class=PlainTextResponse, include_in_schema=False)
    async def robots() -> str:
        return f"User-agent: *\nAllow: /\nDisallow: /api/\nDisallow: /validate\n\nSitemap: {cfg.public_base_url}/sitemap.xml\n"

    @app.get("/sitemap.xml", include_in_schema=False)
    async def sitemap() -> Response:
        base = cfg.public_base_url
        urls = [f"{base}/", f"{base}/rules"] + [f"{base}/rules/{r.id}" for r in RULES]
        body = "".join(f"  <url><loc>{xml_escape(u)}</loc></url>\n" for u in urls)
        xml = f'<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n{body}</urlset>\n'
        return Response(xml, media_type="application/xml")

    @app.get("/llms.txt", response_class=PlainTextResponse, include_in_schema=False)
    async def llms() -> str:
        base = cfg.public_base_url
        lines = [
            "# EuroInvoice Shield by VelaGrid",
            "",
            "> XXE-safe, deterministic validator for European B2B e-invoices: EN 16931 UBL 2.1 and CII, "
            "XRechnung 3.0, ZUGFeRD 2.x, Factur-X 1.0, Polish KSeF FA(2), Spanish Facturae and Veri*factu. "
            "Exact Decimal VAT math, IBAN mod-97, BIC, EU VAT ID, NIP mod-11 and NIF/CIF checks.",
            "",
            f"Canonical site: {base}/",
            "",
            "## Pages",
            f"- [Validator]({base}/): paste or upload an e-invoice XML and get a scored report",
            f"- [Rule reference]({base}/rules): every check with its EN 16931 / national source",
            f"- [Sitemap]({base}/sitemap.xml)",
            "",
            "## API",
            f"- [Health]({base}/api/v1/health): status, rule count, supported profiles",
            f"- POST {base}/api/v1/validate: JSON {{\"xml\": \"...\", \"profile\": \"auto\"}}, raw application/xml, or multipart 'file'",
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
