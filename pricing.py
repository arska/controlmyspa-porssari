"""Spot price handling: fetching, aggregating and remembering hourly prices.

spot-hinta.fi serves 15-minute prices for today and (from ~14:00) tomorrow.
These helpers turn that into the hourly dict the scheduler works with, and
decide how long past hours stay in memory for the chart.
"""

import collections
import datetime
import logging
import math
import os

import requests

SPOT_HINTA_API = "https://api.spot-hinta.fi"
# Named tuple for the except clause — ruff's formatter strips inline parens.
FETCH_ERRORS = (requests.exceptions.RequestException, ValueError)
NOT_FOUND = 404
TOO_MANY_REQUESTS = 429
SERVER_ERROR = 500
QUARTERS_PER_HOUR = 4
NIGHT_START = 22
NIGHT_END = 7

logger = logging.getLogger(__name__)


def margin(hour: int) -> float:
    """Return the price margin (EUR/kWh) for the given hour of day.

    Covers transmission costs, retailer margin, etc. Configurable via
    PRICE_MARGIN_NIGHT (22:00-07:00) and PRICE_MARGIN_DAY (07:00-22:00).
    Default: 0 (no margin).
    """
    night = float(os.getenv("PRICE_MARGIN_NIGHT", "0")) / 100  # c/kWh → EUR/kWh
    day = float(os.getenv("PRICE_MARGIN_DAY", "0")) / 100
    if hour >= NIGHT_START or hour < NIGHT_END:
        return night
    return day


def _is_outage(error: BaseException) -> bool:
    """Whether a spot-hinta.fi failure ends on its own.

    A rate limit, a server error, a timeout or a dropped connection is gone by
    the next fetch, 15 minutes later, and that interval is all the backoff a
    429 asks for. Any other 4xx or an unparsable body stays broken until the
    code changes.
    """
    if isinstance(error, requests.exceptions.HTTPError):
        return error.response is not None and (
            error.response.status_code == TOO_MANY_REQUESTS
            or error.response.status_code >= SERVER_ERROR
        )
    return isinstance(
        error, (requests.exceptions.Timeout, requests.exceptions.ConnectionError)
    )


def fetch_entries() -> list[dict]:
    """Fetch raw 15-min price entries from spot-hinta.fi /Today and /DayForward."""
    entries: list[dict] = []
    for endpoint in ("/Today", "/DayForward"):
        try:
            resp = requests.get(f"{SPOT_HINTA_API}{endpoint}", timeout=10)
            if resp.status_code == NOT_FOUND and endpoint == "/DayForward":
                # Day-ahead prices aren't published yet (normal before ~13:00 CET)
                logger.info("day-ahead prices not yet available")
                continue
            resp.raise_for_status()
            entries.extend(resp.json())
        except FETCH_ERRORS as error:
            if _is_outage(error):
                # Sentry makes an event of every ERROR record. Remembered
                # prices cover the gap and SpaPricesStale reports a long one.
                logger.warning("failed to fetch %s: %r", endpoint, error)
            else:
                logger.exception("failed to fetch %s", endpoint)
    return entries


def aggregate(entries: list[dict]) -> dict[str, float]:
    """Average the quarter-hour entries of each hour and add the margin.

    Entries without a UTC offset or a finite price are dropped: one of them
    would fail every comparison in the status page and the planner, and stay
    in the database.
    """
    groups: dict[datetime.datetime, list[float]] = collections.defaultdict(list)
    for entry in entries:
        dt = datetime.datetime.fromisoformat(entry["DateTime"])
        if dt.tzinfo is None or not math.isfinite(entry["PriceWithTax"]):
            logger.warning("ignoring price entry %r", entry)
            continue
        hour = dt.replace(minute=0, second=0, microsecond=0)
        groups[hour].append(entry["PriceWithTax"])
    return {
        hour.isoformat(): sum(prices) / len(prices) + margin(hour.hour)
        for hour, prices in groups.items()
        if len(prices) == QUARTERS_PER_HOUR
    }


def within_memory(time_key: str, memory_hours: int) -> bool:
    """Return whether a price interval is recent enough to keep in memory."""
    try:
        price_time = datetime.datetime.fromisoformat(time_key)
    except ValueError:
        logger.warning("ignoring price with unparsable timestamp %r", time_key)
        return False
    if price_time.tzinfo is None:
        price_time = price_time.replace(tzinfo=datetime.UTC)
    cutoff = datetime.datetime.now(tz=datetime.UTC) - datetime.timedelta(
        hours=memory_hours
    )
    return price_time >= cutoff


def merge(
    remembered: dict[str, float], fresh: dict[str, float], memory_hours: int
) -> dict[str, float]:
    """Merge freshly fetched prices over remembered ones, dropping stale entries.

    spot-hinta.fi only serves today and tomorrow, so past prices would vanish
    from the chart on every fetch. Keep them for memory_hours; freshly fetched
    values always win over remembered ones for the same interval.
    """
    kept = {
        k: v
        for k, v in remembered.items()
        if k not in fresh and within_memory(k, memory_hours)
    }
    return kept | fresh


def cheapest_first(candidates: dict[str, float]) -> list[str]:
    """Order hours by price, resolving ties to the earliest hour.

    Equal prices are common on Nordpool; without the time tiebreak the order
    would be dict insertion order, which is arbitrary for prices restored from
    SQLite.
    """
    return sorted(
        candidates, key=lambda k: (candidates[k], datetime.datetime.fromisoformat(k))
    )
