#!/bin/bash
set -e

# === Configuration ===
PROJECT_DIR="$(cd "$(dirname "$0")" && pwd)"
DATA_DIR="$PROJECT_DIR/data"
ENV_FILE="$DATA_DIR/.env"
CONFIG_FILE="$DATA_DIR/cfg.ini"
VENV_DIR="$PROJECT_DIR/venv"
APP_FILE="$PROJECT_DIR/app.py"

# === Ensure Python venv exists ===
if [ -d "$VENV_DIR" ]; then
    source "$VENV_DIR/bin/activate"
elif [ -d "$PROJECT_DIR/charge-amps/env" ]; then
    source "$PROJECT_DIR/charge-amps/env/bin/activate"
else
    echo "🔧 Python virtual environment not found. Creating one..."
    python3 -m venv "$VENV_DIR"
    source "$VENV_DIR/bin/activate"
    pip install -r "$PROJECT_DIR/requirements.txt"
fi

# === Ensure data directory exists ===
mkdir -p "$DATA_DIR"

export ENV_PATH="$ENV_FILE"
export CFG_PATH="$CONFIG_FILE"
export HOST="${HOST:-0.0.0.0}"

# Auto-select port 5050 if 5000 is already occupied (e.g. macOS AirPlay Receiver)
if [ -z "${PORT:-}" ]; then
    if python -c "import socket, sys; s = socket.socket(); sys.exit(0 if s.connect_ex(('127.0.0.1', 5000)) == 0 else 1)" 2>/dev/null; then
        echo "⚠️  Port 5000 is occupied (e.g. macOS AirPlay); switching to port 5050."
        export PORT=5050
    else
        export PORT=5000
    fi
fi

# Auto-detect optional local TLS certificate in ./data if not explicitly set
if [ -z "${TLS_CERT_FILE:-}" ] && [ -f "$DATA_DIR/tls.crt" ] && [ -f "$DATA_DIR/tls.key" ]; then
    export TLS_CERT_FILE="$DATA_DIR/tls.crt"
    export TLS_KEY_FILE="$DATA_DIR/tls.key"
fi

SCHEME="http"
TLS_ARGS=()
if [ -n "${TLS_CERT_FILE:-}" ] || [ -n "${TLS_KEY_FILE:-}" ]; then
    if [ ! -f "${TLS_CERT_FILE:-}" ] || [ ! -f "${TLS_KEY_FILE:-}" ]; then
        echo "❌ TLS_CERT_FILE ('${TLS_CERT_FILE:-}') or TLS_KEY_FILE ('${TLS_KEY_FILE:-}') does not exist." >&2
        exit 1
    fi
    SCHEME="https"
    TLS_ARGS=(--certfile "$TLS_CERT_FILE" --keyfile "$TLS_KEY_FILE")
fi

# === Info to user ===
echo "✅ Launching app on ${SCHEME}://${HOST}:${PORT} ..."
echo " - .env path: $ENV_FILE"
echo " - cfg.ini path: $CONFIG_FILE"

# === Start with production ASGI/WSGI server (Hypercorn) when available ===
cd "$PROJECT_DIR"
if command -v hypercorn >/dev/null 2>&1; then
    exec hypercorn app:app --bind "${HOST}:${PORT}" "${TLS_ARGS[@]}" --access-logfile - --error-logfile -
else
    exec python "$APP_FILE"
fi
