"""Monthly Stripe API-key subscriptions alongside prepaid credits and x402.

Checkout and webhook talk to Stripe over HTTPS. Keys are stored as SHA-256
hashes. A raw key is held only until the buyer claims it once.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import secrets
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional

import httpx

log = logging.getLogger("stripe_billing")

STRIPE_API = "https://api.stripe.com/v1"
WEBHOOK_TOLERANCE_SECONDS = 300
CLAIM_TTL_HOURS = 48
KEY_PREFIX = "td_live_"

PLANS = {
    "starter": {
        "id": "starter",
        "name": "Starter",
        "price_gbp": 29,
        "interval": "month",
        "monthly_quota": 5000,
        "price_env": "STRIPE_PRICE_STARTER",
    },
    "quant": {
        "id": "quant",
        "name": "Quant/Pro",
        "price_gbp": 79,
        "interval": "month",
        "monthly_quota": 25000,
        "price_env": "STRIPE_PRICE_QUANT",
        "aliases": ("pro", "quant/pro", "quant_pro"),
    },
    "scale": {
        "id": "scale",
        "name": "Scale",
        "price_gbp": 199,
        "interval": "month",
        "monthly_quota": 100000,
        "price_env": "STRIPE_PRICE_SCALE",
    },
}

PAY_PER_CALL = (
    {"path": "/scrape", "method": "POST", "price_usd": 0.01},
    {"path": "/v1/scrape", "method": "POST", "price_usd": 0.01},
    {"path": "/extract", "method": "POST", "price_usd": 0.05},
    {"path": "/extract/property", "method": "POST", "price_usd": 0.10},
    {"path": "/v1/uk/tenders", "method": "GET", "price_usd": 0.02},
    {"path": "/v1/uk/company", "method": "GET", "price_usd": 0.01},
    {"path": "/v1/uk/company/search", "method": "GET", "price_usd": 0.01},
    {"path": "/v1/uk/rns", "method": "GET", "price_usd": 0.02},
    {"path": "/v1/trading/risk-score", "method": "POST", "price_usd": 0.01},
    {"path": "/v1/trading/catalysts", "method": "GET", "price_usd": 0.01},
    {"path": "/v1/trading/position-risk", "method": "POST", "price_usd": 0.01},
    {"path": "/v1/trading/macro-catalysts", "method": "GET", "price_usd": 0.01},
)

_db_path = "./terradeed.db"
_http_post: Optional[Callable[..., Any]] = None


class BillingError(Exception):
    def __init__(self, status_code: int, detail: Any):
        super().__init__(str(detail))
        self.status_code = status_code
        self.detail = detail


def configure(db_path: str) -> None:
    global _db_path
    _db_path = db_path


def set_http_post(fn: Optional[Callable[..., Any]]) -> None:
    """Test hook. Production uses httpx."""
    global _http_post
    _http_post = fn


@contextmanager
def get_db():
    conn = sqlite3.connect(_db_path)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def get_key_prefix(key: str) -> str:
    return key[:12] + "..." if len(key) > 12 else key


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(moment: Optional[datetime] = None) -> str:
    return (moment or _now()).isoformat()


def init_tables(conn: Optional[sqlite3.Connection] = None) -> None:
    owns = conn is None
    if owns:
        conn = sqlite3.connect(_db_path)
        conn.row_factory = sqlite3.Row
    try:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(api_keys)")}
        additions = {
            "billing_mode": "TEXT NOT NULL DEFAULT 'credits'",
            "plan": "TEXT",
            "monthly_quota": "INTEGER",
            "calls_used": "INTEGER NOT NULL DEFAULT 0",
            "period_start": "TEXT",
            "period_end": "TEXT",
            "stripe_customer_id": "TEXT",
            "stripe_subscription_id": "TEXT",
        }
        for name, decl in additions.items():
            if name not in columns:
                conn.execute(f"ALTER TABLE api_keys ADD COLUMN {name} {decl}")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS stripe_checkouts (
                session_id TEXT PRIMARY KEY,
                claim_token_hash TEXT NOT NULL,
                plan TEXT NOT NULL,
                status TEXT NOT NULL,
                api_key_hash TEXT,
                pending_key TEXT,
                created_at TEXT NOT NULL,
                claimed_at TEXT
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS stripe_events (
                event_id TEXT PRIMARY KEY,
                event_type TEXT NOT NULL,
                processed_at TEXT NOT NULL
            )
            """
        )
        conn.commit()
    finally:
        if owns:
            conn.close()


