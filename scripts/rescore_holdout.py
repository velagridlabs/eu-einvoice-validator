"""Re-score the round-2 holdout (n=395, seed 20261211) against the local app via FastAPI TestClient. Never touches production.

Same transports as niche-catalogs/scripts/field_benchmark/einvoice/r2_run.py and the same truth / outcome definitions
as r2_truth.py / r2_analyze.py (imported from that folder, so scoring cannot drift).

Usage: python -I scripts/rescore_holdout.py <repo_root> <benchmark_scripts_dir> <holdout_dir> <out.jsonl>

<benchmark_scripts_dir> is niche-catalogs/scripts/field_benchmark/einvoice; <holdout_dir> is
niche-catalogs/data/field_benchmark_2026-12-11/einvoice/holdout (manifest_base.jsonl, manifest_extra.jsonl, files/).
"""
import collections
import json
import logging
import os
import sys
import tempfile
from pathlib import Path


def main() -> None:
    repo, bench, holdout, out = (Path(a) for a in sys.argv[1:5])
    sys.dont_write_bytecode = True  # the benchmark scripts live in another repository
    sys.path.insert(0, str(repo))
    sys.path.insert(1, str(bench))
    os.environ.setdefault("PDF_EXTRACT_ISOLATION", "process")

    from fastapi.testclient import TestClient

    from app.config import Settings
    from app.db import Database, TokenBucketRateLimiter
    from app.main import create_app
    from r2_truth import holdout_truth

    tmp = tempfile.mkdtemp(prefix="rescore-holdout-", dir=os.environ.get("SCRATCH"))
    settings = Settings(database_path=f"{tmp}/r.sqlite", rate_limit_validate_rpm=1_000_000, public_base_url="http://testserver")
    app = create_app(settings=settings, db=Database(settings.database_path), rate_limiter=TokenBucketRateLimiter())
    logging.getLogger("httpx").setLevel(logging.WARNING)
    client = TestClient(app, raise_server_exceptions=False)

    items = []
    for name in ("manifest_base.jsonl", "manifest_extra.jsonl"):
        for line in (holdout / name).read_text().splitlines():
            it = json.loads(line)
            f = Path(it["file"])
            if not f.exists():
                f = holdout / "files" / f.name
            it["file"] = str(f)
            items.append(it)

    def send(it):
        data = Path(it["file"]).read_bytes()
        t = it["transport"]
        if t == "raw_pdf":
            return client.post("/api/v1/validate-pdf", content=data, headers={"Content-Type": "application/pdf"})
        if t == "raw":
            return client.post("/api/v1/validate", content=data, headers={"Content-Type": "application/xml"})
        if t == "multipart":
            pdf = it["file"].endswith(".pdf")
            return client.post("/api/v1/validate", files={"file": ("invoice.pdf" if pdf else "invoice.xml", data,
                                                                   "application/pdf" if pdf else "application/xml")})
        return client.post("/api/v1/validate", content=json.dumps({"xml": data.decode("utf-8", "replace")}).encode(),
                           headers={"Content-Type": "application/json"})

    def outcome(r, t):  # r2_analyze.outcome, verbatim logic
        code = r.get("http_status")
        pdf = r.get("kind") == "pdf" or str(r.get("file", "")).endswith(".pdf") or r["stratum"] in ("E", "HP", "HN")
        if t == "reject_security":
            return "TR" if code in (400, 413, 422) else ("ERROR" if code is None or code >= 500 else "FA")
        if t == "reject_size":
            return "TR" if code in (413, 422) else ("ERROR" if code is None or code >= 500 else "FA")
        if code is None or code >= 500 or code == 429 or r.get("valid") is None:
            return "ERROR"
        if pdf and r["stratum"] in ("E", "HP") and code != 200 and not (r.get("pdf_extraction") or {}).get("embedded_xml_filename"):
            return "UNREAD"
        if r["valid"]:
            return "TA" if t == "valid" else "FA"
        return "FR" if t == "valid" else "TR"

    rows = []
    with out.open("w") as fh:
        for it in items:
            resp = send(it)
            row = {k: v for k, v in it.items()}
            row["http_status"] = resp.status_code
            try:
                body = resp.json()
            except ValueError:
                body = {}
            ov = body.get("official_validation") or {}
            row.update(valid=body.get("valid"), status=body.get("status"), profile_key=body.get("profile_key"),
                       errors=[e["rule_id"] for e in body.get("errors", [])],
                       warnings=[e["rule_id"] for e in body.get("warnings", [])],
                       scenario=ov.get("scenario"), pdf_extraction=body.get("pdf_extraction"))
            row["truth_eval"] = holdout_truth(row)
            row["outcome"] = outcome(row, row["truth_eval"])
            rows.append(row)
            fh.write(json.dumps(row) + "\n")

    c = collections.Counter(r["outcome"] for r in rows)
    valid_n = sum(1 for r in rows if r["truth_eval"] == "valid")
    print(f"n={len(rows)} correct={c['TA'] + c['TR']} FA={c['FA']}/{len(rows) - valid_n} FR={c['FR']}/{valid_n} "
          f"ERROR={c['ERROR']} UNREAD={c['UNREAD']}")
    for kind in ("FA", "FR"):
        for r in rows:
            if r["outcome"] == kind:
                print(kind, r["id"], r.get("src", "")[-60:], r["errors"][:6], r.get("scenario"))


if __name__ == "__main__":
    main()
