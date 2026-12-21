"""UK RNS feed: NSM payloads in, announcement cards out.

No network. Upstream replies come from httpx.MockTransport.
"""

import base64
import json

import httpx
import pytest
from fastapi.testclient import TestClient

import main
from uk_rns import (
    ATTRIBUTION,
    LICENCE,
    RnsQueryError,
    RnsService,
    RnsUpstreamError,
    classify_category,
    excerpt_from_html,
    normalise_hit,
)

DASHES = ("\u2014", "\u2013", "--")

AZN_HTML = """
<html><head><style>body { color: red; }</style></head>
<body>
<p>National Storage Mechanism | Additional information</p>
<p>RNS Number : 1234A</p>
<p>AstraZeneca PLC</p>
<p>TIDM: AZN</p>
<p>AstraZeneca today announces that the Board has approved a trading update
for the full year, with revenue ahead of previous guidance.</p>
</body></html>
"""

BARC_HTML = """
<html><body>
<p>Barclays PLC Form 8.5 dealing disclosure for Melrose Industries PLC.</p>
</body></html>
"""


def _hit(
    *,
    disclosure_id="e78f2026-4c88-4370-93ff-62d7303ab74a",
    company="ASTRAZENECA PLC",
    headline="AstraZeneca to acquire Rhythm Pharmaceuticals",
    type_name="Acquisition",
    type_code="ACQ",
    category_group="Mergers and acquisitions",
    published="2026-12-15T07:00:03Z",
    source="RNS",
    lei="PY6ZZQWO2IZFZC3IOL08",
    download=None,
    latest="Y",
):
    download = download or f"NSM/RNS/{disclosure_id}.html"
    return {
        "_source": {
            "disclosure_id": disclosure_id,
            "company": company,
            "headline": headline,
            "type": type_name,
            "type_code": type_code,
            "category_group": category_group,
            "publication_date": published,
            "source": source,
            "lei": lei,
            "download_link": download,
            "latest_flag": latest,
        }
    }


def _search_body(hits, total=None):
    return {"hits": {"total": {"value": total if total is not None else len(hits)}, "hits": hits}}


class _Router:
    def __init__(self, hits=None, status=200, figi=None, issuer=None, html=None):
        self.hits = hits if hits is not None else [_hit()]
        self.status = status
        self.figi = figi or {
            "AZN": {"name": "ASTRAZENECA PLC", "ticker": "AZN"},
            "BARC": {"name": "BARCLAYS PLC", "ticker": "BARC"},
            "RR/": {"name": "ROLLS-ROYCE HOLDINGS PLC", "ticker": "RR/"},
        }
        self.issuer = issuer or {
            "ASTRAZENECA PLC": {"entity_name": "ASTRAZENECA PLC", "lei": "PY6ZZQWO2IZFZC3IOL08"},
            "BARCLAYS PLC": {"entity_name": "BARCLAYS PLC", "lei": "213800LBQA1Y9L22JB70"},
            "ROLLS-ROYCE HOLDINGS PLC": {
                "entity_name": "ROLLS-ROYCE HOLDINGS PLC",
                "lei": "213800EC7997ZBLZJH69",
            },
        }
        self.html = html or {}
        self.calls = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        self.calls.append((request.method, url, request.content))
        if self.status != 200 and "api.data.fca.org.uk/search" in url:
            return httpx.Response(self.status, text="down")
        if "api.openfigi.com" in url:
            payload = json.loads(request.content.decode())
            ticker = payload[0]["idValue"]
            mapped = self.figi.get(ticker)
            if not mapped:
                return httpx.Response(200, json=[{"warning": "No identifier found."}])
            return httpx.Response(200, json=[{"data": [mapped]}])
        if "index=issuer-index" in url:
            payload = json.loads(request.content.decode())
            name = payload["issuerSearch"][0]["value"]
            row = self.issuer.get(name)
            hits = [{"_source": row}] if row else []
            return httpx.Response(200, json=_search_body(hits))
        if "index=nsm-search" in url:
            payload = json.loads(request.content.decode())
            criteria = ((payload.get("criteriaObj") or {}).get("criteria")) or []
            hits = list(self.hits)
            for item in criteria:
                if item.get("name") == "lei":
                    wanted = item["value"][0] if isinstance(item["value"], list) else item["value"]
                    hits = [hit for hit in hits if hit["_source"].get("lei") == wanted]
                if item.get("name") == "company":
                    wanted = str(item["value"]).upper()
                    hits = [
                        hit
                        for hit in hits
                        if wanted in (hit["_source"].get("company") or "").upper()
                    ]
            date_criteria = ((payload.get("criteriaObj") or {}).get("dateCriteria")) or []
            if date_criteria:
                start = date_criteria[0]["value"]["from"]
                hits = [
                    hit
                    for hit in hits
                    if (hit["_source"].get("publication_date") or "") >= start
                ]
            size = payload.get("size") or 20
            start_at = payload.get("from") or 0
            return httpx.Response(200, json=_search_body(hits[start_at : start_at + size]))
        if "data.fca.org.uk/artefacts/" in url:
            for key, body in self.html.items():
                if key in url:
                    return httpx.Response(200, text=body, headers={"content-type": "text/html"})
            return httpx.Response(200, text=AZN_HTML, headers={"content-type": "text/html"})
        return httpx.Response(404, json={"error": "unexpected host"})


