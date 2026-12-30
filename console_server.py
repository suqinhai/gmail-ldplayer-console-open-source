# -*- coding: utf-8 -*-
"""Local operations console for Gmail registration and LDPlayer."""

from __future__ import annotations

import argparse
import codecs
import csv
import io
import json
import mimetypes
import os
import re
import secrets
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from dataclasses import dataclass, field
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from typing import Any

import ldplayer
from config import AUTO_PREPARE_EMULATOR
from console_store import STORE
from task_status import PLAY_STORE_HANDOFF_EXIT, finished_batch_state


ROOT = Path(__file__).resolve().parent
STATIC_ROOT = ROOT / "static"
RUNSTATE = ROOT / ".runstate"


class ApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def startup_cleanup(payload: dict, index_key: str) -> tuple[str, ...]:
    selected = payload.get("startupCleanup", [])
    if not isinstance(selected, list) or any(key not in ldplayer.STARTUP_CLEANUP_CHOICES for key in selected):
        raise ApiError(HTTPStatus.BAD_REQUEST, "启动清理选项无效")
    if selected:
        index = payload.get(index_key)
        if type(index) is not int or index < 0:
            raise ApiError(HTTPStatus.BAD_REQUEST, "清理前请指定目标实例编号")
        if any((s["environment"] or {}).get("instance") == index for s in LOGINS.list_active()):
            raise ApiError(HTTPStatus.CONFLICT, "该实例正在使用登录环境，无法清理")
    return tuple(dict.fromkeys(selected))


@dataclass
class RunningTask:
    id: str
    log_path: Path
    instance: int
    prefix: str
    total: int
    started_at: float
    log_handle: object
    command: list[str]
    environment: dict[str, str]
    startup_cleanup: tuple[str, ...] = ()
    proxy_url: str = ""
    snapshot_path: str = ""
    state: str = "queued"
    completed: int = 0
    failed: int = 0
    exit_code: int | None = None
    finished_at: float | None = None
    process: subprocess.Popen | None = None
    current_item: int = 0
    stop_event: threading.Event = field(default_factory=threading.Event)
    worker: threading.Thread | None = None


@dataclass
class LoginSession:
    id: str
    account_id: str
    email: str
    state: str = "starting"
    detail: str = ""
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    environment: dict[str, Any] | None = None
    session: Any = None
    worker: threading.Thread | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "accountId": self.account_id,
            "email": self.email,
            "state": self.state,
            "detail": self.detail,
            "startedAt": self.started_at,
            "finishedAt": self.finished_at,
            "environment": self.environment,
        }


