"""Only explicit downloads from the bundled revision-pinned catalog, never from prompt text."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
import tempfile
from urllib.parse import quote
from urllib.request import urlopen

from .installed_assets import models
from .lora_inspection import inspect_lora
from .paths import ROOT
from .style_presets import Catalog, FAMILIES


def download_assets(keys, *, root=ROOT, progress=None):
    catalog = Catalog(user_dir=None)
    results = []
    target = (models(root) / "loras").resolve()
    for key in dict.fromkeys(keys):
        asset = catalog.assets[key]
        source = catalog.sources[asset["source"]]
        dest = (target / asset["family"] / "画风" / asset["file"]).resolve()
        if not dest.is_relative_to(target):
            raise ValueError("无效的模型目录")
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists():
            with dest.open("rb") as f:
                if hashlib.file_digest(f, "sha256").hexdigest() != asset["sha256"]:
                    raise ValueError(f"保留已有的同名文件，请先核对 {dest.name}")
            results.append(dest)
            continue
        url = f"https://huggingface.co/{source['repo']}/resolve/{source['revision']}/{quote(asset['path'])}"
        part = None
        try:
            digest = hashlib.sha256()
            total = 0
            with tempfile.NamedTemporaryFile(
                dir=dest.parent, suffix=".part", delete=False
            ) as out:
                part = Path(out.name)
                with urlopen(url, timeout=60) as response:
                    while chunk := response.read(1024 * 1024):
                        total += len(chunk)
                        if total > asset["bytes"]:
                            raise ValueError(f"{dest.name} 文件大小不符")
                        out.write(chunk)
                        digest.update(chunk)
                        if progress:
                            progress(key, total)
            if total != asset["bytes"] or digest.hexdigest() != asset["sha256"]:
                raise ValueError(f"{dest.name} 校验失败，已忽略")
            if inspect_lora(part)["family"] != FAMILIES[asset["family"]]:
                raise ValueError(f"{dest.name} 底模不匹配，已忽略")
            # Publish without replacing a concurrent download or a local weight.
            if os.name == "nt":
                part.rename(dest)
            else:
                os.link(part, dest)
            results.append(dest)
        finally:
            if part is not None:
                part.unlink(missing_ok=True)
    return results
