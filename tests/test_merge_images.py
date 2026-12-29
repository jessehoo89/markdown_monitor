#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""多图合订（`doc2md merge`）与图片扩展名的发现。

覆盖点：
  1. 图片扩展名配在 `image_extensions` 里就能被 `convert` / `run` 发现 ——
     以前只有 `watch_extensions` 参与过滤，图片永远进不了转换队列；
  2. 图片按自然顺序排（1.jpg < 2.jpg < 10.jpg），目录递归、跨输入去重；
  3. 合订本的标题层级（`--title` 时各页标题降一级）、分页注释、自动补的文件名标题会被去掉；
  4. 合订流程用假引擎跑通：页序正确、失败页被报告且仍写出已成功的页。

## 用法（离线）

    .doc2md-venv/bin/python tests/test_merge_images.py
"""
from __future__ import annotations

import io
import contextlib
import json
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from doc2md.state import StateStore                      # noqa: E402
from doc2md import filelist, merge                        # noqa: E402
from doc2md.config import load_config                      # noqa: E402
from doc2md.engine import iter_docs                        # noqa: E402

PASS = 0
FAILS: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    global PASS
    if ok:
        PASS += 1
        print(f"  [通过] {name}")
    else:
        FAILS.append(f"{name}｜{detail}")
        print(f"  [失败] {name}　{detail}")
    return ok


print("=" * 74)
print("  多图合订（doc2md merge）")
print("=" * 74)

TMP = Path(tempfile.mkdtemp(prefix="doc2md_mg_"))

# ---- 1. 自然顺序 ------------------------------------------------------------ #
names = ["10.jpg", "2.jpg", "1.jpg", "a10.jpg", "a2.jpg", "b.jpg"]
got = sorted(names, key=merge.natural_key)
check("自然顺序：1 < 2 < 10，a2 < a10，数字优先于字母",
      got == ["1.jpg", "2.jpg", "10.jpg", "a2.jpg", "a10.jpg", "b.jpg"], str(got))

# ---- 2. 收集与排序 ---------------------------------------------------------- #
imgdir = TMP / "imgs"
(imgdir / "子目录").mkdir(parents=True)
for n in ("10.jpg", "2.jpg", "1.jpg"):
    (imgdir / n).write_bytes(b"\xff\xd8\xff\xe0fakejpeg")
(imgdir / "子目录" / "3.jpg").write_bytes(b"\xff\xd8\xff\xe0fakejpeg")
(imgdir / "说明.txt").write_text("not an image", encoding="utf-8")

cfg_path = TMP / "cfg.json"
cfg_path.write_text(json.dumps({
    "roots": [str(imgdir)],
    "watch_extensions": [".docx", ".pdf"],
    "image_extensions": [".jpg", ".png"],
    "state_db": str(TMP / "state.db"),
}, ensure_ascii=False), encoding="utf-8")
cfg = load_config(cfg_path)

imgs = merge.collect_images([str(imgdir)], cfg)
rel = [p.relative_to(imgdir).as_posix() for p in imgs]
check("目录递归收集图片并自然排序（txt 不收）",
      rel == ["1.jpg", "2.jpg", "10.jpg", "子目录/3.jpg"], str(rel))
check("同一个文件给了两遍只收一次",
      len(merge.collect_images([str(imgdir), str(imgdir / "1.jpg")], cfg)) == 4)

# ---- 3. 图片扩展名要能进 convert / run 的发现 ------------------------------ #
check("filelist 认可 image_extensions 里的图片",
      filelist._routeable(imgdir / "1.jpg", cfg))
check("iter_docs 会列出 image_extensions 里的图片",
      sorted(p.name for p in iter_docs(imgdir, cfg))
      == sorted(["1.jpg", "2.jpg", "10.jpg", "3.jpg"]),
      str(sorted(p.name for p in iter_docs(imgdir, cfg))))

# ---- 4. 文本拼装 ------------------------------------------------------------ #
pages = [
    (1, Path("p1.jpg"), "# 第 1 页标题\n\n正文一"),
    (2, Path("p2.jpg"), "# 第 2 页标题\n\n## 小标题\n\n正文二"),
]
md = merge.build_markdown(pages, title="汇编", page_markers=True)
check("带标题时各页标题降一级",
      "# 汇编" in md and "## 第 1 页标题" in md and "### 小标题" in md, md)
check("分页注释带页码与文件名",
      "<!-- 第 1 页 · p1.jpg -->" in md and "<!-- 第 2 页 · p2.jpg -->" in md, md)
md2 = merge.build_markdown(pages, title=None, page_markers=False)
check("无标题、无分页注释时原样拼",
      md2.startswith("# 第 1 页标题") and "<!--" not in md2, md2)
check("去掉自动补的文件名标题",
      merge._strip_auto_title("# page_001\n\n正文", "page_001") == "正文")
check("正文自带的标题不动",
      merge._strip_auto_title("# 真实标题\n\n正文", "page_001") == "# 真实标题\n\n正文")

# ---- 5. 合订流程（假引擎，不联网） ------------------------------------------ #
class _FakeTask:
    def __init__(self, src):
        self.src = src
        self.route = "img_ocr"


class _FakeOcr:
    pool_size = 2


class _FakeEngine:
    """只实现 merge 用到的那几个方法：把每页写成「# 文件名 + 页码」。"""

    def __init__(self, cfg, store, verbose=True, logger=None, **kw):
        self.cfg = cfg
        self.store = store
        self.verbose = verbose
        self.ocr = _FakeOcr()
        self.logs: list[str] = []

    def plan(self, src):
        return _FakeTask(src)

    def md_path_for(self, src):
        out = Path(self.cfg.output.root) / (Path(src).stem + ".md")
        out.parent.mkdir(parents=True, exist_ok=True)
        return out

    def process(self, t):
        src = Path(t.src)
        st = src.stat()
        if src.name == "2.jpg":
            self.store.mark_failed(src, st.st_size, st.st_mtime, "img_ocr", "模拟失败")
            return "fail", "模拟失败"
        md_path = self.md_path_for(src)
        md_path.write_text(f"# {src.stem}\n\n第 {src.stem} 页正文\n", encoding="utf-8-sig")
        self.store.mark_ok(src, st.st_size, st.st_mtime, "img_ocr", str(md_path), 1)
        self.store.add_pages(1, backend="fake")
        return "ok", "ocr/fake"

    def log(self, msg):
        self.logs.append(msg)

    def close(self):
        pass


