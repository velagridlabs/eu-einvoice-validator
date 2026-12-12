"""POST /api/v1/validate/batch tiering and hashed Pro API-key storage + CLI."""

from __future__ import annotations

import hashlib
import sqlite3

import pytest

from app.api_keys import (
    PREFIX_LENGTH,
    bootstrap_key,
    create_key,
    hash_key,
    list_keys,
    main as cli,
    revoke_key,
    verify_key,
)
from app.db import Database
from app.samples import FACTURX_BROKEN, KSEF_BROKEN, XRECHNUNG_VALID
from tests.test_validator import XXE

URL = "/api/v1/validate/batch"


def items(n: int, xml: str = XRECHNUNG_VALID) -> list[dict]:
    return [{"id": f"inv-{i}", "xml": xml, "profile": "auto"} for i in range(1, n + 1)]


@pytest.fixture
def pro(client):
    raw, record = create_key(client.app.state.db, label="pytest pro")
    return raw, record


# ---------------------------------------------------------------- free tier


@pytest.mark.parametrize("n", [1, 2, 3])
def test_free_tier_up_to_three(client, n):
    r = client.post(URL, json={"invoices": items(n)})
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    body = r.json()
    assert body["tier"] == "free" and body["total"] == n and body["valid_count"] == n and body["invalid_count"] == 0
    assert [x["id"] for x in body["results"]] == [f"inv-{i}" for i in range(1, n + 1)]
    assert all(x["http_status"] == 200 and x["score"] == 100 for x in body["results"])


@pytest.mark.parametrize("n", [4, 10, 25])
def test_free_tier_over_three_is_403_with_upgrade(client, n):
    r = client.post(URL, json={"invoices": items(n)})
    assert r.status_code == 403
    body = r.json()
    assert body["upgrade_url"] == "https://einvoice.test/#pricing" and body["max_invoices"] == 3 and body["requested"] == n
    assert "X-API-Key" in body["detail"]


def test_upgrade_url_is_production_pricing_anchor(make_client):
    c = make_client(public_base_url="https://einvoice.velagridlabs.com")
    r = c.post(URL, json={"invoices": items(4)})
    assert r.json()["upgrade_url"] == "https://einvoice.velagridlabs.com/#pricing"
    assert 'id="pricing"' in c.get("/").text


def test_mixed_batch_reports_per_item_errors_without_crashing(client):
    invoices = [
        {"id": "ok", "xml": XRECHNUNG_VALID},
        {"id": "xxe", "xml": XXE},
        {"id": "bad", "xml": "<Invoice><broken></Invoice>"},
    ]
    r = client.post(URL, json={"invoices": invoices})
    assert r.status_code == 200
    body = r.json()
    assert (body["total"], body["valid_count"], body["invalid_count"]) == (3, 1, 2)
    by_id = {x["id"]: x for x in body["results"]}
    assert by_id["xxe"]["http_status"] == 400 and by_id["xxe"]["errors"][0]["rule_id"] == "XML-SEC-01"
    assert "root:" not in r.text
    assert by_id["bad"]["http_status"] == 422 and by_id["bad"]["errors"][0]["rule_id"] == "XML-WF-01"


def test_malformed_items_are_reported_per_item(client):
    r = client.post(URL, json={"invoices": [{"id": 7, "xml": KSEF_BROKEN}, {"xml": ""}, "not-an-object"]})
    assert r.status_code == 200
    res = r.json()["results"]
    assert res[0]["id"] == "7" and sorted(e["rule_id"] for e in res[0]["errors"]) == ["KSEF-NIP-01", "KSEF-SUM-01"]
    assert res[1]["id"] == "inv-2" and res[1]["http_status"] == 422
    assert res[2]["id"] == "inv-3" and res[2]["http_status"] == 422


@pytest.mark.parametrize("kwargs,status", [
    ({"content": b"{nope", "headers": {"Content-Type": "application/json"}}, 400),
    ({"json": {"invoices": []}}, 422),
    ({"json": {"invoice": [{"xml": "<a/>"}]}}, 422),
    ({"json": [1, 2]}, 422),
    ({"content": b"<x/>", "headers": {"Content-Type": "application/xml"}}, 415),
])
def test_bad_batch_requests_are_structured(client, kwargs, status):
    r = client.post(URL, **kwargs)
    assert r.status_code == status and r.json()["detail"]


def test_batch_body_over_5mb_is_413(client):
    big = "<x>" + "a" * (5 * 1024 * 1024) + "</x>"
    r = client.post(URL, json={"invoices": [{"id": "big", "xml": big}]})
    assert r.status_code == 413 and "5 MiB" in r.json()["detail"]


def test_free_batch_rate_limited(make_client):
    c = make_client(rate_limit_batch_free_rpm=2)
    codes = [c.post(URL, json={"invoices": items(1)}).status_code for _ in range(3)]
    assert codes == [200, 200, 429]


# ---------------------------------------------------------------- Pro tier


@pytest.mark.parametrize("n", [4, 25])
def test_pro_key_unlocks_25(client, pro, n):
    raw, _ = pro
    invoices = items(n - 1) + [{"id": "broken", "xml": FACTURX_BROKEN}]
    r = client.post(URL, json={"invoices": invoices}, headers={"X-API-Key": raw})
    assert r.status_code == 200
    body = r.json()
    assert body["tier"] == "pro" and body["max_invoices"] == 25 and body["total"] == n
    assert body["valid_count"] == n - 1 and body["invalid_count"] == 1


