"""Offline unit & PySide6 UI tests for Masked Local Inpainting & Seed Reuse."""

from __future__ import annotations

import hashlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image, ImageDraw

from comic_workflow import (
    anima_consistency,
    comfyui,
    engine as e,
    inpaint,
    prompt_models,
    quick_sample,
    qwen_edit,
    second_pass,
)
from comic_workflow.app_core import StudioApp
from comic_workflow.repository import Repository
from comic_workflow.task_control import TaskCancelled


class _FakeHTTPResp:
    def __init__(self, payload: bytes):
        self._payload = payload

    def read(self, _limit: int = -1) -> bytes:
        return self._payload

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class _FakeOpener:
    def __init__(self, payload: bytes):
        self._payload = payload

    def open(self, *_args, **_kwargs):
        return _FakeHTTPResp(self._payload)


def _gradient_rgb(size=(320, 240)) -> Image.Image:
    w, h = size
    im = Image.new("RGB", (w, h))
    px = im.load()
    for y in range(h):
        for x in range(w):
            px[x, y] = ((x * 255) // max(1, w - 1), (y * 255) // max(1, h - 1), ((x + y) * 127) // max(1, w + h))
    return im


def _png_bytes(im: Image.Image) -> bytes:
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def _dual_rect_mask(size=(320, 240)) -> Image.Image:
    mask = Image.new("L", size, 0)
    d = ImageDraw.Draw(mask)
    d.rectangle((36, 48, 86, 108), fill=255)    # Region A (e.g. left hand)
    d.rectangle((210, 120, 268, 188), fill=255)  # Region B (e.g. right hand)
    return mask


class InpaintMaskAndCompositeTests(unittest.TestCase):
    def test_process_mask_finite_support_and_zero_leak(self):
        raw = _dual_rect_mask((320, 240))
        eff, support = inpaint.process_mask(raw, expand_px=8, feather_px=12)
        self.assertEqual(eff.size, (320, 240))
        self.assertEqual(support.size, (320, 240))
        # Inside both drawn rectangles must be full 255
        self.assertEqual(eff.getpixel((60, 75)), 255)
        self.assertEqual(eff.getpixel((240, 150)), 255)
        # Strictly outside expand+feather radius (e.g. gap between regions & corners) must be exact 0
        for pt in [(0, 0), (319, 239), (150, 110), (15, 75), (295, 150)]:
            self.assertEqual(support.getpixel(pt), 0, f"support leaked at {pt}")
            self.assertEqual(eff.getpixel(pt), 0, f"effective mask leaked at {pt}")

        # Verify soft feather transition exists between expand and expand+feather
        mid_val = eff.getpixel((86 + 8 + 6, 75))
        self.assertGreater(mid_val, 0)
        self.assertLess(mid_val, 255)

    def test_crop_box_and_dimensions_preserve_aspect_ratio(self):
        box = inpaint.compute_crop_box((40, 50, 260, 190), (1920, 1280), context_padding=96)
        self.assertEqual(box, (0, 0, 356, 286))

        # Auto, 512, 768, 1024 on Krea2 (align 8) and MOSS (align 16)
        for res_opt in ("auto", "512", "768", "1024"):
            tw, th = inpaint.crop_target_dimensions(356, 286, res_opt, "krea2_anime_uwu_v2_w8a8.safetensors")
            self.assertEqual(tw % 8, 0)
            self.assertEqual(th % 8, 0)
            ratio_in = 356 / 286
            ratio_out = tw / th
            self.assertAlmostEqual(ratio_in, ratio_out, delta=0.05)

        mw, mh = inpaint.crop_target_dimensions(356, 286, "768", "moss_image_sft_bf16.safetensors")
        self.assertEqual(mw % 16, 0)
        self.assertEqual(mh % 16, 0)

        fw, fh = inpaint.full_target_dimensions(1920, 1280, "krea2_anime_uwu_v2_w8a8.safetensors")
        self.assertEqual((fw, fh), (1920, 1280))

    def test_lossless_compositing_zero_diff_outside_full_and_crop(self):
        orig = _gradient_rgb((320, 240))
        raw = _dual_rect_mask((320, 240))
        eff, support = inpaint.process_mask(raw, expand_px=8, feather_px=12)

        # Extreme color-shifted fake VAE decode output
        wild_full = Image.new("RGB", (320, 240), (255, 10, 240))
        comp_full = inpaint.composite_inpaint(orig, wild_full, eff, support, crop_box=None)
        diff_full = inpaint.verify_zero_diff_outside(orig, comp_full, raw, 8, 12)
        self.assertTrue(diff_full["zero_diff_outside"], diff_full)
        self.assertEqual(diff_full["max_diff_outside"], 0)
        self.assertEqual(diff_full["changed_channels_outside"], 0)
        self.assertGreater(diff_full["changed_channels_inside"], 1000)

        # Crop mode covering both disconnected regions
        crop_box = inpaint.compute_crop_box(support.getbbox(), orig.size, context_padding=40)
        wild_crop = Image.new("RGB", (512, 384), (10, 250, 20))
        comp_crop = inpaint.composite_inpaint(orig, wild_crop, eff, support, crop_box=crop_box)
        diff_crop = inpaint.verify_zero_diff_outside(orig, comp_crop, raw, 8, 12)
        self.assertTrue(diff_crop["zero_diff_outside"], diff_crop)
        self.assertEqual(diff_crop["max_diff_outside"], 0)
        self.assertEqual(diff_crop["changed_channels_outside"], 0)
        self.assertGreater(diff_crop["changed_channels_inside"], 1000)


class InpaintGraphTests(unittest.TestCase):
    def test_build_graph_wires_true_masked_inpainting_across_families(self):
        cases = [
            ("krea2_anime_uwu_v2_w8a8.safetensors", (1024, 768), False),
            ("krea2_anime_uwu_v2_w8a8.safetensors", (3072, 2048), True),
            ("animaDeltaMix38BQwen0_deltaMixV60.safetensors", (1024, 1024), False),
            ("moss_image_sft_bf16.safetensors", (1024, 1024), False),
        ]
        for cp, target_sz, expect_tiled in cases:
            with self.subTest(cp=cp, size=target_sz):
                defaults = prompt_models.defaults(cp)
                cfg = {
                    **defaults,
                    "krea2_regional_lora": True,
                    "krea2_tile_crop": (100, 100, 900, 700, 1920, 1280),
                }
                wf = inpaint.build_graph(
                    cp,
                    "anime girl hands",
                    "malformed hands",
                    123456789012345,
                    cfg,
                    [],
                    "inpaint/run-test/source.png",
                    "inpaint/run-test/mask.png",
                    target_sz,
                    0.45,
                )
                self.assertNotIn("4", wf)  # EmptyLatentImage removed
                self.assertEqual(wf["50"]["class_type"], "LoadImage")
                self.assertEqual(wf["51"]["class_type"], "LoadImage")
                self.assertEqual(wf["52"]["class_type"], "ImageToMask")
                self.assertEqual(wf["52"]["inputs"]["channel"], "red")
                self.assertEqual(wf["53"]["class_type"], "VAEEncode")
                self.assertEqual(wf["54"]["class_type"], "SetLatentNoiseMask")
                self.assertEqual(wf["55"]["class_type"], "DifferentialDiffusion")
                self.assertEqual(wf["5"]["inputs"]["model"], ["55", 0])
                self.assertEqual(wf["5"]["inputs"]["latent_image"], ["54", 0])
                self.assertEqual(wf["5"]["inputs"]["seed"], 123456789012345)
                self.assertAlmostEqual(wf["5"]["inputs"]["denoise"], 0.45)
                if expect_tiled:
                    self.assertEqual(wf["6"]["class_type"], "VAEDecodeTiled")
                else:
                    self.assertEqual(wf["6"]["class_type"], "VAEDecode")

        with self.assertRaises(ValueError):
            inpaint.build_graph(
                qwen_edit.CHECKPOINT,
                "edit",
                "",
                1,
                prompt_models.defaults(qwen_edit.CHECKPOINT),
                [],
                "inpaint/s.png",
                "inpaint/m.png",
                (1024, 1024),
                0.45,
            )


class InpaintWorkflowAndSeedTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.data = self.root / "data"
        for mod in (inpaint, anima_consistency, qwen_edit, comfyui, second_pass):
            p = patch.object(mod, "DATA", self.data)
            p.start()
            self.addCleanup(p.stop)
        self.app = StudioApp(repo=Repository(self.data / "projects"), keep_alive_comfy=True)
        self.addCleanup(self.app.shutdown)
        self.cp = "krea2_anime_uwu_v2_w8a8.safetensors"
        self.lora_file = "krea2/角色/wisadel.safetensors"
        self.fake_discovery = {
            "ready": True,
            "available": True,
            "checkpoints": [self.cp, "animaDeltaMix38BQwen0_deltaMixV60.safetensors"],
            "loras": [self.lora_file],
            "lora_files": {self.lora_file: self.lora_file},
            "upscale_models": [],
        }
        p_insp = patch("comic_workflow.lora_inspection.inspect_local", return_value={
            self.lora_file: {"structurally_compatible": True, "family": "Krea2"},
        })
        p_insp.start()
        self.addCleanup(p_insp.stop)
        with patch.object(comfyui, "discover", return_value=self.fake_discovery):
            self.pid = quick_sample.create(self.app.repo, {
                "text": "wisadel portrait",
                "negative": "bad hands",
                "checkpoint": self.cp,
                "count": 1,
                "aspect_ratio": "3:2",
            }, persistent=True)["project"]

    def _seed_batch_with_two_images(self, base_seed: int = 9007199254740988) -> tuple[str, str, Path]:
        folder = self.app.repo.folder(self.pid)
        bid = "batch_seed_test"
        bdir = folder / "images" / bid
        bdir.mkdir(parents=True, exist_ok=True)
        img1 = _gradient_rgb((320, 240))
        img2 = _gradient_rgb((320, 240)).transpose(Image.Transpose.FLIP_LEFT_RIGHT)
        p1 = bdir / "1.png"
        p2 = bdir / "2.png"
        img1.save(p1, format="PNG")
        img2.save(p2, format="PNG")

        idx = comfyui.drawing_state(self.app.repo, self.pid)
        idx["batches"].append({
            "id": bid,
            "panel_id": "P001-K01",
            "checkpoint": self.cp,
            "created": e.stamp(),
            "status": "done",
            "count": 2,
            "settings": {
                "sampler_name": "euler",
                "scheduler": "simple",
                "steps": 8,
                "cfg": 1.2,
                "width": 320,
                "height": 240,
            },
            "loras": [
                {"file": self.lora_file, "weight": 0.95, "trigger_words": "ew", "region": "auto"},
            ],
            "render_options": {
                "aspect_ratio": "4:3",
                "resolution": "1920",
                "krea2_regional_lora": True,
                "krea2_abliterated_encoder": False,
                "delta_matte_skin": True,
                "seed": base_seed,
            },
            "images": [
                {
                    "id": f"{bid}-1",
                    "file": f"{bid}/1.png",
                    "seed": base_seed,
                    "input_seed": base_seed,
                    "batch_index": 0,
                    "width": 320,
                    "height": 240,
                    "user_positive": "Wisadel, crisp hands, playful wink",
                    "positive": "ew, Wisadel, crisp hands, playful wink",
                    "negative": "malformed hands, blurry",
                },
                {
                    "id": f"{bid}-2",
                    "file": f"{bid}/2.png",
                    "seed": base_seed + 1,
                    "input_seed": base_seed,
                    "batch_index": 1,
                    "width": 320,
                    "height": 240,
                    "user_positive": "Wisadel, crisp hands, playful wink",
                    "positive": "ew, Wisadel, crisp hands, playful wink",
                    "negative": "malformed hands, blurry",
                },
            ],
        })
        e.save(folder / "images" / "index.json", idx)
        return f"{bid}-1", f"{bid}-2", p2

    def test_run_batch_increments_explicit_seed_without_precision_loss(self):
        large_seed = 9007199254740988  # Near 2**53 - 1
        recorded_seeds: list[int] = []
        fake_png = _png_bytes(_gradient_rgb((64, 64)))

        def fake_api(path, payload=None, **_kw):
            if path == "/prompt":
                recorded_seeds.append(payload["prompt"]["5"]["inputs"]["seed"])
                return {"prompt_id": f"pid-{len(recorded_seeds)}"}
            if path.startswith("/history/"):
                pid_key = path.split("/")[-1]
                return {
                    pid_key: {
                        "outputs": {
                            "7": {"images": [{"filename": "out.png", "subfolder": "", "type": "temp"}]}
                        }
                    }
                }
            return {}

        with (
            patch.object(comfyui, "discover", return_value=self.fake_discovery),
            patch.object(comfyui, "api", side_effect=fake_api),
            patch.object(comfyui.urllib.request, "build_opener", return_value=_FakeOpener(fake_png)),
            patch.object(comfyui, "ComfyProgress") as prog_cls,
        ):
            prog_cls.return_value.state = {}
            prog_cls.return_value.poll.return_value = None
            comfyui.run_batch(
                self.app.repo,
                self.pid,
                "P001-K01",
                lambda *_a, **_k: None,
                checkpoint=self.cp,
                count=3,
                render_options={"seed": large_seed, "input_seed": large_seed},
            )

        self.assertEqual(recorded_seeds, [large_seed, large_seed + 1, large_seed + 2])
        idx_saved = comfyui.drawing_state(self.app.repo, self.pid)
        saved_batch = idx_saved["batches"][-1]
        imgs = saved_batch["images"]
        self.assertEqual([im["seed"] for im in imgs], [large_seed, large_seed + 1, large_seed + 2])
        self.assertEqual([im["input_seed"] for im in imgs], [large_seed, large_seed, large_seed])
        self.assertEqual([im["batch_index"] for im in imgs], [0, 1, 2])

        # Verify JSON round-trip kept exact 53-bit integer precision
        info2 = inpaint.inherited_params(self.app.repo, self.pid, imgs[1]["id"])
        self.assertEqual(info2["seed"], large_seed + 1)
        self.assertEqual(type(info2["seed"]), int)

    def test_inpaint_end_to_end_crop_full_multiround_and_zero_diff(self):
        _, img2_id, img2_path = self._seed_batch_with_two_images(6339957415496143)
        orig_sha = hashlib.sha256(img2_path.read_bytes()).hexdigest()

        raw_mask = _dual_rect_mask((320, 240))
        mask_png = _png_bytes(raw_mask)
        captured_workflows: list[dict] = []

        def fake_api(path, payload=None, **_kw):
            if path == "/object_info/SetLatentNoiseMask":
                return {"SetLatentNoiseMask": {}}
            if path == "/object_info/DifferentialDiffusion":
                return {"DifferentialDiffusion": {}}
            if path == "/prompt":
                captured_workflows.append(payload["prompt"])
                return {"prompt_id": f"inp-{len(captured_workflows)}"}
            if path.startswith("/history/"):
                pid_key = path.split("/")[-1]
                return {
                    pid_key: {
                        "outputs": {
                            "7": {"images": [{"filename": "res.png", "subfolder": "", "type": "temp"}]}
                        }
                    }
                }
            return {}

        # Return an aggressively recolored image to simulate extreme VAE color drift outside mask
        shifted_png = _png_bytes(Image.new("RGB", (768, 576), (250, 30, 220)))

        with (
            patch.object(comfyui, "discover", return_value=self.fake_discovery),
            patch.object(self.app.comfy, "start"),
            patch.object(self.app.comfy, "stop"),
            patch.object(comfyui, "api", side_effect=fake_api),
            patch.object(inpaint.urllib.request, "build_opener", return_value=_FakeOpener(shifted_png)),
            patch.object(inpaint, "ComfyProgress") as prog_cls,
        ):
            prog_cls.return_value.state = {}

            # Round 1: Crop mode with disconnected dual mask & append prompt
            r1 = inpaint.run(
                self.app,
                self.pid,
                {
                    "source_image_id": img2_id,
                    "mask_png_bytes": mask_png,
                    "mode": "crop",
                    "prompt_mode": "append",
                    "inpaint_prompt": "anatomically accurate hands",
                    "denoise": 0.45,
                    "mask_feather": 12,
                    "mask_expand": 8,
                    "context_padding": 48,
                    "crop_resolution": "auto",
                    "count": 2,
                    "seed": 6339957415496144,
                },
                None,
                "jid-r1",
            )

            idx_after_r1 = comfyui.drawing_state(self.app.repo, self.pid)
            b1 = next(b for b in idx_after_r1["batches"] if b["id"] == r1["batch"])
            self.assertEqual(b1["kind"], "inpaint")
            self.assertEqual(b1["inpaint"]["round"], 1)
            self.assertEqual(len(b1["images"]), 2)
            self.assertEqual([im["seed"] for im in b1["images"]], [6339957415496144, 6339957415496145])

            # Original file MUST remain bit-for-bit untouched
            self.assertEqual(hashlib.sha256(img2_path.read_bytes()).hexdigest(), orig_sha)

            # Verify saved artifacts (raw mask, effective mask, params json, workflow json)
            bdir = self.app.repo.folder(self.pid) / "images" / b1["id"]
            for fname in ("mask-raw.png", "mask-effective.png", "inpaint-params.json", "workflow-1.json", "workflow-2.json"):
                self.assertTrue((bdir / fname).is_file(), f"Missing {fname}")

            # Pixel-diff check on lossless PNG output: EXACT 0 diff outside mask+expand+feather!
            out1_path = self.app.repo.folder(self.pid) / "images" / b1["images"][0]["file"]
            with Image.open(img2_path) as o_im, Image.open(out1_path) as r_im:
                check = inpaint.verify_zero_diff_outside(o_im, r_im, raw_mask, 8, 12)
            self.assertTrue(check["zero_diff_outside"], check)
            self.assertEqual(check["max_diff_outside"], 0)
            self.assertGreater(check["changed_channels_inside"], 500)

            # Temp run dirs cleaned up
            leftover_runs = list(inpaint.inpaint_input_dir().glob("run-*"))
            self.assertEqual(leftover_runs, [])

            # Round 2: Full mode chained directly on Round 1 output
            r1_img_id = b1["images"][0]["id"]
            r1_sha = hashlib.sha256(out1_path.read_bytes()).hexdigest()
            face_mask = Image.new("L", (320, 240), 0)
            ImageDraw.Draw(face_mask).ellipse((120, 20, 190, 90), fill=255)
            r2 = inpaint.run(
                self.app,
                self.pid,
                {
                    "source_image_id": r1_img_id,
                    "mask_png_bytes": _png_bytes(face_mask),
                    "mode": "full",
                    "prompt_mode": "replace",
                    "inpaint_prompt": "sharp luminous eyes, playful wink",
                    "denoise": 0.40,
                    "mask_feather": 10,
                    "mask_expand": 6,
                    "count": 1,
                    "seed": 777,
                },
                None,
                "jid-r2",
            )

            idx_after_r2 = comfyui.drawing_state(self.app.repo, self.pid)
            b2 = next(b for b in idx_after_r2["batches"] if b["id"] == r2["batch"])
            self.assertEqual(b2["inpaint"]["round"], 2)
            self.assertEqual(b2["source_image_id"], r1_img_id)
            self.assertEqual(hashlib.sha256(out1_path.read_bytes()).hexdigest(), r1_sha)
            out2_path = self.app.repo.folder(self.pid) / "images" / b2["images"][0]["file"]
            with Image.open(out1_path) as o1_im, Image.open(out2_path) as r2_im:
                check2 = inpaint.verify_zero_diff_outside(o1_im, r2_im, face_mask, 6, 10)
            self.assertTrue(check2["zero_diff_outside"], check2)

            # Verify inherited_params walks Round 2 -> Round 1 -> Base and preserves LoRAs & seed
            inh2 = inpaint.inherited_params(self.app.repo, self.pid, b2["images"][0]["id"])
            self.assertEqual(inh2["inpaint_round"], 2)
            self.assertEqual(inh2["seed"], 777)
            self.assertEqual(len(inh2["loras"]), 1)
            self.assertEqual(inh2["loras"][0]["file"], self.lora_file)

    def test_queue_inpaint_preview_and_execution(self):
        img1_id, _, _ = self._seed_batch_with_two_images()
        mask_png = _png_bytes(_dual_rect_mask((320, 240)))
        shifted_png = _png_bytes(Image.new("RGB", (768, 576), (30, 200, 120)))
        index = comfyui.drawing_state(self.app.repo, self.pid)
        index["batches"][0].update(panel_id="P003-K02", panel_hash="original-panel-hash")
        e.save(self.app.repo.folder(self.pid) / "images/index.json", index)

        def fake_api(path, payload=None, **_kw):
            if path == "/object_info/SetLatentNoiseMask":
                return {"SetLatentNoiseMask": {}}
            if path == "/object_info/DifferentialDiffusion":
                return {"DifferentialDiffusion": {}}
            if path == "/prompt":
                return {"prompt_id": "q-inp-1"}
            if path.startswith("/history/"):
                return {"q-inp-1": {"outputs": {"7": {"images": [{"filename": "r.png", "subfolder": "", "type": "temp"}]}}}}
            return {}

        with patch.object(comfyui, "discover", return_value=self.fake_discovery):
            queued = self.app.action({
                "action": "queue_inpaint",
                "project": self.pid,
                "source_image_id": img1_id,
                "mask_png_bytes": mask_png,
                "inpaint_prompt": "refined hands",
                "mode": "crop",
                "count": 1,
            })
            item_id = queued["queued"]
            snap = self.app.night_queue.snapshot()
            self.assertEqual(len(snap["items"]), 1)
            self.assertEqual(snap["items"][0]["request"]["candidate_count"], 1)

            preview = self.app.night_queue.preview(item_id)
            self.assertEqual(preview["count"], 1)
            self.assertIn("refined hands", preview["panels"][0]["positive"])

            item = self.app.night_queue.state["items"][0]
            with (
                patch.object(self.app.comfy, "start"),
                patch.object(self.app.comfy, "stop"),
                patch.object(comfyui, "api", side_effect=fake_api),
                patch.object(inpaint.urllib.request, "build_opener", return_value=_FakeOpener(shifted_png)),
                patch.object(inpaint, "ComfyProgress") as prog_cls,
            ):
                prog_cls.return_value.state = {}
                res = self.app.night_queue.run_item(item, None, "jid-1")
            q_idx = comfyui.drawing_state(self.app.repo, self.pid)
            qb = next(b for b in q_idx["batches"] if b["id"] == res["batch"])
            self.assertEqual(qb["status"], "done")
            self.assertEqual(qb["panel_id"], "P003-K02")
            self.assertEqual(qb["panel_hash"], "original-panel-hash")
            self.assertEqual(len(qb["images"]), 1)

    def test_inpaint_style_snapshot_and_queue_are_independent_of_later_edits(self):
        img_id, _, _ = self._seed_batch_with_two_images()
        index = comfyui.drawing_state(self.app.repo, self.pid)
        index["batches"][0]["loras"][0]["style_prompts"] = ["Soft ink edges."]
        index_path = self.app.repo.folder(self.pid) / "images/index.json"
        e.save(index_path, index)
        request = dict(
            source_image_id=img_id,
            mask_png_bytes=_png_bytes(_dual_rect_mask((320, 240))),
            inpaint_prompt="refined folds",
            loras=[dict(file=self.lora_file, weight=0.37, trigger_words="ew")],
        )
        with patch.object(comfyui, "discover", return_value=self.fake_discovery):
            frozen = inpaint.prepare_queue_request(self.app.repo, self.pid, request)
            request["loras"][0]["weight"] = 0.15
            index["batches"][0]["loras"][0]["style_prompts"] = ["Later style."]
            e.save(index_path, index)
            result = inpaint.validate_request(self.app.repo, self.pid, json.loads(json.dumps(frozen)))
            self.assertEqual(result["loras"][0]["weight"], 0.37)
            self.assertEqual(result["positive"].count("Soft ink edges."), 1)
            self.assertNotIn("Later style.", result["positive"])
            self.assertNotIn("Soft ink edges.", result["user_positive"])
            for override in (dict(use_style_prompts=False), dict(loras=[]),
                             dict(loras=[dict(file=self.lora_file, weight=0.0)])):
                off = inpaint.prepare_queue_request(self.app.repo, self.pid, {**request, **override})
                after = inpaint.validate_request(self.app.repo, self.pid, off)
                self.assertNotIn("Later style.", after["positive"])
                if override.get("use_style_prompts") is False:
                    self.assertEqual(after["loras"][0]["weight"], 0.15)
                    self.assertTrue(after["positive"].startswith("ew, "))

    def test_cancellation_and_error_recovery_clean_up_temp_files(self):
        img1_id, _, _ = self._seed_batch_with_two_images()
        mask_png = _png_bytes(_dual_rect_mask((320, 240)))
        interrupts: list[str] = []

        def cancel_api(path, payload=None, **_kw):
            if path == "/object_info/SetLatentNoiseMask":
                return {"SetLatentNoiseMask": {}}
            if path == "/object_info/DifferentialDiffusion":
                return {"DifferentialDiffusion": {}}
            if path == "/prompt":
                return {"prompt_id": "cancel-me"}
            if path == "/interrupt":
                interrupts.append(path)
                return {}
            return {}

        cp_calls = {"n": 0}

        def cancel_after_submit():
            cp_calls["n"] += 1
            if cp_calls["n"] >= 2:
                raise TaskCancelled("user cancelled during sampling")

        with (
            patch.object(comfyui, "discover", return_value=self.fake_discovery),
            patch.object(self.app.comfy, "start"),
            patch.object(self.app.comfy, "stop"),
            patch.object(comfyui, "api", side_effect=cancel_api),
            patch.object(inpaint, "ComfyProgress") as prog_cls,
            patch("comic_workflow.task_control.checkpoint", side_effect=cancel_after_submit),
        ):
            prog_cls.return_value.state = {}
            with self.assertRaises(TaskCancelled):
                inpaint.run(self.app, self.pid, {"source_image_id": img1_id, "mask_png_bytes": mask_png}, None, "jid-c")

        self.assertEqual(interrupts, ["/interrupt"])
        self.assertEqual(list(inpaint.inpaint_input_dir().glob("run-*")), [])
        idx = comfyui.drawing_state(self.app.repo, self.pid)
        self.assertEqual(idx["batches"][-1]["status"], "cancelled")

        # Exception recovery
        def fail_api(path, payload=None, **_kw):
            if path == "/object_info/SetLatentNoiseMask":
                return {"SetLatentNoiseMask": {}}
            if path == "/object_info/DifferentialDiffusion":
                return {"DifferentialDiffusion": {}}
            raise RuntimeError("CUDA OOM simulated")

        with (
            patch.object(comfyui, "discover", return_value=self.fake_discovery),
            patch.object(self.app.comfy, "start"),
            patch.object(self.app.comfy, "stop"),
            patch.object(comfyui, "api", side_effect=fail_api),
            patch.object(inpaint, "ComfyProgress") as prog_cls,
        ):
            prog_cls.return_value.state = {}
            with self.assertRaises(RuntimeError):
                inpaint.run(self.app, self.pid, {"source_image_id": img1_id, "mask_png_bytes": mask_png}, None, "jid-f")

        self.assertEqual(list(inpaint.inpaint_input_dir().glob("run-*")), [])
        idx2 = comfyui.drawing_state(self.app.repo, self.pid)
        self.assertEqual(idx2["batches"][-1]["status"], "failed")
        self.assertIn("CUDA OOM", idx2["batches"][-1]["error"])

    def test_editable_presets_persist_in_ui_state(self):
        presets = self.app.action({"action": "inpaint_presets"})["presets"]
        self.assertEqual(set(presets.keys()), {"hand", "face", "clothing"})

        presets["hand"]["denoise"] = 0.55
        presets["hand"]["prompt"] = "custom hand fix prompt"
        presets["face"]["mask_feather"] = 18
        saved = self.app.action({"action": "save_inpaint_presets", "presets": presets})["presets"]
        self.assertEqual(saved["hand"]["denoise"], 0.55)
        self.assertEqual(saved["hand"]["prompt"], "custom hand fix prompt")
        self.assertEqual(saved["face"]["mask_feather"], 18)

        reloaded = inpaint.load_presets(self.app.ui_state)
        self.assertEqual(reloaded["hand"]["prompt"], "custom hand fix prompt")
        self.assertEqual(reloaded["face"]["mask_feather"], 18)


class InpaintQtUITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication

        cls.qt_app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.data = self.root / "data"
        for mod in (inpaint, anima_consistency, qwen_edit, comfyui, second_pass):
            p = patch.object(mod, "DATA", self.data)
            p.start()
            self.addCleanup(p.stop)
        self.app = StudioApp(repo=Repository(self.data / "projects"), keep_alive_comfy=True)
        self.addCleanup(self.app.shutdown)
        self.cp = "krea2_anime_uwu_v2_w8a8.safetensors"
        self.lora_file = "krea2/角色/wisadel.safetensors"
        p_insp = patch("comic_workflow.lora_inspection.inspect_local", return_value={
            self.lora_file: {"structurally_compatible": True, "family": "Krea2"},
        })
        p_insp.start()
        self.addCleanup(p_insp.stop)
        self.fake_opts = {
            "comfy": {
                "ready": True,
                "available": True,
                "checkpoints": [self.cp],
                "loras": [self.lora_file],
                "lora_files": {self.lora_file: self.lora_file},
                "upscale_models": [],
            },
            "diffusion_models": {
                self.cp: {
                    "label": "Krea 2 Anime UWU v2.0 W8A8",
                    "family": "krea2",
                    "steps": 8,
                    "sampler_name": "euler",
                    "scheduler": "simple",
                },
            },
            "anima_edit_available": False,
            "lora_inspection": {self.lora_file: {"structurally_compatible": True, "family": "Krea2"}},
            "lora_labels": {self.lora_file: {"trigger_words": "ew", "weight": 0.9}},
            "upscale_models": [],
        }
        with patch.object(comfyui, "discover", return_value=self.fake_opts["comfy"]):
            self.pid = quick_sample.create(self.app.repo, {
                "text": "wisadel portrait",
                "negative": "bad hands",
                "checkpoint": self.cp,
                "count": 1,
                "aspect_ratio": "3:2",
            }, persistent=True)["project"]

    def _seed_batch(self) -> tuple[str, str, Path]:
        folder = self.app.repo.folder(self.pid)
        bid = "ui_batch_01"
        bdir = folder / "images" / bid
        bdir.mkdir(parents=True, exist_ok=True)
        p1 = bdir / "1.png"
        p2 = bdir / "2.png"
        _gradient_rgb((600, 400)).save(p1, format="PNG")
        _gradient_rgb((600, 400)).transpose(Image.Transpose.FLIP_LEFT_RIGHT).save(p2, format="PNG")
        idx = comfyui.drawing_state(self.app.repo, self.pid)
        idx["batches"].append({
            "id": bid,
            "panel_id": "P001-K01",
            "checkpoint": self.cp,
            "created": e.stamp(),
            "status": "done",
            "count": 2,
            "settings": {"sampler_name": "euler", "scheduler": "simple", "steps": 8, "cfg": 1.2, "width": 600, "height": 400},
            "loras": [{"file": self.lora_file, "weight": 0.85, "trigger_words": "ew", "region": "auto"}],
            "render_options": {
                "aspect_ratio": "3:2",
                "resolution": "1920",
                "krea2_regional_lora": True,
                "seed": 6339957415496143,
            },
            "images": [
                {
                    "id": f"{bid}-1",
                    "file": f"{bid}/1.png",
                    "seed": 6339957415496143,
                    "input_seed": 6339957415496143,
                    "batch_index": 0,
                    "user_positive": "Wisadel test prompt",
                    "negative": "malformed hands",
                },
                {
                    "id": f"{bid}-2",
                    "file": f"{bid}/2.png",
                    "seed": 6339957415496144,
                    "input_seed": 6339957415496143,
                    "batch_index": 1,
                    "user_positive": "Wisadel test prompt",
                    "negative": "malformed hands",
                },
            ],
        })
        e.save(folder / "images" / "index.json", idx)
        return f"{bid}-1", f"{bid}-2", p2

    def test_mask_canvas_exact_coordinate_mapping_under_zoom_and_pan(self):
        from PySide6.QtCore import QPointF, Qt
        from PySide6.QtTest import QTest
        from comic_workflow.qt_app.inpaint_dialog import _MaskCanvasView

        img_path = self.root / "coord_test.png"
        _gradient_rgb((600, 400)).save(img_path, format="PNG")

        view = _MaskCanvasView()
        self.addCleanup(view.close)
        view.resize(400, 300)
        view.show()
        self.qt_app.processEvents()
        w, h = view.load_image(img_path)
        self.assertEqual((w, h), (600, 400))

        # Zoom in 3.5x and pan to (420, 290)
        view.resetTransform()
        view.scale(3.5, 3.5)
        view.centerOn(420.0, 290.0)
        self.qt_app.processEvents()

        # Draw a dot at scene pixel (420, 290) via real viewport mouse event
        view.set_tool("brush")
        view.set_brush_size(24)
        view.set_brush_hardness(100)
        vp_pt = view.mapFromScene(QPointF(420.0, 290.0))
        QTest.mousePress(view.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, vp_pt)
        QTest.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, vp_pt)
        self.qt_app.processEvents()

        self.assertTrue(view.has_mask())
        exported = Image.open(io.BytesIO(view.export_mask_png_bytes()))
        self.assertEqual(exported.size, (600, 400))
        self.assertGreater(exported.getpixel((420, 290)), 200)
        self.assertEqual(exported.getpixel((40, 40)), 0)

        # Paint a second disconnected region at (110, 80)
        view.centerOn(110.0, 80.0)
        self.qt_app.processEvents()
        vp_pt2 = view.mapFromScene(QPointF(110.0, 80.0))
        QTest.mousePress(view.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, vp_pt2)
        QTest.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, vp_pt2)
        exported2 = Image.open(io.BytesIO(view.export_mask_png_bytes()))
        self.assertGreater(exported2.getpixel((420, 290)), 200)
        self.assertGreater(exported2.getpixel((110, 80)), 200)
        self.assertEqual(exported2.getpixel((260, 200)), 0)

        # Undo removes second stroke, redo restores it
        view.undo()
        after_undo = Image.open(io.BytesIO(view.export_mask_png_bytes()))
        self.assertEqual(after_undo.getpixel((110, 80)), 0)
        self.assertGreater(after_undo.getpixel((420, 290)), 200)
        view.redo()
        after_redo = Image.open(io.BytesIO(view.export_mask_png_bytes()))
        self.assertGreater(after_redo.getpixel((110, 80)), 200)

        # Invert flips mask
        view.invert_mask()
        inv = Image.open(io.BytesIO(view.export_mask_png_bytes()))
        self.assertEqual(inv.getpixel((420, 290)), 0)
        self.assertEqual(inv.getpixel((10, 10)), 255)

        # Clear empties mask
        view.clear_mask()
        self.assertFalse(view.has_mask())

        # Overlay visibility & opacity
        view.set_mask_visible(False)
        self.assertFalse(view._overlay_item.isVisible())
        view.set_mask_visible(True)
        view.set_mask_opacity(0.35)
        self.assertAlmostEqual(view._overlay_item.opacity(), 0.35, places=2)

    def test_inpaint_dialog_inherits_params_presets_and_builds_request(self):
        from comic_workflow.qt_app.inpaint_dialog import InpaintDialog

        _, img2_id, _ = self._seed_batch()
        with patch.object(self.app, "drawing_options", return_value=self.fake_opts):
            dlg = InpaintDialog(self.app, self.pid, img2_id)
        self.addCleanup(dlg.close)

        # Inherited exact seed #2, model, LoRA, prompts, and defaults
        self.assertEqual(dlg._seed_edit.text(), "6339957415496144")
        self.assertEqual(dlg._base_positive.toPlainText(), "Wisadel test prompt")
        self.assertEqual(dlg._negative.toPlainText(), "malformed hands")
        self.assertEqual(len(dlg._lora_rows), 1)
        self.assertAlmostEqual(dlg._denoise_spin.value(), 0.45)
        self.assertEqual(dlg._feather_spin.value(), 12)
        self.assertEqual(dlg._expand_spin.value(), 8)
        self.assertEqual(dlg._context_spin.value(), 96)
        self.assertEqual(dlg._crop_res_combo.currentData(), "auto")

        # Apply hand preset & paint mask (disable auto_mask in offline unit test)
        dlg._apply_preset("hand", auto_mask=False)
        self.assertIn("anatomically accurate hands", dlg._inpaint_prompt.toPlainText())
        self.assertAlmostEqual(dlg._denoise_spin.value(), 0.50)

        # Draw mask directly on buffer and build request
        before = dlg._canvas._mask_rgba.copy()
        center = dlg._canvas.sceneRect().center()
        dlg._canvas._paint_segment(center, center)
        dlg._canvas._push_undo(before)
        dlg._seed_mode_combo.setCurrentIndex(dlg._seed_mode_combo.findData("fixed"))
        req = dlg._collect_request(queued=False)
        self.assertIsNotNone(req)
        self.assertEqual(req["action"], "inpaint")
        self.assertEqual(req["seed"], 6339957415496144)
        self.assertEqual(req["mode"], "crop")
        self.assertEqual(req["mask_feather"], 12)
        self.assertEqual(req["mask_expand"], 10)
        self.assertEqual(len(req["loras"]), 1)

        # Random seed mode omits explicit seed
        dlg._seed_mode_combo.setCurrentIndex(dlg._seed_mode_combo.findData("random"))
        req_rand = dlg._collect_request(queued=True)
        self.assertEqual(req_rand["action"], "queue_inpaint")
        self.assertIsNone(req_rand.get("seed"))

    def test_box_select_smart_brush_external_mask_and_face_preset_auto_mask(self):
        from PySide6.QtCore import QPointF, Qt
        from PySide6.QtTest import QTest
        from comic_workflow import inpaint_segment
        from comic_workflow.qt_app.inpaint_dialog import InpaintDialog, _MaskCanvasView

        img_path = self.root / "box_test.png"
        _gradient_rgb((400, 300)).save(img_path, format="PNG")

        view = _MaskCanvasView()
        self.addCleanup(view.close)
        view.resize(400, 300)
        view.show()
        self.qt_app.processEvents()
        view.load_image(img_path)

        # 1. Plain rectangle drag fills exact pixel rectangle (smart_box=False)
        view.set_tool("box")
        view.set_smart_box_enabled(False)
        p0 = view.mapFromScene(QPointF(60.0, 50.0))
        p1 = view.mapFromScene(QPointF(180.0, 150.0))
        QTest.mousePress(view.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, p0)
        QTest.mouseMove(view.viewport(), p1)
        QTest.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, p1)
        self.qt_app.processEvents()
        m1 = Image.open(io.BytesIO(view.export_mask_png_bytes()))
        self.assertEqual(m1.getpixel((120, 100)), 255)
        self.assertEqual(m1.getpixel((20, 20)), 0)

        # 2. Smart-box mode emits exact box coordinates & Alt subtract flag
        captured_boxes = []
        view.smart_box_drawn.connect(lambda *args: captured_boxes.append(args))
        view.set_smart_box_enabled(True)
        QTest.mousePress(view.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.AltModifier, p0)
        QTest.mouseMove(view.viewport(), p1)
        QTest.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.AltModifier, p1)
        self.assertEqual(len(captured_boxes), 1)
        self.assertTrue(captured_boxes[0][4])  # subtract == True
        self.assertAlmostEqual(captured_boxes[0][0], 60.0, delta=3.0)
        self.assertAlmostEqual(captured_boxes[0][2], 180.0, delta=3.0)

        # 3. Smart-brush mode emits stroke coordinates on release
        captured_strokes = []
        view.smart_stroke_drawn.connect(lambda pts, sub: captured_strokes.append((pts, sub)))
        view.set_tool("smart_brush")
        QTest.mousePress(view.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, p0)
        QTest.mouseMove(view.viewport(), p1)
        QTest.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, p1)
        self.assertEqual(len(captured_strokes), 1)
        self.assertGreaterEqual(len(captured_strokes[0][0]), 2)
        self.assertFalse(captured_strokes[0][1])

        # 4. apply_external_mask_bytes supports add, subtract, and undo
        ext = Image.new("L", (400, 300), 0)
        ImageDraw.Draw(ext).rectangle((220, 80, 320, 180), fill=255)
        self.assertTrue(view.apply_external_mask_bytes(_png_bytes(ext), mode="add"))
        m_add = Image.open(io.BytesIO(view.export_mask_png_bytes()))
        self.assertEqual(m_add.getpixel((270, 130)), 255)
        self.assertEqual(m_add.getpixel((120, 100)), 255)  # previous rect preserved
        self.assertTrue(view.apply_external_mask_bytes(_png_bytes(ext), mode="subtract"))
        m_sub = Image.open(io.BytesIO(view.export_mask_png_bytes()))
        self.assertEqual(m_sub.getpixel((270, 130)), 0)
        view.undo()
        m_undo = Image.open(io.BytesIO(view.export_mask_png_bytes()))
        self.assertEqual(m_undo.getpixel((270, 130)), 255)

        # 5. Face preset uses append mode + 0.38 denoise + 1024 crop + triggers auto-detect when empty
        _, img2_id, _ = self._seed_batch()
        fake_caps = {"available": True, "sam": True, "face": True, "hand": True, "person": True}
        with (
            patch.object(self.app, "drawing_options", return_value=self.fake_opts),
            patch.object(inpaint_segment, "capabilities", return_value=fake_caps),
        ):
            dlg = InpaintDialog(self.app, self.pid, img2_id)
            self.addCleanup(dlg.close)
            auto_calls = []
            with patch.object(dlg, "_run_auto_detect", side_effect=lambda tgt: auto_calls.append(tgt)):
                dlg._apply_preset("face", auto_mask=True)
            self.assertEqual(dlg._prompt_mode_combo.currentData(), "append")
            self.assertAlmostEqual(dlg._denoise_spin.value(), 0.38)
            self.assertEqual(dlg._crop_res_combo.currentData(), "1024")
            self.assertEqual(dlg._context_spin.value(), 128)
            self.assertEqual(auto_calls, ["face"])

    def test_smart_actions_dispatch_to_the_editor_and_return_a_mask(self):
        from PySide6.QtTest import QTest
        from comic_workflow import inpaint_segment
        from comic_workflow.qt_app.inpaint_dialog import InpaintDialog

        _, image, _ = self._seed_batch()
        caps = dict(sam=True, face=True)
        with (patch.object(self.app, "drawing_options", return_value=self.fake_opts),
              patch.object(inpaint_segment, "capabilities", return_value=caps)):
            dlg = InpaintDialog(self.app, self.pid, image)
        self.addCleanup(dlg.close)
        mask = Image.new("L", (600, 400), 0)
        ImageDraw.Draw(mask).rectangle((112, 113, 154, 167), fill=255)
        result = dict(mask_png_bytes=_png_bytes(mask), count=1, ms=1.0)
        actions = [
            ("segment_box", lambda: dlg._on_smart_box_drawn(80, 80, 170, 180, False)),
            ("segment_stroke", lambda: dlg._on_smart_stroke_drawn([(119, 129)], False)),
            ("detect_auto", lambda: dlg._run_auto_detect("face")),
        ]
        for method, submit in actions:
            with self.subTest(method=method), patch.object(inpaint_segment.service(), method, return_value=result) as call:
                dlg._canvas.clear_mask()
                submit()
                for _ in range(150):
                    if not dlg._seg_busy:
                        break
                    QTest.qWait(10)
                call.assert_called_once()
                self.assertFalse(dlg._seg_busy)
                self.assertTrue(dlg._canvas.has_mask())
                with Image.open(io.BytesIO(dlg._canvas.export_mask_png_bytes())) as painted:
                    self.assertEqual(painted.getpixel((120, 130)), 255)
                    self.assertEqual(painted.getpixel((90, 90)), 0)

    def test_reuse_restores_saved_style_and_drops_previous_draft(self):
        from comic_workflow.qt_app.prompt_page import PromptStudioPage
        from comic_workflow.qt_app.inpaint_dialog import InpaintDialog

        _, image, _ = self._seed_batch()
        index = comfyui.drawing_state(self.app.repo, self.pid)
        index["batches"][0]["loras"][0]["style_prompts"] = ["Muted blue and amber."]
        e.save(self.app.repo.folder(self.pid) / "images/index.json", index)
        page = PromptStudioPage(self.app)
        self.addCleanup(page.close)
        with patch.object(self.app, "drawing_options", return_value=self.fake_opts):
            page.load_session(self.pid, board=False)
            dlg = InpaintDialog(self.app, self.pid, image)
        self.addCleanup(dlg.close)
        page._styles.toggle("jp", True)
        page._reuse_image_params(image)
        self.assertEqual(page._styles.pinned, [])
        self.assertFalse(page._styles.auto.isChecked())
        self.assertEqual(page._final_preview.toPlainText().count("Muted blue and amber."), 1)
        self.assertNotIn("Muted blue and amber.", page.positive.toPlainText())
        page._styles.style_text.setChecked(False)
        self.assertNotIn("Muted blue and amber.", page._final_preview.toPlainText())
        page._styles.style_text.setChecked(True)
        page._styles.drop_row(self.lora_file)
        self.assertFalse(page._styles.image_styles)
        self.assertFalse(dlg._style_text_chk.isHidden())
        dlg._canvas.fill_rect(15, 20, 45, 55)
        dlg._style_text_chk.setChecked(False)
        req = dlg._collect_request(queued=True)
        self.assertFalse(req["use_style_prompts"])
        self.assertEqual(req["loras"][0]["weight"], 0.85)

    def test_prompt_page_reuse_batch_second_image_seed_and_inpaint_entries(self):
        from comic_workflow.qt_app.prompt_page import PromptStudioPage

        _, img2_id, _ = self._seed_batch()
        page = PromptStudioPage(self.app)
        self.addCleanup(page.close)
        with patch.object(self.app, "drawing_options", return_value=self.fake_opts):
            page.load_session(self.pid, board=False)
        page.show()
        self.qt_app.processEvents()

        # Both entry points exist and are enabled
        self.assertTrue(page._open_inpaint_btn.isEnabled())
        self.assertTrue(page._reuse_params_btn.isEnabled())

        # Reuse parameters from batch image #2 (exact incremented 16-digit seed!)
        page._reuse_image_params(img2_id)
        self.assertEqual(page.seed_edit.text(), "6339957415496144")
        self.assertEqual(page.positive.toPlainText(), "Wisadel test prompt")
        self.assertEqual(page.negative.toPlainText(), "malformed hands")
        self.assertEqual(page._current_checkpoint(), self.cp)
        self.assertIn(self.lora_file, page._selected_loras)
        self.assertAlmostEqual(page._selected_loras[self.lora_file].weight.value(), 0.85, places=2)
        self.assertEqual(page.size_widget.read()["aspect_ratio"], "3:2")
        self.assertEqual(page.size_widget.read()["resolution"], "1920")


if __name__ == "__main__":
    unittest.main()
