"""腾讯生态统一接入层。

目标：把腾讯系产品逐个原生接入 NovaForge，手机端（App / 小程序）
无需接触任何密钥，全部经由 HA 扩展代理调用。

本次落地：
- 腾讯文档（OAuth2 + REST，docs.qq.com 开放平台）
- 腾讯会议（REST + HMAC-SHA256 签名，api.meeting.qq.com）
- 腾讯知识库已在 ai_gateway.py 中接入，本模块只负责上报其配置状态。

后续要接入更多腾讯产品（OCR、翻译、位置服务、企业微信等），
只需要：
1. 在 TENCENT_SERVICES 中登记一条目录；
2. 写一个对应的 client 或在 TencentEcosystem 中加一个方法；
3. 在 config_flow 的 defaults 中补充配置字段。

所有 client 的构造函数只接收 hass 与配置字典，配置来自
entry.options["ai"]（与 AI 模型密钥同一处管理）。
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import re
import secrets
import time
from typing import Any

import aiohttp

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

# ---------------------------------------------------------------------------
# 腾讯产品目录：label 给手机端展示，fields 为扩展端配置项，planned 表示待接入
# ---------------------------------------------------------------------------
TENCENT_SERVICES: dict[str, dict[str, Any]] = {
    "knowledge_base": {
        "label": "腾讯知识库",
        "description": "AI 问答时检索你的私有知识库",
        "fields": ["tencent_secret_id", "tencent_secret_key", "tencent_knowledge_base_id"],
    },
    "docs": {
        "label": "腾讯文档",
        "description": "读取在线文档/表格/幻灯片，交给 AI 总结分析",
        "fields": ["docs_client_id", "docs_client_secret", "docs_access_token"],
    },
    "meeting": {
        "label": "腾讯会议",
        "description": "创建会议、查询会议列表、获取入会链接",
        "fields": ["meeting_secret_id", "meeting_secret_key", "meeting_user_id"],
    },
    # ---- 以下已预留目录，后续逐个接入 ----
    "ocr": {
        "label": "腾讯云 OCR",
        "description": "图片文字识别，证件/票据/通用印刷体",
        "fields": ["tencent_secret_id", "tencent_secret_key"],
        "planned": True,
    },
    "translate": {
        "label": "腾讯翻译君",
        "description": "多语言文本翻译",
        "fields": ["tencent_secret_id", "tencent_secret_key"],
        "planned": True,
    },
    "map": {
        "label": "腾讯位置服务",
        "description": "定位、逆地址解析、到家/离家自动化",
        "fields": ["map_key"],
        "planned": True,
    },
    "cos": {
        "label": "腾讯云 COS",
        "description": "对象存储，用于附件与固件包分发",
        "fields": ["tencent_secret_id", "tencent_secret_key", "cos_bucket"],
        "planned": True,
    },
    "wecom": {
        "label": "企业微信",
        "description": "设备告警推送到企业微信",
        "fields": ["wecom_corp_id", "wecom_secret"],
        "planned": True,
    },
}

# 腾讯文档开放平台
DOCS_AUTHORIZE_URL = "https://docs.qq.com/oauth/v2/authorize"
DOCS_TOKEN_URL = "https://docs.qq.com/oauth/v2/token"
DOCS_API_BASE = "https://docs.qq.com/openapi"
DOCS_SCOPE = "scope.user.info.base"

# 腾讯会议开放 API
MEETING_API_BASE = "https://api.meeting.qq.com"

MAX_DOC_TEXT = 30_000


def docs_file_id(text: str) -> str:
    """从腾讯文档链接或裸 ID 中提取 fileID。

    支持 https://docs.qq.com/doc/XXXX、/sheet/XXXX、/slide/XXXX、
    /aio/XXXX 等形式，也允许用户直接粘贴 fileID。
    """
    raw = str(text or "").strip()
    if not raw:
        return ""
    match = re.search(r"docs\.qq\.com/(?:doc|sheet|slide|aio|pdf|mind|flow)/([A-Za-z0-9_-]+)", raw)
    if match:
        return match.group(1)
    if re.fullmatch(r"[A-Za-z0-9_-]{8,}", raw):
        return raw
    return ""


class TencentDocsClient:
    """腾讯文档 OAuth2 + REST 客户端。

    使用方式（由你在 HA 扩展配置页完成）：
    1. 在腾讯文档开放平台创建应用，拿到 client_id / client_secret；
    2. 手机端点「腾讯文档授权」打开 authorize_url，同意后会拿到 code；
    3. 扩展用 code 换 access_token / refresh_token 并保存，之后即可读文档。
    也支持直接把已有的 access_token 填进配置（跳过 OAuth）。
    """

    def __init__(self, hass: HomeAssistant, config: dict[str, Any]) -> None:
        self.hass = hass
        self.config = config

    @property
    def configured(self) -> bool:
        return bool(
            self.config.get("docs_client_id")
            and self.config.get("docs_client_secret")
            and (self.config.get("docs_access_token") or self.config.get("docs_refresh_token"))
        )

    @property
    def app_configured(self) -> bool:
        return bool(self.config.get("docs_client_id") and self.config.get("docs_client_secret"))

    def authorize_url(self, redirect_uri: str, state: str) -> str:
        from urllib.parse import urlencode

        query = urlencode({
            "client_id": str(self.config.get("docs_client_id") or ""),
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": DOCS_SCOPE,
            "state": state,
        })
        return f"{DOCS_AUTHORIZE_URL}?{query}"

    async def _token_request(self, data: dict[str, Any]) -> dict[str, Any]:
        session = async_get_clientsession(self.hass)
        payload = {
            "client_id": str(self.config.get("docs_client_id") or ""),
            "client_secret": str(self.config.get("docs_client_secret") or ""),
            **data,
        }
        try:
            async with session.post(
                DOCS_TOKEN_URL,
                data=payload,
                headers={"Accept": "application/json"},
                timeout=aiohttp.ClientTimeout(total=20),
            ) as resp:
                body = await resp.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as err:
            return {"error": f"无法连接腾讯文档：{err}"}
        if not isinstance(body, dict) or not body.get("access_token"):
            message = (body or {}).get("error_description") or (body or {}).get("error") or "授权失败"
            return {"error": f"腾讯文档授权失败：{message}"}
        return {
            "access_token": body["access_token"],
            "refresh_token": body.get("refresh_token") or "",
            "expires_in": int(body.get("expires_in") or 7200),
            "obtained_at": int(time.time()),
        }

    async def async_exchange_code(self, code: str, redirect_uri: str) -> dict[str, Any]:
        return await self._token_request({
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
        })

    async def async_refresh(self) -> dict[str, Any]:
        return await self._token_request({
            "grant_type": "refresh_token",
            "refresh_token": str(self.config.get("docs_refresh_token") or ""),
        })

    async def _request(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        token = str(self.config.get("docs_access_token") or "")
        if not token:
            return {"error": "尚未完成腾讯文档授权"}
        session = async_get_clientsession(self.hass)
        headers = kwargs.pop("headers", {})
        headers["Authorization"] = f"Bearer {token}"
        headers["Accept"] = "application/json"
        try:
            async with session.request(
                method, f"{DOCS_API_BASE}{path}", headers=headers,
                timeout=aiohttp.ClientTimeout(total=25), **kwargs,
            ) as resp:
                raw = await resp.text()
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            return {"error": f"无法连接腾讯文档：{err}"}
        try:
            data = json.loads(raw)
        except ValueError:
            return {"error": f"腾讯文档返回了无法解析的内容（HTTP {resp.status}）"}
        if resp.status == 401:
            return {"error": "腾讯文档授权已过期，请重新授权", "expired": True}
        if resp.status >= 400:
            return {"error": f"腾讯文档接口失败（HTTP {resp.status}）：{raw[:200]}"}
        return data if isinstance(data, dict) else {"data": data}

    async def async_file_info(self, file_id: str) -> dict[str, Any]:
        return await self._request("GET", f"/drive/v3/files/{file_id}")

    async def async_read(self, file_id: str) -> dict[str, Any]:
        """读取文档正文。

        先取元数据拿到标题与类型，再按文档类型读取内容；
        内容接口若因文档类型/权限不支持，会返回明确的错误说明，
        不会假装读到了内容。
        """
        info = await self.async_file_info(file_id)
        if info.get("error"):
            return {"ok": False, "error": info["error"], "expired": info.get("expired")}
        meta = info.get("data") or info
        title = str(meta.get("title") or meta.get("name") or "腾讯文档")
        doc_type = str(meta.get("type") or meta.get("docType") or "doc")

        # 智能文档/在线文档正文接口（以开放平台文档为准，路径集中在这里便于调整）
        content = await self._request("GET", f"/doc/v2/files/{file_id}/content")
        if content.get("error"):
            return {
                "ok": False,
                "error": f"已读取到文档《{title}》的信息，但正文读取失败：{content['error']}",
                "expired": content.get("expired"),
            }
        data = content.get("data") or content
        text = data.get("content") or data.get("text") or ""
        if isinstance(text, (dict, list)):
            text = json.dumps(text, ensure_ascii=False)
        text = str(text).strip()
        if not text:
            return {"ok": False, "error": f"文档《{title}》没有可读取的文本内容"}
        return {
            "ok": True,
            "doc": {
                "id": file_id,
                "title": title,
                "type": doc_type,
                "content": text[:MAX_DOC_TEXT],
                "truncated": len(text) > MAX_DOC_TEXT,
            },
        }


class TencentMeetingClient:
    """腾讯会议 REST 客户端（HMAC-SHA256 签名）。

    需要在腾讯会议开放平台创建企业自建应用，获得
    SecretId / SecretKey，并准备一个用于创建会议的 userid。
    SDK 应用还需填 SdkId（会拼进请求 URL）。
    """

    def __init__(self, hass: HomeAssistant, config: dict[str, Any]) -> None:
        self.hass = hass
        self.config = config

    @property
    def configured(self) -> bool:
        return bool(
            self.config.get("meeting_secret_id")
            and self.config.get("meeting_secret_key")
            and self.config.get("meeting_user_id")
        )

    def _signed_headers(self, method: str, uri: str, body: str) -> dict[str, str]:
        secret_id = str(self.config.get("meeting_secret_id") or "")
        secret_key = str(self.config.get("meeting_secret_key") or "")
        timestamp = str(int(time.time()))
        nonce = str(secrets.randbelow(2**31))
        header_string = f"X-TC-Key={secret_id}&X-TC-Nonce={nonce}&X-TC-Timestamp={timestamp}"
        string_to_sign = f"{method.upper()}\n{header_string}\n{uri}\n{body}"
        signature = hmac.new(
            secret_key.encode("utf-8"), string_to_sign.encode("utf-8"), hashlib.sha256
        ).hexdigest()
        return {
            "Content-Type": "application/json",
            "X-TC-Key": secret_id,
            "X-TC-Timestamp": timestamp,
            "X-TC-Nonce": nonce,
            "X-TC-Signature": signature,
            "X-TC-Registered": "1",
        }

    async def _request(self, method: str, path: str, params: dict[str, Any] | None = None,
                       payload: dict[str, Any] | None = None) -> dict[str, Any]:
        from urllib.parse import urlencode

        query = dict(params or {})
        sdk_id = str(self.config.get("meeting_sdk_id") or "")
        if sdk_id:
            query.setdefault("sdkid", sdk_id)
        query_string = urlencode(query)
        uri = path + (f"?{query_string}" if query_string else "")
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")) if payload is not None else ""
        headers = self._signed_headers(method, uri, body)
        session = async_get_clientsession(self.hass)
        try:
            async with session.request(
                method, f"{MEETING_API_BASE}{uri}",
                data=body.encode("utf-8") if body else None,
                headers=headers, timeout=aiohttp.ClientTimeout(total=25),
            ) as resp:
                raw = await resp.text()
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            return {"error": f"无法连接腾讯会议：{err}"}
        if not raw:
            return {} if resp.status < 400 else {"error": f"腾讯会议接口失败（HTTP {resp.status}）"}
        try:
            data = json.loads(raw)
        except ValueError:
            return {"error": f"腾讯会议返回了无法解析的内容（HTTP {resp.status}）"}
        if resp.status >= 400 or (isinstance(data, dict) and data.get("error_info")):
            detail = data.get("error_info") if isinstance(data, dict) else None
            message = (detail or {}).get("message") if isinstance(detail, dict) else raw[:200]
            return {"error": f"腾讯会议接口失败（HTTP {resp.status}）：{message}"}
        return data if isinstance(data, dict) else {"data": data}

    def _user_params(self) -> dict[str, Any]:
        return {"userid": str(self.config.get("meeting_user_id") or ""), "instanceid": "1"}

    async def async_create(self, subject: str, start_time: int, end_time: int,
                           invitees: list[str] | None = None) -> dict[str, Any]:
        if not self.configured:
            return {"ok": False, "error": "请先在 NovaForge 扩展中配置腾讯会议 SecretId/SecretKey/userid"}
        now = int(time.time())
        start = int(start_time or now + 600)
        end = int(end_time or start + 3600)
        if end <= start:
            return {"ok": False, "error": "结束时间必须晚于开始时间"}
        payload: dict[str, Any] = {
            "userid": str(self.config["meeting_user_id"]),
            "instanceid": "1",
            "subject": subject[:200] or "NovaForge 会议",
            "type": 0,
            "start_time": str(start),
            "end_time": str(end),
            "settings": {"mute_enable_join": True},
        }
        guests = [str(item).strip() for item in (invitees or []) if str(item).strip()]
        if guests:
            payload["invitees"] = [{"userid": item} for item in guests[:20]]
        result = await self._request("POST", "/v1/meetings", self._user_params(), payload)
        if result.get("error"):
            return {"ok": False, "error": result["error"]}
        meetings = result.get("meeting_info_list") or []
        info = meetings[0] if meetings else result
        return {
            "ok": True,
            "meeting": {
                "id": str(info.get("meeting_id") or ""),
                "code": str(info.get("meeting_code") or ""),
                "subject": info.get("subject") or subject,
                "start_time": start,
                "end_time": end,
                "join_url": info.get("join_url") or "",
            },
        }

    async def async_list(self, page: int = 1, size: int = 10) -> dict[str, Any]:
        if not self.configured:
            return {"ok": False, "error": "请先在 NovaForge 扩展中配置腾讯会议"}
        params = {**self._user_params(), "page": str(max(1, page)), "page_size": str(min(50, max(1, size)))}
        result = await self._request("GET", "/v1/meetings", params)
        if result.get("error"):
            return {"ok": False, "error": result["error"]}
        items = []
        for info in result.get("meeting_info_list") or []:
            items.append({
                "id": str(info.get("meeting_id") or ""),
                "code": str(info.get("meeting_code") or ""),
                "subject": info.get("subject") or "腾讯会议",
                "start_time": int(info.get("start_time") or 0),
                "end_time": int(info.get("end_time") or 0),
                "join_url": info.get("join_url") or "",
                "status": info.get("status") or "",
            })
        return {"ok": True, "meetings": items, "total": int(result.get("total_count") or len(items))}

    async def async_cancel(self, meeting_id: str) -> dict[str, Any]:
        if not self.configured:
            return {"ok": False, "error": "请先在 NovaForge 扩展中配置腾讯会议"}
        if not meeting_id:
            return {"ok": False, "error": "缺少会议 ID"}
        payload = {"userid": str(self.config["meeting_user_id"]), "instanceid": "1", "reason": "NovaForge 取消"}
        result = await self._request("POST", f"/v1/meetings/{meeting_id}/cancel", self._user_params(), payload)
        if result.get("error"):
            return {"ok": False, "error": result["error"]}
        return {"ok": True}


class TencentEcosystem:
    """腾讯生态门面：状态汇总 + 文档 + 会议，供 AccountHub 调用。"""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry

    @property
    def config(self) -> dict[str, Any]:
        return dict(self.entry.options.get("ai") or self.entry.data.get("ai") or {})

    @property
    def docs(self) -> TencentDocsClient:
        return TencentDocsClient(self.hass, self.config)

    @property
    def meeting(self) -> TencentMeetingClient:
        return TencentMeetingClient(self.hass, self.config)

    def status(self) -> dict[str, Any]:
        """只暴露「是否已配置」，绝不下发任何密钥或令牌。"""
        config = self.config
        services: dict[str, Any] = {}
        for key, item in TENCENT_SERVICES.items():
            configured = all(config.get(field) for field in item["fields"])
            if key == "docs":
                configured = self.docs.configured
            elif key == "meeting":
                configured = self.meeting.configured
            services[key] = {
                "label": item["label"],
                "description": item["description"],
                "configured": bool(configured),
                "planned": bool(item.get("planned")),
            }
        return {"ok": True, "services": services}

    async def async_doc_auth(self, payload: dict[str, Any]) -> dict[str, Any]:
        """无 code：返回授权链接；有 code：换取令牌并写回扩展配置。"""
        client = self.docs
        if not client.app_configured:
            return {"ok": False, "error": "请先在扩展配置中填写腾讯文档 client_id / client_secret"}
        redirect_uri = str(self.config.get("docs_redirect_uri") or "").strip()
        code = str(payload.get("code") or "").strip()
        if not code:
            return {"ok": True, "authorizeUrl": client.authorize_url(redirect_uri, secrets.token_urlsafe(12))}
        tokens = await client.async_exchange_code(code, redirect_uri)
        if tokens.get("error"):
            return {"ok": False, "error": tokens["error"]}
        ai = dict(self.config)
        ai["docs_access_token"] = tokens["access_token"]
        ai["docs_refresh_token"] = tokens["refresh_token"]
        options = dict(self.entry.options)
        options["ai"] = ai
        self.hass.config_entries.async_update_entry(self.entry, options=options)
        return {"ok": True, "authorized": True}

    async def async_doc_read(self, payload: dict[str, Any]) -> dict[str, Any]:
        client = self.docs
        if not client.configured:
            return {"ok": False, "error": "腾讯文档尚未授权，请先在扩展中配置并完成授权"}
        file_id = docs_file_id(str(payload.get("url") or payload.get("file_id") or ""))
        if not file_id:
            return {"ok": False, "error": "没有识别到腾讯文档链接或文件 ID"}
        result = await client.async_read(file_id)
        if result.get("expired") and self.config.get("docs_refresh_token"):
            tokens = await client.async_refresh()
            if not tokens.get("error"):
                ai = dict(self.config)
                ai["docs_access_token"] = tokens["access_token"]
                if tokens["refresh_token"]:
                    ai["docs_refresh_token"] = tokens["refresh_token"]
                options = dict(self.entry.options)
                options["ai"] = ai
                self.hass.config_entries.async_update_entry(self.entry, options=options)
                result = await self.docs.async_read(file_id)
        return result

    async def async_meeting_create(self, payload: dict[str, Any]) -> dict[str, Any]:
        invitees = payload.get("invitees") or []
        if not isinstance(invitees, list):
            invitees = []
        return await self.meeting.async_create(
            str(payload.get("subject") or "NovaForge 会议"),
            int(payload.get("start_time") or 0),
            int(payload.get("end_time") or 0),
            [str(item) for item in invitees],
        )

    async def async_meeting_list(self, payload: dict[str, Any]) -> dict[str, Any]:
        return await self.meeting.async_list(
            int(payload.get("page") or 1), int(payload.get("size") or 10)
        )

    async def async_meeting_cancel(self, payload: dict[str, Any]) -> dict[str, Any]:
        return await self.meeting.async_cancel(str(payload.get("meeting_id") or ""))
