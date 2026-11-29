"""Per-user Google Drive connector.

Tokens are stored per account, encrypted by ``account.crypto``. The connector
uses the narrow ``drive.file`` scope: only files created/opened by this app are
visible, not the user's whole Drive.
"""

from __future__ import annotations

import datetime
import json
import mimetypes
import os
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any, Dict, Optional

from . import auth, crypto

API = "https://www.googleapis.com/drive/v3"
UPLOAD = "https://www.googleapis.com/upload/drive/v3"
MAX_UPLOAD = 100 * 1024 * 1024


class DriveError(RuntimeError):
    pass


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def _expires_at(seconds: Any) -> str:
    try:
        value = int(seconds)
    except Exception:
        value = 3600
    return (_now() + datetime.timedelta(seconds=max(60, value))).isoformat(timespec="seconds")


def save_tokens(config, store, account_id: str, tokens: Dict[str, Any]) -> None:
    payload = {
        "access_token": str(tokens.get("access_token") or ""),
        "refresh_token": str(tokens.get("refresh_token") or ""),
        "expires_at": _expires_at(tokens.get("expires_in")),
        "scope": str(tokens.get("scope") or auth.DRIVE_SCOPES),
    }
    if not payload["access_token"]:
        raise DriveError("Google did not return an access token.")
    store.save_google_tokens(
        account_id,
        crypto.encrypt(payload, config.session_secret),
        payload["scope"],
    )


def access_token(config, store, account_id: str) -> str:
    record = store.google_tokens(account_id)
    if not record:
        raise DriveError("Google Drive is not connected for this account.")
    tokens = crypto.decrypt(record["payload"], config.session_secret)
    expires = str(tokens.get("expires_at") or "")
    try:
        expired = datetime.datetime.fromisoformat(expires) <= _now() + datetime.timedelta(seconds=90)
    except Exception:
        expired = True
    if not expired and tokens.get("access_token"):
        return str(tokens["access_token"])
    refresh = str(tokens.get("refresh_token") or "")
    if not refresh:
        raise DriveError("Drive session expired; reconnect Google Drive.")
    try:
        fresh = auth.refresh_access_token(config, refresh)
    except Exception as exc:
        raise DriveError("Drive token refresh failed: %s" % exc)
    tokens["access_token"] = str(fresh.get("access_token") or "")
    tokens["expires_at"] = _expires_at(fresh.get("expires_in"))
    if fresh.get("refresh_token"):
        tokens["refresh_token"] = str(fresh["refresh_token"])
    if not tokens["access_token"]:
        raise DriveError("Drive token refresh returned no access token.")
    store.save_google_tokens(account_id, crypto.encrypt(tokens, config.session_secret), str(tokens.get("scope") or ""))
    return tokens["access_token"]


def _call(token: str, url: str, method: str = "GET", data: Optional[bytes] = None,
          headers: Optional[Dict[str, str]] = None, timeout: int = 30) -> Dict[str, Any]:
    request = urllib.request.Request(url, data=data, method=method)
    request.add_header("Authorization", "Bearer " + token)
    for key, value in (headers or {}).items():
        request.add_header(key, value)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
            return json.loads(raw.decode("utf-8")) if raw else {}
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:500]
        raise DriveError("Drive API HTTP %s: %s" % (exc.code, detail))
    except Exception as exc:
        raise DriveError("Drive API failed: %s" % exc)


def list_files(token: str, page_size: int = 50) -> list:
    params = urllib.parse.urlencode({
        "pageSize": max(1, min(100, int(page_size))),
        "fields": "files(id,name,mimeType,size,modifiedTime)",
        "q": "trashed = false",
        "orderBy": "modifiedTime desc",
    })
    payload = _call(token, API + "/files?" + params)
    files = payload.get("files", [])
    return files if isinstance(files, list) else []
