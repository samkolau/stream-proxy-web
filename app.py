#!/usr/bin/env python3
# -*- coding: utf-8 -*-
import os
import re
import json
import ipaddress
import time
import uuid
import hmac
import threading
from pathlib import Path
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import urlparse

import requests
from requests.adapters import HTTPAdapter
from requests.packages.urllib3.util.retry import Retry
from flask import Flask, render_template, request, redirect, url_for, session, jsonify, send_file, abort
from werkzeug.security import check_password_hash

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data" / "runs"
DATA_DIR.mkdir(parents=True, exist_ok=True)

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "")
if not app.secret_key:
    raise RuntimeError("请先设置 SECRET_KEY 环境变量")

APP_USERNAME = os.environ.get("APP_USERNAME", "admin")
APP_PASSWORD_HASH = os.environ.get("APP_PASSWORD_HASH", "")
if not APP_PASSWORD_HASH:
    raise RuntimeError("请先设置 APP_PASSWORD_HASH 环境变量")

app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("COOKIE_SECURE", "1") == "1",
    PERMANENT_SESSION_LIFETIME=60 * 60 * 12,
    MAX_CONTENT_LENGTH=2 * 1024 * 1024,
)

state_lock = threading.RLock()
file_lock = threading.Lock()
stop_event = threading.Event()
state = {
    "running": False,
    "run_id": None,
    "started_at": None,
    "finished_at": None,
    "total_proxies": 0,
    "completed_proxies": 0,
    "total_urls": 0,
    "success_count": 0,
    "results": [],
    "message": "等待开始",
}
worker_thread = None


def csrf_token():
    token = session.get("_csrf")
    if not token:
        token = uuid.uuid4().hex
        session["_csrf"] = token
    return token


@app.context_processor
def inject_csrf():
    return {"csrf_token": csrf_token}


def login_required(fn):
    from functools import wraps
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not session.get("authenticated"):
            if request.path.startswith("/api/"):
                return jsonify({"error": "请先登录"}), 401
            return redirect(url_for("login", next=request.path))
        return fn(*args, **kwargs)
    return wrapper


def verify_csrf():
    sent = request.headers.get("X-CSRF-Token") or request.form.get("csrf_token", "")
    expected = session.get("_csrf", "")
    return bool(sent and expected and hmac.compare_digest(sent, expected))


def parse_lines(value):
    return [
        line.strip()
        for line in (value or "").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]


