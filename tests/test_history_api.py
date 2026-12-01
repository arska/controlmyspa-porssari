"""Requests anyone can send to the public history endpoint."""

import datetime
import gc
import socket
import struct
import threading
from unittest.mock import patch

import pytest
from werkzeug.serving import make_server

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
    yield lambda query: app_module.APP.test_client().get(
        f"/api/history?{query}", buffered=True
    )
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
    assert app_module.history_lock.acquire(timeout=1)
    try:
        assert get("").status_code == 503
    finally:
        app_module.history_lock.release()
    assert get("").status_code == 200


def test_an_answer_counts_until_it_is_sent(get):
    """A slow reader keeps the whole of it in memory."""
    unread = app_module.APP.test_client().get("/api/history")
    assert get("").status_code == 503
    del unread
    gc.collect()
    assert get("").status_code == 200


@pytest.mark.usefixtures("get")
def test_a_client_that_gives_up_does_not_block_the_next():
    """Werkzeug does not close the answer when the connection is reset."""
    server = make_server("127.0.0.1", 0, app_module.APP, threaded=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with socket.create_connection(("127.0.0.1", server.server_port)) as client:
            # Close with a reset, and without reading.
            client.setsockopt(
                socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0)
            )
            building, go_on = threading.Event(), threading.Event()

            def slow(*_args):
                building.set()
                go_on.wait(5)
                return []

            with patch.object(app_module.store, "prices_between", slow):
                client.sendall(b"GET /api/history HTTP/1.1\r\nHost: x\r\n\r\n")
                assert building.wait(5)
        go_on.set()
        released = app_module.history_lock.acquire(timeout=5)
    finally:
        server.shutdown()
        server.server_close()

    assert released
    app_module.history_lock.release()


def test_a_failure_does_not_block_the_next_request(get):
    """Nothing is sent that could end it."""
    app_module.APP.config["TESTING"] = False
    with patch.object(app_module.store, "readings_between", side_effect=ValueError):
        assert get("").status_code == 500
    assert get("").status_code == 200


def test_a_stalled_connection_is_dropped():
    """Otherwise one reader could keep the endpoint, or a thread, for good."""
    with patch.object(app_module.APP, "run") as run:
        app_module.serve()

    assert 0 < run.call_args.kwargs["request_handler"].timeout <= 60
    assert run.call_args.kwargs["threaded"] is True
