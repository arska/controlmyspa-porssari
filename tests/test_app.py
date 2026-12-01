"""Tests for controlmyspa-porssari application."""

import datetime
import os
import sqlite3
import time
import typing
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import prometheus_client
import pytest
import requests

import app as app_module
import storage


@pytest.fixture(autouse=True)
def _reset_state():
    """Reset global state between tests."""
    app_module.temperature_history.clear()
    app_module.manual_override_endtime = datetime.datetime.fromtimestamp(
        0, tz=datetime.UTC
    )
    app_module.manual_override_from_device = False
    app_module.cold_mode = False
    app_module.recent_updates.clear()
    app_module.manual_override_temp = None
    app_module.latest_outside_temp = None
    app_module.store = storage.Store()
    app_module.hourly_prices = {}
    app_module.heating_schedule = set()
    app_module.cooling_k = app_module.DEFAULT_COOLING_K
    app_module.heating_rate = app_module.DEFAULT_HEATING_RATE
    app_module.weather_forecast = {}
    # A cached client is a mock from the previous test, and reusing it would
    # skip the construction the next test is about to assert on.
    app_module._spa_api = None  # noqa: SLF001
    yield


def _remember_reading(current, desired):
    """Record a reading taken just now."""
    app_module.temperature_history.append(
        {
            "time": datetime.datetime.now(tz=datetime.UTC).isoformat(),
            "current_temp": current,
            "desired_temp": desired,
            "outside_temp": None,
        }
    )


@pytest.fixture
def fast_retries():
    """Let tenacity's 10 minutes of retries pass without sleeping."""
    real_monotonic = time.monotonic
    fake_offset = [0.0]

    def advancing_monotonic():
        return real_monotonic() + fake_offset[0]

    def advancing_sleep(seconds):
        fake_offset[0] += seconds

    with (
        patch("time.monotonic", side_effect=advancing_monotonic),
        patch("tenacity.nap.time.sleep", side_effect=advancing_sleep),
    ):
        yield


@pytest.fixture
def client():
    """Flask test client."""
    app_module.APP.config["TESTING"] = True
    with app_module.APP.test_client() as c:
        # What Telegram sends, for the token "tok" the tests configure.
        c.environ_base["HTTP_X_TELEGRAM_BOT_API_SECRET_TOKEN"] = (
            app_module.webhook_secret("tok")
        )
        yield c


# --- Status page tests ---


class TestStatusPage:
    """Tests for the main status page."""

    def test_status_page_loads_with_cached_pool(self, client):
        """Status page renders when pool data is cached."""
        _remember_reading(35.0, 37)
        resp = client.get("/")
        assert resp.status_code == 200
        assert b"35" in resp.data
        assert b"37" in resp.data

    def test_status_page_draws_now_line(self, client):
        """Status page chart includes the 'now' marker plugin."""
        resp = client.get("/")
        assert b"nowLine" in resp.data

    def test_status_page_loads_without_cache(self, client):
        """Status page renders even with no cached data (API failure)."""
        real_monotonic = time.monotonic
        fake_offset = [0.0]

        def advancing_monotonic():
            return real_monotonic() + fake_offset[0]

        def advancing_sleep(seconds):
            fake_offset[0] += seconds

        with (
            patch(
                "app.controlmyspa.ControlMySpa",
                side_effect=requests.exceptions.ConnectionError("no api"),
            ),
            patch("time.monotonic", side_effect=advancing_monotonic),
            patch("tenacity.nap.time.sleep", side_effect=advancing_sleep),
        ):
            resp = client.get("/")
            assert resp.status_code == 200

    def test_status_page_loads_with_heating_schedule(self, client):
        """Status page renders when heating schedule is set."""
        tz = ZoneInfo("Europe/Helsinki")
        current_hour = datetime.datetime.now(tz).replace(
            minute=0, second=0, microsecond=0
        )
        app_module.heating_schedule = {current_hour.isoformat()}
        _remember_reading(35, 37)
        resp = client.get("/")
        assert resp.status_code == 200


# --- Temperature API tests ---


class TestTemperatureAPI:
    """Tests for /api/temperatures endpoint."""

    def test_returns_empty_history(self, client):
        """Returns empty history when no data recorded."""
        resp = client.get("/api/temperatures")
        data = resp.get_json()
        assert data["history"] == []
        assert data["future"] == []

    def test_returns_history_data(self, client):
        """Returns recorded temperature history."""
        app_module.temperature_history.append(
            {
                "time": "2024-01-01T12:00:00+00:00",
                "current_temp": 35.0,
                "desired_temp": 37,
            }
        )
        resp = client.get("/api/temperatures")
        data = resp.get_json()
        assert len(data["history"]) == 1
        assert data["history"][0]["current_temp"] == 35.0

    @patch.dict("os.environ", {"TEMP_HIGH": "37", "TEMP_LOW": "27"})
    def test_returns_temp_bounds(self, client):
        """Returns configured temp_high and temp_low."""
        resp = client.get("/api/temperatures")
        data = resp.get_json()
        assert data["temp_high"] == 37
        assert data["temp_low"] == 27

    def test_returns_the_measured_rates(self, client):
        """The API exposes both estimated constants, not just cooling."""
        app_module.cooling_k = 0.0041
        app_module.heating_rate = 1.7
        resp = client.get("/api/temperatures")
        data = resp.get_json()
        assert data["cooling_k"] == pytest.approx(0.0041)
        assert data["heating_rate"] == pytest.approx(1.7)

    def test_returns_outside_temp(self, client):
        """Returns the latest outside temperature."""
        app_module.latest_outside_temp = 7.5
        resp = client.get("/api/temperatures")
        data = resp.get_json()
        assert data["outside_temp"] == 7.5

    def test_forecast_times_carry_the_utc_offset(self, client):
        """The chart parses times with new Date(), which reads a bare time as local.

        Open-Meteo's forecast keys are UTC without an offset. Sent as they were,
        a browser in Helsinki drew the forecast three hours early, while every
        other series, sent with +00:00, sat where it belongs.
        """
        app_module.weather_forecast = {"2026-09-15T13:00": 14.2}

        forecast = client.get("/api/temperatures").get_json()["weather_forecast"]

        assert forecast == [{"time": "2026-09-15T13:00:00+00:00", "temp": 14.2}]

    def test_history_maxlen(self, client):
        """Temperature history is a bounded ring buffer, a week deep."""
        capacity = app_module.temperature_history.maxlen
        for i in range(capacity + 100):
            app_module.temperature_history.append(
                {
                    "time": f"2024-01-01T{i:05d}",
                    "current_temp": 30 + (i % 10),
                    "desired_temp": 37,
                }
            )
        assert len(app_module.temperature_history) == capacity


# --- Override API tests ---


class TestOverrideAPI:
    """Tests for /api/override endpoint."""

    def test_enable_override(self, client):
        """Enabling override sets future endtime."""
        resp = client.post(
            "/api/override",
            json={"action": "enable"},
            content_type="application/json",
        )
        data = resp.get_json()
        assert data["override_active"] is True
        assert app_module.manual_override_endtime > datetime.datetime.now(
            tz=datetime.UTC
        )

    @patch("app.control")
    def test_disable_override(self, mock_control, client):
        """Disabling override resets endtime and calls control with skip flag."""
        # First enable
        app_module.manual_override_endtime = datetime.datetime.now(
            tz=datetime.UTC
        ) + datetime.timedelta(hours=12)
        # Then disable
        resp = client.post(
            "/api/override",
            json={"action": "disable"},
            content_type="application/json",
        )
        data = resp.get_json()
        assert data["override_active"] is False
        mock_control.assert_called_once_with(
            request=app_module._override_state()  # noqa: SLF001
        )

    def test_invalid_action(self, client):
        """Invalid action returns current state without changes."""
        resp = client.post(
            "/api/override",
            json={"action": "invalid"},
            content_type="application/json",
        )
        data = resp.get_json()
        assert data["override_active"] is False

    def test_no_body(self, client):
        """Request with no JSON body doesn't crash."""
        resp = client.post(
            "/api/override",
            content_type="application/json",
        )
        assert resp.status_code == 200

    @patch("app.controlmyspa.ControlMySpa")
    def test_heat_override(self, mock_spa_cls, client, monkeypatch):
        """Heat action sets spa temp to TEMP_HIGH - 0.5 and enables override."""
        monkeypatch.setenv("TEMP_HIGH", "37")
        monkeypatch.setenv("TEMP_LOW", "10")
        mock_spa = MagicMock()
        mock_spa.current_temp = 35
        mock_spa.desired_temp = 37
        mock_spa_cls.return_value = mock_spa
        resp = client.post(
            "/api/override",
            json={"action": "heat"},
            content_type="application/json",
        )
        data = resp.get_json()
        assert data["override_active"] is True
        assert mock_spa.desired_temp == 36.5

    @patch("app.controlmyspa.ControlMySpa")
    def test_heat_override_sets_12h_endtime(self, mock_spa_cls, client, monkeypatch):
        """Heat action sets manual override endtime 12 hours in the future."""
        monkeypatch.setenv("TEMP_HIGH", "37")
        monkeypatch.setenv("TEMP_LOW", "10")
        mock_spa = MagicMock()
        mock_spa.current_temp = 35
        mock_spa.desired_temp = 37
        mock_spa_cls.return_value = mock_spa
        client.post(
            "/api/override",
            json={"action": "heat"},
            content_type="application/json",
        )
        expected_min = datetime.datetime.now(tz=datetime.UTC) + datetime.timedelta(
            hours=11, minutes=59
        )
        assert app_module.manual_override_endtime > expected_min

    @patch("app.controlmyspa.ControlMySpa")
    def test_heat_override_updates_cache_and_history(
        self, mock_spa_cls, client, monkeypatch
    ):
        """Heat action updates cached pool data and temperature history."""
        monkeypatch.setenv("TEMP_HIGH", "37")
        monkeypatch.setenv("TEMP_LOW", "10")
        mock_spa = MagicMock()
        mock_spa.current_temp = 35
        mock_spa.desired_temp = 37
        mock_spa_cls.return_value = mock_spa
        client.post(
            "/api/override",
            json={"action": "heat"},
            content_type="application/json",
        )
        pool = app_module.recent_reading()
        # set_temp reads desired_temp from API before setting the new value
        assert pool["desired_temp"] == 37
        assert pool["current_temp"] == 35
        assert len(app_module.temperature_history) == 1
        assert app_module.temperature_history[0]["desired_temp"] == 37

    @patch("app.controlmyspa.ControlMySpa")
    def test_heat_override_button_label(self, mock_spa_cls, client, monkeypatch):
        """Status page shows heat button with correct temperature."""
        monkeypatch.setenv("TEMP_HIGH", "37")
        monkeypatch.setenv("CONTROLMYSPA_USER", "test")
        monkeypatch.setenv("CONTROLMYSPA_PASS", "test")
        mock_spa = MagicMock()
        mock_spa.current_temp = 35
        mock_spa.desired_temp = 37
        mock_spa_cls.return_value = mock_spa
        resp = client.get("/")
        assert b"36.5" in resp.data
        assert b"Keep the pool heated to 36.5" in resp.data

    @patch("app.controlmyspa.ControlMySpa")
    def test_cold_override(self, mock_spa_cls, client, monkeypatch):
        """Cold action sets spa temp to TEMP_LOW and enables 24h override."""
        monkeypatch.setenv("TEMP_HIGH", "37")
        monkeypatch.setenv("TEMP_LOW", "10")
        mock_spa = MagicMock()
        mock_spa.current_temp = 35
        mock_spa.desired_temp = 37
        mock_spa_cls.return_value = mock_spa
        resp = client.post(
            "/api/override",
            json={"action": "cold"},
            content_type="application/json",
        )
        data = resp.get_json()
        assert data["override_active"] is True
        assert mock_spa.desired_temp == 10.5
        expected_min = datetime.datetime.now(tz=datetime.UTC) + datetime.timedelta(
            hours=23, minutes=59
        )
        assert app_module.manual_override_endtime > expected_min


# --- Control logic tests ---


class TestControlLogic:
    """Tests for the control() function."""

    @patch("app.set_temp")
    def test_no_prices_sets_low(self, mock_set_temp, monkeypatch):
        """Control sets TEMP_LOW when no prices/schedule available."""
        monkeypatch.setenv("TEMP_HIGH", "37")
        monkeypatch.setenv("TEMP_LOW", "27")
        monkeypatch.setenv("TEMP_OVERRIDE", "0")
        app_module.heating_schedule = set()
        with app_module.APP.app_context():
            app_module.control()
        mock_set_temp.assert_called_once_with(27, request=None)

    @patch("app.set_temp")
    def test_heating_hour_sets_high(self, mock_set_temp, monkeypatch):
        """Control sets TEMP_HIGH when current hour is in heating_schedule."""
        monkeypatch.setenv("TEMP_HIGH", "37")
        monkeypatch.setenv("TEMP_LOW", "27")
        monkeypatch.setenv("TEMP_OVERRIDE", "0")
        tz = ZoneInfo("Europe/Helsinki")
        current_hour = datetime.datetime.now(tz).replace(
            minute=0, second=0, microsecond=0
        )
        app_module.heating_schedule = {current_hour.isoformat()}
        with app_module.APP.app_context():
            app_module.control()
        mock_set_temp.assert_called_once_with(37, request=None)

    @patch("app.set_temp")
    def test_non_heating_hour_sets_low(self, mock_set_temp, monkeypatch):
        """Control sets TEMP_LOW when current hour is not in heating_schedule."""
        monkeypatch.setenv("TEMP_HIGH", "37")
        monkeypatch.setenv("TEMP_LOW", "27")
        monkeypatch.setenv("TEMP_OVERRIDE", "0")
        tz = ZoneInfo("Europe/Helsinki")
        # Put a different hour in the schedule
        other_hour = (datetime.datetime.now(tz) + datetime.timedelta(hours=5)).replace(
            minute=0, second=0, microsecond=0
        )
        app_module.heating_schedule = {other_hour.isoformat()}
        with app_module.APP.app_context():
            app_module.control()
        mock_set_temp.assert_called_once_with(27, request=None)

    @patch("app.set_temp")
    def test_temp_override_env(self, mock_set_temp, monkeypatch):
        """TEMP_OVERRIDE env var overrides all logic."""
        monkeypatch.setenv("TEMP_HIGH", "37")
        monkeypatch.setenv("TEMP_LOW", "27")
        monkeypatch.setenv("TEMP_OVERRIDE", "40")
        app_module.heating_schedule = set()
        with app_module.APP.app_context():
            app_module.control()
        mock_set_temp.assert_called_once_with(40, request=None)


# --- set_temp tests ---


