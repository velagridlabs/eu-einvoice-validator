# EuroInvoice Shield by VelaGrid — EU e-Invoice Pre-check (Public Beta)

> **Public Beta:** Verify critical outputs independently while active hardening is underway.
> EuroInvoice Shield is a fast structural and business-rule **pre-check**. It does not yet execute the official
> XSD and Schematron artefacts (KoSIT / CEN / national schemas), so a `PASS` is not an official compliance verdict:
> confirm with the official validators before regulatory submission.

**Production:** <https://einvoice.velagridlabs.com> · API docs: <https://einvoice.velagridlabs.com/docs> ·
[`llms.txt`](https://einvoice.velagridlabs.com/llms.txt)

Hosted, XXE-safe, deterministic pre-check for European B2B e-invoices (XML or Factur-X / ZUGFeRD PDF) with a live
landing page, REST API, batch API and a pSEO rule reference. Design spec: [`DESIGN.md`](DESIGN.md).

| Syntax / profile | Detection | National checks |
|---|---|---|
| EN 16931 UBL 2.1 (`Invoice-2`, `CreditNote-2`) | root namespace | — |
| EN 16931 UN/CEFACT CII (`CrossIndustryInvoice:100`) | root namespace | — |
| XRechnung 3.0 (UBL or CII) | `CustomizationID` URN | `BR-DE-15` BT-10, Leitweg-ID MOD 97-10, BT-34 / BT-49 |
| ZUGFeRD 2.x / Factur-X 1.0 | guideline URN + seller country | profile URN, SIREN/SIRET Luhn, BT-10 routing |
| Polish KSeF FA(2) / FA(3) (`crd.gov.pl/wzor/2023/06/29/12648/`, `…/2025/06/25/13775/`) | root namespace | header, NIP mod-11, `P_13_x`/`P_14_x`/`P_15`, line math incl. `P_10`; `KOR`/`ZAL`/`KOR_ZAL` without lines, `UPR` without buyer name |
| Spanish Facturae 3.2.x | root `Facturae` | NIF/CIF/NIE (Spanish residents only), tax & totals incl. recargo de equivalencia |
| Spanish Veri*factu `RegistroFacturacionAlta` | root / `RegistroAlta` | NIF, DD-MM-YYYY, cuota & totals, Huella format + AEAT SHA-256 chain-hash recomputation |

Core rules: mandatory BTs (BT-1/2/3/5/24/27/44, BR-CO-26), `BR-49` only when a payment instruction (BG-16) is present,
exact `Decimal` math with ROUND_HALF_UP: document totals `BR-CO-10/13/14/15/16` must match exactly (as in the CEN
Schematron), `BR-S-09` uses the official "under 1.00" rounding tolerance, line and national arithmetic keep ±0.01.
A SEPA credit transfer (code 58) whose account is not an IBAN is an error (`IBAN-FMT-01`).

Advisory **warnings** (never reject an invoice on their own, because official validators do not run them and official
test suites use placeholder IDs): EU VAT ID check digits (`VAT-FMT-01`), IBAN mod-97 (`IBAN-MOD97`), BIC (`BIC-FMT-01`),
Spanish NIF (`ES-NIF-01/02`), SIREN/SIRET Luhn (`FX-SIRET-01`) and line `qty × price` (`CALC-LINE-01`).
The full catalog is at `GET /api/v1/rules` and `/rules`.

Accuracy on the 608-file 2026-12-09 field-benchmark corpus (local re-score, T-039): officially valid XML accepted
260/268 (was 47/268); the remaining 8 are deliberate (placeholder account numbers under SEPA code 58, Facturae /
Veri*factu sample files whose totals do not add up). Schema, code-list and Schematron-only defects still need the
official artefacts (T-029).

## Security model
- All XML is parsed with `defusedxml` (`forbid_dtd=True, forbid_entities=True, forbid_external=True`).
- XML > 5 MiB or > 300,000 markup tags (parse-memory guard) → `413`, DOCTYPE/ENTITY/external refs → `400` (`XML-SEC-01`), malformed → `422` (`XML-WF-01`),
  unknown root → `422` (`XML-FMT-01`). Always structured JSON, never `500`. Request bodies are capped by an ASGI middleware before parsing.
- Strict CSP (`default-src 'self'`, no inline script/style, no CDNs), self-hosted OFL fonts, SHA-256
  `?v=` cache-busting with `immutable` caching, `nosniff`, `X-Frame-Options: DENY`, strict referrer policy.
- Leads: pydantic validation, honeypot field, per-IP token-bucket rate limit, salted IP hashes only.

## Factur-X / ZUGFeRD PDF/A-3 (`POST /api/v1/validate-pdf`)
Upload a hybrid PDF as multipart `file` (optional `profile`, default `auto`) or as a raw `application/pdf` body.
`POST /api/v1/validate` also accepts the PDF (it sniffs `%PDF-` and routes it here). All 50 ZUGFeRD / Factur-X PDFs of the
field-benchmark corpus extract; packaging defects (non-standard attachment name, two invoice XMLs, UBL instead of CII)
are reported as `PDF-XML-02`.
[`app/pdf_extract.py`](app/pdf_extract.py) finds the embedded invoice (`factur-x.xml`, `zugferd-invoice.xml` /
`ZUGFeRD-invoice.xml`, `xrechnung.xml`, `order-x.xml`, then any `.xml` / `text/xml` attachment in
`/Names/EmbeddedFiles` or the catalog `/AF`) and hands the bytes to the same defusedxml engine, so an XXE hidden in
a PDF attachment is still a `400 XML-SEC-01`. The response is the normal report plus
`pdf_extraction: { pdf_bytes, embedded_xml_filename, embedded_xml_bytes, attachments_inspected, af_relationship, source, standard_filename, invoice_attachments }`.

| Guard | Limit | Result |
|---|---|---|
| PDF size | 5 MB (checked by the body middleware and the extractor) | `413 PDF-SIZE-01` |
| Magic header | `%PDF-` in the first 1 KiB | `422 PDF-FMT-01` |
| Encrypted / corrupt / unsupported filter | — | `422 PDF-FMT-01` |
| No XML attachment | ≤ 20 file specs inspected | `422 PDF-XML-01` |
| Decompression | XML ≤ 5 MB hard cap and ≤ max(256 KB, 25 × PDF size); own bounded inflater, `/Params /Size` pre-check, pypdf limits tightened | `413 PDF-BOMB-01` |
| Parse time | 5 s wall clock (`PDF_EXTRACT_TIMEOUT_S`) in a killable forkserver child with an address-space rlimit, max 4 concurrent | `422 PDF-TIME-01` |

The landing-page sandbox accepts `.xml` **or** `.pdf` (drop or pick); PDFs go to `/api/v1/validate-pdf`. Without JS the
form posts the file to `/validate`, which detects the PDF and renders the report server-side.

## Batch API & Pro keys (`POST /api/v1/validate/batch`)
```bash
curl -s -X POST https://einvoice.velagridlabs.com/api/v1/validate/batch -H 'Content-Type: application/json' \
     -H 'X-API-Key: eis_…' -d '{"invoices": [{"id": "inv-1", "xml": "<Invoice …/>", "profile": "auto"}]}'
```
- Body ≤ 5 MB (`413`). Free (no key): ≤ 3 invoices, `RATE_LIMIT_BATCH_FREE_RPM` per IP; 4–25 → `403` with
  `upgrade_url` `https://einvoice.velagridlabs.com/#pricing`. Pro (valid `X-API-Key`): ≤ 25,
  `RATE_LIMIT_BATCH_PRO_RPM` per key. More than 25 → `422`. Unknown or revoked key → `401`.
- Response: `{ tier, total, valid_count, invalid_count, max_invoices, results: [{ id, http_status, …report }] }`.
  Malformed/XXE items are reported per item; the batch never fails as a whole.
- Keys (`eis_` + 256 random bits) are stored as SHA-256 hex with a 12-char display prefix in the `api_keys` table
  and verified with `hmac.compare_digest`; raw keys are printed once and never stored or logged.

```bash
python -m app.api_keys create --label "ACME ERP"     # prints the key once
python -m app.api_keys list                          # prefixes, state, last use
python -m app.api_keys revoke --prefix eis_AbCdEfGh
docker compose exec einvoice python -m app.api_keys list   # inside the container
```
`BOOTSTRAP_PRO_API_KEY` optionally registers one key's hash at startup (staging/testing).

## Country mandate hubs
`/mandates` plus `/mandates/germany-xrechnung`, `/mandates/france-factur-x`, `/mandates/poland-ksef` and
`/mandates/spain-verifactu` (content in [`app/mandates.py`](app/mandates.py), reviewed December 2026): milestone
timeline with server-computed state, required formats, rule links into `/rules/{id}`, a cURL snippet and a CTA
back to the validator. All are in `sitemap.xml` and `llms.txt`.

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

Other routes: `POST /api/v1/validate-pdf`, `POST /api/v1/validate/batch`, `GET /api/v1/rules[/{id}]`,
`GET /api/v1/samples[/{id}]`, `POST /api/v1/leads`, `GET /rules`, `GET /rules/{rule_id}`, `GET /mandates[/{slug}]`, `GET /robots.txt`, `/sitemap.xml`, `/llms.txt`, `/docs`,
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
| `RATE_LIMIT_VALIDATE_RPM` / `RATE_LIMIT_LEADS_RPM` | `120` / `5` | per-IP token buckets (validate-pdf shares the validate rate) |
| `RATE_LIMIT_BATCH_FREE_RPM` / `RATE_LIMIT_BATCH_PRO_RPM` | `10` / `120` | batch: per IP (free) / per API key (Pro) |
| `BOOTSTRAP_PRO_API_KEY` | empty | optional raw `eis_…` key whose hash is registered at startup |
| `PDF_EXTRACT_TIMEOUT_S` / `PDF_EXTRACT_ISOLATION` | `5` / `process` | PDF parse budget; `thread` only for runtimes without multiprocessing |
| `DATABASE_PATH` | `./data/einvoice.sqlite` (`/app/data/…` in Docker) | SQLite leads + hashed API keys |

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
  Since T-014 the block allows 6 MB (6,000,000-byte) request bodies; the app caps XML/PDF uploads at 5,900,000 bytes
  (5 MiB XML or PDF + framing) so its structured 413 always wins. `deploy-hel1.sh` only inserts the block when it is
  missing, so an existing live block must be updated to `max_size 6MB` by hand before uploads > 2 MB work.
- One-shot deploy: [`deploy/deploy-hel1.sh`](deploy/deploy-hel1.sh) (rsync → `.env` with a generated salt on
  first run → `compose up -d --build` → wait healthy → add Caddy block if missing → `caddy validate` + `reload` → public smoke).

Not legal or tax advice. Passing these checks does not replace the official KoSIT / Schematron validators.
