from __future__ import annotations

import secrets
import time
from collections import defaultdict
from functools import wraps
from threading import Lock

from fastapi import Request
from fastapi.responses import RedirectResponse

from .config import (
    ADMIN_PASSWORD,
    ADMIN_USERNAME,
    LOGIN_RATE_LIMIT_MAX,
    LOGIN_RATE_LIMIT_WINDOW_SECONDS,
    SESSION_COOKIE,
)


class LoginRateLimiter:
    def __init__(self, max_attempts: int = LOGIN_RATE_LIMIT_MAX, window_seconds: int = LOGIN_RATE_LIMIT_WINDOW_SECONDS):
        self.max_attempts = max(1, int(max_attempts))
        self.window_seconds = max(1, int(window_seconds))
        self._attempts: dict[str, list[float]] = defaultdict(list)
        self._lock = Lock()

    def _prune(self, key: str, now: float) -> list[float]:
        cutoff = now - self.window_seconds
        recent = [ts for ts in self._attempts.get(key, []) if ts > cutoff]
        if recent:
            self._attempts[key] = recent
        else:
            self._attempts.pop(key, None)
        return recent

    def is_blocked(self, key: str) -> bool:
        now = time.monotonic()
        with self._lock:
            return len(self._prune(key, now)) >= self.max_attempts

    def record_failure(self, key: str) -> None:
        now = time.monotonic()
        with self._lock:
            recent = self._prune(key, now)
            recent.append(now)
            self._attempts[key] = recent

    def clear(self, key: str) -> None:
        with self._lock:
            self._attempts.pop(key, None)


login_rate_limiter = LoginRateLimiter()


def get_client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "").strip()
    if forwarded:
        first = forwarded.split(",", 1)[0].strip()
        if first:
            return first
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


def sanitize_return_to(url: str | None, default: str = "/nodes") -> str:
    raw = str(url or "").strip()
    if not raw:
        return default
    if not raw.startswith("/") or raw.startswith("//") or "\\" in raw:
        return default
    if any(ch in raw for ch in ("\r", "\n", "\x00")):
        return default
    return raw


def is_logged_in(request: Request) -> bool:
    return request.session.get("auth") is True


def verify_login(username: str, password: str) -> bool:
    user_ok = secrets.compare_digest(str(username or ""), ADMIN_USERNAME)
    pass_ok = secrets.compare_digest(str(password or ""), ADMIN_PASSWORD)
    return user_ok and pass_ok


def login_required(view_func):
    @wraps(view_func)
    async def wrapper(*args, **kwargs):
        request: Request = kwargs.get("request")
        if request is None:
            for arg in args:
                if isinstance(arg, Request):
                    request = arg
                    break
        if request is None or not is_logged_in(request):
            return RedirectResponse(url="/login", status_code=303)
        return await view_func(*args, **kwargs)

    return wrapper
