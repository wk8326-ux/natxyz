from __future__ import annotations

import base64
from contextlib import asynccontextmanager
import ipaddress
import json
import os
from urllib.parse import urlparse
import re
import secrets
import sqlite3
import urllib.parse
import uuid
from datetime import datetime, timedelta, timezone

import yaml
from fastapi import FastAPI, Form, Request, Query
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool
from starlette.middleware.sessions import SessionMiddleware

from . import protocols as _protocols
from .auth import get_client_ip, login_rate_limiter, login_required, sanitize_return_to, verify_login
from .chain_deployer import apply_front_chain_config, remove_front_chain_config
from .config import AGENT_REPORT_PATH, APP_DIR, APP_NAME, HTTPS_ONLY, PUBLIC_BASE_URL, SESSION_COOKIE, SESSION_SECRET, STATUS_STALE_MINUTES
from .reality_probe import probe_reality_target, normalize_target_domain, is_valid_public_domain
from .ddns import is_public_ip, update_cloudflare_dns_record, trigger_webhook_ddns
from .singbox_sub import build_singbox_profile_json
from .db import (
    DB_PATH,
    create_demo_node,
    create_deployment_record,
    create_node_record,
    create_import_group,
    delete_import_group,
    list_import_groups,
    delete_node_record,
    delete_tag,
    find_direct_vless_port_conflict,
    find_node_by_endpoint,
    get_deployment,
    get_node,
    get_or_create_subscription_token,
    get_subscription_token_state,
    redact_sensitive_text,
    rotate_subscription_token,
    rotate_node_agent_token,
    list_reality_targets,
    create_reality_target,
    delete_reality_target,
    list_recent_agent_reports,
    set_default_reality_target,
    save_reality_probe_result,
    update_node_ddns_config,
    update_node_ddns_state,
    ingest_agent_report,
    init_db,
    list_chain_backend_nodes,
    list_deployments_for_node,
    list_direct_vless_nodes,
    list_node_tag_ids,
    list_node_tags_map,
    list_nodes,
    list_subscribable_nodes,
    list_tags,
    mark_node_deployed_from_report,
    rename_node_record,
    set_node_tags,
    set_node_import_group_ids,
    get_node_import_group_ids,
    create_tag,
    update_node_record,
    validate_subscription_token,
)
from .jobs import is_deploy_running, submit_reinstall_job
from .regions import country_code_to_badge, country_code_to_flag, lookup_region_by_host, region_from_node, replace_vless_fragment, vless_remark_for_node

@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    create_demo_node()
    yield


app = FastAPI(title=APP_NAME, lifespan=lifespan)
app.add_middleware(
    SessionMiddleware,
    secret_key=SESSION_SECRET,
    session_cookie=SESSION_COOKIE,
    same_site="lax",
    https_only=HTTPS_ONLY,
)


_agent_report_hits: dict[str, list[float]] = {}
AGENT_REPORT_MAX_BYTES = 16 * 1024
AGENT_REPORT_RATE_LIMIT = 30
AGENT_REPORT_RATE_WINDOW = 60.0


def _agent_rate_allowed(node_id: str) -> bool:
    import time
    now = time.monotonic()
    hits = [t for t in _agent_report_hits.get(node_id, []) if now - t < AGENT_REPORT_RATE_WINDOW]
    if len(hits) >= AGENT_REPORT_RATE_LIMIT:
        _agent_report_hits[node_id] = hits
        return False
    hits.append(now)
    _agent_report_hits[node_id] = hits
    return True


@app.middleware("http")
async def csrf_same_origin_guard(request: Request, call_next):
    if request.method in {"POST", "PUT", "PATCH", "DELETE"} and request.url.path != AGENT_REPORT_PATH:
        origin = request.headers.get("origin", "").strip()
        referer = request.headers.get("referer", "").strip()
        source = origin or referer
        if source:
            parsed_src = urlparse(source)
            src_host = (parsed_src.netloc or "").lower()
            allowed_hosts = {request.url.netloc.lower(), request.headers.get("host", "").lower()}
            if PUBLIC_BASE_URL:
                allowed_hosts.add(urlparse(PUBLIC_BASE_URL).netloc.lower())
            if src_host and src_host not in allowed_hosts:
                return JSONResponse({"ok": False, "error": "cross_origin_forbidden"}, status_code=403)
    return await call_next(request)
app.mount("/static", StaticFiles(directory=str(APP_DIR / "static")), name="static")
templates = Jinja2Templates(directory=str(APP_DIR / "templates"))
_protocols  # ensure protocol handlers are registered


@app.get("/healthz")
async def healthz():
    return JSONResponse({"ok": True, "status": "healthy"})


@app.get("/", response_class=HTMLResponse)
async def root(request: Request):
    if request.session.get("auth"):
        return RedirectResponse(url="/nodes", status_code=303)
    return RedirectResponse(url="/login", status_code=303)


@app.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    return templates.TemplateResponse(
        request,
        "login.html",
        {"request": request, "title": "登录", "error": None},
    )


@app.post("/login", response_class=HTMLResponse)
async def login_submit(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
):
    client_ip = get_client_ip(request)
    if login_rate_limiter.is_blocked(client_ip):
        return templates.TemplateResponse(
            request,
            "login.html",
            {"request": request, "title": "登录", "error": "登录尝试过于频繁，请稍后再试"},
            status_code=429,
        )
    if not verify_login(username, password):
        login_rate_limiter.record_failure(client_ip)
        return templates.TemplateResponse(
            request,
            "login.html",
            {"request": request, "title": "登录", "error": "用户名或密码错误"},
            status_code=401,
        )
    login_rate_limiter.clear(client_ip)
    request.session["auth"] = True
    return RedirectResponse(url="/nodes", status_code=303)


@app.post(AGENT_REPORT_PATH)
async def agent_report_ingest(request: Request):
    raw_body = await request.body()
    if len(raw_body) > AGENT_REPORT_MAX_BYTES:
        return JSONResponse({"ok": False, "error": "payload_too_large"}, status_code=413)
    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return JSONResponse({"ok": False, "error": "invalid_json"}, status_code=400)
    if not isinstance(payload, dict):
        return JSONResponse({"ok": False, "error": "invalid_json"}, status_code=400)
    node_id = str(payload.get("node_id", "")).strip()
    agent_token = str(payload.get("agent_token", "")).strip()
    if not node_id or not agent_token:
        return JSONResponse({"ok": False, "error": "missing_node_id_or_token"}, status_code=400)
    if not _agent_rate_allowed(node_id):
        return JSONResponse({"ok": False, "error": "rate_limited"}, status_code=429)

    node = get_node(node_id)
    if not node:
        return JSONResponse({"ok": False, "error": "node_not_found"}, status_code=404)
    if not secrets.compare_digest(agent_token, str(node["agent_token"] or "")):
        return JSONResponse({"ok": False, "error": "invalid_agent_token"}, status_code=403)

    overall_status = str(payload.get("overall_status", "online")).strip() or "online"
    report_time = str(payload.get("report_time", "")).strip() or datetime.now(timezone.utc).isoformat()
    ingest_agent_report(node_id, overall_status, json.dumps(payload, ensure_ascii=False), report_time=report_time)
    mark_node_deployed_from_report(node_id, payload)
    if int(node.get("ddns_enabled") or 0) == 1 and str(node.get("ddns_domain") or "").strip():
        candidate_ip = str(payload.get("public_ip") or "").strip() or get_client_ip(request)
        if candidate_ip and is_public_ip(candidate_ip) and candidate_ip != str(node.get("ddns_last_ip") or ""):
            await run_in_threadpool(_sync_node_ddns, node, candidate_ip)
    return JSONResponse({"ok": True})


@app.post("/logout")
async def logout(request: Request):
    request.session.clear()
    return RedirectResponse(url="/login", status_code=303)


REQUIRED_FIELDS = [
    "name",
    "ip",
    "ssh_port",
    "ssh_user",
    "ssh_password",
    "public_port",
    "listen_port",
]
TAG_COLORS = ["#4c8dff", "#2ccf8f", "#f0b84b", "#ff6b7a", "#a78bfa", "#22d3ee", "#fb7185", "#94a3b8"]
CHAIN_MODE = "vless_reality_to_vless_reality"
PROTOCOL_DIRECT = "vless_reality_singbox"
PROTOCOL_CHAIN = "vless_chain"
PROTOCOL_TUNNEL = "cf_vless_ws"
PROTOCOL_HYSTERIA2 = "hysteria2"
PROTOCOL_ANYTLS = "anytls"
PROTOCOL_SS2022 = "ss2022"
PROTOCOL_TUIC = "tuic"
PROTOCOL_IMPORT = "imported_vless"


def is_chain_protocol(protocol_type: object) -> bool:
    return str(protocol_type or "") == PROTOCOL_CHAIN


def is_tunnel_protocol(protocol_type: object) -> bool:
    return str(protocol_type or "") == PROTOCOL_TUNNEL


def is_import_protocol(protocol_type: object) -> bool:
    return str(protocol_type or "") == PROTOCOL_IMPORT



def is_direct_vless_protocol(protocol_type: object) -> bool:
    return str(protocol_type or "") in {"", PROTOCOL_DIRECT}


def is_hysteria2_protocol(protocol_type: object) -> bool:
    return str(protocol_type or "") == PROTOCOL_HYSTERIA2


def is_anytls_protocol(protocol_type: object) -> bool:
    return str(protocol_type or "") == PROTOCOL_ANYTLS


def is_ss2022_protocol(protocol_type: object) -> bool:
    return str(protocol_type or "") == PROTOCOL_SS2022


def is_tuic_protocol(protocol_type: object) -> bool:
    return str(protocol_type or "") == PROTOCOL_TUIC


def is_direct_deploy_protocol(protocol_type: object) -> bool:
    return str(protocol_type or "") in {"", PROTOCOL_DIRECT, PROTOCOL_HYSTERIA2, PROTOCOL_ANYTLS, PROTOCOL_SS2022, PROTOCOL_TUIC}


def is_chain_backend_protocol(protocol_type: object) -> bool:
    return str(protocol_type or "") in {PROTOCOL_DIRECT, PROTOCOL_IMPORT}



def node_to_form_values(node) -> dict[str, object]:
    return {
        "name": node["name"],
        "import_group_id": node["import_group_id"] or "",
        "import_group_ids": get_node_import_group_ids(str(node["node_id"])),
        "ip": node["ip"],
        "ssh_port": node["ssh_port"],
        "ssh_user": node["ssh_user"],
        "ssh_password": node["ssh_password"],
        "public_port": node["public_port"],
        "listen_port": node["listen_port"],
        "protocol_type": node["protocol_type"],
        "front_node_id": node["front_node_id"],
        "backend_node_id": node["backend_node_id"],
        "chain_mode": node["chain_mode"],
        "manual_country_code": node["manual_country_code"] or "",
        "manual_region_label": node["manual_region_label"] or "",
        "selected_reality_target": node["selected_reality_target"] or "www.example.com",
        "cf_host": node["cf_host"] or "",
        "cf_tunnel_token": node["cf_tunnel_token"] or "",
        "ws_port": node["ws_port"] or 8080,
        "ws_path": node["ws_path"] or "/",
        "hy2_up_mbps": node["hy2_up_mbps"] or 200,
        "hy2_down_mbps": node["hy2_down_mbps"] or 1000,
        "last_vless_link": node["last_vless_link"] or "",
    }



def _default_reality_target_domain() -> str:
    try:
        targets = list_reality_targets()
        for item in targets:
            if item.get("is_default"):
                return str(item.get("domain") or "").strip() or "www.example.com"
        if targets:
            return str(targets[0].get("domain") or "").strip() or "www.example.com"
    except Exception:
        pass
    return "www.example.com"


def default_form_values() -> dict[str, object]:
    return {
        "name": "",
        "ip": "",
        "ssh_port": 22,
        "ssh_user": "root",
        "ssh_password": "",
        "public_port": "",
        "listen_port": "",
        "protocol_type": PROTOCOL_DIRECT,
        "front_node_id": "",
        "backend_node_id": "",
        "chain_mode": CHAIN_MODE,
        "manual_country_code": "",
        "manual_region_label": "",
        "selected_reality_target": _default_reality_target_domain(),
        "cf_host": "",
        "cf_tunnel_token": "",
        "ws_port": 8080,
        "ws_path": "/",
        "hy2_up_mbps": 200,
        "hy2_down_mbps": 1000,
        "last_vless_link": "",
    }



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


