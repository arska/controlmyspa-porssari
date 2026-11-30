"""Tests for what is accepted from spot-hinta.fi."""

import pytest

import pricing


def quarters(price=0.1, offset="+02:00"):
    """Four entries of one hour."""
    return [
        {"DateTime": f"2026-11-30T10:{m:02}:00{offset}", "PriceWithTax": price}
        for m in (0, 15, 30, 45)
    ]


def test_an_hour_is_the_average_of_its_quarters():
    """Keyed by its start."""
    assert pricing.aggregate(quarters()) == {
        "2026-11-30T10:00:00+02:00": pytest.approx(0.1)
    }


@pytest.mark.parametrize(
    "entries", [quarters(offset=""), quarters(float("nan")), quarters(float("inf"))]
)
def test_entries_the_app_cannot_compare_are_dropped(entries):
    """One time without an offset would fail the status page and the planner."""
    assert pricing.aggregate(entries) == {}
