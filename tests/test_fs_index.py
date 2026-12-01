"""Unit tests for core/fs_index.py (SQLite FTS5 file index)."""

from __future__ import annotations

import os
import shutil
import sqlite3
import time

from core import control, fs_index, mcp_tools, paths


def test_file_index_refresh_and_queries(tmp_path):
    root = tmp_path / "workspace"
    root.mkdir()
    (root / "resume_2026.pdf").write_text("pdf", encoding="utf-8")
    (root / "notes.txt").write_text("txt", encoding="utf-8")
    sub = root / "projects" / "mesh"
    sub.mkdir(parents=True)
    (sub / "server.py").write_text("print(1)\n", encoding="utf-8")
    (sub / "Resume_Final.docx").write_text("doc", encoding="utf-8")

    # Ignored directory should be pruned
    nm = root / "node_modules"
    nm.mkdir()
    (nm / "resume_ignored.pdf").write_text("skip", encoding="utf-8")

    db_path = str(tmp_path / "idx.db")
    idx = fs_index.FileIndex(db_path=db_path)

    stats = idx.refresh_root(str(root))
    assert stats["ok"] is True
    assert stats["file_count"] == 4
    assert stats["pruned_dirs"] >= 1
    assert idx.is_covered(str(root)) is True
    assert idx.is_covered(str(sub)) is True

    # Basename glob across whole root (case-insensitive on Windows, case-sensitive on POSIX)
    res = idx.query(str(root), "*resume*")
    assert res is not None
    assert res["backend"] in ("sqlite_fts5", "sqlite")
    names = sorted(os.path.basename(p) for p in res["files"])
    if fs_index.IS_WINDOWS:
        assert res["count"] == 2
        assert names == ["Resume_Final.docx", "resume_2026.pdf"]
    else:
        assert res["count"] == 1
        assert names == ["resume_2026.pdf"]
        upper = idx.query(str(root), "*Resume*")
        assert upper is not None
        assert upper["count"] == 1
        assert [os.path.basename(p) for p in upper["files"]] == ["Resume_Final.docx"]

    # Relative ** glob
    py_res = idx.query(str(root), "**/*.py")
    assert py_res is not None
    assert py_res["count"] == 1
    assert py_res["files"][0].endswith("server.py")

    # max_depth=0 only returns root-level files
    shallow = idx.query(str(root), "*resume*", max_depth=0)
    assert shallow is not None
    assert [os.path.basename(p) for p in shallow["files"]] == ["resume_2026.pdf"]

    # Subdirectory query only returns files under that subdirectory
    sub_pattern = "*resume*" if fs_index.IS_WINDOWS else "*Resume*"
    sub_res = idx.query(str(sub), sub_pattern)
    assert sub_res is not None
    assert [os.path.basename(p) for p in sub_res["files"]] == ["Resume_Final.docx"]


def test_glob_find_uses_index_when_covered(tmp_path, monkeypatch):
    root = tmp_path / "indexed_root"
    root.mkdir()
    (root / "target_cv.pdf").write_text("cv", encoding="utf-8")

    idx = fs_index.FileIndex(db_path=str(tmp_path / "mcp_idx.db"))
    idx.refresh_root(str(root))
    monkeypatch.setattr(fs_index, "default_index", lambda: idx)

    mcp_tools.configure(workspace=str(root), read_only=False)
    res = mcp_tools.call_tool("glob_find", {"path": str(root), "pattern": "*cv*", "use_index": "only"})
    assert res["count"] == 1
    assert res["files"][0].endswith("target_cv.pdf")
    assert res["backend"] in ("sqlite_fts5", "sqlite")

    # Uncovered path with use_index="only" reports indexed=False cleanly
    other = tmp_path / "other"
    other.mkdir()
    miss = mcp_tools.call_tool("glob_find", {"path": str(other), "pattern": "*.txt", "use_index": "only"})
    assert miss["count"] == 0
    assert miss["indexed"] is False


def test_fs_index_mcp_tool_status_and_refresh(tmp_path, monkeypatch):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "app.py").write_text("x = 1\n", encoding="utf-8")

    idx = fs_index.FileIndex(db_path=str(tmp_path / "tool_idx.db"))
    monkeypatch.setattr(fs_index, "default_index", lambda: idx)

    mcp_tools.configure(workspace=str(root), read_only=False)
    fg = mcp_tools.call_tool("fs_index", {"action": "refresh", "roots": [str(root)], "background": False})
    assert fg["ok"] is True
    assert fg["results"][0]["file_count"] == 1

    # status must keep working in read_only mode, while refresh is refused
    mcp_tools.configure(workspace=str(root), read_only=True)
    try:
        st = mcp_tools.call_tool("fs_index", {"action": "status"})
        assert st["exists"] is True
        assert st["total_files"] == 1
        refused = mcp_tools.call_tool("fs_index", {"action": "refresh"})
        assert "error" in refused
    finally:
        mcp_tools.configure(read_only=False)
