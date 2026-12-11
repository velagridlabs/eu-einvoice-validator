from __future__ import annotations

import hashlib
import re
from pathlib import Path

import pytest

from app.main import MAX_REQUEST_BODY_BYTES, STATIC_DIR, STRICT_CSP
from app.rules import RULES
from app.samples import FACTURX_BROKEN, KSEF_BROKEN, XRECHNUNG_VALID
from tests.test_validator import XXE

# ---------------------------------------------------------------- REST API


def test_health(client):
    r = client.get("/api/v1/health")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok" and body["rule_count"] == len(RULES)
    keys = {p["key"] for p in body["supported_profiles"]}
    assert {"xrechnung", "facturx", "zugferd", "ksef", "facturae", "verifactu", "en16931-ubl", "en16931-cii"} <= keys


def test_validate_json_body(client):
    r = client.post("/api/v1/validate", json={"xml": FACTURX_BROKEN, "profile": "auto"})
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "FAIL" and [e["rule_id"] for e in body["errors"]] == ["BR-CO-15"]
    assert sorted(w["rule_id"] for w in body["warnings"]) == ["FX-BT10-01", "IBAN-MOD97"]
    assert body["official_validation"]["status"] == "failed" and body["verdict_source"].startswith("official XSD + Schematron")
    assert r.headers["cache-control"] == "no-store"


def test_validate_raw_xml_body(client):
    r = client.post("/api/v1/validate", content=XRECHNUNG_VALID.encode(), headers={"Content-Type": "application/xml"})
    assert r.status_code == 200 and r.json()["score"] == 100


def test_validate_raw_xml_with_profile_query(client):
    r = client.post("/api/v1/validate?profile=ksef", content=XRECHNUNG_VALID.encode(), headers={"Content-Type": "text/xml; charset=utf-8"})
    assert any(e["rule_id"] == "PROFILE-01" for e in r.json()["errors"])


def test_validate_multipart_upload(client):
    r = client.post("/api/v1/validate", files={"file": ("ksef.xml", KSEF_BROKEN.encode(), "application/xml")}, data={"profile": "auto"})
    assert r.status_code == 200
    assert sorted(e["rule_id"] for e in r.json()["errors"]) == ["KSEF-NIP-01", "KSEF-SUM-01"]


def test_validate_xxe_via_api_is_400_not_500(client):
    r = client.post("/api/v1/validate", content=XXE.encode(), headers={"Content-Type": "application/xml"})
    assert r.status_code == 400 and r.json()["errors"][0]["rule_id"] == "XML-SEC-01"


def test_validate_malformed_via_api_is_422(client):
    r = client.post("/api/v1/validate", json={"xml": "<Invoice><broken></Invoice>"})
    assert r.status_code == 422 and r.json()["errors"][0]["rule_id"] == "XML-WF-01"


def test_validate_oversized_xml_in_json_is_413(client):
    r = client.post("/api/v1/validate", json={"xml": "<x>" + "a" * 5_300_000 + "</x>"})
    assert r.status_code == 413 and r.json()["errors"][0]["rule_id"] == "XML-SIZE-01"


def test_validate_oversized_body_rejected_by_middleware(client):
    r = client.post("/api/v1/validate", content=b"<x>" + b"a" * (MAX_REQUEST_BODY_BYTES + 10) + b"</x>",
                    headers={"Content-Type": "application/xml"})
    assert r.status_code == 413 and r.json()["errors"][0]["rule_id"] == "XML-SIZE-01"


@pytest.mark.parametrize("kwargs,status", [
    ({"content": b"{not json", "headers": {"Content-Type": "application/json"}}, 400),
    ({"json": {"profile": "auto"}}, 422),
    ({"json": {"xml": ""}}, 422),
    ({"content": b"x", "headers": {"Content-Type": "image/png"}}, 415),
])
def test_validate_bad_requests_are_structured(client, kwargs, status):
    r = client.post("/api/v1/validate", **kwargs)
    assert r.status_code == status
    assert r.json()["status"] == "FAIL" and r.json()["detail"]


def test_validate_rate_limited(make_client):
    c = make_client(rate_limit_validate_rpm=2)
    codes = [c.post("/api/v1/validate", json={"xml": "<a/>"}).status_code for _ in range(3)]
    assert codes[-1] == 429


