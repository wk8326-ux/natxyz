#!/usr/bin/env bash
# Convenience script: start NAT WebUI in background with nohup.
# For foreground / systemd use, see run-prod.sh.
set -eu

cd "$(dirname "$0")/.."

if [ ! -f .env.runtime ]; then
  echo "Missing .env.runtime. Run ./scripts/install.sh first or create it from README environment variables." >&2
  exit 1
fi

mkdir -p data logs

set -a
. ./.env.runtime
set +a

if [ "${NAT_WEBUI_ALLOW_DEFAULT_CREDENTIALS:-0}" != "1" ]; then
  if [ "${NAT_WEBUI_ADMIN_PASSWORD:-}" = "change-me-before-production" ] || [ "${NAT_WEBUI_SESSION_SECRET:-}" = "change-me-before-production" ]; then
    echo "Refusing to start with default placeholder credentials in .env.runtime. Update NAT_WEBUI_ADMIN_PASSWORD and NAT_WEBUI_SESSION_SECRET first (or set NAT_WEBUI_ALLOW_DEFAULT_CREDENTIALS=1 to override)." >&2
    exit 1
  fi
fi

HOST="${NAT_WEBUI_HOST:-0.0.0.0}"
PORT="${NAT_WEBUI_PORT:-8788}"
nohup .venv/bin/uvicorn app.main:app --host "$HOST" --port "$PORT" --proxy-headers --forwarded-allow-ips="*" > logs/uvicorn.out 2> logs/uvicorn.err &
echo $! > data/uvicorn.pid
echo "NAT WebUI started on $HOST:$PORT (PID $(cat data/uvicorn.pid))"
