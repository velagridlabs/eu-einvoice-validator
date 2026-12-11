"""Webhook bridge: signed Stripe / WooCommerce events → EN 16931 XML → official validation → compliance receipt.

Flow for every delivery:

1. Verify the signature over the *raw* request body before parsing anything.
   * Stripe: ``Stripe-Signature: t=<unix>,v1=<hex>[,v1=…]``, HMAC-SHA256 of ``"<t>.<body>"`` keyed with the endpoint
     secret, constant-time compare against every ``v1``, timestamp within the tolerance (default 300 s) so a captured
     delivery cannot be replayed later.
   * WooCommerce: ``X-WC-Webhook-Signature: base64(HMAC-SHA256(body, secret))``. WooCommerce sends no timestamp, so
     replays are neutralised by idempotency: one receipt per store order (see ``dedupe_key``).
2. Map the verified payload deterministically onto :class:`app.einvoice_gen.Invoice` (no clock, no randomness: the
   same payload always yields byte-identical XML).
3. Render XRechnung 3.0 UBL, plain EN 16931 UBL or Factur-X CII, validate it with the bundled official XSD +
   Schematron engine (the same code path as ``/api/v1/validate``) and return a structured receipt.

Mapping problems that make a compliant invoice impossible (e.g. two stacked taxes on one line, a missing seller
country) raise :class:`MappingError`; the receipt then says ``mapping_failed`` and names the field.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from app import einvoice_gen as gen
from app.einvoice_gen import CENT, ZERO, FORMATS, Invoice, Line, Party, Payment, money

SOURCES = ("stripe", "woocommerce")
STRIPE_EVENT = "invoice.finalized"
WOO_INVOICE_STATUSES = ("processing", "completed")
MAX_LINES = 500
MAX_TEXT = 300

ZERO_DECIMAL_CURRENCIES = {"BIF", "CLP", "DJF", "GNF", "JPY", "KMF", "KRW", "MGA", "PYG", "RWF", "UGX", "VND", "VUV",
                           "XAF", "XOF", "XPF"}
THREE_DECIMAL_CURRENCIES = {"BHD", "JOD", "KWD", "OMR", "TND"}
EU_COUNTRIES = {"AT", "BE", "BG", "CY", "CZ", "DE", "DK", "EE", "ES", "FI", "FR", "GR", "HR", "HU", "IE", "IT", "LT",
                "LU", "LV", "MT", "NL", "PL", "PT", "RO", "SE", "SI", "SK"}
ZERO_CATEGORIES = ("E", "AE", "O", "Z", "K", "G")

# Stripe Tax `taxability_reason` → UNCL 5305 VAT category for zero-tax lines.
STRIPE_TAXABILITY = {
    "reverse_charge": "AE",
    "zero_rated": "Z",
    "customer_exempt": "E",
    "product_exempt": "E",
    "product_exempt_holiday": "E",
    "portion_product_exempt": "E",
    "excluded_territory": "O",
    "not_subject_to_tax": "O",
    "not_collecting": "O",
    "not_supported": "O",
    "jurisdiction_unsupported": "O",
}
BUYER_REFERENCE_KEYS = ("leitweg_id", "leitweg-id", "buyer_reference", "buyer-reference", "bt-10", "purchase_order")
WOO_VAT_KEYS = ("_billing_vat_id", "billing_vat_id", "_billing_vat_number", "_vat_number", "vat_number",
                "_billing_eu_vat_number", "_eu_vat_number", "vat_id", "_vat_id")


class SignatureError(Exception):
    """Signature missing, malformed, stale or not matching: the body must not be processed."""


class MappingError(Exception):
    """The payload cannot be turned into a compliant EN 16931 invoice."""

    def __init__(self, field_name: str, message: str) -> None:
        super().__init__(message)
        self.field = field_name
        self.message = message


# --------------------------------------------------------------------------- signatures


def stripe_signature(secret: str, timestamp: int, body: bytes) -> str:
    return hmac.new(secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256).hexdigest()


def stripe_header(secret: str, body: bytes, timestamp: int | None = None) -> str:
    """Build a `Stripe-Signature` header exactly as Stripe does (used by tests and the docs example)."""
    ts = int(time.time()) if timestamp is None else timestamp
    return f"t={ts},v1={stripe_signature(secret, ts, body)}"


def verify_stripe(secret: str, header: str | None, body: bytes, *, tolerance_s: int = 300,
                  now: float | None = None) -> int:
    """Return the signed timestamp, or raise SignatureError. Mirrors stripe-python's WebhookSignature."""
    if not header:
        raise SignatureError("Missing Stripe-Signature header.")
    timestamp: int | None = None
    candidates: list[str] = []
    for part in header.split(","):
        key, _, value = part.strip().partition("=")
        if key == "t" and value.isdigit():
            timestamp = int(value)
        elif key == "v1" and value:
            candidates.append(value.strip())
    if timestamp is None or not candidates:
        raise SignatureError("Stripe-Signature header has no timestamp or no v1 signature.")
    expected = stripe_signature(secret, timestamp, body)
    # Compare against every v1 entry (Stripe sends several while a secret is being rolled) without short-circuiting.
    matched = False
    for candidate in candidates:
        matched |= hmac.compare_digest(expected, candidate)
    if not matched:
        raise SignatureError("No Stripe-Signature v1 entry matches the payload.")
    current = time.time() if now is None else now
    if abs(current - timestamp) > tolerance_s:
        raise SignatureError(f"Stripe-Signature timestamp is outside the {tolerance_s} s tolerance (possible replay).")
    return timestamp


