"""Country mandate hubs (/mandates, /mandates/{slug}) + sitemap.xml / llms.txt coverage."""

from __future__ import annotations

import re
from dataclasses import replace
from datetime import date

import pytest

from app.main import STRICT_CSP
from app.mandates import MANDATES, Mandate, Milestone
from app.rules import RULES_BY_ID
from tests.test_api_web import EXTERNAL_RE, INLINE_SCRIPT_RE, INLINE_STYLE_ATTR_RE, STYLE_TAG_RE

PROD = "https://einvoice.velagridlabs.com"
SLUGS = ["germany-xrechnung", "france-factur-x", "poland-ksef", "spain-verifactu"]
PATHS = ["/mandates"] + [f"/mandates/{s}" for s in SLUGS]
# Built by concatenation so the repo-wide grep guards never match this file itself.
FORBIDDEN = ("deck" + "me", "Kk" + "ordik")


@pytest.fixture
def prod(make_client):
    return make_client(public_base_url=PROD)


def test_four_mandates_with_valid_rule_links():
    assert list(MANDATES) == SLUGS
    for m in MANDATES.values():
        assert m.rule_ids and all(r in RULES_BY_ID for r in m.rule_ids), m.slug
        assert len(m.milestones) >= 3 and len(m.formats) >= 3


@pytest.mark.parametrize("path", PATHS)
def test_mandate_pages_strict_csp_canonical_and_clean(prod, path):
    r = prod.get(path)
    assert r.status_code == 200 and "text/html" in r.headers["content-type"]
    assert r.headers["content-security-policy"] == STRICT_CSP
    html = r.text
    assert not INLINE_SCRIPT_RE.search(html)
    assert not INLINE_STYLE_ATTR_RE.search(html)
    assert not STYLE_TAG_RE.search(html)
    assert not EXTERNAL_RE.search(html.replace(f'href="{PROD}', ""))
    assert f'<link rel="canonical" href="{PROD}{path}">' in html
    assert not any(f in html for f in FORBIDDEN) and "localhost" not in html


@pytest.mark.parametrize("slug", SLUGS)
def test_mandate_hub_content(prod, slug):
    m = MANDATES[slug]
    html = prod.get(f"/mandates/{slug}").text
    for milestone in m.milestones:
        assert milestone.label in html
    for f in m.formats:
        assert f.name in html
    for rid in m.rule_ids:
        assert f'href="/rules/{rid}"' in html
    assert f"{PROD}/api/v1/validate?profile={m.profile}" in html
    assert 'href="/#validator"' in html or f'href="/?sample={m.sample}#validator"' in html
    assert "data-copy-snippet" in html and "not legal advice" in html


def test_pdf_hubs_show_validate_pdf_snippet(prod):
    assert f"{PROD}/api/v1/validate-pdf" in prod.get("/mandates/france-factur-x").text
    assert f"{PROD}/api/v1/validate-pdf" in prod.get("/mandates/germany-xrechnung").text
    assert "validate-pdf" not in prod.get("/mandates/poland-ksef").text


def test_mandates_index_links_every_hub(prod):
    html = prod.get("/mandates").text
    for slug in SLUGS:
        assert f'href="/mandates/{slug}"' in html
    assert "2025–2028 at a glance" in html and "hz-today" in html


def test_timeline_state_is_computed_from_date():
    de = MANDATES["germany-xrechnung"]
    states = [i["state"] for i in de.timeline(date(2026, 12, 9))]
    assert states == ["done", "done", "next", "upcoming"]
    assert de.next_milestone(date(2026, 12, 9)).label == "1 Jan 2027"
    assert [i["state"] for i in de.timeline(date(2030, 1, 1))] == ["done"] * 4


def dated(slug: str) -> list[tuple[date | None, str]]:
    return [(m.when, m.title) for m in MANDATES[slug].milestones]


def test_formats_without_a_check_are_not_badged_as_validated():
    """No rule reads KSeF QR codes or TicketBAI, so neither may show "Validated here"."""
    unchecked = {(slug, f.name) for slug, m in MANDATES.items() for f in m.formats if not f.validated}
    assert unchecked == {("poland-ksef", "Offline / QR"), ("spain-verifactu", "TicketBAI")}


def test_spain_dates():
    """RD 238/2026 final provision 4, Orden HAC/1028/2026, RDL 43/2026 (checked 12 Dec 2026)."""
    assert dated("spain-verifactu") == [
        (date(2015, 1, 15), "B2G Facturae via FACe"),
        (date(2025, 7, 29), "Software compliance"),
        (date(2027, 10, 6), "B2B e-invoice · turnover > €8M"),
        (date(2028, 10, 6), "B2B e-invoice · everyone else"),
        (date(2028, 10, 6), "Veri*factu · all taxpayers in scope"),
    ]
    es = MANDATES["spain-verifactu"]
    assert [i["state"] for i in es.timeline(date(2026, 12, 12))] == ["done", "done", "next", "upcoming", "upcoming"]
    # Both milestones of 6 Oct 2028 become "next" together.
    assert [i["state"] for i in es.timeline(date(2027, 10, 6))] == ["done", "done", "done", "next", "next"]
    assert "RDL 43/2026" in es.legal_basis and "RDL 15/2025" not in es.legal_basis
    assert any("awaits the vote in Congress" in w for w in es.watch)


