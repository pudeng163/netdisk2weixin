"""网盘拉新统一 Web 管理界面。

在原夸克 web_app.py 基础上扩展：所有接口增加 platform 参数，
路由到对应适配器（baidu / quark）。
"""
import os
import json
import secrets
import threading
import time
import re
from collections import deque
from datetime import datetime

import httpx
from flask import Flask, render_template, request, jsonify, session

from core.config import _load_env
# web 模块在 main.py 里比 load_config() 先导入，这里显式读 .env，
# 否则 WEB_SECRET_KEY 要等首次配置加载后才可见，重启后 session 仍会失效
_load_env()

app = Flask(__name__, template_folder="templates", static_folder="static")
# 批量模式密码校验后会在 session 里打标记，用于区分"已授权的批量转存"。
# 必须固定密钥：若每次启动随机生成，代码热更新/重启后旧 cookie 全部失效，
# 批量分享会莫名返回 401「未能生成分享链接」。
app.secret_key = os.environ.get("WEB_SECRET_KEY") or secrets.token_hex(32)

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


# =====================================================================
# 单 IP 转存限流：正常页面每 5 分钟最多 2 个、每天最多 10 个链接；
# 批量模式（输对密码）不受限。
# =====================================================================
TRANSFER_WINDOW_SEC = 300
TRANSFER_MAX_PER_MIN = 2
DAILY_MAX_LINKS = 10
_transfer_lock = threading.Lock()
_transfer_times = {}  # ip -> deque(monotonic timestamps)
_daily_counts = {}    # (ip, "YYYY-MM-DD") -> 当天已转存链接数
_daily_date = None    # 当前统计日期，跨天清零


def _client_ip():
    # 直连部署，取远端 IP。不读 X-Forwarded-For：该头可被客户端伪造，绕过限流。
    return request.remote_addr or "unknown"


def _acquire_transfer_slot(ip):
    """滑动窗口 + 每日上限限流，返回 (是否允许, 还需等待秒数, 拒绝原因)。"""
    global _daily_date
    now = time.monotonic()
    today = datetime.now().strftime("%Y-%m-%d")
    with _transfer_lock:
        # 跨天清零；顺带清理长期不再访问的 IP，避免字典无限增长
        if _daily_date != today:
            _daily_counts.clear()
            _daily_date = today
        if len(_transfer_times) > 1000:
            expired = [k for k, v in _transfer_times.items()
                       if not v or now - v[-1] > TRANSFER_WINDOW_SEC]
            for k in expired:
                del _transfer_times[k]

        times = _transfer_times.setdefault(ip, deque())
        while times and now - times[0] >= TRANSFER_WINDOW_SEC:
            times.popleft()
        if len(times) >= TRANSFER_MAX_PER_MIN:
            retry = max(1, int(TRANSFER_WINDOW_SEC - (now - times[0])))
            return False, retry, f"每5分钟只允许{TRANSFER_MAX_PER_MIN}个，超过请联系kds3566"

        used = _daily_counts.get((ip, today), 0)
        if used >= DAILY_MAX_LINKS:
            return False, 0, f"每天最多获取{DAILY_MAX_LINKS}个链接，超过请联系kds3566"

        times.append(now)
        _daily_counts[(ip, today)] = used + 1
        return True, 0, ""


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
                folder_fid_override=None, yinliu_files_override=None,
                extra_fid=None, notify=None):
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
        # web 转存专用：目标文件夹覆盖（仅 quark 支持）
        if folder_fid_override is not None and "folder_fid_override" in params:
            kwargs["folder_fid_override"] = folder_fid_override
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


@app.route("/manager")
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

@app.route("/")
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
    # 标记本次会话已通过批量密码校验，批量转存据此跳过单 IP 限流
    session["batch_ok"] = True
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


def _push_get_resource_notice(shares, cloud):
    """Web 转存成功后统一推送企微 + 飞书群机器人（失败不影响转存结果）。

    适配器内 notify=False，推送收口到这里：在组装好分享链接、保存历史之后、
    JSON 返回之前执行，避免企微早于页面显示收到链接。
    """
    try:
        from core.post_share import send_messages
        result = send_messages(load_full_config(), shares, kw=None, platform=cloud)
        log_run(f"推送通知({cloud}): {result}")
    except Exception as e:
        log_run(f"推送通知异常({cloud}): {e}", "ERROR")


