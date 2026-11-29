"""Regression tests for gateway, account cabinet, and infra security hardening.

Covers:
- H-1: MESH_ADMIN_REQUIRE_LOCALHOST=1 bypass behind nginx + nginx vhost admin block
- H-2: Pairing polling rate limit, attempts cap, and /account/pair?code=... pair_url
- H-3 + M-2: mac_address length cap, share relay pre-decode OOM guard, sub_path traversal guard
- H-4: account/app.py client_ip() with MESH_TRUSTED_PROXIES and per-client rate limiting
- H-5: Docker non-root USER rhm, cap_drop/security_opt, .dockerignore exclusions
- H-6: deploy_gateway.sh secure mktemp staging under /root and shell quoting
- M-1, M-3, M-5: atomic consume_flow(), POSIX 0600 chmod on account.db, delete_cookie flags
"""

from __future__ import annotations

import base64
import concurrent.futures
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from starlette.requests import Request
from starlette.responses import Response
from starlette.testclient import TestClient

import gateway
from account import app as account_app, sessions as account_sessions
from account.config import AccountConfig
from account.db import Store

REPO = Path(__file__).resolve().parent.parent
ADMIN_SECRET = "a" * 40


def _fake_request(
    *,
    host: str = "127.0.0.1",
    headers: dict[str, str] | None = None,
    path: str = "/v1/devices/pair/ABCD-EFGH/approve",
    method: str = "POST",
) -> Request:
    raw_headers = [
        (k.lower().encode("latin-1"), v.encode("latin-1"))
        for k, v in (headers or {}).items()
    ]
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "headers": raw_headers,
        "client": (host, 54321),
        "server": ("127.0.0.1", 8096),
    }
    return Request(scope)


# ---------------------------------------------------------------------------
# H-1: MESH_ADMIN_REQUIRE_LOCALHOST=1 behind nginx + nginx vhost template
# ---------------------------------------------------------------------------

def test_h1_admin_localhost_rejects_proxy_headers_and_non_loopback(monkeypatch):
    monkeypatch.setattr(gateway, "ADMIN_TOKEN", ADMIN_SECRET)
    monkeypatch.setenv("MESH_ADMIN_REQUIRE_LOCALHOST", "1")
    monkeypatch.delenv("MESH_ADMIN_TOTP_SECRET", raising=False)
    monkeypatch.delenv("MESH_TRUSTED_PROXIES", raising=False)

    # Genuine local request without proxy headers is allowed.
    local_req = _fake_request(host="127.0.0.1", headers={"x-admin-token": ADMIN_SECRET})
    assert gateway.admin_authorised(local_req) is True

    # Loopback peer with X-Forwarded-For (proxied via nginx) must be refused.
    xff_req = _fake_request(
        host="127.0.0.1",
        headers={"x-admin-token": ADMIN_SECRET, "x-forwarded-for": "203.0.113.42"},
    )
    assert gateway.admin_authorised(xff_req) is False

    # Loopback peer with X-Real-IP must be refused.
    xri_req = _fake_request(
        host="127.0.0.1",
        headers={"x-admin-token": ADMIN_SECRET, "x-real-ip": "203.0.113.42"},
    )
    assert gateway.admin_authorised(xri_req) is False

    # Non-loopback peer must be refused.
    remote_req = _fake_request(host="203.0.113.42", headers={"x-admin-token": ADMIN_SECRET})
    assert gateway.admin_authorised(remote_req) is False

    # Even if client_ip() is patched to return a non-loopback IP, must be refused.
    monkeypatch.setattr(gateway, "client_ip", lambda _req: "198.51.100.7")
    assert gateway.admin_authorised(local_req) is False


def test_h1_nginx_vhost_restricts_admin_endpoints():
    text = (REPO / "ops" / "nginx" / "mesh-domain.vhost.template").read_text(encoding="utf-8")
    assert "/v1/devices/" in text
    assert "approve" in text
    assert "revoke" in text
    assert "rotate-token" in text
    assert "allow 127.0.0.1;" in text
    assert "allow ::1;" in text
    assert "deny all;" in text


