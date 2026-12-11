"""Webhook bridge: HMAC verification, deterministic EN 16931 generation, official validation, receipts & artifacts."""

from __future__ import annotations

import copy
import hashlib
import json
import time
from datetime import date
from decimal import Decimal

import pytest
from lxml import etree

from app import bridge
from app.api_keys import create_key
from app.bridge_samples import STRIPE_INVOICE_FINALIZED, WOOCOMMERCE_ORDER
from app.config import Settings
from app.einvoice_gen import FORMATS, Invoice, Line, Party, Payment, render
from app.validator import validate_document

STRIPE_SECRET = "whsec_pytest_only_not_a_real_secret"
WOO_SECRET = "wc_pytest_only_not_a_real_secret"
SELLER = tuple(bridge.DEMO_SELLER.items())
STRIPE_URL = "/api/v1/webhooks/stripe"
WOO_URL = "/api/v1/webhooks/woocommerce"


@pytest.fixture
def bridge_client(make_client):
    return make_client(stripe_webhook_secret=STRIPE_SECRET, woocommerce_webhook_secret=WOO_SECRET, bridge_seller=SELLER)


def stripe_body(event: dict | None = None) -> bytes:
    return json.dumps(event or STRIPE_INVOICE_FINALIZED).encode()


def post_stripe(client, body: bytes, *, secret: str = STRIPE_SECRET, timestamp: int | None = None, fmt: str | None = None):
    url = STRIPE_URL + (f"?format={fmt}" if fmt else "")
    return client.post(url, content=body, headers={"Content-Type": "application/json",
                                                   "Stripe-Signature": bridge.stripe_header(secret, body, timestamp)})


def post_woo(client, order: dict | None = None, *, secret: str = WOO_SECRET, topic: str = "order.updated",
             delivery: str = "d-1", fmt: str | None = None, body: bytes | None = None):
    raw = body if body is not None else json.dumps(order or WOOCOMMERCE_ORDER).encode()
    url = WOO_URL + (f"?format={fmt}" if fmt else "")
    return client.post(url, content=raw, headers={
        "Content-Type": "application/json", "X-WC-Webhook-Topic": topic, "X-WC-Webhook-Delivery-ID": delivery,
        "X-WC-Webhook-Signature": bridge.woocommerce_signature(secret, raw)})


def codes(issues) -> list[str]:
    return [i["rule_id"] for i in issues]


# --------------------------------------------------------------------------- signature primitives


class TestStripeSignature:
    body = b'{"id":"evt_1","object":"event"}'

    def test_valid_signature_returns_timestamp(self):
        now = 1_800_000_000
        header = bridge.stripe_header(STRIPE_SECRET, self.body, now)
        assert bridge.verify_stripe(STRIPE_SECRET, header, self.body, now=now + 10) == now

    def test_known_vector(self):
        # Independent computation: HMAC-SHA256(key=secret, msg="<t>.<body>") hex.
        import hmac as _hmac
        expected = _hmac.new(STRIPE_SECRET.encode(), b"1800000000." + self.body, hashlib.sha256).hexdigest()
        assert bridge.stripe_header(STRIPE_SECRET, self.body, 1_800_000_000) == f"t=1800000000,v1={expected}"

    @pytest.mark.parametrize("mutate", ["secret", "body", "sig"])
    def test_any_mismatch_is_rejected(self, mutate):
        now = 1_800_000_000
        header = bridge.stripe_header("whsec_other" if mutate == "secret" else STRIPE_SECRET, self.body, now)
        body = self.body + b" " if mutate == "body" else self.body
        if mutate == "sig":
            header = header[:-1] + ("0" if header[-1] != "0" else "1")
        with pytest.raises(bridge.SignatureError):
            bridge.verify_stripe(STRIPE_SECRET, header, body, now=now)

    @pytest.mark.parametrize("skew", [-301, 301, 86_400])
    def test_timestamp_outside_tolerance_is_a_replay(self, skew):
        now = 1_800_000_000
        header = bridge.stripe_header(STRIPE_SECRET, self.body, now)
        with pytest.raises(bridge.SignatureError, match="tolerance"):
            bridge.verify_stripe(STRIPE_SECRET, header, self.body, now=now + skew)

    def test_secret_roll_any_v1_may_match(self):
        now = 1_800_000_000
        good = bridge.stripe_signature(STRIPE_SECRET, now, self.body)
        header = f"t={now},v1={'0' * 64},v1={good},v0=legacy"
        assert bridge.verify_stripe(STRIPE_SECRET, header, self.body, now=now) == now

    @pytest.mark.parametrize("header", [None, "", "garbage", "t=abc,v1=00", "t=1800000000", "v1=" + "a" * 64])
    def test_missing_or_malformed_header(self, header):
        with pytest.raises(bridge.SignatureError):
            bridge.verify_stripe(STRIPE_SECRET, header, self.body, now=1_800_000_000)


