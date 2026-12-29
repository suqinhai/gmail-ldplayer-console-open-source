"""Chrome DevTools Protocol driver for Google reCAPTCHA v2/Enterprise challenges.

The GMS sign-in flows in LDPlayer are driven by the installed Chrome app.  Appium
cannot see the WebView content reliably, so this module controls the Chrome
targets directly through CDP, extracts the tile images from the bframe canvas,
and solves the grid with either a local CLIP/YOLO model or an external 2captcha
account when a key is configured.
"""

from __future__ import annotations

import base64
import io
import json
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any

import requests
import websocket
from PIL import Image

try:
    from config import ADB_PATH, CAPSOLVER_API_KEY, RECAPTCHA_USE_RECOGNIZER, TWOCAPTCHA_API_KEY
except Exception:  # pragma: no cover - imported by standalone tools too
    ADB_PATH = os.environ.get("ADB_PATH", "adb")
    CAPSOLVER_API_KEY = os.environ.get("CAPSOLVER_API_KEY", "")
    TWOCAPTCHA_API_KEY = os.environ.get("TWOCAPTCHA_API_KEY", "")
    RECAPTCHA_USE_RECOGNIZER = os.environ.get("RECAPTCHA_USE_RECOGNIZER", "1").lower() in {"1", "true", "yes", "on"}


DEBUG_WS_ORIGIN = False
_CLIP_SESSIONS: dict | None = None
_YOLO_NET = None
_RECOGNIZER_DETECTOR = None


def _log(message: str) -> None:
    print(message, flush=True)


def _adb() -> str:
    return ADB_PATH or "adb"


class CdpSession:
    def __init__(self, ws_url: str, timeout: float = 15.0):
        self._attached = False
        self._session_id = None
        self._seq = 0
        if ws_url.startswith("attached://"):
            target_id = ws_url.split("://", 1)[1]
            self._attached = True
            self.ws = websocket.create_connection(
                _browser_ws_url(), timeout=timeout, suppress_origin=True
            )
            attach = self._send_raw("Target.attachToTarget", {"targetId": target_id, "flatten": True})
            self._session_id = attach.get("result", {}).get("sessionId")
        else:
            self.ws = websocket.create_connection(ws_url, timeout=timeout, suppress_origin=True)

    def _send_raw(self, method: str, params: dict | None = None) -> dict:
        self._seq += 1
        payload: dict[str, Any] = {"id": self._seq, "method": method, "params": params or {}}
        if self._attached and self._session_id is not None:
            payload["sessionId"] = self._session_id
        self.ws.send(json.dumps(payload))
        while True:
            message = json.loads(self.ws.recv())
            if message.get("id") == self._seq:
                return message

    def call(self, method: str, params: dict | None = None) -> dict:
        return self._send_raw(method, params)

    def evaluate(self, expression: str, context_id: int | None = None) -> Any:
        params: dict[str, Any] = {
            "expression": expression,
            "returnByValue": True,
            "awaitPromise": True,
        }
        if context_id is not None:
            params["contextId"] = context_id
        result = self.call("Runtime.evaluate", params)
        if "exceptionDetails" in result.get("result", {}):
            return None
        return result.get("result", {}).get("result", {}).get("value")

    def close(self) -> None:
        try:
            self.ws.close()
        except Exception:
            pass


def _browser_ws_url(port: int = 9222) -> str:
    return requests.get(f"http://127.0.0.1:{port}/json/version", timeout=5).json()["webSocketDebuggerUrl"]


def _browser_targets(port: int = 9222) -> list[dict]:
    try:
        session = CdpSession(_browser_ws_url(port))
        result = session.call("Target.getTargets")
        session.close()
    except Exception:
        return []
    out = []
    for target in result.get("result", {}).get("targetInfos", []):
        out.append(
            {
                "id": target.get("targetId"),
                "parentId": target.get("parentId", ""),
                "type": target.get("type"),
                "title": target.get("title", ""),
                "url": target.get("url", ""),
                "webSocketDebuggerUrl": f"attached://{target.get('targetId')}",
            }
        )
    return out


