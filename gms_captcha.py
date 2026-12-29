"""Screenshot-based reCAPTCHA solver for GMS WebView pages.

GMS sign-in flows in LDPlayer do not expose a WebView DevTools socket, so CDP
cannot reach their DOM.  This module instead reads the screen through adb,
extracts the challenge grid with the same white-line detection used by the
recognizer package, classifies the tiles with local models, and taps the
resulting screen coordinates.
"""

from __future__ import annotations

import base64
import io
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any, Callable

import cv2
import numpy as np
from PIL import Image

try:
    from config import ADB_PATH, RECAPTCHA_SOLVE_ROUNDS, RECAPTCHA_USE_RECOGNIZER
except Exception:  # pragma: no cover - standalone import path
    ADB_PATH = os.environ.get("ADB_PATH", "adb")
    RECAPTCHA_SOLVE_ROUNDS = int(os.environ.get("RECAPTCHA_SOLVE_ROUNDS", "8") or "8")
    RECAPTCHA_USE_RECOGNIZER = os.environ.get("RECAPTCHA_USE_RECOGNIZER", "1").lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


_OCR_ENGINE: Any | None = None
_RECOGNIZER: Any | None = None


def _log(message: str) -> None:
    print(message, flush=True)


def _adb() -> str:
    return ADB_PATH or "adb"


def adb_device(adb_port: int) -> str:
    return f"127.0.0.1:{adb_port}"


def adb_screenshot(device: str) -> bytes:
    """Capture a PNG without PowerShell text redirection."""
    proc = subprocess.run(
        [_adb(), "-s", device, "exec-out", "screencap", "-p"],
        capture_output=True,
        timeout=30,
    )
    if proc.returncode != 0 or not proc.stdout:
        raise RuntimeError(f"screencap failed on {device}: {(proc.stderr or b'').decode(errors='replace')[:200]}")
    return proc.stdout


def adb_tap(device: str, x: int, y: int) -> bool:
    subprocess.run(
        [_adb(), "-s", device, "shell", "input", "tap", str(int(x)), str(int(y))],
        capture_output=True,
        timeout=20,
    )
    time.sleep(0.35)
    return True


def _ocr() -> Any:
    global _OCR_ENGINE
    if _OCR_ENGINE is None:
        from rapidocr_onnxruntime import RapidOCR

        _OCR_ENGINE = RapidOCR()
    return _OCR_ENGINE


def ocr_boxes(screenshot: bytes) -> list[dict[str, Any]]:
    """Run OCR on a screenshot and return normalized text boxes."""
    image = np.array(Image.open(io.BytesIO(screenshot)).convert("RGB"))
    result, _ = _ocr()(image)
    boxes: list[dict[str, Any]] = []
    if not result:
        return boxes
    for box, text, score in result:
        xs = [float(point[0]) for point in box]
        ys = [float(point[1]) for point in box]
        boxes.append(
            {
                "text": str(text),
                "score": float(score),
                "x0": min(xs),
                "x1": max(xs),
                "y0": min(ys),
                "y1": max(ys),
            }
        )
    return boxes


def ocr_lines(boxes: list[dict[str, Any]]) -> list[str]:
    """Group OCR boxes into approximate text lines ordered top-to-bottom."""
    ordered = sorted(boxes, key=lambda box: (box["y0"], box["x0"]))
    lines: list[list[dict[str, Any]]] = []
    for box in ordered:
        if not lines or abs(box["y0"] - lines[-1][-1]["y0"]) > 14:
            lines.append([box])
        else:
            lines[-1].append(box)
    return [" ".join(box["text"] for box in line).strip() for line in lines]


