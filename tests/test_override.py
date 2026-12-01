"""Overrides across restarts, and the cold override that has no end time.

The database is a real SQLite file and the spa is a mock, as everywhere.
"""

import datetime
import json
import sqlite3
import threading
import typing
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
import requests

import app as app_module
import scheduling
import storage
import thermal

HOUR = datetime.timedelta(hours=1)


def now():
    """Return the current time, as app.py reads it."""
    return datetime.datetime.now(tz=datetime.UTC)


def forget():
    """Drop what a new process would not have."""
    app_module.store.close()
    app_module.store = storage.Store()
    app_module.temperature_history.clear()
    app_module.recent_updates.clear()
    app_module.hourly_prices.clear()
    app_module.heating_schedule = set()
    app_module.manual_override_endtime = datetime.datetime.fromtimestamp(
        0, tz=datetime.UTC
    )
    app_module.manual_override_from_device = False
    app_module.manual_override_temp = None
    app_module.cold_mode = False
    app_module._spa_api = None  # noqa: SLF001


def restart():
    """Start again on the same database."""
    forget()
    app_module.init_db()


class Spa:
    """A spa that keeps the setpoint it is given, unless Balboa is down."""

    info: typing.ClassVar = {}

    def __init__(self):
        """Start at the automatic low setpoint."""
        self.current_temp = 30.0
        self.setpoint = 10.0
        self.down = False

    def refresh(self):
        """Fail like a real request during an outage."""
        if self.down:
            raise requests.exceptions.ConnectionError

    @property
    def desired_temp(self):
        """Return the setpoint."""
        return self.setpoint

    @desired_temp.setter
    def desired_temp(self, value):
        self.refresh()
        self.setpoint = value


