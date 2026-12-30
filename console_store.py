# -*- coding: utf-8 -*-
"""Encrypted local persistence for the Gmail / LDPlayer console."""

from __future__ import annotations

import base64
import copy
import ctypes
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import struct
import threading
import time
from contextlib import contextmanager
from ctypes import wintypes
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from task_status import PLAY_STORE_HANDOFF_EXIT, finished_batch_state


ROOT = Path(__file__).resolve().parent
DEFAULT_DB_PATH = ROOT / ".data" / "console.db"

DEFAULT_SETTINGS: dict[str, Any] = {
    "registration": {
        "prefix": "",
        "quantity": 1,
        "passwordLength": 12,
        "autoPhone": False,
        "waitPhone": True,
        "acceptTerms": False,
        "secondLogin": True,
        "enable2fa": False,
        "keepEmulator": True,
        "noSwitchNode": True,
        "viaPlayStore": True,
        "snapshotAfter": True,
        "autoCleanupInstance": True,
    },
    "sms": {
        "provider": "manual",
        "token": "",
        "projectId": "",
        "country": "",
        "operator": "",
        "maxPrice": "20",
    },
    "network": {
        "proxyMode": "current",
        "autoSwitchNode": False,
        "proxyUrl": "",
        "proxyRegion": "US",
    },
    "runtime": {
        "appiumServer": "http://127.0.0.1:4723",
        "taskTimeoutMinutes": 20,
        "refreshSeconds": 5,
    },
    "security": {
        "maskSecrets": True,
        "clipboardClearSeconds": 30,
    },
}


