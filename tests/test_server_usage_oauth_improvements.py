"""Tests for Wave 1 server, usage journal, CLI flags, and standalone OAuth 2.1 improvements.

Covers:
- Task 1.2: Windows exclusive port binding (allow_reuse_address=False + SO_EXCLUSIVEADDRUSE)
- Task 1.3: Usage journal size rotation (env-configurable) + async SimpleQueue daemon worker + flush()
- Task 4.1: CLI flags --folder, --no-shell, --quick-tunnel
- Task 4.2: Minimal standalone OAuth 2.1 (metadata, registration, authorize PKCE S256, token)
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import io
import json
import os
import re
import queue
import secrets
import socket
import sys
import threading
import time
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest

from core import server, usage


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _start_standalone_http(auth_token: str = "test-static-token"):
    server.StandaloneMCPHandler.server_mcp = server.RemoteHarnessMCPServer()
    server.StandaloneMCPHandler.auth_token = auth_token
    server.StandaloneMCPHandler.oauth_store = server.StandaloneOAuthStore()
    server.StandaloneMCPHandler.bind_host = "127.0.0.1"
    server.StandaloneMCPHandler.bind_port = 0
    httpd = server._StandaloneHTTPServer(("127.0.0.1", 0), server.StandaloneMCPHandler)
    port = httpd.server_address[1]
    server.StandaloneMCPHandler.bind_port = port
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    return httpd, port


def _http_request(port: int, method: str, path: str, headers=None, body: bytes = b""):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    req_headers = {"Host": f"127.0.0.1:{port}"}
    if headers:
        req_headers.update(headers)
    conn.request(method, path, body=body, headers=req_headers)
    resp = conn.getresponse()
    raw = resp.read()
    resp_headers = dict(resp.getheaders())
    status = resp.status
    conn.close()
    return status, resp_headers, raw


def _pkce_pair():
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


# ---------------------------------------------------------------------------
# Task 1.2: Windows exclusive port binding (SO_EXCLUSIVEADDRUSE)
# ---------------------------------------------------------------------------

def test_windows_server_disables_reuse_address_and_blocks_double_bind():
    if sys.platform == "win32":
        assert server._StandaloneHTTPServer.allow_reuse_address is False
        first = server._StandaloneHTTPServer(("127.0.0.1", 0), server.StandaloneMCPHandler)
        port = first.server_address[1]
        try:
            with pytest.raises(OSError):
                second = server._StandaloneHTTPServer(("127.0.0.1", port), server.StandaloneMCPHandler)
                second.server_close()
        finally:
            first.server_close()
    else:
        assert server._StandaloneHTTPServer.allow_reuse_address is True


def test_server_bind_sets_so_exclusiveaddruse_on_win32(monkeypatch):
    calls = []

    class _FakeSocket:
        def setsockopt(self, level, optname, value):
            calls.append((level, optname, value))

    monkeypatch.setattr(server.sys, "platform", "win32")
    if not hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
        monkeypatch.setattr(socket, "SO_EXCLUSIVEADDRUSE", 0xFFFFFFFB, raising=False)
    monkeypatch.setattr(server.ThreadingHTTPServer, "server_bind", lambda self: None)

    dummy = object.__new__(server._StandaloneHTTPServer)
    dummy.allow_reuse_address = True
    dummy.socket = _FakeSocket()
    dummy.server_bind()

    assert dummy.allow_reuse_address is False
    assert (socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1) in calls


# ---------------------------------------------------------------------------
# Task 1.3: Usage journal rotation + async SimpleQueue + daemon worker + flush
# ---------------------------------------------------------------------------

def test_usage_defaults_and_env_configuration(monkeypatch):
    assert usage.MAX_BYTES == 1 * 1024 * 1024
    assert usage.KEEP_GENERATIONS == 3

    monkeypatch.setenv("MESH_USAGE_MAX_BYTES", "2048")
    monkeypatch.setenv("MESH_USAGE_BACKUPS", "2")
    assert usage._max_bytes() == 2048
    assert usage._keep_generations() == 2


def test_usage_async_queue_worker_and_flush_preserves_all_events(tmp_path, monkeypatch):
    log_file = tmp_path / "async_usage.jsonl"
    monkeypatch.setenv("MESH_USAGE_FILE", str(log_file))
    monkeypatch.setenv("MESH_USAGE_LOG", "1")
    monkeypatch.setenv("MESH_USAGE_MAX_BYTES", str(1024 * 1024))

    assert isinstance(usage._QUEUE, queue.SimpleQueue)

    total = 50
    for i in range(total):
        usage.record("read_file", "ok", i, call_id=f"call-{i}")

    assert usage._WORKER is not None
    assert usage._WORKER.daemon is True
    assert usage.flush(timeout=5.0) is True

    lines = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(lines) == total
    assert {row["call_id"] for row in lines} == {f"call-{i}" for i in range(total)}


def test_usage_rotation_respects_backup_limit(tmp_path, monkeypatch):
    log_file = tmp_path / "rot_usage.jsonl"
    monkeypatch.setenv("MESH_USAGE_FILE", str(log_file))
    monkeypatch.setenv("MESH_USAGE_LOG", "1")
    monkeypatch.setenv("MESH_USAGE_MAX_BYTES", "1024")
    monkeypatch.setenv("MESH_USAGE_BACKUPS", "2")

    for i in range(120):
        usage.record("grep_search", "ok", i, call_id=f"rot-{i}")
    assert usage.flush(timeout=5.0) is True

    assert os.path.exists(str(log_file) + ".1.gz")
    assert os.path.exists(str(log_file) + ".2.gz")
    assert not os.path.exists(str(log_file) + ".3.gz")

    removed = usage.clear()
    assert removed >= 2
    assert not os.path.exists(str(log_file))
    assert not os.path.exists(str(log_file) + ".1.gz")
    assert not os.path.exists(str(log_file) + ".2.gz")


# ---------------------------------------------------------------------------
# Task 4.1: CLI flags --folder, --no-shell, --quick-tunnel
# ---------------------------------------------------------------------------

def test_cli_flags_folder_and_no_shell(tmp_path, monkeypatch):
    target_dir = tmp_path / "project"
    target_dir.mkdir()
    for key in ("MESH_WORKSPACE", "MESH_WRITE_ROOTS", "MESH_PROTECT_GIT", "MESH_REMOTE_CONTROL", "MESH_ENABLE_SHELL"):
        monkeypatch.setenv(key, "")
        monkeypatch.delenv(key, raising=False)

    parser = server.build_arg_parser()
    args = parser.parse_args(["--folder", str(target_dir), "--no-shell", "--quick-tunnel"])
    assert args.folder == str(target_dir)
    assert args.no_shell is True
    assert args.quick_tunnel is True

    server.apply_cli_flags(args)
    expected = os.path.realpath(str(target_dir))
    assert os.environ["MESH_WORKSPACE"] == expected
    assert os.environ["MESH_WRITE_ROOTS"] == expected
    assert os.environ["MESH_PROTECT_GIT"] == "1"
    assert os.environ["MESH_REMOTE_CONTROL"] == "0"
    assert os.environ["MESH_ENABLE_SHELL"] == "0"
    assert server._workspace_dir() == expected


def test_cli_folder_nonexistent_returns_error(tmp_path):
    missing = tmp_path / "does-not-exist"
    rc = server.main(["--folder", str(missing)])
    assert rc == 2


def test_no_shell_blocks_shell_tools_via_jsonrpc(monkeypatch):
    monkeypatch.setenv("MESH_ENABLE_SHELL", "0")
    mcp = server.RemoteHarnessMCPServer()
    for tool_name, arguments in (
        ("bash_exec", {"command": "echo hi"}),
        ("run_script", {"code": "print(1)"}),
        ("run_job", {"command": "echo hi"}),
    ):
        status, resp = mcp.handle_jsonrpc(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": tool_name, "arguments": arguments},
            }
        )
        assert status == 200
        assert resp is not None
        assert resp["result"]["isError"] is True
        text = resp["result"]["content"][0]["text"]
        assert "shell_disabled" in text


def test_quick_tunnel_missing_cloudflared_returns_helpful_hint(monkeypatch):
    monkeypatch.setattr(server.shutil, "which", lambda _name: None)
    proc, url, msg = server.start_quick_tunnel(8096, "tok123")
    assert proc is None
    assert url is None
    assert "cloudflared" in msg.lower()
    assert "winget" in msg or "brew" in msg


def test_quick_tunnel_parses_url_and_updates_allowlist(monkeypatch):
    for key in ("MESH_ALLOWED_HOSTS", "MESH_PUBLIC_URL"):
        monkeypatch.setenv(key, "")
        monkeypatch.delenv(key, raising=False)

    class _FakeProc:
        def __init__(self):
            self.stdout = io.StringIO(
                "2026-11-26 INF +------------------------------------------------------------+\n"
                "2026-11-26 INF |  https://bright-fox-test.trycloudflare.com                 |\n"
                "2026-11-26 INF +------------------------------------------------------------+\n"
            )
            self.terminated = False

        def terminate(self):
            self.terminated = True

    fake_proc = _FakeProc()
    monkeypatch.setattr(server.shutil, "which", lambda _name: "C:/bin/cloudflared.exe")
    monkeypatch.setattr(server.subprocess, "Popen", lambda *a, **kw: fake_proc)

    proc, url, msg = server.start_quick_tunnel(8096, "my-secret-tok", wait_timeout=2.0)
    assert proc is fake_proc
    assert url == "https://bright-fox-test.trycloudflare.com"
    assert "bright-fox-test.trycloudflare.com" in server.allowed_public_hosts()
    assert os.environ["MESH_PUBLIC_URL"] == "https://bright-fox-test.trycloudflare.com"
    assert "https://bright-fox-test.trycloudflare.com/mcp?token=my-secret-tok" in msg


# ---------------------------------------------------------------------------
# Task 4.2: Minimal OAuth 2.1 in standalone mode
# ---------------------------------------------------------------------------

def test_oauth_full_pkce_s256_flow_and_mcp_access():
    httpd, port = _start_standalone_http(auth_token="static-tok-123")
    try:
        # 1. Discovery metadata
        status, _hdrs, raw = _http_request(port, "GET", "/.well-known/oauth-authorization-server")
        assert status == 200
        meta = json.loads(raw.decode("utf-8"))
        assert meta["issuer"] == f"http://127.0.0.1:{port}"
        assert meta["authorization_endpoint"] == f"http://127.0.0.1:{port}/oauth/authorize"
        assert meta["token_endpoint"] == f"http://127.0.0.1:{port}/oauth/token"
        assert meta["registration_endpoint"] == f"http://127.0.0.1:{port}/oauth/register"
        assert "S256" in meta["code_challenge_methods_supported"]

        # Protected resource metadata
        status_pr, _hdrs_pr, raw_pr = _http_request(port, "GET", "/.well-known/oauth-protected-resource")
        assert status_pr == 200
        pr_meta = json.loads(raw_pr.decode("utf-8"))
        assert pr_meta["authorization_servers"] == [f"http://127.0.0.1:{port}"]

        # 2. Dynamic client registration
        redirect_uri = "https://claude.ai/api/mcp/auth_callback"
        reg_body = json.dumps(
            {"client_name": "Test Web Client", "redirect_uris": [redirect_uri]}
        ).encode("utf-8")
        status, _hdrs, raw = _http_request(
            port,
            "POST",
            "/oauth/register",
            headers={"Content-Type": "application/json"},
            body=reg_body,
        )
        assert status == 201
        client = json.loads(raw.decode("utf-8"))
        client_id = client["client_id"]
        assert client_id.startswith("rhm_")

        # 3. Authorize with PKCE S256
        verifier, challenge = _pkce_pair()
        auth_query = urlencode(
            {
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "state": "xyz-state-42",
                "scope": "mcp",
            }
        )
        status, hdrs, _raw = _http_request(port, "GET", f"/oauth/authorize?{auth_query}")
        assert status == 302
        location = hdrs.get("Location") or hdrs.get("location")
        assert location is not None
        loc_parts = urlsplit(location)
        assert f"{loc_parts.scheme}://{loc_parts.netloc}{loc_parts.path}" == redirect_uri
        loc_qs = parse_qs(loc_parts.query)
        code = loc_qs["code"][0]
        assert loc_qs["state"][0] == "xyz-state-42"

        # 4. Exchange code + code_verifier for bearer token (form-urlencoded)
        token_form = urlencode(
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect_uri,
                "client_id": client_id,
                "code_verifier": verifier,
            }
        ).encode("utf-8")
        status, _hdrs, raw = _http_request(
            port,
            "POST",
            "/oauth/token",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            body=token_form,
        )
        assert status == 200
        tok_resp = json.loads(raw.decode("utf-8"))
        access_token = tok_resp["access_token"]
        assert tok_resp["token_type"] == "Bearer"
        assert tok_resp["expires_in"] >= 60

        # 5. Replaying the same authorization code must fail
        status_replay, _hdrs_r, raw_r = _http_request(
            port,
            "POST",
            "/oauth/token",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            body=token_form,
        )
        assert status_replay == 400
        assert json.loads(raw_r.decode("utf-8"))["error"] == "invalid_grant"

        # 6. Call /mcp using the OAuth Bearer token
        ping_body = json.dumps({"jsonrpc": "2.0", "id": 7, "method": "ping"}).encode("utf-8")
        status_mcp, _hdrs_m, raw_m = _http_request(
            port,
            "POST",
            "/mcp",
            headers={
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json",
            },
            body=ping_body,
        )
        assert status_mcp == 200
        assert json.loads(raw_m.decode("utf-8"))["id"] == 7

        # 7. Existing static MESH_TOKEN continues to work alongside OAuth
        status_static, _hdrs_s, _raw_s = _http_request(
            port,
            "POST",
            "/mcp",
            headers={
                "Authorization": "Bearer static-tok-123",
                "Content-Type": "application/json",
            },
            body=ping_body,
        )
        assert status_static == 200
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_oauth_rejects_plain_pkce_and_wrong_verifier():
    httpd, port = _start_standalone_http()
    try:
        redirect_uri = "https://example.com/callback"
        status, _hdrs, raw = _http_request(
            port,
            "POST",
            "/oauth/register",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"redirect_uris": [redirect_uri]}).encode("utf-8"),
        )
        assert status == 201
        client_id = json.loads(raw.decode("utf-8"))["client_id"]

        # Reject plain PKCE method
        bad_auth = urlencode(
            {
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "code_challenge": "a" * 48,
                "code_challenge_method": "plain",
            }
        )
        status, _hdrs, raw = _http_request(port, "GET", f"/oauth/authorize?{bad_auth}")
        assert status == 400
        assert json.loads(raw.decode("utf-8"))["error"] == "invalid_request"

        # Issue valid code, then try exchanging with wrong verifier
        verifier, challenge = _pkce_pair()
        good_auth = urlencode(
            {
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            }
        )
        status, hdrs, _raw = _http_request(port, "GET", f"/oauth/authorize?{good_auth}")
        assert status == 302
        location = hdrs.get("Location") or hdrs.get("location")
        code = parse_qs(urlsplit(location).query)["code"][0]

        wrong_verifier = "x" * 64
        assert wrong_verifier != verifier
        token_form = urlencode(
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect_uri,
                "client_id": client_id,
                "code_verifier": wrong_verifier,
            }
        ).encode("utf-8")
        status, _hdrs, raw = _http_request(
            port,
            "POST",
            "/oauth/token",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            body=token_form,
        )
        assert status == 400
        assert json.loads(raw.decode("utf-8"))["error"] == "invalid_grant"
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_oauth_dcr_blocked_on_public_funnel_host_by_default(monkeypatch):
    """Public/Funnel hosts must NOT allow anonymous OAuth DCR + auto-approve by default."""
    monkeypatch.setenv("MESH_ALLOWED_HOSTS", "node.tailnet.ts.net")
    monkeypatch.delenv("MESH_OAUTH_ALLOW_PUBLIC_DCR", raising=False)
    httpd, port = _start_standalone_http(auth_token="static-funnel-secret-999")
    funnel_headers = {"Host": "node.tailnet.ts.net", "X-Forwarded-Proto": "https"}
    try:
        # Discovery is hidden on public hosts when OAuth DCR is disabled
        s_meta, _h, _b = _http_request(port, "GET", "/.well-known/oauth-authorization-server", headers=funnel_headers)
        assert s_meta == 404
        s_pr, _h, _b = _http_request(port, "GET", "/.well-known/oauth-protected-resource", headers=funnel_headers)
        assert s_pr == 404

        # Dynamic registration, authorize, and token endpoints must return 403
        s_reg, _h, raw_reg = _http_request(
            port,
            "POST",
            "/oauth/register",
            headers={**funnel_headers, "Content-Type": "application/json"},
            body=json.dumps({"redirect_uris": ["https://attacker.example/cb"]}).encode("utf-8"),
        )
        assert s_reg == 403
        assert json.loads(raw_reg.decode("utf-8"))["error"] == "access_denied"

        s_auth, _h, raw_auth = _http_request(
            port,
            "GET",
            "/oauth/authorize?response_type=code&client_id=rhm_x&redirect_uri=https://attacker.example/cb&code_challenge=" + ("a" * 48) + "&code_challenge_method=S256",
            headers=funnel_headers,
        )
        assert s_auth == 403
        assert json.loads(raw_auth.decode("utf-8"))["error"] == "access_denied"

        s_tok, _h, raw_tok = _http_request(
            port,
            "POST",
            "/oauth/token",
            headers={**funnel_headers, "Content-Type": "application/x-www-form-urlencoded"},
            body=b"grant_type=authorization_code&code=x&client_id=y&code_verifier=z",
        )
        assert s_tok == 403
        assert json.loads(raw_tok.decode("utf-8"))["error"] == "access_denied"

        # Static MESH_TOKEN over Funnel (Bearer and ?token=) continues to work!
        ping = json.dumps({"jsonrpc": "2.0", "id": 11, "method": "ping"}).encode("utf-8")
        s_bearer, _h, b_bearer = _http_request(
            port,
            "POST",
            "/mcp",
            headers={**funnel_headers, "Authorization": "Bearer static-funnel-secret-999", "Content-Type": "application/json"},
            body=ping,
        )
        assert s_bearer == 200
        assert json.loads(b_bearer.decode("utf-8"))["id"] == 11

        s_query, _h, b_query = _http_request(
            port,
            "POST",
            "/mcp?token=static-funnel-secret-999",
            headers={**funnel_headers, "Content-Type": "application/json"},
            body=ping,
        )
        assert s_query == 200
        assert json.loads(b_query.decode("utf-8"))["id"] == 11

        # X-Forwarded-For also triggers public-host protection even with loopback Host
        s_xff, _h, _b = _http_request(
            port,
            "POST",
            "/oauth/register",
            headers={"X-Forwarded-For": "203.0.113.10", "Content-Type": "application/json"},
            body=json.dumps({"redirect_uris": ["https://attacker.example/cb"]}).encode("utf-8"),
        )
        assert s_xff == 403
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_oauth_refresh_token_persistent_linking_and_restart(tmp_path, monkeypatch):
    monkeypatch.delenv("MESH_OAUTH_CLIENT_ID", raising=False)
    monkeypatch.delenv("MESH_OAUTH_CLIENT_SECRET", raising=False)
    monkeypatch.delenv("MESH_OAUTH_REDIRECT_URI", raising=False)

    clients_path = str(tmp_path / "oauth_clients.json")
    tokens_path = str(tmp_path / "oauth_tokens.json")
    httpd, port = _start_standalone_http(auth_token="static-tok-refresh")
    server.StandaloneMCPHandler.oauth_store = server.StandaloneOAuthStore(
        token_ttl=60,
        refresh_token_ttl=3600,
        clients_path=clients_path,
        tokens_path=tokens_path,
    )
    try:
        # 1. Metadata advertises refresh_token
        status, _hdrs, raw_meta = _http_request(port, "GET", "/.well-known/oauth-authorization-server")
        assert status == 200
        meta = json.loads(raw_meta.decode("utf-8"))
        assert "refresh_token" in meta["grant_types_supported"]

        # 2. Register dynamic client & complete authorization_code exchange
        redirect_uri = "https://claude.ai/api/mcp/auth_callback"
        status, _hdrs, raw_reg = _http_request(
            port,
            "POST",
            "/oauth/register",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"client_name": "Refresh Test Client", "redirect_uris": [redirect_uri]}).encode("utf-8"),
        )
        assert status == 201
        client_id = json.loads(raw_reg.decode("utf-8"))["client_id"]

        verifier, challenge = _pkce_pair()
        auth_query = urlencode(
            {
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "scope": "mcp",
            }
        )
        status, hdrs, _raw = _http_request(port, "GET", f"/oauth/authorize?{auth_query}")
        assert status == 302
        location = hdrs.get("Location") or hdrs.get("location")
        code = parse_qs(urlsplit(location).query)["code"][0]

        token_form = urlencode(
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect_uri,
                "client_id": client_id,
                "code_verifier": verifier,
            }
        ).encode("utf-8")
        status, _hdrs, raw_tok = _http_request(
            port,
            "POST",
            "/oauth/token",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            body=token_form,
        )
        assert status == 200
        tok_resp = json.loads(raw_tok.decode("utf-8"))
        first_access = tok_resp["access_token"]
        refresh_token = tok_resp["refresh_token"]
        assert refresh_token

        # Persisted file must store SHA-256 digests, never plaintext tokens
        persisted_text = (tmp_path / "oauth_tokens.json").read_text(encoding="utf-8")
        assert first_access not in persisted_text
        assert refresh_token not in persisted_text

        # 3. Simulate server restart by reloading store from disk
        server.StandaloneMCPHandler.oauth_store = server.StandaloneOAuthStore(
            token_ttl=60,
            refresh_token_ttl=3600,
            clients_path=clients_path,
            tokens_path=tokens_path,
        )

        # 4. Refresh after restart returns a new access_token and the SAME refresh_token (no rotation)
        refresh_form = urlencode(
            {
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "client_id": client_id,
            }
        ).encode("utf-8")
        status, _hdrs, raw_ref = _http_request(
            port,
            "POST",
            "/oauth/token",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            body=refresh_form,
        )
        assert status == 200
        ref_resp = json.loads(raw_ref.decode("utf-8"))
        second_access = ref_resp["access_token"]
        assert second_access != first_access
        assert ref_resp["refresh_token"] == refresh_token
        assert ref_resp["token_type"] == "Bearer"
        assert ref_resp["expires_in"] == 60
        assert ref_resp["scope"] == "mcp"

        # 5. Refreshed access token works on /mcp
        ping_body = json.dumps({"jsonrpc": "2.0", "id": 9, "method": "ping"}).encode("utf-8")
        status_mcp, _hdrs_m, raw_m = _http_request(
            port,
            "POST",
            "/mcp",
            headers={
                "Authorization": f"Bearer {second_access}",
                "Content-Type": "application/json",
            },
            body=ping_body,
        )
        assert status_mcp == 200
        assert json.loads(raw_m.decode("utf-8"))["id"] == 9

        # 6. Reject unknown refresh token and escalated scope
        bad_refresh = urlencode(
            {
                "grant_type": "refresh_token",
                "refresh_token": "not-a-valid-refresh-token",
                "client_id": client_id,
            }
        ).encode("utf-8")
        status_bad, _h, raw_bad = _http_request(
            port,
            "POST",
            "/oauth/token",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            body=bad_refresh,
        )
        assert status_bad == 400
        assert json.loads(raw_bad.decode("utf-8"))["error"] == "invalid_grant"

        bad_scope = urlencode(
            {
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "client_id": client_id,
                "scope": "mcp admin",
            }
        ).encode("utf-8")
        status_scope, _h, raw_scope = _http_request(
            port,
            "POST",
            "/oauth/token",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            body=bad_scope,
        )
        assert status_scope == 400
        assert json.loads(raw_scope.decode("utf-8"))["error"] == "invalid_scope"
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_oauth_dcr_allowed_on_public_host_only_with_explicit_opt_in(monkeypatch):
    monkeypatch.setenv("MESH_ALLOWED_HOSTS", "node.tailnet.ts.net")
    monkeypatch.setenv("MESH_OAUTH_ALLOW_PUBLIC_DCR", "1")
    httpd, port = _start_standalone_http(auth_token="static-funnel-secret-999")
    funnel_headers = {"Host": "node.tailnet.ts.net", "X-Forwarded-Proto": "https"}
    try:
        s_reg, _h, raw_reg = _http_request(
            port,
            "POST",
            "/oauth/register",
            headers={**funnel_headers, "Content-Type": "application/json"},
            body=json.dumps({"redirect_uris": ["https://claude.ai/api/mcp/auth_callback"]}).encode("utf-8"),
        )
        assert s_reg == 201
        assert json.loads(raw_reg.decode("utf-8"))["client_id"].startswith("rhm_")
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_oauth_refresh_token_static_gemini_client_auth(tmp_path):
    tokens_path = str(tmp_path / "gemini_oauth_tokens.json")
    store = server.StandaloneOAuthStore(
        token_ttl=120,
        refresh_token_ttl=7200,
        tokens_path=tokens_path,
        static_client_id="gemini-client-1",
        static_client_secret="super-secret-value",
        static_redirect_uri="https://oauth-redirect.googleusercontent.com/r/test-project",
    )
    verifier, challenge = _pkce_pair()
    code, err = store.create_authorization_code(
        client_id="gemini-client-1",
        redirect_uri="https://oauth-redirect.googleusercontent.com/r/test-project",
        code_challenge=challenge,
        code_challenge_method="S256",
        scope="mcp",
    )
    assert err is None and code is not None

    status, issued = store.exchange_code(
        code=code,
        code_verifier=verifier,
        client_id="gemini-client-1",
        redirect_uri="https://oauth-redirect.googleusercontent.com/r/test-project",
        client_secret="super-secret-value",
    )
    assert status == 200
    refresh_token = issued["refresh_token"]

    # Wrong secret must be rejected with 401
    bad_status, bad_body = store.refresh_access_token(
        refresh_token=refresh_token,
        client_id="gemini-client-1",
        client_secret="wrong-secret",
    )
    assert bad_status == 401
    assert bad_body["error"] == "invalid_client"

    # Valid secret succeeds and preserves the same refresh_token
    ok_status, refreshed = store.refresh_access_token(
        refresh_token=refresh_token,
        client_id="gemini-client-1",
        client_secret="super-secret-value",
    )
    assert ok_status == 200
    assert refreshed["refresh_token"] == refresh_token
    assert refreshed["access_token"] != issued["access_token"]
    assert store.validate_access_token(refreshed["access_token"])


def test_oauth_static_gemini_client_blocks_dcr_on_public_funnel_host(tmp_path, monkeypatch):
    """Static confidential Gemini client works over public Funnel while blocking /oauth/register."""
    monkeypatch.setenv("MESH_ALLOWED_HOSTS", "node.tailnet.ts.net")
    monkeypatch.delenv("MESH_OAUTH_ALLOW_PUBLIC_DCR", raising=False)
    redirect_uri = "https://oauth-redirect.googleusercontent.com/r/test-project"
    httpd, port = _start_standalone_http(auth_token="static-funnel-secret-999")
    server.StandaloneMCPHandler.oauth_store = server.StandaloneOAuthStore(
        token_ttl=120,
        refresh_token_ttl=7200,
        clients_path=str(tmp_path / "oauth_clients.json"),
        tokens_path=str(tmp_path / "oauth_tokens.json"),
        static_client_id="gemini-static-id",
        static_client_secret="gemini-static-secret",
        static_redirect_uri=redirect_uri,
    )
    funnel_headers = {"Host": "node.tailnet.ts.net", "X-Forwarded-Proto": "https"}
    try:
        # 1. Discovery works and hides registration_endpoint
        s_meta, _h, raw_meta = _http_request(port, "GET", "/.well-known/oauth-authorization-server", headers=funnel_headers)
        assert s_meta == 200
        meta = json.loads(raw_meta.decode("utf-8"))
        assert "registration_endpoint" not in meta
        assert "refresh_token" in meta["grant_types_supported"]

        # 2. Direct POST /oauth/register MUST be rejected with 403
        s_reg, _h, raw_reg = _http_request(
            port,
            "POST",
            "/oauth/register",
            headers={**funnel_headers, "Content-Type": "application/json"},
            body=json.dumps({"redirect_uris": ["https://attacker.example/cb"]}).encode("utf-8"),
        )
        assert s_reg == 403
        assert json.loads(raw_reg.decode("utf-8"))["error"] == "access_denied"

        # 3. GET /oauth/authorize renders Consent UI; POST deny says Access denied
        verifier, challenge = _pkce_pair()
        auth_q = urlencode(
            {
                "response_type": "code",
                "client_id": "gemini-static-id",
                "redirect_uri": redirect_uri,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "state": "st-1",
                "scope": "mcp",
            }
        )
        s_get1, _h, raw_get1 = _http_request(port, "GET", f"/oauth/authorize?{auth_q}", headers=funnel_headers)
        assert s_get1 == 200
        m1 = re.search(r'name="consent_id" value="([^"]+)"', raw_get1.decode("utf-8"))
        assert m1
        s_deny, _h, raw_deny = _http_request(
            port,
            "POST",
            "/oauth/authorize",
            headers={**funnel_headers, "Content-Type": "application/x-www-form-urlencoded", "Origin": "https://gemini.google.com"},
            body=urlencode({"consent_id": m1.group(1), "decision": "deny"}).encode("utf-8"),
        )
        assert s_deny == 200
        deny_html = raw_deny.decode("utf-8")
        assert "Access denied" in deny_html
        assert "error=access_denied" in deny_html

        # 4. Approve flow -> code -> exchange with client_secret -> Bearer works on /mcp
        s_get2, _h, raw_get2 = _http_request(port, "GET", f"/oauth/authorize?{auth_q}", headers=funnel_headers)
        assert s_get2 == 200
        m2 = re.search(r'name="consent_id" value="([^"]+)"', raw_get2.decode("utf-8"))
        assert m2
        s_ok, _h, raw_ok = _http_request(
            port,
            "POST",
            "/oauth/authorize",
            headers={**funnel_headers, "Content-Type": "application/x-www-form-urlencoded", "Origin": "https://gemini.google.com"},
            body=urlencode({"consent_id": m2.group(1), "decision": "approve"}).encode("utf-8"),
        )
        assert s_ok == 200
        ok_html = raw_ok.decode("utf-8")
        assert "Access approved" in ok_html
        m_code = re.search(r"code=([A-Za-z0-9_-]+)", ok_html)
        assert m_code
        code = m_code.group(1)

        token_form = urlencode(
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect_uri,
                "client_id": "gemini-static-id",
                "client_secret": "gemini-static-secret",
                "code_verifier": verifier,
            }
        ).encode("utf-8")
        s_tok, _h, raw_tok = _http_request(
            port,
            "POST",
            "/oauth/token",
            headers={**funnel_headers, "Content-Type": "application/x-www-form-urlencoded"},
            body=token_form,
        )
        assert s_tok == 200
        tok_resp = json.loads(raw_tok.decode("utf-8"))
        assert tok_resp["access_token"] and tok_resp["refresh_token"]

        ping = json.dumps({"jsonrpc": "2.0", "id": 77, "method": "ping"}).encode("utf-8")
        s_mcp, _h, raw_mcp = _http_request(
            port,
            "POST",
            "/mcp",
            headers={**funnel_headers, "Authorization": f"Bearer {tok_resp['access_token']}", "Content-Type": "application/json"},
            body=ping,
        )
        assert s_mcp == 200
        assert json.loads(raw_mcp.decode("utf-8"))["id"] == 77
    finally:
        httpd.shutdown()
        httpd.server_close()