# ---------------------------------------------------------------------------
# H-2: Pairing polling rate limit, attempts limit, and pair_url
# ---------------------------------------------------------------------------

def test_h2_pair_url_points_to_account_pair(monkeypatch):
    gateway.pending_pairs.clear()
    gateway._rate_windows.clear()
    monkeypatch.setattr(gateway, "PUBLIC_BASE_URL", "https://mesh.example.test")

    client = TestClient(gateway.app)
    resp = client.post("/v1/devices/pair", json={"hostname": "devbox"})
    assert resp.status_code == 201
    body = resp.json()
    code = body["pair_code"]
    assert body["pair_url"] == f"https://mesh.example.test/account/pair?code={code}"


def test_h2_pair_poll_rate_limit_and_attempts_cap(monkeypatch):
    gateway.pending_pairs.clear()
    gateway._rate_windows.clear()
    monkeypatch.setattr(gateway, "PAIR_POLL_RATE_LIMIT", 3)
    monkeypatch.setattr(gateway, "PAIR_MAX_ATTEMPTS", 60)

    client = TestClient(gateway.app)
    start = client.post("/v1/devices/pair", json={"hostname": "box1"})
    assert start.status_code == 201
    code = start.json()["pair_code"]

    for _ in range(3):
        r = client.get(f"/v1/devices/pair/{code}")
        assert r.status_code == 200
        assert r.json()["status"] == "pending"

    r_limited = client.get(f"/v1/devices/pair/{code}")
    assert r_limited.status_code == 429
    assert r_limited.json()["error"] == "rate_limited"

    # Now test per-code attempts cap independently of the IP rate limit.
    gateway._rate_windows.clear()
    monkeypatch.setattr(gateway, "PAIR_POLL_RATE_LIMIT", 100)
    monkeypatch.setattr(gateway, "PAIR_MAX_ATTEMPTS", 2)
    gateway.pending_pairs[code]["attempts"] = 2

    r_attempts = client.get(f"/v1/devices/pair/{code}")
    assert r_attempts.status_code == 429
    assert r_attempts.json()["error"] == "too_many_attempts"


# ---------------------------------------------------------------------------
# H-3 + M-2: mac_address limit, share relay pre-decode OOM, sub_path traversal
# ---------------------------------------------------------------------------

def test_h3_api_register_caps_mac_address_length(tmp_path, monkeypatch):
    reg_file = tmp_path / "registry.json"
    reg_file.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(gateway, "REGISTRY_PATH", str(reg_file))
    gateway._REGISTRY_CACHE["key"] = None
    monkeypatch.setattr(gateway, "ENROLL_SECRET", "")
    monkeypatch.setenv("MESH_ACCOUNT", "0")
    monkeypatch.setenv("MESH_OPEN_REGISTER", "1")
    gateway._rate_windows.clear()

    client = TestClient(gateway.app)
    long_mac = "Z" * 500
    resp = client.post(
        "/api/register",
        json={"username": "macnode", "mac_address": long_mac, "os": "Linux", "arch": "x86_64"},
    )
    assert resp.status_code == 200
    reg = gateway.load_registry()
    assert len(reg["macnode"]["mac_address"]) == 32
    assert reg["macnode"]["mac_address"] == "z" * 32