def test_conftest_isolates_default_file_index(tmp_path):
    idx = fs_index.default_index()
    real_cache_db = os.path.realpath(paths.cache_path("file_index.db"))
    assert os.path.realpath(idx.db_path) != real_cache_db
    assert os.path.realpath(idx.db_path).startswith(os.path.realpath(str(tmp_path)))

    custom_db = str(tmp_path / "custom.db")
    custom_idx = fs_index.FileIndex(db_path=custom_db)
    assert custom_idx.db_path == custom_db


def test_status_and_refresh_prune_missing_roots(tmp_path):
    alive = tmp_path / "alive"
    dead = tmp_path / "dead"
    alive.mkdir()
    dead.mkdir()
    (alive / "keep.txt").write_text("ok", encoding="utf-8")
    (dead / "gone.txt").write_text("bye", encoding="utf-8")

    idx = fs_index.FileIndex(db_path=str(tmp_path / "prune.db"))
    idx.refresh_root(str(alive))
    idx.refresh_root(str(dead))

    st_before = idx.status()
    assert len(st_before["roots"]) == 2
    assert st_before["total_files"] == 2

    shutil.rmtree(dead)
    st_after = idx.status()
    assert st_after["pruned_roots"] == 1
    assert len(st_after["roots"]) == 1
    assert os.path.realpath(st_after["roots"][0]["root"]) == os.path.realpath(str(alive))
    assert st_after["total_files"] == 1

    # Second status call sees nothing left to prune
    st_again = idx.status()
    assert st_again["pruned_roots"] == 0

    # Pruning also happens during refresh_root
    dead2 = tmp_path / "dead2"
    dead2.mkdir()
    (dead2 / "temp.txt").write_text("tmp", encoding="utf-8")
    idx.refresh_root(str(dead2))
    shutil.rmtree(dead2)
    idx.refresh_root(str(alive))

    conn = sqlite3.connect(idx.db_path)
    try:
        roots = [r[0] for r in conn.execute("SELECT root FROM index_roots").fetchall()]
    finally:
        conn.close()
    assert len(roots) == 1
    assert os.path.realpath(roots[0]) == os.path.realpath(str(alive))


def test_refresh_root_default_uses_live_workspace(tmp_path):
    ws = tmp_path / "live_ws"
    ws.mkdir()
    (ws / "hello.py").write_text("print('hi')\n", encoding="utf-8")

    control.set_workspace(str(ws))
    assert fs_index.default_workspace_root() == os.path.realpath(str(ws))

    idx = fs_index.FileIndex(db_path=str(tmp_path / "ws_idx.db"))
    res = idx.refresh_root()
    assert res["ok"] is True
    assert os.path.realpath(res["root"]) == os.path.realpath(str(ws))
    assert res["file_count"] == 1


def test_query_reports_stale_index_explicitly(tmp_path):
    root = tmp_path / "stale_root"
    root.mkdir()
    (root / "report.pdf").write_text("pdf", encoding="utf-8")

    idx = fs_index.FileIndex(db_path=str(tmp_path / "stale.db"))
    idx.refresh_root(str(root))

    # Backdate indexed_at so it exceeds DEFAULT_MAX_AGE_SEC
    old_ts = time.time() - (fs_index.DEFAULT_MAX_AGE_SEC + 600.0)
    conn = sqlite3.connect(idx.db_path)
    try:
        with conn:
            conn.execute("UPDATE index_roots SET indexed_at = ?", (old_ts,))
    finally:
        conn.close()

    cov = idx.coverage_info(str(root))
    assert cov["covered"] is True
    assert cov["fresh"] is False
    assert cov["stale"] is True
    assert cov["age_sec"] >= fs_index.DEFAULT_MAX_AGE_SEC
    assert idx.is_covered(str(root)) is False

    # Default query (auto mode) still returns None so caller falls back to live scan
    assert idx.query(str(root), "*.pdf") is None

    # report_stale=True returns explicit stale metadata instead of None
    stale_res = idx.query(str(root), "*.pdf", report_stale=True)
    assert stale_res is not None
    assert stale_res["stale"] is True
    assert stale_res["indexed"] is True
    assert stale_res["count"] == 0
    assert stale_res["age_sec"] >= fs_index.DEFAULT_MAX_AGE_SEC
    assert "stale" in stale_res["note"].lower()

    # Uncovered directory still returns None even with report_stale=True
    other = tmp_path / "uncovered"
    other.mkdir()
    assert idx.query(str(other), "*.pdf", report_stale=True) is None
