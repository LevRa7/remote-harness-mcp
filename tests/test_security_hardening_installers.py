"""Regression tests for security hardening across installers, Windows scripts, Launcher.cs, and CLI."""

import os
import re
import shutil
import subprocess

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INSTALL_PS1 = os.path.join(REPO, "install.ps1")
INSTALL_SH = os.path.join(REPO, "install.sh")
INSTALL_GUI = os.path.join(REPO, "install-gui.ps1")
RHM_SERVICE = os.path.join(REPO, "ops", "windows", "rhm-service.ps1")
RUN_HIDDEN = os.path.join(REPO, "ops", "windows", "run-hidden.vbs")
LAUNCHER_CS = os.path.join(REPO, "tools", "installer-exe", "Launcher.cs")
CLI_JS = os.path.join(REPO, "bin", "cli.js")
RHM_CMD = os.path.join(REPO, "bin", "rhm.cmd")

needs_windows = pytest.mark.skipif(os.name != "nt", reason="Windows-only runtime test")


def _read(path: str) -> str:
    with open(path, "r", encoding="utf-8", errors="replace") as handle:
        return handle.read()


def _powershell() -> str:
    candidate = os.path.join(
        os.environ.get("SystemRoot", r"C:\Windows"),
        "System32",
        "WindowsPowerShell",
        "v1.0",
        "powershell.exe",
    )
    return candidate if os.path.exists(candidate) else "powershell.exe"


# ---------------------------------------------------------------------------
# 1. [CRITICAL] -AdminService LPE hardening (install.ps1 + rhm-service.ps1)
# ---------------------------------------------------------------------------

def test_admin_service_stages_payload_in_program_files_and_locks_acls():
    text = _read(INSTALL_PS1)
    assert "function Sync-ProtectedServicePayload" in text
    assert 'Join-Path $programFilesRoot "RemoteHarnessMCP"' in text
    assert "function Set-ServiceSecurityAcl" in text
    assert "icacls $PayloadDir /inheritance:r" in text
    assert '"SYSTEM:(OI)(CI)F"' in text
    assert '"Administrators:(OI)(CI)F"' in text
    assert '"Users:(OI)(CI)RX"' in text
    assert "icacls $ConfigDirPath /inheritance:r" in text
    assert 'foreach ($secretName in @("service.env", "agent.env", "standalone.env"))' in text
    assert 'icacls $secretPath /inheritance:r /grant:r "SYSTEM:F" /grant:r "Administrators:F"' in text

    # Register-McpServiceTask must register against the protected payload dir
    reg = text[text.index("function Register-McpServiceTask"):text.index("function Remove-PerUserNodeAutostart")]
    assert "Sync-ProtectedServicePayload -SourceDir $PayloadDir" in reg
    assert "Set-ServiceSecurityAcl -PayloadDir $servicePayloadDir -ConfigDirPath $ConfigDirPath" in reg
    assert "-WorkingDirectory $servicePayloadDir" in reg


def test_rhm_service_has_no_unqualified_python_fallback():
    text = _read(RHM_SERVICE)
    assert all(ord(ch) < 128 for ch in text), "rhm-service.ps1 must remain pure ASCII"
    assert '$Python = "python.exe"' not in text
    assert "[System.IO.Path]::IsPathRooted($Python)" in text
    assert "exit 1" in text


