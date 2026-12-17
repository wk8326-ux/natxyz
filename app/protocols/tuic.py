from __future__ import annotations

import base64
import binascii
import urllib.parse
from typing import Any

from .models import ProtocolBuildContext
from .registry import register_protocol

PROTOCOL_TUIC = "tuic"
TUIC_CERT_FILE = "/etc/sing-box/tuic-cert.pem"
TUIC_KEY_FILE = "/etc/sing-box/tuic-key.pem"


def _normalize_hex_sha256(value: str) -> str:
    value = str(value or "").strip()
    if not value:
        return ""
    compact = value.replace(":", "").lower()
    if len(compact) == 64 and all(ch in "0123456789abcdef" for ch in compact):
        return compact
    try:
        decoded = base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError):
        return value
    if len(decoded) == 32:
        return decoded.hex()
    return value


def _format_uri_host(host: str) -> str:
    host = str(host or "").strip()
    if ":" in host and not (host.startswith("[") and host.endswith("]")):
        return f"[{host}]"
    return host


def tuic_server_name(node: dict[str, Any], materials: dict[str, Any] | None = None) -> str:
    from_mat = str((materials or {}).get("selected_reality_target") or "").strip().lower()
    if from_mat:
        return from_mat
    return str(node.get("selected_reality_target") or "www.example.com").strip().lower() or "www.example.com"


class TuicProtocol:
    protocol_type = PROTOCOL_TUIC
    aliases = ("tuic5", "tuic_v5")
    display_name = "TUIC v5"
    category = "direct"
    supports_deploy = True
    supports_subscription = True
    supports_chain_backend = False

    def build_inbound(self, context: ProtocolBuildContext) -> dict[str, Any]:
        node = context.node
        user_uuid = str(context.materials.get("generated_uuid") or "").strip()
        user_password = str(context.materials.get("generated_short_id") or user_uuid).strip()
        server_name = tuic_server_name(node, context.materials)
        return {
            "type": "tuic",
            "tag": f"tuic-in-{node['node_id']}",
            "listen": "::",
            "listen_port": int(node["listen_port"]),
            "users": [{"uuid": user_uuid, "password": user_password}],
            "congestion_control": "bbr",
            "zero_rtt_handshake": False,
            "heartbeat": "10s",
            "tls": {
                "enabled": True,
                "server_name": server_name,
                "alpn": ["h3"],
                "certificate_path": TUIC_CERT_FILE,
                "key_path": TUIC_KEY_FILE,
            },
        }

    def build_share_link(self, context: ProtocolBuildContext) -> str:
        node = context.node
        user_uuid = urllib.parse.quote(str(context.materials.get("generated_uuid") or "").strip(), safe="")
        user_password = urllib.parse.quote(
            str(context.materials.get("generated_short_id") or context.materials.get("generated_uuid") or "").strip(),
            safe="",
        )
        host = _format_uri_host(str(node.get("ip") or "").strip())
        port = int(node.get("public_port") or node.get("listen_port") or 443)
        server_name = tuic_server_name(node, context.materials)
        remark = urllib.parse.quote(str(context.materials.get("remark") or node.get("name") or "TUIC"), safe="")
        query_params = {
            "congestion_control": "bbr",
            "alpn": "h3",
            "sni": server_name,
            "udp_relay_mode": "native",
            "allow_insecure": "1",
        }
        certificate_pin = str(context.materials.get("certificate_public_key_sha256") or "").strip()
        if certificate_pin:
            query_params["pinSHA256"] = _normalize_hex_sha256(certificate_pin)
        query = urllib.parse.urlencode(query_params)
        return f"tuic://{user_uuid}:{user_password}@{host}:{port}?{query}#{remark}"


register_protocol(TuicProtocol())
