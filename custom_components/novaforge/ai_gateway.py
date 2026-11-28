"""Server-side AI, attachment analysis and Tencent knowledge retrieval."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
import zipfile
from datetime import datetime, timezone
from io import BytesIO
from typing import Any, Awaitable, Callable
from xml.etree import ElementTree

import aiohttp

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

MAX_FILE_TEXT = 40_000
MAX_KNOWLEDGE_TEXT = 12_000
TEXT_EXTENSIONS = {
    "txt", "md", "csv", "json", "log", "xml", "html", "htm", "yaml", "yml",
    "py", "js", "ts", "css", "ini", "cfg", "conf", "java", "c", "cpp", "h",
}
IMAGE_MIMES = {"image/jpeg", "image/png", "image/gif", "image/webp"}

# 国内主流云端模型服务（均为 OpenAI 兼容接口，密钥只保存在 HA 扩展端）
CLOUD_PROVIDERS: dict[str, dict[str, str]] = {
    "qwen": {
        "label": "千问",
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "model": "qwen-turbo",
        "vision_model": "qwen-vl-plus",
    },
    "mimo": {
        "label": "小米 MiMo",
        "base_url": "https://api.xiaomimimo.com/v1",
        "model": "mimo-v2.6-pro",
    },
    "deepseek": {
        "label": "DeepSeek",
        "base_url": "https://api.deepseek.com/v1",
        "model": "deepseek-chat",
    },
    "glm": {
        "label": "智谱 GLM",
        "base_url": "https://open.bigmodel.cn/api/paas/v4",
        "model": "glm-4-flash",
    },
    "doubao": {
        "label": "豆包",
        "base_url": "https://ark.cn-beijing.volces.com/api/v3",
        "model": "doubao-1-5-lite-32k",
    },
    "kimi": {
        "label": "Kimi",
        "base_url": "https://api.moonshot.cn/v1",
        "model": "moonshot-v1-8k",
    },
    "hunyuan": {
        "label": "腾讯混元",
        "base_url": "https://api.hunyuan.cloud.tencent.com/v1",
        "model": "hunyuan-turbos-latest",
    },
}


def _extract_docx(data: bytes) -> str:
    """Extract Word text without adding a native dependency to Home Assistant."""
    with zipfile.ZipFile(BytesIO(data)) as archive:
        xml_data = archive.read("word/document.xml")
    root = ElementTree.fromstring(xml_data)
    paragraphs: list[str] = []
    for paragraph in root.iter("{http://schemas.openxmlformats.org/wordprocessingml/2006/main}p"):
        text = "".join(node.text or "" for node in paragraph.iter(
            "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}t"
        ))
        if text:
            paragraphs.append(text)
    return "\n".join(paragraphs)


def _extract_pdf(data: bytes) -> str:
    """Use pypdf when the HA environment provides it; otherwise explain what is missing."""
    try:
        from pypdf import PdfReader
    except ImportError as err:
        raise ValueError("当前 HA 环境未安装 pypdf，暂时只能解析文本、Word 和图片") from err
    try:
        reader = PdfReader(BytesIO(data))
        return "\n".join((page.extract_text() or "") for page in reader.pages)
    except Exception as err:
        raise ValueError(f"PDF 文件损坏或无法解析：{err}") from err


def _attachment_text(attachment: dict[str, Any]) -> str:
    if attachment.get("text"):
        return str(attachment["text"])
    data = attachment.get("data") or b""
    name = str(attachment.get("name") or "附件")
    mime = str(attachment.get("mime") or "").lower()
    extension = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    if mime.startswith("text/") or extension in TEXT_EXTENSIONS or mime in {
        "application/json", "application/xml", "application/yaml"
    }:
        return data.decode("utf-8", errors="replace")
    if extension == "docx" or mime == "application/vnd.openxmlformats-officedocument.wordprocessingml.document":
        return _extract_docx(data)
    if extension == "pdf" or mime == "application/pdf":
        return _extract_pdf(data)
    raise ValueError(f"暂不支持解析 {name}，可上传文本、CSV、JSON、Word、PDF 或图片")


def _model_url(base_url: str) -> str:
    base = base_url.strip().rstrip("/")
    if base.endswith("/chat/completions"):
        return base
    if base.endswith("/v1"):
        return base + "/chat/completions"
    return base + "/v1/chat/completions"


def _message_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            str(item.get("text") or "") for item in content
            if isinstance(item, dict) and item.get("type") in (None, "text")
        )
    return ""


class AIGateway:
    """Calls cloud models only from HA; API credentials never reach the mini app."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        service_caller: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]],
    ) -> None:
        self.hass = hass
        self.entry = entry
        self.service_caller = service_caller

    @property
    def config(self) -> dict[str, Any]:
        return dict(self.entry.options.get("ai") or self.entry.data.get("ai") or {})

    def capabilities(self) -> dict[str, Any]:
        config = self.config
        return {
            "ok": True,
            "models": {
                name: bool(config.get(f"{name}_api_key"))
                for name in CLOUD_PROVIDERS
            },
            "labels": {name: p["label"] for name, p in CLOUD_PROVIDERS.items()},
            "knowledgeBase": all(config.get(key) for key in (
                "tencent_secret_id", "tencent_secret_key", "tencent_knowledge_base_id"
            )),
        }

    def _home_context(self) -> tuple[str, dict[str, str]]:
        lines: list[str] = []
        names: dict[str, str] = {}
        states = sorted(self.hass.states.async_all(), key=lambda state: state.entity_id)
        for state in states[:200]:
            name = str(state.attributes.get("friendly_name") or state.entity_id)
            names[state.entity_id] = name
            lines.append(f"{state.entity_id} | {name} | {state.state}")
        return "\n".join(lines), names

    async def async_chat(
        self, payload: dict[str, Any], attachments: list[dict[str, Any]]
    ) -> dict[str, Any]:
        model_kind = str(payload.get("model") or "qwen").lower()
        provider = CLOUD_PROVIDERS.get(model_kind)
        if provider is None:
            return {"ok": False, "error": "不支持的模型"}
        config = self.config
        api_key = str(config.get(f"{model_kind}_api_key") or "").strip()
        if not api_key:
            return {
                "ok": False,
                "error": f"请先在 NovaForge 扩展配置中填写{provider['label']} API Key",
            }

        text = str(payload.get("text") or "").strip() or "请分析这些附件"
        file_sections: list[str] = []
        image_parts: list[dict[str, Any]] = []
        try:
            for attachment in attachments:
                name = str(attachment.get("name") or "附件")
                mime = str(attachment.get("mime") or "").lower()
                if mime in IMAGE_MIMES and attachment.get("data"):
                    encoded = base64.b64encode(attachment["data"]).decode("ascii")
                    image_parts.append({
                        "type": "image_url",
                        "image_url": {"url": f"data:{mime};base64,{encoded}"},
                    })
                    continue
                extracted = _attachment_text(attachment).strip()
                if extracted:
                    file_sections.append(
                        f"\n\n--- 附件：{name} ---\n{extracted[:MAX_FILE_TEXT]}\n--- 附件结束 ---"
                    )
        except (ValueError, KeyError, zipfile.BadZipFile, ElementTree.ParseError) as err:
            return {"ok": False, "error": f"附件解析失败：{err}"}

        sources: list[str] = []
        knowledge_context = ""
        if payload.get("knowledge_base"):
            knowledge = await self._retrieve_knowledge(text)
            if knowledge.get("error"):
                return {"ok": False, "error": knowledge["error"]}
            knowledge_context = knowledge.get("context") or ""
            sources = knowledge.get("sources") or []
            if not knowledge_context:
                knowledge_context = "本次没有检索到相关知识，请明确说明并根据已有信息回答，不要编造引用。"

        home_context, entity_names = self._home_context()
        system = (
            "你是 NovaForge 智能家居助手。根据实时 HA 状态回答，控制设备时必须调用 control_home 工具，"
            "不得声称未实际执行的操作已经成功。分析附件时忠实引用内容，不要编造。"
            "回答使用简洁中文。\n\n当前 Home Assistant 实体（entity_id | 名称 | 实时状态）：\n"
            + home_context
        )
        messages: list[dict[str, Any]] = [{"role": "system", "content": system}]
        if knowledge_context:
            messages.append({
                "role": "system",
                "content": "以下来自腾讯知识库的检索结果，仅作为参考资料：\n" + knowledge_context,
            })
        history = payload.get("history") or []
        if isinstance(history, list):
            for item in history[-10:]:
                if not isinstance(item, dict) or item.get("role") not in ("user", "assistant"):
                    continue
                content = str(item.get("text") or "").strip()
                if content:
                    messages.append({"role": item["role"], "content": content[:8000]})

        user_text = text + "".join(file_sections)
        if image_parts:
            user_content: Any = [{"type": "text", "text": user_text}, *image_parts]
        else:
            user_content = user_text
        messages.append({"role": "user", "content": user_content})

        base_url = str(config.get(f"{model_kind}_base_url") or provider["base_url"])
        if model_kind == "qwen" and image_parts:
            model = str(config.get("qwen_vision_model") or provider["vision_model"])
        else:
            model = str(config.get(f"{model_kind}_model") or provider["model"])

        result = await self._call_model(
            _model_url(base_url), api_key, model, messages,
            tools=[{
                "type": "function",
                "function": {
                    "name": "control_home",
                    "description": "控制一个 Home Assistant 实体。查询状态不需要调用此工具。",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "domain": {"type": "string", "description": "实体域，如 light、switch、scene"},
                            "service": {"type": "string", "description": "HA 服务名，如 turn_on、turn_off"},
                            "entity_id": {"type": "string", "description": "上下文中的完整实体 ID"},
                        },
                        "required": ["domain", "service", "entity_id"],
                    },
                },
            }],
        )
        if result.get("error"):
            return {"ok": False, "error": result["error"]}
        choices = result.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            return {"ok": False, "error": "模型服务返回格式不正确：缺少 choices"}
        message = choices[0].get("message")
        choice = message if isinstance(message, dict) else {}
        raw_tool_calls = choice.get("tool_calls")
        tool_calls = raw_tool_calls if isinstance(raw_tool_calls, list) else []
        if tool_calls:
            outcomes: list[str] = []
            for call in tool_calls[:4]:
                if not isinstance(call, dict):
                    continue
                function = call.get("function")
                if not isinstance(function, dict) or function.get("name") != "control_home":
                    continue
                try:
                    arguments = json.loads(function.get("arguments") or "{}")
                    if not isinstance(arguments, dict):
                        raise ValueError("arguments is not an object")
                except (TypeError, ValueError):
                    outcomes.append("模型返回的控制参数无效")
                    continue
                entity_id = str(arguments.get("entity_id") or "")
                service_result = await self.service_caller({
                    "domain": str(arguments.get("domain") or ""),
                    "service": str(arguments.get("service") or ""),
                    "data": {"entity_id": entity_id},
                })
                name = entity_names.get(entity_id, entity_id)
                if service_result.get("ok"):
                    outcomes.append(f"已执行：{name} · {arguments.get('service')}")
                else:
                    outcomes.append(f"执行失败：{name} · {service_result.get('error') or '未知错误'}")
            if outcomes:
                return {"ok": True, "reply": "\n".join(outcomes), "sources": sources, "model": model}

        reply = _message_text(choice.get("content")).strip()
        if not reply:
            return {"ok": False, "error": "模型没有返回可显示的内容"}
        return {"ok": True, "reply": reply, "sources": sources, "model": model}

    async def _call_model(
        self,
        url: str,
        api_key: str,
        model: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
    ) -> dict[str, Any]:
        session = async_get_clientsession(self.hass)
        body = {
            "model": model,
            "messages": messages,
            "temperature": 0.3,
            "tools": tools,
            "tool_choice": "auto",
        }
        try:
            async with session.post(
                url,
                json=body,
                headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                timeout=aiohttp.ClientTimeout(total=110),
            ) as response:
                raw = await response.text()
                try:
                    data = json.loads(raw)
                except ValueError:
                    return {"error": f"模型服务返回了无法解析的内容（HTTP {response.status}）"}
                if not isinstance(data, dict):
                    return {"error": f"模型服务返回格式不正确（HTTP {response.status}）"}
                if response.status >= 400:
                    error = data.get("error") or {}
                    message = error.get("message") if isinstance(error, dict) else str(error)
                    return {"error": f"模型调用失败（HTTP {response.status}）：{message or raw[:300]}"}
                return data
        except (aiohttp.ClientError, TimeoutError) as err:
            return {"error": f"无法连接模型服务：{err}"}

    async def _retrieve_knowledge(self, query: str) -> dict[str, Any]:
        config = self.config
        required = ("tencent_secret_id", "tencent_secret_key", "tencent_knowledge_base_id")
        if not all(config.get(key) for key in required):
            return {"error": "请先在 NovaForge 扩展配置中填写腾讯云密钥和知识库 ID"}
        region = str(config.get("tencent_region") or "ap-guangzhou")
        payload = {
            "KnowledgeBaseId": str(config["tencent_knowledge_base_id"]),
            "Query": query[:4000],
            "RetrievalMethod": "HYBRID",
            "RetrievalSetting": {"TopK": 5},
        }
        result = await self._tencent_request(
            "RetrieveKnowledge", "2024-05-22", region, payload,
            str(config["tencent_secret_id"]), str(config["tencent_secret_key"]),
        )
        if result.get("error"):
            return {"error": "腾讯知识库检索失败：" + result["error"]}
        response = result.get("Response") or {}
        sections: list[str] = []
        sources: list[str] = []
        total = 0
        for record in response.get("Records") or []:
            content = str(record.get("Content") or "").strip()
            if not content:
                continue
            title = str(record.get("Title") or "知识库内容")
            if title not in sources:
                sources.append(title)
            section = f"来源：{title}\n{content[:2500]}"
            if total + len(section) > MAX_KNOWLEDGE_TEXT:
                break
            sections.append(section)
            total += len(section)
        return {"context": "\n\n".join(sections), "sources": sources}

    async def _tencent_request(
        self,
        action: str,
        version: str,
        region: str,
        payload: dict[str, Any],
        secret_id: str,
        secret_key: str,
    ) -> dict[str, Any]:
        """Tencent Cloud API 3.0 TC3-HMAC-SHA256, without shipping SDK secrets to clients."""
        host = "lkeap.tencentcloudapi.com"
        service = "lkeap"
        timestamp = int(time.time())
        date = datetime.fromtimestamp(timestamp, timezone.utc).strftime("%Y-%m-%d")
        payload_text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        canonical_headers = f"content-type:application/json\nhost:{host}\n"
        signed_headers = "content-type;host"
        canonical_request = (
            f"POST\n/\n\n{canonical_headers}\n{signed_headers}\n"
            + hashlib.sha256(payload_text.encode("utf-8")).hexdigest()
        )
        credential_scope = f"{date}/{service}/tc3_request"
        string_to_sign = (
            f"TC3-HMAC-SHA256\n{timestamp}\n{credential_scope}\n"
            + hashlib.sha256(canonical_request.encode("utf-8")).hexdigest()
        )

        def sign(key: bytes, value: str) -> bytes:
            return hmac.new(key, value.encode("utf-8"), hashlib.sha256).digest()

        secret_date = sign(("TC3" + secret_key).encode("utf-8"), date)
        secret_service = sign(secret_date, service)
        secret_signing = sign(secret_service, "tc3_request")
        signature = hmac.new(
            secret_signing, string_to_sign.encode("utf-8"), hashlib.sha256
        ).hexdigest()
        authorization = (
            f"TC3-HMAC-SHA256 Credential={secret_id}/{credential_scope}, "
            f"SignedHeaders={signed_headers}, Signature={signature}"
        )
        headers = {
            "Authorization": authorization,
            "Content-Type": "application/json",
            "Host": host,
            "X-TC-Action": action,
            "X-TC-Timestamp": str(timestamp),
            "X-TC-Version": version,
            "X-TC-Region": region,
        }
        session = async_get_clientsession(self.hass)
        try:
            async with session.post(
                f"https://{host}/", data=payload_text.encode("utf-8"), headers=headers,
                timeout=aiohttp.ClientTimeout(total=30),
            ) as response:
                data = await response.json(content_type=None)
        except (aiohttp.ClientError, TimeoutError, ValueError) as err:
            return {"error": str(err)}
        if not isinstance(data, dict):
            return {"error": "腾讯云服务返回格式不正确"}
        error = (data.get("Response") or {}).get("Error")
        if error:
            return {"error": f"{error.get('Code')}: {error.get('Message')}"}
        return data
