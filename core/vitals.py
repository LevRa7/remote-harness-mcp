"""core/vitals.py - host vitals, delegated to the platform backends.

This module used to hold four platform branches of its own (``GetSystemTimes``
for Windows, ``/proc/meminfo`` for Linux, ``sysctl`` for macOS, ``shutil`` for the
disk).  That logic now lives with the rest of each platform's Win32/procfs code:

* Windows - :mod:`core.platforms.windows.telemetry` (kernel calls, no PowerShell);
* Linux   - :mod:`core.platforms.linux.telemetry` (``/proc``, no ``free``/``df``);
* Android - :mod:`core.platforms.android.telemetry` (``/proc`` + ``/sys``, so the
  battery block does not need the Termux:API app);
* macOS   - :class:`core.platforms.darwin.DarwinBackend`.

The public function keeps its name and its shape because ``core/mcp_tools.py``,
``core/server.py`` and ``core/device.py`` all import it, and because a caller
should not have to know which backend answered.
"""

from __future__ import annotations

import platform
from typing import Any, Dict, Optional

from core import platforms

#: The shape ``get_host_vitals`` guarantees even when every probe failed.
_EMPTY: Dict[str, Any] = {
    "hostname": "",
    "os": "",
    "cpu_load": {"1m": 0.0, "5m": 0.0, "15m": 0.0},
    "ram": {"total_mb": 0.0, "used_mb": 0.0, "free_mb": 0.0, "used_pct": 0.0},
    "disk": {"total_gb": 0.0, "used_gb": 0.0, "free_gb": 0.0, "used_pct": 0.0},
}


def _normalize_disk(disk: Dict[str, Any], os_name: str) -> Dict[str, Any]:
    """Normalize disk metrics so ``used = total - free`` (matching ``df`` on
    Linux ext4 with root-reserved blocks) and ensure ``mount`` is present."""
    normalized = dict(disk)
    try:
        total_gb = round(max(0.0, float(normalized.get("total_gb") or 0.0)), 1)
    except (TypeError, ValueError):
        total_gb = 0.0
    try:
        free_gb = round(max(0.0, float(normalized.get("free_gb") or 0.0)), 1)
    except (TypeError, ValueError):
        free_gb = 0.0
    if total_gb > 0.0:
        free_gb = min(free_gb, total_gb)
        used_gb = round(max(0.0, total_gb - free_gb), 1)
        used_pct = round(max(0.0, min(100.0, (used_gb / total_gb) * 100.0)), 1)
    else:
        used_gb = 0.0
        used_pct = 0.0
    normalized["total_gb"] = total_gb
    normalized["used_gb"] = used_gb
    normalized["free_gb"] = free_gb
    normalized["used_pct"] = used_pct
    if not normalized.get("mount"):
        normalized["mount"] = "C:\\" if str(os_name).lower() == "windows" else "/"
    return normalized


def get_host_vitals() -> Dict[str, Any]:
    """CPU load, RAM and disk of this host, in the shape every consumer expects.

    Nothing here raises: a backend that cannot answer leaves a zeroed block, and
    a caller can render that instead of failing a tool call.

    On a phone ``platform.system()`` is ``"Android"`` (Python 3.13+) even though
    ``/proc`` is right there; the backend registry decides by evidence, not by
    that string, which is why this function no longer has its own detection.
    """
    try:
        vitals = platforms.backend().vitals()
    except Exception:
        vitals = None
    if not isinstance(vitals, dict):
        vitals = {}
    result = {key: (dict(value) if isinstance(value, dict) else value)
              for key, value in _EMPTY.items()}
    for key, value in vitals.items():
        if value is not None:
            result[key] = value
    # Fill anything a backend left blank so the shape never varies.
    for section in ("cpu_load", "ram", "disk"):
        if not isinstance(result.get(section), dict):
            result[section] = dict(_EMPTY[section])
    if not result.get("hostname"):
        import socket

        try:
            result["hostname"] = socket.gethostname()
        except Exception:
            result["hostname"] = "unknown"
    if not result.get("os"):
        result["os"] = platform.system()
    result["disk"] = _normalize_disk(result["disk"], str(result.get("os") or ""))
    return result


__all__ = ["get_host_vitals"]
