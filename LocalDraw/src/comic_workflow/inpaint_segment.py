"""Bridge to local SAM 2.1 + YOLO/ISNet smart mask segmentation worker with automatic VRAM cleanup."""

from __future__ import annotations

import atexit
import json
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from . import comfyui, engine as e
from .installed_assets import models as model_directory
from .paths import ROOT

IDLE_TIMEOUT_SECONDS = 90.0


def _worker_python() -> Path | None:
    try:
        cfg = comfyui.config()
        py = ROOT / (cfg.get("python_path") or "")
        if py.is_file():
            return py
    except Exception:
        pass
    fallback = ROOT.parent / "runtime" / "kreamoss-venv" / "Scripts" / "python.exe"
    return fallback if fallback.is_file() else None


def _models_root() -> Path:
    return model_directory(ROOT)


def capabilities() -> dict:
    py = _worker_python()
    mroot = _models_root()
    sam = (mroot / "person_detection" / "sam2.1_b.pt").is_file()
    face = (mroot / "person_detection" / "face_yolov8n.pt").is_file()
    hand = (mroot / "hand_detection" / "hand_yolov8n.pt").is_file()
    segmenter = mroot / "person_detection" / "anime-seg"
    person = (segmenter / "model.safetensors").is_file() and (segmenter / "isnet.py").is_file()
    ready = bool(py and py.is_file() and (sam or face or hand or person))
    return {
        "available": ready,
        "python": str(py) if py else "",
        "sam": bool(py and sam),
        "face": bool(py and face),
        "hand": bool(py and hand),
        "person": bool(py and person),
    }


class SmartSegmentService:
    """Lazy persistent worker running SAM 2.1 / YOLO inside kreamoss-venv, auto-releasing VRAM."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._proc: subprocess.Popen[str] | None = None
        self._last_used = 0.0
        self._watchdog: threading.Timer | None = None

    def _schedule_idle_release(self) -> None:
        if self._watchdog is not None:
            self._watchdog.cancel()
        timer = threading.Timer(IDLE_TIMEOUT_SECONDS, self._check_idle)
        timer.daemon = True
        timer.start()
        self._watchdog = timer

    def _check_idle(self) -> None:
        with self._lock:
            if self._proc is not None and (time.monotonic() - self._last_used) >= IDLE_TIMEOUT_SECONDS - 1.0:
                self.release()

    def _ensure_started(self) -> subprocess.Popen[str]:
        if self._proc is not None and self._proc.poll() is None:
            return self._proc
        py = _worker_python()
        e.need(py is not None and py.is_file(), "未找到 ComfyUI Python 环境，无法启动智能识别")
        worker_script = Path(__file__).with_name("inpaint_segment_worker.py").resolve()
        creation = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        self._proc = subprocess.Popen(
            [str(py), "-X", "utf8", "-u", str(worker_script), str(_models_root())],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            bufsize=1,
            creationflags=creation,
        )
        return self._proc

    def release(self) -> None:
        """Release the model process before drawing or when the editor closes."""
        with self._lock:
            if self._watchdog is not None:
                self._watchdog.cancel()
                self._watchdog = None
            proc = self._proc
            self._proc = None
            if proc is None:
                return
            try:
                if proc.poll() is None and proc.stdin is not None:
                    proc.stdin.write(json.dumps({"cmd": "shutdown"}) + "\n")
                    proc.stdin.flush()
                    proc.wait(timeout=3.0)
            except Exception:
                pass
            if proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=2.0)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass

    def _request(self, payload: dict, *, timeout: float = 45.0) -> dict:
        with self._lock:
            proc = self._ensure_started()
            assert proc.stdin is not None and proc.stdout is not None
            try:
                proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
                proc.stdin.flush()
                # Read response line with simple thread-based timeout guard
                box: list[str] = []

                def _reader():
                    try:
                        box.append(proc.stdout.readline())
                    except Exception:
                        box.append("")

                t = threading.Thread(target=_reader, daemon=True)
                t.start()
                t.join(timeout)
                if t.is_alive() or not box or not box[0]:
                    self.release()
                    raise RuntimeError("智能区域识别超时或服务异常退出，请重试")
                resp = json.loads(box[0])
            except Exception:
                if proc.poll() is not None:
                    self._proc = None
                raise
            self._last_used = time.monotonic()
            self._schedule_idle_release()
            if not resp.get("ok"):
                raise ValueError(resp.get("error") or "智能区域识别失败")
            return resp

    def _run_mask_cmd(self, payload: dict) -> dict:
        with tempfile.TemporaryDirectory(prefix="localdraw-seg-") as td:
            out_png = Path(td) / "mask.png"
            resp = self._request({**payload, "out": str(out_png)})
            mask_bytes = out_png.read_bytes() if out_png.is_file() else b""
            return {
                "mask_png_bytes": mask_bytes,
                "pixels": int(resp.get("pixels") or 0),
                "count": int(resp.get("count") or 0),
                "bbox": resp.get("bbox"),
                "boxes": resp.get("boxes") or [],
                "ms": float(resp.get("ms") or 0.0),
            }

    def segment_box(self, image_path: str | Path, box: list[float] | tuple[float, float, float, float]) -> dict:
        p = Path(image_path).resolve()
        e.need(p.is_file(), "原图文件不存在")
        e.need(isinstance(box, (list, tuple)) and len(box) == 4, "框选坐标无效")
        return self._run_mask_cmd({"cmd": "segment_box", "image": str(p), "box": [float(v) for v in box]})

    def segment_stroke(self, image_path: str | Path, points: list[list[float] | tuple[float, float]]) -> dict:
        p = Path(image_path).resolve()
        e.need(p.is_file(), "原图文件不存在")
        e.need(isinstance(points, list) and len(points) >= 1, "请先用画笔涂抹或点击要识别的目标")
        pts = [[float(pt[0]), float(pt[1])] for pt in points]
        return self._run_mask_cmd({"cmd": "segment_stroke", "image": str(p), "points": pts})

    def detect_auto(self, image_path: str | Path, target: str) -> dict:
        p = Path(image_path).resolve()
        e.need(p.is_file(), "原图文件不存在")
        e.need(target in ("face", "hand", "person"), "不支持的自动识别目标：" + str(target))
        return self._run_mask_cmd({"cmd": "detect_auto", "image": str(p), "target": target})


_SERVICE = SmartSegmentService()
atexit.register(_SERVICE.release)


def service() -> SmartSegmentService:
    return _SERVICE
