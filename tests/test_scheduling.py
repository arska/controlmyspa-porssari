"""Tests for the scheduling policy.

These import nothing but the policy module: no Flask app, no globals, no clock
patching. Every case plans for a fixed instant, which is also what makes it
possible to replay stored history through the planner.
"""

import datetime
from zoneinfo import ZoneInfo

import pytest

import scheduling

TZ = ZoneInfo("Europe/Helsinki")
NOON = datetime.datetime(2026, 8, 20, 12, 0, tzinfo=TZ)

# A Finnish day in cents/kWh: cheap night trough, morning ramp, evening peak
DAY = [
    16.0,
    11.5,
    10.8,
    10.7,
    10.6,
    10.4,
    12.9,
    14.2,
    16.0,
    15.3,
    14.6,
    14.2,
    15.0,
    15.1,
    16.4,
    20.1,
    18.6,
    21.2,
    23.6,
    25.4,
    25.9,
    25.1,
    22.6,
    16.6,
]


def policy(**overrides):
    """Build a policy with the production defaults and a steady 15°C outside."""
    settings = {
        "temp_high": 37.0,
        "temp_min": 34.0,
        "max_hours": 6,
        "price_tolerance": 0.1,
        "deadband": 1.0,
        "cooling_k": 0.004,
        "heating_rate": 1.6,
        "outside_at": lambda _hours: 15.0,
    }
    return scheduling.Policy(**{**settings, **overrides})


MIDNIGHT = NOON.replace(hour=0)


def prices_from(start, hours, shape=None):
    """Hourly prices (EUR/kWh) starting at `start`, repeating `shape`."""
    shape = DAY if shape is None else shape
    return {
        (start + datetime.timedelta(hours=i)).isoformat(): shape[i % len(shape)] / 100
        for i in range(hours)
    }


def hour(offset_from_midnight):
    """ISO key of an hour, counted from midnight on the day of NOON."""
    return (MIDNIGHT + datetime.timedelta(hours=offset_from_midnight)).isoformat()


def reading(when, current, desired=10.0):
    """One temperature reading as the app records it."""
    return {
        "time": when.astimezone(datetime.UTC).isoformat(),
        "current_temp": current,
        "desired_temp": desired,
        "outside_temp": 15.0,
    }


def hour_at(offset_from_midnight):
    """Start of an hour, counted from midnight on the day of NOON."""
    return MIDNIGHT + datetime.timedelta(hours=offset_from_midnight)


def heated(start_hour, hours):
    """Build readings every 15 minutes of a block heated from `start_hour`."""
    start = hour_at(start_hour)
    return [
        reading(start + datetime.timedelta(minutes=15 * i), 30.5, desired=37.0)
        for i in range(hours * 4)
    ]


def test_books_the_cheapest_hours_before_the_deadline():
    """At 34.5°C, TEMP_MIN is ~7h away, so tonight's trough is out of reach.

    The cheapest hours of the day are 04:00 and 05:00, but they have passed
    and the pool cannot wait for the next ones: it books the cheapest hours
    that fall inside the deadline instead.
    """
    prices = prices_from(MIDNIGHT, 48)
    result = scheduling.plan(prices, [reading(NOON, 34.5)], NOON, policy())

    assert result.deadline_hours == pytest.approx(7.0)
    assert result.hours_needed == 2
    assert result.hours == {hour(12), hour(13)}  # cheapest of 12:00-19:00


def test_waits_while_cheaper_hours_may_still_publish():
    """With only this evening priced, TEMP_MIN is not close enough to commit."""
    prices = prices_from(NOON, 12)
    result = scheduling.plan(prices, [reading(NOON, 35.5)], NOON, policy())

    assert result.hours == set()
    assert "waiting" in result.reason


def test_waiting_keeps_a_block_that_is_about_to_start():
    """Deferring must not cancel hours already booked."""
    prices = prices_from(NOON, 12)
    booked = {NOON.isoformat()}
    result = scheduling.plan(prices, [reading(NOON, 35.5)], NOON, policy(), booked)

    assert result.hours == booked


def test_a_sensor_tick_below_target_books_nothing():
    """0.2°C below target is inside the deadband at the hour it would heat.

    The cheapest hour here is the very next one, so the pool has no time to
    cool out of the deadband before it would start heating.
    """
    cheap_next_hour = [20.0] * 24
    cheap_next_hour[13] = 5.0
    prices = prices_from(MIDNIGHT, 48, shape=cheap_next_hour)
    result = scheduling.plan(prices, [reading(NOON, 36.8)], NOON, policy())

    assert result.hours == set()
    assert result.hours_needed == 0
    assert "deadband" in result.reason


