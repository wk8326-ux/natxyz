from __future__ import annotations

import ipaddress
import json
import os
import shlex
import shutil
import socket
import subprocess
import textwrap
import threading
import time
import urllib.parse
import urllib.request
import uuid
from base64 import urlsafe_b64encode
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

from .config import (
    AGENT_REPORT_PATH,
    APP_DIR,
    GITHUB_MIRROR_PREFIX,
    SINGBOX_CACHE_DIR,
    SINGBOX_RELEASE_CACHE_TTL_SECONDS,
)
from .protocols.anytls import AnyTLSProtocol  # noqa: F401 - register protocol
from .protocols.hysteria2 import Hysteria2Protocol  # noqa: F401 - register protocol
from .protocols.models import ProtocolBuildContext
from .protocols.registry import get_protocol
from .protocols.ss2022 import SS2022Protocol, generate_ss2022_psk  # noqa: F401 - register protocol
from .protocols.tuic import TuicProtocol  # noqa: F401 - register protocol
from .protocols.vless_reality import VlessRealityProtocol  # noqa: F401 - register protocol
from .regions import replace_vless_fragment, vless_remark_for_node

REMOTE_APP_DIR = "/opt/natctl"
REMOTE_BIN_DIR = f"{REMOTE_APP_DIR}/bin"
REMOTE_AGENT_DIR = f"{REMOTE_APP_DIR}/agent"
REMOTE_STATE_DIR = f"{REMOTE_APP_DIR}/state"
REMOTE_LOG_DIR = f"{REMOTE_APP_DIR}/logs"
REMOTE_MARK_FILE = f"{REMOTE_STATE_DIR}/managed_by_natctl"
REMOTE_META_FILE = f"{REMOTE_STATE_DIR}/node_meta.json"
REMOTE_AGENT_SCRIPT = f"{REMOTE_AGENT_DIR}/report.sh"
REMOTE_SINGBOX_DIR = "/etc/sing-box"
REMOTE_SINGBOX_CONFIG = f"{REMOTE_SINGBOX_DIR}/config.json"
MARK_CONTENT = "managed_by=nat-webui-v1"
SINGBOX_RELEASE_API = "https://api.github.com/repos/SagerNet/sing-box/releases/latest"
PROTOCOL_TUNNEL = "cf_vless_ws"


class DeployError(Exception):
    def __init__(self, stage: str, message: str, raw_log: str):
        super().__init__(message)
        self.stage = stage
        self.message = message
        self.raw_log = raw_log


@dataclass
class DeployedNodeResult:
    node_id: str
    generated_vless_link: str
    generated_uuid: str
    generated_private_key: str
    generated_public_key: str
    generated_short_id: str
    selected_reality_target: str


@dataclass
class DeployResult:
    summary_log: str
    raw_log: str
    generated_vless_link: str
    generated_uuid: str
    generated_private_key: str
    generated_public_key: str
    generated_short_id: str
    selected_reality_target: str
    node_results: list[DeployedNodeResult] | None = None


def normalize_host_value(value: str) -> str:
    value = str(value or "").strip()
    value = value.replace("https://", "").replace("http://", "").strip().strip("/")
    if "/" in value:
        value = value.split("/", 1)[0]
    if value.startswith("[") and "]" in value:
        return value[1:value.index("]")].strip()
    if value.count(":") == 1:
        host_part, maybe_port = value.rsplit(":", 1)
        if maybe_port.isdigit():
            value = host_part
    return value.strip().lower()



def resolve_host_for_ssh(host: str) -> str:
    host = normalize_host_value(host)
    if not host:
        return host
    try:
        ipaddress.ip_address(host)
        return host
    except ValueError:
        pass
    try:
        info = socket.getaddrinfo(host, None, family=socket.AF_UNSPEC, type=socket.SOCK_STREAM)
        for item in info:
            addr = item[4][0]
            if addr:
                return addr
    except socket.gaierror as exc:
        raise DeployError("ssh_probe", f"无法解析域名 {host}: {exc}", host) from exc
    raise DeployError("ssh_probe", f"无法解析域名 {host}", host)



class RemoteCommandError(Exception):
    def __init__(self, returncode: int, args: list[str], output: str):
        super().__init__(f"remote command exited with status {returncode}")
        self.returncode = returncode
        self.args = args
        self.output = output

    def __str__(self) -> str:
        output = self.output.strip()
        if output:
            return f"remote command exited with status {self.returncode}\n{output}"
        return f"remote command exited with status {self.returncode}"


class RemoteExecutor:
    def __init__(self, host: str, port: int, user: str, password: str):
        self.host = resolve_host_for_ssh(host)
        self.original_host = host
        self.port = port
        self.user = user
        self.password = password

    def run(self, script: str, *, timeout: int = 120) -> str:
        env = os.environ.copy()
        extra_paths = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
        cur_path = env.get("PATH", "")
        if "/usr/bin" not in cur_path.split(":"):
            env["PATH"] = f"{cur_path}:{extra_paths}" if cur_path else extra_paths
        sshpass_bin = shutil.which("sshpass", path=env["PATH"]) or "/usr/bin/sshpass"
        ssh_bin = shutil.which("ssh", path=env["PATH"]) or "/usr/bin/ssh"
        args = [
            sshpass_bin,
            "-e",
            ssh_bin,
            "-o",
            "StrictHostKeyChecking=no",
            "-o",
            "UserKnownHostsFile=/dev/null",
            "-o",
            "ConnectTimeout=12",
            "-p",
            str(self.port),
            f"{self.user}@{self.host}",
            "sh",
            "-s",
        ]
        env["SSHPASS"] = str(self.password or "")
        proc = subprocess.run(
            args,
            input=script,
            text=True,
            capture_output=True,
            timeout=timeout,
            env=env,
        )
        output = (proc.stdout or "") + (proc.stderr or "")
        if proc.returncode != 0:
            raise RemoteCommandError(proc.returncode, args, output)
        return output.strip()



def shell_quote(value: str) -> str:
    return shlex.quote(value)



def first_clean_output_line(output: str) -> str:
    return next((line.strip() for line in output.splitlines() if line.strip() and not line.startswith("Warning:")), "")



def extract_pem_certificate(output: str) -> str:
    lines = []
    in_certificate = False
    for line in output.splitlines():
        stripped = line.strip()
        if stripped == "-----BEGIN CERTIFICATE-----":
            in_certificate = True
            lines = [stripped]
            continue
        if in_certificate:
            lines.append(stripped)
            if stripped == "-----END CERTIFICATE-----":
                return "\n".join(lines) + "\n"
    return ""



def choose_reality_target(node: dict | None = None) -> str:
    target = str((node or {}).get("selected_reality_target") or "").strip().lower()
    return target or "www.example.com"



def generate_reality_materials() -> tuple[str, str, str, str]:
    generated_uuid = str(uuid.uuid4())
    private_key_obj = X25519PrivateKey.generate()
    public_key_obj = private_key_obj.public_key()
    generated_private_key = urlsafe_b64encode(
        private_key_obj.private_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PrivateFormat.Raw,
            encryption_algorithm=serialization.NoEncryption(),
        )
    ).decode().rstrip("=")
    generated_public_key = urlsafe_b64encode(
        public_key_obj.public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
    ).decode().rstrip("=")
    generated_short_id = uuid.uuid4().hex[:16]
    return generated_uuid, generated_private_key, generated_public_key, generated_short_id



_SINGBOX_RELEASE_CACHE_LOCK = threading.Lock()
_SINGBOX_RELEASE_CACHE: dict[str, Any] = {"fetched_at": 0.0, "data": None}


def apply_github_mirror(url: str, mirror_prefix: str | None = None) -> str:
    raw_url = str(url or "").strip()
    if not raw_url:
        return ""
    prefix = (
        str(mirror_prefix).strip().rstrip("/")
        if mirror_prefix is not None
        else os.getenv("NAT_WEBUI_GITHUB_MIRROR", GITHUB_MIRROR_PREFIX).strip().rstrip("/")
    )
    if not prefix:
        return raw_url
    if raw_url.startswith("https://github.com/") and not raw_url.startswith(prefix + "/"):
        return f"{prefix}/{raw_url}"
    return raw_url


def _decorate_release_with_mirror(release: dict[str, Any]) -> dict[str, Any]:
    assets_out: dict[str, dict[str, Any]] = {}
    for arch, info in (release.get("assets") or {}).items():
        assets_out[arch] = {
            "name": str(info.get("name", "")).strip(),
            "url": apply_github_mirror(str(info.get("url", "")).strip()),
        }
    amd64_info = assets_out.get("amd64") or {
        "name": str(release.get("name", "")).strip(),
        "url": apply_github_mirror(str(release.get("url", "")).strip()),
    }
    return {
        "tag": str(release.get("tag", "")).strip(),
        "assets": assets_out,
        "name": amd64_info["name"],
        "url": amd64_info["url"],
    }