def _targets(port: int = 9222) -> list[dict]:
    try:
        return requests.get(f"http://127.0.0.1:{port}/json/list", timeout=5).json()
    except Exception:
        return []


def ensure_chrome_debug(device: str = "", adb_port: int | None = None, port: int = 9222) -> bool:
    """Make sure Chrome is running and its DevTools endpoint is forwarded."""
    device = device or os.environ.get("ANDROID_DEVICE", "")
    if not device and adb_port:
        device = f"127.0.0.1:{adb_port}"
    if device:
        subprocess.run(
            [_adb(), "-s", device, "shell", "am", "start", "-n", "com.android.chrome/org.chromium.chrome.browser.ChromeTabbedActivity"],
            capture_output=True,
            timeout=30,
        )
        subprocess.run(
            [_adb(), "-s", device, "forward", f"tcp:{port}", "localabstract:chrome_devtools_remote"],
            capture_output=True,
            timeout=15,
        )
    deadline = time.time() + 20
    while time.time() < deadline:
        if _targets(port):
            return True
        time.sleep(1)
    return False


def _open_page(port: int, url: str) -> str | None:
    try:
        version = requests.get(f"http://127.0.0.1:{port}/json/version", timeout=5).json()
    except Exception:
        return None
    session = CdpSession(version["webSocketDebuggerUrl"])
    result = session.call("Target.createTarget", {"url": url})
    session.close()
    return result.get("result", {}).get("targetId")


def _page_ws(target_id: str, port: int = 9222) -> str | None:
    for target in _targets(port):
        if target.get("id") == target_id:
            return target.get("webSocketDebuggerUrl")
    return None


def find_captcha(port: int = 9222) -> tuple[dict | None, dict | None, dict | None]:
    """Return (page, anchor, bframe) targets for a live reCAPTCHA challenge."""
    targets = _targets(port)
    ids = {t.get("id") for t in targets}
    for target in _browser_targets(port):
        if target.get("id") not in ids:
            targets.append(target)
    pages = [
        t
        for t in targets
        if t.get("type") == "page"
        and "challenge/recaptcha" in t.get("url", "")
        and "sessionexpired" not in t.get("url", "")
    ]
    anchors = [t for t in targets if t.get("type") == "iframe" and "/anchor?" in t.get("url", "")]
    bframes = [t for t in targets if t.get("type") == "iframe" and "/bframe?" in t.get("url", "")]
    for page in pages:
        page_id = page.get("id")
        page_anchors = [t for t in anchors if t.get("parentId") == page_id]
        page_bframes = [t for t in bframes if t.get("parentId") == page_id]
        if page_bframes:
            return page, (page_anchors[0] if page_anchors else anchors[0]), page_bframes[0]
    if not pages:
        return None, None, None
    return pages[0], (anchors[0] if anchors else None), (bframes[0] if bframes else None)


def _extract_challenge(session: CdpSession) -> dict | None:
    expr = r"""
    (() => {
      const root = document.querySelector('#rc-imageselect');
      if (!root) return null;
      const table = document.querySelector('table[class*=rc-imageselect-table]');
      const cols = table && table.className.includes('44') ? 4 : 3;
      const tiles = [];
      const tds = [...document.querySelectorAll('td.rc-imageselect-tile')];
      for (const td of tds) {
        const w = td.querySelector('.rc-image-tile-wrapper');
        const img = td.querySelector('img.rc-image-tile-33, img.rc-image-tile-44, img.rc-image-tile-11');
        if (!w || !img) continue;
        const wr = w.getBoundingClientRect();
        const ir = img.getBoundingClientRect();
        if (!wr.width || !wr.height) continue;
        const k = img.naturalWidth / ir.width || 1;
        const sx = Math.abs(ir.left - wr.left) * k;
        const sy = Math.abs(ir.top - wr.top) * k;
        const c = document.createElement('canvas');
        c.width = Math.round(wr.width * 2);
        c.height = Math.round(wr.height * 2);
        c.getContext('2d').drawImage(img, sx, sy, wr.width * k, wr.height * k, 0, 0, c.width, c.height);
        tiles.push({
          index: tiles.length,
          dom_index: Number(td.id),
          is_new: !!img.className.match(/rc-image-tile-(33|44)/),
          base64: c.toDataURL('image/png').split(',')[1] || '',
          rect: {x: wr.x, y: wr.y, w: wr.width, h: wr.height}
        });
      }
      const verify = document.getElementById('recaptcha-verify-button');
      const vrect = verify ? verify.getBoundingClientRect().toJSON() : null;
      return {
        text: document.body.innerText || '',
        cols: cols,
        tiles: tiles,
        verify: vrect ? {x: vrect.x, y: vrect.y, w: vrect.width, h: vrect.height} : null,
        selected: [...document.querySelectorAll('td.rc-imageselect-dynamic-selected')].map(e => e.id),
        dynamic: /new images|none left/i.test(document.body.innerText || ''),
        scrollHeight: document.documentElement.scrollHeight,
        clientHeight: document.documentElement.clientHeight,
        scrollY: window.scrollY,
      };
    })()
    """
    return session.evaluate(expr)


