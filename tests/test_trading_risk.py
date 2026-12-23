"""Deterministic options risk math, event blocks, and the paid risk-score route."""

import json
import secrets

from fastapi.testclient import TestClient

import main
from tests.test_payment_settlement import Recorder, _insert_key, _x402_headers
from trading_risk import DISCLAIMER, RiskQueryError, score_setup

BULL_PUT = {
    "strategy": "bull_put_spread",
    "underlying_price": 100,
    "strikes": {"short": 95, "long": 90},
    "credit": 1.5,
    "contracts": 1,
    "dte": 30,
    "iv": 0.25,
    "hv_20": 0.22,
    "hv_30": 0.21,
    "account_balance": 50000,
    "risk_caps": {"max_risk_pct": 2.0},
}


def test_bull_put_spread_payoff_and_implied_move():
    result = score_setup(BULL_PUT)
    assert result["max_profit"] == 150
    assert result["max_loss"] == 350
    assert result["breakeven"] == 93.5
    assert result["credit_to_width"] == 0.3
    assert result["risk_pct_of_account"] == 0.7
    assert result["implied_daily_move"] == 0.015625
    assert result["disclaimer"] == DISCLAIMER
    assert result["verdict"] == "PASS"
    assert 0 <= result["score"] <= 100
    assert result["reasons"]


def test_other_strategy_payoffs():
    bear = score_setup(
        {
            **BULL_PUT,
            "strategy": "bear_call_spread",
            "strikes": {"short": 105, "long": 110},
            "credit": 1.2,
        }
    )
    assert bear["max_profit"] == 120
    assert bear["max_loss"] == 380
    assert bear["breakeven"] == 106.2
    assert bear["credit_to_width"] == 0.24

    put = score_setup(
        {
            **BULL_PUT,
            "strategy": "cash_secured_put",
            "strikes": {"short": 95},
            "credit": 2.0,
        }
    )
    assert put["max_profit"] == 200
    assert put["max_loss"] == 9300
    assert put["breakeven"] == 93
    assert put["verdict"] == "SKIP"

    covered = score_setup(
        {
            **BULL_PUT,
            "strategy": "covered_call",
            "strikes": {"call": 105},
            "credit": 1.5,
        }
    )
    assert covered["max_profit"] == 650
    assert covered["max_loss"] == 9850
    assert covered["breakeven"] == 98.5

    long_call = score_setup(
        {
            **BULL_PUT,
            "strategy": "long_call",
            "strikes": {"call": 105},
            "credit": None,
            "debit": 2.0,
        }
    )
    assert long_call["max_profit"] is None
    assert long_call["max_loss"] == 200
    assert long_call["breakeven"] == 107
    assert long_call["credit_to_width"] is None

    long_put = score_setup(
        {
            **BULL_PUT,
            "strategy": "long_put",
            "strikes": {"put": 95},
            "debit": 2.0,
        }
    )
    assert long_put["max_profit"] == 9300
    assert long_put["max_loss"] == 200
    assert long_put["breakeven"] == 93

    condor = score_setup(
        {
            **BULL_PUT,
            "strategy": "iron_condor",
            "strikes": {
                "put_long": 90,
                "put_short": 95,
                "call_short": 105,
                "call_long": 110,
            },
            "credit": 2.0,
        }
    )
    assert condor["max_profit"] == 200
    assert condor["max_loss"] == 300
    assert condor["breakeven"] == [93.0, 107.0]
    assert condor["credit_to_width"] == 0.4


def test_event_block_and_written_override():
    blocked = score_setup({**BULL_PUT, "event": "earnings"})
    assert blocked["verdict"] == "SKIP"
    assert blocked["event_risk"]["blocked"] is True
    assert any("override_reason" in reason for reason in blocked["reasons"])

    allowed = score_setup(
        {
            **BULL_PUT,
            "event": {"type": "fomc", "override_reason": "defined risk already capped"},
        }
    )
    assert allowed["event_risk"]["blocked"] is False
    assert allowed["event_risk"]["override_reason"] == "defined risk already capped"

    long_call = score_setup(
        {
            **BULL_PUT,
            "strategy": "long_call",
            "strikes": {"call": 105},
            "debit": 2.0,
            "event": "cpi",
        }
    )
    assert long_call["event_risk"]["blocked"] is False
    assert long_call["event_risk"]["short_premium"] is False


