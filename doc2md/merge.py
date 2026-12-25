"""多图合订：把一组按顺序排列的图片 OCR 成一份 Markdown。

适用场景：公众号文章、长图、扫描件被切成多张图片时，一张图一份 md 没法读。
`doc2md merge` 复用引擎的 OCR 分流（敏感目录拦截、云端多后端熔断、本地
RapidOCR 兜底），把每页识别结果按自然顺序拼成一份 md。

约定：
  - 图片按「自然顺序」排序（001.jpg < 2.jpg < 10.jpg），目录递归展开；
  - 页与页之间插 `<!-- 第 N 页 · 文件名 -->` 注释（`--no-page-markers` 可关）；
  - 给了 `--title` 时，写入一级标题并把各页标题整体降一级；
  - 每页由 doc2md 自动补的 `# 文件名` 标题会去掉，避免每页都冒出一个文件名。
"""
from __future__ import annotations

import re
import shutil
import tempfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from . import converters, detect
from .config import Config, OutputConfig
from .detect import Kind
from .engine import Engine, Task
from .state import StateStore

_NUM_SPLIT = re.compile(r"(\d+)")
_HEADING_RE = re.compile(r"^(#{1,5})(\s+)", re.M)


def natural_key(text: str):
    """自然排序键：数字段按数值比，其余按小写字符串比。"""
    return [(0, int(t)) if t.isdigit() else (1, t.lower())
            for t in _NUM_SPLIT.split(text)]


def is_image(path: Path, cfg: Config) -> bool:
    """按扩展名白名单或文件头魔数判断是不是图片。"""
    if path.suffix.lower() in cfg.image_ext_set:
        return True
    try:
        return detect.sniff(path) is Kind.IMAGE
    except Exception:  # noqa: BLE001
        return False


def collect_images(paths, cfg: Config) -> list[Path]:
    """展开输入：文件直接收，目录递归收图片，按自然顺序排；跨输入去重。"""
    out: list[Path] = []
    seen: set[str] = set()
    for raw in paths:
        p = Path(raw).expanduser()
        if p.is_dir():
            found = [q for q in p.rglob("*") if q.is_file() and is_image(q, cfg)]
            found.sort(key=lambda q: natural_key(str(q.relative_to(p))))
        elif p.is_file() and is_image(p, cfg):
            found = [p]
        else:
            found = []
        for q in found:
            key = str(q.resolve())
            if key in seen:
                continue
            seen.add(key)
            out.append(q)
    return out


def default_output(paths, images) -> Path:
    """默认输出位置：目录输入 → 目录旁的 `<目录名>.md`；文件输入 → 第一张图旁的 `<名>.md`。"""
    first = Path(paths[0]).expanduser()
    if first.is_dir():
        return first.parent / f"{first.name}.md"
    return images[0].parent / f"{images[0].stem}.md"


def _strip_auto_title(text: str, stem: str) -> str:
    """去掉 write_markdown 自动补的 `# 文件名` 标题（每页一个文件名会污染合订本）。"""
    first, _, rest = text.partition("\n")
    if first.strip() == f"# {stem}":
        return rest.lstrip("\n")
    return text


def _is_blank_image(path: Path) -> bool:
    """近乎全白的图片（空白页）。

    空白页 OCR 结果为空是正常的，不该当成失败页 —— 否则一份扫描件里夹一张
    空白页，整份合订本就被报「不完整」。用 pymupdf 降采样后数深色像素。
    """
    try:
        import pymupdf
    except Exception:  # noqa: BLE001
        return False
    try:
        doc = pymupdf.open(str(path))
        page = doc[0]
        # 彩色 ICC 的 JPEG 在 MuPDF 里会打一条无害的 stderr 报错，静音掉
        prev = pymupdf.TOOLS.mupdf_display_errors()
        pymupdf.TOOLS.mupdf_display_errors(False)
        try:
            pix = page.get_pixmap(dpi=20)
        finally:
            pymupdf.TOOLS.mupdf_display_errors(prev)
        n = pix.n
        samples = pix.samples
        total = max(1, pix.width * pix.height)
        dark = sum(1 for i in range(0, len(samples), n) if samples[i] < 200)
        doc.close()
        return dark / total < 0.002
    except Exception:  # noqa: BLE001
        return False


