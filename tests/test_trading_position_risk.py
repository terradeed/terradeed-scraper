"""Deterministic position-sizing math, rule checks, and the paid position-risk route."""

import json
import secrets

from fastapi.testclient import TestClient

import main
from tests.test_payment_settlement import Recorder, _insert_key, _x402_headers
from trading_position_risk import DISCLAIMER, PositionRiskQueryError, score_setup

LONG_TRADE = {
    "account_equity": 50000,
    "risk_per_trade_pct": 1.0,
    "entry_price": 100,
    "stop_loss_price": 95,
    "target_price": 110,
    "side": "long",
}

SHORT_TRADE = {
    "account_equity": 50000,
    "risk_per_trade_pct": 1.0,
    "entry_price": 100,
    "stop_loss_price": 105,
    "target_price": 90,
    "side": "short",
}


def _status(result, rule):
    return next(item["status"] for item in result["rule_checks"] if item["rule"] == rule)


def test_long_position_size_rr_and_disclaimer():
    result = score_setup(LONG_TRADE)
    assert result["unit_risk"] == 5
    assert result["dollar_risk_budget"] == 500
    assert result["suggested_max_units"] == 100
    assert result["suggested_notional"] == 10000
    assert result["dollar_risk"] == 500
    assert result["stop_distance_pct"] == 5
    assert result["reward_to_risk"] == 2
    assert result["post_trade_portfolio_heat_pct"] == 1
    assert result["overall_status"] == "pass"
    assert 0 <= result["risk_score"] <= 100
    assert result["disclaimer"] == DISCLAIMER
    assert "not financial advice" in result["disclaimer"]
    assert result["risk_score_breakdown"]
    names = {item["name"] for item in result["risk_score_breakdown"]}
    assert names == {
        "risk_per_trade",
        "stop_distance",
        "portfolio_heat",
        "daily_drawdown",
        "loss_streak",
        "reward_to_risk",
        "notional_concentration",
    }
    encoded = json.dumps({k: v for k, v in result.items() if k != "disclaimer"}).lower()
    assert "buy" not in encoded
    assert "sell" not in encoded
    assert "verdict" not in result


def test_short_position_uses_the_same_distances():
    result = score_setup(SHORT_TRADE)
    assert result["unit_risk"] == 5
    assert result["suggested_max_units"] == 100
    assert result["reward_to_risk"] == 2
    assert result["overall_status"] == "pass"


def test_default_risk_percent_is_one():
    payload = dict(LONG_TRADE)
    payload.pop("risk_per_trade_pct")
    result = score_setup(payload)
    assert result["risk_per_trade_pct"] == 1.0
    assert result["dollar_risk_budget"] == 500


def test_zero_stop_distance_and_side_validation():
    try:
        score_setup({**LONG_TRADE, "stop_loss_price": 100})
        assert False, "expected PositionRiskQueryError"
    except PositionRiskQueryError as exc:
        assert "stop distance is 0" in str(exc)
    try:
        score_setup({**LONG_TRADE, "stop_loss_price": 105})
        assert False, "expected PositionRiskQueryError"
    except PositionRiskQueryError as exc:
        assert "below entry_price" in str(exc)
    try:
        score_setup({**SHORT_TRADE, "stop_loss_price": 95})
        assert False, "expected PositionRiskQueryError"
    except PositionRiskQueryError as exc:
        assert "above entry_price" in str(exc)
    try:
        score_setup({**LONG_TRADE, "target_price": 90})
        assert False, "expected PositionRiskQueryError"
    except PositionRiskQueryError as exc:
        assert "above entry_price" in str(exc)
    try:
        score_setup({**SHORT_TRADE, "target_price": 110})
        assert False, "expected PositionRiskQueryError"
    except PositionRiskQueryError as exc:
        assert "below entry_price" in str(exc)


def test_risk_percent_bounds():
    try:
        score_setup({**LONG_TRADE, "risk_per_trade_pct": 0.04})
        assert False, "expected PositionRiskQueryError"
    except PositionRiskQueryError:
        pass
    try:
        score_setup({**LONG_TRADE, "risk_per_trade_pct": 10.01})
        assert False, "expected PositionRiskQueryError"
    except PositionRiskQueryError:
        pass
    elevated = score_setup({**LONG_TRADE, "risk_per_trade_pct": 2.5})
    assert _status(elevated, "risk_per_trade_pct") == "caution"
    assert elevated["overall_status"] == "caution"


def test_rule_pass_caution_and_block_triggers():
    blocked_daily = score_setup({**LONG_TRADE, "recent_daily_drawdown_pct": 3.0})
    assert _status(blocked_daily, "max_daily_loss_pct") == "fail"
    assert blocked_daily["overall_status"] == "block"
    assert "3.0" in next(
        item["reason"] for item in blocked_daily["rule_checks"] if item["rule"] == "max_daily_loss_pct"
    )

    caution_daily = score_setup({**LONG_TRADE, "recent_daily_drawdown_pct": 2.4})
    assert _status(caution_daily, "max_daily_loss_pct") == "caution"
    assert caution_daily["overall_status"] == "caution"

    blocked_heat = score_setup({**LONG_TRADE, "current_portfolio_heat_pct": 5.5})
    assert blocked_heat["post_trade_portfolio_heat_pct"] == 6.5
    assert _status(blocked_heat, "max_heat_pct") == "fail"
    assert blocked_heat["overall_status"] == "block"

    caution_heat = score_setup({**LONG_TRADE, "current_portfolio_heat_pct": 4.0})
    assert caution_heat["post_trade_portfolio_heat_pct"] == 5.0
    assert _status(caution_heat, "max_heat_pct") == "caution"

    blocked_rr = score_setup({**LONG_TRADE, "target_price": 106})
    assert blocked_rr["reward_to_risk"] == 1.2
    assert _status(blocked_rr, "min_rr_ratio") == "fail"
    assert blocked_rr["overall_status"] == "block"

    blocked_streak = score_setup({**LONG_TRADE, "consecutive_losses": 3})
    assert _status(blocked_streak, "max_consecutive_losses_before_cooldown") == "fail"
    assert blocked_streak["overall_status"] == "block"

    caution_streak = score_setup({**LONG_TRADE, "consecutive_losses": 2})
    assert _status(caution_streak, "max_consecutive_losses_before_cooldown") == "caution"


