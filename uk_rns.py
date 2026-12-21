"""UK listed company regulatory announcements from the National Storage Mechanism.

Source: the public National Storage Mechanism search used by
``https://data.fca.org.uk/#/nsm/nationalstoragemechanism``
(``POST https://api.data.fca.org.uk/search?index=nsm-search``). The archive
stores regulated information filed by issuers and disseminated by Primary
Information Providers, including RNS. Use is subject to the NSM terms of use.
The archive is not a real time feed and can lag publication by up to 48 hours.

Ticker filters are resolved with the public OpenFIGI mapping API
(London exchange code ``LN``) and the NSM issuer index, then searched by LEI.
No API key and no extra infrastructure.

Responses are cached in process. Calls to each host are spaced apart, HTTP
429 / 503 opens a cooldown instead of a retry loop, and a stale cached answer
is served in preference to an error when the archive is briefly down.
"""

from __future__ import annotations

import asyncio
import html as html_lib
import logging
import re
import time
from datetime import datetime, timezone
from html.parser import HTMLParser
from typing import Any, Callable, Optional
from urllib.parse import quote

import httpx

log = logging.getLogger("uk_rns")

NSM_SEARCH = "https://api.data.fca.org.uk/search"
NSM_INDEX = "nsm-search"
ISSUER_INDEX = "issuer-index"
NSM_SITE = "https://data.fca.org.uk/#/nsm/nationalstoragemechanism"
ARTEFACT_BASE = "https://data.fca.org.uk/artefacts/"
OPENFIGI_MAP = "https://api.openfigi.com/v3/mapping"
SOURCE_NAME = "National Storage Mechanism"
LICENCE = "NSM-Terms-of-Use"
LICENCE_URL = "https://data.fca.org.uk/artefacts/NSM_Terms_of_Use.pdf"
ATTRIBUTION = (
    "Announcement metadata from the National Storage Mechanism. "
    "Documents remain the property of the submitting issuer. "
    "This feed is not endorsed by the site operator."
)
NOTE = (
    "The National Storage Mechanism is a permanent archive, not a real time "
    "service, and can lag publication by up to 48 hours. Open each url for "
    "the official announcement. Summaries are plain text excerpts when the "
    "document can be read."
)
USER_AGENT = (
    "TerradeedLabs-UKRNS/1.0 "
    "(+https://api.terradeed.co.uk; contact@terradeed.co.uk)"
)

DEFAULT_LIMIT = 20
MAX_LIMIT = 25
MAX_Q_LENGTH = 160
MAX_TICKER_LENGTH = 12
CACHE_TTL_SECONDS = 300
TICKER_CACHE_TTL_SECONDS = 86400
SUMMARY_CACHE_TTL_SECONDS = 3600
MIN_UPSTREAM_INTERVAL_SECONDS = 0.25
COOLDOWN_SECONDS = 60.0
HTTP_TIMEOUT_SECONDS = 15.0
SUMMARY_TIMEOUT_SECONDS = 10.0
MAX_CACHE_ENTRIES = 128
MAX_SUMMARY_CACHE = 256
UPSTREAM_PAGE_SIZE = 100
MAX_UPSTREAM_PAGES = 2
SUMMARY_CHARS = 400

CATEGORIES = (
    "trading_update",
    "results",
    "director_dealing",
    "contract",
    "ma",
    "other",
)
DATE_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+\-]\d{2}:\d{2})?)?$"
)
TICKER_RE = re.compile(r"^[A-Z0-9][A-Z0-9./]{0,11}$")
DOWNLOAD_RE = re.compile(r"^NSM/[A-Za-z0-9._\-/]+$")
TIDM_RE = re.compile(
    r"\b(?:TIDM|Ticker|EPIC)\s*[:\-]\s*([A-Z0-9][A-Z0-9./]{0,11})\b",
    re.IGNORECASE,
)

RESULTS_CODES = {"FR", "IR", "QR", "HR", "ACS", "IRS"}
TRADING_CODES = {"TST"}
DIRECTOR_CODES = {"RDS", "DSH", "BOA"}
MA_CODES = {"ACQ", "DIS", "OFF", "RET", "FEO", "ITP", "OFB", "OLA", "MER"}


class RnsQueryError(ValueError):
    """Bad input. Maps to HTTP 400."""


class RnsUpstreamError(RuntimeError):
    """The archive could not be read and nothing cached is available. Maps to HTTP 502."""


