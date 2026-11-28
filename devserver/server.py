#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""NovaForge 临时后端（dev server）

用途：在 Home Assistant 不可用时（虚拟机内存不足等），让微信小程序
      NovaForge 仍能完整跑通「填地址 -> 微信登录 -> 首页 -> 控制 -> AI」全链路。

特点：
  - 纯 Python 标准库，零依赖
  - 接口路径与响应结构与 custom_components/novaforge/account.py 完全一致
  - 数据落 dev_data.json（账号、会话、实体状态），重启不丢
  - config.json 里 wx_appsecret 为空时自动进入 mock 微信登录，无需 AppSecret 也能跑通

坐标切换：
  临时后端 = http://127.0.0.1:8800
  真 HA    = http://<HA地址>:8123
  小程序端只改登录页填的地址，代码不动。
"""

import hashlib
import json
import os
import re
import secrets
import sys
import threading
import time
import uuid
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
DATA_PATH = os.path.join(BASE_DIR, "dev_data.json")

SESSION_TTL = 30 * 24 * 3600
WX_SESSION_URL = "https://api.weixin.qq.com/sns/jscode2session"

DEFAULT_CONFIG = {
    "host": "0.0.0.0",
    "port": 8800,
    "ha_name": "NovaForge 临时家庭",
    "wx_appid": "wx4a3270a50e9115dd",
    "wx_appsecret": "",
    "mock_wx": True,
}

WX_ERRORS = {
    -1: "微信服务器繁忙，请稍后重试",
    40013: "AppID 不合法，请检查开发者工具与 config.json 是否同一个号",
    40029: "登录凭证已失效，请重新点击登录",
    40163: "登录凭证已被使用，请重新点击登录",
    40226: "该微信账号被判定为高风险，暂时无法登录",
    45011: "登录过于频繁，请稍后再试",
}

DEFAULT_ENTITIES = [
    {"id": "light.living_room", "name": "客厅主灯", "domain": "light", "state": "on"},
    {"id": "light.bedroom", "name": "卧室吸顶灯", "domain": "light", "state": "off"},
    {"id": "switch.desk", "name": "书桌插座", "domain": "switch", "state": "on"},
    {"id": "climate.living_room", "name": "客厅空调", "domain": "climate", "state": "cool"},
    {"id": "cover.bedroom", "name": "卧室窗帘", "domain": "cover", "state": "closed"},
    {"id": "fan.study", "name": "书房循环扇", "domain": "fan", "state": "off"},
    {"id": "vacuum.robot", "name": "扫地机器人", "domain": "vacuum", "state": "idle"},
    {"id": "lock.front_door", "name": "入户门锁", "domain": "lock", "state": "locked"},
    {"id": "media_player.tv", "name": "客厅电视", "domain": "media_player", "state": "playing"},
    {"id": "sensor.living_temp", "name": "客厅温度", "domain": "sensor", "state": "26.4", "unit": "°C"},
    {"id": "sensor.living_hum", "name": "客厅湿度", "domain": "sensor", "state": "48", "unit": "%"},
    {"id": "person.owner", "name": "我的位置", "domain": "person", "state": "home"},
]

DEFAULT_SCENES = [
    {"id": "scene.movie", "name": "观影模式"},
    {"id": "scene.sleep", "name": "晚安"},
    {"id": "scene.leave", "name": "离家布防"},
    {"id": "scene.morning", "name": "起床唤醒"},
]

DEFAULT_AUTOMATIONS = [
    {"id": "automation.night_light", "name": "夜间人体感应开灯", "state": "on"},
    {"id": "automation.temp_guard", "name": "温度高于 30°C 开空调", "state": "on"},
    {"id": "automation.door_alert", "name": "门磁异常提醒", "state": "off"},
    {"id": "automation.plant", "name": "土壤缺水提醒", "state": "on"},
]

TENCENT_SERVICES = {
    "knowledge_base": {"label": "腾讯知识库", "description": "AI 问答时检索你的私有知识库", "configured": False, "planned": False},
    "docs": {"label": "腾讯文档", "description": "读取在线文档/表格/幻灯片，交给 AI 总结分析", "configured": False, "planned": False},
    "meeting": {"label": "腾讯会议", "description": "创建会议、查询会议列表、获取入会链接", "configured": False, "planned": False},
    "ocr": {"label": "腾讯云 OCR", "description": "图片文字识别", "configured": False, "planned": True},
    "translate": {"label": "腾讯翻译君", "description": "多语言文本翻译", "configured": False, "planned": True},
    "map": {"label": "腾讯位置服务", "description": "定位与到家/离家自动化", "configured": False, "planned": True},
    "cos": {"label": "腾讯云 COS", "description": "附件与固件包分发", "configured": False, "planned": True},
    "wecom": {"label": "企业微信", "description": "设备告警推送到企业微信", "configured": False, "planned": True},
}

DOMAIN_SERVICE_STATES = {
    "lock": {"lock": "locked", "unlock": "unlocked"},
    "cover": {"open_cover": "open", "close_cover": "closed", "stop_cover": "closed"},
    "climate": {"turn_on": "cool", "turn_off": "off"},
    "media_player": {"turn_on": "playing", "turn_off": "paused", "media_play": "playing", "media_pause": "paused"},
    "vacuum": {"turn_on": "on", "turn_off": "idle", "start": "on", "stop": "idle", "return_to_base": "idle"},
}

_lock = threading.Lock()


def log(msg):
    print("[%s] %s" % (time.strftime("%H:%M:%S"), msg), flush=True)


def mask_openid(openid):
    v = str(openid or "")
    if not v:
        return ""
    if len(v) <= 8:
        return v[:2] + "****"
    return v[:4] + "****" + v[-4:]


def load_config():
    cfg = dict(DEFAULT_CONFIG)
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                cfg.update(json.load(f) or {})
        except Exception as err:
            log("config.json 读取失败，使用默认配置: %s" % err)
    return cfg


def empty_data():
    return {"wx_index": {}, "accounts": {}, "sessions": {}, "entities": {}, "devices": [], "meetings": []}


def load_data():
    data = empty_data()
    if os.path.exists(DATA_PATH):
        try:
            with open(DATA_PATH, "r", encoding="utf-8") as f:
                stored = json.load(f) or {}
            for key in data:
                if key in stored:
                    data[key] = stored[key]
        except Exception as err:
            log("dev_data.json 读取失败，重新开始: %s" % err)
    for item in DEFAULT_ENTITIES:
        data["entities"].setdefault(item["id"], item["state"])
    return data


DATA = load_data()


def save_data():
    try:
        tmp = DATA_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(DATA, f, ensure_ascii=False, indent=2)
        os.replace(tmp, DATA_PATH)
    except Exception as err:
        log("保存 dev_data.json 失败: %s" % err)


def entity_snapshot():
    items = []
    for item in DEFAULT_ENTITIES:
        row = dict(item)
        row["state"] = DATA["entities"].get(item["id"], item["state"])
        items.append(row)
    return items


def create_session(account_key, provider, name, extra=None):
    account = DATA["accounts"].get(account_key) or {"createdAt": int(time.time())}
    account.update({"provider": provider, "name": name or account.get("name") or ""})
    if extra:
        account.update(extra)
    DATA["accounts"][account_key] = account

    now = int(time.time())
    expires_at = now + SESSION_TTL
    token = secrets.token_urlsafe(32)
    DATA["sessions"][token] = {"email": account_key, "provider": provider, "at": now, "expiresAt": expires_at}
    save_data()
    return {"ok": True, "token": token, "expiresAt": expires_at, "account": account}


def session_key(token):
    item = DATA["sessions"].get(token or "")
    if not item:
        return None
    expires_at = int(item.get("expiresAt") or 0) or int(item["at"]) + SESSION_TTL
    if expires_at < time.time():
        DATA["sessions"].pop(token, None)
        save_data()
        return None
    return item["email"]


def wx_jscode2session(appid, secret, code):
    query = urllib.parse.urlencode(
        {"appid": appid, "secret": secret, "js_code": code, "grant_type": "authorization_code"}
    )
    try:
        with urllib.request.urlopen(WX_SESSION_URL + "?" + query, timeout=15) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.URLError as err:
        return {"errcode": -2, "errmsg": "连不上微信服务器：%s" % err}
    except Exception as err:
        return {"errcode": -3, "errmsg": "微信返回无法解析：%s" % err}


def do_wx_login(payload):
    code = str(payload.get("code") or "").strip()
    if not code:
        return {"ok": False, "error": "缺少微信登录凭证，请重新点击登录"}

    appid = str(CFG.get("wx_appid") or "").strip()
    secret = str(CFG.get("wx_appsecret") or "").strip()
    mock = bool(CFG.get("mock_wx", True)) or not secret

    if mock:
        openid = "mock_" + hashlib.sha1((appid or "noforge").encode("utf-8")).hexdigest()[:20]
        unionid = ""
        log("微信登录（mock 模式，未配置 AppSecret）openid=%s" % mask_openid(openid))
    else:
        data = wx_jscode2session(appid, secret, code)
        openid = str(data.get("openid") or "").strip()
        if not openid:
            try:
                errcode = int(data.get("errcode") or 0)
            except (TypeError, ValueError):
                errcode = 0
            log("jscode2session 失败 errcode=%s errmsg=%s" % (errcode, data.get("errmsg")))
            return {
                "ok": False,
                "errcode": errcode,
                "error": WX_ERRORS.get(errcode) or "微信登录失败（%s）：%s" % (errcode or "未知错误", data.get("errmsg") or "请重新点击登录"),
            }
        unionid = str(data.get("unionid") or "")
        log("微信登录成功 openid=%s" % mask_openid(openid))

    index = DATA["wx_index"]
    account_id = index.get(openid)
    if not account_id:
        account_id = uuid.uuid4().hex
        index[openid] = account_id
        log("新建微信账号 %s" % account_id)

    result = create_session(
        "wx:" + account_id,
        provider="wechat",
        name="微信用户",
        extra={
            "id": account_id,
            "wechat": {
                "openid": openid,
                "unionid": unionid,
                "appid": appid,
                "mock": mock,
                "lastLoginAt": int(time.time()),
            },
        },
    )
    result["openidMasked"] = mask_openid(openid)
    result["ha"] = CFG.get("ha_name") or "NovaForge 临时家庭"
    result["mock"] = mock
    result["account"]["id"] = account_id
    return result


def do_service(payload):
    domain = str(payload.get("domain") or "")
    service = str(payload.get("service") or "")
    body = payload.get("data") or {}
    entity_id = str(body.get("entity_id") or "")

    for scene in DEFAULT_SCENES:
        if scene["id"] == entity_id and domain == "scene":
            log("执行场景 %s" % entity_id)
            return {"ok": True, "scene": entity_id}

    for auto in DEFAULT_AUTOMATIONS:
        if auto["id"] == entity_id and domain == "automation":
            new_state = "on" if service in ("turn_on", "trigger") else "off"
            return {"ok": True, "entity": {"id": entity_id, "state": new_state}}

    if not entity_id:
        return {"ok": False, "error": "缺少 entity_id"}

    current = DATA["entities"].get(entity_id)
    if current is None:
        return {"ok": False, "error": "没有这个实体：%s" % entity_id}

    mapping = DOMAIN_SERVICE_STATES.get(domain)
    if mapping and service in mapping:
        new_state = mapping[service]
    elif service == "toggle":
        new_state = "off" if current in ("on", "open", "locked", "playing") else "on"
    elif service == "turn_on":
        new_state = "on"
    elif service == "turn_off":
        new_state = "off"
    else:
        new_state = current

    DATA["entities"][entity_id] = new_state
    save_data()
    log("控制 %s -> %s (%s.%s)" % (entity_id, new_state, domain, service))
    return {"ok": True, "entity": {"id": entity_id, "state": new_state}}


def do_chat(payload):
    text = str(payload.get("text") or "").strip()
    attachments = payload.get("attachments") or []
    suffix = "\n\n（已接收 %d 个附件，正式版会在此解析）" % len(attachments) if attachments else ""

    if re.search(r"开.*灯|灯.*开", text):
        DATA["entities"]["light.living_room"] = "on"
        save_data()
        reply = "已打开客厅主灯。"
    elif re.search(r"关.*灯|灯.*关", text):
        DATA["entities"]["light.living_room"] = "off"
        save_data()
        reply = "客厅主灯已关闭。"
    elif re.search(r"空调|温度", text):
        reply = "客厅现在 %s°C，空调制冷中。" % DATA["entities"].get("sensor.living_temp", "26.4")
    elif re.search(r"场景|观影|晚安", text):
        reply = "已执行「观影模式」：主灯调暗、窗帘关闭、电视打开。"
    elif not text:
        reply = "收到，不过这次没有文字内容。"
    else:
        reply = "这是临时后端的回复：%s。接入真实模型后这里会换成 AI 的答案。" % text[:40]

    model = str(payload.get("model") or "qwen")
    return {"ok": True, "reply": reply + suffix, "model": model, "mock": True}


def do_attachment(raw_body):
    name = "attachment"
    match = re.search(rb'filename="([^"]*)"', raw_body[:4096] or b"")
    if match:
        try:
            name = match.group(1).decode("utf-8", "ignore") or name
        except Exception:
            pass
    ext = os.path.splitext(name)[1].lower()
    kind = "image" if ext in (".png", ".jpg", ".jpeg", ".webp", ".gif", ".heic") else "file"
    return {
        "ok": True,
        "attachment": {
            "id": "dev-" + uuid.uuid4().hex[:12],
            "name": name,
            "type": kind,
            "mime": "application/octet-stream",
        },
    }


CFG = load_config()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "NovaForgeDev/1.0"

    def log_message(self, fmt, *args):
        return

    def _send(self, obj, status=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.send_header("Access-Control-Allow-Methods", "GET,POST,OPTIONS")
        self.end_headers()
        self.wfile.write(body)

    def _read_body(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            length = 0
        return self.rfile.read(length) if length > 0 else b""

    def _payload(self, raw):
        if not raw:
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _token(self):
        auth = self.headers.get("Authorization", "")
        return auth[7:].strip() if auth.lower().startswith("bearer ") else ""

    def do_OPTIONS(self):
        self._send({"ok": True})

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")

    def _handle(self, method):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        raw = self._read_body() if method == "POST" else b""
        payload = self._payload(raw)

        if path == "/" or path == "/health":
            self._send({"ok": True, "app": "novaforge-dev", "name": CFG.get("ha_name"), "mock_wx": bool(CFG.get("mock_wx")) or not CFG.get("wx_appsecret")})
            return

        match = re.match(r"^/api/novaforge/(account|mobile)/([\w\-]+)$", path)
        if not match:
            self._send({"ok": False, "error": "not found"}, 404)
            return

        scope, action = match.group(1), match.group(2)
        log("%s %s/%s" % (method, scope, action))

        if scope == "account":
            if action == "ping" and method == "GET":
                self._send({"ok": True, "app": "novaforge", "name": CFG.get("ha_name") or "NovaForge 临时家庭"})
                return
            if method == "POST" and action == "wx-login":
                with _lock:
                    self._send(do_wx_login(payload))
                return
            if method == "POST" and action == "logout":
                with _lock:
                    DATA["sessions"].pop(self._token(), None)
                    save_data()
                self._send({"ok": True})
                return
            self._send({"ok": False, "error": "unknown action"}, 404)
            return

        key = session_key(self._token())
        if not key:
            self._send({"ok": False, "error": "登录已失效"}, 401)
            return

        if method == "GET":
            if action == "bootstrap":
                self._send({
                    "ok": True,
                    "name": CFG.get("ha_name") or "NovaForge 临时家庭",
                    "entities": entity_snapshot(),
                    "scenes": DEFAULT_SCENES,
                    "automations": DEFAULT_AUTOMATIONS,
                })
                return
            if action == "me":
                account = DATA["accounts"].get(key) or {}
                self._send({"ok": True, "account": dict(account, email=key), "ha": CFG.get("ha_name")})
                return
            if action == "capabilities":
                self._send({
                    "ok": True,
                    "models": {"qwen": True, "mimo": True, "deepseek": True, "glm": True, "doubao": True, "kimi": True, "hunyuan": True},
                    "knowledgeBase": False,
                    "tencent": TENCENT_SERVICES,
                    "mock": True,
                })
                return
            if action == "tencent":
                self._send({"ok": True, "services": TENCENT_SERVICES})
                return
            self._send({"ok": False, "error": "unknown action"}, 404)
            return

        if action == "service":
            with _lock:
                self._send(do_service(payload))
            return
        if action == "chat":
            with _lock:
                self._send(do_chat(payload))
            return
        if action == "logout":
            with _lock:
                DATA["sessions"].pop(self._token(), None)
                save_data()
            self._send({"ok": True})
            return
        if action == "attachment":
            self._send(do_attachment(raw))
            return
        if action == "scan":
            self._send({"ok": True, "subnet": "192.168.1.", "devices": [{"name": "NovaForge-ESP32 开发板", "host": "192.168.1.66", "port": 80}]})
            return
        if action == "add-device":
            device = {"name": "NovaForge-ESP32 开发板", "host": str(payload.get("host") or ""), "port": payload.get("port") or 80}
            with _lock:
                DATA["devices"].append(device)
                save_data()
            self._send({"ok": True, "device": device})
            return
        if action == "tencent-meeting":
            now = int(time.time())
            meeting = {
                "id": "dev-" + uuid.uuid4().hex[:10],
                "code": "888 666 123",
                "subject": str(payload.get("subject") or "NovaForge 会议"),
                "start_time": payload.get("start_time") or now + 600,
                "end_time": payload.get("end_time") or now + 4200,
                "join_url": "https://meeting.tencent.com/dm/dev",
                "status": "scheduled",
            }
            with _lock:
                DATA["meetings"].insert(0, meeting)
                save_data()
            self._send({"ok": True, "meeting": meeting})
            return
        if action == "tencent-meetings":
            self._send({"ok": True, "meetings": DATA["meetings"], "total": len(DATA["meetings"])})
            return
        if action == "tencent-meeting-cancel":
            mid = str(payload.get("meeting_id") or "")
            with _lock:
                DATA["meetings"] = [m for m in DATA["meetings"] if m.get("id") != mid]
                save_data()
            self._send({"ok": True})
            return
        if action == "tencent-doc":
            self._send({
                "ok": True,
                "doc": {
                    "id": "dev-doc",
                    "title": "NovaForge 临时文档",
                    "type": "doc",
                    "content": "这是临时后端返回的文档正文。\n\n接入真实腾讯文档后，这里会显示原文档内容。",
                    "truncated": False,
                },
            })
            return
        if action in ("tencent-doc-auth", "tencent-meeting-cancel"):
            self._send({"ok": True, "authorizeUrl": "https://docs.qq.com/oauth/v2/authorize?dev=1"})
            return

        self._send({"ok": True})


def main():
    host = str(CFG.get("host") or "0.0.0.0")
    port = int(CFG.get("port") or 8800)
    mock = bool(CFG.get("mock_wx", True)) or not str(CFG.get("wx_appsecret") or "").strip()

    print("=" * 58)
    print(" NovaForge 临时后端")
    print("=" * 58)
    print("  监听       : http://%s:%s" % (host, port))
    print("  小程序填地址: http://127.0.0.1:%s" % port)
    print("  微信 AppID : %s" % (CFG.get("wx_appid") or "(未配置)"))
    print("  登录模式   : %s" % ("MOCK（未配置 AppSecret，任意 code 都能登录）" if mock else "真实 jscode2session"))
    print("  数据文件   : %s" % DATA_PATH)
    print("-" * 58)
    print("  改完 config.json 需重启本服务")
    print("  按 Ctrl+C 停止")
    print("=" * 58)

    server = ThreadingHTTPServer((host, port), Handler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
