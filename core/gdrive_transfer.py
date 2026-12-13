"""Autonomous Google Drive file transfer for remote-harness-mcp.

Uses Google OAuth 2.0 Device Flow (TVs and Limited Input devices) with the
non-sensitive ``https://www.googleapis.com/auth/drive.file`` scope:
- Zero dependency on any developer VPS or relay server.
- Works on Windows, Linux, macOS, headless servers, and Android/Termux.
- Stores tokens strictly in ``core.paths.config_dir()``
  (e.g. ``C:\\Users\\<user>\\.config\\remote-harness-mcp\\gdrive_token.json`` on
  Windows, ``~/.config/remote-harness-mcp/gdrive_token.json`` on POSIX) — never
  inside the project repository.
- Supports single-file uploads, batch/directory ZIP chunking for parallel
  subagents, immediate deletion (``action="delete"``), and background TTL
  cleanup of ephemeral transfers (``keep=False`` by default).
- Pure Python standard library (no pip dependencies required).
"""

from __future__ import annotations

import json
import mimetypes
import os
import re
import stat
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

try:
    from core import paths as _paths  # type: ignore
except Exception:
    _paths = None  # type: ignore

# ---------------------------------------------------------------------------
# OAuth 2.0 & Drive API constants
# ---------------------------------------------------------------------------
DEVICE_CODE_URL = "https://oauth2.googleapis.com/device/code"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
DRIVE_FILES_URL = "https://www.googleapis.com/drive/v3/files"
DRIVE_UPLOAD_URL = "https://www.googleapis.com/upload/drive/v3/files"

# Non-sensitive scope: grants access ONLY to files/folders created by this app.
DRIVE_FILE_SCOPE = "https://www.googleapis.com/auth/drive.file"

TRANSFER_FOLDER_NAME = "_remote_harness_transfer"
MULTIPART_THRESHOLD_BYTES = 5 * 1024 * 1024  # 5 MiB
RESUMABLE_CHUNK_BYTES = 4 * 1024 * 1024  # 4 MiB (must be a multiple of 256 KiB)
MAX_BATCH_CHUNKS = 32
AUTO_CLEANUP_INTERVAL_SEC = 1800  # Run opportunistic TTL cleanup at most once / 30 min
AUTO_CLEANUP_MAX_AGE_HOURS = 2.0

# Extensions already compressed — store without re-compressing for fast ZIP packing.
_ALREADY_COMPRESSED_EXTS = frozenset({
    ".jpg", ".jpeg", ".png", ".webp", ".gif", ".heic", ".avif",
    ".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v",
    ".mp3", ".m4a", ".aac", ".ogg", ".opus", ".flac",
    ".zip", ".gz", ".bz2", ".xz", ".7z", ".rar", ".zst", ".pdf",
})

# Never hardcode Google OAuth client secrets in public open-source code.
# Configure either:
#   - Stateless OAuth proxy: RHM_GDRIVE_OAUTH_PROXY_URL (or {"oauth_proxy_url": "..."} in gdrive_client.json)
#   - BYOK direct credentials: RHM_GDRIVE_CLIENT_ID / RHM_GDRIVE_CLIENT_SECRET or gdrive_client.json
DEFAULT_CLIENT_ID = ""
DEFAULT_CLIENT_SECRET = ""
# Optional public stateless OAuth proxy URL (e.g. Cloudflare Worker). Never a secret.
DEFAULT_OAUTH_PROXY_URL = "https://rhm-gdrive-oauth-proxy.levra772.workers.dev"


@dataclass(frozen=True)
class GDriveAuthConfig:
    mode: str  # "direct" or "proxy"
    client_id: str = ""
    client_secret: str = ""
    proxy_url: str = ""

    @property
    def device_code_url(self) -> str:
        if self.mode == "proxy":
            return f"{self.proxy_url}/device/code"
        return DEVICE_CODE_URL

    @property
    def token_url(self) -> str:
        if self.mode == "proxy":
            return f"{self.proxy_url}/token"
        return TOKEN_URL


def _normalize_proxy_url(raw: str) -> str:
    trimmed = raw.strip().rstrip("/")
    if not trimmed:
        raise GDriveConfigError("RHM_GDRIVE_OAUTH_PROXY_URL must not be empty.")
    lower = trimmed.lower()
    is_https = lower.startswith("https://")
    is_loopback = (
        lower.startswith("http://127.0.0.1:")
        or lower == "http://127.0.0.1"
        or lower.startswith("http://localhost:")
        or lower == "http://localhost"
        or lower.startswith("http://[::1]:")
        or lower == "http://[::1]"
    )
    if not is_https and not is_loopback:
        raise GDriveConfigError(
            "RHM_GDRIVE_OAUTH_PROXY_URL must use https:// "
            "(or http://127.0.0.1 / http://localhost for local testing)."
        )
    return trimmed

_LAST_AUTO_CLEANUP_AT = 0.0
_AUTO_CLEANUP_LOCK = threading.Lock()


class GDriveError(RuntimeError):
    """Base error for Google Drive transfer operations."""


class GDriveConfigError(GDriveError):
    """Raised when no OAuth client_id/client_secret is configured."""


# ---------------------------------------------------------------------------
# Cross-platform user storage (strictly outside the git repo)
# ---------------------------------------------------------------------------
def get_user_data_dir() -> Path:
    """Return the per-user config directory for remote-harness-mcp.

    Resolution order:
    1. ``$RHM_DATA_DIR`` (explicit override, mainly for tests)
    2. ``core.paths.config_dir()`` (respects ``$MESH_CONFIG_DIR``; defaults to
       ``~/.config/remote-harness-mcp`` across Windows, Linux, macOS, Termux)
    3. ``~/.remote-harness-mcp`` fallback when imported standalone outside ``core``
    """
    env_override = os.environ.get("RHM_DATA_DIR", "").strip()
    if env_override:
        base = Path(env_override).expanduser()
    elif _paths is not None:
        base = Path(_paths.config_dir())
    else:
        base = Path.home() / ".remote-harness-mcp"

    base.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        try:
            os.chmod(base, 0o700)
        except OSError:
            pass
    return base


