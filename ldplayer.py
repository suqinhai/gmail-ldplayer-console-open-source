# -*- coding: utf-8 -*-
"""LDPlayer lifecycle, ADB discovery, and Google app-state cleanup helpers."""

from __future__ import annotations

import os
import re
import secrets
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path

try:
    from config import load_dotenv

    load_dotenv()
except Exception:
    pass


BOOT_WAIT = int(os.environ.get("LDPLAYER_BOOT_WAIT", "120"))
CONNECT_RETRY_SLEEP = float(os.environ.get("LDPLAYER_CONNECT_RETRY_SLEEP", "3"))

STARTUP_PACKAGES = {
    "google": ("com.google.android.gms", "com.google.android.gsf"),
    "gmail": ("com.google.android.gm",),
    "playStore": ("com.android.vending",),
}
STARTUP_CLEANUP_CHOICES = ("accounts", *STARTUP_PACKAGES)
GOOGLE_PKGS = tuple(pkg for packages in STARTUP_PACKAGES.values() for pkg in packages)

APPIUM_PKGS = (
    "io.appium.uiautomator2.server",
    "io.appium.uiautomator2.server.test",
    "io.appium.settings",
)

AUTO_START_SCRIPT = Path(__file__).resolve().with_name("scripts") / "start_ldplayer_auto.py"

FINGERPRINT_MODELS = (
    ("asus", "ASUS_Z00DUO"),
    ("samsung", "SM-G991B"),
    ("google", "Pixel 6"),
    ("xiaomi", "Redmi Note 11"),
    ("motorola", "Moto G Power"),
)


@dataclass(frozen=True)
class LDInstance:
    index: int
    name: str
    android_started: bool
    pid: int
    vbox_pid: int
    top_window: int = 0
    bind_window: int = 0

    def to_dict(self) -> dict:
        value = asdict(self)
        value["adb_port"] = default_adb_port(self.index)
        value["device"] = resolve_device(value["adb_port"], connect=False)
        return value


def log(message: str) -> None:
    print(f"[ldplayer] {message}", flush=True)


def _decode_command_output(raw: bytes | str | None) -> str:
    if not raw:
        return ""
    if isinstance(raw, bytes):
        try:
            raw = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            # Chinese LDPlayer builds can emit GBK even when Python uses UTF-8.
            raw = raw.decode("gb18030", errors="replace")
    return raw.replace("\r\n", "\n").replace("\r", "\n").strip()


def run_cmd(args: list[str], timeout: int = 30) -> tuple[bool, str, str]:
    try:
        proc = subprocess.run(args, capture_output=True, timeout=timeout)
        return proc.returncode == 0, _decode_command_output(proc.stdout), _decode_command_output(proc.stderr)
    except FileNotFoundError as exc:
        return False, "", f"command not found: {args[0]} ({exc})"
    except subprocess.TimeoutExpired as exc:
        return False, _decode_command_output(exc.stdout), _decode_command_output(exc.stderr) or "timeout"


def _registry_install_locations() -> list[Path]:
    if os.name != "nt":
        return []
    try:
        import winreg
    except ImportError:
        return []

    locations: list[Path] = []
    keys = (
        r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall",
        r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall",
    )
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for key_name in keys:
            try:
                with winreg.OpenKey(hive, key_name) as root:
                    for offset in range(winreg.QueryInfoKey(root)[0]):
                        try:
                            with winreg.OpenKey(root, winreg.EnumKey(root, offset)) as child:
                                display = str(winreg.QueryValueEx(child, "DisplayName")[0])
                                if not any(token in display.lower() for token in ("ldplayer", "雷電", "雷电")):
                                    continue
                                try:
                                    location = str(winreg.QueryValueEx(child, "InstallLocation")[0]).strip()
                                except OSError:
                                    location = ""
                                if not location:
                                    try:
                                        uninstall = str(winreg.QueryValueEx(child, "UninstallString")[0]).strip()
                                        match = re.match(r'^"?(.+?\.exe)"?(?:\s|$)', uninstall, re.IGNORECASE)
                                        location = str(Path(match.group(1)).parent) if match else ""
                                    except OSError:
                                        location = ""
                                if location:
                                    locations.append(Path(location))
                        except OSError:
                            continue
            except OSError:
                continue
    return locations