def woocommerce_signature(secret: str, body: bytes) -> str:
    return base64.b64encode(hmac.new(secret.encode(), body, hashlib.sha256).digest()).decode()


def verify_woocommerce(secret: str, header: str | None, body: bytes) -> None:
    if not header:
        raise SignatureError("Missing X-WC-Webhook-Signature header.")
    if not hmac.compare_digest(woocommerce_signature(secret, body), header.strip()):
        raise SignatureError("X-WC-Webhook-Signature does not match the payload.")


WOO_PING_RE = re.compile(rb"^webhook_id=\d{1,12}$")


def is_woocommerce_ping(body: bytes) -> bool:
    """WooCommerce posts `webhook_id=<n>` (form-encoded) once when a webhook is saved, to test the URL."""
    return bool(WOO_PING_RE.match(body.strip()))


# --------------------------------------------------------------------------- helpers


def _text(value: Any, limit: int = MAX_TEXT) -> str | None:
    if value is None:
        return None
    text = " ".join(str(value).split())
    return text[:limit] or None


def _dec(value: Any, field_name: str) -> Decimal:
    if value is None or value == "":
        return ZERO
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise MappingError(field_name, f"'{field_name}' is not a number: {str(value)[:40]!r}") from None
    if not result.is_finite():
        raise MappingError(field_name, f"'{field_name}' is not a finite number.")
    return result


def _country(value: Any) -> str | None:
    text = (_text(value, 8) or "").upper()
    return text if re.fullmatch(r"[A-Z]{2}", text) else None


def _currency(value: Any) -> str:
    text = (_text(value, 8) or "").upper()
    if not re.fullmatch(r"[A-Z]{3}", text):
        raise MappingError("currency", "The payload has no ISO 4217 currency code.")
    return text


def _minor(value: Any, currency: str, field_name: str) -> Decimal:
    """Stripe amounts are integers in the currency's minor unit."""
    amount = _dec(value, field_name)
    exponent = 0 if currency in ZERO_DECIMAL_CURRENCIES else 3 if currency in THREE_DECIMAL_CURRENCIES else 2
    return amount.scaleb(-exponent)


