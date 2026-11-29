#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""``rhm`` - the node's console menu and one-shot settings commands.

Shows the node status and the switches, and switches the live access mode with
Tab / Left / Right:

    read_only   observation only
    full        every call runs without a node-side prompt
    full        no prompts (the operator's explicit choice)

It also sets the agent's working directory, starts the isolated container and
holds the remote-control lock (``r``).  Everything is local: no network, no
token is printed except the link key that is already in the MCP URL.

The same switches without a terminal, for scripts and for restoring the lock::

    rhm status
    rhm mode read_only|full
    rhm cd /path/to/project
    rhm isolation on|off
    rhm remote-control on|off
    rhm pause | rhm resume
    rhm goal "text" | rhm goal | rhm goal done "note" | rhm goal clear

Every path (this menu, those commands, the MCP tool and the cabinet) calls
:func:`core.settings.apply`, so they cannot disagree.

Run: ``python -m core.menu`` (the installer/npm CLI exposes ``rhm``).
"""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

from core import control, domain, goal, paths, sandbox, schedule as schedule_module
from core import settings as node_settings, usage

_NOTICE = ""
_NOTICE_AT: float = 0.0
_NOTICE_TTL_SEC: float = 10.0
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


# ---------------------------------------------------------------------------
# Config, URL and log
# ---------------------------------------------------------------------------

_ANSI = os.name != "nt"

#: Last painted frame. A one-second status refresh must not reprint an identical
#: screen: on a console where clearing silently fails that looked like an
#: infinite scroll of menus.
_LAST_FRAME: Optional[str] = None
#: None = not probed yet, True = Win32 console painting works, False = use ANSI.
_WIN_CONSOLE: Optional[bool] = None

try:
    import ctypes
    from ctypes import wintypes

    class _COORD(ctypes.Structure):
        _fields_ = [("X", ctypes.c_short), ("Y", ctypes.c_short)]

    class _SMALL_RECT(ctypes.Structure):
        _fields_ = [("Left", ctypes.c_short), ("Top", ctypes.c_short),
                    ("Right", ctypes.c_short), ("Bottom", ctypes.c_short)]

    class _CONSOLE_SCREEN_BUFFER_INFO(ctypes.Structure):
        _fields_ = [("dwSize", _COORD), ("dwCursorPosition", _COORD),
                    ("wAttributes", ctypes.c_ushort), ("srWindow", _SMALL_RECT),
                    ("dwMaximumWindowSize", _COORD)]

    class _KEY_EVENT_RECORD(ctypes.Structure):
        _fields_ = [("bKeyDown", wintypes.BOOL), ("wRepeatCount", wintypes.WORD),
                    ("wVirtualKeyCode", wintypes.WORD),
                    ("wVirtualScanCode", wintypes.WORD),
                    ("uChar", wintypes.WCHAR),
                    ("dwControlKeyState", wintypes.DWORD)]

    class _EVENT_UNION(ctypes.Union):
        _fields_ = [("KeyEvent", _KEY_EVENT_RECORD), ("_pad", ctypes.c_byte * 16)]

    class _INPUT_RECORD(ctypes.Structure):
        _fields_ = [("EventType", wintypes.WORD), ("Event", _EVENT_UNION)]
except Exception:                                  # pragma: no cover
    _COORD = _SMALL_RECT = _CONSOLE_SCREEN_BUFFER_INFO = None
    _KEY_EVENT_RECORD = _EVENT_UNION = _INPUT_RECORD = None

#: Physical keys are read as Win32 virtual-key codes, so a binding fires on the
#: same key whatever the active layout is: pressing the physical D key with the
#: Russian layout yields "в" as a character but still VK_D here.
_CYRILLIC_TO_LATIN = str.maketrans(
    "йцукенгшщзхъфывапролджэячсмитьбю",
    "qwertyuiop[]asdfghjkl;'zxcvbnm,.")
_CYRILLIC_TO_LATIN_UPPER = str.maketrans(
    "ЙЦУКЕНГШЩЗХЪФЫВАПРОЛДЖЭЯЧСМИТЬБЮ",
    "QWERTYUIOP[]ASDFGHJKL;'ZXCVBNM,.")
_VK_KEYS = {0x09: "tab", 0x0D: "enter", 0x1B: "escape", 0x20: " ",
            0x25: "left", 0x27: "right", 0x26: "up", 0x28: "down",
            0x08: "backspace", 0x2E: "delete"}
_NO_CONSOLE = object()
_WIN_INPUT = None


def _layout_key(ch: str) -> str:
    """Map a Cyrillic character typed on a Latin key back to that Latin key."""
    if not ch:
        return ch
    mapped = ch.translate(_CYRILLIC_TO_LATIN)
    if mapped != ch:
        return mapped
    return ch.translate(_CYRILLIC_TO_LATIN_UPPER)


def _key_from_vk(code: int, shift: bool = False, uchar: str = "") -> Optional[str]:
    """Turn a virtual-key code into the menu's logical key, layout-independently."""
    if 0x41 <= code <= 0x5A:                     # A-Z
        return chr(code) if shift else chr(code + 32)
    if 0x30 <= code <= 0x39:                     # 0-9 and their shifted symbols
        if uchar and uchar.isprintable():
            return uchar
        return chr(code)
    if code == 0xBF:                             # / and ?
        return "?" if shift or uchar == "?" else "/"
    named = _VK_KEYS.get(code)
    if named:
        return named
    if uchar and uchar.isprintable():
        return uchar
    return None


def _win_input_handle():
    if os.name != "nt" or _INPUT_RECORD is None:
        return None
    try:
        kernel32 = ctypes.windll.kernel32
        kernel32.GetStdHandle.argtypes = [wintypes.DWORD]
        kernel32.GetStdHandle.restype = wintypes.HANDLE
        handle = kernel32.GetStdHandle(-10)     # STD_INPUT_HANDLE
        mode = wintypes.DWORD()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return None
        return handle
    except Exception:
        return None


def _read_win_key(timeout: float):
    """A logical key, ``None`` on timeout, or ``_NO_CONSOLE`` when unsupported."""
    global _WIN_INPUT
    if _WIN_INPUT is None:
        _WIN_INPUT = _win_input_handle() or False
    handle = _WIN_INPUT
    if not handle:
        return _NO_CONSOLE
    try:
        kernel32 = ctypes.windll.kernel32
        kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel32.ReadConsoleInputW.argtypes = [
            wintypes.HANDLE, ctypes.POINTER(_INPUT_RECORD), wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD)]
        deadline = time.time() + timeout
        while time.time() < deadline:
            wait_ms = max(0, int((deadline - time.time()) * 1000))
            ready = kernel32.WaitForSingleObject(handle, wait_ms)
            if ready == 0x102:                  # WAIT_TIMEOUT
                return None
            if ready != 0:                      # abandoned/invalid handle
                return _NO_CONSOLE
            records = (_INPUT_RECORD * 32)()
            read = wintypes.DWORD()
            if not kernel32.ReadConsoleInputW(
                    handle, records, 32, ctypes.byref(read)):
                return _NO_CONSOLE
            for index in range(read.value):
                record = records[index]
                if record.EventType != 1:       # KEY_EVENT
                    continue
                event = record.Event.KeyEvent
                if not event.bKeyDown:
                    continue
                shift = bool(event.dwControlKeyState & 0x0010)
                key = _key_from_vk(event.wVirtualKeyCode, shift,
                                   event.uChar or "")
                if key:
                    return key
        return None
    except Exception:
        return _NO_CONSOLE


#: What the installer recorded about the node it registered: ``kind``
#: (service|logon|none), ``mode`` (standalone|tunnel), ``port`` and the Funnel
#: host. ``rhm`` is the surface that tells the operator which address to paste
#: into the MCP client, so it has to describe the *installed* node rather than
#: the per-user leftovers of an earlier install.
AUTOSTART_STATE_FILE = "autostart.state.json"

#: Per-node environment files: a standalone/Funnel node keeps its token and its
#: published name in ``standalone.env``, a tunnel node keeps its gateway
#: credentials in ``agent.env`` and the gateway origin in ``domain.env``.
STANDALONE_ENV_FILE = "standalone.env"
STANDALONE_TOKEN_FILE = "standalone.token"
SERVICE_ENV_FILE = "service.env"

#: Port a standalone node binds when neither the installer state nor the caller
#: names one (kept equal to ``core.server._STANDALONE_PORT``).
DEFAULT_STANDALONE_PORT = 8096


def config_dir() -> str:
    # An explicit MESH_CONFIG_DIR is the node's own word about where its files
    # are (the administrator service passes it). Deciding by "which directory
    # happens to have an agent.env" instead described the tunnel-era install
    # while the running service was a Funnel node: a bridge URL with no tunnel
    # into this machine, which is the bug this whole section exists to prevent.
    if (os.environ.get(paths.CONFIG_DIR_ENV) or "").strip():
        return paths.config_dir()
    base = paths.config_dir()
    legacy = paths.legacy_config_dir()
    # A node's identity is any of its three files, not agent.env alone: a
    # standalone/Funnel install has just standalone.env + autostart.state.json,
    # so asking only about agent.env described the pre-rename tunnel install
    # while the live node was the Funnel one (and printed its dead bridge URL).
    markers = ("agent.env", STANDALONE_ENV_FILE, AUTOSTART_STATE_FILE)
    if not any(os.path.exists(os.path.join(base, name)) for name in markers) and (
        os.path.exists(os.path.join(legacy, "agent.env"))
    ):
        return legacy
    return base


