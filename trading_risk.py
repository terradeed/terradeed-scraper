"""Deterministic pre-trade options risk math.

This module prices a described options setup with closed-form arithmetic and
Black-Scholes Greeks. It does not fetch market data, recommend trades, or
place orders. The verdict is a rules check against the supplied risk caps.
"""

from __future__ import annotations

import math
from typing import Any, Optional

DISCLAIMER = "Deterministic risk math only; not financial advice or a trade signal."

STRATEGIES = (
    "bull_put_spread",
    "bear_call_spread",
    "cash_secured_put",
    "covered_call",
    "long_call",
    "long_put",
    "iron_condor",
)
SHORT_PREMIUM = {
    "bull_put_spread",
    "bear_call_spread",
    "cash_secured_put",
    "covered_call",
    "iron_condor",
}
EVENT_TYPES = ("earnings", "cpi", "fomc")
CONTRACT_MULTIPLIER = 100
DEFAULT_RATE = 0.05
DEFAULT_MAX_RISK_PCT = 2.0
PASS_SCORE = 60
MAX_POSITIONS = 20
MAX_OVERRIDE_LENGTH = 280
MIN_OVERRIDE_LENGTH = 8
MAX_CONTRACTS = 500
MAX_DTE = 730
MAX_PAYLOAD_BYTES = 32_768


class RiskQueryError(ValueError):
    """Bad input. Maps to HTTP 400."""


