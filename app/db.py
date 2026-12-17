from __future__ import annotations

import secrets
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlparse

from .config import AGENT_REPORT_MAX_PER_NODE, DATA_DIR, DB_PATH
from .crypto import decrypt_secret, encrypt_secret
from .regions import replace_vless_fragment


NODE_SCHEMA = """
CREATE TABLE IF NOT EXISTS nodes (
    node_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    ip TEXT NOT NULL,
    ssh_port INTEGER NOT NULL,
    ssh_user TEXT NOT NULL,
    ssh_password TEXT NOT NULL,
    protocol_type TEXT NOT NULL DEFAULT 'vless_reality_singbox',
    front_node_id TEXT,
    backend_node_id TEXT,
    chain_mode TEXT,
    public_port INTEGER NOT NULL,
    listen_port INTEGER NOT NULL,
    selected_reality_target TEXT,
    generated_uuid TEXT,
    generated_private_key TEXT,
    generated_public_key TEXT,
    generated_short_id TEXT,
    last_vless_link TEXT,
    cf_host TEXT,
    cf_tunnel_token TEXT,
    ws_port INTEGER NOT NULL DEFAULT 8080,
    ws_path TEXT NOT NULL DEFAULT '/',
    hy2_up_mbps INTEGER NOT NULL DEFAULT 200,
    hy2_down_mbps INTEGER NOT NULL DEFAULT 1000,
    agent_token TEXT,
    status TEXT NOT NULL DEFAULT 'never_deployed',
    last_seen_at TEXT,
    last_report_json TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY(front_node_id) REFERENCES nodes(node_id),
    FOREIGN KEY(backend_node_id) REFERENCES nodes(node_id)
);
"""

DEPLOY_SCHEMA = """
CREATE TABLE IF NOT EXISTS deployments (
    deploy_id TEXT PRIMARY KEY,
    node_id TEXT NOT NULL,
    action_type TEXT NOT NULL,
    started_at TEXT NOT NULL,
    ended_at TEXT,
    result TEXT NOT NULL,
    failure_stage TEXT,
    summary_log TEXT,
    raw_log TEXT,
    generated_vless_link TEXT,
    FOREIGN KEY(node_id) REFERENCES nodes(node_id)
);
"""