def _grid_shape(coords: list[tuple[int, int]]) -> tuple[int, int] | None:
    """Return (rows, cols) when the centers form a 3x3 or 4x4 grid."""
    if len(coords) not in (9, 16):
        return None
    xs = sorted({int(round(x)) for x, _ in coords})
    ys = sorted({int(round(y)) for _, y in coords})
    if len(xs) != len(ys):
        return None
    if len(xs) not in (3, 4):
        return None
    spacing_x = [xs[i + 1] - xs[i] for i in range(len(xs) - 1)]
    spacing_y = [ys[i + 1] - ys[i] for i in range(len(ys) - 1)]
    if not spacing_x or not spacing_y:
        return None
    median_x = sorted(spacing_x)[len(spacing_x) // 2]
    median_y = sorted(spacing_y)[len(spacing_y) // 2]
    if min(spacing_x) < median_x * 0.55 or min(spacing_y) < median_y * 0.55:
        return None
    if max(spacing_x) > median_x * 1.8 or max(spacing_y) > median_y * 1.8:
        return None
    return len(ys), len(xs)


def _detect_grid(screenshot: bytes) -> tuple[list[bytes], list[tuple[int, int]], int] | None:
    """Extract 9/16 tile images and their screen-center coordinates."""
    try:
        from recognizer.components.image_processor import handle_single_image

        for area_captcha in (False, True):
            try:
                images, coords = handle_single_image(screenshot, area_captcha)
            except Exception:
                continue
            shape = _grid_shape(coords)
            if shape and len(images) == shape[0] * shape[1]:
                return images, coords, shape[0]
    except Exception as exc:
        _log(f"[gms-captcha] recognizer grid split unavailable: {exc}")

    # Fallback: find the largest square card in the middle of the screen and
    # split it into equal cells.  This covers screenshots without white lines.
    try:
        image = np.array(Image.open(io.BytesIO(screenshot)).convert("RGB"))
        height, width = image.shape[:2]
        gray = cv2.cvtColor(image, cv2.COLOR_RGB2GRAY)
        for threshold in (254, 250, 245, 240, 230):
            _, binary = cv2.threshold(gray, threshold, 255, cv2.THRESH_BINARY)
            contours, _ = cv2.findContours(binary, cv2.RETR_TREE, cv2.CHAIN_APPROX_NONE)
            candidates = []
            for contour in contours:
                x, y, w, h = cv2.boundingRect(contour)
                area = cv2.contourArea(contour)
                if area < 40_000 or w < 150 or h < 150:
                    continue
                if x < width * 0.12 or y < height * 0.08 or x + w > width * 0.88 or y + h > height * 0.96:
                    continue
                if not 0.85 <= w / h <= 1.18:
                    continue
                candidates.append((area, x, y, w, h))
            if not candidates:
                continue
            _, x, y, w, h = max(candidates)
            # Prefer 3x3 for the common image-select task; 4x4 is used when
            # the card is visibly wider and the recognizer reports it.
            cols = 3 if w <= 900 else 4
            cell_w = w // cols
            cell_h = h // cols
            images: list[bytes] = []
            coords: list[tuple[int, int]] = []
            for row in range(cols):
                for col in range(cols):
                    left = x + col * cell_w
                    top = y + row * cell_h
                    right = min(width, left + cell_w)
                    bottom = min(height, top + cell_h)
                    crop = image[top:bottom, left:right]
                    ok, encoded = cv2.imencode(".jpg", cv2.cvtColor(crop, cv2.COLOR_RGB2BGR))
                    if not ok:
                        continue
                    images.append(encoded.tobytes())
                    coords.append((left + cell_w // 2, top + cell_h // 2))
            if len(images) == cols * cols:
                return images, coords, cols
    except Exception as exc:
        _log(f"[gms-captcha] grid fallback failed: {exc}")
    return None


def _selected_tiles(screenshot: bytes, coords: list[tuple[int, int]], cols: int) -> set[int]:
    """Detect blue-highlighted reCAPTCHA cells from the screenshot border."""
    try:
        image = np.array(Image.open(io.BytesIO(screenshot)).convert("RGB"))
        height, width = image.shape[:2]
        xs = sorted({round(x) for x, _ in coords})
        ys = sorted({round(y) for _, y in coords})
        if len(xs) != cols or len(ys) != cols:
            return set()
        spacing_x = min(xs[i + 1] - xs[i] for i in range(cols - 1))
        spacing_y = min(ys[i + 1] - ys[i] for i in range(cols - 1))
        side = max(1, int(min(spacing_x, spacing_y) * 0.82))
        selected: set[int] = set()
        for index, (cx, cy) in enumerate(coords):
            left = max(0, cx - side // 2)
            top = max(0, cy - side // 2)
            right = min(width, cx + side // 2)
            bottom = min(height, cy + side // 2)
            if right - left < 20 or bottom - top < 20:
                continue
            border = np.concatenate(
                [
                    image[top : top + 6, left:right].reshape(-1, 3),
                    image[bottom - 6 : bottom, left:right].reshape(-1, 3),
                    image[top:bottom, left : left + 6].reshape(-1, 3),
                    image[top:bottom, right - 6 : right].reshape(-1, 3),
                ]
            )
            if border.size == 0:
                continue
            r = border[:, 0].astype(int)
            g = border[:, 1].astype(int)
            b = border[:, 2].astype(int)
            blue = (b > 100) & (b > r + 25) & (b > g + 15)
            if float(blue.sum()) / len(border) > 0.22:
                selected.add(index)
        return selected
    except Exception:
        return set()


def _target_from_text(text: str) -> str:
    low = text.lower()
    for prefix in (
        "select all images with a ",
        "select all images with an ",
        "select all images containing ",
        "select all squares with ",
        "select all images with ",
        "select all ",
    ):
        if prefix in low:
            return text[low.index(prefix) + len(prefix) :].strip(" .:\n")
    return ""


def _singular(value: str) -> str:
    cleaned = value.strip().lower()
    if cleaned.endswith("ies") and len(cleaned) > 3:
        return cleaned[:-3] + "y"
    if cleaned.endswith("s") and not cleaned.endswith("ss"):
        return cleaned[:-1]
    return cleaned


def _classify(tile_images: list[bytes], target: str, cols: int) -> list[int]:
    if not target:
        return []
    picks: list[int] = []
    if RECAPTCHA_USE_RECOGNIZER:
        try:
            global _RECOGNIZER
            if _RECOGNIZER is None:
                import recognizer

                _RECOGNIZER = recognizer.Detector()
                _RECOGNIZER.detection_models.check_loaded()
            response, _ = _RECOGNIZER.detect(target, tile_images, area_captcha=(cols == 4))
            picks = [i for i, selected in enumerate(response) if selected]
            _log(f"[gms-captcha] recognizer target={target!r} picks={picks}")
        except Exception as exc:
            _log(f"[gms-captcha] recognizer classify failed: {exc}")

    if picks:
        return picks

    try:
        import captcha_solver

        tiles = [
            {
                "index": index,
                "dom_index": index,
                "base64": base64.b64encode(tile).decode("ascii"),
            }
            for index, tile in enumerate(tile_images)
        ]
        yolo = captcha_solver._classify_yolo(tiles, target)
        clip = captcha_solver._classify_clip(tiles, target)
        votes: dict[int, int] = {}
        for index in yolo:
            votes[index] = votes.get(index, 0) + 1
        for index in clip:
            votes[index] = votes.get(index, 0) + 1
        picks = [index for index, count in votes.items() if count >= 2]
        if not picks:
            picks = sorted(set(yolo + clip))
        _log(f"[gms-captcha] yolo={yolo} clip={clip} picks={picks}")
    except Exception as exc:
        _log(f"[gms-captcha] yolo/clip fallback failed: {exc}")
    return picks


def _find_box(boxes: list[dict[str, Any]], patterns: tuple[str, ...]) -> dict[str, Any] | None:
    for box in boxes:
        low = box["text"].lower()
        if any(pattern.lower() in low for pattern in patterns):
            return box
    return None


def _click_box(device: str, box: dict[str, Any], offset_x: int = 0, click: Callable[[int, int], bool] | None = None) -> None:
    x = int((box["x0"] + box["x1"]) / 2) + offset_x
    y = int((box["y0"] + box["y1"]) / 2)
    if click:
        click(x, y)
    else:
        adb_tap(device, x, y)
    time.sleep(1.0)


def solve_gms_captcha(
    adb_port: int,
    timeout: int = 240,
    max_rounds: int | None = None,
    debug_dir: str | Path | None = None,
    click: Callable[[int, int], bool] | None = None,
) -> bool:
    """Solve a reCAPTCHA rendered in a GMS WebView and return when the flow moves on."""
    device = adb_device(adb_port)
    max_rounds = max_rounds or RECAPTCHA_SOLVE_ROUNDS
    deadline = time.time() + timeout
    round_no = 0
    last_text = ""
    debug_root = Path(debug_dir) if debug_dir else None
    if debug_root:
        debug_root.mkdir(parents=True, exist_ok=True)

    while time.time() < deadline:
        try:
            screenshot = adb_screenshot(device)
        except Exception as exc:
            _log(f"[gms-captcha] screenshot failed: {exc}")
            time.sleep(2)
            continue
        if debug_root:
            (debug_root / f"gms_captcha_{round_no}.png").write_bytes(screenshot)

        boxes = ocr_boxes(screenshot)
        lines = ocr_lines(boxes)
        joined = " ".join(lines).lower()

        if "select all" in joined or "none left" in joined or "more images" in joined:
            detected = _detect_grid(screenshot)
            if detected:
                tile_images, coords, cols = detected
                instruction = next((line for line in lines if "select all" in line.lower()), joined)
                target = _target_from_text(instruction)
                _log(
                    f"[gms-captcha] grid round={round_no} cols={cols} coords={coords} "
                    f"instruction={instruction!r} target={target!r}"
                )
                picks = _classify(tile_images, target, cols)
                selected = _selected_tiles(screenshot, coords, cols)
                _log(f"[gms-captcha] selected={sorted(selected)} picks={picks}")
                clicked_any = False
                for index in picks:
                    if index in selected:
                        continue
                    if 0 <= index < len(coords):
                        x, y = coords[index]
                        if click:
                            click(x, y)
                        else:
                            adb_tap(device, x, y)
                        clicked_any = True
                if not clicked_any and not picks and "none left" not in joined:
                    # No model agreed; do not blindly click every cell.
                    _log("[gms-captcha] no clear picks; waiting for next screenshot")
                    time.sleep(2)
                    continue

                verify = _find_box(boxes, ("verify", "skip", "next"))
                if verify:
                    _click_box(device, verify, click=click)
                else:
                    # Standard reCAPTCHA places the submit control below the
                    # grid at the right edge.  Fall back to that corner.
                    max_x = max(x for x, _ in coords)
                    max_y = max(y for _, y in coords)
                    fallback_x = min(1600, max_x + 120)
                    fallback_y = min(900, max_y + 55)
                    if click:
                        click(fallback_x, fallback_y)
                    else:
                        adb_tap(device, fallback_x, fallback_y)
                round_no += 1
                time.sleep(4)
                continue
            time.sleep(2)
            continue

        robot_box = _find_box(
            boxes,
            ("i'm not a robot", "i’m not a robot", "confirm you're not a robot", "confirm you’re not a robot", "not a robot"),
        )
        if robot_box:
            _log("[gms-captcha] clicking reCAPTCHA checkbox")
            if click:
                x = int((robot_box["x0"] + robot_box["x1"]) / 2) - 45
                y = int((robot_box["y0"] + robot_box["y1"]) / 2)
                click(x, y)
            else:
                adb_tap(device, int(robot_box["x0"]) - 45, int((robot_box["y0"] + robot_box["y1"]) / 2))
            time.sleep(4)
            continue

        if "expired" in joined or "try again" in joined or "restart" in joined:
            retry = _find_box(boxes, ("try again", "restart", "reload"))
            if retry:
                _click_box(device, retry, click=click)
                time.sleep(3)
                continue

        if round_no > 0 and not any(
            marker in joined
            for marker in ("not a robot", "select all", "recaptcha", "verify it's you", "verify it’s you")
        ):
            _log("[gms-captcha] reCAPTCHA page is gone; solve accepted")
            return True

        if joined != last_text:
            _log(f"[gms-captcha] waiting: {joined[:180]}")
            last_text = joined
        if round_no >= max_rounds:
            _log("[gms-captcha] max rounds reached")
            return False
        time.sleep(2)
    _log("[gms-captcha] timeout")
    return False


__all__ = [
    "adb_screenshot",
    "adb_tap",
    "ocr_boxes",
    "solve_gms_captcha",
]
