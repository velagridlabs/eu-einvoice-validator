# EuroInvoice Shield by VelaGrid — Design Specification v1.0 («Living Product Craft»)

> Follows `/home/user/orca/projects/niche-catalogs/docs/DESIGN_METHODOLOGY.md` (v2.0).
> **Mission:** a European compliance *instrument*, not a brochure. The landing page is a live slice of
> the validator itself: paste XML, watch the gauge move, call the same engine from the dark API scene.

---

## 1. Identity

| Token | Value | Use |
|---|---|---|
| Canvas | `#FFFFFF` / `#F7F8FA` | Light scenes, cards, inputs |
| Ink | `#0F172A` (primary), `#475569` (secondary, 7.6:1 on white) | All text |
| **EU Cobalt** (single accent) | `#2563EB`, hover `#1D4ED8`, soft `#EFF4FF` | CTAs, active tabs, gauge arc on PASS-track, links |
| Dark scene | `#0B1117`, surface `#111923`, hairline `rgba(255,255,255,.09)` | API Playground only |
| Status PASS | `#059669` / bg `#ECFDF5` | Gauge + pill |
| Status WARN | `#D97706` / bg `#FFFBEB` (ink `#B45309`) | Gauge + pill |
| Status FAIL | `#DC2626` / bg `#FEF2F2` (ink `#B91C1C`) | Gauge + pill + error rows |

- **Name & mark:** "EuroInvoice Shield" + small "by VelaGrid". Mark = a cobalt shield outline enclosing a
  4×3 grid (an invoice ledger) with one checked cell — geometric, `stroke-width: 1.75`.
- **Engineering grid:** Hero background carries a 24px hairline grid at 3.5% ink opacity, masked with a
  radial fade toward the edges. No blobs, no gradient text, no glow.
- **Depth:** `--shadow-md: 0 1px 2px rgba(15,23,42,.05), 0 12px 32px -8px rgba(15,23,42,.10), 0 0 0 1px rgba(15,23,42,.06)`.
  The sandbox window floats with `--shadow-lg`; inputs and cards use `--shadow-sm` + hairline.

## 2. Typography (self-hosted SIL OFL, zero external requests)

- Display / H1 / H2 / KPI numbers: **Plus Jakarta Sans** 700–800, H1 `letter-spacing: -0.035em`, `line-height: 1.06`.
- UI / body: **IBM Plex Sans** 400/500/600.
- Rule IDs, Business Terms (`BT-10`), amounts, XML, API code: **IBM Plex Mono** + `font-variant-numeric: tabular-nums`.
- No serif anywhere. Files live in `app/static/fonts/` with their OFL licenses.

## 3. Copy budget (hard limits, asserted in Chromium QA)

- `/` visible words **≤ 300** (closed `<details>` and hidden tab panels excluded).
- H1 **4–8 words**: "Validate EU e-invoices before they bounce" (7).
- Hero subtitle **≤ 14 words**, one line.
- Section = H2 (3–6 words) + ≤ 12-word line + a widget. No paragraphs on the landing page.

## 4. Page structure

### Screen 1 — Hero 50/50 (light, grid background)
- **Left:** eyebrow pill (`EN 16931 · 2026 mandates`), H1, subtitle, validator card:
  drop-zone `<textarea>` (paste or drop an `.xml` file) + file picker + `Validate XML` (cobalt) +
  quick sample chips (`XRechnung`, `Factur-X`, `KSeF`). No-JS fallback: form `POST /validate`
  renders the result server-side; sample chips are real links `/?sample=<id>`.
- **Right:** *Live Pre-check Sandbox* window (macOS-less, flat title bar with mono path
  `POST /api/v1/validate`). Scenario tabs `XRechnung · Pass` / `Factur-X · 3 Errors` / `KSeF · NIP Fail`
  (counts are rendered from the real engine output, never hard-coded). Each tab swaps:
  animated semicircle **SVG gauge** (dash-offset transition 500ms + count-up number), status pill,
  detected profile pill, format family, and the concrete rule diagnostics (rule ID in mono, BT, message).
  All three panels are server-rendered; JS only toggles `hidden` and animates. With JS off the first
  scenario is fully visible. After a user validation, a fourth "Your file" state is populated from the
  live API response.