REPORT_SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_reports (
    report_id INTEGER PRIMARY KEY AUTOINCREMENT,
    node_id TEXT NOT NULL,
    report_time TEXT NOT NULL,
    overall_status TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY(node_id) REFERENCES nodes(node_id)
);
"""

SETTINGS_SCHEMA = """
CREATE TABLE IF NOT EXISTS app_settings (
    setting_key TEXT PRIMARY KEY,
    setting_value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""

TAG_SCHEMA = """
CREATE TABLE IF NOT EXISTS tags (
    tag_id TEXT PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    color TEXT NOT NULL DEFAULT '#4c8dff',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""

NODE_TAG_SCHEMA = """
CREATE TABLE IF NOT EXISTS node_tags (
    node_id TEXT NOT NULL,
    tag_id TEXT NOT NULL,
    PRIMARY KEY (node_id, tag_id),
    FOREIGN KEY(node_id) REFERENCES nodes(node_id) ON DELETE CASCADE,
    FOREIGN KEY(tag_id) REFERENCES tags(tag_id) ON DELETE CASCADE
);
"""

IMPORT_GROUP_SCHEMA = """
CREATE TABLE IF NOT EXISTS import_groups (
    group_id TEXT PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""

NODE_IMPORT_GROUP_SCHEMA = """
CREATE TABLE IF NOT EXISTS node_import_groups (
    node_id TEXT NOT NULL,
    group_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (node_id, group_id),
    FOREIGN KEY(node_id) REFERENCES nodes(node_id) ON DELETE CASCADE,
    FOREIGN KEY(group_id) REFERENCES import_groups(group_id) ON DELETE CASCADE
);
"""


DATA_DIR.mkdir(parents=True, exist_ok=True)


_ENCRYPTED_NODE_FIELDS = ("ssh_password", "cf_tunnel_token", "generated_private_key", "ddns_api_token")


def _decrypt_node_row(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    data = dict(row)
    for field in _ENCRYPTED_NODE_FIELDS:
        if field in data and data[field] is not None:
            data[field] = decrypt_secret(str(data[field]))
    return data


def _decrypt_node_rows(rows: list[sqlite3.Row]) -> list[dict[str, Any]]:
    return [_decrypt_node_row(row) for row in rows if row is not None]  # type: ignore[misc]


@contextmanager
def get_conn():
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
    except sqlite3.Error:
        pass
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()



def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()



def _table_columns(conn: sqlite3.Connection, table_name: str) -> set[str]:
    rows = conn.execute(f"PRAGMA table_info({table_name})").fetchall()
    return {row["name"] for row in rows}



def _ensure_column(conn: sqlite3.Connection, table_name: str, column_name: str, column_definition: str) -> None:
    if column_name in _table_columns(conn, table_name):
        return
    conn.execute(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {column_definition}")



def migrate_db(conn: sqlite3.Connection) -> None:
    _ensure_column(conn, "nodes", "front_node_id", "TEXT")
    _ensure_column(conn, "nodes", "backend_node_id", "TEXT")
    _ensure_column(conn, "nodes", "chain_mode", "TEXT")
    _ensure_column(conn, "nodes", "manual_country_code", "TEXT")
    _ensure_column(conn, "nodes", "manual_region_label", "TEXT")
    _ensure_column(conn, "nodes", "cf_host", "TEXT")
    _ensure_column(conn, "nodes", "cf_tunnel_token", "TEXT")
    _ensure_column(conn, "nodes", "ws_port", "INTEGER NOT NULL DEFAULT 8080")
    _ensure_column(conn, "nodes", "ws_path", "TEXT NOT NULL DEFAULT '/'")
    _ensure_column(conn, "nodes", "hy2_up_mbps", "INTEGER NOT NULL DEFAULT 200")
    _ensure_column(conn, "nodes", "hy2_down_mbps", "INTEGER NOT NULL DEFAULT 1000")
    _ensure_column(conn, "nodes", "import_group_id", "TEXT")
    _ensure_column(conn, "nodes", "ssh_host_key_fingerprint", "TEXT")
    _ensure_column(conn, "nodes", "ddns_enabled", "INTEGER NOT NULL DEFAULT 0")
    _ensure_column(conn, "nodes", "ddns_provider", "TEXT NOT NULL DEFAULT 'cloudflare'")
    _ensure_column(conn, "nodes", "ddns_domain", "TEXT")
    _ensure_column(conn, "nodes", "ddns_zone_id", "TEXT")
    _ensure_column(conn, "nodes", "ddns_record_id", "TEXT")
    _ensure_column(conn, "nodes", "ddns_api_token", "TEXT")
    _ensure_column(conn, "nodes", "ddns_last_ip", "TEXT")
    _ensure_column(conn, "nodes", "ddns_last_changed_at", "TEXT")
    _ensure_column(conn, "reality_targets", "last_probe_ok", "INTEGER")
    _ensure_column(conn, "reality_targets", "last_probe_tls", "TEXT")
    _ensure_column(conn, "reality_targets", "last_probe_alpn", "TEXT")
    _ensure_column(conn, "reality_targets", "last_probe_latency_ms", "INTEGER")
    _ensure_column(conn, "reality_targets", "last_probe_error", "TEXT")
    _ensure_column(conn, "reality_targets", "last_probe_at", "TEXT")



def init_db() -> None:
    with get_conn() as conn:
        conn.execute(NODE_SCHEMA)
        conn.execute(DEPLOY_SCHEMA)
        conn.execute(REPORT_SCHEMA)
        conn.execute(SETTINGS_SCHEMA)
        conn.execute(TAG_SCHEMA)
        conn.execute(NODE_TAG_SCHEMA)
        conn.execute(IMPORT_GROUP_SCHEMA)
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_import_groups_name ON import_groups(name)")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS reality_targets (
                target_id TEXT PRIMARY KEY,
                domain TEXT NOT NULL UNIQUE,
                note TEXT NOT NULL DEFAULT '',
                is_default INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            )
        """)
        migrate_db(conn)
        conn.execute(NODE_IMPORT_GROUP_SCHEMA)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_node_import_groups_group ON node_import_groups(group_id, node_id)")
        ts = now_iso()
        conn.execute(
            "INSERT OR IGNORE INTO import_groups (group_id, name, created_at, updated_at) "
            "SELECT 'import_default', '默认组', ?, ? WHERE EXISTS "
            "(SELECT 1 FROM nodes WHERE protocol_type = 'imported_vless')",
            (ts, ts),
        )
        conn.execute(
            "UPDATE nodes SET import_group_id = 'import_default' "
            "WHERE protocol_type = 'imported_vless' AND import_group_id IS NULL "
            "AND EXISTS (SELECT 1 FROM import_groups WHERE group_id = 'import_default')"
        )
        conn.execute(
            "INSERT OR IGNORE INTO node_import_groups (node_id, group_id, created_at) "
            "SELECT node_id, import_group_id, ? FROM nodes "
            "WHERE protocol_type = 'imported_vless' AND import_group_id IS NOT NULL",
            (ts,),
        )
        conn.execute("""
            CREATE TABLE IF NOT EXISTS reality_targets (
                target_id TEXT PRIMARY KEY,
                domain TEXT NOT NULL UNIQUE,
                note TEXT NOT NULL DEFAULT '',
                is_default INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            )
        """)
        existing_targets = conn.execute("SELECT COUNT(*) FROM reality_targets").fetchone()[0]
        if existing_targets == 0:
            defaults = [
                ("rt_microsoft", "www.microsoft.com", "通用默认 / 稳定 TLS 1.3", 1),
                ("rt_apple", "www.apple.com", "Apple 全球 CDN", 0),
                ("rt_cloudflare", "www.cloudflare.com", "Cloudflare 边缘节点", 0),
                ("rt_amazon", "www.amazon.com", "Amazon 站点", 0),
            ]
            conn.executemany(
                "INSERT OR IGNORE INTO reality_targets (target_id, domain, note, is_default, created_at) VALUES (?, ?, ?, ?, ?)",
                [(tid, dom, note, is_def, ts) for tid, dom, note, is_def in defaults],
            )



def list_import_groups() -> list[sqlite3.Row]:
    with get_conn() as conn:
        return conn.execute("SELECT * FROM import_groups ORDER BY name COLLATE NOCASE, created_at").fetchall()



def create_import_group(name: str) -> str:
    group_id = f"import_group_{uuid.uuid4().hex[:12]}"
    clean_name = name.strip()[:40]
    if not clean_name:
        raise ValueError("分组名称不能为空")
    ts = now_iso()
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO import_groups (group_id, name, created_at, updated_at) VALUES (?, ?, ?, ?)",
            (group_id, clean_name, ts, ts),
        )
    return group_id



def get_node_import_group_ids(node_id: str) -> list[str]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT group_id FROM node_import_groups WHERE node_id = ? ORDER BY created_at, group_id",
            (node_id,),
        ).fetchall()
        return [str(row["group_id"]) for row in rows]



def set_node_import_group_ids(node_id: str, group_ids: list[str]) -> None:
    clean_ids = list(dict.fromkeys(str(group_id).strip() for group_id in group_ids if str(group_id).strip()))
    ts = now_iso()
    with get_conn() as conn:
        if clean_ids:
            placeholders = ",".join("?" for _ in clean_ids)
            valid_rows = conn.execute(
                f"SELECT group_id FROM import_groups WHERE group_id IN ({placeholders})",
                tuple(clean_ids),
            ).fetchall()
            valid_ids = [str(row["group_id"]) for row in valid_rows]
        else:
            valid_ids = []
        conn.execute("DELETE FROM node_import_groups WHERE node_id = ?", (node_id,))
        conn.executemany(
            "INSERT INTO node_import_groups (node_id, group_id, created_at) VALUES (?, ?, ?)",
            [(node_id, group_id, ts) for group_id in valid_ids],
        )
        conn.execute(
            "UPDATE nodes SET import_group_id = ? WHERE node_id = ?",
            (valid_ids[0] if valid_ids else None, node_id),
        )



def delete_import_group(group_id: str) -> bool:
    with get_conn() as conn:
        conn.execute("DELETE FROM node_import_groups WHERE group_id = ?", (group_id,))
        conn.execute("UPDATE nodes SET import_group_id = NULL WHERE import_group_id = ?", (group_id,))
        cur = conn.execute("DELETE FROM import_groups WHERE group_id = ?", (group_id,))
        return cur.rowcount > 0



def list_nodes() -> list[dict[str, Any]]:
    with get_conn() as conn:
        return _decrypt_node_rows(conn.execute(
            """
            SELECT
                nodes.*,
                front.name AS front_node_name,
                backend.name AS backend_node_name,
                COALESCE(
                    (SELECT GROUP_CONCAT(group_id, ',') FROM node_import_groups WHERE node_id = nodes.node_id),
                    nodes.import_group_id
                ) AS import_group_ids,
                COALESCE(
                    (SELECT GROUP_CONCAT(import_groups.name, ', ') FROM node_import_groups JOIN import_groups USING (group_id) WHERE node_id = nodes.node_id),
                    (SELECT name FROM import_groups WHERE group_id = nodes.import_group_id)
                ) AS import_group_name
            FROM nodes
            LEFT JOIN nodes AS front ON nodes.front_node_id = front.node_id
            LEFT JOIN nodes AS backend ON nodes.backend_node_id = backend.node_id
            ORDER BY nodes.updated_at DESC, nodes.created_at DESC
            """
        ).fetchall())



def list_direct_vless_nodes() -> list[dict[str, Any]]:
    with get_conn() as conn:
        return _decrypt_node_rows(conn.execute(
            """
            SELECT nodes.*,
                   COALESCE(
                       (SELECT GROUP_CONCAT(group_id, ',') FROM node_import_groups WHERE node_id = nodes.node_id),
                       import_group_id
                   ) AS import_group_ids
            FROM nodes
            WHERE protocol_type = 'vless_reality_singbox'
              AND TRIM(COALESCE(ip, '')) != ''
              AND COALESCE(public_port, 0) > 0
              AND TRIM(COALESCE(last_vless_link, '')) != ''
            ORDER BY updated_at DESC, created_at DESC
            """
        ).fetchall())


def list_chain_backend_nodes() -> list[dict[str, Any]]:
    with get_conn() as conn:
        return _decrypt_node_rows(conn.execute(
            """
            SELECT * FROM nodes
            WHERE protocol_type IN ('vless_reality_singbox', 'imported_vless')
              AND TRIM(COALESCE(ip, '')) != ''
              AND COALESCE(public_port, 0) > 0
              AND TRIM(COALESCE(last_vless_link, '')) != ''
            ORDER BY updated_at DESC, created_at DESC
            """
        ).fetchall())


def list_chain_nodes_for_front(front_node_id: str) -> list[dict[str, Any]]:
    with get_conn() as conn:
        return _decrypt_node_rows(
            conn.execute(
                """
                SELECT * FROM nodes
                WHERE protocol_type = 'vless_chain'
                  AND front_node_id = ?
                  AND TRIM(COALESCE(generated_uuid, '')) != ''
                  AND TRIM(COALESCE(backend_node_id, '')) != ''
                ORDER BY created_at ASC
                """,
                (front_node_id,),
            ).fetchall()
        )


def list_subscribable_nodes(protocol_type: str | Sequence[str] | None = None) -> list[dict[str, Any]]:
    query = """
        SELECT
            nodes.*,
            COALESCE(
                (SELECT GROUP_CONCAT(group_id, ',')
                 FROM node_import_groups
                 WHERE node_id = nodes.node_id),
                nodes.import_group_id
            ) AS import_group_ids
        FROM nodes
        WHERE TRIM(COALESCE(last_vless_link, '')) != ''
    """
    params: list[Any] = []
    if protocol_type:
        protocol_types = [protocol_type] if isinstance(protocol_type, str) else list(protocol_type)
        placeholders = ",".join("?" for _ in protocol_types)
        query += f" AND protocol_type IN ({placeholders})"
        params.extend(protocol_types)
    query += " ORDER BY updated_at DESC, created_at DESC"
    with get_conn() as conn:
        return _decrypt_node_rows(conn.execute(query, tuple(params)).fetchall())


def list_direct_vless_nodes_by_endpoint(ip: str, ssh_port: int) -> list[dict[str, Any]]:
    with get_conn() as conn:
        return _decrypt_node_rows(
            conn.execute(
                """
                SELECT * FROM nodes
                WHERE protocol_type IN ('vless_reality_singbox', 'hysteria2', 'anytls', 'ss2022', 'tuic')
                  AND ip = ?
                  AND ssh_port = ?
                ORDER BY created_at ASC, updated_at ASC
                """,
                (ip, ssh_port),
            ).fetchall()
        )


def find_direct_vless_port_conflict(
    ip: str,
    public_port: int,
    listen_port: int,
    *,
    exclude_node_id: str | None = None,
) -> dict[str, Any] | None:
    query = """
        SELECT * FROM nodes
        WHERE protocol_type IN ('vless_reality_singbox', 'hysteria2', 'anytls', 'ss2022', 'tuic')
          AND ip = ?
          AND (public_port = ? OR listen_port = ?)
    """
    params: list[Any] = [ip, public_port, listen_port]
    if exclude_node_id:
        query += " AND node_id != ?"
        params.append(exclude_node_id)
    query += " ORDER BY updated_at DESC, created_at DESC LIMIT 1"
    with get_conn() as conn:
        return _decrypt_node_row(conn.execute(query, tuple(params)).fetchone())


def get_node(node_id: str) -> dict[str, Any] | None:
    with get_conn() as conn:
        return _decrypt_node_row(conn.execute(
            """
            SELECT
                nodes.*,
                front.name AS front_node_name,
                backend.name AS backend_node_name,
                COALESCE(
                    (SELECT GROUP_CONCAT(group_id, ',') FROM node_import_groups WHERE node_id = nodes.node_id),
                    nodes.import_group_id
                ) AS import_group_ids,
                COALESCE(
                    (SELECT GROUP_CONCAT(import_groups.name, ', ') FROM node_import_groups JOIN import_groups USING (group_id) WHERE node_id = nodes.node_id),
                    (SELECT name FROM import_groups WHERE group_id = nodes.import_group_id)
                ) AS import_group_name
            FROM nodes
            LEFT JOIN nodes AS front ON nodes.front_node_id = front.node_id
            LEFT JOIN nodes AS backend ON nodes.backend_node_id = backend.node_id
            WHERE nodes.node_id = ?
            """,
            (node_id,),
        ).fetchone())


def find_node_by_endpoint(ip: str, ssh_port: int, exclude_node_id: str | None = None) -> dict[str, Any] | None:
    query = "SELECT * FROM nodes WHERE ip = ? AND ssh_port = ? AND protocol_type IN ('vless_reality_singbox', 'hysteria2', 'anytls', 'ss2022', 'tuic')"
    params: list[Any] = [ip, ssh_port]
    if exclude_node_id:
        query += " AND node_id != ?"
        params.append(exclude_node_id)
    with get_conn() as conn:
        return _decrypt_node_row(conn.execute(query, tuple(params)).fetchone())



def build_node_id() -> str:
    return f"node_{uuid.uuid4().hex[:12]}"



def build_agent_token() -> str:
    return secrets.token_urlsafe(24)



def build_subscription_token() -> str:
    return secrets.token_urlsafe(32)



def get_or_create_subscription_token() -> str:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT setting_value FROM app_settings WHERE setting_key = ?",
            ("subscription_token",),
        ).fetchone()
        if row and row["setting_value"]:
            return row["setting_value"]
        token = build_subscription_token()
        conn.execute(
            "INSERT OR REPLACE INTO app_settings (setting_key, setting_value, updated_at) VALUES (?, ?, ?)",
            ("subscription_token", token, now_iso()),
        )
        return token



def _parse_iso_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def _get_setting(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute(
        "SELECT setting_value FROM app_settings WHERE setting_key = ?",
        (key,),
    ).fetchone()
    if not row:
        return None
    return str(row["setting_value"] or "") or None


def _set_setting(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO app_settings (setting_key, setting_value, updated_at) VALUES (?, ?, ?)",
        (key, value, now_iso()),
    )


def validate_subscription_token(token: str) -> bool:
    token = str(token or "")
    if not token:
        return False
    with get_conn() as conn:
        current_token = _get_setting(conn, "subscription_token")
        if current_token and secrets.compare_digest(token, current_token):
            return True
        previous_token = _get_setting(conn, "subscription_previous_token")
        previous_expires_at = _parse_iso_datetime(_get_setting(conn, "subscription_previous_expires_at"))
        if not previous_token or not previous_expires_at:
            return False
        if previous_expires_at <= datetime.now(timezone.utc):
            return False
        return secrets.compare_digest(token, previous_token)


def rotate_subscription_token() -> dict[str, str]:
    with get_conn() as conn:
        current_token = _get_setting(conn, "subscription_token")
        if not current_token:
            current_token = build_subscription_token()
            _set_setting(conn, "subscription_token", current_token)
        new_token = build_subscription_token()
        expires_at = (datetime.now(timezone.utc) + timedelta(hours=24)).isoformat()
        _set_setting(conn, "subscription_previous_token", current_token)
        _set_setting(conn, "subscription_previous_expires_at", expires_at)
        _set_setting(conn, "subscription_token", new_token)
        return {
            "subscription_token": new_token,
            "previous_token": current_token,
            "previous_expires_at": expires_at,
        }


def get_subscription_token_state() -> dict[str, str | None]:
    with get_conn() as conn:
        current_token = _get_setting(conn, "subscription_token")
        if not current_token:
            current_token = build_subscription_token()
            _set_setting(conn, "subscription_token", current_token)
        previous_token = _get_setting(conn, "subscription_previous_token")
        previous_expires_at = _get_setting(conn, "subscription_previous_expires_at")
        expires_dt = _parse_iso_datetime(previous_expires_at)
        if expires_dt and expires_dt <= datetime.now(timezone.utc):
            previous_token = None
            previous_expires_at = None
        return {
            "subscription_token": current_token,
            "previous_token": previous_token,
            "previous_expires_at": previous_expires_at,
        }


def redact_sensitive_text(text: str | None) -> str:
    value = str(text or "")
    if not value:
        return ""
    replacements: set[str] = set()
    with get_conn() as conn:
        for row in conn.execute(
            """
            SELECT ssh_password, cf_tunnel_token, generated_private_key,
                   generated_uuid, last_vless_link
            FROM nodes
            """
        ).fetchall():
            for key in ["ssh_password", "cf_tunnel_token", "generated_private_key", "generated_uuid", "last_vless_link"]:
                raw_item = str(row[key] or "").strip()
                if len(raw_item) >= 6:
                    replacements.add(raw_item)
                if key in _ENCRYPTED_NODE_FIELDS and raw_item:
                    plain_item = decrypt_secret(raw_item).strip()
                    if len(plain_item) >= 6:
                        replacements.add(plain_item)
        for key in ["subscription_token", "subscription_previous_token"]:
            item = _get_setting(conn, key)
            if item and len(item) >= 6:
                replacements.add(item)
    for item in sorted(replacements, key=len, reverse=True):
        value = value.replace(item, "[REDACTED]")
    import re
    value = re.sub(r"vless://[^\s'\"<>]+", "vless://[REDACTED]", value)
    value = re.sub(r"(eyJ[A-Za-z0-9_\-.]{20,})", "[REDACTED_TOKEN]", value)
    value = re.sub(r"-----BEGIN [^-]+ PRIVATE KEY-----.*?-----END [^-]+ PRIVATE KEY-----", "[REDACTED_PRIVATE_KEY]", value, flags=re.S)
    value = re.sub(r"((?:password|passwd|pwd|token|private[_-]?key|uuid)\s*[=:]\s*)\S+", r"\1[REDACTED]", value, flags=re.I)
    value = re.sub(r"(sshpass\s+-p\s+)(?:'[^']*'|\"[^\"]*\"|\S+)", r"\1[REDACTED]", value, flags=re.I)
    value = re.sub(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b", "[REDACTED_UUID]", value)
    return value



def create_node_record(payload: dict[str, Any]) -> str:
    node_id = build_node_id()
    ts = now_iso()
    protocol_type = payload.get("protocol_type") or "vless_reality_singbox"
    group_ids = payload.get("import_group_ids") or ([payload.get("import_group_id")] if payload.get("import_group_id") else [])
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO nodes (
                node_id, name, ip, ssh_port, ssh_user, ssh_password,
                protocol_type, front_node_id, backend_node_id, chain_mode, import_group_id,
                public_port, listen_port,
                selected_reality_target, generated_uuid, generated_private_key,
                generated_public_key, generated_short_id, last_vless_link,
                cf_host, cf_tunnel_token, ws_port, ws_path,
                hy2_up_mbps, hy2_down_mbps,
                agent_token, status, last_seen_at, last_report_json,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                node_id,
                payload["name"],
                payload["ip"],
                payload["ssh_port"],
                payload["ssh_user"],
                encrypt_secret(payload["ssh_password"]),
                protocol_type,
                payload.get("front_node_id"),
                payload.get("backend_node_id"),
                payload.get("chain_mode"),
                payload.get("import_group_id"),
                payload["public_port"],
                payload["listen_port"],
                payload.get("selected_reality_target"),
                payload.get("generated_uuid"),
                encrypt_secret(payload.get("generated_private_key")) if payload.get("generated_private_key") else payload.get("generated_private_key"),
                payload.get("generated_public_key"),
                payload.get("generated_short_id"),
                payload.get("last_vless_link", ""),
                payload.get("cf_host"),
                encrypt_secret(payload.get("cf_tunnel_token")) if payload.get("cf_tunnel_token") else payload.get("cf_tunnel_token"),
                payload.get("ws_port") or 8080,
                payload.get("ws_path") or "/",
                payload.get("hy2_up_mbps") or 200,
                payload.get("hy2_down_mbps") or 1000,
                build_agent_token(),
                "never_deployed",
                None,
                None,
                ts,
                ts,
            ),
        )
        clean_ids = list(dict.fromkeys(str(group_id).strip() for group_id in group_ids if str(group_id).strip()))
        if clean_ids:
            conn.executemany(
                "INSERT OR IGNORE INTO node_import_groups (node_id, group_id, created_at) VALUES (?, ?, ?)",
                [(node_id, group_id, ts) for group_id in clean_ids],
            )
    return node_id



def rename_node_record(node_id: str, name: str) -> bool:
    with get_conn() as conn:
        cur = conn.execute(
            "UPDATE nodes SET name = ?, updated_at = ? WHERE node_id = ?",
            (name, now_iso(), node_id),
        )
        return cur.rowcount > 0



def update_node_record(node_id: str, payload: dict[str, Any]) -> None:
    with get_conn() as conn:
        conn.execute(
            """
            UPDATE nodes
            SET name = ?,
                ip = ?,
                ssh_port = ?,
                ssh_user = ?,
                ssh_password = ?,
                protocol_type = COALESCE(?, protocol_type),
                front_node_id = ?,
                backend_node_id = ?,
                chain_mode = ?,
                import_group_id = ?,
                public_port = ?,
                listen_port = ?,
                manual_country_code = ?,
                manual_region_label = ?,
                selected_reality_target = ?,
                last_vless_link = ?,
                cf_host = ?,
                cf_tunnel_token = ?,
                ws_port = ?,
                ws_path = ?,
                hy2_up_mbps = ?,
                hy2_down_mbps = ?,
                updated_at = ?
            WHERE node_id = ?
            """,
            (
                payload["name"],
                payload["ip"],
                payload["ssh_port"],
                payload["ssh_user"],
                encrypt_secret(payload["ssh_password"]),
                payload.get("protocol_type"),
                payload.get("front_node_id"),
                payload.get("backend_node_id"),
                payload.get("chain_mode"),
                payload.get("import_group_id"),
                payload["public_port"],
                payload["listen_port"],
                payload.get("manual_country_code"),
                payload.get("manual_region_label"),
                payload.get("selected_reality_target"),
                payload.get("last_vless_link"),
                payload.get("cf_host"),
                encrypt_secret(payload.get("cf_tunnel_token")) if payload.get("cf_tunnel_token") else payload.get("cf_tunnel_token"),
                payload.get("ws_port") or 8080,
                payload.get("ws_path") or "/",
                payload.get("hy2_up_mbps") or 200,
                payload.get("hy2_down_mbps") or 1000,
                now_iso(),
                node_id,
            ),
        )
        if "import_group_ids" in payload:
            group_ids = list(dict.fromkeys(str(group_id).strip() for group_id in payload.get("import_group_ids") or [] if str(group_id).strip()))
            conn.execute("DELETE FROM node_import_groups WHERE node_id = ?", (node_id,))
            conn.executemany(
                "INSERT OR IGNORE INTO node_import_groups (node_id, group_id, created_at) VALUES (?, ?, ?)",
                [(node_id, group_id, now_iso()) for group_id in group_ids],
            )



def extract_vless_uuid(vless_link: str | None) -> str:
    link = str(vless_link or "").strip()
    if not link.startswith("vless://"):
        return ""
    try:
        parsed = urlparse(link)
    except ValueError:
        return ""
    return parsed.username or ""


def rebuild_tunnel_vless_link(*, uuid_value: str, cf_host: str, ws_path: str, name: str) -> str:
    safe_path = ws_path or "/"
    return replace_vless_fragment(
        f"vless://{uuid_value}@{cf_host}:443"
        f"?encryption=none&security=tls&type=ws&host={cf_host}&path={safe_path}&sni={cf_host}",
        name,
    )


def backfill_tunnel_generated_fields() -> list[dict[str, str]]:
    updated: list[dict[str, str]] = []
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT node_id, name, cf_host, ws_path, generated_uuid, last_vless_link
            FROM nodes
            WHERE protocol_type = 'cf_vless_ws'
            """
        ).fetchall()
        for row in rows:
            cf_host = str(row["cf_host"] or "").strip()
            current_uuid = str(row["generated_uuid"] or "").strip()
            link_uuid = extract_vless_uuid(row["last_vless_link"])
            uuid_value = current_uuid or link_uuid
            if not (cf_host and uuid_value):
                continue
            last_vless_link = str(row["last_vless_link"] or "").strip()
            if not last_vless_link:
                last_vless_link = rebuild_tunnel_vless_link(
                    uuid_value=uuid_value,
                    cf_host=cf_host,
                    ws_path=str(row["ws_path"] or "/").strip() or "/",
                    name=str(row["name"] or row["node_id"]),
                )
            if current_uuid == uuid_value and str(row["last_vless_link"] or "").strip() == last_vless_link:
                continue
            conn.execute(
                """
                UPDATE nodes
                SET generated_uuid = ?,
                    last_vless_link = ?,
                    updated_at = ?
                WHERE node_id = ?
                """,
                (uuid_value, last_vless_link, now_iso(), row["node_id"]),
            )
            updated.append({
                "node_id": row["node_id"],
                "name": row["name"] or row["node_id"],
                "generated_uuid": uuid_value,
            })
    return updated

def list_tags() -> list[sqlite3.Row]:
    with get_conn() as conn:
        return conn.execute("SELECT * FROM tags ORDER BY name COLLATE NOCASE").fetchall()


def create_tag(name: str, color: str) -> str:
    tag_id = f"tag_{uuid.uuid4().hex[:10]}"
    ts = now_iso()
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO tags (tag_id, name, color, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
            (tag_id, name, color, ts, ts),
        )
    return tag_id


def delete_tag(tag_id: str) -> None:
    with get_conn() as conn:
        conn.execute("DELETE FROM node_tags WHERE tag_id = ?", (tag_id,))
        conn.execute("DELETE FROM tags WHERE tag_id = ?", (tag_id,))


def list_node_tag_ids(node_id: str) -> list[str]:
    with get_conn() as conn:
        rows = conn.execute("SELECT tag_id FROM node_tags WHERE node_id = ?", (node_id,)).fetchall()
        return [row["tag_id"] for row in rows]


def set_node_tags(node_id: str, tag_ids: list[str]) -> None:
    clean_ids = [tag_id for tag_id in dict.fromkeys(tag_ids) if tag_id]
    with get_conn() as conn:
        if clean_ids:
            placeholders = ",".join("?" for _ in clean_ids)
            rows = conn.execute(f"SELECT tag_id FROM tags WHERE tag_id IN ({placeholders})", clean_ids).fetchall()
            clean_ids = [row["tag_id"] for row in rows]
        conn.execute("DELETE FROM node_tags WHERE node_id = ?", (node_id,))
        for tag_id in clean_ids:
            conn.execute("INSERT OR IGNORE INTO node_tags (node_id, tag_id) VALUES (?, ?)", (node_id, tag_id))


def list_node_tags_map() -> dict[str, list[dict[str, str]]]:
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT nt.node_id, t.tag_id, t.name, t.color
            FROM node_tags nt
            JOIN tags t ON nt.tag_id = t.tag_id
            ORDER BY t.name COLLATE NOCASE
            """
        ).fetchall()
    result: dict[str, list[dict[str, str]]] = {}
    for row in rows:
        result.setdefault(row["node_id"], []).append({"tag_id": row["tag_id"], "name": row["name"], "color": row["color"]})
    return result



def ingest_agent_report(node_id: str, overall_status: str, payload_json: str, *, report_time: str | None = None) -> None:
    report_time = report_time or now_iso()
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO agent_reports (node_id, report_time, overall_status, payload_json, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (node_id, report_time, overall_status, payload_json, now_iso()),
        )
        conn.execute(
            """
            UPDATE nodes
            SET status = ?,
                last_seen_at = ?,
                last_report_json = ?,
                updated_at = ?
            WHERE node_id = ?
            """,
            (overall_status, report_time, payload_json, now_iso(), node_id),
        )
        if AGENT_REPORT_MAX_PER_NODE > 0:
            conn.execute(
                """
                DELETE FROM agent_reports
                WHERE node_id = ?
                  AND report_id NOT IN (
                      SELECT report_id FROM agent_reports
                      WHERE node_id = ?
                      ORDER BY report_id DESC
                      LIMIT ?
                  )
                """,
                (node_id, node_id, AGENT_REPORT_MAX_PER_NODE),
            )



def delete_node_record(node_id: str) -> None:
    with get_conn() as conn:
        conn.execute("DELETE FROM deployments WHERE node_id = ?", (node_id,))
        conn.execute("DELETE FROM agent_reports WHERE node_id = ?", (node_id,))
        conn.execute("DELETE FROM nodes WHERE node_id = ?", (node_id,))


def create_demo_node() -> None:
    with get_conn() as conn:
        exists = conn.execute("SELECT 1 FROM nodes LIMIT 1").fetchone()
        if exists:
            return
        ts = now_iso()
        conn.execute(
            """
            INSERT INTO nodes (
                node_id, name, ip, ssh_port, ssh_user, ssh_password,
                protocol_type, front_node_id, backend_node_id, chain_mode,
                public_port, listen_port,
                selected_reality_target, generated_uuid, generated_private_key,
                generated_public_key, generated_short_id, last_vless_link,
                cf_host, cf_tunnel_token, ws_port, ws_path,
                hy2_up_mbps, hy2_down_mbps,
                agent_token, status, last_seen_at, last_report_json,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "node_demo_001",
                "Demo NAT",
                "203.0.113.10",
                22,
                "root",
                "demo-password",
                "vless_reality_singbox",
                None,
                None,
                None,
                443,
                443,
                "www.example.com",
                "11111111-1111-1111-1111-111111111111",
                "demo-private-key",
                "demo-public-key",
                "abcd1234",
                "",
                None,
                None,
                8080,
                "/",
                200,
                1000,
                "demo-agent-token",
                "never_deployed",
                None,
                None,
                ts,
                ts,
            ),
        )



def list_deployments_for_node(node_id: str) -> list[sqlite3.Row]:
    with get_conn() as conn:
        return conn.execute(
            "SELECT * FROM deployments WHERE node_id = ? ORDER BY started_at DESC",
            (node_id,),
        ).fetchall()



def build_deploy_id() -> str:
    return f"deploy_{uuid.uuid4().hex[:12]}"



def create_deployment_record(*, node_id: str, action_type: str) -> str:
    deploy_id = build_deploy_id()
    ts = now_iso()
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO deployments (
                deploy_id, node_id, action_type, started_at, ended_at,
                result, failure_stage, summary_log, raw_log, generated_vless_link
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                deploy_id,
                node_id,
                action_type,
                ts,
                None,
                "pending",
                None,
                "任务已创建，等待执行",
                "[stage] created",
                None,
            ),
        )
        conn.execute(
            "UPDATE nodes SET status = ?, updated_at = ? WHERE node_id = ?",
            ("deploying", ts, node_id),
        )
    return deploy_id



