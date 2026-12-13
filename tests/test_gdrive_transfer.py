"""Unit tests for core/gdrive_transfer.py and share_gdrive MCP tool wiring."""

from __future__ import annotations

import json
import zipfile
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
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("RHM_DATA_DIR", raising=False)
    monkeypatch.delenv("RHM_GDRIVE_CLIENT_ID", raising=False)
    monkeypatch.delenv("RHM_GDRIVE_CLIENT_SECRET", raising=False)
    monkeypatch.delenv("RHM_GDRIVE_OAUTH_PROXY_URL", raising=False)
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


def test_unconfigured_raises_and_no_embedded_secret(_isolated_config_dir, monkeypatch):
    src = Path(gt.__file__).read_text(encoding="utf-8")
    assert "GOCSPX-" not in src
    default_cfg = gt.load_auth_config()
    assert default_cfg.mode == "proxy"
    assert default_cfg.proxy_url == gt.DEFAULT_OAUTH_PROXY_URL
    monkeypatch.setattr(gt, "DEFAULT_OAUTH_PROXY_URL", "")
    with pytest.raises(gt.GDriveConfigError, match="RHM_GDRIVE_OAUTH_PROXY_URL"):
        gt.load_auth_config()


def test_oauth_proxy_url_env_and_file(_isolated_config_dir, monkeypatch):
    override = _isolated_config_dir / "gdrive_client.json"
    override.write_text(
        json.dumps({"oauth_proxy_url": "https://oauth.example.com/"}),
        encoding="utf-8",
    )
    cfg = gt.load_auth_config()
    assert cfg.mode == "proxy"
    assert cfg.device_code_url == "https://oauth.example.com/device/code"
    assert cfg.token_url == "https://oauth.example.com/token"

    monkeypatch.setenv("RHM_GDRIVE_OAUTH_PROXY_URL", "http://insecure.example.com")
    with pytest.raises(gt.GDriveConfigError, match="https://"):
        gt.load_auth_config()

    monkeypatch.setenv("RHM_GDRIVE_OAUTH_PROXY_URL", "https://proxy.rhm.workers.dev/")
    cfg_env = gt.load_auth_config()
    assert cfg_env.mode == "proxy"
    assert cfg_env.proxy_url == "https://proxy.rhm.workers.dev" 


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


def test_device_flow_returns_auth_required_and_reuses_pending(tmp_path, monkeypatch):
    monkeypatch.setenv("RHM_GDRIVE_OAUTH_PROXY_URL", "https://proxy.rhm.workers.dev")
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
    assert m_post.call_count == 1


def test_delete_action_deletes_single_and_multiple_ids():
    calls = []

    def fake_req(method, url, token, **kwargs):
        calls.append((method, url))
        return 204, {}, {}

    with mock.patch.object(gt._AUTH_MANAGER, "get_access_token_or_auth_prompt", return_value=("tok", None)), \
         mock.patch.object(gt, "_http_json_request", side_effect=fake_req):
        res = mcp_tools.call_tool("share_gdrive", {"action": "delete", "file_id": "id_1", "file_ids": ["id_2", "id_1"]})

    assert res["status"] == "ok"
    assert res["deleted"] == ["id_1", "id_2"]
    assert res["deleted_count"] == 2
    assert len(calls) == 2
    assert all(m == "DELETE" for m, _ in calls)


def test_batch_directory_zip_chunks_for_subagents(tmp_path):
    photos = tmp_path / "photos"
    photos.mkdir()
    for i in range(5):
        (photos / f"img_{i}.jpg").write_bytes(b"FAKEJPEG" * 10)
    (photos / "ignore.txt").write_text("skip me", encoding="utf-8")

    captured_zips = []

    def fake_upload(token, zip_path, folder_id, upload_name=None, keep=False):
        with zipfile.ZipFile(zip_path, "r") as zf:
            names = sorted(zf.namelist())
        captured_zips.append((upload_name, keep, names))
        idx = len(captured_zips)
        return {
            "id": f"batch_id_{idx}",
            "name": upload_name,
            "size": str(zip_path.stat().st_size),
            "webViewLink": f"https://drive.google.com/file/d/batch_id_{idx}/view",
        }

    with mock.patch.object(gt._AUTH_MANAGER, "get_access_token_or_auth_prompt", return_value=("tok", None)), \
         mock.patch.object(gt, "_maybe_schedule_auto_cleanup"), \
         mock.patch.object(gt, "_get_or_create_transfer_folder", return_value="folder_1"), \
         mock.patch.object(gt, "_upload_file_to_drive", side_effect=fake_upload):
        res = mcp_tools.call_tool(
            "share_gdrive",
            {"path": str(photos), "glob_pattern": "*.jpg", "chunks": 2},
        )

    assert res["status"] == "ok"
    assert res["ephemeral"] is True
    assert res["total_files"] == 5
    assert res["batch_count"] == 2
    assert res["file_ids"] == ["batch_id_1", "batch_id_2"]
    assert "cleanup_hint" in res
    all_packed = sorted(n for _, _, names in captured_zips for n in names)
    assert all_packed == [f"img_{i}.jpg" for i in range(5)]
    assert all(keep is False for _, keep, _ in captured_zips)


def test_build_file_metadata_marks_ephemeral_flag():
    ephemeral_meta = json.loads(gt._build_file_metadata("a.jpg", "f1", keep=False).decode("utf-8"))
    kept_meta = json.loads(gt._build_file_metadata("a.jpg", "f1", keep=True).decode("utf-8"))
    assert ephemeral_meta["appProperties"]["rhm_ephemeral"] == "1"
    assert kept_meta["appProperties"]["rhm_ephemeral"] == "0"


def test_share_gdrive_registered_in_mcp_surface():
    names = {t["name"] for t in mcp_tools.ALL_TOOLS}
    assert "share_gdrive" in names
    assert "share_gdrive" in mcp_tools.TOOLSET_GROUPS["web"]
    assert "share_gdrive" in mcp_tools._HANDLERS
    assert "share_gdrive" in mcp_tools.TOOL_ANNOTATIONS


def test_cleanup_without_token_skips_device_flow(_isolated_config_dir):
    assert not gt.get_token_path().exists()
    with mock.patch.object(gt, "_http_form_post") as m_post:
        res = mcp_tools.call_tool("share_gdrive", {"action": "cleanup"})
    assert res == {"ok": True, "action": "cleanup", "cleaned": 0, "note": "not_authenticated"}
    assert m_post.call_count == 0
    assert gt._AUTH_MANAGER._pending is None


def test_logout_without_token_skips_device_flow(_isolated_config_dir):
    assert not gt.get_token_path().exists()
    with mock.patch.object(gt, "_http_form_post") as m_post:
        res = mcp_tools.call_tool("share_gdrive", {"action": "logout"})
    assert res == {"ok": True, "action": "logout", "cleaned": 0, "note": "not_authenticated"}
    assert m_post.call_count == 0
    assert gt._AUTH_MANAGER._pending is None
