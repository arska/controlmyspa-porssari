"""Nordpool based temperature control for Balboa ControlMySpa Whirlpools.

Fetches Nordpool spot prices via spot-hinta.fi, selects the cheapest hours
to heat, and controls https://github.com/arska/controlmyspa[Balboa ControlMySpa]
based whirlpools accordingly.
"""

import collections
import contextlib
import datetime
import functools
import hashlib
import hmac
import http
import json
import logging
import os
import threading
import weakref
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

import controlmyspa
import flask
import requests
import sentry_sdk
import tenacity
from apscheduler.schedulers.background import BackgroundScheduler
from controlmyspa import SpaOfflineError
from dotenv import load_dotenv
from sentry_sdk.integrations.flask import FlaskIntegration
from sentry_sdk.integrations.logging import LoggingIntegration
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.serving import WSGIRequestHandler

import metrics
import pricing
import scheduling
import storage
import thermal

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

APP = flask.Flask(__name__)
scheduler = BackgroundScheduler()
# Free, keyless weather API. Defaults below point at 20900 Turku, Finland.
OPEN_METEO_API = "https://api.open-meteo.com/v1/forecast"
DEFAULT_WEATHER_LAT = "60.45"
DEFAULT_WEATHER_LON = "22.27"
# Every weather fetch re-saves this much history, so any gap shorter than it
# (the app down, Open-Meteo down) fills itself on the next success. It has to
# be past_hours: Open-Meteo ignores past_days once forecast_hours is set.
WEATHER_PAST_HOURS = 14 * 24
# A weather fetch may fail on the network (RequestException) or while parsing
# the JSON (KeyError for a missing field, ValueError for bad/no JSON). Kept as a
# named tuple because ruff 0.15.21's formatter mangles inline `except (...)`.
WEATHER_FETCH_ERRORS = (
    requests.exceptions.RequestException,
    KeyError,
    TypeError,
    ValueError,
)
# Named tuple for the except clause — ruff 0.15.21 strips inline parentheses.
PRICE_UPDATE_ERRORS = (requests.exceptions.RequestException, KeyError, ValueError)
hourly_prices: dict[str, float] = {}
# How far back prices are kept in memory (for the chart): a week, so the price
# bars cover the whole temperature history the deque can hold. SQLite keeps
# them forever so past selections can be evaluated retroactively.
PRICE_MEMORY_HOURS = 168
heating_schedule: set[str] = set()
DEFAULT_HEATING_RATE = 1.6  # °C/h, measured from production history
MIN_HEATING_RATE = 0.8  # a slower estimate than this is sensor noise
MAX_HEATING_RATE = 3.0  # the heater cannot do better than this
MIN_HEATING_SAMPLES = 3
heating_rate: float = DEFAULT_HEATING_RATE  # pylint: disable=invalid-name
DEFAULT_COOLING_K = 0.006
MIN_COOLING_K = 0.002  # Pool can't cool slower than this (physical limit)
MAX_COOLING_K = 0.020  # Pool can't cool faster than this (lid off in winter)
cooling_k: float = DEFAULT_COOLING_K  # pylint: disable=invalid-name
# Holds a week at 4 readings/hour, matching PRICE_MEMORY_HOURS so the chart's
# temperatures and price bars span the same time. SQLite is the source of
# truth; this is refilled from it on startup.
temperature_history: collections.deque[dict] = collections.deque(maxlen=700)
READING_MAX_AGE = datetime.timedelta(minutes=30)  # one late control cycle is fine

# Latest outside air temperature in °C (or None), refreshed hourly by
# update_weather(). Recorded alongside spa temps to later model
# temperature-dependent cooling. Mutable global, not a constant.
latest_outside_temp = None  # pylint: disable=invalid-name
# Hourly outside temperature forecast: ISO hour key → °C.
# Populated by update_weather() from Open-Meteo's hourly forecast.
weather_forecast: dict[str, float] = {}

store = storage.Store()  # disabled until init_db() opens SQLITE_PATH

# The logged-in spa client, kept between cycles: see _spa_client(). Both the
# APScheduler jobs and the Flask request handlers reach set_temp(), so the
# lock is not optional.
_spa_api: controlmyspa.ControlMySpa | None = None  # pylint: disable=invalid-name
_spa_api_lock = threading.RLock()

_EPOCH = datetime.datetime.fromtimestamp(0, tz=datetime.UTC)
# set to datetime.datetime.now(tz=datetime.UTC) to disable manual override on startup
manual_override_endtime = _EPOCH
# True while the running override came from the spa's own controls, which is
# what decides how it ends: see _override_pauses_control().
manual_override_from_device = False  # pylint: disable=invalid-name
# The setpoint a requested override still has to get into the spa, None once
# the spa has reported it. After that the dial is free again.
manual_override_temp: float | None = None  # pylint: disable=invalid-name
# The cold override without an end time: control goes on, with these limits.
cold_mode = False  # pylint: disable=invalid-name
COLD_HIGH = 15
COLD_LOW = 10
# Requests and jobs change overrides and the plan from different threads. Reentrant,
# because the state machine holds it while it changes them.
_override_lock = threading.RLock()
# Telegram delivers an update again when the answer takes too long. A set of
# numbers and not the highest one: after a quiet week they start anywhere.
recent_updates: collections.deque[int] = collections.deque(maxlen=100)
# Each history answer is built in the memory that control needs too.
history_lock = threading.Lock()
SPA_RETRY_SECONDS = 600

SCHEDULE_START_DELAY = 60  # seconds; long enough for the first reading to land
FORECAST_HOURS = 48  # how far the chart's predicted temperature runs
DEFAULT_OUTSIDE_TEMP = 15.0  # used only until the first weather fetch lands
DEFAULT_POOL_TEMP = 34.0  # used only until the first reading lands


def _temp_high() -> int:
    """Return the temperature control heats to."""
    return COLD_HIGH if cold_mode else int(os.getenv("TEMP_HIGH", "0"))


def _temp_low() -> int:
    """Return the setpoint between heating hours."""
    return COLD_LOW if cold_mode else int(os.getenv("TEMP_LOW", "0"))


def _temp_min() -> float:
    """Return the temperature control plans not to drop below."""
    return COLD_LOW if cold_mode else float(os.getenv("TEMP_MIN", "34"))


def _heating_rate() -> float:
    """Return heating rate in °C/h: the HEATING_RATE override, else measured.

    Overestimating the rate books too few hours, so the pool falls short and
    tops off in whatever hour is cheapest next — usually a dearer one than the
    hours that were skipped. estimate_heating_rate() keeps the value honest as
    the cover ages and the seasons change.
    """
    override = os.getenv("HEATING_RATE")
    return float(override) if override else heating_rate


def _call_telegram(method: str, payload: dict) -> bool:
    """Call the Telegram Bot API and return whether it accepted.

    Failures are logged without the exception: its text has the URL, and the
    URL has the bot token.
    """
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    try:
        response = requests.post(
            f"https://api.telegram.org/bot{token}/{method}", json=payload, timeout=10
        )
    except requests.exceptions.RequestException as error:
        APP.logger.error("telegram %s failed: %s", method, type(error).__name__)  # noqa: TRY400
        return False
    if not response.ok:
        APP.logger.error("telegram %s answered %s", method, response.status_code)
    return response.ok


