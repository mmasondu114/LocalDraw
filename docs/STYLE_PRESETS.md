# 风格预设

在「提示词出图」的 LoRA 区打开「风格预设」。直接输入 `日系插画，深夜归家，逆光` 或 `Japanese anime illustration, midnight desk, rim lighting`。停笔约 190 毫秒后会更新选择。立即出图或加入夜间队列时，应用也会先处理最后一次编辑。

## 怎么选

- 「自动匹配」只读正向正文。负向框、触发词和角色卡描述不会反过来触发预设。匹配在本地完成，不上传提示词。按词组识别，支持大小写、全半角、连字符和下划线。较长词优先，如「半厚涂」只命中一项。遇到「不要」「without」等否定词会忽略该分句后面的内容。复杂否定请用负向框。
- 勾选多项可混合。自动项可点击「手动固定此预设」，删掉关键词也能保留。取消勾选会记住排除项。直接移除一行 LoRA 会屏蔽该文件。「恢复跟随」清除固定和排除，重新依据正文匹配，不删除手调行。
- 关闭「自动匹配」后只留下手选预设和手动 LoRA。改过权重的行转为手动。重新交给预设管理时，移除该行再点「恢复跟随」。
- 共享文件按实际路径去重，取启用项中最高的推荐值。例如「深夜归家」和「逆光」分别用到 0.36 和 0.42 的同一灯光权重，最终使用 0.42。取消「逆光」后回落到 0.36。手动改成 0.27 后始终使用 0.27。鼠标悬停在权重框可查看来源。
- 5 个位置优先留给角色和直接选中的 LoRA，然后按手选预设顺序、正文命中顺序分配。角色建议是试画起点。不会替你调高角色权重，也不承诺所有组合都能保持身份。
- 切换底模后只使用模型目录和文件头检查都通过的候选。文件名重复时需手选或用精确相对路径保存个人组合。已勾选但未安装的项会标明缺项，可用的部分仍会生效。最终文件和权重以页面的 LoRA 列表为准。
- 风格面板作用于提示词出图页，包含从该页面提交的分镜面板和排队请求。二采保留原来的独立选项。

## 本地扩展与下载

在列表中选中一项，检查底模、关键词、权重、缺项和下载大小。确认需要时点击下载按钮。安装使用固定修订版的 safetensors，先校验长度、SHA-256 和文件头，再写入对应底模的画风目录。不会覆盖同名的不同文件。日常匹配无需联网。本地独有文件需要自行放入相应目录，点击「刷新」。

Krea 2 的可下载项来自 [ilkerzgi 的 ComfyUI 风格权重](https://huggingface.co/ilkerzgi/fal-Krea-2-Style-LoRAs/tree/main/comfy)。发布前请自行查看对应模型的授权。预设不包含权重。内置数据在 [style_catalog.json](../LocalDraw/src/comic_workflow/style_catalog.json)。其中有每个可下载文件的来源、修订、路径、字节数和校验值。

「保存组合」可挑选当前 LoRA 并填写关键词，角色默认不勾选。个人预设保存在 `LocalDraw/data/style-presets/`。也可添加一个 UTF-8 JSON 文件，然后重新打开预设窗口。ID 要唯一。关键词留空数组表示仅手选。自定义文件只允许引用本机兼容列表里的相对路径。可选的本地预览图放在 `LocalDraw/data/style-previews/krea2/desk.png`，目录和文件名分别对应模型目录与预设 ID。

```json
{
  "id": "my-night",
  "title": "夜景练习",
  "group": "我的组合",
  "keywords": ["我的夜景", "my night study"],
  "character": 0.8,
  "models": {
    "krea2": {
      "krea2/画风/v67Lighting_v1.safetensors": 0.36,
      "krea2/画风/Detailer-KREA2.safetensors": 0.24
    }
  }
}
```

## 验证范围

MOSS-Image 使用 [axiomofmind 的动画、动漫、摄影、水粉及波普权重](https://huggingface.co/axiomofmind/models?search=moss-image)及 [Kandoo 的印象派权重](https://huggingface.co/Kandoo/MOSS-Image-Impressionism-LoRA)。6 个文件均核对过来源、校验值和架构。使用 MOSS-Image SFT BF16，25 步，CFG 2.5 试画了无预设、日系插画和韩漫等组合。标有「近似搭配」的预设使用通用权重组合来尝试相应效果。

Anima 可复用本地 Mothink，另选了 [Anima_styles](https://huggingface.co/EllaPriest45/Anima_styles/tree/main) 的 9 个权重。Delta Mix v6 使用 DPM++ 2M / SGM Uniform，35 步，CFG 4.5。20 张试画覆盖无预设、10 个单项、夏日午后、韩漫、彩色条漫、深夜归家以及带来源提示词的对照。其他 Anima 变体的效果未做对照。

Krea 2 Turbo FP8 在 RTX 4080 上用相同正向描述、种子 495372、1024 × 640、Euler / Simple、8 步、CFG 1 做了 16 张对照。包括原始底模、日系插画、厚涂、深夜归家、夜窗厚涂、韩漫、水彩、黑白漫画、条漫、雾景和几组叠加。单个种子只用于观察风格变化。其他权重和角色建议仍需结合自己的图调整。
