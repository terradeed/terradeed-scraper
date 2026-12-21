"""Structured trading catalyst calendar.

US macro dates are the published FOMC and CPI schedules for 2026 and 2027.
UK company events, when requested, come from the existing National Storage
Mechanism helper used by GET /v1/uk/rns. This is a calendar of public dates
and filings, not a trading signal.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional

from uk_rns import RnsQueryError, RnsService, RnsUpstreamError, normalise_ticker

DISCLAIMER = "Deterministic risk math only; not financial advice or a trade signal."
DEFAULT_DAYS = 14
MAX_DAYS = 90
TYPES = ("all", "macro", "uk_rns")
US_INDEX_TICKERS = {"SPY", "QQQ", "IWM", "DIA", "SPX", "NDX", "VIX", "XSP"}

# Decision day is the second day of each scheduled FOMC meeting.
# Source: https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm
# 2027 schedule last updated 9 December 2026. The October 2027 meeting is a
# monetary policy strategy meeting.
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
)

# Source: BLS CPI release calendars for 2026 and 2027. Times are 08:30 US Eastern.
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


class CatalystQueryError(ValueError):
    """Bad input. Maps to HTTP 400."""


def _parse_days(days: Any) -> int:
    if days is None:
        return DEFAULT_DAYS
    if isinstance(days, bool) or not isinstance(days, int):
        raise CatalystQueryError("days must be an integer")
    if days < 1 or days > MAX_DAYS:
        raise CatalystQueryError(f"days must be an integer from 1 to {MAX_DAYS}")
    return days


def _parse_type(value: Optional[str]) -> str:
    if value is None or not str(value).strip():
        return "all"
    kind = str(value).strip().lower()
    if kind not in TYPES:
        raise CatalystQueryError("type must be all, macro, or uk_rns")
    return kind


def _parse_ticker(value: Optional[str]) -> Optional[str]:
    if value is None or not str(value).strip():
        return None
    try:
        return normalise_ticker(value)
    except RnsQueryError as exc:
        raise CatalystQueryError(str(exc)) from exc


def _in_window(day: date, start: date, end: date) -> bool:
    return start <= day <= end


def macro_events(*, start: date, end: date) -> list[dict]:
    events: list[dict] = []
    for meeting in FOMC_MEETINGS:
        decision = date.fromisoformat(meeting["decision"])
        meeting_start = date.fromisoformat(meeting["start"])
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
    events.sort(key=lambda item: (item["date"], item["type"], item["title"]))
    return events


def wants_uk_rns(kind: str, ticker: Optional[str]) -> bool:
    if kind == "macro":
        return False
    if kind == "uk_rns":
        return True
    if ticker and ticker not in US_INDEX_TICKERS:
        return True
    return False


async def build_calendar(
    *,
    rns_service: RnsService,
    ticker: Optional[str] = None,
    days: Any = DEFAULT_DAYS,
    type: Optional[str] = "all",
    today: Optional[date] = None,
) -> dict:
    window_days = _parse_days(days)
    kind = _parse_type(type)
    ticker_key = _parse_ticker(ticker)
    if kind == "uk_rns" and not ticker_key:
        raise CatalystQueryError("ticker is required when type is uk_rns")

    as_of = today or datetime.now(timezone.utc).date()
    end = as_of + timedelta(days=window_days)
    include_macro = kind in {"all", "macro"}
    include_rns = wants_uk_rns(kind, ticker_key)

    events = macro_events(start=as_of, end=end) if include_macro else []
    filings: list[dict] = []
    rns_meta = None
    if include_rns:
        lookback = (as_of - timedelta(days=window_days)).isoformat()
        try:
            payload = await rns_service.search(
                ticker=ticker_key,
                from_date=lookback,
                limit=25,
            )
        except RnsQueryError as exc:
            raise CatalystQueryError(str(exc)) from exc
        filings = list(payload.get("results") or [])
        rns_meta = {
            "licence": payload.get("licence"),
            "attribution": payload.get("attribution"),
            "sources": payload.get("sources"),
            "from_date": lookback,
            "note": (
                "UK items are recent National Storage Mechanism filings, not a "
                "forward diary. The archive can lag publication by up to 48 hours."
            ),
        }
        for filing in filings:
            published = filing.get("published_at") or ""
            events.append(
                {
                    "type": "uk_rns",
                    "region": "UK",
                    "title": filing.get("headline"),
                    "date": published[:10] if isinstance(published, str) and published else None,
                    "ticker": filing.get("ticker") or ticker_key,
                    "company": filing.get("company"),
                    "category": filing.get("category"),
                    "url": filing.get("url"),
                    "source": filing.get("source") or "National Storage Mechanism",
                }
            )

    events.sort(key=lambda item: ((item.get("date") or ""), item.get("type") or "", item.get("title") or ""))
    return {
        "as_of": as_of.isoformat(),
        "days": window_days,
        "window_end": end.isoformat(),
        "ticker": ticker_key,
        "type": kind,
        "events": events,
        "macro_count": sum(1 for item in events if item["type"] in {"fomc", "cpi"}),
        "uk_rns_count": len(filings),
        "uk_rns": rns_meta,
        "disclaimer": DISCLAIMER,
    }