def parse_custom_headers(raw):
    headers = {}
    for number, line in enumerate((raw or "").splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if ":" not in line:
            raise ValueError(f"自定义 Headers 第 {number} 行格式错误，应为 Header-Name: value")
        name, value = line.split(":", 1)
        name, value = name.strip(), value.strip()
        if not name or "\r" in name or "\n" in name or "\r" in value or "\n" in value:
            raise ValueError(f"自定义 Headers 第 {number} 行无效")
        headers[name] = value
    return headers


def detect_type(url, content):
    path = urlparse(url).path.lower()
    text = content.lstrip()
    if path.endswith(".m3u8") or "#EXTM3U" in text[:500]:
        return "M3U8" if text.startswith("#EXTM3U") else None
    if path.endswith(".mpd") or re.search(r"<(?:\w+:)?MPD(?:\s|>)", text[:2000]):
        if re.search(r"<(?:\w+:)?MPD(?:\s|>)", text[:2000]):
            return "MPD"
    return None


def test_url(proxy, url, headers, timeout, max_bytes, allow_redirects, browser_ua):
    request_headers = dict(headers)
    if not any(k.lower() == "user-agent" for k in request_headers):
        request_headers["User-Agent"] = browser_ua or "Mozilla/5.0"
    proxies = {"http": proxy, "https": proxy}
    started = time.perf_counter()
    try:
        with requests.get(
            url,
            headers=request_headers,
            proxies=proxies,
            timeout=timeout,
            stream=True,
            allow_redirects=allow_redirects,
        ) as response:
            status = response.status_code
            if status != 200:
                return {
                    "url": url, "status": status, "type": "-",
                    "size": 0, "time": round(time.perf_counter() - started, 3),
                    "success": False,
                }
            content = bytearray()
            for chunk in response.iter_content(chunk_size=8192):
                if stop_event.is_set():
                    break
                if chunk:
                    remaining = max_bytes - len(content)
                    content.extend(chunk[:remaining])
                if len(content) >= max_bytes:
                    break
            elapsed = round(time.perf_counter() - started, 3)
            text = content.decode("utf-8-sig", errors="replace")
            media_type = detect_type(url, text)
            return {
                "url": url, "status": status, "type": media_type or "UNKNOWN",
                "size": len(content), "time": elapsed,
                "success": media_type is not None and len(content) > 0,
            }
    except requests.exceptions.RequestException as exc:
        return {
            "url": url, "status": "ERROR", "type": "-",
            "size": 0, "time": round(time.perf_counter() - started, 3),
            "success": False, "error": str(exc)[:180],
        }


def append_result_files(run_dir, result):
    with file_lock:
        with (run_dir / "results.txt").open("a", encoding="utf-8") as f:
            f.write(
                f"\n代理: {result['proxy']}\n"
                f"成功: {result['success_count']}/{result['total']}\n"
                f"平均耗时: {result['avg_time']}s\n"
            )
            for item in result["results"]:
                f.write(
                    f"  {item['type']} | HTTP {item['status']} | "
                    f"{item['size']} bytes | {item['time']}s | {item['url']}\n"
                )
            f.flush()
        if result["success"]:
            with (run_dir / "success.txt").open("a", encoding="utf-8") as f:
                f.write(result["proxy"] + "\n")
                f.flush()


def test_proxy(proxy, urls, headers, options, browser_ua, run_dir):
    proxy = proxy.strip()
    if "://" not in proxy:
        return None
    scheme = proxy.split("://", 1)[0].lower()
    if scheme not in ("socks5", "socks5h", "http", "https"):
        return None

    results = []
    for url in urls:
        if stop_event.is_set():
            break
        results.append(test_url(
            proxy, url, headers, options["timeout"], options["max_bytes"],
            options["allow_redirects"], browser_ua
        ))

    if not results:
        return None
    success_count = sum(1 for item in results if item["success"])
    result = {
        "proxy": proxy,
        "results": results,
        "success_count": success_count,
        "total": len(urls),
        "success": success_count == len(urls),
        "avg_time": round(sum(item["time"] for item in results) / len(results), 3),
    }
    append_result_files(run_dir, result)
    return result


def run_tests(run_id, proxies, urls, headers, options, browser_ua):
    global state
    run_dir = DATA_DIR / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "success.txt").write_text("", encoding="utf-8")
    (run_dir / "results.txt").write_text("", encoding="utf-8")
    results = []

    try:
        with ThreadPoolExecutor(max_workers=options["max_workers"]) as executor:
            futures = {
                executor.submit(test_proxy, proxy, urls, headers, options, browser_ua, run_dir): proxy
                for proxy in proxies
            }
            for future in as_completed(futures):
                if stop_event.is_set():
                    # 已提交的任务会在当前请求结束后检查停止标记
                    pass
                try:
                    result = future.result()
                    if result is not None:
                        results.append(result)
                        results.sort(key=lambda x: (-x["success_count"], x["avg_time"]))
                        with state_lock:
                            state["results"] = results.copy()
                            state["success_count"] = sum(1 for x in results if x["success"])
                except Exception as exc:
                    with state_lock:
                        state["message"] = f"有代理任务发生异常：{str(exc)[:160]}"
                with state_lock:
                    state["completed_proxies"] += 1

        results.sort(key=lambda x: (-x["success_count"], x["avg_time"]))
        with state_lock:
            state["results"] = results
            state["running"] = False
            state["finished_at"] = datetime.now(timezone.utc).isoformat()
            state["message"] = "测试已停止" if stop_event.is_set() else "测试完成"
    finally:
        with state_lock:
            state["running"] = False