def get_token_path(account: Optional[str] = None) -> Path:
    if account and str(account).strip():
        slug = re.sub(r"[^a-z0-9._-]", "_", str(account).strip().lower().replace("@", "_at_")).strip("._-")
        if slug:
            return get_user_data_dir() / f"gdrive_token_{slug}.json"
    return get_user_data_dir() / "gdrive_token.json"


def get_client_override_path() -> Path:
    return get_user_data_dir() / "gdrive_client.json"


def _is_inside_protected_config(target: Path) -> bool:
    """Refuse uploading files from the node's own config/token directory."""
    resolved = target.resolve()
    protected_dirs = [get_user_data_dir().resolve()]
    if _paths is not None:
        try:
            protected_dirs.append(Path(_paths.config_dir()).resolve())
        except Exception:
            pass
    for pdir in protected_dirs:
        try:
            resolved.relative_to(pdir)
            return True
        except ValueError:
            continue
    return False


def _atomic_write_json(path: Path, payload: Dict[str, Any]) -> None:
    """Atomically write JSON with restrictive permissions (0600 on POSIX)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(f".{uuid.uuid4().hex}.tmp")
    raw = json.dumps(payload, indent=2, ensure_ascii=False).encode("utf-8")

    if os.name == "posix":
        fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(raw)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise
    else:
        try:
            tmp_path.write_bytes(raw)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise

    os.replace(tmp_path, path)
    if os.name == "posix":
        try:
            os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
        except OSError:
            pass


def load_auth_config() -> GDriveAuthConfig:
    """Resolve Google Drive OAuth configuration in priority order:

    1. Environment variables: ``RHM_GDRIVE_CLIENT_ID`` / ``RHM_GDRIVE_CLIENT_SECRET`` (direct BYOK)
    2. Environment variable: ``RHM_GDRIVE_OAUTH_PROXY_URL`` (stateless OAuth proxy)
    3. User config file: ``<config_dir>/gdrive_client.json`` (also checks
       ``~/.remote-harness-mcp/gdrive_client.json``) with either ``client_id`` + ``client_secret``
       or ``oauth_proxy_url`` / ``proxy_url``
    """
    env_id = os.environ.get("RHM_GDRIVE_CLIENT_ID", "").strip()
    env_secret = os.environ.get("RHM_GDRIVE_CLIENT_SECRET", "").strip()
    if env_id and env_secret:
        return GDriveAuthConfig(mode="direct", client_id=env_id, client_secret=env_secret)

    env_proxy = os.environ.get("RHM_GDRIVE_OAUTH_PROXY_URL", "").strip()
    if env_proxy:
        return GDriveAuthConfig(mode="proxy", proxy_url=_normalize_proxy_url(env_proxy))

    candidate_paths = [get_client_override_path()]
    legacy_path = Path.home() / ".remote-harness-mcp" / "gdrive_client.json"
    if legacy_path != candidate_paths[0]:
        candidate_paths.append(legacy_path)

    for override_path in candidate_paths:
        if override_path.is_file():
            try:
                data = json.loads(override_path.read_text(encoding="utf-8"))
                section = data.get("installed") or data.get("web") or data
                cid = str(section.get("client_id", "")).strip()
                csec = str(section.get("client_secret", "")).strip()
                if cid and csec:
                    return GDriveAuthConfig(mode="direct", client_id=cid, client_secret=csec)
                proxy_raw = str(
                    section.get("oauth_proxy_url") or section.get("proxy_url") or ""
                ).strip()
                if proxy_raw:
                    return GDriveAuthConfig(
                        mode="proxy", proxy_url=_normalize_proxy_url(proxy_raw)
                    )
            except GDriveConfigError:
                raise
            except (OSError, json.JSONDecodeError, AttributeError) as exc:
                raise GDriveConfigError(f"Invalid {override_path}: {exc}") from exc

    if DEFAULT_OAUTH_PROXY_URL.strip():
        return GDriveAuthConfig(mode="proxy", proxy_url=_normalize_proxy_url(DEFAULT_OAUTH_PROXY_URL))

    raise GDriveConfigError(
        "Google Drive OAuth is not configured. "
        "Set RHM_GDRIVE_OAUTH_PROXY_URL to a stateless OAuth proxy, "
        f"or place your TV/Limited-Input client JSON at '{get_client_override_path()}', "
        "or set RHM_GDRIVE_CLIENT_ID and RHM_GDRIVE_CLIENT_SECRET."
    )


def load_client_credentials() -> Tuple[str, str]:
    """Backward-compatible helper returning ``(client_id, client_secret)`` for direct BYOK mode."""
    cfg = load_auth_config()
    if cfg.mode == "direct":
        return cfg.client_id, cfg.client_secret
    raise GDriveConfigError(
        "Direct Google Drive OAuth credentials are not configured (currently using oauth_proxy_url)."
    )


# ---------------------------------------------------------------------------
# Minimal HTTP helpers (stdlib only)
# ---------------------------------------------------------------------------
def _http_form_post(url: str, form: Dict[str, str], timeout: int = 30) -> Tuple[int, Dict[str, Any]]:
    encoded = urllib.parse.urlencode(form).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=encoded,
        headers={"Content-Type": "application/x-www-form-urlencoded", "User-Agent": "remote-harness-mcp"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8")
            return resp.status, json.loads(body) if body else {}
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            parsed = {"error": f"http_{err.code}", "error_description": raw}
        return err.code, parsed


def _http_json_request(
    method: str,
    url: str,
    access_token: str,
    body: Optional[bytes] = None,
    content_type: Optional[str] = None,
    extra_headers: Optional[Dict[str, str]] = None,
    timeout: int = 60,
) -> Tuple[int, Dict[str, str], Dict[str, Any]]:
    headers: Dict[str, str] = {"Authorization": f"Bearer {access_token}"}
    if content_type:
        headers["Content-Type"] = content_type
    if extra_headers:
        headers.update(extra_headers)

    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            parsed = json.loads(raw) if raw.strip() else {}
            return resp.status, resp_headers, parsed
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8", errors="replace")
        resp_headers = {k.lower(): v for k, v in err.headers.items()}
        try:
            parsed = json.loads(raw) if raw.strip() else {}
        except json.JSONDecodeError:
            parsed = {"error": raw}
        return err.code, resp_headers, parsed


# ---------------------------------------------------------------------------
# OAuth 2.0 Device Flow manager with background polling
# ---------------------------------------------------------------------------
@dataclass
class PendingDeviceAuth:
    device_code: str
    user_code: str
    verification_url: str
    expires_at: float
    interval: int
    status: str = "pending"  # pending | authorized | denied | expired | error
    error: Optional[str] = None


class GDriveAuthManager:
    """Manages local OAuth tokens and on-demand Device Flow login."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._pending: Optional[PendingDeviceAuth] = None

    def _load_token(self, account: Optional[str] = None) -> Optional[Dict[str, Any]]:
        path = get_token_path(account)
        if not path.is_file():
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None

    def _save_token(self, token_data: Dict[str, Any], existing_refresh: Optional[str] = None, account: Optional[str] = None) -> Dict[str, Any]:
        expires_in = int(token_data.get("expires_in", 3600))
        record = {
            "access_token": token_data["access_token"],
            "refresh_token": token_data.get("refresh_token") or existing_refresh,
            "scope": token_data.get("scope", DRIVE_FILE_SCOPE),
            "token_type": token_data.get("token_type", "Bearer"),
            "expires_at": time.time() + max(expires_in - 60, 60),
            "updated_at": int(time.time()),
        }
        _atomic_write_json(get_token_path(account), record)
        return record

    def _refresh_access_token(self, refresh_token: str, account: Optional[str] = None) -> Optional[str]:
        auth = load_auth_config()
        form = {
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        }
        if auth.mode == "direct":
            form["client_id"] = auth.client_id
            form["client_secret"] = auth.client_secret
        status, data = _http_form_post(auth.token_url, form)
        if status == 200 and "access_token" in data:
            saved = self._save_token(data, existing_refresh=refresh_token, account=account)
            return str(saved["access_token"])

        if data.get("error") == "invalid_grant":
            get_token_path(account).unlink(missing_ok=True)
            return None

        raise GDriveError(f"Failed to refresh Google Drive token: {data}")

    def get_access_token_or_auth_prompt(self, account: Optional[str] = None) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
        """Return ``(access_token, None)`` if authorized, else ``(None, auth_required_payload)``."""
        with self._lock:
            token = self._load_token(account=account)
            if token and token.get("access_token"):
                if float(token.get("expires_at", 0)) > time.time():
                    return str(token["access_token"]), None
                refresh = token.get("refresh_token")
                if refresh:
                    refreshed = self._refresh_access_token(str(refresh))
                    if refreshed:
                        return refreshed, None

            if self._pending and self._pending.status == "pending" and self._pending.expires_at > time.time():
                remaining = int(self._pending.expires_at - time.time())
                return None, self._format_auth_prompt(self._pending, remaining)

            pending = self._start_device_flow(account=account)
            self._pending = pending
            remaining = int(pending.expires_at - time.time())
            return None, self._format_auth_prompt(pending, remaining)

    def _format_auth_prompt(self, pending: PendingDeviceAuth, expires_in: int) -> Dict[str, Any]:
        return {
            "status": "auth_required",
            "verification_url": pending.verification_url,
            "user_code": pending.user_code,
            "expires_in": max(expires_in, 0),
            "token_storage_path": str(get_token_path()),
            "message": (
                "Google Drive authorization is required. "
                f"Open {pending.verification_url} on any device, enter code {pending.user_code}, "
                "approve drive.file access, then retry share_gdrive."
            ),
        }

    def _start_device_flow(self, account: Optional[str] = None) -> PendingDeviceAuth:
        auth = load_auth_config()
        form = {"scope": DRIVE_FILE_SCOPE}
        if auth.mode == "direct":
            form["client_id"] = auth.client_id
        status, data = _http_form_post(auth.device_code_url, form)
        if status != 200 or "device_code" not in data:
            raise GDriveError(f"Failed to start Google Device Flow: {data}")

        pending = PendingDeviceAuth(
            device_code=str(data["device_code"]),
            user_code=str(data["user_code"]),
            verification_url=str(data.get("verification_url") or data.get("verification_uri")),
            expires_at=time.time() + int(data.get("expires_in", 1800)),
            interval=max(int(data.get("interval", 5)), 5),
        )

        worker = threading.Thread(
            target=self._poll_device_token,
            args=(pending, auth, account),
            daemon=True,
            name="rhm-gdrive-oauth-poll",
        )
        worker.start()
        return pending

    def _poll_device_token(self, pending: PendingDeviceAuth, auth: GDriveAuthConfig, account: Optional[str] = None) -> None:
        interval = pending.interval
        while time.time() < pending.expires_at:
            time.sleep(interval)
            try:
                form = {
                    "device_code": pending.device_code,
                    "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                }
                if auth.mode == "direct":
                    form["client_id"] = auth.client_id
                    form["client_secret"] = auth.client_secret
                status, data = _http_form_post(auth.token_url, form)
            except Exception as exc:
                pending.error = str(exc)
                continue

            if status == 200 and "access_token" in data:
                with self._lock:
                    self._save_token(data, account=account)
                    pending.status = "authorized"
                return

            err = data.get("error")
            if err == "authorization_pending":
                continue
            if err == "slow_down":
                interval += 5
                continue
            if err == "access_denied":
                pending.status = "denied"
                pending.error = "User denied access."
                return
            if err == "expired_token":
                pending.status = "expired"
                pending.error = "Device code expired."
                return

            pending.status = "error"
            pending.error = f"Unexpected OAuth response: {data}"
            return

        pending.status = "expired"

    def logout(self) -> Dict[str, Any]:
        """Revoke refresh/access token with Google and remove local token file."""
        token = self._load_token()
        revoked = False
        if token:
            tok = token.get("refresh_token") or token.get("access_token")
            if tok:
                try:
                    status, _ = _http_form_post(REVOKE_URL, {"token": str(tok)})
                    revoked = status == 200
                except Exception:
                    revoked = False
        get_token_path(account).unlink(missing_ok=True)
        with self._lock:
            self._pending = None
        return {"status": "ok", "revoked_remotely": revoked, "token_deleted": True}


_AUTH_MANAGER = GDriveAuthManager()


# ---------------------------------------------------------------------------
# Google Drive API v3 operations (drive.file scope)
# ---------------------------------------------------------------------------
def _get_or_create_transfer_folder(access_token: str, folder_name: str = TRANSFER_FOLDER_NAME) -> str:
    safe_name = folder_name.replace("'", "\\'")
    query = (
        f"name = '{safe_name}' and mimeType = 'application/vnd.google-apps.folder' "
        "and trashed = false"
    )
    params = urllib.parse.urlencode({"q": query, "fields": "files(id,name)", "pageSize": "1"})
    status, _, data = _http_json_request("GET", f"{DRIVE_FILES_URL}?{params}", access_token)
    if status == 200:
        files = data.get("files") or []
        if files:
            return str(files[0]["id"])

    metadata = json.dumps(
        {
            "name": folder_name,
            "mimeType": "application/vnd.google-apps.folder",
        }
    ).encode("utf-8")
    status, _, created = _http_json_request(
        "POST",
        f"{DRIVE_FILES_URL}?fields=id",
        access_token,
        body=metadata,
        content_type="application/json; charset=UTF-8",
    )
    if status not in (200, 201) or "id" not in created:
        raise GDriveError(f"Failed to create folder '{folder_name}': {created}")
    return str(created["id"])


def _build_file_metadata(name: str, folder_id: str, keep: bool) -> bytes:
    return json.dumps(
        {
            "name": name,
            "parents": [folder_id],
            "appProperties": {"rhm_ephemeral": "0" if keep else "1"},
        }
    ).encode("utf-8")


def _upload_multipart(
    access_token: str,
    file_path: Path,
    mime_type: str,
    folder_id: str,
    upload_name: Optional[str] = None,
    keep: bool = False,
) -> Dict[str, Any]:
    boundary = f"rhm_{uuid.uuid4().hex}"
    metadata = _build_file_metadata(upload_name or file_path.name, folder_id, keep=keep)
    file_bytes = file_path.read_bytes()

    body = (
        f"--{boundary}\r\n"
        "Content-Type: application/json; charset=UTF-8\r\n\r\n"
    ).encode("utf-8") + metadata + (
        f"\r\n--{boundary}\r\n"
        f"Content-Type: {mime_type}\r\n\r\n"
    ).encode("utf-8") + file_bytes + f"\r\n--{boundary}--\r\n".encode("utf-8")

    url = f"{DRIVE_UPLOAD_URL}?uploadType=multipart&fields=id,name,size,mimeType,webViewLink"
    status, _, data = _http_json_request(
        "POST",
        url,
        access_token,
        body=body,
        content_type=f"multipart/related; boundary={boundary}",
        timeout=120,
    )
    if status not in (200, 201) or "id" not in data:
        raise GDriveError(f"Multipart upload failed ({status}): {data}")
    return data


def _upload_resumable(
    access_token: str,
    file_path: Path,
    mime_type: str,
    folder_id: str,
    upload_name: Optional[str] = None,
    keep: bool = False,
) -> Dict[str, Any]:
    total_size = file_path.stat().st_size
    metadata = _build_file_metadata(upload_name or file_path.name, folder_id, keep=keep)
    init_url = f"{DRIVE_UPLOAD_URL}?uploadType=resumable&fields=id,name,size,mimeType,webViewLink"

    status, headers, data = _http_json_request(
        "POST",
        init_url,
        access_token,
        body=metadata,
        content_type="application/json; charset=UTF-8",
        extra_headers={
            "X-Upload-Content-Type": mime_type,
            "X-Upload-Content-Length": str(total_size),
        },
        timeout=60,
    )
    if status not in (200, 201) or "location" not in headers:
        raise GDriveError(f"Failed to initiate resumable upload ({status}): {data}")

    upload_uri = headers["location"]
    offset = 0
    with file_path.open("rb") as handle:
        while offset < total_size:
            chunk = handle.read(RESUMABLE_CHUNK_BYTES)
            if not chunk:
                break
            end = offset + len(chunk) - 1
            req = urllib.request.Request(
                upload_uri,
                data=chunk,
                headers={
                    "Content-Length": str(len(chunk)),
                    "Content-Type": mime_type,
                    "Content-Range": f"bytes {offset}-{end}/{total_size}",
                },
                method="PUT",
            )
            try:
                with urllib.request.urlopen(req, timeout=180) as resp:
                    raw = resp.read().decode("utf-8", errors="replace")
                    if resp.status in (200, 201):
                        return json.loads(raw)
                    raise GDriveError(f"Unexpected upload status {resp.status}: {raw}")
            except urllib.error.HTTPError as err:
                if err.code == 308:
                    offset += len(chunk)
                    continue
                raw = err.read().decode("utf-8", errors="replace")
                raise GDriveError(f"Resumable upload chunk failed ({err.code}): {raw}") from err

    raise GDriveError("Resumable upload ended without final Drive metadata response.")


def _upload_file_to_drive(
    access_token: str,
    file_path: Path,
    folder_id: str,
    upload_name: Optional[str] = None,
    keep: bool = False,
) -> Dict[str, Any]:
    mime_type = mimetypes.guess_type(upload_name or file_path.name)[0] or "application/octet-stream"
    size_bytes = file_path.stat().st_size
    if size_bytes <= MULTIPART_THRESHOLD_BYTES:
        return _upload_multipart(access_token, file_path, mime_type, folder_id, upload_name=upload_name, keep=keep)
    return _upload_resumable(access_token, file_path, mime_type, folder_id, upload_name=upload_name, keep=keep)


def _maybe_schedule_auto_cleanup(access_token: str, folder_name: str) -> None:
    """Opportunistically delete stale ephemeral transfers in a background thread."""
    global _LAST_AUTO_CLEANUP_AT
    now = time.time()
    with _AUTO_CLEANUP_LOCK:
        if now - _LAST_AUTO_CLEANUP_AT < AUTO_CLEANUP_INTERVAL_SEC:
            return
        _LAST_AUTO_CLEANUP_AT = now

    def _run() -> None:
        try:
            _cleanup_with_token(access_token, max_age_hours=AUTO_CLEANUP_MAX_AGE_HOURS, folder_name=folder_name)
        except Exception:
            pass

    threading.Thread(target=_run, daemon=True, name="rhm-gdrive-auto-cleanup").start()


def _cleanup_with_token(
    access_token: str,
    max_age_hours: float,
    folder_name: str,
    ephemeral_only: bool = True,
) -> List[Dict[str, str]]:
    folder_id = _get_or_create_transfer_folder(access_token, folder_name=folder_name)
    cutoff_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - max_age_hours * 3600))
    query = f"'{folder_id}' in parents and trashed = false and createdTime < '{cutoff_iso}'"
    if ephemeral_only:
        query += " and appProperties has { key='rhm_ephemeral' and value='1' }"

    params = urllib.parse.urlencode({"q": query, "fields": "files(id,name)", "pageSize": "100"})
    status, _, data = _http_json_request("GET", f"{DRIVE_FILES_URL}?{params}", access_token)
    if status != 200:
        raise GDriveError(f"Failed to list old transfer files: {data}")

    deleted: List[Dict[str, str]] = []
    for item in data.get("files") or []:
        del_status, _, _ = _http_json_request("DELETE", f"{DRIVE_FILES_URL}/{item['id']}", access_token)
        if del_status in (200, 204):
            deleted.append({"id": item["id"], "name": item["name"]})
    return deleted


