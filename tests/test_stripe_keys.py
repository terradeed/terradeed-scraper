"""Monthly Stripe API keys: checkout config, webhook signatures, quota, x402 fallback."""

import json
import time

from fastapi.testclient import TestClient

import main
import stripe_billing
from tests.test_payment_settlement import _x402_headers
from tests.test_trading_risk import BULL_PUT


def test_plans_are_public():
    response = TestClient(main.app).get("/v1/plans")
    assert response.status_code == 200
    body = response.json()
    quotas = {item["id"]: item["monthly_quota"] for item in body["monthly_api_key"]["plans"]}
    prices = {item["id"]: item["price_gbp"] for item in body["monthly_api_key"]["plans"]}
    assert quotas == {"starter": 5000, "quant": 25000, "scale": 100000}
    assert prices == {"starter": 29, "quant": 79, "scale": 199}
    paths = {item["path"] for item in body["pay_per_call_x402"]["routes"]}
    assert "/v1/trading/risk-score" in paths
    assert "/scrape" in paths


def test_checkout_returns_503_when_stripe_is_unset(monkeypatch):
    monkeypatch.delenv("STRIPE_SECRET_KEY", raising=False)
    monkeypatch.delenv("STRIPE_PRICE_STARTER", raising=False)
    monkeypatch.delenv("STRIPE_PRICE_QUANT", raising=False)
    monkeypatch.delenv("STRIPE_PRICE_SCALE", raising=False)
    response = TestClient(main.app).post("/v1/keys/checkout", json={"plan": "starter"})
    assert response.status_code == 503
    detail = response.json()["detail"]
    assert detail["error"] == "Stripe is not configured"
    assert "STRIPE_SECRET_KEY" in detail["missing"]
    assert detail["setup"]


def test_checkout_creates_session_when_configured(monkeypatch):
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_123")
    monkeypatch.setenv("STRIPE_PRICE_STARTER", "price_starter")
    monkeypatch.setenv("STRIPE_PRICE_QUANT", "price_quant")
    monkeypatch.setenv("STRIPE_PRICE_SCALE", "price_scale")

    def fake_post(path, data, headers):
        assert path == "/checkout/sessions"
        assert data["line_items[0][price]"] == "price_quant"
        assert headers["Authorization"] == "Bearer sk_test_123"
        return {"id": "cs_test_1", "url": "https://checkout.stripe.com/c/pay/cs_test_1"}

    stripe_billing.set_http_post(fake_post)
    try:
        response = TestClient(main.app).post("/v1/keys/checkout", json={"plan": "pro"})
    finally:
        stripe_billing.set_http_post(None)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["id"] == "cs_test_1"
    assert body["plan"] == "quant"
    assert body["claim_token"]


def _signed(payload: dict, secret: str, timestamp=None):
    raw = json.dumps(payload, separators=(",", ":")).encode()
    header = stripe_billing.sign_webhook_payload(raw, secret, timestamp=timestamp)
    return raw, header


def test_webhook_rejects_bad_signature(monkeypatch):
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_test")
    raw, _header = _signed({"id": "evt_1", "type": "ping", "data": {"object": {}}}, "whsec_test")
    response = TestClient(main.app).post(
        "/v1/keys/webhook",
        content=raw,
        headers={"stripe-signature": "t=1,v1=deadbeef", "content-type": "application/json"},
    )
    assert response.status_code == 400
    assert "signature" in response.json()["detail"].lower() or "timestamp" in response.json()["detail"].lower()


def test_webhook_provisions_claims_and_enforces_quota(monkeypatch):
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_test")
    client = TestClient(main.app)

    checkout_event = {
        "id": "evt_checkout_1",
        "type": "checkout.session.completed",
        "data": {
            "object": {
                "id": "cs_live_1",
                "customer": "cus_1",
                "subscription": "sub_1",
                "metadata": {"plan": "starter"},
            }
        },
    }
    raw, header = _signed(checkout_event, "whsec_test")
    created = client.post(
        "/v1/keys/webhook",
        content=raw,
        headers={"stripe-signature": header, "content-type": "application/json"},
    )
    assert created.status_code == 200, created.text
    assert created.json()["status"] == "provisioned"

    duplicate = client.post(
        "/v1/keys/webhook",
        content=raw,
        headers={"stripe-signature": header, "content-type": "application/json"},
    )
    assert duplicate.json()["duplicate"] is True

    with main.get_db() as conn:
        row = conn.execute(
            "SELECT pending_key, plan, status FROM stripe_checkouts WHERE session_id = ?",
            ("cs_live_1",),
        ).fetchone()
        # Direct webhook without a prior checkout row still provisions a key.
        assert row["status"] == "paid"
        raw_key = row["pending_key"]
        conn.execute(
            "UPDATE api_keys SET monthly_quota = 1 WHERE key_hash = ?",
            (main.hash_key(raw_key),),
        )
        conn.commit()

    unpaid = client.post("/v1/trading/risk-score", json=BULL_PUT)
    assert unpaid.status_code == 402

    first = client.post(
        "/v1/trading/risk-score",
        json=BULL_PUT,
        headers={"Authorization": f"Bearer {raw_key}"},
    )
    assert first.status_code == 200, first.text
    assert first.json()["quota_remaining"] == 0

    second = client.post(
        "/v1/trading/risk-score",
        json=BULL_PUT,
        headers={"Authorization": f"Bearer {raw_key}"},
    )
    assert second.status_code == 429

    usage = client.get("/v1/keys/usage", headers={"X-API-Key": raw_key})
    assert usage.status_code == 200
    assert usage.json()["plan"] == "starter"
    assert usage.json()["calls_used"] == 1
    assert usage.json()["remaining"] == 0