def test_samples_list_and_detail(client):
    r = client.get("/api/v1/samples")
    assert r.status_code == 200
    samples = r.json()["samples"]
    assert [s["id"] for s in samples] == ["xrechnung-valid", "facturx-broken", "ksef-broken"]
    assert all(s["label"] == "SYNTHETIC EXAMPLE" for s in samples)
    d = client.get("/api/v1/samples/ksef-broken").json()
    assert "SYNTHETIC EXAMPLE" in d["xml"] and d["expected_status"] == "FAIL"
    assert client.get("/api/v1/samples/nope").status_code == 404


def test_rules_catalog_api(client):
    body = client.get("/api/v1/rules").json()
    assert body["count"] == len(RULES) == len(body["rules"])
    assert {"id", "title", "severity", "cluster", "scopes", "trigger", "fix", "broken", "fixed", "url"} <= body["rules"][0].keys()
    assert client.get("/api/v1/rules/iban-mod97").json()["id"] == "IBAN-MOD97"
    assert client.get("/api/v1/rules/NOPE-1").status_code == 404


# ---------------------------------------------------------------- leads


def test_lead_capture_persists(client):
    r = client.post("/api/v1/leads", json={"email": "AP@Firma.example", "company": "Firma", "interest": "stripe_bridge", "volume": "1k-10k"})
    assert r.status_code == 201 and r.json()["ok"] is True
    assert client.app.state.db.count_leads() == 1


def test_lead_invalid_email_rejected(client):
    r = client.post("/api/v1/leads", json={"email": "not-an-email"})
    assert r.status_code == 422 and r.json()["ok"] is False
    r = client.post("/api/v1/leads", json={"email": "a@b.eu", "interest": "crypto"})
    assert r.status_code == 422
    assert client.app.state.db.count_leads() == 0


def test_lead_honeypot_silently_dropped(client):
    r = client.post("/api/v1/leads", json={"email": "bot@spam.example", "website": "http://spam"})
    assert r.status_code == 201
    assert client.app.state.db.count_leads() == 0