# ---------------------------------------------------------------------------
# Batch / directory ZIP helpers for large file sets & parallel subagents
# ---------------------------------------------------------------------------
def _collect_batch_files(
    file_path: Optional[str],
    paths: Optional[Iterable[str]],
    glob_pattern: str = "*",
) -> Tuple[List[Tuple[Path, str]], str]:
    """Resolve input path(s) to a list of ``(absolute_path, archive_arcname)`` pairs."""
    collected: List[Tuple[Path, str]] = []
    seen: set[Path] = set()
    stem = "transfer"

    if paths:
        for raw in paths:
            p = Path(str(raw)).expanduser().resolve()
            if not p.exists():
                raise GDriveError(f"File not found: {p}")
            if p.is_dir():
                for child in sorted(p.rglob(glob_pattern)):
                    if child.is_file() and child not in seen and not _is_inside_protected_config(child):
                        seen.add(child)
                        arc = str(Path(p.name) / child.relative_to(p)).replace("\\", "/")
                        collected.append((child, arc))
            elif p.is_file():
                if _is_inside_protected_config(p):
                    raise GDriveError("Refusing to upload files from the node configuration directory.")
                if p not in seen:
                    seen.add(p)
                    collected.append((p, p.name))
    elif file_path:
        root = Path(str(file_path)).expanduser().resolve()
        if not root.exists():
            raise GDriveError(f"Path not found: {root}")
        stem = root.stem or root.name or "transfer"
        if root.is_dir():
            for child in sorted(root.rglob(glob_pattern)):
                if child.is_file() and child not in seen and not _is_inside_protected_config(child):
                    seen.add(child)
                    arc = str(child.relative_to(root)).replace("\\", "/")
                    collected.append((child, arc))
        elif root.is_file():
            if _is_inside_protected_config(root):
                raise GDriveError("Refusing to upload files from the node configuration directory.")
            collected.append((root, root.name))

    if not collected:
        raise GDriveError("No matching regular files found to pack and upload.")
    return collected, stem