class TestWooSignature:
    def test_valid_and_invalid(self):
        body = b'{"id":1}'
        sig = bridge.woocommerce_signature(WOO_SECRET, body)
        bridge.verify_woocommerce(WOO_SECRET, sig, body)
        for bad_sig, bad_body in ((sig, body + b"\n"), (bridge.woocommerce_signature("x", body), body), (None, body), ("", body)):
            with pytest.raises(bridge.SignatureError):
                bridge.verify_woocommerce(WOO_SECRET, bad_sig, bad_body)

    def test_ping_detection(self):
        assert bridge.is_woocommerce_ping(b"webhook_id=42")
        assert not bridge.is_woocommerce_ping(b"webhook_id=42&x=1")
        assert not bridge.is_woocommerce_ping(b'{"id": 42}')


# --------------------------------------------------------------------------- Stripe endpoint


class TestStripeEndpoint:
    def test_not_configured_is_503(self, client):
        body = stripe_body()
        response = post_stripe(client, body)
        assert response.status_code == 503
        assert "not configured" in response.json()["detail"]

    def test_round_trip_generates_officially_valid_xrechnung(self, bridge_client):
        response = post_stripe(bridge_client, stripe_body())
        assert response.status_code == 200, response.text
        receipt = response.json()
        assert receipt["status"] == "valid" and receipt["valid"] is True
        assert receipt["source"] == "stripe" and receipt["event_type"] == "invoice.finalized"
        assert receipt["event_id"] == "evt_SYNTHETIC0001" and receipt["duplicate"] is False
        assert receipt["output"]["format"] == "xrechnung-ubl"
        assert receipt["output"]["customization_id"].endswith("xrechnung_3.0")
        assert receipt["reconciliation"] == {"source_total": "45.68", "generated_total": "45.68", "matches": True}
        inv = receipt["invoice"]
        assert inv["number"] == "SYN-2026-0001" and inv["issue_date"] == "2026-12-01"
        assert inv["buyer_reference"] == "991-01234-38"
        assert inv["vat_breakdown"] == [
            {"category": "S", "rate": "19", "taxable_amount": "24.90", "tax_amount": "4.73"},
            {"category": "S", "rate": "7", "taxable_amount": "15.00", "tax_amount": "1.05"},
        ]
        assert inv["payable"] == "45.68" and inv["payment_means_code"] == "58"
        official = receipt["validation"]["official"]
        assert official["status"] == "passed" and official["schematron_run"] is True
        assert official["scenario"] == "EN16931 XRechnung (UBL Invoice)"
        assert receipt["validation"]["errors"] == [] and receipt["validation"]["warnings"] == []
        assert receipt["artifact"]["id"] == receipt["receipt_id"]
        assert receipt["artifact"]["download_url"].endswith(f"/api/v1/webhooks/artifacts/{receipt['receipt_id']}")
        assert "Verify independently" in receipt["verdict_scope"]
        assert bridge_client.app.state.db.bridge_count() == 1

    @pytest.mark.parametrize("fmt,root", [("facturx-cii", "CrossIndustryInvoice"), ("en16931-ubl", "Invoice")])
    def test_format_override(self, bridge_client, fmt, root):
        receipt = post_stripe(bridge_client, stripe_body(), fmt=fmt).json()
        assert receipt["status"] == "valid", receipt["validation"]
        assert receipt["output"]["format"] == fmt
        raw, _ = create_key(bridge_client.app.state.db, label="fmt")
        xml = bridge_client.get(f"/api/v1/webhooks/artifacts/{receipt['receipt_id']}", headers={"X-API-Key": raw}).content
        assert etree.QName(etree.fromstring(xml)).localname == root

    def test_unknown_format_is_422(self, bridge_client):
        assert post_stripe(bridge_client, stripe_body(), fmt="pdf").status_code == 422

    @pytest.mark.parametrize("variant", ["wrong-secret", "tampered", "missing"])
    def test_bad_signature_is_rejected_and_nothing_stored(self, bridge_client, variant):
        body = stripe_body()
        if variant == "missing":
            response = bridge_client.post(STRIPE_URL, content=body, headers={"Content-Type": "application/json"})
        elif variant == "tampered":
            header = bridge.stripe_header(STRIPE_SECRET, body)
            response = bridge_client.post(STRIPE_URL, content=body.replace(b"4568", b"1"),
                                          headers={"Stripe-Signature": header})
        else:
            response = post_stripe(bridge_client, body, secret="whsec_attacker")
        assert response.status_code == 400
        assert bridge_client.app.state.db.bridge_count() == 0

    def test_replayed_old_delivery_is_refused(self, bridge_client):
        response = post_stripe(bridge_client, stripe_body(), timestamp=int(time.time()) - 3600)
        assert response.status_code == 400 and "replay" in response.json()["detail"]

    def test_retry_returns_the_original_receipt(self, bridge_client):
        first = post_stripe(bridge_client, stripe_body()).json()
        second = post_stripe(bridge_client, stripe_body()).json()
        assert second["duplicate"] is True and second["receipt_id"] == first["receipt_id"]
        assert second["output"]["sha256"] == first["output"]["sha256"]
        assert bridge_client.app.state.db.bridge_count() == 1

    def test_other_event_types_are_acknowledged_and_ignored(self, bridge_client):
        event = {**STRIPE_INVOICE_FINALIZED, "type": "invoice.paid"}
        response = post_stripe(bridge_client, stripe_body(event))
        assert response.status_code == 200 and response.json()["ignored"] is True
        assert bridge_client.app.state.db.bridge_count() == 0

    def test_non_event_body_is_400(self, bridge_client):
        assert post_stripe(bridge_client, b'["not", "an", "event"]').status_code == 400

    def test_mapping_failure_is_receipted_without_artifact(self, bridge_client):
        event = copy.deepcopy(STRIPE_INVOICE_FINALIZED)
        event["data"]["object"]["customer_address"] = None
        receipt = post_stripe(bridge_client, stripe_body(event)).json()
        assert receipt["status"] == "mapping_failed" and receipt["artifact"] is None
        assert receipt["mapping_error"]["field"] == "customer_address.country"
        # A corrected re-delivery of the same invoice replaces the failed attempt.
        fixed = post_stripe(bridge_client, stripe_body()).json()
        assert fixed["status"] == "valid" and fixed["duplicate"] is False
        assert bridge_client.app.state.db.bridge_count() == 1