def send_telegram(message: str, *, chat_id: str | None = None) -> None:
    """Send a message via Telegram Bot API.

    If chat_id is provided, sends to that specific chat.
    Otherwise sends to all chat IDs in TELEGRAM_CHAT_ID (comma-separated).
    """
    chat_ids_env = os.getenv("TELEGRAM_CHAT_ID")
    if not os.getenv("TELEGRAM_BOT_TOKEN") or not chat_ids_env:
        return
    targets = [chat_id] if chat_id else [c.strip() for c in chat_ids_env.split(",")]
    for target in targets:
        _call_telegram("sendMessage", {"chat_id": target, "text": message})


def webhook_secret(token: str) -> str:
    """Return what Telegram must send with each webhook call.

    Derived from the bot token, so it survives a restart without another
    setting, and cannot be turned back into it.
    """
    return hashlib.sha256(token.encode()).hexdigest()


def get_allowed_chat_ids() -> set[str]:
    """Return set of allowed Telegram chat IDs from env var."""
    chat_ids_env = os.getenv("TELEGRAM_CHAT_ID", "")
    if not chat_ids_env:
        return set()
    return {c.strip() for c in chat_ids_env.split(",") if c.strip()}


def recent_reading() -> dict | None:
    """Return the newest reading, unless it is too old to show as current."""
    if not temperature_history:
        return None
    reading = temperature_history[-1]
    age = datetime.datetime.now(tz=datetime.UTC) - datetime.datetime.fromisoformat(
        reading["time"]
    )
    return reading if age < READING_MAX_AGE else None


def format_duration(total_minutes: int) -> str:
    """Format minutes as 'Xh Ymin' or just 'Ymin' if under an hour."""
    hours, mins = divmod(total_minutes, 60)
    if hours > 0:
        return f"{hours}h {mins}min"
    return f"{mins}min"


def init_db() -> None:
    """Open the database and refill the temperature deque from it.

    If the parent directory of SQLITE_PATH does not exist, persistence is
    silently disabled and the app runs in memory only.
    """
    global store, cold_mode, manual_override_temp, heating_schedule  # noqa: PLW0603
    global manual_override_endtime, manual_override_from_device  # noqa: PLW0603
    store = storage.Store(os.getenv("SQLITE_PATH", "/data/temperatures.db"))
    if not store.enabled:
        return

    # Also an end time that has passed: without it, the setpoint the override
    # left behind would be detected as a new one.
    settings = store.settings()
    manual_override_endtime = datetime.datetime.fromisoformat(
        settings.get("override_until", _EPOCH.isoformat())
    )
    manual_override_from_device = settings.get("override_from_device") == "1"
    override_temp = settings.get("override_temp")
    manual_override_temp = float(override_temp) if override_temp else None
    cold_mode = settings.get("cold_mode") == "1"
    # control() runs before the first plan, and would end a running hour.
    heating_schedule = set(json.loads(settings.get("heating_schedule", "[]")))

    # Fill the deque to capacity with the newest readings. A shorter window
    # starves the estimators: 48h of production data holds 2 cooling periods
    # and 1 heating stretch, short of the 5 and 3 they need, so every restart
    # would fall back to the default constants for days.
    readings = store.newest_readings(temperature_history.maxlen)
    temperature_history.extend(readings)
    APP.logger.info("loaded %d temperature readings from SQLite", len(readings))
    if readings:
        # Every stored reading is a successful ControlMySpa read. Without this
        # a restart resets the gauges to 0, and an outage that spans a restart
        # is indistinguishable from a pod that has not polled yet.
        newest = readings[-1]
        metrics.API_LAST_SUCCESS.set(
            datetime.datetime.fromisoformat(newest["time"]).timestamp()
        )
        metrics.POOL_TEMPERATURE.set(newest["current_temp"])
        metrics.DESIRED_TEMPERATURE.set(newest["desired_temp"])

    # Backfill recent prices so the chart keeps its history across restarts
    cutoff = datetime.datetime.now(tz=datetime.UTC) - datetime.timedelta(
        hours=PRICE_MEMORY_HOURS
    )
    hourly_prices.update(store.prices_since(cutoff))
    APP.logger.info("loaded %d price intervals from SQLite", len(hourly_prices))


def _add_interval_job(func: Callable, minutes: int, *, delay_seconds: int = 0) -> None:
    """Register a background job repeating every `minutes`, named after `func`."""
    scheduler.add_job(
        func,
        "interval",
        minutes=minutes,
        id=func.__name__,
        misfire_grace_time=None,
        coalesce=True,
        max_instances=1,
        next_run_time=datetime.datetime.now(tz=datetime.UTC)
        + datetime.timedelta(seconds=delay_seconds),
    )


def initialize() -> None:
    """Initialize scheduled jobs and run the control loop."""
    init_db()
    scheduler.start()
    scheduler.add_job(
        control,
        "cron",
        minute="*/15",
        id="control",
        misfire_grace_time=None,
        coalesce=True,
        max_instances=1,
        # Get a reading in straight away, so the first planning run has
        # something to work with.
        next_run_time=datetime.datetime.now(tz=datetime.UTC),
    )
    _add_interval_job(update_prices, 15)
    _add_interval_job(update_weather, 60)
    # Planning runs on its own timer so a price outage cannot freeze the
    # thermal estimates or stop re-planning against the prices in memory.
    # The first run waits for control() to record a temperature.
    _add_interval_job(calculate_schedule, 15, delay_seconds=SCHEDULE_START_DELAY)
    send_telegram("\U0001f6c1 controlmyspa-porssari started")

    # Register Telegram webhook if URL is configured
    webhook_url = os.getenv("TELEGRAM_WEBHOOK_URL")
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    if webhook_url and token:
        full_url = f"{webhook_url.rstrip('/')}/telegram"
        if _call_telegram(
            "setWebhook", {"url": full_url, "secret_token": webhook_secret(token)}
        ):
            APP.logger.info("registered telegram webhook: %s", full_url)


def _without(value: object, secrets: tuple[str, ...]) -> object:
    """Return a copy of nested data with the secrets taken out of its strings."""
    if isinstance(value, str):
        for secret in secrets:
            value = value.replace(secret, "[Filtered]")
        return value
    if isinstance(value, dict):
        return {
            _without(k, secrets): "[Filtered]"
            if str(k).lower() == "authorization"
            else _without(v, secrets)
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_without(v, secrets) for v in value]
    return value


def _spellings(secret: str) -> set[str]:
    """Return how a secret looks in local variables and in JSON bodies.

    Variables are sent as their repr, which escapes some characters, and so
    does JSON. Both can apply.
    """
    found = set()
    for text in (secret, json.dumps(secret)[1:-1]):
        found |= {text, repr(text)[1:-1], repr(text.encode())[2:-1]}
        # Quotes around it can change which ones are escaped.
        found |= {s.replace("'", "\\'") for s in found}
    return found


