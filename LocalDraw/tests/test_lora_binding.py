import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from comic_workflow import lora_binding as lb, comfyui, drawing_settings, engine as e
from comic_workflow.character_binding import identity_hash


class LoraBindingTests(unittest.TestCase):
    def test_editing_labels_preserves_imported_version_prompt_and_preference(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            file = "明日方舟/测试版本.safetensors"
            e.save(root / "lora-labels.json", {file: {
                "name": "测试角色", "character_id": "saved-a", "character": "甲",
                "trigger_words": "old", "weight": .7, "preferred": True,
                "appearance_prompt": "red hair, dark coat", "source_page": "https://example.com/model",
            }})
            with patch.object(comfyui, "DATA", root), \
                 patch.object(comfyui, "discover", return_value={"loras": [file]}), \
                 patch("comic_workflow.characters.CharacterLibrary.listing", return_value=[{"id": "saved-a", "name": "甲"}]):
                result = comfyui.save_lora_labels([{"file": file, "name": "测试角色", "weight": .8, "trigger_words": "new"}])[file]
            self.assertTrue(result["preferred"])
            self.assertEqual(result["appearance_prompt"], "red hair, dark coat")
            self.assertEqual(result["source_page"], "https://example.com/model")
            self.assertEqual(result["trigger_words"], "new")

    def setUp(self):
        self.p = {"brief": {"character_refs": [
            {"id": "saved-a", "name": "甲", "revision": 1, "profile": {}},
            {"id": "saved-b", "name": "甲乙", "revision": 1, "profile": {}},
        ]}, "canon": {"characters": [{"id": "C001", "name": "甲"}, {"id": "C002", "name": "甲乙"}]}}
        self.panel = {"id": "P001-K01", "characters": [{"character_id": "C001"}, {"character_id": "C002"}], "aspect_ratio": "3:2"}
        self.payload = {"positive": "two people, street", "negative": "blurry", "composition_variants": [],
            "character_anchors": [{"character_id":"C001","tags":"red hair"},{"character_id":"C002","tags":"blue hair"}],
            "framing": {"subjects": [{"character_id":"C001","region":[0,0,.5,1]},
                                     {"character_id":"C002","region":[.5,0,1,1]}]}}
        self.loras = [self.lora("style"), self.lora("genshin/same.safetensors", "saved-a"),
                      self.lora("arknights/same.safetensors", "saved-b")]
        self.cfg = {"width":1216,"height":832,"steps":28,"cfg":5,"sampler_name":"euler_ancestral","scheduler":"normal"}

    def lora(self, file, owner=""):
        return {"file":file,"character_id":owner,"weight":.7,"clip_weight":.7,"trigger_words":file,
                "compatible_checkpoint":"test","confirmed_compatibility":True}

    def resolved(self):
        return lb.route(self.loras,self.p,self.panel)

    def test_absent_character_is_excluded_and_name_prefix_is_not_a_match(self):
        panel={**self.panel,"characters":[{"character_id":"C001"}]}
        result=lb.route(self.loras,self.p,panel)
        self.assertEqual([l["file"] for l in result],["style","genshin/same.safetensors"])
        self.assertEqual(result[1]["target_character_ids"],["C001"])
        self.p["brief"]["character_refs"][0]["id"]="new-card-with-same-name"
        self.assertEqual([l["file"] for l in lb.route(self.loras,self.p,panel)],["style"])

    def test_shared_binding_overrides_stale_client_or_retry_metadata(self):
        labels={"style":{"character_id":"saved-b","character":"甲乙"}}
        panel={**self.panel,"characters":[{"character_id":"C001"}]}
        self.assertEqual(lb.route([self.loras[0]],self.p,panel,labels),[])
        rebound=lb.route(self.resolved(),self.p,self.panel,{self.loras[1]["file"]:{"character_id":""}})
        self.assertNotIn("target_character_ids",rebound[1])
        self.assertEqual(rebound[1]["character_id"],"")

    def test_legacy_multi_owner_is_never_silently_mixed(self):
        item={"file":"old","scope":"characters","characters":["甲","甲乙"]}
        with self.assertRaisesRegex(ValueError,"只能关联一个角色"):
            lb.route([item],self.p,self.panel)





    def test_comic_auto_selection_matches_saved_ids(self):
        prefs={"mode":"characters","checkpoint":"test","items":[
            {**l,"name":l["file"],"selected":False,"confirmed":True} for l in self.loras]}
        panel={**self.panel,"characters":[{"character_id":"C002"}]}
        with patch.object(comfyui,"lora_labels",return_value={}):
            result=drawing_settings.loras_for_panel(prefs,self.p,panel)
        self.assertEqual([l["file"] for l in result],["arknights/same.safetensors"])

    def test_checked_character_loras_only_load_in_their_panels(self):
        style, a, b = self.loras
        items = [{**lora, "name": lora["file"], "selected": True, "confirmed": True}
                 for lora in self.loras]
        for mode in ("manual", "characters", "none"):
            prefs = {"mode": mode, "checkpoint": "test", "items": items}
            for cast, expected in (([], [style]), (["C001"], [style, a]),
                                   (["C002"], [style, b]), (["C001", "C002"], [style, a, b])):
                panel = {**self.panel, "characters": [{"character_id": key} for key in cast]}
                with self.subTest(mode=mode, cast=cast):
                    resolved = drawing_settings.loras_for_panel(prefs, self.p, panel, labels={})
                    self.assertEqual([item["file"] for item in resolved],
                                     [] if mode == "none" else [item["file"] for item in expected])
                    if mode != "none":
                        self.assertEqual([item["target_character_ids"] for item in resolved[1:]],
                                         [[key] for key in cast])

    def test_only_the_quick_sample_override_can_keep_an_absent_owner(self):
        item = {**self.loras[1], "selected": True, "target_character_ids": ["C001"]}
        panel = {**self.panel, "characters": []}
        self.assertEqual(lb.route([item], self.p, panel, prefs={"items": [item]}), [])
        kept, = lb.route([item], self.p, panel, keep_unmatched=True)
        self.assertNotIn("target_character_ids", kept)
        self.assertEqual(item["target_character_ids"], ["C001"])

    def test_saved_legacy_names_orphans_and_unbound_lighting(self):
        choices = [
            {"file": "legacy", "scope": "characters", "characters": ["甲乙"]},
            {"file": "orphan", "character_id": "deleted-card", "character": "甲"},
            {"file": "lighting"},
            {"file": "style", "scope": "global", "character_id": "style-card"},
            {"file": "krea2/wrong-family.safetensors"},
        ]
        prefs = {"mode": "manual", "checkpoint": "test", "items": [
            {**item, "name": item["file"], "weight": .8, "selected": True, "confirmed": True}
            for item in choices
        ]}
        prefs = drawing_settings.validate(json.loads(json.dumps(prefs)))
        for cast, expected in (([], ["lighting", "style"]), (["C001"], ["lighting", "style"]),
                               (["C002"], ["legacy", "lighting", "style"])):
            panel = {**self.panel, "characters": [{"character_id": key} for key in cast]}
            with self.subTest(cast=cast):
                plan = drawing_settings.loras_for_panel(prefs, self.p, panel, labels={})
                self.assertEqual([item["file"] for item in plan], expected)
                self.assertEqual(lb.route(json.loads(json.dumps(plan)), self.p, panel), plan)

    def test_file_alias_resolves_shared_binding_before_selection(self):
        self.p["brief"]["character_refs"][0]["name"] = "/VENTI"
        self.p["canon"]["characters"][0]["name"] = "Venti"
        panel = {**self.panel, "characters": [{"character_id": "C001"}]}
        item = {**self.loras[2], "file": "sdxl/renamed", "name": "Venti",
                "selected": True, "confirmed": True}
        labels = {r"old\venti": {"character_id": "saved-a"}}
        prefs = {"mode": "manual", "checkpoint": "test", "items": [item]}
        with patch.object(comfyui, "lora_path_aliases", return_value={"old/venti": "sdxl/renamed"}):
            selected, = drawing_settings.loras_for_panel(prefs, self.p, panel, labels=labels)
        self.assertEqual(selected["target_character_ids"], ["C001"])
        self.assertEqual(selected["character_id"], "saved-a")

    def test_legacy_slash_and_case_match_the_whole_name(self):
        self.p["canon"]["characters"][0]["name"] = "Venti"
        self.p["canon"]["characters"][1]["name"] = "Ventilia"
        legacy = {"file": "bard", "characters": ["/VENTI"], "selected": True}
        self.assertEqual(lb.route([legacy], self.p, self.panel)[0]["target_character_ids"], ["C001"])
        other = {**self.panel, "characters": [{"character_id": "C002"}]}
        self.assertEqual(lb.route([legacy], self.p, other), [])

    def test_explicit_global_preference_clears_stale_client_binding(self):
        item = {**self.loras[1], "target_character_ids": ["C001"]}
        prefs = {"items": [{"file": item["file"], "scope": "global"}]}
        panel = {**self.panel, "characters": []}
        global_item, = lb.route([item], self.p, panel, prefs=prefs)
        self.assertEqual(global_item["scope"], "global")
        self.assertNotIn("character_id", global_item)
        self.assertNotIn("target_character_ids", global_item)

    def test_five_lora_limit_counts_only_effective_weights(self):
        items = [{**self.lora(f"style-{i}", owner), "name": str(i), "selected": True, "confirmed": True}
                 for i, owner in enumerate(["saved-a"] * 3 + ["saved-b"] * 3)]
        prefs = {"mode": "manual", "checkpoint": "test", "items": items}
        drawing_settings.validate(prefs)
        panel = {**self.panel, "characters": [{"character_id": "C001"}]}
        self.assertEqual(len(drawing_settings.loras_for_panel(prefs, self.p, panel, labels={})), 3)
        with self.assertRaisesRegex(ValueError, "超过五个"):
            drawing_settings.loras_for_panel(prefs, self.p, self.panel, labels={})

    def test_full_paths_and_partial_label_saves_preserve_other_folders(self):
        with tempfile.TemporaryDirectory() as tmp,patch.object(comfyui,"DATA",Path(tmp)), \
             patch.object(comfyui,"discover",return_value={"loras":[l["file"] for l in self.loras]}), \
             patch("comic_workflow.characters.CharacterLibrary.listing",return_value=self.p["brief"]["character_refs"]):
            for item in self.loras[1:]:
                comfyui.save_lora_labels([{**item,"name":"同名角色文件"}])
            labels=comfyui.lora_labels()
            self.assertEqual(len(labels),2)
            self.assertEqual(labels["genshin/same.safetensors"]["character_id"],"saved-a")
            self.assertEqual(labels["arknights/same.safetensors"]["character_id"],"saved-b")
            self.assertEqual(len(list((Path(tmp)/"lora-label-history").glob("*.json"))),1)




if __name__ == "__main__":
    unittest.main()
