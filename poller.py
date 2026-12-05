#!/usr/bin/env python3
"""
Ticket-booking watcher.

Polls a URL (a BookMyShow / District showtimes page, or an internal API
request you grabbed from your browser's DevTools) and sends a Telegram
message the moment a given theatre appears with booking open.

State is tracked in state.json so you get alerted on the *transition*
to "available" instead of on every run.

Everything is driven by config.json (and/or environment variables), so
nothing site-specific is hardcoded -- if BookMyShow/District change their
markup you only edit config, not code.
"""

import argparse
import json
import os
import random
import re
import string
import sys
import time
import urllib.parse
from collections import Counter
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = Path(os.environ.get("CONFIG_PATH", ROOT / "config.json"))
STATE_PATH = Path(os.environ.get("STATE_PATH", ROOT / "state.json"))

# Look like a real Chrome on Windows -- BMS rejects obvious bots.
DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": (
        "text/html,application/xhtml+xml,application/xml;q=0.9,"
        "image/avif,image/webp,*/*;q=0.8"
    ),
    "Accept-Language": "en-IN,en-US;q=0.9,en;q=0.8",
    "Upgrade-Insecure-Requests": "1",
    "sec-ch-ua": '"Chromium";v="124", "Google Chrome";v="124", "Not-A.Brand";v="99"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "same-origin",
    "Sec-Fetch-User": "?1",
}


def load_json(path, default=None):
    if not path.exists():
        return default
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def save_json(path, data):
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)


def log(message):
    print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {message}", flush=True)


def as_bool(value, default=False):
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def normalize_date(value):
    """Accept 20261222 or 2026-12-22 and return 2026-12-22 (the API format)."""
    text = str(value)
    if re.fullmatch(r"\d{8}", text):
        return f"{text[:4]}-{text[4:6]}-{text[6:]}"
    return text


def pretty_date(value):
    text = normalize_date(value)
    match = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", text)
    if match:
        return f"{match.group(3)}-{match.group(2)}-{match.group(1)}"
    return text


def district_guest_token():
    """District's web client sends a random guest token on unauthenticated calls."""
    return (
        f"{int(time.time() * 1000)}_{random.randint(0, 10**18)}_"
        f"{''.join(random.choices(string.ascii_lowercase + string.digits, k=32))}"
    )


def district_headers():
    return {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "x-guest-token": district_guest_token(),
        "x-app-type": "ed_web",
        "x-client-id": "district-web",
        "x-app-version": "11.11.1",
        "Origin": "https://www.district.in",
        "Referer": "https://www.district.in/",
        "User-Agent": DEFAULT_HEADERS["User-Agent"],
    }


def load_config():
    cfg = load_json(CONFIG_PATH, default={}) or {}

    # Environment variables override the file (used by GitHub Actions secrets).
    env_map = {
        "TARGET_URL": "target_url",
        "THEATRE": "theatre",
        "MOVIE": "movie",
        "REQUESTED_DATE": "requested_date",
        "TELEGRAM_BOT_TOKEN": "telegram_bot_token",
        "TELEGRAM_CHAT_ID": "telegram_chat_id",
    }
    for env_key, cfg_key in env_map.items():
        if os.environ.get(env_key):
            cfg[cfg_key] = os.environ[env_key]

    if os.environ.get("HEADERS_JSON"):
        cfg["headers"] = json.loads(os.environ["HEADERS_JSON"])

    # The BMS date is embedded in the URL, so build the URL from the template
    # and the (possibly overridden) requested_date. Set REQUESTED_DATE=20260717
    # to point everything at the 17th for a live end-to-end test.
    if cfg.get("url_template") and cfg.get("requested_date"):
        cfg["target_url"] = cfg["url_template"].format(date=cfg["requested_date"])

    required = ["telegram_bot_token", "telegram_chat_id"]
    detector = cfg.get("detector")
    if detector == "district_cinema_date":
        required.append("district_cinema_id")
        if not (cfg.get("requested_date") or cfg.get("requested_dates")):
            sys.exit("district_cinema_date detector needs 'requested_date' or 'requested_dates'")
    elif detector in ("bms_date", "venue_date"):
        required += ["target_url", "requested_date"]
        if detector == "venue_date" and not (cfg.get("venue_code") or cfg.get("venue_codes")):
            sys.exit("venue_date detector needs 'venue_code' or 'venue_codes'")
    else:
        required += ["target_url", "theatre"]
    missing = [k for k in required if not cfg.get(k)]
    if missing:
        sys.exit(f"Missing required config: {', '.join(missing)}")
    return cfg