class LoginManager:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._sessions: dict[str, LoginSession] = {}

    def start(self, account_id: str) -> dict[str, Any]:
        from console_store import STORE as account_store

        account = account_store.get_account(account_id)
        if not account:
            raise ApiError(HTTPStatus.NOT_FOUND, "账号不存在")
        with self._lock:
            active = next(
                (
                    item.to_dict()
                    for item in self._sessions.values()
                    if item.account_id == account_id and item.state in {"starting", "ready"}
                ),
                None,
            )
            if active:
                raise ApiError(HTTPStatus.CONFLICT, f"该账号已有登录会话 {active['id']}")
            session = LoginSession(
                id=secrets.token_hex(5),
                account_id=account_id,
                email=str(account.get("email") or ""),
            )
            self._sessions[session.id] = session
            session.worker = threading.Thread(
                target=self._run,
                args=(session,),
                name=f"account-login-{session.id}",
                daemon=True,
            )
            session.worker.start()
            return session.to_dict()

    def _run(self, session: LoginSession) -> None:
        import environment_manager

        environment = None
        try:
            from console_store import STORE as account_store

            account = account_store.get_account(session.account_id, include_secrets=True)
            if not account:
                raise RuntimeError("账号不存在")
            environment = environment_manager.open_account_environment(account)
            session.session = environment
            session.environment = environment.to_dict()
            if session.state == "stopping":
                environment_manager.close_environment_session(environment)
                session.session = None
                session.state = "closed"
                session.detail = "登录环境已停止并清理"
                return
            session.state = "ready"
            session.detail = "环境已恢复并保持运行，可直接登录"
            account_store.upsert_account(
                {
                    "id": session.account_id,
                    "email": session.email,
                    "lastLoginAt": time.time(),
                }
            )
        except Exception as exc:
            if environment:
                try:
                    environment_manager.close_environment_session(environment)
                except Exception:
                    pass
            session.state = "failed"
            session.detail = str(exc)
        finally:
            session.finished_at = time.time()

    def stop(self, session_id: str) -> dict[str, Any]:
        import environment_manager

        with self._lock:
            session = self._sessions.get(session_id)
            if not session:
                raise ApiError(HTTPStatus.NOT_FOUND, "登录会话不存在")
            if session.state not in {"starting", "ready"}:
                return session.to_dict()
            session.state = "stopping"
            environment = session.session
        if environment:
            environment_manager.close_environment_session(environment)
            with self._lock:
                session.session = None
                session.state = "closed"
                session.detail = "登录环境已停止并清理"
                session.finished_at = time.time()
        return session.to_dict()

    def snapshot(self) -> list[dict[str, Any]]:
        with self._lock:
            return [item.to_dict() for item in self._sessions.values()]

    def list_active(self) -> list[dict[str, Any]]:
        with self._lock:
            return [
                item.to_dict()
                for item in self._sessions.values()
                if item.state in {"starting", "ready"}
            ]