def _unix_date(value: Any) -> date | None:
    try:
        return datetime.fromtimestamp(int(value), tz=timezone.utc).date() if value not in (None, "") else None
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _iso_date(value: Any) -> date | None:
    text = _text(value, 40)
    if not text:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def derive_rate(base: Decimal, tax: Decimal) -> Decimal:
    """Deterministically recover a VAT percentage from rounded amounts: the simplest rate (whole, then .5, then .1
    steps) that reproduces `tax` from `base` at cent precision, else the exact ratio at 2 decimals."""
    if base == 0 or tax == 0:
        return ZERO
    exact = tax / base * 100
    for step in (Decimal("1"), Decimal("0.5"), Decimal("0.1")):
        candidate = (exact / step).quantize(Decimal("1"), rounding=ROUND_HALF_UP) * step
        if candidate > 0 and (base * candidate / 100).quantize(CENT, rounding=ROUND_HALF_UP) == tax.quantize(CENT):
            return candidate.normalize()
    return exact.quantize(CENT, rounding=ROUND_HALF_UP).normalize()


def _meta(metadata: Any, keys: tuple[str, ...]) -> str | None:
    if isinstance(metadata, dict):
        lowered = {str(k).lower(): v for k, v in metadata.items()}
        for key in keys:
            if _text(lowered.get(key)):
                return _text(lowered[key], 120)
    if isinstance(metadata, list):  # WooCommerce meta_data / Stripe custom_fields
        for entry in metadata:
            if not isinstance(entry, dict):
                continue
            key = str(entry.get("key", entry.get("name", ""))).strip().lower()
            if key in keys and _text(entry.get("value")):
                return _text(entry.get("value"), 120)
    return None


def seller_from_config(values: dict[str, str]) -> Party:
    name, country = _text(values.get("name"), 200), _country(values.get("country"))
    if not name or not country:
        raise MappingError("seller", "Seller name and country (BRIDGE_SELLER_NAME / BRIDGE_SELLER_COUNTRY) are not configured.")
    return Party(name=name, country=country, street=_text(values.get("street")), city=_text(values.get("city")),
                 postcode=_text(values.get("postcode"), 20), vat_id=_text(values.get("vat_id"), 30),
                 legal_id=_text(values.get("legal_id"), 60), email=_text(values.get("email"), 200),
                 phone=_text(values.get("phone"), 40), contact_name=_text(values.get("contact"), 120))


DEMO_SELLER = {
    "name": "SYNTHETIC EXAMPLE Seller GmbH", "country": "DE", "street": "Musterstraße 1", "city": "Berlin",
    "postcode": "10115", "vat_id": "DE136695976", "email": "billing@seller.example", "phone": "+49 30 000000",
    "contact": "Accounts receivable", "iban": "DE89370400440532013000",
}


@dataclass
class Mapped:
    invoice: Invoice
    source_total: Decimal
    notes: list[str] = field(default_factory=list)


def _zero_category(buyer: Party, seller: Party, default: str) -> str:
    """Zero tax with an EU buyer VAT ID in another member state → reverse charge; otherwise the configured default."""
    if buyer.vat_id and buyer.country in EU_COUNTRIES and seller.country in EU_COUNTRIES and buyer.country != seller.country:
        return "AE"
    return default if default in ZERO_CATEGORIES else "E"


def _payment(seller_cfg: dict[str, str], payable: Decimal, reference: str | None) -> Payment:
    iban = _text(seller_cfg.get("iban"), 40)
    if payable > 0 and iban:
        return Payment(code="58", iban=iban.replace(" ", ""), bic=_text(seller_cfg.get("bic"), 11),
                       account_name=_text(seller_cfg.get("name"), 200), reference=reference)
    # Already settled online (card / wallet through the payment provider): UNTDID 4461 code 68.
    return Payment(code="68", reference=reference)


# --------------------------------------------------------------------------- Stripe


def _stripe_rate_index(invoice: dict[str, Any], line: dict[str, Any]) -> dict[str, Decimal]:
    index: dict[str, Decimal] = {}
    for rate in list(invoice.get("default_tax_rates") or []) + list(line.get("tax_rates") or []):
        if isinstance(rate, dict) and rate.get("id") and rate.get("percentage") is not None:
            index[str(rate["id"])] = _dec(rate["percentage"], "tax_rates.percentage")
    return index