def resolve_plan(plan_id: Any) -> dict:
    if not isinstance(plan_id, str) or not plan_id.strip():
        raise BillingError(400, "plan is required")
    wanted = plan_id.strip().lower().replace(" ", "")
    for plan in PLANS.values():
        names = {plan["id"], plan["name"].lower().replace(" ", ""), *plan.get("aliases", ())}
        if wanted in names:
            return plan
    raise BillingError(400, "plan must be starter, quant, pro, or scale")


def stripe_secret() -> str:
    return os.environ.get("STRIPE_SECRET_KEY", "").strip()


def webhook_secret() -> str:
    return os.environ.get("STRIPE_WEBHOOK_SECRET", "").strip()


def price_id_for(plan: dict) -> str:
    return os.environ.get(plan["price_env"], "").strip()


def missing_checkout_config() -> list[str]:
    missing = []
    if not stripe_secret():
        missing.append("STRIPE_SECRET_KEY")
    for plan in PLANS.values():
        if not price_id_for(plan):
            missing.append(plan["price_env"])
    return missing


def plans_document() -> dict:
    monthly = []
    for plan in PLANS.values():
        monthly.append(
            {
                "id": plan["id"],
                "name": plan["name"],
                "price_gbp": plan["price_gbp"],
                "interval": plan["interval"],
                "monthly_quota": plan["monthly_quota"],
                "checkout": "POST /v1/keys/checkout",
            }
        )
    return {
        "monthly_api_key": {
            "currency": "GBP",
            "auth": ["Authorization: Bearer td_live_...", "X-API-Key"],
            "plans": monthly,
            "usage": "GET /v1/keys/usage",
        },
        "pay_per_call_x402": {
            "network": "base",
            "asset": "USDC",
            "routes": list(PAY_PER_CALL),
        },
        "notes": [
            "A valid monthly API key bypasses the x402 402 challenge while quota remains.",
            "Requests with no API key still receive the standard x402 Payment Required response.",
            "Prepaid td_sk_ credit keys continue to work as before.",
        ],
    }


def _period_bounds(start: Optional[datetime] = None) -> tuple[str, str]:
    begin = start or _now()
    return _iso(begin), _iso(begin + timedelta(days=30))


def _refresh_period(conn: sqlite3.Connection, row: sqlite3.Row) -> sqlite3.Row:
    if (row["billing_mode"] or "credits") != "monthly":
        return row
    period_end = row["period_end"]
    if not period_end:
        start, end = _period_bounds()
        conn.execute(
            "UPDATE api_keys SET period_start = ?, period_end = ?, calls_used = 0 WHERE id = ?",
            (start, end, row["id"]),
        )
        conn.commit()
        return conn.execute("SELECT * FROM api_keys WHERE id = ?", (row["id"],)).fetchone()
    try:
        end_at = datetime.fromisoformat(period_end)
    except ValueError:
        return row
    if end_at.tzinfo is None:
        end_at = end_at.replace(tzinfo=timezone.utc)
    if _now() < end_at:
        return row
    start, end = _period_bounds(end_at)
    conn.execute(
        "UPDATE api_keys SET period_start = ?, period_end = ?, calls_used = 0 WHERE id = ?",
        (start, end, row["id"]),
    )
    conn.commit()
    return conn.execute("SELECT * FROM api_keys WHERE id = ?", (row["id"],)).fetchone()


def lookup_key(key: str) -> Optional[sqlite3.Row]:
    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM api_keys WHERE key_hash = ?",
            (hash_key(key),),
        ).fetchone()
        if not row:
            return None
        return _refresh_period(conn, row)


def monthly_key_info(key: str) -> Optional[dict]:
    row = lookup_key(key)
    if not row:
        return None
    if (row["billing_mode"] or "credits") != "monthly":
        return None
    if not row["is_active"]:
        return {"error": "API key revoked", "status": 401}
    quota = int(row["monthly_quota"] or 0)
    used = int(row["calls_used"] or 0)
    remaining = max(0, quota - used)
    if remaining <= 0:
        return {
            "error": "Monthly quota exceeded",
            "status": 429,
            "plan": row["plan"],
            "quota": quota,
            "calls_used": used,
            "remaining": 0,
        }
    return {
        "valid": True,
        "billing": "monthly",
        "key_prefix": row["key_prefix"],
        "plan": row["plan"],
        "credits_remaining": remaining,
        "quota": quota,
        "calls_used": used,
        "remaining": remaining,
        "period_start": row["period_start"],
        "period_end": row["period_end"],
    }