def test_h3_share_relay_rejects_oversized_b64_before_decode(tmp_path, monkeypatch):
    reg_file = tmp_path / "registry.json"
    reg_file.write_text('{"node1": {"token_sha256": "x"}}', encoding="utf-8")
    monkeypatch.setattr(gateway, "REGISTRY_PATH", str(reg_file))
    gateway._REGISTRY_CACHE["key"] = None
    monkeypatch.setattr(gateway, "active_tunnels", {"node1": SimpleNamespace()})
    monkeypatch.setattr(gateway, "SHARE_RELAY_MAX_BYTES", 100)
    gateway._rate_windows.clear()

    oversized_b64 = "A" * ((100 * 4 // 3) + 8)

    async def fake_remote(user, tool, args):
        return {"status": 200, "body_b64": oversized_b64, "headers": {}}

    def fail_decode(*_args, **_kwargs):
        raise AssertionError("base64.b64decode must not be called for oversized payloads")

    monkeypatch.setattr(gateway, "call_remote_tool", fake_remote)
    monkeypatch.setattr(base64, "b64decode", fail_decode)

    client = TestClient(gateway.app)
    resp = client.get("/node1/myshare-0123456789abcdef/file.txt")
    assert resp.status_code == 413


@pytest.mark.parametrize(
    "bad_sub",
    [
        "../secret.txt",
        "a/../secret.txt",
        "dir\\secret.txt",
        "dir%5Csecret.txt",
        "file%00.txt",
    ],
)
def test_m2_share_relay_blocks_traversal_and_null_bytes(tmp_path, monkeypatch, bad_sub):
    reg_file = tmp_path / "registry.json"
    reg_file.write_text('{"node1": {"token_sha256": "x"}}', encoding="utf-8")
    monkeypatch.setattr(gateway, "REGISTRY_PATH", str(reg_file))
    gateway._REGISTRY_CACHE["key"] = None
    monkeypatch.setattr(gateway, "active_tunnels", {"node1": SimpleNamespace()})
    gateway._rate_windows.clear()

    called = False

    async def fake_remote(user, tool, args):
        nonlocal called
        called = True
        return {"status": 200, "body_b64": "", "headers": {}}

    monkeypatch.setattr(gateway, "call_remote_tool", fake_remote)

    # Call endpoint directly with crafted path_params so URL normalization by HTTP client
    # doesn't strip '..' before reaching the gateway boundary check.
    import asyncio
    from urllib.parse import unquote

    req = _fake_request(method="GET", path="/node1/myshare-0123456789abcdef/x")
    req.scope["path_params"] = {"user": "node1", "rest": "myshare-0123456789abcdef/" + unquote(bad_sub)}
    resp = asyncio.run(gateway.public_share_endpoint(req))
    assert resp.status_code == 400
    assert called is False


# ---------------------------------------------------------------------------
# H-4: account/app.py client_ip() and per-client rate limiting behind proxy
# ---------------------------------------------------------------------------

def test_h4_account_client_ip_respects_trusted_proxies(monkeypatch):
    monkeypatch.setenv("MESH_TRUSTED_PROXIES", "127.0.0.1,10.0.0.1")

    # Rightmost non-trusted IP in X-Forwarded-For wins.
    req = _fake_request(
        host="127.0.0.1",
        headers={"x-forwarded-for": "1.1.1.1, 203.0.113.9, 10.0.0.1"},
    )
    assert account_app.client_ip(req) == "203.0.113.9"

    # Falls back to X-Real-IP if X-Forwarded-For is absent.
    req_xri = _fake_request(host="127.0.0.1", headers={"x-real-ip": "198.51.100.5"})
    assert account_app.client_ip(req_xri) == "198.51.100.5"

    # Untrusted peer cannot spoof X-Forwarded-For or X-Real-IP.
    req_untrusted = _fake_request(
        host="192.0.2.55",
        headers={"x-forwarded-for": "203.0.113.9", "x-real-ip": "203.0.113.9"},
    )
    assert account_app.client_ip(req_untrusted) == "192.0.2.55"

    # Without MESH_TRUSTED_PROXIES, proxy headers are ignored.
    monkeypatch.delenv("MESH_TRUSTED_PROXIES", raising=False)
    assert account_app.client_ip(req) == "127.0.0.1"


def test_h4_account_login_rate_limit_isolates_clients_behind_proxy(tmp_path, monkeypatch):
    monkeypatch.setenv("MESH_TRUSTED_PROXIES", "testclient,127.0.0.1")
    cfg = AccountConfig(
        enabled=True,
        client_id="cid",
        client_secret="csec",
        base_url="https://mesh.example.test",
        session_secret="s" * 40,
        db_path=str(tmp_path / "account.db"),
    )
    app = account_app.create_app(cfg)
    client = TestClient(app)

    # Exhaust client A's bucket (20 requests).
    for _ in range(20):
        r = client.get("/auth/google/start", headers={"x-forwarded-for": "203.0.113.10"}, follow_redirects=False)
        assert r.status_code == 302

    # 21st request from client A is rate-limited.
    r_a = client.get("/auth/google/start", headers={"x-forwarded-for": "203.0.113.10"}, follow_redirects=False)
    assert r_a.status_code == 429

    # Client B behind the same proxy still gets its own bucket and succeeds.
    r_b = client.get("/auth/google/start", headers={"x-forwarded-for": "203.0.113.20"}, follow_redirects=False)
    assert r_b.status_code == 302


# ---------------------------------------------------------------------------
# H-5: Docker hardening
# ---------------------------------------------------------------------------

def test_h5_docker_hardening_assets():
    dockerfile = (REPO / "docker" / "Dockerfile").read_text(encoding="utf-8")
    assert "useradd" in dockerfile
    assert "USER rhm" in dockerfile

    compose = (REPO / "docker" / "docker-compose.yml").read_text(encoding="utf-8")
    assert "cap_drop:" in compose
    assert "- ALL" in compose
    assert "security_opt:" in compose
    assert "no-new-privileges:true" in compose

    dockerignore = (REPO / ".dockerignore").read_text(encoding="utf-8")
    for entry in (".env*", "*.db", "*.key", "*.pem", "_scratch", "account/", "gateway.py"):
        assert entry in dockerignore, f"{entry} missing from .dockerignore"


# ---------------------------------------------------------------------------
# H-6: deploy_gateway.sh hardening
# ---------------------------------------------------------------------------

def test_h6_deploy_gateway_uses_secure_root_mktemp_and_quoting():
    text = (REPO / "deploy_gateway.sh").read_text(encoding="utf-8")
    assert "/tmp/mesh-deploy-" not in text
    assert "mktemp -d /root/.mesh-deploy.XXXXXX" in text
    assert "umask 077" in text
    assert "chmod 700" in text
    assert "printf '%q'" in text


# ---------------------------------------------------------------------------
# M-1, M-3, M-5: account/db.py and account/sessions.py
# ---------------------------------------------------------------------------

def test_m1_consume_flow_is_atomic_under_concurrency(tmp_path):
    store = Store(str(tmp_path / "account.db"))
    store.create_flow("state-race-1", "nonce-1", "verifier-1", "/account")

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: store.consume_flow("state-race-1"), range(8)))

    winners = [r for r in results if r is not None]
    assert len(winners) == 1
    assert winners[0]["nonce"] == "nonce-1"
    # Second consumption always returns None.
    assert store.consume_flow("state-race-1") is None


def test_m5_store_chmods_db_0600_on_posix(tmp_path, monkeypatch):
    calls: list[tuple[str, int]] = []
    monkeypatch.setattr(os, "name", "posix")
    monkeypatch.setattr(os, "chmod", lambda path, mode: calls.append((str(path), mode)))

    db_path = tmp_path / "account.db"
    Store(str(db_path))
    assert (str(db_path), 0o600) in calls


def test_m3_delete_cookie_sets_security_attributes():
    https_resp = Response()
    account_sessions.clear_cookie(https_resp, "https://mesh.example.test")
    account_sessions.clear_login_cookie(https_resp, "https://mesh.example.test")
    set_cookies = https_resp.headers.getlist("set-cookie")
    assert len(set_cookies) == 2
    for header in set_cookies:
        low = header.lower()
        assert "httponly" in low
        assert "secure" in low
        assert "samesite=lax" in low

    http_resp = Response()
    account_sessions.clear_cookie(http_resp, "http://localhost:8096")
    header = http_resp.headers.getlist("set-cookie")[0].lower()
    assert "httponly" in header
    assert "samesite=lax" in header
    assert "secure" not in header
