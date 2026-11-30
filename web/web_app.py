"""网盘拉新统一 Web 管理界面。

在原夸克 web_app.py 基础上扩展：所有接口增加 platform 参数，
路由到对应适配器（baidu / quark）。
"""
import os
import json
import threading
import time
import re
from datetime import datetime

import httpx
from flask import Flask, render_template, request, jsonify

app = Flask(__name__, template_folder="templates", static_folder="static")

CONFIG_FILE = os.path.join("data", "web_config.json")
LOG_FILE = os.path.join("data", "logs", "web_run.log")
PREVIEW_CACHE_FILE = os.path.join("data", "preview_cache.json")
# 一键获取资源：转存结果历史（供页面展示"我的分享"）
GET_RESOURCE_HISTORY = os.path.join("data", "get_resource_history.json")
# 正在处理的任务状态（内存），key=task_id
TASK_STATUS = {}
TASK_LOCK = threading.Lock()

from adapters import ADAPTERS
from core.config import (get_pansou_api_url, get_pansou_health_url,
                         get_web_folder_fid, get_web_share_with_fid,
                         get_web_batch_password, get_yinliu_files,
                         load_config as load_full_config)
from core import pansou_launcher, pansou_check


def ensure_dirs():
    os.makedirs("data", exist_ok=True)
    os.makedirs("data/logs", exist_ok=True)
    os.makedirs("templates", exist_ok=True)
    os.makedirs("static", exist_ok=True)


def log_run(message, level="INFO"):
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{timestamp}] [{level}] {message}\n"
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line)
    except Exception:
        pass
    print(line.strip())


def load_config():
    try:
        if os.path.exists(CONFIG_FILE):
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
    except Exception as e:
        log_run(f"加载配置失败: {e}", "ERROR")
    return {"kw": "1", "include": [], "exclude": ["可搜索"],
            "count": 5, "platform": "quark"}


def save_config(config):
    try:
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(config, f, ensure_ascii=False, indent=2)
        return True
    except Exception as e:
        log_run(f"保存配置失败: {e}", "ERROR")
        return False


