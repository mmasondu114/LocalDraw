"""True masked inpainting (full-canvas & crop-and-stitch) with bit-exact pixel preservation."""

from __future__ import annotations

import copy
import hashlib
import io
import math
import secrets
import shutil
import time
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from PIL import Image, ImageChops, ImageFilter

from . import comfyui, engine as e, image_size, prompt_models, second_pass
from .lora_folders import matches as lora_matches_checkpoint
from .paths import DATA
from .quick_sample import selected_loras
from .repository import LOCK
from .style_presets import inherit_style_prompts, style_fields
from .telemetry import ComfyProgress, emit

ALLOWED_MODES = ("crop", "full")
ALLOWED_PROMPT_MODES = ("append", "replace")
ALLOWED_CROP_RESOLUTIONS = ("auto", "512", "768", "1024")
ALLOWED_SAMPLERS = second_pass.ALLOWED_SAMPLERS
ALLOWED_SCHEDULERS = second_pass.ALLOWED_SCHEDULERS
VAE_TILED_THRESHOLD = second_pass.VAE_TILED_THRESHOLD
MAX_MASK_BYTES = 40_000_000

DEFAULT_DENOISE = 0.45
DEFAULT_MASK_FEATHER = 12
DEFAULT_MASK_EXPAND = 8
DEFAULT_CONTEXT_PADDING = 96
DEFAULT_CROP_RESOLUTION = "auto"

DEFAULT_PRESETS: dict[str, dict] = {
    "hand": {
        "key": "hand",
        "label": "手部修复",
        "prompt_mode": "append",
        "prompt": (
            "anatomically accurate hands, five natural fingers, clean finger joints, "
            "natural palm and knuckles, crisp linework, seamless lighting and skin tone"
        ),
        "mode": "crop",
        "denoise": 0.50,
        "mask_feather": 12,
        "mask_expand": 10,
        "context_padding": 112,
        "crop_resolution": "auto",
    },
    "face": {
        "key": "face",
        "label": "面部修复",
        "prompt_mode": "append",
        "prompt": (
            "refined anime facial features, crisp luminous eyes, delicate expressive eyelashes, "
            "clean anime linework, natural skin shading, preserve original eye color and expression"
        ),
        "mode": "crop",
        "denoise": 0.38,
        "mask_feather": 12,
        "mask_expand": 6,
        "context_padding": 128,
        "crop_resolution": "1024",
    },
    "clothing": {
        "key": "clothing",
        "label": "服装修改",
        "prompt_mode": "append",
        "prompt": (
            "intricate fabric folds, sharp tailoring details, realistic material texture, "
            "natural shadows and highlights matching surrounding scene"
        ),
        "mode": "crop",
        "denoise": 0.62,
        "mask_feather": 14,
        "mask_expand": 10,
        "context_padding": 128,
        "crop_resolution": "1024",
    },
}


def load_presets(ui_state) -> dict[str, dict]:
    """Load editable inpainting presets from UIStateStore, merged with defaults."""
    out = copy.deepcopy(DEFAULT_PRESETS)
    saved = ui_state.get("inpaint_presets") if ui_state is not None else None
    if isinstance(saved, dict):
        for key, default in DEFAULT_PRESETS.items():
            row = saved.get(key)
            if not isinstance(row, dict):
                continue
            merged = dict(default)
            if isinstance(row.get("label"), str) and row["label"].strip():
                merged["label"] = row["label"].strip()[:24]
            if row.get("prompt_mode") in ALLOWED_PROMPT_MODES:
                merged["prompt_mode"] = row["prompt_mode"]
            if isinstance(row.get("prompt"), str):
                merged["prompt"] = row["prompt"][:4000]
            if row.get("mode") in ALLOWED_MODES:
                merged["mode"] = row["mode"]
            if type(row.get("denoise")) in (int, float) and 0.05 <= float(row["denoise"]) <= 1.0:
                merged["denoise"] = round(float(row["denoise"]), 2)
            if type(row.get("mask_feather")) is int and 0 <= row["mask_feather"] <= 128:
                merged["mask_feather"] = row["mask_feather"]
            if type(row.get("mask_expand")) is int and 0 <= row["mask_expand"] <= 128:
                merged["mask_expand"] = row["mask_expand"]
            if type(row.get("context_padding")) is int and 0 <= row["context_padding"] <= 512:
                merged["context_padding"] = row["context_padding"]
            if row.get("crop_resolution") in ALLOWED_CROP_RESOLUTIONS:
                merged["crop_resolution"] = row["crop_resolution"]
            out[key] = merged
    return out


def save_presets(ui_state, presets: dict[str, dict]) -> dict[str, dict]:
    """Persist customized presets to UIStateStore and return normalized copy."""
    clean = copy.deepcopy(DEFAULT_PRESETS)
    for key in DEFAULT_PRESETS:
        row = (presets or {}).get(key)
        if not isinstance(row, dict):
            continue
        merged = dict(clean[key])
        if isinstance(row.get("label"), str) and row["label"].strip():
            merged["label"] = row["label"].strip()[:24]
        if row.get("prompt_mode") in ALLOWED_PROMPT_MODES:
            merged["prompt_mode"] = row["prompt_mode"]
        if isinstance(row.get("prompt"), str):
            merged["prompt"] = row["prompt"][:4000]
        if row.get("mode") in ALLOWED_MODES:
            merged["mode"] = row["mode"]
        if type(row.get("denoise")) in (int, float) and 0.05 <= float(row["denoise"]) <= 1.0:
            merged["denoise"] = round(float(row["denoise"]), 2)
        if type(row.get("mask_feather")) is int and 0 <= row["mask_feather"] <= 128:
            merged["mask_feather"] = row["mask_feather"]
        if type(row.get("mask_expand")) is int and 0 <= row["mask_expand"] <= 128:
            merged["mask_expand"] = row["mask_expand"]
        if type(row.get("context_padding")) is int and 0 <= row["context_padding"] <= 512:
            merged["context_padding"] = row["context_padding"]
        if row.get("crop_resolution") in ALLOWED_CROP_RESOLUTIONS:
            merged["crop_resolution"] = row["crop_resolution"]
        clean[key] = merged
    if ui_state is not None:
        ui_state.set("inpaint_presets", clean)
    return clean