def send_telegram(token, chat_id, text):
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    resp = requests.post(
        url,
        json={"chat_id": chat_id, "text": text, "disable_web_page_preview": False},
        timeout=30,
    )
    resp.raise_for_status()


def fetch(cfg):
    """
    Fetch the target URL from an India egress when configured.

    BookMyShow blocks non-India / datacenter IPs (e.g. GitHub's US runners),
    so a plain request from CI gets a 403. Two ways to route through India:

    * SCRAPERAPI_KEY  -- routes via ScraperAPI with country_code=in and solves
                         anti-bot. Easiest for CI. Set it as a repo secret.
    * PROXY_URL       -- a standard http(s) proxy string, e.g.
                         "http://user:pass@in-proxy-host:port".

    With neither set, it makes a direct request with browser headers plus a
    cookie warm-up -- enough only when running from an India IP.
    """
    headers = dict(DEFAULT_HEADERS)
    headers.update(cfg.get("headers", {}))

    scraper_key = os.environ.get("SCRAPERAPI_KEY")
    if scraper_key:
        api_url = "https://api.scraperapi.com/?" + urllib.parse.urlencode(
            {"api_key": scraper_key, "country_code": "in", "url": cfg["target_url"]}
        )
        resp = requests.get(api_url, timeout=90)
        resp.raise_for_status()
        return resp.text

    proxy = os.environ.get("PROXY_URL")
    proxies = {"http": proxy, "https": proxy} if proxy else None

    session = requests.Session()
    session.headers.update(headers)

    # Warm-up: hit the homepage first to pick up cookies (helps soft bot checks).
    try:
        session.get("https://in.bookmyshow.com/", timeout=30, proxies=proxies)
    except requests.RequestException:
        pass

    resp = session.get(
        cfg["target_url"],
        timeout=30,
        proxies=proxies,
        headers={"Referer": "https://in.bookmyshow.com/explore/movies-chennai"},
    )
    resp.raise_for_status()
    return resp.text


def fetch_district(cfg, date):
    """
    Ask District's web API whether a cinema has sessions on a date.

    District's pages are client-rendered, so scraping HTML is useless. The
    web client instead calls this per-cinema sessions endpoint with a random
    guest token; an empty sessions list means the venue hasn't opened that
    date yet.
    """
    api_base = cfg.get("district_api_base", "https://api.edition.in").rstrip("/")
    url = f"{api_base}/gw/consumer/movies/v1/cinema/sessions"
    params = {
        "meta": "1",
        "reqData": "1",
        "cinemaId": str(cfg["district_cinema_id"]),
        "date": date,
    }
    headers = district_headers()
    proxy = os.environ.get("PROXY_URL")
    proxies = {"http": proxy, "https": proxy} if proxy else None

    resp = requests.get(url, params=params, headers=headers, timeout=30, proxies=proxies)
    if resp.status_code in (401, 403):
        # Guest tokens are throwaway; retry once with a fresh one.
        resp = requests.get(url, params=params, headers=district_headers(), timeout=30, proxies=proxies)

    scraper_key = os.environ.get("SCRAPERAPI_KEY")
    if not resp.ok and scraper_key:
        # Same India egress trick used for BookMyShow, forwarding our headers.
        target = f"{url}?{urllib.parse.urlencode(params)}"
        api_url = "https://api.scraperapi.com/?" + urllib.parse.urlencode(
            {
                "api_key": scraper_key,
                "country_code": "in",
                "keep_headers": "true",
                "url": target,
            }
        )
        resp = requests.get(api_url, headers=headers, timeout=90)

    resp.raise_for_status()
    return resp.json()


