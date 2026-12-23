"""Persistent, approval-only user access shared by Telegram and Discord.

Access records live in the existing Supabase Storage bucket. If storage is not
configured or unavailable, requests fail closed rather than granting access.
"""
import json
import os
import threading
import uuid
from urllib.parse import quote

import requests

_LOCK = threading.RLock()
_BUCKET = os.getenv("SUPABASE_STORAGE_BUCKET", "generated-websites").strip()
_OBJECT = "access-control/user-access.json"
_TIMEOUT = 15


class AccessStoreError(RuntimeError):
    pass


def _storage_config():
    base = os.getenv("SUPABASE_URL", "").strip().rstrip("/")
    key = os.getenv("SUPABASE_SERVICE_ROLE_KEY", "").strip()
    if not base or not key or not _BUCKET:
        raise AccessStoreError(
            "Persistent access control requires SUPABASE_URL, "
            "SUPABASE_SERVICE_ROLE_KEY and a non-empty storage bucket name."
        )
    headers = {"apikey": key}
    if not key.startswith("sb_secret_"):
        headers["Authorization"] = f"Bearer {key}"
    return f"{base}/storage/v1/object/{quote(_BUCKET, safe='')}/{quote(_OBJECT, safe='/')}", headers


def _raise_storage_error(response, operation):
    """Raise a useful, credential-safe error for a failed Storage request."""
    status_code = getattr(response, "status_code", None)
    # Lightweight mocked responses in unit tests may omit status_code; retain
    # requests' standard raise_for_status behavior for those response doubles.
    if not isinstance(status_code, int):
        response.raise_for_status()
        return
    if status_code < 400:
        return
    body = (response.text or "").strip()
    secret = os.getenv("SUPABASE_SERVICE_ROLE_KEY", "").strip()
    if secret:
        body = body.replace(secret, "[REDACTED]")
    # Supabase error bodies are diagnostic text, not credentials. Keep logs bounded.
    body = body[:1200] or "(empty response body)"
    raise AccessStoreError(
        f"Supabase Storage {operation} failed (HTTP {response.status_code}): {body}"
    )


def _is_missing_object(response):
    """Recognize missing Storage objects across Supabase response variants.

    Supabase Storage may report a missing object as HTTP 400 with a NoSuchKey
    payload instead of HTTP 404. Only that explicit missing-key response is
    treated as an empty store; all other errors still fail closed.
    """
    if getattr(response, "status_code", None) == 404:
        return True
    if getattr(response, "status_code", None) != 400:
        return False
    try:
        payload = response.json()
    except (ValueError, AttributeError):
        return False
    if not isinstance(payload, dict):
        return False
    code = str(payload.get("code", "")).lower()
    error = str(payload.get("error", "")).lower()
    message = str(payload.get("message", "")).lower()
    return code == "nosuchkey" or (
        error == "not_found" and "object not found" in message
    )


def _read():
    url, headers = _storage_config()
    response = requests.get(url, headers=headers, timeout=_TIMEOUT)
    if _is_missing_object(response):
        return {"version": 1, "users": {}}
    _raise_storage_error(response, "read")
    try:
        data = response.json()
    except ValueError as exc:
        raise AccessStoreError("Stored access-control data is not valid JSON.") from exc
    if not isinstance(data, dict) or not isinstance(data.get("users"), dict):
        raise AccessStoreError("Stored access-control data has an invalid structure.")
    return data


def _write(data):
    url, headers = _storage_config()
    headers = {**headers, "Content-Type": "application/json", "x-upsert": "true"}
    response = requests.post(
        url, headers=headers, data=json.dumps(data, separators=(",", ":")).encode("utf-8"),
        timeout=_TIMEOUT,
    )
    _raise_storage_error(response, "write")


def _key(platform, user_id):
    return f"{str(platform).lower()}:{str(user_id)}"


def request_access(platform, user_id, display_name="", username=""):
    if platform not in ("telegram", "discord") or user_id is None:
        raise ValueError("A valid platform and user ID are required.")
    with _LOCK:
        data = _read()
        key = _key(platform, user_id)
        existing = data["users"].get(key)
        if existing and existing.get("status") in ("approved", "pending"):
            return dict(existing), False
        record = {
            "request_id": uuid.uuid4().hex[:10],
            "platform": platform,
            "user_id": str(user_id),
            "display_name": str(display_name or "")[:100],
            "username": str(username or "")[:100],
            "status": "pending",
            "requested_at": __import__("datetime").datetime.now(
                __import__("datetime").timezone.utc
            ).isoformat(),
        }
        data["users"][key] = record
        _write(data)
        return dict(record), True


def get_access(platform, user_id):
    with _LOCK:
        return dict(_read()["users"].get(_key(platform, user_id), {}))


def list_pending():
    with _LOCK:
        users = _read()["users"]
        return [dict(v) for v in users.values() if v.get("status") == "pending"]


def decide_access(request_id, decision, decided_by):
    if decision not in ("approved", "rejected"):
        raise ValueError("Decision must be approved or rejected.")
    with _LOCK:
        data = _read()
        for record in data["users"].values():
            if record.get("request_id") == str(request_id) and record.get("status") == "pending":
                record["status"] = decision
                record["decided_by"] = str(decided_by)
                record["decided_at"] = __import__("datetime").datetime.now(
                    __import__("datetime").timezone.utc
                ).isoformat()
                _write(data)
                return dict(record)
    return None


def is_approved(platform, user_id):
    return get_access(platform, user_id).get("status") == "approved"