def _console_candidates() -> list[Path]:
    explicit = os.environ.get("LDPLAYER_CONSOLE", "").strip()
    candidates = [Path(explicit)] if explicit else []
    for command in ("ldconsole.exe", "dnconsole.exe", "ldconsole", "dnconsole"):
        found = shutil.which(command)
        if found:
            candidates.append(Path(found))

    roots = [
        Path(r"C:\LDPlayer\LDPlayer14"),
        Path(r"C:\LDPlayer\LDPlayer9"),
        Path(r"C:\LDPlayer"),
        Path(r"D:\LDPlayer\LDPlayer14"),
        Path(r"D:\LDPlayer\LDPlayer9"),
        Path(r"D:\LDPlayer"),
        Path(r"C:\Program Files\LDPlayer\LDPlayer14"),
        Path(r"C:\Program Files\LDPlayer\LDPlayer9"),
        Path(r"C:\Program Files\ldplayer9box"),
    ]
    roots.extend(_registry_install_locations())
    for root in roots:
        for name in ("ldconsole.exe", "dnconsole.exe"):
            candidates.extend((root / name, root / "LDPlayer9" / name, root / "LDPlayer14" / name))
    return candidates


def find_console(required: bool = True) -> str:
    seen: set[str] = set()
    for candidate in _console_candidates():
        normalized = os.path.normcase(os.path.abspath(os.path.expandvars(str(candidate))))
        if normalized in seen:
            continue
        seen.add(normalized)
        if os.path.isfile(normalized):
            return normalized
    if required:
        raise RuntimeError(
            "LDPlayer console not found. Install LDPlayer or set LDPLAYER_CONSOLE to ldconsole.exe/dnconsole.exe."
        )
    return ""


def adb_path() -> str:
    explicit = os.environ.get("ADB_PATH", "").strip()
    if explicit:
        return explicit
    console_path = find_console(required=False)
    if console_path:
        bundled = Path(console_path).with_name("adb.exe")
        if bundled.is_file():
            return str(bundled)
    return shutil.which("adb") or "adb"


def adb(*args: str, timeout: int = 30) -> tuple[bool, str, str]:
    return run_cmd([adb_path(), *args], timeout=timeout)


def console(*args: str, timeout: int = 30) -> tuple[bool, str, str]:
    return run_cmd([find_console(), *args], timeout=timeout)


def list_instances() -> list[LDInstance]:
    ok, out, err = console("list2", timeout=20)
    if not ok:
        raise RuntimeError(f"LDPlayer list2 failed: {err or out}")
    instances: list[LDInstance] = []
    for raw in out.splitlines():
        parts = [part.strip() for part in raw.strip().split(",")]
        if len(parts) < 7 or not parts[0].isdigit():
            continue
        try:
            instances.append(
                LDInstance(
                    index=int(parts[0]),
                    name=parts[1],
                    top_window=int(parts[2] or 0),
                    bind_window=int(parts[3] or 0),
                    android_started=parts[4] in {"1", "2"},
                    pid=int(parts[5] or 0),
                    vbox_pid=int(parts[6] or 0),
                )
            )
        except ValueError:
            log(f"ignored malformed list2 row: {raw[:160]}")
    return instances


def instance_index(instance: str | int | None) -> int:
    if instance is None or str(instance).strip() == "":
        return 0
    raw = str(instance).strip()
    if raw.isdigit():
        return int(raw)
    for item in list_instances():
        if item.name.casefold() == raw.casefold():
            return item.index
    raise RuntimeError(f"LDPlayer instance not found: {raw}")


def default_instance() -> str:
    return os.environ.get("LDPLAYER_INSTANCE", "0").strip() or "0"