def _stripe_line_taxes(line: dict[str, Any]) -> list[dict[str, Any]]:
    """Normalise basil (`taxes`) and pre-2025 (`tax_amounts`) shapes to {amount, taxable, inclusive, rate_ref, reason}."""
    out = []
    for t in line.get("taxes") or []:
        if not isinstance(t, dict):
            continue
        details = t.get("tax_rate_details") or {}
        ref = details.get("tax_rate") if isinstance(details, dict) else None
        out.append({"amount": t.get("amount"), "taxable": t.get("taxable_amount"),
                    "inclusive": t.get("tax_behavior") == "inclusive", "rate_ref": ref,
                    "reason": t.get("taxability_reason")})
    if not out:
        for t in line.get("tax_amounts") or []:
            if not isinstance(t, dict):
                continue
            out.append({"amount": t.get("amount"), "taxable": t.get("taxable_amount"), "inclusive": bool(t.get("inclusive")),
                        "rate_ref": t.get("tax_rate"), "reason": t.get("taxability_reason")})
    return out


def map_stripe_invoice(obj: dict[str, Any], seller_cfg: dict[str, str], *, zero_category: str = "E") -> Mapped:
    if obj.get("object") != "invoice":
        raise MappingError("data.object", "Event data is not a Stripe invoice object.")
    currency = _currency(obj.get("currency"))
    notes: list[str] = []
    cfg = dict(seller_cfg)
    if not cfg.get("name") and obj.get("account_name"):
        cfg["name"] = str(obj["account_name"])
        notes.append("Seller name taken from the Stripe account name.")
    if not cfg.get("country") and obj.get("account_country"):
        cfg["country"] = str(obj["account_country"])
    seller = seller_from_config(cfg)

    address = obj.get("customer_address") or {}
    tax_ids = [t for t in obj.get("customer_tax_ids") or [] if isinstance(t, dict)]
    vat_id = next((_text(t.get("value"), 30) for t in tax_ids if t.get("type") in ("eu_vat", "gb_vat", "ch_vat")), None)
    buyer_name = _text(obj.get("customer_name"), 200) or _text(obj.get("customer_email"), 200)
    buyer_country = _country(address.get("country") if isinstance(address, dict) else None)
    if not buyer_name:
        raise MappingError("customer_name", "The Stripe invoice has no customer name or email (BT-44).")
    if not buyer_country:
        raise MappingError("customer_address.country", "The Stripe invoice has no customer country (BT-55). "
                           "Collect the billing address in Stripe.")
    buyer = Party(name=buyer_name, country=buyer_country, street=_text(address.get("line1")),
                  street2=_text(address.get("line2")), city=_text(address.get("city")),
                  postcode=_text(address.get("postal_code"), 20), vat_id=vat_id,
                  email=_text(obj.get("customer_email"), 200), phone=_text(obj.get("customer_phone"), 40))

    raw_lines = ((obj.get("lines") or {}).get("data")) or []
    if not isinstance(raw_lines, list) or not raw_lines:
        raise MappingError("lines.data", "The Stripe invoice has no line items.")
    if len(raw_lines) > MAX_LINES:
        raise MappingError("lines.data", f"More than {MAX_LINES} line items.")
    if (obj.get("lines") or {}).get("has_more"):
        notes.append("Stripe paginated the line items (has_more); only the lines included in the event were mapped.")
    exempt = obj.get("customer_tax_exempt")
    lines: list[Line] = []
    derived = False
    for n, item in enumerate(raw_lines, start=1):
        if not isinstance(item, dict):
            raise MappingError(f"lines.data[{n}]", "Line item is not an object.")
        qty = _dec(item.get("quantity") if item.get("quantity") is not None else 1, f"lines.data[{n}].quantity")
        amount = _minor(item.get("amount"), currency, f"lines.data[{n}].amount")
        discounts = sum((_minor(d.get("amount"), currency, "discount_amounts") for d in item.get("discount_amounts") or []
                         if isinstance(d, dict)), ZERO)
        taxes = [t for t in _stripe_line_taxes(item) if _dec(t["amount"], "tax.amount") != 0 or t["reason"]]
        charged = [t for t in taxes if _dec(t["amount"], "tax.amount") != 0]
        if len(charged) > 1:
            raise MappingError(f"lines.data[{n}].taxes", "More than one tax is charged on one line; EN 16931 allows a "
                               "single VAT category and rate per line.")
        if charged:
            t = charged[0]
            tax = _minor(t["amount"], currency, "tax.amount")
            net = (_minor(t["taxable"], currency, "tax.taxable_amount") if t["taxable"] is not None
                   else (amount - discounts - (tax if t["inclusive"] else ZERO)))
            rates = _stripe_rate_index(obj, item)
            rate = rates.get(str(t["rate_ref"])) if t["rate_ref"] else None
            if rate is None:
                rate, derived = derive_rate(net, tax), True
            category = "S"
        else:
            tax = ZERO
            net = amount - discounts
            reason = next((t["reason"] for t in taxes if t["reason"]), None)
            category = (STRIPE_TAXABILITY.get(str(reason)) if reason else None) or (
                "AE" if exempt == "reverse" else "E" if exempt == "exempt" else _zero_category(buyer, seller, zero_category))
            rate = ZERO
        if net == 0 and amount == 0:
            continue
        if qty <= 0:
            qty = Decimal(1)
        if net < 0:
            qty = -abs(qty)
        name = _text(item.get("description"), 200) or f"Line {n}"
        lines.append(Line(id=str(len(lines) + 1), name=name, quantity=qty, net=net, category=category, rate=rate, tax=tax))
    if not lines:
        raise MappingError("lines.data", "Every Stripe line item is zero.")
    if derived:
        notes.append("A VAT rate was not expanded in the event; it was recovered from the line's taxable and tax amounts.")

    issue = _unix_date((obj.get("status_transitions") or {}).get("finalized_at")) or _unix_date(obj.get("created"))
    if issue is None:
        raise MappingError("created", "The Stripe invoice has no creation or finalization time.")
    number = _text(obj.get("number"), 60) or _text(obj.get("id"), 60)
    if not number:
        raise MappingError("number", "The Stripe invoice has no number (BT-1).")
    total = _minor(obj.get("total"), currency, "total")
    amount_due = _minor(obj.get("amount_due"), currency, "amount_due")
    buyer_ref = _meta(obj.get("metadata"), BUYER_REFERENCE_KEYS) or _meta(obj.get("custom_fields"), BUYER_REFERENCE_KEYS)
    if not buyer_ref:
        buyer_ref = number
        notes.append("No buyer reference (BT-10 / Leitweg-ID) in invoice metadata 'buyer_reference' or 'leitweg_id'; "
                     "the invoice number was used.")
    due = _unix_date(obj.get("due_date"))
    inv = Invoice(number=number, issue_date=issue, currency=currency, seller=seller, buyer=buyer, lines=lines,
                  payment=Payment(code="68"), buyer_reference=buyer_ref, due_date=due,
                  notes=[n for n in (_text(obj.get("description"), 500), _text(obj.get("footer"), 500)) if n])
    inv.prepaid = max(ZERO, inv.grand_total - amount_due) if amount_due <= inv.grand_total else ZERO
    inv.payment = _payment(cfg, inv.payable, number)
    if inv.payable > 0 and not due:
        inv.payment_terms = "Payable on receipt" if obj.get("collection_method") != "charge_automatically" \
            else "Charged automatically to the payment method on file"
    if inv.prepaid:
        notes.append(f"{money(inv.prepaid)} {currency} already settled (customer balance / payment) mapped to BT-113.")
    return Mapped(invoice=inv, source_total=total, notes=notes)


