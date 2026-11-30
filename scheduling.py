"""Which hours to heat: the scheduling policy.

Pure functions. The caller supplies the prices, the temperature history, the
moment to plan for and the measured constants; the module returns the hours to
heat and why. No globals, no clock, no environment — so a plan can be computed
for any instant, including replaying stored history to see what a change to
the policy would have done.
"""

import dataclasses
import datetime
import math
from typing import TYPE_CHECKING

import pricing
import thermal

if TYPE_CHECKING:
    from collections.abc import Callable

BUDGET_WINDOW_START_HOUR = 14  # spot-hinta publishes tomorrow at ~14:00
SLOT_MINUTES = 15  # control() runs every 15 minutes, so heating comes in these
BUDGET_EXHAUSTED = "budget exhausted, pool may drop below TEMP_MIN"
READING_DELAY = datetime.timedelta(minutes=1)  # a reading lands after its quarter
SIZING_ROUNDS = 3  # sizing and picking settle in one or two; this is the guard


@dataclasses.dataclass(frozen=True)
class Policy:  # pylint: disable=too-many-instance-attributes
    """Everything the planner needs besides the data itself.

    The temperatures and the budget come from configuration; cooling_k,
    heating_rate and outside_at are what the thermal model currently believes.
    """

    temp_high: float
    temp_min: float
    max_hours: int
    price_tolerance: float
    deadband: float
    cooling_k: float
    heating_rate: float
    outside_at: Callable[[int], float]


@dataclasses.dataclass(frozen=True)
class Plan:
    """The hours to heat, and the reasoning that produced them."""

    hours: set[str]
    reason: str
    deadline_hours: float = 0.0
    hours_needed: int = 0
    budget_used: float = 0.0


def budget_window_start(now: datetime.datetime) -> datetime.datetime:
    """Start of the 14:00-14:00 budget window that `now` falls in."""
    start = now.replace(
        hour=BUDGET_WINDOW_START_HOUR, minute=0, second=0, microsecond=0
    )
    if now.hour < BUDGET_WINDOW_START_HOUR:
        start -= datetime.timedelta(days=1)
    return start


def heated_hours_in_window(
    history: list[dict], now: datetime.datetime, temp_high: float
) -> float:
    """Hours already heated in the current budget window, by the quarter.

    Charging whole hours cancelled a running hour as soon as its first reading
    used up the budget it was booked on. A reading is taken before the setpoint
    is written, so it shows what was set until then: the one at the end of a
    block belongs to the quarter that is over.
    """
    window_start = budget_window_start(now)
    slots: set[datetime.datetime] = set()
    for entry in history:
        entry_time = datetime.datetime.fromisoformat(entry["time"]) - READING_DELAY
        if entry_time >= window_start and entry["desired_temp"] >= temp_high:
            minute = entry_time.minute // SLOT_MINUTES * SLOT_MINUTES
            slots.add(entry_time.replace(minute=minute, second=0, microsecond=0))
    return len(slots) * SLOT_MINUTES / 60


def extra_hours_limit(
    prices: dict[str, float], now: datetime.datetime, policy: Policy
) -> float | None:
    """Highest price at which heating may go on beyond the budget.

    Measured against the whole budget window, past hours included: the
    cheapest of what is left after an unused night can still be a peak. None
    while the window's prices are incomplete, which is when nothing says what
    cheap means.
    """
    start = budget_window_start(now)
    end = start + datetime.timedelta(days=1)
    # In UTC, because a window across a clock change has 23 or 25 hours.
    start, end = start.astimezone(datetime.UTC), end.astimezone(datetime.UTC)
    times = {
        k: datetime.datetime.fromisoformat(k).astimezone(datetime.UTC) for k in prices
    }
    window = {k: time for k, time in times.items() if start <= time < end}
    known_hours = {time.replace(minute=0) for time in window.values()}
    if len(known_hours) < (end - start) / datetime.timedelta(hours=1):
        return None
    if not 0 < policy.max_hours <= len(window):
        return None
    reference = sorted(prices[k] for k in window)[policy.max_hours - 1]
    return reference + abs(reference) * policy.price_tolerance


def affordable_hours(
    wanted: list[str],
    budget: int,
    prices: dict[str, float],
    now: datetime.datetime,
    policy: Policy,
) -> list[str]:
    """Of the wanted hours, cheapest first: the budget, then similar prices."""
    limit = extra_hours_limit(prices, now, policy)
    if limit is None:
        return wanted[:budget]
    return wanted[:budget] + [k for k in wanted[budget:] if prices[k] <= limit]


