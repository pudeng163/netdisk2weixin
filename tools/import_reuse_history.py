#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一次性脚本：把历史 input_*.txt / output_*.txt 的「原链接 → 自有链接」导入去重映射表。

配对规则：
  对每个 input_XXX.txt，找同后缀的 output_XXX.txt。
  分别抽出「链接 / 转存失败」占位序列，按出现顺序一一配对：
    input 第 i 个链接  →  output 第 i 个占位
  若 output 对应位置是有效链接（且不是「转存失败」），则记入映射。

可重复运行（幂等）：同一原链接多次出现时，以最后处理的（文件 mtime 较新的）
为准；hit_count / created_at 会保留已有值。

用法：
    python tools/import_reuse_history.py            # 导入
    python tools/import_reuse_history.py --dry-run  # 只预览不写入
"""
import re
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from core import link_store  # noqa: E402
from core.logger import log_print  # noqa: E402

LINK_RE = re.compile(
    r"https?://(?:pan|share)\.(?:quark\.cn|quark\.com|baidu\.com|yun\.baidu\.com)"
    r"/(?:s/[a-zA-Z0-9_-]+|share/init\?surl=[a-zA-Z0-9_-]+)"
    r"(?:[?&][^\s，。、\)\]】]*)?",
    re.I,
)
FAIL_RE = re.compile(r"转存失败")


def placeholders(text: str):
    """返回按位置排序的 [(kind, value), ...]，kind ∈ {'url','fail'}。"""
    items = []
    for m in LINK_RE.finditer(text):
        items.append((m.start(), "url", m.group(0)))
    for m in FAIL_RE.finditer(text):
        items.append((m.start(), "fail", None))
    items.sort(key=lambda x: x[0])
    return [(k, v) for _, k, v in items]


def main():
    dry_run = "--dry-run" in sys.argv

    inputs = sorted(PROJECT_ROOT.glob("input_*.txt"))
    pairs = []
    for inp in inputs:
        suffix = inp.name[len("input_"):]
        out = PROJECT_ROOT / f"output_{suffix}"
        if out.exists():
            pairs.append((inp, out))
    # 按文件修改时间排序：较新的批次后处理，覆盖旧映射（新链接更可能仍有效）
    pairs.sort(key=lambda p: p[0].stat().st_mtime)

    to_write = []
    stats = {"pair_files": len(pairs), "orig": 0, "mapped": 0, "skip_fail": 0, "mismatch": 0}
    for inp, out in pairs:
        src = placeholders(inp.read_text(encoding="utf-8"))
        dst = placeholders(out.read_text(encoding="utf-8"))
        stats["orig"] += len(src)
        if len(src) != len(dst):
            stats["mismatch"] += 1
            log_print(
                f"占位数量不一致，跳过该文件对：{inp.name} ({len(src)}) vs {out.name} ({len(dst)})",
                "WARNING",
            )
            continue
        for (sk, sv), (dk, dv) in zip(src, dst):
            if sk != "url":
                continue
            if dk == "url" and dv:
                to_write.append((sv, dv, inp.name))
                stats["mapped"] += 1
            else:
                stats["skip_fail"] += 1

    log_print(
        f"扫描 {stats['pair_files']} 对文件：原链接 {stats['orig']} 条，"
        f"可导入 {stats['mapped']} 条，失败跳过 {stats['skip_fail']} 条，"
        f"数量不符文件对 {stats['mismatch']} 个",
        "INFO",
    )

    if dry_run:
        log_print("试运行模式：以下为前 10 条预览（未写入）", "INFO")
        for orig, new, name in to_write[:10]:
            log_print(f"  [{name}] {orig}  →  {new}", "INFO")
        return 0

    ok = 0
    for orig, new, name in to_write:
        if link_store.put_cached(orig, new, platform="quark", source=f"history:{name}"):
            ok += 1
    log_print(f"历史映射导入完成：成功 {ok}/{len(to_write)} 条", "SUCCESS")
    log_print(f"映射表现状：{link_store.stats()}", "INFO")
    return 0


if __name__ == "__main__":
    sys.exit(main())
