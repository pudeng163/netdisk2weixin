#!/usr/bin/env python3
"""用 CDP 把迅雷 Cookie 注入浏览器，换取 refresh_token。

用法：
    python tools/xunlei_cookie_to_token.py --cookie "k=v; k2=v2" --print-token
    python tools/xunlei_cookie_to_token.py --cookie-file cookies.txt --update-env
    python tools/xunlei_cookie_to_token.py --cookie-file cookies.txt --connect 9222

原理：
    sessionid 不能直接换 token。这里把整套 Cookie 注入 pan.xunlei.com，
    让页面自己完成登录，然后从 localStorage 的 credentials_* 或页面的
    /v1/auth/token 响应里拿到 refresh_token。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections import deque
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.request import urlopen

try:
    import websocket  # websocket-client
except ImportError:
    sys.exit("缺少依赖：pip install websocket-client")

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CHROME_CANDIDATES = [
    "/root/.cache/ms-playwright/chromium-1248/chrome-linux64/chrome",
    shutil.which("google-chrome") or "",
    shutil.which("chromium") or "",
    shutil.which("chromium-browser") or "",
]
AUTH_HOST = "https://xluser-ssl.xunlei.com"
PAN_URL = "https://pan.xunlei.com/"
CLIENT_ID = "Xqp0kJBXWhwaTpB6"
TOKEN_URL_MARKERS = ("/v1/auth/token", "/v1/auth/signin/token")
CAPTCHA_URL_MARKERS = ("/v1/shield/captcha/init",)


def find_chrome(explicit: str = "") -> str:
    if explicit:
        if not Path(explicit).exists():
            raise FileNotFoundError(explicit)
        return explicit
    for c in DEFAULT_CHROME_CANDIDATES:
        if c and Path(c).exists():
            return c
    raise FileNotFoundError("找不到 Chrome/Chromium，请用 --browser 指定路径")


class CDP:
    """极简 CDP 客户端：只处理本脚本需要的调用和事件。"""

    def __init__(self, ws_url: str, timeout: float = 10.0):
        self.ws = websocket.create_connection(ws_url, timeout=timeout)
        self._id = 0
        self.events: deque = deque()
        self.token_request_ids: List[str] = []
        self.captcha_creds: Dict[str, str] = {}

    def call(self, method: str, params: Optional[Dict] = None, timeout: float = 20.0) -> Dict:
        self._id += 1
        my_id = self._id
        self.ws.send(json.dumps({"id": my_id, "method": method, "params": params or {}}))
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                self.ws.settimeout(max(0.1, deadline - time.time()))
                data = json.loads(self.ws.recv())
            except websocket.WebSocketTimeoutException:
                continue
            if data.get("id") == my_id:
                if "error" in data:
                    raise RuntimeError(f"{method}: {data['error']}")
                return data.get("result", {})
            self._handle_event(data)
        raise TimeoutError(f"CDP 调用超时: {method}")

    def _handle_event(self, data: Dict) -> None:
        method = data.get("method", "")
        if method == "Network.responseReceived":
            info = data.get("params", {}).get("response", {})
            url = info.get("url", "")
            if any(m in url for m in TOKEN_URL_MARKERS):
                self.token_request_ids.append(info.get("requestId", ""))
        elif method == "Network.requestWillBeSent":
            info = data.get("params", {}).get("request", {})
            url = info.get("url", "")
            if any(m in url for m in CAPTCHA_URL_MARKERS):
                # 记录浏览器真实生成的 captcha_sign / timestamp，供适配器复用
                try:
                    body = json.loads(info.get("postData") or "{}")
                    meta = body.get("meta") or {}
                    sign = str(meta.get("captcha_sign") or "").strip()
                    ts = str(meta.get("timestamp") or "").strip()
                    if sign and ts:
                        self.captcha_creds = {"sign": sign, "timestamp": ts}
                except Exception:
                    pass
        else:
            self.events.append(data)

    def pump(self, timeout: float = 0.2) -> None:
        try:
            self.ws.settimeout(timeout)
            data = json.loads(self.ws.recv())
        except (websocket.WebSocketTimeoutException, Exception):
            return
        self._handle_event(data)

    def evaluate(self, expression: str) -> Any:
        r = self.call("Runtime.evaluate", {
            "expression": expression,
            "returnByValue": True,
            "awaitPromise": True,
        })
        return r.get("result", {}).get("value")

    def close(self) -> None:
        try:
            self.ws.close()
        except Exception:
            pass


def parse_cookie(raw: str) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for part in raw.split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        k, v = part.split("=", 1)
        out[k.strip()] = v.strip()
    return out


def wait_cdp(port: int, timeout: float = 15.0) -> Dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urlopen(f"http://127.0.0.1:{port}/json/list", timeout=1) as r:
                targets = json.loads(r.read().decode())
            page = next((t for t in targets if t.get("type") == "page"), None)
            if page and page.get("webSocketDebuggerUrl"):
                return page
        except Exception:
            pass
        time.sleep(0.2)
    raise TimeoutError(f"CDP 端口 {port} 未就绪")


def launch_browser(chrome: str, port: int, headless: bool) -> tuple[subprocess.Popen, str]:
    profile = tempfile.mkdtemp(prefix="xl_cdp_")
    cmd = [
        chrome,
        f"--remote-debugging-port={port}",
        f"--user-data-dir={profile}",
        "--no-sandbox",
        "--disable-setuid-sandbox",
        "--disable-dev-shm-usage",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-blink-features=AutomationControlled",
        "--window-size=1280,900",
    ]
    if headless:
        cmd.append("--headless=new")
    cmd.append("about:blank")
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return proc, profile


def inject_cookies(cdp: CDP, cookies: Dict[str, str]) -> None:
    items = []
    for name, value in cookies.items():
        item = {
            "name": name,
            "value": value,
            "domain": ".xunlei.com",
            "path": "/",
            "secure": True,
            "httpOnly": name in ("sessionid",),
            "sameSite": "None",
        }
        items.append(item)
    cdp.call("Storage.setCookies", {"cookies": items})


READ_CREDENTIALS_JS = r"""
(function () {
  var out = [];
  for (var i = 0; i < localStorage.length; i++) {
    var k = localStorage.key(i);
    if (!k || k.indexOf('credentials_') !== 0) continue;
    try {
      var o = JSON.parse(localStorage.getItem(k));
      out.push({
        key: k,
        client_id: k.slice('credentials_'.length),
        access_token: o.access_token || '',
        refresh_token: o.refresh_token || '',
        token_type: o.token_type || 'Bearer',
        expires_in: o.expires_in || 0,
        scope: o.scope || ''
      });
    } catch (e) {}
  }
  return JSON.stringify(out);
})()
"""

READ_STORAGE_KEYS_JS = r"""
JSON.stringify(Object.keys(localStorage).slice(0, 60))
"""

# 页面已登录但只有 access_token 时：用官方授权码 + PKCE 流程换 refresh_token
PKCE_EXCHANGE_JS = r"""
(async function (accessToken, clientId) {
  function b64url(bytes) {
    return btoa(String.fromCharCode.apply(null, bytes))
      .replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
  }
  var verifier = b64url(crypto.getRandomValues(new Uint8Array(32)));
  var challenge = b64url(
    await crypto.subtle.digest('SHA-256', new TextEncoder().encode(verifier))
  );
  var redirect = 'https://pan.xunlei.com/login/?sso_sign_in_in_iframe=';
  var authHeaders = {
    'Content-Type': 'application/json',
    'Authorization': 'Bearer ' + accessToken
  };
  var ar = await fetch('https://xluser-ssl.xunlei.com/v1/user/authorize', {
    method: 'POST', headers: authHeaders,
    body: JSON.stringify({
      client_id: clientId, response_type: 'code', redirect_uri: redirect,
      state: String(Date.now()), scope: 'profile offline pan sso user',
      code_challenge: challenge, code_challenge_method: 'S256'
    })
  });
  var aj = await ar.json();
  if (!aj.code) return {error: 'authorize failed', raw: aj};
  var tr = await fetch('https://xluser-ssl.xunlei.com/v1/auth/token', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({
      client_id: clientId, grant_type: 'authorization_code', code: aj.code,
      redirect_uri: redirect, code_verifier: verifier
    })
  });
  return await tr.json();
})(arguments[0], arguments[1])
"""


def extract_from_network(cdp: CDP) -> Optional[str]:
    for req_id in list(cdp.token_request_ids):
        if not req_id:
            continue
        try:
            body = cdp.call("Network.getResponseBody", {"requestId": req_id}, timeout=5)
        except Exception:
            continue
        raw = body.get("body", "")
        try:
            data = json.loads(raw)
        except Exception:
            m = re.search(r'"refresh_token"\s*:\s*"([^"]+)"', raw)
            return m.group(1) if m else None
        if isinstance(data, dict) and data.get("refresh_token"):
            return str(data["refresh_token"])
    return None


def update_env(token: str) -> bool:
    env_file = ROOT / ".env"
    if not env_file.exists():
        return False
    text = env_file.read_text(encoding="utf-8")
    new_line = f"XUNLEI_REFRESH_TOKEN={token}"
    if re.search(r"^XUNLEI_REFRESH_TOKEN=.*$", text, flags=re.M):
        text = re.sub(r"^XUNLEI_REFRESH_TOKEN=.*$", new_line, text, flags=re.M)
    else:
        text = text.rstrip("\n") + "\n" + new_line + "\n"
    env_file.write_text(text, encoding="utf-8")
    return True


def update_captcha_env(sign: str, timestamp: str, client_version: str = "") -> bool:
    """把浏览器抓到的 captcha_sign/timestamp 写回 .env，供适配器读取。"""
    env_file = ROOT / ".env"
    if not env_file.exists():
        return False
    text = env_file.read_text(encoding="utf-8")
    updates = {
        "XUNLEI_CAPTCHA_SIGN": sign,
        "XUNLEI_CAPTCHA_TIMESTAMP": timestamp,
    }
    if client_version:
        updates["XUNLEI_CLIENT_VERSION"] = client_version
    for key, value in updates.items():
        line = f"{key}={value}"
        if re.search(rf"^{key}=.*$", text, flags=re.M):
            text = re.sub(rf"^{key}=.*$", line, text, flags=re.M)
        else:
            text = text.rstrip("\n") + "\n" + line + "\n"
    env_file.write_text(text, encoding="utf-8")
    return True


def main() -> int:
    ap = argparse.ArgumentParser(description="CDP 注入迅雷 Cookie 换取 refresh_token")
    ap.add_argument("--cookie", default="", help="Cookie 字符串")
    ap.add_argument("--cookie-file", default="", help="存放 Cookie 的文件（或 - 表示 stdin）")
    ap.add_argument("--browser", default="", help="Chrome/Chromium 路径")
    ap.add_argument("--port", type=int, default=9222, help="CDP 端口（默认 9222）")
    ap.add_argument("--connect", action="store_true", help="连接已运行的 CDP，而不启动新浏览器")
    ap.add_argument("--headed", action="store_true", help="显示浏览器窗口（默认无头）")
    ap.add_argument("--timeout", type=float, default=40.0, help="等待页面生成凭据的秒数")
    ap.add_argument("--out", default="", help="把 refresh_token 写入该文件")
    ap.add_argument("--update-env", action="store_true", help="写入 .env 的 XUNLEI_REFRESH_TOKEN")
    ap.add_argument("--print-token", action="store_true", help="把 refresh_token 打印到 stdout")
    ap.add_argument("--dump-storage", action="store_true", help="打印 localStorage 键名（调试）")
    args = ap.parse_args()

    raw_cookie = args.cookie
    if args.cookie_file == "-":
        raw_cookie = sys.stdin.read()
    elif args.cookie_file:
        raw_cookie = Path(args.cookie_file).read_text(encoding="utf-8")
    if not raw_cookie.strip():
        # 回退到 .env 的 XUNLEI_COOKIE
        env = ROOT / ".env"
        if env.exists():
            m = re.search(r"^XUNLEI_COOKIE=(.*)$", env.read_text(encoding="utf-8"), re.M)
            if m:
                raw_cookie = m.group(1).strip()
    if not raw_cookie.strip():
        sys.exit("未提供 Cookie：用 --cookie / --cookie-file 或配置 .env 的 XUNLEI_COOKIE")

    cookies = parse_cookie(raw_cookie)
    print(f"[cookie] 载入 {len(cookies)} 项：{', '.join(cookies)}")

    proc: Optional[subprocess.Popen] = None
    profile = ""
    if args.connect:
        page = wait_cdp(args.port)
    else:
        chrome = find_chrome(args.browser)
        proc, profile = launch_browser(chrome, args.port, not args.headed)
        page = wait_cdp(args.port)

    cdp = CDP(page["webSocketDebuggerUrl"])
    try:
        for domain in ("Page", "Runtime", "Network"):
            cdp.call(f"{domain}.enable")

        inject_cookies(cdp, cookies)
        print("[cdp] Cookie 已注入 domain=.xunlei.com")

        cdp.call("Page.navigate", {"url": PAN_URL})
        print(f"[cdp] 已打开 {PAN_URL}，等待页面生成凭据…")

        refresh_token = ""
        deadline = time.time() + args.timeout
        last_report = 0.0
        while time.time() < deadline:
            cdp.pump(0.2)
            raw = cdp.evaluate(READ_CREDENTIALS_JS)
            creds = []
            if raw:
                try:
                    creds = json.loads(raw)
                except Exception:
                    creds = []

            for c in creds:
                if c.get("refresh_token"):
                    refresh_token = c["refresh_token"]
                    print(f"[hit] localStorage {c['key']} 含 refresh_token")
                    break
            if refresh_token:
                break

            net_token = extract_from_network(cdp)
            if net_token:
                refresh_token = net_token
                print("[hit] 网络响应中含 refresh_token")
                break

            now = time.time()
            if now - last_report > 10:
                last_report = now
                keys = cdp.evaluate(READ_STORAGE_KEYS_JS)
                print(f"[wait] localStorage: {keys}")

            if creds and not refresh_token:
                # 只有 access_token：走授权码 + PKCE 换 refresh_token
                access_token = next((c.get("access_token") for c in creds if c.get("access_token")), "")
                if access_token:
                    print("[flow] 仅发现 access_token，尝试授权码 + PKCE 换 refresh_token…")
                    expr = PKCE_EXCHANGE_JS.replace(
                        "arguments[0]", json.dumps(access_token)
                    ).replace("arguments[1]", json.dumps(CLIENT_ID))
                    res = cdp.evaluate(expr)
                    if isinstance(res, dict) and res.get("refresh_token"):
                        refresh_token = res["refresh_token"]
                        print("[hit] PKCE 换取成功")
                        break
                    if res:
                        print(f"[flow] PKCE 未成功: {str(res)[:200]}")
            time.sleep(0.5)

        if args.dump_storage:
            print("[storage keys]", cdp.evaluate(READ_STORAGE_KEYS_JS))

        # 再抽几帧，确保浏览器发出的 captcha/init 请求被记录
        for _ in range(10):
            cdp.pump(0.2)
            if cdp.captcha_creds:
                break
        if cdp.captcha_creds:
            sign = cdp.captcha_creds["sign"]
            ts = cdp.captcha_creds["timestamp"]
            print(f"[captcha] 抓到 captcha_sign={sign[:12]}... timestamp={ts}")
            if args.update_env:
                print(f"[out] .env captcha 更新: {update_captcha_env(sign, ts)}")
        else:
            print("[captcha] 未抓到 captcha_sign（页面可能未发起校验请求）")

        if not refresh_token:
            print("RESULT: 未获取到 refresh_token（Cookie 可能已失效或页面未登录）", file=sys.stderr)
            return 2

        masked = refresh_token[:6] + "..." + refresh_token[-6:]
        print(f"RESULT: OK | refresh_token={masked} | len={len(refresh_token)}")

        if args.out:
            Path(args.out).write_text(refresh_token, encoding="utf-8")
            print(f"[out] 已写入 {args.out}")
        if args.update_env:
            print(f"[out] .env 更新: {update_env(refresh_token)}")
        if args.print_token:
            print(refresh_token)
        return 0
    finally:
        cdp.close()
        if proc:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except Exception:
                proc.kill()
        if profile:
            shutil.rmtree(profile, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