# --------------------------------------------------------------------------- WooCommerce endpoint


class TestWooEndpoint:
    def test_not_configured_is_503(self, client):
        assert post_woo(client).status_code == 503

    def test_round_trip_generates_officially_valid_invoice(self, bridge_client):
        response = post_woo(bridge_client, fmt="facturx-cii")
        assert response.status_code == 200, response.text
        receipt = response.json()
        assert receipt["status"] == "valid", receipt["validation"]
        assert receipt["event_id"] == "d-1" and receipt["event_type"] == "order.updated"
        inv = receipt["invoice"]
        assert inv["number"] == "WC-4711" and inv["issue_date"] == "2026-12-10"
        assert inv["line_count"] == 3  # two items + shipping
        assert inv["net_total"] == "49.50" and inv["tax_total"] == "7.53" and inv["grand_total"] == "57.03"
        assert inv["prepaid"] == "57.03" and inv["payable"] == "0.00" and inv["payment_means_code"] == "68"
        assert inv["vat_breakdown"] == [
            {"category": "S", "rate": "19", "taxable_amount": "33.90", "tax_amount": "6.44"},
            {"category": "S", "rate": "7", "taxable_amount": "15.60", "tax_amount": "1.09"},
        ]
        assert receipt["reconciliation"]["matches"] is True
        assert receipt["validation"]["official"]["scenario"] == "EN16931 (CII)"
        assert receipt["validation"]["errors"] == []

    def test_ping_without_signature_is_acknowledged(self, bridge_client):
        response = bridge_client.post(WOO_URL, content=b"webhook_id=17",
                                      headers={"Content-Type": "application/x-www-form-urlencoded"})
        assert response.status_code == 200 and response.json()["ping"] is True
        assert bridge_client.app.state.db.bridge_count() == 0

    def test_bad_signature_is_rejected(self, bridge_client):
        raw = json.dumps(WOOCOMMERCE_ORDER).encode()
        response = bridge_client.post(WOO_URL, content=raw, headers={
            "X-WC-Webhook-Signature": bridge.woocommerce_signature(WOO_SECRET, raw + b" ")})
        assert response.status_code == 400
        assert post_woo(bridge_client, secret="nope").status_code == 400
        assert bridge_client.app.state.db.bridge_count() == 0

    @pytest.mark.parametrize("status", ["pending", "on-hold", "cancelled", "refunded", "failed"])
    def test_unpaid_statuses_are_ignored(self, bridge_client, status):
        response = post_woo(bridge_client, {**WOOCOMMERCE_ORDER, "status": status})
        assert response.status_code == 200 and response.json()["ignored"] is True

    def test_non_order_topic_is_ignored(self, bridge_client):
        response = post_woo(bridge_client, topic="product.updated")
        assert response.json()["ignored"] is True

    def test_replay_and_status_updates_resolve_to_one_receipt(self, bridge_client):
        first = post_woo(bridge_client, delivery="d-1").json()
        replay = post_woo(bridge_client, delivery="d-1").json()
        completed = post_woo(bridge_client, {**WOOCOMMERCE_ORDER, "status": "completed"}, delivery="d-2").json()
        assert replay["duplicate"] is True and completed["duplicate"] is True
        assert replay["receipt_id"] == completed["receipt_id"] == first["receipt_id"]
        assert bridge_client.app.state.db.bridge_count() == 1

    def test_compound_tax_fails_mapping(self, bridge_client):
        order = copy.deepcopy(WOOCOMMERCE_ORDER)
        order["tax_lines"][0]["compound"] = True
        receipt = post_woo(bridge_client, order).json()
        assert receipt["status"] == "mapping_failed" and "Compound" in receipt["mapping_error"]["message"]