def is_available_district(data, cfg, date):
    """
    Booking is open for a District cinema when the sessions list has at least
    one session for the requested date. The session is restricted to the
    configured movie so other movies at the same cinema don't count.

    Matching by district_content_id is preferred because it covers every
    format/language of the movie; district_movie_code is the fallback.
    """
    sessions = (data.get("pageData") or {}).get("sessions") or []
    content_id = str(cfg.get("district_content_id") or "").strip()
    movie_code = str(cfg.get("district_movie_code") or "").strip().lower()

    movie_ids = set()
    if content_id:
        for movie in (data.get("meta") or {}).get("movies") or []:
            if str(movie.get("contentId")) == content_id:
                movie_ids.add(str(movie.get("id")))

    for session in sessions:
        if str(session.get("showDate")) != date:
            continue
        if content_id:
            if str(session.get("mid")) not in movie_ids:
                continue
        elif movie_code:
            code = str(session.get("fid") or session.get("mcd") or "").strip().lower()
            if code != movie_code:
                continue
        return True
    return False


def is_available_bms_date(page_text, cfg):
    """
    BookMyShow-specific detector for "a given date has opened for booking".

    BMS only renders showtimes for the date currently being displayed, and it
    silently falls back to the nearest available date when you request a date
    that hasn't opened yet. So the requested date (e.g. 20260720) sits at a
    low ~3 count (just the date-strip navigation) until it opens, at which
    point its showtimes render and it becomes the *dominant* date token.

    Rule: open when the requested date is the most-referenced date token on
    the page and it clears a small floor (well above strip-only noise).
    """
    requested = cfg["requested_date"]  # e.g. "20260720"
    floor = cfg.get("min_references", 10)

    tokens = re.findall(r"20\d{6}", page_text)
    if not tokens:
        return False

    counts = Counter(tokens)
    top_date, _ = counts.most_common(1)[0]
    requested_count = counts.get(requested, 0)

    return top_date == requested and requested_count >= floor


def is_available_venue_date(page_text, cfg):
    """
    Theatre-specific detector: is a given venue bookable on a given date?

    BMS renders a per-venue booking link like
        /cinemas/chennai/<slug>/buytickets/<venueCode>/<date>
    only when that venue has live shows for that exact date. Because the date
    is baked into the link, it can't be confused with the silent fallback
    (a fallback page carries /<code>/<fallbackDate>, not /<code>/<ourDate>).

    Set venue_code (one) or venue_codes (list). With a list, it's open when
    ANY of them is bookable for the date.
    """
    date = cfg["requested_date"]
    codes = cfg.get("venue_codes") or [cfg["venue_code"]]
    return any("/{}/{}".format(code, date) in page_text for code in codes)


def is_available(page_text, cfg):
    detector = cfg.get("detector")
    if detector == "venue_date":
        return is_available_venue_date(page_text, cfg)
    if detector == "bms_date":
        return is_available_bms_date(page_text, cfg)
    return is_available_generic(page_text, cfg)


def is_available_generic(page_text, cfg):
    """
    Booking is considered OPEN for the target theatre when the theatre name
    is present AND at least one 'booking is live' signal is present.

    Matching is case-insensitive and ignores extra whitespace so small
    formatting differences don't cause misses.
    """
    haystack = re.sub(r"\s+", " ", page_text).lower()

    theatre = re.sub(r"\s+", " ", cfg["theatre"]).lower().strip()
    if theatre not in haystack:
        return False

    # If the movie name is configured, require it too (avoids false hits when
    # the theatre is listed for other movies).
    movie = cfg.get("movie")
    if movie:
        if re.sub(r"\s+", " ", movie).lower().strip() not in haystack:
            return False

    # Signals that booking is actually live rather than "coming soon".
    open_signals = cfg.get(
        "open_signals",
        ["book tickets", "book now", '"showtimes"', "showtime", "select seats"],
    )
    # Signals that it's NOT yet open -- if present near-exclusively, treat as closed.
    closed_signals = cfg.get("closed_signals", ["notify me", "coming soon"])

    has_open = any(s.lower() in haystack for s in open_signals)
    only_closed = any(s.lower() in haystack for s in closed_signals) and not has_open

    return has_open and not only_closed