def _demote_headings(md: str) -> str:
    """标题整体降一级（文档标题占一级标题，各页标题排在它下面）。"""
    return _HEADING_RE.sub(r"#\1\2", md)


def build_markdown(pages, *, title: str | None = None,
                   page_markers: bool = True) -> str:
    """把各页文本按顺序拼成一份 Markdown。

    pages: [(序号, 图片路径, 页文本)]，序号从 1 开始。
    """
    chunks: list[str] = []
    if title:
        chunks.append(f"# {title}")
    for idx, src, text in pages:
        text = text.strip()
        if title:
            text = _demote_headings(text)
        if page_markers:
            chunks.append(f"<!-- 第 {idx} 页 · {src.name} -->")
        if text:
            chunks.append(text)
    return "\n\n".join(chunks) + "\n"


def merge_images(images, out_path: Path, cfg: Config, *, title: str | None = None,
                 page_markers: bool = True, verbose: bool = True,
                 logger=None) -> tuple[list, list[tuple[Path, str]]]:
    """逐页 OCR 后合订成一份 md。

    返回 (成功的页列表, 失败列表)。有失败时仍会写出已成功的页，但调用方应
    以非零退出码提示「合订本不完整」。

    状态库只用来记账（用量），每页转换记录在结束时清掉 —— 合订本不是
    「单张图片转成了自己的 md」，下次单独转这些图片仍应按单文件规则走。
    """
    store = StateStore(cfg.state_db)
    tmp_root = Path(tempfile.mkdtemp(prefix="doc2md-merge-"))
    saved_output = cfg.output
    cfg.output = OutputConfig(mode="custom", root=str(tmp_root), layout="flat",
                              on_collision="suffix")
    eng = Engine(cfg, store, verbose=verbose, logger=logger)
    pages: list[tuple[int, Path, str]] = []
    failures: list[tuple[Path, str]] = []

    def one(idx: int, src: Path):
        if _is_blank_image(src):
            return idx, src, "blank", ""
        t = eng.plan(src)
        if t is None:
            # merge 的输入本身就是图片，不受 image_extensions 配置影响
            try:
                st = src.stat()
                t = Task(src, st.st_size, st.st_mtime, Kind.IMAGE, "img_ocr", 1)
            except OSError as e:
                return idx, src, "fail", f"无法读取：{e}"
        if t.route != "img_ocr":
            return idx, src, "fail", f"不是可识别的图片（{t.route}）"
        md_path = eng.md_path_for(src)
        status, info = eng.process(t)
        if status != "ok":
            return idx, src, status, info
        text = md_path.read_text(encoding="utf-8-sig")
        return idx, src, "ok", _strip_auto_title(text, src.stem)

    try:
        workers = max(1, eng.ocr.pool_size if eng.ocr is not None else 1)
        with ThreadPoolExecutor(max_workers=workers) as ex:
            futures = [ex.submit(one, i, src)
                       for i, src in enumerate(images, 1)]
            for fut in as_completed(futures):
                idx, src, status, text = fut.result()
                if status == "ok":
                    pages.append((idx, src, text))
                elif status == "blank":
                    # 空白页不写正文，但保留分页注释 —— 页码要对得上原图
                    pages.append((idx, src, ""))
                    if verbose:
                        eng.log(f"[空白] 第 {idx} 页 {src.name}")
                else:
                    failures.append((src, text))
                    if verbose:
                        eng.log(f"[FAIL] 第 {idx} 页 {src.name}：{text}")
        pages.sort(key=lambda p: p[0])
        md = build_markdown(pages, title=title, page_markers=page_markers)
        converters.write_markdown(out_path, md)
    finally:
        eng.close()
        # 清掉本次合订在状态库里留下的「单张图片已转换」记录（指向临时目录）
        try:
            for src in images:
                rec = store.get(src)
                if rec and rec.get("md_path") and str(rec["md_path"]).startswith(str(tmp_root)):
                    store.forget([src])
        except Exception:  # noqa: BLE001
            pass
        store.close()
        cfg.output = saved_output
        shutil.rmtree(tmp_root, ignore_errors=True)

    return pages, failures