def _split_even_chunks(items: List[Tuple[Path, str]], chunks: int) -> List[List[Tuple[Path, str]]]:
    n = max(1, min(int(chunks), MAX_BATCH_CHUNKS, len(items)))
    buckets: List[List[Tuple[Path, str]]] = [[] for _ in range(n)]
    for idx, item in enumerate(items):
        buckets[idx % n].append(item)
    return [b for b in buckets if b]


def _build_temp_zip(files: List[Tuple[Path, str]], zip_path: Path) -> None:
    used_names: Dict[str, int] = {}
    with zipfile.ZipFile(zip_path, "w") as zf:
        for src, arcname in files:
            safe_arc = arcname
            if safe_arc in used_names:
                used_names[safe_arc] += 1
                p = Path(safe_arc)
                safe_arc = str(p.with_name(f"{p.stem}_{used_names[safe_arc]}{p.suffix}")).replace("\\", "/")
            else:
                used_names[safe_arc] = 0
            compress = (
                zipfile.ZIP_STORED
                if src.suffix.lower() in _ALREADY_COMPRESSED_EXTS
                else zipfile.ZIP_DEFLATED
            )
            zf.write(src, arcname=safe_arc, compress_type=compress)


# ---------------------------------------------------------------------------
# Public MCP tool entrypoints
# ---------------------------------------------------------------------------
def delete_gdrive_files(
    file_id: Optional[str] = None,
    file_ids: Optional[Iterable[str]] = None,
    account: Optional[str] = None,
) -> Dict[str, Any]:
    """Delete one or more Drive files created by this app immediately."""
    targets: List[str] = []
    if file_id and str(file_id).strip():
        targets.append(str(file_id).strip())
    if file_ids:
        for fid in file_ids:
            s = str(fid).strip()
            if s and s not in targets:
                targets.append(s)
    if not targets:
        return {"error": "file_id or file_ids is required for action='delete'"}

    try:
        access_token, auth_prompt = _AUTH_MANAGER.get_access_token_or_auth_prompt(account=account)
        if auth_prompt is not None:
            return auth_prompt
        assert access_token is not None

        deleted: List[str] = []
        failed: List[Dict[str, Any]] = []
        for fid in targets:
            status, _, data = _http_json_request("DELETE", f"{DRIVE_FILES_URL}/{fid}", access_token)
            if status in (200, 204, 404):
                deleted.append(fid)
            else:
                failed.append({"file_id": fid, "status": status, "error": data})
    except GDriveError as exc:
        return {"error": str(exc)}

    return {
        "status": "ok" if not failed else "partial",
        "deleted_count": len(deleted),
        "deleted": deleted,
        "failed": failed,
    }



