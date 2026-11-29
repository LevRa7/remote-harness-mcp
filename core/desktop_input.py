"""Native desktop mouse and keyboard input automation (Windows SendInput)."""

from __future__ import annotations

import ctypes
import json
import os
import subprocess
import time

if os.name == "nt":
    from ctypes import wintypes
else:  # pragma: no cover - non-Windows hosts
    wintypes = None  # type: ignore[assignment]
from typing import Any, Dict, List, Optional, Sequence, Tuple

DESKTOP_INPUT_ACTIONS: Tuple[str, ...] = (
    "get_cursor",
    "get_tree",
    "move",
    "click",
    "drag",
    "scroll",
    "type_text",
    "key_press",
    "wait",
    "sequence",
)

MAX_SEQUENCE_STEPS = 25
MAX_WAIT_MS = 15000

MOUSE_BUTTONS: Tuple[str, ...] = ("left", "right", "middle")

# Virtual-key codes for common keys and modifiers
VK_MAP: Dict[str, int] = {
    "backspace": 0x08,
    "tab": 0x09,
    "enter": 0x0D,
    "return": 0x0D,
    "shift": 0x10,
    "ctrl": 0x11,
    "control": 0x11,
    "alt": 0x12,
    "menu": 0x12,
    "pause": 0x13,
    "capslock": 0x14,
    "esc": 0x1B,
    "escape": 0x1B,
    "space": 0x20,
    "pageup": 0x21,
    "pgup": 0x21,
    "pagedown": 0x22,
    "pgdn": 0x22,
    "end": 0x23,
    "home": 0x24,
    "left": 0x25,
    "up": 0x26,
    "right": 0x27,
    "down": 0x28,
    "printscreen": 0x2C,
    "prtsc": 0x2C,
    "insert": 0x2D,
    "ins": 0x2D,
    "delete": 0x2E,
    "del": 0x2E,
    "win": 0x5B,
    "lwin": 0x5B,
    "rwin": 0x5C,
    "apps": 0x5D,
    "f1": 0x70,
    "f2": 0x71,
    "f3": 0x72,
    "f4": 0x73,
    "f5": 0x74,
    "f6": 0x75,
    "f7": 0x76,
    "f8": 0x77,
    "f9": 0x78,
    "f10": 0x79,
    "f11": 0x7A,
    "f12": 0x7B,
    "numlock": 0x90,
    "scrolllock": 0x91,
    "lshift": 0xA0,
    "rshift": 0xA1,
    "lctrl": 0xA2,
    "rctrl": 0xA3,
    "lalt": 0xA4,
    "ralt": 0xA5,
    ";": 0xBA,
    "=": 0xBB,
    ",": 0xBC,
    "-": 0xBD,
    ".": 0xBE,
    "/": 0xBF,
    "`": 0xC0,
    "[": 0xDB,
    "\\": 0xDC,
    "]": 0xDD,
    "'": 0xDE,
}

EXTENDED_VKS = frozenset({
    0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28,
    0x2C, 0x2D, 0x2E, 0x5B, 0x5C, 0x5D, 0xA3, 0xA5,
})

INPUT_MOUSE = 0
INPUT_KEYBOARD = 1

MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_HWHEEL = 0x1000

KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004

SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79
WHEEL_DELTA = 120


