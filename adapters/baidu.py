"""百度网盘适配器。

迁移自 fresh_baidu2weixin.py，实现统一适配器接口 run()。
纯 requests 实现，无浏览器依赖。
"""
import re
import json
import time
import random
import string

import requests

from core import cache
from core.config import load_config, resolve_path
from core.logger import log_print
from core.post_share import send_messages, write_feishu_bitable

BASE_URL = "https://pan.baidu.com"
HEADERS = {
    "Host": "pan.baidu.com",
    "Connection": "keep-alive",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document",
    "Accept": ("text/html,application/xhtml+xml,application/xml;q=0.9,"
               "image/webp,image/apng,*/*;q=0.8,"
               "application/signed-exchange;v=b3;q=0.9"),
    "Sec-Fetch-Site": "same-site",
    "Sec-Fetch-Mode": "navigate",
    "Referer": "https://pan.baidu.com",
    "Accept-Encoding": "gzip, deflate, br",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8,en-US;q=0.7,en-GB;q=0.6,ru;q=0.5",
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) "
                   "Chrome/114.0.0.0 Safari/537.36"),
}
EXP_MAP = {"1天": 1, "7天": 7, "30天": 30, "永久": 0}
ERROR_CODES = {
    -1: "链接错误，链接失效或缺少提取码",
    -4: "转存失败，无效登录。请退出账号在其他地方的登录",
    -6: "转存失败，请用浏览器无痕模式获取 Cookie 后再试",
    -7: "转存失败，转存文件夹名有非法字符",
    -8: "转存失败，目录中已有同名文件或文件夹存在",
    -9: "链接错误，提取码错误",
    -10: "转存失败，容量不足",
    -12: "链接错误，提取码错误",
    -62: "转存失败，链接访问次数过多",
    0: "转存成功",
    2: "转存失败，目标目录不存在",
    4: "转存失败，目录中存在同名文件",
    12: "转存失败，转存文件数超过限制",
    20: "转存失败，容量不足",
    105: "链接错误，所访问的页面不存在",
    404: "转存失败，秒传无效",
}

SHARE_ID_REGEX = re.compile(r'"shareid":(\d+?),"')
USER_ID_REGEX = re.compile(r'"share_uk":"(\d+?)","')
FS_ID_REGEX = re.compile(r'"fs_id":(\d+?),"')
SERVER_FILENAME_REGEX = re.compile(r'"server_filename":"(.+?)","')
ISDIR_REGEX = re.compile(r'"isdir":(\d+?),"')


