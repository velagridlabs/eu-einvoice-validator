# EuroInvoice Shield by VelaGrid — EU e-Invoice Validator & Bridge (MVP)

**Production:** <https://einvoice.velagridlabs.com> · API docs: <https://einvoice.velagridlabs.com/docs> ·
[`llms.txt`](https://einvoice.velagridlabs.com/llms.txt)

XXE-safe, deterministic validator for European B2B e-invoices with a live landing page, REST API and
a pSEO rule reference. Design spec: [`DESIGN.md`](DESIGN.md).

| Syntax / profile | Detection | National checks |
|---|---|---|
| EN 16931 UBL 2.1 (`Invoice-2`, `CreditNote-2`) | root namespace | — |
| EN 16931 UN/CEFACT CII (`CrossIndustryInvoice:100`) | root namespace | — |
| XRechnung 3.0 (UBL or CII) | `CustomizationID` URN | `BR-DE-15` BT-10, Leitweg-ID MOD 97-10, BT-34 / BT-49 |
| ZUGFeRD 2.x / Factur-X 1.0 | guideline URN + seller country | profile URN, SIREN/SIRET Luhn, BT-10 routing |
| Polish KSeF FA(2) (`crd.gov.pl/wzor/2023/06/29/12648/`) | root namespace | header, NIP mod-11, `P_13_x`/`P_14_x`/`P_15`, line math |
| Spanish Facturae 3.2.x | root `Facturae` | NIF/CIF/NIE, tax & totals |
| Spanish Veri*factu `RegistroFacturacionAlta` | root / `RegistroAlta` | NIF, DD-MM-YYYY, cuota & totals, Huella |

Core rules: mandatory BTs (BT-1/2/3/5/24/27/44/81, BR-CO-26), exact `Decimal` math with ±0.01 tolerance and
ROUND_HALF_UP (`CALC-LINE-01`, `BR-CO-10/13/14/15/16`, `BR-S-09`), EU VAT ID format + check digits
(DE, FR, PL, IT, ES), IBAN mod-97, BIC ISO 9362. The full catalog (50 rules) is at `GET /api/v1/rules` and `/rules`.

## Security model
- All XML is parsed with `defusedxml` (`forbid_dtd=True, forbid_entities=True, forbid_external=True`).
- XML > 1 MiB → `413`, DOCTYPE/ENTITY/external refs → `400` (`XML-SEC-01`), malformed → `422` (`XML-WF-01`),
  unknown root → `422` (`XML-FMT-01`). Always structured JSON, never `500`. Request bodies are capped by an ASGI middleware before parsing.
- Strict CSP (`default-src 'self'`, no inline script/style, no CDNs), self-hosted OFL fonts, SHA-256
  `?v=` cache-busting with `immutable` caching, `nosniff`, `X-Frame-Options: DENY`, strict referrer policy.
- Leads: pydantic validation, honeypot field, per-IP token-bucket rate limit, salted IP hashes only.

## API
```bash
curl -s https://einvoice.velagridlabs.com/api/v1/health
curl -s -X POST https://einvoice.velagridlabs.com/api/v1/validate -H 'Content-Type: application/json' \
     -d '{"xml": "<Invoice …/>", "profile": "auto"}'
curl -s -X POST 'https://einvoice.velagridlabs.com/api/v1/validate?profile=xrechnung' -H 'Content-Type: application/xml' --data-binary @invoice.xml
curl -s -X POST https://einvoice.velagridlabs.com/api/v1/validate -F file=@invoice.xml
curl -s https://einvoice.velagridlabs.com/api/v1/samples/facturx-broken
```
Response: `{ valid, score, status, detected_profile, profile_key, format_family, summary, checks_passed,
passed_rules[], errors[], warnings[], info[], document, elapsed_ms }`. Profiles: `auto`, `en16931-ubl`,
`en16931-cii`, `xrechnung`, `zugferd`, `facturx`, `ksef`, `facturae`, `verifactu`.

Other routes: `GET /api/v1/rules[/{id}]`, `GET /api/v1/samples[/{id}]`, `POST /api/v1/leads`,
`GET /rules`, `GET /rules/{rule_id}`, `GET /robots.txt`, `/sitemap.xml`, `/llms.txt`, `/docs`,
`GET|HEAD /healthz` (cheap liveness probe: no DB, used by the Docker healthcheck).

The three samples (`xrechnung-valid`, `facturx-broken`, `ksef-broken`) are **SYNTHETIC EXAMPLE** data.

## Development
```bash
python3.14 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/pytest -v
.venv/bin/uvicorn app.main:app --reload
```

For a local run (`uvicorn app.main:app`) replace the origin with `http://localhost:8000`.

## Configuration
| Variable | Default | Purpose |
|---|---|---|
| `PUBLIC_BASE_URL` | `https://einvoice.velagridlabs.com` | canonical/OG URLs, `sitemap.xml`, `robots.txt`, `llms.txt`, code samples |
| `IP_HASH_SALT` | public placeholder (warns) | **required** in production |
| `TRUST_PROXY_HEADERS` | `false` | `true` behind Caddy on hel1 (XFF trusted from private peers only) |
| `ALLOWED_HOSTS` | empty (off) | Host allow-list, e.g. `einvoice.velagridlabs.com,localhost,127.0.0.1` |
| `CORS_ALLOWED_ORIGINS` | `PUBLIC_BASE_URL` | browser origins allowed to call `/api/*` cross-origin (no credentials) |
| `RATE_LIMIT_VALIDATE_RPM` / `RATE_LIMIT_LEADS_RPM` | `120` / `5` | per-IP token buckets |
| `DATABASE_PATH` | `./data/einvoice.sqlite` (`/app/data/…` in Docker) | SQLite leads store |

## Docker
```bash
cp .env.example .env   # set IP_HASH_SALT
docker compose up -d --build   # 127.0.0.1:3310 → 8000, non-root uid 10001, read-only rootfs, /healthz healthcheck
```

## Production (hel1 → https://einvoice.velagridlabs.com)
- DNS: Cloudflare `A einvoice.velagridlabs.com → 2.29.4.93`, proxied; zone SSL mode Full (strict).
- Runtime: `/opt/eu-einvoice-validator`, container `eu-einvoice-validator` (port pinned: `127.0.0.1:3310 → 8000`),
  `restart: unless-stopped` (Docker restart policy, same as the other hel1 apps; no systemd unit).
  `docker-compose.prod.yml` attaches it to the external `deploy_default` network shared with Caddy.
- Reverse proxy: the shared Caddy (`deploy-caddy-1`, `/opt/deckme/deploy/Caddyfile`) gets the managed
  block in [`deploy/Caddyfile.einvoice`](deploy/Caddyfile.einvoice); Let's Encrypt over HTTP-01 through Cloudflare.
- One-shot deploy: [`deploy/deploy-hel1.sh`](deploy/deploy-hel1.sh) (rsync → `.env` with a generated salt on
  first run → `compose up -d --build` → wait healthy → add Caddy block if missing → `caddy validate` + `reload` → public smoke).

Not legal or tax advice. Passing these checks does not replace the official KoSIT / Schematron validators.
