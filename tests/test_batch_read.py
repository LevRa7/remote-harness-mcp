"""Unit tests for the read-only batch_read multiplexer in core/mcp_tools.py."""

from __future__ import annotations

from core import mcp_tools


def test_batch_read_executes_multiple_read_ops_in_order(tmp_path):
    mcp_tools.configure(workspace=str(tmp_path), read_only=False)
    (tmp_path / "hello.txt").write_text("line1\nline2\n", encoding="utf-8")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "a.py").write_text("TOKEN = 1\n", encoding="utf-8")

    res = mcp_tools.call_tool("batch_read", {
        "ops": [
            {"id": "ls", "tool": "list_dir", "args": {"path": "."}},
            {"id": "rf", "tool": "read_file", "args": {"path": "hello.txt"}},
            {"id": "gf", "tool": "glob_find", "args": {"pattern": "**/*.py"}},
            {"id": "gs", "tool": "grep_search", "args": {"pattern": "TOKEN"}},
        ]
    })

    assert "error" not in res
    assert res["total"] == 4
    assert res["completed"] == 4
    assert [r["id"] for r in res["results"]] == ["ls", "rf", "gf", "gs"]
    assert all(r["ok"] is True for r in res["results"])
    assert "line1" in res["results"][1]["data"]["stdout"]
    assert res["results"][2]["data"]["count"] == 1
    assert res["results"][3]["data"]["count"] == 1


def test_batch_read_blocks_write_tools_and_recursion(tmp_path):
    mcp_tools.configure(workspace=str(tmp_path), read_only=False)
    (tmp_path / "ok.txt").write_text("hi\n", encoding="utf-8")

    res = mcp_tools.call_tool("batch_read", {
        "ops": [
            {"id": "bad_write", "tool": "write_file", "args": {"path": "x.txt", "content": "1"}},
            {"id": "bad_exec", "tool": "bash_exec", "args": {"command": "echo 1"}},
            {"id": "bad_rec", "tool": "batch_read", "args": {"ops": []}},
            {"id": "good", "tool": "read_file", "args": {"path": "ok.txt"}},
        ]
    })

    assert res["total"] == 4
    assert res["completed"] == 1
    assert res["results"][0]["ok"] is False and "not allowed" in res["results"][0]["error"]
    assert res["results"][1]["ok"] is False and "not allowed" in res["results"][1]["error"]
    assert res["results"][2]["ok"] is False and "not allowed" in res["results"][2]["error"]
    assert res["results"][3]["ok"] is True


def test_batch_read_enforces_max_ops_and_max_total_chars(tmp_path):
    mcp_tools.configure(workspace=str(tmp_path), read_only=False)
    too_many = mcp_tools.call_tool("batch_read", {
        "ops": [{"tool": "list_dir"} for _ in range(17)]
    })
    assert "error" in too_many

    (tmp_path / "big1.txt").write_text("A" * 2000, encoding="utf-8")
    (tmp_path / "big2.txt").write_text("B" * 2000, encoding="utf-8")
    capped = mcp_tools.call_tool("batch_read", {
        "ops": [
            {"id": "1", "tool": "read_file", "args": {"path": "big1.txt"}},
            {"id": "2", "tool": "read_file", "args": {"path": "big2.txt"}},
        ],
        "max_total_chars": 1500,
    })
    assert capped["truncated"] is True
    assert capped["results"][0]["ok"] is True
    assert capped["results"][1]["ok"] is False
    assert "max_total_chars" in capped["results"][1]["error"]


def test_batch_read_works_in_read_only_mode(tmp_path):
    mcp_tools.configure(workspace=str(tmp_path), read_only=True)
    (tmp_path / "note.txt").write_text("ro\n", encoding="utf-8")
    try:
        res = mcp_tools.call_tool("batch_read", {
            "ops": [{"id": "r", "tool": "read_file", "args": {"path": "note.txt"}}]
        })
        assert res["completed"] == 1
        assert res["results"][0]["ok"] is True
    finally:
        mcp_tools.configure(read_only=False)

def test_batch_read_allows_git_win_places_and_fs_index_status_only(tmp_path, monkeypatch):
    mcp_tools.configure(workspace=str(tmp_path), read_only=False)
    monkeypatch.setitem(mcp_tools._HANDLERS, "git_status", lambda a: {"ok": True, "branch": "main"})
    monkeypatch.setitem(mcp_tools._HANDLERS, "git_diff", lambda a: {"ok": True, "diff": ""})
    monkeypatch.setitem(mcp_tools._HANDLERS, "win_places", lambda a: {"ok": True, "places": []})
    monkeypatch.setitem(mcp_tools._HANDLERS, "fs_index", lambda a: {"ok": True, "action": a.get("action")})

    res = mcp_tools.call_tool("batch_read", {
        "ops": [
            {"id": "gs", "tool": "git_status", "args": {}},
            {"id": "gd", "tool": "git_diff", "args": {}},
            {"id": "wp", "tool": "win_places", "args": {}},
            {"id": "fs_ok", "tool": "fs_index", "args": {"action": "status"}},
            {"id": "fs_default", "tool": "fs_index", "args": {}},
            {"id": "fs_bad", "tool": "fs_index", "args": {"action": "refresh"}},
        ]
    })

    assert res["total"] == 6
    assert res["completed"] == 5
    by_id = {r["id"]: r for r in res["results"]}
    assert by_id["gs"]["ok"] is True
    assert by_id["gd"]["ok"] is True
    assert by_id["wp"]["ok"] is True
    assert by_id["fs_ok"]["ok"] is True and by_id["fs_ok"]["data"]["action"] == "status"
    assert by_id["fs_default"]["ok"] is True and by_id["fs_default"]["data"]["action"] == "status"
    assert by_id["fs_bad"]["ok"] is False and "not allowed" in by_id["fs_bad"]["error"]