def _load_disk_release_cache() -> tuple[float, dict[str, Any] | None]:
    cache_file = SINGBOX_CACHE_DIR / "latest_release.json"
    if not cache_file.exists():
        return 0.0, None
    try:
        payload = json.loads(cache_file.read_text(encoding="utf-8"))
        fetched_at = float(payload.get("fetched_at") or 0.0)
        data = payload.get("data")
        if isinstance(data, dict) and data.get("url") and data.get("name"):
            return fetched_at, data
    except Exception:
        pass
    return 0.0, None


def _save_disk_release_cache(fetched_at: float, data: dict[str, Any]) -> None:
    try:
        SINGBOX_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        cache_file = SINGBOX_CACHE_DIR / "latest_release.json"
        cache_file.write_text(
            json.dumps({"fetched_at": fetched_at, "data": data}, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    except Exception:
        pass


def clear_singbox_release_cache() -> None:
    with _SINGBOX_RELEASE_CACHE_LOCK:
        _SINGBOX_RELEASE_CACHE["fetched_at"] = 0.0
        _SINGBOX_RELEASE_CACHE["data"] = None


def _fetch_latest_singbox(*, force_refresh: bool = False) -> dict[str, Any]:
    ttl = max(60, int(os.getenv("NAT_WEBUI_SINGBOX_CACHE_TTL", str(SINGBOX_RELEASE_CACHE_TTL_SECONDS))))
    now = time.time()
    stale_fallback: dict[str, Any] | None = None

    with _SINGBOX_RELEASE_CACHE_LOCK:
        cached_data = _SINGBOX_RELEASE_CACHE.get("data")
        cached_at = float(_SINGBOX_RELEASE_CACHE.get("fetched_at") or 0.0)
        if not force_refresh and cached_data and (now - cached_at) < ttl:
            return _decorate_release_with_mirror(cached_data)
        if cached_data:
            stale_fallback = cached_data
        else:
            disk_at, disk_data = _load_disk_release_cache()
            if disk_data:
                stale_fallback = disk_data
                if not force_refresh and (now - disk_at) < ttl:
                    _SINGBOX_RELEASE_CACHE["fetched_at"] = disk_at
                    _SINGBOX_RELEASE_CACHE["data"] = disk_data
                    return _decorate_release_with_mirror(disk_data)

    req = urllib.request.Request(
        SINGBOX_RELEASE_API,
        headers={"Accept": "application/vnd.github+json", "User-Agent": "nat-webui"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.load(resp)
    except Exception as exc:
        if stale_fallback:
            return _decorate_release_with_mirror(stale_fallback)
        raise DeployError("download", f"拉取 sing-box 最新版本失败: {exc}", str(exc)) from exc

    assets = data.get("assets", []) or []
    chosen_by_arch: dict[str, dict[str, Any]] = {}
    for wanted_arch in ("amd64", "arm64", "armv7"):
        chosen = None
        for asset in assets:
            name = str(asset.get("name", ""))
            if "linux" in name and wanted_arch in name and name.endswith(".tar.gz"):
                if "musl" in name:
                    chosen = asset
                    break
                chosen = chosen or asset
        if chosen:
            chosen_by_arch[wanted_arch] = {
                "name": str(chosen.get("name", "")).strip(),
                "url": str(chosen.get("browser_download_url", "")).strip(),
            }
    if "amd64" not in chosen_by_arch:
        if stale_fallback:
            return _decorate_release_with_mirror(stale_fallback)
        raise DeployError("download", "无法找到适合的 sing-box Linux amd64 发行包", json.dumps(data, ensure_ascii=False, indent=2)[:8000])
    result = {"tag": str(data.get("tag_name", "")).strip(), "assets": chosen_by_arch, **chosen_by_arch["amd64"]}
    with _SINGBOX_RELEASE_CACHE_LOCK:
        _SINGBOX_RELEASE_CACHE["fetched_at"] = now
        _SINGBOX_RELEASE_CACHE["data"] = result
    _save_disk_release_cache(now, result)
    return _decorate_release_with_mirror(result)



def build_singbox_config(node: dict, *, generated_uuid: str, generated_private_key: str, generated_short_id: str, selected_reality_target: str) -> str:
    return build_multi_singbox_config([
        {
            "node": node,
            "generated_uuid": generated_uuid,
            "generated_private_key": generated_private_key,
            "generated_short_id": generated_short_id,
            "selected_reality_target": selected_reality_target,
        }
    ])


def build_multi_singbox_config(entries: list[dict[str, Any]]) -> str:
    inbounds = []
    for entry in entries:
        node = entry["node"]
        protocol_type = str(node.get("protocol_type") or "vless_reality_singbox")
        handler = get_protocol(protocol_type)
        if handler is None or not handler.supports_deploy:
            raise DeployError("config", f"unsupported deploy protocol: {protocol_type}", f"unsupported deploy protocol: {protocol_type}")
        materials = {
            "generated_uuid": entry["generated_uuid"],
            "generated_private_key": entry.get("generated_private_key") or "",
            "generated_short_id": entry.get("generated_short_id") or "",
            "selected_reality_target": entry["selected_reality_target"],
        }
        inbounds.append(handler.build_inbound(ProtocolBuildContext(node=node, materials=materials)))
    config = {"log": {"level": "info"}, "inbounds": inbounds, "outbounds": [{"type": "direct", "tag": "direct"}]}
    return json.dumps(config, ensure_ascii=False, indent=2)



def build_tunnel_singbox_config(node: dict, *, generated_uuid: str) -> str:
    ws_path = str(node.get("ws_path") or "/").strip() or "/"
    if not ws_path.startswith("/"):
        ws_path = f"/{ws_path}"
    config = {
        "log": {"level": "info"},
        "inbounds": [
            {
                "type": "vless",
                "tag": "vless-ws-in",
                "listen": "127.0.0.1",
                "listen_port": int(node.get("ws_port") or node.get("listen_port") or 8080),
                "users": [{"uuid": generated_uuid}],
                "transport": {"type": "ws", "path": ws_path},
            }
        ],
        "outbounds": [{"type": "direct", "tag": "direct"}],
    }
    return json.dumps(config, ensure_ascii=False, indent=2)



def build_tunnel_node_meta(node: dict, *, generated_uuid: str) -> str:
    payload = {
        "node_id": node["node_id"],
        "protocol_type": node["protocol_type"],
        "public_port": node.get("public_port") or 443,
        "listen_port": node.get("listen_port") or node.get("ws_port") or 8080,
        "ws_port": node.get("ws_port") or 8080,
        "ws_path": node.get("ws_path") or "/",
        "cf_host": node.get("cf_host"),
        "generated_uuid": generated_uuid,
        "generated_public_key": "",
        "generated_short_id": "",
        "selected_reality_target": str(node.get("cf_host") or ""),
        "agent_token": node["agent_token"],
    }
    return json.dumps(payload, ensure_ascii=False, indent=2)



def build_tunnel_vless_link(node: dict, *, generated_uuid: str) -> str:
    cf_host = str(node.get("cf_host") or "").strip().replace("https://", "").replace("http://", "").strip("/")
    ws_path = str(node.get("ws_path") or "/").strip() or "/"
    if not ws_path.startswith("/"):
        ws_path = f"/{ws_path}"
    name = urllib.parse.quote(vless_remark_for_node(node, "tunnel"), safe="")
    query = urllib.parse.urlencode(
        {
            "encryption": "none",
            "security": "tls",
            "type": "ws",
            "host": cf_host,
            "path": ws_path,
            "sni": cf_host,
        }
    )
    return f"vless://{generated_uuid}@{cf_host}:443?{query}#{name}"







def build_node_meta(node: dict, *, generated_uuid: str, generated_public_key: str, generated_short_id: str, selected_reality_target: str) -> str:
    return build_multi_node_meta([
        {
            "node": node,
            "generated_uuid": generated_uuid,
            "generated_public_key": generated_public_key,
            "generated_short_id": generated_short_id,
            "selected_reality_target": selected_reality_target,
        }
    ])


def build_multi_node_meta(entries: list[dict[str, Any]]) -> str:
    nodes = []
    for entry in entries:
        node = entry["node"]
        meta = {
            "node_id": node["node_id"],
            "protocol_type": node["protocol_type"],
            "public_port": node["public_port"],
            "listen_port": node["listen_port"],
            "selected_reality_target": entry["selected_reality_target"],
            "generated_uuid": entry["generated_uuid"],
            "generated_public_key": entry.get("generated_public_key") or "",
            "generated_short_id": entry.get("generated_short_id") or "",
            "agent_token": node["agent_token"],
        }
        certificate_pin = str(entry.get("certificate_public_key_sha256") or "").strip()
        if certificate_pin:
            meta["certificate_public_key_sha256"] = certificate_pin
        nodes.append(meta)
    payload = nodes[0].copy()
    payload["nodes"] = nodes
    return json.dumps(payload, ensure_ascii=False, indent=2)


def sync_remote_certificate_pin(executor: RemoteExecutor, node_id: str, certificate_pin: str) -> None:
    if not certificate_pin:
        return
    script = f"""python3 - <<'PYEOF'
import json
from pathlib import Path
meta_path = Path({REMOTE_META_FILE!r})
meta = json.loads(meta_path.read_text())
nodes = meta.get('nodes') or [meta]
for item in nodes:
    if item.get('node_id') == {node_id!r}:
        item['generated_public_key'] = {certificate_pin!r}
        item['certificate_public_key_sha256'] = {certificate_pin!r}
if meta.get('node_id') == {node_id!r}:
    meta['generated_public_key'] = {certificate_pin!r}
    meta['certificate_public_key_sha256'] = {certificate_pin!r}
meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + '\\n')
PYEOF"""
    executor.run(script, timeout=25)


def build_agent_script(node: dict) -> str:
    public_base_url = os.getenv("NAT_WEBUI_PUBLIC_BASE_URL", "").rstrip("/")
    if not public_base_url:
        raise DeployError("prepare", "缺少 NAT_WEBUI_PUBLIC_BASE_URL，无法生成 Agent 上报地址", "NAT_WEBUI_PUBLIC_BASE_URL is required")
    report_url = f"{public_base_url}{AGENT_REPORT_PATH}"
    public_ip = json.dumps(node["ip"], ensure_ascii=False)
    script = """#!/bin/sh
set -eu
umask 077
meta_file={meta_file}
if [ ! -f "$meta_file" ]; then
  echo "missing meta file" >&2
  exit 1
fi
if ! command -v curl >/dev/null 2>&1; then
  apk add --no-cache curl >/dev/null
fi
hostname_val=$(hostname 2>/dev/null || echo unknown)
report_time=$(date -u +%Y-%m-%dT%H:%M:%SZ)
tmp_file=$(mktemp /tmp/natctl-agent-reports.XXXXXX)
trap 'rm -f "$tmp_file"' EXIT
NAT_REPORT_TIME="$report_time" NAT_HOSTNAME="$hostname_val" python3 - <<'PYEOF' > "$tmp_file"
import json
import os
import re
import subprocess
from pathlib import Path

meta = json.loads(Path({meta_file_py}).read_text())
nodes = meta.get("nodes") or [meta]
report_time = os.environ.get("NAT_REPORT_TIME", "")
hostname = os.environ.get("NAT_HOSTNAME", "unknown")
public_ip = {public_ip}

def _cmd_out(args):
    try:
        proc = subprocess.run(args, text=True, capture_output=True, timeout=5)
        return proc.returncode, (proc.stdout or "").strip()
    except Exception:
        return 1, ""

def _check_singbox_running():
    rc, _ = _cmd_out(["pgrep", "-f", "sing-box run -c /etc/sing-box/config.json"])
    if rc == 0:
        return True
    if Path("/run/systemd/system").is_dir():
        rc, _ = _cmd_out(["systemctl", "is-active", "--quiet", "sing-box"])
        if rc == 0:
            return True
    rc, _ = _cmd_out(["rc-service", "sing-box", "status"])
    return rc == 0

def _listening_ports(proto):
    flag = "-lun" if proto == "udp" else "-ltn"
    rc, out = _cmd_out(["ss", flag])
    ports = set()
    if rc != 0:
        return None
    for line in out.splitlines()[1:]:
        parts = line.split()
        if len(parts) < 4:
            continue
        m = re.search(r":(\\d+)$", parts[3])
        if m:
            ports.add(int(m.group(1)))
    return ports

def _singbox_version():
    rc, out = _cmd_out(["/usr/local/bin/sing-box", "version"])
    if rc == 0 and out:
        first = out.splitlines()[0].strip()
        return first.replace("sing-box version ", "")
    return ""

def _system_metrics():
    metrics = {{}}
    try:
        load_raw = Path("/proc/loadavg").read_text().split()
        if load_raw:
            metrics["load_avg"] = load_raw[0]
    except Exception:
        pass
    try:
        uptime_raw = Path("/proc/uptime").read_text().split()
        if uptime_raw:
            metrics["uptime_sec"] = int(float(uptime_raw[0]))
    except Exception:
        pass
    try:
        meminfo = {{}}
        for line in Path("/proc/meminfo").read_text().splitlines():
            parts = line.split(":")
            if len(parts) == 2:
                val = parts[1].strip().split()[0]
                if val.isdigit():
                    meminfo[parts[0]] = int(val)
        host_total_bytes = meminfo.get("MemTotal", 0) * 1024
        host_avail_bytes = meminfo.get("MemAvailable", meminfo.get("MemFree", 0)) * 1024
        host_used_bytes = max(0, host_total_bytes - host_avail_bytes)

        # Container-aware cgroup v2 / v1 memory detection (prevents OpenVZ/LXC NAT VPS from reporting host RAM)
        cg_limit_bytes = 0
        cg_used_bytes = 0
        max_sane_bytes = 1 << 40  # 1 TiB sentinel filter
        cg2_max = Path("/sys/fs/cgroup/memory.max")
        cg1_max = Path("/sys/fs/cgroup/memory/memory.limit_in_bytes")
        if cg2_max.exists():
            raw_max = cg2_max.read_text().strip()
            if raw_max.isdigit():
                val = int(raw_max)
                if 0 < val < max_sane_bytes:
                    cg_limit_bytes = val
                    cg2_cur = Path("/sys/fs/cgroup/memory.current")
                    if cg2_cur.exists():
                        cur_raw = cg2_cur.read_text().strip()
                        if cur_raw.isdigit():
                            cg_used_bytes = int(cur_raw)
                            cg2_stat = Path("/sys/fs/cgroup/memory.stat")
                            if cg2_stat.exists():
                                for sline in cg2_stat.read_text().splitlines():
                                    sparts = sline.split()
                                    if len(sparts) == 2 and sparts[0] == "inactive_file" and sparts[1].isdigit():
                                        cg_used_bytes = max(0, cg_used_bytes - int(sparts[1]))
                                        break
        elif cg1_max.exists():
            raw_max = cg1_max.read_text().strip()
            if raw_max.isdigit():
                val = int(raw_max)
                if 0 < val < max_sane_bytes:
                    cg_limit_bytes = val
                    cg1_cur = Path("/sys/fs/cgroup/memory/memory.usage_in_bytes")
                    if cg1_cur.exists():
                        cur_raw = cg1_cur.read_text().strip()
                        if cur_raw.isdigit():
                            cg_used_bytes = int(cur_raw)

        if cg_limit_bytes > 0 and (host_total_bytes == 0 or cg_limit_bytes < host_total_bytes):
            eff_total = cg_limit_bytes
            eff_used = min(cg_used_bytes, eff_total) if cg_used_bytes > 0 else min(host_used_bytes, eff_total)
        else:
            eff_total = host_total_bytes
            eff_used = host_used_bytes
        if eff_total > 0:
            metrics["mem_total_mb"] = round(eff_total / (1024 * 1024))
            metrics["mem_used_mb"] = round(max(0, eff_used) / (1024 * 1024))
    except Exception:
        pass
    return metrics

singbox_running = _check_singbox_running()
tcp_ports = _listening_ports("tcp")
udp_ports = _listening_ports("udp")
sb_version = _singbox_version()
sys_metrics = _system_metrics()

for item in nodes:
    proto = str(item.get("protocol_type") or "")
    lport = item.get("listen_port")
    port_listening = True
    try:
        lport_int = int(lport) if lport else 0
    except (TypeError, ValueError):
        lport_int = 0
    if lport_int > 0:
        port_set = udp_ports if proto in ("hysteria2", "tuic") else tcp_ports
        if port_set is not None:
            port_listening = lport_int in port_set
    if not singbox_running:
        overall_status = "offline"
    elif not port_listening:
        overall_status = "degraded"
    else:
        overall_status = "online"
    payload = {{
        "node_id": item["node_id"],
        "agent_token": item["agent_token"],
        "overall_status": overall_status,
        "singbox_running": singbox_running,
        "port_listening": port_listening,
        "singbox_version": sb_version,
        "report_time": report_time,
        "hostname": hostname,
        "public_ip": public_ip,
        "public_port": item.get("public_port"),
        "listen_port": item.get("listen_port"),
        "protocol_type": proto,
        "generated_uuid": item.get("generated_uuid"),
        "generated_public_key": item.get("generated_public_key"),
        "certificate_public_key_sha256": item.get("certificate_public_key_sha256"),
        "generated_short_id": item.get("generated_short_id"),
        "selected_reality_target": item.get("selected_reality_target"),
        **sys_metrics,
    }}
    print(json.dumps(payload, ensure_ascii=False))
PYEOF
while IFS= read -r payload; do
  [ -n "$payload" ] || continue
  printf '%s' "$payload" | curl -fsS -H 'Content-Type: application/json' --data-binary @- {report_url} >/dev/null
done < "$tmp_file"
"""
    return script.format(
        meta_file=shell_quote(REMOTE_META_FILE),
        meta_file_py=repr(REMOTE_META_FILE),
        public_ip=public_ip,
        report_url=shell_quote(report_url),
    )


def build_remote_script(
    node: dict,
    *,
    singbox_config: str,
    node_meta: str,
    agent_script: str,
    singbox_archive_url: str,
    singbox_archive_name: str,
    singbox_assets: dict[str, dict[str, str]] | None = None,
    listen_checks: list[tuple[str, int]] | None = None,
) -> str:
    cron_block = "* * * * * /opt/natctl/agent/report.sh >> /opt/natctl/logs/agent.log 2>&1"
    assets = singbox_assets or {}
    amd64_url = apply_github_mirror(assets.get("amd64", {}).get("url") or singbox_archive_url)
    arm64_url = apply_github_mirror(assets.get("arm64", {}).get("url") or amd64_url)
    armv7_url = apply_github_mirror(assets.get("armv7", {}).get("url") or amd64_url)
    fw_ports: list[tuple[int, str]] = []
    seen_fw: set[tuple[int, str]] = set()
    port_sources = list(listen_checks) if listen_checks else [(str(node.get("protocol_type") or "vless_reality_singbox"), int(node["listen_port"]))]
    for fw_proto, fw_port in port_sources:
        p_num = int(fw_port)
        p_name = str(fw_proto or "")
        transports = ("udp",) if p_name in {"hysteria2", "tuic"} else (("tcp", "udp") if p_name == "ss2022" else ("tcp",))
        for tr in transports:
            key = (p_num, tr)
            if key not in seen_fw:
                seen_fw.add(key)
                fw_ports.append(key)
    ufw_allow_cmds = "\n".join(
        f"          ufw allow {p_num}/{tr} comment 'natxyz sing-box' >/dev/null 2>&1 || true\n"
        f"          echo 'INFO: ufw allowed {p_num}/{tr}'"
        for p_num, tr in fw_ports
    )
    firewalld_allow_cmds = "\n".join(
        f"          firewall-cmd --permanent --add-port={p_num}/{tr} >/dev/null 2>&1 || true\n"
        f"          echo 'INFO: firewalld allowed {p_num}/{tr}'"
        for p_num, tr in fw_ports
    )
    extra_port_checks = ""
    if listen_checks and len(listen_checks) > 1:
        check_lines = []
        for check_proto, check_port in listen_checks:
            flag = "-lun" if check_proto in {"hysteria2", "tuic"} else "-ltn"
            check_lines.append(
                f"          if ! ss {flag} | awk '{{print $4}}' | grep -Eq '(^|:){int(check_port)}$'; then "
                f"echo 'ERROR: sing-box is not listening on {check_proto} port {int(check_port)}'; rollback_singbox; exit 1; fi"
            )
            if check_proto == "ss2022":
                check_lines.append(
                    f"          if ! ss -lun | awk '{{print $4}}' | grep -Eq '(^|:){int(check_port)}$'; then "
                    f"echo 'WARN: ss2022 UDP listener not detected on port {int(check_port)}'; fi"
                )
        extra_port_checks = "\n" + "\n".join(check_lines)
    openrc_script = textwrap.dedent(
        """\
        #!/sbin/openrc-run
        description="sing-box NAT WebUI service"
        command="/usr/local/bin/sing-box"
        command_args="run -c /etc/sing-box/config.json"
        command_background="yes"
        pidfile="/run/sing-box.pid"
        __GOMEMLIMIT_OPENRC__
        depend() {
          need net
        }
        """
    )
    systemd_script = textwrap.dedent(
        """\
        [Unit]
        Description=sing-box NAT WebUI service
        After=network-online.target
        Wants=network-online.target

        [Service]
        __GOMEMLIMIT_SYSTEMD__ExecStart=/usr/local/bin/sing-box run -c /etc/sing-box/config.json
        Restart=on-failure
        RestartSec=3
        LimitNOFILE=1048576

        [Install]
        WantedBy=multi-user.target
        """
    )
    return textwrap.dedent(
        f"""\
        set -eu
        mkdir -p {shell_quote(REMOTE_BIN_DIR)} {shell_quote(REMOTE_AGENT_DIR)} {shell_quote(REMOTE_STATE_DIR)} {shell_quote(REMOTE_LOG_DIR)} {shell_quote(REMOTE_SINGBOX_DIR)} /tmp/natctl-singbox /etc/systemd/system
        if command -v apk >/dev/null 2>&1; then
          apk add --no-cache curl ca-certificates tar gzip python3 coreutils iproute2 openssl >/dev/null
        elif command -v apt-get >/dev/null 2>&1; then
          export DEBIAN_FRONTEND=noninteractive
          apt-get update -y >/dev/null
          apt-get install -y curl ca-certificates tar gzip python3 coreutils iproute2 cron openssl >/dev/null
        else
          echo 'ERROR: unsupported package manager'
          exit 1
        fi
        if ! command -v python3 >/dev/null 2>&1; then
          echo 'ERROR: python3 install failed or unavailable'
          exit 1
        fi
        if ! command -v sing-box >/dev/null 2>&1; then
          echo 'INFO: sing-box missing, downloading release package'
          rm -rf /tmp/natctl-singbox/*
          sb_arch=$(uname -m)
          case "$sb_arch" in
            x86_64|amd64) sb_dl_url={shell_quote(amd64_url)} ;;
            aarch64|arm64) sb_dl_url={shell_quote(arm64_url)} ;;
            armv7l|armv7*) sb_dl_url={shell_quote(armv7_url)} ;;
            *) echo "ERROR: unsupported arch $sb_arch"; exit 1 ;;
          esac
          curl -fsSL --retry 3 --retry-delay 2 --connect-timeout 10 --max-time 120 "$sb_dl_url" -o /tmp/natctl-singbox/{shell_quote(singbox_archive_name)}
          tar -xzf /tmp/natctl-singbox/{shell_quote(singbox_archive_name)} -C /tmp/natctl-singbox
          bin_path=$(find /tmp/natctl-singbox -type f -name sing-box | head -n 1)
          if [ -z "$bin_path" ]; then
            echo 'ERROR: sing-box binary not found in archive'
            exit 1
          fi
          install -m 0755 "$bin_path" /usr/local/bin/sing-box
        fi
        detect_effective_mem_mb() {{
          host_kb=$(awk '/^MemTotal:/ {{print $2; exit}}' /proc/meminfo 2>/dev/null || echo 0)
          host_mb=$((host_kb / 1024))
          cg_bytes=0
          if [ -r /sys/fs/cgroup/memory.max ]; then
            raw_cg=$(cat /sys/fs/cgroup/memory.max 2>/dev/null || true)
            case "$raw_cg" in
              ''|*[!0-9]*) ;;
              *) cg_bytes="$raw_cg" ;;
            esac
          elif [ -r /sys/fs/cgroup/memory/memory.limit_in_bytes ]; then
            raw_cg=$(cat /sys/fs/cgroup/memory/memory.limit_in_bytes 2>/dev/null || true)
            case "$raw_cg" in
              ''|*[!0-9]*) ;;
              *) cg_bytes="$raw_cg" ;;
            esac
          fi
          eff_mb="$host_mb"
          if [ "$cg_bytes" -gt 0 ] 2>/dev/null && [ "$cg_bytes" -lt 1099511627776 ] 2>/dev/null; then
            cg_mb=$((cg_bytes / 1048576))
            if [ "$cg_mb" -gt 0 ] && [ "$eff_mb" -eq 0 -o "$cg_mb" -lt "$eff_mb" ]; then
              eff_mb="$cg_mb"
            fi
          fi
          echo "$eff_mb"
        }}
        eff_mem_mb=$(detect_effective_mem_mb)
        SB_GOMEMLIMIT=""
        if [ "$eff_mem_mb" -gt 0 ] 2>/dev/null && [ "$eff_mem_mb" -le 384 ] 2>/dev/null; then
          SB_GOMEMLIMIT="96MiB"
        elif [ "$eff_mem_mb" -gt 0 ] 2>/dev/null && [ "$eff_mem_mb" -le 640 ] 2>/dev/null; then
          SB_GOMEMLIMIT="128MiB"
        fi
        echo "INFO: detected effective container memory ${{eff_mem_mb}}MB (GOMEMLIMIT=${{SB_GOMEMLIMIT:-unset}})"
        SB_GOMEMLIMIT="$SB_GOMEMLIMIT" python3 - <<'PYEOF'
import os
from pathlib import Path
gomem = os.environ.get("SB_GOMEMLIMIT", "").strip()
systemd_tpl = {systemd_script!r}
openrc_tpl = {openrc_script!r}
systemd_out = systemd_tpl.replace("__GOMEMLIMIT_SYSTEMD__", f"Environment=GOMEMLIMIT={{gomem}}\\n" if gomem else "")
openrc_out = openrc_tpl.replace("__GOMEMLIMIT_OPENRC__", f'export GOMEMLIMIT="{{gomem}}"' if gomem else "")
Path({REMOTE_MARK_FILE!r}).write_text({(MARK_CONTENT + chr(10))!r})
Path({(REMOTE_SINGBOX_CONFIG + ".new")!r}).write_text({(singbox_config + chr(10))!r})
Path({REMOTE_META_FILE!r}).write_text({(node_meta + chr(10))!r})
Path({REMOTE_AGENT_SCRIPT!r}).write_text({agent_script!r})
Path('/etc/init.d/sing-box').write_text(openrc_out)
Path('/etc/systemd/system/sing-box.service').write_text(systemd_out)
PYEOF
        if grep -Eq '"type": "(hysteria2|anytls|tuic)"' {shell_quote(REMOTE_SINGBOX_CONFIG + ".new")}; then
          if ! command -v openssl >/dev/null 2>&1; then
            echo 'ERROR: openssl unavailable for self-signed certificate'
            rm -f {shell_quote(REMOTE_SINGBOX_CONFIG + ".new")}
            exit 1
          fi
          python3 - <<'PYEOF_CERTS'
import json
import subprocess
from pathlib import Path

cfg = json.load(open({(REMOTE_SINGBOX_CONFIG + ".new")!r}))
cert_specs = []
for inbound in cfg.get('inbounds', []):
    inbound_type = inbound.get('type')
    if inbound_type not in {'hysteria2', 'anytls', 'tuic'}:
        continue
    tls = inbound.get('tls') or {{}}
    cert_path = tls.get('certificate_path')
    key_path = tls.get('key_path')
    server_name = tls.get('server_name') or 'www.example.com'
    if cert_path and key_path:
        cert_specs.append((str(cert_path), str(key_path), str(server_name)))

for cert_path, key_path, server_name in cert_specs:
    cert_file = Path(cert_path)
    key_file = Path(key_path)
    need_generate = not cert_file.exists() or not key_file.exists() or cert_file.stat().st_size == 0 or key_file.stat().st_size == 0
    if not need_generate:
        subject = subprocess.run(['openssl', 'x509', '-in', cert_path, '-noout', '-subject'], text=True, capture_output=True)
        san = subprocess.run(['openssl', 'x509', '-in', cert_path, '-noout', '-ext', 'subjectAltName'], text=True, capture_output=True)
        need_generate = f'CN = {{server_name}}' not in subject.stdout or f'DNS:{{server_name}}' not in san.stdout
    if not need_generate:
        continue
    help_text = subprocess.run(['openssl', 'req', '-help'], text=True, capture_output=True).stdout + subprocess.run(['openssl', 'req', '-help'], text=True, capture_output=True).stderr
    if '-addext' in help_text:
        subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-keyout', key_path, '-out', cert_path, '-days', '3650', '-subj', f'/CN={{server_name}}', '-addext', f'subjectAltName = DNS:{{server_name}}'], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    else:
        conf_path = '/tmp/natwebui-openssl.cnf'
        Path(conf_path).write_text(f"[req]\\ndistinguished_name=req_distinguished_name\\nx509_extensions=v3_req\\nprompt=no\\n[req_distinguished_name]\\nCN={{server_name}}\\n[v3_req]\\nsubjectAltName=DNS:{{server_name}}\\n")
        subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-keyout', key_path, '-out', cert_path, '-days', '3650', '-config', conf_path], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    key_file.chmod(0o600)
PYEOF_CERTS
        fi
        if ! /usr/local/bin/sing-box check -c {shell_quote(REMOTE_SINGBOX_CONFIG + ".new")} >/opt/natctl/logs/sing-box-check.log 2>&1; then
          echo 'ERROR: sing-box config check failed (existing service untouched)'
          cat /opt/natctl/logs/sing-box-check.log
          rm -f {shell_quote(REMOTE_SINGBOX_CONFIG + ".new")}
          exit 1
        fi
        if [ -f {shell_quote(REMOTE_SINGBOX_CONFIG)} ]; then
          cp -f {shell_quote(REMOTE_SINGBOX_CONFIG)} {shell_quote(REMOTE_SINGBOX_CONFIG + ".bak")}
        fi
        mv -f {shell_quote(REMOTE_SINGBOX_CONFIG + ".new")} {shell_quote(REMOTE_SINGBOX_CONFIG)}
        if grep -Eq '"type": "(hysteria2|tuic)"' {shell_quote(REMOTE_SINGBOX_CONFIG)}; then
          if command -v sysctl >/dev/null 2>&1; then
            sysctl -w net.core.rmem_max=8388608 >/dev/null 2>&1 || true
            sysctl -w net.core.wmem_max=8388608 >/dev/null 2>&1 || true
            sysctl -w net.core.default_qdisc=fq >/dev/null 2>&1 || true
            sysctl -w net.ipv4.tcp_congestion_control=bbr >/dev/null 2>&1 || true
          fi
        fi
        rollback_singbox() {{
          if [ -f {shell_quote(REMOTE_SINGBOX_CONFIG + ".bak")} ]; then
            echo 'WARN: restoring previous sing-box config from backup'
            cp -f {shell_quote(REMOTE_SINGBOX_CONFIG + ".bak")} {shell_quote(REMOTE_SINGBOX_CONFIG)}
            if command -v systemctl >/dev/null 2>&1 && [ -d /run/systemd/system ]; then
              systemctl restart sing-box >/dev/null 2>&1 || true
            elif command -v rc-service >/dev/null 2>&1; then
              rc-service sing-box restart >/dev/null 2>&1 || true
            fi
          fi
        }}
        chmod +x {shell_quote(REMOTE_AGENT_SCRIPT)} /etc/init.d/sing-box
        if command -v systemctl >/dev/null 2>&1 && [ -d /run/systemd/system ]; then
          systemctl stop sing-box >/dev/null 2>&1 || true
        fi
        if command -v rc-service >/dev/null 2>&1; then
          rc-service sing-box stop >/dev/null 2>&1 || true
        fi
        sleep 1
        if command -v ss >/dev/null 2>&1; then
          ss_listen_args='{"-lunp" if str(node.get("protocol_type") or "") in {"hysteria2", "tuic"} else "-ltnp"}'
          ss_check_args='{"-lun" if str(node.get("protocol_type") or "") in {"hysteria2", "tuic"} else "-ltn"}'
          port_pids=$(ss $ss_listen_args 2>/dev/null | awk '$4 ~ /:{int(node["listen_port"])}$/ {{print $0}}' | sed -En 's/.*pid=([0-9][0-9]*).*/\1/p' | sort -u)
          for pid in $port_pids; do
            cmdline=$(tr '\0' ' ' < "/proc/$pid/cmdline" 2>/dev/null || true)
            case "$cmdline" in
              *'/usr/local/bin/sing-box run -c /etc/sing-box/config.json'*|*'sing-box run -c /etc/sing-box/config.json'*)
                echo "INFO: stopping stale NAT WebUI sing-box process $pid on port {int(node["listen_port"])}"
                kill "$pid" 2>/dev/null || true
                ;;
              *)
                echo "ERROR: port {int(node["listen_port"])} is occupied by non-NAT-WebUI process: $pid $cmdline"
                ss $ss_listen_args 2>/dev/null | awk '$4 ~ /:{int(node["listen_port"])}$/ {{print $0}}' || true
                rollback_singbox
                exit 1
                ;;
            esac
          done
          sleep 1
          if ss $ss_listen_args 2>/dev/null | awk '$4 ~ /:{int(node["listen_port"])}$/ {{print $0}}' | grep -q .; then
            echo 'ERROR: sing-box listen port is still occupied after cleanup'
            ss $ss_listen_args 2>/dev/null | awk '$4 ~ /:{int(node["listen_port"])}$/ {{print $0}}' || true
            rollback_singbox
            exit 1
          fi
        else
          pkill -f 'sing-box run -c /etc/sing-box/config.json' 2>/dev/null || true
          sleep 1
        fi
        if command -v systemctl >/dev/null 2>&1 && [ -d /run/systemd/system ]; then
          systemctl daemon-reload >/dev/null 2>&1 || true
          systemctl enable sing-box >/dev/null 2>&1 || true
          systemctl restart sing-box >/dev/null 2>&1 || true
          if command -v crontab >/dev/null 2>&1; then
            systemctl enable --now cron >/dev/null 2>&1 || systemctl enable --now crond >/dev/null 2>&1 || true
          fi
          sleep 1
          if ! systemctl is-active --quiet sing-box; then
            echo 'ERROR: sing-box systemd service is not active'
            systemctl status sing-box --no-pager 2>/dev/null || true
            journalctl -u sing-box -n 80 --no-pager 2>/dev/null || true
            rollback_singbox
            exit 1
          fi
        elif command -v rc-service >/dev/null 2>&1; then
          rc-update add sing-box default >/dev/null 2>&1 || true
          rc-service sing-box restart >/dev/null 2>&1 || rc-service sing-box start >/dev/null 2>&1 || true
          sleep 1
          if ! rc-service sing-box status >/dev/null 2>&1; then
            echo 'ERROR: sing-box OpenRC service is not running'
            tail -80 /opt/natctl/logs/sing-box.log 2>/dev/null || true
            rollback_singbox
            exit 1
          fi
        else
          pkill -f 'sing-box run -c /etc/sing-box/config.json' 2>/dev/null || true
          if [ -n "$SB_GOMEMLIMIT" ]; then
            GOMEMLIMIT="$SB_GOMEMLIMIT" nohup /usr/local/bin/sing-box run -c /etc/sing-box/config.json >/opt/natctl/logs/sing-box.log 2>&1 &
          else
            nohup /usr/local/bin/sing-box run -c /etc/sing-box/config.json >/opt/natctl/logs/sing-box.log 2>&1 &
          fi
          sleep 1
          if ! pgrep -f 'sing-box run -c /etc/sing-box/config.json' >/dev/null 2>&1; then
            echo 'ERROR: sing-box process exited after start'
            tail -80 /opt/natctl/logs/sing-box.log 2>/dev/null || true
            rollback_singbox
            exit 1
          fi
        fi
        if command -v ss >/dev/null 2>&1; then
          if ! ss $ss_check_args | awk '{{print $4}}' | grep -Eq '(^|:){int(node["listen_port"])}$'; then
            echo 'ERROR: sing-box is not listening on port {int(node["listen_port"])}'
            ss $ss_listen_args 2>/dev/null || ss $ss_check_args 2>/dev/null || true
            rollback_singbox
            exit 1
          fi{extra_port_checks}
        fi
        if command -v ufw >/dev/null 2>&1 && ufw status 2>/dev/null | grep -qi 'Status: active'; then
{ufw_allow_cmds}
        elif command -v firewall-cmd >/dev/null 2>&1 && firewall-cmd --state >/dev/null 2>&1; then
{firewalld_allow_cmds}
          firewall-cmd --reload >/dev/null 2>&1 || true
        fi
        if ! command -v crontab >/dev/null 2>&1; then
          echo 'ERROR: crontab is unavailable; cannot install Agent report schedule'
          exit 1
        fi
        if ! (crontab -l 2>/dev/null | grep -v 'NAT-WEBUI-AGENT' | grep -v '/opt/natctl/agent/report.sh'; \
          echo '# BEGIN NAT-WEBUI-AGENT'; \
          echo {shell_quote(cron_block)}; \
          echo '# END NAT-WEBUI-AGENT') | crontab -; then
          echo 'ERROR: failed to install Agent report schedule'
          exit 1
        fi
        if ! crontab -l 2>/dev/null | grep -Fqx {shell_quote(cron_block)}; then
          echo 'ERROR: Agent report schedule verification failed'
          crontab -l 2>/dev/null || true
          exit 1
        fi
        {shell_quote(REMOTE_AGENT_SCRIPT)} >/opt/natctl/logs/agent-once.log 2>&1 || true
        echo 'OK: deploy finished'
        """
    )

def build_tunnel_remote_script(
    node: dict,
    *,
    singbox_config: str,
    node_meta: str,
    agent_script: str,
    singbox_assets: dict[str, dict[str, str]],
) -> str:
    cron_block = "* * * * * /opt/natctl/agent/report.sh >> /opt/natctl/logs/agent.log 2>&1"
    cf_token = str(node.get("cf_tunnel_token") or "").strip()
    listen_port = int(node.get("ws_port") or node.get("listen_port") or 8080)
    amd64_url = apply_github_mirror(singbox_assets.get("amd64", {}).get("url", ""))
    arm64_url = apply_github_mirror(singbox_assets.get("arm64", {}).get("url", amd64_url))
    armv7_url = apply_github_mirror(singbox_assets.get("armv7", {}).get("url", amd64_url))
    cf_base_url = apply_github_mirror("https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-")
    openrc_singbox = textwrap.dedent("""\
        #!/sbin/openrc-run
        name="sing-box"
        command="/usr/local/bin/sing-box"
        command_args="run -c /etc/sing-box/config.json"
        command_background="yes"
        pidfile="/run/sing-box.pid"
        depend() { need net; }
        """)
    openrc_cloudflared = textwrap.dedent("""\
        #!/sbin/openrc-run
        name="cloudflared-tunnel"
        command="/usr/local/bin/cloudflared"
        command_args="tunnel run --token-file /etc/cloudflared/token"
        command_background="yes"
        pidfile="/run/cloudflared-tunnel.pid"
        depend() { need net; }
        """)
    systemd_singbox = textwrap.dedent("""\
        [Unit]
        Description=sing-box tunnel service
        After=network-online.target
        Wants=network-online.target

        [Service]
        ExecStart=/usr/local/bin/sing-box run -c /etc/sing-box/config.json
        Restart=on-failure
        RestartSec=3
        LimitNOFILE=1048576

        [Install]
        WantedBy=multi-user.target
        """)
    systemd_cloudflared = textwrap.dedent("""\
        [Unit]
        Description=Cloudflare Tunnel
        After=network-online.target
        Wants=network-online.target

        [Service]
        ExecStart=/usr/local/bin/cloudflared tunnel run --token-file /etc/cloudflared/token
        Restart=on-failure
        RestartSec=5

        [Install]
        WantedBy=multi-user.target
        """)
    return textwrap.dedent(
        f"""\
        set -eu
        mkdir -p {shell_quote(REMOTE_BIN_DIR)} {shell_quote(REMOTE_AGENT_DIR)} {shell_quote(REMOTE_STATE_DIR)} {shell_quote(REMOTE_LOG_DIR)} {shell_quote(REMOTE_SINGBOX_DIR)} /etc/cloudflared /tmp/natctl-singbox
        if command -v apk >/dev/null 2>&1; then
          apk add --no-cache curl ca-certificates tar gzip python3 coreutils >/dev/null
        elif command -v apt-get >/dev/null 2>&1; then
          export DEBIAN_FRONTEND=noninteractive
          apt-get update -y >/dev/null
          apt-get install -y curl ca-certificates tar gzip python3 coreutils >/dev/null
        else
          echo 'ERROR: unsupported package manager'
          exit 1
        fi
        if ! command -v python3 >/dev/null 2>&1; then
          echo 'ERROR: python3 install failed or unavailable'
          exit 1
        fi
        arch=$(uname -m)
        case "$arch" in
          x86_64|amd64) sb_url={shell_quote(amd64_url)}; cf_arch=amd64 ;;
          aarch64|arm64) sb_url={shell_quote(arm64_url)}; cf_arch=arm64 ;;
          armv7l|armv7*) sb_url={shell_quote(armv7_url)}; cf_arch=arm ;;
          *) echo "ERROR: unsupported arch $arch"; exit 1 ;;
        esac
        if ! command -v sing-box >/dev/null 2>&1; then
          echo 'INFO: sing-box missing, downloading release package'
          curl -fsSL --retry 3 --retry-delay 2 --connect-timeout 10 --max-time 120 "$sb_url" -o /tmp/natctl-singbox/sing-box.tar.gz
          tar -xzf /tmp/natctl-singbox/sing-box.tar.gz -C /tmp/natctl-singbox
          bin_path=$(find /tmp/natctl-singbox -type f -name sing-box | head -n 1)
          if [ -z "$bin_path" ]; then
            echo 'ERROR: sing-box binary not found in archive'
            exit 1
          fi
          install -m 0755 "$bin_path" /usr/local/bin/sing-box
        fi
        if ! command -v cloudflared >/dev/null 2>&1; then
          curl -fsSL --retry 3 --retry-delay 2 --connect-timeout 10 --max-time 120 -o /usr/local/bin/cloudflared "{cf_base_url}$cf_arch"
          chmod +x /usr/local/bin/cloudflared
        fi
        python3 - <<'PYEOF'
from pathlib import Path
Path({REMOTE_MARK_FILE!r}).write_text({(MARK_CONTENT + chr(10))!r})
Path({REMOTE_SINGBOX_CONFIG!r}).write_text({(singbox_config + chr(10))!r})
Path({REMOTE_META_FILE!r}).write_text({(node_meta + chr(10))!r})
Path({REMOTE_AGENT_SCRIPT!r}).write_text({agent_script!r})
Path('/etc/cloudflared/token').write_text({(cf_token + chr(10))!r})
Path('/etc/init.d/sing-box').write_text({openrc_singbox!r})
Path('/etc/init.d/cloudflared-tunnel').write_text({openrc_cloudflared!r})
Path('/etc/systemd/system/sing-box.service').write_text({systemd_singbox!r})
Path('/etc/systemd/system/cloudflared-tunnel.service').write_text({systemd_cloudflared!r})
PYEOF
        chmod 600 /etc/cloudflared/token
        chmod +x {shell_quote(REMOTE_AGENT_SCRIPT)} /etc/init.d/sing-box /etc/init.d/cloudflared-tunnel 2>/dev/null || true
        if command -v systemctl >/dev/null 2>&1; then
          systemctl daemon-reload
          systemctl enable --now sing-box.service >/dev/null 2>&1 || true
          systemctl enable --now cloudflared-tunnel.service >/dev/null 2>&1 || true
          systemctl restart sing-box.service cloudflared-tunnel.service
          sleep 2
          systemctl is-active --quiet sing-box.service
          systemctl is-active --quiet cloudflared-tunnel.service
        elif command -v rc-service >/dev/null 2>&1; then
          rc-update add sing-box default >/dev/null 2>&1 || true
          rc-update add cloudflared-tunnel default >/dev/null 2>&1 || true
          rc-service sing-box restart >/dev/null 2>&1 || rc-service sing-box start >/dev/null 2>&1
          rc-service cloudflared-tunnel restart >/dev/null 2>&1 || rc-service cloudflared-tunnel start >/dev/null 2>&1
        else
          /usr/local/bin/sing-box run -c /etc/sing-box/config.json >{shell_quote(REMOTE_LOG_DIR)}/sing-box.log 2>&1 &
          /usr/local/bin/cloudflared tunnel run --token-file /etc/cloudflared/token >{shell_quote(REMOTE_LOG_DIR)}/cloudflared.log 2>&1 &
        fi
        if ! command -v crontab >/dev/null 2>&1; then
          echo 'ERROR: crontab is unavailable; cannot install Agent report schedule'
          exit 1
        fi
        if ! (crontab -l 2>/dev/null | grep -v 'NAT-WEBUI-AGENT' | grep -v '/opt/natctl/agent/report.sh'; \
          echo '# BEGIN NAT-WEBUI-AGENT'; \
          echo {shell_quote(cron_block)}; \
          echo '# END NAT-WEBUI-AGENT') | crontab - 2>/dev/null; then
          echo 'ERROR: failed to install Agent report schedule'
          exit 1
        fi
        if ! crontab -l 2>/dev/null | grep -Fqx {shell_quote(cron_block)}; then
          echo 'ERROR: Agent report schedule verification failed'
          crontab -l 2>/dev/null || true
          exit 1
        fi
        if command -v ss >/dev/null 2>&1; then
          ss -ltn | grep -q ":{listen_port} "
        elif command -v netstat >/dev/null 2>&1; then
          netstat -ltn | grep -q ":{listen_port} "
        fi
        echo 'OK: tunnel deploy finished'
        """
    )




def build_vless_link(node: dict, *, generated_uuid: str, generated_public_key: str, generated_short_id: str, selected_reality_target: str) -> str:
    public_host = normalize_host_value(str(node.get("ip") or ""))
    if not public_host:
        public_host = str(node.get("ip") or "").strip()
    return replace_vless_fragment(
        (
            f"vless://{generated_uuid}@{public_host}:{node['public_port']}"
            f"?security=reality&sni={selected_reality_target}&pbk={generated_public_key}"
            f"&sid={generated_short_id}&type=tcp&flow=xtls-rprx-vision"
        ),
        vless_remark_for_node(node, allow_lookup=True),
    )



def run_multi_real_deploy(nodes: list[dict], *, chain_entries: list[dict[str, Any]] | None = None) -> DeployResult:
    if not nodes:
        raise DeployError("prepare", "没有可部署节点", "empty node list")
    primary_node = nodes[0]
    entries = []
    for item in nodes:
        generated_uuid, generated_private_key, generated_public_key, generated_short_id = generate_reality_materials()
        if str(item.get("protocol_type") or "") == "ss2022":
            generated_uuid = generate_ss2022_psk()
        selected_reality_target = choose_reality_target(item)
        entries.append(
            {
                "node": item,
                "generated_uuid": generated_uuid,
                "generated_private_key": generated_private_key,
                "generated_public_key": generated_public_key,
                "generated_short_id": generated_short_id,
                "selected_reality_target": selected_reality_target,
            }
        )
    singbox_config = build_multi_singbox_config(entries)
    if chain_entries:
        from .chain_deployer import build_front_chain_config

        cfg_obj = json.loads(singbox_config)
        for chain_item in chain_entries:
            try:
                cfg_obj = build_front_chain_config(
                    cfg_obj,
                    chain_tag=str(chain_item["chain_tag"]),
                    chain_uuid=str(chain_item["chain_uuid"]),
                    backend=chain_item["backend"],
                )
            except Exception:
                continue
        singbox_config = json.dumps(cfg_obj, ensure_ascii=False, indent=2)
    node_meta = build_multi_node_meta(entries)
    agent_script = build_agent_script(primary_node)
    singbox_release = _fetch_latest_singbox()
    logs: list[str] = []

    def add(stage: str, output: str) -> None:
        logs.append(f"[stage] {stage}\n{output}".rstrip())

    executor = RemoteExecutor(
        host=str(primary_node["ip"]),
        port=int(primary_node["ssh_port"]),
        user=str(primary_node["ssh_user"]),
        password=str(primary_node["ssh_password"]),
    )
    try:
        add("ssh_probe", executor.run("echo CONNECTED", timeout=25))
    except Exception as exc:
        raw = "\n".join(logs + [f"SSH probe failed: {exc}"])
        raise DeployError("ssh_probe", "SSH 连接失败", raw)
    try:
        add("system_probe", executor.run("uname -a; cat /etc/alpine-release 2>/dev/null || cat /etc/os-release", timeout=30))
    except Exception as exc:
        raw = "\n".join(logs + [f"System probe failed: {exc}"])
        raise DeployError("system_probe", "系统探测失败", raw)
    try:
        listen_checks = [
            (str(entry["node"].get("protocol_type") or "vless_reality_singbox"), int(entry["node"]["listen_port"]))
            for entry in entries
        ]
        remote_script = build_remote_script(
            primary_node,
            singbox_config=singbox_config,
            node_meta=node_meta,
            agent_script=agent_script,
            singbox_archive_url=singbox_release["url"],
            singbox_archive_name=singbox_release["name"],
            singbox_assets=singbox_release.get("assets", {}),
            listen_checks=listen_checks,
        )
        add("deploy", executor.run(remote_script, timeout=420))
    except Exception as exc:
        raw = "\n".join(logs + [f"Deploy failed: {exc}"])
        raise DeployError("deploy", "远端部署失败", raw)

    node_results = []
    for entry in entries:
        node = entry["node"]
        handler = get_protocol(str(node.get("protocol_type") or "vless_reality_singbox"))
        context = ProtocolBuildContext(
            node=node,
            materials={
                "generated_uuid": entry["generated_uuid"],
                "generated_public_key": entry.get("generated_public_key") or "",
                "generated_short_id": entry.get("generated_short_id") or "",
                "certificate_public_key_sha256": entry.get("certificate_public_key_sha256") or "",
                "selected_reality_target": entry["selected_reality_target"],
                "remark": vless_remark_for_node(node, allow_lookup=True),
            },
        )
        protocol_type = str(node.get("protocol_type") or "vless_reality_singbox")
        if handler and protocol_type in {"hysteria2", "anytls", "tuic"}:
            cert_map = {
                "anytls": "/etc/sing-box/anytls-cert.pem",
                "hysteria2": "/etc/sing-box/hysteria2-cert.pem",
                "tuic": "/etc/sing-box/tuic-cert.pem",
            }
            cert_file = cert_map[protocol_type]
            try:
                certificate_output = executor.run(f"openssl x509 -in {cert_file} -pubkey -noout 2>/dev/null | openssl pkey -pubin -outform DER 2>/dev/null | openssl dgst -sha256 -binary 2>/dev/null | base64", timeout=25)
                certificate_pin = first_clean_output_line(certificate_output)
                certificate_sha_output = executor.run(f"openssl x509 -in {cert_file} -outform DER 2>/dev/null | openssl dgst -sha256 -hex 2>/dev/null | awk '{{print $2}}' | sed 's/../&:/g; s/:$//'", timeout=25)
                certificate_sha256 = first_clean_output_line(certificate_sha_output)
            except Exception:
                certificate_pin = ""
                certificate_sha256 = ""
            context.materials["certificate_public_key_sha256"] = certificate_pin
            context.materials["certificate_sha256"] = certificate_sha256
            entry["certificate_public_key_sha256"] = certificate_pin
            entry["certificate_sha256"] = certificate_sha256
            entry["generated_public_key"] = certificate_pin or entry.get("generated_public_key") or ""
            sync_remote_certificate_pin(executor, str(node["node_id"]), certificate_pin)
        generated_vless_link = handler.build_share_link(context) if handler else build_vless_link(
            node,
            generated_uuid=entry["generated_uuid"],
            generated_public_key=entry.get("generated_public_key") or "",
            generated_short_id=entry.get("generated_short_id") or "",
            selected_reality_target=entry["selected_reality_target"],
        )
        node_results.append(
            DeployedNodeResult(
                node_id=node["node_id"],
                generated_vless_link=generated_vless_link,
                generated_uuid=entry["generated_uuid"],
                generated_private_key=entry["generated_private_key"],
                generated_public_key=entry.get("generated_public_key") or "",
                generated_short_id=entry["generated_short_id"],
                selected_reality_target=entry["selected_reality_target"],
            )
        )
    primary_result = next((item for item in node_results if item.node_id == primary_node["node_id"]), node_results[0])
    ports = ", ".join(str(entry["node"]["listen_port"]) for entry in entries)
    summary = textwrap.dedent(
        f"""\
        真实部署已完成
        目标节点：{primary_node['ip']}:{primary_node['ssh_port']}
        同 VPS 节点数：{len(entries)}
        监听端口：{ports}
        sing-box：{singbox_release['name']}
        """
    ).strip()
    return DeployResult(
        summary_log=summary,
        raw_log="\n".join(logs),
        generated_vless_link=primary_result.generated_vless_link,
        generated_uuid=primary_result.generated_uuid,
        generated_private_key=primary_result.generated_private_key,
        generated_public_key=primary_result.generated_public_key,
        generated_short_id=primary_result.generated_short_id,
        selected_reality_target=primary_result.selected_reality_target,
        node_results=node_results,
    )


def run_real_deploy(node: dict) -> DeployResult:
    logs: list[str] = []

    def add(stage: str, content: str) -> None:
        content = (content or "").strip()
        logs.append(f"[stage] {stage}")
        if content:
            logs.append(content)

    executor = RemoteExecutor(
        host=str(node["ip"]),
        port=int(node["ssh_port"]),
        user=str(node["ssh_user"]),
        password=str(node["ssh_password"]),
    )

    protocol_type = str(node.get("protocol_type") or "vless")
    generated_uuid, generated_private_key, generated_public_key, generated_short_id = generate_reality_materials()
    if protocol_type == "ss2022":
        generated_uuid = generate_ss2022_psk()
    selected_reality_target = choose_reality_target(node)

    if protocol_type == "cf_vless_ws":
        singbox_config = build_tunnel_singbox_config(node, generated_uuid=generated_uuid)
        node_meta = build_tunnel_node_meta(node, generated_uuid=generated_uuid)
    else:
        singbox_config = build_singbox_config(
            node,
            generated_uuid=generated_uuid,
            generated_private_key=generated_private_key,
            generated_short_id=generated_short_id,
            selected_reality_target=selected_reality_target,
        )
        node_meta = build_node_meta(
            node,
            generated_uuid=generated_uuid,
            generated_public_key=generated_public_key,
            generated_short_id=generated_short_id,
            selected_reality_target=selected_reality_target,
        )
    agent_script = build_agent_script(node)
    singbox_release = _fetch_latest_singbox()

    try:
        add("ssh_probe", executor.run("echo CONNECTED", timeout=25))
    except Exception as exc:
        raw = "\n".join(logs + [f"SSH probe failed: {exc}"])
        raise DeployError("ssh_probe", "SSH 连接失败", raw)

    try:
        add("system_probe", executor.run("uname -a; cat /etc/alpine-release 2>/dev/null || cat /etc/os-release", timeout=30))
    except Exception as exc:
        raw = "\n".join(logs + [f"System probe failed: {exc}"])
        raise DeployError("system_probe", "系统探测失败", raw)

    try:
        if protocol_type == "cf_vless_ws":
            remote_script = build_tunnel_remote_script(
                node,
                singbox_config=singbox_config,
                node_meta=node_meta,
                agent_script=agent_script,
                singbox_assets=singbox_release.get("assets", {}),
            )
        else:
            remote_script = build_remote_script(
                node,
                singbox_config=singbox_config,
                node_meta=node_meta,
                agent_script=agent_script,
                singbox_archive_url=singbox_release["url"],
                singbox_archive_name=singbox_release["name"],
                singbox_assets=singbox_release.get("assets", {}),
            )
        add("deploy", executor.run(remote_script, timeout=420))
    except Exception as exc:
        raw = "\n".join(logs + [f"Deploy failed: {exc}"])
        raise DeployError("deploy", "远端部署失败", raw)

    if protocol_type == "cf_vless_ws":
        generated_vless_link = build_tunnel_vless_link(node, generated_uuid=generated_uuid)
        summary = textwrap.dedent(
            f"""\
            Tunnel 部署已完成
            目标节点：{node['ip']}:{node['ssh_port']}
            应用路由：{node.get('cf_host')}
            本地 WS 端口：{node.get('ws_port') or 8080}
            WS 路径：{node.get('ws_path') or '/'}
            sing-box：{singbox_release['tag']}
            cloudflared：latest
            """
        ).strip()
    else:
        handler = get_protocol(str(node.get("protocol_type") or "vless_reality_singbox"))
        context = ProtocolBuildContext(
            node=node,
            materials={
                "generated_uuid": generated_uuid,
                "generated_public_key": generated_public_key,
                "generated_short_id": generated_short_id,
                "selected_reality_target": selected_reality_target,
                "remark": vless_remark_for_node(node, allow_lookup=True),
            },
        )
        if handler and protocol_type in {"hysteria2", "anytls", "tuic"}:
            cert_map = {
                "anytls": "/etc/sing-box/anytls-cert.pem",
                "hysteria2": "/etc/sing-box/hysteria2-cert.pem",
                "tuic": "/etc/sing-box/tuic-cert.pem",
            }
            cert_file = cert_map[protocol_type]
            try:
                certificate_output = executor.run(f"openssl x509 -in {cert_file} -pubkey -noout 2>/dev/null | openssl pkey -pubin -outform DER 2>/dev/null | openssl dgst -sha256 -binary 2>/dev/null | base64", timeout=25)
                certificate_pin = first_clean_output_line(certificate_output)
                certificate_sha_output = executor.run(f"openssl x509 -in {cert_file} -outform DER 2>/dev/null | openssl dgst -sha256 -hex 2>/dev/null | awk '{{print $2}}' | sed 's/../&:/g; s/:$//'", timeout=25)
                certificate_sha256 = first_clean_output_line(certificate_sha_output)
                certificate_pem = extract_pem_certificate(executor.run(f"cat {cert_file}", timeout=25))
            except Exception:
                certificate_pin = ""
                certificate_sha256 = ""
                certificate_pem = ""
            context.materials["certificate_public_key_sha256"] = certificate_pin
            context.materials["certificate_sha256"] = certificate_sha256
            context.materials["tls_certificate"] = certificate_pem
            generated_public_key = certificate_pin or generated_public_key
            sync_remote_certificate_pin(executor, str(node["node_id"]), certificate_pin)
        generated_vless_link = handler.build_share_link(context) if handler else build_vless_link(
            node,
            generated_uuid=generated_uuid,
            generated_public_key=generated_public_key,
            generated_short_id=generated_short_id,
            selected_reality_target=selected_reality_target,
        )
        summary = textwrap.dedent(
            f"""\
            真实部署已完成
            目标节点：{node['ip']}:{node['ssh_port']}
            监听端口：{node['listen_port']}
            公网端口：{node['public_port']}
            协议：{protocol_type}
            目标/SNI：{selected_reality_target}
            sing-box：{singbox_release['name']}
            """
        ).strip()
    return DeployResult(
        summary_log=summary,
        raw_log="\n".join(logs),
        generated_vless_link=generated_vless_link,
        generated_uuid=generated_uuid,
        generated_private_key=generated_private_key,
        generated_public_key=generated_public_key,
        generated_short_id=generated_short_id,
        selected_reality_target=selected_reality_target,
    )