def inpaint_input_dir() -> Path:
    return (DATA / "comfy-input" / "inpaint").resolve()


def recommended_steps(checkpoint: str, denoise: float, inherited_steps: int | None = None) -> int:
    """Compute a clean default step count (keeping distilled Krea2 inside its sweet spot)."""
    family = prompt_models.MODELS.get(checkpoint or "", (None, None))[1]
    base = prompt_models.defaults(checkpoint or "")
    if family == "krea2":
        return max(4, min(8, int(round(13.0 * float(denoise)))))
    if checkpoint == "anima-turbo-v1.1.safetensors":
        return max(4, min(10, int(round(14.0 * float(denoise)))))
    if isinstance(inherited_steps, int) and 1 <= inherited_steps <= 100:
        return inherited_steps
    return int(base["steps"])


def _fast_dilate_binary(mask_l: Image.Image, radius: int) -> Image.Image:
    """Exact Chebyshev dilation of binary mask support in C via separable BoxBlur steps."""
    binary = mask_l.point(lambda v: 255 if v > 0 else 0)
    rem = int(radius)
    while rem > 0:
        # Radius <= 5 guarantees 255 / (11*11) >= 2 > 0 in uint8, never underflowing.
        step = min(rem, 5)
        binary = binary.filter(ImageFilter.BoxBlur(step)).point(lambda v: 255 if v > 0 else 0)
        rem -= step
    return binary