# --------------------------------------------------------------------------- WooCommerce


def map_woocommerce_order(order: dict[str, Any], seller_cfg: dict[str, str], *, invoice_prefix: str = "WC-",
                          zero_category: str = "E") -> Mapped:
    if not isinstance(order.get("id"), int) or not isinstance(order.get("line_items"), list):
        raise MappingError("order", "Payload is not a WooCommerce order (id / line_items missing).")
    currency = _currency(order.get("currency"))
    seller = seller_from_config(seller_cfg)
    notes: list[str] = []
    billing = order.get("billing") or {}
    person = " ".join(p for p in (_text(billing.get("first_name")), _text(billing.get("last_name"))) if p)
    buyer_name = _text(billing.get("company"), 200) or _text(person, 200) or _text(billing.get("email"), 200)
    buyer_country = _country(billing.get("country"))
    if not buyer_name:
        raise MappingError("billing", "The order has no billing name, company or email (BT-44).")
    if not buyer_country:
        raise MappingError("billing.country", "The order has no billing country (BT-55).")
    vat_id = _meta(order.get("meta_data"), WOO_VAT_KEYS)
    buyer = Party(name=buyer_name, country=buyer_country, street=_text(billing.get("address_1")),
                  street2=_text(billing.get("address_2")), city=_text(billing.get("city")),
                  postcode=_text(billing.get("postcode"), 20), vat_id=vat_id, email=_text(billing.get("email"), 200),
                  phone=_text(billing.get("phone"), 40),
                  contact_name=_text(person, 120) if billing.get("company") else None)

    rates: dict[int, dict[str, Any]] = {}
    for tl in order.get("tax_lines") or []:
        if isinstance(tl, dict) and isinstance(tl.get("rate_id"), int):
            rates[tl["rate_id"]] = tl
    derived = False

    def build(n: int, name: str, qty: Decimal, net: Decimal, tax: Decimal, taxes: Any, sku: str | None) -> Line | None:
        nonlocal derived
        if net == 0 and tax == 0:
            return None
        charged = [t for t in taxes or [] if isinstance(t, dict) and _dec(t.get("total"), "taxes.total") != 0]
        if len(charged) > 1:
            raise MappingError(f"line {n}", f"'{name}' carries more than one tax; EN 16931 allows one VAT rate per line.")
        if tax != 0:
            rate_line = rates.get(charged[0].get("id")) if charged else None
            if rate_line and rate_line.get("compound"):
                raise MappingError(f"line {n}", "Compound taxes cannot be expressed in EN 16931.")
            if rate_line and rate_line.get("rate_percent") not in (None, ""):
                rate = _dec(rate_line["rate_percent"], "tax_lines.rate_percent").normalize()
            else:
                rate, derived = derive_rate(net, tax), True
            category = "S"
        else:
            rate, category = ZERO, _zero_category(buyer, seller, zero_category)
        if qty == 0:
            qty = Decimal(1)
        qty = -abs(qty) if net < 0 else abs(qty)
        return Line(id="", name=name, quantity=qty, net=net, category=category, rate=rate, tax=tax, sku=sku)

    candidates: list[Line | None] = []
    for n, li in enumerate(order["line_items"], start=1):
        if not isinstance(li, dict):
            raise MappingError(f"line_items[{n}]", "Line item is not an object.")
        candidates.append(build(n, _text(li.get("name"), 200) or f"Item {n}", _dec(li.get("quantity") or 1, "quantity"),
                                _dec(li.get("total"), "line_items.total"), _dec(li.get("total_tax"), "line_items.total_tax"),
                                li.get("taxes"), _text(li.get("sku"), 60)))
    for n, sl in enumerate(order.get("shipping_lines") or [], start=1):
        if isinstance(sl, dict):
            candidates.append(build(1000 + n, f"Shipping: {_text(sl.get('method_title'), 150) or 'delivery'}", Decimal(1),
                                    _dec(sl.get("total"), "shipping_lines.total"),
                                    _dec(sl.get("total_tax"), "shipping_lines.total_tax"), sl.get("taxes"), None))
    for n, fl in enumerate(order.get("fee_lines") or [], start=1):
        if isinstance(fl, dict):
            candidates.append(build(2000 + n, _text(fl.get("name"), 200) or "Fee", Decimal(1),
                                    _dec(fl.get("total"), "fee_lines.total"), _dec(fl.get("total_tax"), "fee_lines.total_tax"),
                                    fl.get("taxes"), None))
    lines = [ln for ln in candidates if ln is not None]
    if not lines:
        raise MappingError("line_items", "The order has no non-zero line items.")
    if len(lines) > MAX_LINES:
        raise MappingError("line_items", f"More than {MAX_LINES} lines.")
    for i, ln in enumerate(lines, start=1):
        ln.id = str(i)
    if derived:
        notes.append("A tax line had no rate_percent; the VAT rate was recovered from the line's net and tax amounts.")

    number = f"{invoice_prefix}{_text(order.get('number'), 50) or order['id']}"
    issue = _iso_date(order.get("date_paid_gmt")) or _iso_date(order.get("date_paid")) \
        or _iso_date(order.get("date_created_gmt")) or _iso_date(order.get("date_created"))
    if issue is None:
        raise MappingError("date_created", "The order has no creation or payment date.")
    total = _dec(order.get("total"), "total")
    paid = bool(order.get("date_paid_gmt") or order.get("date_paid")) or order.get("status") in WOO_INVOICE_STATUSES
    buyer_ref = _meta(order.get("meta_data"), BUYER_REFERENCE_KEYS + tuple("_" + k for k in BUYER_REFERENCE_KEYS))
    order_ref = _text(order.get("number"), 50) or str(order["id"])
    if not buyer_ref:
        buyer_ref = order_ref
        notes.append("No buyer reference (BT-10 / Leitweg-ID) in order meta 'buyer_reference' or 'leitweg_id'; "
                     "the order number was used.")
    note = _text(order.get("customer_note"), 500)
    inv = Invoice(number=number, issue_date=issue, currency=currency, seller=seller, buyer=buyer, lines=lines,
                  payment=Payment(code="68"), buyer_reference=buyer_ref, order_reference=order_ref,
                  notes=[f"Customer note: {note}"] if note else [])
    inv.prepaid = inv.grand_total if paid else ZERO
    inv.payment = _payment(seller_cfg, inv.payable, _text(order.get("transaction_id"), 60) or number)
    if inv.payable > 0:
        inv.payment_terms = "Payable on receipt"
    method = _text(order.get("payment_method_title"), 100)
    if paid:
        notes.append(f"Order paid{f' via {method}' if method else ''}: grand total mapped to BT-113 (paid amount), "
                     "amount due 0.")
    return Mapped(invoice=inv, source_total=total, notes=notes)


