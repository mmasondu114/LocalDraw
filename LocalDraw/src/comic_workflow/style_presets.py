"""Offline prompt matching and reproducible, architecture-specific LoRA recipes."""

from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

from .lora_binding import MAX_LORAS
from .paths import DATA

CATALOG = Path(__file__).with_name("style_catalog.json")
USER_DIR = DATA / "style-presets"
FAMILIES = {
    "anime": "Anima",
    "krea2": "Krea2",
    "moss_image": "MOSS-Image",
    "sdxl": "SDXL",
}
_SPACE = re.compile(r"[\s_‐‑–—-]+")
_NEG = re.compile(
    r"\b(?:no|not|without|avoid|exclude|excluding|remove|never|don't use|do not use|rather than|instead of)\b"
    r"|(?:不要|不需要|不想要|不使用|不用|不是|别用|别加|去掉|避免|排除|拒绝|禁止|取消|去除|无须|切勿|非(?!常)|没有)"
)
_SEGMENT = re.compile(
    r"[,，;；。\n!?！？/|]|\.(?!\d)|\bbut\b|但是|但要|改为|换成|而是|改成", re.I
)
_NEGATIVE_BLOCK = re.compile(
    r"(?<![a-z0-9])(?:negative[\s_]*prompt|negative|负面提示词|反向提示词|负向提示词|负面|反向|负向)\s*[:：]|(?:^|\s)--no\b",
    re.I,
)


def normalize(text):
    return _SPACE.sub(" ", unicodedata.normalize("NFKC", text).casefold()).strip()


def _valid_prompts(lines):
    return (
        isinstance(lines, list)
        and len(lines) <= 50
        and all(
            isinstance(s, str)
            and 0 < len(s.strip()) <= 500
            and len(s.splitlines()) == 1
            for s in lines
        )
    )


def style_fields(item):
    """Freeze only active Krea 2 style text. Never infer it from a LoRA filename."""
    if not isinstance(item, dict) or not item.get("selected", True):
        return {}
    lines = item.get("style_prompts")
    weight = item.get("weight", 0.7)
    if (
        lines
        and _valid_prompts(lines)
        and str(item.get("file", "")).replace("\\", "/").startswith("krea2/")
        and type(weight) in (float, int)
        and 0 < weight <= 2
    ):
        return {"style_prompts": [s.strip() for s in lines]}
    return {}


def append_style_prompts(text, loras):
    """Append each distinct instruction once, even for shared LoRAs / saved combos."""
    lines = dict.fromkeys(
        line for item in loras for line in style_fields(item).get("style_prompts", ())
    )
    if not lines:
        return text
    present = normalize(text)
    extra = []
    for line in lines:
        key = normalize(line).rstrip(".。!?！？，, ")
        if key and not re.search(
            r"(?<![a-z0-9])" + re.escape(key) + r"(?![a-z0-9])", present
        ):
            extra.append(line)
            present += " " + key
    if not extra:
        return text
    return (text.rstrip() + "\n\n" if text.strip() else "") + " ".join(extra)


def inherit_style_prompts(loras, base):
    """Carry a first-pass snapshot only on LoRAs retained in the second pass."""

    def key(row):
        return str(row.get("file", "")).replace("\\", "/")

    saved = {key(row): style_fields(row) for row in base if isinstance(row, dict)}
    return [
        {**saved.get(key(row), {}), **row} if isinstance(row, dict) else row
        for row in loras
    ]


def valid_recipe(r, *, custom=False):
    if not isinstance(r, dict) or not all(
        isinstance(r.get(k), str) and r[k].strip() for k in ("id", "title", "group")
    ):
        return False
    if not isinstance(r.get("keywords"), list) or not all(
        isinstance(w, str) and 0 < len(normalize(w)) <= 120 for w in r["keywords"]
    ):
        return False
    if not isinstance(r.get("models"), dict) or not r["models"]:
        return False
    for family, weights in r["models"].items():
        if (
            family not in FAMILIES
            or not isinstance(weights, dict)
            or not 1 <= len(weights) <= MAX_LORAS
        ):
            return False
        for name, value in weights.items():
            if (
                not isinstance(name, str)
                or not name
                or type(value) not in (float, int)
                or not 0 < value <= 2
            ):
                return False
            if custom and (
                not name.startswith(family + "/")
                or ".." in name.split("/")
                or not name.lower().endswith(".safetensors")
            ):
                return False
    prompts = r.get("style_prompts", {})
    if not isinstance(prompts, dict) or any(
        family != "krea2" or family not in r["models"] or not _valid_prompts(lines)
        for family, lines in prompts.items()
    ):
        return False
    weight = r.get("character", 0.8)
    return type(weight) in (float, int) and 0 < weight <= 2