# 独立的代理出口 IP 有效性检测任务，不与直播源检测任务共享状态。
proxy_check_lock = threading.RLock()
proxy_check_stop_event = threading.Event()
proxy_check_state = {
    "running": False, "run_id": None, "total": 0, "completed": 0,
    "success_count": 0, "results": [], "message": "等待开始", "geo_pending": 0,
}
proxy_check_thread = None
# 归属地查询独立于代理连通性检测，避免 ip-api 免费接口限速拖慢主检测。
geo_executor = ThreadPoolExecutor(max_workers=1)
PROXY_IP_TEST_URL = "https://myip.ipip.net"
FALLBACK_PROXY_IP_TEST_URL = "https://api.ipify.org?format=json"

# ip-api.com 免费接口限制约 45 次/分钟；缓存重复出口 IP，并将不同 IP 查询间隔设为 1.5 秒。
GEO_API_URL = "http://ip-api.com/json/"
GEO_API_FIELDS = "status,message,country,countryCode,regionName,city,isp,org,as,mobile,proxy,hosting"
geo_lookup_lock = threading.Lock()
geo_lookup_cache = {}
geo_last_request_at = 0.0


def lookup_exit_ip_geo(ip):
    global geo_last_request_at
    with geo_lookup_lock:
        if ip in geo_lookup_cache:
            return geo_lookup_cache[ip].copy()

        wait_seconds = 1.5 - (time.monotonic() - geo_last_request_at)
        if wait_seconds > 0:
            time.sleep(wait_seconds)
        geo_last_request_at = time.monotonic()

        try:
            response = requests.get(
                GEO_API_URL + ip,
                params={"fields": GEO_API_FIELDS, "lang": "zh-CN"},
                timeout=5,
                headers={"User-Agent": "StreamProxyWeb/1.0"},
            )
            response.raise_for_status()
            data = response.json()
            if data.get("status") != "success":
                return {}
            geo = {
                "country": data.get("country", ""),
                "country_code": data.get("countryCode", ""),
                "region": data.get("regionName", ""),
                "city": data.get("city", ""),
                "isp": data.get("isp", ""),
                "organization": data.get("org", ""),
                "asn": data.get("as", ""),
                "mobile": bool(data.get("mobile", False)),
                "proxy": bool(data.get("proxy", False)),
                "hosting": bool(data.get("hosting", False)),
            }
            geo_lookup_cache[ip] = geo
            return geo.copy()
        except Exception:
            # 归属地服务异常或限流不影响代理有效性。
            return {}




def normalize_check_proxy(value):
    raw = value.strip()
    if not raw:
        raise ValueError("代理地址为空")
    if "://" not in raw:
        raw = "socks5h://" + raw
    parsed = urlparse(raw)
    scheme = parsed.scheme.lower()
    if scheme not in ("socks5", "socks5h", "http", "https"):
        raise ValueError("仅支持 SOCKS5、SOCKS5H、HTTP、HTTPS")
    if not parsed.hostname or not parsed.port:
        raise ValueError("代理地址格式错误，应为 IP:端口 或 协议://用户:密码@IP:端口")
    if parsed.port < 1 or parsed.port > 65535:
        raise ValueError("代理端口无效")
    if scheme == "socks5":
        parsed = parsed._replace(scheme="socks5h")
    return raw, parsed.geturl()


# 常见运营商名称中文映射；未命中时保留 IP 数据库返回的原始名称。
PROVIDER_NAME_MAP = (
    ("china telecom", "中国电信"),
    ("chinanet", "中国电信"),
    ("china unicom", "中国联通"),
    ("china mobile", "中国移动"),
    ("cmnet", "中国移动"),
    ("china broadnet", "中国广电"),
    ("cbn", "中国广电"),
    ("chunghwa telecom", "中华电信"),
    ("taiwan mobile", "台湾大哥大"),
    ("far eas tone", "远传电信"),
    ("far eas tone telecommunications", "远传电信"),
    ("singtel", "新加坡电信"),
    ("starhub", "星和电信"),
    ("telekom malaysia", "马来西亚电信"),
    ("maxis", "明讯"),
    ("softbank", "软银"),
)