def consume_monthly_call(key: str) -> bool:
    key_hash = hash_key(key)
    timestamp = _iso()
    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM api_keys WHERE key_hash = ?",
            (key_hash,),
        ).fetchone()
        if not row:
            return False
        row = _refresh_period(conn, row)
        cursor = conn.execute(
            """
            UPDATE api_keys
               SET calls_used = calls_used + 1,
                   total_calls = total_calls + 1,
                   last_used_at = ?
             WHERE key_hash = ?
               AND billing_mode = 'monthly'
               AND is_active = 1
               AND calls_used < monthly_quota
            """,
            (timestamp, key_hash),
        )
        if cursor.rowcount == 0:
            return False
        conn.commit()
    return True


def usage_for_key(key: str) -> dict:
    row = lookup_key(key)
    if not row:
        raise BillingError(401, "Invalid API key")
    if not row["is_active"]:
        raise BillingError(401, "API key revoked")
    if (row["billing_mode"] or "credits") != "monthly":
        raise BillingError(400, "Usage is reported for monthly API keys")
    quota = int(row["monthly_quota"] or 0)
    used = int(row["calls_used"] or 0)
    return {
        "plan": row["plan"],
        "billing": "monthly",
        "quota": quota,
        "calls_used": used,
        "remaining": max(0, quota - used),
        "period_start": row["period_start"],
        "period_end": row["period_end"],
        "key_prefix": row["key_prefix"],
    }


def _stripe_post(path: str, data: dict) -> dict:
    secret = stripe_secret()
    headers = {"Authorization": f"Bearer {secret}"}
    if _http_post is not None:
        return _http_post(path, data, headers)
    response = httpx.post(
        f"{STRIPE_API}{path}",
        data=data,
        headers=headers,
        timeout=20.0,
    )
    try:
        payload = response.json()
    except ValueError as exc:
        raise BillingError(502, "Stripe returned an unreadable reply") from exc
    if response.status_code >= 400:
        message = payload.get("error", {}).get("message") if isinstance(payload, dict) else None
        raise BillingError(502, message or "Stripe checkout failed")
    if not isinstance(payload, dict):
        raise BillingError(502, "Stripe returned an unexpected reply")
    return payload


def create_checkout_session(
    *,
    plan_id: str,
    success_url: Optional[str] = None,
    cancel_url: Optional[str] = None,
    customer_email: Optional[str] = None,
) -> dict:
    missing = missing_checkout_config()
    if missing:
        raise BillingError(
            503,
            {
                "error": "Stripe is not configured",
                "missing": missing,
                "setup": [
                    "Set STRIPE_SECRET_KEY to a Stripe secret key.",
                    "Create monthly GBP prices and set STRIPE_PRICE_STARTER, STRIPE_PRICE_QUANT, and STRIPE_PRICE_SCALE.",
                    "Set STRIPE_WEBHOOK_SECRET and point a Stripe webhook at POST /v1/keys/webhook.",
                    "Subscribe the webhook to checkout.session.completed, invoice.paid, customer.subscription.updated, and customer.subscription.deleted.",
                ],
            },
        )
    plan = resolve_plan(plan_id)
    claim_token = secrets.token_urlsafe(24)
    success = success_url or os.environ.get(
        "STRIPE_SUCCESS_URL",
        "https://api.terradeed.co.uk/v1/keys/claim?session_id={CHECKOUT_SESSION_ID}",
    )
    cancel = cancel_url or os.environ.get("STRIPE_CANCEL_URL", "https://terradeed.co.uk")
    data = {
        "mode": "subscription",
        "success_url": success,
        "cancel_url": cancel,
        "line_items[0][price]": price_id_for(plan),
        "line_items[0][quantity]": "1",
        "metadata[plan]": plan["id"],
        "subscription_data[metadata][plan]": plan["id"],
    }
    if customer_email:
        data["customer_email"] = customer_email
    session = _stripe_post("/checkout/sessions", data)
    session_id = session.get("id")
    if not session_id:
        raise BillingError(502, "Stripe checkout did not return a session id")
    with get_db() as conn:
        conn.execute(
            """
            INSERT INTO stripe_checkouts (
                session_id, claim_token_hash, plan, status, created_at
            ) VALUES (?, ?, ?, ?, ?)
            """,
            (session_id, hash_key(claim_token), plan["id"], "pending", _iso()),
        )
        conn.commit()
    return {
        "id": session_id,
        "url": session.get("url"),
        "plan": plan["id"],
        "claim_token": claim_token,
        "claim": "POST /v1/keys/claim with session_id and claim_token after payment",
    }


