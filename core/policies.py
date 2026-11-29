"""Safety path guards for write/edit tools."""

from __future__ import annotations

import os
from typing import Union


def _normalize_git_part(part: str) -> str:
    cleaned = part.lower()
    if os.name == "nt":
        # Strip NTFS alternate data streams (e.g. "config::$DATA") and trailing
        # dots/spaces, which Win32 silently ignores when resolving paths.
        if ":" in cleaned and not (len(cleaned) == 2 and cleaned[1] == ":"):
            cleaned = cleaned.split(":", 1)[0]
        cleaned = cleaned.rstrip(". ")
    return cleaned


def _has_protected_git_segments(path_str: str) -> bool:
    norm = os.path.normpath(path_str).replace("\\", "/")
    parts = [_normalize_git_part(p) for p in norm.split("/") if p and p != "."]
    for idx, part in enumerate(parts):
        if part == ".git" and idx + 1 < len(parts):
            nxt = parts[idx + 1]
            if nxt in ("hooks", "config"):
                return True
    return False


def is_protected_git_path(path: Union[str, os.PathLike[str]]) -> bool:
    """Return True if *path* targets ``.git/hooks/*`` or ``.git/config``.

    Accounts for lexical path normalization (``..``, mixed separators),
    case-insensitivity (including Windows NTFS ADS/trailing dots), and
    symlink resolution via ``os.path.realpath``.
    """
    if not path:
        return False
    try:
        raw = os.fspath(path)
    except TypeError:
        return False
    if not isinstance(raw, str) or not raw.strip():
        return False

    candidates = [raw]
    try:
        candidates.append(os.path.abspath(raw))
    except OSError:
        pass
    try:
        candidates.append(os.path.realpath(raw))
    except OSError:
        pass

    return any(_has_protected_git_segments(candidate) for candidate in candidates)