def _before_send(event: dict, _hint: dict) -> dict:
    """Keep credentials out of Sentry, wherever in an event they are.

    Telegram wants the bot token in the URL of every call, which ends up in
    spans, breadcrumbs, exception messages and local variables. The webhook
    secret and bearer tokens are in headers, and requests keeps the Balboa
    password in a local variable whose name says nothing.
    """
    names = ("TELEGRAM_BOT_TOKEN", "CONTROLMYSPA_PASS", "ADMIN_PASSWORD")
    secrets = [value for name in names if (value := os.getenv(name))]
    if token := os.getenv("TELEGRAM_BOT_TOKEN"):
        secrets.append(webhook_secret(token))
    return _without(event, tuple(s for secret in secrets for s in _spellings(secret)))


def _split_hourly_weather(
    times: list[str], temps: list[float | None], now: datetime.datetime
) -> tuple[dict[str, float], dict[str, float]]:
    """Split Open-Meteo's hourly series into hours to store and the forecast.

    Open-Meteo returns naive UTC times. Stored hours are keyed as UTC ISO
    strings with an offset, like readings, and include every hour that has
    started. The forecast keeps Open-Meteo's own keys, which the cooling model
    looks up, from the current hour on. Hours without a value are dropped.
    """
    this_hour = now.replace(minute=0, second=0, microsecond=0)
    past: dict[str, float] = {}
    forecast: dict[str, float] = {}
    for time_key, temp in zip(times, temps, strict=False):
        if not isinstance(temp, int | float):
            continue
        hour = datetime.datetime.fromisoformat(time_key).replace(tzinfo=datetime.UTC)
        if hour <= now:
            past[hour.isoformat()] = temp
        if hour >= this_hour:
            forecast[time_key] = temp
    return past, forecast


def sentry_options() -> dict:
    """Return the Sentry settings, narrower than the 3.x defaults.

    Without event_level an ERROR record never becomes an event, and without
    data_collection the SDK sends request bodies, cookies, client addresses
    and unfiltered local variables.
    """
    private = {
        "mode": "denylist",
        "terms": ["forwarded", "-ip", "remote-", "via", "-user"],
    }
    return {
        "before_send": _before_send,
        "before_send_span": _before_send,
        "integrations": [
            FlaskIntegration(),
            LoggingIntegration(event_level=logging.ERROR, level=None),
        ],
        "traces_sample_rate": 0.8,
        "data_collection": {
            "user_info": False,
            "http_bodies": [],
            "cookies": {"mode": "off"},
            "http_headers": {"request": private},
            "url_query_params": private,
            "stack_frame_variables": {"mode": "denylist"},
        },
    }


@contextlib.contextmanager
def job_span(name: str) -> Iterator[sentry_sdk.traces.Span]:
    """Trace a job on its own, even when a request started it.

    parent_span=None alone keeps the trace ID and the sampling decision of
    whatever ran before in this thread.
    """
    with sentry_sdk.isolation_scope():
        sentry_sdk.new_trace()
        with sentry_sdk.start_span(
            name=name, attributes={"sentry.op": "task"}, parent_span=None
        ) as span:
            yield span


def update_weather() -> None:
    """Fetch current outside temperature and hourly forecast.

    Uses the free, keyless Open-Meteo API for the configured location
    (WEATHER_LAT/WEATHER_LON, defaulting to 20900 Turku, Finland). On any
    failure the previous values are kept so a transient outage doesn't wipe
    the readings.
    """
    global latest_outside_temp, weather_forecast  # noqa: PLW0603
    with (
        job_span("Update Weather"),
        APP.app_context(),
    ):
        try:
            response = requests.get(
                OPEN_METEO_API,
                {
                    "latitude": os.getenv("WEATHER_LAT", DEFAULT_WEATHER_LAT),
                    "longitude": os.getenv("WEATHER_LON", DEFAULT_WEATHER_LON),
                    "current": "temperature_2m",
                    "hourly": "temperature_2m",
                    "forecast_hours": 48,
                    "past_hours": WEATHER_PAST_HOURS,
                },
                timeout=10,
            )
            response.raise_for_status()
            data = response.json()
            latest_outside_temp = float(data["current"]["temperature_2m"])
            hourly = data.get("hourly", {})
            past, weather_forecast = _split_hourly_weather(
                hourly.get("time", []),
                hourly.get("temperature_2m", []),
                datetime.datetime.now(tz=datetime.UTC),
            )
            store.save_weather(past)
            APP.logger.info(
                "got outside temperature: %s°C, %d past and %d forecast hours",
                latest_outside_temp,
                len(past),
                len(weather_forecast),
            )
        except WEATHER_FETCH_ERRORS:
            APP.logger.exception("failed to fetch outside temperature")


def update_prices() -> None:
    """Fetch electricity prices from spot-hinta.fi and aggregate to hourly.

    Calls /Today and /DayForward endpoints which return 15-min interval prices.
    Averages to hourly and stores in hourly_prices dict.
    On failure, previous prices are kept.
    """
    global hourly_prices  # noqa: PLW0603
    with (
        job_span("Update Prices"),
        APP.app_context(),
    ):
        try:
            all_entries = pricing.fetch_entries()
            if not all_entries:
                APP.logger.warning("no price data received from spot-hinta.fi")
                return
            new_prices = pricing.aggregate(all_entries)
            if new_prices:
                hourly_prices = pricing.merge(
                    hourly_prices, new_prices, PRICE_MEMORY_HOURS
                )
                APP.logger.info(
                    "got %d price intervals from spot-hinta.fi (%d kept in memory)",
                    len(new_prices),
                    len(hourly_prices),
                )
                store.save_prices(new_prices)
        except PRICE_UPDATE_ERRORS:
            APP.logger.exception("failed to update prices")


def _outside_temp_at(dt: datetime.datetime) -> float:
    """Look up forecast outside temperature for the given hour.

    Falls back to latest_outside_temp, then 15.0°C default.
    Open-Meteo returns keys like '2026-07-22T21:00' (no timezone),
    so we format the lookup key accordingly.
    """
    # Open-Meteo forecast keys are naive UTC strings like "2026-07-22T21:00"
    utc_dt = dt.astimezone(datetime.UTC)
    key = utc_dt.strftime("%Y-%m-%dT%H:00")
    if key in weather_forecast:
        return weather_forecast[key]
    if latest_outside_temp is not None:
        return latest_outside_temp
    return DEFAULT_OUTSIDE_TEMP


def _outside_temp_in(hours: int) -> float:
    """Outside temperature forecast `hours` from now, for the thermal model."""
    now = datetime.datetime.now(ZoneInfo("Europe/Helsinki"))
    return _outside_temp_at(now + datetime.timedelta(hours=hours))