def save_preview_cache(items, config):
    try:
        with open(PREVIEW_CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump({"items": items, "config": config}, f,
                      ensure_ascii=False, indent=2)
        return True
    except Exception as e:
        log_run(f"保存预览缓存失败: {e}", "ERROR")
        return False


def load_preview_cache():
    try:
        if os.path.exists(PREVIEW_CACHE_FILE):
            with open(PREVIEW_CACHE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
    except Exception as e:
        log_run(f"加载预览缓存失败: {e}", "ERROR")
    return None


def clear_preview_cache():
    try:
        if os.path.exists(PREVIEW_CACHE_FILE):
            os.remove(PREVIEW_CACHE_FILE)
    except Exception:
        pass


def run_adapter(platform, kw, include, exclude, count, preview_only=False,
                selected_items=None, check_links=None,
                folder_fid_override=None, skip_feishu=False, skip_bitable=False,
                yinliu_files_override=None, extra_fid=None, notify=None):
    """在线程中运行适配器，返回结果 dict。"""
    if platform not in ADAPTERS:
        return {"code": 400, "message": f"未知平台: {platform}"}
    try:
        import inspect
        params = inspect.signature(ADAPTERS[platform]).parameters
        kwargs = dict(count=count, kw=kw, include=include,
                      exclude=exclude, preview_only=preview_only,
                      selected_items=selected_items)
        # 只有支持 check_links 的适配器（quark/xunlei）才透传
        if check_links is not None and "check_links" in params:
            kwargs["check_links"] = check_links
        # web 转存专用：目标文件夹覆盖 + 关闭飞书（仅 quark 支持）
        if folder_fid_override is not None and "folder_fid_override" in params:
            kwargs["folder_fid_override"] = folder_fid_override
        if skip_feishu and "skip_feishu" in params:
            kwargs["skip_feishu"] = True
        if skip_bitable and "skip_bitable" in params:
            kwargs["skip_bitable"] = True
        # web 转存专用：覆盖引流文件列表（如只上传 PDF，跳过视频）
        if yinliu_files_override is not None and "yinliu_files_override" in params:
            kwargs["yinliu_files_override"] = yinliu_files_override
        # web 转存专用：附带 fid 一起打包进分享链接（仅 quark 支持）
        if extra_fid and "extra_fid" in params:
            kwargs["extra_fid"] = extra_fid
        # web 转存不走定时任务的通知通道（baidu 适配器支持 notify 开关）
        if notify is not None and "notify" in params:
            kwargs["notify"] = notify
        return ADAPTERS[platform](**kwargs)
    except Exception as e:
        log_run(f"任务执行失败: {e}", "ERROR")
        return {"code": 500, "message": str(e)}


def _web_yinliu_pdf_only():
    """web 转存专用：只保留引流 PDF，过滤掉视频等其它引流文件。

    视频经 kuake CLI 处理约 15 秒，明显拖慢出分享链接。解析失败时返回空列表，
    宁可不传引流文件也绝不回退到上传视频。
    """
    try:
        files = get_yinliu_files(load_full_config())
        return [p for p in files if os.path.splitext(p)[1].lower() == ".pdf"]
    except Exception as e:
        log_run(f"解析引流 PDF 失败: {e}", "ERROR")
        return []


@app.route("/")
def index():
    config = load_config()
    return render_template("index.html", config=config,
                           platforms=list(ADAPTERS))


@app.route("/api/config", methods=["GET"])
def get_config():
    return jsonify({"success": True, "config": load_config(),
                    "platforms": list(ADAPTERS)})


@app.route("/api/config", methods=["POST"])
def update_config():
    try:
        data = request.get_json()
        config = {
            "kw": data.get("kw", "1"),
            "include": data.get("include", []),
            "exclude": data.get("exclude", []),
            "count": data.get("count", 5),
            "platform": data.get("platform", "quark"),
        }
        if data.get("permanent"):
            save_config(config)
            return jsonify({"success": True, "message": "配置已永久保存"})
        return jsonify({"success": True, "message": "临时配置已生效"})
    except Exception as e:
        return jsonify({"success": False, "message": str(e)}), 500


@app.route("/api/preview", methods=["POST"])
def preview_task():
    try:
        data = request.get_json()
        platform = data.get("platform", "quark")
        kw = data.get("kw")
        include = data.get("include", [])
        exclude = data.get("exclude", [])
        count = data.get("count", 5)
        if isinstance(include, str):
            include = [x.strip() for x in include.split(",") if x.strip()]
        if isinstance(exclude, str):
            exclude = [x.strip() for x in exclude.split(",") if x.strip()]

        # 百度无预览机制，直接执行
        if platform == "baidu":
            return jsonify({"success": False,
                            "message": "百度网盘暂不支持预览，请直接运行"}), 400

        log_run(f"开始预览任务: platform={platform}, kw={kw}, count={count}")
        result = run_adapter(platform, kw, include, exclude, count,
                             preview_only=True)
        if result.get("code") == 200 and result.get("items"):
            save_preview_cache(result.get("items"),
                               {"kw": kw, "include": include,
                                "exclude": exclude, "count": count,
                                "platform": platform})
        return jsonify(result)
    except Exception as e:
        return jsonify({"success": False, "message": str(e)}), 500


@app.route("/api/confirm", methods=["POST"])
def confirm_task():
    try:
        data = load_preview_cache()
        if not data or not data.get("items"):
            return jsonify({"success": False,
                            "message": "没有可用的预览数据，请先预览"}), 400
        items = data.get("items")
        config = data.get("config", {})
        cached_platform = config.get("platform", "quark")
        count = config.get("count", len(items))

        # 预览返回的就是完整资源对象（夸克），百度不支持确认流程
        def run_in_thread():
            result = run_adapter(cached_platform, config.get("kw"),
                                 config.get("include", []),
                                 config.get("exclude", []),
                                 count, selected_items=items)
            clear_preview_cache()
            log_run(f"确认任务完成: {result.get('message')}")

        t = threading.Thread(target=run_in_thread)
        t.start()
        return jsonify({"success": True,
                        "message": f"任务已启动（{cached_platform}），"
                                   f"使用预览资源 {len(items)} 个"})
    except Exception as e:
        return jsonify({"success": False, "message": str(e)}), 500


@app.route("/api/run", methods=["POST"])
def run_task():
    try:
        data = request.get_json()
        platform = data.get("platform", "quark")
        kw = data.get("kw", "1")
        include = data.get("include", [])
        exclude = data.get("exclude", [])
        count = data.get("count", 5)
        permanent = data.get("permanent", False)
        if isinstance(include, str):
            include = [x.strip() for x in include.split(",") if x.strip()]
        if isinstance(exclude, str):
            exclude = [x.strip() for x in exclude.split(",") if x.strip()]

        if permanent:
            save_config({"kw": kw, "include": include, "exclude": exclude,
                         "count": count, "platform": platform})

        def run_in_thread():
            result = run_adapter(platform, kw, include, exclude, count)
            log_run(f"任务完成: {result.get('message')}")

        t = threading.Thread(target=run_in_thread)
        t.start()
        return jsonify({"success": True,
                        "message": f"任务已启动（{platform}），数量: {count}",
                        "config": {"kw": kw, "include": include,
                                   "exclude": exclude, "count": count,
                                   "platform": platform}})
    except Exception as e:
        return jsonify({"success": False, "message": str(e)}), 500


@app.route("/api/logs", methods=["GET"])
def get_logs():
    try:
        if os.path.exists(LOG_FILE):
            with open(LOG_FILE, "r", encoding="utf-8") as f:
                lines = f.readlines()[-100:]
            return jsonify({"success": True, "logs": "".join(lines)})
        return jsonify({"success": True, "logs": "暂无日志"})
    except Exception as e:
        return jsonify({"success": False, "message": str(e)}), 500


# =====================================================================
# 一键获取资源（aliso.vip 风格搜索页）
# 搜索走 PanSou；点"获取资源"走 quark.run(selected_items) 转存到自己的网盘
# =====================================================================

@app.route("/search")
def search_page():
    """aliso.vip 风格的网盘搜索页。"""
    return render_template("search.html",
                           batch_enabled=bool(get_web_batch_password()))


@app.route("/api/batch/unlock", methods=["POST"])
def api_batch_unlock():
    """校验批量模式密码：密码只存在服务端 .env，不下发到前端页面。"""
    expected = get_web_batch_password()
    if not expected:
        return jsonify({"success": False, "message": "批量模式未启用"}), 403
    data = request.get_json(silent=True) or {}
    if (data.get("password") or "") != expected:
        return jsonify({"success": False, "message": "密码错误，请重试"}), 401
    return jsonify({"success": True})


def _ensure_pansou():
    """确保 PanSou 服务在线，返回 (ok, message)。"""
    try:
        ok, count, _ = pansou_launcher.probe_health()
        if ok and count > 0:
            return True, f"就绪（{count} 插件）"
        r = pansou_launcher.start(wait=90)
        if r.get("ok"):
            ok2, count2, _ = pansou_launcher.probe_health()
            return True, f"已启动（{count2} 插件）"
        return False, r.get("message", "启动失败")
    except Exception as e:
        return False, str(e)


@app.route("/api/search", methods=["GET", "POST"])
def api_search():
    """调 PanSou 搜索，返回按平台分组的资源列表。"""
    try:
        if request.method == "POST":
            data = request.get_json(silent=True) or {}
            kw = (data.get("q") or data.get("kw") or "").strip()
            cloud = (data.get("cloud") or "baidu").strip()
        else:
            kw = (request.args.get("q") or request.args.get("kw") or "").strip()
            cloud = (request.args.get("cloud") or "baidu").strip()
        if not kw:
            return jsonify({"success": False, "message": "请输入搜索关键词"}), 400

        ok, msg = _ensure_pansou()
        if not ok:
            return jsonify({"success": False, "message": f"搜索服务不可用：{msg}"}), 503

        params = {"kw": kw}
        if cloud and cloud != "all":
            params["cloud_types"] = cloud
        resp = httpx.get(get_pansou_api_url(), params=params, timeout=120)
        j = resp.json()
        merged = (j.get("data") or {}).get("merged_by_type") or {}
        total = (j.get("data") or {}).get("total", 0)

        # 平台中文名映射
        platform_names = {
            "quark": "夸克", "baidu": "百度", "xunlei": "迅雷", "aliyun": "阿里",
            "uc": "UC", "115": "115", "123": "123", "tianyi": "天翼",
            "mobile": "移动", "pikpak": "PikPak", "magnet": "磁力",
        }
        results = []
        seen = set()
        for ct, arr in merged.items():
            for x in arr or []:
                url = (x.get("url") or "").strip()
                if not url or url in seen:
                    continue
                seen.add(url)
                note = re.sub(r"https?://\S+", " ", x.get("note") or "")
                note = re.sub(r"\s+", " ", note).strip() or url
                results.append({
                    "note": note,
                    "url": url,
                    "cloud": ct,
                    "cloud_name": platform_names.get(ct, ct),
                    "date": x.get("date") or x.get("updated_at") or "",
                })
        return jsonify({"success": True, "kw": kw, "total": total,
                        "count": len(results), "results": results})
    except Exception as e:
        log_run(f"搜索异常: {e}", "ERROR")
        return jsonify({"success": False, "message": str(e)}), 500


@app.route("/api/check-links", methods=["POST"])
def api_check_links():
    """批量检测搜索结果的原链接有效性（基于 PanSou /api/check/links）。

    请求体: {"items": [{"url": ..., "cloud": ...}, ...]}
    返回:   {"success": True, "results": {url: {"state": ..., "summary": ...}}}
    state 取值为 ok / bad / uncertain；未判定(uncertain)按放行处理。
    """
    try:
        data = request.get_json(silent=True) or {}
        items = data.get("items") or []
        # 按网盘类型分组，分别调用以支持不同 disk_type 的检测
        groups = {}
        for it in items:
            url = (it.get("url") or "").strip()
            if not url:
                continue
            cloud = (it.get("cloud") or "quark").strip() or "quark"
            groups.setdefault(cloud, []).append(url)

        results = {}
        for cloud, urls in groups.items():
            states = pansou_check.check_links(urls, disk_type=cloud)
            for url, (state, summary) in states.items():
                results[url] = {"state": state, "summary": summary}
        return jsonify({"success": True, "results": results})
    except Exception as e:
        log_run(f"链接检测异常: {e}", "ERROR")
        return jsonify({"success": False, "message": str(e)}), 500


def _load_get_history():
    try:
        if os.path.exists(GET_RESOURCE_HISTORY):
            with open(GET_RESOURCE_HISTORY, "r", encoding="utf-8") as f:
                return json.load(f)
    except Exception:
        pass
    return []


def _save_get_history(records):
    try:
        with open(GET_RESOURCE_HISTORY, "w", encoding="utf-8") as f:
            json.dump(records, f, ensure_ascii=False, indent=2)
    except Exception as e:
        log_run(f"保存获取历史失败: {e}", "ERROR")


def _write_get_resource_to_feishu(shares, cloud):
    """把转存成功的分享链接写入飞书多维表格（失败不影响转存结果）。"""
    try:
        from core.post_share import write_feishu_bitable
        result = write_feishu_bitable(load_full_config(), shares, platform=cloud)
        log_run(f"飞书表格写入({cloud}): {result}")
    except Exception as e:
        log_run(f"飞书表格写入异常({cloud}): {e}", "ERROR")


@app.route("/api/get-resource", methods=["POST"])
def api_get_resource():
    """点击"获取资源"：转存单条资源（百度/夸克）到自己的网盘，返回分享链接。"""
    try:
        data = request.get_json(silent=True) or {}
        url = (data.get("url") or "").strip()
        note = (data.get("note") or "").strip()
        if "pan.baidu.com" in url:
            cloud, cloud_name = "baidu", "百度"
        elif "pan.quark.cn" in url:
            cloud, cloud_name = "quark", "夸克"
        else:
            return jsonify({"success": False,
                            "message": "仅支持百度（pan.baidu.com）或夸克（pan.quark.cn）网盘链接"}), 400

        # 幂等：若该资源此前已成功转存过，直接回显已有链接，不重复转存/推送
        # （否则适配器会按"已推送"过滤掉，导致 share_results 为空、误报成功文案）
        hist = _load_get_history()
        cached = [h for h in hist if (h.get("original_url") or "").strip() == url
                  and h.get("share_url")]
        if cached:
            out = [{
                "title": h.get("title") or note,
                "share_url": h.get("share_url"),
                "original_url": h.get("original_url") or url,
                "time": h.get("time", ""),
            } for h in cached]
            _write_get_resource_to_feishu(out, cloud)
            return jsonify({"success": True, "shares": out, "cached": True,
                            "message": "该资源此前已转存，为你显示已有分享链接"})

        # 单条转存：百度走 baidu 适配器，夸克走 quark 适配器
        item = {"url": url, "note": note or url}
        log_run(f"获取资源({cloud_name}): {item['note'][:50]} | {url}")

        if cloud == "baidu":
            result = run_adapter("baidu", count=1, kw=None, include=[],
                                 exclude=[], preview_only=False,
                                 selected_items=[item], notify=False)
        else:
            # 关闭 PanSou 预检：搜索结果本身已标注有效，且 check_links 常误判
            # 真失效的链接会让转存步骤自然报错，无需前置拦截
            result = run_adapter("quark", count=1, kw=None, include=[],
                                 exclude=[], preview_only=False,
                                 selected_items=[item], check_links=False,
                                 folder_fid_override=get_web_folder_fid(),
                                 skip_feishu=True, skip_bitable=True,
                                 yinliu_files_override=_web_yinliu_pdf_only(),
                                 extra_fid=get_web_share_with_fid())
        shares = [r for r in (result.get("share_results") or [])
                  if isinstance(r, dict) and r.get("share_url")]
        if not shares:
            code = result.get("code", 200)
            # code=200 说明转存流程本身跑完但没生成链接（多为重复提交/已失效），
            # 不能用适配器的成功文案当错误显示
            if code == 200:
                msg = "转存完成但未生成分享链接，资源可能已被转存过或已失效，请换一条重试"
            else:
                msg = result.get("message") or "转存失败"
            return jsonify({"success": False, "message": msg, "code": code,
                            "dead_count": result.get("dead_count", 0)}), 200

        out = []
        for s in shares:
            rec = {
                "title": s.get("title") or note,
                "share_url": s.get("share_url"),
                "original_url": s.get("original_url") or url,
                "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            }
            out.append(rec)

        # 写入历史（最近 200 条）
        hist = _load_get_history()
        hist = out + hist
        _save_get_history(hist[:200])

        # 转存成功后同步写入飞书多维表格（baidu 适配器 notify=False 不写表，
        # quark 适配器自带写入；此处统一兜底，重名由 bitable 侧去重）
        _write_get_resource_to_feishu(shares, cloud)

        return jsonify({"success": True, "shares": out,
                        "message": f"已转存 {len(out)} 个到我的{cloud_name}网盘"})
    except Exception as e:
        log_run(f"获取资源异常: {e}", "ERROR")
        return jsonify({"success": False, "message": str(e)}), 500


@app.route("/api/get-history", methods=["GET"])
def api_get_history():
    """列出最近"我的分享"历史。"""
    return jsonify({"success": True, "history": _load_get_history()})


def start_web(port=5003):
    ensure_dirs()
    print("=" * 60)
    print("网盘拉新 Web 管理界面（百度 + 夸克）")
    print(f"访问地址: http://localhost:{port}")
    print("=" * 60)
    app.run(host="0.0.0.0", port=port, debug=True)


if __name__ == "__main__":
    start_web()