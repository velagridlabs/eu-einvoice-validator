"""SQLite lead + hashed API-key storage (WAL) and an in-memory token-bucket rate limiter."""

from __future__ import annotations

import hashlib
import sqlite3
import threading
import time
from collections import OrderedDict
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator


def hash_ip(ip: str, salt: str) -> str:
    return hashlib.sha256(f"{salt}:{ip}".encode()).hexdigest()[:32]


class Database:
    def __init__(self, path: str) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._mem: sqlite3.Connection | None = None
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.init()

    def _connect(self) -> sqlite3.Connection:
        if self.path == ":memory:":
            if self._mem is None:
                self._mem = sqlite3.connect(":memory:", check_same_thread=False)
                self._mem.row_factory = sqlite3.Row
            return self._mem
        conn = sqlite3.connect(self.path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        return conn

    @contextmanager
    def session(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = self._connect()
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                if self.path != ":memory:":
                    conn.close()

    def init(self) -> None:
        with self.session() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS leads (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    email TEXT NOT NULL,
                    company TEXT NOT NULL DEFAULT '',
                    interest TEXT NOT NULL,
                    volume TEXT NOT NULL,
                    message TEXT NOT NULL DEFAULT '',
                    source TEXT NOT NULL DEFAULT 'homepage',
                    created_at TEXT NOT NULL,
                    ip_hash TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_leads_created ON leads (created_at DESC);
                -- Pro API keys: only a SHA-256 digest of the key is stored, never the key itself.
                CREATE TABLE IF NOT EXISTS api_keys (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    key_prefix TEXT NOT NULL UNIQUE,
                    key_hash TEXT NOT NULL,
                    label TEXT NOT NULL DEFAULT '',
                    tier TEXT NOT NULL DEFAULT 'pro',
                    active INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    last_used_at TEXT
                );
                """
            )

    def insert_lead(self, *, email: str, company: str, interest: str, volume: str, message: str,
                    source: str, ip_hash: str) -> int:
        with self.session() as conn:
            cur = conn.execute(
                "INSERT INTO leads (email, company, interest, volume, message, source, created_at, ip_hash) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (email, company, interest, volume, message, source,
                 datetime.now(timezone.utc).isoformat(timespec="seconds"), ip_hash),
            )
            return int(cur.lastrowid)

    def count_leads(self) -> int:
        with self.session() as conn:
            return int(conn.execute("SELECT COUNT(*) FROM leads").fetchone()[0])

    def ping(self) -> bool:
        try:
            with self.session() as conn:
                conn.execute("SELECT 1")
            return True
        except sqlite3.Error:
            return False

    def close(self) -> None:
        with self._lock:
            if self._mem is not None:
                self._mem.close()
                self._mem = None


class TokenBucketRateLimiter:
    """Per-(bucket, key) token bucket; capacity = rpm, refills continuously."""

    def __init__(self, max_keys: int = 10_000) -> None:
        self._state: OrderedDict[tuple[str, str], tuple[float, float]] = OrderedDict()
        self._lock = threading.Lock()
        self._max_keys = max_keys

    def check(self, bucket: str, key: str, rpm: int) -> tuple[bool, int]:
        now = time.monotonic()
        capacity = float(max(rpm, 1))
        rate = capacity / 60.0
        with self._lock:
            tokens, last = self._state.get((bucket, key), (capacity, now))
            tokens = min(capacity, tokens + (now - last) * rate)
            allowed = tokens >= 1.0
            if allowed:
                tokens -= 1.0
            self._state[(bucket, key)] = (tokens, now)
            self._state.move_to_end((bucket, key))
            while len(self._state) > self._max_keys:
                self._state.popitem(last=False)
        retry_after = 0 if allowed else max(1, int((1.0 - tokens) / rate) + 1)
        return allowed, retry_after
