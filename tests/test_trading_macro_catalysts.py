"""Catalyst calendar: published macro dates, earnings cache, fallback, and payment."""

import secrets
from datetime import date

import httpx
from fastapi.testclient import TestClient

import main
from tests.test_payment_settlement import Recorder, _x402_headers
from trading_macro_catalysts import (
    MacroCatalystQueryError,
    MacroCatalystService,
    macro_events,
    parse_stockanalysis_earnings,
    parse_symbols,
    parse_yahoo_earnings,
)

YAHOO_AAPL = {
    "quoteSummary": {
        "result": [
            {
                "calendarEvents": {
                    "earnings": {
                        "earningsDate": [{"raw": 1801170000, "fmt": "2027-01-28"}],
                        "isEarningsDateEstimate": True,
                    }
                }
            }
        ],
        "error": None,
    }
}


def _yahoo_transport(*, yahoo_status=200, yahoo_body=None, stock_html=None, stock_status=200):
    calls = {"yahoo": 0, "stock": 0, "crumb": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "getcrumb" in url:
            calls["crumb"] += 1
            return httpx.Response(200, text="testcrumb")
        if "fc.yahoo.com" in url:
            return httpx.Response(404, text="")
        if "quoteSummary" in url:
            calls["yahoo"] += 1
            if yahoo_status != 200:
                return httpx.Response(yahoo_status, json={"error": "down"})
            return httpx.Response(200, json=yahoo_body if yahoo_body is not None else YAHOO_AAPL)
        if "stockanalysis.com" in url:
            calls["stock"] += 1
            if stock_html is None:
                return httpx.Response(stock_status, text="")
            return httpx.Response(stock_status, text=stock_html)
        return httpx.Response(404, text="missing")

    transport = httpx.MockTransport(handler)
    transport.calls = calls  # type: ignore[attr-defined]
    return transport


def test_macro_window_includes_published_fomc_cpi_nfp_and_boe():
    events = macro_events(start=date(2026, 12, 1), end=date(2026, 12, 20))
    types = {(item["type"], item["date"]) for item in events}
    assert ("fomc", "2026-12-09") in types
    assert ("cpi", "2026-12-10") in types
    assert ("nfp", "2026-12-04") in types
    assert ("boe", "2026-12-17") in types
    later = macro_events(start=date(2027, 1, 1), end=date(2027, 1, 31))
    later_types = {(item["type"], item["date"]) for item in later}
    assert ("cpi", "2027-01-13") in later_types
    assert ("fomc", "2027-01-27") in later_types
    assert ("nfp", "2027-01-08") in later_types


def test_symbol_and_days_validation():
    assert parse_symbols("aapl, NVDA, aapl") == ["AAPL", "NVDA"]
    try:
        parse_symbols("AAPL,NVDA,SPY,QQQ,IWM,DIA,MSFT,AMZN,META,TSLA,AMD")
        assert False, "expected MacroCatalystQueryError"
    except MacroCatalystQueryError:
        pass
    try:
        parse_symbols("not a ticker")
        assert False, "expected MacroCatalystQueryError"
    except MacroCatalystQueryError:
        pass


def test_yahoo_parser_and_stockanalysis_parser():
    parsed = parse_yahoo_earnings(YAHOO_AAPL, "AAPL")
    assert parsed["dates"] == ["2027-01-28"]
    assert parsed["is_estimate"] is True
    html = 'foo earningsDate:"Jan 28, 2027", earningsDateLabel:"Est. Earnings"'
    fallback = parse_stockanalysis_earnings(html, "AAPL")
    assert fallback["dates"] == ["2027-01-28"]
    empty = parse_stockanalysis_earnings("<html></html>", "SPY")
    assert empty["dates"] == []


def test_calendar_uses_mocked_yahoo_and_caches():
    transport = _yahoo_transport()
    service = MacroCatalystService(transport=transport, min_interval=0)
    payload = __import__("asyncio").run(
        service.build_calendar(
            symbols="AAPL",
            days=30,
            include_macro=True,
            today=date(2027, 1, 22),
        )
    )
    assert payload["earnings_count"] == 1
    assert any(item["type"] == "earnings" and item["date"] == "2027-01-28" for item in payload["events"])
    assert payload["source_status"]["earnings"]["AAPL"]["status"] == "ok"
    assert payload["source_status"]["earnings"]["AAPL"]["cached"] is False
    first_yahoo = transport.calls["yahoo"]
    assert first_yahoo == 1

    again = __import__("asyncio").run(
        service.build_calendar(
            symbols="AAPL",
            days=30,
            include_macro=False,
            today=date(2027, 1, 22),
        )
    )
    assert again["source_status"]["earnings"]["AAPL"]["cached"] is True
    assert transport.calls["yahoo"] == first_yahoo
    assert again["macro_count"] == 0


def test_fallback_and_honest_unavailable_status():
    html = 'earningsDate:"Jan 28, 2027", earningsDateLabel:"Est. Earnings"'
    transport = _yahoo_transport(yahoo_status=503, stock_html=html)
    service = MacroCatalystService(transport=transport, min_interval=0)
    payload = __import__("asyncio").run(
        service.build_calendar(
            symbols="AAPL",
            days=14,
            include_macro=False,
            today=date(2027, 1, 22),
        )
    )
    assert payload["source_status"]["earnings"]["AAPL"]["source"] == "stockanalysis"
    assert payload["earnings_count"] == 1

    down = _yahoo_transport(yahoo_status=500, stock_status=500)
    failed = MacroCatalystService(transport=down, min_interval=0)
    empty = __import__("asyncio").run(
        failed.build_calendar(
            symbols="NVDA",
            days=7,
            include_macro=False,
            today=date(2027, 1, 22),
        )
    )
    status = empty["source_status"]["earnings"]["NVDA"]
    assert status["status"] == "unavailable"
    assert status["dates_found"] == []
    assert empty["events"] == []
    assert empty["earnings_status"] == "unavailable"

    blank = _yahoo_transport(yahoo_status=500, stock_html="<html>no date</html>", stock_status=200)
    empty_page = MacroCatalystService(transport=blank, min_interval=0)
    none_listed = __import__("asyncio").run(
        empty_page.build_calendar(
            symbols="SPY",
            days=7,
            include_macro=False,
            today=date(2027, 1, 22),
        )
    )
    spy = none_listed["source_status"]["earnings"]["SPY"]
    assert spy["status"] == "empty"
    assert spy["dates_found"] == []
    assert none_listed["events"] == []


def test_bad_days_and_missing_symbols_raise():
    service = MacroCatalystService(transport=_yahoo_transport(), min_interval=0)
    try:
        __import__("asyncio").run(
            service.build_calendar(days=31, today=date(2026, 12, 21))
        )
        assert False, "expected MacroCatalystQueryError"
    except MacroCatalystQueryError:
        pass
    try:
        __import__("asyncio").run(
            service.build_calendar(include_macro=False, today=date(2026, 12, 21))
        )
        assert False, "expected MacroCatalystQueryError"
    except MacroCatalystQueryError:
        pass


def test_catalyst_route_payment_and_query(monkeypatch):
    recorder = Recorder()
    recorder.install(monkeypatch)
    service = MacroCatalystService(transport=_yahoo_transport(), min_interval=0)
    monkeypatch.setattr(main, "macro_catalyst_service", service)
    client = TestClient(main.app)

    unpaid = client.get("/v1/trading/macro-catalysts", params={"days": 7})
    assert unpaid.status_code == 402

    paid = client.get(
        "/v1/trading/macro-catalysts",
        params={"symbols": "AAPL", "days": 30, "include_macro": True},
        headers=_x402_headers(),
    )
    assert paid.status_code == 200, paid.text
    body = paid.json()
    assert body["auth_method"] == "x402"
    assert "source_status" in body
    assert len(recorder.settled) == 1

    bad = client.get(
        "/v1/trading/macro-catalysts",
        params={"days": 31},
        headers=_x402_headers(),
    )
    assert bad.status_code == 400
    assert len(recorder.settled) == 1


def test_monthly_stripe_key_on_catalysts(monkeypatch):
    service = MacroCatalystService(transport=_yahoo_transport(), min_interval=0)
    monkeypatch.setattr(main, "macro_catalyst_service", service)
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
    response = client.get(
        "/v1/trading/macro-catalysts",
        params={"days": 7, "include_macro": True},
        headers={"Authorization": f"Bearer {raw}"},
    )
    assert response.status_code == 200, response.text
    assert response.json()["auth_method"] == "api_key"
    assert response.json()["quota_remaining"] == 1


def test_discovery_documents_include_trading_routes():
    client = TestClient(main.app)
    llms = client.get("/llms.txt").text
    assert "/v1/trading/risk-score" in llms
    assert "/v1/trading/catalysts" in llms
    assert "/v1/trading/position-risk" in llms
    assert "/v1/trading/macro-catalysts" in llms
    assert "/v1/plans" in llms
    card = client.get("/.well-known/agent-card.json").json()
    urls = {item["url"] for item in card["services"]}
    assert "https://api.terradeed.co.uk/v1/trading/risk-score" in urls
    assert "https://api.terradeed.co.uk/v1/trading/catalysts" in urls
    assert "https://api.terradeed.co.uk/v1/trading/position-risk" in urls
    assert "https://api.terradeed.co.uk/v1/trading/macro-catalysts" in urls
    assert "https://api.terradeed.co.uk/v1/plans" in urls
    scrape = next(item for item in card["services"] if item["url"].endswith("/v1/scrape"))
    assert "network" in scrape.get("description", "").lower()
    x402 = client.get("/.well-known/x402").json()
    paths = {item["path"] for item in x402["resources"]}
    assert "/v1/trading/risk-score" in paths
    assert "/v1/trading/catalysts" in paths
    assert "/v1/trading/position-risk" in paths
    assert "/v1/trading/macro-catalysts" in paths
    plans = client.get("/v1/plans")
    assert plans.status_code == 200
    names = {item["id"] for item in plans.json()["monthly_api_key"]["plans"]}
    assert names == {"starter", "quant", "scale"}