def _instruction(challenge: dict) -> str:
    text = str(challenge.get("text") or "")
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    for i, line in enumerate(lines):
        low = line.lower()
        if "select all" in low:
            for j in range(i + 1, min(i + 3, len(lines))):
                candidate = lines[j]
                if candidate.lower() not in {"click verify once there are none left."}:
                    return f"{line} {candidate}".strip()
            return line
    return text[:200]


def _target_object(instruction: str) -> str:
    low = instruction.lower()
    for prefix in (
        "select all images with a",
        "select all images with an",
        "select all squares with",
        "select all images containing",
        "select all images with",
        "select all",
    ):
        if prefix in low:
            return instruction[low.index(prefix) + len(prefix) :].strip(" .:\n")
    return instruction


def _singular(target: str) -> str:
    value = target.strip().lower()
    if value.endswith("ies"):
        return value[:-3] + "y"
    if value.endswith("s") and not value.endswith("ss"):
        return value[:-1]
    return value


def _load_clip() -> tuple[Any, Any, Any, Any] | None:
    global _CLIP_SESSIONS
    if _CLIP_SESSIONS is not None:
        return _CLIP_SESSIONS
    try:
        import numpy as np
        import onnxruntime as ort
        from onnx_clip import Preprocessor, Tokenizer

        data_dir = Path(__file__).resolve().parent / ".runtime" / "models" / "clip"
        image_path = data_dir / "clip_image_model_vitb32.onnx"
        text_path = data_dir / "clip_text_model_vitb32.onnx"
        if not image_path.is_file() or not text_path.is_file():
            # Fall back to the files bundled by onnx_clip when available.
            pkg_dir = Path(os.path.dirname(ort.__file__)).parent / "onnx_clip" / "data"
            image_path = pkg_dir / "clip_image_model_vitb32.onnx"
            text_path = pkg_dir / "clip_text_model_vitb32.onnx"
        if not image_path.is_file() or not text_path.is_file():
            return None
        image_session = ort.InferenceSession(str(image_path), providers=ort.get_available_providers())
        text_session = ort.InferenceSession(str(text_path), providers=ort.get_available_providers())
        image_input = image_session.get_inputs()[0].name
        _CLIP_SESSIONS = (image_session, text_session, Preprocessor(), Tokenizer(), image_input)
        return _CLIP_SESSIONS
    except Exception as exc:
        _log(f"[captcha] CLIP unavailable: {exc}")
        return None


def _download_clip_models() -> bool:
    dest = Path(__file__).resolve().parent / ".runtime" / "models" / "clip"
    dest.mkdir(parents=True, exist_ok=True)
    files = {
        "clip_image_model_vitb32.onnx": "https://www.modelscope.cn/models/cix/ai_model_hub_25_Q3/resolve/master/models/Generative_AI/Image_to_Text/onnx_clip/model/clip_visual.onnx",
        "clip_text_model_vitb32.onnx": "https://www.modelscope.cn/models/cix/ai_model_hub_25_Q3/resolve/master/models/Generative_AI/Image_to_Text/onnx_clip/model/clip_text_model_vitb32.onnx",
    }
    for name, url in files.items():
        path = dest / name
        if path.is_file() and path.stat().st_size > 1_000_000:
            continue
        _log(f"[captcha] downloading CLIP model {name} (one-time ~600MB)")
        try:
            with requests.get(url, stream=True, timeout=600) as response:
                response.raise_for_status()
                tmp = path.with_suffix(".part")
                with open(tmp, "wb") as handle:
                    for chunk in response.iter_content(1024 * 256):
                        handle.write(chunk)
                tmp.replace(path)
        except Exception as exc:
            _log(f"[captcha] CLIP download failed: {exc}")
            return False
    return True


