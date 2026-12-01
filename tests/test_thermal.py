"""Tests for the thermal model."""

import pytest

import thermal


def outside(*temps):
    """Give the air temperature of an hour, the last one for all that follow."""
    return lambda hour: temps[min(hour, len(temps) - 1)]


def test_a_pool_that_never_gets_that_cold_has_no_deadline():
    """Zero means it already is, and heats at once."""
    assert (
        thermal.hours_until(10, 13, 0.007, outside(14.0))
        == thermal.MAX_PREDICTION_HOURS
    )


@pytest.mark.parametrize("warm_hour", [0, 5])
def test_one_warm_hour_does_not_end_the_prediction(warm_hour):
    """The pool does not cool in that hour and goes on cooling after it."""
    cold = thermal.hours_until(10, 13, 0.007, outside(0.0))
    air = [0.0] * 10
    air[warm_hour] = 14.0

    assert 0 < cold <= thermal.hours_until(10, 13, 0.007, outside(*air)) <= cold + 1


def test_a_pool_that_is_cold_already_is_due():
    """Nothing to wait for."""
    assert thermal.hours_until(34, 33, 0.007, outside(40.0)) == 0