def _validate_email(raw: str) -> str:
    trimmed = str(raw or "").strip()
    if (
        not trimmed
        or len(trimmed) > 254
        or any(ch.isspace() or ord(ch) < 32 for ch in trimmed)
        or trimmed.count("@") != 1
    ):
        raise GDriveError(f"Invalid share_with_email address: {raw!r}")
    local, domain = trimmed.split("@", 1)
    if not local or not domain or "." not in domain:
        raise GDriveError(f"Invalid share_with_email address: {raw!r}")
    return trimmed


def _grant_email_reader(access_token: str, target_id: str, email: str) -> Dict[str, Any]:
    url = (
        f"{DRIVE_FILES_URL}/{urllib.parse.quote(target_id, safe='')}/permissions"
        "?sendNotificationEmail=false&fields=id,type,role,emailAddress"
    )
    payload = json.dumps({"type": "user", "role": "reader", "emailAddress": email}).encode("utf-8")
    status, _, data = _http_json_request(
        "POST",
        url,
        access_token,
        body=payload,
        content_type="application/json",
    )
    if status in (200, 201):
        return data
    msg = json.dumps(data).lower()
    if status == 400 and ("owner" in msg or "already" in msg):
        return {"already_has_access": True, "emailAddress": email}
    raise GDriveError(f"Failed to share Google Drive target '{target_id}' with {email} ({status}): {data}")