def _read_env_file(path: str) -> Dict[str, str]:
    """MESH_* values from one env file; an unreadable file is simply empty."""
    try:
        return domain.read_env_file(path)
    except Exception:
        return {}


def read_agent_env(directory: Optional[str] = None) -> Dict[str, str]:
    path = os.path.join(directory or config_dir(), "agent.env")
    return _read_env_file(path)


def _autostart_state(directory: str) -> Dict[str, Any]:
    """The installer's record of what it registered, or {} when there is none."""
    # utf-8-sig: install.ps1 writes this file with PowerShell 5.1's -Encoding UTF8,
    # which puts a BOM in front of the JSON. Reading it as plain utf-8 raised
    # ValueError and the menu silently lost everything the installer recorded - the
    # Funnel hostname included, so the tunnel line and `rhm funnel` described an
    # empty state while the node was published.
    try:
        with open(os.path.join(directory, AUTOSTART_STATE_FILE), "r", encoding="utf-8-sig") as handle:
            payload = json.load(handle)
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _service_installed(directory: str) -> bool:
    """True when *directory* belongs to a machine-wide service install."""
    if os.path.isfile(os.path.join(directory, SERVICE_ENV_FILE)):
        return True
    return str(_autostart_state(directory).get("kind") or "").strip().lower() == "service"


def install_dir() -> str:
    """Configuration directory of the node this machine actually runs.

    The administrator service keeps everything under ``%ProgramData%\\<app>``
    (``service.env`` names the interpreter and ``MESH_CONFIG_DIR``), so ``rhm``
    in an ordinary terminal has to look there first; otherwise it describes
    whatever an older per-user install left in ``~/.config``.
    """
    if (os.environ.get(paths.CONFIG_DIR_ENV) or "").strip():
        return paths.config_dir()
    service = paths.service_config_dir()
    if _service_installed(service):
        return service
    return config_dir()


def _public_host(value: Any) -> str:
    """A name fit to publish: dotted, no scheme, no loopback and no IP literal."""
    text = str(value or "").strip().strip('"').strip("'")
    if not text or "://" in text or "/" in text or " " in text:
        return ""
    if "." not in text or text.lower() == "localhost":
        return ""
    if text.replace(".", "").isdigit():          # an IPv4 literal
        return ""
    return text


def _allowed_public_host(directory: str) -> str:
    """First valid name in ``MESH_ALLOWED_HOSTS`` (the Funnel host the installer wrote)."""
    values = _read_env_file(os.path.join(directory, STANDALONE_ENV_FILE))
    for part in (values.get("MESH_ALLOWED_HOSTS") or "").split(","):
        host = _public_host(part)
        if host:
            return host
    return ""


def node_mode(directory: str, state: Optional[Dict[str, Any]] = None) -> str:
    """``standalone`` (the node publishes itself) or ``tunnel`` (through a gateway).

    The installer's record decides. Without one, a token in ``standalone.env``
    is the next best evidence, and ``tunnel`` is the default because that is
    what an install with neither file is.
    """
    state = _autostart_state(directory) if state is None else state
    mode = str(state.get("mode") or "").strip().lower()
    if mode in ("standalone", "funnel"):
        return "standalone"
    if mode in ("tunnel", "gateway", "agent"):
        return "tunnel"
    values = _read_env_file(os.path.join(directory, STANDALONE_ENV_FILE))
    if (values.get("MESH_TOKEN") or "").strip():
        return "standalone"
    return "tunnel"


def _standalone_token(directory: str) -> str:
    """The token a standalone node checks, from its env file or its token file."""
    values = _read_env_file(os.path.join(directory, STANDALONE_ENV_FILE))
    token = (values.get("MESH_TOKEN") or "").strip()
    if token:
        return token
    try:
        with open(os.path.join(directory, STANDALONE_TOKEN_FILE), "r", encoding="utf-8") as handle:
            return handle.read().strip()
    except OSError:
        return ""


def _standalone_port(state: Dict[str, Any]) -> int:
    """Port the standalone node listens on (the installer records it)."""
    try:
        return int(state.get("port"))
    except (TypeError, ValueError):
        return DEFAULT_STANDALONE_PORT


def _standalone_base(directory: str, state: Dict[str, Any]) -> str:
    """The address a Funnel node is really published at.

    Mirrors ``core.server._standalone_public_url``: the installer's
    ``MESH_PUBLIC_URL`` wins, the Funnel host it recorded is next, the allowlist
    after that, and loopback last. ``domain.env`` is deliberately not consulted:
    a Funnel node never dials the gateway that file names, so a link built from
    it points at a bridge with no tunnel into this machine.
    """
    values = _read_env_file(os.path.join(directory, STANDALONE_ENV_FILE))
    for key in ("MESH_PUBLIC_URL", "AGY_PUBLIC_BASE_URL"):
        base = domain.normalise_public_base_url(values.get(key) or os.environ.get(key))
        if base:
            return base
    host = _public_host(state.get("funnel")) or _allowed_public_host(directory)
    if host:
        return "https://" + host
    port = state.get("port")
    try:
        port = int(port)
    except (TypeError, ValueError):
        port = DEFAULT_STANDALONE_PORT
    return "http://127.0.0.1:%d" % port


def _node_label(state: Dict[str, Any], env: Dict[str, str], directory: str, mode: str) -> str:
    """Short name for the header: the node as the mesh knows it, else this host."""
    if mode != "standalone":
        return (env.get("MESH_USER") or "").strip() or socket.gethostname()
    host = _public_host(state.get("funnel")) or _allowed_public_host(directory)
    if host:
        return host.split(".")[0]
    return socket.gethostname()


def _gateway_public_base(directory: str, env: Dict[str, str]) -> str:
    """Origin of the gateway a tunnel node is reached through."""
    for key in ("MESH_PUBLIC_URL", "AGY_PUBLIC_BASE_URL"):
        base = domain.normalise_public_base_url(os.environ.get(key))
        if base:
            return base
    values = _read_env_file(os.path.join(directory, "domain.env"))
    for key in ("MESH_PUBLIC_URL", "AGY_PUBLIC_BASE_URL"):
        base = domain.normalise_public_base_url(values.get(key))
        if base:
            return base
    raw = (env.get("MESH_GATEWAY") or "").strip()
    if raw:
        return raw if "://" in raw else "https://" + raw
    return domain.public_base_url().rstrip("/")


def node_endpoint(env: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """Address of the installed node, and what to print next to it.

    Returns ``{"mode", "dir", "url", "token", "node", "public_base", "hint"}``.
    A standalone/Funnel node is its own public endpoint: its own ``ts.net`` name
    with the standalone token. A tunnel node keeps the gateway shape
    ``<gateway>/sse?user=...&token=<link key>``. ``hint`` says why a URL is
    missing, so no caller has to guess which file was empty.
    """
    directory = install_dir()
    state = _autostart_state(directory)
    mode = node_mode(directory, state)
    info: Dict[str, Any] = {
        "mode": mode,
        "dir": directory,
        "port": _standalone_port(state),
        "url": "",
        "token": "",
        "node": "",
        "public_base": "",
        "hint": "",
    }
    if mode == "standalone":
        base = _standalone_base(directory, state)
        token = _standalone_token(directory)
        info["public_base"] = base
        info["token"] = token
        info["node"] = _node_label(state, env or {}, directory, mode)
        if base and token:
            info["url"] = "%s/sse?token=%s" % (base.rstrip("/"), token)
        elif not token:
            info["hint"] = ("MCP endpoint: the Funnel node has no token yet (no MESH_TOKEN in %s)."
                            % os.path.join(directory, STANDALONE_ENV_FILE))
        else:
            info["hint"] = "MCP endpoint: the Funnel node has no public address yet."
        return info
    gateway_env = dict(env) if env is not None else read_agent_env(directory)
    base = _gateway_public_base(directory, gateway_env)
    user = (gateway_env.get("MESH_USER") or "").strip()
    link = (gateway_env.get("MESH_LINK_KEY") or "").strip()
    info["public_base"] = base
    info["token"] = link
    info["node"] = _node_label(state, gateway_env, directory, mode)
    if user and link:
        info["url"] = "%s/sse?user=%s&token=%s" % (base, user, link)
    elif not user:
        info["hint"] = "MCP endpoint: (no MESH_USER / MESH_LINK_KEY in agent.env)"
    else:
        info["hint"] = ("MCP endpoint: link key missing for '%s' (gateway unreachable or rotate failed)." % user)
    return info


def build_mcp_url(env: Optional[Dict[str, str]] = None) -> str:
    """The URL to paste into the MCP client, for the installed node."""
    return str(node_endpoint(env).get("url") or "")


def _gateway_base(env: Dict[str, str], directory: Optional[str] = None) -> str:
    """Origin of the gateway this node dials, for the key rotation call."""
    return _gateway_public_base(directory or config_dir(), env)


def _write_env_value(path: str, key: str, value: str) -> None:
    lines = []
    found = False
    try:
        lines = open(path, "r", encoding="utf-8").read().splitlines()
    except OSError:
        lines = []
    for line in lines:
        if line.startswith(key + "="):
            lines[lines.index(line)] = "%s=%s" % (key, value)
            found = True
            break
    if not found:
        lines.append("%s=%s" % (key, value))
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)