def normalize_reality_target(value: str) -> tuple[str, bool]:
    raw = str(value or "").strip().lower()
    raw = raw.replace("https://", "").replace("http://", "").strip().strip("/")
    if "/" in raw:
        raw = raw.split("/", 1)[0]
    if raw.startswith("[") and "]" in raw:
        return raw[1:raw.index("]")].strip(), False
    if raw.count(":") == 1 and raw.rsplit(":", 1)[1].isdigit():
        return raw, True
    return raw, False


_HOSTNAME_RE = re.compile(r"^(?=.{1,253}$)(?!-)[A-Za-z0-9-]{1,63}(?<!-)(\.(?!-)[A-Za-z0-9-]{1,63}(?<!-))*\.?$")


def is_valid_ip_or_hostname(value: str) -> bool:
    value = normalize_host_value(value)
    if not value:
        return False
    try:
        ipaddress.ip_address(value)
        return True
    except ValueError:
        pass
    return bool(_HOSTNAME_RE.match(value)) and "." in value



def parse_imported_vless_link(link: str) -> tuple[dict[str, object], list[str]]:
    errors: list[str] = []
    raw = str(link or "").strip()
    if not raw:
        return {}, ["VLESS 链接不能为空"]
    try:
        parsed = urllib.parse.urlparse(raw)
    except ValueError as exc:
        return {}, [f"VLESS 链接解析失败：{exc}"]
    if parsed.scheme != "vless" or not parsed.username or not parsed.hostname:
        return {}, ["请粘贴完整 vless:// 链接"]
    host = normalize_host_value(parsed.hostname)
    if not is_valid_ip_or_hostname(host):
        errors.append("VLESS 链接里的地址不是有效 IP 或域名")
    port = parsed.port or 443
    if port <= 0 or port > 65535:
        errors.append("VLESS 链接端口必须在 1-65535 之间")
    remark = urllib.parse.unquote(parsed.fragment or "").strip()
    return {"host": host, "port": port, "remark": remark, "link": raw}, errors



def apply_imported_vless_defaults(cleaned: dict[str, object], link_info: dict[str, object]) -> None:
    cleaned["ip"] = str(link_info.get("host") or "")
    cleaned["ssh_port"] = 22
    cleaned["ssh_user"] = "imported"
    cleaned["ssh_password"] = ""
    cleaned["public_port"] = int(link_info.get("port") or 443)
    cleaned["listen_port"] = int(link_info.get("port") or 443)
    cleaned["front_node_id"] = None
    cleaned["backend_node_id"] = None
    cleaned["chain_mode"] = None
    cleaned["cf_host"] = None
    cleaned["cf_tunnel_token"] = None
    cleaned["ws_port"] = 8080
    cleaned["ws_path"] = "/"
    cleaned["hy2_up_mbps"] = 200
    cleaned["hy2_down_mbps"] = 1000
    cleaned["last_vless_link"] = str(link_info.get("link") or "")



def apply_chain_endpoint_defaults(cleaned: dict[str, object], front_node) -> None:
    cleaned["ip"] = front_node["ip"]
    cleaned["ssh_port"] = front_node["ssh_port"]
    cleaned["ssh_user"] = front_node["ssh_user"]
    cleaned["ssh_password"] = front_node["ssh_password"]
    if not str(cleaned.get("public_port") or "").strip():
        cleaned["public_port"] = front_node["public_port"]
    if not str(cleaned.get("listen_port") or "").strip():
        cleaned["listen_port"] = front_node["listen_port"]



def clean_node_form(form: dict[str, str], *, editing_node_id: str | None = None) -> tuple[dict[str, object], list[str]]:
    errors: list[str] = []
    cleaned: dict[str, object] = {}
    if str(form.get("_import_edit_locked") or "") == "1":
        existing = get_node(editing_node_id) if editing_node_id else None
        if not existing or not is_import_protocol(existing["protocol_type"]):
            errors.append("仅导入节点不存在")
        else:
            original = dict(existing)
            cleaned.update(original)
            cleaned["name"] = str(form.get("name") or original.get("name") or "").strip()[:80]
            manual_country_code = str(form.get("manual_country_code") or "").strip().upper()
            manual_region_label = str(form.get("manual_region_label") or "").strip()
            if manual_country_code and (len(manual_country_code) != 2 or not manual_country_code.isalpha()):
                errors.append("国家/地区代码请填写两位字母，例如 JP / HK / US")
            cleaned["manual_country_code"] = manual_country_code or None
            cleaned["manual_region_label"] = manual_region_label or None
            cleaned["import_group_ids"] = [str(value).strip() for value in form.get("import_group_ids", []) if str(value).strip()]
            cleaned["import_group_id"] = cleaned["import_group_ids"][0] if cleaned["import_group_ids"] else None
            cleaned["protocol_type"] = PROTOCOL_IMPORT
            valid_group_ids = {group["group_id"] for group in list_import_groups()}
            if any(group_id not in valid_group_ids for group_id in cleaned["import_group_ids"]):
                errors.append("请选择有效的导入节点组")
            if not cleaned["name"]:
                errors.append("name 不能为空")
        return cleaned, errors

    protocol_type = str(form.get("protocol_type") or PROTOCOL_DIRECT).strip() or PROTOCOL_DIRECT
    if protocol_type not in {PROTOCOL_DIRECT, PROTOCOL_HYSTERIA2, PROTOCOL_ANYTLS, PROTOCOL_SS2022, PROTOCOL_TUIC, PROTOCOL_CHAIN, PROTOCOL_TUNNEL, PROTOCOL_IMPORT}:
        errors.append("protocol_type 不支持")
        protocol_type = PROTOCOL_DIRECT
    cleaned["protocol_type"] = protocol_type

    required_fields = list(REQUIRED_FIELDS)
    if is_chain_protocol(protocol_type):
        for optional_key in ["ip", "ssh_port", "ssh_user", "ssh_password", "public_port", "listen_port"]:
            if optional_key in required_fields:
                required_fields.remove(optional_key)
    if is_tunnel_protocol(protocol_type):
        for optional_key in ["public_port", "listen_port"]:
            if optional_key in required_fields:
                required_fields.remove(optional_key)
    if is_import_protocol(protocol_type):
        raw_group_ids = form.get("import_group_ids", [])
        if isinstance(raw_group_ids, str):
            raw_group_ids = [raw_group_ids]
        cleaned["import_group_ids"] = [str(value).strip() for value in raw_group_ids if str(value).strip()]
        cleaned["import_group_id"] = cleaned["import_group_ids"][0] if cleaned["import_group_ids"] else None
        valid_group_ids = {group["group_id"] for group in list_import_groups()}
        if any(group_id not in valid_group_ids for group_id in cleaned["import_group_ids"]):
            errors.append("请选择有效的导入节点组")
        for optional_key in ["ip", "ssh_port", "ssh_user", "ssh_password", "public_port", "listen_port"]:
            if optional_key in required_fields:
                required_fields.remove(optional_key)

    for key in required_fields:
        value = str(form.get(key, "")).strip()
        if key == "ip":
            value = normalize_host_value(value)
        if not value:
            errors.append(f"{key} 不能为空")
        cleaned[key] = value

    for key in REQUIRED_FIELDS:
        default_value = str(form.get(key, "")).strip()
        if key == "ip":
            default_value = normalize_host_value(default_value)
        cleaned.setdefault(key, default_value)

    # Tunnel mode does not use NAT public/listen ports. Keep internal safe defaults
    # so DB NOT NULL / integer conversion paths never reject an otherwise valid
    # tunnel node when the hidden/unused inputs are blank.
    if is_tunnel_protocol(protocol_type):
        cleaned["public_port"] = 443
        cleaned["listen_port"] = str(form.get("ws_port") or "8080").strip() or "8080"

    cleaned["front_node_id"] = str(form.get("front_node_id") or "").strip()
    cleaned["backend_node_id"] = str(form.get("backend_node_id") or "").strip()
    cleaned["chain_mode"] = CHAIN_MODE if is_chain_protocol(protocol_type) else None
    manual_country_code = str(form.get("manual_country_code") or "").strip().upper()
    manual_region_label = str(form.get("manual_region_label") or "").strip()
    if manual_country_code and (len(manual_country_code) != 2 or not manual_country_code.isalpha()):
        errors.append("国家/地区代码请填写两位字母，例如 JP / HK / US")
    cleaned["manual_country_code"] = manual_country_code or None
    cleaned["manual_region_label"] = manual_region_label or None
    reality_target, reality_target_has_port = normalize_reality_target(str(form.get("selected_reality_target") or ""))
    if reality_target_has_port:
        errors.append("Reality 伪装目标只填域名，不要带端口；端口固定使用 443")
    if reality_target and not is_valid_ip_or_hostname(reality_target):
        errors.append("Reality 伪装目标请输入有效域名，例如 www.example.com")
    cleaned["selected_reality_target"] = reality_target or "www.example.com"
    cf_host = str(form.get("cf_host") or "").strip().lower().replace("https://", "").replace("http://", "").strip("/")
    cf_tunnel_token = str(form.get("cf_tunnel_token") or "").strip()
    ws_path = str(form.get("ws_path") or "/").strip() or "/"
    if not ws_path.startswith("/"):
        ws_path = f"/{ws_path}"
    cleaned["cf_host"] = cf_host or None
    cleaned["cf_tunnel_token"] = cf_tunnel_token or None
    cleaned["ws_port"] = str(form.get("ws_port") or "8080").strip() or "8080"
    cleaned["ws_path"] = ws_path
    hy2_up_mbps = str(form.get("hy2_up_mbps") or "200").strip() or "200"
    hy2_down_mbps = str(form.get("hy2_down_mbps") or "1000").strip() or "1000"
    for label, raw_value in (("Hysteria2 上行带宽", hy2_up_mbps), ("Hysteria2 下行带宽", hy2_down_mbps)):
        if not raw_value.isdigit() or int(raw_value) <= 0:
            errors.append(f"{label}必须是正整数 Mbps")
    cleaned["hy2_up_mbps"] = int(hy2_up_mbps) if hy2_up_mbps.isdigit() else 200
    cleaned["hy2_down_mbps"] = int(hy2_down_mbps) if hy2_down_mbps.isdigit() else 1000

    if is_chain_protocol(protocol_type):
        front_node_id = str(cleaned["front_node_id"] or "")
        backend_node_id = str(cleaned["backend_node_id"] or "")
        if not front_node_id:
            errors.append("front_node_id 不能为空")
        if not backend_node_id:
            errors.append("backend_node_id 不能为空")
        if front_node_id and backend_node_id and front_node_id == backend_node_id:
            errors.append("前置节点和后端节点不能相同")

        front_node = get_node(front_node_id) if front_node_id else None
        backend_node = get_node(backend_node_id) if backend_node_id else None
        if front_node_id and not front_node:
            errors.append("前置节点不存在")
        if backend_node_id and not backend_node:
            errors.append("后端节点不存在")
        if front_node and front_node["protocol_type"] != PROTOCOL_DIRECT:
            errors.append("前置节点必须是 VLESS + Reality 直连节点")
        if backend_node and not is_chain_backend_protocol(backend_node["protocol_type"]):
            errors.append("后端节点必须是直连或仅导入 VLESS 节点；tunnel 仅作为单节点使用，不再作为链式落地端")
        if front_node and editing_node_id and front_node["node_id"] == editing_node_id:
            errors.append("链式节点不能选择自己作为前置节点")
        if backend_node and editing_node_id and backend_node["node_id"] == editing_node_id:
            errors.append("链式节点不能选择自己作为后端节点")
        if front_node:
            apply_chain_endpoint_defaults(cleaned, front_node)
    elif is_tunnel_protocol(protocol_type):
        if not cf_host:
            errors.append("应用路由域名不能为空")
        if not cf_tunnel_token:
            errors.append("Tunnel token 不能为空")
        cleaned["front_node_id"] = None
        cleaned["backend_node_id"] = None
        cleaned["chain_mode"] = None
        cleaned["public_port"] = 443
        cleaned["listen_port"] = cleaned["ws_port"]
    elif is_import_protocol(protocol_type):
        raw_group_ids = form.get("import_group_ids", [])
        if isinstance(raw_group_ids, str):
            raw_group_ids = [raw_group_ids]
        cleaned["import_group_ids"] = [str(value).strip() for value in raw_group_ids if str(value).strip()]
        cleaned["import_group_id"] = cleaned["import_group_ids"][0] if cleaned["import_group_ids"] else None
        valid_group_ids = {group["group_id"] for group in list_import_groups()}
        if any(group_id not in valid_group_ids for group_id in cleaned["import_group_ids"]):
            errors.append("请选择有效的导入节点组")
        link_info, link_errors = parse_imported_vless_link(str(form.get("last_vless_link") or ""))
        errors.extend(link_errors)
        if link_info:
            apply_imported_vless_defaults(cleaned, link_info)
            if not str(cleaned.get("name") or "").strip() and link_info.get("remark"):
                cleaned["name"] = str(link_info["remark"])[:80]
    else:
        cleaned["front_node_id"] = None
        cleaned["backend_node_id"] = None
        cleaned["chain_mode"] = None
        cleaned["cf_host"] = None
        cleaned["cf_tunnel_token"] = None
        cleaned["ws_port"] = 8080
        cleaned["ws_path"] = "/"

    if is_chain_protocol(protocol_type) or is_import_protocol(protocol_type) or is_tunnel_protocol(protocol_type):
        cleaned["selected_reality_target"] = None

    if not is_chain_protocol(protocol_type) and not is_import_protocol(protocol_type):
        host_value = str(cleaned.get("ip") or "").strip()
        if host_value and not is_valid_ip_or_hostname(host_value):
            errors.append("NAT IP 可填写 IP 或 DDNS 域名，例如 203.0.113.10 / node.example.com")

    for int_key in ["ssh_port", "public_port", "listen_port", "ws_port"]:
        value = str(cleaned.get(int_key, ""))
        if value:
            try:
                number = int(value)
                if number <= 0 or number > 65535:
                    errors.append(f"{int_key} 必须在 1-65535 之间")
                else:
                    cleaned[int_key] = number
            except ValueError:
                errors.append(f"{int_key} 必须是数字")

    return cleaned, errors



