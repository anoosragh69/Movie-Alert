# Movie-Alert

Get a **Telegram** ping the moment a specific **movie + theatre + date** opens
for booking on **District** or **BookMyShow**.

Runs as a long-lived poller on a **Linux VPS** (systemd), checking every **30
seconds** by default — no cron, no 10-minute gap. It stops automatically after
sending the first alert.

## How it works

1. `poller.py --loop` checks the target continuously at a configurable interval.
2. On the first `closed -> open` transition it sends one Telegram message. By
   default it then exits, so the systemd service stops cleanly.
3. `state.json` persists the last-seen state, so restarts don't send duplicate
   alerts.

## VPS install (systemd)

Requirements: a Linux VPS with `python3` and `python3-venv`.

```bash
git clone <your-repo-url> movie-alert
cd movie-alert
sudo bash deploy/install.sh
sudo nano /opt/movie-alert/.env    # add TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID
sudo systemctl start movie-alert
```

The installer copies the checkout to `/opt/movie-alert`, so the clone itself can
live anywhere (e.g. your home directory). Invoke the installer with `bash` even
if the executable bit was lost during checkout.

Follow the polling logs live:

```bash
sudo journalctl -u movie-alert -f
```

The installer copies the app to `/opt/movie-alert`, creates the `moviealert`
system user, installs dependencies into `/opt/movie-alert/.venv`, and
installs/enables `movie-alert.service`.

To change the movie, theatre, dates or detector, edit
`/opt/movie-alert/config.json`, then:

```bash
sudo systemctl restart movie-alert
```

Useful commands:

```bash
sudo systemctl status movie-alert
sudo systemctl stop movie-alert
sudo systemctl restart movie-alert
```

To run it in the foreground without systemd:

```bash
python3 poller.py --loop            # poll forever, 30s interval
python3 poller.py --loop --interval 15
python3 poller.py                   # one-shot check (legacy GitHub Actions mode)
```

## 1. Telegram bot

- Message **@BotFather** → `/newbot` → copy the **token**.
- Send your new bot any message, then open
  `https://api.telegram.org/bot<TOKEN>/getUpdates` and copy the `chat.id` —
  that's your **chat id**.
- Put both in `/opt/movie-alert/.env` (see `.env.example`).

## 2. Polling options

Environment variables go in `/opt/movie-alert/.env`; the matching config keys
go in `config.json`. Environment variables win.

| Env var | Config key | Default | Meaning |
|---|---|---|---|
| `POLL_INTERVAL_SECONDS` | `poll_interval_seconds` | `30` | Seconds between checks |
| `EXIT_AFTER_ALERT` | `exit_after_alert` | `1` / `true` | Stop after the first alert. Set `0` to keep watching (e.g. to alert for multiple dates) |
| `STARTUP_MESSAGE` | `startup_message` | `1` / `true` | Send a Telegram message whenever the watcher starts |
| `PROXY_URL` | — | unset | HTTP(S) proxy for an India egress |
| `SCRAPERAPI_KEY` | — | unset | ScraperAPI key for an India egress |

The poller also backs off (up to 5 minutes) while requests keep failing, and
logs each failed poll instead of crashing.

## 3. Configure `config.json`

Pick a `detector`. The page URL is built from `url_template` + `requested_date`.
After editing, reset `state.json` to `{"available": false}` (only needed if you
want to clear old state).

**`venue_date`** — a specific theatre opens for a specific date (most precise):
```json
{
  "detector": "venue_date",
  "movie": "The Odyssey (IMAX 2D)",
  "requested_date": "20260722",
  "venue_code": "INPR",
  "venue_label": "INOX: LUXE Phoenix Market City, Velachery",
  "url_template": "https://in.bookmyshow.com/movies/chennai/the-odyssey/buytickets/ET00480917/{date}"
}
```
Use `"venue_codes": ["PVPZ","INPR"]` to fire when *any* of several theatres open.

**`bms_date`** — a date opens at *any* theatre (date-dominance on the page):
```json
{ "detector": "bms_date", "requested_date": "20260722",
  "url_template": ".../buytickets/ET00480917/{date}", "min_references": 10 }
```

**`district_cinema_date`** — a District cinema opens sessions for one or more
dates (the current config). Uses `district_cinema_id`, `district_content_id` /
`district_movie_code`, and `requested_date` or `requested_dates`.

**Finding the values:** read `<city>/<slug>/<ETcode>/<date>` from the movie's
"Book tickets" URL. For `venue_code`, open a date where the theatre *is* open and
read its cinema link `.../cinemas/<city>/<venue-slug>/buytickets/<CODE>/<date>` —
the `<CODE>` (e.g. `PVPZ`, `INPR`) is the value.

## Geo-block (only if your VPS gets blocked)

BookMyShow serves India and blocks foreign/datacenter IPs. If your VPS is in
India, a direct request is enough. Otherwise set one of these in
`/opt/movie-alert/.env`:

- `PROXY_URL` — a standard HTTP(S) proxy in India, e.g.
  `http://user:pass@in-proxy-host:port`.
- `SCRAPERAPI_KEY` — routes through ScraperAPI with `country_code=in`.

District's API usually works from anywhere, but the same overrides apply.

## Legacy GitHub Actions mode

The old workflow is still in `.github/workflows/booking-watch.yml` and runs
`poller.py` once per invocation. It is no longer needed when using the VPS —
the systemd service replaces both GitHub Actions and the external cron trigger.

**Disable your cron-job.org trigger** (and any GitHub schedule) once the VPS
watcher is running, otherwise both will poll and you may get duplicate alerts.
Running `poller.py` without `--loop` keeps the one-shot behavior if you ever
want to keep the Actions setup.

## Files

| File | Purpose |
|------|---------|
| `poller.py` | Fetch, detect availability, send Telegram alerts; `--loop` mode for VPS |
| `config.json` | Your movie / date / theatre target |
| `.env.example` | Template for Telegram credentials and polling overrides |
| `deploy/install.sh` | One-time VPS installer (venv + systemd service) |
| `deploy/movie-alert.service` | systemd unit used by the installer |
| `requirements.txt` | Python deps (`requests`) |
| `state.json` | Tracks last-seen availability (auto-managed) |
| `.github/workflows/booking-watch.yml` | Legacy one-shot GitHub Actions runner |
