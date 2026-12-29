"""Local diffusion model profiles used by the studio's prompt renderer."""
from .installed_assets import models as model_directory
from .lora_inspection import trigger_present_in_prompt
from .paths import ROOT

MODELS = {
    "qwen_image_edit_2511_fp8mixed.safetensors": ("Qwen Image Edit 2511 · 多图参考试验", "qwen_edit", 40, 4.0, "euler", "simple"),
    "Anima-3.8B-v1.1.safetensors": ("Anima 3.8B v1.1", "anima38", 40, 6.0, "res_multistep", "beta"),
    "anima-aesthetic-v1.1.safetensors": ("Anima Aesthetic v1.1", "anima", 30, 4.0, "er_sde", "simple"),
    "anima-turbo-v1.1.safetensors": ("Anima Turbo v1.1", "anima", 10, 1.0, "euler", "simple"),
    "2.9DeMixV7.5.safetensors": ("Anima Delta Mix 2.9B v7.5 Flat", "anima", 35, 4.5, "euler_ancestral", "normal"),
    "animaDeltaMix38BQwen0_deltaMixV60.safetensors": ("Anima Delta Mix v6", "delta", 35, 4.5, "dpmpp_2m", "sgm_uniform"),
    "krea2_anime_uwu_v2_w8a8.safetensors": ("Krea 2 Anime UWU v2.0 W8A8", "krea2", 8, 1.0, "euler", "simple"),
    "krea2_turbo_fp8_scaled.safetensors": ("Krea2 Turbo · FP8", "krea2", 8, 1.0, "euler", "simple"),
    "krea2_turbo_bf16.safetensors": ("Krea2 Turbo · BF16 高精度", "krea2", 8, 1.0, "euler", "simple"),
    "moodyKrea2Mix_v3_Global_BF16_abilirated.safetensors": ("Moody Krea 2 Mix v3 Global BF16 (abilirated)", "krea2", 8, 1.0, "euler", "simple"),
    "moss_image_sft_bf16.safetensors": ("MOSS-Image SFT · BF16 高精度", "moss_image", 25, 2.5, "er_sde", "simple"),
}


KREA2_ABLITERATED_CLIP = "qwen3vl_4b_abliterated_bf16.safetensors"
KREA2_LORA_REGIONS = ("global", "auto", "left", "right", "center", "top", "bottom")
_KREA2_KEEP_DYNAMIC_VRAM = {
    "krea2_turbo_bf16.safetensors",
    "krea2_turbo_fp8_scaled.safetensors",
    "krea2_anime_uwu_v2_w8a8.safetensors",
}
_KREA2_EXPLICIT_BOXES = {
    "left": (0.0, 0.0, 0.48, 1.0),
    "right": (0.52, 0.0, 1.0, 1.0),
    "center": (0.22, 0.0, 0.78, 1.0),
    "top": (0.0, 0.0, 1.0, 0.48),
    "bottom": (0.0, 0.52, 1.0, 1.0),
}


def lora_region(lora):
    region = str((lora or {}).get("region") or "global").strip().lower()
    return region if region in KREA2_LORA_REGIONS else "global"


def krea2_regional_active(checkpoint, cfg, loras):
    if MODELS.get(checkpoint, (None, None))[1] != "krea2":
        return False
    if not (cfg or {}).get("krea2_regional_lora", False) or not loras:
        return False
    regional = [l for l in loras if lora_region(l) != "global"]
    if not regional:
        return False
    if any(lora_region(l) != "auto" for l in regional):
        return True
    return len(regional) >= 2


def build_krea2_region_prompt(items):
    """Build isolated per-region prompt from explicit descriptions and LoRA triggers."""
    from .lora_inspection import apply_lora_triggers
    from .lora_names import display_name

    parts = [str(l.get("region_prompt") or "").strip() for l in items]
    text = ", ".join(p for p in parts if p)
    text = apply_lora_triggers(text, items)
    if text.strip():
        return text
    return ", ".join(display_name(l["file"]) for l in items)