def test_sizes_the_block_from_the_temperature_at_its_start():
    """Cooling before the block starts is part of what the block must undo.

    The pool is 0.8°C low at noon — one hour's worth at 1.6°C/h — but the
    cheapest hours are tomorrow's trough, 16h out, by which time it has cooled
    far enough to need two.
    """
    prices = prices_from(MIDNIGHT, 48)
    result = scheduling.plan(prices, [reading(NOON, 36.2)], NOON, policy())

    assert result.hours_needed == 2
    assert result.hours == {hour(28), hour(29)}  # 04:00 and 05:00 tomorrow


def test_respects_the_heating_budget():
    """Hours already heated in this 14:00-14:00 window count against the cap."""
    prices = prices_from(MIDNIGHT, 24)
    history = [*heated(2, 5), reading(NOON, 33.0)]
    result = scheduling.plan(prices, history, NOON, policy(max_hours=6))

    assert result.budget_used == pytest.approx(5)
    assert len(result.hours) == 1


def test_charges_only_the_quarters_actually_heated():
    """An hour stopped after one control cycle costs a quarter, not an hour."""
    history = [
        reading(NOON.replace(hour=2, minute=7), 33.0, desired=37.0),
        reading(NOON.replace(hour=2, minute=14), 33.0, desired=37.0),  # same slot
        reading(NOON.replace(hour=5, minute=7), 33.0, desired=37.0),
        reading(NOON.replace(hour=13) - datetime.timedelta(days=1), 33.0, 37.0),
    ]
    used = scheduling.heated_hours_in_window(history, NOON, 37.0)

    assert used == pytest.approx(0.5)


def test_a_block_is_charged_for_as_long_as_it_heats():
    """A reading is taken before the setpoint is written.

    So the one at the start still shows the old setpoint, and the one at the
    end the heating setpoint of the quarter that is over.
    """
    start = hour_at(2)
    quarters = [
        reading(start + datetime.timedelta(minutes=15 * i, seconds=3), 30.0, desired)
        for i, desired in enumerate([10.0, 37.0, 37.0, 37.0, 37.0, 10.0])
    ]
    quarters.append(reading(start + datetime.timedelta(minutes=7), 30.0, 37.0))

    assert scheduling.heated_hours_in_window(quarters, NOON, 37.0) == 1.0


def test_the_last_quarter_of_a_window_is_not_charged_to_the_next():
    """Its reading is taken just after 14:00."""
    history = [reading(hour_at(14) + datetime.timedelta(seconds=3), 30.0, 37.0)]

    assert scheduling.heated_hours_in_window(history, hour_at(15), 37.0) == 0


def test_a_running_hour_is_not_cancelled_by_its_own_charge():
    """Seen on 2026-11-30 at 02:16: stopped after 15 minutes, charged in full.

    Four hours are used and two remain, the running 02:00 and the cheaper
    05:00. Charging 02:00 in full on its first reading left room for one only.
    """
    # The cheap past hours keep 10.5 out of reach of the price tolerance
    night = [5.0] * 8 + [10.0] * 4 + [10.5, 30.0, 30.0, 10.3] + [30.0] * 18
    prices = prices_from(hour_at(-10), len(night), shape=night)
    now = MIDNIGHT.replace(hour=2, minute=16)
    history = [
        *heated(-2, 4),
        reading(MIDNIGHT.replace(hour=2, minute=7), 30.5, desired=37.0),
    ]
    result = scheduling.plan(
        prices, history, now, policy(max_hours=6), {hour(2), hour(5)}
    )

    assert result.hours == {hour(2), hour(5)}


def evening_plan(shape, temp=28.0, known_hours=48, **overrides):
    """Plan at 14:00, when the whole 14:00-14:00 window has been published.

    `shape` is the window's 24 prices in cents, from 14:00.
    """
    start = MIDNIGHT.replace(hour=14)
    prices = prices_from(start, known_hours, shape=[*shape, *[90.0] * 24])
    return scheduling.plan(
        prices, [reading(start, temp)], start, policy(max_hours=4, **overrides)
    )


def test_a_cold_pool_also_heats_in_similarly_priced_hours():
    """Beyond the budget, hours within the tolerance of the 4th cheapest count."""
    shape = [10.0] * 4 + [10.9] * 2 + [11.1] + [30.0] * 17
    result = evening_plan(shape, known_hours=24, temp=27.0)

    assert result.hours_needed > 6
    assert result.hours == {hour(14 + i) for i in range(6)}  # 11.1 is too much
    assert result.reason == scheduling.BUDGET_EXHAUSTED


def test_a_price_cliff_ends_the_extra_hours():
    """The budget is spent on the cheapest hours and the peak is left alone."""
    result = evening_plan([19.0] * 4 + [25.6] + [47.0] * 19, known_hours=24)

    assert result.hours == {hour(14 + i) for i in range(4)}
    assert result.reason == scheduling.BUDGET_EXHAUSTED


