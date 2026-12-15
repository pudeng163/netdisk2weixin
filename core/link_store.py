# -*- coding: utf-8 -*-
"""「原分享链接 → 自有分享链接」持久化映射（转存去重）。

背景
----
夸克/百度网盘本身没有「这个资源我转存过没有」的概念，同一条分享链接
重复转存会产生多份副本、多次消耗容量，且旧分享链接其实一直可用。
本模块维护一张本地映射表：只要某条原链接曾经成功转存并拿到过自有分享
链接，就记下来；下次再遇到同一原链接，直接复用旧链接，不再转存。

存储
----
默认 项目根/data/share/link_store.json，可用 .env 的 REUSE_STORE_FILE 覆盖。
结构：

    {
      "quark:6eff56745416": {
        "original_url": "https://pan.quark.cn/s/6eff56745416",
        "new_url": "https://pan.quark.cn/s/d7e85548bcdb",
        "title": "小学数学知识汇总",
        "size": "",
        "platform": "quark",
        "created_at": 1734100000,
        "last_used_at": 1734100000,
        "hit_count": 0,
        "source": "auto"
      },
      ...
    }

key 是 normalize_url() 的结果（平台 + 分享 ID），忽略 ?pwd= 等查询参数，
保证同一资源的不同写法（带提取码 / 不带）都能命中。
"""
import json
import os
import re
import time
import threading
from pathlib import Path

from .config import PROJECT_ROOT, DATA_DIR, get_reuse_store_file
from .logger import log_print

_LOCK = threading.RLock()


# ---------------------------------------------------------------------------
# URL 规范化
# ---------------------------------------------------------------------------
def normalize_url(url: str, platform: str = "") -> str:
    """把分享链接规整成稳定 key：平台前缀 + 分享 ID（忽略查询串/锚点）。

    夸克：https://pan.quark.cn/s/abcdef  → quark:abcdef
    百度：https://pan.baidu.com/s/abcdef → baidu:abcdef
    兜底：去掉 ?query 和 #anchor、去尾随标点后返回原串（小写）。
    """
    s = (url or "").strip()
    if not s:
        return ""

    m = re.search(r"(?:pan|share)\.(?:quark\.cn|quark\.com)/s/([a-zA-Z0-9]+)", s, re.I)
    if m:
        return "quark:" + m.group(1)

    m = re.search(r"pan\.baidu\.com/s/([a-zA-Z0-9_-]+)", s, re.I)
    if m:
        return "baidu:" + m.group(1)

    # 百度另一种形式 share/init?surl=xxxx
    m = re.search(r"(?:pan|yun)\.baidu\.com/share/init\?surl=([a-zA-Z0-9_-]+)", s, re.I)
    if m:
        return "baidu:" + m.group(1)

    base = re.split(r"[?#]", s, 1)[0].strip().rstrip("，。、)）]】.,;: ")
    return (platform.strip().lower() + ":" if platform else "") + base.lower()


# ---------------------------------------------------------------------------
# 读写
# ---------------------------------------------------------------------------
def _store_path() -> Path:
    return Path(get_reuse_store_file())


def load_store() -> dict:
    """读取映射表；文件不存在/损坏时返回空 dict（绝不因它中断主流程）。"""
    path = _store_path()
    if not path.exists():
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception as e:
        log_print(f"读取转存映射表失败（{path}）: {e}", "WARNING")
        return {}


def save_store(store: dict):
    """原子写入映射表（临时文件 + os.replace，避免写一半损坏）。"""
    path = _store_path()
    with _LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(store, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)


def get_cached(original_url: str, platform: str = "") -> dict | None:
    """查映射：命中返回条目 dict（已更新 last_used_at/hit_count），未命中 None。"""
    key = normalize_url(original_url, platform)
    if not key:
        return None
    with _LOCK:
        store = load_store()
        entry = store.get(key)
        if not entry or not entry.get("new_url"):
            return None
        entry["last_used_at"] = int(time.time())
        entry["hit_count"] = int(entry.get("hit_count", 0)) + 1
        store[key] = entry
        try:
            save_store(store)
        except Exception as e:
            log_print(f"更新映射命中计数失败（忽略）: {e}", "WARNING")
        return dict(entry)


def put_cached(original_url: str, new_url: str, *, title: str = "", size: str = "",
               platform: str = "", source: str = "auto") -> bool:
    """新增/更新一条映射。成功写入返回 True。"""
    key = normalize_url(original_url, platform)
    if not key or not new_url:
        return False
    with _LOCK:
        store = load_store()
        now = int(time.time())
        old = store.get(key) or {}
        store[key] = {
            "original_url": original_url,
            "new_url": new_url,
            "title": title or old.get("title", ""),
            "size": size or old.get("size", ""),
            "platform": platform or old.get("platform", ""),
            "created_at": old.get("created_at", now),
            "last_used_at": now,
            "hit_count": int(old.get("hit_count", 0)),
            "source": source,
        }
        try:
            save_store(store)
            return True
        except Exception as e:
            log_print(f"写入转存映射失败（忽略，不影响本次转存）: {e}", "WARNING")
            return False


def delete_cached(original_url: str, platform: str = "") -> bool:
    """删除一条映射（用于强制重新转存）。"""
    key = normalize_url(original_url, platform)
    if not key:
        return False
    with _LOCK:
        store = load_store()
        if key not in store:
            return False
        del store[key]
        save_store(store)
        return True


def clear_store() -> int:
    """清空映射表，返回被清条数。"""
    with _LOCK:
        store = load_store()
        n = len(store)
        save_store({})
        return n


def stats() -> dict:
    """返回映射表统计：总数、各平台数、命中次数总和。"""
    store = load_store()
    by_platform = {}
    hits = 0
    for e in store.values():
        p = e.get("platform") or "unknown"
        by_platform[p] = by_platform.get(p, 0) + 1
        hits += int(e.get("hit_count", 0))
    return {"total": len(store), "by_platform": by_platform, "hits": hits}


# ---------------------------------------------------------------------------
# 命令行管理：python -m core.link_store <action>
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(description="转存去重映射表管理")
    ap.add_argument("action", choices=["stats", "list", "delete", "clear"],
                    help="stats=统计 / list=列出 / delete=删一条 / clear=清空")
    ap.add_argument("url", nargs="?", default="", help="delete 时指定原链接（或分享 ID）")
    a = ap.parse_args()

    if a.action == "stats":
        print(stats())
    elif a.action == "list":
        for k, v in load_store().items():
            print(f"{k}  →  {v.get('new_url', '')}  | 命中 {v.get('hit_count', 0)} 次"
                  f" | {v.get('title', '')[:40]}")
    elif a.action == "delete":
        if not a.url:
            print("delete 需要提供原链接")
        else:
            ok = delete_cached(a.url)
            print("已删除" if ok else "未找到该链接")
    elif a.action == "clear":
        print(f"已清空 {clear_store()} 条映射")