def estimate_cooling_rate() -> float:
    """Estimate the cooling constant k from recent temperature history.

    Finds continuous cooling periods (stretches where desired_temp < TEMP_HIGH)
    and measures the overall temperature drop across each period. This avoids
    noise from the spa's 0.5°C sensor resolution — a single 0.5°C step over
    12 minutes looks like 2°C/h but is really just rounding. By measuring
    across multi-hour cooling stretches we get the true rate.
    """
    global cooling_k
    measured = thermal.cooling_periods(
        list(temperature_history), int(os.getenv("TEMP_HIGH", "0"))
    )
    cooling_k, clamped = thermal.median_within(
        measured,
        thermal.MIN_COOLING_PERIODS,
        MIN_COOLING_K,
        MAX_COOLING_K,
        DEFAULT_COOLING_K,
    )
    if clamped:
        APP.logger.warning("cooling k clamped to %.5f", cooling_k)
    APP.logger.info("cooling rate k=%.5f (%d periods)", cooling_k, len(measured))
    return cooling_k


def estimate_heating_rate() -> float:
    """Estimate how fast the spa heats, from stretches where it was heating.

    Same shape as estimate_cooling_rate(): median of the measurements, clamped
    to a physically plausible band, falling back to the default until enough
    stretches have been seen.
    """
    global heating_rate
    measured = thermal.heating_stretches(
        list(temperature_history), int(os.getenv("TEMP_HIGH", "0"))
    )
    heating_rate, clamped = thermal.median_within(
        measured,
        MIN_HEATING_SAMPLES,
        MIN_HEATING_RATE,
        MAX_HEATING_RATE,
        DEFAULT_HEATING_RATE,
    )
    if clamped:
        APP.logger.warning("heating rate clamped to %.2f°C/h", heating_rate)
    APP.logger.info("heating rate %.2f°C/h (%d stretches)", heating_rate, len(measured))
    return heating_rate


def predict_time_to_temp(target_temp: float, current_temp: float) -> float:
    """Predict hours until pool drops from current_temp to target_temp.

    Steps hour by hour using the weather forecast for each hour's outside
    temperature. Falls back to latest_outside_temp if no forecast.
    Returns 0.0 if pool is already at or below target.
    """
    return thermal.hours_until(target_temp, current_temp, cooling_k, _outside_temp_in)


def _set_schedule(hours: set[str]) -> None:
    """Book these hours, also across a restart."""
    global heating_schedule  # noqa: PLW0603
    with _override_lock:
        if hours != heating_schedule:
            heating_schedule = hours
            store.save_settings({"heating_schedule": json.dumps(sorted(hours))})


def calculate_schedule() -> None:
    """Decide which hours to heat and record the decision.

    Owns the state; scheduling.plan() owns the policy.
    """
    estimate_cooling_rate()
    estimate_heating_rate()
    policy = scheduling.Policy(
        temp_high=_temp_high(),
        temp_min=_temp_min(),
        max_hours=int(os.getenv("HEATING_HOURS", "4")),
        price_tolerance=float(os.getenv("PRICE_TOLERANCE", "0.10")),
        deadband=float(os.getenv("TEMP_DEADBAND", "1.0")),
        cooling_k=cooling_k,
        heating_rate=_heating_rate(),
        outside_at=_outside_temp_in,
    )
    decision = scheduling.plan(
        hourly_prices,
        list(temperature_history),
        datetime.datetime.now(ZoneInfo("Europe/Helsinki")),
        policy,
        heating_schedule,
    )
    _set_schedule(decision.hours)
    if decision.reason == scheduling.BUDGET_EXHAUSTED:
        APP.logger.warning(
            "budget exhausted: need %d hours, %.2f of %d used in this window",
            decision.hours_needed,
            decision.budget_used,
            policy.max_hours,
        )
    APP.logger.info(
        "schedule: %d hours (%s; need %d, budget %.2f/%d, deadline %.1fh,"
        " k=%.5f, rate=%.2f): %s",
        len(heating_schedule),
        decision.reason,
        decision.hours_needed,
        decision.budget_used,
        policy.max_hours,
        decision.deadline_hours,
        cooling_k,
        policy.heating_rate,
        sorted(heating_schedule),
    )


def control(*, request: tuple | None = None) -> None:
    """Set the pool temperature based on the price-optimized heating schedule."""
    with job_span("Update Controlmyspa"):
        tz = ZoneInfo("Europe/Helsinki")
        current_hour = datetime.datetime.now(tz).replace(
            minute=0, second=0, microsecond=0
        )
        if int(os.getenv("TEMP_OVERRIDE", "0")):
            set_temp(int(os.getenv("TEMP_OVERRIDE", "0")), request=request)
        elif current_hour.isoformat() in heating_schedule:
            set_temp(_temp_high(), request=request)
        else:
            set_temp(_temp_low(), request=request)


def _is_transient(error: BaseException | None) -> bool:
    """Whether a ControlMySpa failure is an outage, not something to act on.

    Timeouts, dropped connections, server errors and an offline gateway end on
    their own. A 4xx (rejected credentials, a removed endpoint) or a response
    of the wrong shape stays broken until the code or the account changes.
    """
    if isinstance(error, requests.exceptions.HTTPError):
        return (
            error.response is not None
            and error.response.status_code >= http.HTTPStatus.INTERNAL_SERVER_ERROR
        )
    return isinstance(
        error,
        (
            requests.exceptions.Timeout,
            requests.exceptions.ConnectionError,
            SpaOfflineError,
        ),
    )


def _spa_client(*, fresh: bool = False) -> controlmyspa.ControlMySpa:
    """Return a logged-in spa client whose state was read just now.

    Building one costs three sequential calls to Balboa (login, spa lookup,
    dashboard) and only the dashboard read carries anything new, so the
    client is kept and re-read instead. `fresh` forces a new login, which is
    what a retry after a failed attempt wants.

    Nothing rebuilds it on a timer. An expiry that arrives as a 401 the
    library logs in again for, and one that arrives as anything else raises,
    which the retry above turns into `fresh`. A timer would only add back
    the three-call chain this function exists to remove.
    """
    global _spa_api  # noqa: PLW0603
    with _spa_api_lock:
        if fresh or _spa_api is None:
            _spa_api = controlmyspa.ControlMySpa(
                os.getenv("CONTROLMYSPA_USER"), os.getenv("CONTROLMYSPA_PASS")
            )
        else:
            # Every property reads whatever the last refresh stored, so a
            # cached client without this would steer on a stale temperature.
            _spa_api.refresh()
        return _spa_api