# --------------------------------------------------------------------------- receipts


def new_receipt_id() -> str:
    return "rcpt_" + secrets.token_urlsafe(18)


def invoice_summary(inv: Invoice) -> dict[str, Any]:
    return {
        "number": inv.number, "issue_date": inv.issue_date.isoformat(),
        "due_date": inv.due_date.isoformat() if inv.due_date else None, "currency": inv.currency,
        "seller": {"name": inv.seller.name, "country": inv.seller.country, "vat_id": inv.seller.vat_id},
        "buyer": {"name": inv.buyer.name, "country": inv.buyer.country, "vat_id": inv.buyer.vat_id},
        "buyer_reference": inv.buyer_reference, "line_count": len(inv.lines),
        "vat_breakdown": [{"category": c, "rate": gen.num(r), "taxable_amount": money(g["base"]), "tax_amount": money(g["tax"])}
                          for (c, r), g in inv.breakdown().items()],
        "net_total": money(inv.line_total), "tax_total": money(inv.tax_total), "grand_total": money(inv.grand_total),
        "prepaid": money(inv.prepaid), "payable": money(inv.payable), "payment_means_code": inv.payment.code,
    }


def _issue_view(issue: dict[str, Any]) -> dict[str, Any]:
    return {k: issue.get(k) for k in ("rule_id", "severity", "message", "source", "xpath", "line", "url")}


