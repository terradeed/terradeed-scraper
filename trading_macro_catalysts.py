"""Structured upcoming market and earnings catalyst calendar.

Macro dates are the published FOMC, CPI, Employment Situation (NFP), and
Bank of England MPC schedules. Ticker earnings dates come from free public
endpoints. Dates are never invented: if a live source is unavailable, the
response reports source_status and returns an empty or partial list.
This is a calendar of public dates, not a trading signal.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from typing import Any
from urllib.parse import quote

import httpx

log = logging.getLogger("trading_macro_catalysts")

DISCLAIMER = (
    "Public calendar dates and published earnings schedules only. "
    "This response is not financial advice, not a buy or sell signal, "
    "and not a price prediction."
)
DEFAULT_DAYS = 7
MAX_DAYS = 30
MAX_SYMBOLS = 10
CACHE_TTL_SECONDS = 6 * 3600
CRUMB_TTL_SECONDS = 30 * 60
MIN_UPSTREAM_INTERVAL_SECONDS = 0.2
COOLDOWN_SECONDS = 60.0
HTTP_TIMEOUT_SECONDS = 12.0
MAX_CACHE_ENTRIES = 256
USER_AGENT = (
    "Mozilla/5.0 (compatible; TerradeedLabs-Catalysts/1.0; "
    "+https://api.terradeed.co.uk; contact@terradeed.co.uk)"
)
YAHOO_CRUMB_URL = "https://query2.finance.yahoo.com/v1/test/getcrumb"
YAHOO_QUOTE_URL = "https://query2.finance.yahoo.com/v10/finance/quoteSummary/{symbol}"
YAHOO_COOKIE_URL = "https://fc.yahoo.com"
STOCKANALYSIS_STOCK_URL = "https://stockanalysis.com/stocks/{symbol}/"
STOCKANALYSIS_ETF_URL = "https://stockanalysis.com/etf/{symbol}/"
TICKER_RE = re.compile(r"^[A-Z][A-Z0-9.\-]{0,14}$")
ETF_SYMBOLS = {
    "SPY",
    "QQQ",
    "IWM",
    "DIA",
    "VTI",
    "VOO",
    "IVV",
    "XLK",
    "XLF",
    "XLE",
    "ARKK",
    "GLD",
    "SLV",
    "TLT",
    "HYG",
}

# Decision day is the second day of each scheduled FOMC meeting.
# Source: https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm
# Last update on that page: 9 December 2026. The January 2028 meeting is tentative.
FOMC_MEETINGS = (
    {"start": "2026-01-27", "end": "2026-01-28", "decision": "2026-01-28", "projections": False},
    {"start": "2026-03-17", "end": "2026-03-18", "decision": "2026-03-18", "projections": True},
    {"start": "2026-04-28", "end": "2026-04-29", "decision": "2026-04-29", "projections": False},
    {"start": "2026-06-16", "end": "2026-06-17", "decision": "2026-06-17", "projections": True},
    {"start": "2026-07-28", "end": "2026-07-29", "decision": "2026-07-29", "projections": False},
    {"start": "2026-09-15", "end": "2026-09-16", "decision": "2026-09-16", "projections": True},
    {"start": "2026-10-27", "end": "2026-10-28", "decision": "2026-10-28", "projections": False},
    {"start": "2026-12-08", "end": "2026-12-09", "decision": "2026-12-09", "projections": True},
    {"start": "2027-01-26", "end": "2027-01-27", "decision": "2027-01-27", "projections": False},
    {"start": "2027-03-16", "end": "2027-03-17", "decision": "2027-03-17", "projections": True},
    {"start": "2027-04-27", "end": "2027-04-28", "decision": "2027-04-28", "projections": False},
    {"start": "2027-06-08", "end": "2027-06-09", "decision": "2027-06-09", "projections": True},
    {"start": "2027-07-27", "end": "2027-07-28", "decision": "2027-07-28", "projections": False},
    {"start": "2027-09-14", "end": "2027-09-15", "decision": "2027-09-15", "projections": True},
    {
        "start": "2027-10-26",
        "end": "2027-10-27",
        "decision": "2027-10-27",
        "projections": False,
        "note": "Monetary Policy Strategy Meeting",
    },
    {"start": "2027-11-16", "end": "2027-11-17", "decision": "2027-11-17", "projections": True},
    {
        "start": "2028-01-25",
        "end": "2028-01-26",
        "decision": "2028-01-26",
        "projections": False,
        "note": "Tentative until confirmed at the preceding meeting",
    },
)

# Source: BLS CPI release calendars. Times are 08:30 US Eastern.
# https://www.bls.gov/schedule/news_release/cpi.htm
CPI_RELEASES = (
    {"date": "2026-01-13", "period": "December 2025"},
    {"date": "2026-02-13", "period": "January 2026"},
    {"date": "2026-03-11", "period": "February 2026"},
    {"date": "2026-04-10", "period": "March 2026"},
    {"date": "2026-05-12", "period": "April 2026"},
    {"date": "2026-06-10", "period": "May 2026"},
    {"date": "2026-07-14", "period": "June 2026"},
    {"date": "2026-08-12", "period": "July 2026"},
    {"date": "2026-09-11", "period": "August 2026"},
    {"date": "2026-10-14", "period": "September 2026"},
    {"date": "2026-11-10", "period": "October 2026"},
    {"date": "2026-12-10", "period": "November 2026"},
    {"date": "2027-01-13", "period": "December 2026"},
    {"date": "2027-02-11", "period": "January 2027"},
    {"date": "2027-03-10", "period": "February 2027"},
    {"date": "2027-04-13", "period": "March 2027"},
    {"date": "2027-05-12", "period": "April 2027"},
    {"date": "2027-06-10", "period": "May 2027"},
    {"date": "2027-07-14", "period": "June 2027"},
    {"date": "2027-08-11", "period": "July 2027"},
    {"date": "2027-09-14", "period": "August 2027"},
    {"date": "2027-10-14", "period": "September 2027"},
    {"date": "2027-11-10", "period": "October 2027"},
    {"date": "2027-12-10", "period": "November 2027"},
)

# Source: BLS Employment Situation (NFP) calendars. Times are 08:30 US Eastern.
# https://www.bls.gov/schedule/news_release/empsit.htm
NFP_RELEASES = (
    {"date": "2026-01-09", "period": "December 2025"},
    {"date": "2026-02-11", "period": "January 2026"},
    {"date": "2026-03-06", "period": "February 2026"},
    {"date": "2026-04-03", "period": "March 2026"},
    {"date": "2026-05-08", "period": "April 2026"},
    {"date": "2026-06-05", "period": "May 2026"},
    {"date": "2026-07-02", "period": "June 2026"},
    {"date": "2026-08-07", "period": "July 2026"},
    {"date": "2026-09-04", "period": "August 2026"},
    {"date": "2026-10-02", "period": "September 2026"},
    {"date": "2026-11-06", "period": "October 2026"},
    {"date": "2026-12-04", "period": "November 2026"},
    {"date": "2027-01-08", "period": "December 2026"},
    {"date": "2027-02-05", "period": "January 2027"},
    {"date": "2027-03-05", "period": "February 2027"},
    {"date": "2027-04-02", "period": "March 2027"},
    {"date": "2027-05-07", "period": "April 2027"},
    {"date": "2027-06-04", "period": "May 2027"},
    {"date": "2027-07-02", "period": "June 2027"},
    {"date": "2027-08-06", "period": "July 2027"},
    {"date": "2027-09-03", "period": "August 2027"},
    {"date": "2027-10-08", "period": "September 2027"},
    {"date": "2027-11-05", "period": "October 2027"},
    {"date": "2027-12-03", "period": "November 2027"},
)

# Source: Bank of England MPC announcement dates. Announcements are usually 12:00 UK time.
# 2026: https://www.bankofengland.co.uk/news/2025/september/monetary-policy-committee-dates-for-2026
# 2027-2028: https://www.bankofengland.co.uk/monetary-policy/upcoming-mpc-dates
BOE_MEETINGS = (
    {"date": "2026-02-05", "report": True, "provisional": False},
    {"date": "2026-03-19", "report": False, "provisional": False},
    {"date": "2026-04-30", "report": True, "provisional": False},
    {"date": "2026-06-18", "report": False, "provisional": False},
    {"date": "2026-07-30", "report": True, "provisional": False},
    {"date": "2026-09-17", "report": False, "provisional": False},
    {"date": "2026-11-05", "report": True, "provisional": False},
    {"date": "2026-12-17", "report": False, "provisional": False},
    {"date": "2027-02-04", "report": True, "provisional": False},
    {"date": "2027-03-18", "report": False, "provisional": False},
    {"date": "2027-04-29", "report": True, "provisional": False},
    {"date": "2027-06-17", "report": False, "provisional": False},
    {"date": "2027-07-29", "report": True, "provisional": False},
    {"date": "2027-09-16", "report": False, "provisional": False},
    {"date": "2027-11-04", "report": True, "provisional": False},
    {"date": "2027-12-16", "report": False, "provisional": False},
    {"date": "2028-02-03", "report": True, "provisional": True},
    {"date": "2028-03-09", "report": False, "provisional": True},
    {"date": "2028-04-27", "report": True, "provisional": True},
    {"date": "2028-06-15", "report": False, "provisional": True},
    {"date": "2028-08-03", "report": True, "provisional": True},
    {"date": "2028-09-21", "report": False, "provisional": True},
    {"date": "2028-11-02", "report": True, "provisional": True},
    {"date": "2028-12-14", "report": False, "provisional": True},
)

MACRO_SOURCES = (
    {
        "name": "FOMC",
        "url": "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm",
        "coverage_start": "2026-01-28",
        "coverage_end": "2028-01-26",
    },
    {
        "name": "US CPI",
        "url": "https://www.bls.gov/schedule/news_release/cpi.htm",
        "coverage_start": "2026-01-13",
        "coverage_end": "2027-12-10",
    },
    {
        "name": "US Employment Situation (NFP)",
        "url": "https://www.bls.gov/schedule/news_release/empsit.htm",
        "coverage_start": "2026-01-09",
        "coverage_end": "2027-12-03",
    },
    {
        "name": "Bank of England MPC",
        "url": "https://www.bankofengland.co.uk/monetary-policy/upcoming-mpc-dates",
        "coverage_start": "2026-02-05",
        "coverage_end": "2028-12-14",
    },
)

STOCKANALYSIS_DATE_RE = re.compile(
    r'earningsDate:"([A-Z][a-z]{2} \d{1,2}, \d{4})"'
)
STOCKANALYSIS_LABEL_RE = re.compile(
    r'earningsDateLabel:"([^"]+)"'
)


class MacroCatalystQueryError(ValueError):
    """Bad input. Maps to HTTP 400."""


class MacroCatalystUpstreamError(RuntimeError):
    """A live earnings source could not be read."""


def _parse_days(days: Any) -> int:
    if days is None:
        return DEFAULT_DAYS
    if isinstance(days, bool) or not isinstance(days, int):
        raise MacroCatalystQueryError("days must be an integer")
    if days < 1 or days > MAX_DAYS:
        raise MacroCatalystQueryError(f"days must be an integer from 1 to {MAX_DAYS}")
    return days


def _parse_include_macro(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"true", "1", "yes"}:
            return True
        if lowered in {"false", "0", "no"}:
            return False
    raise MacroCatalystQueryError("include_macro must be a boolean")


def parse_symbols(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        raw_items = [str(item) for item in value]
    elif isinstance(value, str):
        raw_items = value.split(",")
    else:
        raise MacroCatalystQueryError("symbols must be a comma-separated list of tickers")
    symbols: list[str] = []
    seen: set[str] = set()
    for item in raw_items:
        ticker = item.strip().upper()
        if not ticker:
            continue
        if not TICKER_RE.match(ticker):
            raise MacroCatalystQueryError(f"invalid symbol: {item.strip()}")
        if ticker in seen:
            continue
        seen.add(ticker)
        symbols.append(ticker)
    if len(symbols) > MAX_SYMBOLS:
        raise MacroCatalystQueryError(f"symbols may contain at most {MAX_SYMBOLS} tickers")
    return symbols


def _in_window(day: date, start: date, end: date) -> bool:
    return start <= day <= end


def _coverage_status(start: date, end: date) -> str:
    covered = True
    partial = False
    for source in MACRO_SOURCES:
        cov_start = date.fromisoformat(source["coverage_start"])
        cov_end = date.fromisoformat(source["coverage_end"])
        if end < cov_start or start > cov_end:
            covered = False
            partial = True
        elif start < cov_start or end > cov_end:
            partial = True
    if covered and not partial:
        return "ok"
    if partial and any(
        not (end < date.fromisoformat(source["coverage_start"]) or start > date.fromisoformat(source["coverage_end"]))
        for source in MACRO_SOURCES
    ):
        return "partial"
    return "unavailable"


def macro_events(*, start: date, end: date) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for meeting in FOMC_MEETINGS:
        decision = date.fromisoformat(str(meeting["decision"]))
        meeting_start = date.fromisoformat(str(meeting["start"]))
        if _in_window(decision, start, end) or _in_window(meeting_start, start, end):
            item = {
                "type": "fomc",
                "region": "US",
                "title": "FOMC meeting",
                "date": meeting["decision"],
                "start_date": meeting["start"],
                "end_date": meeting["end"],
                "time": "14:00",
                "timezone": "America/New_York",
                "projections": meeting["projections"],
                "source": "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm",
            }
            if meeting.get("note"):
                item["note"] = meeting["note"]
                if "Strategy" in str(meeting["note"]):
                    item["title"] = "FOMC monetary policy strategy meeting"
            events.append(item)
    for release in CPI_RELEASES:
        day = date.fromisoformat(release["date"])
        if _in_window(day, start, end):
            events.append(
                {
                    "type": "cpi",
                    "region": "US",
                    "title": f"US CPI for {release['period']}",
                    "date": release["date"],
                    "time": "08:30",
                    "timezone": "America/New_York",
                    "period": release["period"],
                    "source": "https://www.bls.gov/schedule/news_release/cpi.htm",
                }
            )
    for release in NFP_RELEASES:
        day = date.fromisoformat(release["date"])
        if _in_window(day, start, end):
            events.append(
                {
                    "type": "nfp",
                    "region": "US",
                    "title": f"US Employment Situation for {release['period']}",
                    "date": release["date"],
                    "time": "08:30",
                    "timezone": "America/New_York",
                    "period": release["period"],
                    "source": "https://www.bls.gov/schedule/news_release/empsit.htm",
                }
            )
    for meeting in BOE_MEETINGS:
        day = date.fromisoformat(str(meeting["date"]))
        if _in_window(day, start, end):
            title = "Bank of England MPC announcement"
            if meeting["report"]:
                title = "Bank of England MPC announcement and Monetary Policy Report"
            item = {
                "type": "boe",
                "region": "UK",
                "title": title,
                "date": meeting["date"],
                "time": "12:00",
                "timezone": "Europe/London",
                "monetary_policy_report": meeting["report"],
                "provisional": meeting["provisional"],
                "source": "https://www.bankofengland.co.uk/monetary-policy/upcoming-mpc-dates",
            }
            events.append(item)
    events.sort(key=lambda item: (item["date"], item["type"], item["title"]))
    return events


def _parse_us_date(text: str) -> str | None:
    try:
        parsed = datetime.strptime(text, "%b %d, %Y").date()
    except ValueError:
        return None
    return parsed.isoformat()


def parse_yahoo_earnings(payload: Any, symbol: str) -> dict[str, Any]:
    """Extract published earnings dates from a Yahoo quoteSummary payload."""
    if not isinstance(payload, dict):
        raise MacroCatalystUpstreamError("Yahoo quoteSummary returned an unreadable reply")
    summary = payload.get("quoteSummary")
    if not isinstance(summary, dict):
        raise MacroCatalystUpstreamError("Yahoo quoteSummary returned an unexpected reply")
    error = summary.get("error")
    result = summary.get("result")
    if error and not result:
        raise MacroCatalystUpstreamError("Yahoo quoteSummary returned an error")
    if not isinstance(result, list) or not result:
        return {"dates": [], "is_estimate": None, "source": "yahoo"}
    first = result[0] if isinstance(result[0], dict) else {}
    calendar = first.get("calendarEvents") if isinstance(first, dict) else None
    earnings = calendar.get("earnings") if isinstance(calendar, dict) else None
    dates: list[str] = []
    is_estimate = None
    if isinstance(earnings, dict):
        is_estimate = earnings.get("isEarningsDateEstimate")
        raw_dates = earnings.get("earningsDate") or []
        if isinstance(raw_dates, list):
            for item in raw_dates:
                fmt = None
                if isinstance(item, dict):
                    fmt = item.get("fmt")
                    raw = item.get("raw")
                    if not fmt and isinstance(raw, (int, float)) and not isinstance(raw, bool):
                        fmt = datetime.fromtimestamp(float(raw), tz=UTC).date().isoformat()
                elif isinstance(item, str):
                    fmt = item
                if isinstance(fmt, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", fmt):
                    dates.append(fmt)
    unique = []
    for item in dates:
        if item not in unique:
            unique.append(item)
    return {
        "dates": unique,
        "is_estimate": bool(is_estimate) if isinstance(is_estimate, bool) else None,
        "source": "yahoo",
        "symbol": symbol,
    }


def parse_stockanalysis_earnings(html: str, symbol: str) -> dict[str, Any]:
    match = STOCKANALYSIS_DATE_RE.search(html or "")
    if not match:
        return {"dates": [], "is_estimate": None, "source": "stockanalysis", "symbol": symbol}
    iso = _parse_us_date(match.group(1))
    if not iso:
        return {"dates": [], "is_estimate": None, "source": "stockanalysis", "symbol": symbol}
    label_match = STOCKANALYSIS_LABEL_RE.search(html or "")
    label = label_match.group(1) if label_match else ""
    is_estimate = "est" in label.lower() if label else None
    return {
        "dates": [iso],
        "is_estimate": is_estimate,
        "source": "stockanalysis",
        "symbol": symbol,
    }


class MacroCatalystService:
    """Fetch upcoming earnings dates without hammering public sources."""

    def __init__(
        self,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        min_interval: float = MIN_UPSTREAM_INTERVAL_SECONDS,
        cache_ttl: float = CACHE_TTL_SECONDS,
        mono: Callable[[], float] | None = None,
        today: Callable[[], date] | None = None,
    ):
        self._transport = transport
        self._min_interval = min_interval
        self._cache_ttl = cache_ttl
        self._mono = mono or time.monotonic
        self._today = today or (lambda: datetime.now(UTC).date())
        self._lock = asyncio.Lock()
        self._last_request = 0.0
        self._cooldown_until: dict[str, float] = {}
        self._cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._crumb: str | None = None
        self._crumb_expires = 0.0
        self._cookies = httpx.Cookies()

    def _store(self, key: str, body: dict[str, Any]) -> None:
        if key not in self._cache and len(self._cache) >= MAX_CACHE_ENTRIES:
            oldest = min(self._cache, key=lambda item: self._cache[item][0])
            self._cache.pop(oldest, None)
        self._cache[key] = (self._mono() + self._cache_ttl, body)

    async def _pace(self, host: str) -> None:
        now = self._mono()
        if now < self._cooldown_until.get(host, 0.0):
            raise MacroCatalystUpstreamError("earnings source is rate limiting; try again shortly")
        wait = self._last_request + self._min_interval - now
        if wait > 0:
            await asyncio.sleep(wait)
        self._last_request = self._mono()

    def _mark_busy(self, host: str) -> None:
        self._cooldown_until[host] = self._mono() + COOLDOWN_SECONDS

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=self._transport,
            timeout=HTTP_TIMEOUT_SECONDS,
            headers={"User-Agent": USER_AGENT, "Accept": "*/*"},
            cookies=self._cookies,
            follow_redirects=True,
        )

    async def _refresh_crumb(self, client: httpx.AsyncClient) -> str:
        now = self._mono()
        if self._crumb and now < self._crumb_expires:
            return self._crumb
        try:
            await client.get(YAHOO_COOKIE_URL)
            response = await client.get(YAHOO_CRUMB_URL, headers={"Accept": "*/*"})
        except httpx.HTTPError as exc:
            raise MacroCatalystUpstreamError("Yahoo crumb could not be fetched") from exc
        crumb = (response.text or "").strip()
        if response.status_code != 200 or not crumb or "<" in crumb or len(crumb) > 80:
            raise MacroCatalystUpstreamError("Yahoo crumb was unavailable")
        self._crumb = crumb
        self._crumb_expires = now + CRUMB_TTL_SECONDS
        return crumb

    async def _fetch_yahoo(self, symbol: str) -> dict[str, Any]:
        async with self._lock:
            await self._pace("yahoo")
            async with self._client() as client:
                crumb = await self._refresh_crumb(client)
                url = YAHOO_QUOTE_URL.format(symbol=quote(symbol, safe=".-"))
                try:
                    response = await client.get(
                        url,
                        params={"modules": "calendarEvents", "crumb": crumb},
                        headers={"Accept": "application/json"},
                    )
                except httpx.HTTPError as exc:
                    raise MacroCatalystUpstreamError("Yahoo quoteSummary could not be reached") from exc
                if response.status_code in (401, 403):
                    self._crumb = None
                    crumb = await self._refresh_crumb(client)
                    response = await client.get(
                        url,
                        params={"modules": "calendarEvents", "crumb": crumb},
                        headers={"Accept": "application/json"},
                    )
                if response.status_code == 429:
                    self._mark_busy("yahoo")
                    raise MacroCatalystUpstreamError("Yahoo quoteSummary is busy")
                if response.status_code == 503:
                    raise MacroCatalystUpstreamError("Yahoo quoteSummary is busy")
                if response.status_code != 200:
                    raise MacroCatalystUpstreamError(
                        f"Yahoo quoteSummary returned HTTP {response.status_code}"
                    )
                try:
                    payload = response.json()
                except ValueError as exc:
                    raise MacroCatalystUpstreamError("Yahoo quoteSummary returned invalid JSON") from exc
        return parse_yahoo_earnings(payload, symbol)

    async def _fetch_stockanalysis(self, symbol: str) -> dict[str, Any]:
        slug = symbol.lower().replace(".", "-")
        urls = []
        if symbol in ETF_SYMBOLS:
            urls.append(STOCKANALYSIS_ETF_URL.format(symbol=quote(slug, safe="-")))
        urls.append(STOCKANALYSIS_STOCK_URL.format(symbol=quote(slug, safe="-")))
        if symbol not in ETF_SYMBOLS:
            urls.append(STOCKANALYSIS_ETF_URL.format(symbol=quote(slug, safe="-")))
        last_error: Exception | None = None
        saw_page = False
        async with self._lock:
            await self._pace("stockanalysis")
            async with self._client() as client:
                for url in urls:
                    try:
                        response = await client.get(url, headers={"Accept": "text/html"})
                    except httpx.HTTPError as exc:
                        last_error = exc
                        continue
                    if response.status_code == 429:
                        self._mark_busy("stockanalysis")
                        raise MacroCatalystUpstreamError("stockanalysis.com is busy")
                    if response.status_code == 503:
                        raise MacroCatalystUpstreamError("stockanalysis.com is busy")
                    if response.status_code != 200:
                        last_error = MacroCatalystUpstreamError(
                            f"stockanalysis.com returned HTTP {response.status_code}"
                        )
                        continue
                    saw_page = True
                    parsed = parse_stockanalysis_earnings(response.text, symbol)
                    if parsed["dates"]:
                        return parsed
        if saw_page:
            return {"dates": [], "is_estimate": None, "source": "stockanalysis", "symbol": symbol}
        if last_error:
            raise MacroCatalystUpstreamError(str(last_error)) from last_error
        raise MacroCatalystUpstreamError("stockanalysis.com could not be reached")

    async def earnings_for(self, symbol: str) -> dict[str, Any]:
        now = self._mono()
        cached = self._cache.get(symbol)
        if cached and cached[0] > now:
            body = dict(cached[1])
            body["cached"] = True
            body["stale"] = False
            return body
        errors: list[str] = []
        parsed: dict[str, Any] | None = None
        try:
            parsed = await self._fetch_yahoo(symbol)
        except MacroCatalystUpstreamError as exc:
            errors.append(str(exc))
            log.warning("Yahoo earnings lookup failed for %s: %s", symbol, exc)
        if parsed is None or not parsed.get("dates"):
            try:
                fallback = await self._fetch_stockanalysis(symbol)
                if fallback.get("dates") or parsed is None:
                    parsed = fallback
            except MacroCatalystUpstreamError as exc:
                errors.append(str(exc))
                log.warning("stockanalysis earnings lookup failed for %s: %s", symbol, exc)
        if parsed is None:
            if cached:
                body = dict(cached[1])
                body["cached"] = True
                body["stale"] = True
                body["status"] = "stale"
                body["detail"] = "; ".join(errors) or "live sources unavailable"
                return body
            return {
                "symbol": symbol,
                "dates": [],
                "is_estimate": None,
                "source": None,
                "status": "unavailable",
                "cached": False,
                "stale": False,
                "detail": "; ".join(errors) or "live sources unavailable",
            }
        status = "ok" if parsed.get("dates") else "empty"
        body = {
            "symbol": symbol,
            "dates": list(parsed.get("dates") or []),
            "is_estimate": parsed.get("is_estimate"),
            "source": parsed.get("source"),
            "status": status,
            "cached": False,
            "stale": False,
            "detail": None if status == "ok" else "no published earnings date in the live source",
        }
        self._store(symbol, body)
        return body

    async def build_calendar(
        self,
        *,
        symbols: Any = None,
        days: Any = DEFAULT_DAYS,
        include_macro: Any = True,
        today: date | None = None,
    ) -> dict[str, Any]:
        window_days = _parse_days(days)
        macro_on = _parse_include_macro(include_macro)
        tickers = parse_symbols(symbols)
        if not macro_on and not tickers:
            raise MacroCatalystQueryError("symbols is required when include_macro is false")

        as_of = today or self._today()
        end = as_of + timedelta(days=window_days)
        events: list[dict[str, Any]] = []
        source_status: dict[str, Any] = {}

        if macro_on:
            events.extend(macro_events(start=as_of, end=end))
            source_status["macro"] = {
                "status": _coverage_status(as_of, end),
                "sources": list(MACRO_SOURCES),
            }
        else:
            source_status["macro"] = {"status": "skipped", "sources": []}

        earnings_status: dict[str, Any] = {}
        for symbol in tickers:
            lookup = await self.earnings_for(symbol)
            in_window = []
            for item in lookup.get("dates") or []:
                try:
                    day = date.fromisoformat(item)
                except ValueError:
                    continue
                if _in_window(day, as_of, end):
                    in_window.append(item)
                    events.append(
                        {
                            "type": "earnings",
                            "region": "UK" if symbol.endswith(".L") else "US",
                            "title": f"{symbol} earnings",
                            "date": item,
                            "symbol": symbol,
                            "is_estimate": lookup.get("is_estimate"),
                            "source": lookup.get("source"),
                        }
                    )
            status = lookup.get("status") or "unavailable"
            if status == "ok" and lookup.get("dates") and not in_window:
                status = "ok"
            earnings_status[symbol] = {
                "status": status,
                "source": lookup.get("source"),
                "cached": bool(lookup.get("cached")),
                "stale": bool(lookup.get("stale")),
                "dates_found": list(lookup.get("dates") or []),
                "dates_in_window": in_window,
                "detail": lookup.get("detail"),
            }
        source_status["earnings"] = earnings_status

        events.sort(
            key=lambda item: (
                item.get("date") or "",
                item.get("type") or "",
                item.get("title") or "",
            )
        )
        earnings_states = [item["status"] for item in earnings_status.values()]
        if not tickers:
            earnings_overall = "skipped"
        elif earnings_states and all(state in {"ok", "empty"} for state in earnings_states):
            earnings_overall = "ok"
        elif any(state in {"ok", "empty", "stale"} for state in earnings_states):
            earnings_overall = "partial"
        else:
            earnings_overall = "unavailable"

        return {
            "as_of": as_of.isoformat(),
            "days": window_days,
            "window_end": end.isoformat(),
            "symbols": tickers,
            "include_macro": macro_on,
            "events": events,
            "macro_count": sum(1 for item in events if item["type"] in {"fomc", "cpi", "nfp", "boe"}),
            "earnings_count": sum(1 for item in events if item["type"] == "earnings"),
            "source_status": source_status,
            "earnings_status": earnings_overall,
            "disclaimer": DISCLAIMER,
        }


async def build_calendar(
    *,
    service: MacroCatalystService | None = None,
    symbols: Any = None,
    days: Any = DEFAULT_DAYS,
    include_macro: Any = True,
    today: date | None = None,
) -> dict[str, Any]:
    calendar = service or MacroCatalystService()
    return await calendar.build_calendar(
        symbols=symbols,
        days=days,
        include_macro=include_macro,
        today=today,
    )