class Network:
    def __init__(self):
        self.s = requests.Session()
        self.headers = HEADERS.copy()
        self.bdstoken = ""
        requests.packages.urllib3.disable_warnings()

    def get_bdstoken(self):
        url = f"{BASE_URL}/api/gettemplatevariable"
        params = {
            "clienttype": "0",
            "app_id": "38824127",
            "web": "1",
            "fields": '["bdstoken","token","uk","isdocuser","servertime"]',
        }
        r = self.s.get(url=url, params=params, headers=self.headers, timeout=10,
                       allow_redirects=False, verify=False)
        if r.json()["errno"] != 0:
            return r.json()["errno"]
        return r.json()["result"]["bdstoken"]

    def get_dir_list(self, folder_name):
        url = f"{BASE_URL}/api/list"
        params = {
            "order": "time", "desc": "1", "showempty": "0", "web": "1",
            "page": "1", "num": "1000", "dir": folder_name, "bdstoken": self.bdstoken,
        }
        r = self.s.get(url=url, params=params, headers=self.headers, timeout=15,
                       allow_redirects=False, verify=False)
        if r.json()["errno"] != 0:
            return r.json()["errno"]
        return r.json()["list"]

    def create_dir(self, folder_name):
        url = f"{BASE_URL}/api/create"
        params = {"a": "commit", "bdstoken": self.bdstoken}
        data = {"path": folder_name, "isdir": "1", "block_list": "[]"}
        r = self.s.post(url=url, params=params, headers=self.headers, data=data,
                        timeout=15, allow_redirects=False, verify=False)
        return r.json()["errno"]

    def verify_pass_code(self, link_url, pass_code):
        url = f"{BASE_URL}/share/verify"
        # 旧代码写死 link_url[25:48]，只适用于 /s/1 开头、恰好 23 位的老式短链。
        # 带 "-" 的新短链（如 /s/13smUAr-NQ4gmyxubqbQSdQ）会被截断，导致 surl 无效。
        # 改为从 /s/ 之后取到结尾或查询参数之前。
        m = re.search(r"/s/([^?&\s]+)", link_url)
        surl = m.group(1) if m else link_url[25:48]
        # 百度短链 /s/1XXXXXXXX 里的 "1" 是版本前缀，surl 参数要去掉它。
        # 老代码 link_url[25:48] 恰好从 "1" 之后开始截，等价于去掉前缀，
        # 但它按固定长度截，遇到带 "-" 的短链就会截错。
        if surl.startswith("1"):
            surl = surl[1:]
        params = {
            "surl": surl, "bdstoken": self.bdstoken,
            "t": str(int(round(time.time() * 1000))),
            "channel": "chunlei", "web": "1", "clienttype": "0",
        }
        data = {"pwd": pass_code, "vcode": "", "vcode_str": ""}
        r = self.s.post(url=url, params=params, headers=self.headers, data=data,
                        timeout=10, allow_redirects=False, verify=False)
        if r.json()["errno"] != 0:
            return r.json()["errno"]
        return r.json()["randsk"]

    def get_transfer_params(self, url):
        r = self.s.get(url=url, headers=self.headers, timeout=15, verify=False)
        return r.content.decode("utf-8")

    def list_share_dir(self, shareid, uk, dir_path):
        """分页列出分享目录内的条目（借鉴 baidupan-transfer：/share/list 每页上限 100）。

        返回 (errno, items)；items 里的 fs_id / server_filename / isdir / path
        可用于递归统计与分批转存。目录不存在时 errno 非 0。
        """
        url = f"{BASE_URL}/share/list"
        items = []
        page = 1
        while page <= 100:
            params = {
                "shareid": shareid, "uk": uk, "dir": dir_path,
                "page": page, "num": 100, "order": "name", "desc": "0",
                "showempty": "0", "web": "1", "app_id": "250528",
                "channel": "chunlei", "clienttype": "0",
                "bdstoken": self.bdstoken,
                "t": str(int(round(time.time() * 1000))),
            }
            try:
                r = self.s.get(url=url, params=params, headers=self.headers,
                               timeout=20, allow_redirects=False, verify=False)
                j = r.json()
            except Exception as e:
                return -1, items
            errno = j.get("errno", -1)
            if errno != 0:
                return errno, items
            arr = j.get("list") or []
            items.extend(arr)
            if len(arr) < 100:
                break
            page += 1
        return 0, items

    def transfer_file(self, params_list, folder_name):
        url = f"{BASE_URL}/share/transfer"
        params = {
            "shareid": params_list[0], "from": params_list[1],
            "bdstoken": self.bdstoken, "channel": "chunlei", "web": "1",
            "clienttype": "0",
        }
        data = {"fsidlist": f"[{','.join(params_list[2])}]", "path": f"/{folder_name}"}
        r = self.s.post(url=url, params=params, headers=self.headers, data=data,
                        timeout=30, allow_redirects=False, verify=False)
        return r.json()["errno"]

    def create_share(self, fs_id, expiry, password):
        url = f"{BASE_URL}/share/set"
        params = {
            "channel": "chunlei", "bdstoken": self.bdstoken,
            "clienttype": "0", "app_id": "250528", "web": "1",
        }
        data = {
            "period": expiry, "pwd": password, "eflag_disable": "true",
            "channel_list": "[]", "schannel": "4", "fid_list": f"[{fs_id}]",
        }
        r = self.s.post(url=url, params=params, headers=self.headers, data=data,
                        timeout=15, allow_redirects=False, verify=False)
        if r.json()["errno"] != 0:
            return r.json()["errno"]
        return r.json()["link"]


def normalize_link(url_code):
    normalized = url_code.replace("share/init?surl=", "s/1")
    normalized = re.sub(r"[?&]pwd=", " ", normalized)
    normalized = re.sub(r"提取码*[：:]", " ", normalized)
    normalized = re.sub(r"^.*?(https?://)", "https://", normalized)
    normalized = re.sub(r"\s+", " ", normalized)
    return normalized


