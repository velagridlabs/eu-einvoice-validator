"""Pydantic request/response models."""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

EMAIL_RE = re.compile(r"^[^@\s<>\"']{1,64}@[A-Za-z0-9](?:[A-Za-z0-9-]{0,62}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,62}[A-Za-z0-9])?)+$")

Interest = Literal["pro_api", "stripe_bridge", "woocommerce_bridge", "other"]
Volume = Literal["lt100", "100-1k", "1k-10k", "10k+"]


class ValidateRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    xml: str = Field(min_length=1)
    profile: str = Field(default="auto", max_length=32)


class Issue(BaseModel):
    rule_id: str
    severity: Literal["error", "warning"]
    title: str
    message: str
    bt: str
    location: str | None = None
    expected: str | None = None
    actual: str | None = None
    url: str
    source: str | None = None  # "velagrid" | "xsd:<schema version>" | "schematron:<artefact version>"
    xpath: str | None = None
    line: int | None = None
    flag: str | None = None


class ValidationResult(BaseModel):
    valid: bool
    score: int = Field(ge=0, le=100)
    status: Literal["PASS", "WARN", "FAIL"]
    detected_profile: str | None
    profile_key: str | None
    format_family: str | None
    summary: str
    checks_passed: int
    passed_rules: list[str]
    errors: list[Issue]
    warnings: list[Issue]
    identifier_warnings: dict | None = None  # IBAN / BIC / VAT ID / NIF / SIRET checks: they never change `valid`
    info: list[str]
    document: dict | None
    official_validation: dict | None = None
    verdict_source: str | None = None
    elapsed_ms: float


class LeadRequest(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)
    email: str = Field(max_length=254)
    company: str = Field(default="", max_length=120)
    interest: Interest = "pro_api"
    volume: Volume = "lt100"
    message: str = Field(default="", max_length=1000)
    source: str = Field(default="homepage", max_length=40)
    website: str = Field(default="", max_length=200)  # honeypot: humans never see it

    @field_validator("email")
    @classmethod
    def _email(cls, value: str) -> str:
        value = value.strip().lower()
        if not EMAIL_RE.fullmatch(value):
            raise ValueError("Enter a valid work email address.")
        return value

    @field_validator("source")
    @classmethod
    def _source(cls, value: str) -> str:
        return re.sub(r"[^a-z0-9_\-]", "", value.lower())[:40] or "homepage"


class LeadResponse(BaseModel):
    ok: bool
    message: str
