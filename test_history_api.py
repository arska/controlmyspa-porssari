"""Requests anyone can send to the public history endpoint."""

import datetime

import pytest

import app as app_module

NOW = datetime.datetime.now(tz=datetime.UTC)


@pytest.fixture(name="get")
def get_fixture(monkeypatch, tmp_path):
    """Serve five readings and a price, capped at three."""
    monkeypatch.setenv("SQLITE_PATH", str(tmp_path / "test.db"))
    monkeypatch.setattr(app_module, "MAX_HISTORY_ROWS", 3)
    app_module.init_db()
    for i in range(5):
        time = NOW - datetime.timedelta(minutes=i)
        app_module.store.save_reading(time.isoformat(), 30.0, 10.0)
    app_module.store.save_prices({NOW.isoformat(): 0.1})
    yield lambda query: app_module.APP.test_client().get(f"/api/history?{query}")
    app_module.store.close()
    app_module.temperature_history.clear()
    app_module.hourly_prices.clear()


@pytest.mark.parametrize("limit", ["-1", "0", "4", "99999999999999999999", "-9" * 9])
def test_no_limit_gets_past_the_cap(get, limit):
    """SQLite takes a negative limit for none."""
    response = get(f"limit={limit}")

    assert response.status_code in (200, 400)
    assert len((response.get_json()).get("readings", [])) <= 3


def test_a_time_without_an_offset_is_utc(get):
    """It cannot be compared with one that has an offset."""
    start = (NOW - datetime.timedelta(hours=1)).replace(tzinfo=None).isoformat()

    body = get(f"from={start}").get_json()
    assert len(body["readings"]) == 3
    assert len(body["prices"]) == 1


def test_an_offset_is_respected(get):
    """Readings are stored in UTC and compared as text."""
    zone = datetime.timezone(datetime.timedelta(hours=5))
    start = (NOW + datetime.timedelta(minutes=1)).astimezone(zone)

    body = get(f"from={start.isoformat().replace('+', '%2B')}").get_json()
    assert body["readings"] == []


@pytest.mark.parametrize(
    "time", ["yesterday", "0001-01-01T00:00:00%2B14:00", "9999-12-31T23:59:59-14:00"]
)
def test_a_time_that_is_none_is_refused(get, time):
    """Not an error of ours."""
    assert get(f"from={time}").status_code == 400


def test_one_request_at_a_time(get):
    """Each builds the whole answer in the memory that control needs too."""
    with app_module.history_lock:
        assert get("").status_code == 503
    assert get("").status_code == 200