def merge_fallback_region_prompts(positive, loras):
    """Append any regional descriptions when falling back to non-regional generation."""
    base = str(positive or "")
    extras = []
    seen = set()
    for lora in loras or ():
        desc = str((lora or {}).get("region_prompt") or "").strip()
        if not desc:
            continue
        dlow = desc.lower()
        if dlow in seen or trigger_present_in_prompt(base, desc):
            continue
        seen.add(dlow)
        extras.append(desc)
    if not extras:
        return base
    joined = ", ".join(extras)
    return f"{base.rstrip()}, {joined}" if base.strip() else joined


def group_krea2_regional_loras(loras):
    """Split global vs regional LoRAs, ordering explicit boxes before auto regions."""
    global_loras = []
    explicit_groups = []
    auto_groups = []
    explicit_idx = {}
    for lora in loras or []:
        reg = lora_region(lora)
        if reg == "global":
            global_loras.append(lora)
        elif reg == "auto":
            auto_groups.append(("auto", [lora]))
        elif reg in explicit_idx:
            explicit_groups[explicit_idx[reg]][1].append(lora)
        else:
            explicit_idx[reg] = len(explicit_groups)
            explicit_groups.append((reg, [lora]))
    return global_loras, [*explicit_groups, *auto_groups]


def _allocate_krea2_boxes(region_groups, width, height, tile_crop=None):
    """Compute non-overlapping pixel boxes, reserving explicit regions before auto."""
    explicit_boxes = [_KREA2_EXPLICIT_BOXES[reg] for reg, _ in region_groups if reg != "auto"]
    n_auto = sum(1 for reg, _ in region_groups if reg == "auto")
    if n_auto:
        if not explicit_boxes:
            fx0, fy0, fx1, fy1 = (0.0, 0.0, 1.0, 1.0)
        else:
            min_x0 = min(b[0] for b in explicit_boxes)
            min_y0 = min(b[1] for b in explicit_boxes)
            max_x1 = max(b[2] for b in explicit_boxes)
            max_y1 = max(b[3] for b in explicit_boxes)
            candidates = [
                (0.0, 0.0, min_x0 - 0.04, 1.0),
                (max_x1 + 0.04, 0.0, 1.0, 1.0),
                (0.0, 0.0, 1.0, min_y0 - 0.04),
                (0.0, max_y1 + 0.04, 1.0, 1.0),
            ]
            valid = [c for c in candidates if c[2] - c[0] >= 0.15 and c[3] - c[1] >= 0.15]
            if not valid:
                raise ValueError("自动防串没有剩余区域，请为该 LoRA 指定具体位置")
            fx0, fy0, fx1, fy1 = max(valid, key=lambda c: (c[2] - c[0]) * (c[3] - c[1]))
        gap = min(0.04, (fx1 - fx0) * 0.08) if n_auto > 1 else 0.0
        col_w = ((fx1 - fx0) - gap * (n_auto - 1)) / n_auto

    if tile_crop is not None:
        tx0, ty0, tx1, ty1, full_w, full_h = tile_crop
    else:
        tx0, ty0, tx1, ty1, full_w, full_h = 0, 0, width, height, width, height

    allocated = []
    auto_idx = 0
    for reg_name, items in region_groups:
        if reg_name in _KREA2_EXPLICIT_BOXES:
            x0, y0, x1, y1 = _KREA2_EXPLICIT_BOXES[reg_name]
        else:
            x0 = fx0 + auto_idx * (col_w + gap)
            x1 = fx1 if auto_idx == n_auto - 1 else x0 + col_w
            y0, y1 = fy0, fy1
            auto_idx += 1
        px0 = max(0, min(full_w - 1, int(round(x0 * full_w))))
        py0 = max(0, min(full_h - 1, int(round(y0 * full_h))))
        px1 = max(px0 + 1, min(full_w, int(round(x1 * full_w))))
        py1 = max(py0 + 1, min(full_h, int(round(y1 * full_h))))
        ix0, iy0 = max(px0, tx0), max(py0, ty0)
        ix1, iy1 = min(px1, tx1), min(py1, ty1)
        if ix1 <= ix0 or iy1 <= iy0:
            continue
        allocated.append((reg_name, items, ix0 - tx0, iy0 - ty0, ix1 - ix0, iy1 - iy0))
    return allocated


def krea2_abliterated_available():
    return (model_directory(ROOT) / "text_encoders" / KREA2_ABLITERATED_CLIP).is_file()


def default_krea2_abliterated(checkpoint):
    return False


