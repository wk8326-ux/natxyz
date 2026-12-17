from __future__ import annotations

import base64
import binascii
import json
import urllib.parse
from typing import Any


def _query_first(query: dict[str, list[str]], key: str, default: str = "") -> str:
    values = query.get(key) or []
    return values[0] if values else default


def _positive_int(value: str, default: int) -> int:
    try:
        parsed = int(str(value or "").strip())
        return parsed if parsed > 0 else default
    except ValueError:
        return default


def _decode_ss_userinfo(raw_userinfo: str) -> tuple[str, str] | None:
    raw = urllib.parse.unquote(str(raw_userinfo or "").strip())
    if not raw:
        return None
    if ":" in raw:
        method, password = raw.split(":", 1)
        if method and password:
            return method, password
    padded = raw + "=" * ((4 - len(raw) % 4) % 4)
    for decoder in (base64.urlsafe_b64decode, base64.b64decode):
        try:
            decoded = decoder(padded.encode("ascii")).decode("utf-8")
            if ":" in decoded:
                method, password = decoded.split(":", 1)
                if method and password:
                    return method, password
        except (binascii.Error, ValueError, UnicodeDecodeError):
            continue
    return None


def _vless_link_to_singbox_outbound(link: str) -> dict[str, Any] | None:
    try:
        parsed = urllib.parse.urlparse(link)
    except ValueError:
        return None
    if parsed.scheme != "vless" or not parsed.hostname or not parsed.username:
        return None

    query = urllib.parse.parse_qs(parsed.query)
    tag = urllib.parse.unquote(parsed.fragment or parsed.hostname)
    security = (_query_first(query, "security") or "").lower()
    network = (_query_first(query, "type", "tcp") or "tcp").lower()
    sni = _query_first(query, "sni") or _query_first(query, "peer") or _query_first(query, "host") or parsed.hostname
    fp = _query_first(query, "fp") or _query_first(query, "fingerprint") or "chrome"

    outbound: dict[str, Any] = {
        "type": "vless",
        "tag": tag,
        "server": parsed.hostname,
        "server_port": parsed.port or 443,
        "uuid": urllib.parse.unquote(parsed.username),
    }

    flow = _query_first(query, "flow")
    if flow:
        outbound["flow"] = flow
    elif security == "reality" and network == "tcp":
        outbound["flow"] = "xtls-rprx-vision"

    if security == "reality":
        tls_cfg: dict[str, Any] = {
            "enabled": True,
            "server_name": sni,
            "utls": {"enabled": True, "fingerprint": fp},
            "reality": {
                "enabled": True,
                "public_key": _query_first(query, "pbk") or _query_first(query, "publicKey"),
            },
        }
        short_id = _query_first(query, "sid") or _query_first(query, "shortId")
        if short_id:
            tls_cfg["reality"]["short_id"] = short_id
        outbound["tls"] = tls_cfg
    elif security == "tls":
        tls_cfg = {
            "enabled": True,
            "server_name": sni,
            "utls": {"enabled": True, "fingerprint": fp},
        }
        if _query_first(query, "insecure") in {"1", "true", "True"}:
            tls_cfg["insecure"] = True
        outbound["tls"] = tls_cfg

    if network == "ws":
        ws_path = _query_first(query, "path") or "/"
        ws_host = _query_first(query, "host") or sni
        transport: dict[str, Any] = {"type": "ws", "path": ws_path}
        if ws_host:
            transport["headers"] = {"Host": ws_host}
        outbound["transport"] = transport
    elif network == "grpc":
        service_name = _query_first(query, "serviceName") or _query_first(query, "path") or ""
        outbound["transport"] = {"type": "grpc", "service_name": service_name}
    elif network == "httpupgrade":
        ws_path = _query_first(query, "path") or "/"
        ws_host = _query_first(query, "host") or sni
        outbound["transport"] = {"type": "httpupgrade", "path": ws_path, "host": ws_host}

    return outbound


def _hysteria2_link_to_singbox_outbound(link: str) -> dict[str, Any] | None:
    try:
        parsed = urllib.parse.urlparse(link)
    except ValueError:
        return None
    if parsed.scheme not in {"hysteria2", "hy2"} or not parsed.hostname or not parsed.username:
        return None

    query = urllib.parse.parse_qs(parsed.query)
    tag = urllib.parse.unquote(parsed.fragment or parsed.hostname)
    sni = _query_first(query, "sni") or _query_first(query, "peer") or parsed.hostname
    insecure = _query_first(query, "insecure") in {"1", "true", "True"}
    up_mbps = _positive_int(_query_first(query, "upmbps"), 200)
    down_mbps = _positive_int(_query_first(query, "downmbps"), 1000)

    outbound: dict[str, Any] = {
        "type": "hysteria2",
        "tag": tag,
        "server": parsed.hostname,
        "server_port": parsed.port or 443,
        "password": urllib.parse.unquote(parsed.username),
        "up_mbps": up_mbps,
        "down_mbps": down_mbps,
        "tls": {
            "enabled": True,
            "server_name": sni,
            "insecure": insecure,
        },
    }
    obfs = _query_first(query, "obfs")
    obfs_password = _query_first(query, "obfs-password")
    if obfs and obfs != "none":
        outbound["obfs"] = {"type": obfs, "password": obfs_password}
    return outbound


