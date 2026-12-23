"""Catalyst calendar: FOMC/CPI windows and UK RNS inclusion."""

from datetime import date

from fastapi.testclient import TestClient

import main
from tests.test_payment_settlement import Recorder, _x402_headers
from trading_catalysts import CatalystQueryError, build_calendar, macro_events
from uk_rns import RnsService


class _FakeRns(RnsService):
    def __init__(self):
        self.calls = []

    async def search(self, **kwargs):
        self.calls.append(kwargs)
        return {
            "licence": "NSM-Terms-of-Use",
            "attribution": "Announcement metadata from the National Storage Mechanism.",
            "sources": [{"name": "National Storage Mechanism"}],
            "results": [
                {
                    "id": "abc",
                    "ticker": kwargs.get("ticker") or "AZN",
                    "company": "ASTRAZENECA PLC",
                    "headline": "AstraZeneca trading update",
                    "category": "trading_update",
                    "published_at": "2026-12-15T07:00:03Z",
                    "url": "https://data.fca.org.uk/artefacts/NSM/RNS/abc.html",
                    "source": "RNS",
                }
            ],
        }


def test_macro_window_includes_published_fomc_and_cpi():
    events = macro_events(start=date(2026, 12, 1), end=date(2026, 12, 15))
    types = {(item["type"], item["date"]) for item in events}
    assert ("fomc", "2026-12-09") in types
    assert ("cpi", "2026-12-10") in types
    later = macro_events(start=date(2027, 1, 1), end=date(2027, 1, 31))
    later_types = {(item["type"], item["date"]) for item in later}
    assert ("cpi", "2027-01-13") in later_types
    assert ("fomc", "2027-01-27") in later_types


def test_calendar_includes_uk_rns_for_uk_ticker():
    service = _FakeRns()
    payload = __import__("asyncio").run(
        build_calendar(
            rns_service=service,
            ticker="AZN",
            days=14,
            type="all",
            today=date(2026, 12, 21),
        )
    )
    assert payload["uk_rns_count"] == 1
    assert any(item["type"] == "uk_rns" for item in payload["events"])
    assert service.calls[0]["ticker"] == "AZN"
    assert payload["disclaimer"].startswith("Deterministic risk math only")


def test_spy_macro_skips_rns_and_bad_days_raise():
    service = _FakeRns()
    payload = __import__("asyncio").run(
        build_calendar(
            rns_service=service,
            ticker="SPY",
            days=30,
            type="all",
            today=date(2026, 12, 21),
        )
    )
    assert service.calls == []
    assert payload["uk_rns_count"] == 0
    assert any(item["type"] == "cpi" for item in payload["events"])

    try:
        __import__("asyncio").run(
            build_calendar(rns_service=service, days=91, today=date(2026, 12, 21))
        )
        assert False, "expected CatalystQueryError"
    except CatalystQueryError:
        pass


def test_catalyst_route_payment_and_query(monkeypatch):
    recorder = Recorder()
    recorder.install(monkeypatch)
    fake = _FakeRns()
    monkeypatch.setattr(main, "rns_service", fake)
    client = TestClient(main.app)

    unpaid = client.get("/v1/trading/catalysts", params={"days": 21})
    assert unpaid.status_code == 402

    paid = client.get(
        "/v1/trading/catalysts",
        params={"ticker": "AZN", "days": 21, "type": "all"},
        headers=_x402_headers(),
    )
    assert paid.status_code == 200, paid.text
    body = paid.json()
    assert body["auth_method"] == "x402"
    assert body["uk_rns_count"] == 1
    assert len(recorder.settled) == 1

    bad = client.get(
        "/v1/trading/catalysts",
        params={"days": 120},
        headers=_x402_headers(),
    )
    assert bad.status_code == 400
    assert len(recorder.settled) == 1


def test_discovery_documents_include_trading_routes():
    client = TestClient(main.app)
    llms = client.get("/llms.txt").text
    assert "/v1/trading/risk-score" in llms
    assert "/v1/trading/catalysts" in llms
    assert "/v1/plans" in llms
    card = client.get("/.well-known/agent-card.json").json()
    urls = {item["url"] for item in card["services"]}
    assert "https://api.terradeed.co.uk/v1/trading/risk-score" in urls
    assert "https://api.terradeed.co.uk/v1/trading/catalysts" in urls
    assert "https://api.terradeed.co.uk/v1/plans" in urls
    x402 = client.get("/.well-known/x402").json()
    paths = {item["path"] for item in x402["resources"]}
    assert "/v1/trading/risk-score" in paths
    assert "/v1/trading/catalysts" in paths
    plans = client.get("/v1/plans")
    assert plans.status_code == 200
    names = {item["id"] for item in plans.json()["monthly_api_key"]["plans"]}
    assert names == {"starter", "quant", "scale"}