def mark_deployment_running(deploy_id: str) -> None:
    with get_conn() as conn:
        deployment = conn.execute(
            "SELECT node_id FROM deployments WHERE deploy_id = ?",
            (deploy_id,),
        ).fetchone()
        if not deployment:
            return
        ts = now_iso()
        conn.execute(
            "UPDATE deployments SET result = ?, summary_log = ?, raw_log = ? WHERE deploy_id = ?",
            ("running", "任务执行中", "[stage] running", deploy_id),
        )
        conn.execute(
            "UPDATE nodes SET status = ?, updated_at = ? WHERE node_id = ?",
            ("deploying", ts, deployment["node_id"]),
        )



def mark_deployment_success(
    deploy_id: str,
    *,
    summary_log: str,
    raw_log: str,
    generated_vless_link: str,
) -> None:
    with get_conn() as conn:
        deployment = conn.execute(
            "SELECT node_id FROM deployments WHERE deploy_id = ?",
            (deploy_id,),
        ).fetchone()
        if not deployment:
            return
        ts = now_iso()
        conn.execute(
            """
            UPDATE deployments
            SET ended_at = ?, result = ?, failure_stage = ?,
                summary_log = ?, raw_log = ?, generated_vless_link = ?
            WHERE deploy_id = ?
            """,
            (ts, "success", None, redact_sensitive_text(summary_log), redact_sensitive_text(raw_log), redact_sensitive_text(generated_vless_link), deploy_id),
        )
        conn.execute(
            """
            UPDATE nodes
            SET status = ?, last_vless_link = ?, updated_at = ?
            WHERE node_id = ?
            """,
            ("offline", generated_vless_link, ts, deployment["node_id"]),
        )



