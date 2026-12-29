# -*- coding: utf-8 -*-
"""Environment snapshot/restore and per-account proxy-backed login sessions."""

from __future__ import annotations

import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import ldplayer
from proxy_bridge import ProxyBridge, configured_proxy_url


ROOT = Path(__file__).resolve().parent


def snapshot_dir() -> Path:
    raw = os.environ.get("SNAPSHOT_DIR", ".runtime/environments").strip()
    path = Path(raw)
    return path if path.is_absolute() else ROOT / path


@dataclass
class EnvironmentSession:
    account_id: str
    email: str
    instance: ldplayer.LDInstance
    adb_port: int
    device: str
    bridge: ProxyBridge | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "accountId": self.account_id,
            "email": self.email,
            "instance": self.instance.index,
            "name": self.instance.name,
            "adbPort": self.adb_port,
            "device": self.device,
            "proxyPort": self.bridge.port if self.bridge else None,
        }


def snapshot_account_environment(instance: str | int, email: str) -> str:
    safe = "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in str(email).lower())
    return ldplayer.snapshot_environment(instance, snapshot_dir())


def open_account_environment(
    account: dict[str, Any],
    base_instance: str | int | None = None,
    prefix: str | None = None,
) -> EnvironmentSession:
    """Create/restore a disposable LDPlayer instance and attach the saved proxy."""
    account_id = str(account.get("id") or "")
    email = str(account.get("email") or account_id)
    if base_instance is None:
        raw = os.environ.get("BASE_INSTANCE", "0")
        base_instance = int(raw) if str(raw).isdigit() else 0
    if prefix is None:
        prefix = os.environ.get("DISPOSABLE_INSTANCE_PREFIX", "gm-prod-")

    bridge = None
    proxy_url = str(account.get("proxyUrl") or configured_proxy_url()).strip()
    if proxy_url:
        bridge = ProxyBridge.start(proxy_url)

    raw_snapshot = str(account.get("environmentPath") or "").strip()
    snapshot_path = Path(raw_snapshot)
    if raw_snapshot and not snapshot_path.is_absolute():
        snapshot_path = ROOT / snapshot_path
    try:
        if raw_snapshot and snapshot_path.is_file():
            item = ldplayer.restore_environment(
                snapshot_path,
                base_instance=base_instance,
                prefix=prefix,
            )
        else:
            item = ldplayer.create_disposable_instance(prefix=prefix, from_index=int(base_instance))
        adb_port = ldplayer.default_adb_port(item.index)
        if bridge:
            ldplayer.set_android_proxy(adb_port, bridge.port)
        device = ldplayer.ensure_instance(item.index, adb_port, wait_boot=True)
        return EnvironmentSession(
            account_id=account_id,
            email=email,
            instance=item,
            adb_port=adb_port,
            device=device,
            bridge=bridge,
        )
    except Exception:
        if bridge:
            bridge.stop()
        raise


def close_environment_session(session: EnvironmentSession, cleanup: bool = True) -> None:
    """Detach proxy, stop and optionally remove the disposable instance."""
    try:
        ldplayer.clear_android_proxy(session.adb_port)
    except Exception:
        pass
    try:
        ldplayer.stop_instance(str(session.instance.index), session.adb_port)
    except Exception:
        pass
    if cleanup:
        try:
            ldplayer.remove_instance(session.instance.index)
        except Exception:
            pass
    if session.bridge:
        session.bridge.stop()


def launch_account_login(account_id: str, keep_open: bool = True) -> dict[str, Any]:
    """Open a saved account in its original restored environment."""
    from console_store import STORE

    account = STORE.get_account(account_id, include_secrets=True)
    if not account:
        raise RuntimeError("账号不存在")
    session = open_account_environment(account)
    try:
        ldplayer.adb_sh(
            session.adb_port,
            "am",
            "start",
            "-n",
            "com.google.android.gm/com.google.android.gm.ConversationListActivityGmail",
            timeout=20,
        )
        STORE.upsert_account(
            {
                "id": account_id,
                "email": account["email"],
                "lastLoginAt": time.time(),
            }
        )
        if keep_open:
            # The console keeps the restored session running so the user can log in.
            return {**session.to_dict(), "keptOpen": True}
        close_environment_session(session)
        return {**session.to_dict(), "keptOpen": False}
    except Exception:
        close_environment_session(session)
        raise