def normalize_provider_name(name):
    """将可识别的常见运营商名称转为中文；未知名称原样返回。"""
    if not isinstance(name, str) or not name.strip():
        return name or ""
    original = name.strip()
    lowered = original.casefold()
    for keyword, chinese_name in PROVIDER_NAME_MAP:
        if keyword in lowered:
            return chinese_name
    return original


def classify_ip_type(geo):
    """根据 ip-api 标记给出保守的 IP 类型判断；不把未标记机房直接等同于家宽。"""
    hosting = geo.get("hosting") is True
    proxy = geo.get("proxy") is True
    mobile = geo.get("mobile") is True

    if hosting and proxy:
        return "机房代理 IP"
    if hosting:
        return "机房 IP"
    if proxy:
        return "代理/VPN IP"
    if mobile:
        return "移动网络 IP"
    if geo.get("isp") or geo.get("organization"):
        return "疑似家宽/普通 ISP"
    return "未知"


def create_proxy_check_session():
    session = requests.Session()
    retry = Retry(
        total=2,
        connect=2,
        read=1,
        status=2,
        backoff_factor=0.25,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=frozenset(["GET"]),
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry, pool_connections=20, pool_maxsize=20)
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    return session


def parse_ipip_response(text):
    """解析 myip.ipip.net 文本，提取出口 IPv4 和中文归属地。"""
    normalized = re.sub(r"\s+", " ", (text or "").strip())
    match = re.search(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])", normalized)
    exit_ip = match.group(0) if match else ""
    location_match = re.search(r"来自于[：:]\s*(.+)$", normalized)
    location_text = location_match.group(1).strip() if location_match else ""
    return exit_ip, location_text


def check_exit_ip(proxy_text, timeout):
    started = time.perf_counter()
    session = None
    try:
        original, proxy_url = normalize_check_proxy(proxy_text)
        session = create_proxy_check_session()
        request_options = {
            "proxies": {"http": proxy_url, "https": proxy_url},
            "timeout": (min(timeout, 5), timeout),
            "headers": {"User-Agent": "Mozilla/5.0 StreamProxyWeb/1.0"},
        }

        response = session.get(PROXY_IP_TEST_URL, **request_options)
        response.raise_for_status()
        exit_ip, ipip_location = parse_ipip_response(response.text)

        # IPIP 响应未能解析时回退到 ipify，兼容非标准响应和部分网络环境。
        if not exit_ip:
            response = session.get(FALLBACK_PROXY_IP_TEST_URL, **request_options)
            response.raise_for_status()
            payload = response.json()
            exit_ip = str(payload.get("ip", "")).strip()

        ipaddress.ip_address(exit_ip)
        latency = round((time.perf_counter() - started) * 1000)

        # IP 连通性检测立即返回；ip-api 归属地/类型查询由独立后台线程补充。
        location_parts = ipip_location.split() if ipip_location else []
        country = location_parts[0] if len(location_parts) >= 1 else ""
        region = location_parts[1] if len(location_parts) >= 2 else ""
        city = " ".join(location_parts[2:-1]) if len(location_parts) >= 4 else (location_parts[2] if len(location_parts) == 3 else "")
        isp = location_parts[-1] if len(location_parts) >= 2 else ""
        return {
            "proxy": original, "exit_ip": exit_ip,
            "country": country, "country_code": "", "region": region, "city": city,
            "isp": isp, "organization": "", "asn": "",
            "mobile": False, "is_proxy": False, "hosting": False,
            "ip_type": "查询中", "latency": latency,
            "success": True, "error": "",
        }
    except Exception as exc:
        return {
            "proxy": proxy_text.strip(), "exit_ip": "",
            "latency": round((time.perf_counter() - started) * 1000),
            "success": False, "error": re.sub(r"(://[^:/@\s]+):([^@/\s]+)@", r"\1:****@", str(exc)).replace("\n", " ")[:180],
        }
    finally:
        if session:
            session.close()


