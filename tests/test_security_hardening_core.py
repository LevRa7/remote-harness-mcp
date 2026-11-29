"""Regression tests for core/ security hardening (all 10 items)."""

from __future__ import annotations

import base64
import io
import json
import os
import re
import ssl
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from core import control, fs_search, gdrive_transfer, mcp_tools, sandbox, server, settings


@pytest.fixture()
def configured_workspace(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    mcp_tools.configure(
        workspace=str(project),
        jobs_dir=str(tmp_path / "jobs"),
        read_only=False,
        write_roots=None,
        max_output_chars=20000,
    )
    control.set_sandbox_state(None)
    control.set_paused(False)
    control.set_access_mode("full")
    yield project
    control.set_sandbox_state(None)
    control.set_paused(False)
    control.set_access_mode("full")
    mcp_tools.configure(
        workspace=os.getcwd(),
        jobs_dir=os.path.expanduser("~/.cache/remote-harness-mcp/jobs"),
        read_only=False,
        write_roots=None,
        max_output_chars=50000,
    )


# ---------------------------------------------------------------------------
# 1. [CRITICAL] run_script sandbox confinement (foreground & background)
# ---------------------------------------------------------------------------

def test_run_script_foreground_uses_sandbox_exec_argv_and_workspace_tmp(
    configured_workspace, monkeypatch
):
    project = configured_workspace
    control.set_sandbox_state({
        "enabled": True,
        "workspace": str(project),
        "runtime": "docker",
        "container": "rhm-sandbox-sec",
    })
    captured = {}

    def fake_run(argv, **kwargs):
        captured["argv"] = list(argv)
        captured["cwd"] = kwargs.get("cwd")
        # Script must already exist inside <workspace>/.rhm-sandbox/tmp/ during execution
        tmp_dir = project / ".rhm-sandbox" / "tmp"
        captured["files_during_run"] = list(tmp_dir.iterdir())
        return SimpleNamespace(returncode=0, stdout=b"ok\n", stderr=b"")

    monkeypatch.setattr(subprocess, "run", fake_run)

    res = mcp_tools.call_tool("run_script", {"lang": "python", "code": "print('ok')"})
    assert "error" not in res
    assert res["stdout"] == "ok\n"
    assert captured["cwd"] is None
    assert captured["argv"][:6] == [
        "docker", "exec", "-i", "-w", "/workspace", "rhm-sandbox-sec"
    ]
    assert captured["argv"][6:8] == ["/bin/sh", "-lc"]
    assert "/workspace/.rhm-sandbox/tmp/rhm_script_" in captured["argv"][8]
    assert len(captured["files_during_run"]) == 1
    # Cleaned up after foreground execution
    assert list((project / ".rhm-sandbox" / "tmp").iterdir()) == []


def test_run_script_background_uses_sandbox_exec_argv_and_workspace_tmp(
    configured_workspace, monkeypatch
):
    project = configured_workspace
    control.set_sandbox_state({
        "enabled": True,
        "workspace": str(project),
        "runtime": "docker",
        "container": "rhm-sandbox-sec",
    })
    captured = {}

    class FakeProc:
        pid = 99999
        stdout = io.BytesIO(b"")
        stderr = io.BytesIO(b"")

        def poll(self):
            return 0

        def wait(self, timeout=None):
            return 0

    def fake_popen(argv, **kwargs):
        captured["argv"] = list(argv)
        captured["cwd"] = kwargs.get("cwd")
        return FakeProc()

    monkeypatch.setattr(subprocess, "Popen", fake_popen)

    res = mcp_tools.call_tool(
        "run_script", {"lang": "python", "code": "print('bg')", "background": True}
    )
    assert "error" not in res
    assert res["background"] is True
    assert captured["cwd"] is None
    assert captured["argv"][:6] == [
        "docker", "exec", "-i", "-w", "/workspace", "rhm-sandbox-sec"
    ]
    assert "/workspace/.rhm-sandbox/tmp/rhm_script_" in captured["argv"][8]
    expected_dir = os.path.realpath(str(project / ".rhm-sandbox" / "tmp"))
    assert os.path.realpath(res["script_path"]).startswith(expected_dir + os.sep)


# ---------------------------------------------------------------------------
# 2. [CRITICAL] settings._sandbox blocks mcp disable/network + read_only first
# ---------------------------------------------------------------------------

def test_sandbox_mcp_cannot_disable_or_enable_network_and_read_only_checked_first(
    configured_workspace, monkeypatch
):
    project = configured_workspace
    monkeypatch.setattr(sandbox, "available", lambda: True)
    monkeypatch.setattr(
        sandbox,
        "enable",
        lambda ws, network=False: (
            control.set_sandbox_state({
                "enabled": True,
                "workspace": ws,
                "runtime": "docker",
                "container": "rhm-sandbox-sec",
                "network": network,
            })
            or control.sandbox_state()
        ),
    )
    monkeypatch.setattr(sandbox, "disable", lambda state=None: control.set_sandbox_state(None))

    # mcp can enable sandbox without network
    res_on = settings.apply(
        {"action": "sandbox", "enabled": True, "workspace": str(project)}, actor="mcp"
    )
    assert "error" not in res_on
    assert control.sandbox_state() is not None

    # mcp CANNOT disable sandbox
    res_off_mcp = settings.apply({"action": "sandbox", "enabled": False}, actor="mcp")
    assert "error" in res_off_mcp
    assert "sandbox_protected" in res_off_mcp["error"]
    assert control.sandbox_state() is not None

    # mcp CANNOT enable network in sandbox
    res_net_mcp = settings.apply(
        {"action": "sandbox", "enabled": True, "network": True, "workspace": str(project)},
        actor="mcp",
    )
    assert "error" in res_net_mcp
    assert "sandbox_protected" in res_net_mcp["error"]

    # read_only check runs BEFORE `if not enabled:` (blocks even cli/web from disabling)
    control.set_access_mode("read_only")
    res_ro_disable = settings.apply({"action": "sandbox", "enabled": False}, actor="cli")
    assert "read_only" in res_ro_disable["error"]
    assert control.sandbox_state() is not None

    # Restore full mode: web/cli CAN enable network and disable sandbox
    control.set_access_mode("full")
    res_net_web = settings.apply(
        {"action": "sandbox", "enabled": True, "network": True, "workspace": str(project)},
        actor="web",
    )
    assert "error" not in res_net_web
    assert res_net_web["network"] is True

    res_off_cli = settings.apply({"action": "sandbox", "enabled": False}, actor="cli")
    assert "error" not in res_off_cli
    assert control.sandbox_state() is None


# ---------------------------------------------------------------------------
# 3. [CRITICAL] mcp cannot resume a paused node; cli/tui/web can
# ---------------------------------------------------------------------------

def test_paused_node_cannot_be_resumed_by_mcp_but_can_by_operators(configured_workspace):
    settings.apply({"action": "pause"}, actor="cli")
    assert control.paused() is True

    # Blocked via mcp_tools.call_tool (default actor="mcp")
    res_tool = mcp_tools.call_tool("node_control", {"action": "resume"})
    assert "node_paused" in res_tool["error"]
    assert control.paused() is True

    # Blocked directly in settings.apply(actor="mcp")
    res_settings = settings.apply({"action": "resume"}, actor="mcp")
    assert "node_paused" in res_settings["error"]
    assert control.paused() is True

    # Allowed for web, cli, tui
    for operator in ("web", "cli", "tui"):
        settings.apply({"action": "pause"}, actor="cli")
        assert control.paused() is True
        res_ok = mcp_tools.call_tool(
            "node_control", {"action": "resume", "_origin": operator}
        )
        assert "error" not in res_ok
        assert control.paused() is False


# ---------------------------------------------------------------------------
# 4. [HIGH] fs_index(action="schedule") base64 encoding + _shell_enabled()
# ---------------------------------------------------------------------------

def test_fs_index_schedule_checks_shell_enabled_and_uses_base64(
    configured_workspace, monkeypatch
):
    # Must refuse when shell is disabled
    monkeypatch.setattr(mcp_tools, "_shell_enabled", lambda: False)
    refused = mcp_tools.call_tool("fs_index", {"action": "schedule"})
    assert refused == {"error": mcp_tools.SHELL_DISABLED_ERROR}

    # When shell is enabled, roots are base64-encoded with no raw quote injection
    monkeypatch.setattr(mcp_tools, "_shell_enabled", lambda: True)
    captured = {}

    def fake_schedule(args):
        captured["args"] = dict(args)
        return {"ok": True, "command": args["command"]}

    monkeypatch.setattr(mcp_tools, "_tool_schedule", fake_schedule)

    tricky = configured_workspace / "dir_with_'; import os; #"
    tricky.mkdir()
    res = mcp_tools.call_tool(
        "fs_index", {"action": "schedule", "roots": [str(tricky)], "every_sec": 300}
    )
    assert res["ok"] is True
    cmd = captured["args"]["command"]
    assert "base64.b64decode" in cmd
    assert "import os" not in cmd

    m = re.search(r"base64\.b64decode\('([A-Za-z0-9+/=]+)'\)", cmd)
    assert m is not None
    decoded_roots = json.loads(base64.b64decode(m.group(1)).decode("utf-8"))
    assert decoded_roots == [os.path.realpath(str(tricky))]


# ---------------------------------------------------------------------------
# 5. [HIGH] git_diff blocks ext-diff / textconv / pager / protocol.ext
# ---------------------------------------------------------------------------

def test_git_diff_safe_prefix_and_no_ext_diff_flags(configured_workspace, monkeypatch):
    prefix = mcp_tools._GIT_SAFE_PREFIX
    assert "diff.external=" in prefix
    assert "core.pager=cat" in prefix
    assert "protocol.ext.allow=never" in prefix

    captured = {}

    def fake_run(argv, **kwargs):
        captured["argv"] = list(argv)
        return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

    monkeypatch.setattr(subprocess, "run", fake_run)

    res = mcp_tools.call_tool("git_diff", {"path": str(configured_workspace)})
    assert "error" not in res
    argv = captured["argv"]
    assert "--no-ext-diff" in argv
    assert "--no-textconv" in argv
    assert "diff.external=" in argv
    assert "core.pager=cat" in argv
    assert "protocol.ext.allow=never" in argv


# ---------------------------------------------------------------------------
# 6. [HIGH] share_gdrive sanitizes archive_name against path traversal
# ---------------------------------------------------------------------------

def test_share_gdrive_archive_name_path_traversal_sanitized(tmp_path, monkeypatch):
    src = tmp_path / "data.txt"
    src.write_text("hello", encoding="utf-8")

    captured = []

    monkeypatch.setattr(
        gdrive_transfer._AUTH_MANAGER,
        "get_access_token_or_auth_prompt",
        lambda: ("tok", None),
    )
    monkeypatch.setattr(gdrive_transfer, "_maybe_schedule_auto_cleanup", lambda *a, **kw: None)
    monkeypatch.setattr(
        gdrive_transfer, "_get_or_create_transfer_folder", lambda tok, folder_name="": "folder123"
    )

    def fake_upload(access_token, local_path, folder_id, upload_name=None, keep=False):
        captured.append((Path(local_path), upload_name))
        return {
            "id": "fid123",
            "name": upload_name,
            "size": str(Path(local_path).stat().st_size),
            "webViewLink": "https://drive.google.com/file/d/fid123/view",
        }

    monkeypatch.setattr(gdrive_transfer, "_upload_file_to_drive", fake_upload)

    # Attempt POSIX + Windows path traversal in archive_name
    res = gdrive_transfer.share_gdrive(
        action="upload",
        paths=[str(src)],
        pack_zip=True,
        archive_name=r"../../evil\..\..\pwned name.zip",
    )
    assert res["status"] == "ok"
    zip_path, upload_name = captured[-1]
    assert upload_name == "pwned_name.zip"
    assert ".." not in upload_name
    assert "/" not in upload_name and "\\" not in upload_name
    assert zip_path.name == "pwned_name.zip"

    # Degenerate traversal-only name falls back to transfer.zip
    res2 = gdrive_transfer.share_gdrive(
        action="upload",
        paths=[str(src)],
        pack_zip=True,
        archive_name="../../..",
    )
    assert res2["status"] == "ok"
    _, upload_name2 = captured[-1]
    assert upload_name2 == "transfer.zip"


# ---------------------------------------------------------------------------
# 7. [HIGH] fetch_url never caches insecure TLS store & restricts port to 443
# ---------------------------------------------------------------------------

def test_fetch_url_never_caches_insecure_store_and_restricts_port(monkeypatch):
    mcp_tools._ssl_store_cache = None

    # Direct helper call must refuse to cache "insecure"
    mcp_tools._remember_fetch_url_store("insecure", ssl._create_unverified_context())
    assert mcp_tools._ssl_store_cache is None

    # End-to-end _tool_fetch_url falling back to "insecure" must not cache it
    monkeypatch.setattr(mcp_tools, "_validate_fetch_url", lambda url: url)
    monkeypatch.setattr(
        mcp_tools,
        "_fetch_url_ssl_stores",
        lambda: [("insecure", ssl._create_unverified_context())],
    )
    monkeypatch.setattr(
        mcp_tools,
        "_fetch_url_attempt",
        lambda url, ctx, max_bytes, timeout_sec: (url, 200, "text/plain", b"ok", False, 0),
    )
    res = mcp_tools._tool_fetch_url({"url": "https://example.com"})
    assert res["status"] == 200
    assert mcp_tools._ssl_store_cache is None

    # Port restriction: non-443 ports must be rejected
    monkeypatch.undo()
    for bad_url in ("https://example.com:8443/", "https://example.com:80/", "https://example.com:22/"):
        with pytest.raises(ValueError, match="443"):
            mcp_tools._validate_fetch_url(bad_url)
        err_res = mcp_tools._tool_fetch_url({"url": bad_url})
        assert "error" in err_res and "443" in err_res["error"]


# ---------------------------------------------------------------------------
# 8. [HIGH] fs_search.iter_files_bfs skips file symlinks escaping root
# ---------------------------------------------------------------------------

def test_fs_search_iter_files_bfs_skips_escaping_file_symlinks(tmp_path, monkeypatch):
    root = tmp_path / "root"
    root.mkdir()
    inside = root / "inside.txt"
    inside.write_text("safe", encoding="utf-8")
    escape_stub = root / "escape.txt"
    escape_stub.write_text("placeholder", encoding="utf-8")
    outside = tmp_path / "secret.txt"
    outside.write_text("top-secret", encoding="utf-8")

    # Simulate escape_stub being a symlink/reparse point resolving to outside
    real_is_reparse = fs_search._is_reparse_or_symlink
    real_realpath = os.path.realpath

    def fake_is_reparse(entry):
        if os.path.normcase(entry.path) == os.path.normcase(str(escape_stub)):
            return True
        return real_is_reparse(entry)

    def fake_realpath(path):
        if os.path.normcase(str(path)) == os.path.normcase(str(escape_stub)):
            return real_realpath(str(outside))
        return real_realpath(path)

    monkeypatch.setattr(fs_search, "_is_reparse_or_symlink", fake_is_reparse)
    monkeypatch.setattr(os.path, "realpath", fake_realpath)

    stats = {}
    found = [rel for _, rel in fs_search.iter_files_bfs(str(root), stats=stats)]
    assert "inside.txt" in found
    assert "escape.txt" not in found
    assert stats["skipped_errors"] >= 1


# ---------------------------------------------------------------------------
# 9. [HIGH] _serve_share sends Content-Security-Policy & nosniff headers
# ---------------------------------------------------------------------------

def test_serve_share_sets_csp_sandbox_and_nosniff(monkeypatch):
    sent_headers = []
    sent_status = []
    body_buf = io.BytesIO()

    class DummyHandler:
        path = "/demo-0123456789abcdef/index.html"
        wfile = body_buf

        def send_response(self, status):
            sent_status.append(status)

        def send_header(self, key, value):
            sent_headers.append((key, value))

        def end_headers(self):
            pass

    monkeypatch.setattr(
        server,
        "_web_share",
        SimpleNamespace(
            handle_http_request=lambda req: {
                "status": 200,
                "headers": {"content-type": "text/html; charset=utf-8"},
                "body_b64": base64.b64encode(b"<script>alert(1)</script>").decode("ascii"),
            }
        ),
    )

    handler = DummyHandler()
    server.StandaloneMCPHandler._serve_share(handler, "demo-0123456789abcdef", "/index.html", False)

    assert sent_status == [200]
    header_map = {k.lower(): v for k, v in sent_headers}
    assert header_map["content-security-policy"] == "sandbox; default-src 'none'"
    assert header_map["x-content-type-options"] == "nosniff"