class TaskManager:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._task: RunningTask | None = None
        self._cleaning: set[int] = set()
        RUNSTATE.mkdir(exist_ok=True)

    def launch_instance(self, payload: dict) -> dict:
        cleanup = startup_cleanup(payload, "index")
        index = int(payload.get("index", 0))
        port = ldplayer.default_adb_port(index)
        if not cleanup:
            return {"device": ldplayer.ensure_instance(str(index), port, wait_boot=True)}

        with self._lock:
            task = self._task
            if index in self._cleaning or (
                task and task.instance == index and task.state in {"queued", "running", "stopping"}
            ):
                raise ApiError(HTTPStatus.CONFLICT, "实例正在执行任务或清理，请稍后再试")
            self._cleaning.add(index)
        try:
            if not any(item.index == index for item in ldplayer.list_instances()):
                raise ApiError(HTTPStatus.NOT_FOUND, f"雷电实例 {index} 不存在")
            warnings = []
            device = ldplayer.prepare_instance(str(index), port, cleanup=cleanup, warn=warnings.append)
            return {"device": device, "warnings": warnings}
        finally:
            with self._lock:
                self._cleaning.discard(index)

    def _snapshot_locked(self) -> dict:
        if self._task is None:
            return {"state": "idle"}
        task = self._task
        return {
            "id": task.id,
            "state": task.state,
            "pid": task.process.pid if task.process and task.process.poll() is None else None,
            "instance": task.instance,
            "prefix": task.prefix,
            "total": task.total,
            "completed": task.completed,
            "failed": task.failed,
            "currentItem": task.current_item,
            "startedAt": task.started_at,
            "finishedAt": task.finished_at,
            "exitCode": task.exit_code,
            "command": task.command,
            "proxyUrl": task.proxy_url,
            "snapshotPath": task.snapshot_path,
            "logFile": str(task.log_path),
        }

    def snapshot(self) -> dict:
        with self._lock:
            return self._snapshot_locked()

    @staticmethod
    def _bool(payload: dict, defaults: dict, key: str, fallback: bool = False) -> bool:
        value = payload[key] if key in payload else defaults.get(key, fallback)
        return bool(value)

    def _prepare(self, payload: dict) -> tuple[RunningTask, list[str], dict[str, str]]:
        settings = STORE.get_settings()
        defaults = settings["registration"]
        try:
            index = int(payload.get("instance", 0))
            quantity = int(payload.get("quantity", defaults.get("quantity", 1)))
            password_length = int(payload.get("passwordLength", defaults.get("passwordLength", 12)))
        except (TypeError, ValueError) as exc:
            raise ApiError(HTTPStatus.BAD_REQUEST, "实例、数量和密码长度必须是整数") from exc
        if index < 0:
            raise ApiError(HTTPStatus.BAD_REQUEST, "实例编号不能为负数")
        if index in self._cleaning:
            raise ApiError(HTTPStatus.CONFLICT, "实例正在清理，请稍后再试")
        if not 1 <= quantity <= 50:
            raise ApiError(HTTPStatus.BAD_REQUEST, "单批任务数量必须在 1 到 50 之间")
        if not 10 <= password_length <= 64:
            raise ApiError(HTTPStatus.BAD_REQUEST, "密码长度必须在 10 到 64 之间")

        known = {item.index for item in ldplayer.list_instances()}
        if index not in known:
            raise ApiError(HTTPStatus.NOT_FOUND, f"雷电实例 {index} 不存在")

        prefix = str(payload.get("prefix", defaults.get("prefix", ""))).strip()
        if prefix and (len(prefix) > 24 or not prefix.replace("_", "").replace(".", "").isalnum()):
            raise ApiError(HTTPStatus.BAD_REQUEST, "用户名起始字符只允许字母、数字、点和下划线，最长 24 位")

        mode = str(payload.get("mode", "new"))
        if mode not in {"new", "phone", "security"}:
            raise ApiError(HTTPStatus.BAD_REQUEST, "任务入口无效")
        if mode != "new":
            quantity = 1
        cleanup = startup_cleanup(payload, "instance") if mode == "new" else ()
        if cleanup and not AUTO_PREPARE_EMULATOR:
            raise ApiError(HTTPStatus.BAD_REQUEST, "已关闭模拟器自动准备，请先在设备管理中清理")

        adb_port = ldplayer.default_adb_port(index)
        command = [
            sys.executable,
            "-u",
            str(ROOT / "gmail_register_local.py"),
            "--instance",
            str(index),
            "--adb-port",
            str(adb_port),
            "--system-port",
            str(8200 + index),
            "--password-length",
            str(password_length),
        ]
        if prefix:
            command.extend(("--prefix", prefix))
        if mode == "phone":
            command.append("--resume-after-phone")
        elif mode == "security":
            command.append("--resume-security")

        auto_phone = self._bool(payload, defaults, "autoPhone")
        if auto_phone:
            command.append("--auto-phone")
        if self._bool(payload, defaults, "waitPhone"):
            command.append("--wait-phone-verification")
        if self._bool(payload, defaults, "acceptTerms") or auto_phone:
            command.append("--accept-terms")
        if self._bool(payload, defaults, "enable2fa"):
            command.append("--enable-2fa")
        if self._bool(payload, defaults, "keepEmulator"):
            command.append("--keep-emulator")
        if not self._bool(payload, defaults, "secondLogin", True) or payload.get("noSecondLogin") is True:
            command.append("--no-second-login")
        if self._bool(payload, defaults, "viaPlayStore", True):
            command.append("--via-play-store")
        if self._bool(payload, defaults, "snapshotAfter", True):
            command.append("--snapshot-after")
        else:
            command.append("--no-snapshot-after")

        no_switch_default = bool(defaults.get("noSwitchNode", True))
        if settings["network"].get("autoSwitchNode"):
            no_switch_default = False
        if bool(payload.get("noSwitchNode", no_switch_default)):
            command.append("--no-switch-node")

        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        # Both stdout and stderr are redirected into the same UTF-8 log.
        env["PYTHONIOENCODING"] = "utf-8"
        env["PHONE_VERIFICATION_MODE"] = "auto" if auto_phone else "manual"
        env["AUTO_SWITCH_NODE"] = "1" if settings["network"].get("autoSwitchNode") else "0"
        sms = settings["sms"]
        provider = str(sms.get("provider", "manual"))
        token = str(sms.get("token", ""))
        project = str(sms.get("projectId", ""))
        proxy_url = str(
            settings.get("network", {}).get("proxyUrl")
            or os.environ.get("SOCKS5_PROXY_URL")
            or os.environ.get("PROXY_URL")
            or ""
        ).strip()
        command.extend(("--sms-provider", provider or "hero"))
        if proxy_url:
            command.extend(("--proxy-url", proxy_url))
        if provider == "smsman":
            env.update(
                {
                    "SMSMAN_TOKEN": token,
                    "SMSMAN_APP_ID_GMAIL": project or "google",
                    "SMSMAN_COUNTRY_GMAIL": str(sms.get("country", "0") or "0"),
                    "SMSMAN_MAXPRICE_GMAIL": str(sms.get("maxPrice", "")),
                }
            )
        elif provider == "firefox":
            env.update({"SMS_TOKEN": token, "SMS_PROJECT_ID_GMAIL": project})
        elif provider == "hero":
            env.update({"HERO_SMS_API_KEY": token, "HERO_SMS_SERVICE_GMAIL": project})

        env["SMS_PROVIDER"] = provider or "hero"
        env["SOCKS5_PROXY_URL"] = proxy_url
        env["PROXY_URL"] = proxy_url
        env["SNAPSHOT_ENABLED"] = "1" if self._bool(payload, defaults, "snapshotAfter", True) else "0"
        env["PLAY_STORE_ENTRY"] = "1" if self._bool(payload, defaults, "viaPlayStore", True) else "0"

        timestamp = time.strftime("%Y%m%d-%H%M%S")
        task_id = secrets.token_hex(6)
        log_path = RUNSTATE / f"batch-{timestamp}-{task_id}-i{index}.log"
        log_handle = log_path.open("w", encoding="utf-8", buffering=1)
        task = RunningTask(
            id=task_id,
            log_path=log_path,
            instance=index,
            prefix=prefix,
            total=quantity,
            started_at=time.time(),
            log_handle=log_handle,
            command=command,
            environment=env,
            startup_cleanup=cleanup,
            proxy_url=proxy_url,
        )
        return task, command, env

    def start(self, payload: dict) -> dict:
        with self._lock:
            if self._task and self._task.state in {"queued", "running", "stopping"}:
                raise ApiError(HTTPStatus.CONFLICT, "已有批次正在运行，请先停止或等待完成")
            task, command, env = self._prepare(payload)
            self._task = task
            STORE.save_task(self._snapshot_locked())
            task.worker = threading.Thread(
                target=self._run_batch,
                args=(task, command, env),
                name=f"gmail-batch-{task.id}",
                daemon=True,
            )
            task.worker.start()
            return self._snapshot_locked()

    def _run_batch(self, task: RunningTask, command: list[str], env: dict[str, str]) -> None:
        creationflags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
        try:
            for item in range(1, task.total + 1):
                if task.stop_event.is_set():
                    break
                task.log_handle.write(f"\n{'=' * 26} BATCH {item}/{task.total} {'=' * 26}\n")
                # A launch confirmation covers this batch's first startup only.
                item_command = command
                if item == 1 and task.startup_cleanup:
                    item_command = [*command, "--startup-cleanup", *task.startup_cleanup]
                process = subprocess.Popen(
                    item_command,
                    cwd=ROOT,
                    stdin=subprocess.DEVNULL,
                    stdout=task.log_handle,
                    stderr=subprocess.STDOUT,
                    env=env,
                    creationflags=creationflags,
                )
                with self._lock:
                    task.process = process
                    task.current_item = item
                    task.state = "running"
                    STORE.save_task(self._snapshot_locked())
                code = process.wait()
                with self._lock:
                    task.process = None
                    task.exit_code = code
                    if code == PLAY_STORE_HANDOFF_EXIT:
                        # No new account was started. Leave the current instance to the user.
                        break
                    if code == 0:
                        task.completed += 1
                    else:
                        task.failed += 1
                    STORE.import_legacy(ROOT)
                    STORE.save_task(self._snapshot_locked())
                if task.stop_event.is_set():
                    break
            with self._lock:
                task.state = "stopped" if task.stop_event.is_set() else finished_batch_state(
                    task.completed, task.failed, task.exit_code
                )
                task.finished_at = time.time()
                STORE.save_task(self._snapshot_locked())
        except Exception as exc:
            task.log_handle.write(f"\n[console] batch worker error: {exc}\n")
            with self._lock:
                task.failed += 1
                task.state = "failed"
                task.finished_at = time.time()
                task.exit_code = 1
                STORE.save_task(self._snapshot_locked())
        finally:
            if not task.log_handle.closed:
                task.log_handle.close()

    def stop(self) -> dict:
        with self._lock:
            task = self._task
            if not task or task.state not in {"queued", "running", "stopping"}:
                return self._snapshot_locked()
            task.state = "stopping"
            task.stop_event.set()
            process = task.process
            STORE.save_task(self._snapshot_locked())
        if process and process.poll() is None:
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                    capture_output=True,
                    timeout=20,
                    check=False,
                )
            else:
                process.terminate()
        return self.snapshot()

    def read_log(self, offset: int) -> dict:
        with self._lock:
            snapshot = self._snapshot_locked()
            task = self._task
            if not task or not task.log_path.is_file():
                return {"offset": 0, "text": "", "task": snapshot}
            size = task.log_path.stat().st_size
            offset = max(0, min(int(offset), size))
            with task.log_path.open("rb") as handle:
                handle.seek(offset)
                raw = handle.read(256_000)
            # Leave a partial UTF-8 character for the next poll.
            final = task.log_handle.closed and offset + len(raw) >= size
            text, consumed = codecs.utf_8_decode(raw, "replace", final)
            return {
                "offset": offset + consumed,
                "text": text,
                "task": snapshot,
            }