def ensure_link_key(env: Optional[Dict[str, str]] = None,
                     directory: Optional[str] = None) -> str:
    """Return the link key, rotating one through the gateway for old installs.

    Nodes installed before 0.4.6 have no ``MESH_LINK_KEY`` in ``agent.env``; the
    menu would otherwise show no endpoint at all.  The device token proves
    ownership; the returned key is written 0600 next to the token in the
    configuration directory of the node that is being described.
    """
    target_dir = directory or config_dir()
    env = dict(env or read_agent_env(target_dir))
    link = (env.get("MESH_LINK_KEY") or "").strip()
    if link:
        return link
    user = (env.get("MESH_USER") or "").strip()
    token = (env.get("MESH_TOKEN") or "").strip()
    if not user or not token:
        return ""
    try:
        import urllib.request

        request = urllib.request.Request(
            "%s/v1/devices/%s/rotate" % (_gateway_base(env, target_dir), user),
            method="POST",
            headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            payload = json.loads(response.read().decode("utf-8", "replace"))
        link = str(payload.get("link_key") or "").strip()
        if link:
            _write_env_value(os.path.join(target_dir, "agent.env"), "MESH_LINK_KEY", link)
            env["MESH_LINK_KEY"] = link
        return link
    except Exception:
        return ""


def agent_log_path() -> str:
    """The log of the installed node.

    Per-user standalone installs (rhm-node.vbs on Windows, nohup in install.sh)
    write to ``standalone.log``; machine services (rhm-service.ps1) and tunnel
    nodes write to ``agent.log``.
    """
    directory = install_dir()
    if node_mode(directory) == "standalone" and not _service_installed(directory):
        return os.path.join(directory, "standalone.log")
    return os.path.join(directory, "agent.log")


def tail(path: str, lines: int = 12) -> List[str]:
    if not os.path.exists(path):
        return ["(log not found: %s)" % path]
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            data = handle.readlines()
        return [line.rstrip("\n") for line in data[-max(1, lines):]]
    except OSError as exc:
        return ["(cannot read log: %s)" % exc]


def qr_lines(text: str) -> List[str]:
    """ANSI/Unicode QR, or a clear hint when the optional encoder is absent."""
    if not text:
        return []
    try:
        import qrcode  # type: ignore
    except Exception:
        return ["[QR unavailable: pip install qrcode]"]
    try:
        qr = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_L, border=1)
        qr.add_data(text)
        qr.make(fit=True)
        buffer = io.StringIO()
        qr.print_ascii(out=buffer, tty=False, invert=True)
        return buffer.getvalue().splitlines()
    except Exception as exc:  # pragma: no cover - optional dependency
        return ["[QR failed: %s]" % exc]


def snapshot() -> Dict[str, Any]:
    env = read_agent_env()
    state = control.state()
    info = node_endpoint(env)
    return {
        "online": node_online(info, state),
        "mode": state["access_mode"],
        "mode_label": state["access_label"],
        "workspace": state["workspace"] or os.getcwd(),
        "url": info["url"],
        "endpoint_mode": info["mode"],
        "node": info["node"],
        "config_dir": info["dir"],
        "log": agent_log_path(),
        "isolation": sandbox.status(),
        "remote_control": state.get("remote_control") or control.remote_control_state(),
        "goal": goal.get() if goal.enabled() else None,
        "goal_enabled": goal.enabled(),
        "funnel": funnel_info(),
        "usage": usage.summary(days=1),
    }


# ---------------------------------------------------------------------------
# Terminal input
# ---------------------------------------------------------------------------

class Keys:
    """Raw single-key reader for Windows and POSIX terminals."""

    def __init__(self) -> None:
        self._fd = None
        self._settings = None
        self._windows = os.name == "nt"

    def __enter__(self) -> "Keys":
        global _ANSI
        if self._windows:
            _ANSI = self._enable_ansi()
        if _ANSI:
            sys.stdout.write("\x1b[?25l")
            sys.stdout.flush()
        return self
        try:
            import termios
            import tty

            self._fd = sys.stdin.fileno()
            self._settings = termios.tcgetattr(self._fd)
            tty.setcbreak(self._fd)
        except Exception:
            self._fd = None
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        # The raw-mode setting must be restored on every path, including a
        # Ctrl+C inside the menu: without this method `with Keys()` raised
        # TypeError before the first frame was ever drawn.
        if _ANSI:
            sys.stdout.write("\x1b[?25h")
            sys.stdout.flush()
        self.restore()
        return False

    def restore(self) -> None:
        if self._fd is not None and self._settings is not None:
            try:
                import termios

                termios.tcsetattr(self._fd, termios.TCSADRAIN, self._settings)
            except Exception:
                pass
            self._fd = None

    def resume(self) -> None:
        if not self._windows:
            try:
                import tty

                if sys.stdin.isatty():
                    tty.setcbreak(sys.stdin.fileno())
            except Exception:
                pass

    def read(self, timeout: float = 0.5) -> Optional[str]:
        if self._windows:
            # Virtual-key codes first: the same physical key, any layout.
            key = _read_win_key(timeout)
            if key is not _NO_CONSOLE:
                return key
            import msvcrt

            end = time.time() + timeout
            while time.time() < end:
                if msvcrt.kbhit():
                    ch = msvcrt.getwch()
                    if ch in ("\x00", "\xe0"):
                        code = msvcrt.getwch()
                        return {"K": "left", "M": "right", "H": "up", "P": "down"}.get(code)
                    if ch == "\t":
                        return "tab"
                    return _layout_key(ch)
                time.sleep(0.03)
            return None
        try:
            import select

            ready, _, _ = select.select([sys.stdin], [], [], timeout)
            if not ready:
                return None
            ch = os.read(sys.stdin.fileno(), 1).decode("utf-8", "replace")
            if ch == "\x1b":
                seq = ""
                # Read the rest of an arrow sequence without blocking forever.
                while len(seq) < 2 and select.select([sys.stdin], [], [], 0.01)[0]:
                    seq += os.read(sys.stdin.fileno(), 1).decode("utf-8", "replace")
                return {"[D": "left", "[C": "right", "[A": "up", "[B": "down"}.get(seq)
            if ch == "\t":
                return "tab"
            return ch
        except Exception:
            time.sleep(timeout)
            return None

    @staticmethod
    def _enable_ansi() -> bool:
        try:
            import ctypes

            kernel32 = ctypes.windll.kernel32
            handle = kernel32.GetStdHandle(-11)
            mode = ctypes.c_uint32()
            if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
                kernel32.SetConsoleMode(handle, mode.value | 0x0004)
                return True
        except Exception:
            pass
        return False


def _endpoint_info(env: Dict[str, str]) -> Dict[str, Any]:
    """``node_endpoint`` plus the key rotation a tunnel install may still need.

    Old tunnel installs predate ``MESH_LINK_KEY``; rotating it is the only
    action the menu takes here, and it is pointless for a Funnel node, whose
    URL carries the standalone token instead.
    """
    info = node_endpoint(env)
    if info["mode"] == "tunnel" and not (env.get("MESH_LINK_KEY") or "").strip():
        link = ensure_link_key(env, info["dir"])
        if link:
            merged = dict(env)
            merged["MESH_LINK_KEY"] = link
            info = node_endpoint(merged)
    return info


#: How long one health answer is trusted. The menu repaints every second;
#: probing the node on every repaint would make the cursor stutter for no
#: reason, and a node that died is noticed within one interval anyway.
_ALIVE_TTL = 5.0
_ALIVE_CACHE: Dict[int, tuple] = {}


def _probe_health(port: int, timeout: float = 0.6) -> bool:
    """True when the local standalone node answers /health."""
    try:
        import urllib.request

        url = "http://127.0.0.1:%d/health" % int(port)
        with urllib.request.urlopen(url, timeout=timeout) as response:
            return 200 <= int(getattr(response, "status", 0)) < 300
    except Exception:
        return False


def _standalone_alive(port: int, now: Optional[float] = None) -> bool:
    """``_probe_health`` with a short cache, so a repaint costs nothing."""
    port = int(port)
    now = time.time() if now is None else now
    cached = _ALIVE_CACHE.get(port)
    if cached and now - cached[0] < _ALIVE_TTL:
        return bool(cached[1])
    alive = _probe_health(port)
    _ALIVE_CACHE[port] = (now, alive)
    return alive


def node_online(info: Dict[str, Any], state: Optional[Dict[str, Any]] = None) -> bool:
    """Is the installed node alive? Two different proofs, one line in the menu.

    A tunnel node writes ``agent.heartbeat`` and the menu reads it. A
    standalone/Funnel node writes no heartbeat at all (``core.agent`` is the
    tunnel), and it usually runs as a service under another account, so the
    user-side heartbeat file is either missing or stale: the node was called
    OFFLINE while it was answering Gemini. Its own loopback port is the only
    proof that does not depend on which account and directory it runs in.
    """
    state = control.state() if state is None else state
    if state.get("online"):
        return True
    if info.get("mode") == "standalone":
        return _standalone_alive(int(info.get("port") or DEFAULT_STANDALONE_PORT))
    return False


