from __future__ import annotations

import atexit
import base64
import io
import json
import os
import queue
import re
import threading
import time
import traceback
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from flask import Flask, Response, jsonify, make_response, render_template, request, send_file, send_from_directory
from PIL import Image

BASE_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = BASE_DIR / "templates"
SCRIPTS_DIR = BASE_DIR / "scripts"
STATIC_DIR = BASE_DIR / "static"
TEMPLATES_DIR.mkdir(exist_ok=True)
SCRIPTS_DIR.mkdir(exist_ok=True)

VNC_HOST = os.environ.get("IOS_VNC_HOST", "127.0.0.1")
VNC_PORT = int(os.environ.get("IOS_VNC_PORT", "5901"))
VNC_HTTP_PORT = int(os.environ.get("IOS_VNC_HTTP_PORT", "5801"))
VNC_HTTP_URL = os.environ.get("IOS_VNC_HTTP_URL") or f"http://{VNC_HOST}:{VNC_HTTP_PORT}/"
VNC_PASSWORD = os.environ.get("IOS_VNC_PASSWORD") or None
IDLE_CAPTURE_FPS = max(1, min(12, int(os.environ.get("IOS_IDLE_CAPTURE_FPS", "2"))))
DEFAULT_MACRO_CAPTURE_FPS = max(1, min(16, int(os.environ.get("IOS_MACRO_CAPTURE_FPS", "8"))))
DEFAULT_PREVIEW_JPEG_QUALITY = max(35, min(92, int(os.environ.get("IOS_PREVIEW_JPEG_QUALITY", "60"))))
DEFAULT_VNC_ENCODING = os.environ.get("IOS_VNC_ENCODING", "tight").lower()
DEFAULT_JPEG_QUALITY = max(0, min(9, int(os.environ.get("IOS_VNC_JPEG_QUALITY", "4"))))
SCRIPT_PATH = SCRIPTS_DIR / "macro.py"

app = Flask(__name__, template_folder="static", static_folder="static")


class EventLog:
    def __init__(self, max_entries: int = 500):
        self._items: deque[dict[str, str]] = deque(maxlen=max_entries)
        self._lock = threading.Lock()

    def add(self, message: str, level: str = "info") -> None:
        item = {
            "time": datetime.now().strftime("%H:%M:%S"),
            "level": level,
            "message": str(message),
        }
        with self._lock:
            self._items.append(item)
        print(f"[{item['time']}] {level.upper()}: {message}", flush=True)

    def list(self) -> list[dict[str, str]]:
        with self._lock:
            return list(self._items)


logs = EventLog()