def _finite(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise RiskQueryError(f"{name} must be a number")
    number = float(value)
    if not math.isfinite(number):
        raise RiskQueryError(f"{name} must be a finite number")
    return number


def _positive(value: Any, name: str) -> float:
    number = _finite(value, name)
    if number <= 0:
        raise RiskQueryError(f"{name} must be greater than 0")
    return number


def _non_negative(value: Any, name: str) -> float:
    number = _finite(value, name)
    if number < 0:
        raise RiskQueryError(f"{name} must be 0 or greater")
    return number


def _vol(value: Any, name: str) -> float:
    """Accept a decimal (0.25) or a percent (25). Result is a decimal."""
    number = _positive(value, name)
    if number > 1:
        if number > 500:
            raise RiskQueryError(f"{name} is outside the accepted range")
        number = number / 100.0
    if number > 5:
        raise RiskQueryError(f"{name} is outside the accepted range")
    return number


def _win_rate(value: Any) -> float:
    number = _finite(value, "win_rate")
    if number > 1:
        if number > 100:
            raise RiskQueryError("win_rate must be between 0 and 1, or 0 and 100")
        number = number / 100.0
    if number < 0 or number > 1:
        raise RiskQueryError("win_rate must be between 0 and 1, or 0 and 100")
    return number


def _int_in_range(value: Any, name: str, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise RiskQueryError(f"{name} must be an integer")
    if value < low or value > high:
        raise RiskQueryError(f"{name} must be an integer from {low} to {high}")
    return value


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _norm_pdf(x: float) -> float:
    return math.exp(-0.5 * x * x) / math.sqrt(2.0 * math.pi)


def black_scholes_greeks(
    *,
    spot: float,
    strike: float,
    time_years: float,
    volatility: float,
    rate: float,
    option_type: str,
) -> dict[str, float]:
    """Per-share Black-Scholes delta, gamma, vega (per 1 vol point), and theta (per day)."""
    if time_years <= 0 or volatility <= 0 or spot <= 0 or strike <= 0:
        intrinsic_delta = 0.0
        if option_type == "call":
            intrinsic_delta = 1.0 if spot > strike else 0.0
        else:
            intrinsic_delta = -1.0 if spot < strike else 0.0
        return {"delta": intrinsic_delta, "gamma": 0.0, "vega": 0.0, "theta": 0.0}

    sqrt_t = math.sqrt(time_years)
    d1 = (math.log(spot / strike) + (rate + 0.5 * volatility * volatility) * time_years) / (
        volatility * sqrt_t
    )
    d2 = d1 - volatility * sqrt_t
    pdf = _norm_pdf(d1)
    gamma = pdf / (spot * volatility * sqrt_t)
    vega = spot * pdf * sqrt_t / 100.0
    discount = math.exp(-rate * time_years)
    if option_type == "call":
        delta = _norm_cdf(d1)
        theta = (
            -(spot * pdf * volatility) / (2.0 * sqrt_t) - rate * strike * discount * _norm_cdf(d2)
        ) / 365.0
    else:
        delta = _norm_cdf(d1) - 1.0
        theta = (
            -(spot * pdf * volatility) / (2.0 * sqrt_t) + rate * strike * discount * _norm_cdf(-d2)
        ) / 365.0
    return {"delta": delta, "gamma": gamma, "vega": vega, "theta": theta}


def _require_mapping(value: Any, name: str) -> dict:
    if not isinstance(value, dict):
        raise RiskQueryError(f"{name} must be an object")
    return value


def _strike(strikes: dict, *names: str) -> float:
    for name in names:
        if name in strikes and strikes[name] is not None:
            return _positive(strikes[name], f"strikes.{name}")
    raise RiskQueryError("strikes." + " or strikes.".join(names) + " is required")


def _parse_strikes(strategy: str, raw: Any, underlying: float) -> dict[str, float]:
    if strategy == "covered_call" and raw is None:
        raise RiskQueryError("strikes.call or strikes.short is required")
    strikes = _require_mapping(raw, "strikes")
    if strategy == "bull_put_spread":
        short = _strike(strikes, "short", "short_put", "put_short")
        long = _strike(strikes, "long", "long_put", "put_long")
        if not long < short:
            raise RiskQueryError("bull_put_spread requires long put strike below short put strike")
        return {"short": short, "long": long, "width": short - long}
    if strategy == "bear_call_spread":
        short = _strike(strikes, "short", "short_call", "call_short")
        long = _strike(strikes, "long", "long_call", "call_long")
        if not short < long:
            raise RiskQueryError("bear_call_spread requires short call strike below long call strike")
        return {"short": short, "long": long, "width": long - short}
    if strategy == "cash_secured_put":
        short = _strike(strikes, "short", "put", "strike")
        return {"short": short, "width": short}
    if strategy == "covered_call":
        short = _strike(strikes, "short", "call", "strike")
        return {"short": short, "width": underlying}
    if strategy == "long_call":
        long = _strike(strikes, "long", "call", "strike")
        return {"long": long, "width": long}
    if strategy == "long_put":
        long = _strike(strikes, "long", "put", "strike")
        return {"long": long, "width": long}
    put_long = _strike(strikes, "put_long", "long_put")
    put_short = _strike(strikes, "put_short", "short_put")
    call_short = _strike(strikes, "call_short", "short_call")
    call_long = _strike(strikes, "call_long", "long_call")
    if not put_long < put_short < call_short < call_long:
        raise RiskQueryError(
            "iron_condor strikes must satisfy put_long < put_short < call_short < call_long"
        )
    return {
        "put_long": put_long,
        "put_short": put_short,
        "call_short": call_short,
        "call_long": call_long,
        "put_width": put_short - put_long,
        "call_width": call_long - call_short,
        "width": max(put_short - put_long, call_long - call_short),
    }


def _premium(strategy: str, payload: dict) -> tuple[float, str]:
    credit_raw = payload.get("credit")
    debit_raw = payload.get("debit")
    if strategy in SHORT_PREMIUM:
        if credit_raw is None:
            raise RiskQueryError("credit is required for short-premium strategies")
        credit = _positive(credit_raw, "credit")
        return credit, "credit"
    if debit_raw is None:
        raise RiskQueryError("debit is required for long-premium strategies")
    debit = _positive(debit_raw, "debit")
    return debit, "debit"


def _payoff(strategy: str, strikes: dict, premium: float, contracts: int, underlying: float) -> dict:
    shares = CONTRACT_MULTIPLIER * contracts
    width = strikes["width"]
    if strategy in {"bull_put_spread", "bear_call_spread", "iron_condor"}:
        if premium >= width:
            raise RiskQueryError("credit must be less than the spread width")
        max_profit = premium * shares
        max_loss = (width - premium) * shares
        credit_to_width = premium / width
        if strategy == "bull_put_spread":
            breakeven: Any = strikes["short"] - premium
        elif strategy == "bear_call_spread":
            breakeven = strikes["short"] + premium
        else:
            breakeven = [strikes["put_short"] - premium, strikes["call_short"] + premium]
    elif strategy == "cash_secured_put":
        if premium >= strikes["short"]:
            raise RiskQueryError("credit must be less than the put strike")
        max_profit = premium * shares
        max_loss = (strikes["short"] - premium) * shares
        credit_to_width = premium / strikes["short"]
        breakeven = strikes["short"] - premium
    elif strategy == "covered_call":
        max_profit = (strikes["short"] - underlying + premium) * shares
        if max_profit <= 0:
            raise RiskQueryError("covered_call max profit must be positive at the supplied prices")
        max_loss = (underlying - premium) * shares
        if max_loss <= 0:
            raise RiskQueryError("credit must be less than the underlying price")
        credit_to_width = premium / underlying
        breakeven = underlying - premium
    elif strategy == "long_call":
        max_profit = None
        max_loss = premium * shares
        credit_to_width = None
        breakeven = strikes["long"] + premium
    else:
        if premium >= strikes["long"]:
            raise RiskQueryError("debit must be less than the put strike")
        max_profit = (strikes["long"] - premium) * shares
        max_loss = premium * shares
        credit_to_width = None
        breakeven = strikes["long"] - premium
    return {
        "max_profit": None if max_profit is None else round(max_profit, 4),
        "max_loss": round(max_loss, 4),
        "breakeven": breakeven if isinstance(breakeven, list) else round(breakeven, 6),
        "credit_to_width": None if credit_to_width is None else round(credit_to_width, 6),
        "width": round(width, 6),
    }


def _trade_greeks(
    strategy: str,
    strikes: dict,
    underlying: float,
    dte: int,
    iv: float,
    contracts: int,
    rate: float,
) -> dict[str, float]:
    time_years = dte / 365.0
    shares = CONTRACT_MULTIPLIER * contracts

    def leg(strike: float, option_type: str, sign: float) -> dict[str, float]:
        greeks = black_scholes_greeks(
            spot=underlying,
            strike=strike,
            time_years=time_years,
            volatility=iv,
            rate=rate,
            option_type=option_type,
        )
        return {key: sign * shares * value for key, value in greeks.items()}

    zero = {"delta": 0.0, "gamma": 0.0, "vega": 0.0, "theta": 0.0}
    total = dict(zero)
    legs: list[dict[str, float]] = []
    if strategy == "bull_put_spread":
        legs = [leg(strikes["short"], "put", -1.0), leg(strikes["long"], "put", 1.0)]
    elif strategy == "bear_call_spread":
        legs = [leg(strikes["short"], "call", -1.0), leg(strikes["long"], "call", 1.0)]
    elif strategy == "cash_secured_put":
        legs = [leg(strikes["short"], "put", -1.0)]
    elif strategy == "covered_call":
        legs = [
            {"delta": float(shares), "gamma": 0.0, "vega": 0.0, "theta": 0.0},
            leg(strikes["short"], "call", -1.0),
        ]
    elif strategy == "long_call":
        legs = [leg(strikes["long"], "call", 1.0)]
    elif strategy == "long_put":
        legs = [leg(strikes["long"], "put", 1.0)]
    else:
        legs = [
            leg(strikes["put_long"], "put", 1.0),
            leg(strikes["put_short"], "put", -1.0),
            leg(strikes["call_short"], "call", -1.0),
            leg(strikes["call_long"], "call", 1.0),
        ]
    for item in legs:
        for key in total:
            total[key] += item[key]
    return {key: round(value, 6) for key, value in total.items()}


def _parse_positions(raw: Any) -> list[dict]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise RiskQueryError("positions must be an array")
    if len(raw) > MAX_POSITIONS:
        raise RiskQueryError(f"positions may contain at most {MAX_POSITIONS} items")
    parsed = []
    for index, item in enumerate(raw):
        row = _require_mapping(item, f"positions[{index}]")
        symbol = row.get("symbol") or row.get("ticker")
        if not isinstance(symbol, str) or not symbol.strip() or len(symbol.strip()) > 16:
            raise RiskQueryError(f"positions[{index}].symbol is required")
        quantity = _finite(row.get("quantity"), f"positions[{index}].quantity")
        if quantity == 0:
            raise RiskQueryError(f"positions[{index}].quantity must not be 0")
        multiplier = row.get("multiplier", CONTRACT_MULTIPLIER)
        multiplier_n = _positive(multiplier, f"positions[{index}].multiplier")
        parsed.append(
            {
                "symbol": symbol.strip().upper(),
                "quantity": quantity,
                "multiplier": multiplier_n,
                "delta": _finite(row.get("delta"), f"positions[{index}].delta"),
                "gamma": _finite(row.get("gamma", 0.0), f"positions[{index}].gamma"),
                "vega": _finite(row.get("vega"), f"positions[{index}].vega"),
                "theta": _finite(row.get("theta"), f"positions[{index}].theta"),
                "beta": _finite(row.get("beta", 1.0), f"positions[{index}].beta"),
                "price": _positive(row.get("price"), f"positions[{index}].price"),
            }
        )
    return parsed


def _position_totals(position: dict) -> dict[str, float]:
    scale = position["quantity"] * position["multiplier"]
    return {
        "delta": position["delta"] * scale,
        "gamma": position["gamma"] * scale,
        "vega": position["vega"] * scale,
        "theta": position["theta"] * scale,
        "beta": position["beta"],
        "price": position["price"],
        "symbol": position["symbol"],
    }


def _beta_weight(delta: float, price: float, beta: float, spy_price: float) -> float:
    return delta * beta * (price / spy_price)


def _stress_pnl(
    *,
    delta: float,
    gamma: float,
    vega: float,
    theta: float,
    price: float,
    beta: float,
    spy_shock: float,
    iv_shock: float,
) -> float:
    d_spot = price * beta * spy_shock
    return delta * d_spot + 0.5 * gamma * d_spot * d_spot + vega * iv_shock + theta


def _portfolio(
    *,
    positions: list[dict],
    trade_greeks: dict[str, float],
    underlying: float,
    trade_beta: float,
    spy_price: float,
    account_balance: float,
) -> dict:
    rows = [_position_totals(item) for item in positions]
    rows.append(
        {
            "delta": trade_greeks["delta"],
            "gamma": trade_greeks["gamma"],
            "vega": trade_greeks["vega"],
            "theta": trade_greeks["theta"],
            "beta": trade_beta,
            "price": underlying,
            "symbol": "PROPOSED",
        }
    )
    totals = {"delta": 0.0, "gamma": 0.0, "vega": 0.0, "theta": 0.0, "beta_weighted_delta": 0.0}
    stress = {
        "spy_minus_5_iv_plus_5": 0.0,
        "spy_minus_10_iv_plus_10": 0.0,
    }
    for row in rows:
        totals["delta"] += row["delta"]
        totals["gamma"] += row["gamma"]
        totals["vega"] += row["vega"]
        totals["theta"] += row["theta"]
        totals["beta_weighted_delta"] += _beta_weight(
            row["delta"], row["price"], row["beta"], spy_price
        )
        stress["spy_minus_5_iv_plus_5"] += _stress_pnl(
            delta=row["delta"],
            gamma=row["gamma"],
            vega=row["vega"],
            theta=row["theta"],
            price=row["price"],
            beta=row["beta"],
            spy_shock=-0.05,
            iv_shock=5.0,
        )
        stress["spy_minus_10_iv_plus_10"] += _stress_pnl(
            delta=row["delta"],
            gamma=row["gamma"],
            vega=row["vega"],
            theta=row["theta"],
            price=row["price"],
            beta=row["beta"],
            spy_shock=-0.10,
            iv_shock=10.0,
        )
    return {
        "spy_price": spy_price,
        "delta": round(totals["delta"], 6),
        "gamma": round(totals["gamma"], 6),
        "vega": round(totals["vega"], 6),
        "theta": round(totals["theta"], 6),
        "beta_weighted_delta": round(totals["beta_weighted_delta"], 6),
        "stress": {
            "spy_minus_5_iv_plus_5": {
                "label": "SPY -5% / IV +5",
                "pnl": round(stress["spy_minus_5_iv_plus_5"], 4),
                "pnl_pct_of_account": round(
                    100.0 * stress["spy_minus_5_iv_plus_5"] / account_balance, 6
                ),
            },
            "spy_minus_10_iv_plus_10": {
                "label": "SPY -10% / IV +10",
                "pnl": round(stress["spy_minus_10_iv_plus_10"], 4),
                "pnl_pct_of_account": round(
                    100.0 * stress["spy_minus_10_iv_plus_10"] / account_balance, 6
                ),
            },
        },
        "includes_proposed_trade": True,
        "open_positions": len(positions),
    }


def _historical(raw: Any) -> Optional[dict]:
    if raw is None:
        return None
    data = _require_mapping(raw, "historical")
    win_rate = _win_rate(data.get("win_rate"))
    avg_win = _positive(data.get("avg_win"), "avg_win")
    avg_loss = _positive(data.get("avg_loss"), "avg_loss")
    break_even = avg_loss / (avg_win + avg_loss)
    expected_value = win_rate * avg_win - (1.0 - win_rate) * avg_loss
    payoff_ratio = avg_win / avg_loss
    kelly = win_rate - (1.0 - win_rate) / payoff_ratio
    quarter = max(0.0, kelly / 4.0)
    return {
        "win_rate": round(win_rate, 6),
        "avg_win": round(avg_win, 6),
        "avg_loss": round(avg_loss, 6),
        "break_even_win_rate": round(break_even, 6),
        "expected_value": round(expected_value, 6),
        "kelly_fraction": round(kelly, 6),
        "quarter_kelly_cap_pct": round(quarter * 100.0, 6),
    }


def _event(raw: Any) -> Optional[dict]:
    if raw is None:
        return None
    if isinstance(raw, str):
        event_type = raw.strip().lower()
        override = None
    elif isinstance(raw, dict):
        event_type = str(raw.get("type") or raw.get("event") or "").strip().lower()
        override = raw.get("override_reason")
    else:
        raise RiskQueryError("event must be a string or an object")
    if event_type not in EVENT_TYPES:
        raise RiskQueryError("event type must be earnings, cpi, or fomc")
    reason = None
    if override is not None:
        if not isinstance(override, str):
            raise RiskQueryError("override_reason must be a string")
        reason = override.strip()
        if len(reason) > MAX_OVERRIDE_LENGTH:
            raise RiskQueryError(f"override_reason must be at most {MAX_OVERRIDE_LENGTH} characters")
        if reason and len(reason) < MIN_OVERRIDE_LENGTH:
            raise RiskQueryError(
                f"override_reason must be at least {MIN_OVERRIDE_LENGTH} characters when supplied"
            )
        if not reason:
            reason = None
    return {"type": event_type, "override_reason": reason}


def _risk_caps(raw: Any) -> dict:
    caps = {"max_risk_pct": DEFAULT_MAX_RISK_PCT, "max_contracts": None, "max_stress_loss_pct": 8.0}
    if raw is None:
        return caps
    data = _require_mapping(raw, "risk_caps")
    if "max_risk_pct" in data and data["max_risk_pct"] is not None:
        caps["max_risk_pct"] = _positive(data["max_risk_pct"], "risk_caps.max_risk_pct")
        if caps["max_risk_pct"] > 100:
            raise RiskQueryError("risk_caps.max_risk_pct must be at most 100")
    if "max_contracts" in data and data["max_contracts"] is not None:
        caps["max_contracts"] = _int_in_range(
            data["max_contracts"], "risk_caps.max_contracts", 1, MAX_CONTRACTS
        )
    if "max_stress_loss_pct" in data and data["max_stress_loss_pct"] is not None:
        caps["max_stress_loss_pct"] = _positive(
            data["max_stress_loss_pct"], "risk_caps.max_stress_loss_pct"
        )
    return caps


def score_setup(payload: Any) -> dict:
    """Validate a setup payload and return the deterministic risk report."""
    if not isinstance(payload, dict):
        raise RiskQueryError("JSON object body is required")

    strategy = payload.get("strategy") or payload.get("strategy_type")
    if not isinstance(strategy, str) or strategy.strip().lower() not in STRATEGIES:
        raise RiskQueryError("strategy must be one of: " + ", ".join(STRATEGIES))
    strategy = strategy.strip().lower()

    underlying = _positive(
        payload.get("underlying_price", payload.get("underlying")), "underlying_price"
    )
    contracts = payload.get("contracts", 1)
    contracts = _int_in_range(contracts, "contracts", 1, MAX_CONTRACTS)
    dte = _int_in_range(payload.get("dte"), "dte", 0, MAX_DTE)
    iv = _vol(payload.get("iv"), "iv")
    hv_20 = _vol(payload["hv_20"], "hv_20") if payload.get("hv_20") is not None else None
    hv_30 = _vol(payload["hv_30"], "hv_30") if payload.get("hv_30") is not None else None
    account_balance = _positive(payload.get("account_balance"), "account_balance")
    rate = DEFAULT_RATE if payload.get("rate") is None else _finite(payload.get("rate"), "rate")
    if rate < -0.05 or rate > 0.25:
        raise RiskQueryError("rate must be between -0.05 and 0.25")
    trade_beta = 1.0 if payload.get("beta") is None else _finite(payload.get("beta"), "beta")

    strikes = _parse_strikes(strategy, payload.get("strikes"), underlying)
    premium, premium_kind = _premium(strategy, payload)
    payoff = _payoff(strategy, strikes, premium, contracts, underlying)
    caps = _risk_caps(payload.get("risk_caps"))
    event = _event(payload.get("event") if "event" in payload else payload.get("event_flag"))
    historical = _historical(payload.get("historical") or payload.get("stats"))
    positions = _parse_positions(payload.get("positions") or payload.get("open_positions"))
    spy_price = None
    if positions or payload.get("spy_price") is not None:
        if payload.get("spy_price") is None:
            raise RiskQueryError("spy_price is required when positions are supplied")
        spy_price = _positive(payload.get("spy_price"), "spy_price")

    trade_greeks = _trade_greeks(strategy, strikes, underlying, dte, iv, contracts, rate)
    risk_pct = 100.0 * payoff["max_loss"] / account_balance
    implied_daily_move = iv / 16.0

    reasons: list[str] = []
    hard_skip = False
    score = 100

    if caps["max_contracts"] is not None and contracts > caps["max_contracts"]:
        hard_skip = True
        reasons.append(
            f"contracts {contracts} exceed risk_caps.max_contracts {caps['max_contracts']}"
        )
        score -= 40

    if risk_pct > caps["max_risk_pct"]:
        hard_skip = True
        reasons.append(
            f"max loss is {risk_pct:.4f}% of account, above the {caps['max_risk_pct']}% cap"
        )
        score -= 40
    elif risk_pct > caps["max_risk_pct"] * 0.75:
        reasons.append(
            f"max loss is {risk_pct:.4f}% of account, close to the {caps['max_risk_pct']}% cap"
        )
        score -= 15
    elif risk_pct > 1.0:
        score -= 8
        reasons.append(f"max loss is {risk_pct:.4f}% of account")

    credit_to_width = payoff["credit_to_width"]
    if strategy in {"bull_put_spread", "bear_call_spread", "iron_condor"} and credit_to_width is not None:
        if credit_to_width < 0.15:
            score -= 20
            reasons.append(f"credit_to_width {credit_to_width:.4f} is below 0.15")
        elif credit_to_width < 0.25:
            score -= 8
            reasons.append(f"credit_to_width {credit_to_width:.4f} is below 0.25")

    if dte < 7:
        score -= 15
        reasons.append(f"dte {dte} is inside 7 days")
    elif dte > 60:
        score -= 5
        reasons.append(f"dte {dte} is beyond 60 days")

    hv_ref = hv_20 if hv_20 is not None else hv_30
    if hv_ref is not None:
        iv_hv = iv / hv_ref
        if strategy in SHORT_PREMIUM and iv_hv < 0.9:
            score -= 12
            reasons.append(f"IV/HV {iv_hv:.4f} is below 0.90 for a short-premium setup")
        if strategy not in SHORT_PREMIUM and iv_hv > 1.3:
            score -= 12
            reasons.append(f"IV/HV {iv_hv:.4f} is above 1.30 for a long-premium setup")

    event_block = {
        "flagged": event is not None,
        "type": None if event is None else event["type"],
        "override_reason": None if event is None else event["override_reason"],
        "short_premium": strategy in SHORT_PREMIUM,
        "blocked": False,
    }
    if event is not None:
        if strategy in SHORT_PREMIUM and not event["override_reason"]:
            hard_skip = True
            event_block["blocked"] = True
            reasons.append(
                f"short-premium setup across {event['type']} requires a written override_reason"
            )
            score -= 50
        elif strategy in SHORT_PREMIUM:
            score -= 20
            reasons.append(
                f"short-premium setup across {event['type']} with written override_reason"
            )
        else:
            score -= 8
            reasons.append(f"long-premium setup across {event['type']}")

    portfolio = None
    if positions:
        portfolio = _portfolio(
            positions=positions,
            trade_greeks=trade_greeks,
            underlying=underlying,
            trade_beta=trade_beta,
            spy_price=spy_price,
            account_balance=account_balance,
        )
        worst = portfolio["stress"]["spy_minus_10_iv_plus_10"]["pnl_pct_of_account"]
        if worst < -caps["max_stress_loss_pct"]:
            hard_skip = True
            reasons.append(
                f"SPY -10% / IV +10 stress loss is {worst:.4f}% of account, "
                f"beyond the {caps['max_stress_loss_pct']}% guard"
            )
            score -= 35
        elif worst < -caps["max_stress_loss_pct"] * 0.6:
            score -= 12
            reasons.append(f"SPY -10% / IV +10 stress loss is {worst:.4f}% of account")

    hist_out = None
    if historical is not None:
        hist_out = historical
        if historical["expected_value"] < 0:
            score -= 25
            reasons.append("historical expected_value is negative")
        if historical["win_rate"] < historical["break_even_win_rate"]:
            score -= 15
            reasons.append("historical win_rate is below break_even_win_rate")
        if historical["quarter_kelly_cap_pct"] == 0:
            score -= 10
            reasons.append("quarter_kelly_cap_pct is 0")
        elif risk_pct > historical["quarter_kelly_cap_pct"]:
            score -= 12
            reasons.append(
                "risk_pct_of_account is above the historical quarter_kelly_cap_pct"
            )

    score = max(0, min(100, int(score)))
    if score < PASS_SCORE:
        hard_skip = True
        reasons.append(f"score {score} is below the pass threshold of {PASS_SCORE}")
    if not reasons:
        reasons.append("setup is inside the supplied risk caps and scoring rules")

    verdict = "SKIP" if hard_skip else "PASS"
    result = {
        "verdict": verdict,
        "score": score,
        "reasons": reasons,
        "strategy": strategy,
        "max_profit": payoff["max_profit"],
        "max_loss": payoff["max_loss"],
        "breakeven": payoff["breakeven"],
        "credit_to_width": payoff["credit_to_width"],
        "risk_pct_of_account": round(risk_pct, 6),
        "implied_daily_move": round(implied_daily_move, 8),
        "premium": premium,
        "premium_kind": premium_kind,
        "contracts": contracts,
        "dte": dte,
        "iv": round(iv, 8),
        "hv_20": None if hv_20 is None else round(hv_20, 8),
        "hv_30": None if hv_30 is None else round(hv_30, 8),
        "greeks": trade_greeks,
        "event_risk": event_block,
        "disclaimer": DISCLAIMER,
    }
    if portfolio is not None:
        result["portfolio"] = portfolio
    if hist_out is not None:
        result["break_even_win_rate"] = hist_out["break_even_win_rate"]
        result["expected_value"] = hist_out["expected_value"]
        result["quarter_kelly_cap_pct"] = hist_out["quarter_kelly_cap_pct"]
        result["historical"] = hist_out
    return result
