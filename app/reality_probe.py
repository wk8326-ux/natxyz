from __future__ import annotations

import ipaddress
import re
import socket
import ssl
import time
from typing import Any

DOMAIN_RE = re.compile(r"^(?=.{1,253}$)(?:[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?\.)+[a-zA-Z]{2,63}$")


def normalize_target_domain(raw: str) -> str:
    value = str(raw or "").strip().lower()
    if value.startswith(("http://", "https://")):
        value = value.split("://", 1)[1]
    value = value.split("/", 1)[0].split(":", 1)[0].strip().rstrip(".")
    return value


def is_valid_public_domain(domain: str) -> bool:
    return bool(DOMAIN_RE.match(domain))


def _resolve_public_ip(domain: str) -> str:
    infos = socket.getaddrinfo(domain, 443, type=socket.SOCK_STREAM)
    if not infos:
        raise ValueError("无法解析域名 IP")
    for info in infos:
        addr = info[4][0]
        ip_obj = ipaddress.ip_address(addr)
        if ip_obj.is_private or ip_obj.is_loopback or ip_obj.is_link_local or ip_obj.is_reserved or ip_obj.is_multicast:
            raise ValueError(f"出于安全策略拒绝探测非公网地址: {addr}")
    return infos[0][4][0]


def probe_reality_target(raw_domain: str, *, timeout: float = 5.0) -> dict[str, Any]:
    domain = normalize_target_domain(raw_domain)
    if not domain or not is_valid_public_domain(domain):
        return {
            "ok": False,
            "domain": domain,
            "error": "请输入合法域名（不含协议与端口）",
        }
    try:
        resolved_ip = _resolve_public_ip(domain)
        ctx = ssl.create_default_context()
        ctx.set_alpn_protocols(["h2", "http/1.1"])
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        t0 = time.monotonic()
        with socket.create_connection((resolved_ip, 443), timeout=timeout) as sock:
            with ctx.wrap_socket(sock, server_hostname=domain) as ssock:
                latency_ms = int((time.monotonic() - t0) * 1000)
                tls_version = ssock.version() or ""
                alpn = ssock.selected_alpn_protocol() or ""
                cert = ssock.getpeercert() or {}
        subject_parts = []
        for item in cert.get("subject", ()):
            for k, v in item:
                if k == "commonName":
                    subject_parts.append(str(v))
        tls_ok = tls_version == "TLSv1.3"
        h2_ok = alpn == "h2"
        return {
            "ok": bool(tls_ok and h2_ok),
            "domain": domain,
            "resolved_ip": resolved_ip,
            "tls_version": tls_version,
            "alpn": alpn,
            "latency_ms": latency_ms,
            "cert_subject": subject_parts[0] if subject_parts else "",
            "error": "" if (tls_ok and h2_ok) else f"兼容度不足（TLS={tls_version or '未知'}, ALPN={alpn or '未知'}）",
        }
    except Exception as exc:
        return {
            "ok": False,
            "domain": domain,
            "error": str(exc),
        }