def parse_url_and_code(url_code):
    parts = url_code.strip().split(" ")
    url = parts[0]
    code = parts[1] if len(parts) > 1 else ""
    # 搜索结果里的百度链接常是 "?pwd=6666&"，归一化后末尾残留 "&"，
    # 直接取后 4 位会得到 "666&"。提取码固定为 4 位字母数字，先剔掉杂字符。
    code = re.sub(r"[^A-Za-z0-9]", "", code) if code else ""
    return url[:47], code[-4:] if code else ""


def parse_response(response):
    shareid_list = SHARE_ID_REGEX.findall(response)
    user_id_list = USER_ID_REGEX.findall(response)
    fs_id_list = FS_ID_REGEX.findall(response)
    server_filename_list = SERVER_FILENAME_REGEX.findall(response)
    isdir_list = ISDIR_REGEX.findall(response)
    if not all([shareid_list, user_id_list, fs_id_list, server_filename_list, isdir_list]):
        return -1
    return [shareid_list[0], user_id_list[0], fs_id_list,
            list(dict.fromkeys(server_filename_list)), isdir_list]


def update_cookie(bdclnd, cookie):
    cookies_dict = dict(map(lambda it: it.split("=", 1),
                            filter(None, cookie.split(";"))))
    cookies_dict["BDCLND"] = bdclnd
    return ";".join([f"{k}={v}" for k, v in cookies_dict.items()])


def generate_code():
    return "".join(random.choice(string.ascii_letters + string.digits)
                   for _ in range(4))


def parse_file_items(response):
    """从分享页 HTML 提取顶层条目（含 path），供递归统计 / 分批转存使用。

    返回 [{fs_id, name, isdir, path}, ...]。解析失败返回空列表，调用方
    回退到 parse_response 的正则结果（此时没有 path，无法下钻子目录）。
    """
    items = []
    idx = response.find('"file_list":')
    if idx < 0:
        return items
    start = response.find('[', idx)
    if start < 0:
        return items
    depth = 0
    end = -1
    in_str = False
    esc = False
    for i in range(start, len(response)):
        ch = response[i]
        if in_str:
            if esc:
                esc = False
            elif ch == '\\':
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == '[':
            depth += 1
        elif ch == ']':
            depth -= 1
            if depth == 0:
                end = i + 1
                break
    if end <= start:
        return items
    try:
        arr = json.loads(response[start:end])
    except Exception:
        return items
    for it in arr:
        fs_id = str(it.get("fs_id", ""))
        if not fs_id:
            continue
        items.append({
            "fs_id": fs_id,
            "name": it.get("server_filename", ""),
            "isdir": int(it.get("isdir", 0)),
            "path": it.get("path", ""),
        })
    return items


def count_share_files(network, shareid, uk, root_path, log_fn=None):
    """递归统计分享目录的真实文件数（页面显示的条目数不可信）。

    借鉴 baidupan-transfer：必须分页 + 递归，判断都基于真实文件数。
    返回 (files, dirs)。
    """
    log = log_fn or (lambda *a, **k: None)
    files = 0
    dirs = 0
    try:
        errno, children = network.list_share_dir(shareid, uk, root_path)
        if errno != 0:
            log(f"列目录失败 errno={errno}：{root_path}", "WARNING")
            return 0, 0
        for it in children:
            if int(it.get("isdir", 0)) == 1:
                dirs += 1
                sub_path = it.get("path") or (root_path + "/" + it["server_filename"])
                f, d = count_share_files(network, shareid, uk, sub_path, log)
                files += f
                dirs += d
            else:
                files += 1
    except Exception as e:
        log(f"递归统计异常：{e}", "ERROR")
    return files, dirs


def _merge_tx(*results):
    return {
        "ok": all(r["ok"] for r in results),
        "errno": next((r["errno"] for r in results if not r["ok"]), 0),
        "reused": any(r.get("reused") for r in results),
        "saved": sum(r.get("saved", 0) for r in results),
        "dirs": sum(r.get("dirs", 0) for r in results),
        "msg": "; ".join(r["msg"] for r in results if r.get("msg")),
    }