def write_proxy_check_results(run_dir, results):
    with file_lock:
        with (run_dir / "results.txt").open("w", encoding="utf-8") as f:
            for result in results:
                location = " / ".join(x for x in (result.get("country", ""), result.get("region", ""), result.get("city", "")) if x) or "-"
                provider = result.get("isp") or result.get("organization") or "-"
                f.write(
                    f'{result["proxy"]} | {result["exit_ip"] or "-"} | {location} | '
                    f'{provider} | {result.get("ip_type", "-")} | {result.get("asn", "-")} | '
                    f'{result["latency"]}ms | { "成功" if result["success"] else result["error"] }\n'
                )


def apply_geo_result(future, result, run_id, run_dir, run_results):
    try:
        geo = future.result()
    except Exception:
        geo = {}
    if geo:
        result.update({
            "country": geo.get("country", result.get("country", "")),
            "country_code": geo.get("country_code", ""),
            "region": geo.get("region", result.get("region", "")),
            "city": geo.get("city", result.get("city", "")),
            "isp": normalize_provider_name(geo.get("isp") or result.get("isp", "")),
            "organization": normalize_provider_name(geo.get("organization", "")),
            "asn": geo.get("asn", ""),
            "mobile": geo.get("mobile", False),
            "is_proxy": geo.get("proxy", False),
            "hosting": geo.get("hosting", False),
            "ip_type": classify_ip_type(geo),
        })
    else:
        result["ip_type"] = "未知"

    with proxy_check_lock:
        for item in run_results:
            if item.get("proxy") == result.get("proxy") and item.get("exit_ip") == result.get("exit_ip"):
                item.update(result)
                break
        snapshot = [dict(item) for item in run_results]
        if proxy_check_state.get("run_id") == run_id:
            current = proxy_check_state.get("results", [])
            for item in current:
                if item.get("proxy") == result.get("proxy") and item.get("exit_ip") == result.get("exit_ip"):
                    item.update(result)
                    break
            proxy_check_state["geo_pending"] = max(0, proxy_check_state.get("geo_pending", 0) - 1)
            if not proxy_check_state.get("running") and proxy_check_state["geo_pending"] == 0:
                proxy_check_state["message"] = "检测完成"
    write_proxy_check_results(run_dir, snapshot)


def run_proxy_check(run_id, proxies, timeout, max_workers):
    global proxy_check_state
    run_dir = DATA_DIR / ("proxy-" + run_id)
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "success.txt").write_text("", encoding="utf-8")
    (run_dir / "results.txt").write_text("", encoding="utf-8")
    results = []
    try:
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = [executor.submit(check_exit_ip, item, timeout) for item in proxies]
            for future in as_completed(futures):
                if proxy_check_stop_event.is_set() and not future.running():
                    future.cancel()
                if future.cancelled():
                    continue
                result = future.result()
                results.append(result)
                results.sort(key=lambda x: (not x["success"], x["latency"]))
                with proxy_check_lock:
                    proxy_check_state["results"] = results.copy()
                    proxy_check_state["completed"] += 1
                    proxy_check_state["success_count"] = sum(1 for x in results if x["success"])
                    if result["success"]:
                        proxy_check_state["geo_pending"] = proxy_check_state.get("geo_pending", 0) + 1
                    snapshot = [dict(item) for item in results]
                write_proxy_check_results(run_dir, snapshot)
                if result["success"]:
                    with (run_dir / "success.txt").open("a", encoding="utf-8") as f:
                        f.write(result["proxy"] + "\n")
                    geo_future = geo_executor.submit(lookup_exit_ip_geo, result["exit_ip"])
                    geo_future.add_done_callback(
                        lambda done, item=result, items=results: apply_geo_result(done, item, run_id, run_dir, items)
                    )
        with proxy_check_lock:
            proxy_check_state["running"] = False
            if proxy_check_stop_event.is_set():
                proxy_check_state["message"] = "测试已停止"
            elif proxy_check_state.get("geo_pending", 0):
                proxy_check_state["message"] = "代理检测完成，归属地和 IP 类型正在后台补充"
            else:
                proxy_check_state["message"] = "检测完成"
    finally:
        with proxy_check_lock:
            proxy_check_state["running"] = False