class TestSetTemp:
    """Tests for the set_temp() function."""

    @patch.dict("os.environ", {"TEMP_HIGH": "37", "TEMP_LOW": "27"})
    @patch("app.controlmyspa.ControlMySpa")
    def test_records_temperature_history(self, mock_api_class):
        """set_temp appends to temperature_history."""
        mock_api = MagicMock()
        mock_api.current_temp = 34.5
        mock_api.desired_temp = 37
        mock_api_class.return_value = mock_api

        with app_module.APP.app_context():
            app_module.set_temp(37)

        assert len(app_module.temperature_history) == 1
        assert app_module.temperature_history[0]["current_temp"] == 34.5
        assert app_module.temperature_history[0]["desired_temp"] == 37

    @patch.dict("os.environ", {"TEMP_HIGH": "37", "TEMP_LOW": "27"})
    @patch("app.controlmyspa.ControlMySpa")
    def test_caches_pool_data(self, mock_api_class):
        """set_temp caches pool data."""
        mock_api = MagicMock()
        mock_api.current_temp = 34.5
        mock_api.desired_temp = 37
        mock_api_class.return_value = mock_api

        with app_module.APP.app_context():
            app_module.set_temp(37)
            pool = app_module.recent_reading()

        assert pool["current_temp"] == 34.5
        assert pool["desired_temp"] == 37

    @patch.dict("os.environ", {"TEMP_HIGH": "37", "TEMP_LOW": "27"})
    @patch("app.controlmyspa.ControlMySpa")
    def test_sets_temp_when_different(self, mock_api_class):
        """set_temp updates API when desired differs from target."""
        mock_api = MagicMock()
        mock_api.current_temp = 34.5
        mock_api.desired_temp = 27
        mock_api_class.return_value = mock_api

        with app_module.APP.app_context():
            app_module.set_temp(37)

        assert mock_api.desired_temp == 37

    @patch.dict("os.environ", {"TEMP_HIGH": "37", "TEMP_LOW": "27"})
    @patch("app.controlmyspa.ControlMySpa")
    def test_skips_when_same(self, mock_api_class):
        """set_temp doesn't update API when desired == target."""
        mock_api = MagicMock()
        mock_api.current_temp = 35
        mock_api.desired_temp = 37
        mock_api_class.return_value = mock_api

        with app_module.APP.app_context():
            app_module.set_temp(37)

        # desired_temp was read as 37, and we're setting 37
        # so the property setter should not be called with a new value
        # (it stays 37 from the mock)

    @patch.dict("os.environ", {"TEMP_HIGH": "37", "TEMP_LOW": "27"})
    @patch("app.controlmyspa.ControlMySpa")
    def test_records_outside_temp_in_history(self, mock_api_class):
        """set_temp records the latest outside temp with each reading."""
        mock_api = MagicMock()
        mock_api.current_temp = 34.5
        mock_api.desired_temp = 37
        mock_api_class.return_value = mock_api
        app_module.latest_outside_temp = -3.2
        with app_module.APP.app_context():
            app_module.set_temp(37)
        assert app_module.temperature_history[-1]["outside_temp"] == -3.2

    @patch.dict("os.environ", {"TEMP_HIGH": "37", "TEMP_LOW": "27"})
    @patch("app.controlmyspa.ControlMySpa")
    def test_records_api_success_timestamp(self, mock_api_class):
        """A successful read stamps the API success gauge with a recent time."""
        mock_api = MagicMock()
        mock_api.current_temp = 36.0
        mock_api.desired_temp = 37.0
        mock_api_class.return_value = mock_api
        app_module.metrics.API_LAST_SUCCESS.set(0)

        with app_module.APP.app_context():
            app_module.set_temp(37)

        payload, _ = app_module.metrics.render()
        stamp = next(
            float(line.split()[-1])
            for line in payload.decode().splitlines()
            if line.startswith("spa_api_last_success_timestamp_seconds ")
        )
        now = datetime.datetime.now(tz=datetime.UTC).timestamp()
        assert abs(now - stamp) < 60

    @patch.dict("os.environ", {"TEMP_HIGH": "37", "TEMP_LOW": "27"})
    @patch("app.controlmyspa.ControlMySpa")
    def test_manual_override_detection(self, mock_api_class):
        """Detects manual override when temp differs from HIGH/LOW."""
        mock_api = MagicMock()
        mock_api.current_temp = 35
        mock_api.desired_temp = 33  # neither 37 nor 27
        mock_api_class.return_value = mock_api

        with app_module.APP.app_context():
            app_module.set_temp(37)

        # Should have set a 12h override
        assert app_module.manual_override_endtime > datetime.datetime.now(
            tz=datetime.UTC
        )

    @patch.dict("os.environ", {"TEMP_HIGH": "37", "TEMP_LOW": "27"})
    @patch("app.controlmyspa.ControlMySpa")
    def test_retries_on_keyerror(self, mock_api_class):
        """set_temp retries on KeyError and logs RetryError gracefully."""
        mock_api_class.side_effect = KeyError("currentState")
        real_monotonic = time.monotonic
        fake_offset = [0.0]

        def advancing_monotonic():
            return real_monotonic() + fake_offset[0]

        def advancing_sleep(seconds):
            fake_offset[0] += seconds

        with (
            patch("time.monotonic", side_effect=advancing_monotonic),
            patch("tenacity.nap.time.sleep", side_effect=advancing_sleep),
            app_module.APP.app_context(),
        ):
            app_module.set_temp(37)

        # Should have retried multiple times before giving up
        assert mock_api_class.call_count > 1
        # No temperature history recorded since all attempts failed
        assert len(app_module.temperature_history) == 0

    @patch.dict("os.environ", {"TEMP_HIGH": "37", "TEMP_LOW": "27"})
    @patch("app.sentry_sdk.capture_exception")
    @patch("app.controlmyspa.ControlMySpa")
    def test_exhausted_retries_report_the_underlying_error(
        self, mock_api_class, mock_capture, caplog
    ):
        """The cause of a failed read reaches Sentry and the log, not just RetryError.

        In 2026-09 Balboa removed GET /spas. Every read failed with a 404 for a
        week, and all anyone could see was an info line naming RetryError.
        """
        response = MagicMock(status_code=404)
        not_found = requests.exceptions.HTTPError(
            "404 Client Error: Not Found for url: https://iot.controlmyspa.com/spas",
            response=response,
        )
        mock_api_class.side_effect = not_found
        real_monotonic = time.monotonic
        fake_offset = [0.0]

        def advancing_monotonic():
            return real_monotonic() + fake_offset[0]

        def advancing_sleep(seconds):
            fake_offset[0] += seconds

        with (
            patch("time.monotonic", side_effect=advancing_monotonic),
            patch("tenacity.nap.time.sleep", side_effect=advancing_sleep),
            app_module.APP.app_context(),
            caplog.at_level("WARNING"),
        ):
            app_module.set_temp(37)

        mock_capture.assert_called_once_with(not_found)
        warnings = [r for r in caplog.records if r.levelname == "WARNING"]
        assert any("Not Found for url" in r.getMessage() for r in warnings)

    @pytest.mark.usefixtures("fast_retries")
    @pytest.mark.parametrize(
        "cause",
        [
            requests.exceptions.ReadTimeout("Read timed out. (read timeout=10)"),
            requests.exceptions.ConnectionError("Connection reset by peer"),
            requests.exceptions.HTTPError(
                "502 Server Error: Bad Gateway",
                response=MagicMock(status_code=502),
            ),
            app_module.SpaOfflineError("the spa gateway may be offline"),
        ],
        ids=["timeout", "connection", "5xx", "gateway-offline"],
    )
    @patch.dict("os.environ", {"TEMP_HIGH": "37", "TEMP_LOW": "27"})
    @patch("app.sentry_sdk.capture_exception")
    @patch("app.controlmyspa.ControlMySpa")
    def test_transient_outage_is_not_reported_to_sentry(
        self, mock_api_class, mock_capture, cause, caplog
    ):
        """Balboa goes away for under an hour several times a month.

        Reporting each of those opened a Sentry issue (CONTROLMYSPA-PORSSARI-4A,
        -4B) for an outage that fixed itself. An outage that lasts is
        SpaApiUnreachable's job; the cause still reaches the log and the counter.
        """
        mock_api_class.side_effect = cause
        failures = prometheus_client.REGISTRY.get_sample_value("spa_api_failures_total")

        with app_module.APP.app_context(), caplog.at_level("WARNING"):
            app_module.set_temp(37)

        mock_capture.assert_not_called()
        assert (
            prometheus_client.REGISTRY.get_sample_value("spa_api_failures_total")
            == failures + 1
        )
        warnings = [r for r in caplog.records if r.levelname == "WARNING"]
        assert any(str(cause) in r.getMessage() for r in warnings)

    @pytest.mark.usefixtures("fast_retries")
    @pytest.mark.parametrize(
        "cause",
        [
            requests.exceptions.HTTPError(
                "401 Client Error: Unauthorized",
                response=MagicMock(status_code=401),
            ),
            KeyError("currentState"),
        ],
        ids=["4xx", "changed-response"],
    )
    @patch.dict("os.environ", {"TEMP_HIGH": "37", "TEMP_LOW": "27"})
    @patch("app.sentry_sdk.capture_exception")
    @patch("app.controlmyspa.ControlMySpa")
    def test_failure_that_will_not_fix_itself_is_reported(
        self, mock_api_class, mock_capture, cause
    ):
        """Rejected credentials or a changed API stay broken until someone acts."""
        mock_api_class.side_effect = cause

        with app_module.APP.app_context():
            app_module.set_temp(37)

        mock_capture.assert_called_once_with(cause)

    @patch.dict("os.environ", {"TEMP_HIGH": "37", "TEMP_LOW": "27"})
    @patch("app.controlmyspa.ControlMySpa")
    def test_active_override_skips_temp_change(self, mock_api_class):
        """set_temp returns early when manual override endtime is in future."""
        mock_api = MagicMock()
        mock_api.current_temp = 35
        mock_api.desired_temp = 33  # neither 37 nor 27
        mock_api_class.return_value = mock_api
        # Set an active override
        app_module.manual_override_endtime = datetime.datetime.now(
            tz=datetime.UTC
        ) + datetime.timedelta(hours=6)

        with app_module.APP.app_context():
            app_module.set_temp(37)

        # Should not have changed the temp — override is active
        assert mock_api.desired_temp == 33


# --- update_weather tests ---