### Screen 2 — Rule clusters + progressive disclosure (white)
- H2 "Four rule clusters, one engine". Four cards that are **not clones** — each has its own mini
  visual: BT chip row (Structure), mono equation with ✓ (Decimal math), checksum tokens (Identifiers),
  country code tiles (National profiles). Each shows its rule count.
- `<details>` "Browse all N rules" → compact table, every row links to `/rules/{rule_id}`.

### Screen 3 — Dark API Playground `#0B1117`
- H2 "Same engine, one POST away". Tabs `cURL | Python | Live JSON`, `▶ Run Live` (calls real
  `POST /api/v1/validate` with the selected sample), HTTP status + latency badge (`200 OK · 4 ms`),
  `Copy` → green `Copied ✓` for 1.6s. The Live JSON tab is filled from the real response.

### Screen 4 — Comparison + Pro lead form (light)
- 3-column table, 2–4 words per cell: EuroInvoice Shield vs Legacy EDI gateway vs Manual review.
  Claims are qualitative and verifiable (no invented numbers, no logos).
- Lead form (`email`, `company`, `interest`: Pro API / Stripe bridge / WooCommerce bridge, `volume`,
  hidden honeypot `website`) + 3 visual "What happens next" steps. Micro-trust line under the button.

### `/rules` and `/rules/{rule_id}` (pSEO reference)
- Breadcrumb, rule ID in mono display size, severity pill, cluster, mandate scope chips, Business Term.
- "What triggers it", "How to fix", side-by-side **broken vs fixed XML** (red/green gutter markers),
  related rules from the same cluster, and a cobalt CTA card back to the live validator.

## 5. Motion & tactility (Kowalski / Freiberg)

- Buttons: `:active { transform: scale(0.98) }`, `160ms cubic-bezier(0.22, 1, 0.36, 1)`.
- Panels enter `scale(.96) → 1` + `opacity` + `translateY(6px → 0)`, never `scale(0)`.
- Gauge arc/number 500ms; tab and UI transitions 140–240ms.
- Scroll reveal via `IntersectionObserver` (`translateY(12px) → 0`, 450ms) only when JS adds
  `.js` to `<html>`; content is 100% visible without JS.
- `@media (prefers-reduced-motion: reduce)` disables transitions, count-up and reveal.
- Hotkey `/` focuses the XML input.

## 6. Mobile (390px)
- Header row ≤ 60px: mark + wordmark + one CTA; nav becomes a scrollable strip under it.
- Hero stacks: H1 → subtitle → validator card → sandbox. No horizontal overflow (asserted).
- Inputs/buttons `min-height: 44px`, input font-size ≥ 16px.

## 7. Engineering contract

- **STRICT CSP:** `default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:;
  font-src 'self'; connect-src 'self'; object-src 'none'; base-uri 'self'; frame-ancestors 'none';
  form-action 'self'`. Zero inline `<script>` (no JSON-LD blocks either), zero `style="…"` attributes.
  Dynamic visuals use SVG presentation attributes, `hidden`, classes, or CSSOM.
- **Cache-busting:** every static URL rendered as `/static/<path>?v=<sha256[:10]>`; versioned
  requests (and fonts) get `Cache-Control: public, max-age=31536000, immutable`, bare URLs 300s.
- Security headers on every response: `nosniff`, `X-Frame-Options: DENY`,
  `Referrer-Policy: strict-origin-when-cross-origin`, `Permissions-Policy`.
- **XML safety:** `defusedxml` with `forbid_dtd=True, forbid_entities=True, forbid_external=True`;
  XML ≤ 4 MiB / 100,000 tags / 2,500 lines (413), over the engine budget → 413, DOCTYPE/ENTITY → 400, malformed → 422, at capacity → 503
  `SRV-BUSY-01` — all structured JSON, never 500.
- **Money:** `decimal.Decimal` end-to-end, `ROUND_HALF_UP` to 2 places; exact document totals, `BR-S-09` < 1.00, line math ±0.01.

## 8. Honesty rules
- Every sample invoice carries `SYNTHETIC EXAMPLE` in the XML and in the UI.
- Diagnostic counts and scores shown anywhere on the site come from the real engine at render time.
- Rule IDs that mirror official EN 16931 / XRechnung identifiers (`BR-CO-15`, `BR-DE-15`, …) keep their
  official meaning; VelaGrid-specific checks use their own prefixes (`CALC-`, `FX-`, `KSEF-`, `ES-`, `VF-`, `XR-`).
