"""UK grants feed: GOV.UK Search API in, short scheme summaries out.

No network. GOV.UK replies come from httpx.MockTransport.
"""

import httpx
import pytest
from fastapi.testclient import TestClient

import main
from uk_grants import GrantsQueryError, GrantsService, GrantsUpstreamError, normalise_result

DASHES = ("\u2014", "\u2013", "--")


def _hit(title="SWEF Business Grant", link="/business-finance-support/swef-business-grant", **extra):
    hit = {
        "title": title,
        "description": "Grants for small businesses in the South West.",
        "link": link,
        "public_timestamp": "2026-11-13T10:00:00Z",
        "types_of_support": ["grant"],
        "regions": ["south-west"],
        "industries": ["construction"],
        "business_sizes": ["under-10"],
        "organisations": [{"title": "Department for Business and Trade", "acronym": "DBT"}],
        "index": "govuk",
        "es_score": None,
    }
    hit.update(extra)
    return hit


def _service(hits=None, status=200, seen=None, total=None):
    hits = [_hit()] if hits is None else hits

    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        if status != 200:
            return httpx.Response(status, text="nope")
        return httpx.Response(
            200,
            json={"results": hits, "total": total if total is not None else len(hits), "start": 0},
        )

    return GrantsService(transport=httpx.MockTransport(handler), min_interval=0)


def test_normalise_result_keeps_the_public_fields_only():
    result = normalise_result(_hit())
    assert result == {
        "title": "SWEF Business Grant",
        "summary": "Grants for small businesses in the South West.",
        "url": "https://www.gov.uk/business-finance-support/swef-business-grant",
        "types_of_support": ["grant"],
        "regions": ["south-west"],
        "industries": ["construction"],
        "business_sizes": ["under-10"],
        "listed_by": "Department for Business and Trade",
        "last_updated": "2026-11-13T10:00:00Z",
    }


def test_normalise_result_drops_unusable_hits():
    assert normalise_result({"title": "", "link": "/x"}) is None
    assert normalise_result({"title": "No link"}) is None
    assert normalise_result({"title": "Offsite", "link": "https://evil.example/x"}) is None
    assert normalise_result({"title": "Protocol relative", "link": "//evil.example/x"}) is None
    assert normalise_result(["not", "a", "dict"]) is None
    listed = normalise_result(
        {"title": "Bad lists", "link": "/business-finance-support/x", "types_of_support": "grant"}
    )
    assert listed["types_of_support"] == []


@pytest.mark.asyncio
async def test_search_returns_licensed_results_and_sends_filters():
    seen = []
    service = _service(seen=seen, total=82)
    payload = await service.search(q="energy", region="North West", type="grant", limit=5, offset=10)
    assert payload["available"] is True
    assert payload["licence"] == "OGL-v3.0"
    assert "Open Government Licence" in payload["attribution"]
    assert payload["total"] == 82
    assert payload["count"] == 1
    assert payload["results"][0]["url"].startswith("https://www.gov.uk/")
    assert payload["stale"] is False
    assert payload["query"] == {
        "q": "energy", "region": "north-west", "type": "grant", "limit": 5, "offset": 10,
    }
    params = dict(seen[0].url.params)
    assert seen[0].url.host == "www.gov.uk"
    assert params["filter_format"] == "business_finance_support_scheme"
    assert params["filter_types_of_support"] == "grant"
    assert params["filter_regions"] == "north-west"
    assert params["q"] == "energy"
    assert params["count"] == "5" and params["start"] == "10"
    assert "order" not in params
    assert "TerradeedLabs" in seen[0].headers["user-agent"]


@pytest.mark.asyncio
async def test_without_q_results_are_newest_first_and_type_all_drops_the_filter():
    seen = []
    service = _service(seen=seen)
    payload = await service.search(type="all")
    params = dict(seen[0].url.params)
    assert payload["query"]["type"] == "all"
    assert params["order"] == "-public_timestamp"
    assert "filter_types_of_support" not in params
    assert "q" not in params
    await service.search(**payload["query"])
    assert len(seen) == 1


@pytest.mark.asyncio
async def test_identical_searches_are_cached():
    seen = []
    service = _service(seen=seen)
    await service.search(q="solar")
    await service.search(q="solar")
    await service.search(q="wind")
    assert len(seen) == 2


@pytest.mark.asyncio
async def test_cache_expires():
    class Clock:
        t = 0.0

        def __call__(self):
            return self.t

    clock = Clock()
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={"results": [_hit()], "total": 1})

    service = GrantsService(
        transport=httpx.MockTransport(handler), min_interval=0, cache_ttl=10, mono=clock
    )
    await service.search(q="solar")
    clock.t = 11
    await service.search(q="solar")
    assert len(seen) == 2