TASKS = TaskManager()
LOGINS = LoginManager()


def _appium_status() -> dict:
    try:
        with urllib.request.urlopen("http://127.0.0.1:4723/status", timeout=2) as response:
            body = json.loads(response.read().decode("utf-8"))
        return {"ok": True, "version": body.get("value", {}).get("build", {}).get("version", "")}
    except (OSError, ValueError, urllib.error.URLError):
        return {"ok": False, "version": ""}


def _mask_proxy(url: str) -> str:
    if not url:
        return ""
    if "@" in url:
        scheme, _, rest = url.partition("://")
        userinfo, _, host = rest.rpartition("@")
        user = userinfo.split(":", 1)[0]
        return f"{scheme}://{user}:***@{host}"
    return url


def environment_status() -> dict:
    console_path = ldplayer.find_console(required=False)
    adb_ok, adb_out, adb_err = ldplayer.adb("version", timeout=5)
    settings = STORE.get_settings()
    proxy_url = str(
        settings.get("network", {}).get("proxyUrl")
        or os.environ.get("SOCKS5_PROXY_URL")
        or os.environ.get("PROXY_URL")
        or ""
    ).strip()
    return {
        "ldplayer": {"ok": bool(console_path), "path": console_path, "autoPrepare": AUTO_PREPARE_EMULATOR},
        "adb": {"ok": adb_ok, "path": ldplayer.adb_path(), "detail": (adb_out or adb_err).splitlines()[:1]},
        "appium": _appium_status(),
        "python": {"ok": True, "version": sys.version.split()[0], "path": sys.executable},
        "database": {"ok": STORE.path.is_file(), "path": str(STORE.path), "encryption": "Windows DPAPI"},
        "envFile": (ROOT / ".env").is_file(),
        "task": TASKS.snapshot(),
        "logins": LOGINS.list_active(),
        "sms": {
            "provider": settings.get("sms", {}).get("provider", "manual"),
            "configured": bool(settings.get("sms", {}).get("token")),
        },
        "proxy": {
            "ok": bool(proxy_url),
            "url": _mask_proxy(proxy_url),
            "region": settings.get("network", {}).get("proxyRegion", ""),
        },
    }


