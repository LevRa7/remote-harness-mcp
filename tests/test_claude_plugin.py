"""The Claude plugin lives in ``claude-plugin/``, not at the repository root.

claude.ai rejects a hosted plugin whose root has a ``bin/`` directory, and the
root ``bin/`` is the npm entry point (``npx remote-harness-mcp``, ``rhm``) that
installers and the updater depend on. So the marketplace points at the
subdirectory, and that subdirectory must never grow a ``bin/`` of its own.
"""
import json
import os

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PLUGIN = os.path.join(REPO, "claude-plugin")
SKILL = os.path.join(PLUGIN, "skills", "remote-harness-orchestrator", "SKILL.md")


def _read(path):
    with open(path, "r", encoding="utf-8") as handle:
        return handle.read()


def test_marketplace_points_at_plugin_subdirectory():
    data = json.loads(_read(os.path.join(REPO, ".claude-plugin", "marketplace.json")))
    sources = [plugin["source"] for plugin in data["plugins"]]
    assert sources == ["./claude-plugin"]


def test_plugin_manifest_is_valid_and_has_no_bin():
    manifest = json.loads(_read(os.path.join(PLUGIN, ".claude-plugin", "plugin.json")))
    assert manifest["name"] == "remote-harness-mcp"
    assert not os.path.exists(os.path.join(PLUGIN, "bin")), (
        "claude.ai-hosted plugins may not ship a top-level bin/ directory")


def test_skill_matches_orchestrator_source():
    text = _read(SKILL).replace("\r\n", "\n")
    assert text.startswith("---\nname: remote-harness-orchestrator\ndescription: ")
    body = text.split("\n---\n\n", 1)[1]
    source = _read(os.path.join(REPO, "skills", "orchestrator.md")).replace("\r\n", "\n")
    assert body == source, (
        "claude-plugin SKILL.md drifted from skills/orchestrator.md; "
        "copy the new text below its frontmatter")