def verify_webhook_signature(payload: bytes, header: str, secret: Optional[str] = None) -> dict:
    secret = webhook_secret() if secret is None else secret
    if not secret:
        raise BillingError(
            503,
            {
                "error": "Stripe webhook is not configured",
                "missing": ["STRIPE_WEBHOOK_SECRET"],
                "setup": ["Set STRIPE_WEBHOOK_SECRET to the endpoint signing secret from Stripe."],
            },
        )
    if not header:
        raise BillingError(400, "Missing Stripe-Signature header")
    parts = {}
    for item in header.split(","):
        if "=" not in item:
            continue
        key, value = item.split("=", 1)
        parts.setdefault(key.strip(), []).append(value.strip())
    try:
        timestamp = int((parts.get("t") or [""])[0])
    except ValueError as exc:
        raise BillingError(400, "Invalid Stripe-Signature timestamp") from exc
    signatures = parts.get("v1") or []
    if not signatures:
        raise BillingError(400, "Invalid Stripe-Signature header")
    if abs(int(time.time()) - timestamp) > WEBHOOK_TOLERANCE_SECONDS:
        raise BillingError(400, "Stripe webhook timestamp is outside the tolerance window")
    signed = f"{timestamp}.".encode() + payload
    expected = hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest()
    if not any(hmac.compare_digest(expected, candidate) for candidate in signatures):
        raise BillingError(400, "Stripe webhook signature verification failed")
    try:
        event = json.loads(payload.decode())
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BillingError(400, "Webhook payload is not valid JSON") from exc
    if not isinstance(event, dict):
        raise BillingError(400, "Webhook payload must be a JSON object")
    return event


def _plan_from_metadata(metadata: Any, fallback: Optional[str] = None) -> dict:
    plan_id = fallback
    if isinstance(metadata, dict) and metadata.get("plan"):
        plan_id = str(metadata.get("plan"))
    return resolve_plan(plan_id or "starter")


def _provision_monthly_key(
    conn: sqlite3.Connection,
    *,
    plan: dict,
    customer_id: Optional[str],
    subscription_id: Optional[str],
    session_id: Optional[str],
) -> str:
    raw = KEY_PREFIX + secrets.token_urlsafe(32)
    start, end = _period_bounds()
    conn.execute(
        """
        INSERT INTO api_keys (
            key_hash, key_prefix, credits_remaining, created_at, is_active,
            billing_mode, plan, monthly_quota, calls_used, period_start, period_end,
            stripe_customer_id, stripe_subscription_id
        ) VALUES (?, ?, 0, ?, 1, 'monthly', ?, ?, 0, ?, ?, ?, ?)
        """,
        (
            hash_key(raw),
            get_key_prefix(raw),
            _iso(),
            plan["id"],
            plan["monthly_quota"],
            start,
            end,
            customer_id,
            subscription_id,
        ),
    )
    if session_id:
        conn.execute(
            """
            UPDATE stripe_checkouts
               SET status = 'paid', api_key_hash = ?, pending_key = ?
             WHERE session_id = ?
            """,
            (hash_key(raw), raw, session_id),
        )
    return raw


def _subscription_id_from(obj: dict) -> Optional[str]:
    value = obj.get("subscription") or obj.get("id")
    if isinstance(value, dict):
        value = value.get("id")
    return str(value) if value else None