def transfer_items_recursive(network, shareid, uk, items, target_folder,
                             log_fn=None, batch_limit=400, _depth=0):
    """借鉴 baidupan-transfer 的二分思路分批转存分享条目。

    流程：
      1. 条目数超过 batch_limit（账号上限的 80%，规避服务器计数偏高）先对半拆分；
      2. 整批调用 /share/transfer；errno 0 成功，-8/4 同名复用；
      3. errno 12（数量超限）时对半二分后递归；
      4. 单个目录独享一批仍超限 -> 在网盘建同名目录，下钻其子项继续二分；
      5. 单个文件仍 errno 12 -> 多为容量不足，停止并返回失败。

    返回 dict: {ok, errno, reused, saved, dirs, msg}。
    """
    log = log_fn or (lambda *a, **k: None)
    if not items:
        return {"ok": True, "errno": 0, "reused": False, "saved": 0,
                "dirs": 0, "msg": ""}

    # 超过安全批次上限先对半拆（批量转存上限按 80% 留余量）
    if len(items) > batch_limit:
        mid = len(items) // 2
        log(f"条目数 {len(items)} > 上限 {batch_limit}，先对半拆分", "INFO")
        return _merge_tx(
            transfer_items_recursive(network, shareid, uk, items[:mid],
                                     target_folder, log, batch_limit, _depth),
            transfer_items_recursive(network, shareid, uk, items[mid:],
                                     target_folder, log, batch_limit, _depth),
        )

    fsids = [it["fs_id"] for it in items if it.get("fs_id")]
    if not fsids:
        return {"ok": False, "errno": -1, "reused": False, "saved": 0,
                "dirs": 0, "msg": "无有效 fs_id"}

    errno = network.transfer_file([shareid, uk, fsids], target_folder)
    if errno == 0:
        log(f"转存成功 {len(fsids)} 项 -> /{target_folder}", "INFO")
        return {"ok": True, "errno": 0, "reused": False, "saved": len(fsids),
                "dirs": sum(1 for it in items if it.get("isdir")), "msg": ""}
    if errno in (-8, 4):
        log(f"同名已存在，复用 {len(fsids)} 项 -> /{target_folder}", "INFO")
        return {"ok": True, "errno": errno, "reused": True, "saved": 0,
                "dirs": 0, "msg": "同名复用"}

    if errno == 12:
        if len(items) >= 2:
            mid = len(items) // 2
            log(f"errno 12 数量超限：{len(items)} 项对半拆分 -> {mid}+{len(items)-mid}",
                "WARNING")
            return _merge_tx(
                transfer_items_recursive(network, shareid, uk, items[:mid],
                                         target_folder, log, batch_limit, _depth),
                transfer_items_recursive(network, shareid, uk, items[mid:],
                                         target_folder, log, batch_limit, _depth),
            )
        only = items[0]
        if only.get("isdir"):
            child_name = only.get("name") or "未命名目录"
            child_target = target_folder.rstrip("/") + "/" + child_name
            c = network.create_dir(child_target)
            if c not in (0, -8, 4):
                return {"ok": False, "errno": c, "reused": False, "saved": 0,
                        "dirs": 0, "msg": f"建目录失败 errno={c}: {child_target}"}
            child_errno, children = network.list_share_dir(
                shareid, uk, only.get("path") or "")
            if child_errno != 0:
                return {"ok": False, "errno": child_errno, "reused": False,
                        "saved": 0, "dirs": 0,
                        "msg": f"列子目录失败 errno={child_errno}: {child_name}"}
            child_items = [{
                "fs_id": str(it.get("fs_id", "")),
                "name": it.get("server_filename", ""),
                "isdir": int(it.get("isdir", 0)),
                "path": it.get("path", ""),
            } for it in children if it.get("fs_id")]
            log(f"目录「{child_name}」超限，下钻 {len(child_items)} 个子项 -> /{child_target}",
                "WARNING")
            sub = transfer_items_recursive(network, shareid, uk, child_items,
                                           child_target, log, batch_limit, _depth + 1)
            sub["dirs"] += 1
            return sub
        return {"ok": False, "errno": errno, "reused": False, "saved": 0,
                "dirs": 0,
                "msg": f"单文件「{only.get('name')}」转存失败 errno=12（多为容量不足）"}

    return {"ok": False, "errno": errno, "reused": False, "saved": 0,
            "dirs": 0, "msg": f"转存失败 errno={errno}: {ERROR_CODES.get(errno, errno)}"}


