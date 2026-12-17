#!/usr/bin/env sh
set -eu
cd "${NAT_WEBUI_HOME:-$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)}"
set -a
. ./.env.runtime
set +a
if [ "${NAT_WEBUI_ALLOW_DEFAULT_CREDENTIALS:-0}" != "1" ]; then
  if [ "${NAT_WEBUI_ADMIN_PASSWORD:-}" = "change-me-before-production" ] || [ "${NAT_WEBUI_SESSION_SECRET:-}" = "change-me-before-production" ]; then
    echo "Refusing to start with default placeholder credentials in .env.runtime." >&2
    exit 1
  fi
fi
exec .venv/bin/uvicorn app.main:app --host 0.0.0.0 --port "${NAT_WEBUI_PORT:-8788}"