class Catalog:
    def __init__(self, path=CATALOG, user_dir=USER_DIR):
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        self.sources = data["sources"]
        self.assets = data["assets"]
        self.recipes = {}
        self.errors = []
        self.user_dir = user_dir
        for recipe in data["presets"]:
            if not valid_recipe(recipe) or recipe["id"] in self.recipes:
                raise ValueError("Invalid built-in style recipe")
            self.recipes[recipe["id"]] = recipe
        if user_dir:
            for item in sorted(user_dir.glob("*.json")):
                try:
                    recipe = json.loads(item.read_text(encoding="utf-8-sig"))
                    if (
                        not valid_recipe(recipe, custom=True)
                        or recipe["id"] in self.recipes
                    ):
                        raise ValueError("格式错误或 ID 重复")
                    self.recipes[recipe["id"]] = recipe
                except (ValueError, OSError, TypeError, RecursionError) as exc:
                    self.errors.append(f"{item.name} · {exc}")
        self.words = {}
        for rid, recipe in self.recipes.items():
            for raw in recipe["keywords"]:
                self.words.setdefault(normalize(raw), []).append(rid)
        # Prefer a full phrase to a nested tag (半厚涂 vs 厚涂, anime watercolor vs anime).
        parts = []
        for key in sorted(self.words, key=len, reverse=True):
            left = r"(?<![a-z0-9])" if key[0].isascii() and key[0].isalnum() else ""
            right = r"(?![a-z0-9])" if key[-1].isascii() and key[-1].isalnum() else ""
            parts.append(left + re.escape(key) + right)
        self.pattern = re.compile("|".join(parts) or "(?!)")

    def match(self, text):
        # Only the editable positive prompt. Neither triggers nor generated previews feed back.
        found = {}
        text = _NEGATIVE_BLOCK.split(text, maxsplit=1)[0]
        text = re.sub(r"<(?:lora|lyco):[^>]*>", " ", text, flags=re.I)
        text = re.sub(r"\([^()]*?:\s*(?:-\d*\.?\d+|0(?:\.0+)?)\s*\)", " ", text)
        for original in _SEGMENT.split(text):
            fragment = normalize(original)
            if not fragment:
                continue
            stop = _NEG.search(fragment)
            if stop:
                fragment = fragment[: stop.start()]
            for hit in self.pattern.finditer(fragment):
                if (
                    fragment[: hit.start()]
                    .rstrip()
                    .endswith(("无", "無", "去除", "别", "不加", "不要有"))
                ):
                    continue
                for rid in self.words[hit[0]]:
                    found.setdefault(rid, hit[0])
        return found

    def bind(self, family, compatible):
        """Bind exclusively to LocalDraw's inspected list. Ambiguous basenames never auto-load."""
        names = {}
        exact = {}
        for raw in compatible:
            path = raw.replace("\\", "/")
            if path.startswith(family + "/"):
                names.setdefault(path.split("/")[-1].casefold(), set()).add(path)
                exact[path.casefold()] = path
        result = {}
        for key, asset in self.assets.items():
            if asset["family"] != family:
                continue
            for alias in [asset["file"], *asset.get("aliases", ())]:
                candidates = names.get(alias.casefold(), set())
                if len(candidates) == 1:
                    result[key] = next(iter(candidates))
                    break
        for recipe in self.recipes.values():
            for path in recipe["models"].get(family, {}):
                if path.casefold() in exact:
                    result[path] = exact[path.casefold()]
        return result


@dataclass
class Plan:
    weights: dict[str, float] = field(default_factory=dict)
    owners: dict[str, list[str]] = field(default_factory=dict)
    selected: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    overflow: list[str] = field(default_factory=list)
    blocked: list[str] = field(default_factory=list)
    unsupported: list[str] = field(default_factory=list)
    manual: set[str] = field(default_factory=set)
    character: float | None = None


def plan(
    catalog, family, bindings, hits, pinned=(), excluded=(), blocked=(), manual=()
):
    """Explicit rows win. Manual recipes precede matches. Duplicate weights use max, never sum."""
    out = Plan(manual=set(manual))
    free = max(0, MAX_LORAS - len(out.manual))
    chosen = dict.fromkeys([*pinned, *hits])
    for rid in chosen:
        recipe = catalog.recipes.get(rid)
        if not recipe or rid in excluded:
            continue
        out.selected.append(rid)
        targets = recipe["models"].get(family)
        if not targets:
            out.unsupported.append(rid)
            continue
        for key, strength in targets.items():
            file = bindings.get(key)
            if not file:
                if key not in out.missing:
                    out.missing.append(key)
                continue
            if file in blocked and file not in out.manual:
                if file not in out.blocked:
                    out.blocked.append(file)
                continue
            if (
                file not in out.manual
                and file not in out.weights
                and len(out.weights) >= free
            ):
                if file not in out.overflow:
                    out.overflow.append(file)
                continue
            owners = out.owners.setdefault(file, [])
            if rid not in owners:
                owners.append(rid)
            if file not in out.manual:
                out.weights[file] = max(strength, out.weights.get(file, 0))
            out.character = max(out.character or 0, recipe.get("character", 0.8))
    return out