# ---------------------------------------------------------------------------
# Tailscale / Funnel
#
# A Funnel node is reachable at https://<node>.<tailnet>.ts.net only while the
# Tailscale backend is Running *and* a serve config points at the node's loopback
# port. When the backend drops to NoState/NeedsLogin the serve config disappears,
# the public address answers ERR_CONNECTION_CLOSED, and /health on loopback is
# still fine - so the menu has to show the tunnel, not only the node.
# ---------------------------------------------------------------------------

_TS_TTL = 6.0
_TS_CACHE: Dict[str, Any] = {"at": 0.0, "value": None}


def tailscale_exe() -> str:
    """Full path to the Tailscale CLI, or "" when the client is not installed."""
    candidates: List[str] = []
    if os.name == "nt":
        for root in (os.environ.get("ProgramFiles"), os.environ.get("ProgramFiles(x86)")):
            if root:
                candidates.append(os.path.join(root, "Tailscale", "tailscale.exe"))
    found = shutil.which("tailscale") or shutil.which("tailscale.exe")
    if found:
        candidates.append(found)
    for path in candidates:
        if path and os.path.isfile(path):
            return path
    return ""


def _run_tailscale(args: List[str], timeout: float = 20.0) -> Tuple[int, str]:
    """One tailscale command, hidden, as (exit code, combined output)."""
    exe = tailscale_exe()
    if not exe:
        return 127, "tailscale.exe not found"
    creation = 0
    if os.name == "nt":
        creation = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        completed = subprocess.run([exe] + list(args), capture_output=True, text=True,
                                   timeout=timeout, creationflags=creation)
    except Exception as error:                       # timeout, cancellation, no CLI
        return 1, str(error)
    output = ((completed.stdout or "") + (completed.stderr or "")).strip()
    return int(completed.returncode), output


def _tailscale_backend() -> str:
    """BackendState: Running, NeedsLogin, NoState, Starting, or "" when unknown."""
    code, output = _run_tailscale(["status", "--json"], timeout=8.0)
    try:
        return str(json.loads(output).get("BackendState") or "")
    except Exception:
        return ""


def funnel_info(state: Optional[Dict[str, Any]] = None,
                now: Optional[float] = None) -> Dict[str, Any]:
    """Funnel status of the installed node, cached: a repaint must not shell out."""
    stamp = time.monotonic() if now is None else float(now)
    cached = _TS_CACHE.get("value")
    if cached is not None and (stamp - float(_TS_CACHE.get("at") or 0.0)) < _TS_TTL:
        return dict(cached)
    directory = install_dir()
    state_data = _autostart_state(directory) if state is None else dict(state or {})
    env = read_agent_env(directory)
    host = _public_host(state_data.get("funnel")) or _public_host(env.get("MESH_PUBLIC_URL"))
    port = _standalone_port(state_data) if state_data else DEFAULT_STANDALONE_PORT
    result: Dict[str, Any] = {
        "installed": bool(tailscale_exe()),
        "state": "",
        "host": host,
        "port": port,
        "funnel_on": False,
    }
    if result["installed"]:
        result["state"] = _tailscale_backend()
        if result["state"] == "Running" and host:
            code, output = _run_tailscale(["funnel", "status"], timeout=8.0)
            result["funnel_on"] = ("127.0.0.1:%d" % port) in output
    _TS_CACHE["at"] = stamp
    _TS_CACHE["value"] = dict(result)
    return result


def start_funnel(port: Optional[int] = None, timeout: float = 150.0) -> Tuple[bool, str]:
    """Bring Tailscale up and apply the Funnel to this node; (ok, message).

    The menu key and ``rhm funnel up`` both end up here: a node whose public
    address died is repaired by the same two commands an operator would type.
    """
    if not tailscale_exe():
        return False, "the Tailscale client is not installed (winget install Tailscale.Tailscale)"
    info = funnel_info()
    port = int(port or info.get("port") or DEFAULT_STANDALONE_PORT)
    notes: List[str] = []
    state = _tailscale_backend()
    if state != "Running":
        notes.append("tailscale up (was %s)" % (state or "unknown"))
        code, output = _run_tailscale(["up", "--accept-routes", "--timeout=60s"], timeout=timeout)
        if output:
            notes.append(output.splitlines()[-1][:200])
        state = _tailscale_backend()
    if state != "Running":
        _TS_CACHE["at"] = 0.0
        return False, "Tailscale backend is %s: %s" % (state or "unknown", " | ".join(notes))
    code, output = _run_tailscale(
        ["funnel", "--bg", "--https=443", "http://127.0.0.1:%d" % port], timeout=60.0)
    _TS_CACHE["at"] = 0.0
    if output:
        notes.append(output.splitlines()[-1][:200])
    ok = code == 0
    if ok:
        notes.append("funnel on for 127.0.0.1:%d" % port)
    return ok, " | ".join(notes)

# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Service / node restart (R in TUI, `rhm restart` in CLI)
# ---------------------------------------------------------------------------

