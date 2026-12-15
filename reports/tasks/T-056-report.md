# T-056 — Factur-X / ZUGFeRD FeRD profile rules, ES / KSeF / date fixes

Branch `Kkordik/t056-einv-ferd-profiles`, rebased on `origin/main` `acac7c8` (T-060 Spain and Poland mandate dates kept
as they are on main). Run 46, 15 Dec 2026. Not deployed: VelaGrid QA & Ship does the release.

## What changed

**Official FeRD profile packs (benchmark §3 #4).**
- Bundled the FeRD / FNFE-MPE Factur-X 1.10.0 XSD and compiled Schematron for MINIMUM, BASIC WL, BASIC and EXTENDED in
  `app/schemas/factur-x/`, with LICENSE and NOTICE. They are pinned in `SCHEMA_MANIFEST.json` and fetched by
  `scripts/vendor_schemas.py`.
- `app/official.py` reads the guideline URN (BT-24) to pick the profile, including the ZUGFeRD 2.0 and colon spellings.
  It runs that profile's XSD and Schematron in place of the generic CII D16B XSD (MINIMUM, BASIC WL) or the CEN core
  rules (EXTENDED).
- An EXTENDED-CTC-FR document is checked against EXTENDED. The scenario name says the extra XP Z12-012 rules are not run.
- The EN 16931 profile still goes to KoSIT's EN 16931 scenario.
- Everything runs offline. The XSD resolver accepts bundle files only, and Saxon gets a re-serialised tree that has
  already been hardened.

**Staying inside the T-052 memory bounds.**
- The profile stylesheets compile when a document first needs them.
- Each stylesheet family has its own Saxon processor. Dropping a family drops its processor too, so compiled
  stylesheets do not leak.
- EXTENDED is never kept beside the UBL stylesheets. A large Factur-X document (over 15,000 tags or 1 MB) runs with its
  profile alone, and the room is made before the document is parsed.
- SVRL is streamed from an unnamed temp file, not held as a Python string.
- A thin wrapper replaces the official stylesheets' quadratic location writer. The findings are the same; a test
  checks this.
- The Docker build compiles every profile under the 160 MiB heap cap and fails if one does not fit.

**Edge rules (benchmark §3 #8).**
- `ES-SUM-01`:
  - Veri\*factu records under ClaveRegimen 03, 05, 06, 08 and 09 are not summed, as AEAT does not sum them.
  - Totals within AEAT's 10.00 EUR tolerance pass.
  - OSS (regime 17) VAT counted in both totals is a warning.
  - A Facturae that deducts withheld tax only from `TotalOutstandingAmount` is a warning.
  - The general regime is still checked.
- KSeF:
  - `KSEF-NIP-01/02` stay **errors**, and the rule pages now say why: the KSeF production system checks the NIP
    checksum and rejects the invoice.
  - On a correction (`KOR`, `KOR_ZAL`, `KOR_ROZ`), a `P_15` of 0 with no buckets passes. A non-zero `P_15` with no
    `P_13_x` / `P_14_x` is flagged: a warning on `KOR` (it may correct a UPR), an error on the others. I-145, a
    `KOR` with `P_15` 1.00 and no buckets, now gets this warning instead of a clean PASS. It is still `valid: true`.
- `FMT-DATE-01` accepts an xs:date with a timezone (`2016-04-04+01:00`, `Z`).
- Checksums: results now carry `identifier_warnings`. When an IBAN, BIC, VAT ID, NIF, SIRET or Leitweg checksum
  warning is present, the result page shows one plain sentence: "Not a rejection: check the IBAN for typos. Official
  validation does not test this." When the invoice also fails, it says "The VAT ID warning is not why this invoice
  fails. Fix the errors first…".
- EXTENDED `GROUP` / `INFORMATION` sub-lines are left out of the VelaGrid line sum.

**Copy.**
- `VERDICT_SCOPE`, `/llms.txt`, the API description, the `XSD-01` / `FMT-DATE-01` / KSeF / `ES-SUM-01` rule texts and
  the README now describe what runs. That includes what is still not run: EXTENDED-CTC-FR extras and the Peppol BIS
  Schematron.
- The landing lede is **unchanged** from main. An earlier WIP commit had added "Factur-X Schematron" to it, and this run
  reverted that. Changing it is Growth's call; see below.

## Tests

`pytest -q`: **590 passed, 1 skipped**. The skip is `test_t052_memory_limits.py:263`, which needs the native heap shim
that only the Docker image compiles. The Docker build asserts the same thing (`heap_capped`), and it passed.
`tests/test_t056_facturx_profiles.py` has 67 tests. They cover:
- the profile scenarios;
- old URNs;
- lines refused in MINIMUM / BASIC WL;
- EXTENDED sub-lines;
- exact XPath and line of findings;
- the PDF path;
- the official rule page;
- on-demand compile and eviction;
- near-limit 2,500-line BASIC and EXTENDED reports;
- `ES-SUM-01` regimes;
- KSeF NIP and KOR `P_15`;
- xs:date timezones;
- checksum notes (API, HTML with and without JS);
- the scope claims.

## Holdout re-score (n = 395, seed 20261211, official-validator truth)

`scripts/rescore_holdout.py` runs the local app in a TestClient. Transports and truth come from the benchmark's own
`r2_truth.py`. Per-item outcomes are in [`T-056-holdout.csv`](T-056-holdout.csv).

| Build | Correct | False accepts | False rejects | Errors (5xx) | Hybrid PDFs (HP + HN) correct |
|---|---|---|---|---|---|
| Live 11 Dec (`422b56c`, field benchmark) | 352/395 (89%) | 8/188 | 29/207 | 6 (OOM) | 78/95 incl. other PDF strata |
| `origin/main` today (T-052 + T-060), local | 356/395 (90%) | **8/188** | **31/207** | 0 | 69/84 |
| **This branch (T-056)**, local | **385/395 (97%)** | **0/188** | **10/207** | 0 | **84/84** |

- All 8 Factur-X false accepts are gone. They are now rejected with the profile's own XSD or Schematron finding:
  - HP-009, HX-022: `PostcodeCode` is not allowed in MINIMUM.
  - HP-012, HP-014, HX-031: `InvoiceReferencedDocument`.
  - HP-001: BASIC WL `BR-IC-11/12`.
  - HP-004, HX-029: EXTENDED rules.
- All ~20 EXTENDED false rejects are gone (HP 10 → 0, HX 7 → 0). Spanish sums went from 5 to 1. `FMT-DATE-01` HX-069 is
  fixed.
- The 10 false rejects left:
  - **HM-057…060 (4), KSeF NIP-checksum mutants.** This is a policy decision: `KSEF-NIP-01/02` stay errors because KSeF
    production rejects them. The benchmark offered "make it a warning **or** document why KSeF differs", and this
    branch documents it. If the product wants these to be warnings, it is a one-line severity change, and these 4
    items flip.
  - **HM-094…096 (3), `VF-HASH-02`.** The benchmark itself says these rejects are correct: the mutant changed the NIF,
    so the hash no longer matches.
  - **HH-012, HH-014 (2), `XML-SIZE-01`.** These are over the T-052 4 MiB / 2,500-line limit on purpose.
  - **HS-019 (1), `ES-SUM-01`.** The tradedoc Facturae sample has `InvoiceTotal` 2000.00, but base 2000.00 plus VAT
    420.00 is 2420.00, and its own `TotalOutstandingAmount` is 2420.00. The sample is inconsistent, and the truth label
    comes from the XSD only, which cannot see sums. It stays an error.

## Memory (task step 4)

Measured on the production image built from this branch (`einv-t056`), run as `--memory 512m --memory-swap 512m --cpus 1
--read-only --tmpfs /tmp`. Readings come from cgroup v2.

| Point | `memory.current` | `memory.peak` | anon | Engine worker RSS |
|---|---|---|---|---|
| Cold start | 331 MiB | 342 MiB | 232 MiB | 205 MiB |
| Warmed: one request per Factur-X profile, plus the landing page | 373 MiB | 435 MiB | 269 MiB | 245 MiB |
| After the heaviest samples, run one by one* | 349 MiB | **481 MiB** | 248 MiB | 212 MiB |
| After 2 rounds of 5 heavy requests at once | 343 MiB | **481 MiB** | 249 MiB | 211 MiB |

\* The heaviest samples:
- a valid 2,500-line UBL;
- a 2,400-line UBL that breaks rules on every line;
- a 4 MB attachment invoice;
- 2,500-line BASIC and EXTENDED invoices that break rules on every line;
- a valid 2,500-line EXTENDED.

Every request returned `200` with a full report. On their own, EXTENDED documents took 3.2–4.9 s; while queued behind
other heavy requests they took up to 18 s. There were 0 OOM kills and 0 restarts, and the web process RSS was 72–80
MiB. The peak is under 512 MiB, but the headroom is about 31 MiB: page cache is included and reclaimable, while anon
memory stayed at 269 MiB or less. The README memory table has a new row for this run.

## Visual and interactive QA (task step 5)

I used `orca browser` on the local production image (`127.0.0.1:3399`) at 1440×900 and at 390×844 (mobile). I checked
the landing hero, a real Factur-X EXTENDED file (holdout HX-081, pasted and validated: "Factur-X / ZUGFeRD EXTENDED ·
Official XSD/Schematron passed · Overall PASS") and an error result (HX-022 MINIMUM: `XSD-01` on `PostcodeCode`, line
21, plus the checksum note).
- Console errors: **0** in every state, at both widths.
- Horizontal overflow: **none** (`scrollWidth == clientWidth`, 1425/1425 and 390/390). At 390, the only elements wider
  than the viewport are `<code>` blocks inside their own scroll boxes.
- CSP: 0 inline scripts, 0 `<style>` tags, 0 `style=` attributes.
- Landing copy: **271 words** in `main` (≤ 320). With a result panel open it is 274–369; those extra words are the
  report, not landing copy.
- UI change: only the `.id-note` sentence. It uses an external stylesheet class with existing tokens (`--ink-2`, 13.5 px
  / 1.45, the same rhythm as `.diag-msg`), so the v3.0 Signature Craft tokens are unchanged.

Screenshots are in `reports/tasks/T-056-qa/`: `1440-hero.png`, `1440-facturx-extended-pass.png`,
`1440-facturx-minimum-error.png`, `390-hero.png`, `390-facturx-extended-pass.png`, `390-facturx-minimum-error.png`.
They were committed with `git add -f`, because `*.png` is gitignored.

## Copy: Factur-X qualification lines Growth may change (task step 6)

The profile packs really run: the tests pass, the Docker build compiles them under the heap cap, and the holdout shows 0
Factur-X false accepts. Once this build is live, these lines on the live page and docs are out of date. This branch
already corrects the factual ones:
1. `/llms.txt` and the API description: "CII D16B XSD plus CEN EN 16931 core rules for Factur-X / ZUGFeRD (the FeRD
   per-profile Schematron is not run yet)". **Corrected in this branch.**
2. `verdict_scope` in API responses: "(not yet the FeRD per-profile Schematron)". **Corrected in this branch.**
3. README banner and engine section: "The FeRD per-profile Schematron … is not run yet". **Corrected in this branch.**
4. Landing lede "Official CEN & XRechnung Schematron, KSeF & Veri\*factu XSDs". Growth **may** add Factur-X back (for
   example "Official CEN, XRechnung & Factur-X Schematron …"), which the benchmark's "drop official Schematron for
   Factur-X until fix 2 ships" allowed once this shipped. **Not changed here.**

Limits to keep in the copy: do not claim EXTENDED-CTC-FR (French CTC) or Peppol BIS Schematron, and do not claim
certification. Public Beta and "verify independently" stay.

## What is left

- KSeF NIP policy: product sign-off on keeping `KSEF-NIP-01/02` as errors (4 holdout items).
- HS-019: the truth label is disputed. I would ask the benchmark owner to relabel it, or to record that the XSD cannot
  judge sums.
- Memory headroom on the peak is about 31 MiB, page cache included. A long-run soak on hel1 after the deploy is worth
  doing.
- Not run: the EXTENDED-CTC-FR extras (XP Z12-012) and the Peppol BIS Schematron.
- Release, a live re-check of the copy, and the `IP_HASH_SALT` rotation (T-052) belong to VelaGrid QA & Ship.