def candidate_hours(
    future_prices: dict[str, float],
    now: datetime.datetime,
    deadline_hours: float,
    hours_needed: int,
) -> dict[str, float]:
    """Price hours before the deadline, falling back to all future prices.

    When there are not enough hours left before TEMP_MIN to matter, honouring
    the deadline would only mean buying expensive hours that cannot save it.
    """
    if deadline_hours <= 0:
        return future_prices
    deadline = now + datetime.timedelta(hours=deadline_hours)
    within = {
        k: v
        for k, v in future_prices.items()
        if datetime.datetime.fromisoformat(k) <= deadline
    }
    return within if len(within) >= hours_needed else future_prices


def hours_needed_at(
    current_temp: float,
    start: datetime.datetime,
    now: datetime.datetime,
    policy: Policy,
) -> int:
    """Hours of heating needed to reach temp_high for a block starting at `start`.

    The pool cools until the block starts, so it is sized against the
    temperature it will have then, not the warmer one it has now.

    Nothing is booked while the pool is within the deadband of the target: the
    spa's sensor resolves 0.5°C, so without one every sensor tick books a fresh
    hour of heating at whatever price happens to be cheapest next.
    """
    hours = (start - now).total_seconds() / 3600
    temp_then = thermal.temp_after(
        current_temp, hours, policy.cooling_k, policy.outside_at
    )
    if temp_then > policy.temp_high - policy.deadband:
        return 0
    return math.ceil((policy.temp_high - temp_then) / policy.heating_rate)


def can_wait_for_prices(
    deadline_hours: float, future_prices: dict[str, float], now: datetime.datetime
) -> bool:
    """Whether the pool survives past the last price hour we know about.

    spot-hinta.fi publishes tomorrow at ~14:00, so before then the cheapest
    *known* hour is often an expensive one later today. If TEMP_MIN is not at
    risk before the horizon runs out, booking can wait until the cheaper hours
    are actually visible.
    """
    if deadline_hours <= 0:
        return False
    horizon = max(datetime.datetime.fromisoformat(k) for k in future_prices)
    hours_to_horizon = (horizon - now).total_seconds() / 3600 + 1
    return deadline_hours > hours_to_horizon


def size_and_pick(
    future_prices: dict[str, float],
    now: datetime.datetime,
    deadline_hours: float,
    current_temp: float,
    policy: Policy,
) -> tuple[list[str], int]:
    """Order hours cheapest-first and size the block from its own start time.

    Sizing and picking depend on each other — a bigger block may start earlier,
    and an earlier start needs fewer hours — so this iterates to a fixed point.
    """
    needed = hours_needed_at(current_temp, now, now, policy)
    ordered: list[str] = []
    for _ in range(SIZING_ROUNDS):
        candidates = candidate_hours(future_prices, now, deadline_hours, max(needed, 1))
        ordered = pricing.cheapest_first(candidates)
        block = ordered[: max(needed, 1)]
        start = min(datetime.datetime.fromisoformat(k) for k in block)
        resized = hours_needed_at(current_temp, start, now, policy)
        if resized == needed:
            break
        needed = resized
    return ordered, needed


def plan(
    prices: dict[str, float],
    history: list[dict],
    now: datetime.datetime,
    policy: Policy,
    booked: set[str] = frozenset(),
) -> Plan:
    """Decide which hours to heat, given prices and where the pool is now.

    `booked` is the plan currently in force: deferring a decision must not
    cancel a block that is about to start.
    """
    if not history:
        # Before the first reading, assuming any temperature is a guess, and
        # guessing TEMP_MIN looks like an emergency worth heating through.
        return Plan(set(booked), "no temperature reading yet")

    current_temp = history[-1]["current_temp"]
    deadline_hours = thermal.hours_until(
        policy.temp_min, current_temp, policy.cooling_k, policy.outside_at
    )

    current_hour = now.replace(minute=0, second=0, microsecond=0)
    future_prices = {
        k: v
        for k, v in prices.items()
        if datetime.datetime.fromisoformat(k) >= current_hour
    }
    if not future_prices:
        return Plan(set(), "no future prices", deadline_hours)

    if can_wait_for_prices(deadline_hours, future_prices, now):
        return Plan(
            {k for k in booked if k in future_prices},
            "waiting for cheaper hours to publish",
            deadline_hours,
        )

    ordered, needed = size_and_pick(
        future_prices, now, deadline_hours, current_temp, policy
    )
    used = heated_hours_in_window(history, now, policy.temp_high)
    remaining_budget = max(0, math.ceil(policy.max_hours - used))
    ordered = ordered[:needed]
    picked = affordable_hours(ordered, remaining_budget, prices, now, policy)

    reason = "booked the cheapest hours before the deadline"
    if needed == 0:
        reason = "within the deadband of the target"
    elif len(picked) < len(ordered):
        reason = BUDGET_EXHAUSTED
    elif len(picked) > remaining_budget:
        reason = "booked similarly priced hours beyond the budget"
    return Plan(set(picked), reason, deadline_hours, needed, used)