def test_poland_dates():
    """podatki.gov.pl notice of 16 Nov 2026."""
    assert dated("poland-ksef") == [
        (date(2023, 9, 1), "FA(2) voluntary"),
        (date(2026, 2, 1), "Large taxpayers"),
        (date(2026, 4, 1), "Everyone except the smallest"),
        (date(2027, 1, 1), "Smallest taxpayers & cash registers"),
    ]
    scopes = {m.label: m.scope for m in MANDATES["poland-ksef"].milestones}
    assert "PLN 200 million including VAT" in scopes["1 Feb 2026"]
    assert "PLN 10,000 gross a month" in scopes["1 Apr 2026"] and "PLN 10,000 gross a month" in scopes["1 Jan 2027"]
    assert "PLN 450" in scopes["1 Jan 2027"]
    fines = next(w for w in MANDATES["poland-ksef"].watch if w.startswith("Fines:"))
    assert "1 Jan 2027" in fines and "end of 2027" in fines and "does not move" in fines


@pytest.mark.parametrize("slug", SLUGS)
def test_milestones_are_in_date_order_and_labels_match(slug):
    whens = [m.when for m in MANDATES[slug].milestones if m.when]
    assert whens == sorted(whens)
    for m in MANDATES[slug].milestones:
        if m.when:
            assert m.label == f"{m.when.day} {m.when:%b %Y}"


# Superseded claims. Each pattern matched the copy published before December 2026.
STALE_ES = (r"1 Jan(uary)? 2027", r"1 Jul(y)? 2027", r"records in 2027", r"15/2025", r"Pending", r"expected B2B",
            r"12 months after", r"Veri\*factu · companies")
STALE_PL = (r"everyone in 2026", r"All VAT taxpayers", r"every other VAT-registered", r"penalties apply", r"Reliefs end")


@pytest.mark.parametrize("path,stale", [
    ("/mandates/spain-verifactu", STALE_ES),
    ("/mandates/poland-ksef", STALE_PL),
    ("/mandates", (r"1 Jul(y)? 2027", r"Pending", r"Reliefs end", r"All VAT taxpayers", r"Veri\*factu · companies")),
    ("/llms.txt", (r"records in 2027", r"1 Jul(y)? 2027", r"15/2025", r"everyone in 2026", r"follows Crea y Crece")),
])
def test_superseded_claims_do_not_return(prod, path, stale):
    text = prod.get(path).text
    assert [p for p in stale if re.search(p, text, re.I)] == []


def test_llms_states_current_spanish_and_polish_dates(prod):
    llms = prod.get("/llms.txt").text
    assert "6 October 2027" in llms and "6 October 2028" in llms
    assert "for the smallest from 1 January 2027" in llms


def test_same_day_milestones_share_one_stack_on_the_index(prod):
    html = prod.get("/mandates").text
    stacks = re.findall(r'<span class="hz-day q-16">(.*?)</span>\s*</span>\s*</span>', html, re.S)
    assert len(stacks) == 1 and stacks[0].count('class="hz-mark') == 2


def with_pending_milestone() -> Mandate:
    es = MANDATES["spain-verifactu"]
    undated = Milestone(None, "Pending", "Undated step", "Date depends on a regulation.")
    return replace(es, milestones=(es.milestones[0], undated))


def test_pending_milestones_stay_supported(prod, monkeypatch):
    m = with_pending_milestone()
    assert [i["state"] for i in m.timeline(date(2026, 12, 12))] == ["done", "pending"]
    assert m.next_milestone(date(2026, 12, 12)).label == "Pending"
    monkeypatch.setitem(MANDATES, m.slug, m)
    assert "state-pill is-pending" in prod.get("/mandates").text
    assert "tl-item is-pending" in prod.get(f"/mandates/{m.slug}").text


def test_unknown_and_uppercase_slugs(client):
    r = client.get("/mandates/italy-sdi")
    assert r.status_code == 404 and "text/html" in r.headers["content-type"]
    r = client.get("/mandates/Germany-XRechnung", follow_redirects=False)
    assert r.status_code == 301 and r.headers["location"] == "/mandates/germany-xrechnung"


def test_nav_links_to_mandates(client):
    assert 'href="/mandates"' in client.get("/").text


def test_sitemap_lists_mandates(prod):
    sitemap = prod.get("/sitemap.xml").text
    for path in PATHS:
        assert f"<loc>{PROD}{path}</loc>" in sitemap
    assert not any(f in sitemap for f in FORBIDDEN)


def test_llms_lists_mandates_and_new_endpoints(prod):
    llms = prod.get("/llms.txt").text
    for path in PATHS:
        assert f"({PROD}{path})" in llms
    assert f"POST {PROD}/api/v1/validate-pdf" in llms and f"POST {PROD}/api/v1/validate/batch" in llms
    assert not any(f in llms for f in FORBIDDEN)


def test_home_copy_budget_still_holds(client):
    html = client.get("/").text
    body = re.search(r"<main id=\"main\">(.*)</main>", html, re.S).group(1)
    body = re.sub(r"<details.*?</details>", " ", body, flags=re.S)
    body = re.sub(r"<(pre|textarea|svg|script)\b.*?</\1>", " ", body, flags=re.S)
    body = re.sub(r'<div class="sb-panel"[^>]*hidden.*?</div>', " ", body, flags=re.S)
    words = re.sub(r"<[^>]+>", " ", body).split()
    assert len(words) <= 320  # coarse server-side bound; the exact ≤ 300 check runs in Chromium QA


def test_repo_has_no_forbidden_references():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    for p in root.rglob("*"):
        if not p.is_file() or any(part in {".git", ".venv", "data", "__pycache__", ".pytest_cache"} for part in p.parts):
            continue
        if p.suffix not in {".py", ".html", ".md", ".yml", ".txt", ".js", ".css", ".example", ".sh", ""}:
            continue
        if p.name == "test_api_web.py":  # holds the pre-existing stale-domain guard literal
            continue
        text = p.read_text("utf-8", errors="ignore")
        assert FORBIDDEN[0] + ".io" not in text and FORBIDDEN[1] + "/" not in text, p