# --------------------------------------------------------------------------- artifacts & receipts (auth-gated)


class TestArtifacts:
    def test_download_requires_a_pro_key(self, bridge_client):
        receipt = post_stripe(bridge_client, stripe_body()).json()
        url = f"/api/v1/webhooks/artifacts/{receipt['receipt_id']}"
        assert bridge_client.get(url).status_code == 401
        assert bridge_client.get(url, headers={"X-API-Key": "eis_" + "x" * 43}).status_code == 401
        assert bridge_client.get(f"/api/v1/webhooks/receipts/{receipt['receipt_id']}").status_code == 401

    def test_download_round_trips_through_the_validator(self, bridge_client):
        receipt = post_stripe(bridge_client, stripe_body()).json()
        raw, _ = create_key(bridge_client.app.state.db, label="bridge owner")
        response = bridge_client.get(f"/api/v1/webhooks/artifacts/{receipt['receipt_id']}", headers={"X-API-Key": raw})
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("application/xml")
        assert response.headers["cache-control"] == "no-store"
        assert 'filename="SYN-2026-0001-xrechnung-ubl.xml"' in response.headers["content-disposition"]
        xml = response.content
        assert hashlib.sha256(xml).hexdigest() == receipt["output"]["sha256"] == response.headers["x-content-sha256"]
        assert len(xml) == receipt["output"]["bytes"]
        # Independent re-validation through the public API.
        check = bridge_client.post("/api/v1/validate", content=xml, headers={"Content-Type": "application/xml"}).json()
        assert check["valid"] is True and check["errors"] == []
        assert check["official_validation"]["status"] == "passed"
        stored = bridge_client.get(f"/api/v1/webhooks/receipts/{receipt['receipt_id']}", headers={"X-API-Key": raw})
        assert stored.status_code == 200 and stored.json()["output"]["sha256"] == receipt["output"]["sha256"]

    def test_owner_prefix_restricts_downloads(self, make_client):
        client = make_client(stripe_webhook_secret=STRIPE_SECRET, bridge_seller=SELLER)
        owner_raw, owner = create_key(client.app.state.db, label="owner")
        other_raw, _ = create_key(client.app.state.db, label="other")
        client.app.state.settings  # settings are frozen; build a restricted app sharing nothing
        restricted = make_client(stripe_webhook_secret=STRIPE_SECRET, bridge_seller=SELLER,
                                 bridge_owner_key_prefix=owner.key_prefix)
        db = restricted.app.state.db
        from app.api_keys import store_key
        store_key(db, owner_raw, label="owner")
        store_key(db, other_raw, label="other")
        receipt = post_stripe(restricted, stripe_body()).json()
        url = f"/api/v1/webhooks/artifacts/{receipt['receipt_id']}"
        assert restricted.get(url, headers={"X-API-Key": other_raw}).status_code == 401
        assert restricted.get(url, headers={"X-API-Key": owner_raw}).status_code == 200

    def test_unknown_artifact_is_404(self, bridge_client):
        raw, _ = create_key(bridge_client.app.state.db, label="x")
        assert bridge_client.get("/api/v1/webhooks/artifacts/rcpt_missing", headers={"X-API-Key": raw}).status_code == 404

    def test_mapping_failure_has_no_artifact(self, bridge_client):
        event = copy.deepcopy(STRIPE_INVOICE_FINALIZED)
        event["data"]["object"]["lines"]["data"] = []
        receipt = post_stripe(bridge_client, stripe_body(event)).json()
        raw, _ = create_key(bridge_client.app.state.db, label="x")
        assert bridge_client.get(f"/api/v1/webhooks/artifacts/{receipt['receipt_id']}",
                                 headers={"X-API-Key": raw}).status_code == 404