@app.get("/api/proxy-check/status")
@login_required
def api_proxy_check_status():
    with proxy_check_lock:
        return jsonify(dict(proxy_check_state))


@app.post("/api/proxy-check/start")
@login_required
def api_proxy_check_start():
    global proxy_check_thread, proxy_check_state
    if not verify_csrf():
        return jsonify({"error": "CSRF 验证失败，请刷新页面"}), 400
    if proxy_check_thread and proxy_check_thread.is_alive():
        return jsonify({"error": "代理有效性检测任务正在运行"}), 409
    if worker_thread and worker_thread.is_alive():
        return jsonify({"error": "直播源代理检测正在运行，请先结束该任务"}), 409
    data = request.get_json(silent=True) or {}
    proxies = parse_lines(data.get("proxies"))
    if not proxies:
        return jsonify({"error": "请至少填写一个代理地址"}), 400
    if len(proxies) > 2000:
        return jsonify({"error": "单次最多检测 2000 个代理"}), 400
    try:
        # 先校验全部格式，避免任务启动后才发现输入错误。
        for item in proxies:
            normalize_check_proxy(item)
        timeout = max(2, min(30, int(data.get("timeout", 8))))
        max_workers = max(1, min(50, int(data.get("max_workers", 20))))
    except (ValueError, TypeError) as exc:
        return jsonify({"error": f"参数错误：{exc}"}), 400
    run_id = datetime.now().strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
    proxy_check_stop_event.clear()
    with proxy_check_lock:
        proxy_check_state = {
            "running": True, "run_id": run_id, "total": len(proxies),
            "completed": 0, "success_count": 0, "results": [], "message": "正在检测代理出口 IP", "geo_pending": 0,
        }
    proxy_check_thread = threading.Thread(
        target=run_proxy_check, args=(run_id, proxies, timeout, max_workers), daemon=True
    )
    proxy_check_thread.start()
    return jsonify({"ok": True, "run_id": run_id})


@app.post("/api/proxy-check/stop")
@login_required
def api_proxy_check_stop():
    if not verify_csrf():
        return jsonify({"error": "CSRF 验证失败"}), 400
    with proxy_check_lock:
        if not proxy_check_state["running"]:
            return jsonify({"error": "当前没有运行中的代理检测任务"}), 400
        proxy_check_state["message"] = "正在停止，等待当前网络请求结束"
    proxy_check_stop_event.set()
    return jsonify({"ok": True})


@app.get("/api/proxy-check/download/<kind>")
@login_required
def api_proxy_check_download(kind):
    if kind not in ("success.txt", "results.txt"):
        abort(404)
    with proxy_check_lock:
        run_id = proxy_check_state.get("run_id")
    if not run_id:
        abort(404)
    path = DATA_DIR / ("proxy-" + run_id) / kind
    if not path.is_file():
        abort(404)
    return send_file(path, as_attachment=True, download_name="proxy-" + kind, mimetype="text/plain; charset=utf-8")


@app.route("/")
@login_required
def index():
    return render_template("index.html")


@app.route("/login", methods=["GET", "POST"])
def login():
    error = None
    if request.method == "POST":
        if not verify_csrf():
            error = "请求验证失败，请刷新页面后重试"
        else:
            username = request.form.get("username", "")
            password = request.form.get("password", "")
            if hmac.compare_digest(username, APP_USERNAME) and check_password_hash(APP_PASSWORD_HASH, password):
                session.clear()
                session["authenticated"] = True
                session.permanent = True
                csrf_token()
                return redirect(request.args.get("next") or url_for("index"))
            error = "用户名或密码错误"
    return render_template("login.html", error=error)


@app.post("/logout")
@login_required
def logout():
    if not verify_csrf():
        abort(400)
    session.clear()
    return redirect(url_for("login"))


@app.get("/api/status")
@login_required
def api_status():
    with state_lock:
        snapshot = dict(state)
        snapshot["results"] = [
            {k: v for k, v in item.items() if k != "results"}
            for item in state["results"]
        ]
    return jsonify(snapshot)


