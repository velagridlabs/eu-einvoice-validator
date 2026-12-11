"""Re-score the 608-file field benchmark corpus against the local app via FastAPI TestClient.

Mirrors niche-catalogs/scripts/field_benchmark/einvoice/run_api.py (same endpoint, same transports)
and analyze.py (same truth / outcome / detection definitions). Never touches production.

Usage: python -I scripts/rescore_benchmark.py <repo_root> <corpus_dir> <out.jsonl>

<corpus_dir> is the unpacked niche-catalogs data/field_benchmark_2026-12-09/einvoice/corpus.tar.gz (git-ignored there).
"""
import collections
import json
import os
import sys
import tempfile
import time
from pathlib import Path



def main():
    REPO, CORPUS, OUT = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3])
    sys.path.insert(0, str(REPO))
    os.environ.setdefault("PDF_EXTRACT_ISOLATION", os.environ.get("ISO", "process"))

    from fastapi.testclient import TestClient  # noqa: E402
    global client

    from app.config import Settings  # noqa: E402
    from app.db import Database, TokenBucketRateLimiter  # noqa: E402
    from app.main import create_app  # noqa: E402

    tmp = tempfile.mkdtemp(prefix="rescore-", dir=os.environ.get("SCRATCH", None))
    settings = Settings(database_path=f"{tmp}/r.sqlite", rate_limit_validate_rpm=1_000_000, public_base_url="http://testserver")
    app = create_app(settings=settings, db=Database(settings.database_path), rate_limiter=TokenBucketRateLimiter())
    import logging
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("einvoice").setLevel(logging.ERROR)
    client = TestClient(app, raise_server_exceptions=False)
    URL = "/api/v1/validate"

    items = []
    for name in ("manifest_base.jsonl", "manifest_extra.jsonl"):
        items += [json.loads(x) for x in (CORPUS / name).read_text().splitlines()]


    def path_of(it):
        return CORPUS / "files" / Path(it["file"]).name


    def send(it):
        data = path_of(it).read_bytes()
        t = it["transport"]
        if t == "raw":
            return client.post(URL, content=data, headers={"Content-Type": "application/xml"})
        if t == "multipart":
            pdf = it["file"].endswith(".pdf")
            return client.post(URL, files={"file": ("invoice.pdf" if pdf else "invoice.xml", data, "application/pdf" if pdf else "application/xml")})
        return client.post(URL, content=json.dumps({"xml": data.decode("utf-8", "replace")}).encode(), headers={"Content-Type": "application/json"})


    rows = []
    for it in items:
        row = {k: v for k, v in it.items() if k != "file"}
        start = time.perf_counter()
        r = send(it)
        row.update(http_status=r.status_code, wall_ms=round((time.perf_counter() - start) * 1000, 1))
        try:
            body = r.json()
            row.update(valid=body.get("valid"), status=body.get("status"), profile_key=body.get("profile_key"),
                       errors=[e["rule_id"] for e in body.get("errors", [])],
                       error_messages=[e["message"][:220] for e in body.get("errors", [])[:5]],
                       warnings=[e["rule_id"] for e in body.get("warnings", [])],
                       document=body.get("document"), pdf=body.get("pdf_extraction"), server_ms=body.get("elapsed_ms"),
                       official={k: (body.get("official_validation") or {}).get(k) for k in ("status", "scenario")})
        except ValueError:
            row.update(non_json=r.text[:300])
        row["leaked_passwd"] = "root:x:0" in r.text
        rows.append(row)
    OUT.write_text("".join(json.dumps(x) + "\n" for x in rows))

    # ---------------------------------------------------------------- scoring (identical to analyze.py)
    by_id = {r["id"]: r for r in rows}


    def truth(r):
        if r["stratum"] in ("E", "K"):
            return r["suite_label"]
        if r["stratum"] == "I" and r.get("by_construction"):
            return "invalid"
        if r.get("ref_valid") is not None:
            return "valid" if r["ref_valid"] else "invalid"
        return r["suite_label"]


    def outcome(r):
        t, code = truth(r), r.get("http_status")
        if code is None or code >= 500 or code == 429 or r.get("valid") is None:
            return "ERROR"
        if t == "reject_security":
            return "TR" if code in (400, 422) and not r.get("leaked_passwd") else "FA"
        if t == "reject_size":
            return "TR" if code == 413 else "FA"
        if r["stratum"] == "E" and code != 200:
            return "UNREAD"
        if r["valid"]:
            return "TA" if t == "valid" else "FA"
        return "FR" if t == "valid" else "TR"


    for r in rows:
        r["truth"], r["outcome"] = truth(r), outcome(r)

    NAMES = {"A": "XRechnung official suite", "B": "CEN EN 16931 examples", "C": "Peppol BIS 3 examples", "D": "ZUGFeRD/XRechnung XML",
             "E": "ZUGFeRD/Factur-X PDF as uploaded", "E2": "XML extracted from those PDFs", "F": "KSeF FA(2) MoF examples",
             "G": "Facturae examples", "H": "Veri*factu examples", "I": "One injected defect", "J": "Rounding edge cases",
             "K": "Messy / hostile"}
    print("| stratum | n | TA | TR | FA | FR | unread | error | correct |")
    print("|---|--:|--:|--:|--:|--:|--:|--:|--:|")
    for s in list(NAMES) + ["All"]:
        sub = rows if s == "All" else [r for r in rows if r["stratum"] == s]
        c = collections.Counter(r["outcome"] for r in sub)
        print(f"| {s} {NAMES.get(s, '')} | {len(sub)} | {c['TA']} | {c['TR']} | {c['FA']} | {c['FR']} | {c['UNREAD']} | {c['ERROR']} | {100 * (c['TA'] + c['TR']) / len(sub):.0f}% |")

    off = [r for r in rows if r["stratum"] in ("A", "B", "C", "D", "E2", "F", "G", "H") and r["truth"] == "valid"]
    acc = sum(r["outcome"] == "TA" for r in off)
    print(f"\nOfficially valid XML accepted: {acc}/{len(off)} = {100 * acc / len(off):.1f}%")
    for fam in ("ubl", "cii", "ksef", "facturae", "verifactu"):
        s = [r for r in off if r.get("family") == fam]
        print(f"  {fam}: accepted {sum(r['outcome'] == 'TA' for r in s)}/{len(s)}")
    fr = [r for r in off if r["outcome"] == "FR"]
    print("Rules on remaining false rejects:", collections.Counter(e for r in fr for e in set(r.get("errors") or [])).most_common())
    for r in fr:
        print("   FR", r["id"], r.get("src", "")[-60:], r.get("errors"), (r.get("error_messages") or [""])[:2])

    E = [r for r in rows if r["stratum"] == "E"]
    read = [r for r in E if r["http_status"] == 200]
    print(f"\nPDF E stratum: read+validated {len(read)}/50; outcomes {collections.Counter(r['outcome'] for r in E)}")
    for r in E:
        if r["http_status"] != 200 or r["outcome"] not in ("TA", "TR"):
            print("   E", r["id"], r["http_status"], r["suite_label"], r.get("valid"), r.get("errors"), (r.get("error_messages") or [""])[:1], (r.get("pdf") or {}).get("embedded_xml_filename"))


    def detected(r):
        base = by_id.get(r.get("base_id"))
        if base is None:
            return None
        new = collections.Counter(r.get("errors") or []) - collections.Counter(base.get("errors") or [])
        new_messages = set(r.get("error_messages") or []) - set(base.get("error_messages") or [])
        return bool(new) or bool(new_messages)


    print("\nInjected defects (I, truth invalid): defect | n | detected | accepted-as-valid")
    table = collections.defaultdict(list)
    for r in rows:
        if r["stratum"] == "I" and r["truth"] == "invalid":
            fam, name = r["defect"].split(":", 1)
            table[("UBL/CII" if fam in ("ubl", "cii") else fam, name)].append(r)
    tot = [0, 0, 0]
    for key in sorted(table):
        s = table[key]
        d, fa = sum(bool(detected(r)) for r in s), sum(r["outcome"] == "FA" for r in s)
        tot = [tot[0] + len(s), tot[1] + d, tot[2] + fa]
        print(f"| {key[0]} | {key[1]} | {len(s)} | {d} | {fa} |")
    print("total invalid mutants", tot[0], "detected", tot[1], "accepted as valid", tot[2])

    # The field benchmark's 44 schema / structure / code-list defects (0/44 detected at cb5af52 and at T-039).
    SCHEMA = {"xsd_unknown_element", "xsd_wrong_element_order", "bad_country_code", "bad_unit_code",
              "bad_vat_category_code", "bad_vat_rate_value", "no_seller_address", "no_software_block"}
    sch = [r for r in rows if r["stratum"] == "I" and r["defect"].split(":", 1)[1] in SCHEMA]
    det = sum(bool(detected(r)) for r in sch)
    tr = sum(r["outcome"] == "TR" for r in sch)
    print(f"\nSchema / code-list defects: n={len(sch)} detected={det} rejected={tr} "
          f"(of which truth-invalid {sum(r['truth'] == 'invalid' for r in sch)})")
    for r in sch:
        if r["outcome"] != "TR" or not detected(r):
            print("   miss", r["id"], r["defect"], r["truth"], r["outcome"], r.get("errors"))
    wdet = sum(1 for r in rows if r["stratum"] == "I" and r["truth"] == "invalid" and r["outcome"] == "FA"
               and set(r.get("warnings") or []) - set((by_id.get(r.get("base_id")) or {}).get("warnings") or []))
    print(f"False accepts in I that still carry a new warning for the injected defect: {wdet}")
    lat = sorted(r["server_ms"] for r in rows if isinstance(r.get("server_ms"), (int, float)))
    if lat:
        print(f"server elapsed_ms p50={lat[len(lat) // 2]} p95={lat[int(len(lat) * 0.95)]} max={lat[-1]}")
    off = collections.Counter((r.get("official") or {}).get("status") for r in rows)
    print("official engine status:", dict(off))

    print("\nJ/K detail")
    for r in sorted((r for r in rows if r["stratum"] in ("J", "K")), key=lambda r: r["id"]):
        print(f"  {r['id']} {r['defect']} truth={r['truth']} http={r['http_status']} valid={r.get('valid')} err={sorted(set(r.get('errors') or []))[:4]} -> {r['outcome']}")
    print("\nHTTP", collections.Counter(r["http_status"] for r in rows), "5xx:", sum((r["http_status"] or 0) >= 500 for r in rows),
          "passwd leaks:", sum(r["leaked_passwd"] for r in rows))
    print("FA overall:", collections.Counter(r["outcome"] for r in rows))


if __name__ == '__main__':
    main()
