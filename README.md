# EuroInvoice Shield by VelaGrid — EU e-Invoice Validator (Public Beta)

> **Public Beta:** the official XSD + Schematron engine (T-029) is in field QA. What runs offline from the pinned
> bundle today:
> * **EN 16931 UBL / CII and XRechnung 3.0:** official CEN EN 16931 1.3.16 and KoSIT XRechnung 3.0.2 XSD + Schematron.
> * **KSeF FA(2) / FA(3), Facturae 3.2.x, AEAT Veri*factu:** official XSD plus VelaGrid rule checks (sums, NIP / NIF,
>   Veri*factu Huella).
> * **Factur-X / ZUGFeRD:** the FeRD / FNFE-MPE Factur-X 1.10.0 XSD + Schematron of the document's profile (MINIMUM,
>   BASIC WL, BASIC, EXTENDED); the EN 16931 profile gets the CEN rules. Not run: the extra EXTENDED-CTC-FR rules
>   (XP Z12-012) and the Peppol BIS Schematron.
>
> A `PASS` is not a certified compliance verdict: verify independently before regulatory submission.

**Production:** <https://einvoice.velagridlabs.com> · API docs: <https://einvoice.velagridlabs.com/docs> ·
[`llms.txt`](https://einvoice.velagridlabs.com/llms.txt)

Hosted, XXE-safe, deterministic validation for European B2B e-invoices (XML or Factur-X / ZUGFeRD PDF) with a live
landing page, REST API, batch API, a self-hosted Stripe / WooCommerce webhook bridge (not enabled on the hosted
service yet: waitlist) and a pSEO rule reference.
Design spec: [`DESIGN.md`](DESIGN.md).

## Official XSD + Schematron engine ([`app/official.py`](app/official.py))
Layered verdict for every XML (and the XML extracted from a PDF):

1. **Official layer**, from the pinned bundle in [`app/schemas/`](app/schemas) (manifest with SHA-256, versions and
   licenses: [`SCHEMA_MANIFEST.json`](app/schemas/SCHEMA_MANIFEST.json), [`LICENSES.md`](app/schemas/LICENSES.md)):
   * Scenario selection exactly as the KoSIT validator configuration (`scenarios.xml`, XRechnung 3.0.2 config
     2026-08-31): XRechnung UBL/CII and Peppol/EN 16931 documents get the UBL 2.1 / CII D16B XSD, the CEN EN 16931
     Schematron 1.3.16 and, for XRechnung, the KoSIT XRechnung Schematron 2.6.0, with the configuration's
     `customLevel` overrides (e.g. `BR-CL-23` is a warning in XRechnung). Other EN 16931 UBL/CII documents use the CEN
     core scenario.
   * National schemas (XSD only; the arithmetic and identifier rules are VelaGrid checks): KSeF FA(2) 1-0E /
     FA(3) 1-0E, Facturae 3.2 / 3.2.1 / 3.2.2, AEAT Veri*factu (`SuministroInformacion` / `SuministroLR`, SOAP
     envelopes unwrapped).
   * Factur-X / ZUGFeRD MINIMUM, BASIC WL, BASIC and EXTENDED files (picked by their guideline URN, BT-24, including
     the ZUGFeRD 2.0 spellings) get the official Factur-X 1.10.0 XSD + Schematron of their profile
     ([`app/schemas/factur-x/`](app/schemas/factur-x)). The profile stylesheets compile on first use and share the
     160 MiB worker heap: EXTENDED is never kept beside the UBL stylesheets, and a large Factur-X document runs with
     its profile alone. The EN 16931 profile uses the plain EN 16931 URN, so the KoSIT EN 16931 scenario judges it.
   * As in KoSIT, Schematron runs only on schema-valid documents. XSD errors are `XSD-01` (structure) / `XSD-02`
     (value or code list); Schematron `fatal`/`error` → error, `warning` → warning.
2. **VelaGrid layer**: exact `Decimal` arithmetic, Veri*factu Huella recomputation, national checks and advisory
   checksums. When the official Schematron ran, a VelaGrid issue whose ID the artefacts evaluated is dropped (the
   official finding wins), and other VelaGrid errors become advisory warnings except hard format errors
   (`FMT-DATE-01`, `FMT-DEC-01`, `PDF-XML-02`, `PROFILE-01`).

Every issue carries `rule_id`, `severity`, `source` (`xsd:<artefact version>` / `schematron:<version>` / VelaGrid),
`xpath` (prefixed, e.g. `/ubl:Invoice/cac:LegalMonetaryTotal[1]`) and `line`. The report adds
`official_validation { status, scenario, scenario_source, artefacts[], xsd_valid, schematron_run, errors, warnings,
engine, bundle_version, elapsed_ms }` and `verdict_source`. Official rule text: `/rules/official/{id}` and
`GET /api/v1/rules/official/{id}` (1,646 bundled rule IDs; `noindex`, not in the sitemap).

Isolation: zero network access (lxml `no_network`, a resolver that only serves bundle files, Saxon fed serialised
bytes with no `xsi:schemaLocation` / XInclude resolution; a live-socket test proves no fetch). Documents are first
screened by `defusedxml` (no DTD / entities / external refs), so all hostile-XML and hostile-in-PDF guarantees are
unchanged. Saxon-HE 13 (`saxonche`) runs compiled SchXslt XSLT 2.0 stylesheets; the engine loads once (~1 s,
warmed in the app lifespan and verified at `docker build`). Server-side validation time depends on size: typically
~10–45 ms for standard small XML invoices (round-2 field benchmark: p50 10.8 ms, p95 42.7 ms); larger
documents take longer, e.g. ~0.8 s at 1 vCPU for a valid 2,500-line invoice (~1.2 MB, the line limit).
`/api/v1/health` reports `validation_engine { status, bundle_version, bundle_intact, profiles, versions, official_rules, isolation }`.

Rebuild the bundle deterministically: `python scripts/vendor_schemas.py <sources_dir>` (see the script docstring for
the pinned upstream archives and their SHA-256). Re-score the field-benchmark corpus:
`python -I scripts/rescore_benchmark.py <repo_root> <corpus_dir> <out.jsonl>`.

## Stripe & WooCommerce webhook bridge ([`app/bridge.py`](app/bridge.py), docs page `/integrations/webhooks`)
**Self-hosted.** Each live endpoint answers `503 not configured` until its secret (`STRIPE_WEBHOOK_SECRET` /
`WOOCOMMERCE_WEBHOOK_SECRET`) is set. The hosted service at einvoice.velagridlabs.com has no secrets configured, so
there the live endpoints are off (hosted bridge: waitlist) and only the dry run works. `/api/v1/health` →
`webhook_bridge` and the `/integrations/webhooks` page show the state of each server.

| Route | Auth | Behaviour |
|---|---|---|
| `POST /api/v1/webhooks/stripe` | `Stripe-Signature` (HMAC-SHA256 of `t.body`, any `v1`, 300 s tolerance) | `invoice.finalized` → XML + receipt; other event types `200 ignored` |
| `POST /api/v1/webhooks/woocommerce` | `X-WC-Webhook-Signature` (base64 HMAC-SHA256 of body) | `order.*` topics with status `processing` / `completed` → XML + receipt; the save-time `webhook_id=` ping is acknowledged |
| `POST /api/v1/webhooks/dry-run?source=stripe\|woocommerce` | none (rate-limited) | map + validate a test payload with a synthetic seller; nothing stored |
| `GET /api/v1/webhooks/receipts/{id}` · `GET /api/v1/webhooks/artifacts/{id}` | Pro `X-API-Key` (optionally one key: `BRIDGE_OWNER_KEY_PREFIX`) | stored receipt JSON / generated XML (`Content-Disposition`, `X-Content-SHA256`) |

The signature is checked over the raw body before parsing; a bad signature is `400` and nothing is stored. Mapping
is deterministic (same payload → byte-identical XML, built with lxml so every value is escaped): lines, shipping and
fees become invoice lines (negative amounts carry the sign on the quantity, BR-27), VAT is grouped by
category/rate from the source's own per-line tax, rates come from the expanded tax rate or are recovered from the
amounts, zero-tax lines map to Stripe's `taxability_reason`, reverse charge for intra-EU buyers with a VAT ID, or
`BRIDGE_ZERO_VAT_CATEGORY`. Output: `xrechnung-ubl` (default), `en16931-ubl` or `facturx-cii` (`?format=`). The
XML is validated with the official engine at once; the receipt (`status` valid / invalid / mapping_failed,
invoice summary, VAT breakdown, source-vs-generated total reconciliation, mapping notes, official scenario, issues,
SHA-256, artifact link) and the XML are stored in SQLite with bounded retention (`BRIDGE_RETENTION_DAYS`,
`BRIDGE_RETENTION_MAX`). One receipt per Stripe invoice / WooCommerce order: retries, replays and later status
updates return the original receipt (`duplicate: true`); a failed attempt is replaced by a corrected delivery.
Webhook bodies are capped at 2 MB.

| Syntax / profile | Detection | National checks |
|---|---|---|
| EN 16931 UBL 2.1 (`Invoice-2`, `CreditNote-2`) | root namespace | — |
| EN 16931 UN/CEFACT CII (`CrossIndustryInvoice:100`) | root namespace | — |
| XRechnung 3.0 (UBL or CII) | `CustomizationID` URN | `BR-DE-15` BT-10, Leitweg-ID MOD 97-10, BT-34 / BT-49 |
| ZUGFeRD 2.x / Factur-X 1.0 | guideline URN + seller country | profile URN, SIREN/SIRET Luhn, BT-10 routing |
| Polish KSeF FA(2) / FA(3) (`crd.gov.pl/wzor/2023/06/29/12648/`, `…/2025/06/25/13775/`) | root namespace | header, NIP mod-11, `P_13_x`/`P_14_x`/`P_15`, line math incl. `P_10`; `KOR`/`ZAL`/`KOR_ZAL` without lines, `UPR` without buyer name |
| Spanish Facturae 3.2.x | root `Facturae` | NIF/CIF/NIE (Spanish residents only), tax & totals incl. recargo de equivalencia |
| Spanish Veri*factu `RegistroAlta` (`SuministroInformacion` / `SuministroLR`, SOAP envelope) | root / `RegistroAlta` | NIF, DD-MM-YYYY, cuota & totals, Huella format + AEAT SHA-256 chain-hash recomputation |

Core rules: mandatory BTs (BT-1/2/3/5/24/27/44, BR-CO-26), `BR-49` only when a payment instruction (BG-16) is present,
exact `Decimal` math with ROUND_HALF_UP: document totals `BR-CO-10/13/14/15/16` must match exactly (as in the CEN
Schematron), `BR-S-09` uses the official "under 1.00" rounding tolerance, line and national arithmetic keep ±0.01.
Advisory **warnings** (never reject an invoice on their own, because official validators do not run them and official
test suites use placeholder IDs): a SEPA credit transfer (code 58) whose account is not an IBAN at all
(`IBAN-FMT-01`, a warning like XRechnung's own `BR-DE-19`), EU VAT ID check digits (`VAT-FMT-01`), IBAN mod-97
(`IBAN-MOD97`), BIC (`BIC-FMT-01`),
Spanish NIF (`ES-NIF-01/02`), SIREN/SIRET Luhn (`FX-SIRET-01`) and line `qty × price` (`CALC-LINE-01`).
The full catalog is at `GET /api/v1/rules` and `/rules`.

Accuracy on the 608-file 2026-12-09 field-benchmark corpus (local re-score, T-029, `scripts/rescore_benchmark.py`):
overall 91 % (T-039: 81 %); schema / code-list defects detected and rejected 44/44 (T-039: 0/44); officially valid
XML accepted 263/268; mutants detected 170/208 (T-039: 126). The remaining valid-file rejects are the VelaGrid sum
checks on Facturae / Veri*factu sample files whose totals do not add up.

Fresh 2026-12-11 holdout (n = 395, seed 20261211, official-validator truth, local re-score with
[`scripts/rescore_holdout.py`](scripts/rescore_holdout.py), T-056): 385/395 correct, false accepts **0/188** (before
T-056: 8), false rejects 10/207 (before: 31). The 10: four KSeF NIP-checksum mutants (`KSEF-NIP-01/02` stay errors,
see the rule pages), three Veri*factu NIF mutants whose `Huella` no longer matches (`VF-HASH-02`, correct), two inputs
over the 4 MiB / 2,500-line limit (`XML-SIZE-01`) and one Facturae sample whose `InvoiceTotal` (2000.00) leaves out
its 420.00 VAT (`ES-SUM-01`). Details: [`reports/tasks/T-056-report.md`](reports/tasks/T-056-report.md).

## Security model
- All XML is parsed with `defusedxml` (`forbid_dtd=True, forbid_entities=True, forbid_external=True`).
- XML > 4 MiB or > 100,000 markup tags → `413 XML-SIZE-01`; more than 2,500 invoice lines → `413 XML-SIZE-02`
  (counted on the raw bytes before any parser runs); official validation over its memory or time budget →
  `413 XML-SIZE-03`; see [Memory & CPU limits](#memory--cpu-limits);
  DOCTYPE/ENTITY/external refs → `400` (`XML-SEC-01`), malformed → `422` (`XML-WF-01`), unknown root → `422`
  (`XML-FMT-01`). Always structured JSON, never `500`. Request bodies are capped by an ASGI middleware before parsing.
- Strict CSP (`default-src 'self'`, no inline script/style, no CDNs), self-hosted OFL fonts, SHA-256
  `?v=` cache-busting with `immutable` caching, `nosniff`, `X-Frame-Options: DENY`, strict referrer policy.
- Leads: pydantic validation, honeypot field, per-IP token-bucket rate limit, salted IP hashes only.

## Memory & CPU limits
The container runs in 512 MiB without swap and one CPU (`mem_limit` in `docker-compose.yml`, `cpus: "1.0"` in
`docker-compose.prod.yml`). Limits and budgets live in [`app/limits.py`](app/limits.py); `/api/v1/health`, the UI hints,
`/llms.txt` and the rule pages read from there.

| Layer | Bound | Over it |
|---|---|---|
| Input size, before parsing | XML ≤ 4 MiB, ≤ 100,000 markup tags, ≤ 2,500 invoice lines; PDF ≤ 5 MiB | `413 XML-SIZE-01` / `XML-SIZE-02` / `PDF-SIZE-01` in milliseconds |
| Budget per document | official engine in its own process ([`app/engine_worker.py`](app/engine_worker.py)): 160 MiB Java heap, 10 s | `413 XML-SIZE-03`; only the worker restarts (~1 s) |
| Admission | 1 document validated at a time, 3 requests in flight, others wait up to 15 s with their body unread | `503 SRV-BUSY-01` + `Retry-After` |

Why a separate process: Saxon is a GraalVM native image. Out of heap it aborts its whole process, and without a cap it
fills 80 % of the container limit before collecting garbage. Input size cannot rule that out: a 1 MB invoice that breaks
many rules on every line needs several times the memory of a valid one. The cap is set by a small C shim
([`app/native/saxon_heap.c`](app/native/saxon_heap.c), compiled in the Docker build, which fails if the cap is not
applied); a local `uvicorn` runs without it. Worker and PDF sandbox raise their own OOM score, so the kernel would never
pick the web process first.

Measured on 2026-12-12 in the production image (`--memory=512m --memory-swap=512m --cpus=1.0`, concurrent clients back to back):

| Load (concurrent clients) | Result | Peak memory (cgroup `memory.peak`) |
|---|---|---|
| Task DoD, 300 s: HH-014 (4.56 MB, 9,594 lines) in a loop beside a valid XRechnung, a Factur-X PDF, a valid 2,500-line invoice and a 4 MiB attachment invoice | 33,768 × `413 XML-SIZE-01` (p50 4 ms) · 787 × `200` · **0 × 5xx** | 426 MiB |
| Saturation, 120 s + bursts: the above plus a 4.7 MB PDF, 2 clients per heavy shape, then 30 near-limit and 20 HH-014 requests at once | `200` / `413`; 10 of the 30-burst `503 SRV-BUSY-01` | 411 MiB |
| Hostile, 240 s: every client sends a worst case (1,700 lines breaking ~12 rules each, VAT rows × lines, 2,490-line CII, errors on every line) | `200` reports, `413 XML-SIZE-03` for budget overruns, `503 SRV-BUSY-01` when full | 441 MiB |
| 30 × in a row the 957 KB invoice that OOM-killed the old image on its third request | 30 × `200` | 390 MiB |
| T-056, 2026-12-15: warm-up on every Factur-X profile, then 2,500-line EXTENDED / BASIC invoices that break rules on every line, a valid 2,500-line EXTENDED, a 2,400-line rule-breaking UBL and a 4 MB attachment invoice, one by one and then 5 at once, twice | all `200` with a full report (EXTENDED 3–5 s alone, up to 18 s queued) | 481 MiB |

Every run: 0 OOM events (`memory.events`), `RestartCount` 0, `OOMKilled` false, health 200 afterwards; the 608-file
field-benchmark corpus re-scores identically to the previous engine. Single requests, warm: small XRechnung p50 5 ms,
Factur-X PDF 100 ms, 4 MiB attachment invoice 250 ms, valid 2,500-line UBL 0.8 s, HH-014 `413` in 3 ms.
Factur-X profile stylesheets compile on first use (2-line invoice, first request: MINIMUM / BASIC WL ~0.1 s, BASIC
0.3 s, EXTENDED 0.7 s).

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
| PDF size | 5 MiB (checked by the body middleware and the extractor) | `413 PDF-SIZE-01` |
| Magic header | `%PDF-` in the first 1 KiB | `422 PDF-FMT-01` |
| Encrypted / corrupt / unsupported filter | — | `422 PDF-FMT-01` |
| No XML attachment | ≤ 20 file specs inspected | `422 PDF-XML-01` |
| Decompression | XML ≤ 4 MiB hard cap and ≤ max(256 KB, 25 × PDF size); own bounded inflater, `/Params /Size` pre-check, pypdf limits tightened | `413 PDF-BOMB-01` |
| Embedded XML size | same tag (100,000) and line (2,500) guards as a raw upload | `413 XML-SIZE-01` / `XML-SIZE-02` |
| Parse time | 5 s wall clock (`PDF_EXTRACT_TIMEOUT_S`) in a killable forkserver child with an address-space rlimit and `oom_score_adj=1000`, max 2 concurrent | `422 PDF-TIME-01` |

The landing-page sandbox accepts `.xml` **or** `.pdf` (drop or pick); PDFs go to `/api/v1/validate-pdf`. Without JS the
form posts the file to `/validate`, which detects the PDF and renders the report server-side.

## Batch API & Pro keys (`POST /api/v1/validate/batch`)
```bash
curl -s -X POST https://einvoice.velagridlabs.com/api/v1/validate/batch -H 'Content-Type: application/json' \
     -H 'X-API-Key: eis_…' -d '{"invoices": [{"id": "inv-1", "xml": "<Invoice …/>", "profile": "auto"}]}'
```
- Body ≤ 5 MiB (`413`); each item gets the XML limits above. Free (no key): ≤ 3 invoices, `RATE_LIMIT_BATCH_FREE_RPM` per IP; 4–25 → `403` with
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
passed_rules[], errors[], warnings[], info[], document, official_validation, verdict_source, elapsed_ms }`. Profiles: `auto`, `en16931-ubl`,
`en16931-cii`, `xrechnung`, `zugferd`, `facturx`, `ksef`, `facturae`, `verifactu`.

Other routes: `POST /api/v1/validate-pdf`, `POST /api/v1/validate/batch`, `GET /api/v1/rules[/{id}]`,
`GET /api/v1/samples[/{id}]`, `GET /api/v1/rules/official/{id}`, `POST /api/v1/leads`, `GET /rules`,
`GET /rules/{rule_id}`, `GET /rules/official/{rule_id}`, `GET /mandates[/{slug}]`, `GET|POST /integrations/webhooks`,
the webhook routes above, `GET /robots.txt`, `/sitemap.xml`, `/llms.txt`, `/docs`,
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
| `OFFICIAL_ENGINE_ISOLATION` | `process` | `thread` runs the engine inside the web process, without memory or time budget: development only |
| `ENGINE_HEAP_MB` / `ENGINE_TIMEOUT_S` | `160` / `10` | engine worker budget per document (maximum Java heap / wall clock); over it → `413 XML-SIZE-03` |
| `VALIDATION_CONCURRENCY` | `1` (1–4) | documents parsed / validated at once |
| `VALIDATION_INFLIGHT_MAX` / `VALIDATION_QUEUE_TIMEOUT_S` | `3` / `15` | validation requests admitted at once (body read, queued or running); the rest wait unread and get `503 SRV-BUSY-01` + `Retry-After` after the timeout |
| `DATABASE_PATH` | `./data/einvoice.sqlite` (`/app/data/…` in Docker) | SQLite leads, hashed API keys, bridge receipts |
| `STRIPE_WEBHOOK_SECRET` / `WOOCOMMERCE_WEBHOOK_SECRET` | empty (endpoint answers `503`) | webhook signing secrets; never commit them |
| `STRIPE_SIGNATURE_TOLERANCE_S` | `300` | max age of a signed Stripe delivery (30–3600) |
| `BRIDGE_SELLER_NAME`, `_COUNTRY`, `_STREET`, `_CITY`, `_POSTCODE`, `_VAT_ID`, `_LEGAL_ID`, `_EMAIL`, `_PHONE`, `_CONTACT`, `_IBAN`, `_BIC` | empty | seller (BG-4) data for generated invoices; XRechnung needs city, postcode, contact, phone and email |
| `BRIDGE_DEFAULT_FORMAT` | `xrechnung-ubl` | or `en16931-ubl`, `facturx-cii` |
| `BRIDGE_ZERO_VAT_CATEGORY` | `E` | VAT category for zero-tax lines without a better signal |
| `BRIDGE_RETENTION_DAYS` / `BRIDGE_RETENTION_MAX` | `30` / `1000` | receipt + XML retention bounds |
| `BRIDGE_OWNER_KEY_PREFIX` | empty (any active Pro key) | restrict receipt / artifact downloads to one key |
| `RATE_LIMIT_WEBHOOK_RPM` | `300` | per-IP bucket for webhook deliveries |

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
  (4 MiB XML or 5 MiB PDF + framing) so its structured 413 always wins. `deploy-hel1.sh` only inserts the block when it is
  missing, so an existing live block must be updated to `max_size 6MB` by hand before uploads > 2 MB work.
- One-shot deploy: [`deploy/deploy-hel1.sh`](deploy/deploy-hel1.sh) (rsync → `.env` with a generated salt on
  first run → `compose up -d --build` → wait healthy → add Caddy block if missing → `caddy validate` + `reload` → public smoke).

Not legal or tax advice. The official artefacts run here exactly as bundled, but during the Public Beta field QA
confirm results with the official validators (e.g. the KoSIT validator) before regulatory submission.
