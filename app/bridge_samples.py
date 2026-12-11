"""SYNTHETIC EXAMPLE webhook payloads for the bridge dry-run and tests (no real customers, accounts or orders).

Shapes follow Stripe's `invoice.finalized` event (API version 2025-03-31.basil: line `taxes[]`, `pricing`, `parent`)
and WooCommerce REST v3 order objects as delivered by `order.created` / `order.updated` webhooks.
"""

from __future__ import annotations

import json
from typing import Any

STRIPE_INVOICE_FINALIZED: dict[str, Any] = {
    "id": "evt_SYNTHETIC0001",
    "object": "event",
    "api_version": "2025-03-31.basil",
    "created": 1796083200,
    "livemode": False,
    "type": "invoice.finalized",
    "data": {
        "object": {
            "id": "in_SYNTHETIC0001",
            "object": "invoice",
            "account_country": "DE",
            "account_name": "SYNTHETIC EXAMPLE Seller GmbH",
            "amount_due": 4568,
            "amount_paid": 0,
            "amount_remaining": 4568,
            "collection_method": "send_invoice",
            "created": 1796083100,
            "currency": "eur",
            "customer": "cus_SYNTHETIC0001",
            "customer_address": {"city": "Hamburg", "country": "DE", "line1": "Beispielweg 7", "line2": None,
                                 "postal_code": "20095", "state": None},
            "customer_email": "ap@buyer.example",
            "customer_name": "SYNTHETIC EXAMPLE Buyer AG",
            "customer_phone": None,
            "customer_tax_exempt": "none",
            "customer_tax_ids": [],
            "default_tax_rates": [],
            "description": None,
            "due_date": 1798675200,
            "footer": None,
            "metadata": {"leitweg_id": "991-01234-38"},
            "number": "SYN-2026-0001",
            "status": "open",
            "status_transitions": {"finalized_at": 1796083200, "paid_at": None},
            "subtotal": 3990,
            "subtotal_excluding_tax": 3990,
            "total": 4568,
            "total_excluding_tax": 3990,
            # 24.90 @ 19 % = 4.73 and 15.00 @ 7 % = 1.05 → total 45.68.
            "total_taxes": [
                {"amount": 473, "tax_behavior": "exclusive", "taxability_reason": "standard_rated",
                 "taxable_amount": 2490, "type": "tax_rate_details", "tax_rate_details": {"tax_rate": "txr_SYN19"}},
                {"amount": 105, "tax_behavior": "exclusive", "taxability_reason": "reduced_rated",
                 "taxable_amount": 1500, "type": "tax_rate_details", "tax_rate_details": {"tax_rate": "txr_SYN7"}},
            ],
            "lines": {
                "object": "list",
                "has_more": False,
                "data": [
                    {
                        "id": "il_SYNTHETIC0001", "object": "line_item", "amount": 2490, "currency": "eur",
                        "description": "Validation API — Pro plan (Dec 2026)", "discount_amounts": [], "quantity": 1,
                        "pricing": {"type": "price_details", "unit_amount_decimal": "2490",
                                    "price_details": {"price": "price_SYN", "product": "prod_SYN"}},
                        "taxes": [{"amount": 473, "tax_behavior": "exclusive", "taxability_reason": "standard_rated",
                                   "taxable_amount": 2490, "type": "tax_rate_details",
                                   "tax_rate_details": {"tax_rate": "txr_SYN19"}}],
                        "tax_rates": [{"id": "txr_SYN19", "object": "tax_rate", "percentage": 19.0,
                                       "display_name": "USt.", "inclusive": False, "country": "DE"}],
                    },
                    {
                        "id": "il_SYNTHETIC0002", "object": "line_item", "amount": 1500, "currency": "eur",
                        "description": "E-invoicing handbook (print)", "discount_amounts": [], "quantity": 3,
                        "pricing": {"type": "price_details", "unit_amount_decimal": "500",
                                    "price_details": {"price": "price_SYN2", "product": "prod_SYN2"}},
                        "taxes": [{"amount": 105, "tax_behavior": "exclusive", "taxability_reason": "reduced_rated",
                                   "taxable_amount": 1500, "type": "tax_rate_details",
                                   "tax_rate_details": {"tax_rate": "txr_SYN7"}}],
                        "tax_rates": [{"id": "txr_SYN7", "object": "tax_rate", "percentage": 7.0,
                                       "display_name": "USt. ermäßigt", "inclusive": False, "country": "DE"}],
                    },
                ],
            },
        }
    },
}
WOOCOMMERCE_ORDER: dict[str, Any] = {
    "id": 4711,
    "parent_id": 0,
    "number": "4711",
    "order_key": "wc_order_SYNTHETIC",
    "created_via": "checkout",
    "version": "9.4.0",
    "status": "processing",
    "currency": "EUR",
    "date_created": "2026-12-10T14:05:00",
    "date_created_gmt": "2026-12-10T13:05:00",
    "date_modified_gmt": "2026-12-10T13:06:10",
    "date_paid": "2026-12-10T14:06:02",
    "date_paid_gmt": "2026-12-10T13:06:02",
    "discount_total": "5.00",
    "discount_tax": "0.95",
    "shipping_total": "4.90",
    "shipping_tax": "0.93",
    "cart_tax": "6.60",
    "total": "57.03",  # 29.00 + 15.60 + 4.90 net, 5.51 + 1.09 + 0.93 VAT
    "total_tax": "7.53",
    "prices_include_tax": False,
    "customer_id": 12,
    "customer_note": "",
    "billing": {
        "first_name": "Erika", "last_name": "Example", "company": "SYNTHETIC EXAMPLE Buyer GmbH",
        "address_1": "Beispielallee 3", "address_2": "", "city": "Köln", "state": "", "postcode": "50667",
        "country": "DE", "email": "buyer@buyer.example", "phone": "+49 221 000000",
    },
    "shipping": {"first_name": "Erika", "last_name": "Example", "company": "", "address_1": "Beispielallee 3",
                 "address_2": "", "city": "Köln", "state": "", "postcode": "50667", "country": "DE"},
    "payment_method": "stripe",
    "payment_method_title": "Credit card",
    "transaction_id": "pi_SYNTHETIC0001",
    "line_items": [
        {"id": 31, "name": "Desk lamp", "product_id": 101, "variation_id": 0, "quantity": 2, "tax_class": "",
         "subtotal": "34.00", "subtotal_tax": "6.46", "total": "29.00", "total_tax": "5.51",
         "taxes": [{"id": 1, "total": "5.51", "subtotal": "6.46"}], "sku": "LAMP-01", "price": 14.5},
        {"id": 32, "name": "Paperback: Invoicing basics", "product_id": 102, "variation_id": 0, "quantity": 1,
         "tax_class": "reduced-rate", "subtotal": "15.60", "subtotal_tax": "1.09", "total": "15.60", "total_tax": "1.09",
         "taxes": [{"id": 2, "total": "1.09", "subtotal": "1.09"}], "sku": "BOOK-02", "price": 15.6},
    ],
    "tax_lines": [
        {"id": 51, "rate_code": "DE-MWST-1", "rate_id": 1, "label": "MwSt.", "compound": False, "tax_total": "5.51",
         "shipping_tax_total": "0.93", "rate_percent": 19},
        {"id": 52, "rate_code": "DE-MWST-ERM-2", "rate_id": 2, "label": "MwSt. ermäßigt", "compound": False,
         "tax_total": "1.09", "shipping_tax_total": "0.00", "rate_percent": 7},
    ],
    "shipping_lines": [
        {"id": 61, "method_title": "DHL Paket", "method_id": "flat_rate", "total": "4.90", "total_tax": "0.93",
         "taxes": [{"id": 1, "total": "0.93", "subtotal": ""}]},
    ],
    "fee_lines": [],
    "coupon_lines": [{"id": 71, "code": "welcome5", "discount": "5.00", "discount_tax": "0.95"}],
    "meta_data": [{"id": 900, "key": "_billing_vat_id", "value": ""}],
}

SAMPLES = {
    "stripe": {"label": "Stripe · invoice.finalized", "event": "invoice.finalized", "payload": STRIPE_INVOICE_FINALIZED},
    "woocommerce": {"label": "WooCommerce · order.updated (processing)", "event": "order.updated", "payload": WOOCOMMERCE_ORDER},
}


def sample_json(source: str) -> str:
    return json.dumps(SAMPLES[source]["payload"], indent=2, ensure_ascii=False)
