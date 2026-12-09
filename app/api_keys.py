"""Hashed Pro API keys + management CLI.

Keys look like ``eis_<43 url-safe chars>`` (256 bits of entropy). Only ``key_prefix`` (the first 12 characters,
shown in listings so operators can tell keys apart) and ``key_hash`` (SHA-256 hex of the full key) are stored.
Verification looks the row up by prefix and compares digests with ``hmac.compare_digest``; a dummy comparison
runs when no row matches so timing does not reveal whether a prefix exists. Raw keys are printed exactly once
by ``create`` and are never stored or logged.

    python -m app.api_keys create --label "ACME ERP"      # prints the key once
    python -m app.api_keys list
    python -m app.api_keys revoke --prefix eis_AbCdEfGh
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import re
import secrets
import sqlite3
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Sequence

from app.db import Database

KEY_SCHEME = "eis_"
PREFIX_LENGTH = 12
TIERS = ("pro",)
KEY_RE = re.compile(r"^eis_[A-Za-z0-9_-]{32,96}$")
_DUMMY_HASH = hashlib.sha256(b"euroinvoice-shield-dummy-key").hexdigest()


@dataclass(frozen=True)
class ApiKeyRecord:
    id: int
    key_prefix: str
    label: str
    tier: str
    active: bool
    created_at: str
    last_used_at: str | None

    def to_dict(self) -> dict[str, object]:
        return {"id": self.id, "key_prefix": self.key_prefix, "label": self.label, "tier": self.tier,
                "active": self.active, "created_at": self.created_at, "last_used_at": self.last_used_at}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def hash_key(raw_key: str) -> str:
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def key_prefix(raw_key: str) -> str:
    return raw_key[:PREFIX_LENGTH]


def generate_key() -> str:
    return KEY_SCHEME + secrets.token_urlsafe(32)


def _row(row: sqlite3.Row) -> ApiKeyRecord:
    return ApiKeyRecord(id=row["id"], key_prefix=row["key_prefix"], label=row["label"], tier=row["tier"],
                        active=bool(row["active"]), created_at=row["created_at"], last_used_at=row["last_used_at"])


def store_key(db: Database, raw_key: str, *, label: str, tier: str = "pro") -> ApiKeyRecord:
    """Persist the hash of an existing raw key (used by `create` and the env bootstrap)."""
    if not KEY_RE.fullmatch(raw_key):
        raise ValueError("API keys must look like eis_<32–96 url-safe characters>.")
    if tier not in TIERS:
        raise ValueError(f"Unknown tier '{tier}'.")
    with db.session() as conn:
        cur = conn.execute(
            "INSERT INTO api_keys (key_prefix, key_hash, label, tier, active, created_at) VALUES (?, ?, ?, ?, 1, ?)",
            (key_prefix(raw_key), hash_key(raw_key), label[:120], tier, _now()),
        )
        row = conn.execute("SELECT * FROM api_keys WHERE id = ?", (cur.lastrowid,)).fetchone()
    return _row(row)


def create_key(db: Database, *, label: str, tier: str = "pro") -> tuple[str, ApiKeyRecord]:
    """Create a new key. Returns (raw_key, record); the raw key is not recoverable afterwards."""
    for _ in range(5):
        raw = generate_key()
        try:
            return raw, store_key(db, raw, label=label, tier=tier)
        except sqlite3.IntegrityError:  # prefix collision (≈2^-48) → draw again
            continue
    raise RuntimeError("Could not allocate a unique API key prefix.")


def list_keys(db: Database) -> list[ApiKeyRecord]:
    with db.session() as conn:
        rows = conn.execute("SELECT * FROM api_keys ORDER BY id").fetchall()
    return [_row(r) for r in rows]


def revoke_key(db: Database, prefix: str) -> int:
    with db.session() as conn:
        cur = conn.execute("UPDATE api_keys SET active = 0 WHERE key_prefix = ? AND active = 1", (prefix.strip(),))
        return int(cur.rowcount)


def verify_key(db: Database, raw_key: str | None) -> ApiKeyRecord | None:
    """Return the active record for `raw_key`, or None. Constant-time digest comparison."""
    candidate = hash_key(raw_key or "")
    if not raw_key or not KEY_RE.fullmatch(raw_key):
        hmac.compare_digest(candidate, _DUMMY_HASH)
        return None
    with db.session() as conn:
        row = conn.execute("SELECT * FROM api_keys WHERE key_prefix = ?", (key_prefix(raw_key),)).fetchone()
        stored = row["key_hash"] if row is not None else _DUMMY_HASH
        matches = hmac.compare_digest(candidate, stored)
        if row is None or not matches or not row["active"]:
            return None
        used = _now()
        conn.execute("UPDATE api_keys SET last_used_at = ? WHERE id = ?", (used, row["id"]))
    record = _row(row)
    return ApiKeyRecord(**{**record.__dict__, "last_used_at": used})


def bootstrap_key(db: Database, raw_key: str, label: str = "env-bootstrap") -> ApiKeyRecord | None:
    """Idempotently register a key supplied via BOOTSTRAP_PRO_API_KEY (testing / first deploy)."""
    if not KEY_RE.fullmatch(raw_key):
        return None
    with db.session() as conn:
        exists = conn.execute("SELECT 1 FROM api_keys WHERE key_prefix = ?", (key_prefix(raw_key),)).fetchone()
    if exists:
        return None
    return store_key(db, raw_key, label=label)


# --------------------------------------------------------------------------- CLI


def main(argv: Sequence[str] | None = None) -> int:
    from app.config import Settings

    parser = argparse.ArgumentParser(prog="python -m app.api_keys", description="Manage EuroInvoice Shield Pro API keys.")
    parser.add_argument("--db", help="SQLite path (default: $DATABASE_PATH or ./data/einvoice.sqlite)")
    sub = parser.add_subparsers(dest="command", required=True)
    p_create = sub.add_parser("create", help="create a key and print it once")
    p_create.add_argument("--label", required=True)
    p_create.add_argument("--tier", default="pro", choices=TIERS)
    sub.add_parser("list", help="list keys (prefixes only)")
    p_revoke = sub.add_parser("revoke", help="deactivate a key by prefix")
    p_revoke.add_argument("--prefix", required=True)
    args = parser.parse_args(argv)

    db = Database(args.db or Settings.from_env().database_path)
    try:
        if args.command == "create":
            raw, rec = create_key(db, label=args.label, tier=args.tier)
            print(f"Created {rec.tier} key #{rec.id} ({rec.key_prefix}…) label={rec.label!r}")
            print(f"API key (shown once, store it now): {raw}")
            return 0
        if args.command == "list":
            keys = list_keys(db)
            if not keys:
                print("No API keys.")
            for k in keys:
                state = "active " if k.active else "revoked"
                print(f"{k.id:>4}  {k.key_prefix}…  {state}  {k.tier:<4}  created {k.created_at}  "
                      f"last used {k.last_used_at or 'never'}  {k.label}")
            return 0
        n = revoke_key(db, args.prefix)
        print(f"Revoked {n} key(s) with prefix {args.prefix}." if n else f"No active key with prefix {args.prefix}.")
        return 0 if n else 1
    finally:
        db.close()


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