def dashboard_snapshot() -> dict:
    try:
        instances = [item.to_dict() for item in ldplayer.list_instances()]
    except Exception:
        instances = []
    return {
        "status": environment_status(),
        "stats": STORE.stats(),
        "instances": instances,
        "accounts": STORE.list_accounts(limit=8)["items"],
        "history": STORE.task_history(limit=8),
        "logins": LOGINS.list_active(),
    }


class ConsoleServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class Handler(BaseHTTPRequestHandler):
    server_version = "GmailLDConsole/2.0"

    def log_message(self, fmt: str, *args) -> None:
        print(f"[{self.log_date_time_string()}] {fmt % args}")

    def _send_bytes(self, status: int, payload: bytes, content_type: str, filename: str = "") -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if filename:
            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.end_headers()
        self.wfile.write(payload)

    def _send_json(self, status: int, body: dict) -> None:
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self._send_bytes(status, payload, "application/json; charset=utf-8")

    def _read_json(self) -> dict:
        content_type = self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
        if content_type != "application/json":
            raise ApiError(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "接口只接受 application/json")
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length > 262_144:
            raise ApiError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "请求体过大")
        if not length:
            return {}
        try:
            value = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ApiError(HTTPStatus.BAD_REQUEST, "请求体必须是 JSON 对象") from exc
        if not isinstance(value, dict):
            raise ApiError(HTTPStatus.BAD_REQUEST, "请求体必须是 JSON 对象")
        return value

    def _assert_local_request(self) -> None:
        allowed = {"127.0.0.1", "localhost", "::1"}
        host = urlparse("//" + self.headers.get("Host", "")).hostname
        if host not in allowed:
            raise ApiError(HTTPStatus.FORBIDDEN, "控制台只接受本机请求")
        origin = self.headers.get("Origin", "")
        if origin and urlparse(origin).hostname not in allowed:
            raise ApiError(HTTPStatus.FORBIDDEN, "拒绝跨站控制请求")

    def do_GET(self) -> None:
        try:
            self._assert_local_request()
            self._route_get()
        except ApiError as exc:
            self._send_json(exc.status, {"ok": False, "error": exc.message})
        except (KeyError, ValueError) as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
        except Exception as exc:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": str(exc)})

    def do_POST(self) -> None:
        try:
            self._assert_local_request()
            self._route_post()
        except ApiError as exc:
            self._send_json(exc.status, {"ok": False, "error": exc.message})
        except KeyError as exc:
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": str(exc).strip("'")})
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
        except Exception as exc:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": str(exc)})

    def _route_get(self) -> None:
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        path = parsed.path
        if path == "/api/dashboard":
            self._send_json(HTTPStatus.OK, {"ok": True, **dashboard_snapshot()})
            return
        if path == "/api/status":
            self._send_json(HTTPStatus.OK, {"ok": True, "status": environment_status()})
            return
        if path == "/api/instances":
            if not ldplayer.find_console(required=False):
                raise ApiError(HTTPStatus.SERVICE_UNAVAILABLE, "未找到雷电模拟器，请检查 LDPLAYER_CONSOLE")
            self._send_json(
                HTTPStatus.OK,
                {"ok": True, "instances": [item.to_dict() for item in ldplayer.list_instances()]},
            )
            return
        if path == "/api/task/log":
            raw = query.get("offset", ["0"])[0]
            try:
                offset = int(raw)
            except ValueError as exc:
                raise ApiError(HTTPStatus.BAD_REQUEST, "offset 必须是整数") from exc
            self._send_json(HTTPStatus.OK, {"ok": True, **TASKS.read_log(offset)})
            return
        if path == "/api/task/history":
            self._send_json(HTTPStatus.OK, {"ok": True, "items": STORE.task_history()})
            return
        if path == "/api/account/sessions":
            self._send_json(HTTPStatus.OK, {"ok": True, "items": LOGINS.snapshot()})
            return
        if path == "/api/settings":
            self._send_json(HTTPStatus.OK, {"ok": True, "settings": STORE.get_settings()})
            return
        if path == "/api/accounts/export":
            self._send_account_export()
            return
        if path == "/api/accounts":
            data = STORE.list_accounts(
                query=query.get("q", [""])[0],
                status=query.get("status", [""])[0],
                twofa=query.get("twofa", [""])[0],
                limit=int(query.get("limit", ["200"])[0]),
                offset=int(query.get("offset", ["0"])[0]),
            )
            self._send_json(HTTPStatus.OK, {"ok": True, **data})
            return
        match = re.fullmatch(r"/api/accounts/([0-9a-f]+)(?:/(totp))?", path)
        if match:
            account_id, action = match.groups()
            if action == "totp":
                self._send_json(HTTPStatus.OK, {"ok": True, "totp": STORE.totp_code(account_id)})
                return
            account = STORE.get_account(
                account_id,
                include_secrets=query.get("secrets", ["0"])[0] == "1",
            )
            if not account:
                raise ApiError(HTTPStatus.NOT_FOUND, "账号不存在")
            self._send_json(HTTPStatus.OK, {"ok": True, "account": account})
            return
        self._serve_static(path)

    def _route_post(self) -> None:
        path = urlparse(self.path).path
        payload = self._read_json()
        if path == "/api/instance/launch":
            self._send_json(HTTPStatus.OK, {"ok": True, **TASKS.launch_instance(payload)})
            return
        if path == "/api/instance/stop":
            index = int(payload.get("index", 0))
            ldplayer.stop_instance(str(index), ldplayer.default_adb_port(index))
            self._send_json(HTTPStatus.OK, {"ok": True})
            return
        if path == "/api/task/start":
            self._send_json(HTTPStatus.ACCEPTED, {"ok": True, "task": TASKS.start(payload)})
            return
        if path == "/api/task/stop":
            self._send_json(HTTPStatus.OK, {"ok": True, "task": TASKS.stop()})
            return
        if path == "/api/settings":
            self._send_json(HTTPStatus.OK, {"ok": True, "settings": STORE.save_settings(payload)})
            return
        if path == "/api/accounts/sync":
            imported = STORE.import_legacy(ROOT)
            self._send_json(HTTPStatus.OK, {"ok": True, "imported": imported, "stats": STORE.stats()})
            return
        if path == "/api/account/login":
            account_id = str(payload.get("accountId", "")).strip()
            if not account_id:
                raise ApiError(HTTPStatus.BAD_REQUEST, "accountId 不能为空")
            self._send_json(HTTPStatus.ACCEPTED, {"ok": True, "session": LOGINS.start(account_id)})
            return
        if path == "/api/account/login/stop":
            session_id = str(payload.get("sessionId", "")).strip()
            if not session_id:
                raise ApiError(HTTPStatus.BAD_REQUEST, "sessionId 不能为空")
            self._send_json(HTTPStatus.OK, {"ok": True, "session": LOGINS.stop(session_id)})
            return
        if path == "/api/accounts":
            account = STORE.upsert_account(payload)
            self._send_json(HTTPStatus.CREATED, {"ok": True, "account": account})
            return
        match = re.fullmatch(r"/api/accounts/([0-9a-f]+)(?:/(totp|delete))?", path)
        if match:
            account_id, action = match.groups()
            if action == "delete":
                if not STORE.delete_account(account_id):
                    raise ApiError(HTTPStatus.NOT_FOUND, "账号不存在")
                self._send_json(HTTPStatus.OK, {"ok": True})
                return
            if action == "totp":
                account = STORE.set_totp(
                    account_id,
                    secret=str(payload.get("secret", "")),
                    generate=bool(payload.get("generate")),
                    status=str(payload["status"]) if "status" in payload else None,
                )
                self._send_json(HTTPStatus.OK, {"ok": True, "account": account})
                return
            payload["id"] = account_id
            current = STORE.get_account(account_id)
            if not current:
                raise ApiError(HTTPStatus.NOT_FOUND, "账号不存在")
            payload.setdefault("email", current["email"])
            account = STORE.upsert_account(payload)
            self._send_json(HTTPStatus.OK, {"ok": True, "account": account})
            return
        raise ApiError(HTTPStatus.NOT_FOUND, "接口不存在")

    def _send_account_export(self) -> None:
        fields = [
            "email",
            "password",
            "recoveryEmail",
            "phone",
            "totpSecret",
            "twofaStatus",
            "twofaMethod",
            "status",
            "result",
            "tags",
            "notes",
            "proxyUrl",
            "environmentPath",
            "smsProvider",
            "smsCountry",
            "lastVerifiedAt",
            "createdAt",
        ]
        output = io.StringIO()
        writer = csv.DictWriter(output, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        for row in STORE.export_accounts():
            row["tags"] = ",".join(row.get("tags", []))
            writer.writerow(row)
        payload = ("\ufeff" + output.getvalue()).encode("utf-8")
        self._send_bytes(
            HTTPStatus.OK,
            payload,
            "text/csv; charset=utf-8",
            f"gmail-accounts-{time.strftime('%Y%m%d-%H%M%S')}.csv",
        )

    def _serve_static(self, raw_path: str) -> None:
        relative = "index.html" if raw_path in ("", "/") else raw_path.lstrip("/")
        target = (STATIC_ROOT / relative).resolve()
        try:
            target.relative_to(STATIC_ROOT.resolve())
        except ValueError as exc:
            raise ApiError(HTTPStatus.FORBIDDEN, "路径不允许") from exc
        if not target.is_file():
            raise ApiError(HTTPStatus.NOT_FOUND, "页面不存在")
        payload = target.read_bytes()
        content_type = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        self.send_response(HTTPStatus.OK)
        self.send_header(
            "Content-Type",
            f"{content_type}; charset=utf-8" if content_type.startswith("text/") else content_type,
        )
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; connect-src 'self'; img-src 'self' data:; "
            "style-src 'self'; script-src 'self'; object-src 'none'; frame-ancestors 'none'",
        )
        self.end_headers()
        self.wfile.write(payload)


