import hashlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from comic_workflow import style_download
from comic_workflow.lora_inspection import apply_lora_triggers
from comic_workflow.style_presets import (
    Catalog,
    FAMILIES,
    inherit_style_prompts,
    plan,
    valid_recipe,
)

KREA = "krea2_turbo_fp8_scaled.safetensors"
MOSS = "moss_image_sft_bf16.safetensors"
ANIMA = "animaDeltaMix38BQwen0_deltaMixV60.safetensors"


class RecipeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.c = Catalog(user_dir=None)

    def test_krea_style_catalog(self):
        unique = set()
        for r in self.c.recipes.values():
            texts = r.get("style_prompts", {})
            if "krea2" not in r["models"]:
                self.assertFalse(texts)
                continue
            self.assertEqual(set(texts), {"krea2"})
            (line,) = texts["krea2"]
            self.assertNotIn(line, unique)
            unique.add(line)
        self.assertEqual(len(unique), 47)
        r = self.c.recipes["jp"]
        for bad in (
            None,
            "text",
            {"krea2": "text"},
            {"krea2": [None]},
            {"krea2": ["  "]},
            {"krea2": ["a\nb"]},
            {"anime": ["ink"]},
        ):
            self.assertFalse(valid_recipe(dict(r, style_prompts=bad)))
        self.assertTrue(valid_recipe(dict(r, style_prompts={})))

    def test_style_prompt_deduplication_and_scope(self):
        row = dict(
            file="krea2/画风/a.safetensors",
            weight=0.5,
            style_prompts=["Soft edges.", "White paper."],
        )
        other = dict(row, file="krea2/画风/b.safetensors", trigger_words="tag")
        source = "ink, SOFT   edges"
        final = apply_lora_triggers(source, iter([row, other, "tag"]))
        self.assertEqual(final, "tag, ink, SOFT   edges\n\nWhite paper.")
        self.assertEqual(apply_lora_triggers(final, [other]), final)
        self.assertEqual(
            apply_lora_triggers(
                source,
                [
                    dict(row, weight=0),
                    dict(row, selected=False),
                    dict(row, file="anime/a.safetensors"),
                ],
            ),
            source,
        )
        self.assertEqual(apply_lora_triggers("", [row]), "Soft edges. White paper.")
        self.assertEqual(apply_lora_triggers("a", ["one", "two", "one"]), "one, two, a")

    def test_second_pass_follows_retained_rows(self):
        row = dict(file="krea2/画风/a.safetensors", style_prompts=["Diffuse light."])
        retained = {"file": row["file"].replace("/", "\\"), "weight": 0.4}
        items = inherit_style_prompts(
            [retained, {"file": "krea2/b.safetensors"}], [row]
        )
        self.assertEqual(apply_lora_triggers("a", items), "a\n\nDiffuse light.")
        self.assertEqual(apply_lora_triggers("a", items[1:]), "a")
        self.assertNotIn("style_prompts", retained)
        items[0]["weight"] = 0
        self.assertEqual(apply_lora_triggers("a", items), "a")

    def test_catalog_integrity(self):
        self.assertGreaterEqual(len(self.c.words), 600)
        for key, a in self.c.assets.items():
            if "source" in a:
                self.assertIn(a["source"], self.c.sources)
                self.assertRegex(a["sha256"], r"^[0-9a-f]{64}$")
                self.assertTrue(a["file"].endswith(".safetensors"))
        for r in self.c.recipes.values():
            for family, params in r["models"].items():
                for key in params:
                    self.assertEqual(self.c.assets[key]["family"], family)
            for kw in r["keywords"]:
                self.assertIn(r["id"], self.c.match(kw), kw)

    def test_context(self):
        self.assertEqual(
            set(self.c.match("非常柔和光线，无逆光，不要韩漫但要日漫，负向：厚涂")),
            {"soft", "jp"},
        )
        self.assertEqual(self.c.match("无 逆光，negative_prompt: manhwa, rimlight"), {})
        self.assertEqual(
            set(self.c.match("韩漫、日系半厚涂, (RIM_LIGHT:1.2), 褶皱, rim-light")),
            {"kr", "semi", "back"},
        )
        self.assertEqual(
            set(self.c.match("不要逆光、厚涂，改成水彩。Negative prompt: manhwa")),
            {"water"},
        )
        self.assertEqual(
            self.c.match(
                "no watercolor, avoid rim light, not manga, (韩漫:0), <lora:manhwa:0.9>"
            ),
            {},
        )
        self.assertEqual(
            set(self.c.match("without film grain but Korean webtoon, backlighting")),
            {"kr", "back"},
        )
        self.assertEqual(
            self.c.match(
                "light, night, paintbrush, backlitten, manhwarrior, thumbnail"
            ),
            {},
        )
        self.assertEqual(
            set(self.c.match("半厚涂，韩漫夜景，半厚涂")), {"semi", "manhwa-light"}
        )

    def test_bind_and_plan(self):
        paths = [
            "krea2/画风/Krea2Rella_c1-st8000.safetensors",
            "krea2/画风/v67Lighting_v1.safetensors",
            "krea2/画风/Detailer-KREA2.safetensors",
        ]
        binding = self.c.bind("krea2", paths + ["anime/v67Lighting_v1.safetensors"])
        self.assertEqual(self.c.bind("moss_image", paths), {})
        self.assertNotIn(
            "lighting",
            self.c.bind("krea2", paths + ["krea2/b/v67Lighting_v1.safetensors"]),
        )
        for text in ("深夜归家, 逆光，日漫，逆光", "日漫，逆光，深夜归家"):
            result = plan(self.c, "krea2", binding, self.c.match(text))
            self.assertEqual(result.weights, dict(zip(paths, [0.64, 0.42, 0.24])))
            self.assertEqual(len(result.owners[paths[0]]), 2)
        result = plan(
            self.c,
            "krea2",
            binding,
            ["desk", "kr", "paint"],
            ["back"],
            ["paint"],
            [paths[2]],
            [paths[0]],
        )
        self.assertEqual(result.weights, {paths[1]: 0.42})
        self.assertEqual(result.missing, ["soft-pastel-manhwa"])
        self.assertEqual(result.blocked, [paths[2]])
        result = plan(
            self.c, "krea2", binding, ["desk"], ["back"], manual=["A", "B", "C", "D"]
        )
        self.assertEqual(result.weights, {paths[1]: 0.42})
        self.assertEqual(len(result.overflow), 2)
        self.assertEqual(plan(self.c, "anime", {}, ["back"]).unsupported, ["back"])

    def test_all_supported_recipes_resolve_without_cross_loading(self):
        paths = [a["family"] + "/画风/" + a["file"] for a in self.c.assets.values()]
        for family, count in (("krea2", 47), ("moss_image", 16), ("anime", 22)):
            binding = self.c.bind(family, paths)
            supported = [
                rid for rid, r in self.c.recipes.items() if family in r["models"]
            ]
            self.assertGreaterEqual(len(supported), count)
            for rid in supported:
                r = self.c.recipes[rid]
                result = plan(self.c, family, binding, self.c.match(r["keywords"][0]))
                self.assertFalse(result.missing, rid)
                self.assertEqual(
                    result.weights,
                    {binding[k]: w for k, w in r["models"][family].items()},
                    rid,
                )
                self.assertTrue(
                    all(path.startswith(family + "/") for path in result.weights)
                )

    def test_user_packs(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            r = dict(
                id="my",
                title="青色天空",
                group="我的组合",
                keywords=["蓝色绘本"],
                models={"anime": {"anime/画风/sky.safetensors": 0.52}},
            )
            (d / "pack.json").write_text(json.dumps(r))
            (d / "bad.json").write_text("[]")
            (d / "invalid.json").write_text(
                json.dumps(dict(r, id="bad", models={"anime": {"../a": 1}}))
            )
            c = Catalog(user_dir=d)
            self.assertEqual(len(c.errors), 2)
            b = c.bind("anime", ["anime/画风/sky.safetensors"])
            self.assertEqual(
                plan(c, "anime", b, c.match("蓝色绘本")).weights, r["models"]["anime"]
            )

    def test_download_never_overwrites_and_cleans_partials(self):
        payload = b"test only"
        c = Catalog(user_dir=None)
        key = "soft-pastel-manhwa"
        asset = c.assets[key]
        asset.update(bytes=len(payload), sha256=hashlib.sha256(payload).hexdigest())
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(style_download, "Catalog", return_value=c),
            patch.object(
                style_download,
                "urlopen",
                side_effect=[
                    io.BytesIO(b"bad"),
                    io.BytesIO(payload),
                    io.BytesIO(payload),
                ],
            ),
            patch.object(
                style_download,
                "inspect_lora",
                side_effect=[{"family": "Anima"}, {"family": "Krea2"}],
            ),
        ):
            root = Path(tmp)
            for _ in range(2):
                with self.assertRaises(ValueError):
                    style_download.download_assets([key], root=root)
                self.assertFalse(list(root.rglob("*.part")))
                self.assertFalse(list(root.rglob("*.safetensors")))
            (file,) = style_download.download_assets([key, key], root=root)
            file.write_bytes(b"existing")
            with self.assertRaises(ValueError):
                style_download.download_assets([key], root=root)
            self.assertEqual(file.read_bytes(), b"existing")


class PickerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication
        from comic_workflow.qt_app.prompt_page import PromptStudioPage

        cls.qt = QApplication.instance() or QApplication([])
        cls.page_cls = PromptStudioPage

    def setUp(self):
        from comic_workflow.app_core import UIStateStore

        self.temp = tempfile.TemporaryDirectory()
        self.app = Mock()
        self.app.ui_state = UIStateStore(Path(self.temp.name) / "state.json")
        self.app.wardrobe_catalog.return_value = {}
        self.app.characters_data.return_value = {}
        self.app.action.return_value = {}
        self.c = Catalog(user_dir=None)
        self.paths = {
            k: a["family"] + "/画风/" + a["file"] for k, a in self.c.assets.items()
        }
        self.paths["role"] = "krea2/角色/Test.safetensors"
        self.opts = {
            "comfy": {
                "checkpoints": [KREA, MOSS, ANIMA],
                "loras": list(self.paths.values()),
            },
            "diffusion_models": {
                KREA: {"family": "krea2"},
                MOSS: {"family": "moss_image"},
                ANIMA: {"family": "delta"},
            },
            "lora_inspection": {
                path: {"family": FAMILIES[path.split("/")[0]]}
                for path in self.paths.values()
            },
            "lora_labels": {
                f: {"trigger_words": "trigger_" + k} for k, f in self.paths.items()
            },
        }
        self.app.drawing_options.return_value = self.opts
        self.w = self.page_cls(self.app)
        self.w.refresh_gallery = Mock()
        self.w.load_session()
        self.p = self.w._styles
        self.rows = self.w._selected_loras

    def tearDown(self):
        self.w._draft_timer.stop()
        self.p.timer.stop()
        self.w.deleteLater()
        self.qt.processEvents()
        self.temp.cleanup()

    def test_draw_flushes_and_silent_triggers(self):
        self.w.positive.setPlainText("深夜归家，逆光，日系插画")
        self.w.negative.setPlainText("韩漫")
        self.w._start_draw(queued=True)
        req = self.app.action.call_args.args[0]
        self.assertEqual(req["action"], "queue_prompt")
        self.assertEqual(req["text"], "深夜归家，逆光，日系插画")
        self.assertEqual(
            {r["file"]: r["weight"] for r in req["loras"]},
            {
                self.paths["rella"]: 0.64,
                self.paths["lighting"]: 0.42,
                self.paths["detail"]: 0.24,
            },
        )
        self.assertEqual(len(req["loras"]), 3)
        self.assertEqual(self.w._final_preview.toPlainText().count("trigger_rella"), 1)
        self.assertNotIn("trigger_", self.w.positive.toPlainText())
        preview = self.w._final_preview.toPlainText()
        self.assertEqual(preview, apply_lora_triggers(req["text"], req["loras"]))
        for rid in ("jp", "desk", "back"):
            self.assertEqual(
                preview.count(self.c.recipes[rid]["style_prompts"]["krea2"][0]), 1
            )
        self.assertEqual(self.w.negative.toPlainText(), "韩漫")
        self.assertNotIn("kr", self.p.current.selected)

    def test_every_krea_preset_adds_text_once(self):
        self.p.auto.setChecked(False)
        self.w.positive.setPlainText("A quiet room")
        for rid, r in self.c.recipes.items():
            if "krea2" in r["models"]:
                with self.subTest(rid=rid):
                    line = r["style_prompts"]["krea2"][0]
                    self.p.toggle(rid, True)
                    self.assertEqual(self.w._final_preview.toPlainText().count(line), 1)
                    self.p.toggle(rid, False)
                    self.assertEqual(
                        self.w._final_preview.toPlainText(), "A quiet room"
                    )

    def test_krea_toggle_draft_and_queue_snapshot(self):
        from comic_workflow import quick_sample

        self.w.positive.setPlainText("A park bench")
        self.p.toggle("soft", True)
        self.p.toggle("back", True)
        self.w._start_draw(queued=True)
        request = self.app.action.call_args.args[0]
        self.assertEqual(len(request["loras"]), 1)
        self.assertEqual(request["loras"][0]["weight"], 0.42)
        preview = self.w._final_preview.toPlainText()
        self.p.style_text.setChecked(False)
        self.w._start_draw(queued=True)
        disabled = self.app.action.call_args.args[0]
        self.assertEqual(
            [
                {k: v for k, v in row.items() if k != "style_prompts"}
                for row in request["loras"]
            ],
            disabled["loras"],
        )
        self.assertEqual(
            self.w._final_preview.toPlainText(), "trigger_lighting, A park bench"
        )
        self.w._save_draft()
        self.w.load_session()
        self.assertFalse(self.p.style_text.isChecked())
        self.w._clear_all()
        self.assertFalse(self.p.style_text.isChecked())
        self.w._undo_clear()
        self.assertFalse(self.p.style_text.isChecked())
        with (
            patch.object(
                quick_sample.comfyui, "discover", return_value=self.opts["comfy"]
            ),
            patch.object(quick_sample.comfyui, "config", return_value={}),
            patch.object(
                quick_sample.comfyui,
                "lora_labels",
                return_value=self.opts["lora_labels"],
            ),
            patch(
                "comic_workflow.lora_inspection.inspect_local",
                return_value={
                    self.paths["lighting"]: {"structurally_compatible": True}
                },
            ),
        ):
            project = quick_sample.prepare_sample(
                Mock(root=Path(self.temp.name) / "projects"), request
            )
            spec = json.loads(json.dumps(project["prompt_input"]))
            self.assertEqual(spec["text"], "A park bench")
            rows = quick_sample.selected_loras(spec["loras"], KREA)
            self.assertEqual(apply_lora_triggers(spec["text"], rows), preview)

    def test_krea_prompts_follow_active_weights_only(self):
        self.w.positive.setPlainText("逆光")
        self.p.flush()
        light = self.paths["lighting"]
        line = self.c.recipes["back"]["style_prompts"]["krea2"][0]
        self.rows[light].weight.setValue(0)
        self.assertNotIn(line, self.w._final_preview.toPlainText())
        self.rows[light].weight.setValue(0.22)
        self.assertIn(line, self.w._final_preview.toPlainText())
        self.p.drop_row(light)
        self.assertNotIn(line, self.w._final_preview.toPlainText())
        self.p.bindings.pop("lighting")
        self.p.reset()
        self.assertEqual(self.w._final_preview.toPlainText(), "逆光")
        self.p.rebind()
        self.p.toggle("back", False)
        self.assertNotIn(line, self.w._final_preview.toPlainText())
        self.p.toggle("back", True)
        for cp in (MOSS, ANIMA):
            self.w.model_combo.setCurrentIndex(self.w.model_combo.findData(cp))
            self.assertTrue(self.p.style_text.isHidden())
            self.w._start_draw(queued=True)
            self.assertFalse(
                any(
                    "style_prompts" in r
                    for r in self.app.action.call_args.args[0]["loras"]
                )
            )
            self.assertNotIn(line, self.w._final_preview.toPlainText())

    def test_manual_drop_weight_and_draft(self):
        self.w.positive.setPlainText("韩漫，逆光")
        self.p.flush()
        a, b = self.paths["soft-pastel-manhwa"], self.paths["lighting"]
        self.rows[b].weight.setValue(0.27)
        self.rows[a].check.setChecked(False)
        self.w.positive.setPlainText("韩漫，逆光，夜雨")
        self.p.flush()
        self.assertNotIn(a, self.rows)
        self.assertEqual(self.rows[b].weight.value(), 0.27)
        self.p.toggle("jp", True)
        self.w._save_draft()
        self.w.load_session()
        self.assertNotIn(a, self.rows)
        self.assertEqual(self.rows[b].weight.value(), 0.27)
        self.w.positive.clear()
        self.p.flush()
        self.assertEqual(set(self.rows), {b, self.paths["rella"]})
        self.w._clear_all()
        self.assertFalse(self.rows)
        self.w._undo_clear()
        self.assertEqual(set(self.rows), {b, self.paths["rella"]})
        self.p.toggle("jp", False)
        self.assertEqual(set(self.rows), {b})

    def test_model_switch_and_manual_priority(self):
        self.w._add_selected_lora(self.paths["role"], weight=0.91)
        self.w.positive.setPlainText("日漫，逆光，厚涂，水彩，韩漫，霓虹，发丝细化")
        self.p.flush()
        self.assertEqual(len(self.rows), 5)
        self.assertIn(self.paths["role"], self.rows)
        self.assertIn("角色", self.p.summary.text())
        self.assertTrue(self.p.current.overflow)
        self.assertNotIn(
            self.c.recipes["kr"]["style_prompts"]["krea2"][0],
            self.w._final_preview.toPlainText(),
        )
        self.w.model_combo.setCurrentIndex(self.w.model_combo.findData(MOSS))
        self.assertTrue(self.rows)
        self.assertTrue(all(f.startswith("moss_image/") for f in self.rows))
        self.p.auto.setChecked(False)
        self.assertFalse(self.rows)

    def test_moss_aliases_and_trigger_precedence(self):
        f = self.paths["m-gouache"]
        old = "moss_image/画风/复古水粉_版本273279009.safetensors"
        self.assertEqual(self.c.bind("moss_image", [old])["m-gouache"], old)
        del self.opts["lora_labels"][f]
        self.w.model_combo.setCurrentIndex(self.w.model_combo.findData(MOSS))
        self.w.positive.setPlainText("水粉，日漫，温馨日常")
        self.p.flush()
        self.assertEqual(set(self.rows), {f, self.paths["m-anime"]})
        self.assertEqual(self.rows[f].weight.value(), 0.94)
        self.assertEqual(self.rows[f].trigger_edit.text(), "moss_vgouache_style")
        self.assertEqual(
            self.rows[self.paths["m-anime"]].trigger_edit.text(), "trigger_m-anime"
        )
        self.assertEqual(
            self.w._final_preview.toPlainText().count("moss_vgouache_style"), 1
        )
        self.assertEqual(self.w.positive.toPlainText(), "水粉，日漫，温馨日常")

    def test_moss_graph_only_uses_moss(self):
        from comic_workflow.prompt_models import defaults, graph

        self.w.model_combo.setCurrentIndex(self.w.model_combo.findData(MOSS))
        self.w.positive.setPlainText("韩漫，印象派油画，赛璐璐")
        self.w._start_draw(queued=True)
        request = self.app.action.call_args.args[0]
        g = graph(
            MOSS,
            "art",
            "",
            1,
            dict(defaults(MOSS), width=1024, height=640),
            request["loras"],
        )
        actual = {
            n["inputs"]["lora_name"]
            for n in g.values()
            if n["class_type"] == "LoraLoader"
        }
        self.assertEqual(
            actual, {self.paths[k] for k in ("m-anime", "m-oil", "m-photo")}
        )

    def test_anima_switch_and_delta_graph(self):
        from comic_workflow.prompt_models import defaults, graph

        self.w.positive.setPlainText("夏日午后，日漫，晴空")
        self.p.flush()
        self.w.model_combo.setCurrentIndex(self.w.model_combo.findData(ANIMA))
        self.w._start_draw(queued=True)
        req = self.app.action.call_args.args[0]
        g = graph(
            ANIMA,
            "art",
            "",
            1,
            dict(defaults(ANIMA), width=1024, height=640),
            req["loras"],
        )
        actual = {
            n["inputs"]["lora_name"]: n["inputs"]["strength_model"]
            for n in g.values()
            if n["class_type"] == "DeltaMixQ35LoraLoader"
        }
        self.assertEqual(
            actual, {self.paths["anima-sky"]: 0.72, self.paths["anima-anime"]: 0.75}
        )
        self.w.positive.setPlainText("夏日午后")
        self.p.flush()
        self.assertEqual(self.rows[self.paths["anima-sky"]].weight.value(), 0.55)
        self.assertEqual(self.rows[self.paths["anima-anime"]].weight.value(), 0.38)

    def test_anima_can_reuse_original_filename(self):
        key = "anima-city"
        file = "anime/画风/" + self.c.assets[key]["path"]
        self.assertEqual(self.c.bind("anime", [file]), {key: file})
        del self.opts["lora_labels"][self.paths[key]]
        self.w.model_combo.setCurrentIndex(self.w.model_combo.findData(ANIMA))
        self.w.positive.setPlainText("彩色条漫")
        self.p.flush()
        self.assertEqual(self.rows[self.paths[key]].trigger_edit.text(), "cityStyle")
        self.assertEqual(self.w._final_preview.toPlainText().count("cityStyle"), 1)

    def test_picker_check_and_filter(self):
        from comic_workflow.qt_app.style_panel import StyleDialog, CHECK, UNCHECK

        dialog = StyleDialog(self.p)
        dialog.search.setText("soft-pastel-manhwa")
        self.assertEqual(
            dialog.prompt.toPlainText(),
            self.c.recipes["kr"]["style_prompts"]["krea2"][0],
        )
        dialog.list.item(0).setCheckState(CHECK)
        self.assertIn("kr", self.p.pinned)
        self.assertIn(self.paths["soft-pastel-manhwa"], self.rows)
        dialog.list.item(0).setCheckState(UNCHECK)
        self.w.positive.setPlainText("韩漫")
        self.p.flush()
        self.assertFalse(self.rows)
        dialog.reset()
        self.assertIn(self.paths["soft-pastel-manhwa"], self.rows)
        dialog.close()
        dialog.deleteLater()
