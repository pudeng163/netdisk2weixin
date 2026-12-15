# -*- coding: utf-8 -*-
"""方案B兜底：从「网盘已转存文件的名字」判断资源是否转存过，复用其 fid 重新分享。

与主方案（core/link_store.py 的原链接映射表）配合：
  - 映射表命中 → 直接复用旧链接（精确、快）
  - 映射表未命中 → 本模块兜底：
      1. 从分享链接解析出顶层资源名（get_stoken + get_detail，不转存）
      2. 列出网盘 /自动转存/ 目录，按「去掉 (1)(2) 后缀的名字」匹配
      3. 找到同名文件 → 复用它的 fid 调用 share_run 现场生成新分享链接
      4. 调用方把这条新映射写回 link_store，下次主方案即可直接命中

为什么能匹配：夸克转存同名资源时自动加 (1)/(2)/(3) 后缀，所以
「资源名」↔「网盘里带 (n) 的文件夹名」去掉后缀后是一致的。

误判防护：
  - 只匹配顶层文件/文件夹名（不做模糊包含）
  - 一个资源名若解析出多个顶层条目（如星级口算的人教/北师/苏教 3 个），
    要求网盘里这些条目都能找到对应（全部匹配）才算命中，避免部分匹配误判
  - 支持配置开关（REUSE_BY_FILENAME），可随时关闭兜底
"""
import re
import os
import time
import asyncio
from pathlib import Path

from .config import load_config, get_kuake_cli, get_web_folder_fid, is_reuse_by_filename
from .logger import log_print

# 名字末尾的 (1) / （2） 等数字后缀（夸克重复转存自动加的）
_SUFFIX_RE = re.compile(r"\s*[(（]\d+[)）]\s*$")

# 网盘目录列表缓存：{folder_path: (timestamp, {basename: info})}
_DIR_CACHE = {}
_DIR_CACHE_TTL = 600  # 10 分钟，避免每条链接都重新列 1900+ 条目


def normalize_name(name: str) -> str:
    """去掉重复转存后缀 (1)(2)，并规范化空白，用于名字比对。"""
    s = (name or "").strip()
    prev = None
    while prev != s:
        prev = s
        s = _SUFFIX_RE.sub("", s).strip()
    # 统一全角/半角空格与常见符号差异
    s = s.replace("\u3000", " ").replace("（", "(").replace("）", ")")
    s = re.sub(r"\s+", " ", s)
    return s


def _list_drive_files(folder_path: str) -> dict:
    """列出网盘某目录，返回 {normalize_name: [info, ...]}。带 10 分钟缓存。"""
    now = time.time()
    cached = _DIR_CACHE.get(folder_path)
    if cached and (now - cached[0]) < _DIR_CACHE_TTL:
        return cached[1]

    import subprocess
    import json
    cfg = load_config()
    kuake_cli = get_kuake_cli(cfg)
    cookie = cfg["quark"].get("cookie", "")
    if not kuake_cli or not os.path.exists(kuake_cli):
        log_print("网盘文件名兜底：kuake CLI 不可用，跳过", "WARNING")
        return {}
    env = os.environ.copy()
    env["KUAKE_COOKIE"] = cookie
    env["KUAKE_LOAD_DOTENV"] = "0"
    try:
        r = subprocess.run([kuake_cli, "list", folder_path],
                           capture_output=True, text=True, env=env, timeout=90)
        j = json.loads(r.stdout)
        if not j.get("success"):
            log_print(f"网盘文件名兜底：列目录失败 {folder_path}", "WARNING")
            return {}
        files = j.get("data", {}).get("list", [])
    except Exception as e:
        log_print(f"网盘文件名兜底：列目录异常: {e}", "WARNING")
        return {}

    index = {}
    for f in files:
        name = normalize_name(f.get("file_name", ""))
        if not name:
            continue
        index.setdefault(name, []).append({
            "fid": f.get("fid"),
            "file_name": f.get("file_name", ""),
            "path": f.get("path", ""),
            "size": f.get("size", 0),
            "dir": f.get("dir", False),
        })
    _DIR_CACHE[folder_path] = (now, index)
    log_print(f"网盘文件名兜底：已索引 {folder_path} 共 {len(files)} 条"
              f"（{len(index)} 个去重名）", "INFO")
    return index


def clear_cache():
    """清空目录索引缓存（转存新文件后可调用，确保下次列到最新）。"""
    _DIR_CACHE.clear()


async def find_reusable_by_name(url, password=""):
    """方案B兜底主入口。

    :return: 命中返回 {"share_url","title","size","matched_files"}，未命中 None。
    """
    if not is_reuse_by_filename():
        return None

    from adapters.quark import QuarkPanFileManager
    cfg = load_config()
    cookie = cfg["quark"].get("cookie", "")
    if not cookie:
        return None

    manager = QuarkPanFileManager(cookie=cookie)

    # ① 解析分享链接的顶层资源名（不转存）
    try:
        pwd_id = manager.get_pwd_id(url)
        stoken = await manager.get_stoken(pwd_id, password)
        if not stoken:
            log_print("文件名兜底：获取 stoken 失败，跳过", "INFO")
            return None
        is_owner, data_list = await manager.get_detail(pwd_id, stoken)
        if not data_list:
            log_print("文件名兜底：分享内容为空，跳过", "INFO")
            return None
        target_names = [normalize_name(x["file_name"]) for x in data_list]
        target_names = [n for n in target_names if n]
    except Exception as e:
        log_print(f"文件名兜底：解析分享链接异常: {e}", "INFO")
        return None

    # ② 列网盘目录，按名字匹配（要求全部顶层条目都找到）
    folder_path = cfg["quark"].get("yinliu_subdir", "自动转存")
    drive_index = _list_drive_files("/" + folder_path.strip("/"))
    if not drive_index:
        return None

    matched = []
    for tn in target_names:
        cands = drive_index.get(tn, [])
        if not cands:
            log_print(f"文件名兜底：未找到同名文件「{tn[:40]}」，放弃复用", "INFO")
            return None
        # 优先选带 (n) 后缀的（说明是转存副本，而非原始被分享文件）；
        # 其次选体积最大的（信息最全）。
        cands_sorted = sorted(cands, key=lambda c: (bool(_SUFFIX_RE.search(c["file_name"])), c.get("size", 0)), reverse=True)
        matched.append(cands_sorted[0])

    log_print(f"文件名兜底：命中 {len(matched)} 个已转存文件，复用 fid 重新生成分享链接", "SUCCESS")
    for m in matched:
        log_print(f"  - {m['file_name']} | fid={m['fid']}", "INFO")

    # ③ 用这些 fid 现场生成分享链接（用第一个 fid 作为分享根）
    try:
        share_fid_list = [m["fid"] for m in matched]
        # share_run 第一个参数必须是 fid 列表（与主流程一致）
        sr = await manager.share_run(share_fid_list, folder_id=get_web_folder_fid(),
                                     url_type=1, expired_type=1,
                                     password="", traverse_depth=0)
        result = {
            "share_url": sr.get("share_url", ""),
            "title": sr.get("title") or matched[0]["file_name"],
            "size": sr.get("size", ""),
            "matched_files": share_fid_list,
        }
        if not result["share_url"]:
            log_print("文件名兜底：重新生成分享链接为空，放弃", "WARNING")
            return None
        return result
    except Exception as e:
        log_print(f"文件名兜底：重新生成分享链接失败: {e}", "WARNING")
        return None
