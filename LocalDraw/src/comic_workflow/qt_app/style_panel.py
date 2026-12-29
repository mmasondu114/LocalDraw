"""Native prompt-page style picker. The original LoRA rows are the only render inputs."""

from __future__ import annotations

import json
import re
import uuid

from PySide6.QtCore import Qt, QSignalBlocker, QTimer, Signal
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ..lora_binding import MAX_LORAS
from ..paths import DATA
from ..style_download import download_assets
from ..style_presets import (
    Catalog,
    FAMILIES,
    Plan,
    append_style_prompts,
    normalize,
    plan,
    style_fields,
)
from .widgets import checkpoint_family_and_dir, run_async

USER = Qt.ItemDataRole.UserRole
CHECK = Qt.CheckState.Checked
UNCHECK = Qt.CheckState.Unchecked


def label(text="", muted=False):
    w = QLabel(text)
    w.setTextFormat(Qt.TextFormat.PlainText)
    w.setWordWrap(True)
    w.setMinimumWidth(0)
    w.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    if muted:
        w.setObjectName("Muted")
    return w


class StylePanel(QWidget):
    download_done = Signal(str)
    progress = Signal(str)

    def __init__(self, page):
        super().__init__(page)
        self.page = page
        self.catalog = Catalog()
        self.family = ""
        self.bindings = {}
        self.current = Plan()
        self.hits = {}
        self.busy = False
        self.downloading = False
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.setInterval(190)
        self.timer.timeout.connect(self.refresh)
        self.page.positive.textChanged.connect(self.schedule)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)
        head = QHBoxLayout()
        self.open_btn = QPushButton("风格预设")
        self.open_btn.setProperty("compact", True)
        self.open_btn.clicked.connect(self.open_picker)
        self.auto = QCheckBox("自动匹配")
        self.auto.setToolTip(
            "识别正向提示词中的中英文风格词。关闭后仅保留手选预设和手动 LoRA。"
        )
        self.auto.toggled.connect(self.refresh)
        self.style_text = QCheckBox("画风词")
        self.style_text.setToolTip(
            "把生效预设的画风提示词加在最终正向词末尾。关闭后保留 LoRA、权重和触发词。"
        )
        self.style_text.toggled.connect(self.refresh)
        self.style_text.hide()
        head.addWidget(self.open_btn)
        head.addStretch(1)
        head.addWidget(self.style_text)
        head.addWidget(self.auto)
        layout.addLayout(head)
        self.summary = label(muted=True)
        layout.addWidget(self.summary)
        self.status = label(muted=True)
        layout.addWidget(self.status)
        self.status.hide()
        self.progress.connect(self.status.setText)
        self.download_done.connect(self._finished)
        self.restore({})

    def state(self):
        return dict(
            auto=self.auto.isChecked(),
            style_text=self.style_text.isChecked(),
            pinned=list(self.pinned),
            excluded=sorted(self.excluded),
            blocked=sorted(self.blocked),
            managed=sorted(self.managed),
            image_styles={f: list(lines) for f, lines in self.image_styles.items()},
        )

    def restore(self, data):
        self.timer.stop()
        data = data if isinstance(data, dict) else {}

        def strings(key):
            items = data.get(key)
            return (
                [i for i in items if isinstance(i, str)]
                if isinstance(items, list)
                else []
            )

        self.pinned = list(dict.fromkeys(strings("pinned")))
        self.excluded = set(strings("excluded"))
        self.blocked = set(strings("blocked"))
        self.managed = set(strings("managed"))
        self.image_styles = {}
        snapshots = data.get("image_styles")
        if isinstance(snapshots, dict):
            for file, lines in snapshots.items():
                fields = style_fields({"file": file, "style_prompts": lines})
                if fields:
                    self.image_styles[file] = fields["style_prompts"]
        self.hits = {}
        self.current = Plan()
        self.family = ""
        with QSignalBlocker(self.auto):
            self.auto.setChecked(data.get("auto") is not False)
        with QSignalBlocker(self.style_text):
            self.style_text.setChecked(data.get("style_text") is not False)

    def restore_image(self, loras):
        """Reproduce the saved text, independent of current presets and their keywords."""
        self.restore({
            "auto": False,
            "image_styles": {
                row["file"]: row["style_prompts"] for row in loras if style_fields(row)
            },
        })

    def fields(self, file):
        if self.family != "krea2" or not self.style_text.isChecked():
            return {}
        lines = list(self.image_styles.get(file, ())) + [
            line
            for rid in self.current.owners.get(file, ())
            for line in self.catalog.recipes[rid]
            .get("style_prompts", {})
            .get(self.family, ())
        ]
        return style_fields(
            dict(
                file=file,
                weight=self.page._selected_loras[file].weight.value(),
                style_prompts=list(dict.fromkeys(lines)),
            )
        )

    def preview(self, text):
        return append_style_prompts(
            text, (dict(file=f, **self.fields(f)) for f in self.page._selected_loras)
        )

    def schedule(self):
        if not self.page._loading_ui and not self.busy:
            self.timer.start()

    def flush(self):
        if self.timer.isActive():
            self.refresh()

    def drop_row(self, file):
        self.image_styles.pop(file, None)
        if file in self.current.owners:
            self.blocked.add(file)
        self.managed.discard(file)
        self.page._remove_selected_lora(file)
        self.refresh()

    def edit_weight(self, file):
        # Editing a preset weight promotes the row to manual ownership.
        if file in self.managed and not self.busy:
            self.managed.remove(file)
            self.refresh()

    def make_room(self):
        rows = self.page._selected_loras
        if len(rows) >= MAX_LORAS:
            for file in reversed(list(self.current.weights)):
                if file in rows and file in self.managed:
                    self.managed.discard(file)
                    self.page._remove_selected_lora(file)
                    break

    def rebind(self):
        page = self.page
        cp = page._current_checkpoint()
        _, self.family = checkpoint_family_and_dir(
            cp, page._drawing_opts.get("diffusion_models") or {}
        )
        if not cp:
            self.family = ""
        self.style_text.setVisible(self.family == "krea2")
        self.bindings = self.catalog.bind(
            self.family, page._family_loras_for(cp) if cp else []
        )
        # Supply publisher hints to LocalDraw's existing resolver, without touching saved labels.
        labels = page._drawing_opts.setdefault("lora_labels", {})
        for key, file in self.bindings.items():
            trigger = self.catalog.assets.get(key, {}).get("trigger")
            if trigger and file not in labels:
                labels[file] = {"source_trained_words": [trigger]}
        self.managed.intersection_update(page._selected_loras)
        self.image_styles = {f: v for f, v in self.image_styles.items() if f in page._selected_loras}
        self.refresh(notify=False)

    def refresh(self, *_args, notify=True):
        if self.busy:
            return
        self.timer.stop()
        self.busy = True
        page = self.page
        loading = page._loading_ui
        rows = page._selected_loras
        try:
            self.hits = (
                self.catalog.match(page.positive.toPlainText())
                if self.auto.isChecked()
                else {}
            )
            manual = set(rows) - self.managed
            self.blocked.difference_update(manual)
            self.current = plan(
                self.catalog,
                self.family,
                self.bindings,
                self.hits,
                self.pinned,
                self.excluded,
                self.blocked,
                manual,
            )
            page._loading_ui = True
            changed = False
            for file in self.managed - self.current.weights.keys():
                if file in rows:
                    page._remove_selected_lora(file)
                    changed = True
            for file, value in self.current.weights.items():
                if file not in rows:
                    page._add_selected_lora(file, weight=value)
                    changed = True
                elif rows[file].weight.value() != value:
                    with QSignalBlocker(rows[file].weight):
                        rows[file].weight.setValue(value)
            self.managed = set(self.current.weights)
            if changed:
                page._refresh_lora_search_list()
            self._show_summary()
        finally:
            page._loading_ui = loading
            self.busy = False
        if notify and not loading:
            page._on_input_changed()

    def _show_summary(self):
        cur = self.current
        recipes = self.catalog.recipes
        titles = [recipes[i]["title"] for i in cur.selected]
        self.open_btn.setText("风格预设" + (f" · {len(titles)}" if titles else ""))
        notes = []
        if titles:
            notes.append("、".join(titles[:3]) + (" 等" if len(titles) > 3 else ""))
        if self.image_styles and self.style_text.isChecked():
            notes.append("沿用原图画风词")
        if cur.missing:
            notes.append(f"{len(cur.missing)} 个权重未安装")
        if cur.unsupported:
            notes.append(f"{len(cur.unsupported)} 项不支持此底模")
        if cur.overflow:
            notes.append(f"已达 {MAX_LORAS} 个上限，跳过 {len(cur.overflow)} 个")
        if cur.blocked or self.excluded.intersection(self.hits):
            notes.append("已保留手动排除")
        if self.catalog.errors:
            notes.append("部分自定义预设无效")
        lines = []
        for file, row in self.page._selected_loras.items():
            owners = cur.owners.get(file, [])
            source = "、".join(recipes[r]["title"] for r in owners)
            if owners:
                mode = (
                    "手动锁定"
                    if file in cur.manual
                    else ("共享取最高值" if len(owners) > 1 else "预设")
                )
                lines.append(
                    f"{file.split('/')[-1]} · {row.weight.value():.2f} · {mode} · {source}"
                )
            row.weight.setToolTip(lines[-1] if owners else "手动权重优先")
        if cur.character is not None and any(
            self.is_character(f) for f in self.page._selected_loras
        ):
            notes.append(f"角色 LoRA 建议 {cur.character:.2f}，未改动")
        self.summary.setText(" · ".join(notes))
        self.summary.setToolTip("\n".join(lines + self.catalog.errors))
        self.summary.setVisible(bool(notes))

    def is_character(self, file):
        row = self.page._selected_loras[file]
        meta = row.label_info
        return bool(
            row.owner_combo.currentData()
            or meta.get("character")
            or meta.get("character_id")
            or any(
                s in file for s in ("/角色/", "/热门角色/", "/其他角色/", "/待筛选/")
            )
            or (
                file not in self.bindings.values()
                and "/画风/" not in file
                and file.split("/")[1] in ("明日方舟", "原神", "绝区零", "崩坏星穹铁道")
            )
        )

    def toggle(self, rid, checked):
        self.pinned = [i for i in self.pinned if i != rid]
        if checked:
            self.excluded.discard(rid)
            self.pinned.append(rid)
            targets = self.catalog.recipes[rid]["models"].get(self.family, {})
            self.blocked.difference_update(self.bindings.get(key) for key in targets)
        else:
            self.excluded.add(rid)
        self.refresh()

    def reset(self):
        self.image_styles.clear()
        self.pinned.clear()
        self.excluded.clear()
        self.blocked.clear()
        self.refresh()

    def open_picker(self):
        self.catalog = Catalog()
        self.rebind()
        dialog = StyleDialog(self)
        dialog.exec()
        dialog.deleteLater()

    def fetch(self, keys):
        if self.downloading or not keys:
            return
        self.downloading = True
        self.status.setText("准备下载…")
        self.status.show()
        sizes = {k: self.catalog.assets[k]["bytes"] for k in keys}

        def progress(key, size):
            self.progress.emit(f"{key} · {100 * size / sizes[key]:.0f}%")

        run_async(
            lambda: download_assets(keys, progress=progress),
            lambda _: self.download_done.emit(""),
            self.download_done.emit,
        )

    def _finished(self, error):
        self.downloading = False
        try:
            options = self.page.app.drawing_options()
            for key in ("comfy", "lora_inspection", "lora_labels"):
                if key in options:
                    self.page._drawing_opts[key] = options[key]
            self.rebind()
            self.page._refresh_lora_search_list()
            self.page._on_input_changed()
        except Exception as exc:
            error = error or str(exc)
        self.status.setText(
            f"下载或刷新失败 · {error[:160]}" if error else "权重已校验，列表已刷新"
        )