def _wait_standalone_health(port: int, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + max(1.0, timeout)
    while time.monotonic() < deadline:
        if _probe_health(port):
            return True
        time.sleep(0.4)
    return _probe_health(port)


def _windows_node_pids(mode: str, creation: int) -> List[int]:
    """Return PIDs of running node python/cmd wrapper processes on Windows."""
    target_pattern = r"core\.server" if mode == "standalone" else r"core\.agent"
    query_ps = (
        f"Get-CimInstance Win32_Process | "
        f"Where-Object {{ $_.CommandLine -match '{target_pattern}' "
        f"-and $_.Name -match '^(python|cmd)' -and $_.ProcessId -ne {os.getpid()} }} | "
        f"Select-Object -ExpandProperty ProcessId"
    )
    res = subprocess.run(
        ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", query_ps],
        capture_output=True, text=True, timeout=15, creationflags=creation,
    )
    pids: List[int] = []
    for line in (res.stdout or "").splitlines():
        token = line.strip()
        if token.isdigit():
            pids.append(int(token))
    return pids


def _stop_windows_node_processes(mode: str, creation: int) -> Tuple[bool, List[int], str]:
    """Stop running Windows node python + cmd.exe wrapper processes and verify exit."""
    try:
        old_pids = _windows_node_pids(mode, creation)
    except Exception as exc:
        return False, [], f"failed to inspect running node: {exc}"
    if not old_pids:
        return True, [], ""

    pid_csv = ",".join(str(pid) for pid in old_pids)
    stop_ps = f"Stop-Process -Id {pid_csv} -Force -ErrorAction Stop"
    try:
        res = subprocess.run(
            ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", stop_ps],
            capture_output=True, text=True, timeout=15, creationflags=creation,
        )
    except Exception as exc:
        return False, old_pids, f"failed to stop running node: {exc}"

    deadline = time.monotonic() + 3.0
    remaining = old_pids
    while time.monotonic() < deadline:
        try:
            current = set(_windows_node_pids(mode, creation))
            remaining = [pid for pid in old_pids if pid in current]
            if not remaining:
                return True, old_pids, ""
        except Exception:
            break
        time.sleep(0.25)

    detail = (res.stderr or res.stdout or "").strip().splitlines()
    hint = detail[0][:120] if detail else "access denied or process still alive (try elevated terminal)"
    return False, old_pids, f"could not stop PID(s) {','.join(str(x) for x in remaining)}: {hint}"


def _restart_windows_service(mode: str, port: int, directory: str) -> Tuple[bool, str]:
    creation = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    # 1. Machine-wide Windows service install
    if _service_installed(directory):
        for svc_name in ("RemoteHarnessMCP", "AntigravityMesh"):
            try:
                res = subprocess.run(
                    ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
                     "-Command", f"if (Get-Service -Name '{svc_name}' -ErrorAction SilentlyContinue) {{ Restart-Service -Name '{svc_name}' -Force; exit 0 }} else {{ exit 3 }}"],
                    capture_output=True, text=True, timeout=30, creationflags=creation,
                )
                if res.returncode == 0:
                    _ALIVE_CACHE.clear()
                    if mode == "standalone" and _wait_standalone_health(port, timeout=10.0):
                        return True, f"service '{svc_name}' restarted (online :{port})"
                    return True, f"Windows service '{svc_name}' restarted"
            except Exception:
                continue

    # 2. Per-user standalone node (rhm-node.vbs in Startup) or tunnel node
    stopped, old_pids, err = _stop_windows_node_processes(mode, creation)
    if not stopped:
        return False, err

    time.sleep(0.6)
    appdata = os.environ.get("APPDATA") or ""
    vbs_candidates = [
        os.path.join(appdata, "Microsoft", "Windows", "Start Menu", "Programs", "Startup", "rhm-node.vbs"),
        os.path.join(appdata, "Microsoft", "Windows", "Start Menu", "Programs", "Startup", "antigravity-mesh.vbs"),
    ]
    for vbs in vbs_candidates:
        if vbs and os.path.isfile(vbs):
            try:
                subprocess.Popen(["wscript.exe", vbs], creationflags=creation)
                _ALIVE_CACHE.clear()
                if mode == "standalone":
                    if _wait_standalone_health(port, timeout=10.0):
                        new_pids = [pid for pid in _windows_node_pids(mode, creation) if pid not in set(old_pids)]
                        pid_note = f", PID {new_pids[0]}" if new_pids else ""
                        return True, f"restarted (online :{port}{pid_note})"
                    return False, f"launched {os.path.basename(vbs)}, but 127.0.0.1:{port} did not answer /health yet"
                return True, f"restarted via {os.path.basename(vbs)}"
            except Exception as exc:
                return False, f"failed to launch {vbs}: {exc}"

    # 3. Fallback: core.updater.restart_node
    try:
        from core import updater as _updater

        res = _updater.restart_node(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        _ALIVE_CACHE.clear()
        if res.get("ok"):
            return True, f"restarted ({res.get('method', 'updater')})"
        return False, str(res.get("error") or res.get("output") or "updater restart failed")
    except Exception as exc:
        return False, str(exc)


def _restart_posix_service(mode: str, port: int, directory: str) -> Tuple[bool, str]:
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    # 1. systemd user service / launchd via core.updater
    try:
        from core import updater as _updater

        home = os.path.expanduser("~")
        has_supervisor = False
        if sys.platform == "darwin":
            has_supervisor = any(
                os.path.isfile(os.path.join(home, "Library", "LaunchAgents", lbl + ".plist"))
                for lbl in (_updater.LAUNCHD_LABEL, _updater.LEGACY_LAUNCHD_LABEL)
            )
        else:
            has_supervisor = bool(shutil.which("systemctl")) and any(
                os.path.isfile(os.path.join(home, ".config", "systemd", "user", u))
                for u in (_updater.SYSTEMD_UNIT, _updater.LEGACY_SYSTEMD_UNIT)
            )
        if has_supervisor:
            res = _updater.restart_node(repo_root)
            _ALIVE_CACHE.clear()
            if res.get("ok"):
                return True, f"restarted ({res.get('method', 'supervisor')})"
    except Exception:
        pass

    # 2. Standalone / Termux / nohup fallback
    module_name = "core.server" if mode == "standalone" else "core.agent"
    if shutil.which("pkill"):
        subprocess.run(["pkill", "-f", f"python.*-m {module_name}"], capture_output=True, timeout=10)
        time.sleep(0.8)

    log_path = agent_log_path()
    os.makedirs(os.path.dirname(log_path) or ".", exist_ok=True)
    cmd = [sys.executable, "-u", "-m", module_name]
    if mode == "standalone":
        cmd += ["--host", "127.0.0.1", "--port", str(port)]
    try:
        with open(log_path, "a", encoding="utf-8") as log_handle:
            subprocess.Popen(
                cmd,
                cwd=repo_root,
                stdout=log_handle,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        _ALIVE_CACHE.clear()
        if mode == "standalone":
            if _wait_standalone_health(port, timeout=10.0):
                return True, f"restarted (online :{port})"
            return False, f"spawned {module_name}, but 127.0.0.1:{port} did not answer /health yet"
        return True, f"restarted {module_name}"
    except Exception as exc:
        return False, f"failed to start {module_name}: {exc}"


def _stop_windows_service(mode: str, directory: str) -> Tuple[bool, str]:
    creation = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    if _service_installed(directory):
        for svc_name in ("RemoteHarnessMCP", "AntigravityMesh"):
            try:
                res = subprocess.run(
                    ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
                     "-Command", f"if (Get-Service -Name '{svc_name}' -ErrorAction SilentlyContinue) {{ Stop-Service -Name '{svc_name}' -Force; exit 0 }} else {{ exit 3 }}"],
                    capture_output=True, text=True, timeout=30, creationflags=creation,
                )
                if res.returncode == 0:
                    _ALIVE_CACHE.clear()
                    return True, f"service '{svc_name}' stopped"
            except Exception:
                continue

    stopped, _old_pids, err = _stop_windows_node_processes(mode, creation)
    _ALIVE_CACHE.clear()
    if not stopped:
        return False, err
    return True, "node stopped"


def _stop_posix_service(mode: str, directory: str) -> Tuple[bool, str]:
    try:
        from core import updater as _updater

        home = os.path.expanduser("~")
        if sys.platform == "darwin" and shutil.which("launchctl"):
            for lbl in (_updater.LAUNCHD_LABEL, _updater.LEGACY_LAUNCHD_LABEL):
                plist = os.path.join(home, "Library", "LaunchAgents", lbl + ".plist")
                if os.path.isfile(plist):
                    subprocess.run(["launchctl", "unload", plist], capture_output=True, timeout=15)
                    _ALIVE_CACHE.clear()
                    return True, f"launchd '{lbl}' stopped"
        elif shutil.which("systemctl"):
            for unit in (_updater.SYSTEMD_UNIT, _updater.LEGACY_SYSTEMD_UNIT):
                unit_path = os.path.join(home, ".config", "systemd", "user", unit)
                if os.path.isfile(unit_path):
                    subprocess.run(["systemctl", "--user", "stop", unit], capture_output=True, timeout=15)
                    _ALIVE_CACHE.clear()
                    return True, f"systemd '{unit}' stopped"
    except Exception:
        pass

    module_name = "core.server" if mode == "standalone" else "core.agent"
    if shutil.which("pkill"):
        subprocess.run(["pkill", "-f", f"python.*-m {module_name}"], capture_output=True, timeout=10)
    _ALIVE_CACHE.clear()
    return True, f"{module_name} stopped"


def stop_service() -> Tuple[bool, str]:
    """Stop the local Remote Harness MCP service/node."""
    directory = install_dir()
    mode = node_mode(directory)
    if os.name == "nt":
        return _stop_windows_service(mode, directory)
    return _stop_posix_service(mode, directory)


def restart_service() -> Tuple[bool, str]:
    """Restart the local Remote Harness MCP service/node cleanly."""
    directory = install_dir()
    state_data = _autostart_state(directory)
    mode = node_mode(directory)
    port = _standalone_port(state_data) if state_data else DEFAULT_STANDALONE_PORT
    if os.name == "nt":
        return _restart_windows_service(mode, port, directory)
    return _restart_posix_service(mode, port, directory)


def _use_color(explicit: Optional[bool] = None) -> bool:
    """True when ANSI styling should be emitted (interactive TTY, not NO_COLOR)."""
    if explicit is not None:
        return bool(explicit)
    if os.environ.get("NO_COLOR"):
        return False
    return bool(_ANSI and sys.stdout.isatty())


def _c(code: str, text: str, *, color: bool) -> str:
    if not color or not text:
        return text
    return f"\x1b[{code}m{text}\x1b[0m"


def _visible_len(text: str) -> int:
    return len(_ANSI_RE.sub("", text))


def _ljust(text: str, width: int) -> str:
    pad = width - _visible_len(text)
    return text + (" " * pad) if pad > 0 else text


def _terminal_size() -> tuple:
    size = shutil.get_terminal_size(fallback=(80, 24))
    return max(20, size.columns), max(8, size.lines)


def _fit(text: str, columns: int) -> str:
    """One display line, never wider than *columns* visible characters (ANSI-aware)."""
    if columns <= 1 or _visible_len(text) <= columns:
        return text
    limit = max(0, columns - 1)
    out: List[str] = []
    visible = 0
    has_ansi = False
    pos = 0
    for match in _ANSI_RE.finditer(text):
        chunk = text[pos:match.start()]
        if chunk:
            take = min(len(chunk), limit - visible)
            if take > 0:
                out.append(chunk[:take])
                visible += take
            if visible >= limit:
                break
        out.append(match.group(0))
        has_ansi = True
        pos = match.end()
    if visible < limit and pos < len(text):
        chunk = text[pos:]
        out.append(chunk[:limit - visible])
    result = "".join(out) + "\u2026"
    if has_ansi:
        result += "\x1b[0m"
    return result


def _render_lines(env: Dict[str, str], *, include_endpoint: bool = True,
                  include_log: bool = True,
                  columns: Optional[int] = None,
                  color: bool = False) -> List[str]:
    env = dict(env)
    info = _endpoint_info(env)
    state = control.state()
    url = info["url"]
    token = info["token"]
    node = info["node"] or env.get("MESH_USER") or "?"
    lines: List[str] = []

    lbl = lambda s: _c("36", s, color=color)
    dim = lambda s: _c("90", s, color=color)
    keycap = lambda s: _c("1;97", s, color=color)

    lines.append(_c("1;36", "Remote Harness MCP  ·  rhm", color=color))
    lines.append(dim("═" * 72 if color else "=" * 72))

    is_online = node_online(info, state)
    is_paused = control.paused()
    if is_paused:
        status_badge = _c("1;93", "PAUSED  ", color=color)
    elif is_online:
        status_badge = _c("1;92", "● ONLINE", color=color) if color else "ONLINE  "
    else:
        status_badge = _c("1;91", "● OFFLINE", color=color) if color else "OFFLINE "
    calls_today = usage.summary(days=1).get("events", 0)
    lines.append(
        "%s %s  %s %s  %s %s"
        % (
            lbl("Status:"),
            status_badge,
            lbl("Node:"),
            _c("1;97", "%-18s" % node, color=color),
            lbl("Usage today:"),
            _c("97", "%s calls" % calls_today, color=color),
        )
    )

    if info["mode"] == "standalone":
        funnel = funnel_info()
        if funnel.get("host"):
            if not funnel.get("installed"):
                lines.append("%s %s  %s" % (lbl("Funnel:"), _c("93", "OFF", color=color), dim("·  Tailscale client not installed")))
            elif funnel.get("state") != "Running":
                lines.append(
                    "%s %s  %s"
                    % (
                        lbl("Funnel:"),
                        _c("93", "OFF", color=color),
                        dim("·  Tailscale: %s  (t - start)" % (funnel.get("state") or "not connected")),
                    )
                )
            elif not funnel.get("funnel_on"):
                lines.append(
                    "%s %s  %s"
                    % (
                        lbl("Funnel:"),
                        _c("93", "https://%s" % funnel["host"], color=color),
                        dim("·  serve config missing  (t - apply)"),
                    )
                )
            else:
                lines.append(
                    "%s %s  %s"
                    % (lbl("Funnel:"), _c("92", "https://%s" % funnel["host"], color=color), _c("92", "(on)", color=color))
                )

    mode = state["access_mode"]
    labels = control.ACCESS_LABELS
    order = control.ACCESS_MODES
    parts = []
    for m in order:
        if m == mode:
            pill_color = "1;93" if m == "full" else "1;96"
            parts.append(_c(pill_color, "[ %s ]" % labels[m], color=color))
        else:
            parts.append(dim("  %s  " % labels[m]))
    pretty = "   ".join(parts)
    lines.append("%s  %s  %s  %s    %s" % (lbl("Mode:"), dim("<"), pretty, dim(">"), dim("(Tab / Left / Right)")))

    home = state["workspace"] or os.getcwd()
    home_button_plain = "  [d] edit"
    if columns:
        room = max(8, columns - len("Home:  ") - len(home_button_plain))
        home = _fit(home, room)
    home_button = "  %s %s" % (keycap("[d]"), dim("edit")) if color else home_button_plain
    lines.append("%s  %s%s" % (lbl("Home:"), _c("97", home, color=color), home_button))

    isolated = sandbox.status()
    if isolated["enabled"]:
        lines.append(
            "%s %s  %s"
            % (
                lbl("Isolation:"),
                _c("1;92", "ON", color=color),
                dim("·  %s  ·  %s  ·  network=%s  ·  %s" % (
                    isolated["workspace"],
                    isolated["container"],
                    "on" if isolated.get("network") else "off",
                    isolated.get("secure_runtime") or "docker-default",
                )),
            )
        )
    else:
        lines.append("%s %s  %s" % (lbl("Isolation:"), dim("OFF"), dim("(i strict · I with network — Docker/Podman)")))

    lock = state.get("remote_control") or {}
    if lock.get("enabled", True):
        lines.append("%s %s  %s" % (lbl("Remote control:"), _c("92", "ON", color=color), dim("(cabinet/MCP may change switches; c — off)")))
    else:
        lines.append("%s %s  %s" % (lbl("Remote control:"), _c("93", "OFF", color=color), dim("(c — on; only this console can re-enable)")))

    if goal.enabled():
        lines.append(goal.summary_line())
    try:
        summary = schedule_module.summary()
    except Exception:
        summary = {}
    if summary.get("active") or summary.get("pending_continuations"):
        lines.append(
            "%s %s"
            % (
                lbl("Schedules:"),
                _c("93", "%d active · %d fired unacknowledged%s" % (
                    summary.get("active", 0),
                    summary.get("pending_continuations", 0),
                    (" · next %s" % summary["next_due"]) if summary.get("next_due") else "",
                ), color=color) + "  " + dim("(rhm schedule)"),
            )
        )
    if _NOTICE:
        low = _NOTICE.lower()
        if "error" in low or "failed" in low:
            note_col = "1;91"
        elif "restarting" in low:
            note_col = "1;93"
        else:
            note_col = "1;92"
        lines.append("%s  %s" % (lbl("Note:"), _c(note_col, _NOTICE, color=color)))

    lines.append("")
    if include_endpoint:
        if url:
            lines.append(lbl("MCP endpoint:"))
            lines.append(_c("96", url, color=color))
            if token:
                lines.append("%s %s" % (lbl("Token:"), _c("33", token, color=color)))
            qr = qr_lines(url)
            if qr:
                lines.append("")
                lines.extend(qr)
        else:
            lines.append(info["hint"] or "MCP endpoint: not configured")
            if info["mode"] == "tunnel" and env.get("MESH_USER"):
                lines.append("Run the installer again, or POST /v1/devices/%s/rotate with the device token."
                             % env.get("MESH_USER"))
    lines.append("")
    if include_log:
        lines.append(lbl("Agent log (%s):" % agent_log_path()))
        lines.extend("  " + line for line in tail(agent_log_path(), 10))
        lines.append("")
    lines.append(dim("─" * 72 if color else "-" * 72))
    if color:
        lines.append(
            "%s %s   %s %s   %s %s   %s %s   %s %s   %s %s"
            % (
                _c("1;91", "q", color=True), dim("stop/quit"),
                keycap("?"), dim("help"),
                keycap("e"), dim("QR/endpoint"),
                keycap("o"), dim("log"),
                keycap("t"), dim("funnel"),
                _c("1;93", "r", color=True), dim("restart"),
            )
        )
    else:
        lines.append("q stop/quit   ? help   e QR/endpoint   o log   t funnel   r restart")
    if columns:
        lines = [_fit(line, columns) for line in lines]
    return lines


def render(env: Dict[str, str]) -> str:
    """Full menu text: ``--once`` and scripts get everything, plain text."""
    return "\n".join(_render_lines(env, color=False))


def _frame(env: Dict[str, str], columns: int, rows: int, *, color: Optional[bool] = None) -> str:
    """The interactive frame, fitted to the window, keeping QR visible on main screen."""
    use_color = _use_color(color)
    env = dict(env)
    info = _endpoint_info(env)
    url = info["url"]
    token = info["token"]
    qr = qr_lines(url) if url else []
    qr_width = max((_visible_len(line) for line in qr), default=0)

    # Reserve width for the QR column up front so long paths or notices never push QR off-screen.
    can_side_by_side = bool(qr and columns >= qr_width + 44)
    left_budget = (columns - qr_width - 3) if can_side_by_side else columns

    base = _render_lines(env, include_endpoint=False, include_log=False,
                         columns=left_budget if can_side_by_side else columns,
                         color=use_color)
    lines_ok = len(base) >= 2
    footer = base[-2:] if lines_ok else list(base)
    body = base[:-2] if lines_ok else []

    # Re-fit footer to full terminal width (not shrunk to left_budget).
    if can_side_by_side and lines_ok:
        full_footer = _render_lines(env, include_endpoint=False, include_log=False,
                                    columns=columns, color=use_color)[-2:]
        footer = full_footer

    lbl = lambda s: _c("36", s, color=use_color)
    dim = lambda s: _c("90", s, color=use_color)
    endpoint = ["", lbl("MCP endpoint:")]
    if url:
        endpoint.append(_fit(_c("96", url, color=use_color), columns))
    else:
        endpoint.append(_fit(info["hint"] or "not configured", columns))
    if token:
        endpoint.append("%s %s" % (lbl("Token:"), _fit(_c("33", token, color=use_color), max(8, columns - 7))))

    def assemble(composed: List[str]) -> str:
        if len(composed) > rows:
            footer_keep = composed[-2:] if len(composed) >= 2 else composed
            room = max(0, rows - len(footer_keep) - 1)
            composed = composed[:room] + [
                dim("\u2026 window is %dx%d: resize it, or run `rhm status`" % (columns, rows))
            ] + footer_keep
        return "\n".join(_fit(line, columns) for line in composed)

    if can_side_by_side and rows >= max(len(body), len(qr)) + len(endpoint) + len(footer):
        left_width = min(left_budget, max((_visible_len(line) for line in body), default=0))
        merged = []
        for index in range(max(len(body), len(qr))):
            left = _fit(body[index], left_width) if index < len(body) else ""
            right = qr[index] if index < len(qr) else ""
            merged.append(_ljust(left, left_width) + "   " + right)
        return assemble(merged + endpoint + footer)

    if qr and columns >= qr_width and rows >= len(body) + len(endpoint) + len(qr) + len(footer) + 1:
        return assemble(body + endpoint + [""] + qr + footer)

    if qr:
        endpoint.append(dim("QR: press e (window is too small to show it here)"))
    return assemble(body + endpoint + footer)


def _win_console() -> bool:
    """True when this stdout is a Win32 console buffer we can repaint directly."""
    if os.name != "nt" or _CONSOLE_SCREEN_BUFFER_INFO is None:
        return False
    try:
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-11)
        info = _CONSOLE_SCREEN_BUFFER_INFO()
        return bool(kernel32.GetConsoleScreenBufferInfo(handle, ctypes.byref(info)))
    except Exception:
        return False