def _anytls_link_to_singbox_outbound(link: str) -> dict[str, Any] | None:
    try:
        parsed = urllib.parse.urlparse(link)
    except ValueError:
        return None
    if parsed.scheme != "anytls" or not parsed.hostname or not parsed.username:
        return None

    query = urllib.parse.parse_qs(parsed.query)
    tag = urllib.parse.unquote(parsed.fragment or parsed.hostname)
    sni = _query_first(query, "sni") or _query_first(query, "peer") or parsed.hostname
    fp = _query_first(query, "fp") or _query_first(query, "fingerprint") or "chrome"
    insecure = _query_first(query, "insecure") in {"1", "true", "True"}

    return {
        "type": "anytls",
        "tag": tag,
        "server": parsed.hostname,
        "server_port": parsed.port or 443,
        "password": urllib.parse.unquote(parsed.username),
        "tls": {
            "enabled": True,
            "server_name": sni,
            "insecure": insecure,
            "utls": {"enabled": True, "fingerprint": fp},
        },
    }


def _ss_link_to_singbox_outbound(link: str) -> dict[str, Any] | None:
    try:
        parsed = urllib.parse.urlparse(link)
    except ValueError:
        return None
    if parsed.scheme != "ss" or not parsed.hostname:
        return None
    raw_userinfo = parsed.username or ""
    if parsed.password is not None:
        raw_userinfo = f"{raw_userinfo}:{parsed.password}"
    creds = _decode_ss_userinfo(raw_userinfo)
    if not creds:
        return None
    method, password = creds
    tag = urllib.parse.unquote(parsed.fragment or parsed.hostname)
    return {
        "type": "shadowsocks",
        "tag": tag,
        "server": parsed.hostname,
        "server_port": parsed.port or 443,
        "method": method,
        "password": password,
    }


def _tuic_link_to_singbox_outbound(link: str) -> dict[str, Any] | None:
    try:
        parsed = urllib.parse.urlparse(link)
    except ValueError:
        return None
    if parsed.scheme != "tuic" or not parsed.hostname or not parsed.username:
        return None
    query = urllib.parse.parse_qs(parsed.query)
    tag = urllib.parse.unquote(parsed.fragment or parsed.hostname)
    user_uuid = urllib.parse.unquote(parsed.username)
    user_password = urllib.parse.unquote(parsed.password or "")
    sni = _query_first(query, "sni") or _query_first(query, "peer") or parsed.hostname
    cc = _query_first(query, "congestion_control", "bbr") or "bbr"
    udp_mode = _query_first(query, "udp_relay_mode", "native") or "native"
    alpn_raw = _query_first(query, "alpn", "h3") or "h3"
    alpn_list = [item.strip() for item in alpn_raw.split(",") if item.strip()] or ["h3"]
    insecure = (
        _query_first(query, "allow_insecure") in {"1", "true", "True"}
        or _query_first(query, "insecure") in {"1", "true", "True"}
    )
    return {
        "type": "tuic",
        "tag": tag,
        "server": parsed.hostname,
        "server_port": parsed.port or 443,
        "uuid": user_uuid,
        "password": user_password,
        "congestion_control": cc,
        "udp_relay_mode": udp_mode,
        "tls": {
            "enabled": True,
            "server_name": sni,
            "alpn": alpn_list,
            "insecure": insecure,
        },
    }


def link_to_singbox_outbound(link: str) -> dict[str, Any] | None:
    raw = str(link or "").strip()
    if not raw:
        return None
    return (
        _vless_link_to_singbox_outbound(raw)
        or _hysteria2_link_to_singbox_outbound(raw)
        or _anytls_link_to_singbox_outbound(raw)
        or _ss_link_to_singbox_outbound(raw)
        or _tuic_link_to_singbox_outbound(raw)
    )


def build_singbox_profile_json(links: list[str]) -> str:
    node_outbounds: list[dict[str, Any]] = []
    seen_tags: set[str] = set()
    for link in links:
        outbound = link_to_singbox_outbound(link)
        if not outbound:
            continue
        base_tag = str(outbound["tag"])
        tag = base_tag
        idx = 2
        while tag in seen_tags or tag in {"NAT-WebUI", "auto", "direct"}:
            tag = f"{base_tag}-{idx}"
            idx += 1
        outbound["tag"] = tag
        seen_tags.add(tag)
        node_outbounds.append(outbound)

    node_tags = [str(item["tag"]) for item in node_outbounds]
    selector_outbounds = (["auto"] + node_tags + ["direct"]) if node_tags else ["direct"]

    outbounds: list[dict[str, Any]] = [
        {
            "type": "selector",
            "tag": "NAT-WebUI",
            "outbounds": selector_outbounds,
            "default": "auto" if node_tags else "direct",
        }
    ]
    if node_tags:
        outbounds.append(
            {
                "type": "urltest",
                "tag": "auto",
                "outbounds": node_tags,
                "url": "https://www.gstatic.com/generate_204",
                "interval": "5m",
                "tolerance": 50,
            }
        )
    outbounds.extend(node_outbounds)
    outbounds.append({"type": "direct", "tag": "direct"})

    profile = {
        "log": {"level": "info", "timestamp": True},
        "dns": {
            "servers": [
                {"tag": "remote", "address": "https://1.1.1.1/dns-query", "detour": "NAT-WebUI"},
                {"tag": "local", "address": "223.5.5.5", "detour": "direct"},
            ],
            "final": "remote",
            "strategy": "prefer_ipv4",
        },
        "inbounds": [
            {
                "type": "mixed",
                "tag": "mixed-in",
                "listen": "127.0.0.1",
                "listen_port": 2080,
            }
        ],
        "outbounds": outbounds,
        "route": {
            "auto_detect_interface": True,
            "final": "NAT-WebUI",
        },
    }
    return json.dumps(profile, ensure_ascii=False, indent=2)