def protocol_label(protocol_type: object) -> str:
    mapping = {
        PROTOCOL_DIRECT: "vless",
        PROTOCOL_CHAIN: "vless",
        PROTOCOL_TUNNEL: "tunnel",
        PROTOCOL_IMPORT: "import",
        "hy2": "hy2",
        "hysteria2": "hy2",
        PROTOCOL_ANYTLS: "anytls",
        PROTOCOL_SS2022: "ss2022",
        PROTOCOL_TUIC: "tuic",
    }
    return mapping.get(str(protocol_type or ""), str(protocol_type or "-"))


def country_code_to_badge(country_code: str) -> str:
    from .regions import country_code_to_badge as _country_code_to_badge
    return _country_code_to_badge(country_code)


COUNTRY_NAME_MAP = {
    "HK": "香港",
    "JP": "日本",
    "KR": "韩国",
    "US": "美国",
    "TW": "台湾",
    "SG": "新加坡",
    "TR": "土耳其",
    "AU": "澳洲",
    "CN": "中国",
    "MY": "马来西亚",
    "DE": "德国",
    "GB": "英国",
}


def render_node_form(
    request: Request,
    *,
    title: str,
    mode: str,
    form_values: dict[str, object],
    errors: list[str] | None = None,
    node_id: str | None = None,
    form_kind: str = "direct",
):
    front_nodes = [node for node in list_direct_vless_nodes() if node["node_id"] != node_id]
    backend_nodes = [node for node in list_chain_backend_nodes() if node["node_id"] != node_id]
    return templates.TemplateResponse(
        request,
        "node-form.html",
        {
            "request": request,
            "title": title,
            "mode": mode,
            "form_values": form_values,
            "errors": errors or [],
            "node_id": node_id,
            "direct_nodes": front_nodes,
            "front_nodes": front_nodes,
            "backend_nodes": backend_nodes,
            "import_groups": list_import_groups(),
            "reality_targets": list_reality_targets(),
            "protocol_direct": PROTOCOL_DIRECT,
            "protocol_chain": PROTOCOL_CHAIN,
            "protocol_tunnel": PROTOCOL_TUNNEL,
            "protocol_import": PROTOCOL_IMPORT,
            "protocol_hysteria2": PROTOCOL_HYSTERIA2,
            "protocol_anytls": PROTOCOL_ANYTLS,
            "protocol_ss2022": PROTOCOL_SS2022,
            "protocol_tuic": PROTOCOL_TUIC,
            "chain_mode": CHAIN_MODE,
            "form_kind": form_kind,
            "is_chain_form": form_kind == "chain" or form_values.get("protocol_type") == PROTOCOL_CHAIN,
            "is_tunnel_form": form_values.get("protocol_type") == PROTOCOL_TUNNEL,
            "is_import_form": form_kind == "import" or form_values.get("protocol_type") == PROTOCOL_IMPORT,
        },
    )



def compute_badge(node) -> tuple[str, str]:
    status = node["status"]
    last_seen_at = node["last_seen_at"]
    if status == "online" and last_seen_at:
        try:
            seen = datetime.fromisoformat(last_seen_at)
            if seen.tzinfo is None:
                seen = seen.replace(tzinfo=timezone.utc)
            if datetime.now(timezone.utc) - seen > timedelta(minutes=STATUS_STALE_MINUTES):
                return "offline", "离线"
        except ValueError:
            return "offline", "离线"
    mapping = {
        "online": ("online", "在线"),
        "deployed": ("online", "在线"),
        "degraded": ("failed", "服务异常"),
        "offline": ("offline", "离线"),
        "failed": ("failed", "部署失败"),
        "deploy_failed": ("failed", "部署失败"),
        "never_deployed": ("pending", "未部署"),
        "deploying": ("pending", "部署中"),
    }
    return mapping.get(status, ("pending", status))


def summarize_node_telemetry(node) -> dict[str, object] | None:
    raw = node["last_report_json"] if node else None
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    parts: list[str] = []
    if "singbox_running" in data:
        parts.append(f"sing-box: {'运行中' if data.get('singbox_running') else '未运行'}")
    if "port_listening" in data:
        parts.append(f"端口: {'已监听' if data.get('port_listening') else '未监听'}")
    if data.get("load_avg"):
        parts.append(f"负载: {data['load_avg']}")
    if data.get("mem_total_mb"):
        parts.append(f"内存: {data.get('mem_used_mb', 0)}/{data['mem_total_mb']}MB")
    if data.get("singbox_version"):
        parts.append(f"v{data['singbox_version']}")
    return {
        "singbox_running": data.get("singbox_running"),
        "port_listening": data.get("port_listening"),
        "singbox_version": data.get("singbox_version") or "",
        "load_avg": data.get("load_avg") or "",
        "mem_used_mb": data.get("mem_used_mb"),
        "mem_total_mb": data.get("mem_total_mb"),
        "uptime_sec": data.get("uptime_sec"),
        "summary": " · ".join(parts),
    }


def compute_effective_badge(node, node_by_id: dict[str, object] | None = None) -> tuple[str, str]:
    own_badge = compute_badge(node)
    if node["protocol_type"] != PROTOCOL_CHAIN:
        return own_badge
    if own_badge[0] in {"pending", "failed"}:
        return own_badge
    if not node_by_id:
        return own_badge
    front = node_by_id.get(node["front_node_id"])
    backend = node_by_id.get(node["backend_node_id"])
    if not front or not backend:
        return "offline", "离线"
    if compute_badge(front)[0] != "online" or compute_badge(backend)[0] != "online":
        return "offline", "离线"
    return "online", "在线"



def build_install_command(node: dict | object) -> str:
    if isinstance(node, dict):
        node_id = node["node_id"]
        ip = node["ip"]
        ssh_port = node["ssh_port"]
        public_port = node["public_port"]
        listen_port = node["listen_port"]
    else:
        node_id = node["node_id"]
        ip = node["ip"]
        ssh_port = node["ssh_port"]
        public_port = node["public_port"]
        listen_port = node["listen_port"]
    return (
        f"ssh <user>@{ip} -p {ssh_port} '"
        f"echo deploy-node {node_id} public:{public_port} listen:{listen_port}'"
    )



SUBSCRIPTION_SCOPES = {
    "all": None,
    "direct": (PROTOCOL_DIRECT, PROTOCOL_HYSTERIA2, PROTOCOL_ANYTLS, PROTOCOL_SS2022, PROTOCOL_TUIC, PROTOCOL_TUNNEL),
    "chain": PROTOCOL_CHAIN,
    "imported": PROTOCOL_IMPORT,
}


def mask_ip_for_list(ip_value: str | None) -> str:
    value = str(ip_value or "")
    if not value:
        return ""
    if ":" in value:
        parts = value.split(":")
        if len(parts) <= 2:
            return value[:2] + "***"
        return ":".join(parts[:2] + ["****"] + parts[-1:])
    parts = value.split(".")
    if len(parts) == 4:
        return f"{parts[0]}.{parts[1]}.***.{parts[3]}"
    if len(value) <= 6:
        return value[0:1] + "***"
    return value[:3] + "***" + value[-2:]


def normalize_subscription_scope(scope: str | None) -> str:
    scope = (scope or "all").strip().lower()
    aliases = {
        "import": "imported",
        "imports": "imported",
        "imported_vless": "imported",
    }
    scope = aliases.get(scope, scope)
    if scope.startswith("import_group:"):
        group_id = scope.split(":", 1)[1]
        if any(group["group_id"] == group_id for group in list_import_groups()):
            return scope
    return scope if scope in SUBSCRIPTION_SCOPES else "all"


def subscription_filename(scope: str, kind: str) -> str:
    prefix = "nat" if scope == "all" else f"nat-{scope}"
    if kind == "clash":
        suffix = "clash.yaml"
    elif kind == "singbox":
        suffix = "singbox.json"
    else:
        suffix = "subscription.txt"
    return f"{prefix}-{suffix}"


def _build_public_url(request: Request, route_name: str, *, token: str, **params: str) -> str:
    url = request.url_for(route_name, token=token).include_query_params(**params)
    public_base = os.getenv("NAT_WEBUI_PUBLIC_BASE_URL", "").strip().rstrip("/")
    if public_base:
        parsed_base = urllib.parse.urlsplit(public_base)
        parsed_url = urllib.parse.urlsplit(str(url))
        if parsed_base.scheme and parsed_base.netloc:
            return urllib.parse.urlunsplit((
                parsed_base.scheme,
                parsed_base.netloc,
                parsed_url.path,
                parsed_url.query,
                parsed_url.fragment,
            ))
    forwarded_proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    if forwarded_proto in {"http", "https"}:
        parsed_url = urllib.parse.urlsplit(str(url))
        if parsed_url.scheme != forwarded_proto:
            return urllib.parse.urlunsplit((
                forwarded_proto,
                parsed_url.netloc,
                parsed_url.path,
                parsed_url.query,
                parsed_url.fragment,
            ))
    return str(url)


def build_subscription_url(request: Request, scope: str = "all", client: str = "default") -> str:
    token = get_or_create_subscription_token()
    params = {"scope": normalize_subscription_scope(scope)}
    if client != "default":
        params["client"] = client
    return _build_public_url(request, "subscription_feed", token=token, **params)


def build_clash_subscription_url(request: Request, scope: str = "all") -> str:
    token = get_or_create_subscription_token()
    return _build_public_url(request, "clash_subscription_feed", token=token, scope=normalize_subscription_scope(scope))


def build_singbox_subscription_url(request: Request, scope: str = "all") -> str:
    token = get_or_create_subscription_token()
    return _build_public_url(request, "singbox_subscription_feed", token=token, scope=normalize_subscription_scope(scope))