def set_temp(temp: float, *, request: tuple | None = None) -> None:
    """Record a reading and set the pool temperature.

    `request` is the override state that a request has just set. Its setpoint
    is written whatever the spa reports, which may still be the old one.

    Gives way to a request that changes the override state in the meantime:
    this one may have waited through minutes of retries, and the newer one
    writes for itself.
    """
    state = request or _override_state()
    leftover = None  # the setpoint a failed attempt was replacing
    try:
        for attempt in tenacity.Retrying(
            retry=tenacity.retry_if_exception_type(
                (
                    requests.exceptions.RequestException,
                    KeyError,
                    TypeError,
                    SpaOfflineError,
                )
            ),
            wait=tenacity.wait_random_exponential(multiplier=1, max=60),
            stop=tenacity.stop_after_delay(SPA_RETRY_SECONDS),
            before_sleep=tenacity.before_sleep_log(APP.logger, logging.INFO),
        ):
            # One cached spa client serves every caller, so hold its lock across
            # the whole read and write: a control job and a request (or, with a
            # threaded server, two requests) must not drive it at once.
            with attempt, _spa_api_lock:
                api = _spa_client(fresh=attempt.retry_state.attempt_number > 1)
                info = api.info
                sentry_sdk.set_context(
                    "controlmyspa_info",
                    {"info_keys": list(info.keys())}
                    if isinstance(info, dict)
                    else {"info": repr(info)},
                )
                pool = {
                    "desired_temp": api.desired_temp,
                    "current_temp": api.current_temp,
                }
                temperature_history.append(
                    {
                        "time": datetime.datetime.now(tz=datetime.UTC).isoformat(),
                        "current_temp": pool["current_temp"],
                        "desired_temp": pool["desired_temp"],
                        "outside_temp": latest_outside_temp,
                    }
                )
                store.save_reading(
                    temperature_history[-1]["time"],
                    pool["current_temp"],
                    pool["desired_temp"],
                )
                metrics.API_LAST_SUCCESS.set(
                    datetime.datetime.now(tz=datetime.UTC).timestamp()
                )
                metrics.POOL_TEMPERATURE.set(pool["current_temp"])
                metrics.DESIRED_TEMPERATURE.set(pool["desired_temp"])

                APP.logger.info(
                    "current temp: %s, desired temp: %s",
                    pool["current_temp"],
                    pool["desired_temp"],
                )
                # Held during the write too, so that a newer request waits for
                # it and has the last word.
                with _override_lock:
                    if _override_state() != state:
                        APP.logger.info("a newer request takes over")
                        return
                    target = _setpoint(
                        pool["desired_temp"],
                        temp,
                        requested=request is not None
                        or pool["desired_temp"] == leftover,
                    )
                    if target is None:
                        return
                    # A retry must not take the setpoint an ended override left
                    # behind for a new turn of the dial.
                    state, temp = _override_state(), target
                    leftover = pool["desired_temp"]
                    if pool["desired_temp"] != float(target):
                        api.desired_temp = float(target)
                        APP.logger.info("set desired temp %s", target)
                    else:
                        APP.logger.info("not changing desired temp %s", target)
    except tenacity.RetryError as exception:
        metrics.API_FAILURES.inc()
        # RetryError only says that retries ran out. The cause is on the last
        # attempt, and without it a changed API looks like a flaky one.
        cause = exception.last_attempt.exception()
        # Balboa is down for under an hour several times a month. That fixes
        # itself, and an outage that does not is SpaApiUnreachable's to report.
        if not _is_transient(cause):
            sentry_sdk.capture_exception(cause)
        APP.logger.warning(
            "controlmyspa API failed after retries, trying again next control loop: %r",
            cause,
        )


def _override_state() -> tuple:
    """Return everything a request can change."""
    return (
        manual_override_endtime,
        manual_override_from_device,
        manual_override_temp,
        cold_mode,
    )


def _setpoint(current: float, automatic: float, *, requested: bool) -> float | None:
    """Return what to set the spa to, or None to leave it alone.

    An override asked for while Balboa was down still has its setpoint to
    deliver, which is repeated until the spa reports it.
    """
    if requested or not _override_pauses_control(current):
        return automatic
    if manual_override_temp is None:
        return None
    if current == manual_override_temp:
        _set_override(manual_override_endtime)
        return None
    return manual_override_temp


def _set_override(
    endtime: datetime.datetime,
    *,
    from_device: bool = False,
    temp: float | None = None,
) -> None:
    """Pause automatic control until `endtime`, also across a restart."""
    global manual_override_endtime, manual_override_from_device  # noqa: PLW0603
    global manual_override_temp  # noqa: PLW0603
    with _override_lock:
        if (endtime, from_device, temp) == _override_state()[:3]:
            return  # control() clears an override that is not there every cycle
        manual_override_endtime = endtime
        manual_override_from_device = from_device
        manual_override_temp = temp
        store.save_settings(
            {
                "override_until": endtime.isoformat(),
                "override_from_device": str(int(from_device)),
                "override_temp": "" if temp is None else str(temp),
            }
        )


def _clear_override() -> None:
    """Forget any timed override, so the next one is detected as a first one."""
    _set_override(_EPOCH)


def _set_cold_mode(*, on: bool) -> None:
    """Switch between the cold and the normal limits, also across a restart."""
    global cold_mode  # noqa: PLW0603
    with _override_lock:
        if on == cold_mode:
            return
        cold_mode = on
        store.save_settings({"cold_mode": str(int(on))})
        # Booked for the other limits, and a deferred plan would keep them.
        _set_schedule(set())
        calculate_schedule()


def _override_active() -> bool:
    """Whether any override is on, with or without an end time."""
    return cold_mode or manual_override_endtime > datetime.datetime.now(tz=datetime.UTC)


def _override_pauses_control(desired_temp: float) -> bool:
    """Whether automatic control is paused, advancing the override state.

    True means the caller must leave the spa alone. The end time is the single
    answer to "is control paused": the GUI banner, /status and
    spa_manual_override_seconds_remaining all read it, so it may not outlive
    the pause it describes.

    An override the spa's own controls started ends the moment the spa is back
    on an automatic setpoint, whoever put it there -- that is the gesture for
    "I am done", and holding the timer for the remaining hours would report a
    pause that is not happening. An override asked for through the web GUI or
    Telegram runs to its end time instead, because the temperature it asks for
    can be one this detection reads as automatic: /cold aims at TEMP_LOW + 0.5,
    and int() truncates that straight back to TEMP_LOW.
    """
    now = datetime.datetime.now(tz=datetime.UTC)
    # The limits of both modes: after a switch whose write failed, the spa still
    # reports a setpoint of the other one.
    automatic = (
        int(os.getenv("TEMP_HIGH", "0")),
        int(os.getenv("TEMP_LOW", "0")),
        COLD_HIGH,
        COLD_LOW,
    )
    set_by_hand = int(desired_temp) not in automatic

    if manual_override_endtime > now:
        if set_by_hand or not manual_override_from_device:
            APP.logger.info(
                "not changing the temperature until %s due to manual override",
                manual_override_endtime,
            )
            return True
        _clear_override()
        APP.logger.info("manual override ended: the spa is back on a setpoint")
        send_telegram(
            "\u2705 Manual override ended (spa back on an automatic setpoint)."
            " Resuming automatic temperature control."
        )
        return False

    if not set_by_hand:
        # Nothing to detect. An end time left over from an override that ran
        # out while the spa sat on a setpoint is cleared here, so the next
        # dial turn is a first detection rather than an expiry.
        _clear_override()
        return False

    if manual_override_endtime == _EPOCH:
        # somebody set a manual temperature through the pool controls
        # let's disable automatic control for 12h
        _set_override(now + datetime.timedelta(hours=12), from_device=True)
        APP.logger.info(
            "manual override detected, not changing the temperature until %s",
            manual_override_endtime,
        )
        tz = ZoneInfo("Europe/Helsinki")
        until = manual_override_endtime.astimezone(tz).strftime("%H:%M")
        send_telegram(
            f"\U0001f6c1 Manual override detected"
            f" (spa set to {desired_temp}\u00b0C)."
            f" Pausing automatic control until {until}."
        )
        return True

    # the manual override time expired -> reset the timer for the next one
    # and take control over the temperature
    _clear_override()
    send_telegram(
        "\u2705 Manual override expired. Resuming automatic temperature control."
    )
    return False