class _HTMLText(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip = 0
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag in {"script", "style"}:
            self._skip += 1

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style"} and self._skip:
            self._skip -= 1

    def handle_data(self, data: str) -> None:
        if not self._skip and data:
            self.parts.append(data)


def _text(value: Any) -> Optional[str]:
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text or None


def _norm_name(value: str) -> str:
    text = value.upper().replace(".", "")
    text = re.sub(r"[^A-Z0-9]+", " ", text)
    text = text.replace(" P L C", " PLC")
    return " ".join(text.split())


def html_to_text(raw: str) -> str:
    parser = _HTMLText()
    try:
        parser.feed(raw)
        parser.close()
    except Exception:
        stripped = re.sub(r"<[^>]+>", " ", raw)
        return html_lib.unescape(re.sub(r"\s+", " ", stripped)).strip()
    return re.sub(r"\s+", " ", " ".join(parser.parts)).strip()


def excerpt_from_html(raw: str) -> Optional[str]:
    text = html_to_text(raw)
    if not text:
        return None
    prefix = "National Storage Mechanism | Additional information"
    if text.startswith(prefix):
        text = text[len(prefix) :].strip()
    if not text:
        return None
    if len(text) <= SUMMARY_CHARS:
        return text
    cut = text[:SUMMARY_CHARS].rsplit(" ", 1)[0].strip()
    return (cut or text[:SUMMARY_CHARS]).rstrip(".,;:") + "..."


def ticker_from_text(text: Optional[str]) -> Optional[str]:
    if not text:
        return None
    match = TIDM_RE.search(text)
    if not match:
        return None
    ticker = match.group(1).upper()
    return ticker if TICKER_RE.fullmatch(ticker) else None


def classify_category(
    *,
    headline: Optional[str],
    type_name: Optional[str],
    type_code: Optional[str],
    category_group: Optional[str],
) -> str:
    headline_l = (headline or "").lower()
    type_l = (type_name or "").lower()
    group_l = (category_group or "").lower()
    code = (type_code or "").upper()

    if (
        code in TRADING_CODES
        or "trading statement" in type_l
        or "trading update" in headline_l
        or "trading statement" in headline_l
    ):
        return "trading_update"
    if (
        code in RESULTS_CODES
        or group_l == "financial results"
        or type_l.endswith(" results")
        or "final results" in headline_l
        or "half year results" in headline_l
        or "interim results" in headline_l
        or "quarterly results" in headline_l
    ):
        return "results"
    if (
        code in DIRECTOR_CODES
        or "director/pdmr" in type_l
        or "director dealing" in headline_l
        or "pdmr" in headline_l
    ):
        return "director_dealing"
    if "contract" in headline_l or "contract win" in type_l:
        return "contract"
    if (
        code in MA_CODES
        or group_l == "mergers and acquisitions"
        or "acquisition" in type_l
        or "disposal" in type_l
        or "offer" in type_l
    ):
        return "ma"
    return "other"


def official_url(download_link: Optional[str]) -> Optional[str]:
    link = _text(download_link)
    if not link or ".." in link or link.startswith("/") or "://" in link:
        return None
    if not DOWNLOAD_RE.fullmatch(link):
        return None
    return ARTEFACT_BASE + quote(link, safe="/")


def iso_utc(value: Optional[str]) -> Optional[str]:
    text = _text(value)
    if not text:
        return None
    candidate = text.replace(" ", "T")
    if candidate.endswith("Z"):
        candidate = candidate[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError:
        return text if text.endswith("Z") else None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_from_date(value: str) -> str:
    text = value.strip()
    if not DATE_RE.fullmatch(text):
        raise RnsQueryError(
            "from_date must be an ISO date such as YYYY-MM-DD or YYYY-MM-DDTHH:MM:SSZ"
        )
    candidate = text.replace(" ", "T")
    if len(candidate) == 10:
        candidate = candidate + "T00:00:00+00:00"
    elif candidate.endswith("Z"):
        candidate = candidate[:-1] + "+00:00"
    elif "T" in candidate and "+" not in candidate[10:] and candidate.count("-") == 2:
        candidate = candidate + "+00:00"
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError as exc:
        raise RnsQueryError(
            "from_date must be an ISO date such as YYYY-MM-DD or YYYY-MM-DDTHH:MM:SSZ"
        ) from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def normalise_ticker(value: str) -> str:
    ticker = value.strip().upper()
    if not ticker or len(ticker) > MAX_TICKER_LENGTH or not TICKER_RE.fullmatch(ticker):
        raise RnsQueryError("ticker must be a London listing symbol such as AZN, RR. or BARC")
    return ticker


def figi_ticker_candidates(ticker: str) -> list[str]:
    candidates = [ticker]
    if ticker.endswith("."):
        candidates.append(ticker[:-1] + "/")
        candidates.append(ticker[:-1])
    elif ticker.endswith("/"):
        candidates.append(ticker[:-1] + ".")
        candidates.append(ticker[:-1])
    else:
        candidates.append(ticker + "/")
    seen: list[str] = []
    for item in candidates:
        if item and item not in seen:
            seen.append(item)
    return seen


def company_name_variants(name: str) -> list[str]:
    variants = [name]
    stripped = name.strip()
    upper = stripped.upper()
    if upper.endswith(" PLC"):
        variants.append(stripped[:-4] + " P.L.C.")
        variants.append(stripped[:-4] + " P.L.C")
    if "P.L.C" in upper:
        variants.append(re.sub(r"P\.L\.C\.?", "PLC", stripped, flags=re.IGNORECASE))
    seen: list[str] = []
    for item in variants:
        text = item.strip()
        if text and text not in seen:
            seen.append(text)
    return seen


def normalise_hit(raw: dict, *, ticker: Optional[str] = None) -> Optional[dict]:
    if not isinstance(raw, dict):
        return None
    source = raw.get("_source") if isinstance(raw.get("_source"), dict) else raw
    disclosure_id = _text(source.get("disclosure_id") or source.get("seq_id"))
    headline = _text(source.get("headline"))
    company = _text(source.get("company"))
    url = official_url(source.get("download_link"))
    if not disclosure_id or not headline or not url:
        return None
    if str(source.get("latest_flag") or "Y").upper() == "N":
        return None
    published = iso_utc(source.get("publication_date"))
    category = classify_category(
        headline=headline,
        type_name=_text(source.get("type")),
        type_code=_text(source.get("type_code")),
        category_group=_text(source.get("category_group")),
    )
    pip = _text(source.get("source"))
    return {
        "id": disclosure_id,
        "ticker": ticker,
        "company": company,
        "headline": headline,
        "category": category,
        "published_at": published,
        "summary": None,
        "url": url,
        "source": pip,
        "_lei": _text(source.get("lei")),
        "_download": _text(source.get("download_link")),
        "_haystack": " ".join(part for part in (headline, company or "") if part).lower(),
    }


def public_card(card: dict) -> dict:
    return {
        "id": card["id"],
        "ticker": card.get("ticker"),
        "company": card.get("company"),
        "headline": card["headline"],
        "category": card["category"],
        "published_at": card.get("published_at"),
        "summary": card.get("summary"),
        "url": card["url"],
        "source": card.get("source"),
    }


class RnsService:
    """Search NSM regulatory announcements without hammering the archive."""

    def __init__(
        self,
        *,
        transport: Optional[httpx.AsyncBaseTransport] = None,
        min_interval: float = MIN_UPSTREAM_INTERVAL_SECONDS,
        cache_ttl: float = CACHE_TTL_SECONDS,
        mono: Optional[Callable[[], float]] = None,
        fetch_summaries: bool = True,
    ):
        self._transport = transport
        self._min_interval = min_interval
        self._cache_ttl = cache_ttl
        self._mono = mono or time.monotonic
        self._fetch_summaries = fetch_summaries
        self._lock = asyncio.Lock()
        self._last_request: dict[str, float] = {}
        self._cooldown_until: dict[str, float] = {}
        self._cache: dict[str, tuple[float, dict]] = {}
        self._ticker_cache: dict[str, tuple[float, Optional[dict]]] = {}
        self._summary_cache: dict[str, tuple[float, Optional[str], Optional[str]]] = {}

    @staticmethod
    def _validate(
        *,
        ticker: Optional[str],
        q: Optional[str],
        category: Optional[str],
        from_date: Optional[str],
        since: Optional[str],
        limit: Any,
    ) -> dict[str, Any]:
        ticker_key = None
        if ticker and ticker.strip():
            ticker_key = normalise_ticker(ticker)
        query = (q or "").strip()
        if len(query) > MAX_Q_LENGTH:
            raise RnsQueryError(f"q must be at most {MAX_Q_LENGTH} characters")
        category_key = None
        if category and category.strip():
            category_key = category.strip().lower().replace("-", "_").replace(" ", "_")
            if category_key not in CATEGORIES:
                raise RnsQueryError("category must be one of: " + ", ".join(CATEGORIES))
        start = None
        start_raw = None
        if from_date and from_date.strip():
            start_raw = from_date.strip()
            start = parse_from_date(from_date)
        if since and since.strip():
            since_parsed = parse_from_date(since)
            if start and since_parsed != start:
                raise RnsQueryError("from_date and since must match when both are sent")
            if not start:
                start_raw = since.strip()
                start = since_parsed
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_LIMIT:
            raise RnsQueryError(f"limit must be an integer from 1 to {MAX_LIMIT}")
        return {
            "ticker": ticker_key,
            "q": query or None,
            "category": category_key,
            "from_date": start,
            "from_date_raw": start_raw,
            "limit": limit,
        }

    async def search(
        self,
        *,
        ticker: Optional[str] = None,
        q: Optional[str] = None,
        category: Optional[str] = None,
        from_date: Optional[str] = None,
        since: Optional[str] = None,
        limit: int = DEFAULT_LIMIT,
    ) -> dict[str, Any]:
        params = self._validate(
            ticker=ticker,
            q=q,
            category=category,
            from_date=from_date,
            since=since,
            limit=limit,
        )
        resolved = None
        if params["ticker"]:
            resolved = await self._resolve_ticker(params["ticker"])
            if resolved is None:
                return self._payload(params, [], stale=False, resolved=None)

        key = repr(
            (
                params["ticker"],
                params["q"],
                params["category"],
                params["from_date"],
                params["limit"],
                None if resolved is None else resolved.get("lei"),
            )
        )
        now = self._mono()
        cached = self._cache.get(key)
        stale = False
        if cached and cached[0] > now:
            body = cached[1]
        else:
            try:
                body = await self._collect(params, resolved)
            except RnsUpstreamError:
                if cached:
                    log.warning("NSM unavailable, serving stale RNS cache")
                    body = cached[1]
                    stale = True
                else:
                    raise
            else:
                self._store(key, body)

        results = [public_card(card) for card in body["results"]]
        return self._payload(params, results, stale=stale, resolved=resolved)

    def _payload(
        self,
        params: dict,
        results: list[dict],
        *,
        stale: bool,
        resolved: Optional[dict],
    ) -> dict[str, Any]:
        query = {
            "ticker": params["ticker"],
            "q": params["q"],
            "category": params["category"],
            "from_date": params["from_date"],
            "limit": params["limit"],
        }
        if resolved:
            query["company"] = resolved.get("company")
            query["lei"] = resolved.get("lei")
        return {
            "licence": LICENCE,
            "licence_url": LICENCE_URL,
            "attribution": ATTRIBUTION,
            "sources": [{"name": SOURCE_NAME, "url": NSM_SITE}],
            "query": query,
            "count": len(results),
            "results": results,
            "stale": stale,
            "note": NOTE,
        }

    def _store(self, key: str, body: dict) -> None:
        if key not in self._cache and len(self._cache) >= MAX_CACHE_ENTRIES:
            oldest = min(self._cache, key=lambda item: self._cache[item][0])
            self._cache.pop(oldest, None)
        self._cache[key] = (self._mono() + self._cache_ttl, body)

    async def _collect(self, params: dict, resolved: Optional[dict]) -> dict:
        local_filter = bool(params["q"] or params["category"] or params["from_date"])
        page_size = UPSTREAM_PAGE_SIZE if local_filter or params["ticker"] else params["limit"]
        pages = MAX_UPSTREAM_PAGES if local_filter else 1
        criteria: list[dict] = []
        if resolved and resolved.get("lei"):
            criteria.append({"name": "lei", "value": [resolved["lei"]]})
        date_criteria = None
        if params["from_date"]:
            date_criteria = [
                {
                    "name": "publication_date",
                    "value": {"from": params["from_date"], "to": None},
                }
            ]

        cards: list[dict] = []
        seen: set[str] = set()
        for page in range(pages):
            payload = {
                "from": page * page_size,
                "size": page_size,
                "sort": "publication_date",
                "sortorder": "desc",
                "criteriaObj": {"criteria": criteria, "dateCriteria": date_criteria},
            }
            hits = await self._nsm_search(NSM_INDEX, payload)
            if not hits:
                break
            for hit in hits:
                card = normalise_hit(
                    hit, ticker=params["ticker"] if resolved else None
                )
                if card is None or card["id"] in seen:
                    continue
                if params["from_date"] and (card.get("published_at") or "") < params["from_date"]:
                    continue
                if params["category"] and card["category"] != params["category"]:
                    continue
                if params["q"] and not all(
                    token in card["_haystack"] for token in params["q"].lower().split()
                ):
                    continue
                if resolved and resolved.get("lei") and card.get("_lei") not in {
                    None,
                    resolved["lei"],
                }:
                    continue
                seen.add(card["id"])
                cards.append(card)
                if len(cards) >= params["limit"] and not local_filter:
                    break
            if len(hits) < page_size:
                break
            if len(cards) >= params["limit"]:
                break

        selected = cards[: params["limit"]]
        if self._fetch_summaries:
            await self._attach_summaries(selected, fallback_ticker=params["ticker"])
        elif params["ticker"]:
            for card in selected:
                card["ticker"] = params["ticker"]
        return {"results": selected}

    async def _attach_summaries(
        self, cards: list[dict], *, fallback_ticker: Optional[str]
    ) -> None:
        for card in cards:
            summary, found_ticker = await self._summary_for(card.get("_download"))
            card["summary"] = summary
            if not card.get("ticker"):
                card["ticker"] = found_ticker or fallback_ticker

    async def _summary_for(
        self, download_link: Optional[str]
    ) -> tuple[Optional[str], Optional[str]]:
        link = _text(download_link)
        url = official_url(link)
        if not url or not link:
            return None, None
        now = self._mono()
        cached = self._summary_cache.get(link)
        if cached and cached[0] > now:
            return cached[1], cached[2]
        try:
            raw = await self._get_text(url, timeout=SUMMARY_TIMEOUT_SECONDS)
        except RnsUpstreamError:
            return None, None
        if not raw or raw.lstrip().startswith("%PDF"):
            summary, found = None, None
        else:
            summary = excerpt_from_html(raw)
            found = ticker_from_text(html_to_text(raw))
        if link not in self._summary_cache and len(self._summary_cache) >= MAX_SUMMARY_CACHE:
            oldest = min(self._summary_cache, key=lambda item: self._summary_cache[item][0])
            self._summary_cache.pop(oldest, None)
        self._summary_cache[link] = (
            now + SUMMARY_CACHE_TTL_SECONDS,
            summary,
            found,
        )
        return summary, found

    async def _resolve_ticker(self, ticker: str) -> Optional[dict]:
        now = self._mono()
        cached = self._ticker_cache.get(ticker)
        if cached and cached[0] > now:
            return cached[1]
        mapping = await self._openfigi(ticker)
        resolved = None
        if mapping:
            for name in company_name_variants(mapping["name"]):
                resolved = await self._issuer_for_name(name, mapping["ticker"])
                if resolved:
                    break
            if resolved is None:
                for name in company_name_variants(mapping["name"]):
                    resolved = await self._lei_from_nsm_company(name, mapping["ticker"])
                    if resolved:
                        break
        self._ticker_cache[ticker] = (now + TICKER_CACHE_TTL_SECONDS, resolved)
        return resolved

    async def _openfigi(self, ticker: str) -> Optional[dict]:
        last_error: Optional[Exception] = None
        successes = 0
        for candidate in figi_ticker_candidates(ticker):
            try:
                body = await self._post_json(
                    OPENFIGI_MAP,
                    [{"idType": "TICKER", "idValue": candidate, "exchCode": "LN"}],
                    host="api.openfigi.com",
                )
            except RnsUpstreamError as exc:
                last_error = exc
                continue
            successes += 1
            if not isinstance(body, list) or not body:
                continue
            first = body[0] if isinstance(body[0], dict) else {}
            data = first.get("data")
            if not isinstance(data, list) or not data:
                continue
            row = data[0] if isinstance(data[0], dict) else {}
            name = _text(row.get("name"))
            mapped = _text(row.get("ticker")) or candidate
            if name:
                return {"name": name, "ticker": mapped}
        if last_error and successes == 0:
            raise last_error
        return None

    async def _issuer_for_name(self, name: str, ticker: str) -> Optional[dict]:
        wanted = _norm_name(name)
        payload = {
            "from": 0,
            "size": 10,
            "issuerSearch": [{"name": "entity_name", "value": name}],
            "sort": "entity_name",
            "sortorder": "asc",
        }
        try:
            hits = await self._nsm_search(ISSUER_INDEX, payload)
        except RnsUpstreamError:
            return None
        for hit in hits:
            source = hit.get("_source") if isinstance(hit, dict) else None
            if not isinstance(source, dict):
                continue
            entity = _text(source.get("entity_name"))
            lei = _text(source.get("lei"))
            if entity and lei and _norm_name(entity) == wanted:
                return {"company": entity, "lei": lei, "ticker": ticker}
        return None

    async def _lei_from_nsm_company(self, name: str, ticker: str) -> Optional[dict]:
        payload = {
            "from": 0,
            "size": 20,
            "sort": "publication_date",
            "sortorder": "desc",
            "criteriaObj": {
                "criteria": [{"name": "company", "value": name}],
                "dateCriteria": None,
            },
        }
        hits = await self._nsm_search(NSM_INDEX, payload)
        wanted = _norm_name(name)
        for hit in hits:
            source = hit.get("_source") if isinstance(hit, dict) else None
            if not isinstance(source, dict):
                continue
            company = _text(source.get("company"))
            lei = _text(source.get("lei"))
            if company and lei and _norm_name(company) == wanted:
                return {"company": company, "lei": lei, "ticker": ticker}
        # Names such as BP PLC and BP P.L.C. differ only by punctuation.
        for hit in hits:
            source = hit.get("_source") if isinstance(hit, dict) else None
            if not isinstance(source, dict):
                continue
            company = _text(source.get("company"))
            lei = _text(source.get("lei"))
            if company and lei and _norm_name(company).replace(" ", "") == wanted.replace(" ", ""):
                return {"company": company, "lei": lei, "ticker": ticker}
        return None

    async def _nsm_search(self, index: str, payload: dict) -> list[dict]:
        url = f"{NSM_SEARCH}?index={index}"
        body = await self._post_json(
            url,
            payload,
            host="api.data.fca.org.uk",
            extra_headers={"Origin": "https://data.fca.org.uk", "Referer": "https://data.fca.org.uk/"},
        )
        if not isinstance(body, dict):
            raise RnsUpstreamError("National Storage Mechanism returned an unexpected reply.")
        hits = ((body.get("hits") or {}).get("hits"))
        if not isinstance(hits, list):
            raise RnsUpstreamError("National Storage Mechanism returned an unexpected reply.")
        return [hit for hit in hits if isinstance(hit, dict)]

    async def _post_json(
        self,
        url: str,
        payload: Any,
        *,
        host: str,
        extra_headers: Optional[dict] = None,
    ) -> Any:
        headers = {
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        if extra_headers:
            headers.update(extra_headers)
        response = await self._request("POST", url, host=host, headers=headers, json=payload)
        try:
            return response.json()
        except ValueError as exc:
            raise RnsUpstreamError("Upstream returned an unreadable reply.") from exc

    async def _get_text(self, url: str, *, timeout: float) -> str:
        response = await self._request(
            "GET",
            url,
            host="data.fca.org.uk",
            headers={"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml"},
            timeout=timeout,
        )
        content_type = (response.headers.get("content-type") or "").lower()
        if "pdf" in content_type or response.content[:5] == b"%PDF-":
            return ""
        return response.text

    async def _request(
        self,
        method: str,
        url: str,
        *,
        host: str,
        headers: dict,
        json: Any = None,
        timeout: float = HTTP_TIMEOUT_SECONDS,
    ) -> httpx.Response:
        async with self._lock:
            now = self._mono()
            if now < self._cooldown_until.get(host, 0):
                raise RnsUpstreamError("The announcement archive is busy. Try again shortly.")
            wait = self._last_request.get(host, 0.0) + self._min_interval - now
            if wait > 0:
                await asyncio.sleep(wait)
            self._last_request[host] = self._mono()
            try:
                async with httpx.AsyncClient(
                    transport=self._transport,
                    timeout=timeout,
                    headers=headers,
                    follow_redirects=False,
                ) as client:
                    response = await client.request(method, url, json=json)
            except httpx.HTTPError as exc:
                log.warning("RNS upstream %s failed: %s", host, exc)
                raise RnsUpstreamError("The announcement archive could not be reached.") from exc
        if response.status_code in (429, 503):
            self._cooldown_until[host] = self._mono() + COOLDOWN_SECONDS
            raise RnsUpstreamError("The announcement archive is busy. Try again shortly.")
        if response.status_code != 200:
            log.warning("RNS upstream %s returned %s", host, response.status_code)
            raise RnsUpstreamError("The announcement archive returned an error.")
        return response