def test_lead_form_post_redirects(client):
    r = client.post("/api/v1/leads", data={"email": "ops@shop.example", "interest": "woocommerce_bridge", "volume": "lt100"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/?lead=ok#pro"
    assert client.app.state.db.count_leads() == 1


def test_lead_rate_limit(make_client):
    c = make_client(rate_limit_leads_rpm=2)
    codes = [c.post("/api/v1/leads", json={"email": f"u{i}@x.example"}).status_code for i in range(3)]
    assert codes == [201, 201, 429]


# ---------------------------------------------------------------- HTML, CSP, caching

INLINE_SCRIPT_RE = re.compile(r"<script(?![^>]*\bsrc=)[^>]*>", re.I)
INLINE_STYLE_ATTR_RE = re.compile(r"\sstyle\s*=", re.I)
STYLE_TAG_RE = re.compile(r"<style\b", re.I)
EXTERNAL_RE = re.compile(r"""(?:src|href)=["']https?://""", re.I)


@pytest.mark.parametrize("path", ["/", "/?sample=ksef-broken", "/rules", "/rules/BR-CO-15", "/rules/KSEF-NIP-01", "/does-not-exist"])
def test_pages_have_strict_csp_and_no_inline_code(client, path):
    r = client.get(path)
    assert r.status_code in (200, 404)
    assert r.headers["content-security-policy"] == STRICT_CSP
    assert "default-src 'self'" in STRICT_CSP and "unsafe-inline" not in STRICT_CSP
    html = r.text
    assert not INLINE_SCRIPT_RE.search(html)
    assert not INLINE_STYLE_ATTR_RE.search(html)
    assert not STYLE_TAG_RE.search(html)
    assert not EXTERNAL_RE.search(html.replace('href="https://einvoice.test', ""))


def test_security_headers(client):
    h = client.get("/").headers
    assert h["x-content-type-options"] == "nosniff"
    assert h["x-frame-options"] == "DENY"
    assert h["referrer-policy"] == "strict-origin-when-cross-origin"


def test_static_assets_use_sha256_cache_busting(client):
    html = client.get("/").text
    for name in ("styles.css", "app.js", "favicon.svg"):
        digest = hashlib.sha256((STATIC_DIR / name).read_bytes()).hexdigest()[:10]
        assert f"/static/{name}?v={digest}" in html
    r = client.get(f"/static/styles.css?v={hashlib.sha256((STATIC_DIR / 'styles.css').read_bytes()).hexdigest()[:10]}")
    assert r.status_code == 200 and r.headers["cache-control"] == "public, max-age=31536000, immutable"
    assert client.get("/static/styles.css").headers["cache-control"] == "public, max-age=300"


def test_fonts_self_hosted_with_licenses(client):
    css = (STATIC_DIR / "styles.css").read_text()
    fonts = re.findall(r'url\("fonts/([^"]+)"\)', css)
    assert len(fonts) >= 9
    for f in fonts:
        assert (STATIC_DIR / "fonts" / f).is_file()
    assert (STATIC_DIR / "fonts" / "LICENSE-IBM-Plex-OFL.txt").is_file()
    assert (STATIC_DIR / "fonts" / "LICENSE-Plus-Jakarta-Sans-OFL.txt").is_file()
    assert "googleapis" not in css and "@import" not in css
    r = client.get("/static/fonts/ibm-plex-sans-latin-400-normal.woff2")
    assert r.status_code == 200 and "immutable" in r.headers["cache-control"]


def test_home_ssr_sandbox_and_copy_budget(client):
    html = client.get("/").text
    assert "Validate EU" in html and "SYNTHETIC EXAMPLE" in html
    assert "XRechnung · Pass" in html and "Factur-X · 1 Error" in html and "KSeF · NIP Fail" in html
    assert 'stroke-dashoffset="0.0"' in html  # SSR gauge state for the PASS scenario
    h1 = re.search(r"<h1>(.*?)</h1>", html, re.S).group(1)
    words = re.sub(r"<[^>]+>", " ", h1).split()
    assert 4 <= len(words) <= 8
    lede = re.search(r'<p class="lede">(.*?)</p>', html, re.S).group(1)
    assert len(lede.split()) <= 14
    assert "▶ Run Live" in html and "Live JSON" in html and "<details" in html


def test_home_sample_query_prefills_textarea(client):
    html = client.get("/?sample=facturx-broken").text
    assert "FA-2026-0137" in html
    assert re.search(r'id="sb-facturx-broken" role="tabpanel" aria-labelledby="tab-facturx-broken"\s*>', html)


def test_form_post_renders_result_server_side(client):
    r = client.post("/validate", data={"xml": KSEF_BROKEN, "profile": "auto"})
    assert r.status_code == 200
    assert "KSEF-NIP-01" in r.text and "Your file" in r.text


def test_every_rule_page_renders(client):
    for rule in RULES:
        r = client.get(f"/rules/{rule.id}")
        assert r.status_code == 200, rule.id
        assert rule.id in r.text and "Broken" in r.text and "Fixed" in r.text and 'href="/#validator"' in r.text
        assert f'<link rel="canonical" href="https://einvoice.test/rules/{rule.id}">' in r.text


def test_rule_page_lowercase_redirect_and_404(client):
    r = client.get("/rules/br-co-15", follow_redirects=False)
    assert r.status_code == 301 and r.headers["location"] == "/rules/BR-CO-15"
    r = client.get("/rules/NOT-A-RULE")
    assert r.status_code == 404 and "text/html" in r.headers["content-type"]


def test_rules_index_lists_everything(client):
    html = client.get("/rules").text
    for rule in RULES:
        assert f'href="/rules/{rule.id}"' in html


def test_robots_sitemap_llms(client):
    robots = client.get("/robots.txt")
    assert robots.status_code == 200 and "Sitemap: https://einvoice.test/sitemap.xml" in robots.text
    sitemap = client.get("/sitemap.xml")
    # "/" + "/rules" + every rule, plus "/mandates" and the four country hubs (T-014), plus the webhook docs (T-029).
    assert sitemap.status_code == 200 and sitemap.text.count("<url>") == len(RULES) + 2 + 5 + 1
    llms = client.get("/llms.txt")
    assert llms.status_code == 200 and "/api/v1/validate" in llms.text and "BR-CO-15" in llms.text


def test_api_404_is_json(client):
    r = client.get("/api/v1/unknown")
    assert r.status_code == 404 and r.json()["status"] == "FAIL"


def test_gitignore_excludes_runtime_data():
    gitignore = (Path(__file__).resolve().parent.parent / ".gitignore").read_text()
    assert ".venv" in gitignore and "data/" in gitignore


# --------------------------------------------------------------------------- production domain & deployment


PROD = "https://einvoice.velagridlabs.com"


def test_default_public_base_url_is_production(monkeypatch):
    from app.config import Settings

    monkeypatch.delenv("PUBLIC_BASE_URL", raising=False)
    assert Settings.from_env().public_base_url == PROD
    monkeypatch.setenv("PUBLIC_BASE_URL", PROD + "/")
    assert Settings.from_env().public_base_url == PROD


def test_production_urls_in_seo_surfaces(make_client):
    c = make_client(public_base_url=PROD)
    home = c.get("/").text
    assert f'<link rel="canonical" href="{PROD}/">' in home
    assert f'<meta property="og:url" content="{PROD}/">' in home
    assert f"{PROD}/api/v1/validate" in home
    assert f"Sitemap: {PROD}/sitemap.xml" in c.get("/robots.txt").text
    sitemap = c.get("/sitemap.xml").text
    assert f"<loc>{PROD}/</loc>" in sitemap and f"<loc>{PROD}/rules/BR-CO-15</loc>" in sitemap
    llms = c.get("/llms.txt").text
    assert f"Canonical site: {PROD}/" in llms and f"({PROD}/rules/BR-CO-15)" in llms
    for body in (home, sitemap, llms):
        assert "deckme" not in body and "example.com" not in body and "localhost" not in body


def test_healthz_liveness(client):
    r = client.get("/healthz")
    assert r.status_code == 200 and r.text == "ok\n" and r.headers["cache-control"] == "no-store"
    assert client.head("/healthz").status_code == 200


def test_cors_allows_only_configured_origin(make_client):
    c = make_client(public_base_url=PROD)
    ok = c.options("/api/v1/validate", headers={"Origin": PROD, "Access-Control-Request-Method": "POST",
                                                "Access-Control-Request-Headers": "content-type"})
    assert ok.status_code == 200 and ok.headers["access-control-allow-origin"] == PROD
    assert "access-control-allow-credentials" not in ok.headers
    bad = c.get("/api/v1/health", headers={"Origin": "https://evil.example"})
    assert "access-control-allow-origin" not in bad.headers


def test_trusted_hosts_enforced_when_configured(make_client):
    c = make_client(allowed_hosts=("einvoice.velagridlabs.com", "localhost", "127.0.0.1"))
    assert c.get("/healthz", headers={"Host": "einvoice.velagridlabs.com"}).status_code == 200
    assert c.get("/healthz", headers={"Host": "127.0.0.1:8000"}).status_code == 200
    assert c.get("/healthz", headers={"Host": "attacker.example"}).status_code == 400


def test_repo_has_no_stale_domains():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    files = [p for p in root.rglob("*") if p.is_file() and p.suffix in {".py", ".html", ".md", ".yml", ".txt", ".example", ".js", ""}
             and not any(part in {".git", ".venv", "data", "__pycache__", ".pytest_cache"} for part in p.parts)
             and p.name != "test_api_web.py"]
    for p in files:
        text = p.read_text("utf-8", errors="ignore")
        assert "deckme.io" not in text and "einvoice.example.com" not in text, p


@pytest.mark.parametrize("path", ["/", "/rules"])
def test_public_beta_banner_renders(client, path):
    html = client.get(path).text
    banner = re.search(r'<aside class="beta-banner" role="status" aria-label="Public Beta notice">(.*?)</aside>', html, re.S)
    assert banner, "Public Beta banner missing"
    text = " ".join(re.sub(r"<[^>]+>", " ", banner.group(1)).split())
    assert text.startswith("Public Beta")
    # T-029: banner stays (Public Beta until field re-benchmark passes); its first sentence now matches the shipped engine.
    assert "Official XSD &amp; Schematron engine in field QA." in text
    assert "Verify e-invoices independently before regulatory submission." in text
    assert "beta-tag" in banner.group(1)