def run_district(cfg, state):
    """Poll District for one or more dates and alert on each False -> True flip."""
    dates = cfg.get("requested_dates") or [cfg.get("requested_date")]
    dates = [normalize_date(d) for d in dates if d]
    label = (
        f"{cfg.get('movie', 'movie')} @ "
        f"{cfg.get('district_cinema_label') or cfg.get('district_cinema_id')}"
    )
    previous = dict(state.get("dates") or {})
    checked = False
    alerted = False

    for date in dates:
        try:
            data = fetch_district(cfg, date)
        except (requests.RequestException, ValueError) as exc:
            log(f"[{label}] {date} fetch failed: {exc}")
            continue

        checked = True
        available = is_available_district(data, cfg, date)
        was = bool(previous.get(date))
        log(f"[{label}] {date} available={available} (was {was})")

        if available and not was:
            venue = (
                cfg.get("district_cinema_label")
                or cfg.get("venue_label")
                or cfg.get("district_cinema_id")
            )
            msg = (
                f"🎬 Booking just OPENED!\n\n"
                f"{cfg.get('movie', 'Movie')}\n"
                f"Theatre: {venue}\n"
                f"Date: {pretty_date(date)}\n\n"
                f"Book here: {cfg.get('target_url') or 'https://www.district.in/'}"
            )
            send_telegram(cfg["telegram_bot_token"], cfg["telegram_chat_id"], msg)
            alerted = True
            log(f"[{label}] notification sent for {pretty_date(date)}")

        previous[date] = available

    if not checked:
        return alerted

    previous = {date: previous.get(date, False) for date in dates}
    state_changed = state.get("dates") != previous
    any_available = any(previous.values())
    if state.get("available") != any_available:
        state_changed = True

    if state_changed:
        state["dates"] = previous
        state["available"] = any_available
        state["checked_at"] = int(time.time())
        save_json(STATE_PATH, state)

    return alerted


def check_once(cfg, state):
    """Run a single availability check. Returns True if a new alert was sent."""
    if cfg.get("detector") == "district_cinema_date":
        return run_district(cfg, state)

    target_desc = cfg.get("theatre") or cfg.get("requested_date", "target")
    label = f"{cfg.get('movie', 'movie')} @ {target_desc}"

    try:
        page = fetch(cfg)
    except requests.RequestException as exc:
        # Transient network/blocking errors shouldn't stop a long-running watcher.
        log(f"[{label}] fetch failed: {exc}")
        return False

    available = is_available(page, cfg)
    log(f"[{label}] available={available} (was {state.get('available')})")

    alerted = False
    if available and not state.get("available"):
        if cfg.get("detector") in ("bms_date", "venue_date"):
            rd = cfg["requested_date"]
            pretty = f"{rd[6:8]}-{rd[4:6]}-{rd[0:4]}"
            venue = cfg.get("venue_label") or cfg.get("venue_code") or ""
            venue_line = f"Theatre: {venue}\n" if venue else ""
            msg = (
                f"🎬 Booking just OPENED!\n\n"
                f"{cfg.get('movie', 'Movie')}\n"
                f"{venue_line}"
                f"Date: {pretty}\n\n"
                f"Book here: {cfg['target_url']}"
            )
        else:
            msg = (
                f"🎬 Booking is OPEN!\n\n"
                f"{cfg.get('movie', 'Movie')}\n"
                f"Theatre: {cfg['theatre']}\n\n"
                f"Book here: {cfg['target_url']}"
            )
        send_telegram(cfg["telegram_bot_token"], cfg["telegram_chat_id"], msg)
        alerted = True
        log(f"[{label}] notification sent")

    # Persist current state so we don't re-alert every run.
    if available != state.get("available"):
        state["available"] = available
        state["checked_at"] = int(time.time())
        save_json(STATE_PATH, state)

    return alerted