def mark_deployment_failed(
    deploy_id: str,
    *,
    failure_stage: str,
    summary_log: str,
    raw_log: str,
) -> None:
    with get_conn() as conn:
        deployment = conn.execute(
            "SELECT node_id FROM deployments WHERE deploy_id = ?",
            (deploy_id,),
        ).fetchone()
        if not deployment:
            return
        node = conn.execute(
            "SELECT status, last_vless_link, last_seen_at FROM nodes WHERE node_id = ?",
            (deployment["node_id"],),
        ).fetchone()
        ts = now_iso()
        conn.execute(
            """
            UPDATE deployments
            SET ended_at = ?, result = ?, failure_stage = ?, summary_log = ?, raw_log = ?
            WHERE deploy_id = ?
            """,
            (ts, "failed", failure_stage, redact_sensitive_text(summary_log), redact_sensitive_text(raw_log), deploy_id),
        )
        current_status = node["status"] if node else ""
        has_existing_link = bool(node and str(node["last_vless_link"] or "").strip())
        has_recent_report = bool(node and str(node["last_seen_at"] or "").strip())
        if current_status == "online":
            next_status = "online"
        elif has_existing_link or has_recent_report:
            next_status = "online"
        elif current_status == "offline":
            next_status = "offline"
        else:
            next_status = "deploy_failed"
        conn.execute(
            "UPDATE nodes SET status = ?, updated_at = ? WHERE node_id = ?",
            (next_status, ts, deployment["node_id"]),
        )