def _paint_win(body: str) -> bool:
    """Repaint through the console API: no ANSI, no reliance on `cls`.

    Windows 10 consoles only honour ANSI when VT processing is enabled, and some
    launchers hand the process a handle where ``cls``/``\\x1b[2J`` does nothing.
    Clearing the buffer and homing the cursor here works on plain conhost too.
    """
    try:
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-11)
        info = _CONSOLE_SCREEN_BUFFER_INFO()
        if not kernel32.GetConsoleScreenBufferInfo(handle, ctypes.byref(info)):
            return False
        cells = info.dwSize.X * info.dwSize.Y
        written = wintypes.DWORD()
        origin = _COORD(0, 0)
        kernel32.FillConsoleOutputCharacterW(
            handle, ctypes.c_wchar(" "), cells, origin, ctypes.byref(written))
        kernel32.FillConsoleOutputAttribute(
            handle, info.wAttributes, cells, origin, ctypes.byref(written))
        kernel32.SetConsoleCursorPosition(handle, origin)
        sys.stdout.write(body)
        sys.stdout.flush()
        return True
    except Exception:
        return False


def _paint(body: str) -> None:
    """Show *body* as the whole screen, whatever this terminal supports."""
    global _WIN_CONSOLE
    if os.name == "nt":
        if _WIN_CONSOLE is None:
            _WIN_CONSOLE = _win_console()
        if _WIN_CONSOLE and _paint_win(body):
            return
    if _ANSI:
        sys.stdout.write("\x1b[H" + body + "\x1b[J")
    else:
        os.system("cls" if os.name == "nt" else "clear")
        sys.stdout.write(body)
    sys.stdout.flush()