def build_receipt(*, source: str, event_type: str, event_id: str, mapped: Mapped | None, fmt: str,
                  xml: bytes | None, result: dict[str, Any] | None, error: MappingError | None,
                  received_at: str, receipt_id: str | None, verdict_scope: str) -> dict[str, Any]:
    """Assemble the JSON compliance receipt (also what gets stored)."""
    syntax, customization, label = FORMATS[fmt]
    receipt: dict[str, Any] = {
        "receipt_id": receipt_id, "source": source, "event_type": event_type, "event_id": event_id,
        "received_at": received_at, "duplicate": False,
    }
    if error is not None or mapped is None or xml is None or result is None:
        receipt.update({
            "status": "mapping_failed", "valid": False,
            "mapping_error": {"field": error.field if error else "", "message": error.message if error else "Unknown"},
            "output": {"format": fmt, "label": label}, "invoice": None, "validation": None, "artifact": None,
        })
        receipt["verdict_scope"] = verdict_scope
        return receipt
    inv = mapped.invoice
    generated = inv.grand_total.quantize(CENT)
    reconciled = generated == mapped.source_total.quantize(CENT)
    official = result.get("official_validation") or {}
    receipt.update({
        "status": "valid" if result["valid"] else "invalid",
        "valid": bool(result["valid"]),
        "invoice": invoice_summary(inv),
        "output": {"format": fmt, "label": label, "syntax": syntax, "customization_id": customization,
                   "bytes": len(xml), "sha256": hashlib.sha256(xml).hexdigest()},
        "reconciliation": {"source_total": money(mapped.source_total), "generated_total": money(generated),
                           "matches": reconciled},
        "mapping_notes": mapped.notes + ([] if reconciled else [
            f"Source total {money(mapped.source_total)} differs from the generated grand total {money(generated)}: "
            "review before sending."]),
        "validation": {
            "valid": result["valid"], "score": result["score"], "status": result["status"],
            "profile": result.get("detected_profile"),
            "verdict_source": result.get("verdict_source"),
            "official": {k: official.get(k) for k in ("status", "scenario", "artefacts", "xsd_valid", "schematron_run",
                                                     "bundle_version", "errors", "warnings", "elapsed_ms")},
            "errors": [_issue_view(i) for i in result.get("errors", [])],
            "warnings": [_issue_view(i) for i in result.get("warnings", [])],
        },
        "artifact": None,
    })
    receipt["verdict_scope"] = verdict_scope
    return receipt


