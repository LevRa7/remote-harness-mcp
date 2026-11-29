"""Tests for native desktop_input tool registration, guards, and coordinate/input logic."""

from __future__ import annotations

import os

from core import desktop_input, mcp_tools


def test_desktop_input_registered_in_core_toolset_and_annotations():
    names = {t["name"] for t in mcp_tools.TOOLS}
    assert "desktop_input" in names
    assert "desktop_input" in mcp_tools.TOOLSET_GROUPS["core"]
    assert "desktop_input" in mcp_tools.TOOL_ANNOTATIONS
    hints = mcp_tools.TOOL_ANNOTATIONS["desktop_input"]
    assert hints["readOnlyHint"] is False
    assert hints["destructiveHint"] is False


def test_desktop_input_blocked_in_read_only_mode(monkeypatch):
    monkeypatch.setattr(mcp_tools, "_read_only_active", lambda: True)
    result = mcp_tools.call_tool("desktop_input", {"action": "click", "x": 10, "y": 10})
    assert isinstance(result, dict)
    assert "error" in result
    assert "read" in result["error"].lower()


def test_desktop_input_blocked_when_no_shell_folder_or_sandbox_active(monkeypatch, tmp_path):
    monkeypatch.setattr(mcp_tools, "_read_only_active", lambda: False)

    # --no-shell / MESH_ENABLE_SHELL=0
    monkeypatch.setattr(mcp_tools, "_shell_enabled", lambda: False)
    res_no_shell = mcp_tools.call_tool("desktop_input", {"action": "get_cursor"})
    assert "error" in res_no_shell
    assert "no-shell" in res_no_shell["error"].lower()

    # --folder / MESH_WRITE_ROOTS
    monkeypatch.setattr(mcp_tools, "_shell_enabled", lambda: True)
    monkeypatch.setattr(mcp_tools, "_WRITE_ROOTS", [str(tmp_path)])
    res_folder = mcp_tools.call_tool("desktop_input", {"action": "get_cursor"})
    assert "error" in res_folder
    assert "write roots" in res_folder["error"].lower()

    # Sandbox isolation active
    monkeypatch.setattr(mcp_tools, "_WRITE_ROOTS", None)
    monkeypatch.setattr(mcp_tools.control, "sandbox_state", lambda: {"runtime": "docker", "workspace": str(tmp_path)})
    res_sandbox = mcp_tools.call_tool("desktop_input", {"action": "get_cursor"})
    assert "error" in res_sandbox
    assert "sandbox" in res_sandbox["error"].lower()


def test_desktop_input_hidden_on_non_windows_auto_profile(monkeypatch):
    monkeypatch.delenv("MESH_TOOLSETS", raising=False)
    monkeypatch.delenv("MESH_DEVICE", raising=False)

    non_win = [t["name"] for t in mcp_tools.list_tools(is_android=False, is_windows=False, device_enabled=False)]
    assert "desktop_input" not in non_win

    win = [t["name"] for t in mcp_tools.list_tools(is_android=False, is_windows=True, device_enabled=False)]
    assert "desktop_input" in win

    forced_all = [t["name"] for t in mcp_tools.list_tools("all", is_android=False, is_windows=False)]
    assert "desktop_input" in forced_all


def test_resolve_vk_supports_modifiers_letters_digits_and_aliases():
    assert desktop_input.resolve_vk("ctrl") == 0x11
    assert desktop_input.resolve_vk("Enter") == 0x0D
    assert desktop_input.resolve_vk("esc") == 0x1B
    assert desktop_input.resolve_vk("a") == ord("A")
    assert desktop_input.resolve_vk("5") == ord("5")
    assert desktop_input.resolve_vk("f12") == 0x7B
    assert desktop_input.resolve_vk("not_a_real_key") is None


def test_execute_desktop_input_validates_arguments():
    class _DummyUser32:
        def GetSystemMetrics(self, idx: int) -> int:
            return {76: 0, 77: 0, 78: 1920, 79: 1080}.get(idx, 0)

    dummy = _DummyUser32()
    assert "error" in desktop_input.execute_desktop_input({"action": "bogus"}, user32=dummy)
    assert "error" in desktop_input.execute_desktop_input({"action": "click", "x": 10}, user32=dummy)
    assert "error" in desktop_input.execute_desktop_input(
        {"action": "click", "x": 10, "y": 10, "button": "side"}, user32=dummy
    )
    assert "error" in desktop_input.execute_desktop_input({"action": "scroll", "delta_y": 0}, user32=dummy)
    assert "error" in desktop_input.execute_desktop_input({"action": "type_text", "text": ""}, user32=dummy)
    assert "error" in desktop_input.execute_desktop_input(
        {"action": "key_press", "keys": ["ctrl", "unknown_xyz"]}, user32=dummy
    )