class VNCWorker:
    """Owns the single vncdotool client on one worker thread.

    All VNC operations are queued to this thread because vncdotool's sync API
    documents one application thread per client.
    """

    def __init__(self, host: str, port: int):
        self.host = host
        self.port = port
        self.jobs: queue.Queue[tuple[str, tuple[Any, ...], threading.Event, dict[str, Any]]] = queue.Queue()
        self._state_lock = threading.Lock()
        self._frame_lock = threading.Lock()
        self._frame_condition = threading.Condition(self._frame_lock)
        self._latest_jpeg: bytes | None = None
        self._latest_image: np.ndarray | None = None
        self._last_frame_monotonic = 0.0
        self._frame_count = 0
        self._macro_active = False
        self._macro_capture_fps = DEFAULT_MACRO_CAPTURE_FPS
        self._encoding_mode = DEFAULT_VNC_ENCODING if DEFAULT_VNC_ENCODING in {"tight", "hextile"} else "tight"
        self._jpeg_quality = DEFAULT_JPEG_QUALITY
        self._pixel_format = os.environ.get("IOS_VNC_PIXEL_FORMAT", "auto").lower()
        if self._pixel_format not in {"auto", "rgb16"}:
            self._pixel_format = "auto"
        self._preview_jpeg_quality = DEFAULT_PREVIEW_JPEG_QUALITY
        self._fps_timestamps: deque[float] = deque(maxlen=24)
        self._state: dict[str, Any] = {
            "connected": False,
            "message": f"Waiting for TrollVNC at {host}:{port}",
            "width": 0,
            "height": 0,
            "desktop_name": "",
            "last_frame": None,
            "frame_count": 0,
            "capture_fps": IDLE_CAPTURE_FPS,
            "capture_mode": "idle",
            "macro_capture_fps": DEFAULT_MACRO_CAPTURE_FPS,
            "vnc_encoding": self._encoding_mode,
            "jpeg_quality": self._jpeg_quality,
            "vnc_pixel_format": self._pixel_format,
            "preview_jpeg_quality": self._preview_jpeg_quality,
            "actual_capture_fps": 0.0,
            "frame_age_ms": None,
        }
        self._client = None
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="VNCWorker", daemon=True)
        self._thread.start()

    def state(self) -> dict[str, Any]:
        with self._state_lock:
            return dict(self._state)

    def wait_for_jpeg_frame(self, after_id: int, timeout: float = 2.0) -> tuple[int, bytes | None]:
        # Wait for a genuinely newer frame. The old condition checked only the
        # counter; before the first frame (counter=0, after_id=-1) that returned
        # immediately with None and made the MJPEG generator spin continuously.
        deadline = time.monotonic() + max(0.05, float(timeout))
        with self._frame_condition:
            while not self._stop.is_set() and (
                self._latest_jpeg is None or self._frame_count <= after_id
            ):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._frame_condition.wait(timeout=remaining)
            return self._frame_count, self._latest_jpeg

    def image(self) -> np.ndarray | None:
        """Return the most recently decoded BGR frame without another VNC request."""
        with self._frame_lock:
            if self._latest_image is None:
                return None
            return self._latest_image.copy()

    def image_snapshot(self) -> tuple[np.ndarray | None, int]:
        """Return a decoded frame and its monotonically increasing frame ID."""
        with self._frame_lock:
            if self._latest_image is None:
                return None, self._frame_count
            # The worker replaces each ndarray rather than mutating it, so a
            # read-only reference is safe and avoids copying several MB per scan.
            return self._latest_image, self._frame_count

    def set_macro_active(self, active: bool) -> None:
        with self._state_lock:
            self._macro_active = bool(active)
            fps = self._macro_capture_fps if self._macro_active else IDLE_CAPTURE_FPS
            self._state["capture_fps"] = fps
            self._state["capture_mode"] = "macro" if self._macro_active else "idle"

    def set_macro_capture_fps(self, fps: int) -> int:
        fps = max(1, min(24, int(fps)))
        with self._state_lock:
            self._macro_capture_fps = fps
            self._state["macro_capture_fps"] = fps
            if self._macro_active:
                self._state["capture_fps"] = fps
        return fps

    def set_idle_capture_fps(self, fps: int) -> int:
        global IDLE_CAPTURE_FPS
        fps = max(1, min(24, int(fps)))
        IDLE_CAPTURE_FPS = fps
        with self._state_lock:
            self._state["idle_capture_fps"] = fps
            if not self._macro_active:
                self._state["capture_fps"] = fps
        return fps

    def set_preview_jpeg_quality(self, quality: int) -> int:
        quality = max(40, min(92, int(quality)))
        with self._state_lock:
            self._preview_jpeg_quality = quality
            self._state["preview_jpeg_quality"] = quality
        return quality

    def set_stream_options(self, encoding: str, jpeg_quality: int, pixel_format: str = "auto") -> tuple[str, int, str]:
        encoding = str(encoding).lower().strip()
        if encoding not in {"tight", "hextile"}:
            raise ValueError("Encoding must be tight or hextile")
        jpeg_quality = max(0, min(9, int(jpeg_quality)))
        pixel_format = str(pixel_format).lower().strip()
        if pixel_format not in {"auto", "rgb16"}:
            raise ValueError("Pixel format must be auto or rgb16")
        with self._state_lock:
            self._encoding_mode = encoding
            self._jpeg_quality = jpeg_quality
            self._pixel_format = pixel_format
            self._state["vnc_encoding"] = encoding
            self._state["jpeg_quality"] = jpeg_quality
            self._state["vnc_pixel_format"] = pixel_format
        return encoding, jpeg_quality, pixel_format

    def _set_state(self, **values: Any) -> None:
        with self._state_lock:
            self._state.update(values)

    def submit(self, action: str, *args: Any, timeout: float = 12.0) -> Any:
        event = threading.Event()
        result: dict[str, Any] = {}
        self.jobs.put((action, args, event, result))
        if not event.wait(timeout):
            raise TimeoutError(f"Timed out waiting for VNC action: {action}")
        if "error" in result:
            raise RuntimeError(result["error"])
        return result.get("value")

    def _connect(self) -> None:
        from vncdotool import api

        self._set_state(connected=False, message=f"Connecting to {self.host}:{self.port} …")
        logs.add(f"Connecting to VNC at {self.host}:{self.port}")
        server_address = f"{self.host}::{self.port}"
        client = None
        with self._state_lock:
            encoding_mode = self._encoding_mode
            jpeg_quality = self._jpeg_quality
            pixel_format = self._pixel_format
        # This VNC connection is reserved for macro screenshots and scripted
        # actions. The live screen is served directly by TrollVNC's own noVNC
        # WebSocket page, so do not make this client the browser's video pipeline.
        try:
            from vncdotool.client import VNCDoToolClient, VNCDoToolFactory
            from vncdotool import rfb
            # vncdotool <= 1.3 exposes PixelFormat from vncdotool.rfb;
            # newer releases also expose vncdotool.pixelformat.
            try:
                from vncdotool.pixelformat import PixelFormat
            except ImportError:
                PixelFormat = rfb.PixelFormat
            encoding_enum = getattr(rfb, "Encoding", None)
            if encoding_mode == "tight":
                names = ("TIGHT", "HEXTILE", "RAW")
            else:
                names = ("HEXTILE", "RAW")
            preferred = [getattr(encoding_enum, name, None) for name in names]
            preferred = [value for value in preferred if value is not None]
            if preferred and hasattr(VNCDoToolClient, "requested_encodings"):
                macro_client_type = type("MacroStudioVNCClient", (VNCDoToolClient,), {})
                macro_client_type.requested_encodings = preferred
                if hasattr(VNCDoToolClient, "requested_jpeg_quality"):
                    macro_client_type.requested_jpeg_quality = jpeg_quality
                if pixel_format == "rgb16" and hasattr(VNCDoToolClient, "requested_pixel_format"):
                    # RGB565 halves framebuffer pixel traffic versus 32-bit auto.
                    # Templates should be recaptured after switching pixel formats.
                    macro_client_type.requested_pixel_format = PixelFormat(
                        bpp=16, depth=16, bigendian=False, truecolor=True,
                        redmax=31, greenmax=63, bluemax=31,
                        redshift=11, greenshift=5, blueshift=0,
                    )
                macro_factory_type = type(
                    "MacroStudioVNCFactory",
                    (VNCDoToolFactory,),
                    {"protocol": macro_client_type},
                )
                client = api.connect(
                    server_address,
                    password=VNC_PASSWORD,
                    timeout=6,
                    factory_class=macro_factory_type,
                )
                logs.add(f"VNC settings: {encoding_mode.upper()} encoding, JPEG quality {jpeg_quality}, pixel format {pixel_format}")
        except Exception as exc:
            logs.add(f"Custom VNC encoding unavailable; using library defaults ({exc})", "warn")
        if client is None:
            client = api.connect(server_address, password=VNC_PASSWORD, timeout=6)
        client.timeout = 8
        self._client = client
        desktop_name = getattr(client, "name", b"")
        if isinstance(desktop_name, bytes):
            desktop_name = desktop_name.decode("utf-8", "replace")
        self._set_state(
            connected=True,
            message="Connected to iPhone over VNC",
            width=int(getattr(client, "width", 0) or 0),
            height=int(getattr(client, "height", 0) or 0),
            desktop_name=str(desktop_name or "iPhone"),
        )
        logs.add(f"VNC connected: {self._state['width']}×{self._state['height']} ({desktop_name or 'iPhone'})")

    def _disconnect(self, message: str) -> None:
        client, self._client = self._client, None
        if client is not None:
            try:
                client.disconnect()
            except Exception:
                pass
        self._set_state(connected=False, message=message)

    def _capture(self) -> bytes:
        if self._client is None:
            self._connect()

        # Refresh the persistent framebuffer, then copy its Pillow image.
        # Reading client.screen works across vncdotool 1.2+; renderScreen() is
        # not present in older releases and therefore cannot be assumed here.
        # This avoids saving every frame to disk and decoding it again.
        capture_started = time.monotonic()
        self._client.refreshScreen(incremental=False)
        rendered = getattr(self._client, "screen", None)
        if rendered is None:
            raise RuntimeError("VNC returned an empty framebuffer")
        rendered = rendered.copy()
        if rendered.width <= 0 or rendered.height <= 0:
            raise RuntimeError(
                f"VNC framebuffer has invalid dimensions: {rendered.width}x{rendered.height}"
            )
        rgb = np.asarray(rendered.convert("RGB"), dtype=np.uint8)
        decoded = cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
        height, width = decoded.shape[:2]
        # The live browser preview is the device's built-in noVNC client. This
        # Python connection is only for macro matching/template stills; do not
        # JPEG-encode every framebuffer update here.
        now_mono = time.monotonic()
        with self._frame_condition:
            self._latest_image = decoded
            self._last_frame_monotonic = now_mono
            self._frame_count += 1
            frame_count = self._frame_count
            self._fps_timestamps.append(now_mono)
            if len(self._fps_timestamps) >= 2:
                elapsed = self._fps_timestamps[-1] - self._fps_timestamps[0]
                actual_fps = (len(self._fps_timestamps) - 1) / elapsed if elapsed > 0 else 0.0
            else:
                actual_fps = 0.0
            self._frame_condition.notify_all()
        self._set_state(
            width=width,
            height=height,
            last_frame=datetime.now().isoformat(timespec="seconds"),
            frame_count=frame_count,
            frame_age_ms=0,
            actual_capture_fps=round(actual_fps, 1),
            capture_duration_ms=round((time.monotonic() - capture_started) * 1000, 1),
        )
        return frame_count

    def _execute(self, action: str, args: tuple[Any, ...]) -> Any:
        if action == "capture":
            return self._capture()
        if action == "reconnect":
            self._disconnect("Reconnecting with updated VNC settings")
            return True

        if self._client is None:
            self._connect()

        if action == "tap":
            x, y = int(args[0]), int(args[1])
            self._client.mouseMove(x, y)
            self._client.mousePress(1)
            return {"x": x, "y": y}

        if action == "swipe":
            x1, y1, x2, y2, duration = args
            x1, y1, x2, y2 = map(int, (x1, y1, x2, y2))
            duration = max(0.05, min(float(duration), 5.0))
            steps = max(3, min(30, int(duration * 20)))
            self._client.mouseMove(x1, y1)
            self._client.mouseDown(1)
            try:
                for i in range(1, steps + 1):
                    x = round(x1 + (x2 - x1) * i / steps)
                    y = round(y1 + (y2 - y1) * i / steps)
                    self._client.mouseMove(x, y)
                    time.sleep(duration / steps)
            finally:
                self._client.mouseUp(1)
            return True

        if action == "key":
            self._client.keyPress(str(args[0]))
            return True

        raise ValueError(f"Unknown VNC action: {action}")

    def _run(self) -> None:
        next_capture = 0.0
        retry_at = 0.0
        while not self._stop.is_set():
            now = time.monotonic()
            wait_for = max(0.01, min(0.20, next_capture - now)) if self._client else 0.2
            try:
                action, args, event, result = self.jobs.get(timeout=wait_for)
            except queue.Empty:
                action = None
            if action is not None:
                try:
                    result["value"] = self._execute(action, args)
                except Exception as exc:
                    result["error"] = f"{type(exc).__name__}: {exc}"
                    self._disconnect(f"VNC error: {exc}")
                    retry_at = time.monotonic() + 2.0
                    logs.add(f"VNC operation failed: {exc}", "error")
                finally:
                    event.set()

            now = time.monotonic()
            if self._client is None and now >= retry_at:
                try:
                    self._connect()
                    next_capture = 0.0
                except Exception as exc:
                    self._set_state(connected=False, message=f"Waiting for VNC tunnel: {exc}")
                    retry_at = time.monotonic() + 2.5
            elif self._client is not None and now >= next_capture:
                try:
                    capture_started = time.monotonic()
                    self._capture()
                    with self._state_lock:
                        capture_fps = self._macro_capture_fps if self._macro_active else IDLE_CAPTURE_FPS
                        self._state["capture_fps"] = capture_fps
                    # Schedule against the frame start, not the end. The previous
                    # code added a full sleep after the screenshot operation, so a
                    # 120 ms capture plus an 125 ms interval capped the stream at
                    # roughly 4 FPS even when 8 FPS was selected.
                    target_next = capture_started + (1.0 / max(1, capture_fps))
                    next_capture = max(target_next, time.monotonic())
                except Exception as exc:
                    self._disconnect(f"VNC capture failed: {exc}")
                    retry_at = time.monotonic() + 2.0
                    logs.add(f"Screen capture failed: {exc}", "error")

        self._disconnect("VNC worker stopped")

    def close(self) -> None:
        self._stop.set()
        self._thread.join(timeout=3)
        try:
            from vncdotool import api
            api.shutdown()
        except Exception:
            pass


