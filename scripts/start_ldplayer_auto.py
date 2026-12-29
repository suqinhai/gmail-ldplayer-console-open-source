# -*- coding: utf-8 -*-
"""Fully automatic LDPlayer VM startup.

ldconsole launch only opens the dnplayer UI on some installs; the VM starts only
after the rendered play button is clicked. This helper detects that button by
screenshot and clicks it, then waits for Android/ADB to become ready.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from PIL import Image, ImageGrab

import ldplayer


user32 = ctypes.windll.user32


def _instance_pid(index: int) -> int:
    try:
        for item in ldplayer.list_instances():
            if item.index == index:
                return item.pid
    except Exception:
        pass
    return 0


def _window_rect_for_pid(pid: int) -> tuple[int, int, int, int] | None:
    if pid <= 0:
        return None
    script = (
        "$p = Get-Process -Id {pid} -ErrorAction SilentlyContinue; "
        "if ($p -and $p.MainWindowHandle -ne 0) {{ $p.MainWindowHandle }}"
    ).format(pid=pid)
    try:
        output = subprocess.run(
            ["powershell", "-NoProfile", "-Command", script],
            capture_output=True,
            text=True,
            timeout=10,
        ).stdout.strip()
        handle = int(output) if output else 0
    except (ValueError, subprocess.TimeoutExpired, OSError):
        return None
    if not handle:
        return None
    rect = ctypes.wintypes.RECT()
    user32.GetWindowRect.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.wintypes.RECT)]
    if not user32.GetWindowRect(handle, ctypes.byref(rect)):
        return None
    return rect.left, rect.top, rect.right, rect.bottom


def _main_handle_for_pid(pid: int) -> int:
    script = (
        "$p = Get-Process -Id {pid} -ErrorAction SilentlyContinue; "
        "if ($p -and $p.MainWindowHandle -ne 0) {{ $p.MainWindowHandle }}"
    ).format(pid=pid)
    try:
        output = subprocess.run(
            ["powershell", "-NoProfile", "-Command", script],
            capture_output=True,
            text=True,
            timeout=10,
        ).stdout.strip()
        return int(output) if output else 0
    except (ValueError, subprocess.TimeoutExpired, OSError):
        return 0


def _child_render_window(parent: int) -> int:
    user32.FindWindowExW.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_wchar_p]
    user32.FindWindowExW.restype = ctypes.c_void_p
    return user32.FindWindowExW(parent, None, "RenderWindow", None) or 0


def _rect_for_handle(handle: int) -> tuple[int, int, int, int] | None:
    if not handle:
        return None
    rect = ctypes.wintypes.RECT()
    user32.GetWindowRect.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.wintypes.RECT)]
    if not user32.GetWindowRect(handle, ctypes.byref(rect)):
        return None
    return rect.left, rect.top, rect.right, rect.bottom


def _post_click(handle: int, client_x: int, client_y: int) -> None:
    if not handle:
        return
    user32.PostMessageW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint, ctypes.c_void_p]
    user32.PostMessageW.restype = ctypes.c_bool
    lparam = ((client_y & 0xFFFF) << 16) | (client_x & 0xFFFF)
    user32.PostMessageW(handle, 0x0201, 1, lparam)
    time.sleep(0.08)
    user32.PostMessageW(handle, 0x0202, 0, lparam)


def _bright_play_button(rect: tuple[int, int, int, int]) -> tuple[int, int] | None:
    left, top, right, bottom = rect
    if right <= left or bottom <= top:
        return None
    image = ImageGrab.grab(bbox=(left, top, right, bottom)).convert("RGB")
    width, height = image.size
    scale = max(1, min(width, height) // 160)
    small = image.resize((max(1, width // scale), max(1, height // scale)))
    pixels = small.load()

    seen = set()
    components = []
    for y in range(small.height):
        for x in range(small.width):
            if (x, y) in seen:
                continue
            r, g, b = pixels[x, y]
            if r + g + b < 480:
                continue
            stack = [(x, y)]
            seen.add((x, y))
            points = []
            while stack:
                cx, cy = stack.pop()
                points.append((cx, cy))
                for dx, dy in ((-1, 0), (1, 0), (0, -1), (0, 1)):
                    nx, ny = cx + dx, cy + dy
                    if 0 <= nx < small.width and 0 <= ny < small.height and (nx, ny) not in seen:
                        nr, ng, nb = pixels[nx, ny]
                        if nr + ng + nb >= 380:
                            seen.add((nx, ny))
                            stack.append((nx, ny))
            if len(points) >= 12:
                xs = [px for px, _ in points]
                ys = [py for _, py in points]
                components.append((min(xs), min(ys), max(xs), max(ys), len(points)))

    candidates = [
        box
        for box in components
        if (box[2] - box[0]) * scale >= 35
        and (box[3] - box[1]) * scale >= 12
        and (box[2] + box[0]) / 2 >= small.width * 0.35
        and (box[2] + box[0]) / 2 <= small.width * 0.65
        and (box[3] + box[1]) / 2 >= small.height * 0.42
        and (box[3] + box[1]) / 2 <= small.height * 0.70
    ]
    if not candidates:
        return None
    candidates.sort(key=lambda box: box[4], reverse=True)
    x0, y0, x1, y1, _ = candidates[0]
    return (
        left + (((x0 + x1) // 2) * scale),
        top + (((y0 + y1) // 2) * scale),
    )


def _ldplayer_ready(index: int) -> bool:
    try:
        for item in ldplayer.list_instances():
            if item.index == index:
                return item.vbox_pid > 0 and item.android_started
    except Exception:
        return False
    try:
        ok, out, _ = ldplayer.adb("devices", timeout=10)
        if not ok or f"emulator-{5554 + index * 2}" not in out:
            return False
        ok, boot, _ = ldplayer.adb_sh(5555 + index * 2, "getprop", "sys.boot_completed", timeout=10)
        return ok and boot.strip() == "1"
    except Exception:
        return False


def start_instance(index: int = 0, timeout: int = 240) -> str:
    index = int(index)
    if _ldplayer_ready(index):
        return f"instance {index} already ready"

    # A lingering dnplayer window can show a stale UI that never starts the VM.
    stale_pid = _instance_pid(index)
    if stale_pid > 0:
        subprocess.run(["taskkill", "/PID", str(stale_pid), "/F"], capture_output=True, timeout=15)
        time.sleep(2)
    ldplayer.console("launch", "--index", str(index), timeout=30)

    deadline = time.time() + 30
    rect = None
    while time.time() < deadline:
        rect = _window_rect_for_pid(_instance_pid(index))
        if rect:
            break
        time.sleep(1)
    if not rect:
        raise RuntimeError("LDPlayer window did not appear after launch")

    clicked = False
    click_deadline = time.time() + 60
    while time.time() < click_deadline:
        if _ldplayer_ready(index):
            return f"instance {index} started and Android ready"
        center = _bright_play_button(rect)
        if center:
            pid = _instance_pid(index)
            main_handle = _main_handle_for_pid(pid)
            target_handle = _child_render_window(main_handle) or main_handle
            target_rect = _rect_for_handle(target_handle) or rect
            client_x = center[0] - target_rect[0]
            client_y = center[1] - target_rect[1]
            _post_click(target_handle, client_x, client_y)
            clicked = True
            print(
                f"[auto-ld] clicked play button at {center} (handle={target_handle}, client={client_x},{client_y})",
                flush=True,
            )
        time.sleep(3)
        rect = _window_rect_for_pid(_instance_pid(index)) or rect

    if not clicked:
        raise RuntimeError("Could not locate the LDPlayer play button automatically")
    wait_deadline = time.time() + max(60, timeout - 60)
    while time.time() < wait_deadline:
        if _ldplayer_ready(index):
            return f"instance {index} started and Android ready"
        time.sleep(5)
    raise RuntimeError("LDPlayer window opened but VM/ADB did not become ready in time")


if __name__ == "__main__":
    parser = __import__("argparse").ArgumentParser(description="Auto start LDPlayer instance")
    parser.add_argument("--instance", type=int, default=int(os.environ.get("LDPLAYER_INSTANCE", "0")))
    parser.add_argument("--timeout", type=int, default=240)
    args = parser.parse_args()
    print(start_instance(args.instance, args.timeout), flush=True)