def update_node_generated_fields(
    node_id: str,
    *,
    selected_reality_target: str,
    generated_uuid: str,
    generated_private_key: str,
    generated_public_key: str,
    generated_short_id: str,
    last_vless_link: str,
) -> None:
    with get_conn() as conn:
        conn.execute(
            """
            UPDATE nodes
            SET selected_reality_target = ?,
                generated_uuid = ?,
                generated_private_key = ?,
                generated_public_key = ?,
                generated_short_id = ?,
                last_vless_link = ?,
                status = ?,
                updated_at = ?
            WHERE node_id = ?
            """,
            (
                selected_reality_target,
                generated_uuid,
                encrypt_secret(generated_private_key) if generated_private_key else "",
                generated_public_key,
                generated_short_id,
                last_vless_link,
                "online",
                now_iso(),
                node_id,
            ),
        )



def set_node_generated_fields(
    node_id: str,
    *,
    selected_reality_target: str,
    generated_uuid: str,
    generated_public_key: str,
    generated_short_id: str,
    last_vless_link: str,
    generated_private_key: str = "",
) -> None:
    update_node_generated_fields(
        node_id,
        selected_reality_target=selected_reality_target,
        generated_uuid=generated_uuid,
        generated_private_key=generated_private_key,
        generated_public_key=generated_public_key,
        generated_short_id=generated_short_id,
        last_vless_link=last_vless_link,
    )