def handle_stripe_event(event: dict) -> dict:
    event_id = event.get("id")
    event_type = event.get("type")
    if not event_id or not event_type:
        raise BillingError(400, "Webhook event is missing id or type")
    data_object = ((event.get("data") or {}).get("object")) or {}
    if not isinstance(data_object, dict):
        raise BillingError(400, "Webhook event object is invalid")

    with get_db() as conn:
        seen = conn.execute(
            "SELECT event_id FROM stripe_events WHERE event_id = ?",
            (event_id,),
        ).fetchone()
        if seen:
            return {"received": True, "duplicate": True, "type": event_type}

        result: dict[str, Any] = {"received": True, "type": event_type}

        if event_type == "checkout.session.completed":
            session_id = data_object.get("id")
            plan = _plan_from_metadata(data_object.get("metadata"))
            checkout = None
            if session_id:
                checkout = conn.execute(
                    "SELECT * FROM stripe_checkouts WHERE session_id = ?",
                    (session_id,),
                ).fetchone()
            if checkout and checkout["plan"]:
                plan = resolve_plan(checkout["plan"])
            if checkout and checkout["status"] == "paid" and checkout["api_key_hash"]:
                result["status"] = "already_provisioned"
            else:
                if session_id and not checkout:
                    conn.execute(
                        """
                        INSERT INTO stripe_checkouts (
                            session_id, claim_token_hash, plan, status, created_at
                        ) VALUES (?, ?, ?, ?, ?)
                        """,
                        (session_id, hash_key(secrets.token_urlsafe(16)), plan["id"], "pending", _iso()),
                    )
                _provision_monthly_key(
                    conn,
                    plan=plan,
                    customer_id=data_object.get("customer"),
                    subscription_id=_subscription_id_from(data_object),
                    session_id=session_id,
                )
                result["status"] = "provisioned"
                result["plan"] = plan["id"]

        elif event_type in {"customer.subscription.updated", "customer.subscription.deleted"}:
            subscription_id = data_object.get("id")
            status = data_object.get("status")
            active = event_type != "customer.subscription.deleted" and status in {
                "active",
                "trialing",
            }
            if subscription_id:
                conn.execute(
                    "UPDATE api_keys SET is_active = ? WHERE stripe_subscription_id = ?",
                    (1 if active else 0, subscription_id),
                )
                period_start = data_object.get("current_period_start")
                period_end = data_object.get("current_period_end")
                if active and period_start and period_end:
                    conn.execute(
                        """
                        UPDATE api_keys
                           SET period_start = ?, period_end = ?
                         WHERE stripe_subscription_id = ?
                        """,
                        (
                            datetime.fromtimestamp(int(period_start), timezone.utc).isoformat(),
                            datetime.fromtimestamp(int(period_end), timezone.utc).isoformat(),
                            subscription_id,
                        ),
                    )
            result["status"] = "activated" if active else "revoked"

        elif event_type == "invoice.paid":
            subscription_id = data_object.get("subscription")
            if isinstance(subscription_id, dict):
                subscription_id = subscription_id.get("id")
            if subscription_id:
                start, end = _period_bounds()
                lines = ((data_object.get("lines") or {}).get("data")) or []
                if lines and isinstance(lines[0], dict):
                    period = lines[0].get("period") or {}
                    if period.get("start") and period.get("end"):
                        start = datetime.fromtimestamp(int(period["start"]), timezone.utc).isoformat()
                        end = datetime.fromtimestamp(int(period["end"]), timezone.utc).isoformat()
                conn.execute(
                    """
                    UPDATE api_keys
                       SET calls_used = 0,
                           is_active = 1,
                           period_start = ?,
                           period_end = ?
                     WHERE stripe_subscription_id = ?
                    """,
                    (start, end, subscription_id),
                )
            result["status"] = "quota_reset"

        else:
            result["status"] = "ignored"

        conn.execute(
            "INSERT INTO stripe_events (event_id, event_type, processed_at) VALUES (?, ?, ?)",
            (event_id, event_type, _iso()),
        )
        conn.commit()
    return result


def claim_key(*, session_id: str, claim_token: str) -> dict:
    if not session_id or not claim_token:
        raise BillingError(400, "session_id and claim_token are required")
    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM stripe_checkouts WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        if not row or not hmac.compare_digest(row["claim_token_hash"], hash_key(claim_token)):
            raise BillingError(404, "Checkout session not found")
        created = datetime.fromisoformat(row["created_at"])
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        if _now() - created > timedelta(hours=CLAIM_TTL_HOURS):
            raise BillingError(410, "Claim window has expired")
        if row["claimed_at"]:
            raise BillingError(409, "API key has already been claimed")
        if row["status"] != "paid" or not row["pending_key"]:
            raise BillingError(409, "Payment is not complete yet")
        raw = row["pending_key"]
        conn.execute(
            "UPDATE stripe_checkouts SET pending_key = NULL, claimed_at = ?, status = 'claimed' WHERE session_id = ?",
            (_iso(), session_id),
        )
        conn.commit()
    plan = resolve_plan(row["plan"])
    return {
        "api_key": raw,
        "plan": plan["id"],
        "monthly_quota": plan["monthly_quota"],
        "token_type": "Bearer",
    }


def sign_webhook_payload(payload: bytes, secret: str, timestamp: Optional[int] = None) -> str:
    """Build a Stripe-Signature header. Used by tests."""
    ts = int(time.time() if timestamp is None else timestamp)
    digest = hmac.new(secret.encode(), f"{ts}.".encode() + payload, hashlib.sha256).hexdigest()
    return f"t={ts},v1={digest}"
