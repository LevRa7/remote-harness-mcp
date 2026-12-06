"""No operator host survives in the shipped code, and the CLI cannot be tricked.

Why this file exists: every previous incident in this line traced back to one of
two mistakes, and both are cheap to reintroduce.

1. A **personal deployment host** ended up in something users run. A domain that
   a third party controls is a remote code execution primitive wearing a
   config-file costume: whoever serves it (`CWE-506`, tracked here as
   `MAL-2026-20962` / `GHSA-6j9r-p7q3-pvv7`) chooses what every unconfigured
   node installs and which gateway every fresh node dials. The operator's own
   gateway is fine for the operator; shipped code must name no gateway at all.

   This test therefore greps the shipped surfaces - the npm package
   (`bin/`, `core/`, `npm/`), the installers (`install.sh`, `install.ps1`,
   `deploy_gateway.sh`, `gateway.py`) and `package.json` - and fails on any
   occurrence of the known operator hosts. Documentation and tests are out of
   scope on purpose: they must be able to *discuss* the incident, and neither is
   installed on anyone's machine.

2. The CLI **downloaded and executed** a remote installer for arguments it did
   not recognize. `bin/cli.js` now only runs scripts that sit next to it and
   exits non-zero otherwise, so the checks below pin both halves of that: no
   network or remote-fetch machinery is reachable from the file, and an unknown
   flag prints usage and exits 1 instead of reaching for the network.

The two halves belong together: an empty `DEFAULT_PUBLIC_BASE_URL` is what makes
the "no host to dial" half true in Python, and a `cli.js` with no remote fetch
is what makes it true for the npm entry point.
"""

import json
import os
import pathlib
import re
import subprocess
import sys

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

#: Hosts once owned by the project operator. None may appear in shipped code:
#: each is a remote host nobody who installs this project controls.
FORBIDDEN_HOSTS = (
    "racknerd-5a24bf9",           # the Tailscale/backup gateway host name
    "merino-carob.ts.net",        # the operator's tailnet
    "smart-server.online",        # the operator's public gateway domain
)

#: Everything an installer or a fresh node can end up executing or reading.
#: Docs and tests are deliberately absent: they discuss the incident by name and
#: are never installed, so a hit there is a false positive, not a regression.
SHIPPED_PATHS = (
    "bin",
    "core",
    "npm",
    "install.sh",
    "install.ps1",
    "deploy_gateway.sh",
    "gateway.py",
    "package.json",
)

#: Directories whose contents are generated, cached or vendored: never ours to
#: vouch for, and never part of an install payload.
SKIP_DIRS = {"__pycache__", "node_modules", ".pytest_cache", ".git",
             ".win-test-deps", ".pytest-tmp", "dist"}

#: Source files are scanned as text; anything binary is skipped rather than
#: decoded, because the check is about literals a reader could copy.
TEXT_SUFFIXES = (".py", ".js", ".mjs", ".cjs", ".json", ".sh", ".ps1", ".txt",
                 ".cfg", ".ini", ".toml", ".md", ".cmd", ".html", ".env",
                 ".service", ".conf", ".yml", ".yaml")

#: What turns a local CLI into a remote-code-execution loader.
FORBIDDEN_CLI_TOKENS = (
    "INSTALLER_BASE",      # the constant that held the operator's URL
    "launchRemoteInstaller",
    "downloadInstaller",
    "| bash",              # curl … | bash, the delivery vehicle
    "| iex",               # irm … | iex, same for PowerShell
)

#: `require('https')`-style imports, and any other use of the network modules.
REMOTE_MODULE_RE = re.compile(r"""^\s*(?:const|let|var)\s+.*\b(?:https?)\b\s*=\s*require\s*\(\s*['"]https?['"]\s*\)""",
                              re.M)
REMOTE_REQUIRE_RE = re.compile(r"""\brequire\s*\(\s*['"](?:node:)?(?:https?|http2)['"]\s*\)""")


def _read(relative):
    with open(os.path.join(REPO, relative), "r", encoding="utf-8", errors="replace") as handle:
        return handle.read()


def _shipped_files():
    """Every shipped file as (repo-relative path, absolute path)."""
    found = []
    for relative in SHIPPED_PATHS:
        absolute = os.path.join(REPO, relative)
        if os.path.isfile(absolute):
            found.append((pathlib.Path(relative).as_posix(), absolute))
            continue
        if not os.path.isdir(absolute):
            continue
        for current, directories, files in os.walk(absolute):
            directories[:] = [name for name in directories
                              if name not in SKIP_DIRS and not name.startswith(".")]
            for name in sorted(files):
                if name.endswith(TEXT_SUFFIXES):
                    path = os.path.join(current, name)
                    found.append((pathlib.Path(os.path.relpath(path, REPO)).as_posix(), path))
    return found


def _read_text(path):
    with open(path, "r", encoding="utf-8", errors="replace") as handle:
        return handle.read()


# --------------------------------------------------------------------------- #
# 1. No operator host anywhere in what gets installed.
# --------------------------------------------------------------------------- #

def test_the_shipped_surfaces_are_not_empty():
    """Guard against the scan silently passing because it looked at nothing.

    A glob that stops matching (a renamed installer, a moved package) would turn
    every check below into a no-op. Failing here keeps the guarantee honest.
    """
    files = _shipped_files()
    assert files, "no shipped files were found to scan: the paths moved"
    names = {relative for relative, _ in files}
    for required in ("bin/cli.js", "core/domain.py", "package.json"):
        assert required in names, "%s is not among the scanned files" % required