def default_adb_port(index: int) -> int:
    return 5555 + (int(index) * 2)


def parse_adb_port(device: str | None, default: int | None = None) -> int | None:
    if device:
        raw_device = str(device).strip()
        match = re.fullmatch(r"emulator-(\d+)", raw_device)
        if match:
            return int(match.group(1)) + 1
        match = re.search(r":(\d+)$", raw_device)
        if match:
            return int(match.group(1))
    if default is not None:
        return default
    raw_port = os.environ.get("LDPLAYER_ADB_PORT", "").strip()
    if raw_port.isdigit():
        return int(raw_port)
    raw_device = os.environ.get("ANDROID_DEVICE", "").strip()
    if raw_device and raw_device != device:
        return parse_adb_port(raw_device, default)
    return None


def _online_devices() -> set[str]:
    ok, out, _ = adb("devices", timeout=15)
    if not ok:
        return set()
    return {
        parts[0]
        for line in out.splitlines()[1:]
        if len(parts := line.split()) >= 2 and parts[1] == "device"
    }


def _device_candidates(adb_port: int) -> tuple[str, str]:
    console_port = adb_port - 1 if adb_port % 2 else adb_port
    return f"emulator-{console_port}", f"127.0.0.1:{adb_port}"


def resolve_device(adb_port: int, connect: bool = True) -> str:
    devices = _online_devices()
    for candidate in _device_candidates(adb_port):
        if candidate in devices:
            return candidate
    if connect:
        tcp_target = f"127.0.0.1:{adb_port}"
        adb("connect", tcp_target, timeout=15)
        devices = _online_devices()
        for candidate in _device_candidates(adb_port):
            if candidate in devices:
                return candidate
    return ""


def udid(adb_port: int) -> str:
    return resolve_device(adb_port, connect=False) or f"127.0.0.1:{adb_port}"


def adb_sh(adb_port: int, *args: str, timeout: int = 30) -> tuple[bool, str, str]:
    return adb("-s", udid(adb_port), "shell", *args, timeout=timeout)


def _boot_completed(adb_port: int) -> bool:
    ok, out, _ = adb_sh(adb_port, "getprop", "sys.boot_completed", timeout=10)
    return ok and out.strip() == "1"


def ensure_instance(instance: str | None = None, adb_port: int | None = None, wait_boot: bool = True) -> str:
    reference = instance or default_instance()
    index = instance_index(reference)
    adb_port = adb_port or default_adb_port(index)
    target = resolve_device(adb_port, connect=False)
    if target and (not wait_boot or _boot_completed(adb_port)):
        log(f"instance already online: {reference} at {target}")
        return target

    log(f"starting instance {reference} (index {index})")
    ok, out, err = console("launch", "--index", str(index), timeout=30)
    if not ok:
        raise RuntimeError(f"LDPlayer launch failed: {err or out}")

    deadline = time.time() + BOOT_WAIT
    last_message = "waiting for local ADB"
    while time.time() < deadline:
        target = resolve_device(adb_port, connect=True)
        if target:
            if not wait_boot or _boot_completed(adb_port):
                log(f"Android boot completed: {target}")
                return target
            last_message = f"ADB online at {target}; waiting for Android boot"
        time.sleep(CONNECT_RETRY_SLEEP)
    # Some LDPlayer installs only open the dnplayer UI through ldconsole launch.
    # Automatically click the rendered play button instead of requiring a human.
    log("ldconsole launch did not start the VM; trying automated UI play-button fallback")
    try:
        subprocess.run(
            [
                sys.executable,
                "-u",
                str(AUTO_START_SCRIPT),
                "--instance",
                str(index),
                "--timeout",
                str(int(BOOT_WAIT) + 60),
            ],
            cwd=str(Path(__file__).resolve().parent),
            timeout=int(BOOT_WAIT) + 90,
            check=True,
        )
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as exc:
        last_message = f"{last_message}; auto-start fallback failed: {exc}"
    target = resolve_device(adb_port, connect=True)
    if target and (not wait_boot or _boot_completed(adb_port)):
        log(f"Android boot completed after auto-start fallback: {target}")
        return target
    raise RuntimeError(
        f"LDPlayer did not become ready ({last_message}). The automatic UI starter was attempted; "
        "if it still fails, check LDPlayer settings and VirtualBox/Hyper-V compatibility."
    )