def test_execute_desktop_input_sends_expected_events_on_windows(monkeypatch):
    if os.name != "nt":
        return

    sent_batches: list[int] = []

    cursor_moves: list[tuple[int, int]] = []

    class _FakeUser32:
        def SetProcessDpiAwarenessContext(self, _ctx):
            return 1

        def GetSystemMetrics(self, idx: int) -> int:
            return {76: 0, 77: 0, 78: 1920, 79: 1080}.get(idx, 0)

        def SetCursorPos(self, x: int, y: int) -> int:
            cursor_moves.append((x, y))
            return 1

        def SendInput(self, count: int, _arr, _size: int) -> int:
            sent_batches.append(count)
            return count

    fake = _FakeUser32()
    res_click = desktop_input.execute_desktop_input(
        {"action": "click", "x": -960, "y": 540, "button": "left", "count": 2},
        user32=fake,
    )
    assert res_click["ok"] is True
    assert res_click["count"] == 2
    assert cursor_moves[-1] == (-960, 540)
    assert sent_batches[-1] == 4  # 2*(down+up)

    res_type = desktop_input.execute_desktop_input({"action": "type_text", "text": "你好A"}, user32=fake)
    assert res_type == {"ok": True, "action": "type_text", "chars": 3}
    assert sent_batches[-1] == 6  # 3 BMP UTF-16 code units * (down+up)

    res_key = desktop_input.execute_desktop_input({"action": "key_press", "keys": ["ctrl", "c"]}, user32=fake)
    assert res_key == {"ok": True, "action": "key_press", "keys": ["ctrl", "c"]}
    assert sent_batches[-1] == 4  # ctrl down, c down, c up, ctrl up
def test_execute_desktop_input_returns_unavailable_on_non_windows(monkeypatch):
    monkeypatch.setattr(desktop_input.os, "name", "posix")
    res = desktop_input.execute_desktop_input({"action": "get_cursor"})
    assert res["available"] is False
    assert "windows" in res["error"].lower()


def test_mesh_server_name_overrides_server_info_name(monkeypatch):
    import json
    from core import server

    monkeypatch.setenv("MESH_SERVER_NAME", "remote_harness_mcp_dev")
    srv = server.RemoteHarnessMCPServer()
    assert srv.name == "remote_harness_mcp_dev"
    status, resp = srv.handle_jsonrpc(
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}).encode("utf-8")
    )
    assert status == 200
    assert resp["result"]["serverInfo"]["name"] == "remote_harness_mcp_dev"
def test_desktop_input_respects_disable_env(monkeypatch):
    monkeypatch.setenv("MESH_ENABLE_DESKTOP_INPUT", "0")
    res = desktop_input.execute_desktop_input({"action": "get_cursor"})
    assert "error" in res
    assert "MESH_ENABLE_DESKTOP_INPUT=0" in res["error"]


def test_type_text_sends_vk_return_for_newlines_on_windows():
    if os.name != "nt":
        return

    sent_batches: list[int] = []

    class _FakeUser32:
        def SetProcessDpiAwarenessContext(self, _ctx):
            return 1

        def GetSystemMetrics(self, idx: int) -> int:
            return {76: 0, 77: 0, 78: 1920, 79: 1080}.get(idx, 0)

        def SendInput(self, count: int, _arr, _size: int) -> int:
            sent_batches.append(count)
            return count

    res = desktop_input.execute_desktop_input({"action": "type_text", "text": "ab\nc\r\nd"}, user32=_FakeUser32())
    assert res["ok"] is True
    # 4 chars (8 events) + 2 newlines (4 VK_RETURN events) = 12 events
    assert sent_batches[-1] == 12
def test_execute_desktop_input_blocks_session_0_on_windows(monkeypatch):
    if os.name != "nt":
        return
    monkeypatch.setenv("SESSIONNAME", "Services")
    res = desktop_input.execute_desktop_input({"action": "get_cursor"})
    assert res["available"] is False
    assert res["session"] == "Services"
    assert "session 0" in res["error"].lower()


