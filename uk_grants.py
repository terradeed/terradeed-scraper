"""UK business grants and funding schemes from the GOV.UK Search API.

Source: GOV.UK "Find business finance and support" schemes, read through the
public GOV.UK Search API (``https://www.gov.uk/api/search.json``, format
``business_finance_support_scheme``). GOV.UK content is published under the
Open Government Licence v3.0. No API key and no extra infrastructure.

Each result is a short summary (title, one-line description, scheme types,
regions, industries, business sizes, publisher) plus the GOV.UK page to read
for eligibility and how to apply. Scheme pages themselves are not copied.

Responses are cached in process for an hour. Calls to the host are spaced
apart, HTTP 429 / 503 opens a cooldown instead of a retry loop, and a stale
cached answer is served in preference to an error when GOV.UK is briefly down.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Any, Callable, Optional

import httpx

log = logging.getLogger("uk_grants")

SEARCH_API = "https://www.gov.uk/api/search.json"
SITE = "https://www.gov.uk"
FINDER_URL = "https://www.gov.uk/business-finance-support"
SOURCE_NAME = "GOV.UK business finance and support schemes"
LICENCE = "OGL-v3.0"
LICENCE_URL = "https://www.nationalarchives.gov.uk/doc/open-government-licence/version/3/"
ATTRIBUTION = (
    "Contains public sector information published on GOV.UK and licensed under "
    "the Open Government Licence v3.0."
)
NOTE = (
    "Summaries of UK funding schemes listed on GOV.UK. Open each scheme's url "
    "for eligibility, dates and how to apply. GOV.UK removes schemes when they "
    "close, but check the scheme page before relying on a deadline."
)
USER_AGENT = (
    "TerradeedLabs-UKGrants/1.0 "
    "(+https://api.terradeed.co.uk; contact@terradeed.co.uk)"
)

DEFAULT_LIMIT = 25
MAX_LIMIT = 50
MAX_OFFSET = 1000
MAX_Q_LENGTH = 160
CACHE_TTL_SECONDS = 3600
MIN_UPSTREAM_INTERVAL_SECONDS = 0.25
COOLDOWN_SECONDS = 60.0
HTTP_TIMEOUT_SECONDS = 15.0
MAX_CACHE_ENTRIES = 256

SUPPORT_TYPES = {
    "grant",
    "loan",
    "equity",
    "finance",
    "expertise-and-advice",
    "recognition-award",
}
DEFAULT_TYPE = "grant"
REGIONS = {
    "east-midlands",
    "eastern",
    "london",
    "north-east",
    "north-west",
    "northern-ireland",
    "scotland",
    "south-east",
    "south-west",
    "wales",
    "west-midlands",
    "yorkshire-and-the-humber",
}
REGION_ALIASES = {
    "east-of-england": "eastern",
    "east": "eastern",
    "greater-london": "london",
    "northeast": "north-east",
    "northwest": "north-west",
    "yorkshire": "yorkshire-and-the-humber",
    "yorkshire-humber": "yorkshire-and-the-humber",
}
FIELDS = (
    "title",
    "description",
    "link",
    "public_timestamp",
    "types_of_support",
    "regions",
    "industries",
    "business_sizes",
    "organisations",
)


class GrantsQueryError(ValueError):
    """Bad input. Maps to HTTP 400."""


class GrantsUpstreamError(RuntimeError):
    """GOV.UK could not be read and nothing cached is available. Maps to HTTP 502."""


def _slug(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", value.strip().lower()).strip("-")


def _text(value: Any) -> Optional[str]:
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text or None


def _string_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [text for item in value if (text := _text(item))]


def _govuk_path(link: Any) -> Optional[str]:
    """A same-site path. Rejects absolute and protocol-relative links."""
    path = _text(link)
    if not path or not path.startswith("/") or path.startswith("//") or path.startswith("/\\"):
        return None
    if "\\" in path or "://" in path or any(ord(char) <= 32 for char in path):
        return None
    return path


def _provider_name(raw: dict) -> Optional[str]:
    organisations = raw.get("organisations")
    if not isinstance(organisations, list):
        return None
    for org in organisations:
        if isinstance(org, dict):
            name = _text(org.get("title"))
            if name:
                return name
    return None


def normalise_result(raw: dict) -> Optional[dict]:
    """Map one GOV.UK search hit to the public result shape. None if unusable."""
    if not isinstance(raw, dict):
        return None
    title = _text(raw.get("title"))
    path = _govuk_path(raw.get("link"))
    if not title or not path:
        return None
    return {
        "title": title,
        "summary": _text(raw.get("description")),
        "url": f"{SITE}{path}",
        "types_of_support": _string_list(raw.get("types_of_support")),
        "regions": _string_list(raw.get("regions")),
        "industries": _string_list(raw.get("industries")),
        "business_sizes": _string_list(raw.get("business_sizes")),
        "listed_by": _provider_name(raw),
        "last_updated": _text(raw.get("public_timestamp")),
    }


def _slim_hit(raw: Any) -> Optional[dict]:
    """Keep the fields we publish. Organisation records are whole department trees."""
    if not isinstance(raw, dict):
        return None
    provider = _provider_name(raw)
    return {
        "title": raw.get("title") if isinstance(raw.get("title"), str) else None,
        "description": raw.get("description") if isinstance(raw.get("description"), str) else None,
        "link": raw.get("link") if isinstance(raw.get("link"), str) else None,
        "public_timestamp": raw.get("public_timestamp") if isinstance(raw.get("public_timestamp"), str) else None,
        "types_of_support": _string_list(raw.get("types_of_support")),
        "regions": _string_list(raw.get("regions")),
        "industries": _string_list(raw.get("industries")),
        "business_sizes": _string_list(raw.get("business_sizes")),
        "organisations": [{"title": provider}] if provider else [],
    }


class GrantsService:
    """Search GOV.UK funding schemes without hammering GOV.UK."""

    def __init__(
        self,
        *,
        transport: Optional[httpx.AsyncBaseTransport] = None,
        min_interval: float = MIN_UPSTREAM_INTERVAL_SECONDS,
        cache_ttl: float = CACHE_TTL_SECONDS,
        mono: Optional[Callable[[], float]] = None,
    ):
        self._transport = transport
        self._min_interval = min_interval
        self._cache_ttl = cache_ttl
        self._mono = mono or time.monotonic
        self._lock = asyncio.Lock()
        self._last_request = 0.0
        self._cooldown_until = 0.0
        self._cache: dict[str, tuple[float, dict]] = {}

    @staticmethod
    def _validate(
        *,
        q: Optional[str],
        region: Optional[str],
        type_: Optional[str],
        limit: Any,
        offset: Any,
    ) -> dict[str, Any]:
        query = (q or "").strip()
        if len(query) > MAX_Q_LENGTH:
            raise GrantsQueryError(f"q must be at most {MAX_Q_LENGTH} characters")
        region_slug = None
        if region and region.strip():
            region_slug = _slug(region)
            region_slug = REGION_ALIASES.get(region_slug, region_slug)
            if region_slug not in REGIONS:
                raise GrantsQueryError(
                    "region must be one of: " + ", ".join(sorted(REGIONS))
                )
        support = _slug(type_) if type_ and type_.strip() else DEFAULT_TYPE
        if support == "all":
            support = None
        elif support not in SUPPORT_TYPES:
            raise GrantsQueryError(
                "type must be one of: all, " + ", ".join(sorted(SUPPORT_TYPES))
            )
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_LIMIT:
            raise GrantsQueryError(f"limit must be an integer from 1 to {MAX_LIMIT}")
        if isinstance(offset, bool) or not isinstance(offset, int) or not 0 <= offset <= MAX_OFFSET:
            raise GrantsQueryError(f"offset must be an integer from 0 to {MAX_OFFSET}")
        return {
            "q": query or None,
            "region": region_slug,
            "type": "all" if support is None else support,
            "support": support,
            "limit": limit,
            "offset": offset,
        }

    @staticmethod
    def _upstream_params(params: dict[str, Any]) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = [
            ("filter_format", "business_finance_support_scheme"),
            ("count", str(params["limit"])),
            ("start", str(params["offset"])),
            ("fields", ",".join(FIELDS)),
        ]
        if params["q"]:
            out.append(("q", params["q"]))
        else:
            out.append(("order", "-public_timestamp"))
        if params["support"]:
            out.append(("filter_types_of_support", params["support"]))
        if params["region"]:
            out.append(("filter_regions", params["region"]))
        return out

    async def search(
        self,
        *,
        q: Optional[str] = None,
        region: Optional[str] = None,
        type: Optional[str] = None,  # noqa: A002 - public query parameter name
        limit: int = DEFAULT_LIMIT,
        offset: int = 0,
    ) -> dict[str, Any]:
        params = self._validate(q=q, region=region, type_=type, limit=limit, offset=offset)
        upstream = self._upstream_params(params)
        key = repr(upstream)
        now = self._mono()
        cached = self._cache.get(key)
        stale = False
        if cached and cached[0] > now:
            body = cached[1]
        else:
            try:
                body = await self._fetch(upstream)
            except GrantsUpstreamError:
                if cached:
                    log.warning("GOV.UK unavailable, serving stale grants cache")
                    body = cached[1]
                    stale = True
                else:
                    raise
            else:
                self._store(key, body)
        results = [r for r in (normalise_result(h) for h in body.get("results") or []) if r]
        total = body.get("total")
        if isinstance(total, bool) or not isinstance(total, int):
            total = len(results)
        return {
            "available": True,
            "licence": LICENCE,
            "licence_url": LICENCE_URL,
            "attribution": ATTRIBUTION,
            "sources": [{"name": SOURCE_NAME, "url": FINDER_URL}],
            "query": {field: params[field] for field in ("q", "region", "type", "limit", "offset")},
            "total": total,
            "count": len(results),
            "results": results,
            "stale": stale,
            "note": NOTE,
        }

    def _store(self, key: str, body: dict) -> None:
        # Expired entries stay until the cache is full so a later outage can
        # still serve them. Evict the soonest expiry when a new key needs room.
        if key not in self._cache and len(self._cache) >= MAX_CACHE_ENTRIES:
            oldest = min(self._cache, key=lambda item: self._cache[item][0])
            self._cache.pop(oldest, None)
        self._cache[key] = (self._mono() + self._cache_ttl, body)

    async def _fetch(self, upstream: list[tuple[str, str]]) -> dict:
        async with self._lock:
            now = self._mono()
            if now < self._cooldown_until:
                raise GrantsUpstreamError("GOV.UK search is rate limiting us. Try again shortly.")
            wait = self._last_request + self._min_interval - now
            if wait > 0:
                await asyncio.sleep(wait)
            self._last_request = self._mono()
            try:
                async with httpx.AsyncClient(
                    transport=self._transport,
                    timeout=HTTP_TIMEOUT_SECONDS,
                    headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
                ) as client:
                    response = await client.get(SEARCH_API, params=upstream)
            except httpx.HTTPError as exc:
                log.warning("GOV.UK search failed: %s", exc)
                raise GrantsUpstreamError("GOV.UK search could not be reached.") from exc
            if response.status_code in (429, 503):
                self._cooldown_until = self._mono() + COOLDOWN_SECONDS
                raise GrantsUpstreamError("GOV.UK search is busy. Try again shortly.")
            if response.status_code != 200:
                log.warning("GOV.UK search returned %s", response.status_code)
                raise GrantsUpstreamError("GOV.UK search returned an error.")
            try:
                body = response.json()
            except ValueError as exc:
                raise GrantsUpstreamError("GOV.UK search returned an unreadable reply.") from exc
            if not isinstance(body, dict) or not isinstance(body.get("results"), list):
                raise GrantsUpstreamError("GOV.UK search returned an unexpected reply.")
            total = body.get("total")
            return {
                "total": total if isinstance(total, int) and not isinstance(total, bool) else None,
                "results": [slim for hit in body["results"] if (slim := _slim_hit(hit))],
            }