def display_protocol_label(protocol_type: str | None) -> str:
    if protocol_type == PROTOCOL_TUNNEL:
        return "tunnel"
    if protocol_type == PROTOCOL_HYSTERIA2:
        return "hy2"
    if protocol_type == PROTOCOL_ANYTLS:
        return "anytls"
    if protocol_type == PROTOCOL_SS2022:
        return "ss2022"
    if protocol_type == PROTOCOL_TUIC:
        return "tuic"
    if protocol_type == PROTOCOL_CHAIN:
        return "chain"
    if protocol_type == PROTOCOL_IMPORT:
        return "import"
    return "vless"


def vless_link_with_node_remark(link: str, node: sqlite3.Row | dict[str, object], *, region_source_node: sqlite3.Row | dict[str, object] | None = None) -> str:
    return replace_vless_fragment(link, vless_remark_for_node(node, allow_lookup=True, region_source_node=region_source_node))


def build_tunnel_vless_link(node: sqlite3.Row | dict[str, object], *, generated_uuid: str | None = None, region_source_node: sqlite3.Row | dict[str, object] | None = None) -> str:
    cf_host = str(node["cf_host"] or "").strip().strip("/")
    if not cf_host:
        return ""
    uuid_value = (generated_uuid or str(node["generated_uuid"] or "")).strip()
    if not uuid_value:
        return ""
    ws_path = str(node["ws_path"] or "/").strip() or "/"
    if not ws_path.startswith("/"):
        ws_path = f"/{ws_path}"
    name = urllib.parse.quote(vless_remark_for_node(node, allow_lookup=True, region_source_node=region_source_node), safe="")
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
    return f"vless://{uuid_value}@{cf_host}:443?{query}#{name}"


def display_vless_link_for_node(node: sqlite3.Row | dict[str, object], node_by_id: dict[str, sqlite3.Row | dict[str, object]] | None = None) -> str:
    region_source_node = None
    if str(node["protocol_type"] or "") == PROTOCOL_CHAIN and node_by_id:
        region_source_node = node_by_id.get(str(node["backend_node_id"] or ""))
    if is_tunnel_protocol(str(node["protocol_type"] or "")):
        link = build_tunnel_vless_link(node, region_source_node=region_source_node)
        if link:
            return link
    return vless_link_with_node_remark(str(node["last_vless_link"] or ""), node, region_source_node=region_source_node)

def _hysteria2_link_for_client(link: str, client: str) -> str:
    if not link.startswith("hysteria2://"):
        return link
    parsed = urllib.parse.urlparse(link)
    query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
    if (query.get("obfs") or [""])[-1].strip().lower() == "none":
        query.pop("obfs", None)
    if client != "xray":
        return urllib.parse.urlunparse((
            parsed.scheme,
            parsed.netloc,
            parsed.path,
            parsed.params,
            urllib.parse.urlencode({k: v[-1] for k, v in query.items()}),
            parsed.fragment,
        ))
    cert_pin = query.get("pinnedPeerCertSha256") or query.get("pinSHA256")
    if cert_pin:
        query["pinSHA256"] = [cert_pin[-1]]
    query["insecure"] = ["1"]
    ordered = {}
    for key in [
        "sni",
        "peer",
        "insecure",
        "pinSHA256",
        "obfs",
        "upmbps",
        "downmbps",
    ]:
        if key in query:
            ordered[key] = query[key][-1]
    for key, values in query.items():
        if key not in ordered and key not in {"pinnedPeerCertSha256", "verifyPeerCertByName"}:
            ordered[key] = values[-1]
    return urllib.parse.urlunparse((
        parsed.scheme,
        parsed.netloc,
        parsed.path,
        parsed.params,
        urllib.parse.urlencode(ordered),
        parsed.fragment,
    ))


def build_subscription_payload(scope: str = "all", client: str = "default") -> str:
    normalized_scope = normalize_subscription_scope(scope)
    protocol_type = SUBSCRIPTION_SCOPES.get(normalized_scope)
    nodes = list_subscribable_nodes(protocol_type)
    if normalized_scope.startswith("import_group:"):
        group_id = normalized_scope.split(":", 1)[1]
        nodes = [node for node in nodes if group_id in (str(node["import_group_ids"] or "").split(",") or [str(node["import_group_id"] or "")])]
    all_nodes = list_nodes()
    node_by_id = {node["node_id"]: node for node in all_nodes}
    links = []
    for node in nodes:
        link = display_vless_link_for_node(node, node_by_id).strip()
        link = _hysteria2_link_for_client(link, client)
        if link:
            links.append(link)
    plain = "\n".join(links)
    return base64.b64encode(plain.encode("utf-8")).decode("ascii")


def _query_first(query: dict[str, list[str]], key: str, default: str = "") -> str:
    values = query.get(key) or []
    return values[0] if values else default


def _vless_link_to_clash_proxy(link: str) -> dict[str, object] | None:
    try:
        parsed = urllib.parse.urlparse(link)
    except ValueError:
        return None
    if parsed.scheme != "vless" or not parsed.hostname or not parsed.username:
        return None
    query = urllib.parse.parse_qs(parsed.query)
    name = urllib.parse.unquote(parsed.fragment or parsed.hostname)
    security = (_query_first(query, "security") or "").lower()
    network = (_query_first(query, "type", "tcp") or "tcp").lower()
    sni = _query_first(query, "sni") or _query_first(query, "peer") or _query_first(query, "host")
    public_key = _query_first(query, "pbk")
    short_id = _query_first(query, "sid")
    is_reality = security == "reality" or bool(public_key)
    is_tls = is_reality or security == "tls"
    proxy: dict[str, object] = {
        "name": name,
        "type": "vless",
        "server": parsed.hostname,
        "port": parsed.port or 443,
        "uuid": urllib.parse.unquote(parsed.username),
        "network": network,
        "udp": True,
        "tls": is_tls,
    }
    if sni:
        proxy["servername"] = sni
    fp = _query_first(query, "fp") or ("chrome" if is_tls else "")
    if fp:
        proxy["client-fingerprint"] = fp
    flow = _query_first(query, "flow")
    if flow:
        proxy["flow"] = flow
    elif is_reality and network == "tcp":
        proxy["flow"] = "xtls-rprx-vision"
    if is_reality:
        reality_opts: dict[str, object] = {
            "public-key": public_key,
            "short-id": short_id,
        }
        if _query_first(query, "spx"):
            reality_opts["spider-x"] = _query_first(query, "spx")
        proxy["reality-opts"] = reality_opts
    elif is_tls and _query_first(query, "insecure") in {"1", "true", "True"}:
        proxy["skip-cert-verify"] = True
    if network == "ws":
        ws_opts: dict[str, object] = {"path": _query_first(query, "path", "/") or "/"}
        ws_host = _query_first(query, "host") or sni
        if ws_host:
            ws_opts["headers"] = {"Host": ws_host}
        proxy["ws-opts"] = ws_opts
    elif network == "grpc":
        service_name = _query_first(query, "serviceName") or _query_first(query, "path")
        if service_name:
            proxy["grpc-opts"] = {"grpc-service-name": service_name}
    return proxy


def _pin_sha256_to_base64(pin: str) -> str:
    value = str(pin or "").strip()
    compact = value.replace(":", "").lower()
    if len(compact) == 64 and all(ch in "0123456789abcdef" for ch in compact):
        try:
            return base64.b64encode(bytes.fromhex(compact)).decode("ascii")
        except ValueError:
            return value
    return value


def _hysteria2_link_to_clash_proxy(link: str) -> dict[str, object] | None:
    try:
        parsed = urllib.parse.urlparse(link)
    except ValueError:
        return None
    if parsed.scheme not in {"hysteria2", "hy2"} or not parsed.hostname or not parsed.username:
        return None
    query = urllib.parse.parse_qs(parsed.query)
    name = urllib.parse.unquote(parsed.fragment or parsed.hostname)
    peer = _query_first(query, "sni") or _query_first(query, "peer")
    pin_sha256 = _query_first(query, "pinSHA256") or _query_first(query, "pinnedPeerCertSha256")
    proxy: dict[str, object] = {
        "name": name,
        "type": "hysteria2",
        "server": parsed.hostname,
        "port": parsed.port or 443,
        "password": urllib.parse.unquote(parsed.username),
        "sni": peer,
        "skip-cert-verify": _query_first(query, "insecure") in {"1", "true", "True"},
        "up": f"{_query_first(query, 'upmbps', '200')} Mbps",
        "down": f"{_query_first(query, 'downmbps', '1000')} Mbps",
    }
    if pin_sha256:
        proxy["certificate-public-key-sha256"] = _pin_sha256_to_base64(pin_sha256)
    obfs = _query_first(query, "obfs")
    if obfs and obfs != "none":
        proxy["obfs"] = obfs
    return proxy


def _anytls_link_to_clash_proxy(link: str) -> dict[str, object] | None:
    try:
        parsed = urllib.parse.urlparse(link)
    except ValueError:
        return None
    if parsed.scheme != "anytls" or not parsed.hostname or not parsed.username:
        return None
    query = urllib.parse.parse_qs(parsed.query)
    name = urllib.parse.unquote(parsed.fragment or parsed.hostname)
    sni = _query_first(query, "sni") or _query_first(query, "peer")
    pin_sha256 = _query_first(query, "pinSHA256") or _query_first(query, "pinnedPeerCertSha256")
    proxy: dict[str, object] = {
        "name": name,
        "type": "anytls",
        "server": parsed.hostname,
        "port": parsed.port or 443,
        "password": urllib.parse.unquote(parsed.username),
        "sni": sni,
        "client-fingerprint": _query_first(query, "fp", "chrome") or "chrome",
        "skip-cert-verify": _query_first(query, "insecure") in {"1", "true", "True"},
        "udp": True,
    }
    if pin_sha256:
        proxy["certificate-public-key-sha256"] = _pin_sha256_to_base64(pin_sha256)
    return proxy


def _ss_link_to_clash_proxy(link: str) -> dict[str, object] | None:
    try:
        parsed = urllib.parse.urlparse(link)
    except ValueError:
        return None
    if parsed.scheme != "ss" or not parsed.hostname:
        return None
    raw_userinfo = urllib.parse.unquote(parsed.username or "")
    if parsed.password is not None:
        raw_userinfo = f"{raw_userinfo}:{urllib.parse.unquote(parsed.password)}"
    method = ""
    password = ""
    if ":" in raw_userinfo:
        method, password = raw_userinfo.split(":", 1)
    else:
        padded = raw_userinfo + "=" * ((4 - len(raw_userinfo) % 4) % 4)
        for decoder in (base64.urlsafe_b64decode, base64.b64decode):
            try:
                decoded = decoder(padded.encode("ascii")).decode("utf-8")
                if ":" in decoded:
                    method, password = decoded.split(":", 1)
                    break
            except Exception:
                continue
    if not (method and password):
        return None
    name = urllib.parse.unquote(parsed.fragment or parsed.hostname)
    return {
        "name": name,
        "type": "ss",
        "server": parsed.hostname,
        "port": parsed.port or 443,
        "cipher": method,
        "password": password,
        "udp": True,
    }


def _tuic_link_to_clash_proxy(link: str) -> dict[str, object] | None:
    try:
        parsed = urllib.parse.urlparse(link)
    except ValueError:
        return None
    if parsed.scheme != "tuic" or not parsed.hostname or not parsed.username:
        return None
    query = urllib.parse.parse_qs(parsed.query)
    name = urllib.parse.unquote(parsed.fragment or parsed.hostname)
    sni = _query_first(query, "sni") or _query_first(query, "peer") or parsed.hostname
    alpn_raw = _query_first(query, "alpn", "h3") or "h3"
    alpn_list = [item.strip() for item in alpn_raw.split(",") if item.strip()] or ["h3"]
    return {
        "name": name,
        "type": "tuic",
        "server": parsed.hostname,
        "port": parsed.port or 443,
        "uuid": urllib.parse.unquote(parsed.username),
        "password": urllib.parse.unquote(parsed.password or ""),
        "sni": sni,
        "alpn": alpn_list,
        "congestion-controller": _query_first(query, "congestion_control", "bbr") or "bbr",
        "udp-relay-mode": _query_first(query, "udp_relay_mode", "native") or "native",
        "skip-cert-verify": (
            _query_first(query, "allow_insecure") in {"1", "true", "True"}
            or _query_first(query, "insecure") in {"1", "true", "True"}
        ),
    }


