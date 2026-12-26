#!/bin/bash

# Exit on error
set -e

# Ensure we are in the directory of the script
cd "$(dirname "$0")"
PROJECT_DIR=$(pwd)

if [ ! -f "main.py" ] || [ ! -d "media_manager" ]; then
    echo "Error: Please run this script from the project root (where main.py is located)."
    exit 1
fi

SERVICE_NAME="media-manager-watcher"
SERVICE_FILE="${MM_UNIT_FILE:-/etc/systemd/system/${SERVICE_NAME}.service}"
# The unit must run under the repo venv (system python lacks the deps). Order:
# MM_PYTHON_BIN override, then ./.venv/bin/python3, then python3 on PATH.
if [ -n "${MM_PYTHON_BIN:-}" ]; then
    PYTHON_BIN="${MM_PYTHON_BIN}"
elif [ -x "${PROJECT_DIR}/.venv/bin/python3" ]; then
    PYTHON_BIN="${PROJECT_DIR}/.venv/bin/python3"
else
    PYTHON_BIN=$(which python3)
fi
USER=$(whoami)

ENV_FILE="${MM_ENV_FILE:-/etc/media-manager/watcher.env}"

# Optional: point the watcher at the same SQLite file as the web app (set to the
# web app's DB_PATH, an absolute path) instead of the checkout's media_manager/media.db.
DB_PATH_LINE=""
if [ -n "${MM_DB_PATH:-}" ]; then
    case "${MM_DB_PATH}" in
        /*) DB_PATH_LINE="Environment=DB_PATH=${MM_DB_PATH}" ;;
        *) echo "Error: MM_DB_PATH must be an absolute path (got '${MM_DB_PATH}')."; exit 1 ;;
    esac
fi

echo "Installing Cinebarn Watcher as a systemd service..."

# Heartbeat token shared with the web app (its WATCHER_HEARTBEAT_TOKEN).
# Kept in a root-only env file, not the world-readable unit file. An existing
# token is reused; otherwise pass one in or a random one is generated.
if sudo test -f "${ENV_FILE}"; then
    echo "Keeping existing ${ENV_FILE}"
else
    TOKEN="${WATCHER_HEARTBEAT_TOKEN:-$(openssl rand -hex 32)}"
    sudo install -d -m 0755 "$(dirname "${ENV_FILE}")"
    echo "WATCHER_HEARTBEAT_TOKEN=${TOKEN}" | sudo tee "${ENV_FILE}" > /dev/null
    sudo chmod 0600 "${ENV_FILE}"
    echo "Wrote ${ENV_FILE}. Give the web app the same WATCHER_HEARTBEAT_TOKEN"
    echo "(Helm: secrets.WATCHER_HEARTBEAT_TOKEN) or the heartbeat is rejected."
fi

# Create the service file
cat <<EOF | sudo tee ${SERVICE_FILE} > /dev/null
[Unit]
Description=Cinebarn File Watcher
After=network.target

[Service]
Type=simple
User=${USER}
WorkingDirectory=${PROJECT_DIR}
ExecStart=${PYTHON_BIN} main.py watch
Environment=WATCHER_HEARTBEAT_URL=http://127.0.0.1:18088/api/v1/watcher/heartbeat
EnvironmentFile=${ENV_FILE}
Environment=WATCHER_HEARTBEAT_TLS_VERIFY=true
${DB_PATH_LINE}
Restart=always
RestartSec=10
StandardOutput=append:${PROJECT_DIR}/media_manager.log
StandardError=append:${PROJECT_DIR}/media_manager.log

[Install]
WantedBy=multi-user.target
EOF

echo "Reloading systemd daemon..."
sudo systemctl daemon-reload

echo "Enabling ${SERVICE_NAME}..."
sudo systemctl enable ${SERVICE_NAME}

echo "Starting ${SERVICE_NAME}..."
sudo systemctl start ${SERVICE_NAME}

echo "Service status:"
sudo systemctl status ${SERVICE_NAME} --no-pager

echo ""
echo "Installation complete. The watcher is now running and will start automatically on boot."
echo "Logs are being written to ${PROJECT_DIR}/media_manager.log"
echo "You can manage the service with:"
echo "  sudo systemctl start ${SERVICE_NAME}"
echo "  sudo systemctl stop ${SERVICE_NAME}"
echo "  sudo systemctl status ${SERVICE_NAME}"
echo "  sudo journalctl -u ${SERVICE_NAME} -f"