def mark_node_deployed_from_report(node_id: str, payload: dict[str, Any]) -> None:
    generated_uuid = str(payload.get("generated_uuid") or "").strip()
    generated_public_key = str(payload.get("certificate_public_key_sha256") or payload.get("generated_public_key") or "").strip()
    generated_short_id = str(payload.get("generated_short_id") or "").strip()
    selected_reality_target = str(payload.get("selected_reality_target") or "").strip()
    public_ip = str(payload.get("public_ip") or "").strip()
    public_port = payload.get("public_port")
    node_name = ""

    if not (generated_uuid and generated_public_key and generated_short_id and public_ip and public_port):
        return

    try:
        public_port = int(public_port)
    except (TypeError, ValueError):
        return

    def build_report_link() -> str:
        if str(payload.get("protocol_type") or "") == "hysteria2":
            import base64
            from urllib.parse import quote, urlencode

            pin_for_uri = generated_public_key
            try:
                decoded_pin = base64.b64decode(generated_public_key, validate=True)
                if len(decoded_pin) == 32:
                    pin_for_uri = decoded_pin.hex()
            except Exception:
                pass
            query = urlencode({
                "sni": selected_reality_target,
                "obfs": "none",
                "upmbps": "200",
                "downmbps": "1000",
                "pinSHA256": pin_for_uri,
                "pinnedPeerCertSha256": pin_for_uri,
            })
            return f"hysteria2://{generated_uuid}@{public_ip}:{public_port}?{query}#{quote(node_name, safe='')}"
        return (
            f"vless://{generated_uuid}@{public_ip}:{public_port}"
            f"?security=reality&sni={selected_reality_target}"
            f"&pbk={generated_public_key}&sid={generated_short_id}"
            f"&type=tcp&flow=xtls-rprx-vision#{node_name}"
        )

    with get_conn() as conn:
        node = conn.execute(
            "SELECT name, generated_uuid, generated_public_key, generated_short_id, last_vless_link FROM nodes WHERE node_id = ?",
            (node_id,),
        ).fetchone()
        if not node:
            return
        node_name = node["name"] or node_id
        last_vless_link = str(node["last_vless_link"] or "").strip()
        if last_vless_link:
            # Already deployed: do not let agent reports overwrite panel-managed link/keys
            return
        if not selected_reality_target:
            selected_reality_target = "www.example.com"
        last_vless_link = build_report_link()
        conn.execute(
            """
            UPDATE nodes
            SET selected_reality_target = COALESCE(NULLIF(?, ''), selected_reality_target),
                generated_uuid = COALESCE(NULLIF(?, ''), generated_uuid),
                generated_public_key = COALESCE(NULLIF(?, ''), generated_public_key),
                generated_short_id = COALESCE(NULLIF(?, ''), generated_short_id),
                last_vless_link = COALESCE(NULLIF(?, ''), last_vless_link),
                status = CASE WHEN status = 'never_deployed' THEN 'online' ELSE status END,
                updated_at = ?
            WHERE node_id = ?
            """,
            (
                selected_reality_target,
                generated_uuid,
                generated_public_key,
                generated_short_id,
                last_vless_link,
                now_iso(),
                node_id,
            ),
        )