def _classify_clip(tiles: list[dict], target: str) -> list[int]:
    loaded = _load_clip()
    if not loaded:
        return []
    image_session, text_session, preprocessor, tokenizer, image_input = loaded
    try:
        import numpy as np
        from PIL import Image

        object_singular = _singular(target)
        negative_labels = [
            "bus",
            "car",
            "truck",
            "train",
            "bicycle",
            "motorcycle",
            "boat",
            "airplane",
            "traffic light",
            "fire hydrant",
            "parking meter",
            "stop sign",
            "crosswalk",
            "pedestrian",
            "tree",
            "building",
            "street",
            "sign",
            "animal",
            "mountain",
            "bridge",
            "chimney",
            "palm tree",
            "stairs",
            "tractor",
            "taxi",
        ]
        labels = [f"a photo of a {object_singular}"]
        labels.extend(f"a photo of a {name}" for name in negative_labels if name != object_singular)
        text_emb = text_session.run(None, {"TEXT": tokenizer.encode_text(labels)})[0]
        text_emb = text_emb / np.linalg.norm(text_emb, axis=1, keepdims=True)
        picks: list[int] = []
        for tile in tiles:
            raw = base64.b64decode(tile["base64"])
            image = Image.open(io.BytesIO(raw)).convert("RGB")
            image_emb = image_session.run(None, {image_input: preprocessor.encode_image(image)})[0]
            image_emb = image_emb / np.linalg.norm(image_emb, axis=1, keepdims=True)
            scores = (image_emb @ text_emb.T)[0] * 100
            target_score = float(scores[0])
            other_score = float(np.max(scores[1:]))
            if target_score > 20.0 and target_score > other_score + 0.8:
                picks.append(int(tile.get("dom_index", tile.get("index"))))
        return picks
    except Exception as exc:
        _log(f"[captcha] CLIP classify failed: {exc}")
        return []


def _load_yolo() -> Any:
    global _YOLO_NET
    if _YOLO_NET is not None:
        return _YOLO_NET
    model = Path(__file__).resolve().parent / ".runtime" / "models" / "yolov8s.onnx"
    if not model.is_file():
        model.parent.mkdir(parents=True, exist_ok=True)
        try:
            url = "https://media.axelera.ai/artifacts/model_cards/weights/yolo/object_detection/yolov8s_ultralytics_v8.1.0.onnx"
            _log("[captcha] downloading YOLOv8s model (one-time ~45MB)")
            response = requests.get(url, timeout=300)
            response.raise_for_status()
            model.write_bytes(response.content)
        except Exception as exc:
            _log(f"[captcha] YOLO download failed: {exc}")
            return None
    try:
        import cv2

        _YOLO_NET = cv2.dnn.readNetFromONNX(str(model))
        return _YOLO_NET
    except Exception as exc:
        _log(f"[captcha] YOLO load failed: {exc}")
        return None


_COCO_MAP = {
    "bus": "bus",
    "traffic light": "traffic light",
    "traffic lights": "traffic light",
    "motorcycle": "motorcycle",
    "motorcycles": "motorcycle",
    "bicycle": "bicycle",
    "bicycles": "bicycle",
    "car": "car",
    "cars": "car",
    "truck": "truck",
    "trucks": "truck",
    "train": "train",
    "trains": "train",
    "boat": "boat",
    "boats": "boat",
    "airplane": "airplane",
    "airplanes": "airplane",
    "stop sign": "stop sign",
    "stop signs": "stop sign",
}