def test_execute_desktop_input_drag_and_scroll_on_windows():
    if os.name != "nt":
        return

    cursor_moves: list[tuple[int, int]] = []
    sent_batches: list[int] = []

    class _FakeUser32:
        def SetProcessDpiAwarenessContext(self, _ctx):
            return 1

        def GetSystemMetrics(self, idx: int) -> int:
            return {76: -1920, 77: 0, 78: 5760, 79: 2160}.get(idx, 0)

        def SetCursorPos(self, x: int, y: int) -> int:
            cursor_moves.append((x, y))
            return 1

        def SendInput(self, count: int, _arr, _size: int) -> int:
            sent_batches.append(count)
            return count

    fake = _FakeUser32()

    res_drag = desktop_input.execute_desktop_input(
        {"action": "drag", "x": 100, "y": 200, "to_x": 500, "to_y": 600, "button": "left"},
        user32=fake,
    )
    assert res_drag == {"ok": True, "action": "drag", "x": 100, "y": 200, "to_x": 500, "to_y": 600, "button": "left"}
    assert cursor_moves == [(100, 200), (500, 600)]
    assert sent_batches[-2:] == [1, 1]

    res_scroll = desktop_input.execute_desktop_input(
        {"action": "scroll", "x": 300, "y": 400, "delta_y": -3, "delta_x": 2},
        user32=fake,
    )
    assert res_scroll == {"ok": True, "action": "scroll", "delta_y": -3, "delta_x": 2}
    assert cursor_moves[-1] == (300, 400)
    assert sent_batches[-1] == 2


def test_desktop_input_wait_and_sequence(monkeypatch):
    sleeps: list[float] = []
    monkeypatch.setattr(desktop_input.time, "sleep", lambda s: sleeps.append(s))

    res_wait = desktop_input.execute_desktop_input({"action": "wait", "ms": 250})
    assert res_wait == {"ok": True, "action": "wait", "ms": 250}
    assert sleeps == [0.25]

    class _DummyUser32:
        def GetSystemMetrics(self, idx: int) -> int:
            return {76: 0, 77: 0, 78: 1920, 79: 1080}.get(idx, 0)

        def SetCursorPos(self, x: int, y: int) -> int:
            return 1

    res_seq = desktop_input.execute_desktop_input(
        {
            "action": "sequence",
            "steps": [
                {"action": "move", "x": 100, "y": 200},
                {"action": "wait", "ms": 100},
                {"action": "move", "x": 300, "y": 400},
            ],
        },
        user32=_DummyUser32(),
    )
    assert res_seq["ok"] is True
    assert res_seq["completed"] == 3
    assert len(res_seq["results"]) == 3

    # Nested sequence is rejected
    res_nested = desktop_input.execute_desktop_input(
        {"action": "sequence", "steps": [{"action": "sequence", "steps": [{"action": "wait", "ms": 10}]}]},
        user32=_DummyUser32(),
    )
    assert res_nested["ok"] is False
    assert "nested" in res_nested["error"].lower()


def test_desktop_input_get_tree_parses_uia_json(monkeypatch):
    class _FakeProc:
        returncode = 0
        stdout = b'{"ok": true, "window": "YouTube - Microsoft Edge", "count": 1, "items": [{"t": "Edit", "n": "Search", "x": 1150, "y": 160, "w": 600, "h": 40}]}'
        stderr = b""

    monkeypatch.setattr(desktop_input.subprocess, "run", lambda *a, **kw: _FakeProc())
    res = desktop_input.execute_desktop_input({"action": "get_tree", "window": "Edge", "query": "Search"}, user32=object())
    assert res["ok"] is True
    assert res["window"] == "YouTube - Microsoft Edge"
    assert res["count"] == 1
    assert res["items"][0]["x"] == 1150


def test_screen_capture_jpeg_and_max_side(monkeypatch, tmp_path):
    try:
        from PIL import Image
        import io
    except ImportError:
        return

    img = Image.new("RGB", (2000, 1000), color=(30, 60, 90))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    png_bytes = buf.getvalue()

    class _FakeBackend:
        scenario = "windows"
        def screenshot_png(self):
            return png_bytes

    monkeypatch.setattr(mcp_tools.platforms, "backend", lambda: _FakeBackend())
    monkeypatch.setattr(mcp_tools, "_read_only_active", lambda: False)
    monkeypatch.setattr(mcp_tools, "_WRITE_ROOTS", None)

    out_path = str(tmp_path / "shot.jpg")
    res = mcp_tools.call_tool("screen_capture", {"path": out_path, "format": "jpeg", "max_side": 1000, "quality": 70})
    assert res["ok"] is True
    assert res["mime"] == "image/jpeg"
    assert res["width"] == 1000
    assert res["height"] == 500
    assert res["bytes"] < len(png_bytes)
