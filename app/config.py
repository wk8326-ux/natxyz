from __future__ import annotations

import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
APP_DIR = BASE_DIR / "app"
DATA_DIR = BASE_DIR / "data"
LOG_DIR = BASE_DIR / "logs"
DB_PATH = Path(os.getenv("NAT_WEBUI_DB_PATH", str(DATA_DIR / "nat-webui.db")))

APP_NAME = os.getenv("NAT_WEBUI_APP_NAME", "NAT WebUI")
SESSION_COOKIE = os.getenv("NAT_WEBUI_SESSION_COOKIE", "nat_webui_session")
SESSION_SECRET = os.getenv("NAT_WEBUI_SESSION_SECRET", "change-me-before-production")
DATA_ENCRYPTION_KEY = os.getenv("NAT_WEBUI_DATA_KEY", "")
ADMIN_USERNAME = os.getenv("NAT_WEBUI_ADMIN_USERNAME", "admin")
ADMIN_PASSWORD = os.getenv("NAT_WEBUI_ADMIN_PASSWORD", "change-me-before-production")
HTTPS_ONLY = os.getenv("NAT_WEBUI_HTTPS_ONLY", "").strip().lower() in {"1", "true", "yes"}
STATUS_STALE_MINUTES = int(os.getenv("NAT_WEBUI_STATUS_STALE_MINUTES", "15"))
AGENT_REPORT_PATH = os.getenv("NAT_WEBUI_AGENT_REPORT_PATH", "/agent/report")
AGENT_REPORT_MAX_PER_NODE = int(os.getenv("NAT_WEBUI_REPORT_MAX_PER_NODE", "100"))
LOGIN_RATE_LIMIT_MAX = int(os.getenv("NAT_WEBUI_LOGIN_RATE_LIMIT_MAX", "10"))
LOGIN_RATE_LIMIT_WINDOW_SECONDS = int(os.getenv("NAT_WEBUI_LOGIN_RATE_LIMIT_WINDOW", "300"))
PUBLIC_BASE_URL = os.getenv("NAT_WEBUI_PUBLIC_BASE_URL", "").rstrip("/")
GITHUB_MIRROR_PREFIX = os.getenv("NAT_WEBUI_GITHUB_MIRROR", "").strip().rstrip("/")
SINGBOX_RELEASE_CACHE_TTL_SECONDS = int(os.getenv("NAT_WEBUI_SINGBOX_CACHE_TTL", "21600"))
SINGBOX_CACHE_DIR = DATA_DIR / "cache" / "sing-box"