if os.name == "nt":
    ULONG_PTR = wintypes.WPARAM

    class _MOUSEINPUT(ctypes.Structure):
        _fields_ = [
            ("dx", wintypes.LONG),
            ("dy", wintypes.LONG),
            ("mouseData", wintypes.DWORD),
            ("dwFlags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ULONG_PTR),
        ]

    class _KEYBDINPUT(ctypes.Structure):
        _fields_ = [
            ("wVk", wintypes.WORD),
            ("wScan", wintypes.WORD),
            ("dwFlags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ULONG_PTR),
        ]

    class _HARDWAREINPUT(ctypes.Structure):
        _fields_ = [
            ("uMsg", wintypes.DWORD),
            ("wParamL", wintypes.WORD),
            ("wParamH", wintypes.WORD),
        ]

    class _INPUT_UNION(ctypes.Union):
        _fields_ = [
            ("mi", _MOUSEINPUT),
            ("ki", _KEYBDINPUT),
            ("hi", _HARDWAREINPUT),
        ]

    class _INPUT(ctypes.Structure):
        _fields_ = [
            ("type", wintypes.DWORD),
            ("union", _INPUT_UNION),
        ]
else:  # pragma: no cover - non-Windows placeholder types for unit tests
    _INPUT = None  # type: ignore[assignment]


def _ensure_dpi_aware(user32: Any) -> None:
    try:
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
        if hasattr(user32, "SetProcessDpiAwarenessContext"):
            user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
            return
    except Exception:
        pass
    try:
        if hasattr(user32, "SetProcessDPIAware"):
            user32.SetProcessDPIAware()
    except Exception:
        pass


def _virtual_screen_bounds(user32: Any) -> Tuple[int, int, int, int]:
    vx = int(user32.GetSystemMetrics(SM_XVIRTUALSCREEN))
    vy = int(user32.GetSystemMetrics(SM_YVIRTUALSCREEN))
    vw = int(user32.GetSystemMetrics(SM_CXVIRTUALSCREEN)) or 1
    vh = int(user32.GetSystemMetrics(SM_CYVIRTUALSCREEN)) or 1
    return vx, vy, vw, vh


def resolve_vk(name: str) -> Optional[int]:
    """Resolve a human-readable key name to a Windows virtual-key code."""
    token = str(name or "").strip().lower()
    if not token:
        return None
    if token in VK_MAP:
        return VK_MAP[token]
    if len(token) == 1:
        ch = token.upper()
        if ("A" <= ch <= "Z") or ("0" <= ch <= "9"):
            return ord(ch)
    return None


def _send_inputs(user32: Any, items: Sequence[Any]) -> int:
    if not items:
        return 0
    arr = (_INPUT * len(items))(*items)
    sent = int(user32.SendInput(len(items), arr, ctypes.sizeof(_INPUT)))
    if sent != len(items):
        raise OSError(f"SendInput sent {sent}/{len(items)} events (desktop may be locked or UAC active)")
    return sent


def _mouse_input(dx: int = 0, dy: int = 0, data: int = 0, flags: int = 0) -> Any:
    return _INPUT(
        type=INPUT_MOUSE,
        union=_INPUT_UNION(
            mi=_MOUSEINPUT(dx=dx, dy=dy, mouseData=data, dwFlags=flags, time=0, dwExtraInfo=0)
        ),
    )


def _key_input(vk: int = 0, scan: int = 0, flags: int = 0) -> Any:
    return _INPUT(
        type=INPUT_KEYBOARD,
        union=_INPUT_UNION(
            ki=_KEYBDINPUT(wVk=vk, wScan=scan, dwFlags=flags, time=0, dwExtraInfo=0)
        ),
    )


def _button_flags(button: str) -> Tuple[int, int]:
    b = (button or "left").strip().lower()
    if b == "right":
        return MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP
    if b == "middle":
        return MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP
    return MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP


def desktop_input_enabled() -> bool:
    """Return False when desktop input is explicitly disabled via MESH_ENABLE_DESKTOP_INPUT."""
    raw = os.environ.get("MESH_ENABLE_DESKTOP_INPUT")
    if raw is None or str(raw).strip() == "":
        return True
    return str(raw).strip().lower() not in ("0", "false", "no", "off")




_UIA_TREE_PS = r"""
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$OutputEncoding = [System.Text.Encoding]::UTF8
$WinFilter = $env:RHM_UIA_WIN
$QueryFilter = $env:RHM_UIA_QUERY
$MaxItems = [int]$env:RHM_UIA_MAX
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes
Add-Type -TypeDefinition 'using System; using System.Runtime.InteropServices; public static class RhmWin32 { [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow(); }'
$win = $null
if ($WinFilter) {
    $root = [System.Windows.Automation.AutomationElement]::RootElement
    $winCond = New-Object System.Windows.Automation.PropertyCondition(
        [System.Windows.Automation.AutomationElement]::ControlTypeProperty,
        [System.Windows.Automation.ControlType]::Window
    )
    $wins = $root.FindAll([System.Windows.Automation.TreeScope]::Children, $winCond)
    foreach ($w in $wins) {
        try {
            if ($w.Current.Name -and $w.Current.Name.IndexOf($WinFilter, [System.StringComparison]::OrdinalIgnoreCase) -ge 0) {
                $win = $w
                break
            }
        } catch {}
    }
}
if ($win -eq $null) {
    $hwnd = [RhmWin32]::GetForegroundWindow()
    if ($hwnd -ne [IntPtr]::Zero) {
        try { $win = [System.Windows.Automation.AutomationElement]::FromHandle($hwnd) } catch {}
    }
}
if ($win -eq $null) {
    $win = [System.Windows.Automation.AutomationElement]::FocusedElement
}
if ($win -eq $null) {
    @{ ok = $false; error = "no active window found" } | ConvertTo-Json -Compress
    exit 0
}
$cond = New-Object System.Windows.Automation.OrCondition(
    (New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::ControlTypeProperty, [System.Windows.Automation.ControlType]::Button)),
    (New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::ControlTypeProperty, [System.Windows.Automation.ControlType]::Edit)),
    (New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::ControlTypeProperty, [System.Windows.Automation.ControlType]::Hyperlink)),
    (New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::ControlTypeProperty, [System.Windows.Automation.ControlType]::TabItem)),
    (New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::ControlTypeProperty, [System.Windows.Automation.ControlType]::ComboBox)),
    (New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::ControlTypeProperty, [System.Windows.Automation.ControlType]::MenuItem))
)
$els = $win.FindAll([System.Windows.Automation.TreeScope]::Descendants, $cond)
$out = New-Object System.Collections.ArrayList
foreach ($el in $els) {
    try {
        $c = $el.Current
        if ($c.IsOffscreen) { continue }
        $r = $c.BoundingRectangle
        if ([double]::IsInfinity($r.Width) -or [double]::IsNaN($r.Width) -or $r.Width -le 2 -or $r.Height -le 2) { continue }
        $name = ([regex]::Replace($c.Name, "\s+", " ")).Trim()
        if (-not $name) { continue }
        if ($QueryFilter -and $name.IndexOf($QueryFilter, [System.StringComparison]::OrdinalIgnoreCase) -lt 0) { continue }
        [void]$out.Add([pscustomobject]@{
            t = $c.ControlType.ProgrammaticName.Replace("ControlType.", "")
            n = if ($name.Length -gt 90) { $name.Substring(0, 90) } else { $name }
            x = [int]($r.X + $r.Width / 2)
            y = [int]($r.Y + $r.Height / 2)
            w = [int]$r.Width
            h = [int]$r.Height
        })
        if ($out.Count -ge $MaxItems) { break }
    } catch {}
}
@{
    ok = $true
    window = $win.Current.Name
    count = $out.Count
    items = @($out)
} | ConvertTo-Json -Compress -Depth 4
"""


def _execute_get_tree(args: Dict[str, Any]) -> Dict[str, Any]:
    """Return interactive UI elements and center coordinates via Windows UI Automation."""
    import base64

    win_filter = str(args.get("window") or "").strip()
    query_filter = str(args.get("query") or "").strip()
    try:
        max_items = max(1, min(200, int(args.get("max_items") or 80)))
    except (TypeError, ValueError):
        max_items = 80

    t0 = time.perf_counter()
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    env = os.environ.copy()
    env["RHM_UIA_WIN"] = win_filter
    env["RHM_UIA_QUERY"] = query_filter
    env["RHM_UIA_MAX"] = str(max_items)
    encoded = base64.b64encode(_UIA_TREE_PS.encode("utf-16-le")).decode("ascii")
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
            capture_output=True,
            timeout=12,
            env=env,
            creationflags=creationflags,
        )
    except subprocess.TimeoutExpired:
        return {"error": "get_tree timed out after 12s"}
    except Exception as exc:
        return {"error": f"get_tree failed to launch PowerShell UIA: {exc}"}

    elapsed_ms = int((time.perf_counter() - t0) * 1000)
    raw_out = proc.stdout.decode("utf-8", errors="replace").strip()
    if proc.returncode != 0 or not raw_out:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        return {"error": f"get_tree failed (exit {proc.returncode}): {err or 'empty output'}"}
    try:
        payload = json.loads(raw_out)
    except Exception as exc:
        return {"error": f"get_tree returned invalid JSON: {exc}"}
    if not payload.get("ok"):
        return {"error": str(payload.get("error") or "get_tree failed")}
    items = payload.get("items")
    if isinstance(items, dict):
        items = [items]
    elif not isinstance(items, list):
        items = []
    return {
        "ok": True,
        "action": "get_tree",
        "window": str(payload.get("window") or ""),
        "count": len(items),
        "elapsed_ms": elapsed_ms,
        "items": items,
    }


def execute_desktop_input(args: Dict[str, Any], *, user32: Any = None) -> Dict[str, Any]:
    """Execute a desktop mouse/keyboard action on Windows interactive sessions."""
    if not desktop_input_enabled():
        return {
            "error": "desktop_input_disabled: desktop input is disabled on this node (MESH_ENABLE_DESKTOP_INPUT=0)."
        }
    action = str(args.get("action") or "").strip().lower()
    if not action and isinstance(args.get("steps"), list):
        action = "sequence"
    if action not in DESKTOP_INPUT_ACTIONS:
        return {"error": f"invalid action {action!r}; expected one of {', '.join(DESKTOP_INPUT_ACTIONS)}"}

    if action == "wait":
        try:
            ms = int(args.get("ms") if args.get("ms") is not None else 500)
        except (TypeError, ValueError):
            return {"error": "wait requires integer ms"}
        ms = max(0, min(MAX_WAIT_MS, ms))
        time.sleep(ms / 1000.0)
        return {"ok": True, "action": "wait", "ms": ms}

    if action == "sequence":
        steps = args.get("steps")
        if not isinstance(steps, list) or not steps:
            return {"error": "sequence requires a non-empty list of steps"}
        if len(steps) > MAX_SEQUENCE_STEPS:
            return {"error": f"sequence exceeds {MAX_SEQUENCE_STEPS} steps limit"}
        results: List[Dict[str, Any]] = []
        for idx, step in enumerate(steps):
            if not isinstance(step, dict):
                return {
                    "ok": False,
                    "action": "sequence",
                    "completed": idx,
                    "failed_step": idx,
                    "error": f"step {idx} must be an object",
                    "results": results,
                }
            if str(step.get("action") or "").strip().lower() == "sequence":
                return {
                    "ok": False,
                    "action": "sequence",
                    "completed": idx,
                    "failed_step": idx,
                    "error": "nested sequence actions are not allowed",
                    "results": results,
                }
            step_res = execute_desktop_input(step, user32=user32)
            results.append(step_res)
            if "error" in step_res or step_res.get("available") is False:
                return {
                    "ok": False,
                    "action": "sequence",
                    "completed": idx,
                    "failed_step": idx,
                    "error": step_res.get("error", "step failed"),
                    "results": results,
                }
        return {"ok": True, "action": "sequence", "completed": len(results), "results": results}

    if user32 is None:
        if os.name != "nt":
            return {
                "available": False,
                "error": "desktop_input is currently only supported on Windows interactive desktop sessions",
            }
        session_name = (os.environ.get("SESSIONNAME") or "").strip()
        if session_name.lower() == "services":
            return {
                "available": False,
                "session": session_name,
                "error": "node runs in Windows session 0 (SESSIONNAME=Services) with no interactive desktop",
            }
        user32 = ctypes.windll.user32

    if action == "get_tree":
        return _execute_get_tree(args)

    _ensure_dpi_aware(user32)
    bounds = _virtual_screen_bounds(user32)

    if action == "get_cursor":
        pt = wintypes.POINT()
        if not user32.GetCursorPos(ctypes.byref(pt)):
            return {"error": "GetCursorPos failed"}
        return {
            "ok": True,
            "action": "get_cursor",
            "x": int(pt.x),
            "y": int(pt.y),
            "virtual_screen": {"x": bounds[0], "y": bounds[1], "width": bounds[2], "height": bounds[3]},
        }

    if action == "move":
        if args.get("x") is None or args.get("y") is None:
            return {"error": "move requires integer x and y coordinates"}
        x, y = int(args["x"]), int(args["y"])
        if not user32.SetCursorPos(x, y):
            return {"error": f"SetCursorPos({x}, {y}) failed"}
        return {"ok": True, "action": "move", "x": x, "y": y}

    if action == "click":
        if args.get("x") is None or args.get("y") is None:
            return {"error": "click requires integer x and y coordinates"}
        x, y = int(args["x"]), int(args["y"])
        button = str(args.get("button") or "left").strip().lower()
        if button not in MOUSE_BUTTONS:
            return {"error": f"invalid button {button!r}; expected one of {', '.join(MOUSE_BUTTONS)}"}
        count = max(1, min(3, int(args.get("count") or 1)))
        down_flag, up_flag = _button_flags(button)
        if not user32.SetCursorPos(x, y):
            return {"error": f"SetCursorPos({x}, {y}) failed"}
        events: List[Any] = []
        for _ in range(count):
            events.append(_mouse_input(0, 0, 0, down_flag))
            events.append(_mouse_input(0, 0, 0, up_flag))
        _send_inputs(user32, events)
        return {"ok": True, "action": "click", "x": x, "y": y, "button": button, "count": count}

    if action == "drag":
        for req in ("x", "y", "to_x", "to_y"):
            if args.get(req) is None:
                return {"error": f"drag requires integer {req}"}
        x, y = int(args["x"]), int(args["y"])
        to_x, to_y = int(args["to_x"]), int(args["to_y"])
        button = str(args.get("button") or "left").strip().lower()
        if button not in MOUSE_BUTTONS:
            return {"error": f"invalid button {button!r}; expected one of {', '.join(MOUSE_BUTTONS)}"}
        down_flag, up_flag = _button_flags(button)
        if not user32.SetCursorPos(x, y):
            return {"error": f"SetCursorPos({x}, {y}) failed"}
        _send_inputs(user32, [_mouse_input(0, 0, 0, down_flag)])
        time.sleep(0.05)
        if not user32.SetCursorPos(to_x, to_y):
            _send_inputs(user32, [_mouse_input(0, 0, 0, up_flag)])
            return {"error": f"SetCursorPos({to_x}, {to_y}) failed"}
        _send_inputs(user32, [_mouse_input(0, 0, 0, up_flag)])
        return {"ok": True, "action": "drag", "x": x, "y": y, "to_x": to_x, "to_y": to_y, "button": button}

    if action == "scroll":
        delta_y = int(args.get("delta_y") or 0)
        delta_x = int(args.get("delta_x") or 0)
        if delta_y == 0 and delta_x == 0:
            return {"error": "scroll requires non-zero delta_y or delta_x"}
        if args.get("x") is not None and args.get("y") is not None:
            sx, sy = int(args["x"]), int(args["y"])
            if not user32.SetCursorPos(sx, sy):
                return {"error": f"SetCursorPos({sx}, {sy}) failed"}
        events = []
        if delta_y != 0:
            events.append(_mouse_input(0, 0, ctypes.c_uint32(delta_y * WHEEL_DELTA).value, MOUSEEVENTF_WHEEL))
        if delta_x != 0:
            events.append(_mouse_input(0, 0, ctypes.c_uint32(delta_x * WHEEL_DELTA).value, MOUSEEVENTF_HWHEEL))
        _send_inputs(user32, events)
        return {"ok": True, "action": "scroll", "delta_y": delta_y, "delta_x": delta_x}

    if action == "type_text":
        text = args.get("text")
        if not isinstance(text, str) or not text:
            return {"error": "type_text requires a non-empty text string"}
        if len(text) > 4096:
            return {"error": "text exceeds 4096 character limit"}
        normalized = text.replace("\r\n", "\n").replace("\r", "\n")
        events = []
        for idx, segment in enumerate(normalized.split("\n")):
            if segment:
                utf16 = segment.encode("utf-16-le")
                code_units = [int.from_bytes(utf16[i : i + 2], "little") for i in range(0, len(utf16), 2)]
                for unit in code_units:
                    events.append(_key_input(vk=0, scan=unit, flags=KEYEVENTF_UNICODE))
                    events.append(_key_input(vk=0, scan=unit, flags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP))
            if idx < normalized.count("\n"):
                events.append(_key_input(vk=0x0D, scan=0, flags=0))
                events.append(_key_input(vk=0x0D, scan=0, flags=KEYEVENTF_KEYUP))
        _send_inputs(user32, events)
        return {"ok": True, "action": "type_text", "chars": len(text)}

    if action == "key_press":
        raw_keys = args.get("keys")
        if isinstance(raw_keys, str):
            key_names = [k.strip() for k in raw_keys.split("+") if k.strip()]
        elif isinstance(raw_keys, list):
            key_names = [str(k).strip() for k in raw_keys if str(k).strip()]
        elif isinstance(args.get("key"), str) and args["key"].strip():
            key_names = [k.strip() for k in args["key"].split("+") if k.strip()]
        else:
            return {"error": "key_press requires key (e.g. 'enter') or keys (e.g. ['ctrl', 'c'])"}
        vks: List[int] = []
        for name in key_names:
            vk = resolve_vk(name)
            if vk is None:
                return {"error": f"unknown key name: {name!r}"}
            vks.append(vk)
        down_events = [
            _key_input(vk=vk, scan=0, flags=KEYEVENTF_EXTENDEDKEY if vk in EXTENDED_VKS else 0)
            for vk in vks
        ]
        up_events = [
            _key_input(
                vk=vk,
                scan=0,
                flags=KEYEVENTF_KEYUP | (KEYEVENTF_EXTENDEDKEY if vk in EXTENDED_VKS else 0),
            )
            for vk in reversed(vks)
        ]
        _send_inputs(user32, down_events + up_events)
        return {"ok": True, "action": "key_press", "keys": key_names}

    return {"error": f"unhandled action {action!r}"}