# 一张合订成功、一张合订失败，两张图此前都已单独转换过。
existing = imgs[:2]
store = StateStore(cfg.state_db)
try:
    for src in existing:
        st = src.stat()
        store.mark_ok(src, st.st_size, st.st_mtime, "img_ocr", str(src.with_suffix(".md")), 1)
    before = [store.get(src) for src in existing]
finally:
    store.close()

orig_engine = merge.Engine
merge.Engine = _FakeEngine
try:
    out = TMP / "merged.md"
    ok_pages, failed = merge.merge_images(imgs, out, cfg, title="合订本",
                                          verbose=False)
    text = out.read_text(encoding="utf-8-sig")
    check("成功页按顺序合订（失败页被跳过）",
          [p[1].name for p in ok_pages] == ["1.jpg", "10.jpg", "3.jpg"],
          str([p[1].name for p in ok_pages]))
    check("失败页被报告出来", [s.name for s, _ in failed] == ["2.jpg"],
          str(failed))
    check("每页自动文件名标题已去掉，正文都在",
          "# 1\n\n" not in text and "第 1 页正文" in text and "第 10 页正文" in text
          and "第 3 页正文" in text, text)
    check("文档标题写入且分页注释完整",
          text.startswith("# 合订本") and "<!-- 第 3 页 · 10.jpg -->" in text, text)
finally:
    merge.Engine = orig_engine


store = StateStore(cfg.state_db)
try:
    check("合订成功和失败都保留原有的单图转换记录",
          [store.get(src) for src in existing] == before)
    check("首次参与合订的图片不留下单图记录",
          all(store.get(src) is None for src in imgs[2:]))
    check("合订失败页不进入单图重试队列", not store.retry_paths())
    check("合订用量仍计入总账和对应后端",
          store.pages_used_today() == store.pages_used_today("fake") == 3)
finally:
    store.close()


shutil.rmtree(TMP, ignore_errors=True)
print("\n" + "=" * 74)
print(f"通过 {PASS}　失败 {len(FAILS)}")
if FAILS:
    for f in FAILS:
        print(f"  - {f}")
print("=" * 74)
sys.exit(1 if FAILS else 0)