@app.post("/api/start")
@login_required
def api_start():
    global worker_thread, state
    if not verify_csrf():
        return jsonify({"error": "CSRF 验证失败，请刷新页面"}), 400
    if worker_thread and worker_thread.is_alive():
        return jsonify({"error": "当前已有测试任务正在运行"}), 409
    if proxy_check_thread and proxy_check_thread.is_alive():
        return jsonify({"error": "代理有效性检测正在运行，请先结束该任务"}), 409

    data = request.get_json(silent=True) or {}
    urls = parse_lines(data.get("urls"))
    proxies = parse_lines(data.get("proxies"))
    if not urls:
        return jsonify({"error": "请至少填写一个直播源 URL"}), 400
    if not proxies:
        return jsonify({"error": "请至少填写一个代理"}), 400

    for url in urls:
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            return jsonify({"error": f"直播源 URL 格式不正确：{url}"}), 400
    for proxy in proxies:
        parsed = urlparse(proxy)
        if parsed.scheme.lower() not in ("socks5", "socks5h", "http", "https") or not parsed.netloc:
            return jsonify({"error": f"代理格式不正确：{proxy}"}), 400

    try:
        headers = {}
        ua = (data.get("user_agent") or "").strip()
        referer = (data.get("referer") or "").strip()
        origin = (data.get("origin") or "").strip()
        cookie = (data.get("cookie") or "").strip()
        if ua:
            headers["User-Agent"] = ua
        if referer:
            headers["Referer"] = referer
        if origin:
            headers["Origin"] = origin
        if cookie:
            headers["Cookie"] = cookie
        for name, value in parse_custom_headers(data.get("custom_headers")).items():
            headers[name] = value

        timeout = max(1, min(60, int(data.get("timeout", 2))))
        max_workers = max(1, min(100, int(data.get("max_workers", 20))))
        max_mb = max(0.1, min(20, float(data.get("max_mb", 2))))
        options = {
            "timeout": timeout,
            "max_workers": max_workers,
            "max_bytes": int(max_mb * 1024 * 1024),
            "allow_redirects": bool(data.get("allow_redirects", True)),
        }
    except (ValueError, TypeError) as exc:
        return jsonify({"error": f"参数错误：{exc}"}), 400

    run_id = datetime.now().strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
    stop_event.clear()
    with state_lock:
        state = {
            "running": True, "run_id": run_id,
            "started_at": datetime.now(timezone.utc).isoformat(),
            "finished_at": None, "total_proxies": len(proxies),
            "completed_proxies": 0, "total_urls": len(urls),
            "success_count": 0, "results": [], "message": "正在测试",
        }
    worker_thread = threading.Thread(
        target=run_tests,
        args=(run_id, proxies, urls, headers, options, data.get("browser_ua", "")),
        daemon=True,
    )
    worker_thread.start()
    return jsonify({"ok": True, "run_id": run_id})


@app.post("/api/stop")
@login_required
def api_stop():
    if not verify_csrf():
        return jsonify({"error": "CSRF 验证失败"}), 400
    with state_lock:
        if not state["running"]:
            return jsonify({"error": "当前没有运行中的任务"}), 400
        state["message"] = "正在停止，等待当前网络请求结束"
    stop_event.set()
    return jsonify({"ok": True})


@app.get("/api/download/<kind>")
@login_required
def download_result(kind):
    if kind not in ("success.txt", "results.txt"):
        abort(404)
    with state_lock:
        run_id = state.get("run_id")
    if not run_id:
        abort(404)
    path = DATA_DIR / run_id / kind
    if not path.is_file():
        abort(404)
    return send_file(path, as_attachment=True, download_name=kind, mimetype="text/plain; charset=utf-8")


@app.get("/health")
def health():
    return jsonify({"ok": True})


if __name__ == "__main__":
    # 仅供本机开发测试；生产环境请使用 Gunicorn + Apache。
    app.run(host="127.0.0.1", port=5000, debug=False, threaded=True)