def _grant_anyone_reader(access_token: str, file_id: str) -> Dict[str, Any]:
    url = f"{DRIVE_FILES_URL}/{urllib.parse.quote(file_id, safe='')}/permissions?fields=id,type,role"
    payload = json.dumps({"type": "anyone", "role": "reader"}).encode("utf-8")
    status, _, data = _http_json_request(
        "POST",
        url,
        access_token,
        body=payload,
        content_type="application/json",
    )
    if status in (200, 201):
        return data
    raise GDriveError(
        f"Failed to enable anyone-with-link access on Google Drive file '{file_id}' ({status}): {data}"
    )


def share_gdrive_access(
    *,
    share_with_email: Optional[str] = None,
    account: Optional[str] = None,
    anyone_with_link: bool = False,
    file_id: Optional[str] = None,
    file_ids: Optional[List[str]] = None,
    folder_name: str = TRANSFER_FOLDER_NAME,
) -> Dict[str, Any]:
    email_clean: Optional[str] = None
    try:
        if share_with_email and str(share_with_email).strip():
            email_clean = _validate_email(share_with_email)
    except GDriveError as exc:
        return {"error": str(exc)}

    public_link = bool(anyone_with_link)
    if not email_clean and not public_link:
        return {"error": "action='share' requires share_with_email and/or anyone_with_link=true"}

    targets: List[str] = []
    if file_id and str(file_id).strip():
        targets.append(str(file_id).strip())
    if file_ids:
        for fid in file_ids:
            s = str(fid or "").strip()
            if s and s not in targets:
                targets.append(s)

    if public_link and not targets:
        return {
            "error": (
                "anyone_with_link=true requires file_id or file_ids "
                "(refusing to make the whole transfer folder public)"
            )
        }

    try:
        access_token, auth_prompt = _AUTH_MANAGER.get_access_token_or_auth_prompt(account=account)
        if auth_prompt is not None:
            return auth_prompt
        assert access_token is not None

        res: Dict[str, Any] = {"ok": True, "status": "ok", "action": "share"}
        if email_clean:
            folder_id = _get_or_create_transfer_folder(access_token, folder_name=folder_name)
            _grant_email_reader(access_token, folder_id, email_clean)
            for fid in targets:
                _grant_email_reader(access_token, fid, email_clean)
            res["trusted_email"] = email_clean
            res["folder_name"] = folder_name
            res["folder_id"] = folder_id

        if public_link:
            links: List[Dict[str, Any]] = []
            for fid in targets:
                _grant_anyone_reader(access_token, fid)
                links.append({
                    "file_id": fid,
                    "web_view_link": f"https://drive.google.com/file/d/{fid}/view",
                    "direct_download_url": f"https://drive.google.com/uc?export=download&id={fid}",
                })
            res["anyone_with_link"] = True
            if len(links) == 1:
                res["file_id"] = links[0]["file_id"]
                res["web_view_link"] = links[0]["web_view_link"]
                res["direct_download_url"] = links[0]["direct_download_url"]
            res["links"] = links

        return res
    except GDriveError as exc:
        return {"error": str(exc)}


