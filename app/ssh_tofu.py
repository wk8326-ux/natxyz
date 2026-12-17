from __future__ import annotations

import base64
import hashlib
import os
import shutil
import subprocess
from typing import Any


class HostKeyMismatchError(RuntimeError):
    """Raised when a remote SSH host key fingerprint differs from the trusted TOFU record."""


def tofu_enabled() -> bool:
    return os.getenv("NAT_WEBUI_SSH_TOFU", "1").strip().lower() not in {"0", "false", "no", "off"}


def compute_host_key_fingerprint(key_body_b64: str) -> str:
    raw = base64.b64decode(key_body_b64.strip().encode("ascii"))
    digest = hashlib.sha256(raw).digest()
    return "SHA256:" + base64.b64encode(digest).decode("ascii").rstrip("=")


def scan_ssh_host_key_fingerprint(host: str, port: int = 22, *, timeout: int = 8) -> str | None:
    if not shutil.which("ssh-keyscan"):
        return None
    try:
        proc = subprocess.run(
            ["ssh-keyscan", "-T", str(timeout), "-p", str(int(port)), "-t", "ed25519,rsa", host],
            capture_output=True,
            text=True,
            timeout=timeout + 4,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    for line in proc.stdout.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) >= 3:
            try:
                return compute_host_key_fingerprint(parts[2])
            except Exception:
                continue
    return None


def verify_or_record_host_key(
    node: dict[str, Any] | Any,
    *,
    save_fingerprint_fn,
    scanner_fn=scan_ssh_host_key_fingerprint,
) -> str | None:
    if not tofu_enabled():
        return None
    host = str(node["ip"] or "").strip()
    port = int(node["ssh_port"] or 22)
    node_id = str(node["node_id"] or "").strip()
    if not host or not node_id:
        return None
    existing = ""
    try:
        existing = str(node["ssh_host_key_fingerprint"] or "").strip()
    except (KeyError, IndexError, TypeError):
        existing = ""
    scanned = scanner_fn(host, port)
    if not scanned:
        return existing or None
    if not existing:
        save_fingerprint_fn(node_id, scanned)
        return scanned
    if existing != scanned:
        raise HostKeyMismatchError(
            f"SSH host key mismatch for {host}:{port}: expected {existing}, got {scanned}. "
            "Possible MITM attack or server rebuild."
        )
    return existing