def get_deployment(deploy_id: str) -> sqlite3.Row | None:
    with get_conn() as conn:
        return conn.execute(
            "SELECT * FROM deployments WHERE deploy_id = ?",
            (deploy_id,),
        ).fetchone()


def list_reality_targets() -> list[dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM reality_targets ORDER BY is_default DESC, domain ASC"
        ).fetchall()
        return [dict(r) for r in rows]


def create_reality_target(domain: str, note: str = "", *, is_default: bool = False) -> str:
    clean_domain = str(domain or "").strip().lower().rstrip(".")
    if not clean_domain:
        raise ValueError("域名不能为空")
    clean_note = str(note or "").strip()[:80]
    target_id = f"rt_{uuid.uuid4().hex[:10]}"
    ts = now_iso()
    with get_conn() as conn:
        if is_default:
            conn.execute("UPDATE reality_targets SET is_default = 0")
        conn.execute(
            "INSERT INTO reality_targets (target_id, domain, note, is_default, created_at) VALUES (?, ?, ?, ?, ?)",
            (target_id, clean_domain, clean_note, 1 if is_default else 0, ts),
        )
    return target_id


def delete_reality_target(target_id: str) -> bool:
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM reality_targets WHERE target_id = ?", (target_id,))
        return cur.rowcount > 0