@pytest.mark.parametrize("host", FORBIDDEN_HOSTS)
def test_no_operator_host_in_shipped_code(host):
    """Sh shipped code names no gateway its users do not own.

    A hardcoded host is how this advisory happened: the served installer's
    default domain pointed at one operator's machine, so every unconfigured node
    trusted it. The fix is not "a different host" - it is no host at all.
    """
    offenders = []
    for relative, absolute in _shipped_files():
        try:
            text = _read_text(absolute)
        except OSError:
            continue
        for number, line in enumerate(text.splitlines(), start=1):
            if host in line:
                offenders.append("%s:%d: %s" % (relative, number, line.strip()[:120]))
    assert offenders == [], (
        "%r is an operator-controlled host and must never ship: %s"
        % (host, offenders))


def test_installers_ask_for_a_domain_instead_of_defaulting_to_one():
    """The installer must require --domain, not quietly assume a gateway.

    `core/domain.py` being empty is the contract; this asserts the installers
    honour it by surfacing the requirement rather than inventing a host.
    """
    domain_flags = {"install.sh": "--domain", "install.ps1": "-Gateway"}
    for relative, flag in domain_flags.items():
        absolute = os.path.join(REPO, relative)
        if not os.path.isfile(absolute):
            continue
        text = _read_text(absolute)
        assert flag in text, (
            "%s must offer %s so an operator names their own gateway" % (relative, flag))


def test_core_domain_ships_no_default_domain():
    """The single declaration stays empty, or every fresh node dials a stranger."""
    from core import domain
    assert domain.DEFAULT_PUBLIC_BASE_URL == "", (
        "DEFAULT_PUBLIC_BASE_URL must stay empty: a built-in domain would make "
        "every unconfigured node trust whoever controls that host")


# --------------------------------------------------------------------------- #
# 2. bin/cli.js has no way to run remote code.
# --------------------------------------------------------------------------- #

@pytest.fixture(scope="module")
def cli_source():
    return _read(os.path.join("bin", "cli.js"))


def test_cli_does_not_import_the_network_modules(cli_source):
    """`https` has no business here: this CLI runs local scripts or nothing."""
    hits = REMOTE_MODULE_RE.findall(cli_source) + REMOTE_REQUIRE_RE.findall(cli_source)
    assert hits == [], "bin/cli.js reaches for the network: %s" % hits


@pytest.mark.parametrize("token", FORBIDDEN_CLI_TOKENS)
def test_cli_has_no_remote_install_machinery(cli_source, token):
    """Each token is a known shape of "fetch and run whatever comes back"."""
    offenders = [line.strip() for line in cli_source.splitlines() if token in line]
    assert offenders == [], (
        "bin/cli.js must never download or pipe into a shell: found %r in %s"
        % (token, offenders))


def test_cli_declares_only_local_installers(cli_source):
    """The installer it will run is the one sitting next to it, full stop."""
    assert "install.sh" in cli_source and "install.ps1" in cli_source, (
        "the CLI should name the bundled installers it may execute")
    assert "http" not in cli_source.split("const INSTALL_SCRIPTS")[1].split("};")[0], (
        "INSTALL_SCRIPTS must be local paths, not URLs")


# --------------------------------------------------------------------------- #
# 3. An unknown flag prints usage and exits 1 - it does not silently install.
# --------------------------------------------------------------------------- #

def _node_available():
    try:
        probe = subprocess.run(["node", "--version"], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return False
    return probe.returncode == 0


@pytest.mark.skipif(not _node_available(), reason="node is not installed")
def test_an_unknown_flag_exits_non_zero_and_prints_usage():
    """The behaviour that ended the advisory: garbage in, usage out, exit 1.

    Previously an unrecognized argument fell through to a remote
    download-and-execute; today it must refuse without touching the network.
    """
    result = subprocess.run(
        ["node", os.path.join(REPO, "bin", "cli.js"), "--unknown-flag"],
        capture_output=True, text=True, timeout=120, cwd=REPO)
    combined = (result.stdout or "") + (result.stderr or "")
    assert result.returncode != 0, (
        "an unknown flag must not exit 0: %r" % combined[:400])
    usage = (result.stdout or "")
    assert "usage:" in usage.lower(), "expected usage text, got %r" % usage[:400]


@pytest.mark.skipif(not _node_available(), reason="node is not installed")
def test_an_unknown_flag_announces_that_it_was_not_understood():
    """A user who mistypes must be told, not silently given the usage block."""
    result = subprocess.run(
        ["node", os.path.join(REPO, "bin", "cli.js"), "--unknown-flag"],
        capture_output=True, text=True, timeout=120, cwd=REPO)
    assert "unknown" in ((result.stderr or "") + (result.stdout or "")).lower(), (
        "the CLI should say the command was not recognized")


# --------------------------------------------------------------------------- #
# 4. Cross-checks: the package cannot advertise what the code must not contain.
# --------------------------------------------------------------------------- #

def test_package_json_references_no_operator_host():
    package = json.loads(_read("package.json"))
    blob = json.dumps(package, ensure_ascii=False)
    for host in FORBIDDEN_HOSTS:
        assert host not in blob, "package.json must not carry %r" % host