def installed():
    from .qwen_edit import CHECKPOINT, ASSETS
    return [name for name in MODELS if (model_directory(ROOT) / "diffusion_models" / name).is_file()
            and (name != CHECKPOINT or all((model_directory(ROOT) / asset).is_file() for asset in ASSETS))]


def defaults(checkpoint):
    p = MODELS.get(checkpoint)
    if p:
        return dict(steps=p[2], cfg=p[3], sampler_name=p[4], scheduler=p[5])
    return dict(steps=28, cfg=5.0, sampler_name="euler_ancestral", scheduler="normal")


def base_loader(checkpoint):
    if checkpoint not in MODELS:
        return {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": checkpoint}}
    if MODELS[checkpoint][1] == "anima38":
        return {"class_type": "Anima38BV2Loader", "inputs": {"model_name": checkpoint}}
    return {"class_type": "UNETLoader", "inputs": {"unet_name": checkpoint, "weight_dtype": "default"}}


def graph(checkpoint, positive, negative, seed, cfg, loras=None):
    from .delta_style import apply as apply_delta_style
    positive, negative = apply_delta_style(checkpoint, positive, negative, cfg)
    family = MODELS[checkpoint][1]
    if family == "qwen_edit":
        from .qwen_edit import graph as edit_graph
        return edit_graph(checkpoint, positive, negative, seed, cfg, loras)
    if family == "anima38":
        from .anima import graph as anima_graph
        return anima_graph(checkpoint, positive, negative, seed, cfg, loras)
    krea = family == "krea2"
    zero_negative = krea and (cfg["cfg"] == 1.0 or not negative.strip())
    moss = family == "moss_image"
    clip_name = ("qwen3vl_4b_bf16.safetensors" if checkpoint in ("krea2_turbo_bf16.safetensors",
                         "moodyKrea2Mix_v3_Global_BF16_abilirated.safetensors")
                 else "qwen3vl_4b_fp8_scaled.safetensors" if krea
                 else "qwen3.5_9b_bf16.safetensors" if moss else "qwen_3_06b_base.safetensors")
    if krea:
        use_abliterated = cfg.get("krea2_abliterated_encoder")
        if use_abliterated is None:
            use_abliterated = default_krea2_abliterated(checkpoint)
        if use_abliterated:
            encoder = model_directory(ROOT) / "text_encoders" / KREA2_ABLITERATED_CLIP
            if encoder.is_file():
                clip_name = encoder.name
    nodes = {
        "1": base_loader(checkpoint),
        "10": {"class_type": "CLIPLoader", "inputs": {
            "clip_name": clip_name,
            "type": family if krea or moss else "stable_diffusion", "device": "default"}},
        "12": {"class_type": "VAELoader", "inputs": {"vae_name": "flux2-vae.safetensors" if moss else "qwen_image_vae.safetensors"}},
        "2": {"class_type": "CLIPTextEncode", "inputs": {"clip": ["10", 0], "text": positive}},
        "3": {"class_type": "ConditioningZeroOut", "inputs": {"conditioning": ["2", 0]}} if zero_negative else
             {"class_type": "CLIPTextEncode", "inputs": {"clip": ["10", 0], "text": negative}},
        "4": {"class_type": "EmptyFlux2LatentImage" if moss else "EmptySD3LatentImage", "inputs": {"width": cfg["width"], "height": cfg["height"], "batch_size": 1}},
        "5": {"class_type": "KSampler", "inputs": {
            "model": ["1", 0], "positive": ["2", 0], "negative": ["3", 0], "latent_image": ["4", 0],
            "seed": seed, "steps": cfg["steps"], "cfg": cfg["cfg"], "sampler_name": cfg["sampler_name"],
            "scheduler": cfg["scheduler"], "denoise": 1.0}},
        "6": {"class_type": "VAEDecode", "inputs": {"samples": ["5", 0], "vae": ["12", 0]}},
        "7": {"class_type": "SaveImage", "inputs": {"images": ["6", 0], "filename_prefix": "comic-studio/prompt"}},
    }
    model, clip = ["1", 0], ["10", 0]
    is_regional = krea2_regional_active(checkpoint, cfg, loras)
    if is_regional:
        std_loras, region_groups = group_krea2_regional_loras(loras)
    else:
        std_loras, region_groups = (loras or []), []

    # Global LoRAs always load through standard LoraLoader so CFG branches & Diffusers mapping stay uniform.
    for i, lora in enumerate(std_loras, 20):
        key = str(i)
        inputs = {"model": model, "clip": clip, "lora_name": lora["file"],
                  "strength_model": lora["weight"], "strength_clip": 0.0}
        if family == "delta":
            inputs.update(skip_gen2=True, skip_watch=True)
        nodes[key] = {"class_type": "DeltaMixQ35LoraLoader" if family == "delta" else "LoraLoader", "inputs": inputs}
        model, clip = [key, 0], [key, 1]
    nodes["2"]["inputs"]["clip"] = clip
    if not zero_negative:
        nodes["3"]["inputs"]["clip"] = clip

    allocated = (
        _allocate_krea2_boxes(region_groups, cfg["width"], cfg["height"], cfg.get("krea2_tile_crop"))
        if is_regional
        else []
    )
    if not allocated:
        nodes["5"]["inputs"]["model"] = model
        return nodes

    width, height = cfg["width"], cfg["height"]
    nodes["k2r_canvas"] = {
        "class_type": "SolidMask",
        "inputs": {"value": 0.0, "width": width, "height": height},
    }
    prev_reg_ref = None
    has_explicit = False
    for idx, (reg_name, items, rx, ry, rw, rh) in enumerate(allocated):
        if reg_name != "auto":
            has_explicit = True
        cond_key = f"k2r_r{idx}_cond"
        box_key = f"k2r_r{idx}_box"
        mask_key = f"k2r_r{idx}_mask"
        reg_key = f"k2r_r{idx}_reg"
        nodes[cond_key] = {
            "class_type": "CLIPTextEncode",
            "inputs": {"clip": clip, "text": build_krea2_region_prompt(items)},
        }
        nodes[box_key] = {
            "class_type": "SolidMask",
            "inputs": {"value": 1.0, "width": rw, "height": rh},
        }
        nodes[mask_key] = {
            "class_type": "MaskComposite",
            "inputs": {
                "destination": ["k2r_canvas", 0],
                "source": [box_key, 0],
                "x": rx,
                "y": ry,
                "operation": "or",
            },
        }
        reg_lora_ref = None
        for j, lora in enumerate(items):
            lkey = f"k2r_r{idx}_lora_{j}"
            linputs = {"lora_name": lora["file"], "strength": lora["weight"]}
            if reg_lora_ref is not None:
                linputs["prev_loras"] = reg_lora_ref
            nodes[lkey] = {"class_type": "Krea2LoRA", "inputs": linputs}
            reg_lora_ref = [lkey, 0]

        rinputs = {
            "conditioning": [cond_key, 0],
            "mask": [mask_key, 0],
            "loras": reg_lora_ref,
        }
        if prev_reg_ref is not None:
            rinputs["prev_regions"] = prev_reg_ref
        nodes[reg_key] = {"class_type": "Krea2RegionalPrompt", "inputs": rinputs}
        prev_reg_ref = [reg_key, 0]

    adaptive_mode = "free (ignore boxes)" if not has_explicit else "refine boxes"
    # shortcut: keep DynamicVRAM for mixed-dtype Krea2 checkpoints (regional safe offload stalls them); verify with 2 consecutive turbo_bf16 runs.
    dynamic_vram_mode = "keep DynamicVRAM" if checkpoint in _KREA2_KEEP_DYNAMIC_VRAM else "regional safe"
    nodes["k2r_apply"] = {
        "class_type": "Krea2ApplyRegional",
        "inputs": {
            "model": model,
            "conditioning": ["2", 0],
            "regions": prev_reg_ref,
            "restrict_img_attn": False,
            "exclusive_masks": True,
            "adaptive_masks": adaptive_mode,
            "adaptive_steps": 2,
            "adaptive_threshold": 0.85,
            "base_loras_exclude_regions": False,
            "region_lock_strength": 0.0,
            "region_lock_start": 0.25,
            "region_lock_end": 0.70,
            "restrict_end_percent": 0.55,
            "dynamic_vram_mode": dynamic_vram_mode,
            "unmaskable_layers": "skip",
        },
    }
    nodes["5"]["inputs"]["model"] = ["k2r_apply", 0]
    nodes["5"]["inputs"]["positive"] = ["k2r_apply", 1]
    return nodes