class TestRetention:
    def test_max_receipts_bound(self, make_client):
        client = make_client(stripe_webhook_secret=STRIPE_SECRET, bridge_seller=SELLER, bridge_retention_max=10)
        for n in range(13):
            event = copy.deepcopy(STRIPE_INVOICE_FINALIZED)
            event["id"] = f"evt_{n}"
            event["data"]["object"]["id"] = f"in_{n}"
            assert post_stripe(client, stripe_body(event)).json()["status"] == "valid"
        assert client.app.state.db.bridge_count() == 10

    def test_age_bound(self, bridge_client):
        db = bridge_client.app.state.db
        db.bridge_store(receipt_id="rcpt_old", source="stripe", dedupe_key="stripe:old", event_id="", status="valid",
                        output_format="xrechnung-ubl", created_at="2020-01-01T00:00:00+00:00", receipt_json="{}",
                        xml=b"<x/>", retention_days=30, retention_max=1000)
        assert db.bridge_get("rcpt_old") is None  # already outside the window when stored
        post_stripe(bridge_client, stripe_body())
        assert db.bridge_count() == 1


# --------------------------------------------------------------------------- mapping & generation


class TestMapping:
    @pytest.mark.parametrize("base,tax,rate", [
        ("29.97", "5.69", "19"), ("15.00", "1.05", "7"), ("10.00", "0.55", "5.5"), ("100.00", "21.00", "21"),
        ("3.33", "0.80", "24"), ("8.40", "0.69", "8.2"), ("0", "0", "0"),
    ])
    def test_derive_rate(self, base, tax, rate):
        assert bridge.derive_rate(Decimal(base), Decimal(tax)) == Decimal(rate)

    def test_generation_is_deterministic(self):
        kwargs = dict(fmt="xrechnung-ubl", seller_cfg=bridge.DEMO_SELLER, zero_category="E", verdict_scope="",
                      event_type="invoice.finalized", event_id="e", received_at="2026-12-11T00:00:00+00:00", receipt_id=None)
        _r1, xml1 = bridge.convert("stripe", copy.deepcopy(STRIPE_INVOICE_FINALIZED), **kwargs)
        _r2, xml2 = bridge.convert("stripe", copy.deepcopy(STRIPE_INVOICE_FINALIZED), **kwargs)
        assert xml1 == xml2 and xml1.startswith(b"<?xml version='1.0' encoding='UTF-8'?>")

    def _stripe_obj(self, **changes):
        obj = copy.deepcopy(STRIPE_INVOICE_FINALIZED["data"]["object"])
        obj.update(changes)
        return obj

    def _valid(self, inv: Invoice, fmt: str = "xrechnung-ubl") -> dict:
        _status, result = validate_document(render(inv, fmt))
        return result

    def test_legacy_tax_amounts_shape(self):
        obj = self._stripe_obj()
        for line in obj["lines"]["data"]:
            t = line.pop("taxes")[0]
            line["tax_amounts"] = [{"amount": t["amount"], "inclusive": False, "taxable_amount": t["taxable_amount"],
                                    "tax_rate": t["tax_rate_details"]["tax_rate"]}]
        mapped = bridge.map_stripe_invoice(obj, bridge.DEMO_SELLER)
        assert [str(ln.rate) for ln in mapped.invoice.lines] == ["19.0", "7.0"]
        assert self._valid(mapped.invoice)["valid"] is True

    def test_inclusive_tax_uses_taxable_amount_as_net(self):
        obj = self._stripe_obj()
        line = obj["lines"]["data"][0]
        line["amount"] = 2963  # 24.90 net + 4.73 VAT, price shown tax-inclusive
        line["taxes"][0]["tax_behavior"] = "inclusive"
        mapped = bridge.map_stripe_invoice(obj, bridge.DEMO_SELLER)
        assert mapped.invoice.lines[0].net == Decimal("24.90")
        assert mapped.invoice.grand_total == Decimal("45.68")

    def test_reverse_charge_customer(self):
        obj = self._stripe_obj(customer_tax_exempt="reverse",
                               customer_tax_ids=[{"type": "eu_vat", "value": "FR40303265045"}],
                               customer_address={"line1": "1 rue Exemple", "city": "Paris", "postal_code": "75001", "country": "FR"},
                               amount_due=3990, total=3990)
        for line in obj["lines"]["data"]:
            line["taxes"] = [{"amount": 0, "taxable_amount": line["amount"], "tax_behavior": "exclusive",
                              "taxability_reason": "reverse_charge", "tax_rate_details": {"tax_rate": "txr_rc"}}]
        mapped = bridge.map_stripe_invoice(obj, bridge.DEMO_SELLER)
        assert {ln.category for ln in mapped.invoice.lines} == {"AE"}
        for fmt in FORMATS:
            result = self._valid(mapped.invoice, fmt)
            assert result["valid"] is True, (fmt, result["errors"])

    def test_two_taxes_on_one_line_fail(self):
        obj = self._stripe_obj()
        line = obj["lines"]["data"][0]
        line["taxes"].append({**line["taxes"][0], "amount": 50})
        with pytest.raises(bridge.MappingError, match="More than one tax"):
            bridge.map_stripe_invoice(obj, bridge.DEMO_SELLER)

    def test_zero_decimal_currency(self):
        obj = self._stripe_obj(currency="jpy", total=1100, amount_due=1100)
        obj["lines"]["data"] = [{"amount": 1000, "quantity": 1, "description": "Plan",
                                 "taxes": [{"amount": 100, "taxable_amount": 1000, "tax_behavior": "exclusive",
                                            "tax_rate_details": {"tax_rate": "txr_jp"}}]}]
        mapped = bridge.map_stripe_invoice(obj, bridge.DEMO_SELLER)
        assert mapped.invoice.grand_total == Decimal("1100") and mapped.invoice.lines[0].rate == Decimal("10")
        assert self._valid(mapped.invoice, "en16931-ubl")["valid"] is True

    def test_credit_line_with_negative_amount(self):
        obj = self._stripe_obj(total=4568 - 595, amount_due=4568 - 595)
        obj["lines"]["data"].append({"amount": -500, "quantity": 1, "description": "Goodwill credit",
                                     "taxes": [{"amount": -95, "taxable_amount": -500, "tax_behavior": "exclusive",
                                                "tax_rate_details": {"tax_rate": "txr_SYN19"}}],
                                     "tax_rates": [{"id": "txr_SYN19", "percentage": 19}]})
        mapped = bridge.map_stripe_invoice(obj, bridge.DEMO_SELLER)
        credit = mapped.invoice.lines[-1]
        assert credit.quantity == Decimal("-1") and credit.net == Decimal("-5.00")
        for fmt in FORMATS:
            assert self._valid(mapped.invoice, fmt)["valid"] is True

    def test_customer_balance_maps_to_prepaid(self):
        obj = self._stripe_obj(amount_due=4068)  # 5.00 paid from customer credit balance
        mapped = bridge.map_stripe_invoice(obj, bridge.DEMO_SELLER)
        assert mapped.invoice.prepaid == Decimal("5.00") and mapped.invoice.payable == Decimal("40.68")
        assert self._valid(mapped.invoice)["valid"] is True

    def test_missing_seller_config_fails(self):
        obj = self._stripe_obj(account_name=None, account_country=None)
        with pytest.raises(bridge.MappingError, match="Seller"):
            bridge.map_stripe_invoice(obj, {})

    def test_woocommerce_unpaid_order_with_iban_is_credit_transfer(self):
        order = {**copy.deepcopy(WOOCOMMERCE_ORDER), "status": "on-hold", "date_paid": None, "date_paid_gmt": None}
        mapped = bridge.map_woocommerce_order(order, bridge.DEMO_SELLER)
        inv = mapped.invoice
        assert inv.payable == Decimal("57.03") and inv.payment.code == "58" and inv.payment.iban
        assert inv.payment_terms == "Payable on receipt"
        for fmt in FORMATS:
            assert self._valid(inv, fmt)["valid"] is True

    def test_woocommerce_negative_fee_and_vat_id(self):
        order = copy.deepcopy(WOOCOMMERCE_ORDER)
        order["fee_lines"] = [{"name": "Loyalty discount", "total": "-2.00", "total_tax": "-0.38",
                               "taxes": [{"id": 1, "total": "-0.38"}]}]
        order["total"] = "54.65"
        order["meta_data"] = [{"key": "_billing_vat_id", "value": "DE136695976"}]
        mapped = bridge.map_woocommerce_order(order, bridge.DEMO_SELLER)
        fee = mapped.invoice.lines[-1]
        assert fee.quantity == Decimal("-1") and fee.net == Decimal("-2.00")
        assert mapped.invoice.buyer.vat_id == "DE136695976"
        assert mapped.invoice.grand_total == Decimal("54.65")
        assert self._valid(mapped.invoice, "facturx-cii")["valid"] is True

    def test_woocommerce_intra_eu_zero_vat_is_reverse_charge(self):
        order = copy.deepcopy(WOOCOMMERCE_ORDER)
        order["billing"] = {**order["billing"], "country": "AT", "city": "Wien", "postcode": "1010"}
        order["meta_data"] = [{"key": "_billing_vat_id", "value": "ATU13585627"}]
        for key in ("line_items", "shipping_lines"):
            for line in order[key]:
                line["total_tax"], line["taxes"] = "0.00", []
        order["tax_lines"], order["total"] = [], "49.50"
        mapped = bridge.map_woocommerce_order(order, bridge.DEMO_SELLER)
        assert {ln.category for ln in mapped.invoice.lines} == {"AE"}
        assert self._valid(mapped.invoice)["valid"] is True

    def test_generator_rejects_inconsistent_lines(self):
        with pytest.raises(ValueError):
            Line(id="1", name="x", quantity=Decimal("1"), net=Decimal("-1"), category="S", rate=Decimal("19"), tax=Decimal("0"))
        with pytest.raises(ValueError):
            Line(id="1", name="x", quantity=Decimal("0"), net=Decimal("1"), category="S", rate=Decimal("19"), tax=Decimal("0"))

    def test_generator_escapes_hostile_text(self):
        inv = Invoice(number="<&>", issue_date=date(2026, 1, 1), currency="EUR",
                      seller=Party(name='Seller "&" <x>', country="DE", city="B", postcode="1", street="s",
                                   vat_id="DE136695976", email="a@b.example", phone="1", contact_name="c"),
                      buyer=Party(name="]]><!ENTITY x SYSTEM 'file:///etc/passwd'>", country="DE", city="B", postcode="1",
                                  street="s", email="b@b.example"),
                      lines=[Line(id="1", name="&xxe;", quantity=Decimal(1), net=Decimal("1.00"), category="S",
                                  rate=Decimal("19"), tax=Decimal("0.19"))],
                      payment=Payment(code="68"), buyer_reference="r", prepaid=Decimal("1.19"))
        xml = render(inv, "xrechnung-ubl")
        assert b"<!ENTITY" not in xml and b"&amp;xxe;" in xml
        result = self._valid(inv)
        assert result["valid"] is True