def stop_instance(instance: str | None = None, adb_port: int | None = None) -> None:
    reference = instance or default_instance()
    index = instance_index(reference)
    ok, out, err = console("quit", "--index", str(index), timeout=30)
    if not ok:
        raise RuntimeError(f"LDPlayer quit failed: {err or out}")
    log(f"stopped instance {reference} (index {index})")
    if adb_port:
        adb("disconnect", f"127.0.0.1:{adb_port}", timeout=10)


def android_proxy_host() -> str:
    """Return the host address reachable from the LDPlayer Android image."""
    return os.environ.get("ANDROID_PROXY_HOST", "198.18.0.1").strip() or "10.0.2.2"


def set_android_proxy(
    adb_port: int,
    proxy_port: int,
    proxy_host: str | None = None,
) -> tuple[bool, str]:
    """Point the Android global HTTP proxy at the local SOCKS5 bridge."""
    return adb_sh(
        adb_port,
        "settings",
        "put",
        "global",
        "http_proxy",
        f"{proxy_host or android_proxy_host()}:{proxy_port}",
        timeout=15,
    )


def clear_android_proxy(adb_port: int) -> tuple[bool, str]:
    return adb_sh(
        adb_port,
        "settings",
        "delete",
        "global",
        "http_proxy",
        timeout=15,
    )


def get_android_proxy(adb_port: int) -> str:
    ok, out, _ = adb_sh(adb_port, "settings", "get", "global", "http_proxy", timeout=15)
    return (out or "").strip()


def randomize_device_fingerprint(instance: str | int) -> dict[str, str]:
    """Rotate hardware identifiers before an instance is used for a new account."""
    index = instance_index(instance)
    manufacturer, model = FINGERPRINT_MODELS[(index + secrets.randbelow(len(FINGERPRINT_MODELS))) % len(FINGERPRINT_MODELS)]
    args = [
        "modify",
        "--index",
        str(index),
        "--imei",
        "auto",
        "--imsi",
        "auto",
        "--simserial",
        "auto",
        "--androidid",
        "auto",
        "--mac",
        "auto",
        "--manufacturer",
        manufacturer,
        "--model",
        model,
    ]
    ok, out, err = console(*args, timeout=60)
    if not ok:
        raise RuntimeError(f"LDPlayer fingerprint rotation failed: {err or out}")
    return {
        "manufacturer": manufacturer,
        "model": model,
        "rotatedAt": time.time(),
    }


def device_fingerprint(adb_port: int) -> dict[str, str]:
    """Read the environment identifiers that should stay stable for future login."""
    ok, android_id, _ = adb_sh(adb_port, "settings", "get", "secure", "android_id", timeout=15)
    _, sdk, _ = adb_sh(adb_port, "getprop", "ro.build.version.sdk", timeout=15)
    _, release, _ = adb_sh(adb_port, "getprop", "ro.build.version.release", timeout=15)
    _, model, _ = adb_sh(adb_port, "getprop", "ro.product.model", timeout=15)
    return {
        "android_id": android_id.strip() if ok else "",
        "sdk": sdk.strip(),
        "release": release.strip(),
        "model": model.strip(),
        "capturedAt": time.time(),
    }


def _instance_by_name_or_index(reference: str | int) -> LDInstance:
    wanted = str(reference).strip()
    for item in list_instances():
        if str(item.index) == wanted or item.name.casefold() == wanted.casefold():
            return item
    raise RuntimeError(f"LDPlayer instance not found: {reference}")