_COCO_NAMES = [
    "person", "bicycle", "car", "motorcycle", "airplane", "bus", "train", "truck", "boat",
    "traffic light", "fire hydrant", "stop sign", "parking meter", "bench", "bird", "cat",
    "dog", "horse", "sheep", "cow", "elephant", "bear", "zebra", "giraffe", "backpack",
    "umbrella", "handbag", "tie", "suitcase", "frisbee", "skis", "snowboard", "sports ball",
    "kite", "baseball bat", "baseball glove", "skateboard", "surfboard", "tennis racket",
    "bottle", "wine glass", "cup", "fork", "knife", "spoon", "bowl", "banana", "apple",
    "sandwich", "orange", "broccoli", "carrot", "hot dog", "pizza", "donut", "cake",
    "chair", "couch", "potted plant", "bed", "dining table", "toilet", "tv", "laptop",
    "mouse", "remote", "keyboard", "cell phone", "microwave", "oven", "toaster", "sink",
    "refrigerator", "book", "clock", "vase", "scissors", "teddy bear", "hair drier",
    "toothbrush",
]


def _classify_yolo(tiles: list[dict], target: str) -> list[int]:
    net = _load_yolo()
    if net is None:
        return []
    coco_class = _COCO_MAP.get(target.lower().strip())
    if not coco_class:
        coco_class = _COCO_MAP.get(_singular(target))
    if not coco_class:
        return []
    try:
        import cv2
        import numpy as np

        target_id = _COCO_NAMES.index(coco_class)
        picks: list[int] = []
        for tile in tiles:
            image = cv2.imdecode(np.frombuffer(base64.b64decode(tile["base64"]), np.uint8), cv2.IMREAD_COLOR)
            if image is None:
                continue
            image = cv2.resize(image, (640, 640), interpolation=cv2.INTER_CUBIC)
            blob = cv2.dnn.blobFromImage(image, 1 / 255.0, (640, 640), swapRB=True, crop=False)
            net.setInput(blob)
            output = net.forward()[0].T
            scores = output[:, 4:]
            if scores.shape[1] != len(_COCO_NAMES):
                continue
            conf = float(scores[:, target_id].max())
            if conf >= 0.35:
                picks.append(int(tile.get("dom_index", tile.get("index"))))
        return picks
    except Exception as exc:
        _log(f"[captcha] YOLO classify failed: {exc}")
        return []


def _load_recognizer() -> Any | None:
    global _RECOGNIZER_DETECTOR
    if not RECAPTCHA_USE_RECOGNIZER:
        return None
    if _RECOGNIZER_DETECTOR is not None:
        return _RECOGNIZER_DETECTOR
    try:
        import recognizer

        detector = recognizer.Detector()
        detector.detection_models.check_loaded()
        _RECOGNIZER_DETECTOR = detector
        return detector
    except Exception as exc:
        _log(f"[captcha] recognizer unavailable: {exc}")
        return None


def _blank_grid_images(tiles: list[dict], cols: int) -> list[bytes] | None:
    """Return a full 9/16 grid, blanking cells that are not in the new set."""
    try:
        from PIL import Image

        if cols not in (3, 4) or not tiles:
            return None
        first = base64.b64decode(tiles[0]["base64"])
        blank_image = Image.open(io.BytesIO(first)).convert("RGB")
        blank_image = Image.new("RGB", blank_image.size, (255, 255, 255))
        buffer = io.BytesIO()
        blank_image.save(buffer, format="PNG")
        blank_bytes = buffer.getvalue()
        images = [blank_bytes] * (cols * cols)
        for tile in tiles:
            dom_index = int(tile.get("dom_index", tile.get("index")))
            if 0 <= dom_index < len(images):
                images[dom_index] = base64.b64decode(tile["base64"])
        return images
    except Exception as exc:
        _log(f"[captcha] blank grid build failed: {exc}")
        return None


def _classify_recognizer(tiles: list[dict], target: str, cols: int) -> list[int]:
    detector = _load_recognizer()
    if detector is None or not tiles:
        return []
    images = _blank_grid_images(tiles, cols)
    if images is None:
        return []
    try:
        response, _ = detector.detect(target, images, area_captcha=(cols == 4))
        return [i for i, selected in enumerate(response) if selected]
    except Exception as exc:
        _log(f"[captcha] recognizer classify failed: {exc}")
        return []