def test_open_positions_compute_heat_and_custom_limits():
    result = score_setup(
        {
            **LONG_TRADE,
            "open_positions": [
                {
                    "symbol": "MSFT",
                    "side": "long",
                    "quantity": 50,
                    "entry_price": 400,
                    "stop_loss_price": 390,
                }
            ],
            "rule_limits": {"max_heat_pct": 3.0, "min_rr_ratio": 1.5},
        }
    )
    # Open risk is 50 * 10 = 500, which is 1% of 50,000. Proposed trade adds 1%.
    assert result["current_portfolio_heat_pct"] == 1
    assert result["post_trade_portfolio_heat_pct"] == 2
    assert result["portfolio_heat_source"] == "open_positions"
    assert result["overall_status"] == "pass"

    tight = score_setup(
        {
            **LONG_TRADE,
            "open_positions": [{"risk_dollars": 1200}],
            "rule_limits": {"max_heat_pct": 3.0},
        }
    )
    assert tight["current_portfolio_heat_pct"] == 2.4
    assert tight["post_trade_portfolio_heat_pct"] == 3.4
    assert tight["overall_status"] == "block"


def test_cash_cap_and_zero_size_block():
    tiny = score_setup(
        {
            "account_equity": 100,
            "risk_per_trade_pct": 0.05,
            "entry_price": 50,
            "stop_loss_price": 40,
            "side": "long",
        }
    )
    # Budget is 0.05, unit risk is 10, so floor size is 0.
    assert tiny["suggested_max_units"] == 0
    assert tiny["overall_status"] == "block"
    assert _status(tiny, "position_size") == "fail"


def test_higher_risk_inputs_raise_the_score():
    calm = score_setup(LONG_TRADE)
    hotter = score_setup(
        {
            **LONG_TRADE,
            "risk_per_trade_pct": 5.0,
            "recent_daily_drawdown_pct": 2.9,
            "consecutive_losses": 2,
            "current_portfolio_heat_pct": 4.0,
        }
    )
    assert hotter["risk_score"] > calm["risk_score"]
    assert hotter["risk_score"] <= 100


def test_risk_score_route_x402_and_api_key(monkeypatch):
    recorder = Recorder()
    recorder.install(monkeypatch)
    client = TestClient(main.app)

    unpaid = client.post("/v1/trading/position-risk", json=LONG_TRADE)
    assert unpaid.status_code == 402
    assert unpaid.json()["error"] == "Payment required"

    paid = client.post("/v1/trading/position-risk", json=LONG_TRADE, headers=_x402_headers())
    assert paid.status_code == 200, paid.text
    body = paid.json()
    assert body["overall_status"] == "pass"
    assert body["disclaimer"] == DISCLAIMER
    assert body["auth_method"] == "x402"
    assert len(recorder.settled) == 1

    key = _insert_key(credits=5)
    keyed = client.post(
        "/v1/trading/position-risk",
        json=LONG_TRADE,
        headers={"Authorization": f"Bearer {key}"},
    )
    assert keyed.status_code == 200, keyed.text
    assert keyed.json()["auth_method"] == "api_key"
    assert keyed.json()["credits_remaining"] == 4


def test_risk_score_rejects_bad_input_and_oversize(monkeypatch):
    recorder = Recorder()
    recorder.install(monkeypatch)
    client = TestClient(main.app)
    bad = client.post(
        "/v1/trading/position-risk",
        json={"side": "long"},
        headers=_x402_headers(),
    )
    assert bad.status_code == 400
    assert recorder.settled == []

    huge = {"side": "long", "pad": "x" * (main.MAX_PAYLOAD_BYTES + 10)}
    oversized = client.post(
        "/v1/trading/position-risk",
        content=json.dumps(huge),
        headers={**_x402_headers(), "content-type": "application/json"},
    )
    assert oversized.status_code == 413
    assert recorder.settled == []


def test_monthly_key_bypasses_x402_on_risk_score():
    raw = f"td_live_{secrets.token_hex(16)}"
    with main.get_db() as conn:
        conn.execute(
            """
            INSERT INTO api_keys (
                key_hash, key_prefix, credits_remaining, created_at, is_active,
                billing_mode, plan, monthly_quota, calls_used, period_start, period_end
            ) VALUES (?, ?, 0, ?, 1, 'monthly', 'starter', 2, 0, ?, ?)
            """,
            (
                main.hash_key(raw),
                main.get_key_prefix(raw),
                "2026-12-01T00:00:00+00:00",
                "2026-12-01T00:00:00+00:00",
                "2027-01-01T00:00:00+00:00",
            ),
        )
        conn.commit()

    client = TestClient(main.app)
    first = client.post(
        "/v1/trading/position-risk",
        json=LONG_TRADE,
        headers={"X-API-Key": raw},
    )
    assert first.status_code == 200, first.text
    assert first.json()["quota_remaining"] == 1
    usage = client.get("/v1/keys/usage", headers={"Authorization": f"Bearer {raw}"})
    assert usage.status_code == 200
    assert usage.json()["calls_used"] == 1
    assert usage.json()["remaining"] == 1