def main() -> None:
    parser = argparse.ArgumentParser(description="Local Gmail operations console")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8796)
    parser.add_argument("--no-open", action="store_true")
    parser.add_argument("--self-test", action="store_true", help="Check the HTTP API and static page, then exit")
    args = parser.parse_args()
    if args.host not in {"127.0.0.1", "localhost", "::1"}:
        raise SystemExit("For safety this console only binds to localhost")
    STORE.import_legacy(ROOT)
    server = ConsoleServer((args.host, args.port), Handler)
    url = f"http://{args.host}:{args.port}/"
    print(f"Gmail Operations Console: {url}")
    if args.self_test:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with urllib.request.urlopen(url + "api/dashboard", timeout=8) as response:
                dashboard = json.loads(response.read().decode("utf-8"))
            with urllib.request.urlopen(url + "api/settings", timeout=5) as response:
                settings = json.loads(response.read().decode("utf-8"))
            with urllib.request.urlopen(url, timeout=5) as response:
                page = response.read()
            if not dashboard.get("ok") or not settings.get("ok") or b"Gmail Operations Console" not in page:
                raise RuntimeError("console self-test returned an unexpected response")
            blocked = urllib.request.Request(
                url + "api/task/stop",
                data=b"{}",
                headers={"Content-Type": "application/json", "Origin": "https://example.invalid"},
                method="POST",
            )
            try:
                urllib.request.urlopen(blocked, timeout=5)
            except urllib.error.HTTPError as exc:
                if exc.code != HTTPStatus.FORBIDDEN:
                    raise
            else:
                raise RuntimeError("cross-site control request was not blocked")
            print(
                json.dumps(
                    {
                        "ok": True,
                        "status": dashboard["status"],
                        "stats": dashboard["stats"],
                        "pageBytes": len(page),
                    },
                    ensure_ascii=False,
                )
            )
        finally:
            server.shutdown()
            server.server_close()
        return
    if not args.no_open:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        TASKS.stop()
        for session in LOGINS.list_active():
            try:
                LOGINS.stop(session["id"])
            except Exception:
                pass
        server.server_close()


if __name__ == "__main__":
    main()