class _DataBlob(ctypes.Structure):
    _fields_ = (("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_byte)))


def _dpapi_protect(raw: bytes) -> bytes:
    if not raw:
        return b""
    if os.name != "nt":
        return b"RAW1" + base64.urlsafe_b64encode(raw)

    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    source_buffer = ctypes.create_string_buffer(raw)
    source = _DataBlob(len(raw), ctypes.cast(source_buffer, ctypes.POINTER(ctypes.c_byte)))
    target = _DataBlob()
    if not crypt32.CryptProtectData(
        ctypes.byref(source),
        "Gmail LD Console",
        None,
        None,
        None,
        0x1,
        ctypes.byref(target),
    ):
        raise OSError(ctypes.get_last_error(), "CryptProtectData failed")
    try:
        return b"DPA1" + ctypes.string_at(target.pbData, target.cbData)
    finally:
        kernel32.LocalFree(target.pbData)


def _dpapi_unprotect(value: bytes | bytearray | memoryview | None) -> bytes:
    if not value:
        return b""
    payload = bytes(value)
    if payload.startswith(b"RAW1"):
        return base64.urlsafe_b64decode(payload[4:])
    if not payload.startswith(b"DPA1"):
        raise ValueError("Unsupported encrypted value")
    if os.name != "nt":
        raise OSError("Windows DPAPI data cannot be decrypted on this platform")

    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    encrypted = payload[4:]
    source_buffer = ctypes.create_string_buffer(encrypted)
    source = _DataBlob(len(encrypted), ctypes.cast(source_buffer, ctypes.POINTER(ctypes.c_byte)))
    target = _DataBlob()
    description = ctypes.c_wchar_p()
    if not crypt32.CryptUnprotectData(
        ctypes.byref(source),
        ctypes.byref(description),
        None,
        None,
        None,
        0x1,
        ctypes.byref(target),
    ):
        raise OSError(ctypes.get_last_error(), "CryptUnprotectData failed")
    try:
        return ctypes.string_at(target.pbData, target.cbData)
    finally:
        kernel32.LocalFree(target.pbData)
        if description:
            kernel32.LocalFree(description)


def encrypt_text(value: Any) -> bytes | None:
    text = "" if value is None else str(value)
    return _dpapi_protect(text.encode("utf-8")) if text else None


def decrypt_text(value: bytes | None) -> str:
    return _dpapi_unprotect(value).decode("utf-8") if value else ""


def normalize_totp_secret(value: str) -> str:
    raw = str(value).strip().upper()
    if re.search(r"[^A-Z2-7\s=-]", raw):
        raise ValueError("2FA 密钥不是有效的 Base32 字符串")
    cleaned = re.sub(r"[\s=-]", "", raw)
    if not cleaned:
        return ""
    padding = "=" * ((8 - len(cleaned) % 8) % 8)
    try:
        base64.b32decode(cleaned + padding, casefold=True)
    except Exception as exc:
        raise ValueError("2FA 密钥不是有效的 Base32 字符串") from exc
    return cleaned


def generate_totp_secret() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode("ascii").rstrip("=")


def current_totp(secret: str, now: float | None = None, period: int = 30) -> tuple[str, int]:
    normalized = normalize_totp_secret(secret)
    if not normalized:
        raise ValueError("账号没有 TOTP 密钥")
    timestamp = int(now if now is not None else time.time())
    counter = timestamp // period
    padding = "=" * ((8 - len(normalized) % 8) % 8)
    key = base64.b32decode(normalized + padding, casefold=True)
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    number = (struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF) % 1_000_000
    remaining = period - (timestamp % period)
    return f"{number:06d}", remaining


def _deep_merge(base: dict[str, Any], update: dict[str, Any]) -> dict[str, Any]:
    merged = copy.deepcopy(base)
    for key, value in update.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def _iso(timestamp: float | None) -> str:
    if not timestamp:
        return ""
    return datetime.fromtimestamp(float(timestamp), tz=timezone.utc).isoformat()


class ConsoleStore:
    def __init__(self, path: str | Path = DEFAULT_DB_PATH):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._initialize()

    @contextmanager
    def _connect(self):
        connection = sqlite3.connect(self.path, timeout=20)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        try:
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def _initialize(self) -> None:
        with self._connect() as db:
            db.execute("PRAGMA journal_mode = WAL")
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS accounts (
                    id TEXT PRIMARY KEY,
                    email TEXT NOT NULL UNIQUE COLLATE NOCASE,
                    password BLOB,
                    recovery_email BLOB,
                    phone BLOB,
                    totp_secret BLOB,
                    twofa_status TEXT NOT NULL DEFAULT 'off',
                    twofa_method TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'pending',
                    result TEXT NOT NULL DEFAULT '',
                    source TEXT NOT NULL DEFAULT 'manual',
                    instance INTEGER,
                    first_name TEXT NOT NULL DEFAULT '',
                    last_name TEXT NOT NULL DEFAULT '',
                    birthday TEXT NOT NULL DEFAULT '',
                    tags TEXT NOT NULL DEFAULT '',
                    notes TEXT NOT NULL DEFAULT '',
                    proxy_url TEXT NOT NULL DEFAULT '',
                    environment_path TEXT NOT NULL DEFAULT '',
                    environment_fingerprint TEXT NOT NULL DEFAULT '',
                    gms_id TEXT NOT NULL DEFAULT '',
                    android_id TEXT NOT NULL DEFAULT '',
                    sms_provider TEXT NOT NULL DEFAULT '',
                    sms_country TEXT NOT NULL DEFAULT '',
                    last_login_at REAL,
                    last_verified_at REAL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_accounts_status ON accounts(status);
                CREATE INDEX IF NOT EXISTS idx_accounts_twofa ON accounts(twofa_status);

                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value BLOB NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS task_history (
                    id TEXT PRIMARY KEY,
                    instance INTEGER NOT NULL,
                    state TEXT NOT NULL,
                    prefix TEXT NOT NULL DEFAULT '',
                    proxy_url TEXT NOT NULL DEFAULT '',
                    snapshot_path TEXT NOT NULL DEFAULT '',
                    total INTEGER NOT NULL DEFAULT 1,
                    completed INTEGER NOT NULL DEFAULT 0,
                    failed INTEGER NOT NULL DEFAULT 0,
                    started_at REAL NOT NULL,
                    finished_at REAL,
                    exit_code INTEGER,
                    log_file TEXT NOT NULL DEFAULT ''
                );
                """
            )
            self._ensure_columns(db)

    def _ensure_columns(self, db) -> None:
        existing = {row[1] for row in db.execute("PRAGMA table_info(accounts)").fetchall()}
        additions = {
            "proxy_url": "TEXT NOT NULL DEFAULT ''",
            "environment_path": "TEXT NOT NULL DEFAULT ''",
            "environment_fingerprint": "TEXT NOT NULL DEFAULT ''",
            "gms_id": "TEXT NOT NULL DEFAULT ''",
            "android_id": "TEXT NOT NULL DEFAULT ''",
            "sms_provider": "TEXT NOT NULL DEFAULT ''",
            "sms_country": "TEXT NOT NULL DEFAULT ''",
            "last_login_at": "REAL",
            "last_verified_at": "REAL",
        }
        for name, definition in additions.items():
            if name not in existing:
                db.execute(f"ALTER TABLE accounts ADD COLUMN {name} {definition}")
        existing_tasks = {row[1] for row in db.execute("PRAGMA table_info(task_history)").fetchall()}
        task_additions = {
            "proxy_url": "TEXT NOT NULL DEFAULT ''",
            "snapshot_path": "TEXT NOT NULL DEFAULT ''",
        }
        for name, definition in task_additions.items():
            if name not in existing_tasks:
                db.execute(f"ALTER TABLE task_history ADD COLUMN {name} {definition}")

    @staticmethod
    def _normalize_email(value: Any) -> str:
        email = str(value or "").strip().lower()
        if email and "@" not in email:
            email += "@gmail.com"
        if not email or len(email) > 254 or email.count("@") != 1:
            raise ValueError("邮箱地址无效")
        return email

    def _row_to_account(self, row: sqlite3.Row, include_secrets: bool = False) -> dict[str, Any]:
        raw_fingerprint = row["environment_fingerprint"] or ""
        try:
            fingerprint = json.loads(raw_fingerprint) if raw_fingerprint else {}
        except (ValueError, TypeError):
            fingerprint = {}
        value = {
            "id": row["id"],
            "email": row["email"],
            "twofaStatus": row["twofa_status"],
            "twofaMethod": row["twofa_method"],
            "status": row["status"],
            "result": row["result"],
            "source": row["source"],
            "instance": row["instance"],
            "firstName": row["first_name"],
            "lastName": row["last_name"],
            "birthday": row["birthday"],
            "tags": [item for item in row["tags"].split(",") if item],
            "notes": row["notes"],
            "proxyUrl": row["proxy_url"],
            "environmentPath": row["environment_path"],
            "environmentFingerprint": fingerprint,
            "gmsId": row["gms_id"],
            "androidId": row["android_id"],
            "smsProvider": row["sms_provider"],
            "smsCountry": row["sms_country"],
            "lastLoginAt": _iso(row["last_login_at"]),
            "lastVerifiedAt": _iso(row["last_verified_at"]),
            "hasPassword": bool(row["password"]),
            "hasRecoveryEmail": bool(row["recovery_email"]),
            "hasPhone": bool(row["phone"]),
            "hasTotp": bool(row["totp_secret"]),
            "createdAt": _iso(row["created_at"]),
            "updatedAt": _iso(row["updated_at"]),
        }
        if include_secrets:
            value.update(
                {
                    "password": decrypt_text(row["password"]),
                    "recoveryEmail": decrypt_text(row["recovery_email"]),
                    "phone": decrypt_text(row["phone"]),
                    "totpSecret": decrypt_text(row["totp_secret"]),
                }
            )
        return value

    def get_account(self, account_id: str, include_secrets: bool = False) -> dict[str, Any] | None:
        with self._connect() as db:
            row = db.execute("SELECT * FROM accounts WHERE id = ?", (str(account_id),)).fetchone()
        return self._row_to_account(row, include_secrets) if row else None

    def list_accounts(
        self,
        query: str = "",
        status: str = "",
        twofa: str = "",
        limit: int = 200,
        offset: int = 0,
    ) -> dict[str, Any]:
        clauses: list[str] = []
        params: list[Any] = []
        if query.strip():
            clauses.append("(email LIKE ? OR tags LIKE ? OR notes LIKE ?)")
            needle = f"%{query.strip()}%"
            params.extend((needle, needle, needle))
        if status.strip():
            clauses.append("status = ?")
            params.append(status.strip())
        if twofa.strip():
            clauses.append("twofa_status = ?")
            params.append(twofa.strip())
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        limit = max(1, min(int(limit), 1000))
        offset = max(0, int(offset))
        with self._connect() as db:
            total = db.execute(f"SELECT COUNT(*) FROM accounts{where}", params).fetchone()[0]
            rows = db.execute(
                f"SELECT * FROM accounts{where} ORDER BY updated_at DESC LIMIT ? OFFSET ?",
                (*params, limit, offset),
            ).fetchall()
        return {"total": total, "items": [self._row_to_account(row) for row in rows]}

    def upsert_account(self, payload: dict[str, Any]) -> dict[str, Any]:
        email = self._normalize_email(payload.get("email") or payload.get("username"))
        now = time.time()
        with self._lock, self._connect() as db:
            existing = db.execute("SELECT * FROM accounts WHERE email = ?", (email,)).fetchone()
            account_id = str(payload.get("id") or (existing["id"] if existing else secrets.token_hex(8)))

            def secret_value(api_key: str, column: str) -> bytes | None:
                if api_key in payload:
                    raw_value = payload.get(api_key)
                    if api_key == "totpSecret" and raw_value:
                        raw_value = normalize_totp_secret(str(raw_value))
                    return encrypt_text(raw_value)
                return existing[column] if existing else None

            values = {
                "id": account_id,
                "email": email,
                "password": secret_value("password", "password"),
                "recovery_email": secret_value("recoveryEmail", "recovery_email"),
                "phone": secret_value("phone", "phone"),
                "totp_secret": secret_value("totpSecret", "totp_secret"),
                "twofa_status": str(payload.get("twofaStatus", existing["twofa_status"] if existing else "off")),
                "twofa_method": str(payload.get("twofaMethod", existing["twofa_method"] if existing else "")),
                "status": str(payload.get("status", existing["status"] if existing else "pending")),
                "result": str(payload.get("result", existing["result"] if existing else "")),
                "source": str(payload.get("source", existing["source"] if existing else "manual")),
                "instance": payload.get("instance", existing["instance"] if existing else None),
                "first_name": str(payload.get("firstName", existing["first_name"] if existing else "")),
                "last_name": str(payload.get("lastName", existing["last_name"] if existing else "")),
                "birthday": str(payload.get("birthday", existing["birthday"] if existing else "")),
                "tags": ",".join(payload.get("tags", [])) if isinstance(payload.get("tags"), list) else str(
                    payload.get("tags", existing["tags"] if existing else "")
                ),
                "notes": str(payload.get("notes", existing["notes"] if existing else "")),
                "proxy_url": str(payload.get("proxyUrl", existing["proxy_url"] if existing else "")),
                "environment_path": str(payload.get("environmentPath", existing["environment_path"] if existing else "")),
                "environment_fingerprint": json.dumps(
                    payload.get("environmentFingerprint") or {},
                    ensure_ascii=False,
                    separators=(",", ":"),
                ) if isinstance(payload.get("environmentFingerprint"), dict) else str(
                    payload.get("environmentFingerprint", existing["environment_fingerprint"] if existing else "")
                ),
                "gms_id": str(payload.get("gmsId", existing["gms_id"] if existing else "")),
                "android_id": str(payload.get("androidId", existing["android_id"] if existing else "")),
                "sms_provider": str(payload.get("smsProvider", existing["sms_provider"] if existing else "")),
                "sms_country": str(payload.get("smsCountry", existing["sms_country"] if existing else "")),
                "last_login_at": float(payload["lastLoginAt"]) if payload.get("lastLoginAt") else (
                    existing["last_login_at"] if existing else None
                ),
                "last_verified_at": float(payload["lastVerifiedAt"]) if payload.get("lastVerifiedAt") else (
                    existing["last_verified_at"] if existing else None
                ),
                "created_at": existing["created_at"] if existing else float(payload.get("createdAt") or now),
                "updated_at": now,
            }
            columns = ", ".join(values)
            placeholders = ", ".join("?" for _ in values)
            updates = ", ".join(f"{key}=excluded.{key}" for key in values if key not in {"id", "created_at"})
            db.execute(
                f"INSERT INTO accounts ({columns}) VALUES ({placeholders}) "
                f"ON CONFLICT(email) DO UPDATE SET {updates}",
                tuple(values.values()),
            )
        return self.get_account(account_id, include_secrets=True) or {}

    def delete_account(self, account_id: str) -> bool:
        with self._lock, self._connect() as db:
            cursor = db.execute("DELETE FROM accounts WHERE id = ?", (str(account_id),))
            return cursor.rowcount > 0

    def set_totp(
        self,
        account_id: str,
        secret: str = "",
        generate: bool = False,
        status: str | None = None,
    ) -> dict[str, Any]:
        account = self.get_account(account_id, include_secrets=True)
        if not account:
            raise KeyError("账号不存在")
        next_secret = generate_totp_secret() if generate else normalize_totp_secret(secret or account.get("totpSecret", ""))
        next_status = status or ("pending" if next_secret else "off")
        account.update(
            {
                "totpSecret": next_secret,
                "twofaStatus": next_status,
                "twofaMethod": "totp" if next_secret else "",
            }
        )
        saved = self.upsert_account(account)
        code, remaining = current_totp(next_secret) if next_secret else ("", 0)
        return {**saved, "code": code, "remaining": remaining}

    def totp_code(self, account_id: str) -> dict[str, Any]:
        account = self.get_account(account_id, include_secrets=True)
        if not account:
            raise KeyError("账号不存在")
        code, remaining = current_totp(account.get("totpSecret", ""))
        return {"id": account_id, "email": account["email"], "code": code, "remaining": remaining}

    def get_settings(self) -> dict[str, Any]:
        with self._connect() as db:
            row = db.execute("SELECT value FROM settings WHERE key = 'console'").fetchone()
        if not row:
            return copy.deepcopy(DEFAULT_SETTINGS)
        try:
            stored = json.loads(decrypt_text(row["value"]))
        except (OSError, ValueError, json.JSONDecodeError):
            stored = {}
        return _deep_merge(DEFAULT_SETTINGS, stored if isinstance(stored, dict) else {})

    def save_settings(self, value: dict[str, Any]) -> dict[str, Any]:
        merged = _deep_merge(self.get_settings(), value)
        encoded = encrypt_text(json.dumps(merged, ensure_ascii=False, separators=(",", ":")))
        with self._lock, self._connect() as db:
            db.execute(
                "INSERT INTO settings(key, value, updated_at) VALUES('console', ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                (encoded, time.time()),
            )
        return merged

    def stats(self) -> dict[str, Any]:
        with self._connect() as db:
            total = db.execute("SELECT COUNT(*) FROM accounts").fetchone()[0]
            active = db.execute("SELECT COUNT(*) FROM accounts WHERE status = 'active'").fetchone()[0]
            pending = db.execute("SELECT COUNT(*) FROM accounts WHERE status = 'pending'").fetchone()[0]
            twofa = db.execute(
                "SELECT COUNT(*) FROM accounts WHERE twofa_status IN ('enabled', 'phone_enabled')"
            ).fetchone()[0]
            today = db.execute(
                "SELECT COUNT(*) FROM accounts WHERE created_at >= ?",
                (time.time() - 86400,),
            ).fetchone()[0]
            with_environment = db.execute(
                "SELECT COUNT(*) FROM accounts WHERE environment_path != ''"
            ).fetchone()[0]
        return {
            "total": total,
            "active": active,
            "pending": pending,
            "twofa": twofa,
            "today": today,
            "withEnvironment": with_environment,
        }

    def save_task(self, task: dict[str, Any]) -> None:
        with self._lock, self._connect() as db:
            db.execute(
                """
                INSERT INTO task_history(
                    id, instance, state, prefix, proxy_url, snapshot_path, total, completed, failed,
                    started_at, finished_at, exit_code, log_file
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    state=excluded.state,
                    proxy_url=excluded.proxy_url,
                    snapshot_path=excluded.snapshot_path,
                    completed=excluded.completed,
                    failed=excluded.failed,
                    finished_at=excluded.finished_at,
                    exit_code=excluded.exit_code,
                    log_file=excluded.log_file
                """,
                (
                    str(task["id"]),
                    int(task.get("instance", 0)),
                    str(task.get("state", "queued")),
                    str(task.get("prefix", "")),
                    str(task.get("proxyUrl", "")),
                    str(task.get("snapshotPath", "")),
                    int(task.get("total", 1)),
                    int(task.get("completed", 0)),
                    int(task.get("failed", 0)),
                    float(task.get("startedAt") or time.time()),
                    task.get("finishedAt"),
                    task.get("exitCode"),
                    str(task.get("logFile", "")),
                ),
            )

    def task_history(self, limit: int = 50) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 200))
        with self._connect() as db:
            rows = db.execute(
                "SELECT * FROM task_history ORDER BY started_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [
            {
                "id": row["id"],
                "instance": row["instance"],
                # Older consoles marked every normally terminated batch as finished.
                "state": (
                    finished_batch_state(row["completed"], row["failed"], row["exit_code"])
                    if row["state"] == "finished" else row["state"]
                ),
                "prefix": row["prefix"],
                "proxyUrl": row["proxy_url"],
                "snapshotPath": row["snapshot_path"],
                "total": row["total"],
                "completed": row["completed"],
                "failed": (
                    max(0, row["failed"] - 1)
                    if row["state"] == "finished" and row["exit_code"] == PLAY_STORE_HANDOFF_EXIT
                    else row["failed"]
                ),
                "startedAt": _iso(row["started_at"]),
                "finishedAt": _iso(row["finished_at"]),
                "exitCode": row["exit_code"],
                "logFile": row["log_file"],
            }
            for row in rows
        ]

    def import_legacy(self, root: str | Path = ROOT) -> int:
        runstate = Path(root) / ".runstate"
        imported = 0
        completed = runstate / "completed-accounts.jsonl"
        if completed.is_file():
            for line in completed.read_text(encoding="utf-8", errors="replace").splitlines():
                try:
                    record = json.loads(line)
                    result = str(record.get("result") or "")
                    self.upsert_account(
                        {
                            **record,
                            "status": "active" if result in {"gmail_opened", "second_login_ok", "two_factor_enabled"} else "pending",
                            "twofaStatus": "phone_enabled" if result == "two_factor_enabled" else "off",
                            "twofaMethod": "phone" if result == "two_factor_enabled" else "",
                            "source": "registration",
                            "createdAt": float(record.get("completed_at") or time.time()),
                        }
                    )
                    imported += 1
                except (ValueError, TypeError, json.JSONDecodeError):
                    continue
        pending = runstate / "pending-account.json"
        if pending.is_file():
            try:
                data = json.loads(pending.read_text(encoding="utf-8"))
                account = data.get("account", {})
                phone = data.get("phone", {})
                self.upsert_account(
                    {
                        "email": f"{account.get('username', '')}@gmail.com",
                        "password": account.get("password", ""),
                        "firstName": account.get("first_name", ""),
                        "lastName": account.get("last_name", ""),
                        "birthday": f"{account.get('month', '')} {account.get('day', '')}, {account.get('year', '')}",
                        "phone": phone.get("phone", ""),
                        "status": "pending",
                        "result": str(data.get("stage") or "pending"),
                        "source": "registration",
                    }
                )
                imported += 1
            except (ValueError, TypeError, json.JSONDecodeError, OSError):
                pass
        return imported

    def export_accounts(self) -> list[dict[str, Any]]:
        with self._connect() as db:
            rows = db.execute("SELECT * FROM accounts ORDER BY created_at DESC").fetchall()
        return [self._row_to_account(row, include_secrets=True) for row in rows]


STORE = ConsoleStore()