def _service(router=None, **kwargs):
    router = router or _Router()
    defaults = {"transport": httpx.MockTransport(router), "min_interval": 0}
    defaults.update(kwargs)
    return RnsService(**defaults), router


def test_normalise_hit_keeps_public_fields_and_nulls():
    card = normalise_hit(_hit())
    assert card["id"] == "e78f2026-4c88-4370-93ff-62d7303ab74a"
    assert card["ticker"] is None
    assert card["company"] == "ASTRAZENECA PLC"
    assert card["headline"] == "AstraZeneca to acquire Rhythm Pharmaceuticals"
    assert card["category"] == "ma"
    assert card["published_at"] == "2026-12-15T07:00:03Z"
    assert card["summary"] is None
    assert card["url"].endswith("/NSM/RNS/e78f2026-4c88-4370-93ff-62d7303ab74a.html")
    assert card["source"] == "RNS"


def test_normalise_hit_drops_unusable_and_superseded():
    assert normalise_hit({"_source": {"headline": "No id"}}) is None
    assert normalise_hit(_hit(latest="N")) is None
    bad = _hit()
    bad["_source"]["download_link"] = "https://evil.example/x"
    assert normalise_hit(bad) is None


def test_classify_category_from_type_and_headline():
    assert classify_category(
        headline="Trading Update", type_name="Trading Statement", type_code="TST", category_group="Financial Results"
    ) == "trading_update"
    assert classify_category(
        headline="Final Results", type_name="Final Results", type_code="FR", category_group="Financial Results"
    ) == "results"
    assert classify_category(
        headline="Director/PDMR Shareholding",
        type_name="Director/PDMR Shareholding",
        type_code="RDS",
        category_group="Holdings",
    ) == "director_dealing"
    assert classify_category(
        headline="Contract win with NHS trust",
        type_name="Miscellaneous",
        type_code="MSCL",
        category_group="Miscellaneous",
    ) == "contract"
    assert classify_category(
        headline="Form 8.3", type_name="Form 8.3", type_code="RET", category_group="Mergers and acquisitions"
    ) == "ma"
    assert classify_category(
        headline="Net Asset Value(s)", type_name="Net Asset Value(s)", type_code="NAV", category_group="Investment Funds"
    ) == "other"


def test_excerpt_strips_markup_and_css():
    summary = excerpt_from_html(AZN_HTML)
    assert summary is not None
    assert "color: red" not in summary
    assert "<p>" not in summary
    assert "trading update" in summary.lower()
    assert excerpt_from_html("<html><style>x{}</style></html>") is None