def build_clash_subscription_payload(scope: str = "all") -> str:
    normalized_scope = normalize_subscription_scope(scope)
    protocol_type = SUBSCRIPTION_SCOPES.get(normalized_scope)
    nodes = list_subscribable_nodes(protocol_type)
    if normalized_scope.startswith("import_group:"):
        group_id = normalized_scope.split(":", 1)[1]
        nodes = [node for node in nodes if group_id in (str(node["import_group_ids"] or "").split(",") or [str(node["import_group_id"] or "")])]
    all_nodes = list_nodes()
    node_by_id = {node["node_id"]: node for node in all_nodes}
    proxies = []
    seen_names: set[str] = set()
    for node in nodes:
        link = display_vless_link_for_node(node, node_by_id).strip()
        if not link:
            continue
        proxy = _vless_link_to_clash_proxy(link)
        if not proxy:
            proxy = _hysteria2_link_to_clash_proxy(link)
        if not proxy:
            proxy = _anytls_link_to_clash_proxy(link)
        if not proxy:
            proxy = _ss_link_to_clash_proxy(link)
        if not proxy:
            proxy = _tuic_link_to_clash_proxy(link)
        if not proxy:
            continue
        base_name = str(proxy["name"])
        name = base_name
        idx = 2
        while name in seen_names:
            name = f"{base_name}-{idx}"
            idx += 1
        proxy["name"] = name
        seen_names.add(name)
        proxies.append(proxy)
    names = [str(p["name"]) for p in proxies]
    payload = {
        "proxies": proxies,
        "proxy-groups": [
            {
                "name": "NAT-WebUI",
                "type": "select",
                "proxies": names + ["DIRECT"],
            }
        ],
        "rules": ["MATCH,NAT-WebUI"],
    }
    return yaml.safe_dump(payload, allow_unicode=True, sort_keys=False)


def build_singbox_subscription_payload(scope: str = "all") -> str:
    normalized_scope = normalize_subscription_scope(scope)
    protocol_type = SUBSCRIPTION_SCOPES.get(normalized_scope)
    nodes = list_subscribable_nodes(protocol_type)
    if normalized_scope.startswith("import_group:"):
        group_id = normalized_scope.split(":", 1)[1]
        nodes = [node for node in nodes if group_id in (str(node["import_group_ids"] or "").split(",") or [str(node["import_group_id"] or "")])]
    all_nodes = list_nodes()
    node_by_id = {node["node_id"]: node for node in all_nodes}
    links = []
    for node in nodes:
        link = display_vless_link_for_node(node, node_by_id).strip()
        if link:
            links.append(link)
    return build_singbox_profile_json(links)


@app.post("/import-groups")
@login_required
async def import_group_create_action(request: Request, name: str = Form("")):
    try:
        create_import_group(name)
    except Exception as exc:
        return PlainTextResponse(str(exc), status_code=400)
    return RedirectResponse(url="/nodes#imported", status_code=303)


@app.post("/import-groups/{group_id}/delete")
@login_required
async def import_group_delete_action(request: Request, group_id: str):
    delete_import_group(group_id)
    return RedirectResponse(url="/nodes#imported", status_code=303)