@app.route("/api/get-resource", methods=["POST"])
def api_get_resource():
    """点击"获取资源"：转存单条资源（百度/夸克/迅雷）到自己的网盘，返回分享链接。"""
    try:
        data = request.get_json(silent=True) or {}
        url = (data.get("url") or "").strip()
        note = (data.get("note") or "").strip()
        if "pan.baidu.com" in url:
            cloud, cloud_name = "baidu", "百度"
        elif "pan.quark.cn" in url:
            cloud, cloud_name = "quark", "夸克"
        elif "pan.xunlei.com" in url:
            cloud, cloud_name = "xunlei", "迅雷"
        else:
            return jsonify({"success": False,
                            "message": "仅支持百度（pan.baidu.com）、夸克（pan.quark.cn）或迅雷（pan.xunlei.com）网盘链接"}), 400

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

        # 单 IP 限流：正常页面每 5 分钟最多转存 2 个、每天最多 10 个链接；
        # 批量分享（密码已校验）不受限。缓存回显不算转存，放在幂等判断之后。
        if data.get("batch") and not session.get("batch_ok"):
            return jsonify({"success": False, "code": 401,
                            "message": "批量授权已失效，请退出批量模式后重新输入密码"}), 401
        if not (data.get("batch") and session.get("batch_ok")):
            allowed, retry, reason = _acquire_transfer_slot(_client_ip())
            if not allowed:
                return jsonify({"success": False, "code": 429,
                                "message": reason,
                                "retry_after": retry}), 429

        # 单条转存：分别走 baidu / quark / xunlei 适配器
        item = {"url": url, "note": note or url}
        log_run(f"获取资源({cloud_name}): {item['note'][:50]} | {url}")

        if cloud == "baidu":
            result = run_adapter("baidu", count=1, kw=None, include=[],
                                 exclude=[], preview_only=False,
                                 selected_items=[item], notify=False)
        elif cloud == "xunlei":
            # 迅雷适配器自带转存+建分享；web 路径统一写飞书表格，关闭内部推送
            result = run_adapter("xunlei", count=1, kw=None, include=[],
                                 exclude=[], preview_only=False,
                                 selected_items=[item], notify=False)
        else:
            # 关闭 PanSou 预检：搜索结果本身已标注有效，且 check_links 常误判
            # 真失效的链接会让转存步骤自然报错，无需前置拦截
            # 适配器只做转存 + 建分享，推送统一收口到 Web 层（返回链接前）
            result = run_adapter("quark", count=1, kw=None, include=[],
                                 exclude=[], preview_only=False,
                                 selected_items=[item], check_links=False,
                                 folder_fid_override=get_web_folder_fid(),
                                 notify=False,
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
            share_url = s.get("share_url") or ""
            # 迅雷提取码单独返回，拼进链接方便直接复制转发
            pass_code = (s.get("pass_code") or s.get("passcode") or "").strip()
            if pass_code and "pwd=" not in share_url:
                share_url += ("&" if "?" in share_url else "?") + "pwd=" + pass_code
            rec = {
                "title": s.get("title") or s.get("note") or note,
                "share_url": share_url,
                "original_url": s.get("original_url") or url,
                "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            }
            out.append(rec)

        # 写入历史（最近 200 条）
        hist = _load_get_history()
        hist = out + hist
        _save_get_history(hist[:200])

        # 转存成功后由 Web 层统一推送企微 + 飞书群机器人并写飞书表格
        # （baidu/xunlei/quark 适配器均已关闭内部推送，避免重复；重名由 bitable 侧去重）
        _push_get_resource_notice(shares, cloud)
        _write_get_resource_to_feishu(shares, cloud)

        return jsonify({"success": True, "shares": out,
                        "message": f"已转存 {len(out)} 个到我的{cloud_name}网盘"})
    except Exception as e:
        log_run(f"获取资源异常: {e}", "ERROR")
        return jsonify({"success": False, "message": str(e)}), 500


@app.route("/api/get-history", methods=["GET"])
def api_get_history():
    """列出最近 15 条"我的分享"历史（本地仍保留更多记录用于重复转存回显）。"""
    return jsonify({"success": True, "history": _load_get_history()[:15]})


def start_web(port=5003):
    ensure_dirs()
    print("=" * 60)
    print("网盘拉新 Web 管理界面（百度 + 夸克）")
    print(f"访问地址: http://localhost:{port}")
    print("=" * 60)
    app.run(host="0.0.0.0", port=port, debug=True)


if __name__ == "__main__":
    start_web()