def draw(env: Dict[str, str], force: bool = False) -> None:
    global _LAST_FRAME
    columns, rows = _terminal_size()
    body = _frame(env, columns, rows)
    if not force and body == _LAST_FRAME:
        return          # identical frame: repainting it only risks duplication
    _LAST_FRAME = body
    _paint(body)


def _show_endpoint(keys: "Keys", env: Dict[str, str]) -> None:
    """Endpoint, token and QR on a screen of their own; any key returns."""
    columns, rows = _terminal_size()
    info = _endpoint_info(dict(env))
    url = info["url"]
    token = info["token"]
    lines = ["MCP endpoint:", ""]
    if url:
        lines.append(url)
        if token:
            lines.append("Token: %s" % token)
        qr = qr_lines(url)
        if qr and max(len(row) for row in qr) <= columns and len(lines) + len(qr) + 3 <= rows:
            lines += [""] + qr
        elif qr:
            lines += ["", "(window too small for the QR code)"]
    else:
        lines.append(info["hint"] or "not configured")
    lines += ["", "press any key to return"]
    body = "\n".join(_fit(line, columns) for line in lines[:rows])
    global _LAST_FRAME
    _LAST_FRAME = None
    _paint(body)
    while not keys.read(0.5):
        pass


def _show_help(keys: "Keys", env: Dict[str, str]) -> None:
    """One screen with every key; any key returns. Keeps the frame short."""
    columns, rows = _terminal_size()
    lines = [
        "keys",
        "",
        "  Tab / Left / Right   access mode (read-only / full)",
        "  d                    working directory",
        "  i                    isolation on/off (strict)",
        "  I                    isolation with network",
        "  c                    remote control on/off",
        "  p                    pause or resume calls",
        "  e                    MCP endpoint and QR code",
        "  t                    Tailscale: start it and re-apply the public Funnel",
        "  r                    restart the node service (asks confirmation)",
        "  o                    open the agent log",
        "  q                    stop service and quit (asks confirmation)",
        "",
        "press any key to return",
    ]
    body = "\n".join(_fit(line, columns) for line in lines[:rows])
    global _LAST_FRAME
    _LAST_FRAME = None
    _paint(body)
    while not keys.read(0.5):
        pass


def _open_log() -> None:
    path = agent_log_path()
    if not os.path.exists(path):
        return
    try:
        if os.name == "nt":
            subprocess.Popen(["notepad.exe", path])
        else:
            subprocess.Popen(["less", "+G", path])
    except Exception:
        pass


def _choose_directory(keys: Keys) -> Optional[str]:
    keys.restore()
    try:
        value = input("\nNew working directory (empty to cancel): ").strip()
    finally:
        keys.resume()
    if not value:
        return None
    result = node_settings.apply({"action": "cd", "path": value}, actor="tui")
    if result.get("error"):
        return "ERROR: %s" % result["error"]
    return str(result.get("message") or "working directory changed")