# --------------------------------------------------------------------------- dry run, docs page, health, limits


class TestDryRunAndDocs:
    @pytest.mark.parametrize("source,payload", [("stripe", STRIPE_INVOICE_FINALIZED), ("woocommerce", WOOCOMMERCE_ORDER)])
    @pytest.mark.parametrize("fmt", list(FORMATS))
    def test_dry_run_every_format_is_valid(self, client, source, payload, fmt):
        response = client.post(f"/api/v1/webhooks/dry-run?source={source}&format={fmt}", content=json.dumps(payload))
        assert response.status_code == 200
        body = response.json()
        assert body["dry_run"] is True and body["status"] == "valid", body["validation"]
        assert body["validation"]["errors"] == [] and body["validation"]["warnings"] == []
        assert body["xml"].startswith("<?xml") and body["artifact"] is None
        assert client.app.state.db.bridge_count() == 0

    def test_dry_run_rejects_bad_input(self, client):
        assert client.post("/api/v1/webhooks/dry-run?source=paypal", content=b"{}").status_code == 422
        assert client.post("/api/v1/webhooks/dry-run?source=stripe", content=b"nope").status_code == 400
        body = client.post("/api/v1/webhooks/dry-run?source=stripe", content=b'{"object":"event"}').json()
        assert body["status"] == "mapping_failed"

    def test_docs_page_renders_with_strict_csp(self, client):
        response = client.get("/integrations/webhooks?source=woocommerce")
        assert response.status_code == 200
        html = response.text
        assert "script-src 'self'" in response.headers["content-security-policy"]
        assert "unsafe-inline" not in response.headers["content-security-policy"]
        assert "<script>" not in html and " style=" not in html and "<style" not in html
        assert "Public Beta" in html and "X-WC-Webhook-Signature" in html and "&#34;id&#34;: 4711" in html
        for phrase in ("wrapper", "no browser, no proxies", "reads live from the free"):
            assert phrase not in html.lower()

    def test_docs_page_dry_run_form(self, client):
        from app.bridge_samples import sample_json
        response = client.post("/integrations/webhooks", data={"source": "stripe", "format": "facturx-cii",
                                                               "payload": sample_json("stripe")})
        assert response.status_code == 200
        assert "VALID" in response.text and "EN16931 (CII)" in response.text and "Generated XML" in response.text
        bad = client.post("/integrations/webhooks", data={"source": "stripe", "payload": "{"})
        assert bad.status_code == 400 and "not a JSON object" in bad.text

    def test_health_reports_bridge(self, bridge_client, client):
        assert bridge_client.get("/api/v1/health").json()["webhook_bridge"]["stripe"] == "configured"
        status = client.get("/api/v1/health").json()["webhook_bridge"]
        assert status["stripe"] == "not_configured" and status["seller_configured"] is False
        assert set(status["formats"]) == set(FORMATS)

    def test_oversized_webhook_body_is_413(self, bridge_client):
        body = b"{" + b" " * (2 * 1024 * 1024) + b"}"
        response = bridge_client.post(STRIPE_URL, content=body, headers={"Stripe-Signature": "t=1,v1=00"})
        assert response.status_code == 413 and "2 MB" in response.json()["detail"]

    def test_settings_from_env(self, monkeypatch):
        monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_env")
        monkeypatch.setenv("BRIDGE_SELLER_NAME", "Env Seller GmbH")
        monkeypatch.setenv("BRIDGE_SELLER_COUNTRY", "DE")
        monkeypatch.setenv("BRIDGE_RETENTION_MAX", "5")
        cfg = Settings.from_env()
        assert cfg.stripe_webhook_secret == "whsec_env" and cfg.bridge_retention_max == 10  # floor of 10
        assert dict(cfg.bridge_seller) == {"name": "Env Seller GmbH", "country": "DE"}
        assert "whsec_env" not in repr(cfg)