def receipt_json(receipt: dict[str, Any]) -> str:
    return json.dumps(receipt, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


# --------------------------------------------------------------------------- pipeline


def stripe_invoice(event: Any) -> dict[str, Any]:
    obj = ((event or {}).get("data") or {}).get("object") if isinstance(event, dict) else None
    if not isinstance(obj, dict):
        raise MappingError("data.object", "Event has no data.object.")
    return obj


def dedupe_key(source: str, payload: dict[str, Any]) -> str:
    """One receipt per source document: retries, replays and later status updates resolve to the same key."""
    if source == "stripe":
        try:
            return f"stripe:{stripe_invoice(payload).get('id') or payload.get('id')}"
        except MappingError:
            return f"stripe-event:{payload.get('id')}"
    return f"woocommerce:{payload.get('id')}"


def convert(source: str, payload: dict[str, Any], *, fmt: str, seller_cfg: dict[str, str], zero_category: str,
            verdict_scope: str, event_type: str, event_id: str, received_at: str,
            receipt_id: str | None) -> tuple[dict[str, Any], bytes | None]:
    """Map → render → validate with the official engine → receipt. Pure apart from the validator's own timing."""
    from app.validator import validate_document  # local import: validator never imports the bridge

    mapped: Mapped | None = None
    xml: bytes | None = None
    result: dict[str, Any] | None = None
    error: MappingError | None = None
    try:
        if source == "stripe":
            mapped = map_stripe_invoice(stripe_invoice(payload), seller_cfg, zero_category=zero_category)
        else:
            mapped = map_woocommerce_order(payload, seller_cfg, zero_category=zero_category)
        xml = gen.render(mapped.invoice, fmt)
        _status, result = validate_document(xml)
    except MappingError as exc:
        error = exc
    except ValueError as exc:  # Line invariants (zero quantity / sign mismatch) from the generator model
        error = MappingError("line_items", str(exc))
    receipt = build_receipt(source=source, event_type=event_type, event_id=event_id, mapped=mapped, fmt=fmt,
                            xml=xml if error is None else None, result=result, error=error,
                            received_at=received_at, receipt_id=receipt_id, verdict_scope=verdict_scope)
    return receipt, (xml if error is None else None)