class StyleDialog(QDialog):
    def __init__(self, panel):
        super().__init__(panel)
        self.panel = panel
        self.setWindowTitle("风格预设  /  " + FAMILIES.get(panel.family, "选择模型"))
        self.resize(840, 610)
        outer = QVBoxLayout(self)
        outer.setSpacing(12)
        filters = QHBoxLayout()
        self.search = QLineEdit()
        self.search.setClearButtonEnabled(True)
        self.search.setPlaceholderText("搜索画风或关键词，如 韩漫、逆光、rim light…")
        self.group = QComboBox()
        self.group.addItems(
            [
                "当前底模",
                "全部",
                "已勾选",
                "本机可用",
                *dict.fromkeys(r["group"] for r in panel.catalog.recipes.values()),
            ]
        )
        filters.addWidget(self.search, 1)
        filters.addWidget(self.group)
        outer.addLayout(filters)
        body = QHBoxLayout()
        outer.addLayout(body, 1)
        self.list = QListWidget()
        self.list.setMinimumWidth(295)
        self.list.setStyleSheet(
            "QListWidget::item { min-height: 30px; padding: 3px 6px; }"
        )
        self.list.setAlternatingRowColors(True)
        body.addWidget(self.list, 5)
        frame = QFrame()
        frame.setObjectName("SubCard")
        body.addWidget(frame, 6)
        detail = QVBoxLayout(frame)
        self.title = label()
        self.title.setObjectName("SectionTitle")
        self.image = QLabel()
        self.image.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.image.setMinimumWidth(0)
        self.info = label()
        self.keywords = label(muted=True)
        self.prompt = QPlainTextEdit()
        self.prompt.setReadOnly(True)
        self.prompt.setFixedHeight(84)
        self.prompt.setToolTip("预设画风词 · 开启「画风词」时自动附在最终正向词末尾")
        for w in (self.title, self.image, self.info, self.keywords, self.prompt):
            detail.addWidget(w)
        detail.addStretch(1)
        self.fetch_btn = QPushButton()
        self.fetch_btn.clicked.connect(self.download)
        detail.addWidget(self.fetch_btn)
        self.pin = QPushButton()
        self.pin.clicked.connect(self.toggle_pin)
        detail.addWidget(self.pin)
        self.summary = label(muted=True)
        outer.addWidget(self.summary)
        controls = QHBoxLayout()
        outer.addLayout(controls)
        for text, fn in (
            ("恢复跟随", self.reset),
            ("保存组合", self.save_combo),
            ("刷新", self.reload),
        ):
            btn = QPushButton(text)
            btn.clicked.connect(fn)
            controls.addWidget(btn)
        controls.addStretch(1)
        done = QPushButton("完成")
        done.setDefault(True)
        done.clicked.connect(self.accept)
        controls.addWidget(done)
        self.search.textChanged.connect(self.populate)
        self.group.currentIndexChanged.connect(self.populate)
        self.list.itemChanged.connect(self.choose)
        self.list.currentItemChanged.connect(self.describe)
        panel.download_done.connect(self.populate)
        panel.progress.connect(self.show_progress)
        self.populate()

    def active_id(self):
        row = self.list.currentItem()
        return row.data(USER) if row else None

    def populate(self, *_):
        p = self.panel
        query = normalize(self.search.text())
        group = self.group.currentText()
        active = self.active_id()
        selected = p.current.selected
        with QSignalBlocker(self.list):
            self.list.clear()
            focus = 0
            for rid, r in p.catalog.recipes.items():
                model = r["models"].get(p.family, {})
                available = bool(model) and all(k in p.bindings for k in model)
                if group == "当前底模" and not model:
                    continue
                if group == "已勾选" and rid not in selected:
                    continue
                if group == "本机可用" and not available:
                    continue
                if group not in ("当前底模", "全部", "已勾选", "本机可用", r["group"]):
                    continue
                if query and query not in normalize(
                    " ".join([r["title"], r["group"], *r["keywords"], *model])
                ):
                    continue
                desc = (
                    "手选"
                    if rid in p.pinned
                    else "自动"
                    if rid in selected
                    else "排除"
                    if rid in p.excluded
                    else r["group"]
                )
                if not available:
                    desc += " · 待安装" if model else " · 不适用"
                item = QListWidgetItem(r["title"] + "    " + desc)
                item.setData(USER, rid)
                item.setCheckState(CHECK if rid in selected else UNCHECK)
                item.setToolTip("、".join(r["keywords"]))
                if not model and rid not in selected:
                    item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsUserCheckable)
                if rid == active:
                    focus = self.list.count()
                self.list.addItem(item)
            self.list.setCurrentRow(focus)
        self.describe()
        self.summary.setText(
            p.summary.text() or "多选立即生效。重复权重取较高值，手调后锁定。"
        )
        self.summary.setToolTip(p.summary.toolTip())

    def describe(self, *_):
        p = self.panel
        rid = self.active_id()
        self.image.hide()
        self.fetch_btn.hide()
        self.pin.hide()
        self.keywords.clear()
        self.info.clear()
        self.prompt.hide()
        if not rid:
            self.title.setText("没有匹配的预设")
            return
        r = p.catalog.recipes[rid]
        self.title.setText(r["title"] + "   /   " + r["group"])
        model = r["models"].get(p.family, {})
        lines = []
        self.pending = []
        if p.family in r.get("approximate", ()):
            lines.append("近似搭配 · 该底模没有对应的专用权重")
        if rid in p.hits:
            lines.append("提示词命中「" + p.hits[rid] + "」")
        if not model:
            lines.append("适用底模  " + "、".join(FAMILIES[i] for i in r["models"]))
        for key, val in model.items():
            f = p.bindings.get(key)
            asset = p.catalog.assets.get(key) or {}
            name = (
                (f or asset.get("file") or key)
                .split("/")[-1]
                .removesuffix(".safetensors")
            )
            if not f:
                state = "未安装或未通过检测"
                if "source" in asset:
                    self.pending.append(key)
            elif f in p.current.overflow:
                state = "超出槽位"
            elif f in p.current.blocked:
                state = "手动排除"
            elif f in p.current.manual:
                state = f"手动锁定 {p.page._selected_loras[f].weight.value():.2f}"
            elif f in p.current.weights:
                state = f"使用 {p.current.weights[f]:.2f}"
                if len(p.current.owners[f]) > 1:
                    state += " · 共享取高"
            else:
                state = "可用"
            lines.append(f"{name}  × {val:.2f}  ·  {state}")
        if model:
            lines.append(
                f"角色 LoRA 建议起点 {r.get('character', 0.8):.2f}，请按角色调整"
            )
        if re.fullmatch("[a-z0-9_-]+", rid) and p.family:
            file = DATA / "style-previews" / p.family / (rid + ".png")
            if file.is_file():
                pix = QPixmap(str(file))
                if not pix.isNull():
                    self.image.setPixmap(
                        pix.scaled(
                            345,
                            188,
                            Qt.AspectRatioMode.KeepAspectRatio,
                            Qt.TransformationMode.SmoothTransformation,
                        )
                    )
                    self.image.show()
        self.info.setText("\n".join(lines))
        self.keywords.setText("关键词  " + "、".join(r["keywords"][:9]))
        self.keywords.setToolTip("、".join(r["keywords"]))
        prompts = r.get("style_prompts", {}).get(p.family, ())
        if prompts:
            self.prompt.setPlainText("\n".join(prompts))
            self.prompt.show()
        if self.pending:
            size = sum(p.catalog.assets[k]["bytes"] for k in self.pending)
            self.fetch_btn.setText(
                f"从 Hugging Face 下载缺失项  ·  {size / 1e6:.0f} MB"
            )
            self.fetch_btn.setToolTip(
                "\n".join(p.catalog.assets[k]["path"] for k in self.pending)
            )
            self.fetch_btn.setEnabled(not p.downloading)
            self.fetch_btn.show()
        if model:
            self.pin.setText(
                "恢复此项跟随"
                if rid in p.pinned or rid in p.excluded
                else "手动固定此预设"
            )
            self.pin.show()

    def choose(self, item):
        rid, checked = item.data(USER), item.checkState() == CHECK
        self.list.setCurrentItem(item)
        self.panel.toggle(rid, checked)
        self.populate()

    def toggle_pin(self):
        rid = self.active_id()
        p = self.panel
        if rid in p.pinned or rid in p.excluded:
            p.pinned = [r for r in p.pinned if r != rid]
            p.excluded.discard(rid)
            p.refresh()
        else:
            p.toggle(rid, True)
        self.populate()

    def reset(self):
        self.panel.reset()
        self.populate()

    def show_progress(self, text):
        self.summary.setText(text)

    def download(self):
        self.panel.fetch(self.pending)
        self.describe()

    def reload(self):
        p = self.panel
        p.catalog = Catalog()
        p._finished("")
        self.populate()

    def save_combo(self):
        p = self.panel
        if not p.page._selected_loras or p.family not in FAMILIES:
            QMessageBox.information(self, "保存组合", "请先选择需要保存的 LoRA。")
            return
        dialog = QDialog(self)
        dialog.setWindowTitle("保存为本机预设")
        dialog.resize(480, 330)
        form = QFormLayout(dialog)
        name, words = QLineEdit(), QLineEdit()
        words.setPlaceholderText("用逗号分隔，可留空仅手选")
        form.addRow("名称", name)
        form.addRow("关键词", words)
        style = QPlainTextEdit()
        if p.family == "krea2":
            style.setPlaceholderText("可选，每行一条画风提示词，保存后随预设静默追加")
            style.setFixedHeight(100)
            lines = dict.fromkeys(
                line
                for f in p.page._selected_loras
                for line in p.fields(f).get("style_prompts", ())
            )
            style.setPlainText("\n".join(lines))
            form.addRow("画风词", style)
        checks = {}
        for f, row in p.page._selected_loras.items():
            box = QCheckBox(f"{f.split('/')[-1]}  ×  {row.weight.value():.2f}")
            box.setChecked(not p.is_character(f))
            form.addRow(box)
            checks[f] = box
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        form.addRow(buttons)
        if not dialog.exec():
            return
        weights = {
            f: p.page._selected_loras[f].weight.value()
            for f, b in checks.items()
            if b.isChecked()
        }
        rid = "user-" + uuid.uuid4().hex
        recipe = dict(
            id=rid,
            title=name.text().strip(),
            group="我的组合",
            keywords=[
                s.strip() for s in re.split(r"[,，;；\n]", words.text()) if s.strip()
            ],
            models={p.family: weights},
        )
        from ..style_presets import valid_recipe

        if p.family == "krea2" and style.toPlainText().strip():
            recipe["style_prompts"] = {
                "krea2": [
                    s.strip() for s in style.toPlainText().splitlines() if s.strip()
                ]
            }
        if not valid_recipe(recipe, custom=True):
            QMessageBox.warning(
                self,
                "保存组合",
                "请填写名称，选择至少一个权重大于零的 LoRA。每个关键词最多 120 字，画风词最多 50 行、每行 500 字。",
            )
            return
        try:
            path = p.catalog.user_dir / (rid + ".json")
            path.parent.mkdir(exist_ok=True, parents=True)
            with path.open("x", encoding="utf-8") as f:
                json.dump(recipe, f, ensure_ascii=False, indent=2)
        except OSError as exc:
            QMessageBox.warning(self, "保存失败", str(exc))
            return
        p.catalog = Catalog()
        p.rebind()
        if self.group.findText("我的组合") < 0:
            self.group.addItem("我的组合")
        self.group.setCurrentText("我的组合")
        self.search.clear()
        self.populate()