def update_node_ssh_host_key_fingerprint(node_id: str, fingerprint: str) -> None:
    with get_conn() as conn:
        conn.execute(
            "UPDATE nodes SET ssh_host_key_fingerprint = ?, updated_at = ? WHERE node_id = ?",
            (str(fingerprint or "").strip(), now_iso(), node_id),
        )


def rotate_node_agent_token(node_id: str) -> str:
    new_token = build_agent_token()
    with get_conn() as conn:
        conn.execute(
            "UPDATE nodes SET agent_token = ?, updated_at = ? WHERE node_id = ?",
            (new_token, now_iso(), node_id),
        )
    return new_token


def list_recent_agent_reports(node_id: str, *, limit: int = 30) -> list[dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT report_time, overall_status, payload_json FROM agent_reports "
            "WHERE node_id = ? ORDER BY report_time DESC LIMIT ?",
            (node_id, int(limit)),
        ).fetchall()
    return [dict(r) for r in reversed(rows)]


def set_default_reality_target(target_id: str) -> bool:
    with get_conn() as conn:
        row = conn.execute("SELECT target_id FROM reality_targets WHERE target_id = ?", (target_id,)).fetchone()
        if not row:
            return False
        conn.execute("UPDATE reality_targets SET is_default = 0")
        conn.execute("UPDATE reality_targets SET is_default = 1 WHERE target_id = ?", (target_id,))
        return True


def save_reality_probe_result(domain: str, result: dict[str, Any]) -> None:
    clean_domain = str(domain or "").strip().lower().rstrip(".")
    if not clean_domain:
        return
    with get_conn() as conn:
        conn.execute(
            """
            UPDATE reality_targets
            SET last_probe_ok = ?,
                last_probe_tls = ?,
                last_probe_alpn = ?,
                last_probe_latency_ms = ?,
                last_probe_error = ?,
                last_probe_at = ?
            WHERE domain = ?
            """,
            (
                1 if result.get("ok") else 0,
                str(result.get("tls_version") or ""),
                str(result.get("alpn") or ""),
                int(result["latency_ms"]) if result.get("latency_ms") is not None else None,
                str(result.get("error") or "")[:200],
                now_iso(),
                clean_domain,
            ),
        )


def update_node_ddns_config(
    node_id: str,
    *,
    ddns_enabled: bool,
    ddns_provider: str,
    ddns_domain: str,
    ddns_zone_id: str,
    ddns_api_token: str | None = None,
) -> None:
    fields = [
        "ddns_enabled = ?",
        "ddns_provider = ?",
        "ddns_domain = ?",
        "ddns_zone_id = ?",
        "updated_at = ?",
    ]
    values: list[Any] = [
        1 if ddns_enabled else 0,
        str(ddns_provider or "cloudflare").strip()[:32],
        str(ddns_domain or "").strip()[:253],
        str(ddns_zone_id or "").strip()[:120],
        now_iso(),
    ]
    if ddns_api_token is not None and str(ddns_api_token).strip():
        fields.append("ddns_api_token = ?")
        values.append(encrypt_secret(str(ddns_api_token).strip()))
    values.append(node_id)
    with get_conn() as conn:
        conn.execute(f"UPDATE nodes SET {', '.join(fields)} WHERE node_id = ?", tuple(values))


def update_node_ddns_state(node_id: str, *, last_ip: str, record_id: str = "") -> None:
    with get_conn() as conn:
        if record_id:
            conn.execute(
                "UPDATE nodes SET ddns_last_ip = ?, ddns_record_id = ?, ddns_last_changed_at = ?, updated_at = ? WHERE node_id = ?",
                (last_ip, record_id, now_iso(), now_iso(), node_id),
            )
        else:
            conn.execute(
                "UPDATE nodes SET ddns_last_ip = ?, ddns_last_changed_at = ?, updated_at = ? WHERE node_id = ?",
                (last_ip, now_iso(), now_iso(), node_id),
            )