def process_mask(raw_mask: Image.Image, expand_px: int = DEFAULT_MASK_EXPAND, feather_px: int = DEFAULT_MASK_FEATHER) -> tuple[Image.Image, Image.Image]:
    """Expand and feather a grayscale mask with strict finite support <= expand_px + feather_px.

    Returns (effective_mask_L, strict_support_L) where every pixel strictly outside
    `expand_px + feather_px` from any nonzero pixel in `raw_mask` is guaranteed to be 0.
    """
    raw_l = raw_mask.convert("L")
    expand = max(0, int(expand_px))
    feather = max(0, int(feather_px))
    support = _fast_dilate_binary(raw_l, expand + feather)
    expanded = _fast_dilate_binary(raw_l, expand) if expand > 0 else raw_l.copy()
    if feather > 0:
        # Expand outward by half the feather width, then apply 2-pass finite-support BoxBlur
        # whose total radius equals the remaining half. This preserves 255 strength over the
        # expanded core while smoothly feathering to 0 strictly inside `expand + feather`.
        d0 = feather // 2
        rem = feather - d0
        feathered = _fast_dilate_binary(expanded, d0) if d0 > 0 else expanded.copy()
        b1 = max(1, rem // 2)
        b2 = rem - b1
        if b1 > 0:
            feathered = feathered.filter(ImageFilter.BoxBlur(b1))
        if b2 > 0:
            feathered = feathered.filter(ImageFilter.BoxBlur(b2))
        if expand == 0:
            feathered = ImageChops.lighter(raw_l, feathered)
        effective = ImageChops.multiply(feathered, support)
    else:
        effective = ImageChops.multiply(expanded, support)
    return effective, support


def freeze_mask_bytes(raw_bytes: bytes | bytearray, expected_size: tuple[int, int]) -> dict:
    """Validate and freeze a user-painted grayscale mask PNG for reproducible inpainting."""
    e.need(isinstance(raw_bytes, (bytes, bytearray)) and 0 < len(raw_bytes) <= MAX_MASK_BYTES, "蒙版数据无效")
    try:
        with Image.open(io.BytesIO(raw_bytes)) as opened:
            opened.verify()
        with Image.open(io.BytesIO(raw_bytes)) as opened:
            size = opened.size
            e.need(size == tuple(expected_size), f"蒙版分辨率 {size[0]}×{size[1]} 与原图 {expected_size[0]}×{expected_size[1]} 不一致")
            mask_l = opened.convert("L")
            e.need(mask_l.getbbox() is not None, "请先用画笔涂抹需要局部重绘的区域")
            buf = io.BytesIO()
            mask_l.save(buf, format="PNG")
            png_bytes = buf.getvalue()
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError("无法读取蒙版图片") from exc

    digest = hashlib.sha256(png_bytes).hexdigest()
    target = inpaint_input_dir() / f"mask-{digest}.png"
    target.parent.mkdir(parents=True, exist_ok=True)
    if not target.exists() or target.read_bytes() != png_bytes:
        target.write_bytes(png_bytes)
    return {
        "mask": "inpaint/" + target.name,
        "mask_sha256": digest,
        "width": int(size[0]),
        "height": int(size[1]),
    }


def resolve_mask_path(record: dict) -> Path:
    e.need(isinstance(record, dict) and isinstance(record.get("mask"), str) and record["mask"], "蒙版记录无效")
    root = inpaint_input_dir()
    target = (DATA / "comfy-input" / record["mask"]).resolve()
    e.need(target.is_relative_to(root) and target.is_file(), "蒙版文件不存在或已失效")
    content = target.read_bytes()
    e.need(hashlib.sha256(content).hexdigest() == record.get("mask_sha256"), "蒙版文件校验失败")
    return target


def compute_crop_box(
    mask_bbox: tuple[int, int, int, int],
    img_size: tuple[int, int],
    context_padding: int = DEFAULT_CONTEXT_PADDING,
) -> tuple[int, int, int, int]:
    """Compute a padded crop box around the mask bbox (covering all disconnected regions)."""
    w, h = int(img_size[0]), int(img_size[1])
    x0, y0, x1, y1 = map(int, mask_bbox)
    pad = max(0, int(context_padding))
    cx0 = max(0, x0 - pad)
    cy0 = max(0, y0 - pad)
    cx1 = min(w, x1 + pad)
    cy1 = min(h, y1 + pad)

    # Guarantee minimum 64px span (when image allows) so VAE downsampling has enough context.
    min_side = min(64, w, h)
    if cx1 - cx0 < min_side:
        need = min_side - (cx1 - cx0)
        cx0 = max(0, cx0 - need // 2)
        cx1 = min(w, cx0 + min_side)
        cx0 = max(0, cx1 - min_side)
    if cy1 - cy0 < min_side:
        need = min_side - (cy1 - cy0)
        cy0 = max(0, cy0 - need // 2)
        cy1 = min(h, cy0 + min_side)
        cy0 = max(0, cy1 - min_side)
    return (cx0, cy0, cx1, cy1)


def alignment_for(checkpoint: str) -> int:
    return second_pass.alignment_for(checkpoint)


def crop_target_dimensions(crop_w: int, crop_h: int, crop_resolution: str, checkpoint: str) -> tuple[int, int]:
    """Compute aspect-ratio-preserving target dimensions for crop-mode inpainting."""
    align = alignment_for(checkpoint)
    longest = max(1, crop_w, crop_h)
    if crop_resolution == "auto":
        if longest < 1024:
            target_long = min(1024, max(768, int(round(longest * 2.0))))
        else:
            target_long = min(1280, longest)
    else:
        target_long = int(crop_resolution)
    scale = target_long / longest
    tw = max(align, int(math.floor(crop_w * scale / align + 0.5)) * align)
    th = max(align, int(math.floor(crop_h * scale / align + 0.5)) * align)
    tw = min(2048, tw)
    th = min(2048, th)
    return tw, th


def full_target_dimensions(width: int, height: int, checkpoint: str) -> tuple[int, int]:
    """Align full canvas dimensions to model latent grid while keeping already-aligned sizes exact."""
    align = alignment_for(checkpoint)
    tw = max(align, int(math.floor(width / align + 0.5)) * align)
    th = max(align, int(math.floor(height / align + 0.5)) * align)
    e.need(tw <= 4096 and th <= 4096, "图片分辨率超过 4096 像素上限")
    return tw, th


def composite_inpaint(
    orig_rgb: Image.Image,
    generated_rgb: Image.Image,
    effective_mask_l: Image.Image,
    strict_support_l: Image.Image,
    crop_box: tuple[int, int, int, int] | None = None,
) -> Image.Image:
    """Lossless RGB compositing guaranteeing 0 pixel change outside `strict_support_l`."""
    orig = orig_rgb.convert("RGB")
    gen = generated_rgb.convert("RGB")
    if crop_box is None:
        if gen.size != orig.size:
            gen = gen.resize(orig.size, Image.Resampling.LANCZOS)
        blended = Image.composite(gen, orig, effective_mask_l)
    else:
        cx0, cy0, cx1, cy1 = crop_box
        crop_sz = (cx1 - cx0, cy1 - cy0)
        if gen.size != crop_sz:
            gen = gen.resize(crop_sz, Image.Resampling.LANCZOS)
        orig_crop = orig.crop(crop_box)
        mask_crop = effective_mask_l.crop(crop_box)
        blended_crop = Image.composite(gen, orig_crop, mask_crop)
        blended = orig.copy()
        blended.paste(blended_crop, (cx0, cy0))
    # Final hard clamp: pixels where strict_support_l == 0 are bit-for-bit original.
    return Image.composite(blended, orig, strict_support_l)


def verify_zero_diff_outside(
    orig_rgb: Image.Image,
    result_rgb: Image.Image,
    raw_mask_l: Image.Image,
    expand_px: int,
    feather_px: int,
) -> dict:
    """Measure pixel differences strictly outside and inside the mask+expand+feather region."""
    orig = orig_rgb.convert("RGB")
    res = result_rgb.convert("RGB")
    e.need(orig.size == res.size, "原图与结果图分辨率不一致")
    _, support = process_mask(raw_mask_l, expand_px, feather_px)
    diff = ImageChops.difference(orig, res)
    inv_support = ImageChops.invert(support)
    # Check each R/G/B channel strictly outside support
    max_outside = 0
    changed_outside = 0
    for ch in diff.split():
        masked = ImageChops.multiply(ch, inv_support)
        lo, hi = masked.getextrema()
        if hi > max_outside:
            max_outside = hi
        if hi > 0:
            hist = masked.histogram()
            changed_outside += sum(hist[1:])
    # Also check that pixels INSIDE the mask actually changed
    max_inside = 0
    changed_inside = 0
    for ch in diff.split():
        masked_in = ImageChops.multiply(ch, support)
        _, hi = masked_in.getextrema()
        if hi > max_inside:
            max_inside = hi
        if hi > 0:
            hist = masked_in.histogram()
            changed_inside += sum(hist[1:])
    return {
        "max_diff_outside": int(max_outside),
        "changed_channels_outside": int(changed_outside),
        "zero_diff_outside": max_outside == 0 and changed_outside == 0,
        "max_diff_inside": int(max_inside),
        "changed_channels_inside": int(changed_inside),
    }


def _resolve_chain_batches(index: dict, image_id: str) -> list[tuple[dict, dict]]:
    """Walk from `image_id` back through `source_image_id` ancestors (cycle-safe)."""
    chain = []
    seen = set()
    cur = image_id
    while cur and cur not in seen:
        seen.add(cur)
        batch, img = second_pass.find_image(index, cur)
        if batch is None or img is None:
            break
        chain.append((batch, img))
        cur = batch.get("source_image_id") or (batch.get("inpaint") or {}).get("source_image_id") or (batch.get("second_pass") or {}).get("source_image_id")
    return chain


def inherited_params(repo, pid: str, image_id: str) -> dict:
    """Extract the exact actual generation parameters of any historical image for reuse or inpainting."""
    repo.get(pid)
    index = comfyui.drawing_state(repo, pid)
    chain = _resolve_chain_batches(index, image_id)
    e.need(bool(chain), "找不到该历史图片记录，请刷新后重试")
    batch, img = chain[0]

    # For upscale_only second passes, inherit checkpoint/prompts/loras from nearest generative ancestor.
    gen_batch, gen_img = batch, img
    for anc_b, anc_i in chain:
        sp = anc_b.get("second_pass") if isinstance(anc_b.get("second_pass"), dict) else {}
        if sp.get("method") != "upscale_only":
            gen_batch, gen_img = anc_b, anc_i
            break

    image_root = (repo.folder(pid) / "images").resolve()
    img_path = (image_root / img["file"]).resolve()
    e.need(img_path.is_relative_to(image_root) and img_path.is_file(), "图片文件已缺失")
    with Image.open(img_path) as im:
        width, height = im.size

    cp = gen_batch.get("checkpoint") or comfyui.config()["checkpoint"]
    defaults = prompt_models.defaults(cp)
    settings = gen_batch.get("settings") or {}
    ro = gen_batch.get("render_options") or {}
    inp_meta = gen_batch.get("inpaint") if isinstance(gen_batch.get("inpaint"), dict) else {}
    sp_meta = gen_batch.get("second_pass") if isinstance(gen_batch.get("second_pass"), dict) else {}

    sampler_name = (
        inp_meta.get("sampler_name")
        or sp_meta.get("sampler_name")
        or settings.get("sampler_name")
        or defaults["sampler_name"]
    )
    if sampler_name not in ALLOWED_SAMPLERS:
        sampler_name = defaults["sampler_name"]
    scheduler = (
        inp_meta.get("scheduler")
        or sp_meta.get("scheduler")
        or settings.get("scheduler")
        or defaults["scheduler"]
    )
    if scheduler not in ALLOWED_SCHEDULERS:
        scheduler = defaults["scheduler"]
    steps = int(inp_meta.get("steps") or sp_meta.get("steps") or settings.get("steps") or defaults["steps"])
    cfg_val = float(
        inp_meta.get("cfg")
        if inp_meta.get("cfg") is not None
        else (settings.get("cfg") if settings.get("cfg") is not None else defaults["cfg"])
    )

    # Actual seed used for THIS exact image (not the batch start seed!)
    actual_seed = img.get("seed")
    if actual_seed is None:
        actual_seed = gen_img.get("seed")
    if isinstance(actual_seed, bool) or not isinstance(actual_seed, int):
        actual_seed = None

    loras = []
    for l in gen_batch.get("loras") or []:
        if not isinstance(l, dict) or not l.get("file"):
            continue
        loras.append({
            "file": comfyui.lora_file_key(l["file"]),
            "weight": float(l.get("weight", 0.7)),
            "trigger_words": str(l.get("trigger_words") or ""),
            **style_fields(l),
            **({"region": l["region"]} if l.get("region") else {}),
            **({"region_prompt": l["region_prompt"]} if l.get("region_prompt") else {}),
            **({"character_id": l["character_id"]} if l.get("character_id") else {}),
        })

    # Inherit aspect_ratio / resolution from nearest batch that recorded them
    aspect_ratio = None
    resolution = None
    for anc_b, _ in chain:
        anc_ro = anc_b.get("render_options") or {}
        if not aspect_ratio and anc_ro.get("aspect_ratio"):
            aspect_ratio = str(anc_ro["aspect_ratio"])
        if not resolution and anc_ro.get("resolution"):
            resolution = str(anc_ro["resolution"])
    if not aspect_ratio:
        aspect_ratio = next(
            (label for label, size in image_size.DEFAULT_SIZES.items() if size == (width, height)),
            None,
        )
        if not aspect_ratio:
            divisor = math.gcd(width, height)
            aspect_ratio = f"{width // divisor}:{height // divisor}"
    if not resolution:
        longest = max(width, height)
        resolution = str(longest) if str(longest) in image_size.RESOLUTIONS else "default"

    positive = str(gen_img.get("user_positive") or gen_img.get("positive") or "")
    negative = str(gen_img.get("negative") or "")
    inpaint_round = int(inp_meta.get("round") or 0) if batch.get("kind") == "inpaint" else 0

    return {
        "image_id": image_id,
        "batch_id": batch.get("id", ""),
        "panel_id": batch.get("panel_id", "P001-K01"),
        "panel_hash": batch.get("panel_hash", ""),
        "kind": batch.get("kind") or "base",
        "file": img["file"],
        "width": width,
        "height": height,
        "checkpoint": cp,
        "positive": positive,
        "negative": negative,
        "seed": actual_seed,
        "input_seed": img.get("input_seed"),
        "batch_index": img.get("batch_index"),
        "sampler_name": sampler_name,
        "scheduler": scheduler,
        "steps": steps,
        "cfg": cfg_val,
        "loras": loras,
        "aspect_ratio": aspect_ratio,
        "resolution": resolution,
        "delta_matte_skin": bool(settings.get("delta_matte_skin", ro.get("delta_matte_skin", True))),
        "consistency_lora": bool(ro.get("consistency_lora", False)),
        "krea2_abliterated_encoder": bool(second_pass.base_used_krea2_abliterated(gen_batch)),
        "krea2_regional_lora": bool(ro.get("krea2_regional_lora", settings.get("krea2_regional_lora", False))),
        "inpaint_round": inpaint_round,
        "source_image_id": batch.get("source_image_id"),
    }


def compose_inpaint_prompt(base_positive: str, inpaint_prompt: str, prompt_mode: str) -> str:
    """Combine or replace the inherited positive prompt with the independent inpaint prompt."""
    base = str(base_positive or "").strip()
    local = str(inpaint_prompt or "").strip()
    if prompt_mode == "replace":
        return local or base
    if not local:
        return base
    if not base:
        return local
    return f"{local}, {base}"


def build_graph(
    checkpoint: str,
    positive: str,
    negative: str,
    seed: int,
    cfg: dict,
    loras: list[dict],
    source_rel_path: str,
    mask_rel_path: str,
    target_size: tuple[int, int],
    denoise: float,
    *,
    use_differential_diffusion: bool = True,
) -> dict:
    """Build a true masked-latent ComfyUI inpainting workflow (SetLatentNoiseMask + DifferentialDiffusion)."""
    family = prompt_models.MODELS.get(checkpoint, (None, None))[1]
    e.need(family != "qwen_edit", "Qwen 编辑模型请直接使用多图参考编辑，暂不支持蒙版潜空间重绘")
    tw, th = int(target_size[0]), int(target_size[1])
    run_cfg = {**cfg, "width": tw, "height": th}
    workflow = comfyui.graph(checkpoint, positive, negative, seed, run_cfg, loras)
    workflow.pop("4", None)
    vae_ref = workflow["6"]["inputs"]["vae"]
    model_ref = workflow["5"]["inputs"]["model"]

    workflow["50"] = {"class_type": "LoadImage", "inputs": {"image": source_rel_path}}
    workflow["51"] = {"class_type": "LoadImage", "inputs": {"image": mask_rel_path}}
    workflow["52"] = {"class_type": "ImageToMask", "inputs": {"image": ["51", 0], "channel": "red"}}
    workflow["53"] = {"class_type": "VAEEncode", "inputs": {"pixels": ["50", 0], "vae": vae_ref}}
    workflow["54"] = {
        "class_type": "SetLatentNoiseMask",
        "inputs": {"samples": ["53", 0], "mask": ["52", 0]},
    }
    if use_differential_diffusion:
        workflow["55"] = {
            "class_type": "DifferentialDiffusion",
            "inputs": {"model": model_ref, "strength": 1.0},
        }
        workflow["5"]["inputs"]["model"] = ["55", 0]
    workflow["5"]["inputs"]["latent_image"] = ["54", 0]
    workflow["5"]["inputs"]["denoise"] = float(denoise)
    workflow["5"]["inputs"]["steps"] = int(run_cfg["steps"])
    workflow["5"]["inputs"]["cfg"] = float(run_cfg["cfg"])
    workflow["5"]["inputs"]["sampler_name"] = run_cfg["sampler_name"]
    workflow["5"]["inputs"]["scheduler"] = run_cfg["scheduler"]

    if tw * th >= VAE_TILED_THRESHOLD:
        workflow["6"] = {
            "class_type": "VAEDecodeTiled",
            "inputs": {
                "samples": ["5", 0],
                "vae": vae_ref,
                "tile_size": 1024,
                "overlap": 256,
                "temporal_size": 64,
                "temporal_overlap": 8,
            },
        }
    return workflow


def validate_request(repo, pid: str, request: dict) -> dict:
    """Validate an inpainting request and freeze its mask if raw bytes are supplied."""
    p = repo.get(pid)
    source_id = request.get("source_image_id")
    e.need(isinstance(source_id, str) and bool(source_id), "请选择要局部重绘的图片")
    inherited = inherited_params(repo, pid, source_id)

    source_path = (repo.folder(pid) / "images" / inherited["file"]).resolve()
    image_root = (repo.folder(pid) / "images").resolve()
    e.need(source_path.is_relative_to(image_root) and source_path.is_file(), "原图文件已缺失")
    orig_size = (inherited["width"], inherited["height"])

    if request.get("mask_record") is not None:
        mask_record = copy.deepcopy(request["mask_record"])
        mask_path = resolve_mask_path(mask_record)
        with Image.open(mask_path) as m_im:
            e.need(m_im.size == orig_size, "蒙版分辨率与原图不一致")
            e.need(m_im.convert("L").getbbox() is not None, "蒙版不能为空")
    else:
        mask_bytes = request.get("mask_png_bytes")
        e.need(isinstance(mask_bytes, (bytes, bytearray)) and len(mask_bytes) > 0, "请先绘制蒙版区域")
        mask_record = freeze_mask_bytes(mask_bytes, orig_size)
        mask_path = resolve_mask_path(mask_record)

    discovery = comfyui.discover(probe=False)
    checkpoint = request.get("checkpoint") or inherited["checkpoint"]
    e.need(checkpoint in discovery["checkpoints"], "选定的绘图模型未安装：" + str(checkpoint))
    family = prompt_models.MODELS.get(checkpoint, (None, None))[1]
    e.need(family != "qwen_edit", "Qwen 编辑模型暂不支持蒙版局部重绘，请使用 Krea 2 / Anima / MOSS / SDXL")

    mode = request.get("mode", "crop")
    e.need(mode in ALLOWED_MODES, "重绘模式仅支持 crop（裁切放大）或 full（全图蒙版）")

    prompt_mode = request.get("prompt_mode", "append")
    e.need(prompt_mode in ALLOWED_PROMPT_MODES, "提示词模式仅支持 append（追加）或 replace（替换）")

    base_positive = request.get("base_positive")
    if base_positive is None:
        base_positive = inherited["positive"]
    e.need(isinstance(base_positive, str) and len(base_positive) <= 24000, "原正向提示词过长")

    inpaint_prompt = request.get("inpaint_prompt", "")
    e.need(isinstance(inpaint_prompt, str) and len(inpaint_prompt) <= 12000, "局部重绘提示词过长")
    user_positive = compose_inpaint_prompt(base_positive, inpaint_prompt, prompt_mode)
    e.need(1 <= len(user_positive.strip()) <= 24000, "请填写正向提示词或局部重绘提示词")

    negative = request.get("negative")
    if negative is None:
        negative = inherited["negative"]
    e.need(isinstance(negative, str) and len(negative) <= 12000, "负面提示词过长")

    denoise = request.get("denoise", DEFAULT_DENOISE)
    e.need(type(denoise) in (int, float) and 0.05 <= float(denoise) <= 1.0, "重绘幅度须为 0.05–1.0")
    denoise = round(float(denoise), 3)

    mask_feather = request.get("mask_feather", DEFAULT_MASK_FEATHER)
    e.need(type(mask_feather) is int and 0 <= mask_feather <= 128, "蒙版羽化须为 0–128 像素整数")

    mask_expand = request.get("mask_expand", DEFAULT_MASK_EXPAND)
    e.need(type(mask_expand) is int and 0 <= mask_expand <= 128, "蒙版扩张须为 0–128 像素整数")

    context_padding = request.get("context_padding", DEFAULT_CONTEXT_PADDING)
    e.need(type(context_padding) is int and 0 <= context_padding <= 512, "上下文扩展须为 0–512 像素整数")

    crop_resolution = str(request.get("crop_resolution", DEFAULT_CROP_RESOLUTION))
    e.need(crop_resolution in ALLOWED_CROP_RESOLUTIONS, "裁切分辨率仅支持 auto / 512 / 768 / 1024")

    count = request.get("count", 1)
    e.need(type(count) is int and 1 <= count <= 8, "重绘张数须为 1–8 张")

    seed = request.get("seed")
    if seed is not None:
        e.need(type(seed) is int and 0 <= seed < 2**53, "种子须为 0 至 9007199254740991 的整数")

    defaults = prompt_models.defaults(checkpoint)
    sampler_name = request.get("sampler_name") or inherited["sampler_name"] or defaults["sampler_name"]
    e.need(sampler_name in ALLOWED_SAMPLERS, "采样器无效：" + str(sampler_name))
    scheduler = request.get("scheduler") or inherited["scheduler"] or defaults["scheduler"]
    e.need(scheduler in ALLOWED_SCHEDULERS, "调度器无效：" + str(scheduler))

    steps = request.get("steps")
    if steps is None or steps == "":
        steps = recommended_steps(checkpoint, denoise, inherited["steps"])
    else:
        e.need(type(steps) is int and 1 <= steps <= 100, "采样步数须为 1–100 的整数")

    cfg_val = request.get("cfg")
    if cfg_val is None or cfg_val == "":
        cfg_val = inherited["cfg"] if checkpoint == inherited["checkpoint"] else defaults["cfg"]
        if family == "krea2":
            cfg_val = 1.2 if negative.strip() else 1.0
    else:
        e.need(type(cfg_val) in (int, float) and 1.0 <= float(cfg_val) <= 20.0, "CFG 须为 1.0–20.0")
        cfg_val = round(float(cfg_val), 2)

    raw_loras = request.get("loras")
    if raw_loras is None:
        raw_loras = [
            l for l in inherited["loras"]
            if lora_matches_checkpoint(comfyui.lora_file_key(l.get("file", "")), checkpoint)
        ]
    use_styles = request.get("use_style_prompts", True)
    e.need(type(use_styles) is bool, "画风词开关无效")
    if isinstance(raw_loras, list):
        if not use_styles:
            raw_loras = [
                {k: v for k, v in row.items() if k != "style_prompts"} if isinstance(row, dict) else row
                for row in raw_loras
            ]
        elif "mask_record" not in request:
            # Frozen requests must not consult newer source metadata to fill an empty style.
            raw_loras = inherit_style_prompts(raw_loras, inherited["loras"])
    loras = selected_loras(raw_loras, checkpoint, discovery)

    krea2_regional_lora = bool(
        request["krea2_regional_lora"]
        if "krea2_regional_lora" in request and request["krea2_regional_lora"] is not None
        else (inherited["krea2_regional_lora"] if family == "krea2" else False)
    )
    krea2_abliterated_encoder = bool(
        request["krea2_abliterated_encoder"]
        if "krea2_abliterated_encoder" in request and request["krea2_abliterated_encoder"] is not None
        else (inherited["krea2_abliterated_encoder"] if family == "krea2" else False)
    )
    delta_matte_skin = bool(
        request["delta_matte_skin"]
        if "delta_matte_skin" in request and request["delta_matte_skin"] is not None
        else inherited["delta_matte_skin"]
    )

    from .lora_inspection import apply_lora_triggers

    if prompt_models.krea2_regional_active(checkpoint, {"krea2_regional_lora": krea2_regional_lora}, loras):
        final_positive = apply_lora_triggers(
            user_positive,
            [l for l in loras if prompt_models.lora_region(l) == "global"],
        )
    else:
        final_positive = apply_lora_triggers(
            prompt_models.merge_fallback_region_prompts(user_positive, loras),
            loras,
        )

    return {
        "project": p,
        "panel_id": inherited["panel_id"],
        "panel_hash": inherited["panel_hash"],
        "use_style_prompts": use_styles,
        "source_image_id": source_id,
        "source_path": source_path,
        "orig_size": orig_size,
        "mask_record": mask_record,
        "mask_path": mask_path,
        "checkpoint": checkpoint,
        "mode": mode,
        "prompt_mode": prompt_mode,
        "base_positive": base_positive,
        "inpaint_prompt": inpaint_prompt,
        "user_positive": user_positive,
        "positive": final_positive,
        "negative": negative,
        "denoise": denoise,
        "mask_feather": mask_feather,
        "mask_expand": mask_expand,
        "context_padding": context_padding,
        "crop_resolution": crop_resolution,
        "count": count,
        "seed": seed,
        "sampler_name": sampler_name,
        "scheduler": scheduler,
        "steps": steps,
        "cfg": cfg_val,
        "loras": loras,
        "krea2_regional_lora": krea2_regional_lora,
        "krea2_abliterated_encoder": krea2_abliterated_encoder,
        "delta_matte_skin": delta_matte_skin,
        "inpaint_round": inherited["inpaint_round"] + 1,
        "aspect_ratio": inherited["aspect_ratio"],
        "resolution": inherited["resolution"],
    }


def prepare_queue_request(repo, pid: str, request: dict) -> dict:
    """Validate and freeze an inpainting request into a JSON-serializable night-queue payload."""
    spec = validate_request(repo, pid, request)
    return {
        "action": "inpaint",
        "use_style_prompts": spec["use_style_prompts"],
        "source_image_id": spec["source_image_id"],
        "mask_record": spec["mask_record"],
        "checkpoint": spec["checkpoint"],
        "mode": spec["mode"],
        "prompt_mode": spec["prompt_mode"],
        "base_positive": spec["base_positive"],
        "inpaint_prompt": spec["inpaint_prompt"],
        "negative": spec["negative"],
        "denoise": spec["denoise"],
        "mask_feather": spec["mask_feather"],
        "mask_expand": spec["mask_expand"],
        "context_padding": spec["context_padding"],
        "crop_resolution": spec["crop_resolution"],
        "count": spec["count"],
        "seed": spec["seed"],
        "sampler_name": spec["sampler_name"],
        "scheduler": spec["scheduler"],
        "steps": spec["steps"],
        "cfg": spec["cfg"],
        "loras": spec["loras"],
        "krea2_regional_lora": spec["krea2_regional_lora"],
        "krea2_abliterated_encoder": spec["krea2_abliterated_encoder"],
        "delta_matte_skin": spec["delta_matte_skin"],
        "candidate_count": spec["count"],
    }


def _rewrite_workflow_for_run(workflow: dict, lora_files: dict, transient: bool) -> dict:
    for node in workflow.values():
        if node["class_type"] in ("LoraLoader", "DeltaMixQ35LoraLoader", "Krea2LoRA"):
            inputs = node["inputs"]
            inputs["lora_name"] = lora_files[comfyui.lora_file_key(inputs["lora_name"])]
    if transient:
        for node in workflow.values():
            if node["class_type"] == "SaveImage":
                node["class_type"] = "PreviewImage"
                node["inputs"].pop("filename_prefix", None)
                node["inputs"]["_cache_bust"] = uuid.uuid4().hex
    return workflow


def _submit_and_fetch(workflow: dict, cfg: dict, bid: str, update, batch: dict, persist, detail: str, transient: bool):
    from .task_control import checkpoint as task_checkpoint, TaskCancelled

    watcher = ComfyProgress(cfg["endpoint"], bid)
    job = None
    record = None
    try:
        emit(update, "提交局部重绘任务", "ComfyUI", detail=detail)
        batch["submission_pending"] = True
        persist()
        response = comfyui.api("/prompt", {"prompt": workflow, "client_id": bid})
        batch["submission_pending"] = False
        e.need(not response.get("node_errors"), "ComfyUI 节点校验失败：" + e.encoded(response.get("node_errors")))
        job = response["prompt_id"]
        batch["active_prompt"] = job
        persist()

        deadline = time.monotonic() + cfg["timeout_seconds"]
        last_history = 0.0
        while time.monotonic() < deadline:
            try:
                task_checkpoint()
            except TaskCancelled:
                try:
                    comfyui.api("/interrupt", {}, timeout=2)
                except Exception:
                    pass
                raise
            event = watcher.poll(job, workflow)
            if event:
                update({"runtime": event})
            if time.monotonic() - last_history >= 0.8:
                last_history = time.monotonic()
                record = comfyui.api("/history/" + job).get(job)
                if record:
                    break
        e.need(record, "ComfyUI 局部重绘超时；请检查绘图队列")
        e.need(record.get("status", {}).get("status_str") != "error", "ComfyUI 局部重绘执行失败，请查看绘图日志")
        images = [im for out in record.get("outputs", {}).values() for im in out.get("images", [])]
        e.need(images, "ComfyUI 未返回局部重绘图片")
        query = urllib.parse.urlencode(images[0])
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(cfg["endpoint"] + "/view?" + query, timeout=30) as resp:
            content = resp.read(80_000_001)
        e.need(len(content) <= 80_000_000, "返回图片过大")
        return job, content
    finally:
        if transient and job and record:
            comfyui.cleanup_prompt_output(job, record)
        watcher.close()


def run(app, pid: str, request: dict, update=None, jid: str = "") -> dict:
    """Execute full or crop-and-stitch masked inpainting and composite losslessly onto the original."""
    from .task_control import checkpoint as task_checkpoint, TaskCancelled

    if update is None:
        update = lambda *_a, **_k: None
    spec = validate_request(app.repo, pid, request)
    p = spec["project"]
    checkpoint = spec["checkpoint"]
    orig_w, orig_h = spec["orig_size"]
    transient = bool(p.get("transient"))

    with Image.open(spec["source_path"]) as im:
        orig_rgb = im.convert("RGB")
    with Image.open(spec["mask_path"]) as m_im:
        raw_mask_l = m_im.convert("L")

    effective_mask_l, strict_support_l = process_mask(
        raw_mask_l, spec["mask_expand"], spec["mask_feather"]
    )
    eff_bbox = effective_mask_l.getbbox()
    e.need(eff_bbox is not None, "蒙版区域为空，请重新涂抹")

    crop_box: tuple[int, int, int, int] | None = None
    if spec["mode"] == "crop":
        crop_box = compute_crop_box(eff_bbox, (orig_w, orig_h), spec["context_padding"])
        cx0, cy0, cx1, cy1 = crop_box
        tw, th = crop_target_dimensions(cx1 - cx0, cy1 - cy0, spec["crop_resolution"], checkpoint)
        work_img = orig_rgb.crop(crop_box)
        work_mask = effective_mask_l.crop(crop_box)
        if work_img.size != (tw, th):
            work_img = work_img.resize((tw, th), Image.Resampling.LANCZOS)
            work_mask = work_mask.resize((tw, th), Image.Resampling.LANCZOS)
    else:
        tw, th = full_target_dimensions(orig_w, orig_h, checkpoint)
        work_img = orig_rgb if (tw, th) == (orig_w, orig_h) else orig_rgb.resize((tw, th), Image.Resampling.LANCZOS)
        work_mask = effective_mask_l if (tw, th) == (orig_w, orig_h) else effective_mask_l.resize((tw, th), Image.Resampling.LANCZOS)

    cfg = comfyui.config()
    cfg.update(prompt_models.defaults(checkpoint))
    cfg["steps"] = spec["steps"]
    cfg["cfg"] = spec["cfg"]
    cfg["sampler_name"] = spec["sampler_name"]
    cfg["scheduler"] = spec["scheduler"]
    cfg["literal_prompt"] = True
    cfg["delta_matte_skin"] = spec["delta_matte_skin"]
    cfg["krea2_abliterated_encoder"] = spec["krea2_abliterated_encoder"]
    cfg["krea2_regional_lora"] = spec["krea2_regional_lora"]
    cfg["transient"] = transient
    if crop_box is not None:
        cfg["krea2_tile_crop"] = (*crop_box, orig_w, orig_h)

    bid = uuid.uuid4().hex
    folder = app.repo.folder(pid) / "images" / bid
    folder.mkdir(parents=True, exist_ok=True)
    raw_mask_l.save(folder / "mask-raw.png", format="PNG")
    effective_mask_l.save(folder / "mask-effective.png", format="PNG")

    run_input_dir = inpaint_input_dir() / f"run-{bid[:12]}"
    run_input_dir.mkdir(parents=True, exist_ok=True)
    work_img_path = run_input_dir / "source.png"
    work_mask_path = run_input_dir / "mask.png"
    work_img.save(work_img_path, format="PNG")
    work_mask.convert("RGB").save(work_mask_path, format="PNG")
    source_rel = f"inpaint/{run_input_dir.name}/source.png"
    mask_rel = f"inpaint/{run_input_dir.name}/mask.png"

    inpaint_meta = {
        "source_image_id": spec["source_image_id"],
        "round": spec["inpaint_round"],
        "use_style_prompts": spec["use_style_prompts"],
        "mode": spec["mode"],
        "prompt_mode": spec["prompt_mode"],
        "inpaint_prompt": spec["inpaint_prompt"],
        "base_positive": spec["base_positive"],
        "denoise": spec["denoise"],
        "mask_feather": spec["mask_feather"],
        "mask_expand": spec["mask_expand"],
        "context_padding": spec["context_padding"],
        "crop_resolution": spec["crop_resolution"],
        "crop_box": list(crop_box) if crop_box else None,
        "work_size": [tw, th],
        "width": orig_w,
        "height": orig_h,
        "sampler_name": spec["sampler_name"],
        "scheduler": spec["scheduler"],
        "steps": spec["steps"],
        "cfg": spec["cfg"],
        "mask_raw_file": f"{bid}/mask-raw.png",
        "mask_effective_file": f"{bid}/mask-effective.png",
        "mask_sha256": spec["mask_record"]["mask_sha256"],
    }
    e.save(folder / "inpaint-params.json", {
        **inpaint_meta,
        "checkpoint": checkpoint,
        "positive": spec["positive"],
        "user_positive": spec["user_positive"],
        "negative": spec["negative"],
        "loras": spec["loras"],
        "seed": spec["seed"],
        "count": spec["count"],
    })

    batch = {
        "id": bid,
        "kind": "inpaint",
        "source_image_id": spec["source_image_id"],
        "panel_id": spec["panel_id"],
        "panel_hash": spec["panel_hash"],
        "checkpoint": checkpoint,
        "created": e.stamp(),
        "status": "running",
        "images": [],
        "source": "ComfyUI 局部蒙版重绘",
        "settings": cfg,
        "count": spec["count"],
        "loras": spec["loras"],
        "inpaint": inpaint_meta,
        "render_options": {
            "direct_prompt": True,
            "inpaint": True,
            "aspect_ratio": spec["aspect_ratio"],
            "resolution": spec["resolution"],
            "sample_job": jid,
            "krea2_regional_lora": spec["krea2_regional_lora"],
            "krea2_abliterated_encoder": spec["krea2_abliterated_encoder"],
            "delta_matte_skin": spec["delta_matte_skin"],
        },
    }

    def persist():
        with LOCK:
            index = comfyui.drawing_state(app.repo, pid)
            index["batches"] = [b for b in index["batches"] if b["id"] != bid] + [copy.deepcopy(batch)]
            e.save(app.repo.folder(pid) / "images/index.json", index)

    started = time.monotonic()
    try:
        update("准备局部重绘模型")
        try:
            from . import inpaint_segment

            inpaint_segment.service().release()
        except Exception:
            pass
        app.model.stop()
        app.comfy.start()
        status = comfyui.discover()
        e.need(status["ready"], "ComfyUI 尚未启动")
        lora_files = status.get("lora_files") or {
            comfyui.lora_file_key(name): name for name in status.get("loras", [])
        }
        e.need(checkpoint in status["checkpoints"], "选定的绘图模型未在 ComfyUI 中就绪")
        for lora in spec["loras"]:
            e.need(lora["file"] in lora_files, "LoRA 文件不在 ComfyUI 可用列表中：" + lora["file"])
        if prompt_models.krea2_regional_active(checkpoint, cfg, spec["loras"]):
            comfyui.verify_krea2_regional_nodes()
        e.need("SetLatentNoiseMask" in comfyui.api("/object_info/SetLatentNoiseMask"),
               "ComfyUI 缺少 SetLatentNoiseMask 节点")
        use_diff = spec["mask_feather"] > 0 and "DifferentialDiffusion" in comfyui.api("/object_info/DifferentialDiffusion")
        persist()

        for i in range(spec["count"]):
            task_checkpoint()
            seed = (spec["seed"] + i) % (2**53) if spec["seed"] is not None else secrets.randbelow(2**53)
            remaining = (time.monotonic() - started) / i * (spec["count"] - i) if i else None
            mode_lbl = f"裁切 {tw}×{th}" if crop_box else f"全图 {tw}×{th}"
            update({
                "message": f"局部重绘第 {i + 1}/{spec['count']} 张（{mode_lbl}）",
                "progress": {"completed": i, "total": spec["count"], "unit": "张（局部重绘）"},
                "eta": {"remaining_seconds": remaining, "scope": "局部重绘", "basis": "本轮实测耗时"},
            })

            workflow = build_graph(
                checkpoint,
                spec["positive"],
                spec["negative"],
                seed,
                cfg,
                spec["loras"],
                source_rel,
                mask_rel,
                (tw, th),
                spec["denoise"],
                use_differential_diffusion=use_diff,
            )
            _rewrite_workflow_for_run(workflow, lora_files, transient)
            e.save(folder / f"workflow-{i + 1}.json", workflow)

            job, content = _submit_and_fetch(
                workflow, cfg, bid, update, batch, persist,
                f"第 {i + 1}/{spec['count']} 张 · {mode_lbl}", transient,
            )
            with Image.open(io.BytesIO(content)) as gen_im:
                gen_rgb = gen_im.convert("RGB")
            composited = composite_inpaint(orig_rgb, gen_rgb, effective_mask_l, strict_support_l, crop_box)
            name = f"{i + 1}.png"
            out_path = folder / name
            composited.save(out_path, format="PNG")

            batch["images"].append({
                "id": f"{bid}-{i + 1}",
                "file": f"{bid}/{name}",
                "seed": seed,
                "input_seed": spec["seed"],
                "batch_index": i,
                "prompt_id": job,
                "positive": spec["positive"],
                "user_positive": spec["user_positive"],
                "negative": spec["negative"],
                "width": orig_w,
                "height": orig_h,
                "review": {"verdict": "unreviewed"},
            })
            persist()
            update({
                "message": f"已完成局部重绘 {i + 1}/{spec['count']} 张",
                "progress": {"completed": i + 1, "total": spec["count"], "unit": "张（局部重绘）"},
            })

        batch["status"] = "done"
        persist()
        return {
            "batch": bid,
            "source_image_id": spec["source_image_id"],
            "mode": spec["mode"],
            "round": spec["inpaint_round"],
            "images": [im["id"] for im in batch["images"]],
        }
    except TaskCancelled:
        batch.update(status="cancelled", submission_pending=False)
        persist()
        raise
    except Exception as exc:
        batch.update(status="failed", error=str(exc), submission_pending=False)
        persist()
        raise
    finally:
        if run_input_dir.exists():
            shutil.rmtree(run_input_dir, ignore_errors=True)
        app.comfy.stop()