def resolve_interval(cfg, cli_value):
    value = cli_value
    if value is None:
        value = (
            os.environ.get("POLL_INTERVAL_SECONDS")
            or cfg.get("poll_interval_seconds")
            or 30
        )
    try:
        interval = float(value)
    except (TypeError, ValueError):
        sys.exit(f"Invalid poll interval: {value!r}")
    if interval <= 0:
        sys.exit("Poll interval must be greater than 0")
    return interval


def send_startup_message(cfg, interval):
    """Tell Telegram that a long-running watcher just started."""
    dates = cfg.get("requested_dates") or [cfg.get("requested_date")]
    date_labels = [pretty_date(d) for d in dates if d]
    venue = (
        cfg.get("district_cinema_label")
        or cfg.get("venue_label")
        or cfg.get("theatre")
        or cfg.get("district_cinema_id")
    )

    lines = ["Movie watcher started", "", f"Movie: {cfg.get('movie', 'Movie')}"]
    if venue:
        lines.append(f"Theatre: {venue}")
    if date_labels:
        lines.append(f"Dates: {', '.join(date_labels)}")
    lines.extend(
        ["", f"Polling every {interval:g}s. You'll get another alert when booking opens."]
    )

    send_telegram(cfg["telegram_bot_token"], cfg["telegram_chat_id"], "\n".join(lines))


def watch_forever(cfg, state, interval, exit_after_alert):
    """Poll until booking opens (or forever when exit_after_alert is false)."""
    target = (
        cfg.get("district_cinema_label")
        or cfg.get("theatre")
        or cfg.get("requested_date")
        or "target"
    )
    label = f"{cfg.get('movie', 'movie')} @ {target}"
    log(f"[{label}] watching every {interval:g}s (Ctrl-C to stop)")

    if as_bool(os.environ.get("STARTUP_MESSAGE", cfg.get("startup_message", True)), default=True):
        try:
            send_startup_message(cfg, interval)
            log(f"[{label}] startup notification sent")
        except Exception as exc:
            log(f"[{label}] startup notification failed: {exc!r}")

    errors = 0
    while True:
        started = time.time()
        alerted = False
        try:
            alerted = check_once(cfg, state)
            errors = 0
        except KeyboardInterrupt:
            log(f"[{label}] stopped")
            return 0
        except Exception as exc:
            # Keep the watcher alive through unexpected transient failures.
            errors += 1
            log(f"[{label}] poll failed: {exc!r} (consecutive failures: {errors})")

        if alerted and exit_after_alert:
            log(f"[{label}] booking found; exiting. Restart the service to keep watching.")
            return 0

        delay = interval
        if errors:
            # Back off up to 5 minutes while the endpoint is failing.
            delay = min(interval * (2 ** min(errors, 5)), 300.0)
        elapsed = time.time() - started
        try:
            time.sleep(max(0.0, delay - elapsed))
        except KeyboardInterrupt:
            log(f"[{label}] stopped")
            return 0


def parse_args():
    parser = argparse.ArgumentParser(description="Movie ticket booking watcher")
    parser.add_argument(
        "--loop",
        action="store_true",
        help="keep polling continuously (use this on a VPS / with systemd)",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=None,
        metavar="SECONDS",
        help="seconds between polls in --loop mode (default: 30)",
    )
    return parser.parse_args()


def main():
    args = parse_args()
    cfg = load_config()
    state = load_json(STATE_PATH, default={"available": False}) or {"available": False}

    if args.loop:
        interval = resolve_interval(cfg, args.interval)
        exit_after_alert = as_bool(
            os.environ.get("EXIT_AFTER_ALERT", cfg.get("exit_after_alert", True)),
            default=True,
        )
        return watch_forever(cfg, state, interval, exit_after_alert)

    check_once(cfg, state)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
