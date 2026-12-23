"""Deterministic trade-rule and position-sizing math.

This module sizes a described cash trade from account equity, a user risk
percent, entry, and stop. It applies user-defined numeric limits and returns
pass, caution, or block checks. It does not fetch prices, emit buy or sell
signals, predict markets, or place orders.
"""

from __future__ import annotations

import math
from typing import Any

DISCLAIMER = (
    "Deterministic software and user-defined rules math only. "
    "This response is not financial advice, not a buy or sell signal, "
    "not a price prediction, and not an instruction to execute a trade."
)

MAX_PAYLOAD_BYTES = 32_768
DEFAULT_RISK_PCT = 1.0
MIN_RISK_PCT = 0.05
MAX_RISK_PCT = 10.0
DEFAULT_MAX_DAILY_LOSS_PCT = 3.0
DEFAULT_MAX_HEAT_PCT = 6.0
DEFAULT_MIN_RR_RATIO = 1.5
DEFAULT_MAX_CONSECUTIVE_LOSSES = 3
MAX_OPEN_POSITIONS = 50
SIDES = ("long", "short")
CAUTION_FRACTION = 0.75
ELEVATED_RISK_PCT = 2.0


class PositionRiskQueryError(ValueError):
    """Bad input. Maps to HTTP 400."""