@pytest.mark.asyncio
async def test_no_matches_is_an_empty_but_available_result():
    payload = await _service(hits=[], total=0).search(q="zzzz")
    assert payload["available"] is True
    assert payload["results"] == []
    assert payload["total"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kwargs",
    [
        {"limit": 0},
        {"limit": 51},
        {"offset": -1},
        {"offset": 5000},
        {"region": "atlantis"},
        {"type": "bitcoin"},
        {"q": "x" * 161},
    ],
)
async def test_bad_input_is_rejected(kwargs):
    with pytest.raises(GrantsQueryError):
        await _service().search(**kwargs)


@pytest.mark.asyncio
async def test_region_alias():
    payload = await _service().search(region="East of England")
    assert payload["query"]["region"] == "eastern"
    payload = await _service().search(region="northwest")
    assert payload["query"]["region"] == "north-west"


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [429, 503, 500])
async def test_upstream_errors_raise(status):
    with pytest.raises(GrantsUpstreamError):
        await _service(status=status).search(q="solar")


@pytest.mark.asyncio
async def test_rate_limit_opens_a_cooldown():
    seen = []
    service = _service(status=429, seen=seen)
    for _ in range(3):
        with pytest.raises(GrantsUpstreamError):
            await service.search(q="solar")
    assert len(seen) == 1


@pytest.mark.asyncio
async def test_stale_cache_is_served_when_gov_uk_is_down():
    class Clock:
        t = 0.0

        def __call__(self):
            return self.t

    clock = Clock()
    state = {"ok": True}

    def handler(request):
        if state["ok"]:
            return httpx.Response(200, json={"results": [_hit()], "total": 1})
        return httpx.Response(500, text="down")

    service = GrantsService(
        transport=httpx.MockTransport(handler), min_interval=0, cache_ttl=10, mono=clock
    )
    first = await service.search(q="solar")
    state["ok"] = False
    clock.t = 100
    again = await service.search(q="solar")
    assert first["stale"] is False
    assert again["stale"] is True
    assert again["results"] == first["results"]


@pytest.mark.asyncio
async def test_cache_keeps_the_publisher_name_only():
    hit = _hit()
    hit["organisations"] = [{
        "title": "Department for Business and Trade",
        "child_organisations": ["companies-house"] * 40,
        "link": "/government/organisations/department-for-business-and-trade",
    }]
    hit["types_of_support"] = ["grant", 3, None, " loan "]
    service = _service(hits=[hit])
    payload = await service.search(q="solar")
    assert payload["results"][0]["listed_by"] == "Department for Business and Trade"
    assert payload["results"][0]["types_of_support"] == ["grant", "loan"]
    cached = next(iter(service._cache.values()))[1]
    assert "child_organisations" not in str(cached)
    assert "companies-house" not in str(cached)


@pytest.mark.asyncio
async def test_unexpected_reply_shape_raises():
    def handler(request):
        return httpx.Response(200, json={"oops": True})

    service = GrantsService(transport=httpx.MockTransport(handler), min_interval=0)
    with pytest.raises(GrantsUpstreamError):
        await service.search()


# --- route -----------------------------------------------------------------

def test_route_is_free_and_returns_results(monkeypatch):
    monkeypatch.setattr(main, "grants_service", _service(total=3))
    response = TestClient(main.app).get("/v1/uk/grants?q=solar&region=north-west&limit=3")
    assert response.status_code == 200
    body = response.json()
    assert body["available"] is True
    assert body["results"]
    assert body["query"]["region"] == "north-west"


def test_route_maps_errors(monkeypatch):
    client = TestClient(main.app)
    monkeypatch.setattr(main, "grants_service", _service())
    assert client.get("/v1/uk/grants?limit=500").status_code == 400
    assert client.get("/v1/uk/grants?region=atlantis").status_code == 400
    monkeypatch.setattr(main, "grants_service", _service(status=500))
    assert client.get("/v1/uk/grants?q=fail").status_code == 502


def test_openapi_and_docs_describe_the_live_feed():
    schema = TestClient(main.app).get("/openapi.json").json()
    operation = schema["paths"]["/v1/uk/grants"]["get"]
    assert operation["security"] == []
    assert "x-payment-info" not in operation
    names = {p["name"] for p in operation["parameters"]}
    assert {"q", "region", "type", "limit", "offset"} <= names
    text = operation["description"] + schema["info"]["description"]
    assert "placeholder" not in text.lower()
    for dash in DASHES:
        assert dash not in text
    llms = TestClient(main.app).get("/llms.txt").text
    assert "currently returns no competition text" not in llms
    assert "GOV.UK" in llms
