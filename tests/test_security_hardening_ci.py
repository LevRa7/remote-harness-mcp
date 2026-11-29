"""Regression tests for CI/CD, Gitleaks, npm release script, and docs PII hardening."""

import os
import re
import subprocess
import tomllib
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
TAG_REGEX = r"^v[0-9]+\.[0-9]+\.[0-9]+([-.][A-Za-z0-9.]+)?$"


def _read(relative: str) -> str:
    return (REPO / relative).read_text(encoding="utf-8")


def _extract_top_level_permissions(yaml_text: str) -> dict[str, str]:
    """Extract key/value pairs from the top-level `permissions:` block."""
    lines = yaml_text.splitlines()
    perms: dict[str, str] = {}
    in_perms = False
    for line in lines:
        if re.match(r"^permissions:\s*$", line):
            in_perms = True
            continue
        if in_perms:
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            if not line.startswith(" "):
                break
            m = re.match(r"^\s+([A-Za-z0-9_-]+):\s*(\S+)\s*$", line)
            if m:
                perms[m.group(1)] = m.group(2)
    return perms


def _split_jobs(yaml_text: str) -> dict[str, str]:
    """Split a GitHub Actions workflow's `jobs:` section into per-job blocks."""
    lines = yaml_text.splitlines()
    jobs: dict[str, list[str]] = {}
    in_jobs = False
    current_job: str | None = None
    for line in lines:
        if re.match(r"^jobs:\s*$", line):
            in_jobs = True
            continue
        if not in_jobs:
            continue
        if line and not line.startswith(" ") and not line.startswith("#"):
            break
        m = re.match(r"^  ([A-Za-z0-9_-]+):\s*$", line)
        if m:
            current_job = m.group(1)
            jobs[current_job] = [line]
        elif current_job is not None:
            jobs[current_job].append(line)
    return {name: "\n".join(body) for name, body in jobs.items()}


def test_gitleaks_allowlist_uses_and_condition():
    """Gitleaks [allowlist] must use AND so core/gdrive_transfer.py is not globally exempted."""
    config = tomllib.loads(_read(".gitleaks.toml"))
    allowlist = config.get("allowlist")
    assert isinstance(allowlist, dict), ".gitleaks.toml must define an [allowlist] table"
    assert str(allowlist.get("condition", "")).upper() == "AND", (
        "Gitleaks [allowlist] must set condition = 'AND' to avoid OR-exempting the entire file"
    )
    assert allowlist.get("paths"), "Gitleaks [allowlist] must scope to specific paths"
    assert allowlist.get("regexes"), "Gitleaks [allowlist] must scope to specific regexes"


def test_release_workflow_least_privilege_permissions():
    """Workflow-level permissions must be contents: read; only job `release` gets contents: write."""
    workflow = _read(".github/workflows/release.yml")
    top_perms = _extract_top_level_permissions(workflow)
    assert top_perms.get("contents") == "read", (
        f"Workflow-level permissions must be contents: read, got {top_perms!r}"
    )

    jobs = _split_jobs(workflow)
    assert {"verify", "windows", "release"}.issubset(jobs.keys())

    for non_release in ("verify", "windows"):
        assert "contents: write" not in jobs[non_release], (
            f"Job {non_release!r} must not request contents: write"
        )

    assert re.search(
        r"(?m)^    permissions:\s*\n      contents:\s*write\s*$",
        jobs["release"],
    ), "Final `release` job must explicitly declare permissions: { contents: write }"


def test_release_workflow_validates_dispatch_tag():
    """workflow_dispatch `tag` must be validated against semver regex before checkout / gh release."""
    workflow = _read(".github/workflows/release.yml")
    assert TAG_REGEX in workflow, (
        f"release.yml must validate TAG against {TAG_REGEX}"
    )

    jobs = _split_jobs(workflow)
    for job_name in ("verify", "release"):
        body = jobs[job_name]
        validate_idx = body.find(TAG_REGEX)
        checkout_idx = body.find("actions/checkout@")
        assert validate_idx != -1, f"Job {job_name!r} must validate TAG format"
        assert checkout_idx != -1, f"Job {job_name!r} must contain checkout step"
        assert validate_idx < checkout_idx, (
            f"Job {job_name!r} must validate TAG before actions/checkout"
        )

    release_body = jobs["release"]
    assert release_body.find(TAG_REGEX) < release_body.find("gh release"), (
        "Job 'release' must validate TAG before invoking gh release"
    )


@pytest.mark.parametrize(
    "tag,expected",
    [
        ("v0.3.0", True),
        ("v1.2.3", True),
        ("v0.8.0-beta.2", True),
        ("v1.0.0.rc1", True),
        ("0.3.0", False),
        ("v1.2", False),
        ("main", False),
        ("v0.3.0; rm -rf /", False),
        ("v0.3.0$(id)", False),
        ("../v0.3.0", False),
        ("--flag", False),
    ],
)
def test_release_tag_regex_behavior(tag: str, expected: bool):
    """Verify the release tag regex accepts valid semver tags and rejects unsafe inputs."""
    assert bool(re.fullmatch(TAG_REGEX, tag)) is expected


def test_docs_do_not_leak_personal_email_or_profile_path():
    """Documentation must use anonymized placeholders instead of personal email or user profile paths."""
    win_testing = _read("docs/WINDOWS_TESTING.md")

    assert "<registrant-email>" in win_testing
    assert not re.search(r"[A-Za-z0-9._%+-]+@gmail\.com", win_testing, re.IGNORECASE), (
        "Personal Gmail address found in docs/WINDOWS_TESTING.md"
    )

    profile_pattern = re.compile(r"C:\\Users\\Lev\\", re.IGNORECASE)
    assert not profile_pattern.search(win_testing), (
        "Hardcoded C:\\Users\\Lev\\ path found in docs/WINDOWS_TESTING.md"
    )


def test_npm_publish_script_uses_node_auth_token_env_with_cleanup():
    """npm/publish-release.ps1 must pass AuthToken via NODE_AUTH_TOKEN env var and clean it up in finally."""
    script = _read("npm/publish-release.ps1")

    assert "_authToken=" not in script, (
        "Auth token must not be passed via npm CLI argument (--//registry.npmjs.org/:_authToken=...)"
    )
    assert re.search(r"\$env:NODE_AUTH_TOKEN\s*=\s*\$AuthToken", script), (
        "npm/publish-release.ps1 must assign $AuthToken to $env:NODE_AUTH_TOKEN"
    )

    finally_match = re.search(r"}\s*finally\s*\{(.*)\}\s*$", script, re.DOTALL)
    assert finally_match, "npm/publish-release.ps1 must have a finally block"
    finally_body = finally_match.group(1)
    assert "NODE_AUTH_TOKEN" in finally_body and "Remove-Item Env:NODE_AUTH_TOKEN" in finally_body, (
        "finally block must clean up Env:NODE_AUTH_TOKEN"
    )


@pytest.mark.skipif(os.name != "nt", reason="PowerShell syntax check runs on Windows")
def test_npm_publish_script_has_valid_powershell_syntax():
    """Verify npm/publish-release.ps1 parses cleanly with PowerShell's AST parser."""
    script_path = str(REPO / "npm" / "publish-release.ps1").replace("'", "''")
    ps_cmd = (
        "$errors = $null; "
        f"[void][System.Management.Automation.Language.Parser]::ParseFile('{script_path}', [ref]$null, [ref]$errors); "
        "if ($errors -and $errors.Count -gt 0) { $errors | ForEach-Object { Write-Error $_.Message }; exit 1 }"
    )
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-Command", ps_cmd],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr or result.stdout