def share_gdrive(
    file_path: Optional[str] = None,
    paths: Optional[List[str]] = None,
    folder_name: str = TRANSFER_FOLDER_NAME,
    action: str = "upload",
    file_id: Optional[str] = None,
    file_ids: Optional[List[str]] = None,
    keep: bool = False,
    pack_zip: bool = False,
    chunks: int = 1,
    glob_pattern: str = "*",
    archive_name: Optional[str] = None,
    account: Optional[str] = None,
    share_with_email: Optional[str] = None,
    anyone_with_link: bool = False,
    max_age_hours: float = 24.0,
) -> Dict[str, Any]:
    """Upload file(s) to Google Drive, delete temporary transfers, clean up, or logout.

    Actions:
    - ``upload`` (default):
      * Single regular file (``path``) with ``pack_zip=False``: uploads directly
        and returns ``file_id`` + ``web_view_link``.
      * Directory ``path``, ``paths=[...]``, or ``pack_zip=True``: packs matched
        files into ``chunks`` (1..32) temporary ``.zip`` archives for fast batch
        transfer / parallel subagent processing and returns ``batches`` + ``file_ids``.
      * By default ``keep=False`` marks uploads as ephemeral so the agent should
        call ``share_gdrive(action="delete", ...)`` right after downloading into
        the sandbox (and stale ephemeral files auto-expire via TTL cleanup).
    - ``delete``: immediately delete ``file_id`` or ``file_ids`` from Drive.
    - ``cleanup``: delete ephemeral files older than ``max_age_hours`` in ``folder_name``.
    - ``logout``: revoke and delete the local Google Drive OAuth token.
    """
    act = (action or "upload").strip().lower()
    account_clean = _validate_email(account) if (account and str(account).strip()) else None
    if act in ("cleanup", "logout") and not get_token_path(account_clean).is_file():
        return {"ok": True, "action": act, "cleaned": 0, "note": "not_authenticated"}
    if act == "logout":
        return gdrive_logout(account=account_clean)
    if act == "share":
        return share_gdrive_access(
            share_with_email=share_with_email,
            account=account_clean,
            anyone_with_link=anyone_with_link,
            file_id=file_id,
            file_ids=file_ids,
            folder_name=folder_name,
        )
    if act == "delete":
        return delete_gdrive_files(file_id=file_id, file_ids=file_ids, account=account_clean)
    if act == "cleanup":
        return cleanup_gdrive_transfers(max_age_hours=max_age_hours, folder_name=folder_name, account=account_clean)
    if act != "upload":
        return {"error": f"Unknown action '{action}'. Use 'upload', 'share', 'delete', 'cleanup', or 'logout'."}

    use_batch_zip = bool(pack_zip) or bool(paths) or int(chunks or 1) > 1
    single_target: Optional[Path] = None
    if not use_batch_zip:
        if not file_path or not str(file_path).strip():
            return {"error": "path or paths is required for action='upload'"}
        single_target = Path(str(file_path)).expanduser().resolve()
        if not single_target.exists():
            return {"error": f"File not found: {single_target}"}
        if single_target.is_dir():
            use_batch_zip = True
        elif not single_target.is_file():
            return {"error": f"Path is not a regular file: {single_target}"}
        elif _is_inside_protected_config(single_target):
            return {"error": "Refusing to upload files from the node configuration directory."}

    try:
        access_token, auth_prompt = _AUTH_MANAGER.get_access_token_or_auth_prompt(account=account_clean)
        if auth_prompt is not None:
            return auth_prompt
        assert access_token is not None

        email_clean = _validate_email(share_with_email) if (share_with_email and str(share_with_email).strip()) else None
        _maybe_schedule_auto_cleanup(access_token, folder_name=folder_name)
        folder_id = _get_or_create_transfer_folder(access_token, folder_name=folder_name)
        if email_clean:
            _grant_email_reader(access_token, folder_id, email_clean)

        if not use_batch_zip and single_target is not None:
            uploaded = _upload_file_to_drive(access_token, single_target, folder_id, keep=keep)
            mime_type = mimetypes.guess_type(single_target.name)[0] or "application/octet-stream"
            result: Dict[str, Any] = {
                "status": "ok",
                "file_id": uploaded["id"],
                "name": uploaded.get("name", single_target.name),
                "size_bytes": int(uploaded.get("size", single_target.stat().st_size)),
                "mime_type": uploaded.get("mimeType", mime_type),
                "web_view_link": uploaded.get("webViewLink", f"https://drive.google.com/file/d/{uploaded['id']}/view"),
                "folder_name": folder_name,
                "ephemeral": not keep,
            }
            if email_clean:
                result["shared_with_email"] = email_clean
            if anyone_with_link:
                _grant_anyone_reader(access_token, str(uploaded["id"]))
                result["anyone_with_link"] = True
                result["direct_download_url"] = f"https://drive.google.com/uc?export=download&id={uploaded['id']}"
            else:
                result["access_hint"] = (
                    f"If your Google Drive tool cannot read file_id '{uploaded['id']}' (account mismatch), "
                    "look up your own Google email and call share_gdrive(action='share', "
                    f"share_with_email='<email>') to trust your account on '{folder_name}', or call "
                    f"share_gdrive(action='share', file_id='{uploaded['id']}', anyone_with_link=true) "
                    "if you have no Google account."
                )
            if not keep:
                result["cleanup_hint"] = (
                    f"Temporary transfer: call share_gdrive(action='delete', file_id='{uploaded['id']}') "
                    "immediately after downloading into your sandbox."
                )
            return result

        # Batch / directory ZIP mode
        collected, default_stem = _collect_batch_files(file_path, paths, glob_pattern=glob_pattern or "*")
        raw_name = (archive_name or default_stem or "transfer").strip().replace("\\", "/")
        base_name = re.sub(r"[^A-Za-z0-9._-]", "_", os.path.basename(raw_name)).strip("._-")
        if base_name.lower().endswith(".zip"):
            base_name = base_name[:-4].strip("._-")
        if not base_name:
            base_name = "transfer"
        chunk_groups = _split_even_chunks(collected, chunks=max(1, int(chunks or 1)))

        batches: List[Dict[str, Any]] = []
        uploaded_ids: List[str] = []
        with tempfile.TemporaryDirectory(prefix="rhm_gdrive_zip_") as tmp_dir:
            tmp_root = Path(tmp_dir)
            tmp_root_resolved = tmp_root.resolve()
            total_chunks = len(chunk_groups)
            for idx, group in enumerate(chunk_groups, start=1):
                zip_name = (
                    f"{base_name}.zip"
                    if total_chunks == 1
                    else f"{base_name}_batch_{idx}_of_{total_chunks}.zip"
                )
                zip_path = tmp_root / zip_name
                zip_path.resolve().relative_to(tmp_root_resolved)
                _build_temp_zip(group, zip_path)
                uploaded = _upload_file_to_drive(
                    access_token,
                    zip_path,
                    folder_id,
                    upload_name=zip_name,
                    keep=keep,
                )
                fid = str(uploaded["id"])
                uploaded_ids.append(fid)
                batch_entry: Dict[str, Any] = {
                    "chunk": idx,
                    "file_id": fid,
                    "name": uploaded.get("name", zip_name),
                    "file_count": len(group),
                    "size_bytes": int(uploaded.get("size", zip_path.stat().st_size)),
                    "web_view_link": uploaded.get("webViewLink", f"https://drive.google.com/file/d/{fid}/view"),
                }
                if anyone_with_link:
                    _grant_anyone_reader(access_token, fid)
                    batch_entry["direct_download_url"] = f"https://drive.google.com/uc?export=download&id={fid}"
                batches.append(batch_entry)

        response: Dict[str, Any] = {
            "status": "ok",
            "folder_name": folder_name,
            "ephemeral": not keep,
            "total_files": len(collected),
            "batch_count": len(batches),
            "file_ids": uploaded_ids,
            "batches": batches,
        }
        if len(uploaded_ids) == 1:
            response["file_id"] = uploaded_ids[0]
        if email_clean:
            response["shared_with_email"] = email_clean
        if anyone_with_link:
            response["anyone_with_link"] = True
        else:
            response["access_hint"] = (
                "If your Google Drive tool cannot read these file_ids (account mismatch), look up your "
                "own Google email and call share_gdrive(action='share', share_with_email='<email>') to "
                f"trust your account on '{folder_name}', or call share_gdrive(action='share', "
                "file_ids=[...], anyone_with_link=true) if you have no Google account."
            )
        if not keep:
            response["cleanup_hint"] = (
                "Temporary transfer: call share_gdrive(action='delete', file_ids=...) "
                "immediately after your sandbox/subagents finish downloading."
            )
        return response
    except GDriveError as exc:
        return {"error": str(exc)}


def cleanup_gdrive_transfers(
    max_age_hours: float = 24.0,
    folder_name: str = TRANSFER_FOLDER_NAME,
    ephemeral_only: bool = True,
    account: Optional[str] = None,
) -> Dict[str, Any]:
    """Delete ephemeral files older than ``max_age_hours`` created by this app in ``folder_name``."""
    if not get_token_path(account).is_file():
        return {"ok": True, "action": "cleanup", "cleaned": 0, "note": "not_authenticated"}
    try:
        access_token, auth_prompt = _AUTH_MANAGER.get_access_token_or_auth_prompt(account=account)
        if auth_prompt is not None:
            return auth_prompt
        assert access_token is not None

        deleted = _cleanup_with_token(
            access_token,
            max_age_hours=max_age_hours,
            folder_name=folder_name,
            ephemeral_only=ephemeral_only,
        )
    except GDriveError as exc:
        return {"error": str(exc)}

    return {"status": "ok", "deleted_count": len(deleted), "deleted": deleted}


def gdrive_logout(account: Optional[str] = None) -> Dict[str, Any]:
    """Revoke and delete the local Google Drive OAuth token."""
    return _AUTH_MANAGER.logout(account=account)