@pytest.mark.asyncio
async def test_pdf_documents_leave_summary_null():
    pdf_hit = _hit(
        disclosure_id="pdf-doc-1",
        download="NSM/RNS/pdf-doc-1.pdf",
        headline="Annual report",
        type_name="Annual Financial Report",
        type_code="ACS",
        category_group="Financial Results",
    )

    class PdfRouter(_Router):
        def __call__(self, request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if "pdf-doc-1.pdf" in url:
                return httpx.Response(
                    200,
                    content=b"%PDF-1.3 binary",
                    headers={"content-type": "application/pdf"},
                )
            return super().__call__(request)

    service, _ = _service(PdfRouter(hits=[pdf_hit]))
    payload = await service.search(limit=1)
    assert payload["results"][0]["summary"] is None
    assert payload["results"][0]["url"].endswith(".pdf")


@pytest.mark.asyncio
async def test_search_returns_licensed_schema_and_summaries():
    service, router = _service()
    payload = await service.search(limit=5)
    assert payload["licence"] == LICENCE
    assert payload["attribution"] == ATTRIBUTION
    assert payload["sources"][0]["name"] == "National Storage Mechanism"
    assert payload["stale"] is False
    assert payload["count"] == 1
    card = payload["results"][0]
    assert set(card) == {
        "id",
        "ticker",
        "company",
        "headline",
        "category",
        "published_at",
        "summary",
        "url",
        "source",
    }
    assert card["summary"]
    assert "trading update" in card["summary"].lower()
    assert card["ticker"] == "AZN"
    assert any("index=nsm-search" in url for _method, url, _body in router.calls)


@pytest.mark.asyncio
async def test_filters_ticker_q_category_and_limit():
    hits = [
        _hit(),
        _hit(
            disclosure_id="aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
            headline="Trading Update",
            type_name="Trading Statement",
            type_code="TST",
            category_group="Financial Results",
            published="2026-12-10T07:00:00Z",
        ),
        _hit(
            disclosure_id="bbbbbbbb-cccc-dddd-eeee-ffffffffffff",
            company="BARCLAYS PLC",
            headline="Director/PDMR Shareholding",
            type_name="Director/PDMR Shareholding",
            type_code="RDS",
            category_group="Holdings",
            lei="213800LBQA1Y9L22JB70",
            published="2026-12-11T08:00:00Z",
        ),
        _hit(
            disclosure_id="cccccccc-dddd-eeee-ffff-000000000000",
            headline="Contract win for oncology supply",
            type_name="Miscellaneous",
            type_code="MSCL",
            category_group="Miscellaneous",
            published="2026-12-09T08:00:00Z",
        ),
    ]
    router = _Router(hits=hits, html={"BARCLAYS": BARC_HTML})
    service, _ = _service(router)

    ticker = await service.search(ticker="AZN", limit=10)
    assert ticker["query"]["ticker"] == "AZN"
    assert ticker["query"]["lei"] == "PY6ZZQWO2IZFZC3IOL08"
    assert {item["company"] for item in ticker["results"]} == {"ASTRAZENECA PLC"}
    assert all(item["ticker"] == "AZN" for item in ticker["results"])

    keyword = await service.search(q="Rhythm", limit=10)
    assert [item["headline"] for item in keyword["results"]] == [
        "AstraZeneca to acquire Rhythm Pharmaceuticals"
    ]

    category = await service.search(category="trading_update", limit=10)
    assert [item["category"] for item in category["results"]] == ["trading_update"]

    limited = await service.search(limit=2)
    assert len(limited["results"]) == 2

    dated = await service.search(from_date="2026-12-12", limit=10)
    assert all(item["published_at"] >= "2026-12-12T00:00:00Z" for item in dated["results"])

    dotted = await service.search(ticker="RR.", limit=5)
    assert dotted["query"]["ticker"] == "RR."
    assert dotted["results"] == []


@pytest.mark.asyncio
async def test_since_alias_and_unknown_ticker_is_empty():
    service, _ = _service()
    payload = await service.search(since="2026-12-01", limit=5)
    assert payload["query"]["from_date"] == "2026-12-01T00:00:00Z"
    empty = await service.search(ticker="ZZZZ", limit=5)
    assert empty["results"] == []
    assert empty["licence"] == LICENCE


@pytest.mark.asyncio
async def test_identical_searches_are_cached():
    service, router = _service()
    await service.search(q="Rhythm")
    first = len(router.calls)
    await service.search(q="Rhythm")
    assert len(router.calls) == first


@pytest.mark.asyncio
async def test_stale_cache_is_served_when_nsm_is_down():
    class Clock:
        t = 0.0

        def __call__(self):
            return self.t

    clock = Clock()
    state = {"ok": True}
    inner = _Router()

    def handler(request: httpx.Request) -> httpx.Response:
        if not state["ok"] and "index=nsm-search" in str(request.url):
            return httpx.Response(500, text="down")
        return inner(request)

    service = RnsService(
        transport=httpx.MockTransport(handler), min_interval=0, cache_ttl=10, mono=clock
    )
    first = await service.search(limit=5)
    state["ok"] = False
    clock.t = 100
    again = await service.search(limit=5)
    assert first["stale"] is False
    assert again["stale"] is True
    assert again["results"] == first["results"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kwargs",
    [
        {"limit": 0},
        {"limit": 26},
        {"category": "dividend"},
        {"q": "x" * 161},
        {"ticker": "not a ticker!!"},
        {"from_date": "15/12/2026"},
        {"from_date": "2026-12-01", "since": "2026-12-02"},
    ],
)
async def test_bad_input_is_rejected(kwargs):
    service, _ = _service()
    with pytest.raises(RnsQueryError):
        await service.search(**kwargs)


@pytest.mark.asyncio
async def test_upstream_error_raises_without_cache():
    service, _ = _service(_Router(status=500))
    with pytest.raises(RnsUpstreamError):
        await service.search(limit=5)


# --- route -----------------------------------------------------------------

def _paid_service():
    service, _router = _service()
    return service


def test_unpaid_rns_returns_402_with_two_cent_requirements():
    response = TestClient(main.app).get("/v1/uk/rns", params={"limit": 5})
    assert response.status_code == 402
    decoded = json.loads(base64.b64decode(response.headers["payment-required"]))
    assert decoded["x402Version"] == 2
    accepts = decoded["accepts"][0]
    assert accepts["amount"] == "20000"
    assert accepts["payTo"] == main.PAY_TO
    assert accepts["asset"] == main.USDC_BASE
    assert accepts["network"] == "eip155:8453"
    assert decoded["resource"]["url"] == f"{main.BASE_URL}/v1/uk/rns"
    assert "bazaar" in decoded["extensions"]


def test_paid_route_schema_and_filters(monkeypatch):
    from tests.test_payment_settlement import Recorder, _x402_headers

    recorder = Recorder()
    recorder.install(monkeypatch)
    monkeypatch.setattr(main, "rns_service", _paid_service())
    client = TestClient(main.app)
    response = client.get(
        "/v1/uk/rns",
        params={"ticker": "AZN", "q": "Rhythm", "category": "ma", "limit": 5},
        headers=_x402_headers(),
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["auth_method"] == "x402"
    assert body["licence"] == LICENCE
    assert body["results"]
    card = body["results"][0]
    assert card["category"] == "ma"
    assert card["ticker"] == "AZN"
    assert "Rhythm" in card["headline"]
    assert len(recorder.settled) == 1
    assert recorder.verified[0]["requirements"].amount == "20000"


def test_route_maps_query_and_upstream_errors(monkeypatch):
    from tests.test_payment_settlement import Recorder, _x402_headers

    recorder = Recorder()
    recorder.install(monkeypatch)
    monkeypatch.setattr(main, "rns_service", _paid_service())
    client = TestClient(main.app)
    bad = client.get("/v1/uk/rns", params={"limit": 50}, headers=_x402_headers())
    assert bad.status_code == 400
    assert recorder.settled == []

    monkeypatch.setattr(main, "rns_service", _service(_Router(status=500))[0])
    down = client.get("/v1/uk/rns", params={"q": "fail"}, headers=_x402_headers())
    assert down.status_code == 502
    assert recorder.settled == []


def test_discovery_documents_include_rns_and_grants():
    client = TestClient(main.app)
    llms = client.get("/llms.txt").text
    well_known = client.get("/.well-known/llms.txt").text
    assert "/v1/uk/rns" in llms
    assert "/v1/uk/grants" in llms
    assert llms == well_known
    card = client.get("/.well-known/agent-card.json")
    assert card.status_code == 200
    assert card.headers["content-type"].startswith("application/json")
    document = card.json()
    urls = {item["url"] for item in document["services"]}
    assert "https://api.terradeed.co.uk/v1/uk/rns" in urls
    assert "https://api.terradeed.co.uk/v1/uk/grants" in urls
    schema = client.get("/openapi.json").json()
    operation = schema["paths"]["/v1/uk/rns"]["get"]
    names = {p["name"] for p in operation["parameters"]}
    assert {"ticker", "q", "category", "from_date", "since", "limit"} <= names
    text = operation["description"] + schema["info"]["description"] + llms
    for dash in DASHES:
        assert dash not in operation["description"]
        assert dash not in schema["info"]["description"]
    x402 = client.get("/.well-known/x402").json()
    paths = {item["path"] for item in x402["resources"]}
    assert "/v1/uk/rns" in paths