vnc = VNCWorker(VNC_HOST, VNC_PORT)


class MacroRunner:
    def __init__(self):
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop_event: threading.Event | None = None

    def is_running(self) -> bool:
        with self._lock:
            return self._thread is not None and self._thread.is_alive()

    def start(self, code: str) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                raise RuntimeError("A macro is already running")
            stop_event = threading.Event()
            self._stop_event = stop_event
            vnc.set_macro_active(True)
            self._thread = threading.Thread(
                target=self._run,
                args=(code, stop_event),
                name="MacroRunner",
                daemon=True,
            )
            self._thread.start()

    def stop(self) -> None:
        with self._lock:
            if self._stop_event is not None:
                self._stop_event.set()
                logs.add("Stop requested")

    def _run(self, code: str, stop_event: threading.Event) -> None:
        logs.add("Macro started")

        def macro_log(message: Any) -> None:
            logs.add(str(message))

        def stop_requested() -> bool:
            return stop_event.is_set()

        def macro_sleep(seconds: float) -> None:
            seconds = max(0.0, min(float(seconds), 3600.0))
            stop_event.wait(seconds)

        def get_screen_snapshot() -> tuple[np.ndarray, int]:
            # Reuse the newest frame produced by VNCWorker. This avoids a blocking
            # full-screen request for every template checked by the macro.
            image, frame_id = vnc.image_snapshot()
            if image is None:
                vnc.submit("capture", timeout=15)
                image, frame_id = vnc.image_snapshot()
            if image is None:
                raise RuntimeError("No VNC frame is available yet")
            return image, frame_id

        template_cache: dict[str, tuple[int, np.ndarray]] = {}
        grayscale_cache: dict[str, Any] = {"frame_id": -1, "image": None}
        match_cache: dict[str, Any] = {"frame_id": -1, "results": {}}

        def find_image(
            name: str,
            threshold: float = 0.82,
            region: str | None = None,
        ) -> dict[str, Any] | None:
            """Find a template, optionally restricting matching to a screen region.

            Supported regions: None (whole screen), "bottom_half".
            Returned coordinates always use the full-screen coordinate system.
            """
            region_name = None if region is None else str(region).strip().lower()
            if region_name not in (None, "bottom_half"):
                raise ValueError(f"Unsupported image search region: {region}")

            safe_name = str(name).strip()
            if not safe_name:
                raise ValueError("Template name cannot be blank")
            path = TEMPLATES_DIR / f"{safe_name}.png"
            if not path.is_file():
                raise FileNotFoundError(f"Template not found: {safe_name}.png")
            mtime_ns = path.stat().st_mtime_ns
            cached = template_cache.get(safe_name)
            if cached is None or cached[0] != mtime_ns:
                loaded = cv2.imread(str(path), cv2.IMREAD_GRAYSCALE)
                if loaded is None:
                    raise RuntimeError(f"Could not read template: {safe_name}.png")
                template_cache[safe_name] = (mtime_ns, loaded)
                template = loaded
            else:
                template = cached[1]
            screen, frame_id = get_screen_snapshot()
            cache_key = (safe_name, round(float(threshold), 4), region_name)
            if match_cache["frame_id"] != frame_id:
                match_cache["frame_id"] = frame_id
                match_cache["results"] = {}
            if cache_key in match_cache["results"]:
                return match_cache["results"][cache_key]
            if grayscale_cache["frame_id"] != frame_id:
                grayscale_cache["image"] = cv2.cvtColor(screen, cv2.COLOR_BGR2GRAY)
                grayscale_cache["frame_id"] = frame_id
            screen_gray = grayscale_cache["image"]
            th, tw = template.shape[:2]
            sh, sw = screen_gray.shape[:2]

            # Crop the search image BEFORE template matching. For bottom_half,
            # only pixels from the vertical midpoint down are searched.
            y_offset = sh // 2 if region_name == "bottom_half" else 0
            search_gray = screen_gray[y_offset:, :]
            search_h, search_w = search_gray.shape[:2]
            if th > search_h or tw > search_w:
                match_cache["results"][cache_key] = None
                return None

            result = cv2.matchTemplate(search_gray, template, cv2.TM_CCOEFF_NORMED)
            _, score, _, location = cv2.minMaxLoc(result)
            score = float(score)
            if score < float(threshold):
                match_cache["results"][cache_key] = None
                return None
            x, local_y = map(int, location)
            y = local_y + y_offset
            match_result = {
                "name": safe_name,
                "x": x,
                "y": y,
                "width": int(tw),
                "height": int(th),
                "center_x": x + int(tw / 2),
                "center_y": y + int(th / 2),
                "score": score,
            }
            match_cache["results"][cache_key] = match_result
            return match_result

        def tap(x: int, y: int) -> None:
            if stop_event.is_set():
                return
            vnc.submit("tap", int(x), int(y), timeout=12)
            macro_log(f"Tapped ({int(x)}, {int(y)})")

        def tap_image(
            name: str,
            threshold: float = 0.82,
            timeout: float = 0.0,
            interval: float = 0.30,
        ) -> bool:
            end_at = time.monotonic() + max(0.0, float(timeout))
            while not stop_event.is_set():
                match = find_image(name, threshold)
                if match:
                    tap(match["center_x"], match["center_y"])
                    macro_log(f"Matched '{name}' ({match['score']:.3f}) and tapped")
                    return True
                if time.monotonic() >= end_at:
                    return False
                stop_event.wait(max(0.05, float(interval)))
            return False

        def wait_for_image(
            name: str,
            threshold: float = 0.82,
            timeout: float = 30.0,
            interval: float = 0.30,
        ) -> bool:
            end_at = time.monotonic() + max(0.0, float(timeout))
            while not stop_event.is_set():
                if find_image(name, threshold):
                    macro_log(f"Found '{name}'")
                    return True
                if time.monotonic() >= end_at:
                    return False
                stop_event.wait(max(0.05, float(interval)))
            return False

        def swipe(x1: int, y1: int, x2: int, y2: int, duration: float = 0.4) -> None:
            if stop_event.is_set():
                return
            vnc.submit("swipe", x1, y1, x2, y2, duration, timeout=max(12, float(duration) + 8))
            macro_log(f"Swiped ({x1}, {y1}) → ({x2}, {y2})")

        namespace: dict[str, Any] = {
            "__name__": "__ios_macro__",
            "log": macro_log,
            "sleep": macro_sleep,
            "stop_requested": stop_requested,
            "find_image": find_image,
            "tap_image": tap_image,
            "wait_for_image": wait_for_image,
            "tap": tap,
            "swipe": swipe,
        }

        try:
            compiled = compile(code, str(SCRIPT_PATH), "exec")
            exec(compiled, namespace, namespace)
            if not stop_event.is_set():
                logs.add("Macro finished")
            else:
                logs.add("Macro stopped")
        except Exception as exc:
            logs.add(f"Macro error: {type(exc).__name__}: {exc}", "error")
            logs.add(traceback.format_exc(), "error")
        finally:
            vnc.set_macro_active(False)