@needs_windows
@pytest.mark.parametrize("bad_python", ["", "python.exe", r"C:\nonexistent-rhm-dir-xyz\python.exe"])
def test_rhm_service_exits_nonzero_on_invalid_python(tmp_path, bad_python):
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    lines = [f"MESH_CONFIG_DIR={cfg}"]
    if bad_python:
        lines.append(f"MESH_PYTHON={bad_python}")
    (cfg / "service.env").write_text("\n".join(lines) + "\n", encoding="ascii")

    env = {k: v for k, v in os.environ.items() if not k.startswith(("MESH_", "AGY_"))}
    env["MESH_CONFIG_DIR"] = str(cfg)

    res = subprocess.run(
        [_powershell(), "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", RHM_SERVICE],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    assert res.returncode != 0
    log_text = (cfg / "agent.log").read_text(encoding="utf-8", errors="replace")
    assert "FATAL" in log_text


# ---------------------------------------------------------------------------
# 2. [HIGH] agent.env ACL and rhm-agent.vbs escaping
# ---------------------------------------------------------------------------

def test_agent_env_gets_restricted_acl():
    text = _read(INSTALL_PS1)
    idx = text.index('$envFile = "$ConfigDir\\agent.env"')
    snippet = text[idx:idx + 900]
    assert "icacls $envFile /inheritance:r" in snippet
    assert '"SYSTEM:F"' in snippet
    assert '"Administrators:F"' in snippet


def test_rhm_agent_vbs_escapes_double_quotes():
    text = _read(INSTALL_PS1)
    assert "function ConvertTo-VbsLiteral" in text
    assert "-replace '\"', '\"\"'" in text
    assert '$vbsGateway = ConvertTo-VbsLiteral $Gateway' in text
    assert '$vbsUser = ConvertTo-VbsLiteral $AssignedUser' in text
    assert '$vbsToken = ConvertTo-VbsLiteral $AssignedToken' in text
    assert 'WshShell.Environment("PROCESS")("MESH_TOKEN") = "$vbsToken"' in text


# ---------------------------------------------------------------------------
# 3. [HIGH] ops/windows/run-hidden.vbs command injection hardening
# ---------------------------------------------------------------------------

def test_run_hidden_vbs_whitelist_and_full_powershell_path():
    text = _read(RUN_HIDDEN)
    assert all(ord(ch) < 128 for ch in text), "run-hidden.vbs must remain pure ASCII"
    assert "Function IsAllowedScript" in text
    assert "Function IsSafeArg" in text
    assert r"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" in text
    assert 'quote & "powershell.exe" & quote' not in text


@needs_windows
@pytest.mark.parametrize(
    "args",
    [
        [],
        [r"..\install.ps1"],
        [r"C:\Windows\System32\calc.exe"],
        [r"ops\evil.ps1"],
        [r"ops\doctor.ps1", "-Quiet&whoami"],
        [r"ops\doctor.ps1", "-Quiet|echo"],
        [r"ops\doctor.ps1", "-Quiet>out.txt"],
        [r"ops\doctor.ps1", "-Quiet^calc"],
        [r"ops\doctor.ps1", "%COMSPEC%"],
        [r"ops\doctor.ps1", "-Quiet;whoami"],
        [r"ops\doctor.ps1", "-Quiet'calc"],
        [r"ops\doctor.ps1", "-Quiet`calc"],
    ],
)
def test_run_hidden_vbs_rejects_disallowed_scripts_and_metachars(args):
    cscript = os.path.join(
        os.environ.get("SystemRoot", r"C:\Windows"), "System32", "cscript.exe"
    )
    res = subprocess.run(
        [cscript, "//nologo", RUN_HIDDEN, *args],
        capture_output=True,
        text=True,
        errors="replace",
        timeout=15,
    )
    assert res.returncode == 2, f"Expected exit code 2 for args={args}, got {res.returncode}"


# ---------------------------------------------------------------------------
# 4. [HIGH] StrictHostKeyChecking & input validation in install-gui.ps1 / install.sh
# ---------------------------------------------------------------------------

def test_no_strict_host_key_checking_no_in_installers():
    gui_text = _read(INSTALL_GUI)
    sh_text = _read(INSTALL_SH)

    assert "StrictHostKeyChecking=no" not in gui_text
    assert "StrictHostKeyChecking=accept-new" in gui_text
    assert "Assert-SafeRemoteArg" in gui_text
    assert "^[A-Za-z0-9._:@/-]+$" in gui_text

    assert "StrictHostKeyChecking=no" not in sh_text
    assert "StrictHostKeyChecking=accept-new" in sh_text
    assert "_is_safe_remote_arg" in sh_text
    assert "^[A-Za-z0-9._:@/-]+$" in sh_text


@needs_windows
@pytest.mark.parametrize("bad_value", ["host; whoami", "host & calc", "-oProxyCommand=evil", "host$(id)", "a b"])
def test_gui_safe_remote_arg_rejects_injection(bad_value):
    ps_snippet = (
        "$ErrorActionPreference = 'Stop'\n"
        "function Assert-SafeRemoteArg {\n"
        "    param([string]$Name, [string]$Value)\n"
        "    if ([string]::IsNullOrEmpty($Value)) { return }\n"
        "    if ($Value.StartsWith('-') -or ($Value -notmatch '^[A-Za-z0-9._:@/-]+$')) {\n"
        "        throw \"Invalid $Name value: contains disallowed characters.\"\n"
        "    }\n"
        "}\n"
        f"Assert-SafeRemoteArg -Name 'Target' -Value '{bad_value}'\n"
    )
    res = subprocess.run(
        [_powershell(), "-NoProfile", "-Command", ps_snippet],
        capture_output=True,
        text=True,
        errors="replace",
        timeout=15,
    )
    assert res.returncode != 0


# ---------------------------------------------------------------------------
# 5. [HIGH] bin/cli.js disallows HTTP downgrade on redirects
# ---------------------------------------------------------------------------

def test_cli_js_enforces_https_only_without_http_downgrade():
    text = _read(CLI_JS)
    assert "require('http')" not in text
    assert "parsed.protocol !== 'https:'" in text
    assert "nextUrl.protocol !== 'https:'" in text
    assert "https.get(" in text

    node = shutil.which("node")
    if node:
        res = subprocess.run([node, "--check", CLI_JS], capture_output=True, text=True, timeout=15)
        assert res.returncode == 0, res.stderr


# ---------------------------------------------------------------------------
# 6. [MEDIUM] Zip Slip in Launcher.cs & quoted path in bin/rhm.cmd
# ---------------------------------------------------------------------------

def test_launcher_cs_prevents_zip_slip():
    text = _read(LAUNCHER_CS)
    assert "Path.GetFullPath(Path.Combine(fullRoot, relative))" in text
    assert "destination.StartsWith(fullRootWithSep, StringComparison.OrdinalIgnoreCase)" in text
    assert "InvalidDataException" in text
    assert text.index("StartsWith(fullRootWithSep") < text.index("ExtractToFile(destination")


def test_rhm_cmd_quotes_py_launcher_path():
    text = _read(RHM_CMD)
    assert 'if exist "%%~P"' in text
    assert '"%%~P" -3 -m core.menu %*' in text
    assert not re.search(r'(?<!")%%~P(?!")', text), "unquoted %%~P remains in bin/rhm.cmd"


# ---------------------------------------------------------------------------
# PowerShell AST syntax verification for all modified .ps1 files
# ---------------------------------------------------------------------------

@needs_windows
@pytest.mark.parametrize("ps_file", [INSTALL_PS1, INSTALL_GUI, RHM_SERVICE])
def test_modified_powershell_scripts_parse_without_syntax_errors(ps_file):
    script = (
        "$tokens = $null; $errors = $null; "
        f"[void][System.Management.Automation.Language.Parser]::ParseFile('{ps_file}', [ref]$tokens, [ref]$errors); "
        "if ($errors -and $errors.Count -gt 0) { $errors | ForEach-Object { Write-Error $_.Message }; exit 1 }"
    )
    res = subprocess.run(
        [_powershell(), "-NoProfile", "-Command", script],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert res.returncode == 0, res.stderr or res.stdout
