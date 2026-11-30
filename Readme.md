# Controlmyspa Nordpool

Nordpool electricity-price-based temperature control for [Balboa ControlMySpa](https://github.com/arska/controlmyspa) hot tubs. Fetches spot prices directly from [spot-hinta.fi](https://spot-hinta.fi) and heats the spa during the cheapest hours, lowering the temperature during expensive hours.

## Features

- **Physics-based heating** — estimates cooling *and* heating rates from temperature history (Newton's law), predicts when the pool will drop below `TEMP_MIN`, and schedules heating during the cheapest hours before that deadline. Blocks are sized from the temperature the pool will have when heating starts, and booking waits while cheaper hours may still publish (spot-hinta releases tomorrow at ~14:00)
- **Direct Nordpool pricing** — fetches spot prices from [spot-hinta.fi](https://spot-hinta.fi) (free, no API key), selects cheapest hours within the predicted deadline
- **Web GUI** — temperature graph with predicted future temps, price overlay, TEMP_MIN threshold, schedule grid, manual override controls
- **Telegram bot** — remote status checks with predicted deadline, override toggle, heat/cold commands, price schedule
- **Outside temperature tracking** — hourly weather data from [Open-Meteo](https://open-meteo.com) (free, no API key), used by the cooling model to predict heat loss
- **Persistent history** — temperature readings and hourly electricity prices stored in SQLite, surviving restarts. Prices are kept indefinitely so past scheduling decisions can be evaluated retroactively; the last 7 days are held in memory for the chart
- **Stale temperature alerts** — Telegram notifications when the pool moves far less than the thermal model expects (gateway may be offline), judged within a single heating mode so a quiet night isn't mistaken for a fault

## Usage

Clone this repo or pull the Docker image:

```bash
docker run -p 8080:8080 ghcr.io/arska/controlmyspa-porssari
```

The web GUI is available at http://127.0.0.1:8080/.

## Configuration

Configure using environment variables. For local development, put them in a `.env` file.

### Required

| Variable | Description |
|----------|-------------|
| `CONTROLMYSPA_USER` | Balboa account email |
| `CONTROLMYSPA_PASS` | Balboa account password |
| `TEMP_HIGH` | Temperature (°C) during cheap hours (e.g. `37`) |
| `TEMP_LOW` | Temperature (°C) during expensive hours (e.g. `27`) |

### Optional

| Variable | Default | Description |
|----------|---------|-------------|
| `TEMP_OVERRIDE` | `0` | If non-zero, overrides all price logic with this temperature |
| `TEMP_MIN` | `34` | Minimum pool temperature — system heats to prevent dropping below this |
| `HEATING_HOURS` | `4` | Base heating budget per 14:00-14:00 window, counted in quarter-hours actually heated. `0` disables price-based heating |
| `PRICE_TOLERANCE` | `0.10` | A pool that needs more than `HEATING_HOURS` may also heat in hours up to this fraction above the window's `HEATING_HOURS`-th cheapest price |
| `HEATING_RATE` | measured | Heating rate in °C/h. Measured from history by default (clamped to 0.8-3.0, falling back to 1.6); set this to pin it |
| `TEMP_DEADBAND` | `1.0` | Don't book heating while the pool is within this many °C of `TEMP_HIGH`. The spa reports in 0.5°C steps, so without it every step down books an hour |
| `PRICE_INTERVAL` | `60` | Price aggregation interval in minutes (`15` or `60`) |
| `WEATHER_LAT` | `60.45` | Latitude for weather lookup (default: Turku) |
| `WEATHER_LON` | `22.27` | Longitude for weather lookup (default: Turku) |
| `SQLITE_PATH` | `/data/temperatures.db` | Path to SQLite DB for persistent temperature and price history. SQLite is disabled if the parent directory doesn't exist, so local dev works without creating `/data/` |
| `PORT` | `8080` | Web server port |
| `SENTRY_URL` | | Sentry DSN for error tracking |
| `TELEGRAM_BOT_TOKEN` | | Telegram bot token for notifications and commands |
| `TELEGRAM_CHAT_ID` | | Telegram chat ID(s), comma-separated for multiple users |
| `TELEGRAM_WEBHOOK_URL` | | Base URL for Telegram webhook (e.g. `https://poreallas.aukia.com`) |
| `ADMIN_PASSWORD` | | Password for write endpoints. If set, override actions require `Authorization: Bearer <password>` |

## Manual override

The system detects manual temperature changes made via the physical spa controls or the ControlMySpa app. If the spa's desired temperature doesn't match `TEMP_HIGH` or `TEMP_LOW`, automatic control is paused for 12 hours.

This is useful for pre-heating before guests: set the spa to 36.5°C (neither `TEMP_HIGH=37` nor `TEMP_LOW=27`) via the app, and automatic control pauses.

Override can also be toggled via the web GUI or Telegram bot (`/override`, `/heat`, `/cold`, `/cold_unlimited`). Automatic control resumes when the timeout expires or the override is disabled. Overrides and their end times are kept in SQLite, so they survive a restart.

For days without use, `/cold_unlimited` keeps the pool between 10 and 15°C until it is disabled. It still heats in the cheapest hours, and starting another override ends it. The `SpaTooCold` alert is silent while it is on and for three days after.

**Note:** If the spa temperature doesn't match `TEMP_HIGH` or `TEMP_LOW` at startup, override detection triggers immediately with a 12h delay.

## Telegram bot

If `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` are set, the bot responds to:

| Command | Description |
|---------|-------------|
| `/status` | Current and desired temperature, heating estimate |
| `/override` | Toggle manual override on/off |
| `/heat` / `/hot` | Heat to TEMP_HIGH-0.5°C for 12h |
| `/cold` | Cool to TEMP_LOW+0.5°C for 24h |
| `/cold_unlimited` | Keep between 10 and 15°C until disabled |
| `/schedule` | Show hourly electricity prices with heating hours marked |

The bot also sends alerts for stale temperature readings and manual override events.

## Deployment (Kubernetes / GitOps)

Kubernetes manifests are in `deploy/`. Secrets are encrypted with [SOPS](https://github.com/getsops/sops) + [age](https://github.com/FiloSottile/age). A PVC provides persistent storage for the SQLite database.

### Editing secrets

```bash
SOPS_AGE_KEY_FILE=.sops-age-key.txt sops deploy/secret.yaml
```

### Setting up on a new machine

1. Get the age private key from a team member or your password manager
2. Save it to `.sops-age-key.txt` in the repo root (gitignored)
3. Verify: `SOPS_AGE_KEY_FILE=.sops-age-key.txt sops --decrypt deploy/secret.yaml`

### CI/CD

GitHub Actions deploys to OpenShift on push to `main`. Required GitHub secrets:

- `SOPS_AGE_KEY` — age private key for decrypting secrets
- `OPENSHIFT_TOKEN` — OpenShift service account token
- `OPENSHIFT_SERVER` — OpenShift API server URL

## History

An earlier version used [Pörssäri.fi](https://porssari.fi) for price-based scheduling decisions. Pörssäri provided a simple on/off schedule per hour, but didn't allow optimizing across midnight boundaries or adapting to the pool's actual thermal state. The current version fetches Nordpool spot prices directly via spot-hinta.fi and uses a physics-based cooling model to schedule heating optimally.

## References

- spot-hinta.fi API: https://api.spot-hinta.fi
- ControlMySpa Python module: https://github.com/arska/controlmyspa
- Open-Meteo weather API: https://open-meteo.com
- Pörssäri.fi (no longer used): https://porssari.fi