runner = MacroRunner()


def safe_template_name(value: str) -> str:
    value = value.strip()
    value = re.sub(r"\s+", "_", value)
    value = re.sub(r"[^A-Za-z0-9_-]", "", value)
    if not value or len(value) > 50:
        raise ValueError("Use 1–50 letters, numbers, underscores or hyphens")
    return value


@app.get("/")
def index():
    return render_template(
        "index.html",
        vnc_http_url=VNC_HTTP_URL,
        vnc_host=VNC_HOST,
        vnc_http_port=VNC_HTTP_PORT,
        vnc_port=VNC_PORT,
    )


@app.get("/api/status")
def api_status():
    state = vnc.state()
    state["macro_running"] = runner.is_running()
    state["vnc_host"] = VNC_HOST
    state["vnc_port"] = VNC_PORT
    state["idle_capture_fps"] = IDLE_CAPTURE_FPS
    state["preview_jpeg_quality"] = state.get("preview_jpeg_quality", DEFAULT_PREVIEW_JPEG_QUALITY)
    state["vnc_pixel_format"] = state.get("vnc_pixel_format", "auto")
    state["macro_capture_fps"] = state.get("macro_capture_fps", DEFAULT_MACRO_CAPTURE_FPS)
    with vnc._frame_lock:
        if vnc._last_frame_monotonic:
            state["frame_age_ms"] = int(max(0.0, time.monotonic() - vnc._last_frame_monotonic) * 1000)
    return jsonify(state)