def test_more_than_25_is_422_even_for_pro(client, pro):
    raw, _ = pro
    r = client.post(URL, json={"invoices": items(26)}, headers={"X-API-Key": raw})
    assert r.status_code == 422 and r.json()["requested"] == 26
    assert client.post(URL, json={"invoices": items(26)}).status_code == 422


@pytest.mark.parametrize("header", ["eis_" + "x" * 43, "not-a-key", "", "Bearer abc"])
def test_invalid_key_is_401(client, pro, header):
    r = client.post(URL, json={"invoices": items(1)}, headers={"X-API-Key": header})
    assert r.status_code == 401 and r.json()["detail"] == "Invalid or revoked X-API-Key."
    assert r.headers["www-authenticate"].startswith("ApiKey")


def test_revoked_key_is_401(client, pro):
    raw, record = pro
    assert client.post(URL, json={"invoices": items(5)}, headers={"X-API-Key": raw}).status_code == 200
    assert revoke_key(client.app.state.db, record.key_prefix) == 1
    r = client.post(URL, json={"invoices": items(1)}, headers={"X-API-Key": raw})
    assert r.status_code == 401


def test_pro_rate_limit_is_per_key(make_client):
    c = make_client(rate_limit_batch_pro_rpm=2, rate_limit_batch_free_rpm=1)
    raw, _ = create_key(c.app.state.db, label="rl")
    codes = [c.post(URL, json={"invoices": items(4)}, headers={"X-API-Key": raw}).status_code for _ in range(3)]
    assert codes == [200, 200, 429]


def test_cors_allows_api_key_header(make_client):
    c = make_client(public_base_url="https://einvoice.velagridlabs.com")
    r = c.options(URL, headers={"Origin": "https://einvoice.velagridlabs.com", "Access-Control-Request-Method": "POST",
                                "Access-Control-Request-Headers": "content-type,x-api-key"})
    assert r.status_code == 200 and "x-api-key" in r.headers["access-control-allow-headers"].lower()


# ---------------------------------------------------------------- storage & CLI


def test_keys_are_stored_hashed_only():
    db = Database(":memory:")
    raw, record = create_key(db, label="Hash check")
    assert raw.startswith("eis_") and len(raw) >= 40 and record.key_prefix == raw[:PREFIX_LENGTH]
    with db.session() as conn:
        row = dict(conn.execute("SELECT * FROM api_keys").fetchone())
    assert set(row) == {"id", "key_prefix", "key_hash", "label", "tier", "active", "created_at", "last_used_at"}
    assert row["key_hash"] == hashlib.sha256(raw.encode()).hexdigest() == hash_key(raw)
    assert raw not in str(row.values()) and row["active"] == 1 and row["tier"] == "pro" and row["last_used_at"] is None


def test_verify_updates_last_used_and_rejects_wrong_secret():
    db = Database(":memory:")
    raw, record = create_key(db, label="verify")
    assert verify_key(db, raw[:-1] + ("A" if raw[-1] != "A" else "B")) is None  # same prefix, wrong secret
    ok = verify_key(db, raw)
    assert ok is not None and ok.id == record.id and ok.last_used_at
    assert list_keys(db)[0].last_used_at == ok.last_used_at
    assert verify_key(db, None) is None and verify_key(db, "") is None


def test_verify_uses_constant_time_compare(monkeypatch):
    import app.api_keys as mod

    calls = []
    real = mod.hmac.compare_digest
    monkeypatch.setattr(mod.hmac, "compare_digest", lambda a, b: calls.append(1) or real(a, b))
    db = Database(":memory:")
    raw, _ = create_key(db, label="ct")
    verify_key(db, raw)
    verify_key(db, "eis_" + "z" * 43)  # unknown prefix still compares against a dummy digest
    verify_key(db, "garbage")
    assert len(calls) == 3


def test_bootstrap_key_is_idempotent(make_client):
    raw = "eis_" + "B" * 43
    c = make_client(bootstrap_pro_api_key=raw)
    assert c.post(URL, json={"invoices": items(4)}, headers={"X-API-Key": raw}).json()["tier"] == "pro"
    db = c.app.state.db
    assert bootstrap_key(db, raw) is None and len(list_keys(db)) == 1
    assert bootstrap_key(db, "short") is None


def test_unique_prefix_constraint():
    db = Database(":memory:")
    from app.api_keys import store_key

    store_key(db, "eis_SAMEPREF" + "a" * 40, label="a")
    with pytest.raises(sqlite3.IntegrityError):
        store_key(db, "eis_SAMEPREF" + "b" * 40, label="b")


def test_cli_create_list_revoke(tmp_path, capsys):
    db_path = str(tmp_path / "keys.sqlite")
    assert cli(["--db", db_path, "create", "--label", "ACME ERP"]) == 0
    out = capsys.readouterr().out
    raw = out.strip().rsplit(" ", 1)[-1]
    assert raw.startswith("eis_") and "shown once" in out
    assert cli(["--db", db_path, "list"]) == 0
    listing = capsys.readouterr().out
    assert raw[:PREFIX_LENGTH] in listing and raw not in listing and "active" in listing and "ACME ERP" in listing
    assert cli(["--db", db_path, "revoke", "--prefix", raw[:PREFIX_LENGTH]]) == 0
    assert "Revoked 1" in capsys.readouterr().out
    assert cli(["--db", db_path, "revoke", "--prefix", raw[:PREFIX_LENGTH]]) == 1
    cli(["--db", db_path, "list"])
    assert "revoked" in capsys.readouterr().out
    db = Database(db_path)
    assert verify_key(db, raw) is None
    with db.session() as conn:
        assert raw not in str([tuple(r) for r in conn.execute("SELECT * FROM api_keys")])
    db.close()