def _pick_solver_tiles(challenge: dict) -> list[dict]:
    """Return all selectable tiles for the current challenge round."""
    return [t for t in challenge.get("tiles", [])]


def _click_tile_by_dom(session: CdpSession, dom_index: int) -> bool:
    expression = f"""
    (() => {{
      const all = [...document.querySelectorAll('td.rc-imageselect-tile')];
      const e = all.find(td => String(td.id) === {json.dumps(str(dom_index))});
      if (!e) return false;
      e.click();
      return true;
    }})()
    """
    return bool(session.evaluate(expression))


def solve_grid_2captcha(api_key: str, image_b64: str, rows: int, cols: int, comment: str) -> list[int] | None:
    task: dict[str, Any] = {
        "type": "GridTask",
        "body": image_b64,
        "rows": rows,
        "columns": cols,
        "comment": comment,
        "imgType": "recaptcha",
        "canNoAnswer": 1,
    }
    try:
        created = requests.post(
            "https://api.2captcha.com/createTask",
            json={"clientKey": api_key, "task": task},
            timeout=30,
        ).json()
    except Exception as exc:
        _log(f"[captcha] 2captcha create failed: {exc}")
        return None
    task_id = created.get("taskId")
    if not task_id:
        _log(f"[captcha] 2captcha create error: {created}")
        return None
    deadline = time.time() + 120
    while time.time() < deadline:
        time.sleep(3)
        try:
            result = requests.post(
                "https://api.2captcha.com/getTaskResult",
                json={"clientKey": api_key, "taskId": task_id},
                timeout=30,
            ).json()
        except Exception as exc:
            _log(f"[captcha] 2captcha poll failed: {exc}")
            continue
        if result.get("status") == "ready":
            click = result.get("solution", {}).get("click")
            if isinstance(click, list):
                values = [int(v) for v in click if str(v).isdigit()]
                count = rows * cols
                if values and min(values) >= 1 and max(values) <= count:
                    values = [v - 1 for v in values]
                return [v for v in values if 0 <= v < count]
            if result.get("solution", {}).get("answer") == "No_matching_images":
                return []
        if result.get("errorId"):
            _log(f"[captcha] 2captcha result error: {result}")
            return None
    return None


def solve_recaptcha_v2_2captcha(api_key: str, page_url: str, sitekey: str) -> str | None:
    try:
        created = requests.post(
            "https://api.2captcha.com/createTask",
            json={
                "clientKey": api_key,
                "task": {
                    "type": "RecaptchaV2TaskProxyLess",
                    "websiteURL": page_url,
                    "websiteKey": sitekey,
                    "isInvisible": False,
                },
            },
            timeout=30,
        ).json()
    except Exception as exc:
        _log(f"[captcha] 2captcha recaptcha create failed: {exc}")
        return None
    task_id = created.get("taskId")
    if not task_id:
        _log(f"[captcha] 2captcha recaptcha create error: {created}")
        return None
    deadline = time.time() + 180
    while time.time() < deadline:
        time.sleep(4)
        try:
            result = requests.post(
                "https://api.2captcha.com/getTaskResult",
                json={"clientKey": api_key, "taskId": task_id},
                timeout=30,
            ).json()
        except Exception:
            continue
        if result.get("status") == "ready":
            return str(result.get("solution", {}).get("gRecaptchaResponse") or "")
        if result.get("errorId"):
            return None
    return None


def _click_dom(session: CdpSession, selector: str, index: int | None = None) -> bool:
    if index is None:
        expression = f"""
        (() => {{
          const e = document.querySelector({json.dumps(selector)});
          if (!e) return false;
          e.click();
          return true;
        }})()
        """
    else:
        expression = f"""
        (() => {{
          const all = [...document.querySelectorAll({json.dumps(selector)})];
          const e = all[{index}];
          if (!e) return false;
          e.click();
          return true;
        }})()
        """
    return bool(session.evaluate(expression))


def _scroll_to_verify(session: CdpSession) -> None:
    challenge = _extract_challenge(session)
    if not challenge:
        return
    if challenge["scrollHeight"] > challenge["clientHeight"]:
        need = (challenge.get("verify") or {}).get("y", 0)
        if need and need + 50 > challenge["clientHeight"]:
            session.evaluate("window.scrollTo(0, 60); true")