@app.post("/api/settings")
def api_settings():
    data = request.get_json(silent=True) or {}
    try:
        fps = vnc.set_macro_capture_fps(int(data.get("macro_capture_fps", DEFAULT_MACRO_CAPTURE_FPS)))
        idle_fps = vnc.set_idle_capture_fps(int(data.get("preview_capture_fps", IDLE_CAPTURE_FPS)))
        preview_quality = vnc.set_preview_jpeg_quality(int(data.get("preview_jpeg_quality", DEFAULT_PREVIEW_JPEG_QUALITY)))
        reconnect = False
        current_state = vnc.state()
        encoding = current_state.get("vnc_encoding", DEFAULT_VNC_ENCODING)
        jpeg_quality = int(current_state.get("jpeg_quality", DEFAULT_JPEG_QUALITY))
        pixel_format = current_state.get("vnc_pixel_format", "auto")
        if "vnc_encoding" in data or "jpeg_quality" in data or "vnc_pixel_format" in data:
            if runner.is_running():
                return jsonify({"ok": False, "error": "Stop the macro before changing VNC encoding, JPEG quality or pixel format."}), 409
            encoding, jpeg_quality, pixel_format = vnc.set_stream_options(
                str(data.get("vnc_encoding", encoding)),
                int(data.get("jpeg_quality", jpeg_quality)),
                str(data.get("vnc_pixel_format", pixel_format)),
            )
            vnc.submit("reconnect", timeout=12)
            reconnect = True
        logs.add(
            f"Capture settings: preview {idle_fps} FPS / JPEG {preview_quality}, "
            f"macro {fps} FPS; VNC {encoding.upper()} / JPEG {jpeg_quality} / {pixel_format}"
        )
        return jsonify({
            "ok": True,
            "macro_capture_fps": fps,
            "idle_capture_fps": idle_fps,
            "preview_jpeg_quality": preview_quality,
            "vnc_encoding": encoding,
            "jpeg_quality": jpeg_quality,
            "vnc_pixel_format": pixel_format,
            "reconnecting": reconnect,
        })
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400