def _finite(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise PositionRiskQueryError(f"{name} must be a number")
    number = float(value)
    if not math.isfinite(number):
        raise PositionRiskQueryError(f"{name} must be a finite number")
    return number


def _positive(value: Any, name: str) -> float:
    number = _finite(value, name)
    if number <= 0:
        raise PositionRiskQueryError(f"{name} must be greater than 0")
    return number


def _non_negative(value: Any, name: str) -> float:
    number = _finite(value, name)
    if number < 0:
        raise PositionRiskQueryError(f"{name} must be 0 or greater")
    return number


def _require_mapping(value: Any, name: str) -> dict:
    if not isinstance(value, dict):
        raise PositionRiskQueryError(f"{name} must be an object")
    return value


def _first(payload: dict, *names: str) -> Any:
    for name in names:
        if name in payload and payload[name] is not None:
            return payload[name]
    return None


def _round(value: float, digits: int = 6) -> float:
    return round(value, digits)


def _parse_side(value: Any) -> str:
    if not isinstance(value, str) or value.strip().lower() not in SIDES:
        raise PositionRiskQueryError("side must be long or short")
    return value.strip().lower()


def _parse_risk_pct(value: Any) -> float:
    if value is None:
        return DEFAULT_RISK_PCT
    number = _finite(value, "risk_per_trade_pct")
    if number < MIN_RISK_PCT or number > MAX_RISK_PCT:
        raise PositionRiskQueryError(
            f"risk_per_trade_pct must be between {MIN_RISK_PCT} and {MAX_RISK_PCT}"
        )
    return number


def _parse_optional_pct(value: Any, name: str, *, maximum: float = 100.0) -> float | None:
    if value is None:
        return None
    number = _non_negative(value, name)
    if number > maximum:
        raise PositionRiskQueryError(f"{name} must be at most {maximum}")
    return number


def _parse_consecutive_losses(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise PositionRiskQueryError("consecutive_losses must be an integer")
    if value < 0 or value > 1000:
        raise PositionRiskQueryError("consecutive_losses must be an integer from 0 to 1000")
    return value


def _parse_rule_limits(payload: dict) -> dict[str, float | int]:
    raw = payload.get("rule_limits")
    limits: dict[str, Any] = {}
    if raw is not None:
        limits = _require_mapping(raw, "rule_limits")
    max_daily = _first(limits, "max_daily_loss_pct")
    if max_daily is None:
        max_daily = _first(payload, "max_daily_loss_pct")
    max_heat = _first(limits, "max_heat_pct")
    if max_heat is None:
        max_heat = _first(payload, "max_heat_pct")
    min_rr = _first(limits, "min_rr_ratio")
    if min_rr is None:
        min_rr = _first(payload, "min_rr_ratio")
    max_losses = _first(limits, "max_consecutive_losses_before_cooldown")
    if max_losses is None:
        max_losses = _first(payload, "max_consecutive_losses_before_cooldown")

    daily = (
        DEFAULT_MAX_DAILY_LOSS_PCT
        if max_daily is None
        else _positive(max_daily, "max_daily_loss_pct")
    )
    if daily > 100:
        raise PositionRiskQueryError("max_daily_loss_pct must be at most 100")
    heat = DEFAULT_MAX_HEAT_PCT if max_heat is None else _positive(max_heat, "max_heat_pct")
    if heat > 100:
        raise PositionRiskQueryError("max_heat_pct must be at most 100")
    rr = DEFAULT_MIN_RR_RATIO if min_rr is None else _positive(min_rr, "min_rr_ratio")
    if rr > 100:
        raise PositionRiskQueryError("min_rr_ratio must be at most 100")
    if max_losses is None:
        losses = DEFAULT_MAX_CONSECUTIVE_LOSSES
    else:
        if isinstance(max_losses, bool) or not isinstance(max_losses, int):
            raise PositionRiskQueryError("max_consecutive_losses_before_cooldown must be an integer")
        if max_losses < 1 or max_losses > 100:
            raise PositionRiskQueryError(
                "max_consecutive_losses_before_cooldown must be an integer from 1 to 100"
            )
        losses = max_losses
    return {
        "max_daily_loss_pct": daily,
        "max_heat_pct": heat,
        "min_rr_ratio": rr,
        "max_consecutive_losses_before_cooldown": losses,
    }


def _parse_open_positions(raw: Any) -> list[dict[str, Any]]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise PositionRiskQueryError("open_positions must be an array")
    if len(raw) > MAX_OPEN_POSITIONS:
        raise PositionRiskQueryError(f"open_positions may contain at most {MAX_OPEN_POSITIONS} items")
    parsed: list[dict[str, Any]] = []
    for index, item in enumerate(raw):
        row = _require_mapping(item, f"open_positions[{index}]")
        symbol = row.get("symbol") or row.get("ticker")
        if symbol is not None:
            if not isinstance(symbol, str) or not symbol.strip() or len(symbol.strip()) > 16:
                raise PositionRiskQueryError(f"open_positions[{index}].symbol is invalid")
            symbol = symbol.strip().upper()
        risk_dollars = row.get("risk_dollars")
        if risk_dollars is not None:
            risk = _non_negative(risk_dollars, f"open_positions[{index}].risk_dollars")
            parsed.append({"symbol": symbol, "risk_dollars": risk})
            continue
        side = _parse_side(row.get("side") or "long")
        quantity = _positive(row.get("quantity"), f"open_positions[{index}].quantity")
        entry = _positive(
            _first(row, "entry_price", "entry"),
            f"open_positions[{index}].entry_price",
        )
        stop = _positive(
            _first(row, "stop_loss_price", "stop_price", "stop"),
            f"open_positions[{index}].stop_loss_price",
        )
        if side == "long" and not stop < entry:
            raise PositionRiskQueryError(
                f"open_positions[{index}] long stop_loss_price must be below entry_price"
            )
        if side == "short" and not stop > entry:
            raise PositionRiskQueryError(
                f"open_positions[{index}] short stop_loss_price must be above entry_price"
            )
        parsed.append(
            {
                "symbol": symbol,
                "side": side,
                "quantity": quantity,
                "entry_price": entry,
                "stop_loss_price": stop,
                "risk_dollars": quantity * abs(entry - stop),
            }
        )
    return parsed


def _validate_geometry(side: str, entry: float, stop: float, target: float | None) -> None:
    if stop == entry:
        raise PositionRiskQueryError("stop distance is 0: stop_loss_price must differ from entry_price")
    if side == "long" and not stop < entry:
        raise PositionRiskQueryError("long stop_loss_price must be below entry_price")
    if side == "short" and not stop > entry:
        raise PositionRiskQueryError("short stop_loss_price must be above entry_price")
    if target is None:
        return
    if target == entry:
        raise PositionRiskQueryError("target_price must differ from entry_price")
    if side == "long" and not target > entry:
        raise PositionRiskQueryError("long target_price must be above entry_price")
    if side == "short" and not target < entry:
        raise PositionRiskQueryError("short target_price must be below entry_price")


def _check(
    rule: str,
    status: str,
    reason: str,
    *,
    actual: float | None = None,
    limit: float | None = None,
) -> dict[str, Any]:
    item: dict[str, Any] = {"rule": rule, "status": status, "reason": reason}
    if actual is not None:
        item["actual"] = actual
    if limit is not None:
        item["limit"] = limit
    return item


def _component(name: str, points: float, formula: str, inputs: dict[str, Any]) -> dict[str, Any]:
    return {
        "name": name,
        "points": _round(points, 4),
        "formula": formula,
        "inputs": inputs,
    }


def score_setup(payload: Any) -> dict[str, Any]:
    """Validate a position-sizing payload and return the deterministic risk report."""
    if not isinstance(payload, dict):
        raise PositionRiskQueryError("JSON object body is required")

    equity = _positive(
        _first(payload, "account_equity", "account_balance", "equity"),
        "account_equity",
    )
    risk_pct = _parse_risk_pct(_first(payload, "risk_per_trade_pct", "risk_pct"))
    entry = _positive(_first(payload, "entry_price", "entry"), "entry_price")
    stop = _positive(
        _first(payload, "stop_loss_price", "stop_price", "stop"),
        "stop_loss_price",
    )
    target_raw = _first(payload, "target_price", "target")
    target = None if target_raw is None else _positive(target_raw, "target_price")
    side = _parse_side(payload.get("side"))
    _validate_geometry(side, entry, stop, target)

    heat_in = _parse_optional_pct(
        _first(payload, "current_portfolio_heat_pct", "portfolio_heat_pct"),
        "current_portfolio_heat_pct",
    )
    daily_dd = _parse_optional_pct(
        _first(payload, "recent_daily_drawdown_pct", "daily_drawdown_pct"),
        "recent_daily_drawdown_pct",
    )
    weekly_dd = _parse_optional_pct(
        _first(payload, "recent_weekly_drawdown_pct", "weekly_drawdown_pct"),
        "recent_weekly_drawdown_pct",
    )
    consecutive = _parse_consecutive_losses(payload.get("consecutive_losses"))
    positions = _parse_open_positions(
        payload.get("open_positions") if "open_positions" in payload else payload.get("positions")
    )
    limits = _parse_rule_limits(payload)

    stop_distance = abs(entry - stop)
    stop_distance_pct = 100.0 * stop_distance / entry
    unit_risk = stop_distance
    dollar_risk_budget = equity * (risk_pct / 100.0)
    exact_units = dollar_risk_budget / unit_risk
    sized_units = math.floor(exact_units)
    cash_cap_units = math.floor(equity / entry)
    capped_by_cash = sized_units > cash_cap_units
    suggested_units = min(sized_units, cash_cap_units)
    suggested_notional = suggested_units * entry
    actual_dollar_risk = suggested_units * unit_risk

    r_multiple = None
    reward_distance = None
    if target is not None:
        reward_distance = abs(target - entry)
        r_multiple = reward_distance / stop_distance

    positions_heat_dollars = sum(float(item["risk_dollars"]) for item in positions)
    computed_heat_pct = 100.0 * positions_heat_dollars / equity
    if heat_in is not None:
        current_heat_pct = heat_in
        heat_source = "current_portfolio_heat_pct"
    elif positions:
        current_heat_pct = computed_heat_pct
        heat_source = "open_positions"
    else:
        current_heat_pct = 0.0
        heat_source = "none"
    added_heat_pct = 100.0 * actual_dollar_risk / equity
    post_trade_heat_pct = current_heat_pct + added_heat_pct

    max_daily = float(limits["max_daily_loss_pct"])
    max_heat = float(limits["max_heat_pct"])
    min_rr = float(limits["min_rr_ratio"])
    max_losses = int(limits["max_consecutive_losses_before_cooldown"])

    checks: list[dict[str, Any]] = []

    checks.append(
        _check(
            "stop_geometry",
            "pass",
            (
                f"{side} stop_loss_price {stop} is on the loss side of entry_price {entry}; "
                f"stop distance is {_round(stop_distance)} ({_round(stop_distance_pct)}%)"
            ),
            actual=_round(stop_distance),
        )
    )

    if risk_pct > ELEVATED_RISK_PCT:
        checks.append(
            _check(
                "risk_per_trade_pct",
                "caution",
                (
                    f"risk_per_trade_pct {risk_pct} is above {ELEVATED_RISK_PCT} "
                    f"and inside the allowed {MIN_RISK_PCT} to {MAX_RISK_PCT} range"
                ),
                actual=risk_pct,
                limit=MAX_RISK_PCT,
            )
        )
    else:
        checks.append(
            _check(
                "risk_per_trade_pct",
                "pass",
                (
                    f"risk_per_trade_pct {risk_pct} is inside the allowed "
                    f"{MIN_RISK_PCT} to {MAX_RISK_PCT} range"
                ),
                actual=risk_pct,
                limit=MAX_RISK_PCT,
            )
        )

    if suggested_units < 1:
        checks.append(
            _check(
                "position_size",
                "fail",
                (
                    f"dollar risk budget {_round(dollar_risk_budget, 4)} / unit risk "
                    f"{_round(unit_risk)} floors to {suggested_units} units after the cash cap"
                ),
                actual=suggested_units,
                limit=1,
            )
        )
    elif capped_by_cash:
        checks.append(
            _check(
                "position_size",
                "caution",
                (
                    f"risk-budget size {sized_units} units exceeds cash cap {cash_cap_units} "
                    f"units at entry_price {entry}; suggested size is {suggested_units}"
                ),
                actual=suggested_units,
                limit=cash_cap_units,
            )
        )
    else:
        checks.append(
            _check(
                "position_size",
                "pass",
                (
                    f"suggested size is {suggested_units} units "
                    f"(floor of {_round(exact_units)} from dollar risk "
                    f"{_round(dollar_risk_budget, 4)} / unit risk {_round(unit_risk)})"
                ),
                actual=suggested_units,
            )
        )

    if daily_dd is None:
        checks.append(
            _check(
                "max_daily_loss_pct",
                "skipped",
                "recent_daily_drawdown_pct was not supplied",
                limit=max_daily,
            )
        )
    elif daily_dd >= max_daily:
        checks.append(
            _check(
                "max_daily_loss_pct",
                "fail",
                (
                    f"recent_daily_drawdown_pct {daily_dd} is at or above "
                    f"max_daily_loss_pct {max_daily}"
                ),
                actual=daily_dd,
                limit=max_daily,
            )
        )
    elif daily_dd >= max_daily * CAUTION_FRACTION:
        checks.append(
            _check(
                "max_daily_loss_pct",
                "caution",
                (
                    f"recent_daily_drawdown_pct {daily_dd} is at least "
                    f"{int(CAUTION_FRACTION * 100)}% of max_daily_loss_pct {max_daily}"
                ),
                actual=daily_dd,
                limit=max_daily,
            )
        )
    else:
        checks.append(
            _check(
                "max_daily_loss_pct",
                "pass",
                (
                    f"recent_daily_drawdown_pct {daily_dd} is below "
                    f"max_daily_loss_pct {max_daily}"
                ),
                actual=daily_dd,
                limit=max_daily,
            )
        )

    weekly_limit = max_daily * 2.0
    if weekly_dd is None:
        checks.append(
            _check(
                "weekly_drawdown",
                "skipped",
                "recent_weekly_drawdown_pct was not supplied",
                limit=_round(weekly_limit),
            )
        )
    elif weekly_dd >= weekly_limit:
        checks.append(
            _check(
                "weekly_drawdown",
                "fail",
                (
                    f"recent_weekly_drawdown_pct {weekly_dd} is at or above "
                    f"2 times max_daily_loss_pct ({_round(weekly_limit)})"
                ),
                actual=weekly_dd,
                limit=_round(weekly_limit),
            )
        )
    elif weekly_dd >= weekly_limit * CAUTION_FRACTION:
        checks.append(
            _check(
                "weekly_drawdown",
                "caution",
                (
                    f"recent_weekly_drawdown_pct {weekly_dd} is at least "
                    f"{int(CAUTION_FRACTION * 100)}% of the weekly guard {_round(weekly_limit)}"
                ),
                actual=weekly_dd,
                limit=_round(weekly_limit),
            )
        )
    else:
        checks.append(
            _check(
                "weekly_drawdown",
                "pass",
                (
                    f"recent_weekly_drawdown_pct {weekly_dd} is below the weekly guard "
                    f"{_round(weekly_limit)}"
                ),
                actual=weekly_dd,
                limit=_round(weekly_limit),
            )
        )

    if post_trade_heat_pct > max_heat:
        checks.append(
            _check(
                "max_heat_pct",
                "fail",
                (
                    f"post-trade portfolio heat {_round(post_trade_heat_pct)}% is above "
                    f"max_heat_pct {max_heat}"
                ),
                actual=_round(post_trade_heat_pct),
                limit=max_heat,
            )
        )
    elif post_trade_heat_pct >= max_heat * CAUTION_FRACTION:
        checks.append(
            _check(
                "max_heat_pct",
                "caution",
                (
                    f"post-trade portfolio heat {_round(post_trade_heat_pct)}% is at least "
                    f"{int(CAUTION_FRACTION * 100)}% of max_heat_pct {max_heat}"
                ),
                actual=_round(post_trade_heat_pct),
                limit=max_heat,
            )
        )
    else:
        checks.append(
            _check(
                "max_heat_pct",
                "pass",
                (
                    f"post-trade portfolio heat {_round(post_trade_heat_pct)}% is within "
                    f"max_heat_pct {max_heat}"
                ),
                actual=_round(post_trade_heat_pct),
                limit=max_heat,
            )
        )

    if r_multiple is None:
        checks.append(
            _check(
                "min_rr_ratio",
                "skipped",
                "target_price was not supplied, so reward-to-risk is not checked",
                limit=min_rr,
            )
        )
    elif r_multiple < min_rr:
        checks.append(
            _check(
                "min_rr_ratio",
                "fail",
                (
                    f"reward-to-risk {_round(r_multiple)} is below min_rr_ratio {min_rr}"
                ),
                actual=_round(r_multiple),
                limit=min_rr,
            )
        )
    elif r_multiple < min_rr * 1.1:
        checks.append(
            _check(
                "min_rr_ratio",
                "caution",
                (
                    f"reward-to-risk {_round(r_multiple)} is within 10% of min_rr_ratio {min_rr}"
                ),
                actual=_round(r_multiple),
                limit=min_rr,
            )
        )
    else:
        checks.append(
            _check(
                "min_rr_ratio",
                "pass",
                f"reward-to-risk {_round(r_multiple)} meets min_rr_ratio {min_rr}",
                actual=_round(r_multiple),
                limit=min_rr,
            )
        )

    if consecutive is None:
        checks.append(
            _check(
                "max_consecutive_losses_before_cooldown",
                "skipped",
                "consecutive_losses was not supplied",
                limit=max_losses,
            )
        )
    elif consecutive >= max_losses:
        checks.append(
            _check(
                "max_consecutive_losses_before_cooldown",
                "fail",
                (
                    f"consecutive_losses {consecutive} is at or above "
                    f"max_consecutive_losses_before_cooldown {max_losses}"
                ),
                actual=consecutive,
                limit=max_losses,
            )
        )
    elif consecutive == max_losses - 1:
        checks.append(
            _check(
                "max_consecutive_losses_before_cooldown",
                "caution",
                (
                    f"consecutive_losses {consecutive} is one below "
                    f"max_consecutive_losses_before_cooldown {max_losses}"
                ),
                actual=consecutive,
                limit=max_losses,
            )
        )
    else:
        checks.append(
            _check(
                "max_consecutive_losses_before_cooldown",
                "pass",
                (
                    f"consecutive_losses {consecutive} is below "
                    f"max_consecutive_losses_before_cooldown {max_losses}"
                ),
                actual=consecutive,
                limit=max_losses,
            )
        )

    risk_span = MAX_RISK_PCT - MIN_RISK_PCT
    risk_points = 30.0 * (risk_pct - MIN_RISK_PCT) / risk_span
    if stop_distance_pct < 0.25:
        stop_points = 15.0
        stop_formula = "15 if stop_distance_pct < 0.25 else tiered"
    elif stop_distance_pct < 0.5:
        stop_points = 8.0
        stop_formula = "8 if 0.25 <= stop_distance_pct < 0.5"
    elif stop_distance_pct > 15:
        stop_points = 12.0
        stop_formula = "12 if stop_distance_pct > 15"
    elif stop_distance_pct > 8:
        stop_points = 6.0
        stop_formula = "6 if 8 < stop_distance_pct <= 15"
    else:
        stop_points = 2.0
        stop_formula = "2 if 0.5 <= stop_distance_pct <= 8"
    heat_points = 25.0 * min(1.0, post_trade_heat_pct / max_heat)
    daily_for_score = 0.0 if daily_dd is None else daily_dd
    drawdown_points = 20.0 * min(1.0, daily_for_score / max_daily)
    streak_for_score = 0 if consecutive is None else consecutive
    streak_points = 15.0 * min(1.0, streak_for_score / max_losses)
    if r_multiple is None:
        rr_points = 5.0
        rr_formula = "5 when target_price is omitted"
    elif r_multiple < min_rr:
        rr_points = 15.0
        rr_formula = "15 when reward_to_risk < min_rr_ratio"
    elif r_multiple < 2.0:
        rr_points = 8.0
        rr_formula = "8 when min_rr_ratio <= reward_to_risk < 2"
    else:
        rr_points = 2.0
        rr_formula = "2 when reward_to_risk >= 2"
    concentration = suggested_notional / equity
    concentration_points = 10.0 * min(1.0, concentration)

    breakdown = [
        _component(
            "risk_per_trade",
            risk_points,
            "30 * (risk_per_trade_pct - 0.05) / (10 - 0.05)",
            {"risk_per_trade_pct": risk_pct},
        ),
        _component(
            "stop_distance",
            stop_points,
            stop_formula,
            {"stop_distance_pct": _round(stop_distance_pct)},
        ),
        _component(
            "portfolio_heat",
            heat_points,
            "25 * min(1, post_trade_portfolio_heat_pct / max_heat_pct)",
            {
                "post_trade_portfolio_heat_pct": _round(post_trade_heat_pct),
                "max_heat_pct": max_heat,
            },
        ),
        _component(
            "daily_drawdown",
            drawdown_points,
            "20 * min(1, recent_daily_drawdown_pct / max_daily_loss_pct); 0 if omitted",
            {
                "recent_daily_drawdown_pct": daily_dd,
                "max_daily_loss_pct": max_daily,
            },
        ),
        _component(
            "loss_streak",
            streak_points,
            "15 * min(1, consecutive_losses / max_consecutive_losses_before_cooldown); 0 if omitted",
            {
                "consecutive_losses": consecutive,
                "max_consecutive_losses_before_cooldown": max_losses,
            },
        ),
        _component(
            "reward_to_risk",
            rr_points,
            rr_formula,
            {"reward_to_risk": None if r_multiple is None else _round(r_multiple), "min_rr_ratio": min_rr},
        ),
        _component(
            "notional_concentration",
            concentration_points,
            "10 * min(1, suggested_notional / account_equity)",
            {
                "suggested_notional": _round(suggested_notional, 4),
                "account_equity": equity,
            },
        ),
    ]
    raw_score = sum(item["points"] for item in breakdown)
    risk_score = int(max(0, min(100, round(raw_score))))

    statuses = {item["status"] for item in checks}
    if "fail" in statuses:
        overall = "block"
    elif "caution" in statuses:
        overall = "caution"
    else:
        overall = "pass"

    return {
        "disclaimer": DISCLAIMER,
        "side": side,
        "account_equity": equity,
        "risk_per_trade_pct": risk_pct,
        "entry_price": entry,
        "stop_loss_price": stop,
        "target_price": target,
        "unit_risk": _round(unit_risk),
        "dollar_risk_budget": _round(dollar_risk_budget, 4),
        "dollar_risk": _round(actual_dollar_risk, 4),
        "stop_distance": _round(stop_distance),
        "stop_distance_pct": _round(stop_distance_pct),
        "suggested_max_units": suggested_units,
        "suggested_max_units_exact": _round(exact_units),
        "suggested_notional": _round(suggested_notional, 4),
        "reward_to_risk": None if r_multiple is None else _round(r_multiple),
        "current_portfolio_heat_pct": _round(current_heat_pct),
        "portfolio_heat_source": heat_source,
        "post_trade_portfolio_heat_pct": _round(post_trade_heat_pct),
        "rule_limits": limits,
        "rule_checks": checks,
        "overall_status": overall,
        "risk_score": risk_score,
        "risk_score_breakdown": breakdown,
        "open_positions_count": len(positions),
    }