def test_webhook_revokes_subscription(monkeypatch):
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_test")
    client = TestClient(main.app)
    raw_key = "td_live_revoke_test_key_0001"
    with main.get_db() as conn:
        conn.execute(
            """
            INSERT INTO api_keys (
                key_hash, key_prefix, credits_remaining, created_at, is_active,
                billing_mode, plan, monthly_quota, calls_used, period_start, period_end,
                stripe_subscription_id
            ) VALUES (?, ?, 0, ?, 1, 'monthly', 'scale', 10, 0, ?, ?, ?)
            """,
            (
                main.hash_key(raw_key),
                main.get_key_prefix(raw_key),
                "2026-12-01T00:00:00+00:00",
                "2026-12-01T00:00:00+00:00",
                "2027-01-01T00:00:00+00:00",
                "sub_revoke",
            ),
        )
        conn.commit()

    event = {
        "id": "evt_del_1",
        "type": "customer.subscription.deleted",
        "data": {"object": {"id": "sub_revoke", "status": "canceled"}},
    }
    raw, header = _signed(event, "whsec_test")
    response = client.post(
        "/v1/keys/webhook",
        content=raw,
        headers={"stripe-signature": header, "content-type": "application/json"},
    )
    assert response.status_code == 200
    blocked = client.post(
        "/v1/trading/risk-score",
        json=BULL_PUT,
        headers={"Authorization": f"Bearer {raw_key}"},
    )
    assert blocked.status_code == 401
    assert "revoked" in blocked.text.lower()


def test_claim_returns_key_once(monkeypatch):
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_123")
    monkeypatch.setenv("STRIPE_PRICE_STARTER", "price_starter")
    monkeypatch.setenv("STRIPE_PRICE_QUANT", "price_quant")
    monkeypatch.setenv("STRIPE_PRICE_SCALE", "price_scale")
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_test")

    stripe_billing.set_http_post(
        lambda path, data, headers: {"id": "cs_claim_1", "url": "https://checkout.stripe.com/pay"}
    )
    client = TestClient(main.app)
    try:
        checkout = client.post("/v1/keys/checkout", json={"plan": "starter"}).json()
    finally:
        stripe_billing.set_http_post(None)

    pending = client.post(
        "/v1/keys/claim",
        json={"session_id": checkout["id"], "claim_token": checkout["claim_token"]},
    )
    assert pending.status_code == 409

    event = {
        "id": "evt_claim_1",
        "type": "checkout.session.completed",
        "data": {
            "object": {
                "id": "cs_claim_1",
                "customer": "cus_claim",
                "subscription": "sub_claim",
                "metadata": {"plan": "starter"},
            }
        },
    }
    raw, header = _signed(event, "whsec_test")
    assert client.post(
        "/v1/keys/webhook",
        content=raw,
        headers={"stripe-signature": header, "content-type": "application/json"},
    ).status_code == 200

    claimed = client.post(
        "/v1/keys/claim",
        json={"session_id": checkout["id"], "claim_token": checkout["claim_token"]},
    )
    assert claimed.status_code == 200, claimed.text
    api_key = claimed.json()["api_key"]
    assert api_key.startswith("td_live_")

    again = client.post(
        "/v1/keys/claim",
        json={"session_id": checkout["id"], "claim_token": checkout["claim_token"]},
    )
    assert again.status_code == 409

    usage = client.get("/v1/keys/usage", headers={"Authorization": f"Bearer {api_key}"})
    assert usage.json()["remaining"] == 5000


def test_expired_webhook_timestamp_is_rejected(monkeypatch):
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_test")
    payload = {"id": "evt_old", "type": "ping", "data": {"object": {}}}
    raw, header = _signed(payload, "whsec_test", timestamp=int(time.time()) - 1000)
    response = TestClient(main.app).post(
        "/v1/keys/webhook",
        content=raw,
        headers={"stripe-signature": header, "content-type": "application/json"},
    )
    assert response.status_code == 400