@app.get("/api/stream.mjpg")
def api_stream_mjpeg():
    def generate():
        last_frame_id = -1
        while True:
            if vnc._stop.is_set():
                break
            frame_id, jpeg = vnc.wait_for_jpeg_frame(last_frame_id, timeout=2.0)
            if vnc._stop.is_set():
                break
            if jpeg is None or frame_id == last_frame_id:
                continue
            last_frame_id = frame_id
            yield (
                b"--frame\r\n"
                b"Content-Type: image/jpeg\r\n"
                + f"Content-Length: {len(jpeg)}\r\n\r\n".encode("ascii")
                + jpeg
                + b"\r\n"
            )

    response = Response(
        generate(),
        mimetype="multipart/x-mixed-replace; boundary=frame",
        headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0", "X-Accel-Buffering": "no"},
    )
    return response


@app.get("/api/frame")
def api_frame():
    # Template capture is an intentional still-frame request, not part of the
    # live preview loop. Ask the macro VNC connection for one fresh full frame.
    try:
        vnc.submit("capture", timeout=15)
    except Exception as exc:
        logs.add(f"Template still capture failed: {exc}", "warn")
    image, _frame_id = vnc.image_snapshot()
    if image is None:
        return make_response("Waiting for VNC screen…", 503)
    # Lossless template source is encoded on demand, not on every live frame.
    ok, encoded = cv2.imencode(".png", image, [int(cv2.IMWRITE_PNG_COMPRESSION), 2])
    if not ok:
        return make_response("Could not encode current frame", 500)
    response = make_response(encoded.tobytes())
    response.headers["Content-Type"] = "image/png"
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return response