def _click_verify(session: CdpSession) -> bool:
    _scroll_to_verify(session)
    enabled = bool(session.evaluate("(() => { const b=document.getElementById('recaptcha-verify-button'); return !!b && !b.disabled; })()"))
    if not enabled:
        return False
    return _click_dom(session, "#recaptcha-verify-button")


def _click_reload(session: CdpSession) -> bool:
    return _click_dom(session, "#recaptcha-reload-button")


def _flow_left_captcha(port: int = 9222) -> bool:
    """Return True when the live sign-in flow moved past the reCAPTCHA page."""
    seen = set()
    seen_challenge = False
    seen_post_challenge = False
    for target in _targets(port) + _browser_targets(port):
        target_id = target.get("id")
        if not target_id or target_id in seen:
            continue
        seen.add(target_id)
        if target.get("type") != "page":
            continue
        url = str(target.get("url") or "")
        if "challenge/recaptcha" in url or "sessionexpired" in url or "/challenge/" in url:
            seen_challenge = True
            continue
        if "/challenge/pwd" in url or "/challenge/phone" in url:
            seen_post_challenge = True
            continue
        if "myaccount.google.com" in url and "two-step-verification" in url:
            seen_post_challenge = True
            continue
    return seen_post_challenge and not seen_challenge


def solve_challenge(
    port: int = 9222,
    timeout: int = 240,
    use_external: bool = True,
    max_rounds: int = 8,
) -> bool:
    """Solve the live reCAPTCHA grid through CDP and return True when passed."""
    deadline = time.time() + timeout
    stable_rounds = 0
    previous_text = ""
    fail_count = 0

    while time.time() < deadline:
        page, anchor, bframe = find_captcha(port)
        if not bframe or not bframe.get("webSocketDebuggerUrl"):
            if _flow_left_captcha(port):
                _log("[captcha] flow moved past reCAPTCHA; solve accepted")
                return True
            time.sleep(2)
            continue

        session = CdpSession(bframe["webSocketDebuggerUrl"])
        try:
            challenge = _extract_challenge(session)
            if not challenge:
                # Sometimes the bframe exists but the challenge is still loading.
                # The checkbox must be clicked from the anchor target first.
                _log("[captcha] waiting for challenge grid to open")
                if anchor and anchor.get("webSocketDebuggerUrl"):
                    anchor_session = CdpSession(anchor["webSocketDebuggerUrl"])
                    anchor_session.evaluate(
                        "(() => { const e=document.getElementById('recaptcha-anchor'); if(e) e.click(); return true; })()"
                    )
                    anchor_session.close()
                time.sleep(3)
                session.close()
                continue

            text = str(challenge.get("text") or "")
            if "Please try again" in text or "too many" in text.lower():
                fail_count += 1
                if fail_count > 5 or "too many" in text.lower():
                    session.close()
                    return False
                _log("[captcha] failed round; requesting a new image set")
                _click_reload(session)
                time.sleep(3)
                session.close()
                continue

            if not challenge.get("tiles"):
                time.sleep(2)
                session.close()
                continue

            instruction = _instruction(challenge)
            target = _target_object(instruction)
            cols = int(challenge.get("cols") or 3)
            rows = cols
            tiles = _pick_solver_tiles(challenge)
            current_selected = {int(v) for v in challenge.get("selected", []) if str(v).isdigit()}
            _log(
                f"[captcha] round instruction={instruction!r} cols={cols} "
                f"new_tiles={len(tiles)} selected={sorted(current_selected)}"
            )

            picks: list[int] = []
            if use_external and TWOCAPTCHA_API_KEY and len(tiles) == rows * cols:
                sprite = session.evaluate(
                    "(() => { const img=document.querySelector('img.rc-image-tile-33, img.rc-image-tile-44'); const c=document.createElement('canvas'); c.width=img.naturalWidth; c.height=img.naturalHeight; c.getContext('2d').drawImage(img,0,0); return c.toDataURL('image/png').split(',')[1]||''; })()"
                )
                if sprite:
                    picks = solve_grid_2captcha(TWOCAPTCHA_API_KEY, sprite, rows, cols, instruction) or []
            if not picks:
                rec_picks = _classify_recognizer(tiles, target, cols)
                yolo_picks = _classify_yolo(tiles, target)
                clip_picks = _classify_clip(tiles, target)
                votes: dict[int, int] = {}
                for dom_index in rec_picks:
                    votes[dom_index] = votes.get(dom_index, 0) + 2
                for dom_index in yolo_picks:
                    votes[dom_index] = votes.get(dom_index, 0) + 1
                for dom_index in clip_picks:
                    votes[dom_index] = votes.get(dom_index, 0) + 1
                _log(
                    f"[captcha] model votes rec={rec_picks} yolo={yolo_picks} clip={clip_picks} "
                    f"votes={sorted(votes.items())}"
                )
                if rec_picks:
                    picks = sorted(votes, key=lambda k: votes[k], reverse=True)
                    if not any(votes[k] >= 2 for k in rec_picks):
                        # Recognizer is the strongest signal for the tasks it supports;
                        # still prefer its picks when YOLO/CLIP do not agree.
                        picks = sorted(set(rec_picks))
                else:
                    picks = sorted(k for k, v in votes.items() if v >= 2)
                    if not picks:
                        picks = sorted(set(yolo_picks + clip_picks))
            _log(f"[captcha] solver picks={picks}")

            new_picks = [i for i in picks if i not in current_selected]
            for index in new_picks:
                _click_tile_by_dom(session, index)
                time.sleep(0.4)

            # On dynamic grids, after a valid round Google asks to inspect new
            # images.  If the DOM has not changed after two tries, reload the
            # challenge to avoid an infinite loop.
            if text == previous_text:
                stable_rounds += 1
            else:
                stable_rounds = 0
            previous_text = text
            if stable_rounds >= 2 and ("new images" in text or "none left" in text):
                _log("[captcha] challenge stalled; requesting a new image set")
                _click_dom(session, "#recaptcha-reload-button")
                time.sleep(3)
                session.close()
                continue

            verify_ok = _click_verify(session)
            time.sleep(4)
            if not verify_ok:
                _log("[captcha] verify button disabled; requesting a new image set")
                _click_reload(session)
                time.sleep(3)
                session.close()
                continue

            # The challenge disappears from the DOM once the token is accepted.
            _, _, next_bframe = find_captcha(port)
            passed = True
            if next_bframe and next_bframe.get("webSocketDebuggerUrl"):
                check_session = CdpSession(next_bframe["webSocketDebuggerUrl"])
                passed = not bool(_extract_challenge(check_session))
                check_session.close()
            if passed and _flow_left_captcha(port):
                passed = True
            if passed:
                session.close()
                return True
        finally:
            session.close()
        time.sleep(1)
    return False


