from __future__ import annotations

import ipaddress
import urllib.parse
from typing import Any

import httpx


def is_public_ip(raw_ip: str) -> bool:
    try:
        ip = ipaddress.ip_address(str(raw_ip or "").strip())
        return not (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast)
    except ValueError:
        return False


def update_cloudflare_dns_record(
    *,
    api_token: str,
    zone_id: str,
    record_name: str,
    ip_address: str,
    record_id: str = "",
    timeout: float = 10.0,
) -> dict[str, Any]:
    token = str(api_token or "").strip()
    zone = str(zone_id or "").strip()
    name = str(record_name or "").strip().rstrip(".")
    ip = str(ip_address or "").strip()
    if not token or not zone or not name or not ip:
        return {"ok": False, "error": "missing_cloudflare_ddns_params"}
    if not is_public_ip(ip):
        return {"ok": False, "error": f"non_public_ip:{ip}"}
    rtype = "AAAA" if ":" in ip else "A"
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }
    base = f"https://api.cloudflare.com/client/v4/zones/{zone}/dns_records"
    try:
        with httpx.Client(timeout=timeout) as client:
            rid = str(record_id or "").strip()
            if not rid:
                lookup = client.get(base, headers=headers, params={"type": rtype, "name": name})
                lookup.raise_for_status()
                items = lookup.json().get("result") or []
                if items:
                    rid = str(items[0].get("id") or "")
            payload = {"type": rtype, "name": name, "content": ip, "ttl": 120, "proxied": False}
            if rid:
                resp = client.put(f"{base}/{rid}", headers=headers, json=payload)
            else:
                resp = client.post(base, headers=headers, json=payload)
            data = resp.json()
            if resp.status_code >= 400 or not data.get("success"):
                return {"ok": False, "error": str(data.get("errors") or resp.text)[:240]}
            new_rid = str((data.get("result") or {}).get("id") or rid)
            return {"ok": True, "record_id": new_rid, "ip": ip, "type": rtype}
    except Exception as exc:
        return {"ok": False, "error": str(exc)[:240]}


def trigger_webhook_ddns(*, webhook_url: str, domain: str, ip_address: str, timeout: float = 10.0) -> dict[str, Any]:
    url = str(webhook_url or "").strip()
    if not url:
        return {"ok": False, "error": "missing_webhook_url"}
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return {"ok": False, "error": "invalid_webhook_url"}
    filled = url.replace("{domain}", urllib.parse.quote(domain)).replace("{ip}", urllib.parse.quote(ip_address))
    try:
        with httpx.Client(timeout=timeout) as client:
            resp = client.get(filled)
            ok = 200 <= resp.status_code < 300
            return {"ok": ok, "status_code": resp.status_code, "ip": ip_address, "error": "" if ok else resp.text[:200]}
    except Exception as exc:
        return {"ok": False, "error": str(exc)[:240]}