def test_extra_hours_stop_at_what_the_pool_needs():
    """Flat cheap prices are no reason to heat longer than necessary."""
    result = evening_plan([10.0] * 24, known_hours=24, temp=29.0)

    assert 4 < result.hours_needed < 24
    assert len(result.hours) == result.hours_needed
    assert "similarly priced" in result.reason


def test_the_tolerance_also_widens_a_negative_price():
    """Ten percent of a price below zero must not lower the limit."""
    result = evening_plan([-10.0] * 24, known_hours=24, temp=29.0)

    assert len(result.hours) == result.hours_needed > 4


def test_leftover_hours_are_not_cheap_just_because_the_night_is_over():
    """The reference price is the whole window's, past hours included."""
    night = [10.0] * 8 + [25.0] * 16  # from midnight
    prices = prices_from(hour_at(-24), 48, shape=night)
    now = hour_at(9)
    result = scheduling.plan(
        prices, [*heated(0, 4), reading(now, 30.0)], now, policy(max_hours=4)
    )

    assert result.hours == set()
    assert result.reason == scheduling.BUDGET_EXHAUSTED


def test_an_incomplete_window_allows_no_extra_hours():
    """Without tomorrow's prices nothing says what cheap means today."""
    result = evening_plan([10.0] * 24, known_hours=10)

    assert len(result.hours) == 4


def test_missing_past_hours_allow_no_extra_hours():
    """The evening before may have been cheaper: a start without stored prices."""
    prices = prices_from(MIDNIGHT, 24, shape=[10.0])
    result = scheduling.plan(
        prices, [reading(hour_at(9), 29.0)], hour_at(9), policy(max_hours=4)
    )

    assert result.hours_needed > 4
    assert len(result.hours) == 4


@pytest.mark.parametrize(
    "day",
    [
        datetime.datetime(2026, 3, 28, 14, tzinfo=TZ),
        datetime.datetime(2026, 10, 24, 14, tzinfo=TZ),
    ],
    ids=["23 hours", "25 hours"],
)
@pytest.mark.parametrize("missing", [0, 1])
def test_a_clock_change_does_not_hide_or_fake_a_missing_hour(day, missing):
    """A window across a clock change is an hour shorter or longer."""
    end = (day + datetime.timedelta(days=1)).astimezone(datetime.UTC)
    time = day.astimezone(datetime.UTC)
    prices = {}
    while time < end:
        prices[time.astimezone(TZ).isoformat()] = 0.1
        time += datetime.timedelta(hours=1)
    if missing:
        del prices[(day + datetime.timedelta(hours=6)).isoformat()]

    result = scheduling.plan(prices, [reading(day, 25.0)], day, policy(max_hours=4))

    assert result.hours_needed > 4
    assert len(result.hours) == (4 if missing else result.hours_needed)


def test_no_budget_allows_no_extra_hours():
    """A budget of zero has no reference price to be similar to."""
    prices = prices_from(MIDNIGHT, 48)
    result = scheduling.plan(prices, [reading(NOON, 30.0)], NOON, policy(max_hours=0))

    assert result.hours == set()


def test_books_nothing_before_the_first_reading():
    """A restart must not guess a temperature and heat on it."""
    prices = prices_from(NOON, 48)
    result = scheduling.plan(prices, [], NOON, policy())

    assert result.hours == set()
    assert "no temperature reading" in result.reason


def test_ignores_hours_that_have_already_passed():
    """Only the current hour onwards can be booked."""
    prices = prices_from(NOON.replace(hour=0), 24)
    result = scheduling.plan(prices, [reading(NOON, 34.5)], NOON, policy())

    assert all(
        datetime.datetime.fromisoformat(h) >= NOON.replace(minute=0)
        for h in result.hours
    )


def test_plans_for_any_instant_not_just_now():
    """The same inputs at two different instants give two different plans.

    Nothing here touches the clock, which is what lets stored history be
    replayed through the planner to evaluate a policy change after the fact.
    """
    prices = prices_from(NOON.replace(hour=0), 48)
    history = [reading(NOON, 34.5)]

    at_noon = scheduling.plan(prices, history, NOON, policy())
    at_three_am = scheduling.plan(prices, history, NOON.replace(hour=3), policy())

    assert at_noon.hours != at_three_am.hours
    # At 03:00 the 04:00 and 05:00 trough is still ahead and still cheapest
    assert at_three_am.hours == {
        NOON.replace(hour=4).isoformat(),
        NOON.replace(hour=5).isoformat(),
    }


def test_falls_back_past_the_deadline_when_it_cannot_be_met():
    """A pool below TEMP_MIN can use any future hour, deadline or not."""
    prices = prices_from(NOON, 24)
    result = scheduling.plan(prices, [reading(NOON, 32.0)], NOON, policy())

    assert result.deadline_hours == pytest.approx(0.0)
    assert len(result.hours) == result.hours_needed > 0