def solve_and_click_next(
    port: int = 9222,
    timeout: int = 240,
    use_external: bool = True,
) -> bool:
    """Solve a live challenge and click the main page's Next button."""
    if not solve_challenge(port=port, timeout=timeout, use_external=use_external):
        return False
    page, _, _ = find_captcha(port)
    if not page:
        return True
    session = CdpSession(page["webSocketDebuggerUrl"])
    try:
        expression = """
        (() => {
          const buttons = [...document.querySelectorAll('button, div[role=button]')];
          const button = buttons.find(e => (e.innerText || '').trim().toLowerCase() === 'next');
          if (!button) return false;
          button.click();
          return true;
        })()
        """
        return bool(session.evaluate(expression))
    finally:
        session.close()


def main() -> int:
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=9222)
    parser.add_argument("--timeout", type=int, default=240)
    parser.add_argument("--external", action="store_true", default=True)
    parser.add_argument("--download-clip", action="store_true")
    args = parser.parse_args()
    if args.download_clip:
        return 0 if _download_clip_models() else 1
    ensure_chrome_debug(port=args.port)
    solved = solve_and_click_next(port=args.port, timeout=args.timeout, use_external=args.external)
    _log(f"[captcha] solved={solved}")
    return 0 if solved else 2


if __name__ == "__main__":
    raise SystemExit(main())