def test_historical_kelly_and_expected_value():
    result = score_setup(
        {
            **BULL_PUT,
            "historical": {"win_rate": 0.8, "avg_win": 100, "avg_loss": 100},
        }
    )
    assert result["break_even_win_rate"] == 0.5
    assert result["expected_value"] == 60
    assert result["quarter_kelly_cap_pct"] == 15

    losing = score_setup(
        {
            **BULL_PUT,
            "historical": {"win_rate": 40, "avg_win": 100, "avg_loss": 200},
        }
    )
    assert losing["expected_value"] < 0
    assert losing["verdict"] == "SKIP"


def test_portfolio_stress_guard():
    calm = score_setup(
        {
            **BULL_PUT,
            "spy_price": 500,
            "beta": 1.0,
            "positions": [
                {
                    "symbol": "SPY",
                    "quantity": 10,
                    "multiplier": 1,
                    "delta": 1,
                    "gamma": 0,
                    "vega": 0,
                    "theta": 0,
                    "beta": 1,
                    "price": 500,
                }
            ],
        }
    )
    assert calm["portfolio"]["includes_proposed_trade"] is True
    assert "spy_minus_5_iv_plus_5" in calm["portfolio"]["stress"]
    assert calm["portfolio"]["stress"]["spy_minus_5_iv_plus_5"]["label"] == "SPY -5% / IV +5"
    # 10 SPY shares, -5% = -250, plus the proposed spread.
    assert calm["portfolio"]["stress"]["spy_minus_5_iv_plus_5"]["pnl"] < 0

    stressed = score_setup(
        {
            **BULL_PUT,
            "account_balance": 10000,
            "spy_price": 500,
            "risk_caps": {"max_risk_pct": 5, "max_stress_loss_pct": 1},
            "positions": [
                {
                    "symbol": "SPY",
                    "quantity": 20,
                    "multiplier": 1,
                    "delta": 1,
                    "vega": 0,
                    "theta": 0,
                    "beta": 1,
                    "price": 500,
                }
            ],
        }
    )
    assert stressed["verdict"] == "SKIP"
    assert any("stress" in reason for reason in stressed["reasons"])


def test_invalid_payloads_raise():
    try:
        score_setup({"strategy": "straddle"})
        assert False, "expected RiskQueryError"
    except RiskQueryError:
        pass
    try:
        score_setup({**BULL_PUT, "strikes": {"short": 90, "long": 95}})
        assert False, "expected RiskQueryError"
    except RiskQueryError as exc:
        assert "long put strike" in str(exc)


def test_risk_score_route_x402_and_api_key(monkeypatch):
    recorder = Recorder()
    recorder.install(monkeypatch)
    client = TestClient(main.app)

    unpaid = client.post("/v1/trading/risk-score", json=BULL_PUT)
    assert unpaid.status_code == 402
    assert unpaid.json()["error"] == "Payment required"

    paid = client.post("/v1/trading/risk-score", json=BULL_PUT, headers=_x402_headers())
    assert paid.status_code == 200, paid.text
    body = paid.json()
    assert body["verdict"] == "PASS"
    assert body["disclaimer"] == DISCLAIMER
    assert body["auth_method"] == "x402"
    assert len(recorder.settled) == 1

    key = _insert_key(credits=5)
    keyed = client.post(
        "/v1/trading/risk-score",
        json=BULL_PUT,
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
        "/v1/trading/risk-score",
        json={"strategy": "bull_put_spread"},
        headers=_x402_headers(),
    )
    assert bad.status_code == 400
    assert recorder.settled == []

    huge = {"strategy": "bull_put_spread", "pad": "x" * (main.MAX_PAYLOAD_BYTES + 10)}
    oversized = client.post(
        "/v1/trading/risk-score",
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
        "/v1/trading/risk-score",
        json=BULL_PUT,
        headers={"X-API-Key": raw},
    )
    assert first.status_code == 200, first.text
    assert first.json()["quota_remaining"] == 1
    usage = client.get("/v1/keys/usage", headers={"Authorization": f"Bearer {raw}"})
    assert usage.status_code == 200
    assert usage.json()["calls_used"] == 1
    assert usage.json()["remaining"] == 1