def _pause_control(hours: int, temp: float | None = None) -> None:
    """Pause automatic control for `hours`, replacing any other override."""
    _set_override(
        datetime.datetime.now(tz=datetime.UTC) + datetime.timedelta(hours=hours),
        temp=temp,
    )
    _set_cold_mode(on=False)


def _start_override(temp: float, hours: int) -> None:
    """Take manual control at `temp` for `hours`, pausing automatic control."""
    with _override_lock:
        _pause_control(hours, temp)
        request = _override_state()
    set_temp(temp, request=request)


def _start_cold_mode() -> None:
    """Keep the pool cold until disabled, replacing any other override."""
    with _override_lock:
        _clear_override()
        _set_cold_mode(on=True)
        request = _override_state()
    control(request=request)


def _end_override() -> None:
    """End any override and resume automatic control with the normal limits."""
    with _override_lock:
        _clear_override()
        _set_cold_mode(on=False)
        request = _override_state()
    control(request=request)


def _resume_command(via: str) -> None:
    """End any override."""
    _end_override()
    send_telegram(
        f"\u2705 Manual override disabled via {via}."
        " Resuming automatic temperature control."
    )


def _heat_command(via: str) -> None:
    """Heat for 12 hours."""
    temp = int(os.getenv("TEMP_HIGH", "0")) - 0.5
    _start_override(temp, 12)
    send_telegram(
        f"\U0001f525 Heat override enabled via {via} (target {temp}\u00b0C for 12h)"
    )


def _cold_command(via: str) -> None:
    """Keep the pool cold for 24 hours."""
    temp = int(os.getenv("TEMP_LOW", "0")) + 0.5
    _start_override(temp, 24)
    send_telegram(
        f"\u2744\ufe0f Cold override enabled via {via} (target {temp}\u00b0C for 24h)"
    )


def _cold_unlimited_command(via: str) -> None:
    """Keep the pool cold until disabled."""
    _start_cold_mode()
    send_telegram(
        f"\u2744\ufe0f Cold override enabled via {via}"
        f" ({COLD_LOW} to {COLD_HIGH}\u00b0C until disabled)"
    )


WEB_ACTIONS = {
    "disable": _resume_command,
    "heat": _heat_command,
    "cold": _cold_command,
    "cold_unlimited": _cold_unlimited_command,
}

TELEGRAM_COMMANDS = {
    "/heat": _heat_command,
    "/hot": _heat_command,
    "/cold": _cold_command,
    "/cold_unlimited": _cold_unlimited_command,
}