def create_disposable_instance(
    prefix: str = "gm-prod-",
    from_index: int = 0,
) -> LDInstance:
    """Copy a clean base instance so each account gets a disposable environment."""
    name = f"{prefix}{secrets.token_hex(5)}"
    ok, out, err = console("copy", "--name", name, "--from", str(from_index), timeout=300)
    if not ok:
        raise RuntimeError(f"LDPlayer copy failed: {err or out}")
    deadline = time.time() + 60
    while time.time() < deadline:
        try:
            return _instance_by_name_or_index(name)
        except RuntimeError:
            time.sleep(1)
    raise RuntimeError(f"LDPlayer did not register copied instance {name}")


def remove_instance(instance: str | int) -> None:
    index = instance_index(instance)
    ok, out, err = console("remove", "--index", str(index), timeout=120)
    if not ok:
        raise RuntimeError(f"LDPlayer remove failed: {err or out}")


def snapshot_environment(
    instance: str | int,
    snapshot_dir: str | os.PathLike = ".runtime/environments",
) -> str:
    """Stop the instance and write a full LDPlayer backup for later restore."""
    item = _instance_by_name_or_index(instance)
    index = item.index
    try:
        clear_android_proxy(default_adb_port(index))
    except Exception:
        pass
    if item.pid > 0 or item.android_started:
        try:
            stop_instance(str(index), default_adb_port(index))
        except RuntimeError:
            pass
    root = Path(snapshot_dir)
    root.mkdir(parents=True, exist_ok=True)
    safe = re.sub(r"[^a-zA-Z0-9_.-]", "_", str(index))
    target = root / f"env-{safe}-{time.strftime('%Y%m%d-%H%M%S')}.ldbk"
    ok, out, err = console(
        "backup",
        "--index",
        str(index),
        "--file",
        str(target),
        timeout=900,
    )
    if not ok:
        raise RuntimeError(f"LDPlayer backup failed: {err or out}")
    if not target.is_file() or target.stat().st_size <= 0:
        raise RuntimeError(f"LDPlayer backup produced an empty file: {target}")
    return str(target)


def restore_environment(
    snapshot_path: str | os.PathLike,
    base_instance: str | int = 0,
    prefix: str = "gm-prod-",
) -> LDInstance:
    """Create a disposable instance and restore a saved environment into it."""
    snapshot = Path(snapshot_path)
    if not snapshot.is_file():
        raise RuntimeError(f"Environment snapshot not found: {snapshot}")
    item = create_disposable_instance(prefix=prefix, from_index=int(instance_index(base_instance)))
    ok, out, err = console(
        "restore",
        "--index",
        str(item.index),
        "--file",
        str(snapshot),
        timeout=900,
    )
    if not ok:
        remove_instance(item.index)
        raise RuntimeError(f"LDPlayer restore failed: {err or out}")
    return item


def clean_appium_packages(adb_port: int) -> None:
    target = udid(adb_port)
    for package in APPIUM_PKGS:
        ok, out, err = adb("-s", target, "uninstall", package, timeout=45)
        if ok and "Success" in (out or err):
            log(f"uninstalled stale Appium package {package}")
    time.sleep(2)


def install_appium_packages(adb_port: int) -> None:
    if not appium_server_packages_ready(adb_port):
        log("Appium server packages are not installed; Appium will install its bundled APKs")


def appium_server_packages_ready(adb_port: int) -> bool:
    ok, out, _ = adb_sh(adb_port, "pm", "list", "packages", timeout=20)
    return ok and all(f"package:{package}" in out for package in APPIUM_PKGS[:2])


def _list_accounts(adb_port: int) -> list[str]:
    ok, out, _ = adb_sh(adb_port, "dumpsys", "account", timeout=20)
    return [line for line in out.splitlines() if "Account {name=" in line] if ok else []


def account_names(adb_port: int) -> list[str]:
    names: list[str] = []
    for line in _list_accounts(adb_port):
        match = re.search(r"Account \{name=([^,}]+)", line)
        if match and match.group(1) not in names:
            names.append(match.group(1))
    return names


