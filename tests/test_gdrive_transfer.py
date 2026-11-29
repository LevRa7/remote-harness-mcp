"""Unit tests for core/gdrive_transfer.py and share_gdrive MCP tool wiring."""

from __future__ import annotations

import json
import os
from pathlib import Path
from unittest import mock

import pytest

from core import gdrive_transfer as gt
from core import mcp_tools


@pytest.fixture(autouse=True)
def _isolated_config_dir(tmp_path, monkeypatch):
    cfg = tmp_path / "rhm-config"
    cfg.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("MESH_CONFIG_DIR", str(cfg))
    monkeypatch.delenv("RHM_DATA_DIR", raising=False)
    monkeypatch.delenv("RHM_GDRIVE_CLIENT_ID", raising=False)
    monkeypatch.delenv("RHM_GDRIVE_CLIENT_SECRET", raising=False)
    monkeypatch.delenv("MESH_READ_ONLY", raising=False)
    gt._AUTH_MANAGER._pending = None
    return cfg


def test_token_path_uses_config_dir_outside_repo(_isolated_config_dir):
    assert gt.get_user_data_dir() == _isolated_config_dir
    assert gt.get_token_path() == _isolated_config_dir / "gdrive_token.json"


def test_byo_client_override_takes_precedence(_isolated_config_dir):
    override = _isolated_config_dir / "gdrive_client.json"
    override.write_text(
        json.dumps({"installed": {"client_id": "custom-id", "client_secret": "custom-secret"}}),
        encoding="utf-8",
    )
    assert gt.load_client_credentials() == ("custom-id", "custom-secret")


def test_env_override_takes_highest_precedence(_isolated_config_dir, monkeypatch):
    monkeypatch.setenv("RHM_GDRIVE_CLIENT_ID", "env-id")
    monkeypatch.setenv("RHM_GDRIVE_CLIENT_SECRET", "env-secret")
    assert gt.load_client_credentials() == ("env-id", "env-secret")


def test_refuses_uploading_files_from_config_dir(_isolated_config_dir):
    secret_file = _isolated_config_dir / "agent.env"
    secret_file.write_text("TOKEN=secret\n", encoding="utf-8")
    res = mcp_tools.call_tool("share_gdrive", {"path": str(secret_file)})
    assert "error" in res
    assert "configuration directory" in res["error"].lower()


def test_refuses_when_read_only(tmp_path, monkeypatch):
    sample = tmp_path / "hello.txt"
    sample.write_text("hi", encoding="utf-8")
    monkeypatch.setattr(mcp_tools, "_read_only_active", lambda: True)
    res = mcp_tools.call_tool("share_gdrive", {"path": str(sample)})
    assert "error" in res
    assert "MESH_READ_ONLY" in res["error"]


def test_device_flow_returns_auth_required_and_reuses_pending(tmp_path):
    sample = tmp_path / "report.txt"
    sample.write_text("hello drive", encoding="utf-8")

    fake_device_resp = (
        200,
        {
            "device_code": "dev-123",
            "user_code": "ABCD-EFGH",
            "verification_url": "https://www.google.com/device",
            "expires_in": 1800,
            "interval": 5,
        },
    )

    with mock.patch.object(gt, "_http_form_post", return_value=fake_device_resp) as m_post, \
         mock.patch.object(gt.GDriveAuthManager, "_poll_device_token", return_value=None):
        first = mcp_tools.call_tool("share_gdrive", {"path": str(sample)})
        second = mcp_tools.call_tool("share_gdrive", {"path": str(sample)})

    assert first["status"] == "auth_required"
    assert first["user_code"] == "ABCD-EFGH"
    assert first["verification_url"] == "https://www.google.com/device"
    assert second["user_code"] == "ABCD-EFGH"
    # Second call reuses the active pending flow instead of requesting a new code
    assert m_post.call_count == 1


def test_share_gdrive_registered_in_mcp_surface():
    names = {t["name"] for t in mcp_tools.ALL_TOOLS}
    assert "share_gdrive" in names
    assert "share_gdrive" in mcp_tools.TOOLSET_GROUPS["web"]
    assert "share_gdrive" in mcp_tools._HANDLERS
    assert "share_gdrive" in mcp_tools.TOOL_ANNOTATIONS