@app.get("/nodes", response_class=HTMLResponse)
@login_required
async def nodes_page(request: Request):
    raw_nodes = list_nodes()
    node_by_id = {node["node_id"]: node for node in raw_nodes}
    tag_map = list_node_tags_map()
    region_cache: dict[str, dict[str, str]] = {}
    nodes = []
    for node in raw_nodes:
        badge_class, badge_text = compute_effective_badge(node, node_by_id)
        if node["protocol_type"] == PROTOCOL_CHAIN:
            backend = node_by_id.get(node["backend_node_id"])
            region = region_from_node(backend, allow_lookup=True) if backend else {"code": "", "flag": "🌐", "badge": "IP", "flag_codes": [], "label": "落地端未知"}
            if region.get("label"):
                region = {**region, "label": f"落地端：{region.get('label')}"}
        else:
            region = region_from_node(node, allow_lookup=True)
        is_chain = bool(node["protocol_type"] == PROTOCOL_CHAIN)
        masked_ip = mask_ip_for_list(node["ip"])
        masked_entry_text = (
            f"{node['front_node_name'] or node['front_node_id']} → {node['backend_node_name'] or node['backend_node_id']}"
            if is_chain
            else masked_ip
        )
        nodes.append({
            "node_id": node["node_id"],
            "name": node["name"],
            "ip": node["ip"],
            "masked_ip": masked_ip,
            "masked_entry_text": masked_entry_text,
            "protocol_type": node["protocol_type"],
            "protocol_label": protocol_label(node["protocol_type"]),
            "import_group_id": node["import_group_id"],
            "import_group_ids": [value for value in str(node["import_group_ids"] or "").split(",") if value],
            "import_group_name": node["import_group_name"],
            "region_flag": region.get("flag", ""),
            "region_flag_codes": region.get("flag_codes", []),
            "region_badge": region.get("badge", "") or region.get("code", ""),
            "region_code": region.get("code", ""),
            "region_label": region.get("label", ""),
            "front_node_id": node["front_node_id"],
            "backend_node_id": node["backend_node_id"],
            "front_node_name": node["front_node_name"],
            "backend_node_name": node["backend_node_name"],
            "badge_class": badge_class,
            "badge_text": badge_text,
            "telemetry_summary": (summarize_node_telemetry(node) or {}).get("summary", ""),
            "telemetry_mini": build_node_mini_telemetry(node),
            "last_vless_link": display_vless_link_for_node(node, node_by_id),
            "tags": tag_map.get(node["node_id"], []),
            "can_reinstall": node["protocol_type"] != PROTOCOL_IMPORT,
            "is_chain": is_chain,
        })
    direct_nodes = [node for node in nodes if node["protocol_type"] in {PROTOCOL_DIRECT, PROTOCOL_HYSTERIA2, PROTOCOL_ANYTLS, PROTOCOL_SS2022, PROTOCOL_TUIC, PROTOCOL_TUNNEL}]
    chain_nodes = [node for node in nodes if node["is_chain"]]
    import_nodes = [node for node in nodes if node["protocol_type"] == PROTOCOL_IMPORT]
    import_groups = []
    for row in list_import_groups():
        group = dict(row)
        group["nodes"] = [node for node in import_nodes if group["group_id"] in node.get("import_group_ids", [])]
        group["subscription_scope"] = f"import_group:{group['group_id']}"
        group["subscription_urls"] = {
            "v2rayng": build_subscription_url(request, group["subscription_scope"], client="xray"),
            "singbox": build_subscription_url(request, group["subscription_scope"]),
            "singbox_json": build_singbox_subscription_url(request, group["subscription_scope"]),
            "clash": build_clash_subscription_url(request, group["subscription_scope"]),
        }
        import_groups.append(group)
    ungrouped_import_nodes = [node for node in import_nodes if not node.get("import_group_ids")]
    subscription_urls = {
        "all": {"v2rayng": build_subscription_url(request, client="xray"), "singbox": build_subscription_url(request), "singbox_json": build_singbox_subscription_url(request), "clash": build_clash_subscription_url(request)},
        "direct": {"v2rayng": build_subscription_url(request, "direct", client="xray"), "singbox": build_subscription_url(request, "direct"), "singbox_json": build_singbox_subscription_url(request, "direct"), "clash": build_clash_subscription_url(request, "direct")},
        "chain": {"v2rayng": build_subscription_url(request, "chain", client="xray"), "singbox": build_subscription_url(request, "chain"), "singbox_json": build_singbox_subscription_url(request, "chain"), "clash": build_clash_subscription_url(request, "chain")},
        "imported": {"v2rayng": build_subscription_url(request, "imported", client="xray"), "singbox": build_subscription_url(request, "imported"), "singbox_json": build_singbox_subscription_url(request, "imported"), "clash": build_clash_subscription_url(request, "imported")},
    }
    response = templates.TemplateResponse(
        request,
        "nodes.html",
        {
            "request": request,
            "title": "节点列表",
            "nodes": nodes,
            "direct_nodes": direct_nodes,
            "chain_nodes": chain_nodes,
            "import_nodes": import_nodes,
            "import_groups": import_groups,
            "ungrouped_import_nodes": ungrouped_import_nodes,
            "subscription_url": subscription_urls["all"]["v2rayng"],
            "clash_subscription_url": subscription_urls["all"]["clash"],
            "subscription_urls": subscription_urls,
            "subscription_state": get_subscription_token_state(),
            "tags": list_tags(),
            "tag_colors": TAG_COLORS,
        },
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@app.post("/subscriptions/rotate-token")
@login_required
async def rotate_subscription_token_action(request: Request):
    token_state = rotate_subscription_token()
    new_token = token_state["subscription_token"]
    subscription_urls = {
        "all": {"v2rayng": _build_public_url(request, "subscription_feed", token=new_token, scope="all", client="xray"), "singbox": _build_public_url(request, "subscription_feed", token=new_token, scope="all"), "singbox_json": _build_public_url(request, "singbox_subscription_feed", token=new_token, scope="all"), "clash": _build_public_url(request, "clash_subscription_feed", token=new_token, scope="all")},
        "direct": {"v2rayng": _build_public_url(request, "subscription_feed", token=new_token, scope="direct", client="xray"), "singbox": _build_public_url(request, "subscription_feed", token=new_token, scope="direct"), "singbox_json": _build_public_url(request, "singbox_subscription_feed", token=new_token, scope="direct"), "clash": _build_public_url(request, "clash_subscription_feed", token=new_token, scope="direct")},
        "chain": {"v2rayng": _build_public_url(request, "subscription_feed", token=new_token, scope="chain", client="xray"), "singbox": _build_public_url(request, "subscription_feed", token=new_token, scope="chain"), "singbox_json": _build_public_url(request, "singbox_subscription_feed", token=new_token, scope="chain"), "clash": _build_public_url(request, "clash_subscription_feed", token=new_token, scope="chain")},
        "imported": {"v2rayng": _build_public_url(request, "subscription_feed", token=new_token, scope="imported", client="xray"), "singbox": _build_public_url(request, "subscription_feed", token=new_token, scope="imported"), "singbox_json": _build_public_url(request, "singbox_subscription_feed", token=new_token, scope="imported"), "clash": _build_public_url(request, "clash_subscription_feed", token=new_token, scope="imported")},
    }
    return JSONResponse({
        "ok": True,
        "subscription_token": new_token,
        "previous_expires_at": token_state["previous_expires_at"],
        "subscription_urls": subscription_urls,
        "message": "订阅 token 已轮换。旧 token 将继续保留 24 小时可用，请尽快把客户端订阅更新为新链接。",
    })


@app.get("/sub/{token}", response_class=PlainTextResponse, name="subscription_feed")
async def subscription_feed(token: str, scope: str = "all", client: str = "default"):
    if not validate_subscription_token(token):
        return PlainTextResponse("forbidden", status_code=403)
    scope = normalize_subscription_scope(scope)
    payload = build_subscription_payload(scope, client=client)
    return PlainTextResponse(
        payload,
        media_type="text/plain; charset=utf-8",
        headers={
            "Cache-Control": "no-store",
            "Content-Disposition": f'inline; filename="{subscription_filename(scope, "v2rayn")}"',
        },
    )


@app.get("/sub/{token}/clash", response_class=PlainTextResponse, name="clash_subscription_feed")
async def clash_subscription_feed(token: str, scope: str = "all"):
    if not validate_subscription_token(token):
        return PlainTextResponse("forbidden", status_code=403)
    scope = normalize_subscription_scope(scope)
    payload = build_clash_subscription_payload(scope)
    return PlainTextResponse(
        payload,
        media_type="text/yaml; charset=utf-8",
        headers={
            "Cache-Control": "no-store",
            "Content-Disposition": f'inline; filename="{subscription_filename(scope, "clash")}"',
        },
    )


@app.get("/sub/{token}/singbox", response_class=PlainTextResponse, name="singbox_subscription_feed")
async def singbox_subscription_feed(token: str, scope: str = "all"):
    if not validate_subscription_token(token):
        return PlainTextResponse("forbidden", status_code=403)
    scope = normalize_subscription_scope(scope)
    payload = build_singbox_subscription_payload(scope)
    return PlainTextResponse(
        payload,
        media_type="application/json; charset=utf-8",
        headers={
            "Cache-Control": "no-store",
            "Content-Disposition": f'inline; filename="{subscription_filename(scope, "singbox")}"',
        },
    )


@app.get("/nodes/new", response_class=HTMLResponse)
@login_required
async def node_create_page(request: Request):
    values = default_form_values()
    values["protocol_type"] = PROTOCOL_DIRECT
    return render_node_form(
        request,
        title="新建节点",
        mode="create",
        form_values=values,
        form_kind="direct",
    )


@app.get("/nodes/new-chain", response_class=HTMLResponse)
@login_required
async def chain_node_create_page(request: Request):
    values = default_form_values()
    values["protocol_type"] = PROTOCOL_CHAIN
    return render_node_form(
        request,
        title="新建链式节点",
        mode="create",
        form_values=values,
        form_kind="chain",
    )


@app.get("/nodes/import", response_class=HTMLResponse)
@login_required
async def import_nodes_page(request: Request):
    return templates.TemplateResponse(
        request,
        "import-form.html",
        {
            "request": request,
            "title": "导入节点",
            "import_groups": list_import_groups(),
            "selected_group_id": request.query_params.get("group_id", ""),
            "selected_group_ids": [request.query_params.get("group_id", "")] if request.query_params.get("group_id", "") else [],
        },
    )


@app.get("/nodes/new-import", response_class=HTMLResponse)
@login_required
async def import_node_create_page(request: Request):
    values = default_form_values()
    values["protocol_type"] = PROTOCOL_IMPORT
    values["ssh_user"] = "imported"
    group_id = request.query_params.get("group_id", "")
    values["import_group_id"] = group_id
    values["import_group_ids"] = [group_id] if group_id else []
    return render_node_form(
        request,
        title="导入节点",
        mode="create",
        form_values=values,
        form_kind="import",
    )


@app.post("/nodes/new", response_class=HTMLResponse)
@login_required
async def node_create_submit(
    request: Request,
    name: str = Form(...),
    ip: str = Form(""),
    ssh_port: str = Form(""),
    ssh_user: str = Form(""),
    ssh_password: str = Form(""),
    public_port: str = Form(""),
    listen_port: str = Form(""),
    protocol_type: str = Form(PROTOCOL_DIRECT),
    selected_reality_target: str = Form(""),
    hy2_up_mbps: str = Form("200"),
    hy2_down_mbps: str = Form("1000"),
    cf_host: str = Form(""),
    cf_tunnel_token: str = Form(""),
    ws_port: str = Form("8080"),
    ws_path: str = Form("/"),
    front_node_id: str = Form(""),
    backend_node_id: str = Form(""),
    manual_country_code: str = Form(""),
    manual_region_label: str = Form(""),
    last_vless_link: str = Form(""),
    import_group_ids: list[str] = Form([]),
):
    payload, errors = clean_node_form(
        {
            "name": name,
            "ip": ip,
            "ssh_port": ssh_port,
            "ssh_user": ssh_user,
            "ssh_password": ssh_password,
            "public_port": public_port,
            "listen_port": listen_port,
            "protocol_type": protocol_type,
            "selected_reality_target": selected_reality_target,
            "hy2_up_mbps": hy2_up_mbps,
            "hy2_down_mbps": hy2_down_mbps,
            "cf_host": cf_host,
            "cf_tunnel_token": cf_tunnel_token,
            "ws_port": ws_port,
            "ws_path": ws_path,
            "front_node_id": front_node_id,
            "backend_node_id": backend_node_id,
            "manual_country_code": manual_country_code,
            "manual_region_label": manual_region_label,
            "last_vless_link": last_vless_link,
            "import_group_ids": [value for value in import_group_ids if value],
        }
    )

    if not errors and is_direct_deploy_protocol(payload.get("protocol_type")):
        conflict = find_direct_vless_port_conflict(
            str(payload["ip"]),
            int(payload["public_port"]),
            int(payload["listen_port"]),
        )
        if conflict:
            errors.append("已存在相同 IP + 公网端口或监听端口 的节点记录")

    if is_import_protocol(payload.get("protocol_type")):
        valid_group_ids = {group["group_id"] for group in list_import_groups()}
        if any(group_id not in valid_group_ids for group_id in payload.get("import_group_ids", [])):
            errors.append("请选择有效的导入节点组")

    if errors:
        return render_node_form(
            request,
            title=("新建链式节点" if is_chain_protocol(payload.get("protocol_type")) else ("导入节点" if is_import_protocol(payload.get("protocol_type")) else "新建节点")),
            mode="create",
            form_values=payload,
            errors=errors,
            form_kind=("chain" if is_chain_protocol(payload.get("protocol_type")) else ("import" if is_import_protocol(payload.get("protocol_type")) else "direct")),
        )

    node_id = create_node_record(payload)
    return RedirectResponse(url=f"/nodes/{node_id}", status_code=303)


@app.post("/nodes/import", response_class=HTMLResponse)
@login_required
async def import_nodes_action(request: Request):
    form = await request.form()
    raw_group_ids = form.getlist("import_group_ids")
    if not raw_group_ids:
        legacy_group_id = str(form.get("import_group_id") or "").strip()
        raw_group_ids = [legacy_group_id] if legacy_group_id else []
    group_ids = list(dict.fromkeys(str(value).strip() for value in raw_group_ids if str(value).strip()))
    valid_group_ids = {group["group_id"] for group in list_import_groups()}
    if any(group_id not in valid_group_ids for group_id in group_ids):
        return PlainTextResponse("请选择有效的导入节点组", status_code=400)
    text = str(form.get("links") or "").strip()
    if not text:
        return PlainTextResponse("请输入至少一个 VLESS 链接", status_code=400)

    lines = [line.strip() for line in text.splitlines() if line.strip() and not line.strip().startswith("#")]
    created_count = 0
    skipped_count = 0
    errors_list: list[str] = []

    for line in lines:
        link_info, link_errors = parse_imported_vless_link(line)
        if link_errors:
            skipped_count += 1
            errors_list.extend(link_errors)
            continue
        name = str(link_info.get("remark") or "").strip() or f"导入-{link_info.get('host')}:{link_info.get('port')}"
        payload = {
            "name": name[:80],
            "ip": "",
            "ssh_port": "",
            "ssh_user": "imported",
            "ssh_password": "",
            "public_port": "",
            "listen_port": "",
            "protocol_type": PROTOCOL_IMPORT,
            "import_group_ids": group_ids,
            "import_group_id": group_ids[0] if group_ids else None,
            "last_vless_link": line,
            "manual_country_code": "",
            "manual_region_label": "",
        }
        payload, errors = clean_node_form(payload)
        if errors:
            skipped_count += 1
            errors_list.extend(f"{name}: {error}" for error in errors)
            continue
        try:
            create_node_record(payload)
            created_count += 1
        except Exception as exc:
            skipped_count += 1
            errors_list.append(f"{name}: {exc}")

    return templates.TemplateResponse(
        request,
        "import-form.html",
        {
            "request": request,
            "title": "导入节点",
            "import_groups": list_import_groups(),
            "selected_group_id": group_ids[0] if group_ids else "",
            "selected_group_ids": group_ids,
            "submitted_links": text,
            "result": {
                "created": created_count,
                "skipped": skipped_count,
                "errors": errors_list,
            },
        },
    )


@app.post("/nodes/new-import", response_class=HTMLResponse)
@login_required
async def import_node_create_submit(
    request: Request,
    name: str = Form(""),
    last_vless_link: str = Form(""),
    manual_country_code: str = Form(""),
    manual_region_label: str = Form(""),
    import_group_ids: list[str] = Form([]),
):
    payload, errors = clean_node_form(
        {
            "name": name,
            "ip": "",
            "ssh_port": "",
            "ssh_user": "imported",
            "ssh_password": "",
            "public_port": "",
            "listen_port": "",
            "protocol_type": PROTOCOL_IMPORT,
            "last_vless_link": last_vless_link,
            "manual_country_code": manual_country_code,
            "manual_region_label": manual_region_label,
            "import_group_ids": [value for value in import_group_ids if value],
        }
    )
    if errors:
        return render_node_form(
            request,
            title="导入节点",
            mode="create",
            form_values=payload,
            errors=errors,
            form_kind="import",
        )
    node_id = create_node_record(payload)
    return RedirectResponse(url=f"/nodes/{node_id}", status_code=303)


@app.post("/nodes/new-chain", response_class=HTMLResponse)
@login_required
async def chain_node_create_submit(
    request: Request,
    name: str = Form(...),
    front_node_id: str = Form(""),
    backend_node_id: str = Form(""),
    public_port: str = Form(""),
    listen_port: str = Form(""),
):
    payload, errors = clean_node_form(
        {
            "name": name,
            "ip": "",
            "ssh_port": "",
            "ssh_user": "",
            "ssh_password": "",
            "public_port": public_port,
            "listen_port": listen_port,
            "protocol_type": PROTOCOL_CHAIN,
            "front_node_id": front_node_id,
            "backend_node_id": backend_node_id,
        }
    )

    if errors:
        return render_node_form(
            request,
            title="新建链式节点",
            mode="create",
            form_values=payload,
            errors=errors,
            form_kind="chain",
        )

    node_id = create_node_record(payload)
    return RedirectResponse(url=f"/nodes/{node_id}", status_code=303)


def build_chain_link(chain_node: dict[str, object], front_node: dict[str, object], backend_node: dict[str, object], chain_uuid: str) -> str:
    raw_backend_name = str(backend_node.get("name") or "backend")
    label = f"{chain_node.get('name') or 'chain'} via {front_node.get('name') or 'front'} -> {raw_backend_name}"
    params = {
        "encryption": "none",
        "flow": "xtls-rprx-vision",
        "security": "reality",
        "sni": front_node.get("selected_reality_target") or "www.example.com",
        "fp": "chrome",
        "pbk": front_node.get("generated_public_key") or "",
        "sid": front_node.get("generated_short_id") or "",
        "type": "tcp",
        "headerType": "none",
    }
    query = urllib.parse.urlencode(params)
    return f"vless://{chain_uuid}@{front_node['ip']}:{front_node['public_port']}?{query}#{urllib.parse.quote(label)}"


def generate_chain_deployment(chain_node_id: str) -> tuple[str, str, str, dict[str, object]]:
    from .crypto import encrypt_secret

    chain = get_node(chain_node_id)
    if not chain:
        raise ValueError("链式节点不存在")
    if chain["protocol_type"] != PROTOCOL_CHAIN:
        raise ValueError("不是链式节点")
    front = get_node(str(chain["front_node_id"] or "")) if chain.get("front_node_id") else None
    backend = get_node(str(chain["backend_node_id"] or "")) if chain.get("backend_node_id") else None
    if not front or not backend:
        raise ValueError("前置节点或后端节点不存在")
    if not front["last_vless_link"] or not front["generated_public_key"] or not front["generated_short_id"]:
        raise ValueError("前置节点还没有成功部署链接，不能生成链式入口")
    if backend["protocol_type"] == PROTOCOL_TUNNEL:
        raise ValueError("tunnel 节点仅作为单节点使用，不支持作为链式落地端")
    if backend["protocol_type"] not in {PROTOCOL_DIRECT, PROTOCOL_IMPORT}:
        raise ValueError("后端节点协议不支持链式落地，仅支持直连或仅导入 VLESS + Reality")
    if not backend["last_vless_link"]:
        raise ValueError("后端节点还没有可用 VLESS 链接，不能生成链式节点")
    if backend["protocol_type"] == PROTOCOL_DIRECT:
        if not backend["generated_uuid"] or not backend["generated_public_key"] or not backend["generated_short_id"]:
            raise ValueError("Reality 后端节点还没有完整 Reality 参数，不能生成链式节点")

    chain_uuid = chain["generated_uuid"] or str(uuid.uuid4())
    link = build_chain_link(dict(chain), dict(front), dict(backend), chain_uuid)
    chain_tag = f"chain-{chain_node_id}"
    apply_log = apply_front_chain_config(dict(front), dict(backend), chain_tag=chain_tag, chain_uuid=chain_uuid)

    ts = datetime.now(timezone.utc).isoformat()
    with sqlite3.connect(DB_PATH, timeout=15) as conn:
        conn.execute(
            """
            UPDATE nodes
            SET ip = ?, ssh_port = ?, ssh_user = ?, ssh_password = ?,
                public_port = ?, listen_port = ?, generated_uuid = ?,
                selected_reality_target = ?, generated_public_key = ?, generated_short_id = ?,
                last_vless_link = ?, status = ?, updated_at = ?
            WHERE node_id = ?
            """,
            (
                front["ip"],
                front["ssh_port"],
                front["ssh_user"],
                encrypt_secret(str(front["ssh_password"] or "")),
                front["public_port"],
                front["listen_port"],
                chain_uuid,
                front["selected_reality_target"],
                front["generated_public_key"],
                front["generated_short_id"],
                link,
                "deployed",
                ts,
                chain_node_id,
            ),
        )
    backend_target = f"{backend['ip']}:{backend['public_port']}"
    backend_protocol = "imported-reality" if backend["protocol_type"] == PROTOCOL_IMPORT else "reality"
    summary = f"链式节点已真实下发：前置 {front['name']} 入口 {front['ip']}:{front['public_port']}，按链式用户路由到后端 {backend['name']}（{backend_protocol} {backend_target}）。"
    raw = "\n".join(
        [
            "[stage] chain-route-apply",
            f"front_node={front['name']} {front['ip']}:{front['public_port']}",
            f"backend_node={backend['name']} {backend_protocol} {backend_target}",
            f"chain_tag={chain_tag}",
            f"chain_uuid={chain_uuid}",
            apply_log,
        ]
    )
    return summary, raw, link, {"chain_uuid": chain_uuid, "chain_tag": chain_tag}


def mark_chain_deployment_success(deploy_id: str, summary: str, raw: str, link: str) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        deployment = conn.execute("SELECT node_id FROM deployments WHERE deploy_id = ?", (deploy_id,)).fetchone()
        if not deployment:
            return
        ts = datetime.now(timezone.utc).isoformat()
        conn.execute(
            """
            UPDATE deployments
            SET ended_at = ?, result = ?, failure_stage = ?, summary_log = ?, raw_log = ?, generated_vless_link = ?
            WHERE deploy_id = ?
            """,
            (ts, "success", None, redact_sensitive_text(summary), redact_sensitive_text(raw), redact_sensitive_text(link), deploy_id),
        )
        conn.execute("UPDATE nodes SET status = ?, updated_at = ? WHERE node_id = ?", ("deployed", ts, deployment[0]))


def mark_chain_deployment_failed(deploy_id: str, message: str) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        deployment = conn.execute("SELECT node_id FROM deployments WHERE deploy_id = ?", (deploy_id,)).fetchone()
        if not deployment:
            return
        ts = datetime.now(timezone.utc).isoformat()
        conn.execute(
            """
            UPDATE deployments
            SET ended_at = ?, result = ?, failure_stage = ?, summary_log = ?, raw_log = ?
            WHERE deploy_id = ?
            """,
            (ts, "failed", "chain_generate", redact_sensitive_text(message), redact_sensitive_text(f"[error] {message}"), deploy_id),
        )
        conn.execute("UPDATE nodes SET status = ?, updated_at = ? WHERE node_id = ?", ("failed", ts, deployment[0]))


@app.get("/nodes/{node_id}", response_class=HTMLResponse)
@login_required
async def node_detail_page(request: Request, node_id: str):
    node = get_node(node_id)
    if not node:
        return templates.TemplateResponse(
            request,
            "not-found.html",
            {"request": request, "title": "未找到节点", "message": "节点不存在"},
            status_code=404,
        )

    deployments = list_deployments_for_node(node_id)
    raw_nodes = list_nodes()
    node_by_id = {item["node_id"]: item for item in raw_nodes}
    badge_class, badge_text = compute_effective_badge(node, node_by_id)
    report = None
    if node["last_report_json"]:
        try:
            report = json.loads(node["last_report_json"])
        except json.JSONDecodeError:
            report = {"raw": node["last_report_json"]}

    latest_deploy_id = deployments[0]["deploy_id"] if deployments else None

    return templates.TemplateResponse(
        request,
        "node-detail.html",
        {
            "request": request,
            "title": node["name"],
            "node": node,
            "display_vless_link": display_vless_link_for_node(node, node_by_id),
            "deployments": deployments,
            "badge_class": badge_class,
            "badge_text": badge_text,
            "report": report,
            "telemetry": summarize_node_telemetry(node),
            "sparklines": build_telemetry_sparklines(node_id),
            "latest_deploy_id": latest_deploy_id,
            "is_chain": bool(node["protocol_type"] == PROTOCOL_CHAIN),
            "is_tunnel": bool(node["protocol_type"] == PROTOCOL_TUNNEL),
            "is_import": bool(node["protocol_type"] == PROTOCOL_IMPORT),
            "protocol_label": protocol_label(node["protocol_type"]),
            "node_tags": tag_map.get(node_id, []) if (tag_map := list_node_tags_map()) else [],
        },
    )


@app.get("/nodes/{node_id}/edit", response_class=HTMLResponse)
@login_required
async def node_edit_page(request: Request, node_id: str):
    node = get_node(node_id)
    if not node:
        return templates.TemplateResponse(
            request,
            "not-found.html",
            {"request": request, "title": "未找到节点", "message": "节点不存在"},
            status_code=404,
        )

    return render_node_form(
        request,
        title=f"编辑节点 · {node['name']}",
        mode="edit",
        node_id=node_id,
        form_values=node_to_form_values(node),
        form_kind=("chain" if node["protocol_type"] == PROTOCOL_CHAIN else ("import" if node["protocol_type"] == PROTOCOL_IMPORT else "direct")),
    )


@app.post("/nodes/{node_id}/edit", response_class=HTMLResponse)
@login_required
async def node_edit_submit(
    request: Request,
    node_id: str,
    name: str = Form(...),
    ip: str = Form(""),
    ssh_port: str = Form(""),
    ssh_user: str = Form(""),
    ssh_password: str = Form(""),
    public_port: str = Form(""),
    listen_port: str = Form(""),
    protocol_type: str = Form(PROTOCOL_DIRECT),
    selected_reality_target: str = Form(""),
    hy2_up_mbps: str = Form("200"),
    hy2_down_mbps: str = Form("1000"),
    cf_host: str = Form(""),
    cf_tunnel_token: str = Form(""),
    ws_port: str = Form("8080"),
    ws_path: str = Form("/"),
    front_node_id: str = Form(""),
    backend_node_id: str = Form(""),
    manual_country_code: str = Form(""),
    manual_region_label: str = Form(""),
    last_vless_link: str = Form(""),
    import_group_ids: list[str] = Form([]),
):
    node = get_node(node_id)
    if not node:
        return templates.TemplateResponse(
            request,
            "not-found.html",
            {"request": request, "title": "未找到节点", "message": "节点不存在"},
            status_code=404,
        )

    effective_ssh_password = ssh_password if str(ssh_password or "").strip() else str(node["ssh_password"] or "")
    effective_cf_token = cf_tunnel_token if str(cf_tunnel_token or "").strip() else str(node["cf_tunnel_token"] or "")
    payload, errors = clean_node_form(
        {
            "name": name,
            "ip": ip,
            "ssh_port": ssh_port,
            "ssh_user": ssh_user,
            "ssh_password": effective_ssh_password,
            "public_port": public_port,
            "listen_port": listen_port,
            "protocol_type": protocol_type,
            "selected_reality_target": selected_reality_target,
            "hy2_up_mbps": hy2_up_mbps,
            "hy2_down_mbps": hy2_down_mbps,
            "cf_host": cf_host,
            "cf_tunnel_token": effective_cf_token,
            "ws_port": ws_port,
            "ws_path": ws_path,
            "front_node_id": front_node_id,
            "backend_node_id": backend_node_id,
            "manual_country_code": manual_country_code,
            "manual_region_label": manual_region_label,
            "last_vless_link": last_vless_link,
            "import_group_ids": [value for value in import_group_ids if value],
        },
        editing_node_id=node_id,
    )

    if not errors and is_direct_deploy_protocol(payload.get("protocol_type")):
        conflict = find_direct_vless_port_conflict(
            str(payload["ip"]),
            int(payload["public_port"]),
            int(payload["listen_port"]),
            exclude_node_id=node_id,
        )
        if conflict:
            errors.append("已存在相同 IP + 公网端口或监听端口 的节点记录")

    if errors:
        return render_node_form(
            request,
            title=f"编辑节点 · {node['name']}",
            mode="edit",
            node_id=node_id,
            form_values=payload,
            errors=errors,
            form_kind=("chain" if is_chain_protocol(payload.get("protocol_type")) else ("import" if is_import_protocol(payload.get("protocol_type")) else "direct")),
        )

    if is_tunnel_protocol(payload.get("protocol_type")):
        existing = dict(node)
        existing.update(payload)
        payload["last_vless_link"] = build_tunnel_vless_link(existing) or str(node["last_vless_link"] or "")
    elif is_import_protocol(payload.get("protocol_type")):
        payload["last_vless_link"] = str(node["last_vless_link"] or payload.get("last_vless_link") or "")
    else:
        existing = dict(node)
        existing.update(payload)
        payload["last_vless_link"] = vless_link_with_node_remark(str(node["last_vless_link"] or ""), existing)
    update_node_record(node_id, payload)
    if is_import_protocol(payload.get("protocol_type")):
        set_node_import_group_ids(node_id, list(payload.get("import_group_ids", [])))
    return RedirectResponse(url=f"/nodes/{node_id}", status_code=303)


@app.post("/tags")
@login_required
async def tag_create_submit(request: Request, name: str = Form(...), color: str = Form(TAG_COLORS[0])):
    name = name.strip()
    color = color.strip() or TAG_COLORS[0]
    if name:
        try:
            create_tag(name, color)
        except Exception:
            pass
    return RedirectResponse(url="/nodes", status_code=303)


@app.post("/tags/{tag_id}/delete")
@login_required
async def tag_delete_submit(request: Request, tag_id: str):
    delete_tag(tag_id)
    return RedirectResponse(url="/nodes", status_code=303)


@app.post("/nodes/{node_id}/rename")
@login_required
async def node_rename_submit(request: Request, node_id: str, name: str = Form(...), return_to: str = Form("/nodes")):
    new_name = name.strip()
    if get_node(node_id) and new_name:
        rename_node_record(node_id, new_name[:80])
    return RedirectResponse(url=sanitize_return_to(return_to), status_code=303)


@app.post("/nodes/{node_id}/tags")
@login_required
async def node_tags_submit(request: Request, node_id: str, tag_ids: list[str] = Form([]), return_to: str = Form("/nodes")):
    if get_node(node_id):
        set_node_tags(node_id, tag_ids)
    return RedirectResponse(url=sanitize_return_to(return_to), status_code=303)


@app.post("/nodes/{node_id}/reinstall")
@login_required
async def node_reinstall_submit(request: Request, node_id: str):
    node = get_node(node_id)
    if not node:
        return templates.TemplateResponse(
            request,
            "not-found.html",
            {"request": request, "title": "未找到节点", "message": "节点不存在"},
            status_code=404,
        )

    deploy_id = create_deployment_record(node_id=node_id, action_type="chain_generate" if node["protocol_type"] == PROTOCOL_CHAIN else "reinstall")
    if node["protocol_type"] == PROTOCOL_CHAIN:
        try:
            summary, raw, link, _meta = await run_in_threadpool(generate_chain_deployment, node_id)
            mark_chain_deployment_success(deploy_id, summary, raw, link)
        except Exception as exc:
            mark_chain_deployment_failed(deploy_id, str(exc))
        return RedirectResponse(url=f"/deployments/{deploy_id}", status_code=303)

    submit_reinstall_job(deploy_id=deploy_id, node=dict(node))
    return RedirectResponse(url=f"/deployments/{deploy_id}", status_code=303)


@app.get("/deployments/{deploy_id}", response_class=HTMLResponse)
@login_required
async def deployment_detail_page(request: Request, deploy_id: str):
    deployment = get_deployment(deploy_id)
    if not deployment:
        return templates.TemplateResponse(
            request,
            "not-found.html",
            {"request": request, "title": "未找到任务", "message": "部署任务不存在"},
            status_code=404,
        )

    node = get_node(deployment["node_id"])
    return templates.TemplateResponse(
        request,
        "deployment-detail.html",
        {
            "request": request,
            "title": f"部署任务 · {deploy_id}",
            "deployment": deployment,
            "node": node,
            "deploy_steps": build_deploy_steps(deployment["raw_log"], deployment["result"], deployment["failure_stage"]),
            "auto_refresh": deployment["result"] in {"pending", "running"} or is_deploy_running(deploy_id),
        },
    )


@app.get("/api/deployments/{deploy_id}")
@login_required
async def deployment_status_api(request: Request, deploy_id: str):
    deployment = get_deployment(deploy_id)
    if not deployment:
        return JSONResponse({"error": "not_found"}, status_code=404)
    return JSONResponse(
        {
            "deploy_id": deployment["deploy_id"],
            "node_id": deployment["node_id"],
            "result": deployment["result"],
            "failure_stage": deployment["failure_stage"],
            "summary_log": deployment["summary_log"],
            "raw_log": deployment["raw_log"],
            "generated_vless_link": deployment["generated_vless_link"],
            "started_at": deployment["started_at"],
            "ended_at": deployment["ended_at"],
            "running": is_deploy_running(deploy_id),
        }
    )


@app.post("/nodes/{node_id}/delete")
@login_required
async def node_delete_submit(
    request: Request,
    node_id: str,
    return_to: str = Query("/nodes"),
    cleanup_remote: str = Query("0"),
):
    safe_return = sanitize_return_to(return_to)
    node = get_node(node_id)
    if not node:
        return RedirectResponse(url=safe_return, status_code=303)
    if cleanup_remote == "1" and node["protocol_type"] == PROTOCOL_CHAIN and node.get("front_node_id"):
        front = get_node(str(node["front_node_id"]))
        if front:
            try:
                await run_in_threadpool(remove_front_chain_config, dict(front), chain_tag=f"chain-{node_id}")
            except Exception:
                pass
    delete_node_record(node_id)
    return RedirectResponse(url=safe_return, status_code=303)


def _svg_polyline_points(values: list[float], *, width: int = 240, height: int = 44, max_val: float | None = None, auto_scale: bool = False) -> str:
    if len(values) < 2:
        return ""
    if auto_scale:
        vmin, vmax = min(values), max(values)
        if abs(vmax - vmin) < 0.001:
            lo, hi = vmin - 1.0, vmax + 1.0
        else:
            pad = (vmax - vmin) * 0.12
            lo, hi = vmin - pad, vmax + pad
    else:
        lo = 0.0
        hi = max_val if (max_val is not None and max_val > 0) else max(max(values), 0.1)
    span = max(hi - lo, 0.001)
    step = width / (len(values) - 1)
    pts = []
    for idx, val in enumerate(values):
        x = round(idx * step, 1)
        clamped = max(lo, min(hi, float(val)))
        y = round(height - 4 - ((clamped - lo) / span) * (height - 8), 1)
        pts.append(f"{x},{y}")
    return " ".join(pts)


def build_telemetry_sparklines(node_id: str) -> dict[str, object] | None:
    rows = list_recent_agent_reports(node_id, limit=30)
    mem_pcts: list[float] = []
    loads: list[float] = []
    for row in rows:
        try:
            payload = json.loads(row.get("payload_json") or "{}")
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        total_mb = payload.get("mem_total_mb")
        used_mb = payload.get("mem_used_mb")
        if total_mb and float(total_mb) > 0 and used_mb is not None:
            mem_pcts.append(round((float(used_mb) / float(total_mb)) * 100.0, 1))
        load_raw = str(payload.get("load_avg") or "").strip()
        if load_raw:
            first = load_raw.split(",")[0].split()[0]
            try:
                loads.append(round(float(first), 2))
            except ValueError:
                pass
    if len(mem_pcts) < 2 and len(loads) < 2:
        return None
    return {
        "mem_points": _svg_polyline_points(mem_pcts, max_val=100.0) if len(mem_pcts) >= 2 else "",
        "mem_latest": mem_pcts[-1] if mem_pcts else None,
        "mem_max": max(mem_pcts) if mem_pcts else None,
        "mem_count": len(mem_pcts),
        "load_points": _svg_polyline_points(loads, auto_scale=True) if len(loads) >= 2 else "",
        "load_latest": loads[-1] if loads else None,
        "load_max": max(loads) if loads else None,
        "load_count": len(loads),
    }


def build_deploy_steps(raw_log: str | None, result: str | None, failure_stage: str | None) -> list[dict[str, str]]:
    text = str(raw_log or "")
    stages = [
        ("ssh_probe", "SSH 连通", ("ssh_probe",)),
        ("system_probe", "环境探测", ("system_probe",)),
        ("install", "安装配置", ("install_singbox", "write_config", "remote_install", "deploy_script")),
        ("verify", "端口校验", ("listen_check", "verify", "cert")),
        ("agent", "Agent 注册", ("install_agent", "agent")),
        ("done", "完成", ("done", "finished", "deploy finished")),
    ]
    res = str(result or "").lower()
    fail_stage = str(failure_stage or "").lower()
    matched_idx = -1
    for i, (_key, _label, tokens) in enumerate(stages):
        if any(f"[stage] {t}" in text.lower() or t in text.lower() for t in tokens):
            matched_idx = i
    if res == "success":
        return [{"key": k, "label": lbl, "state": "done"} for k, lbl, _ in stages]
    items: list[dict[str, str]] = []
    failed_marked = False
    for i, (key, label, tokens) in enumerate(stages):
        state = "pending"
        if res == "failed":
            if fail_stage and any(t in fail_stage for t in tokens):
                state = "failed"
                failed_marked = True
            elif i < matched_idx and not failed_marked:
                state = "done"
            elif i == matched_idx and not failed_marked:
                state = "failed"
                failed_marked = True
        else:
            if i < matched_idx:
                state = "done"
            elif i == matched_idx:
                state = "running"
        items.append({"key": key, "label": label, "state": state})
    return items


@app.post("/nodes/{node_id}/rotate-agent-token")
@login_required
async def rotate_node_agent_token_action(request: Request, node_id: str):
    node = get_node(node_id)
    if not node:
        return RedirectResponse(url="/nodes", status_code=303)
    rotate_node_agent_token(node_id)
    return RedirectResponse(url=f"/nodes/{node_id}", status_code=303)


@app.get("/reality-targets", response_class=HTMLResponse)
@login_required
async def reality_targets_page(request: Request):
    return templates.TemplateResponse(
        request,
        "reality-targets.html",
        {
            "request": request,
            "title": "Reality 域名池",
            "targets": list_reality_targets(),
            "error": request.query_params.get("error", ""),
        },
    )


@app.post("/reality-targets")
@login_required
async def create_reality_target_action(
    request: Request,
    domain: str = Form(""),
    note: str = Form(""),
    is_default: str = Form(""),
):
    clean = normalize_target_domain(domain)
    if not clean or not is_valid_public_domain(clean):
        return RedirectResponse(url="/reality-targets?error=请输入合法域名（不含协议与端口）", status_code=303)
    try:
        create_reality_target(clean, note, is_default=is_default in {"1", "true", "on"})
    except Exception:
        return RedirectResponse(url="/reality-targets?error=域名已存在或保存失败", status_code=303)
    return RedirectResponse(url="/reality-targets", status_code=303)


@app.post("/reality-targets/{target_id}/delete")
@login_required
async def delete_reality_target_action(request: Request, target_id: str):
    delete_reality_target(target_id)
    return RedirectResponse(url="/reality-targets", status_code=303)


@app.post("/api/reality-targets/probe")
@login_required
async def reality_target_probe_api(request: Request):
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid_json"}, status_code=400)
    domain = str(body.get("domain", "")).strip()
    result = await run_in_threadpool(probe_reality_target, domain)
    save_reality_probe_result(result.get("domain") or domain, result)
    return JSONResponse(result)


def _sync_node_ddns(node: dict, candidate_ip: str) -> dict[str, object]:
    provider = str(node.get("ddns_provider") or "cloudflare").strip().lower()
    domain = str(node.get("ddns_domain") or "").strip()
    token = str(node.get("ddns_api_token") or "").strip()
    if provider == "webhook":
        res = trigger_webhook_ddns(webhook_url=token, domain=domain, ip_address=candidate_ip)
    else:
        res = update_cloudflare_dns_record(
            api_token=token,
            zone_id=str(node.get("ddns_zone_id") or "").strip(),
            record_name=domain,
            ip_address=candidate_ip,
            record_id=str(node.get("ddns_record_id") or "").strip(),
        )
    if res.get("ok"):
        update_node_ddns_state(
            str(node["node_id"]),
            last_ip=candidate_ip,
            record_id=str(res.get("record_id") or ""),
        )
    return res


def build_node_mini_telemetry(node) -> dict[str, object] | None:
    if node["protocol_type"] == PROTOCOL_IMPORT:
        return None
    raw = node["last_report_json"]
    mem_pct = None
    load_val = None
    if raw:
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            data = {}
        if isinstance(data, dict):
            total_mb = data.get("mem_total_mb")
            used_mb = data.get("mem_used_mb")
            if total_mb and float(total_mb) > 0 and used_mb is not None:
                mem_pct = max(0, min(100, int(round((float(used_mb) / float(total_mb)) * 100.0))))
            load_raw = str(data.get("load_avg") or "").strip()
            if load_raw:
                try:
                    load_val = round(float(load_raw.split(",")[0].split()[0]), 2)
                except ValueError:
                    load_val = None
    rows = list_recent_agent_reports(node["node_id"], limit=20)
    load_series: list[float] = []
    for row in rows:
        try:
            d = json.loads(row.get("payload_json") or "{}")
        except (TypeError, ValueError):
            continue
        if isinstance(d, dict) and d.get("load_avg"):
            try:
                load_series.append(round(float(str(d["load_avg"]).split(",")[0].split()[0]), 2))
            except (TypeError, ValueError):
                pass
    if mem_pct is None and load_val is None and not load_series:
        return None
    return {
        "mem_pct": mem_pct,
        "load_val": load_val,
        "spark_points": _svg_polyline_points(load_series, width=52, height=18, auto_scale=True) if len(load_series) >= 2 else "",
    }


@app.post("/reality-targets/{target_id}/set-default")
@login_required
async def set_default_reality_target_action(request: Request, target_id: str):
    set_default_reality_target(target_id)
    return RedirectResponse(url="/reality-targets", status_code=303)


@app.post("/api/reality-targets/probe-all")
@login_required
async def reality_target_probe_all_api(request: Request):
    targets = list_reality_targets()
    results = []
    for t in targets:
        res = await run_in_threadpool(probe_reality_target, t["domain"])
        save_reality_probe_result(t["domain"], res)
        results.append(res)
    return JSONResponse({"ok": True, "results": results})


@app.post("/nodes/{node_id}/ddns")
@login_required
async def update_node_ddns_action(
    request: Request,
    node_id: str,
    ddns_enabled: str = Form(""),
    ddns_provider: str = Form("cloudflare"),
    ddns_domain: str = Form(""),
    ddns_zone_id: str = Form(""),
    ddns_api_token: str = Form(""),
):
    node = get_node(node_id)
    if not node:
        return RedirectResponse(url="/nodes", status_code=303)
    update_node_ddns_config(
        node_id,
        ddns_enabled=ddns_enabled in {"1", "true", "on"},
        ddns_provider=ddns_provider if ddns_provider in {"cloudflare", "webhook"} else "cloudflare",
        ddns_domain=ddns_domain,
        ddns_zone_id=ddns_zone_id,
        ddns_api_token=ddns_api_token if ddns_api_token.strip() else None,
    )
    return RedirectResponse(url=f"/nodes/{node_id}", status_code=303)
