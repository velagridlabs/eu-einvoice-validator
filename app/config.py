"""Application settings loaded from environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from functools import lru_cache

DEFAULT_SALT = "euroinvoice-shield-change-me"
PRODUCTION_BASE_URL = "https://einvoice.velagridlabs.com"


def _env_int(name: str, default: int) -> int:
    raw = (os.getenv(name) or "").strip()
    try:
        return int(raw) if raw else default
    except ValueError:
        return default


def _env_list(name: str) -> tuple[str, ...]:
    raw = os.getenv(name) or ""
    return tuple(item.strip().rstrip("/") for item in raw.split(",") if item.strip())


def _env_bool(name: str, default: bool) -> bool:
    raw = (os.getenv(name) or "").strip().lower()
    return default if not raw else raw in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    app_name: str = "EuroInvoice Shield by VelaGrid"
    public_base_url: str = PRODUCTION_BASE_URL
    database_path: str = "./data/einvoice.sqlite"
    ip_hash_salt: str = field(default=DEFAULT_SALT, repr=False)
    rate_limit_validate_rpm: int = 120
    rate_limit_leads_rpm: int = 5
    trust_proxy_headers: bool = False
    log_level: str = "INFO"
    # Browser origins allowed to call /api/* cross-origin. Empty → only the canonical origin.
    cors_allowed_origins: tuple[str, ...] = ()
    # Host header allow-list (TrustedHostMiddleware). Empty → host checking disabled.
    allowed_hosts: tuple[str, ...] = ()

    @property
    def cors_origins(self) -> list[str]:
        return list(self.cors_allowed_origins or (self.public_base_url,))

    @classmethod
    def from_env(cls) -> "Settings":
        base = (os.getenv("PUBLIC_BASE_URL") or "").strip().rstrip("/") or cls.public_base_url
        return cls(
            public_base_url=base,
            database_path=(os.getenv("DATABASE_PATH") or "").strip() or cls.database_path,
            ip_hash_salt=(os.getenv("IP_HASH_SALT") or "").strip() or DEFAULT_SALT,
            rate_limit_validate_rpm=_env_int("RATE_LIMIT_VALIDATE_RPM", 120),
            rate_limit_leads_rpm=_env_int("RATE_LIMIT_LEADS_RPM", 5),
            trust_proxy_headers=_env_bool("TRUST_PROXY_HEADERS", False),
            log_level=(os.getenv("LOG_LEVEL") or "INFO").strip().upper() or "INFO",
            cors_allowed_origins=_env_list("CORS_ALLOWED_ORIGINS"),
            allowed_hosts=tuple(h.lower() for h in _env_list("ALLOWED_HOSTS")),
        )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings.from_env()