@app.post("/api/tap")
def api_tap():
    data = request.get_json(force=True)
    try:
        result = vnc.submit("tap", int(data["x"]), int(data["y"]))
        return jsonify({"ok": True, "result": result})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 503


@app.get("/api/templates")
def api_templates():
    items = []
    for path in sorted(TEMPLATES_DIR.glob("*.png"), key=lambda p: p.name.lower()):
        try:
            with Image.open(path) as image:
                width, height = image.size
            items.append({"name": path.stem, "width": width, "height": height, "url": f"/templates/{path.name}"})
        except Exception:
            continue
    return jsonify(items)


@app.post("/api/templates")
def api_save_template():
    data = request.get_json(force=True)
    try:
        name = safe_template_name(str(data.get("name", "")))
        image_data = str(data.get("image", ""))
        if "," in image_data:
            image_data = image_data.split(",", 1)[1]
        raw = base64.b64decode(image_data, validate=True)
        image = Image.open(io.BytesIO(raw)).convert("RGB")
        if image.width < 8 or image.height < 8:
            raise ValueError("Selection is too small; select at least 8×8 pixels")
        if image.width > 1600 or image.height > 1600:
            raise ValueError("Selection is unexpectedly large")
        path = TEMPLATES_DIR / f"{name}.png"
        if path.exists():
            return jsonify({"ok": False, "error": f"A template named '{name}' already exists"}), 409
        image.save(path, format="PNG", optimize=True)
        logs.add(f"Saved template '{name}' ({image.width}×{image.height})")
        return jsonify({"ok": True, "name": name, "width": image.width, "height": image.height})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400