@pytest.fixture(name="spa", autouse=True)
def spa_fixture(monkeypatch, tmp_path):
    """Run on a database, with a spa that keeps the setpoint it is given."""
    for key, value in {
        "TEMP_HIGH": "37",
        "TEMP_LOW": "10",
        "TEMP_MIN": "34",
        "TEMP_OVERRIDE": "0",
        "SQLITE_PATH": str(tmp_path / "test.db"),
        "TELEGRAM_BOT_TOKEN": "tok",
        "TELEGRAM_CHAT_ID": "123",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("ADMIN_PASSWORD", raising=False)
    spa = Spa()

    def log_in(*_args):
        spa.refresh()
        return spa

    with (
        patch("app.controlmyspa.ControlMySpa", side_effect=log_in),
        patch("app.send_telegram"),
        patch("tenacity.nap.time.sleep"),
        patch("app.SPA_RETRY_SECONDS", 0),
    ):
        restart()
        yield spa
        forget()


def act(action):
    """Press a button of the web page."""
    response = app_module.APP.test_client().post(
        "/api/override", json={"action": action}
    )
    return response.get_json()


def command(text, update_id=None):
    """Send a command to the bot and return what it answers."""
    app_module.send_telegram.reset_mock()
    app_module.APP.test_client().post(
        "/telegram",
        json={
            "update_id": update_id,
            "message": {"chat": {"id": 123}, "text": text},
        },
        headers={"X-Telegram-Bot-Api-Secret-Token": app_module.webhook_secret("tok")},
    )
    return " ".join(str(call) for call in app_module.send_telegram.call_args_list)


def book_this_hour():
    """Put the running hour on the schedule."""
    hour = datetime.datetime.now(ZoneInfo("Europe/Helsinki")).replace(
        minute=0, second=0, microsecond=0
    )
    app_module.heating_schedule = {hour.isoformat()}


# --- Deadlines survive a restart ---


@pytest.mark.parametrize(("action", "setpoint"), [("heat", 36.5), ("cold", 10.5)])
def test_a_requested_override_keeps_its_deadline(spa, action, setpoint):
    """A deploy restarts the pod, which is no reason to end an override."""
    act(action)
    deadline = app_module.manual_override_endtime

    restart()
    book_this_hour()
    app_module.control()

    assert deadline > now()
    assert app_module.manual_override_endtime == deadline
    assert spa.desired_temp == setpoint  # control stayed away


def test_a_detected_override_keeps_its_deadline_and_where_it_came_from(spa):
    """It still ends when the spa is back on a setpoint."""
    spa.desired_temp = 30.0
    app_module.control()
    deadline = app_module.manual_override_endtime

    restart()

    assert deadline > now()
    assert app_module.manual_override_endtime == deadline
    spa.desired_temp = 10.0
    app_module.control()
    assert app_module.manual_override_endtime < now()


def test_a_disabled_override_stays_disabled():
    """Ending an override is as durable as starting one."""
    act("heat")
    act("disable")

    restart()

    assert app_module.manual_override_endtime < now()


def test_an_override_that_ran_out_during_a_restart_is_over(spa):
    """Its setpoint must not be taken for a new turn of the dial."""
    act("heat")
    app_module.store.save_settings({"override_until": (now() - HOUR).isoformat()})
    restart()
    app_module.control()

    assert spa.desired_temp == 10.0
    assert app_module.manual_override_endtime < now()


def test_overrides_work_without_a_database(monkeypatch):
    """Local development has no /data."""
    monkeypatch.setenv("SQLITE_PATH", "/nonexistent/test.db")
    restart()

    assert act("cold_unlimited")["override_active"]
    assert not act("disable")["override_active"]


# --- So does the plan ---


def plan_to_heat_now():
    """Let the planner book the running hour, the only one with a price."""
    book_this_hour()
    (hour,) = app_module.heating_schedule
    app_module.heating_schedule = set()
    app_module.hourly_prices[hour] = 0.1
    app_module.temperature_history.append(
        {
            "time": now().isoformat(),
            "current_temp": 30.0,
            "desired_temp": 10.0,
            "outside_temp": 0.0,
        }
    )
    app_module.calculate_schedule()
    assert app_module.heating_schedule == {hour}


def test_a_restart_does_not_stop_a_running_heating_hour(spa):
    """Control runs at once, the first plan a minute later."""
    plan_to_heat_now()
    app_module.control()
    assert spa.setpoint == 37

    restart()
    app_module.control()

    assert spa.setpoint == 37


def test_a_plan_that_was_dropped_stays_dropped(spa):
    """Only the newest plan counts."""
    plan_to_heat_now()
    app_module.hourly_prices.clear()
    app_module.calculate_schedule()

    restart()
    app_module.control()

    assert spa.setpoint == 10


def test_a_plan_for_a_warm_pool_does_not_come_back_in_the_cold_override(spa):
    """Its hours were booked for 37 degrees."""
    plan_to_heat_now()
    app_module.hourly_prices.clear()
    act("cold_unlimited")

    restart()
    app_module.control()

    assert spa.setpoint == 10


def test_an_unchanged_plan_is_not_written_again():
    """It is made every 15 minutes."""
    plan_to_heat_now()
    with patch.object(app_module.store, "save_settings") as save:
        app_module.calculate_schedule()

    save.assert_not_called()


# --- A setpoint the spa did not take ---


@pytest.mark.parametrize(("action", "setpoint"), [("heat", 36.5), ("cold", 10.5)])
@pytest.mark.parametrize("restarted", [False, True])
def test_an_override_asked_for_in_an_outage_is_set_afterwards(
    spa, action, setpoint, restarted
):
    """Balboa is down for a while several times a month."""
    spa.setpoint = 37.0
    spa.down = True
    act(action)
    spa.down = False
    if restarted:
        restart()
    app_module.control()

    assert spa.setpoint == setpoint


def test_a_dial_turned_during_an_override_is_respected(spa):
    """The setpoint is repeated only until the spa has taken it."""
    act("heat")
    app_module.control()
    spa.setpoint = 38.0
    app_module.control()

    assert spa.setpoint == 38.0


@pytest.mark.parametrize(("then", "setpoint"), [("disable", 10.0), ("cold", 10.5)])
def test_a_request_stuck_in_retries_gives_way_to_a_newer_one(spa, then, setpoint):
    """The retries of "heat" must not write after the owner changed their mind."""
    retries = []

    def change_of_mind(_seconds):
        if not retries:
            retries.append(1)
            spa.down = False
            act(then)

    spa.down = True
    with (
        patch("app.SPA_RETRY_SECONDS", 600),
        patch("tenacity.nap.time.sleep", side_effect=change_of_mind),
    ):
        act("heat")

    assert retries
    assert spa.setpoint == setpoint
    app_module.control()
    assert spa.setpoint == setpoint


def test_a_run_that_ends_an_expired_override_still_retries(spa):
    """Its own change of the state is not a newer request."""
    spa.setpoint = 36.5
    app_module.manual_override_endtime = now() - HOUR
    real = Spa.desired_temp.fset
    failures = []

    def fail_once(self, value):
        if not failures:
            failures.append(1)
            raise requests.exceptions.ConnectionError
        real(self, value)

    with (
        patch("app.SPA_RETRY_SECONDS", 600),
        patch.object(Spa, "desired_temp", Spa.desired_temp.setter(fail_once)),
    ):
        app_module.control()

    assert failures
    assert spa.setpoint == 10


def test_a_request_that_starts_writing_late_gives_way_too(spa):
    """It was overtaken between changing the state and its first attempt."""
    real, waiting, go_on = app_module.set_temp, threading.Event(), threading.Event()

    def late_once(*args, **kwargs):
        if not waiting.is_set():
            waiting.set()
            go_on.wait(5)
        real(*args, **kwargs)

    with patch("app.set_temp", side_effect=late_once):
        older = threading.Thread(target=act, args=("heat",))
        older.start()
        assert waiting.wait(5)
        act("cold")
        go_on.set()
        older.join(5)

    assert spa.setpoint == 10.5


def test_a_dial_turned_before_a_retry_is_detected(spa):
    """Only the setpoint that is being replaced is not a turn of the dial."""
    spa.setpoint = 37.0

    def turned_meanwhile(self, _value):
        self.setpoint = 38.0
        raise requests.exceptions.ConnectionError

    with (
        patch("app.SPA_RETRY_SECONDS", 600),
        patch.object(Spa, "desired_temp", Spa.desired_temp.setter(turned_meanwhile)),
    ):
        app_module.control()

    assert spa.setpoint == 38.0
    assert app_module.manual_override_endtime > now()
    assert app_module.manual_override_from_device


def test_a_control_run_does_not_overwrite_a_newer_request(spa):
    """The request waits for a write that has begun, and then has the last word."""
    book_this_hour()
    writing, go_on = threading.Event(), threading.Event()
    real = Spa.desired_temp.fset

    def slow(self, value):
        if not writing.is_set():
            writing.set()
            go_on.wait(5)
        real(self, value)

    with patch.object(Spa, "desired_temp", Spa.desired_temp.setter(slow)):
        job = threading.Thread(target=app_module.control)
        job.start()
        writing.wait(5)
        request = threading.Thread(target=act, args=("cold",))
        request.start()
        request.join(0.3)
        go_on.set()
        job.join(5)
        request.join(5)

    assert spa.setpoint == 10.5


# --- Telegram delivers at least once ---


def test_a_repeated_update_runs_once():
    """Telegram sends it again when the answer takes too long."""
    with patch.object(app_module, "_resume_command") as resume:
        command("/disable", update_id=7)
        command("/disable", update_id=7)

    assert resume.call_count == 1


def test_different_updates_all_run():
    """Their numbers may go down: Telegram picks a new one after a quiet week."""
    with patch.object(app_module, "_resume_command") as resume:
        command("/disable", update_id=7)
        command("/disable", update_id=3)

    assert resume.call_count == 2


# --- Control does not depend on the database ---


def test_control_goes_on_when_the_database_cannot_be_written(spa):
    """History is worth less than a pool that heats through a price peak."""
    spa.setpoint = 37.0
    app_module.store._conn.close()  # noqa: SLF001
    app_module.store._conn = FullDisk()  # noqa: SLF001
    app_module.control()

    assert spa.setpoint == 10
    act("heat")
    assert spa.setpoint == 36.5


class FullDisk:
    """A connection on a disk without space."""

    def __enter__(self):
        """Begin."""

    def __exit__(self, *_args):
        """Give the error on."""

    def executemany(self, *_args):
        """Fail."""
        message = "database or disk is full"
        raise sqlite3.OperationalError(message)

    def close(self):
        """Do nothing."""


# --- The cold override ---


def planned_policy():
    """Return the policy the planner is given."""
    with patch("app.scheduling.plan", wraps=scheduling.plan) as plan:
        app_module.calculate_schedule()
    return plan.call_args.args[3]


def test_the_cold_override_keeps_the_pool_between_10_and_15(spa):
    """Control goes on, by price, with other limits."""
    assert act("cold_unlimited")["override_active"]

    assert spa.desired_temp == 10
    assert (planned_policy().temp_high, planned_policy().temp_min) == (15, 10)
    book_this_hour()
    app_module.control()
    assert spa.desired_temp == 15


def test_the_cold_override_lasts_through_a_restart(spa):
    """It has no end time, so nothing but a request ends it."""
    act("cold_unlimited")

    restart()
    book_this_hour()
    app_module.control()

    assert spa.desired_temp == 15
    assert act("invalid")["override_active"]


def test_the_low_limit_does_not_depend_on_temp_low(spa, monkeypatch):
    """TEMP_LOW is 27 by default, above the cold override's high limit."""
    monkeypatch.setenv("TEMP_LOW", "27")
    act("cold_unlimited")

    assert spa.desired_temp == 10


def test_hours_booked_for_a_warm_pool_are_dropped():
    """A deferred decision keeps booked hours, and these were for 37 degrees."""
    book_this_hour()
    act("cold_unlimited")

    assert app_module.heating_schedule == set()


def test_ending_the_cold_override_is_durable(spa):
    """The normal limits are back, and stay."""
    act("cold_unlimited")
    assert not act("disable")["override_active"]

    restart()
    book_this_hour()
    app_module.control()

    assert spa.desired_temp == 37


@pytest.mark.parametrize("cold", [True, False])
def test_a_setpoint_from_before_the_switch_is_not_a_turn_of_the_dial(spa, cold):
    """When the write fails, the next cycle still reads the old setpoint."""
    app_module.cold_mode = cold
    spa.desired_temp = 37.0 if cold else 15.0
    app_module.control()

    assert spa.desired_temp == 10
    assert app_module.manual_override_endtime < now()


@pytest.mark.parametrize(("action", "setpoint"), [("heat", 36.5), ("cold", 10.5)])
def test_a_timed_override_replaces_the_cold_one(spa, action, setpoint):
    """With the normal limits, and normal control after it."""
    act("cold_unlimited")
    act(action)

    assert spa.desired_temp == setpoint
    restart()
    assert not app_module.cold_mode


def test_the_cold_override_replaces_a_timed_one(spa):
    """Otherwise the pool would stay hot until the deadline."""
    act("heat")
    act("cold_unlimited")

    assert spa.desired_temp == 10
    restart()
    assert app_module.manual_override_endtime < now()


def test_the_dial_pauses_the_cold_override_without_ending_it(spa):
    """Somebody at the pool is a reason to wait, not to warm it for days."""
    act("cold_unlimited")
    spa.desired_temp = 30.0
    app_module.control()

    assert spa.desired_temp == 30.0
    assert app_module.manual_override_endtime > now()
    assert app_module.cold_mode


def test_the_bot_starts_shows_and_ends_the_cold_override(spa):
    """The same as the web page."""
    assert "until disabled" in command("/cold_unlimited")
    assert spa.desired_temp == 10
    assert "until disabled" in command("/status")
    assert "/cold_unlimited" in command("/help")
    assert "disabled via Telegram" in command("/disable")
    assert not app_module.cold_mode


def test_the_web_page_shows_the_cold_override():
    """With the button that ends it, and none that starts another."""
    client = app_module.APP.test_client()
    assert 'data-action="cold_unlimited"' in client.get("/").text
    act("cold_unlimited")

    page = client.get("/").text
    assert "until disabled" in page
    assert 'data-action="disable"' in page
    assert 'data-action="cold_unlimited"' not in page


def test_the_alert_rule_can_see_the_cold_override():
    """SpaTooCold is silenced by this gauge."""
    client = app_module.APP.test_client()
    assert "spa_cold_mode 0.0" in client.get("/metrics").text
    act("cold_unlimited")

    assert "spa_cold_mode 1.0" in client.get("/metrics").text
    assert "spa_manual_override_seconds_remaining 0.0" in client.get("/metrics").text


# --- Requests and the control job run in different threads ---


@pytest.mark.parametrize(
    ("first", "second", "key"),
    [
        (
            lambda: app_module._set_override(now() + HOUR),  # noqa: SLF001
            app_module._clear_override,  # noqa: SLF001
            "override_until",
        ),
        (
            lambda: app_module._set_cold_mode(on=True),  # noqa: SLF001
            lambda: app_module._set_cold_mode(on=False),  # noqa: SLF001
            "cold_mode",
        ),
        (
            lambda: app_module._set_schedule({"an hour"}),  # noqa: SLF001
            lambda: app_module._set_schedule(set()),  # noqa: SLF001
            "heating_schedule",
        ),
    ],
)
def test_the_database_ends_up_with_the_state_in_memory(first, second, key):
    """A slow write must not land after the one of a later change."""
    save = app_module.store.save_settings
    writing, go_on = threading.Event(), threading.Event()

    def slow_once(settings):
        if not writing.is_set():
            writing.set()
            go_on.wait(5)
        save(settings)

    with patch.object(app_module.store, "save_settings", side_effect=slow_once):
        threads = [threading.Thread(target=first), threading.Thread(target=second)]
        threads[0].start()
        writing.wait(5)
        threads[1].start()
        threads[1].join(0.3)  # done here only if nothing holds it back
        go_on.set()
        for thread in threads:
            thread.join(5)

    in_memory = {
        "override_until": app_module.manual_override_endtime.isoformat(),
        "cold_mode": str(int(app_module.cold_mode)),
        "heating_schedule": json.dumps(sorted(app_module.heating_schedule)),
    }
    assert app_module.store.settings()[key] == in_memory[key]


# --- What the cold override must not disturb ---


def test_heating_towards_a_low_setpoint_is_not_cooling():
    """A pool held at 15 degrees would measure as very well insulated."""
    start = now()
    history = [
        {
            "time": (start + i * HOUR).isoformat(),
            "current_temp": temp,
            "desired_temp": desired,
            "outside_temp": 0.0,
        }
        for i, (temp, desired) in enumerate(
            [
                *((14.0 - i / 2, 10) for i in range(5)),
                *((12.5, 15), (14.0, 15), (15.0, 15)),
                *((14.5 - i / 2, 10) for i in range(4)),
            ]
        )
    ]

    periods = thermal.cooling_periods(history, 37)

    assert len(periods) == 2
    assert min(periods) > 0.03


def test_settings_round_trip(tmp_path):
    """The newest value of each key wins."""
    store = storage.Store(str(tmp_path / "settings.db"))
    store.save_settings({"a": "1", "b": "2"})
    store.save_settings({"b": "3"})
    store.close()

    reopened = storage.Store(str(tmp_path / "settings.db"))
    assert reopened.settings() == {"a": "1", "b": "3"}
    reopened.close()
    assert reopened.settings() == {}
    reopened.save_settings({"a": "2"})


# --- One cached spa client, one caller at a time ---


def test_the_spa_lock_is_held_through_the_write():
    """Two callers share one spa client, so the write runs under the lock."""
    writing = threading.Event()
    finish = threading.Event()
    original = Spa.desired_temp.fset

    def blocking_setter(self, value):
        writing.set()
        assert finish.wait(5)
        original(self, value)

    with patch.object(
        Spa, "desired_temp", property(Spa.desired_temp.fget, blocking_setter)
    ):
        writer = threading.Thread(target=lambda: app_module.set_temp(37.0))
        writer.start()
        assert writing.wait(5)  # the writer is inside the spa write
        held = not app_module._spa_api_lock.acquire(timeout=0.3)  # noqa: SLF001
        if not held:
            app_module._spa_api_lock.release()  # noqa: SLF001
        finish.set()
        writer.join(5)

    assert held, "set_temp released the spa lock before the write"