def run(count=None, kw=None, include=None, exclude=None, preview_only=False, force=False,
        selected_items=None, platform_cfg=None, notify=True):
    """百度网盘转存分享主流程（统一接口）。

    Args:
        notify: 是否发送企业微信汇总通知。文本替换路径（core.text_replacer）
                自己会推送最终文案，这里必须传 False，否则一次转存会发两条消息。
    """
    config = load_config()
    baidu = config["baidu"]
    cookie = baidu.get("cookie", "")
    if count is None:
        count = baidu.get("count") or config["count"]
    target_folder = baidu.get("target_folder") or config["target_folder"]
    expire_hours = config.get("cache_expire_hours", 24)
    webhook_url = config.get("wechat", {}).get("webhook_url", "") if notify else ""

    if not cookie:
        log_print("错误：请配置百度网盘 COOKIE", "ERROR")
        return {"code": 400, "message": "未配置百度网盘 Cookie"}

    if selected_items is not None:
        resources = selected_items
    else:
        resources = cache.fetch_api_data("baidu", kw or "", expire_hours=expire_hours,
                                          force_refresh=force)

    if not resources:
        log_print("没有找到百度网盘资源", "WARNING")
        return {"code": 200, "message": "没有获取到资源", "items": [],
                "preview": preview_only, "share_results": []}

    random.shuffle(resources)
    resources = resources[:count]
    log_print(f"获取到 {len(resources)} 个百度网盘资源")

    # 预览模式：仅返回资源列表，不执行转存
    if preview_only:
        return {"code": 200, "message": "预览成功", "preview": True,
                "items": resources, "share_results": []}

    network = Network()
    network.headers["Cookie"] = cookie

    bdstoken = network.get_bdstoken()
    if isinstance(bdstoken, int):
        log_print(f"获取 bdstoken 失败，错误代码：{bdstoken}", "ERROR")
        return {"code": 500, "message": f"获取 bdstoken 失败: {bdstoken}"}
    network.bdstoken = bdstoken

    result = network.get_dir_list(f"/{target_folder}")
    if isinstance(result, int):
        return_code = network.create_dir(target_folder)
        if return_code != 0:
            log_print(f"创建目录失败，错误代码：{return_code}", "ERROR")
            return {"code": 500, "message": f"创建目录失败: {return_code}"}
    log_print(f"目标目录：{target_folder}")

    results = []
    for idx, resource in enumerate(resources, 1):
        url = resource.get("url", "")
        password = resource.get("password", "")
        note = resource.get("note", "")

        if not url or "pan.baidu.com" not in url:
            continue

        log_print(f"正在处理第 {idx} 个资源: {note}")
        try:
            normalized_link = normalize_link(f"{url} {password}")
            parsed_url, code = parse_url_and_code(normalized_link)

            if code:
                bdclnd = network.verify_pass_code(parsed_url, code)
                if isinstance(bdclnd, int):
                    log_print(f"验证提取码失败：{ERROR_CODES.get(bdclnd, bdclnd)}", "WARNING")
                    continue
                network.headers["Cookie"] = update_cookie(bdclnd, network.headers["Cookie"])

            response = network.get_transfer_params(parsed_url)
            # 死链 / 被取消的分享：verify_pass_code 可能仍返回 bdclnd，
            # 但分享页标题会是"百度网盘-链接不存在"，此时页面里没有 fs_id。
            # 不单独识别的话，会误报成"解析链接失败"，让人以为是代码问题。
            if "链接不存在" in response or "你访问的页面不存在" in response:
                log_print(f"链接已失效（分享不存在或已取消）：{url}", "WARNING")
                continue
            parsed = parse_response(response)
            if not isinstance(parsed, list):
                log_print(f"解析链接失败：{ERROR_CODES.get(parsed, parsed)}", "WARNING")
                continue

            shareid, uk = parsed[0], parsed[1]
            # 优先用分享页 file_list 里的完整条目（带 path，可下钻子目录）；
            # 解析失败则回退到正则结果（无 path，只能整批二分，不能下钻）。
            top_items = parse_file_items(response)
            if not top_items:
                top_items = [{
                    "fs_id": str(fsid),
                    "name": name,
                    "isdir": int(isdir),
                    "path": "",
                } for fsid, name, isdir in zip(parsed[2], parsed[3], parsed[4])]

            # 递归统计真实文件数（借鉴 baidupan-transfer：页面条目数不可信）
            total_files = 0
            if top_items and top_items[0].get("path"):
                tf, _ = count_share_files(network, shareid, uk,
                                          top_items[0]["path"])
                total_files = tf
                log_print(f"资源「{note}」递归真实文件数：{total_files}", "INFO")

            # 二分分批转存：errno 12 对半拆 / 单目录超限建同名目录下钻
            tx = transfer_items_recursive(network, shareid, uk, top_items,
                                          target_folder, log_fn=log_print)
            transfer_result = 0 if tx["ok"] else tx["errno"]
            # 同名冲突有两个错误码：-8 和 4（见 ERROR_CODES）。
            # 处理方式：不再折腾新目录，直接拿网盘里已有的同名条目去创建分享。
            # 理由：同名说明这个资源之前已经转存过，内容就在自己网盘里，
            # 重新转存既占空间又可能被风控，直接分享已有的最稳。
            reused_existing = tx.get("reused", False)
            if reused_existing:
                log_print(f"目录中已有同名文件，直接分享已有条目：{note}", "INFO")
            if tx.get("msg"):
                log_print(f"转存明细：{tx['msg']}", "WARNING")

            if transfer_result != 0:
                log_print(f"转存失败：{ERROR_CODES.get(transfer_result, transfer_result)}", "WARNING")
                continue

            file_name = parsed[3][0] if parsed[3] else "未知文件"
            is_dir = parsed[4] == ["1"]

            dir_list = network.get_dir_list(f"/{target_folder}")
            if not isinstance(dir_list, list):
                log_print(f"无法列出目录 /{target_folder}（errno={dir_list}），"
                          f"跳过分享：{note}", "WARNING")
                continue

            share_url = None
            for item in dir_list:
                if item["server_filename"] == file_name and \
                        item["isdir"] == (1 if is_dir else 0):
                    share_password = generate_code()
                    share_result = network.create_share(item["fs_id"],
                                                        str(EXP_MAP["永久"]),
                                                        share_password)
                    if isinstance(share_result, str):
                        share_url = f"{share_result}?pwd={share_password}"
                    break

            if share_url:
                results.append({"note": note, "share_url": share_url,
                                "file_name": file_name,
                                "reused": reused_existing})
                tag = "（复用已有文件）" if reused_existing else ""
                log_print(f"分享成功{tag}：{note} -> {share_url}", "SUCCESS")
            else:
                log_print(f"创建分享链接失败：{note}", "WARNING")

            time.sleep(random.uniform(1, 3))
        except Exception as e:
            log_print(f"处理资源失败 {note}：{e}", "ERROR")

    wechat_result = None
    feishu_bot_result = None
    feishu_result = None
    # 统一收口：企微 + 飞书 bot + 飞书 bitable（core.post_share）
    # notify=False 时（文本替换路径由外层统一推送）本段整体跳过
    if notify:
        success_shares = [r for r in results if r.get("share_url")]
        if success_shares or results:
            m = send_messages(config, success_shares, kw=kw, failed=not success_shares)
            wechat_result = m["wechat"]
            feishu_bot_result = m["feishu"]
        if success_shares:
            feishu_result = write_feishu_bitable(config, success_shares, platform="baidu")

    log_print(f"完成！成功处理 {len(results)} 个资源")
    return {
        "code": 200,
        "message": "批量转存分享操作完成",
        "total_selected": count,
        "save_success_count": len(results),
        "share_success_count": len(results),
        "share_results": results,
        "wechat_result": wechat_result,
        "feishu_bot_result": feishu_bot_result,
        "feishu_result": feishu_result,
        "preview": preview_only,
        "items": None,
    }