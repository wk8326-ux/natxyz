from __future__ import annotations

import base64
import binascii
import hashlib
import os
import urllib.parse
from typing import Any

from .models import ProtocolBuildContext
from .registry import register_protocol

PROTOCOL_SS2022 = "ss2022"
SS2022_METHOD = "2022-blake3-aes-128-gcm"
SS2022_KEY_LEN = 16


def generate_ss2022_psk() -> str:
    return base64.b64encode(os.urandom(SS2022_KEY_LEN)).decode("ascii")


def normalize_ss2022_psk(value: object) -> str:
    raw = str(value or "").strip()
    if not raw:
        return generate_ss2022_psk()
    try:
        decoded = base64.b64decode(raw, validate=True)
        if len(decoded) == SS2022_KEY_LEN:
            return base64.b64encode(decoded).decode("ascii")
    except (binascii.Error, ValueError):
        pass
    digest = hashlib.sha256(raw.encode("utf-8")).digest()[:SS2022_KEY_LEN]
    return base64.b64encode(digest).decode("ascii")


def _format_uri_host(host: str) -> str:
    host = str(host or "").strip()
    if ":" in host and not (host.startswith("[") and host.endswith("]")):
        return f"[{host}]"
    return host


class SS2022Protocol:
    protocol_type = PROTOCOL_SS2022
    aliases = ("shadowsocks2022", "ss-2022", "shadowsocks")
    display_name = "Shadowsocks 2022"
    category = "direct"
    supports_deploy = True
    supports_subscription = True
    supports_chain_backend = False

    def build_inbound(self, context: ProtocolBuildContext) -> dict[str, Any]:
        node = context.node
        password = normalize_ss2022_psk(context.materials.get("generated_uuid"))
        return {
            "type": "shadowsocks",
            "tag": f"ss2022-in-{node['node_id']}",
            "listen": "::",
            "listen_port": int(node["listen_port"]),
            "method": SS2022_METHOD,
            "password": password,
        }

    def build_share_link(self, context: ProtocolBuildContext) -> str:
        node = context.node
        password = normalize_ss2022_psk(context.materials.get("generated_uuid"))
        host = _format_uri_host(str(node.get("ip") or "").strip())
        port = int(node.get("public_port") or node.get("listen_port") or 443)
        remark = urllib.parse.quote(str(context.materials.get("remark") or node.get("name") or "SS2022"), safe="")
        userinfo = base64.urlsafe_b64encode(f"{SS2022_METHOD}:{password}".encode("utf-8")).decode("ascii").rstrip("=")
        return f"ss://{userinfo}@{host}:{port}#{remark}"


register_protocol(SS2022Protocol())