def _dump_nodes(adb_port: int) -> list[tuple[str, int, int]]:
    ok, out, err = adb_sh(adb_port, "uiautomator", "dump", "/sdcard/_reset.xml", timeout=20)
    if not ok or "ERROR:" in out + err:
        return []
    ok, out, _ = adb("-s", udid(adb_port), "exec-out", "cat", "/sdcard/_reset.xml", timeout=15)
    if not ok:
        return []
    nodes = []
    for match in re.finditer(r"<node[^>]*>", out):
        attrs = dict(re.findall(r'([\w-]+)="([^"]*)"', match.group(0)))
        text = (attrs.get("text") or attrs.get("content-desc") or "").strip()
        bounds = list(map(int, re.findall(r"\d+", attrs.get("bounds", ""))))
        if text and len(bounds) == 4:
            nodes.append((text, (bounds[0] + bounds[2]) // 2, (bounds[1] + bounds[3]) // 2))
    return nodes


def _tap(adb_port: int, x: int, y: int) -> None:
    adb_sh(adb_port, "input", "tap", str(x), str(y), timeout=10)


def _is_remove_account(text: str) -> bool:
    return text.upper() == "REMOVE ACCOUNT" or bool(re.fullmatch(r"(移除|删除|刪除)[账帐帳][号户號戶]", text))


def remove_all_accounts(adb_port: int, max_rounds: int = 8, account_name: str = "") -> int:
    removed = 0
    for _ in range(max_rounds):
        names = account_names(adb_port)
        if not names or (account_name and account_name not in names):
            break
        ok, _, _ = adb_sh(adb_port, "am", "start", "-a", "android.settings.SYNC_SETTINGS", timeout=15)
        if not ok:
            break
        time.sleep(2.5)
        nodes = _dump_nodes(adb_port)
        account_row = next(
            ((x, y) for text, x, y in nodes if text == account_name or (not account_name and "@" in text)),
            None,
        )
        if not account_row:
            log("account row not found in settings UI")
            break
        _tap(adb_port, *account_row)
        time.sleep(2)
        nodes = _dump_nodes(adb_port)
        remove_button = next(((x, y) for text, x, y in nodes if _is_remove_account(text)), None)
        if not remove_button:
            log("REMOVE ACCOUNT button not found")
            break
        _tap(adb_port, *remove_button)
        time.sleep(2)
        confirms = [(x, y) for text, x, y in _dump_nodes(adb_port) if _is_remove_account(text)]
        if confirms:
            _tap(adb_port, *max(confirms, key=lambda item: item[1]))
            time.sleep(3)
        removed += 1
        log(f"requested account removal via UI (total {removed})")
    if removed:
        adb_sh(adb_port, "input", "keyevent", "KEYCODE_HOME", timeout=10)
    return removed


def remove_account_for_relogin(adb_port: int, account_name: str) -> bool:
    if account_name not in account_names(adb_port):
        log(f"account is not present before second login: {account_name}")
        return False
    removed = remove_all_accounts(adb_port, max_rounds=2, account_name=account_name)
    if account_name in account_names(adb_port):
        log(f"account still present after removal attempt: {account_name}")
        return False
    adb_sh(adb_port, "am", "force-stop", "com.google.android.gm", timeout=20)
    ok, out, err = adb_sh(adb_port, "pm", "clear", "com.google.android.gm", timeout=60)
    log(f"pm clear com.google.android.gm for second login: {(out or err).strip()[:80]}")
    return removed > 0 and ok


def factory_reset_google(adb_port: int) -> int:
    for package in GOOGLE_PKGS:
        adb_sh(adb_port, "am", "force-stop", package, timeout=20)
    log("force-stopped Google/Gmail apps")
    remove_all_accounts(adb_port)
    for package in GOOGLE_PKGS:
        _, out, err = adb_sh(adb_port, "pm", "clear", package, timeout=60)
        log(f"pm clear {package}: {(out or err).strip()[:80]}")
    for package in GOOGLE_PKGS:
        adb_sh(adb_port, "am", "force-stop", package, timeout=20)
    adb_sh(adb_port, "am", "kill-all", timeout=20)
    adb_sh(adb_port, "input", "keyevent", "KEYCODE_HOME", timeout=10)
    remaining = _list_accounts(adb_port)
    log(f"accounts remaining after reset: {len(remaining)}")
    return len(remaining)


def _google_accounts(adb_port: int) -> list[str] | None:
    """Read only the active account section, excluding history and other profiles."""
    ok, out, _ = adb_sh(adb_port, "dumpsys", "account", timeout=20)
    if ok:
        lines = iter(out.splitlines())
        for line in lines:
            header = re.fullmatch(r"Accounts:\s*(\d+)", line.strip())
            if not header:
                continue
            names = []
            for _ in range(int(header[1])):
                row = re.match(r"Account \{name=(.+?),\s*type=([^}]+)\}", next(lines, "").strip())
                if not row:
                    return None
                if row[2] == "com.google":
                    names.append(row[1])
            return names
    return None


def _cleanup_on_start(adb_port: int, cleanup: tuple[str, ...], warn: Callable[[str], None]) -> None:
    if "accounts" in cleanup:
        names = _google_accounts(adb_port)
        if names is None:
            warn("无法读取模拟器账号，已跳过账号清理")
        elif not names:
            log("未发现已有 Google 账号")
        else:
            for name in names:
                if not remove_all_accounts(adb_port, max_rounds=1, account_name=name):
                    adb_sh(adb_port, "input", "keyevent", "KEYCODE_HOME", timeout=10)
            remaining = _google_accounts(adb_port)
            if remaining is None:
                warn("无法确认 Google 账号清理结果")
            elif remaining:
                warn(f"仍有 {len(remaining)} 个 Google 账号，请在模拟器设置中核对")
            else:
                log(f"已从模拟器移除 {len(names)} 个 Google 账号")

    for key, packages in STARTUP_PACKAGES.items():
        if key not in cleanup:
            continue
        for package in packages:
            adb_sh(adb_port, "am", "force-stop", package, timeout=20)
            ok, out, err = adb_sh(adb_port, "pm", "clear", package, timeout=60)
            if ok and out.strip() == "Success":
                log(f"已清空 {package} 数据")
            else:
                warn(f"{package} 清空失败，{(err or out or '未收到成功响应')[:80]}")


def prepare_instance(
    instance: str | None = None,
    adb_port: int | None = None,
    *,
    cleanup: tuple[str, ...] = (),
    warn: Callable[[str], None] = log,
) -> str:
    """Wait for Android, then apply only the cleanup explicitly requested for this launch."""
    reference = instance or default_instance()
    adb_port = adb_port or default_adb_port(instance_index(reference))
    target = ensure_instance(reference, adb_port, wait_boot=True)
    if cleanup:
        log(f"实例 {reference} 已连接，正在执行启动清理")
        _cleanup_on_start(adb_port, cleanup, warn)
    else:
        log(f"instance {reference} connected at {target}; existing accounts and app data preserved")
    return target


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="LDPlayer lifecycle/reset control")
    parser.add_argument("action", choices=["list", "start", "stop", "status", "reset", "prepare", "clean-appium"])
    parser.add_argument("--instance", default=default_instance())
    parser.add_argument("--port", type=int)
    args = parser.parse_args()
    idx = instance_index(args.instance)
    port = args.port or default_adb_port(idx)

    if args.action == "list":
        for item in list_instances():
            print(item.to_dict())
    elif args.action == "start":
        print(ensure_instance(args.instance, port))
    elif args.action == "stop":
        stop_instance(args.instance, port)
    elif args.action == "reset":
        print(f"accounts remaining: {factory_reset_google(port)}")
    elif args.action == "prepare":
        print(prepare_instance(args.instance, port))
    elif args.action == "clean-appium":
        clean_appium_packages(port)
    else:
        print("online" if resolve_device(port, connect=False) else "offline", udid(port))