def _confirm(keys: Keys, prompt: str) -> bool:
    """Ask an explicit yes/no confirmation in the console (accepts y/yes/д/да)."""
    keys.restore()
    try:
        answer = input(f"\n{prompt} [y/N] ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        return False
    finally:
        keys.resume()
    return answer in ("y", "yes", "д", "да")


def _set_notice(message: str) -> None:
    global _NOTICE, _NOTICE_AT
    _NOTICE = message
    _NOTICE_AT = time.monotonic() if message else 0.0


def run_menu() -> int:
    global _NOTICE, _NOTICE_AT
    env = read_agent_env()
    with Keys() as keys:
        draw(env, force=True)
        while True:
            key = keys.read(1.0)
            if key:
                _set_notice("")
            elif _NOTICE and _NOTICE_AT and (time.monotonic() - _NOTICE_AT) >= _NOTICE_TTL_SEC:
                _set_notice("")
            if key == "q":
                if _confirm(keys, "Stop node service and quit?"):
                    _set_notice("stopping service...")
                    draw(env, force=True)
                    ok, message = stop_service()
                    sys.stdout.write("\n" + (("stop: " if ok else "stop failed: ") + message) + "\n")
                    sys.stdout.flush()
                    break
                _set_notice("stop cancelled")
                draw(env, force=True)
                continue
            # Every mutation below goes through core.settings.apply, the same
            # entry point as `rhm` subcommands and the MCP/cabinet tool - so the
            # three surfaces validate identically and write the same audit line.
            if key in ("tab", "right"):
                node_settings.apply(
                    {"action": "mode", "mode": control.next_access_mode()}, actor="tui")
            elif key == "left":
                current = control.access_mode()
                index = (control.ACCESS_MODES.index(current) - 1) % len(control.ACCESS_MODES)
                node_settings.apply(
                    {"action": "mode", "mode": control.ACCESS_MODES[index]}, actor="tui")
            elif key == "d":
                chosen = _choose_directory(keys)
                if chosen and chosen.startswith("ERROR"):
                    _NOTICE = chosen
            elif key == "i":
                if sandbox.status()["enabled"]:
                    result = node_settings.apply({"action": "sandbox", "enabled": False},
                                                 actor="tui")
                else:
                    target = control.workspace() or os.getcwd()
                    result = node_settings.apply(
                        {"action": "sandbox", "enabled": True, "workspace": target}, actor="tui")
                _NOTICE = str(result.get("message") or result.get("error") or "")
            elif key == "I":
                if sandbox.status()["enabled"]:
                    result = node_settings.apply({"action": "sandbox", "enabled": False},
                                                 actor="tui")
                else:
                    target = control.workspace() or os.getcwd()
                    keys.restore()
                    try:
                        answer = input(
                            "\nIsolation WITH NETWORK lets the container reach the host/LAN. "
                            "Use it only to install packages. Continue? [y/N] "
                        ).strip().lower()
                    finally:
                        keys.resume()
                    if answer not in ("y", "yes"):
                        result = {"message": "network isolation cancelled"}
                    else:
                        result = node_settings.apply(
                            {"action": "sandbox", "enabled": True, "workspace": target,
                             "network": True}, actor="tui")
                _NOTICE = str(result.get("message") or result.get("error") or "")
            elif key in ("c", "C"):
                enabled = not bool(control.remote_control_state().get("enabled", True))
                result = node_settings.apply(
                    {"action": "remote_control", "enabled": enabled}, actor="tui")
                _NOTICE = str(result.get("message") or result.get("error") or "")
            elif key == "p":
                action = "resume" if control.paused() else "pause"
                result = node_settings.apply({"action": action}, actor="tui")
                _NOTICE = str(result.get("message") or result.get("error") or "")
            elif key == "t":
                ok, message = start_funnel()
                _NOTICE = ("funnel: " if ok else "funnel failed: ") + message
            elif key in ("r", "R"):
                if _confirm(keys, "Restart node service?"):
                    _set_notice("restarting service...")
                    draw(env, force=True)
                    ok, message = restart_service()
                    _set_notice(("restart: " if ok else "restart failed: ") + message)
                else:
                    _set_notice("restart cancelled")
            elif key == "o":
                _open_log()
            elif key == "e":
                _show_endpoint(keys, env)
            elif key == "?":
                _show_help(keys, env)
            # Input prompts and external viewers leave their own text on screen,
            # so those keys force a repaint even when the frame is unchanged.
            draw(env, force=key in ("d", "I", "o", "e", "?", "t", "r", "R"))
    sys.stdout.write("\n")
    return 0


COMMANDS = ("status", "mode", "cd", "isolation", "remote-control", "pause", "resume",
            "goal", "schedule", "funnel", "restart", "stop")

_TRUE = ("on", "true", "1", "yes")
_FALSE = ("off", "false", "0", "no")


def _status_text() -> str:
    data = snapshot()
    isolation = data.get("isolation") or {}
    lock = data.get("remote_control") or {}
    lines = [
        "mode:        %s" % data.get("mode"),
        "workspace:   %s" % data.get("workspace"),
        "paused:      %s" % ("yes" if control.paused() else "no"),
        "isolation:   %s" % ("ON at %s" % isolation.get("workspace")
                             if isolation.get("enabled") else "off"),
        "remote:      %s" % ("on" if lock.get("enabled", True) else "off"),
        "schedules:   %s" % _schedule_line(),
        "online:      %s" % ("yes" if data.get("online") else "no"),
    ]
    funnel = data.get("funnel") or {}
    if funnel.get("host"):
        lines.append("funnel:      %s"
                     % (("https://" + funnel["host"]) if funnel.get("funnel_on")
                        else "off (tailscale: %s)" % (funnel.get("state") or "not installed")))
    return "\n".join(lines)


def _schedule_line() -> str:
    try:
        data = schedule_module.summary()
    except Exception:
        return "?"
    if not data.get("active") and not data.get("pending_continuations"):
        return "none"
    text = "%d active" % data.get("active", 0)
    if data.get("next_due_in_sec") is not None:
        text += ", next in %ds" % data["next_due_in_sec"]
    if data.get("pending_continuations"):
        text += ", %d fired (unacknowledged)" % data["pending_continuations"]
    return text


def _run_schedule(value: str, schedule_id: str, as_json: bool) -> int:
    """``rhm schedule`` list; ``cancel <id>`` / ``ack [id]`` for the operator."""
    word = value.strip().lower()
    if word in ("", "list", "show"):
        data = schedule_module.list_all()
        data["summary"] = schedule_module.summary()
    elif word == "cancel":
        if not schedule_id:
            print("rhm: schedule cancel needs an id (see `rhm schedule`)", file=sys.stderr)
            return 2
        if not schedule_module.cancel(schedule_id):
            print("rhm: no active timer with id %s" % schedule_id, file=sys.stderr)
            return 2
        data = schedule_module.list_all()
    elif word in ("ack", "clear"):
        schedule_module.ack(schedule_id)
        data = schedule_module.list_all()
    else:
        print("rhm: schedule needs list, cancel <id> or ack [id]", file=sys.stderr)
        return 2
    if as_json:
        print(json.dumps(data, ensure_ascii=False, default=str))
        return 0
    summary = schedule_module.summary()
    print("schedules: %d active, %d fired unacknowledged%s"
          % (summary["active"], summary["pending_continuations"],
             (", next at " + summary["next_due"]) if summary.get("next_due") else ""))
    for item in data.get("items") or []:
        print("  [%s] %-28s %-5s next=%s%s"
              % (item.get("id"), item.get("label"), item.get("status"),
                 item.get("next_due_iso") or "-",
                 (" cmd=" + str(item.get("command"))[:50]) if item.get("command") else ""))
    for item in data.get("continuations") or []:
        print("  FIRED %s (%s): %s%s"
              % (item.get("label"), item.get("fired_at_iso"),
                 item.get("result") or "",
                 (" job=" + item["job_id"]) if item.get("job_id") else ""))
    return 0


def _run_command(args: Any) -> int:
    """One-shot subcommands; the same mutations as the menu, over the same service."""
    command = str(args.command or "")
    value = str(args.value or "").strip()

    if command == "status":
        if args.json:
            print(json.dumps(snapshot(), ensure_ascii=False, default=str))
        else:
            print(_status_text())
        return 0

    if command == "funnel":
        # A Funnel node is public only while Tailscale is Running and the serve
        # config exists; `rhm funnel` says which of the two is missing and
        # `rhm funnel up` runs the same two commands the menu key does.
        if value.lower() in ("up", "start", "repair", "fix"):
            ok, message = start_funnel()
            if args.json:
                print(json.dumps({"ok": ok, "message": message}, ensure_ascii=False))
            else:
                print(("funnel: " if ok else "rhm: funnel failed: ") + message)
            return 0 if ok else 2
        status = funnel_info()
        if args.json:
            print(json.dumps(status, ensure_ascii=False, default=str))
            return 0
        print("tailscale: %s" % ("installed" if status["installed"] else "not installed"))
        print("backend:   %s" % (status["state"] or "unknown"))
        print("funnel:    %s" % ("on" if status["funnel_on"] else "off"))
        if status["host"]:
            print("address:   https://%s" % status["host"])
            print("loops to:  127.0.0.1:%d" % status["port"])
        return 0

    if command == "restart":
        ok, message = restart_service()
        if args.json:
            print(json.dumps({"ok": ok, "message": message}, ensure_ascii=False))
        else:
            print(("restart: " if ok else "rhm: restart failed: ") + message)
        return 0 if ok else 2

    if command == "stop":
        ok, message = stop_service()
        if args.json:
            print(json.dumps({"ok": ok, "message": message}, ensure_ascii=False))
        else:
            print(("stop: " if ok else "rhm: stop failed: ") + message)
        return 0 if ok else 2

    if command == "goal":
        return _run_goal(value, str(getattr(args, "text", "") or "").strip(), args.json)

    if command == "schedule":
        return _run_schedule(value, str(getattr(args, "text", "") or "").strip(), args.json)

    payload: Dict[str, Any]
    if command == "mode":
        if value == "approval":
            # Legacy name from scripts and trays: the node no longer prompts, so
            # it means full access instead of failing the command.
            value = "full"
        if value not in control.ACCESS_MODES:
            print("rhm: mode must be one of %s" % ", ".join(control.ACCESS_MODES),
                  file=sys.stderr)
            return 2
        payload = {"action": "mode", "mode": value}
    elif command == "cd":
        if not value:
            print("rhm: cd needs a directory", file=sys.stderr)
            return 2
        payload = {"action": "cd", "path": value}
    elif command == "isolation":
        lowered = value.lower()
        if lowered not in _TRUE + _FALSE:
            print("rhm: isolation needs on or off", file=sys.stderr)
            return 2
        payload = {"action": "sandbox", "enabled": lowered in _TRUE}
    elif command == "remote-control":
        lowered = value.lower()
        if lowered not in _TRUE + _FALSE:
            print("rhm: remote-control needs on or off", file=sys.stderr)
            return 2
        payload = {"action": "remote_control", "enabled": lowered in _TRUE}
    else:                                   # pause / resume
        payload = {"action": command}

    result = node_settings.apply(payload, actor="cli")
    if args.json:
        print(json.dumps(result, ensure_ascii=False, default=str))
    else:
        if result.get("error"):
            print("rhm: %s" % result["error"], file=sys.stderr)
        else:
            print(result.get("message") or "ok")
    return 0 if not result.get("error") else 2


def _run_goal(value: str, text: str, as_json: bool) -> int:
    """``rhm goal`` show; ``rhm goal <text>`` set; ``done``/``blocked``/``clear``."""
    word = value.strip().lower()
    if not goal.enabled():
        if word in ("clear", "reset", "forget"):
            goal.clear(actor="cli")
            print("goal cleared (the feature is disabled)")
            return 0
        print("rhm: goal is disabled: one objective would be shared by every chat. "
              "Use `rhm goal clear` to delete a stored one, or set MESH_GOAL=1.",
              file=sys.stderr)
        return 2
    try:
        if not value:
            data = goal.get()
        elif word in ("set", "add", "start"):
            if not text:
                print("rhm: goal set needs the objective text", file=sys.stderr)
                return 2
            data = goal.set_goal(text, actor="cli")
        elif word in ("done", "complete", "finish"):
            data = goal.finish("done", actor="cli", note=text)
        elif word == "blocked":
            data = goal.finish("blocked", actor="cli", note=text)
        elif word in ("clear", "reset", "forget"):
            data = goal.clear(actor="cli")
        else:
            # Convenience: `rhm goal fix the build` sets the text directly.
            data = goal.set_goal(" ".join(part for part in (value, text) if part), actor="cli")
    except ValueError as exc:
        print("rhm: %s" % exc, file=sys.stderr)
        return 2
    if as_json:
        print(json.dumps(data, ensure_ascii=False, default=str))
    elif data.get("goal"):
        current = data["goal"]
        print("goal: %s" % current.get("text"))
        print("status: %s" % current.get("status"))
        if current.get("note"):
            print("note: %s" % current["note"])
    else:
        print(goal.summary_line())
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    parser = argparse.ArgumentParser(prog="rhm", description="Remote Harness MCP console menu")
    parser.add_argument("--json", action="store_true", help="print a snapshot as JSON and exit")
    parser.add_argument("--once", action="store_true", help="print the menu once and exit")
    parser.add_argument("--web", action="store_true", help="serve the local web settings page")
    parser.add_argument("command", nargs="?", default="", choices=[""] + list(COMMANDS),
                        help="one-shot settings command: %s" % ", ".join(COMMANDS))
    parser.add_argument("value", nargs="?", default="",
                        help="mode name, directory, on/off, or goal text for the command")
    parser.add_argument("text", nargs="?", default="",
                        help="goal: the objective (with `goal set`) or the closing note")
    args = parser.parse_args(argv)

    if args.web:
        from core import web_settings

        web_settings.serve()
        return 0
    if args.command:
        return _run_command(args)
    if args.json:
        print(json.dumps(snapshot(), ensure_ascii=False, default=str))
        return 0
    if args.once or not sys.stdin.isatty() or not sys.stdout.isatty():
        # No interactive screen (pipe, redirect, service): print once instead of
        # repainting into a stream that cannot be cleared.
        print(render(read_agent_env()))
        return 0
    try:
        return run_menu()
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
