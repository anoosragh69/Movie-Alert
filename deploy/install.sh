#!/usr/bin/env bash
set -euo pipefail

APP_DIR="/opt/movie-alert"
SERVICE_NAME="movie-alert"
SERVICE_USER="moviealert"
SOURCE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

if [[ ${EUID} -ne 0 ]]; then
  echo "Run this installer as root: sudo $0" >&2
  exit 1
fi

if ! command -v python3 >/dev/null 2>&1; then
  echo "python3 not found. Install it first (e.g. apt install python3 python3-venv)." >&2
  exit 1
fi

if ! id -u "$SERVICE_USER" >/dev/null 2>&1; then
  useradd --system --home-dir "$APP_DIR" --shell /usr/sbin/nologin "$SERVICE_USER"
fi

mkdir -p "$APP_DIR"

install_file() {
  local src="$1" dest="$2" mode="$3"
  if [[ -e "$dest" && "$src" -ef "$dest" ]]; then
    return 0
  fi
  install -m "$mode" "$src" "$dest"
}

install_file "$SOURCE_DIR/poller.py" "$APP_DIR/poller.py" 0644
install_file "$SOURCE_DIR/requirements.txt" "$APP_DIR/requirements.txt" 0644

if [[ ! -f "$APP_DIR/config.json" ]]; then
  install_file "$SOURCE_DIR/config.json" "$APP_DIR/config.json" 0644
else
  echo "Keeping existing $APP_DIR/config.json"
fi

if [[ ! -f "$APP_DIR/state.json" ]]; then
  install_file "$SOURCE_DIR/state.json" "$APP_DIR/state.json" 0664
fi

NEED_ENV=0
if [[ ! -f "$APP_DIR/.env" ]]; then
  install_file "$SOURCE_DIR/.env.example" "$APP_DIR/.env" 0600
  NEED_ENV=1
fi

chown -R "$SERVICE_USER:$SERVICE_USER" "$APP_DIR"

if [[ ! -x "$APP_DIR/.venv/bin/python" || ! -x "$APP_DIR/.venv/bin/pip" ]]; then
  rm -rf "$APP_DIR/.venv"
  if ! python3 -m venv "$APP_DIR/.venv"; then
    echo "Failed to create a virtualenv. Install python3-venv (Debian/Ubuntu: sudo apt install python3-venv)." >&2
    exit 1
  fi
fi
"$APP_DIR/.venv/bin/python" -m pip install --quiet --upgrade pip
"$APP_DIR/.venv/bin/python" -m pip install --quiet -r "$APP_DIR/requirements.txt"
chown -R "$SERVICE_USER:$SERVICE_USER" "$APP_DIR"

install -m 0644 "$SOURCE_DIR/deploy/movie-alert.service" "/etc/systemd/system/${SERVICE_NAME}.service"
systemctl daemon-reload
systemctl enable "$SERVICE_NAME"

if [[ "$NEED_ENV" -eq 1 ]] || grep -q "replace-me" "$APP_DIR/.env"; then
  echo
  echo "Add your Telegram credentials to $APP_DIR/.env, then start the watcher:"
  echo "  sudo systemctl start $SERVICE_NAME"
  echo "  sudo journalctl -u $SERVICE_NAME -f"
else
  systemctl restart "$SERVICE_NAME"
  echo "Watcher installed and started. Follow logs with:"
  echo "  sudo journalctl -u $SERVICE_NAME -f"
fi