@app.delete("/api/templates/<name>")
def api_delete_template(name: str):
    try:
        safe = safe_template_name(name)
        path = TEMPLATES_DIR / f"{safe}.png"
        if not path.exists():
            return jsonify({"ok": False, "error": "Template not found"}), 404
        path.unlink()
        logs.add(f"Deleted template '{safe}'")
        return jsonify({"ok": True})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400


@app.get("/api/script")
def api_get_script():
    if not SCRIPT_PATH.exists():
        return jsonify({"code": "# Your iPhone macro\nlog('Hello from iOS Macro Studio')\n"})
    return jsonify({"code": SCRIPT_PATH.read_text(encoding="utf-8")})


@app.post("/api/script")
def api_save_script():
    data = request.get_json(force=True)
    code = str(data.get("code", ""))
    if len(code) > 200_000:
        return jsonify({"ok": False, "error": "Script is too large (200 KB maximum)"}), 413
    SCRIPT_PATH.write_text(code, encoding="utf-8")
    logs.add("Saved macro.py")
    return jsonify({"ok": True})


@app.post("/api/run")
def api_run():
    data = request.get_json(silent=True) or {}
    code = data.get("code")
    if code is None:
        code = SCRIPT_PATH.read_text(encoding="utf-8") if SCRIPT_PATH.exists() else ""
    else:
        SCRIPT_PATH.write_text(str(code), encoding="utf-8")
    try:
        runner.start(str(code))
        return jsonify({"ok": True})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 409


@app.post("/api/stop")
def api_stop():
    runner.stop()
    return jsonify({"ok": True})


@app.get("/api/logs")
def api_logs():
    return jsonify(logs.list())


@app.get("/templates/<path:filename>")
def serve_template(filename: str):
    return send_from_directory(TEMPLATES_DIR, filename)


@atexit.register
def _shutdown():
    try:
        runner.stop()
        vnc.close()
    except Exception:
        pass


if __name__ == "__main__":
    print("\n iOS Macro Studio", flush=True)
    print(" Open http://127.0.0.1:5055 in your browser", flush=True)
    print(f" VNC target: {VNC_HOST}:{VNC_PORT}", flush=True)
    print(f" Browser live viewer: {VNC_HTTP_URL}", flush=True)
    print(" Browser preview uses TrollVNC's built-in noVNC WebSocket client.", flush=True)
    print(f" Macro screenshots/actions use VNC at {VNC_HOST}:{VNC_PORT}.", flush=True)
    print(" Keep both VNC ports available: HTTP/WebSocket for noVNC and TCP VNC for macros.\n", flush=True)
    app.run(host="127.0.0.1", port=5055, threaded=True, debug=False, use_reloader=False)