class TestUpdateWeather:
    """Tests for the update_weather() function."""

    @patch("app.requests.get")
    def test_fetches_outside_temp_and_forecast(self, mock_get):
        """Successfully parses Open-Meteo response with current + hourly forecast."""
        now = datetime.datetime.now(datetime.UTC)
        mock_get.return_value, base = self._open_meteo([1, 2], now)

        with app_module.APP.app_context():
            app_module.update_weather()

        assert app_module.latest_outside_temp == 12.3
        assert len(app_module.weather_forecast) == 2
        next_hour = (base + datetime.timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M")
        assert app_module.weather_forecast[next_hour] == 11.0

    @staticmethod
    def _open_meteo(hour_offsets, now):
        """Build an Open-Meteo body with hourly values at `hour_offsets` from `now`.

        Times are naive UTC, as Open-Meteo returns them without a timezone.
        """
        base = now.replace(minute=0, second=0, microsecond=0)
        times = [
            (base + datetime.timedelta(hours=h)).strftime("%Y-%m-%dT%H:%M")
            for h in hour_offsets
        ]
        response = MagicMock()
        response.json.return_value = {
            "current": {"temperature_2m": 12.3},
            "hourly": {
                "time": times,
                "temperature_2m": [10.0 + h for h in hour_offsets],
            },
        }
        return response, base

    @patch("app.requests.get")
    def test_asks_for_the_past_two_weeks(self, mock_get):
        """past_days is ignored once forecast_hours is set; past_hours is not."""
        mock_get.return_value, _ = self._open_meteo(
            [0], datetime.datetime.now(datetime.UTC)
        )
        with app_module.APP.app_context():
            app_module.update_weather()

        params = mock_get.call_args.args[1]
        assert params["past_hours"] == app_module.WEATHER_PAST_HOURS == 14 * 24
        assert "past_days" not in params

    @patch("app.requests.get")
    def test_stores_past_hours_without_a_spa_reading(
        self, mock_get, tmp_path, monkeypatch
    ):
        """Outside temperature persists on its own, so a spa outage leaves no gap.

        Every fetch rewrites the past two weeks, which is also what fills a gap
        left by an app or weather outage.
        """
        monkeypatch.setenv("SQLITE_PATH", str(tmp_path / "test.db"))
        with app_module.APP.app_context():
            app_module.init_db()
        now = datetime.datetime.now(datetime.UTC)
        mock_get.return_value, base = self._open_meteo([-48, -1, 0, 1, 2], now)

        with app_module.APP.app_context():
            app_module.update_weather()

        stored = app_module.store.weather_between(
            base - datetime.timedelta(days=3), base + datetime.timedelta(days=1)
        )
        assert stored == [
            {
                "time": (base + datetime.timedelta(hours=h)).isoformat(),
                "outside_temp": 10.0 + h,
            }
            for h in (-48, -1, 0)
        ]
        assert not app_module.temperature_history
        app_module.store.close()

    @patch("app.requests.get")
    def test_forecast_starts_at_the_current_hour(self, mock_get):
        """The past hours fetched for storage must not turn up as forecast."""
        now = datetime.datetime.now(datetime.UTC)
        mock_get.return_value, base = self._open_meteo([-48, -1, 0, 1], now)

        with app_module.APP.app_context():
            app_module.update_weather()

        assert sorted(app_module.weather_forecast) == [
            (base + datetime.timedelta(hours=h)).strftime("%Y-%m-%dT%H:%M")
            for h in (0, 1)
        ]

    @patch("app.requests.get")
    def test_skips_hours_without_a_value(self, mock_get, tmp_path, monkeypatch):
        """Open-Meteo returns null for hours it has no value for; store none."""
        monkeypatch.setenv("SQLITE_PATH", str(tmp_path / "test.db"))
        with app_module.APP.app_context():
            app_module.init_db()
        now = datetime.datetime.now(datetime.UTC)
        response, base = self._open_meteo([-2, -1], now)
        response.json.return_value["hourly"]["temperature_2m"] = [None, 9.0]
        mock_get.return_value = response

        with app_module.APP.app_context():
            app_module.update_weather()

        stored = app_module.store.weather_between(
            base - datetime.timedelta(hours=3), base
        )
        assert [row["outside_temp"] for row in stored] == [9.0]
        app_module.store.close()

    @patch("app.requests.get", side_effect=requests.exceptions.ConnectionError("no"))
    def test_keeps_last_value_on_error(self, mock_get):
        """Leaves the previous value untouched when the API is unreachable."""
        app_module.latest_outside_temp = 5.0
        with app_module.APP.app_context():
            app_module.update_weather()
        assert app_module.latest_outside_temp == 5.0

    @patch("app.requests.get")
    def test_handles_malformed_response(self, mock_get):
        """Does not crash when the response is missing expected keys."""
        mock_response = MagicMock()
        mock_response.json.return_value = {"unexpected": "shape"}
        mock_get.return_value = mock_response
        with app_module.APP.app_context():
            app_module.update_weather()
        assert app_module.latest_outside_temp is None


# --- Telegram tests ---


class TestTelegram:
    """Tests for Telegram notification functions."""

    @patch.dict("os.environ", {"TELEGRAM_BOT_TOKEN": "tok", "TELEGRAM_CHAT_ID": "123"})
    @patch("app.requests.post")
    def test_send_telegram_sends_message(self, mock_post):
        """send_telegram sends a message via Telegram Bot API."""
        mock_post.return_value = MagicMock(status_code=200)
        with app_module.APP.app_context():
            app_module.send_telegram("hello")
        mock_post.assert_called_once()
        args, kwargs = mock_post.call_args
        assert "tok" in args[0]
        assert kwargs["json"]["chat_id"] == "123"
        assert kwargs["json"]["text"] == "hello"

    @patch.dict(
        "os.environ",
        {"TELEGRAM_BOT_TOKEN": "tok", "TELEGRAM_CHAT_ID": "111,222"},
    )
    @patch("app.requests.post")
    def test_send_telegram_multiple_chat_ids(self, mock_post):
        """send_telegram sends to all chat IDs when no specific chat_id given."""
        mock_post.return_value = MagicMock(status_code=200)
        with app_module.APP.app_context():
            app_module.send_telegram("hello")
        assert mock_post.call_count == 2
        chat_ids = [c.kwargs["json"]["chat_id"] for c in mock_post.call_args_list]
        assert "111" in chat_ids
        assert "222" in chat_ids

    @patch.dict(
        "os.environ",
        {"TELEGRAM_BOT_TOKEN": "tok", "TELEGRAM_CHAT_ID": "111,222"},
    )
    @patch("app.requests.post")
    def test_send_telegram_specific_chat_id(self, mock_post):
        """send_telegram sends to specific chat_id when provided."""
        mock_post.return_value = MagicMock(status_code=200)
        with app_module.APP.app_context():
            app_module.send_telegram("hello", chat_id="333")
        mock_post.assert_called_once()
        assert mock_post.call_args.kwargs["json"]["chat_id"] == "333"

    @patch("app.requests.post")
    def test_send_telegram_no_config_does_nothing(self, mock_post):
        """send_telegram does nothing if env vars are missing."""
        with app_module.APP.app_context():
            app_module.send_telegram("hello")
        mock_post.assert_not_called()

    @patch.dict("os.environ", {"TELEGRAM_BOT_TOKEN": "tok", "TELEGRAM_CHAT_ID": "123"})
    @patch("app.requests.post", side_effect=requests.exceptions.ConnectionError("fail"))
    def test_send_telegram_handles_exception(self, mock_post):
        """send_telegram logs and continues on request failure."""
        with app_module.APP.app_context():
            app_module.send_telegram("hello")  # should not raise
        mock_post.assert_called_once()

    @patch.dict("os.environ", {"TELEGRAM_CHAT_ID": "111, 222 ,333"})
    def test_get_allowed_chat_ids(self):
        """get_allowed_chat_ids parses comma-separated list with whitespace."""
        result = app_module.get_allowed_chat_ids()
        assert result == {"111", "222", "333"}

    def test_get_allowed_chat_ids_empty(self):
        """get_allowed_chat_ids returns empty set when env var missing."""
        result = app_module.get_allowed_chat_ids()
        assert result == set()


class TestTelegramWebhook:
    """Tests for Telegram webhook route."""

    @patch.dict(
        "os.environ",
        {
            "TELEGRAM_BOT_TOKEN": "tok",
            "TELEGRAM_CHAT_ID": "123",
            "TEMP_HIGH": "37",
            "TEMP_LOW": "10",
        },
    )
    @patch("app.send_telegram")
    def test_status_command(self, mock_tg, client):
        """Bot responds to /status with temperature info."""
        _remember_reading(35.0, 37)
        resp = client.post(
            "/telegram", json={"message": {"chat": {"id": 123}, "text": "/status"}}
        )
        assert resp.status_code == 200
        mock_tg.assert_called_once()
        reply_text = mock_tg.call_args[0][0]
        assert "35" in reply_text

    @patch.dict(
        "os.environ",
        {
            "TELEGRAM_BOT_TOKEN": "tok",
            "TELEGRAM_CHAT_ID": "123",
            "TEMP_HIGH": "37",
            "TEMP_LOW": "10",
        },
    )
    @patch("app.send_telegram")
    def test_status_command_no_pool_data(self, mock_tg, client):
        """Bot responds to /status with error when no pool data."""
        client.post(
            "/telegram",
            json={"message": {"chat": {"id": 123}, "text": "/status"}},
        )
        mock_tg.assert_called_once()
        assert "no pool data" in mock_tg.call_args[0][0].lower()

    @patch.dict(
        "os.environ",
        {
            "TELEGRAM_BOT_TOKEN": "tok",
            "TELEGRAM_CHAT_ID": "123",
            "TEMP_HIGH": "37",
            "TEMP_LOW": "10",
        },
    )
    @patch("app.send_telegram")
    def test_status_command_with_override(self, mock_tg, client):
        """Bot shows override info in /status when override is active."""
        _remember_reading(35.0, 37)
        app_module.manual_override_endtime = datetime.datetime.now(
            tz=datetime.UTC
        ) + datetime.timedelta(hours=6)
        client.post(
            "/telegram",
            json={"message": {"chat": {"id": 123}, "text": "/status"}},
        )
        mock_tg.assert_called_once()
        assert "override" in mock_tg.call_args[0][0].lower()

    @patch.dict(
        "os.environ",
        {
            "TELEGRAM_BOT_TOKEN": "tok",
            "TELEGRAM_CHAT_ID": "123",
        },
    )
    @patch("app.send_telegram")
    def test_schedule_command_no_config(self, mock_tg, client):
        """Bot responds to /schedule with error when no price data available."""
        client.post(
            "/telegram",
            json={"message": {"chat": {"id": 123}, "text": "/schedule"}},
        )
        mock_tg.assert_called_once()
        assert "no price data" in mock_tg.call_args[0][0].lower()

    @patch.dict(
        "os.environ",
        {
            "TELEGRAM_BOT_TOKEN": "tok",
            "TELEGRAM_CHAT_ID": "123",
        },
    )
    @patch("app.send_telegram")
    def test_unauthorized_chat_rejected(self, mock_tg, client):
        """Messages from unauthorized chat IDs are rejected."""
        resp = client.post(
            "/telegram",
            json={"message": {"chat": {"id": 999}, "text": "/status"}},
        )
        assert resp.status_code == 200
        mock_tg.assert_not_called()

    @patch.dict(
        "os.environ",
        {
            "TELEGRAM_BOT_TOKEN": "tok",
            "TELEGRAM_CHAT_ID": "123",
        },
    )
    @patch("app.send_telegram")
    @patch("app.control")
    def test_override_command_toggles(self, mock_control, mock_tg, client):
        """Bot responds to /override by toggling override."""
        # Enable
        client.post(
            "/telegram",
            json={"message": {"chat": {"id": 123}, "text": "/override"}},
        )
        assert app_module.manual_override_endtime > datetime.datetime.now(
            tz=datetime.UTC
        )
        # Disable
        client.post(
            "/telegram",
            json={"message": {"chat": {"id": 123}, "text": "/override"}},
        )
        assert app_module.manual_override_endtime == datetime.datetime.fromtimestamp(
            0, tz=datetime.UTC
        )
        mock_control.assert_called_once_with(
            request=app_module._override_state()  # noqa: SLF001
        )

    @patch.dict(
        "os.environ",
        {
            "TELEGRAM_BOT_TOKEN": "tok",
            "TELEGRAM_CHAT_ID": "123",
            "TEMP_HIGH": "37",
            "TEMP_LOW": "10",
        },
    )
    @patch("app.controlmyspa.ControlMySpa")
    @patch("app.send_telegram")
    def test_heat_command(self, mock_tg, mock_spa_cls, client):
        """Bot responds to /heat by setting heat override."""
        mock_spa = MagicMock()
        mock_spa.current_temp = 35
        mock_spa.desired_temp = 37
        mock_spa_cls.return_value = mock_spa
        client.post(
            "/telegram",
            json={"message": {"chat": {"id": 123}, "text": "/heat"}},
        )
        assert app_module.manual_override_endtime > datetime.datetime.now(
            tz=datetime.UTC
        )
        mock_tg.assert_called()

    @patch.dict(
        "os.environ",
        {
            "TELEGRAM_BOT_TOKEN": "tok",
            "TELEGRAM_CHAT_ID": "123",
            "TEMP_HIGH": "37",
            "TEMP_LOW": "10",
        },
    )
    @patch("app.send_telegram")
    def test_schedule_command(self, mock_tg, client):
        """Bot responds to /schedule with price-based schedule."""
        tz = ZoneInfo("Europe/Helsinki")
        future_hour = (datetime.datetime.now(tz) + datetime.timedelta(hours=1)).replace(
            minute=0, second=0, microsecond=0
        )
        key = future_hour.isoformat()
        app_module.hourly_prices = {key: 0.05}
        app_module.heating_schedule = {key}
        client.post(
            "/telegram",
            json={"message": {"chat": {"id": 123}, "text": "/schedule"}},
        )
        mock_tg.assert_called_once()

    @patch.dict(
        "os.environ",
        {
            "TELEGRAM_BOT_TOKEN": "tok",
            "TELEGRAM_CHAT_ID": "123",
        },
    )
    @patch("app.send_telegram")
    def test_unknown_command_shows_help(self, mock_tg, client):
        """Unknown command returns help text."""
        client.post(
            "/telegram",
            json={"message": {"chat": {"id": 123}, "text": "/unknown"}},
        )
        mock_tg.assert_called_once()
        reply = mock_tg.call_args[0][0]
        assert "/status" in reply
        assert "/override" in reply
        assert "/hot" in reply
        assert "/cold" in reply
        assert "/schedule" in reply

    @patch.dict(
        "os.environ",
        {
            "TELEGRAM_BOT_TOKEN": "tok",
            "TELEGRAM_CHAT_ID": "123",
            "TEMP_HIGH": "37",
            "TEMP_LOW": "10",
        },
    )
    @patch("app.controlmyspa.ControlMySpa")
    @patch("app.send_telegram")
    def test_hot_command(self, mock_tg, mock_spa_cls, client):
        """Bot responds to /hot same as /heat."""
        mock_spa = MagicMock()
        mock_spa.current_temp = 35
        mock_spa.desired_temp = 37
        mock_spa_cls.return_value = mock_spa
        client.post(
            "/telegram",
            json={"message": {"chat": {"id": 123}, "text": "/hot"}},
        )
        assert app_module.manual_override_endtime > datetime.datetime.now(
            tz=datetime.UTC
        )
        mock_tg.assert_called()

    @patch.dict(
        "os.environ",
        {
            "TELEGRAM_BOT_TOKEN": "tok",
            "TELEGRAM_CHAT_ID": "123",
            "TEMP_HIGH": "37",
            "TEMP_LOW": "10",
        },
    )
    @patch("app.controlmyspa.ControlMySpa")
    @patch("app.send_telegram")
    def test_cold_command(self, mock_tg, mock_spa_cls, client):
        """Bot responds to /cold by setting TEMP_LOW for 24h."""
        mock_spa = MagicMock()
        mock_spa.current_temp = 35
        mock_spa.desired_temp = 37
        mock_spa_cls.return_value = mock_spa
        client.post(
            "/telegram",
            json={"message": {"chat": {"id": 123}, "text": "/cold"}},
        )
        assert app_module.manual_override_endtime > datetime.datetime.now(
            tz=datetime.UTC
        )
        expected_min = datetime.datetime.now(tz=datetime.UTC) + datetime.timedelta(
            hours=23, minutes=59
        )
        assert app_module.manual_override_endtime > expected_min
        mock_tg.assert_called()


class TestAdminAuth:
    """Tests for admin password auth on write endpoints."""

    @patch.dict("os.environ", {"ADMIN_PASSWORD": "secret123"})
    def test_override_requires_auth(self, client):
        """POST /api/override returns 401 without auth when ADMIN_PASSWORD is set."""
        resp = client.post(
            "/api/override",
            json={"action": "enable"},
            content_type="application/json",
        )
        assert resp.status_code == 401
        assert resp.get_json()["error"] == "unauthorized"

    @patch.dict("os.environ", {"ADMIN_PASSWORD": "secret123"})
    def test_override_accepts_correct_auth(self, client):
        """POST /api/override works with correct Bearer token."""
        resp = client.post(
            "/api/override",
            json={"action": "enable"},
            content_type="application/json",
            headers={"Authorization": "Bearer secret123"},
        )
        assert resp.status_code == 200
        assert resp.get_json()["override_active"] is True

    @patch.dict("os.environ", {"ADMIN_PASSWORD": "secret123"})
    def test_override_rejects_wrong_auth(self, client):
        """POST /api/override returns 401 with wrong Bearer token."""
        resp = client.post(
            "/api/override",
            json={"action": "enable"},
            content_type="application/json",
            headers={"Authorization": "Bearer wrongpassword"},
        )
        assert resp.status_code == 401

    def test_override_works_without_admin_password(self, client):
        """POST /api/override works normally when ADMIN_PASSWORD is not set."""
        resp = client.post(
            "/api/override",
            json={"action": "enable"},
            content_type="application/json",
        )
        assert resp.status_code == 200
        assert resp.get_json()["override_active"] is True

    @patch.dict("os.environ", {"ADMIN_PASSWORD": "secret123"})
    def test_status_page_sets_auth_required_true(self, client):
        """GET / passes auth_required=True when ADMIN_PASSWORD is set."""
        _remember_reading(35.0, 37)
        resp = client.get("/")
        assert resp.status_code == 200
        assert b"authRequired = true" in resp.data

    def test_status_page_sets_auth_required_false(self, client):
        """GET / passes auth_required=False when ADMIN_PASSWORD is not set."""
        _remember_reading(35.0, 37)
        resp = client.get("/")
        assert resp.status_code == 200
        assert b"authRequired = false" in resp.data

    @patch.dict("os.environ", {"ADMIN_PASSWORD": "secret123"})
    def test_get_endpoints_remain_open(self, client):
        """GET endpoints don't require auth even when ADMIN_PASSWORD is set."""
        resp = client.get("/api/temperatures")
        assert resp.status_code == 200


class TestInitialize:
    """Tests for the initialize() function."""

    @patch.dict("os.environ", {"TELEGRAM_BOT_TOKEN": "tok", "TELEGRAM_CHAT_ID": "123"})
    @patch("app.scheduler")
    @patch("app.send_telegram")
    def test_sends_startup_telegram(self, mock_tg, mock_scheduler):
        """initialize() sends a Telegram healthcheck on startup."""
        app_module.initialize()
        mock_tg.assert_called_once()
        assert "start" in mock_tg.call_args[0][0].lower()

    @patch("app.scheduler")
    @patch("app.send_telegram")
    def test_schedules_planning_independently_of_prices(self, mock_tg, mock_scheduler):
        """calculate_schedule() runs on its own timer, not off the price fetch.

        A spot-hinta.fi outage must not freeze the thermal estimates or stop
        the pool being re-planned against the prices already in memory.
        """
        app_module.initialize()
        job_ids = {
            call.kwargs.get("id") for call in mock_scheduler.add_job.call_args_list
        }
        assert "calculate_schedule" in job_ids
        assert {"control", "update_prices", "update_weather"} <= job_ids

    @patch("app.scheduler")
    @patch("app.send_telegram")
    def test_control_runs_at_startup_and_then_by_the_clock(
        self, mock_tg, mock_scheduler
    ):
        """The first planning run needs a reading; each price fetch does not."""
        app_module.initialize()
        (job,) = [
            c
            for c in mock_scheduler.add_job.call_args_list
            if c.args[0] is app_module.control
        ]
        assert job.kwargs["next_run_time"] <= datetime.datetime.now(tz=datetime.UTC)

    @patch("app.requests.get")
    @patch("app.calculate_schedule")
    def test_update_prices_does_not_drive_scheduling(self, mock_schedule, mock_get):
        """Fetching prices stores them; planning is somebody else's job."""
        today_data = [
            {"DateTime": "2026-07-18T10:00:00+03:00", "PriceWithTax": 0.02},
            {"DateTime": "2026-07-18T10:15:00+03:00", "PriceWithTax": 0.02},
            {"DateTime": "2026-07-18T10:30:00+03:00", "PriceWithTax": 0.02},
            {"DateTime": "2026-07-18T10:45:00+03:00", "PriceWithTax": 0.02},
        ]
        today_response = MagicMock()
        today_response.json.return_value = today_data
        today_response.raise_for_status = MagicMock()
        tomorrow_response = MagicMock()
        tomorrow_response.json.return_value = []
        tomorrow_response.raise_for_status = MagicMock()
        mock_get.side_effect = [today_response, tomorrow_response]

        with app_module.APP.app_context():
            app_module.update_prices()

        assert "2026-07-18T10:00:00+03:00" in app_module.hourly_prices
        mock_schedule.assert_not_called()
        assert not [
            j for j in app_module.scheduler.get_jobs() if j.func is app_module.control
        ]

    @patch.dict(
        "os.environ",
        {
            "TELEGRAM_BOT_TOKEN": "tok",
            "TELEGRAM_CHAT_ID": "123",
            "TELEGRAM_WEBHOOK_URL": "https://example.com",
        },
    )
    @patch("app.requests.post")
    @patch("app.scheduler")
    def test_registers_telegram_webhook(self, mock_scheduler, mock_post):
        """initialize() registers Telegram webhook on startup."""
        mock_post.return_value = MagicMock(status_code=200)
        app_module.initialize()
        webhook_calls = [c for c in mock_post.call_args_list if "setWebhook" in str(c)]
        assert len(webhook_calls) == 1
        assert "https://example.com/telegram" in str(webhook_calls[0])

    @patch.dict(
        "os.environ",
        {
            "TELEGRAM_BOT_TOKEN": "tok",
            "TELEGRAM_CHAT_ID": "123",
        },
    )
    @patch("app.requests.post")
    @patch("app.scheduler")
    def test_skips_webhook_without_url(self, mock_scheduler, mock_post):
        """initialize() skips webhook registration when TELEGRAM_WEBHOOK_URL not set."""
        mock_post.return_value = MagicMock(status_code=200)
        app_module.initialize()
        webhook_calls = [c for c in mock_post.call_args_list if "setWebhook" in str(c)]
        assert len(webhook_calls) == 0


class TestSQLitePersistence:
    """Tests for SQLite persistence."""

    def test_init_db_creates_table(self, tmp_path, monkeypatch):
        """init_db() creates the temperature_readings table."""
        db_path = str(tmp_path / "test.db")
        monkeypatch.setenv("SQLITE_PATH", db_path)
        with app_module.APP.app_context():
            app_module.init_db()
        assert app_module.store.enabled
        app_module.store.save_reading("2026-08-20T00:00:00+00:00", 35.0, 37.0)
        assert len(app_module.store.newest_readings(10)) == 1
        app_module.store.close()

    def test_sqlite_disabled_when_dir_missing(self, monkeypatch):
        """init_db() leaves the store disabled when SQLITE_PATH dir doesn't exist."""
        monkeypatch.setenv("SQLITE_PATH", "/nonexistent/path/test.db")
        with app_module.APP.app_context():
            app_module.init_db()
        assert app_module.store.enabled is False

    def test_startup_backfill_from_sqlite(self, tmp_path, monkeypatch):
        """init_db() backfills the deque from existing SQLite data."""
        db_path = str(tmp_path / "test.db")
        monkeypatch.setenv("SQLITE_PATH", db_path)

        # Pre-populate the DB with rows
        conn = sqlite3.connect(db_path)
        conn.execute(
            "CREATE TABLE temperature_readings "
            "(id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "time TEXT NOT NULL, current_temp REAL NOT NULL, "
            "desired_temp REAL NOT NULL, outside_temp REAL)"
        )
        now = datetime.datetime.now(tz=datetime.UTC)
        recent = (now - datetime.timedelta(hours=1)).isoformat()
        old = (now - datetime.timedelta(hours=100)).isoformat()
        conn.execute(
            "INSERT INTO temperature_readings "
            "(time, current_temp, desired_temp, outside_temp) "
            "VALUES (?, ?, ?, ?)",
            (recent, 35.0, 37.0, 5.0),
        )
        conn.execute(
            "INSERT INTO temperature_readings "
            "(time, current_temp, desired_temp, outside_temp) "
            "VALUES (?, ?, ?, ?)",
            (old, 30.0, 27.0, -2.0),
        )
        conn.commit()
        conn.close()

        app_module.temperature_history.clear()
        with app_module.APP.app_context():
            app_module.init_db()

        # Both rows load: the estimators need days of history, not hours
        assert len(app_module.temperature_history) == 2
        assert app_module.temperature_history[0]["current_temp"] == 30.0
        assert app_module.temperature_history[-1]["current_temp"] == 35.0
        assert app_module.temperature_history[-1]["outside_temp"] == 5.0
        app_module.store.close()

    def test_startup_seeds_gauges_from_newest_reading(self, tmp_path, monkeypatch):
        """A restart keeps the last successful read, instead of resetting it to 0.

        At 0, "no read for an hour" either fires on every restart or has to
        ignore 0, and then an outage that spans a restart never alerts.
        """
        db_path = str(tmp_path / "test.db")
        monkeypatch.setenv("SQLITE_PATH", db_path)
        last = datetime.datetime(2026, 9, 8, 15, 1, 35, tzinfo=datetime.UTC)
        seed = storage.Store(db_path)
        seed.save_reading(
            (last - datetime.timedelta(minutes=15)).isoformat(), 36.0, 10.0
        )
        seed.save_reading(last.isoformat(), 36.5, 37.0)
        seed.close()
        app_module.metrics.API_LAST_SUCCESS.set(0)
        app_module.metrics.POOL_TEMPERATURE.set(0)
        app_module.metrics.DESIRED_TEMPERATURE.set(0)

        with app_module.APP.app_context():
            app_module.init_db()

        registry = prometheus_client.REGISTRY
        assert registry.get_sample_value(
            "spa_api_last_success_timestamp_seconds"
        ) == pytest.approx(last.timestamp(), abs=1)
        assert registry.get_sample_value("spa_pool_temperature_celsius") == 36.5
        assert registry.get_sample_value("spa_desired_temperature_celsius") == 37.0
        app_module.store.close()

    def test_startup_backfill_is_capped_at_deque_capacity(self, tmp_path, monkeypatch):
        """Backfill loads the newest readings and stops at the buffer size."""
        db_path = str(tmp_path / "test.db")
        monkeypatch.setenv("SQLITE_PATH", db_path)
        conn = sqlite3.connect(db_path)
        conn.execute(
            "CREATE TABLE temperature_readings "
            "(id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "time TEXT NOT NULL, current_temp REAL NOT NULL, "
            "desired_temp REAL NOT NULL, outside_temp REAL)"
        )
        now = datetime.datetime.now(tz=datetime.UTC)
        capacity = app_module.temperature_history.maxlen
        for i in range(capacity + 50):
            conn.execute(
                "INSERT INTO temperature_readings "
                "(time, current_temp, desired_temp, outside_temp) VALUES (?, ?, ?, ?)",
                (
                    (
                        now - datetime.timedelta(minutes=8 * (capacity + 50 - i))
                    ).isoformat(),
                    30.0 + i % 5,
                    10.0,
                    5.0,
                ),
            )
        conn.commit()
        conn.close()

        with app_module.APP.app_context():
            app_module.init_db()

        assert len(app_module.temperature_history) == capacity
        newest = datetime.datetime.fromisoformat(
            app_module.temperature_history[-1]["time"]
        )
        assert (now - newest) < datetime.timedelta(minutes=10)
        app_module.store.close()

    @patch.dict("os.environ", {"TEMP_HIGH": "37", "TEMP_LOW": "27"})
    @patch("app.controlmyspa.ControlMySpa")
    def test_set_temp_writes_to_sqlite(self, mock_api_class, tmp_path, monkeypatch):
        """set_temp() writes a row to SQLite alongside the deque."""
        db_path = str(tmp_path / "test.db")
        monkeypatch.setenv("SQLITE_PATH", db_path)
        with app_module.APP.app_context():
            app_module.init_db()

        mock_api = MagicMock()
        mock_api.current_temp = 34.5
        mock_api.desired_temp = 37
        mock_api_class.return_value = mock_api
        # the weather job stores the hour; the reading picks it up from there
        hour = datetime.datetime.now(tz=datetime.UTC).replace(
            minute=0, second=0, microsecond=0
        )
        app_module.store.save_weather({hour.isoformat(): 8.0})

        with app_module.APP.app_context():
            app_module.set_temp(37)

        rows = app_module.store.newest_readings(10)
        assert len(rows) == 1
        assert rows[0]["current_temp"] == 34.5
        assert rows[0]["desired_temp"] == 37.0
        assert rows[0]["outside_temp"] == 8.0
        app_module.store.close()

    def test_init_db_creates_price_table(self, tmp_path, monkeypatch):
        """init_db() creates the price_history table."""
        db_path = str(tmp_path / "test.db")
        monkeypatch.setenv("SQLITE_PATH", db_path)
        with app_module.APP.app_context():
            app_module.init_db()
        app_module.store.save_prices({"2026-08-20T04:00:00+03:00": 0.1})
        assert app_module.store.prices_since(
            datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
        )
        app_module.store.close()

    def test_startup_backfills_prices_from_sqlite(self, tmp_path, monkeypatch):
        """init_db() backfills recent prices from the price_history table."""
        db_path = str(tmp_path / "test.db")
        monkeypatch.setenv("SQLITE_PATH", db_path)

        conn = sqlite3.connect(db_path)
        conn.execute(
            "CREATE TABLE price_history (time TEXT PRIMARY KEY, price REAL NOT NULL)"
        )
        tz = ZoneInfo("Europe/Helsinki")
        now = datetime.datetime.now(tz).replace(minute=0, second=0, microsecond=0)
        recent = (now - datetime.timedelta(hours=100)).isoformat()
        old = (now - datetime.timedelta(hours=200)).isoformat()
        conn.execute(
            "INSERT INTO price_history (time, price) VALUES (?, ?)", (recent, 0.07)
        )
        conn.execute(
            "INSERT INTO price_history (time, price) VALUES (?, ?)", (old, 0.09)
        )
        conn.commit()
        conn.close()

        with app_module.APP.app_context():
            app_module.init_db()

        # Only prices within the in-memory window are backfilled
        assert app_module.hourly_prices == {recent: pytest.approx(0.07)}
        app_module.store.close()

    def test_startup_ignores_unparsable_price_times(self, tmp_path, monkeypatch):
        """init_db() skips price rows with a broken timestamp."""
        db_path = str(tmp_path / "test.db")
        monkeypatch.setenv("SQLITE_PATH", db_path)

        conn = sqlite3.connect(db_path)
        conn.execute(
            "CREATE TABLE price_history (time TEXT PRIMARY KEY, price REAL NOT NULL)"
        )
        conn.execute(
            "INSERT INTO price_history (time, price) VALUES (?, ?)", ("garbage", 0.07)
        )
        conn.commit()
        conn.close()

        with app_module.APP.app_context():
            app_module.init_db()

        assert app_module.hourly_prices == {}
        app_module.store.close()

    @patch.dict("os.environ", {"TEMP_HIGH": "37", "TEMP_LOW": "27"})
    @patch("app.controlmyspa.ControlMySpa")
    def test_set_temp_works_without_sqlite(self, mock_api_class):
        """set_temp() works normally when the store is disabled."""
        mock_api = MagicMock()
        mock_api.current_temp = 34.5
        mock_api.desired_temp = 37
        mock_api_class.return_value = mock_api

        assert app_module.store.enabled is False
        with app_module.APP.app_context():
            app_module.set_temp(37)

        assert len(app_module.temperature_history) == 1


class TestUpdatePrices:
    """Tests for spot-hinta.fi price fetching."""

    @patch("app.requests.get")
    def test_fetches_and_aggregates_hourly(self, mock_get):
        """update_prices() averages 15-min prices to hourly."""
        # 4 quarter-hour entries for hour 14:00
        today_data = [
            {"DateTime": "2026-07-18T14:00:00+03:00", "PriceWithTax": 0.04},
            {"DateTime": "2026-07-18T14:15:00+03:00", "PriceWithTax": 0.06},
            {"DateTime": "2026-07-18T14:30:00+03:00", "PriceWithTax": 0.08},
            {"DateTime": "2026-07-18T14:45:00+03:00", "PriceWithTax": 0.02},
        ]
        tomorrow_response = MagicMock()
        tomorrow_response.json.return_value = []
        tomorrow_response.raise_for_status = MagicMock()
        today_response = MagicMock()
        today_response.json.return_value = today_data
        today_response.raise_for_status = MagicMock()
        mock_get.side_effect = [today_response, tomorrow_response]

        with app_module.APP.app_context():
            app_module.update_prices()

        assert "2026-07-18T14:00:00+03:00" in app_module.hourly_prices
        assert app_module.hourly_prices["2026-07-18T14:00:00+03:00"] == pytest.approx(
            0.05
        )

    @patch("app.requests.get")
    def test_keeps_recent_past_prices_in_memory(self, mock_get):
        """update_prices() keeps recently seen prices the API no longer returns."""
        tz = ZoneInfo("Europe/Helsinki")
        now = datetime.datetime.now(tz).replace(minute=0, second=0, microsecond=0)
        yesterday = (now - datetime.timedelta(hours=5)).isoformat()
        app_module.hourly_prices = {yesterday: 0.03}

        today_data = [
            {"DateTime": "2026-07-18T10:00:00+03:00", "PriceWithTax": 0.02},
            {"DateTime": "2026-07-18T10:15:00+03:00", "PriceWithTax": 0.02},
            {"DateTime": "2026-07-18T10:30:00+03:00", "PriceWithTax": 0.02},
            {"DateTime": "2026-07-18T10:45:00+03:00", "PriceWithTax": 0.02},
        ]
        today_response = MagicMock()
        today_response.json.return_value = today_data
        today_response.raise_for_status = MagicMock()
        tomorrow_response = MagicMock()
        tomorrow_response.json.return_value = []
        tomorrow_response.raise_for_status = MagicMock()
        mock_get.side_effect = [today_response, tomorrow_response]

        with app_module.APP.app_context():
            app_module.update_prices()

        assert app_module.hourly_prices[yesterday] == pytest.approx(0.03)
        assert "2026-07-18T10:00:00+03:00" in app_module.hourly_prices

    @patch("app.requests.get")
    def test_drops_stale_past_prices_from_memory(self, mock_get):
        """update_prices() forgets in-memory prices older than the chart window."""
        tz = ZoneInfo("Europe/Helsinki")
        now = datetime.datetime.now(tz).replace(minute=0, second=0, microsecond=0)
        stale = (now - datetime.timedelta(hours=200)).isoformat()
        app_module.hourly_prices = {stale: 0.03}

        today_data = [
            {"DateTime": "2026-07-18T10:00:00+03:00", "PriceWithTax": 0.02},
            {"DateTime": "2026-07-18T10:15:00+03:00", "PriceWithTax": 0.02},
            {"DateTime": "2026-07-18T10:30:00+03:00", "PriceWithTax": 0.02},
            {"DateTime": "2026-07-18T10:45:00+03:00", "PriceWithTax": 0.02},
        ]
        today_response = MagicMock()
        today_response.json.return_value = today_data
        today_response.raise_for_status = MagicMock()
        tomorrow_response = MagicMock()
        tomorrow_response.json.return_value = []
        tomorrow_response.raise_for_status = MagicMock()
        mock_get.side_effect = [today_response, tomorrow_response]

        with app_module.APP.app_context():
            app_module.update_prices()

        assert stale not in app_module.hourly_prices

    @patch("app.requests.get")
    def test_fresh_prices_override_remembered_ones(self, mock_get):
        """A re-fetched hour uses the fresh price, not the remembered one."""
        today_data = [
            {"DateTime": "2026-07-18T10:00:00+03:00", "PriceWithTax": 0.02},
            {"DateTime": "2026-07-18T10:15:00+03:00", "PriceWithTax": 0.02},
            {"DateTime": "2026-07-18T10:30:00+03:00", "PriceWithTax": 0.02},
            {"DateTime": "2026-07-18T10:45:00+03:00", "PriceWithTax": 0.02},
        ]
        app_module.hourly_prices = {"2026-07-18T10:00:00+03:00": 0.99}
        today_response = MagicMock()
        today_response.json.return_value = today_data
        today_response.raise_for_status = MagicMock()
        tomorrow_response = MagicMock()
        tomorrow_response.json.return_value = []
        tomorrow_response.raise_for_status = MagicMock()
        mock_get.side_effect = [today_response, tomorrow_response]

        with app_module.APP.app_context():
            app_module.update_prices()

        assert app_module.hourly_prices["2026-07-18T10:00:00+03:00"] == pytest.approx(
            0.02
        )

    @patch("app.requests.get")
    def test_persists_past_prices_across_restart(self, mock_get, tmp_path, monkeypatch):
        """Prices fetched before a restart are still available after init_db()."""
        monkeypatch.setenv("SQLITE_PATH", str(tmp_path / "test.db"))
        with app_module.APP.app_context():
            app_module.init_db()

        tz = ZoneInfo("Europe/Helsinki")
        past_hour = (datetime.datetime.now(tz) - datetime.timedelta(hours=5)).replace(
            minute=0, second=0, microsecond=0
        )
        today_data = [
            {
                "DateTime": (past_hour + datetime.timedelta(minutes=m)).isoformat(),
                "PriceWithTax": 0.02,
            }
            for m in (0, 15, 30, 45)
        ]
        today_response = MagicMock()
        today_response.json.return_value = today_data
        today_response.raise_for_status = MagicMock()
        tomorrow_response = MagicMock()
        tomorrow_response.json.return_value = []
        tomorrow_response.raise_for_status = MagicMock()
        mock_get.side_effect = [today_response, tomorrow_response]

        with app_module.APP.app_context():
            app_module.update_prices()
        app_module.store.close()

        # Simulate a restart: memory is empty, SQLite still has the prices
        app_module.hourly_prices = {}
        with app_module.APP.app_context():
            app_module.init_db()

        assert app_module.hourly_prices[past_hour.isoformat()] == pytest.approx(0.02)
        app_module.store.close()

    @patch("app.requests.get", side_effect=requests.exceptions.ConnectionError("no"))
    def test_keeps_old_prices_on_failure(self, mock_get):
        """update_prices() keeps previous data on API failure."""
        app_module.hourly_prices = {"2026-07-18T10:00:00+03:00": 0.03}
        with app_module.APP.app_context():
            app_module.update_prices()
        assert app_module.hourly_prices == {"2026-07-18T10:00:00+03:00": 0.03}

    @patch("app.requests.get")
    def test_persists_prices_to_sqlite(self, mock_get, tmp_path, monkeypatch):
        """update_prices() writes prices to price_history table."""
        monkeypatch.setenv("SQLITE_PATH", str(tmp_path / "test.db"))
        with app_module.APP.app_context():
            app_module.init_db()

        today_data = [
            {"DateTime": "2026-07-18T10:00:00+03:00", "PriceWithTax": 0.02},
            {"DateTime": "2026-07-18T10:15:00+03:00", "PriceWithTax": 0.02},
            {"DateTime": "2026-07-18T10:30:00+03:00", "PriceWithTax": 0.02},
            {"DateTime": "2026-07-18T10:45:00+03:00", "PriceWithTax": 0.02},
        ]
        today_response = MagicMock()
        today_response.json.return_value = today_data
        today_response.raise_for_status = MagicMock()
        tomorrow_response = MagicMock()
        tomorrow_response.json.return_value = []
        tomorrow_response.raise_for_status = MagicMock()
        mock_get.side_effect = [today_response, tomorrow_response]

        with app_module.APP.app_context():
            app_module.update_prices()

        stored = app_module.store.prices_since(
            datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
        )
        assert stored == {"2026-07-18T10:00:00+03:00": pytest.approx(0.02)}
        app_module.store.close()

    @patch.dict(
        "os.environ", {"PRICE_MARGIN_NIGHT": "4.02", "PRICE_MARGIN_DAY": "4.91"}
    )
    @patch("app.requests.get")
    def test_applies_price_margin(self, mock_get):
        """update_prices() adds time-of-day margin to spot prices."""
        today_data = [
            {"DateTime": "2026-07-18T03:00:00+03:00", "PriceWithTax": 0.01},
            {"DateTime": "2026-07-18T03:15:00+03:00", "PriceWithTax": 0.01},
            {"DateTime": "2026-07-18T03:30:00+03:00", "PriceWithTax": 0.01},
            {"DateTime": "2026-07-18T03:45:00+03:00", "PriceWithTax": 0.01},
            {"DateTime": "2026-07-18T14:00:00+03:00", "PriceWithTax": 0.01},
            {"DateTime": "2026-07-18T14:15:00+03:00", "PriceWithTax": 0.01},
            {"DateTime": "2026-07-18T14:30:00+03:00", "PriceWithTax": 0.01},
            {"DateTime": "2026-07-18T14:45:00+03:00", "PriceWithTax": 0.01},
        ]
        today_response = MagicMock()
        today_response.json.return_value = today_data
        today_response.raise_for_status = MagicMock()
        tomorrow_response = MagicMock()
        tomorrow_response.json.return_value = []
        tomorrow_response.raise_for_status = MagicMock()
        mock_get.side_effect = [today_response, tomorrow_response]

        with app_module.APP.app_context():
            app_module.update_prices()

        # Night hour (03:00): 0.01 + 4.02/100 = 0.0502
        assert app_module.hourly_prices["2026-07-18T03:00:00+03:00"] == pytest.approx(
            0.0502
        )
        # Day hour (14:00): 0.01 + 4.91/100 = 0.0591
        assert app_module.hourly_prices["2026-07-18T14:00:00+03:00"] == pytest.approx(
            0.0591
        )

    @staticmethod
    def _failing_response(status_code):
        """Build a response whose raise_for_status() raises for status_code."""
        response = MagicMock(status_code=status_code)
        response.raise_for_status.side_effect = requests.exceptions.HTTPError(
            response=response
        )
        return response

    @pytest.mark.parametrize(
        "failure",
        [
            pytest.param(429, id="rate-limited"),
            pytest.param(503, id="server-error"),
            pytest.param(requests.exceptions.ConnectTimeout(), id="timeout"),
            pytest.param(requests.exceptions.ConnectionError(), id="connection"),
        ],
    )
    @patch("app.requests.get")
    def test_outage_is_logged_below_error(self, mock_get, failure, caplog):
        """A failure the next fetch recovers from must not reach Sentry.

        Sentry turns every ERROR record into an event. The next run is 15
        minutes away and SpaPricesStale reports an outage that lasts.
        """
        today_response = MagicMock(status_code=200)
        today_response.json.return_value = [
            {"DateTime": "2026-07-18T10:00:00+03:00", "PriceWithTax": 0.02},
            {"DateTime": "2026-07-18T10:15:00+03:00", "PriceWithTax": 0.02},
            {"DateTime": "2026-07-18T10:30:00+03:00", "PriceWithTax": 0.02},
            {"DateTime": "2026-07-18T10:45:00+03:00", "PriceWithTax": 0.02},
        ]
        tomorrow = (
            self._failing_response(failure) if isinstance(failure, int) else failure
        )
        mock_get.side_effect = [today_response, tomorrow]

        with app_module.APP.app_context(), caplog.at_level("INFO"):
            app_module.update_prices()

        records = [r for r in caplog.records if "/DayForward" in r.getMessage()]
        assert [r.levelname for r in records] == ["WARNING"]
        # The endpoint that answered still counts.
        assert "2026-07-18T10:00:00+03:00" in app_module.hourly_prices

    @patch("app.requests.get")
    def test_rejected_request_is_logged_as_error(self, mock_get, caplog):
        """A 4xx other than 429 stays broken until the code changes: report it."""
        today_response = MagicMock(status_code=200)
        today_response.json.return_value = []
        mock_get.side_effect = [today_response, self._failing_response(403)]

        with app_module.APP.app_context(), caplog.at_level("INFO"):
            app_module.update_prices()

        records = [r for r in caplog.records if "/DayForward" in r.getMessage()]
        assert [r.levelname for r in records] == ["ERROR"]


class TestPriceScheduleAPI:
    """Tests for price-based schedule in API and Telegram."""

    @patch.dict("os.environ", {"TEMP_HIGH": "37", "TEMP_LOW": "27"})
    def test_api_temperatures_returns_prices(self, client):
        """GET /api/temperatures returns price schedule with heating flag."""
        tz = ZoneInfo("Europe/Helsinki")
        future_hour = (datetime.datetime.now(tz) + datetime.timedelta(hours=1)).replace(
            minute=0, second=0, microsecond=0
        )
        key = future_hour.isoformat()
        app_module.hourly_prices = {key: 0.05}
        app_module.heating_schedule = {key}
        resp = client.get("/api/temperatures")
        data = resp.get_json()
        assert len(data["future"]) == 1
        assert data["future"][0]["price"] == pytest.approx(0.05)
        assert data["future"][0]["heating"] is True

    @patch.dict("os.environ", {"TEMP_HIGH": "37", "TEMP_LOW": "27"})
    def test_api_temperatures_returns_past_prices(self, client):
        """GET /api/temperatures includes past prices for the chart overlay."""
        tz = ZoneInfo("Europe/Helsinki")
        past_hour = (datetime.datetime.now(tz) - datetime.timedelta(hours=3)).replace(
            minute=0, second=0, microsecond=0
        )
        app_module.hourly_prices = {past_hour.isoformat(): 0.06}
        resp = client.get("/api/temperatures")
        data = resp.get_json()
        assert data["future"] == []
        assert len(data["prices"]) == 1
        assert data["prices"][0]["price"] == pytest.approx(0.06)

    @patch.dict(
        "os.environ",
        {"TELEGRAM_BOT_TOKEN": "tok", "TELEGRAM_CHAT_ID": "123"},
    )
    @patch("app.send_telegram")
    def test_telegram_schedule_shows_prices(self, mock_tg, client):
        """Bot /schedule shows prices with heating hours marked."""
        tz = ZoneInfo("Europe/Helsinki")
        future_hour = (datetime.datetime.now(tz) + datetime.timedelta(hours=1)).replace(
            minute=0, second=0, microsecond=0
        )
        key = future_hour.isoformat()
        app_module.hourly_prices = {key: 0.045}
        app_module.heating_schedule = {key}
        client.post(
            "/telegram",
            json={"message": {"chat": {"id": 123}, "text": "/schedule"}},
        )
        mock_tg.assert_called_once()
        reply = mock_tg.call_args[0][0]
        assert "0.045" in reply or "4.5" in reply


class TestCoolingModel:
    """Tests for cooling rate estimation and temperature prediction."""

    def test_estimate_cooling_rate(self):
        """estimate_cooling_rate() calculates k from temperature drops."""
        now = datetime.datetime.now(tz=datetime.UTC)
        # Simulate cooling: pool at 37°C, outside 20°C, dropping 0.5°C over 5h
        # k = (0.5/5) / (37 - 20) = 0.1 / 17 ≈ 0.00588
        for i in range(3):
            app_module.temperature_history.append(
                {
                    "time": (now - datetime.timedelta(hours=10 - i * 5)).isoformat(),
                    "current_temp": 37.0 - i * 0.5,
                    "desired_temp": 10.0,
                    "outside_temp": 20.0,
                }
            )
        result = app_module.estimate_cooling_rate()
        assert result == pytest.approx(0.00588, abs=0.001)
        assert app_module.cooling_k == result

    def test_estimate_cooling_rate_default(self):
        """estimate_cooling_rate() returns DEFAULT_COOLING_K with insufficient data."""
        result = app_module.estimate_cooling_rate()
        assert result == app_module.DEFAULT_COOLING_K
        assert app_module.cooling_k == app_module.DEFAULT_COOLING_K

    def test_predict_time_to_temp(self):
        """predict_time_to_temp() calculates hours until target temp."""
        app_module.cooling_k = 0.006
        app_module.latest_outside_temp = 20.0
        # Pool 37°C, outside 20°C, target 34°C
        # Iterative simulation gives ~33h (compounds cooling rate as pool cools)
        hours = app_module.predict_time_to_temp(34.0, 37.0)
        assert 25 < hours < 40

    def test_predict_time_to_temp_already_below(self):
        """predict_time_to_temp() returns 0 when pool is already at or below target."""
        app_module.cooling_k = 0.006
        app_module.latest_outside_temp = 20.0
        hours = app_module.predict_time_to_temp(34.0, 33.0)
        assert hours == 0.0

    def test_predict_time_to_temp_cold_outside(self):
        """predict_time_to_temp() returns shorter time with cold outside temp."""
        app_module.cooling_k = 0.006
        app_module.latest_outside_temp = 20.0
        hours_warm = app_module.predict_time_to_temp(34.0, 37.0)
        app_module.latest_outside_temp = 0.0
        hours_cold = app_module.predict_time_to_temp(34.0, 37.0)
        assert hours_cold < hours_warm


class TestEnhancedAPI:
    """Tests for enhanced /api/temperatures response."""

    @patch.dict(
        "os.environ",
        {
            "TEMP_HIGH": "37",
            "TEMP_LOW": "10",
            "TEMP_MIN": "34",
            "HEATING_RATE": "2.5",
        },
    )
    def test_api_returns_predicted_temps(self, client):
        """API returns predicted future temperature curve."""
        tz = ZoneInfo("Europe/Helsinki")
        now = datetime.datetime.now(tz=datetime.UTC)
        app_module.cooling_k = 0.006
        app_module.latest_outside_temp = 20.0
        app_module.temperature_history.append(
            {
                "time": now.isoformat(),
                "current_temp": 36.0,
                "desired_temp": 10.0,
                "outside_temp": 20.0,
            }
        )
        now_local = datetime.datetime.now(tz)
        future_hour = (now_local + datetime.timedelta(hours=1)).replace(
            minute=0, second=0, microsecond=0
        )
        app_module.hourly_prices = {future_hour.isoformat(): 0.05}
        app_module.heating_schedule = set()
        resp = client.get("/api/temperatures")
        data = resp.get_json()
        assert "predicted_temps" in data
        assert "cooling_k" in data
        assert "temp_min" in data
        assert "predicted_deadline" in data
        assert "prices" in data
        assert data["cooling_k"] == pytest.approx(0.006)
        assert data["temp_min"] == 34
        assert len(data["predicted_temps"]) > 0
        assert len(data["prices"]) > 0


class TestCalculateSchedule:
    """Tests for cooling-rate-based schedule calculation."""

    @patch.dict(
        "os.environ",
        {
            "HEATING_HOURS": "6",
            "TEMP_HIGH": "37",
            "TEMP_MIN": "34",
            "HEATING_RATE": "2.5",
        },
    )
    def test_schedule_heats_before_deadline(self):
        """Schedules heating in cheapest hours before pool hits TEMP_MIN."""
        now = datetime.datetime.now(tz=datetime.UTC)
        tz = ZoneInfo("Europe/Helsinki")
        # Pool at 35°C, outside 20°C, k=0.006
        # Deadline: (35-34) / (0.006 * 15) = 11.1 hours
        app_module.cooling_k = 0.006
        app_module.latest_outside_temp = 20.0
        app_module.temperature_history.append(
            {
                "time": now.isoformat(),
                "current_temp": 35.0,
                "desired_temp": 10.0,
                "outside_temp": 20.0,
            }
        )
        # A full day of prices, hour 5 cheapest: with only a few hours of
        # prices the scheduler would rightly wait for the rest to publish.
        now_local = datetime.datetime.now(tz)
        prices = {}
        for i in range(24):
            dt = (now_local + datetime.timedelta(hours=i)).replace(
                minute=0, second=0, microsecond=0
            )
            prices[dt.isoformat()] = 0.05 if i != 5 else 0.001
        app_module.hourly_prices = prices
        app_module.calculate_schedule()
        # Should include the cheapest hour (hour 5)
        cheapest_key = min(prices, key=prices.get)
        assert cheapest_key in app_module.heating_schedule
        # hours_needed = ceil((37-35)/2.5) = 1 (based on current temp, not TEMP_MIN)
        assert len(app_module.heating_schedule) == 1

    ENV: typing.ClassVar = {
        "HEATING_HOURS": "6",
        "TEMP_HIGH": "37",
        "TEMP_MIN": "34",
        "HEATING_RATE": "1.6",
    }

    @staticmethod
    def _seed(current_temp, hours, price_at=None):
        """Seed one reading plus `hours` of hourly prices; return the hour keys."""
        tz = ZoneInfo("Europe/Helsinki")
        app_module.latest_outside_temp = 15.0
        app_module.temperature_history.append(
            {
                "time": datetime.datetime.now(tz=datetime.UTC).isoformat(),
                "current_temp": current_temp,
                "desired_temp": 10.0,
                "outside_temp": 15.0,
            }
        )
        current_hour = datetime.datetime.now(tz).replace(
            minute=0, second=0, microsecond=0
        )
        keys = [
            (current_hour + datetime.timedelta(hours=i)).isoformat()
            for i in range(hours)
        ]
        price_at = price_at or {}
        app_module.hourly_prices = {
            k: price_at.get(i, 0.20) for i, k in enumerate(keys)
        }
        return keys

    @patch.dict("os.environ", ENV)
    def test_no_schedule_before_the_first_reading(self):
        """A restart must not book heating before any temperature is known."""
        self._seed(35.0, 24)
        app_module.temperature_history.clear()  # as on a cold start
        app_module.calculate_schedule()

        assert app_module.heating_schedule == set()

    @patch.dict("os.environ", ENV)
    def test_waits_when_the_deadline_is_beyond_the_price_horizon(self):
        """Nothing is booked while cheaper hours may still be published.

        Only 6 hours of prices are known and TEMP_MIN is ~13h away, so every
        known hour may be dearer than what publishes at 14:00.
        """
        self._seed(35.5, 6, price_at={3: 0.05})
        app_module.calculate_schedule()

        assert app_module.heating_schedule == set()

    @patch.dict("os.environ", ENV)
    def test_waiting_keeps_hours_already_booked(self):
        """Deferring must not cancel a block that is about to start."""
        keys = self._seed(35.5, 6, price_at={3: 0.05})
        app_module.heating_schedule = {keys[1]}
        app_module.calculate_schedule()

        assert app_module.heating_schedule == {keys[1]}

    @patch.dict("os.environ", ENV)
    def test_a_sensor_tick_below_target_does_not_book_heating(self):
        """A 0.2°C dip stays inside TEMP_DEADBAND, so no hour is booked.

        The spa reports in 0.5°C steps; without a deadband every step down
        books a fresh hour at whatever price happens to be cheapest next.
        """
        self._seed(36.8, 24, price_at={1: 0.01})
        app_module.calculate_schedule()

        assert app_module.heating_schedule == set()

    @patch.dict("os.environ", ENV)
    def test_sizes_the_block_from_the_temperature_at_its_start(self):
        """Hours are sized from the pool's temperature when heating begins.

        The pool is 0.8°C below target now — one hour's worth — but the cheap
        hours are 10h away, by which time it has cooled enough to need two.
        """
        keys = self._seed(36.2, 24, price_at={10: 0.01, 11: 0.02})
        app_module.calculate_schedule()

        assert app_module.heating_schedule == {keys[10], keys[11]}

    @patch.dict(
        "os.environ",
        {
            "HEATING_HOURS": "6",
            "TEMP_HIGH": "37",
            "TEMP_MIN": "34",
            "HEATING_RATE": "1.6",
        },
    )
    def test_rejects_a_cheaper_hour_beyond_the_deadline(self):
        """A bargain after the TEMP_MIN deadline loses to hours before it."""
        tz = ZoneInfo("Europe/Helsinki")
        app_module.latest_outside_temp = 15.0
        app_module.temperature_history.append(
            {
                "time": datetime.datetime.now(tz=datetime.UTC).isoformat(),
                "current_temp": 34.2,  # ~2h of slack before TEMP_MIN
                "desired_temp": 10.0,
                "outside_temp": 15.0,
            }
        )
        current_hour = datetime.datetime.now(tz).replace(
            minute=0, second=0, microsecond=0
        )
        hour = {i: (current_hour + datetime.timedelta(hours=i)) for i in range(24)}
        prices = {dt.isoformat(): 0.20 for dt in hour.values()}
        prices[hour[0].isoformat()] = 0.05
        prices[hour[1].isoformat()] = 0.06
        prices[hour[20].isoformat()] = 0.001  # cheapest, but far too late
        app_module.hourly_prices = prices
        app_module.calculate_schedule()

        assert hour[20].isoformat() not in app_module.heating_schedule
        assert app_module.heating_schedule == {
            hour[0].isoformat(),
            hour[1].isoformat(),
        }

    @patch.dict(
        "os.environ",
        {
            "HEATING_HOURS": "6",
            "TEMP_HIGH": "37",
            "TEMP_MIN": "34",
            "HEATING_RATE": "0.5",
        },
    )
    def test_looks_past_the_deadline_when_it_cannot_be_met(self):
        """With too few hours before the deadline, the whole future is fair game.

        The pool cannot be brought up in time either way, so the scheduler
        stops honouring the deadline rather than buying expensive hours that
        would not save it.
        """
        tz = ZoneInfo("Europe/Helsinki")
        app_module.latest_outside_temp = 15.0
        app_module.temperature_history.append(
            {
                "time": datetime.datetime.now(tz=datetime.UTC).isoformat(),
                "current_temp": 34.2,
                "desired_temp": 10.0,
                "outside_temp": 15.0,
            }
        )
        current_hour = datetime.datetime.now(tz).replace(
            minute=0, second=0, microsecond=0
        )
        hour = {i: (current_hour + datetime.timedelta(hours=i)) for i in range(24)}
        prices = {dt.isoformat(): 0.20 for dt in hour.values()}
        prices[hour[20].isoformat()] = 0.001
        app_module.hourly_prices = prices
        app_module.calculate_schedule()

        # 6 hours needed at 0.5°C/h, only 3 before the deadline -> fall back
        assert hour[20].isoformat() in app_module.heating_schedule

    @patch.dict(
        "os.environ",
        {
            "HEATING_HOURS": "6",
            "TEMP_HIGH": "37",
            "TEMP_MIN": "34",
            "HEATING_RATE": "1.6",
        },
    )
    def test_chooses_the_cheapest_set_on_a_jagged_curve(self):
        """The chosen hours are exactly the cheapest available, not merely cheap."""
        tz = ZoneInfo("Europe/Helsinki")
        app_module.latest_outside_temp = 15.0
        app_module.temperature_history.append(
            {
                "time": datetime.datetime.now(tz=datetime.UTC).isoformat(),
                "current_temp": 32.5,  # below TEMP_MIN: every future hour qualifies
                "desired_temp": 10.0,
                "outside_temp": 15.0,
            }
        )
        current_hour = datetime.datetime.now(tz).replace(
            minute=0, second=0, microsecond=0
        )
        prices = {
            (current_hour + datetime.timedelta(hours=i)).isoformat(): c / 100
            for i, c in enumerate(NORDPOOL_DAY)
        }
        app_module.hourly_prices = prices
        app_module.calculate_schedule()

        # ceil((37 - 32.5) / 1.6) = 3 hours
        assert app_module.heating_schedule == set(sorted(prices, key=prices.get)[:3])

    @patch.dict(
        "os.environ",
        {
            "HEATING_HOURS": "6",
            "TEMP_HIGH": "37",
            "TEMP_MIN": "34",
            "HEATING_RATE": "1.6",
        },
    )
    def test_equal_prices_resolve_to_the_earliest_hours(self):
        """Ties go to the earliest hour, whatever order the prices arrived in."""
        tz = ZoneInfo("Europe/Helsinki")
        app_module.latest_outside_temp = 15.0
        app_module.temperature_history.append(
            {
                "time": datetime.datetime.now(tz=datetime.UTC).isoformat(),
                "current_temp": 32.5,
                "desired_temp": 10.0,
                "outside_temp": 15.0,
            }
        )
        current_hour = datetime.datetime.now(tz).replace(
            minute=0, second=0, microsecond=0
        )
        hours = [current_hour + datetime.timedelta(hours=i) for i in range(12)]
        # Insert newest first: dict order is the opposite of chronological order
        app_module.hourly_prices = {dt.isoformat(): 0.05 for dt in reversed(hours)}
        app_module.calculate_schedule()

        assert app_module.heating_schedule == {h.isoformat() for h in hours[:3]}

    @patch.dict(
        "os.environ",
        {"HEATING_HOURS": "6", "TEMP_HIGH": "37", "TEMP_MIN": "34"},
    )
    def test_default_heating_rate_books_enough_hours(self):
        """The default heating rate books 2 hours to close a 2°C gap.

        Measured production rate is ~1.6°C/h. Booking a single hour (as a
        2.5°C/h estimate would) leaves the pool short, forcing a top-off in
        whatever hour is cheapest *next* — typically a pricier one.
        """
        os.environ.pop("HEATING_RATE", None)
        now = datetime.datetime.now(tz=datetime.UTC)
        tz = ZoneInfo("Europe/Helsinki")
        app_module.cooling_k = 0.006
        app_module.latest_outside_temp = 20.0
        app_module.temperature_history.append(
            {
                "time": now.isoformat(),
                "current_temp": 35.0,
                "desired_temp": 10.0,
                "outside_temp": 20.0,
            }
        )
        now_local = datetime.datetime.now(tz)
        prices = {}
        for i in range(24):
            dt = (now_local + datetime.timedelta(hours=i)).replace(
                minute=0, second=0, microsecond=0
            )
            prices[dt.isoformat()] = {5: 0.001, 6: 0.002}.get(i, 0.05)
        app_module.hourly_prices = prices
        app_module.calculate_schedule()

        two_cheapest = set(sorted(prices, key=prices.get)[:2])
        assert app_module.heating_schedule == two_cheapest

    @patch.dict(
        "os.environ",
        {
            "HEATING_HOURS": "6",
            "TEMP_HIGH": "37",
            "TEMP_MIN": "34",
            "HEATING_RATE": "2.5",
        },
    )
    def test_schedule_immediate_when_below_min(self):
        """Schedules heating immediately when pool is below TEMP_MIN."""
        now = datetime.datetime.now(tz=datetime.UTC)
        tz = ZoneInfo("Europe/Helsinki")
        app_module.cooling_k = 0.006
        app_module.latest_outside_temp = 20.0
        app_module.temperature_history.append(
            {
                "time": now.isoformat(),
                "current_temp": 33.0,
                "desired_temp": 10.0,
                "outside_temp": 20.0,
            }
        )
        now_local = datetime.datetime.now(tz)
        current_hour = now_local.replace(minute=0, second=0, microsecond=0)
        prices = {}
        for i in range(6):
            dt = current_hour + datetime.timedelta(hours=i)
            prices[dt.isoformat()] = float(i + 1)
        app_module.hourly_prices = prices
        app_module.calculate_schedule()
        # Current hour should be in schedule (immediate heating)
        assert current_hour.isoformat() in app_module.heating_schedule

    @patch.dict(
        "os.environ",
        {
            "HEATING_HOURS": "2",
            "TEMP_HIGH": "37",
            "TEMP_MIN": "34",
            "HEATING_RATE": "2.5",
        },
    )
    def test_schedule_capped_by_budget(self):
        """Schedule respects HEATING_HOURS when no extra hour is as cheap."""
        now = datetime.datetime.now(tz=datetime.UTC)
        tz = ZoneInfo("Europe/Helsinki")
        app_module.cooling_k = 0.006
        app_module.latest_outside_temp = 20.0
        app_module.temperature_history.append(
            {
                "time": now.isoformat(),
                "current_temp": 33.0,  # below TEMP_MIN, needs heating
                "desired_temp": 10.0,
                "outside_temp": 20.0,
            }
        )
        now_local = datetime.datetime.now(tz)
        prices = {}
        for i in range(12):
            dt = (now_local + datetime.timedelta(hours=i)).replace(
                minute=0, second=0, microsecond=0
            )
            prices[dt.isoformat()] = 0.01 * (i + 1)  # no two hours alike
        app_module.hourly_prices = prices
        app_module.calculate_schedule()
        # Cap at HEATING_HOURS=2 even though model might want more
        assert len(app_module.heating_schedule) <= 2

    @patch.dict(
        "os.environ",
        {
            "HEATING_HOURS": "6",
            "TEMP_HIGH": "37",
            "TEMP_MIN": "34",
            "HEATING_RATE": "2.5",
        },
    )
    def test_budget_window_14_to_14(self):
        """Schedule counts heated hours in 14:00-14:00 window only."""
        now = datetime.datetime.now(tz=datetime.UTC)
        tz = ZoneInfo("Europe/Helsinki")
        app_module.cooling_k = 0.006
        app_module.latest_outside_temp = 20.0
        # Pool needs heating
        app_module.temperature_history.append(
            {
                "time": now.isoformat(),
                "current_temp": 33.0,
                "desired_temp": 10.0,
                "outside_temp": 20.0,
            }
        )
        # Add 5 heated hours in the current 14:00 window
        now_local = datetime.datetime.now(tz)
        window_start = now_local.replace(hour=14, minute=0, second=0, microsecond=0)
        if now_local.hour < 14:
            window_start -= datetime.timedelta(days=1)
        for i in range(5):
            t = window_start + datetime.timedelta(hours=i)
            app_module.temperature_history.append(
                {
                    "time": t.astimezone(datetime.UTC).isoformat(),
                    "current_temp": 36.0,
                    "desired_temp": 37.0,
                    "outside_temp": 20.0,
                }
            )
        prices = {}
        for i in range(12):
            dt = (now_local + datetime.timedelta(hours=i)).replace(
                minute=0, second=0, microsecond=0
            )
            prices[dt.isoformat()] = 0.01
        app_module.hourly_prices = prices
        app_module.calculate_schedule()
        # Budget is 6, used 5 in window, remaining 1
        assert len(app_module.heating_schedule) <= 1

    @patch.dict(
        "os.environ",
        {
            "HEATING_HOURS": "6",
            "TEMP_HIGH": "37",
            "TEMP_MIN": "34",
            "HEATING_RATE": "2.5",
        },
    )
    def test_schedule_with_hot_pool(self):
        """Hot pool schedules at least one cheap hour far out."""
        now = datetime.datetime.now(tz=datetime.UTC)
        tz = ZoneInfo("Europe/Helsinki")
        app_module.cooling_k = 0.006
        app_module.latest_outside_temp = 20.0
        app_module.temperature_history.append(
            {
                "time": now.isoformat(),
                "current_temp": 37.0,
                "desired_temp": 10.0,
                "outside_temp": 20.0,
            }
        )
        now_local = datetime.datetime.now(tz)
        prices = {}
        for i in range(24):
            dt = (now_local + datetime.timedelta(hours=i)).replace(
                minute=0, second=0, microsecond=0
            )
            prices[dt.isoformat()] = float(i)  # cheapest is hour 0
        app_module.hourly_prices = prices
        app_module.calculate_schedule()
        # Pool is already at TEMP_HIGH — no heating needed
        assert len(app_module.heating_schedule) == 0


# --- Scheduling simulation ---


DAY_AHEAD_PUBLISH_HOUR = 14  # spot-hinta.fi publishes tomorrow's prices ~14:00


class _Clock(datetime.datetime):
    """A datetime whose now() returns a settable simulated instant."""

    _now = datetime.datetime.now(tz=datetime.UTC)

    @classmethod
    def now(cls, tz=None):
        """Return the simulated now, converted to tz when one is given."""
        return cls._now.astimezone(tz) if tz else cls._now

    @classmethod
    def advance(cls, **kwargs):
        """Move the simulated clock forward."""
        cls._now += datetime.timedelta(**kwargs)


def _fake_datetime_module():
    """Build a stand-in for app's `datetime` import, with a controllable clock.

    Patching app.datetime (rather than datetime.datetime globally) keeps the
    simulated clock confined to the application module.
    """
    return SimpleNamespace(
        datetime=_Clock, timedelta=datetime.timedelta, UTC=datetime.UTC
    )


class SpaSimulator:
    """Run the real scheduler through simulated time against a thermal model.

    Each 15-minute tick calls calculate_schedule() and control() exactly as
    production does, then advances a pool model: heating adds `heating_rate`
    per hour while the setpoint is above the pool, cooling follows the same
    Newton's law the app uses. Readings are quantised to 0.5°C to reproduce the
    spa's sensor resolution, which is what makes the pool flap around the
    setpoint in production.
    """

    TICK_HOURS = 0.25

    def __init__(  # noqa: PLR0913
        self,
        prices,
        *,
        start_temp,
        outside=15.0,
        heating_rate=1.6,
        cooling_k=0.004,
        temp_high=37,
        day_ahead_known=False,
    ):
        """Set up the pool model and the price curve it is scheduled against."""
        self.prices = prices
        self.day_ahead_known = day_ahead_known
        self.window = None
        self.temp = start_temp
        self.outside = outside
        self.heating_rate = heating_rate
        self.cooling_k = cooling_k
        self.temp_high = temp_high
        self.heating_hours = 0.0
        self.cost = 0.0
        self.starts = 0  # times the setpoint went high (the blue line's steps)
        self.min_temp = start_temp
        self._setpoint_high = False

    def _hour_key(self):
        return (
            _Clock.now(ZoneInfo("Europe/Helsinki"))
            .replace(minute=0, second=0, microsecond=0)
            .isoformat()
        )

    def set_temp(self, temp, *, request=None):
        """Stand in for app.set_temp(): apply the setpoint, then step physics."""
        setpoint_high = temp >= self.temp_high
        if setpoint_high and not self._setpoint_high:
            self.starts += 1
        self._setpoint_high = setpoint_high
        heating = temp > self.temp

        if heating:
            self.temp = min(self.temp + self.heating_rate * self.TICK_HOURS, temp)
            self.heating_hours += self.TICK_HOURS
            self.cost += self.TICK_HOURS * self.prices.get(self._hour_key(), 0.0)
        else:
            self.temp -= self.cooling_k * (self.temp - self.outside) * self.TICK_HOURS

        self.min_temp = min(self.min_temp, self.temp)
        app_module.temperature_history.append(
            {
                "time": _Clock.now(datetime.UTC).isoformat(),
                "current_temp": round(self.temp * 2) / 2,  # 0.5°C sensor resolution
                "desired_temp": float(temp),
                "outside_temp": self.outside,
            }
        )

    def _publish_prices(self):
        """Expose only the prices spot-hinta.fi would have published by now.

        Today's prices are always known; tomorrow's appear at 14:00. Before
        that the scheduler can only choose among the remaining hours of today,
        which is what makes an expensive morning hour look like the best
        available option.
        """
        if self.day_ahead_known:
            app_module.hourly_prices = dict(self.prices)
            return
        now_local = _Clock.now(ZoneInfo("Europe/Helsinki"))
        horizon = now_local.date() + datetime.timedelta(
            days=2 if now_local.hour >= DAY_AHEAD_PUBLISH_HOUR else 1
        )
        app_module.hourly_prices = {
            k: v
            for k, v in self.prices.items()
            if datetime.datetime.fromisoformat(k).date() < horizon
        }

    def run(self, hours):
        """Step scheduler + control for the given number of simulated hours."""
        app_module.latest_outside_temp = self.outside
        start = _Clock.now(ZoneInfo("Europe/Helsinki"))
        self.window = (start, start + datetime.timedelta(hours=hours))
        with (
            patch("app.datetime", _fake_datetime_module()),
            patch("app.set_temp", self.set_temp),
        ):
            for _ in range(int(hours / self.TICK_HOURS)):
                self._publish_prices()
                app_module.calculate_schedule()
                app_module.control()
                _Clock.advance(minutes=15)
        return self

    def cheapest_possible_cost(self):
        """Cost of the same number of heating hours bought at the best prices.

        Only hours inside the simulated window count, so the baseline is one
        the scheduler could actually have picked.
        """
        start, end = self.window
        cheapest = sorted(
            v
            for k, v in self.prices.items()
            if start <= datetime.datetime.fromisoformat(k) < end
        )
        whole, part = divmod(self.heating_hours, 1)
        return sum(cheapest[: int(whole)]) + part * cheapest[int(whole)]


# Realistic Finnish day: cheap night trough, morning ramp, evening peak (c/kWh)
NORDPOOL_DAY = [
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


def _price_curve(start, days=2, shape=None):
    """Build {ISO local hour: EUR/kWh} from an hourly c/kWh shape."""
    shape = NORDPOOL_DAY if shape is None else shape
    return {
        (start + datetime.timedelta(days=d, hours=i)).isoformat(): c / 100
        for d in range(days)
        for i, c in enumerate(shape)
    }


def _simulate(start_temp, *, hours=24, day_ahead_known=False, **kwargs):
    """Run a simulation starting at midnight on a fixed date."""
    start = datetime.datetime(
        2026, 8, 20, 0, 0, tzinfo=ZoneInfo("Europe/Helsinki")
    ) + datetime.timedelta(hours=kwargs.pop("start_hour", 0))
    prices = _price_curve(
        start.replace(hour=0), shape=kwargs.pop("shape", None), days=3
    )
    _Clock._now = start.astimezone(datetime.UTC)  # noqa: SLF001
    app_module.heating_schedule = set()
    return SpaSimulator(
        prices, start_temp=start_temp, day_ahead_known=day_ahead_known, **kwargs
    ).run(hours)


@patch.dict(
    "os.environ",
    {"HEATING_HOURS": "6", "TEMP_HIGH": "37", "TEMP_LOW": "10", "TEMP_MIN": "34"},
)
class TestSchedulingSimulation:
    """End-to-end scheduling behaviour over simulated time.

    Static schedule tests only prove one decision in a frozen world. These run
    the real calculate_schedule() + control() loop every 15 minutes against a
    thermal model, which is where re-planning behaviour actually shows up.
    """

    def test_picks_the_cheapest_hours_when_the_whole_curve_is_known(self):
        """With all prices known, heating lands in the night trough."""
        sim = _simulate(35.5, day_ahead_known=True)
        assert sim.heating_hours > 0
        # Not exactly optimal: the cooling estimate starts at DEFAULT_COOLING_K
        # until enough history accumulates, so the first block is sized a
        # little long and its tail spills into a pricier hour.
        assert sim.cost <= sim.cheapest_possible_cost() * 1.10

    def test_pool_never_falls_below_temp_min(self):
        """The safety floor holds across a full day from a cold-ish start."""
        sim = _simulate(34.5)
        assert sim.min_temp >= 34.0

    def test_pool_recovers_from_below_temp_min(self):
        """A pool starting under TEMP_MIN is heated back above it."""
        sim = _simulate(33.0, hours=12)
        assert sim.temp > 34.0

    def test_respects_the_heating_hours_budget(self):
        """Heating stays within HEATING_HOURS over a 14:00-14:00 window."""
        sim = _simulate(33.0)
        assert sim.heating_hours <= 6

    def test_a_cold_pool_gets_the_whole_budget_it_is_charged_for(self):
        """Like the night of 2026-11-29: six hours charged, about 3.5 heated.

        The pool needs more than the budget and the prices are jagged, so the
        running hour competes with cheaper ones at every re-plan. Extra hours
        are off because they would make up for a budget charged wrongly.
        """
        shape = [9.7, 11.0, 10.5, 10.5, 10.6, 10.3, 11.6, 16.4] + [25.0] * 16
        with patch("scheduling.extra_hours_limit", return_value=None):
            sim = _simulate(
                26.0, start_hour=14, shape=shape, outside=4.0, cooling_k=0.007
            )
        assert 5.5 <= sim.heating_hours <= 6

    def test_cheap_hours_tomorrow_evening_do_not_use_up_tonight(self):
        """Tomorrow's 22:00 and 23:00 reserve two of tonight's budget hours.

        The similarly priced extra hours make up for them: without those, 4 of
        the 6 hours were heated.
        """
        shape = [9.7, 11.0, 10.5, 10.5, 10.6, 10.3, 11.6, 16.4, 22.8]
        shape += [25.0] * 13 + [10.1, 9.8]
        sim = _simulate(26.0, start_hour=14, shape=shape, outside=4.0, cooling_k=0.007)
        assert sim.heating_hours >= 5.5
        assert sim.cost <= sim.heating_hours * 0.116

    def test_a_cold_pool_recovers_over_a_flat_cheap_night(self):
        """Similarly priced hours carry a cold pool past the base budget."""
        shape = [10.0] * 8 + [30.0] * 14 + [10.0] * 2
        with patch.dict("os.environ", {"HEATING_HOURS": "4"}):
            sim = _simulate(26.0, start_hour=14, hours=18, shape=shape)
        assert sim.heating_hours > 4
        assert sim.temp > 35.0
        assert sim.cost == pytest.approx(sim.heating_hours * 0.10)

    def test_a_cold_pool_does_not_heat_through_a_peak(self):
        """With only three cheap hours, the fourth is bought and no more."""
        shape = [10.0] * 3 + [20.0] + [40.0] * 20
        with patch.dict("os.environ", {"HEATING_HOURS": "4"}):
            sim = _simulate(24.0, start_hour=14, hours=23, shape=shape)
        assert 3.5 <= sim.heating_hours <= 4

    def test_cost_stays_near_optimal_with_realistic_day_ahead_timing(self):
        """Heating stays near the cheapest hours despite a truncated horizon.

        Tomorrow's prices only publish at 14:00, so before then the cheapest
        *known* hour is an expensive one later today. TEMP_MIN is not at risk
        that soon, so the scheduler waits for the real trough to appear.
        """
        sim = _simulate(36.5, start_hour=6)
        assert sim.cost <= sim.cheapest_possible_cost() * 1.10

    def test_does_not_cycle_the_setpoint(self):
        """A day should need a couple of heating blocks, not many short ones."""
        sim = _simulate(36.5, start_hour=6)
        assert sim.starts <= 3


class TestHeatingRateEstimation:
    """Tests for measuring the spa's heating rate from history."""

    @staticmethod
    def _stretch(start_time, temps, desired):
        """Append readings 15 minutes apart with the given desired temp."""
        for i, temp in enumerate(temps):
            app_module.temperature_history.append(
                {
                    "time": (
                        start_time + datetime.timedelta(minutes=15 * i)
                    ).isoformat(),
                    "current_temp": temp,
                    "desired_temp": desired,
                    "outside_temp": 15.0,
                }
            )

    @patch.dict("os.environ", {"TEMP_HIGH": "37"})
    def test_measures_the_rate_from_heating_stretches(self):
        """Three uncapped stretches gaining 1.0°C/h estimate 1.0°C/h."""
        base = datetime.datetime(2026, 8, 20, 0, 0, tzinfo=datetime.UTC)
        for day in range(3):
            start = base + datetime.timedelta(days=day)
            self._stretch(start, [34.0, 34.25, 34.5, 34.75, 35.0], 37.0)
            self._stretch(start + datetime.timedelta(hours=2), [35.0], 10.0)

        assert app_module.estimate_heating_rate() == pytest.approx(1.0)

    @patch.dict("os.environ", {"TEMP_HIGH": "37"})
    def test_ignores_stretches_capped_at_the_setpoint(self):
        """A stretch that reaches TEMP_HIGH understates the rate, so it is skipped."""
        base = datetime.datetime(2026, 8, 20, 0, 0, tzinfo=datetime.UTC)
        self._stretch(base, [36.5, 36.75, 37.0, 37.0, 37.0], 37.0)
        self._stretch(base + datetime.timedelta(hours=2), [37.0], 10.0)

        assert app_module.estimate_heating_rate() == app_module.DEFAULT_HEATING_RATE

    @patch.dict("os.environ", {"TEMP_HIGH": "37"})
    def test_falls_back_to_the_default_without_enough_stretches(self):
        """One stretch is not enough evidence to move the estimate."""
        base = datetime.datetime(2026, 8, 20, 0, 0, tzinfo=datetime.UTC)
        self._stretch(base, [34.0, 34.5, 35.0, 35.5, 36.0], 37.0)
        self._stretch(base + datetime.timedelta(hours=2), [36.0], 10.0)

        assert app_module.estimate_heating_rate() == app_module.DEFAULT_HEATING_RATE

    @patch.dict("os.environ", {"TEMP_HIGH": "37"})
    def test_clamps_an_implausible_estimate(self):
        """A 0.5°C sensor step over 15 minutes reads as 2°C/h; clamped, not trusted."""
        base = datetime.datetime(2026, 8, 20, 0, 0, tzinfo=datetime.UTC)
        for day in range(3):
            start = base + datetime.timedelta(days=day)
            self._stretch(start, [30.0, 33.0, 34.0], 37.0)  # 6°C/h
            self._stretch(start + datetime.timedelta(hours=2), [34.0], 10.0)

        assert app_module.estimate_heating_rate() == app_module.MAX_HEATING_RATE

    @patch.dict("os.environ", {"TEMP_HIGH": "37", "HEATING_RATE": "2.2"})
    def test_env_override_wins_over_the_measurement(self):
        """An explicit HEATING_RATE is respected even once a rate is measured."""
        app_module.heating_rate = 1.1
        assert app_module._heating_rate() == pytest.approx(2.2)  # noqa: SLF001


class TestHistoryAPI:
    """Tests for the SQLite-backed history endpoint."""

    @staticmethod
    def _db(tmp_path, monkeypatch):
        monkeypatch.setenv("SQLITE_PATH", str(tmp_path / "test.db"))
        with app_module.APP.app_context():
            app_module.init_db()

    def test_returns_readings_and_prices_in_range(self, client, tmp_path, monkeypatch):
        """The endpoint serves rows straight from SQLite, not the memory window."""
        self._db(tmp_path, monkeypatch)
        old = datetime.datetime.now(tz=datetime.UTC) - datetime.timedelta(days=30)
        app_module.store.save_reading(old.isoformat(), 35.0, 37.0)
        app_module.store.save_prices(
            {old.astimezone(ZoneInfo("Europe/Helsinki")).isoformat(): 0.07}
        )

        resp = client.get(
            "/api/history",
            buffered=True,
            query_string={
                "from": (old - datetime.timedelta(days=1)).isoformat(),
                "to": (old + datetime.timedelta(days=1)).isoformat(),
            },
        )
        data = resp.get_json()
        assert resp.status_code == 200
        assert len(data["readings"]) == 1
        assert data["readings"][0]["current_temp"] == 35.0
        assert len(data["prices"]) == 1
        assert data["prices"][0]["price"] == pytest.approx(0.07)
        app_module.store.close()

    def test_returns_stored_weather_in_range(self, client, tmp_path, monkeypatch):
        """Outside temperatures are served from their own table."""
        self._db(tmp_path, monkeypatch)
        hour = (
            datetime.datetime.now(tz=datetime.UTC) - datetime.timedelta(days=30)
        ).replace(minute=0, second=0, microsecond=0)
        app_module.store.save_weather({hour.isoformat(): 4.5})

        resp = client.get(
            "/api/history",
            buffered=True,
            query_string={
                "from": (hour - datetime.timedelta(days=1)).isoformat(),
                "to": (hour + datetime.timedelta(days=1)).isoformat(),
            },
        )

        assert resp.get_json()["weather"] == [
            {"time": hour.isoformat(), "outside_temp": 4.5}
        ]
        app_module.store.close()

    def test_temperatures_serve_outside_history_across_a_spa_outage(
        self, client, tmp_path, monkeypatch
    ):
        """The chart's outside line comes from the weather table, gaps and all.

        The deque holds readings from before and after a week without any, and
        the weather table covers that week; the chart must get all of it.
        """
        self._db(tmp_path, monkeypatch)
        now = datetime.datetime.now(tz=datetime.UTC).replace(
            minute=0, second=0, microsecond=0
        )
        before, after = now - datetime.timedelta(days=7), now
        for when in (before, after):
            app_module.temperature_history.append(
                {
                    "time": when.isoformat(),
                    "current_temp": 30.0,
                    "desired_temp": 10.0,
                    "outside_temp": None,
                }
            )
        outage = {
            (before + datetime.timedelta(hours=h)).isoformat(): float(h)
            for h in range(0, 7 * 24 + 1, 24)
        }
        app_module.store.save_weather(
            {(before - datetime.timedelta(hours=1)).isoformat(): 99.0, **outage}
        )

        outside = client.get("/api/temperatures").get_json()["outside_history"]

        assert [p["time"] for p in outside] == sorted(outage)
        app_module.store.close()

    def test_temperatures_have_no_outside_history_without_sqlite(self, client):
        """In development without SQLite the chart falls back to the readings."""
        assert client.get("/api/temperatures").get_json()["outside_history"] == []

    def test_excludes_rows_outside_the_range(self, client, tmp_path, monkeypatch):
        """Rows outside from/to are not returned."""
        self._db(tmp_path, monkeypatch)
        old = datetime.datetime.now(tz=datetime.UTC) - datetime.timedelta(days=30)
        app_module.store.save_reading(old.isoformat(), 35.0, 37.0)

        resp = client.get("/api/history", buffered=True)  # defaults to the last 7 days
        assert resp.get_json()["readings"] == []
        app_module.store.close()

    def test_rejects_an_unparsable_timestamp(self, client, tmp_path, monkeypatch):
        """A bad from/to is a client error, not a 500."""
        self._db(tmp_path, monkeypatch)
        resp = client.get("/api/history", query_string={"from": "yesterday"})
        assert resp.status_code == 400
        app_module.store.close()

    def test_reports_when_sqlite_is_disabled(self, client):
        """Without SQLite there is no history to serve."""
        assert app_module.store.enabled is False
        resp = client.get("/api/history", buffered=True)
        assert resp.status_code == 503


# --- Metrics endpoint tests ---


class TestMetricsEndpoint:
    """Tests for the /metrics endpoint."""

    def test_serves_the_registry(self, client):
        """/metrics exposes the spa gauges for the ServiceMonitor."""
        response = client.get("/metrics")
        assert response.status_code == 200
        assert b"spa_pool_temperature_celsius" in response.data

    def test_reports_known_price_hours(self, client):
        """The price-hours gauge counts future hours with a price."""
        now = datetime.datetime.now(tz=datetime.UTC)
        app_module.hourly_prices = {
            (now + datetime.timedelta(hours=n))
            .replace(minute=0, second=0, microsecond=0)
            .isoformat(): 0.05
            for n in range(1, 4)
        }
        response = client.get("/metrics")
        assert b"spa_price_hours_known 3.0" in response.data

    def test_reports_heating_scheduled_for_the_current_helsinki_hour(self, client):
        """The heating-scheduled gauge matches control()'s own hour key.

        heating_schedule keys are Helsinki-local ISO strings (inherited from
        hourly_prices), so the gauge has to build its lookup key the same way
        control() does, not from a UTC clock.
        """
        current_hour = datetime.datetime.now(ZoneInfo("Europe/Helsinki")).replace(
            minute=0, second=0, microsecond=0
        )

        response = client.get("/metrics")
        assert b"spa_heating_scheduled 0.0" in response.data

        app_module.heating_schedule = {current_hour.isoformat()}
        response = client.get("/metrics")
        assert b"spa_heating_scheduled 1.0" in response.data

    def test_survives_a_naive_iso_key_in_hourly_prices(self, client):
        """A bad price key must not turn /metrics into a 500.

        datetime.fromisoformat(naive_key) >= aware_now raises TypeError, and an
        unparsable key raises ValueError; either would take down every metric
        family if _refresh_gauges() were unguarded.
        """
        app_module.hourly_prices = {"2026-08-23T10:00:00": 0.05}
        response = client.get("/metrics")
        assert response.status_code == 200
        assert b"spa_pool_temperature_celsius" in response.data

    def test_survives_an_unparsable_key_in_hourly_prices(self, client):
        """An unparsable price key must not turn /metrics into a 500."""
        app_module.hourly_prices = {"not-a-timestamp": 0.05}
        response = client.get("/metrics")
        assert response.status_code == 200
        assert b"spa_pool_temperature_celsius" in response.data


class TestOverrideStateMatchesControl:
    """The override timer must report only overrides control() honours.

    spa_manual_override_seconds_remaining, the GUI banner and /status all read
    manual_override_endtime, so an end time left behind after the override
    stopped mattering is a lie told to all three -- and to SpaOverrideLeftOn,
    which pages on it.
    """

    @staticmethod
    def _spa(desired):
        """Build a mock ControlMySpa reporting `desired` as its setpoint."""
        api = MagicMock()
        api.current_temp = 35
        api.desired_temp = desired
        return api

    @patch.dict("os.environ", {"TEMP_HIGH": "37", "TEMP_LOW": "27"})
    @patch("app.controlmyspa.ControlMySpa")
    def test_setpoint_return_ends_a_detected_override(self, mock_api_class):
        """Turning the dial back to a setpoint ends the override it started."""
        mock_api = self._spa(33)
        mock_api_class.return_value = mock_api
        with app_module.APP.app_context():
            app_module.set_temp(37)
        assert app_module.manual_override_from_device
        endtime = app_module.manual_override_endtime
        assert endtime > datetime.datetime.now(tz=datetime.UTC)

        # Somebody puts the spa back on an automatic setpoint well before the
        # 12 hours are up. The client is reused between cycles, so the next
        # refresh is how the app learns about it.
        mock_api.refresh.side_effect = lambda: setattr(mock_api, "desired_temp", 27)
        with app_module.APP.app_context():
            app_module.set_temp(37)

        assert app_module.manual_override_endtime == datetime.datetime.fromtimestamp(
            0, tz=datetime.UTC
        )
        assert not app_module.manual_override_from_device
        assert mock_api.desired_temp == 37  # control resumed

    @patch.dict("os.environ", {"TEMP_HIGH": "37", "TEMP_LOW": "27"})
    @patch("app.controlmyspa.ControlMySpa")
    def test_requested_override_survives_a_setpoint_reading(self, mock_api_class):
        """/cold asks for TEMP_LOW + 0.5, which int() truncates to TEMP_LOW.

        That reads as an automatic setpoint, so the detection cannot hold this
        override; only its end time can. It has to be honoured anyway, or the
        24h the GUI promises is 15 minutes of reality and 24h of metric.
        """
        mock_api = self._spa(27.5)
        mock_api_class.return_value = mock_api
        with app_module.APP.app_context():
            app_module._start_override(27.5, 24)  # noqa: SLF001
        endtime = app_module.manual_override_endtime

        mock_api.desired_temp = 27.5
        with app_module.APP.app_context():
            app_module.set_temp(37)

        assert app_module.manual_override_endtime == endtime
        assert not app_module.manual_override_from_device
        assert mock_api.desired_temp == 27.5  # left alone

    @patch.dict("os.environ", {"TEMP_HIGH": "37", "TEMP_LOW": "27"})
    @patch("app.controlmyspa.ControlMySpa")
    def test_expired_override_on_a_setpoint_is_forgotten(self, mock_api_class):
        """An end time in the past is cleared even while on a setpoint.

        Otherwise the next dial turn lands in the expiry branch instead of
        being detected as a new override.
        """
        mock_api = self._spa(27)
        mock_api_class.return_value = mock_api
        app_module.manual_override_endtime = datetime.datetime.now(
            tz=datetime.UTC
        ) - datetime.timedelta(hours=1)

        with app_module.APP.app_context():
            app_module.set_temp(27)

        assert app_module.manual_override_endtime == datetime.datetime.fromtimestamp(
            0, tz=datetime.UTC
        )

    @patch.dict("os.environ", {"TEMP_HIGH": "37", "TEMP_LOW": "27"})
    @patch("app.send_telegram")
    @patch("app.controlmyspa.ControlMySpa")
    def test_a_fresh_dial_turn_is_a_new_detection(self, mock_api_class, mock_telegram):
        """After an override ends, the next dial turn is detected afresh.

        Without the clearing it would still be inside the first override's 12
        hours, so nothing would be detected and no message sent -- the end
        time would just carry on counting down.
        """
        # One client across all three cycles, as in production: each refresh
        # is what carries the new setpoint.
        mock_api = self._spa(33)
        mock_api_class.return_value = mock_api
        with app_module.APP.app_context():
            app_module.set_temp(37)
        mock_api.refresh.side_effect = lambda: setattr(mock_api, "desired_temp", 27)
        with app_module.APP.app_context():
            app_module.set_temp(37)
        mock_telegram.reset_mock()

        mock_api.refresh.side_effect = lambda: setattr(mock_api, "desired_temp", 33)
        with app_module.APP.app_context():
            app_module.set_temp(37)

        assert any(
            "Manual override detected" in call.args[0]
            for call in mock_telegram.call_args_list
        )
        assert app_module.manual_override_from_device


class TestGaugeRefreshIsolation:
    """One unfillable gauge must not freeze the rest at a stale value.

    A frozen gauge is worse than a missing one: alerting reads it as a live
    value, which is how a stuck positive override gauge pages forever.
    """

    def test_a_failing_gauge_does_not_freeze_the_others(self):
        """A price key that cannot be counted still leaves the rest current."""
        app_module.manual_override_endtime = datetime.datetime.now(
            tz=datetime.UTC
        ) + datetime.timedelta(hours=2)
        with app_module.APP.app_context():
            app_module._refresh_gauges()  # noqa: SLF001
        assert _gauge_value(_metrics_text()) > 0

        # The override ends, but counting the price hours now blows up.
        app_module.manual_override_endtime = datetime.datetime.fromtimestamp(
            0, tz=datetime.UTC
        )
        app_module.hourly_prices = {object(): 0.1}
        with app_module.APP.app_context():
            app_module._refresh_gauges()  # noqa: SLF001

        assert _gauge_value(_metrics_text()) == 0

    def test_metrics_endpoint_survives_a_failing_gauge(self, client):
        """/metrics still answers 200 with every family present."""
        app_module.hourly_prices = {object(): 0.1}
        response = client.get("/metrics")
        assert response.status_code == 200
        body = response.get_data(as_text=True)
        assert "spa_manual_override_seconds_remaining" in body
        assert "spa_pool_temperature_celsius" in body


def _metrics_text():
    """Render the current exposition payload."""
    payload, _ = app_module.metrics.render()
    return payload.decode()


def _gauge_value(text):
    """Read spa_manual_override_seconds_remaining out of `text`."""
    return float(
        next(
            line.split()[1]
            for line in text.splitlines()
            if line.startswith("spa_manual_override_seconds_remaining ")
        )
    )


class TestClientContract:
    """The installed library must have the API set_temp() drives.

    Every other test in this file mocks ControlMySpa, so a pinned library
    without refresh() or info passes the whole suite and then crashes in the
    pod on the first control cycle. This is the only test that looks at what
    is actually installed.
    """

    def test_installed_client_can_refresh(self):
        """_spa_client() re-reads a cached client with refresh()."""
        assert callable(getattr(app_module.controlmyspa.ControlMySpa, "refresh", None))

    def test_installed_client_exposes_info(self):
        """set_temp() reads diagnostics off the public property."""
        assert isinstance(
            getattr(app_module.controlmyspa.ControlMySpa, "info", None), property
        )


class TestSpaClientReuse:
    """Tests for the cached, logged-in ControlMySpa client."""

    @patch.dict("os.environ", {"TEMP_HIGH": "37", "TEMP_LOW": "27"})
    @patch("app.controlmyspa.ControlMySpa")
    def test_reuses_the_logged_in_client(self, mock_api_class):
        """A second cycle refreshes instead of logging in again.

        Constructing the client costs a login, a spa lookup and a dashboard
        read; only the dashboard read carries new information.
        """
        mock_api = MagicMock()
        mock_api.current_temp = 34.5
        mock_api.desired_temp = 37
        mock_api_class.return_value = mock_api

        with app_module.APP.app_context():
            app_module.set_temp(37)
            app_module.set_temp(37)

        assert mock_api_class.call_count == 1
        assert mock_api.refresh.call_count == 1

    @patch.dict("os.environ", {"TEMP_HIGH": "37", "TEMP_LOW": "27"})
    @patch("app.controlmyspa.ControlMySpa")
    def test_first_cycle_does_not_refresh(self, mock_api_class):
        """The constructor already read the dashboard, so refreshing is waste."""
        mock_api = MagicMock()
        mock_api.current_temp = 34.5
        mock_api.desired_temp = 37
        mock_api_class.return_value = mock_api

        with app_module.APP.app_context():
            app_module.set_temp(37)

        assert mock_api.refresh.call_count == 0

    @patch.dict("os.environ", {"TEMP_HIGH": "37", "TEMP_LOW": "27"})
    @patch("app.controlmyspa.ControlMySpa")
    def test_a_failed_attempt_logs_in_again(self, mock_api_class, fast_retries):
        """A retry gets a clean client, as every attempt did before caching."""
        stale = MagicMock()
        stale.current_temp = 34.5
        stale.desired_temp = 37
        stale.refresh.side_effect = requests.exceptions.ConnectionError("dropped")
        fresh = MagicMock()
        fresh.current_temp = 34.5
        fresh.desired_temp = 37
        mock_api_class.side_effect = [stale, fresh]

        with app_module.APP.app_context():
            app_module.set_temp(37)
            app_module.set_temp(37)

        assert mock_api_class.call_count == 2

    @patch.dict("os.environ", {"TEMP_HIGH": "37", "TEMP_LOW": "27"})
    @patch("app.controlmyspa.ControlMySpa")
    def test_nothing_rebuilds_the_client_on_a_timer(self, mock_api_class):
        """Only a restart or a failure logs in again, never the clock.

        A timed rebuild is the three-call chain this whole mechanism exists
        to remove, and an expiry arrives as a 401 or as an exception either
        way.
        """
        mock_api = MagicMock()
        mock_api.current_temp = 34.5
        mock_api.desired_temp = 37
        mock_api_class.return_value = mock_api

        with app_module.APP.app_context():
            for _ in range(20):
                app_module.set_temp(37)

        assert mock_api_class.call_count == 1
        assert mock_api.refresh.call_count == 19

    @patch.dict("os.environ", {"TEMP_HIGH": "37", "TEMP_LOW": "27"})
    @patch("app.sentry_sdk.set_context")
    @patch("app.controlmyspa.ControlMySpa")
    def test_reads_diagnostics_off_the_public_property(
        self, mock_api_class, mock_set_context
    ):
        """The spec limits the client to its public API, and _info is not on it."""
        mock_api = MagicMock(spec=["current_temp", "desired_temp", "info", "refresh"])
        mock_api.current_temp = 34.5
        mock_api.desired_temp = 37
        mock_api.info = {"currentState": {}, "serialNumber": "x"}
        mock_api_class.return_value = mock_api

        with app_module.APP.app_context():
            app_module.set_temp(37)

        mock_set_context.assert_called_once_with(
            "controlmyspa_info", {"info_keys": ["currentState", "serialNumber"]}
        )
