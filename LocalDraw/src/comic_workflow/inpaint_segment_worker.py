"""Persistent stdio worker (runs inside ComfyUI's kreamoss-venv) for instant SAM 2.1 & YOLO smart masking."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import traceback
from contextlib import redirect_stdout
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import numpy as np

os.environ.setdefault("YOLO_AUTOINSTALL", "false")
os.environ.setdefault("OMP_NUM_THREADS", "2")


def _box_iou(a: list[float], b: list[float]) -> float:
    x0 = max(a[0], b[0])
    y0 = max(a[1], b[1])
    x1 = min(a[2], b[2])
    y1 = min(a[3], b[3])
    inter = max(0.0, x1 - x0) * max(0.0, y1 - y0)
    if inter <= 0.0:
        return 0.0
    area_a = max(1.0, (a[2] - a[0]) * (a[3] - a[1]))
    area_b = max(1.0, (b[2] - b[0]) * (b[3] - b[1]))
    return inter / max(1.0, area_a + area_b - inter)


def _dedup_boxes(boxes: list[list[float]], confs: list[float], iou_thresh: float = 0.50) -> list[list[float]]:
    order = sorted(range(len(boxes)), key=lambda i: confs[i], reverse=True)
    kept: list[list[float]] = []
    for idx in order:
        cand = list(boxes[idx])
        merged = False
        for k, prev in enumerate(kept):
            if _box_iou(cand, prev) > iou_thresh:
                # Union overlapping detections so partial-hand boxes include full fingertips.
                kept[k] = [
                    min(prev[0], cand[0]),
                    min(prev[1], cand[1]),
                    max(prev[2], cand[2]),
                    max(prev[3], cand[3]),
                ]
                merged = True
                break
        if not merged:
            kept.append(cand)
    return kept


def _ellipse_mask(h: int, w: int, box: list[float]) -> "np.ndarray":
    import cv2
    import numpy as np

    mask = np.zeros((h, w), dtype=np.uint8)
    x0, y0, x1, y1 = [int(round(v)) for v in box]
    cx, cy = (x0 + x1) // 2, (y0 + y1) // 2
    rx, ry = max(2, (x1 - x0) // 2), max(2, (y1 - y0) // 2)
    cv2.ellipse(mask, (cx, cy), (rx, ry), 0, 0, 360, 255, -1)
    return mask


class SmartMaskWorker:
    def __init__(self, models_dir: Path):
        self.models_dir = models_dir
        self._sam_image_key = None
        self._sam = None
        self._face_yolo = None
        self._hand_yolo = None
        self._anime_isnet = None
        self._cached_image_key: tuple[str, int, int] | None = None
        self._cached_bgr = None
        self._cached_shape: tuple[int, int] = (0, 0)

    def _device(self):
        import torch

        return 0 if torch.cuda.is_available() else "cpu"

    def _load_image(self, image_path: str):
        import cv2
        import numpy as np

        p = Path(image_path)
        st = p.stat()
        key = (str(p.resolve()), st.st_mtime_ns, st.st_size)
        if self._cached_image_key == key and self._cached_bgr is not None:
            return self._cached_bgr, False
        # Unicode-safe Windows image read via np.fromfile + imdecode
        raw = np.fromfile(str(p), dtype=np.uint8)
        bgr = cv2.imdecode(raw, cv2.IMREAD_COLOR)
        if bgr is None:
            raise ValueError(f"无法读取图片：{image_path}")
        self._cached_image_key = key
        self._cached_bgr = bgr
        self._cached_shape = (int(bgr.shape[0]), int(bgr.shape[1]))
        return bgr, True

    def _ensure_sam_for_image(self, image_path: str):
        from ultralytics import SAM, settings

        settings.update({"sync": False})
        bgr, _ = self._load_image(image_path)
        h, w = bgr.shape[:2]
        if self._sam is None:
            sam_path = self.models_dir / "person_detection" / "sam2.1_b.pt"
            if not sam_path.is_file():
                raise FileNotFoundError(f"未找到 SAM 2.1 分割模型：{sam_path}")
            self._sam = SAM(str(sam_path))
            # Initialize predictor & encode this image once
            self._sam.predict(
                bgr,
                bboxes=[[0, 0, min(16, w), min(16, h)]],
                device=self._device(),
                retina_masks=True,
                verbose=False,
            )
        elif self._sam_image_key != self._cached_image_key or self._sam.predictor is None or getattr(self._sam.predictor, "features", None) is None:
            if self._sam.predictor is not None:
                self._sam.predictor.reset_image()
                self._sam.predictor.set_image(bgr)
            else:
                self._sam.predict(
                    bgr,
                    bboxes=[[0, 0, min(16, w), min(16, h)]],
                    device=self._device(),
                    retina_masks=True,
                    verbose=False,
                )
        self._sam_image_key = self._cached_image_key
        return self._sam.predictor, bgr

    def _ensure_face_yolo(self):
        if self._face_yolo is None:
            from ultralytics import YOLO, settings

            settings.update({"sync": False})
            path = self.models_dir / "person_detection" / "face_yolov8n.pt"
            if not path.is_file():
                raise FileNotFoundError(f"未找到面部检测模型：{path}")
            self._face_yolo = YOLO(str(path))
        return self._face_yolo

    def _ensure_hand_yolo(self):
        if self._hand_yolo is None:
            from ultralytics import YOLO, settings

            settings.update({"sync": False})
            path = self.models_dir / "hand_detection" / "hand_yolov8n.pt"
            if not path.is_file():
                raise FileNotFoundError(f"未找到手部检测模型：{path}")
            self._hand_yolo = YOLO(str(path))
        return self._hand_yolo

    def _segment_person_isnet(self, bgr) -> "np.ndarray":
        import cv2
        import numpy as np
        import torch
        import torch.nn.functional as F
        from safetensors import safe_open

        model_path = self.models_dir / "person_detection" / "anime-seg" / "model.safetensors"
        isnet_dir = self.models_dir / "person_detection" / "anime-seg"
        if not model_path.is_file() or not (isnet_dir / "isnet.py").is_file():
            raise FileNotFoundError("未找到动漫人物分割模型 anime-seg")

        if self._anime_isnet is None:
            if str(isnet_dir) not in sys.path:
                sys.path.insert(0, str(isnet_dir))
            from isnet import ISNetDIS

            dev = "cuda:0" if torch.cuda.is_available() else "cpu"
            model = ISNetDIS().to(dev)
            with safe_open(str(model_path), framework="pt", device=dev) as weights:
                state = {
                    k.removeprefix("net."): weights.get_tensor(k)
                    for k in weights.keys()
                    if k.startswith("net.")
                }
            model.load_state_dict(state, strict=True)
            self._anime_isnet = (model.eval(), dev)

        model, dev = self._anime_isnet
        h, w = bgr.shape[:2]
        rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB).astype(np.float32) / 255.0
        size = 1024
        rh, rw = (size, max(1, int(size * w / h))) if h > w else (max(1, int(size * h / w)), size)
        py, px = (size - rh) // 2, (size - rw) // 2
        tens = torch.from_numpy(rgb).permute(2, 0, 1).unsqueeze(0).to(device=dev, dtype=torch.float32)
        padded = torch.zeros((1, 3, size, size), device=dev)
        padded[:, :, py : py + rh, px : px + rw] = F.interpolate(
            tens, size=(rh, rw), mode="bilinear", align_corners=False
        )
        with torch.inference_mode():
            if dev.startswith("cuda"):
                with torch.autocast("cuda", dtype=torch.float16):
                    pred = model(padded)[0][0].sigmoid().float()
            else:
                pred = model(padded)[0][0].sigmoid().float()
        pred = pred[:, :, py : py + rh, px : px + rw]
        alpha = F.interpolate(pred, size=(h, w), mode="bilinear", align_corners=False)[0, 0]
        return (alpha.detach().cpu().numpy() > 0.5).astype(np.uint8) * 255

    @staticmethod
    def _save_mask(mask, out_path: str) -> dict:
        import cv2
        import numpy as np

        m = (mask > 127).astype(np.uint8) * 255
        Path(out_path).parent.mkdir(parents=True, exist_ok=True)
        ok, buf = cv2.imencode(".png", m)
        if not ok:
            raise RuntimeError("保存识别蒙版失败")
        Path(out_path).write_bytes(buf.tobytes())
        ys, xs = np.where(m > 0)
        bbox = [int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1] if xs.size else None
        return {"pixels": int(xs.size), "bbox": bbox}

    def handle(self, req: dict) -> dict:
        import numpy as np

        cmd = req.get("cmd")
        if cmd == "ping":
            import torch

            return {"ok": True, "cuda": bool(torch.cuda.is_available())}

        t0 = time.monotonic()
        image_path = req["image"]
        out_path = req["out"]

        if cmd == "segment_box":
            predictor, bgr = self._ensure_sam_for_image(image_path)
            h, w = bgr.shape[:2]
            x0, y0, x1, y1 = [float(v) for v in req["box"]]
            x0, x1 = max(0.0, min(x0, x1)), min(float(w), max(x0, x1))
            y0, y1 = max(0.0, min(y0, y1)), min(float(h), max(y0, y1))
            res = predictor(bboxes=[[x0, y0, x1, y1]], multimask_output=False)[0]
            if res.masks is None or len(res.masks.data) == 0:
                mask = _ellipse_mask(h, w, [x0, y0, x1, y1])
            else:
                mask = (res.masks.data[0].detach().cpu().numpy() > 0.5).astype(np.uint8) * 255
            meta = self._save_mask(mask, out_path)
            return {"ok": True, **meta, "count": 1, "ms": round((time.monotonic() - t0) * 1000, 1)}

        if cmd == "segment_stroke":
            predictor, bgr = self._ensure_sam_for_image(image_path)
            h, w = bgr.shape[:2]
            raw_pts = req.get("points") or []
            if not raw_pts:
                raise ValueError("缺少画笔采样点")
            pts = [[max(0.0, min(float(w - 1), float(p[0]))), max(0.0, min(float(h - 1), float(p[1])))] for p in raw_pts]
            # Evenly subsample up to 8 points to keep SAM fast & clean
            if len(pts) > 8:
                idxs = np.linspace(0, len(pts) - 1, 8).round().astype(int).tolist()
                pts = [pts[i] for i in dict.fromkeys(idxs)]
            labels = [1] * len(pts)
            res = predictor(points=[pts], labels=[labels], multimask_output=True)[0]
            if res.masks is None or len(res.masks.data) == 0:
                raise RuntimeError("未能从当前画笔位置识别出目标区域")
            candidates = [(m.detach().cpu().numpy() > 0.5).astype(np.uint8) for m in res.masks.data]
            total_px = float(h * w)
            # Pick the tightest mask covering >= 80% of sampled stroke points (avoids leaking into whole image)
            scored = []
            for m in candidates:
                hits = sum(1 for px, py in pts if m[int(round(py)), int(round(px))] > 0)
                hit_ratio = hits / len(pts)
                area = int(m.sum())
                area_ratio = area / max(1.0, total_px)
                scored.append((hit_ratio, area_ratio, area, m))
            good = [item for item in scored if item[0] >= 0.79 and 0.0005 <= item[1] <= 0.85]
            if good:
                good.sort(key=lambda item: item[2])
                chosen = good[0][3] * 255
            else:
                scored.sort(key=lambda item: (-item[0], item[2]))
                chosen = scored[0][3] * 255
            meta = self._save_mask(chosen, out_path)
            return {"ok": True, **meta, "count": 1, "ms": round((time.monotonic() - t0) * 1000, 1)}

        if cmd == "detect_auto":
            target = req.get("target")
            bgr, _ = self._load_image(image_path)
            h, w = bgr.shape[:2]

            if target == "person":
                mask = self._segment_person_isnet(bgr)
                meta = self._save_mask(mask, out_path)
                return {"ok": True, **meta, "count": 1 if meta["pixels"] > 0 else 0, "ms": round((time.monotonic() - t0) * 1000, 1)}

            if target == "face":
                yolo = self._ensure_face_yolo()
                yres = yolo.predict(bgr, conf=0.25, device=self._device(), verbose=False)[0]
            elif target == "hand":
                yolo = self._ensure_hand_yolo()
                yres = yolo.predict(bgr, conf=0.20, device=self._device(), verbose=False)[0]
            else:
                raise ValueError(f"不支持的自动识别类型：{target}")

            boxes = yres.boxes.xyxy.detach().cpu().numpy().tolist() if yres.boxes is not None else []
            confs = yres.boxes.conf.detach().cpu().numpy().tolist() if yres.boxes is not None else []
            boxes = _dedup_boxes(boxes, confs, iou_thresh=0.55)
            if not boxes:
                return {"ok": True, "pixels": 0, "bbox": None, "count": 0, "boxes": [], "ms": round((time.monotonic() - t0) * 1000, 1)}

            combined = np.zeros((h, w), dtype=np.uint8)
            try:
                predictor, _ = self._ensure_sam_for_image(image_path)
                sres = predictor(bboxes=boxes, multimask_output=False)[0]
                if sres.masks is not None and len(sres.masks.data) > 0:
                    for idx, mk in enumerate(sres.masks.data):
                        m_bin = (mk.detach().cpu().numpy() > 0.5).astype(np.uint8) * 255
                        if target == "face" and idx < len(boxes):
                            # Keep face mask cleanly inside the face box (above neck/collar), fill tiny holes, drop speckles.
                            import cv2

                            bx0, by0, bx1, by1 = boxes[idx]
                            bw, bh = bx1 - bx0, by1 - by0
                            cx0 = max(0, int(round(bx0 - bw * 0.05)))
                            cy0 = max(0, int(round(by0 - bh * 0.05)))
                            cx1 = min(w, int(round(bx1 + bw * 0.05)))
                            cy1 = min(h, int(round(by1 - bh * 0.06)))
                            clipped = np.zeros_like(m_bin)
                            clipped[cy0:cy1, cx0:cx1] = m_bin[cy0:cy1, cx0:cx1]
                            kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (15, 15))
                            clipped = cv2.morphologyEx(clipped, cv2.MORPH_CLOSE, kernel)
                            n_cc, labels, stats, _ = cv2.connectedComponentsWithStats((clipped > 0).astype(np.uint8), 8)
                            if n_cc >= 2:
                                largest = 1 + int(np.argmax(stats[1:, cv2.CC_STAT_AREA]))
                                m_bin = ((labels == largest).astype(np.uint8)) * 255
                            else:
                                m_bin = clipped
                        combined = np.maximum(combined, m_bin)
            except Exception:
                combined = np.zeros((h, w), dtype=np.uint8)

            if int((combined > 0).sum()) == 0:
                for b in boxes:
                    combined = np.maximum(combined, _ellipse_mask(h, w, b))

            meta = self._save_mask(combined, out_path)
            return {
                "ok": True,
                **meta,
                "count": len(boxes),
                "boxes": [[int(round(v)) for v in b] for b in boxes],
                "ms": round((time.monotonic() - t0) * 1000, 1),
            }

        raise ValueError(f"未知分割命令：{cmd}")


def main() -> int:
    models_dir = Path(sys.argv[1]).resolve()
    worker = SmartMaskWorker(models_dir)
    proto_out = sys.stdout
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
            if req.get("cmd") == "shutdown":
                proto_out.write(json.dumps({"ok": True}) + "\n")
                proto_out.flush()
                break
            with redirect_stdout(sys.stderr):
                resp = worker.handle(req)
        except Exception as exc:
            resp = {"ok": False, "error": str(exc), "trace": traceback.format_exc(limit=3)}
        proto_out.write(json.dumps(resp, ensure_ascii=False) + "\n")
        proto_out.flush()
    return 0


if __name__ == "__main__":
    # Keep Ultralytics' preferences and caches separate from other local projects.
    with tempfile.TemporaryDirectory(prefix="localdraw-mask-config-") as config:
        os.environ["YOLO_CONFIG_DIR"] = config
        os.environ["YOLO_OFFLINE"] = "true"
        raise SystemExit(main())