def require_auth(f):  # noqa: ANN001, ANN201
    """Require Authorization: Bearer <ADMIN_PASSWORD> on protected endpoints.

    If ADMIN_PASSWORD is not set, all requests pass through (no auth).
    """

    @functools.wraps(f)
    def decorated(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        password = os.getenv("ADMIN_PASSWORD")
        if not password:
            return f(*args, **kwargs)
        auth = flask.request.headers.get("Authorization", "")
        if not hmac.compare_digest(auth.encode(), f"Bearer {password}".encode()):
            return flask.jsonify({"error": "unauthorized"}), 401
        return f(*args, **kwargs)

    return decorated


@APP.route("/")
def status() -> flask.Response:
    """WebGUI to show current heating schedule and (cached) pool temperatures."""
    pool = recent_reading()
    # Estimate time to reach TEMP_HIGH based on average heating rate
    heat_estimate_minutes = None
    heat_estimate_time = None
    temp_high = _temp_high()
    if pool and pool["current_temp"] < temp_high:
        degrees_remaining = temp_high - pool["current_temp"]
        heat_estimate_minutes = int(degrees_remaining / _heating_rate() * 60)
        heat_estimate_time = datetime.datetime.now(
            ZoneInfo("Europe/Helsinki")
        ) + datetime.timedelta(minutes=heat_estimate_minutes)

    # Filter prices to future hours only for the template
    tz = ZoneInfo("Europe/Helsinki")
    now_local = datetime.datetime.now(tz)
    future_prices = [
        (k, v)
        for k, v in sorted(hourly_prices.items())
        if datetime.datetime.fromisoformat(k)
        >= now_local.replace(minute=0, second=0, microsecond=0)
    ]

    temp_min = _temp_min()
    predicted_deadline = None
    if pool:
        dh = predict_time_to_temp(temp_min, pool["current_temp"])
        if 0 < dh < thermal.MAX_PREDICTION_HOURS:
            predicted_deadline = datetime.datetime.now(
                ZoneInfo("Europe/Helsinki")
            ) + datetime.timedelta(hours=dh)

    nonce = os.urandom(16).hex()
    page = flask.render_template(
        "index.html",
        nonce=nonce,
        future_prices=future_prices,
        heating_schedule=heating_schedule,
        api=pool,
        manual_override_endtime=manual_override_endtime.astimezone(
            ZoneInfo("Europe/Helsinki")
        ),
        now=datetime.datetime.now(tz=datetime.UTC),
        temp_heat=int(os.getenv("TEMP_HIGH", "0")) - 0.5,
        heat_estimate_minutes=heat_estimate_minutes,
        heat_estimate_time=heat_estimate_time,
        temp_high=temp_high,
        temp_low=_temp_low(),
        cold_mode=cold_mode,
        cold_low=COLD_LOW,
        cold_high=COLD_HIGH,
        outside_temp=latest_outside_temp,
        auth_required=bool(os.getenv("ADMIN_PASSWORD")),
        temp_min=temp_min,
        predicted_deadline_str=predicted_deadline.strftime("%d.%m.%Y %H:%M")
        if predicted_deadline
        else None,
    )
    response = flask.make_response(page)
    # The page keeps the admin password: no other scripts, nowhere to send it,
    # and no page around it.
    response.headers["Content-Security-Policy"] = (
        f"default-src 'none'; script-src 'nonce-{nonce}';"
        " style-src 'unsafe-inline'; img-src 'self' data:; connect-src 'self';"
        " base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    )
    response.headers["X-Frame-Options"] = "DENY"
    return response


@APP.route("/api/override", methods=["POST"])
@require_auth
def api_override() -> flask.Response:
    """Toggle manual override on/off via the web GUI."""
    body = flask.request.get_json(silent=True) or {}
    action = WEB_ACTIONS.get(str(body.get("action")))
    if action:
        action("web")
    return flask.jsonify(
        {
            "override_active": _override_active(),
            "override_endtime": manual_override_endtime.isoformat(),
        }
    )


def _predict_future_temps() -> list[dict]:
    """Predict pool temperature for each future hour we have a price for.

    One forward pass: cool each hour, then add the heater's gain if that hour
    is booked, and record the result wherever a price interval starts.
    """
    tz = ZoneInfo("Europe/Helsinki")
    now_hour = datetime.datetime.now(tz).replace(minute=0, second=0, microsecond=0)
    temp_high = float(_temp_high())
    rate = _heating_rate()
    temp = (
        temperature_history[-1]["current_temp"]
        if temperature_history
        else DEFAULT_POOL_TEMP
    )

    predictions = []
    for step in range(FORECAST_HOURS + 1):
        step_dt = now_hour + datetime.timedelta(hours=step)
        outside = _outside_temp_at(step_dt)
        if step > 0 and temp > outside:
            temp -= cooling_k * (temp - outside)
        if step_dt.isoformat() in heating_schedule:
            temp = min(temp + rate, temp_high)
        if step_dt.isoformat() in hourly_prices:
            predictions.append(
                {
                    "time": step_dt.astimezone(datetime.UTC).isoformat(),
                    "temp": round(temp, 1),
                }
            )
    return predictions


@APP.route("/api/temperatures")
def api_temperatures() -> flask.Response:  # pylint: disable=too-many-locals
    """Return temperature history and future price schedule as JSON."""
    temp_high = _temp_high()
    temp_low = _temp_low()

    # Future schedule from prices
    future = []
    tz = ZoneInfo("Europe/Helsinki")
    for time_key, price in sorted(hourly_prices.items()):
        dt = datetime.datetime.fromisoformat(time_key)
        if dt < datetime.datetime.now(tz):
            continue
        future.append(
            {
                "time": dt.astimezone(datetime.UTC).isoformat(),
                "price": price,
                "heating": time_key in heating_schedule,
            }
        )

    temp_min = _temp_min()
    current_temp = (
        temperature_history[-1]["current_temp"] if temperature_history else None
    )
    predicted_deadline = None
    if current_temp is not None:
        deadline_hours = predict_time_to_temp(temp_min, current_temp)
        if 0 < deadline_hours < thermal.MAX_PREDICTION_HOURS:
            predicted_deadline = (
                datetime.datetime.now(tz=datetime.UTC)
                + datetime.timedelta(hours=deadline_hours)
            ).isoformat()

    # All prices (past + future) for chart overlay
    all_prices = [
        {
            "time": datetime.datetime.fromisoformat(k)
            .astimezone(datetime.UTC)
            .isoformat(),
            "price": v,
            "heating": k in heating_schedule,
        }
        for k, v in sorted(hourly_prices.items())
    ]

    # The outside line spans the same window as the readings, but from its own
    # table: a reading is missing whenever the spa was, the weather is not.
    now = datetime.datetime.now(tz=datetime.UTC)
    outside_since = (
        datetime.datetime.fromisoformat(temperature_history[0]["time"])
        if temperature_history
        else now - datetime.timedelta(hours=PRICE_MEMORY_HOURS)
    )

    return flask.jsonify(
        {
            "history": list(temperature_history),
            "outside_history": store.weather_between(outside_since, now),
            "future": future,
            "prices": all_prices,
            "temp_high": temp_high,
            "temp_low": temp_low,
            "temp_min": temp_min,
            "outside_temp": latest_outside_temp,
            # Open-Meteo's keys are UTC without an offset; the browser would
            # read them as local time, so they go out with one like the rest.
            "weather_forecast": [
                {
                    "time": datetime.datetime.fromisoformat(t)
                    .replace(tzinfo=datetime.UTC)
                    .isoformat(),
                    "temp": v,
                }
                for t, v in sorted(weather_forecast.items())
            ],
            "cooling_k": cooling_k,
            "heating_rate": _heating_rate(),
            "predicted_deadline": predicted_deadline,
            "predicted_temps": _predict_future_temps(),
        }
    )


MAX_HISTORY_ROWS = 50000


@APP.route("/api/history")
def api_history() -> flask.Response:
    """Return stored readings and prices for a time range, straight from SQLite.

    /api/temperatures only serves the in-memory window (a few days). This
    endpoint reaches the full tables, so past scheduling decisions can be
    replayed against the prices that were actually paid.
    """
    if not store.enabled:
        return flask.jsonify({"error": "sqlite disabled"}), 503

    now = datetime.datetime.now(tz=datetime.UTC)
    args = flask.request.args
    try:
        start = _parse_utc(args.get("from"), now - datetime.timedelta(days=7))
        end = _parse_utc(args.get("to"), now)
        limit = int(args.get("limit", MAX_HISTORY_ROWS))
    except ValueError, OverflowError:
        return flask.jsonify(
            {"error": "from/to must be ISO timestamps, limit a number"}
        ), 400
    if not history_lock.acquire(blocking=False):  # pylint: disable=consider-using-with
        return flask.jsonify({"error": "busy, try again"}), 503
    try:
        response = flask.jsonify(
            {
                "from": start.isoformat(),
                "to": end.isoformat(),
                "readings": store.readings_between(
                    start, end, max(1, min(limit, MAX_HISTORY_ROWS))
                ),
                "prices": store.prices_between(start, end),
                "weather": store.weather_between(start, end),
            }
        )
    except BaseException:
        history_lock.release()
        raise
    # The answer is in memory until the client has read it. Not call_on_close():
    # Werkzeug skips it when the connection is reset.
    weakref.finalize(response, history_lock.release)
    return response


def _parse_utc(text: str | None, default: datetime.datetime) -> datetime.datetime:
    """Parse a timestamp, taken as UTC without an offset, into UTC."""
    if not text:
        return default
    time = datetime.datetime.fromisoformat(text)
    if time.tzinfo is None:
        time = time.replace(tzinfo=datetime.UTC)
    return time.astimezone(datetime.UTC)


def _within_memory(key: str, now: datetime.datetime) -> bool:
    """Return whether a price key is a future hour, tolerating a bad key.

    hourly_prices keys are normally offset-aware ISO strings, but a stray
    offset-naive or unparsable key must not take down the whole /metrics
    response. Same defense as pricing.within_memory() and storage._as_aware()
    apply to this same key space.
    """
    try:
        price_time = datetime.datetime.fromisoformat(key)
    except ValueError:
        APP.logger.warning("ignoring price with unparsable timestamp %r", key)
        return False
    if price_time.tzinfo is None:
        price_time = price_time.replace(tzinfo=datetime.UTC)
    return price_time >= now


def _refresh_gauges() -> None:
    """Fill the derived gauges from current state, at scrape time.

    Each gauge is filled on its own. One bad derived value (an unparsable
    price key, say) must not turn the whole /metrics response into a 500 --
    Prometheus would read that as the target being down and lose every metric
    family -- and it must not leave the gauges after it frozen at their last
    value either. A frozen gauge is the worse of the two: a missing one is
    visibly missing, while a stale one reads as live. That is how a positive
    spa_manual_override_seconds_remaining would keep SpaOverrideLeftOn firing
    long after the override ended.

    A source returning None leaves its gauge alone, which is how an outside
    temperature that has never been fetched stays unset.
    """
    now = datetime.datetime.now(tz=datetime.UTC)
    current_hour = now.astimezone(ZoneInfo("Europe/Helsinki")).replace(
        minute=0, second=0, microsecond=0
    )
    sources = (
        ("cooling_k", metrics.COOLING_K, lambda: cooling_k),
        ("heating_rate", metrics.HEATING_RATE, _heating_rate),
        (
            "price_hours_known",
            metrics.PRICE_HOURS_KNOWN,
            lambda: sum(1 for key in hourly_prices if _within_memory(key, now)),
        ),
        (
            "override_remaining",
            metrics.OVERRIDE_REMAINING,
            lambda: max((manual_override_endtime - now).total_seconds(), 0),
        ),
        ("cold_mode", metrics.COLD_MODE, lambda: int(cold_mode)),
        (
            "heating_scheduled",
            metrics.HEATING_SCHEDULED,
            lambda: int(current_hour.isoformat() in heating_schedule),
        ),
        (
            "outside_temperature",
            metrics.OUTSIDE_TEMPERATURE,
            lambda: latest_outside_temp,
        ),
    )
    for name, gauge, source in sources:
        try:
            value = source()
        except Exception:  # pylint: disable=broad-exception-caught
            # Deliberately broad: see the docstring. Whatever one derived
            # value does, the others are still current.
            APP.logger.exception("failed to refresh the %s gauge", name)
            continue
        if value is not None:
            gauge.set(value)


@APP.route("/metrics")
def metrics_endpoint() -> flask.Response:
    """Expose Prometheus metrics for the ServiceMonitor to scrape.

    Unauthenticated, like `/`. It exposes water temperature, price counts and
    the measured constants, none of which are secret.
    """
    _refresh_gauges()
    payload, content_type = metrics.render()
    return flask.Response(payload, mimetype=content_type)


@APP.route("/telegram", methods=["POST"])
def telegram_webhook() -> flask.Response:
    """Handle incoming Telegram bot messages."""
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    secret = flask.request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if not token or not hmac.compare_digest(
        secret.encode(), webhook_secret(token).encode()
    ):
        flask.abort(404)

    data = flask.request.get_json(silent=True) or {}
    update_id = data.get("update_id")
    if update_id is not None and update_id in recent_updates:
        return flask.jsonify({"ok": True})
    recent_updates.append(update_id)
    message = data.get("message", {})
    chat_id = str(message.get("chat", {}).get("id", ""))
    text = message.get("text", "").strip()

    if chat_id not in get_allowed_chat_ids():
        return flask.jsonify({"ok": True})

    if text == "/status":
        _handle_telegram_status(chat_id)
    elif text == "/schedule":
        _handle_telegram_schedule(chat_id)
    elif text == "/disable":
        _resume_command("Telegram")
    elif text in TELEGRAM_COMMANDS:
        TELEGRAM_COMMANDS[text]("Telegram")
    else:
        send_telegram(
            "Available commands:\n"
            "/status - Current temperature and status\n"
            "/disable - Resume automatic control\n"
            "/hot - Heat to TEMP_HIGH-0.5 for 12h\n"
            "/cold - Cool to TEMP_LOW for 24h\n"
            f"/cold_unlimited - Keep at {COLD_LOW} to {COLD_HIGH} until disabled\n"
            "/schedule - Show heating schedule",
            chat_id=chat_id,
        )

    return flask.jsonify({"ok": True})


def _handle_telegram_status(chat_id: str) -> None:
    """Handle /status command."""
    pool = recent_reading()
    temp_high = _temp_high()
    override_active = manual_override_endtime > datetime.datetime.now(tz=datetime.UTC)

    if pool:
        lines = [
            f"\U0001f321 Current: {pool['current_temp']}\u00b0C",
            f"\U0001f3af Desired: {pool['desired_temp']}\u00b0C",
            f"\u2b06\ufe0f TEMP_HIGH: {temp_high}\u00b0C",
        ]
        if pool["current_temp"] < temp_high:
            remaining = temp_high - pool["current_temp"]
            minutes = int(remaining / _heating_rate() * 60)
            lines.append(f"\u23f1 Est. heating time: {format_duration(minutes)}")
        if cold_mode:
            lines.append(
                f"\u2744\ufe0f Cold override: {COLD_LOW} to {COLD_HIGH}\u00b0C"
                f" until disabled"
            )
        if override_active:
            tz = ZoneInfo("Europe/Helsinki")
            lines.append(
                f"\u26a0\ufe0f Manual override until"
                f" {manual_override_endtime.astimezone(tz).strftime('%H:%M')}"
            )
        temp_min = _temp_min()
        dh = predict_time_to_temp(temp_min, pool["current_temp"])
        if 0 < dh < thermal.MAX_PREDICTION_HOURS:
            deadline = datetime.datetime.now(
                ZoneInfo("Europe/Helsinki")
            ) + datetime.timedelta(hours=dh)
            lines.append(
                f"\u23f0 Reaches {temp_min}\u00b0C at ~{deadline.strftime('%H:%M')}"
            )
        send_telegram("\n".join(lines), chat_id=chat_id)
    else:
        send_telegram("\u274c No pool data available", chat_id=chat_id)


def _handle_telegram_schedule(chat_id: str) -> None:
    """Handle /schedule command — show prices with heating hours marked."""
    if not hourly_prices:
        send_telegram("\u274c No price data available", chat_id=chat_id)
        return

    tz = ZoneInfo("Europe/Helsinki")
    now_local = datetime.datetime.now(tz)
    lines = ["\U0001f4cb Electricity prices (c/kWh):"]
    for time_key in sorted(hourly_prices):
        dt = datetime.datetime.fromisoformat(time_key)
        if dt < now_local:
            continue
        price_cents = hourly_prices[time_key] * 100
        heating = time_key in heating_schedule
        marker = "\U0001f525" if heating else "  "
        lines.append(f"{dt.strftime('%H:%M')} {marker} {price_cents:.1f}c")
    send_telegram("\n".join(lines), chat_id=chat_id)


class RequestHandler(WSGIRequestHandler):
    """Drop a connection that stalls while reading or writing."""

    timeout = 60

    def version_string(self) -> str:
        """Keep the exact Werkzeug and Python version out of the Server header."""
        return "controlmyspa"


def serve() -> None:
    """Serve requests until the process ends."""
    APP.run(
        host="0.0.0.0",  # noqa: S104
        port=int(os.environ.get("PORT", "8080")),
        request_handler=RequestHandler,
        # Serve one request without blocking the next, so a slow client cannot
        # hold up the Prometheus scrape. Shared state is guarded by its locks.
        threaded=True,
    )


if __name__ == "__main__":
    load_dotenv()
    sentry_sdk.init(
        os.environ.get("SENTRY_URL"),
        **sentry_options(),
    )
    initialize()
    APP.wsgi_app = ProxyFix(APP.wsgi_app, x_for=1, x_proto=1, x_host=1, x_port=1)
    APP.logger.setLevel("DEBUG")
    serve()
