# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What This Project Does

Nordpool electricity-price-based temperature control for Balboa ControlMySpa hot tubs/spas. Fetches spot prices directly from [spot-hinta.fi](https://spot-hinta.fi) and heats the spa during the cheapest hours (TEMP_HIGH), cooling during expensive hours (TEMP_LOW).

## Architecture

Flask app in `app.py`, with the pure logic split out:
- `scheduling.py` — the policy: which hours to heat. `plan(prices, history, now, policy, booked)` returns a `Plan` (the hours plus the reason, deadline and budget behind them). Takes the moment to plan for as an argument, so stored history can be replayed through it
- `thermal.py` — the physics: cooling-constant and heating-rate measurement, and temperature/time predictions. No globals, no clock, no env; the caller passes history, constants and an `outside_at(hours)` callable
- `pricing.py` — spot price fetching, hourly aggregation with margins, the in-memory retention window, and cheapest-first ordering
- `storage.py` — the SQLite tables. A `Store` owns its connection and lock; a store with no path is disabled and every method is a no-op, which is how local dev runs without `/data`. Nothing outside this module touches SQLite
- `app.py` — state, routes, the Telegram bot and the spa device I/O. It owns every mutable global and calls the modules above

Temperature, price and outside-temperature history are persisted to SQLite (optional, enabled when `SQLITE_PATH` directory exists). Outside temperature lives only in `weather_readings`, one row per UTC hour: readings no longer store it, and `Store` attaches it to each reading it returns (that hour's value, else the previous hour's, since the weather job is not aligned to the clock). Opening a database that still has `temperature_readings.outside_temp` moves those values into `weather_readings` as hourly averages, never replacing an hour already fetched, then drops the column in the same transaction; on any failure it rolls back and keeps the column. Other state is in-memory:
- `hourly_prices` — dict of ISO datetime → price (EUR/kWh) fetched from spot-hinta.fi. Fetched prices are merged over remembered ones and pruned to the last `PRICE_MEMORY_HOURS` (168h / 7 days) so past hours stay on the chart; the `price_history` SQLite table keeps every price forever (source of truth, backfilled into memory on startup) for retroactive evaluation of the scheduling algorithm
- `heating_schedule` — set of ISO datetime keys for hours to heat (determined by cooling model). Kept in the SQLite `settings` table, because `control()` runs at startup before the first plan; change it only through `_set_schedule()`
- `cooling_k` — estimated cooling constant (Newton's law), updated from temperature history
- `heating_rate` — estimated °C/h, measured from uncapped heating stretches (clamped to 0.8-3.0, default 1.6 until 3 stretches are seen); `HEATING_RATE` overrides it
- `temperature_history` — in-memory ring buffer of temp readings (`collections.deque(maxlen=700)`, about a week at 4 readings/hour); each entry records `current_temp`, `desired_temp`, and `outside_temp`. SQLite is the source of truth; on startup the deque is refilled to capacity with the newest rows. It has to be that deep: the estimators need ~5 cooling periods and 3 heating stretches, which 48h of data does not contain, so a shorter backfill leaves every restart on the default constants for days.
- `manual_override_endtime` — datetime for manual override expiry, and `manual_override_from_device` recording where the override came from (see Manual Override Logic). The end time is the only answer to "is control paused": the GUI banner, Telegram `/status` and `spa_manual_override_seconds_remaining` all read it, so it must never outlive the pause it describes
- `latest_outside_temp` — most recent outside air temperature (°C), refreshed hourly

Background jobs via APScheduler:
- `update_prices()` (every 15 min) — fetches spot prices from spot-hinta.fi, averages them to hours and persists them. It does *not* plan: a price outage must not freeze the thermal estimates or stop re-planning
- `calculate_schedule()` (every 15 min, first run 60s after startup so a reading exists) — estimates cooling/heating rates, predicts when the pool hits TEMP_MIN, picks the cheapest hours before that deadline (HEATING_HOURS per 14:00-14:00 window, charged per quarter-hour actually heated; a pool that needs more may also use hours within PRICE_TOLERANCE of the window's HEATING_HOURS-th cheapest price, once the window's prices are complete). A running hour may still be dropped when the pool no longer needs it or can wait for a cheaper one. Books nothing before the first reading, nothing while within TEMP_DEADBAND of TEMP_HIGH, and nothing while TEMP_MIN is further away than the last known price hour — spot-hinta publishes tomorrow at ~14:00, so waiting is how the cheap hours get seen at all. Blocks are sized from the pool temperature predicted *at the hour they start*, not the current one. Already-booked hours survive a deferral so a block that is about to start is never cancelled.
- `control()` (every 15 min) — sets spa temperature via ControlMySpa API based on current hour's `heating_schedule` membership
- `update_weather()` (hourly) — fetches outside air temperature from Open-Meteo for the configured location (default 20900 Turku). Used by the cooling model to predict heat loss rate. Each fetch also re-saves the past `WEATHER_PAST_HOURS` (14 days) into the `weather_readings` table, independent of any spa reading, so a gap shorter than that fills itself on the next success. It must be `past_hours`: Open-Meteo ignores `past_days` once `forecast_hours` is set. `weather_forecast` keeps only the current hour onward.

## Routes

- `GET /` — Web GUI with temp graph, pool status, override toggle, schedule grid
- `GET /api/temperatures` — JSON: temperature history (incl. `outside_temp` per entry), `outside_history` from the weather table over the same window (the chart's outside line; empty without SQLite), latest `outside_temp`, the measured `cooling_k` and `heating_rate`, + future price schedule with `heating` flag
- `POST /api/override` — JSON body `{"action": "enable"|"disable"|"heat"|"cold"|"cold_unlimited"}`
- `GET /api/history?from=&to=&limit=` — JSON: readings, prices and hourly weather read straight from SQLite (not the memory window), for retroactive evaluation. 503 when SQLite is disabled
- `POST /telegram` — Telegram bot webhook (commands: /status, /override, /heat, /cold, /cold_unlimited, /schedule). Telegram proves itself with the `X-Telegram-Bot-Api-Secret-Token` header, a hash of the bot token. The token itself belongs in no URL of ours, and `_before_send()` takes both out of what goes to Sentry, because Telegram's own API has the token in every URL

## Environment Variables

```
CONTROLMYSPA_USER    # Balboa account email
CONTROLMYSPA_PASS    # Balboa account password
TEMP_HIGH=37         # Temperature during cheap hours
TEMP_LOW=27          # Temperature during expensive hours
TEMP_OVERRIDE=0      # If non-zero, overrides all logic with this temp
TEMP_MIN=34          # Minimum pool temperature — system heats to prevent dropping below this
HEATING_HOURS=4      # Base heating budget per 14:00-14:00 window
PRICE_TOLERANCE=0.10 # Needed hours this fraction above the HEATING_HOURS-th cheapest are allowed beyond the budget
HEATING_RATE         # Optional override for the measured heating rate (°C/h)
TEMP_DEADBAND=1.0    # Don't book heating while within this many °C of TEMP_HIGH
WEATHER_LAT=60.45    # Latitude for outside-temperature lookup (default: 20900 Turku)
WEATHER_LON=22.27    # Longitude for outside-temperature lookup (default: 20900 Turku)
SQLITE_PATH=/data/temperatures.db  # Path to SQLite DB for persistent temp history (disabled if dir missing)
ADMIN_PASSWORD       # Optional password protecting write endpoints (POST /api/override)
PORT=8080            # Web server port
SENTRY_URL           # Optional Sentry DSN for error tracking
TELEGRAM_BOT_TOKEN   # Optional Telegram bot token for stale temp alerts
TELEGRAM_CHAT_ID     # Optional Telegram chat ID(s), comma-separated for multiple users
TELEGRAM_WEBHOOK_URL # Optional base URL for Telegram webhook registration (e.g. https://poreallas.aukia.com)
```

## Development Workflow

- **Test-driven development**: Write tests first, then implement. Always run tests after every change.
- **Always format before committing**: CI checks both `ruff check` AND `ruff format --check` — formatting violations fail the build.
- **Always verify**: Run `uvx nox -s ruff pylint tests` before considering any change complete.
- **New module? Add it to the Dockerfile.** The image copies named files, not the whole tree. `test_dockerfile.py` fails if an imported module is missing, and `nox -s docker` builds the image and runs it — CI runs both, and the deploy waits on them.

## Development Commands

```bash
# Install dependencies
uv sync

# Run all checks (default: ruff, pylint, tests, alerts, docker)
uvx nox

# Run specific sessions
uvx nox -s ruff
uvx nox -s tests
uvx nox -s pylint

# Run a single test
pytest tests/test_app.py -v -k "test_name"

# Run tests with coverage
pytest --cov=app --cov-report=term

# Format code
ruff format .
```

## Code Style

- ruff with `select = ["ALL"]` — very strict. See `pyproject.toml` for ignores.
- ruff format (Black-compatible), 88 char line length, double quotes.
- Target: Python 3.14.

## Testing

`test_scheduling.py` and `test_storage.py` cover the policy and the database directly: no Flask app, no globals, no clock patching. Scheduling cases are planned for fixed instants; storage cases run against a real SQLite file in `tmp_path`.

Tests in `test_app.py` mock `controlmyspa.ControlMySpa` and `requests.get` to avoid external API calls. Global state is reset between tests via an autouse fixture.

Because every spa test mocks `ControlMySpa`, a library pin missing the API the app drives passes the whole suite and then crash-loops in the pod on the first control cycle. `TestClientContract` is the only test that inspects what is actually installed; extend it whenever `app.py` starts using a new member of the library.

The spa client is cached between cycles, so a test cannot simulate a changed reading by swapping `mock_api_class.return_value`; the app never sees the new object. Deliver it through `mock_api.refresh.side_effect`, which is how it arrives in production. The autouse fixture clears `_spa_api`.

`SpaSimulator` (bottom of `test_app.py`) runs the real `calculate_schedule()` + `control()` loop every simulated 15 minutes against a thermal model (Newton cooling, `heating_rate` °C/h, readings quantised to the spa's 0.5°C sensor resolution). It patches `app.datetime` with a controllable clock — patching only app's namespace, not the global `datetime` module — and reproduces spot-hinta.fi's publication schedule (tomorrow's prices appear at 14:00), which is what surfaces re-planning bugs that static single-call tests cannot. `sim.cheapest_possible_cost()` gives the brute-force optimum for the hours actually consumed, so tests can assert on cost, not just on which hours were picked. The two defects it originally pinned as `xfail` (daytime top-offs, setpoint cycling from 0.5°C sensor ticks) are fixed; the tests now assert the cost stays within 10% of the brute-force optimum and that a day needs at most 3 setpoint starts.

## Monitoring and Deployment

- **Alerting must live outside the process it watches.** Messages this app sends itself, like the startup notice, need the app running, so none of them fire when it dies, which is the failure mode that matters most. Spa alerting therefore lives in Prometheus and Alertmanager (see Alerting below and `docs/plans/2026-08-22-prometheus-telegram-alerting.md`). Do not add alerting heuristics back into the app.
- **Alert rules live in `deploy/prometheusrule.yaml` and are unit-tested.** `monitoring/prometheusrule_test.yaml` replays synthetic series through them with promtool (`uvx nox -s alerts`, Docker required); the deploy waits on it. Every pod restart starts a new series, so a rule over `changes()` or `absent()` needs a restart case. `init_db()` seeds `spa_api_last_success_timestamp_seconds` from the newest SQLite reading, so `SpaApiUnreachable` survives a restart.
- **A build that succeeds proves nothing — run the image.** `nox -s docker` builds it *and* starts it, and the deploy job waits on that. An image that cannot start otherwise shows up only as a rollout timing out two minutes later.
- **New module? Check the Dockerfile.** It copies named files, not the tree. `test_dockerfile.py` fails when an imported module is missing.
- Treat a check you could not run (no Docker daemon, no credentials) as unverified, not as passing, and say so.

## External APIs

1. **spot-hinta.fi** (`https://api.spot-hinta.fi/Today` and `/DayForward`): Returns 15-min interval Nordpool spot prices with tax for Finland. `update_prices()` fetches both endpoints and averages to hours.
2. **ControlMySpa** (via `controlmyspa` package): Authenticates to `iot.controlmyspa.com`, reads/writes spa temperatures. Retries with exponential backoff (tenacity, up to 10 minutes). `_spa_client()` keeps one logged-in client and calls `refresh()` each cycle, because constructing one costs three sequential calls (login, `/spas/owned`, dashboard) and only the dashboard read carries anything new.
   - **The library is ours**: `arska/controlmyspa`, checked out at `~/dev/controlmyspa`. When the app needs something it does not expose, add it there and release it, rather than reaching for a private or working around it in `app.py`. `api._info` and `_get_info()` were the app's only private accesses; 4.2.0 replaced them with `info` and `refresh()`. Upstream lands first: a library change needs a release, then `pyproject.toml` and `uv lock --refresh-package controlmyspa`, before the app PR that depends on it can merge.
3. **Open-Meteo** (`https://api.open-meteo.com/v1/forecast`): Free, keyless weather API. `update_weather()` reads `current.temperature_2m` for WEATHER_LAT/WEATHER_LON. On failure the last value is kept.

## Alerting

Alerts about the spa live in Prometheus, not in the app: `deploy/prometheusrule.yaml` (pod health, `SpaApiUnreachable`, `SpaReadingFrozen`, `SpaTooCold`, `SpaPricesStale`, ...) evaluated against the gauges in `metrics.py`, delivered to Telegram by `deploy/alertmanagerconfig.yaml`, unit-tested with promtool in `monitoring/prometheusrule_test.yaml`. The in-app `check_stale_temperature()` heuristic was removed on 2026-09-15: it ran on the success path of `set_temp()`, so the week in which every read failed never reached it.

Balboa is down for under an hour several times a month, so neither channel reports that. `SpaApiUnreachable` waits six hours, and `set_temp()` sends an exhausted retry to Sentry only when the cause will not fix itself (a 4xx, a response of the wrong shape). Timeouts, connection errors, 5xx and `SpaOfflineError` go to the log and `spa_api_failures_total` only.

spot-hinta.fi follows the same rule in `pricing.fetch_entries()`: a 429, a 5xx, a timeout or a connection error is logged as a warning, because the next fetch is 15 minutes away and `SpaPricesStale` reports an outage that lasts. Any other 4xx or an unparsable body is logged as an error, which Sentry turns into an event. That needs `LoggingIntegration(event_level=...)` in `sentry_options()`: sentry-sdk 3 neither enables it nor turns records into events by default. `test_sentry.py` checks what reaches the transport.

## Manual Override Logic

`_override_pauses_control()` owns the whole state machine; `set_temp()` just asks it whether to leave the spa alone. Two kinds of override, told apart by `manual_override_from_device`, because they end differently:

- **Detected** — the spa's desired temp is neither TEMP_HIGH nor TEMP_LOW, nor a limit of the cold override (a failed write leaves the other mode's setpoint behind), so somebody turned the dial. Pauses automatic control for 12 hours, *and ends the moment the spa is back on an automatic setpoint*, whoever put it there. Holding the timer for the remaining hours would report a pause that is not happening, which is what `SpaOverrideLeftOn` pages on.
- **Requested** — `/api/override`, `/heat`, `/cold`, Telegram. Runs to its end time regardless of what the spa reports, because the temperature it asks for can be one the detection reads as automatic: `/cold` aims at `TEMP_LOW + 0.5` and `int()` truncates that straight back to TEMP_LOW.

The end time and its origin are kept in the SQLite `settings` table. Change them only through `_set_override()`, or a restart brings back the old ones. A passed end time is loaded too, because the setpoint it left behind would otherwise be a fresh detection.

`cold_mode` is the cold override without an end time, kept in the same table. It does not pause control: it replaces the limits (`_temp_high()`, `_temp_low()`, `_temp_min()`) with 15 and 10, so read the limits through those and not from the environment. A requested override replaces it, a detected one only pauses it. `spa_cold_mode` silences `SpaTooCold`.

`manual_override_temp` is the setpoint a requested override still has to deliver. `control()` repeats it until the spa reports it, because a request made while Balboa is down would otherwise pause control and set nothing. After that the dial is free. `set_temp()` writes under `_override_lock` and gives up when the override state changed since it was called: the newer request writes for itself.

Telegram delivers an update again when the answer takes too long, so `recent_updates` drops repeats. Its URLs have the bot token: log a failed call without the exception, as `_call_telegram()` does.

An end time in the past is cleared as soon as it is seen, so the next dial turn is a fresh detection with its full 12 hours rather than landing in the expiry branch.
