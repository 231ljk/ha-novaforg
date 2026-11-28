"""NovaForge 账号中枢（统一账号服务版）。

账号体系不在本地自建：注册、登录、会话续期全部由腾讯云开发 CloudBase 上的 login 云函数完成
（见 cloud_account.py）。本集成只做两件事：
- 校验云端签发的会话，再签发本 HA 的手机访问令牌；
- 把手机 App 的设备/场景数据与控制请求代理到 Home Assistant。

HTTP 接口（除标注「公开」外均需 Authorization: Bearer <HA 会话令牌>）：
  POST /api/novaforge/account/cloud-login   {email, token, tokenTs}  公开：云端账号登录本 HA
  POST /api/novaforge/account/token-login   {provider, token}        公开：GitHub 账号免地址登录（可选）
  POST /api/novaforge/account/github-start  {}                       公开：发起 GitHub Device Flow（可选）
  POST /api/novaforge/account/github-poll   {session}                公开：轮询 GitHub 授权结果（可选）
  GET  /api/novaforge/account/ping          -                        公开：连通性探测
  GET  /api/novaforge/mobile/bootstrap      设备/场景/自动化全量数据
  GET  /api/novaforge/mobile/me             当前账号与云端账号状态
  POST /api/novaforge/mobile/service        {domain, service, data}   调用 HA 服务（白名单）
  POST /api/novaforge/mobile/add-device     {host, port, token}      把开发板接入 HA
  POST /api/novaforge/mobile/logout         注销会话
"""

from __future__ import annotations

import asyncio
import json
import logging
import mimetypes
import os
import secrets
import time
from datetime import timedelta
from typing import Any
from urllib.parse import urlsplit

import aiohttp

from homeassistant.components.http import HomeAssistantView
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store

from .ai_gateway import AIGateway, IMAGE_MIMES
from .cloud_account import CloudAccount
from .const import DOMAIN, GIST_FILE, GITHUB_API, GITHUB_CLIENT_ID, GITHUB_SCOPES
from .tencent_services import TencentEcosystem

_LOGGER = logging.getLogger(__name__)

STORAGE_KEY = f"{DOMAIN}.account"
STORAGE_VERSION = 1
CLOUD_REFRESH_INTERVAL = 24 * 3600  # 每天向云函数校验并续期一次云端会话
SESSION_TTL = 90 * 86400  # 会话 90 天
OAUTH_TTL = 900
HUB_PUBLISH_INTERVAL = 15 * 60  # 每 15 分钟刷新一次自动发现信息（HA 换地址后手机也能跟上）
ATTACHMENT_TTL = 30 * 60
MAX_ATTACHMENT_SIZE = 12 * 1024 * 1024

CONTROLLABLE_DOMAINS = {
    "switch", "light", "fan", "input_boolean", "media_player",
    "climate", "cover", "humidifier", "vacuum", "script", "scene",
    "automation", "button", "input_button", "number", "input_number",
    "select", "input_select", "lock",
}
SENSOR_DOMAINS = {"sensor", "binary_sensor", "device_tracker", "person", "weather"}


class AccountHub:
    """账号与手机 App 网关，随账号中枢 config entry 启动（全 HA 仅一个）。"""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self._store = Store(hass, STORAGE_VERSION, STORAGE_KEY)
        self._data: dict[str, Any] = {"accounts": {}, "sessions": {}}
        self._oauth: dict[str, dict[str, Any]] = {}
        self._attachments: dict[str, dict[str, Any]] = {}
        self._views_registered = False
        self._unsub_publish: Any = None
        self._unsub_refresh: Any = None
        cloud_conf = dict(entry.data.get("cloud") or {})
        self._cloud = CloudAccount(hass, str(cloud_conf.get("endpoint") or ""))
        self._ai = AIGateway(hass, entry, self.async_call_service)
        self._tencent = TencentEcosystem(hass, entry)

    @property
    def tencent(self) -> TencentEcosystem:
        """腾讯生态（知识库状态、腾讯文档、腾讯会议等）。"""
        return self._tencent

    # ---------------- GitHub 绑定（同账号自动对接） ----------------

    @property
    def github_entry(self) -> ConfigEntry | None:
        """HA 侧绑定的 GitHub 账号（独立 config entry，可随时重新绑定）。"""
        for entry in self.hass.config_entries.async_entries(DOMAIN):
            if entry.data.get("hub") == "github" and (entry.data.get("github") or {}).get("token"):
                return entry
        return None

    @property
    def github_binding(self) -> dict[str, Any]:
        entry = self.github_entry
        return dict((entry.data.get("github") if entry else None) or {})

    def hub_urls(self) -> list[str]:
        """手机可能访问到的本 HA 地址，外网优先、内网兜底。"""
        urls: list[str] = []
        for url in (self.hass.config.external_url, self.hass.config.internal_url):
            if not url:
                continue
            clean = url.rstrip("/")
            if clean and clean not in urls:
                urls.append(clean)
        return urls

    async def async_publish_hub(self) -> dict[str, Any]:
        """把本 HA 的地址写进该 GitHub 账号的私有 Gist。

        手机登录同一个 GitHub 账号后读取这个 Gist 即可拿到 HA 地址，
        因此手机上不需要填任何地址——账号相同就自动对接。
        """
        binding = self.github_binding
        token = str(binding.get("token") or "")
        if not token:
            return {"ok": False, "error": "尚未绑定 GitHub 账号"}
        urls = self.hub_urls()
        if not urls:
            _LOGGER.warning(
                "NovaForge: 未配置内网/外网地址，手机无法自动发现本 HA"
                "（设置 → 系统 → 网络 中填写地址即可）"
            )
            return {"ok": False, "error": "HA 未配置可访问地址"}
        payload = {
            "app": "novaforge",
            "version": 1,
            "name": self.hass.config.location_name or "Home Assistant",
            "account": binding.get("login") or "",
            "urls": urls,
            "updated": int(time.time()),
        }
        session = async_get_clientsession(self.hass)
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
        }
        body = {
            "description": "NovaForge 手机端自动发现（请勿删除）",
            "files": {GIST_FILE: {"content": json.dumps(payload, ensure_ascii=False, indent=2)}},
        }
        gist_id = str(binding.get("gist_id") or "")
        try:
            if gist_id:
                async with session.patch(
                    f"{GITHUB_API}/gists/{gist_id}",
                    json=body,
                    headers=headers,
                    timeout=aiohttp.ClientTimeout(total=20),
                ) as resp:
                    if resp.status == 200:
                        return {"ok": True, "gist": gist_id}
                    if resp.status != 404:
                        _LOGGER.warning("NovaForge: 更新 Gist 失败 HTTP %s", resp.status)
                        return {"ok": False, "error": f"更新 Gist 失败（HTTP {resp.status}）"}
                gist_id = ""  # Gist 被删了，重建
            body["public"] = False
            async with session.post(
                f"{GITHUB_API}/gists",
                json=body,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=20),
            ) as resp:
                data = await resp.json(content_type=None)
                status = resp.status
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            _LOGGER.warning("NovaForge: 发布自动发现信息失败: %s", err)
            return {"ok": False, "error": f"无法连接 GitHub：{err}"}
        if status not in (200, 201) or not isinstance(data, dict) or not data.get("id"):
            return {"ok": False, "error": f"创建 Gist 失败（HTTP {status}）"}
        entry = self.github_entry
        if entry is not None:
            self.hass.config_entries.async_update_entry(
                entry,
                data={**entry.data, "github": {**binding, "gist_id": data["id"]}},
            )
        _LOGGER.info("NovaForge: 已发布自动发现信息（Gist %s）", data["id"])
        return {"ok": True, "gist": data["id"]}

    async def async_token_login(self, payload: dict[str, Any]) -> dict[str, Any]:
        """手机用同一个 GitHub 账号的令牌换取本机会话（免填 HA 地址）。"""
        provider = str(payload.get("provider") or "github").lower()
        token = str(payload.get("token") or "").strip()
        if not token:
            return {"ok": False, "error": "缺少账号令牌"}
        if provider != "github":
            return {"ok": False, "error": "该账号暂不支持免地址登录，请改用邮箱验证码"}
        binding = self.github_binding
        if not binding.get("token"):
            return {
                "ok": False,
                "error": "这台 HA 还没有绑定 GitHub 账号：请在 HA 的 NovaForge 插件中「绑定 GitHub 账号」",
            }
        session = async_get_clientsession(self.hass)
        try:
            async with session.get(
                f"{GITHUB_API}/user",
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/vnd.github+json",
                },
                timeout=aiohttp.ClientTimeout(total=20),
            ) as resp:
                user = await resp.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            return {"ok": False, "error": f"无法校验 GitHub 账号：{err}"}
        if not isinstance(user, dict) or not user.get("login"):
            return {"ok": False, "error": "GitHub 令牌无效或已过期"}
        login = str(user["login"])
        bound = str(binding.get("login") or "")
        if bound and login.lower() != bound.lower():
            return {"ok": False, "error": f"账号不一致：这台 HA 绑定的是 {bound}"}
        result = await self._create_session(
            user.get("email") or f"{login}@github", provider="github", name=user.get("name") or login
        )
        result["account"]["login"] = login
        result["ha"] = self.hass.config.location_name
        return result

    async def async_setup(self) -> None:
        self._data = await self._store.async_load() or self._data
        self._data.setdefault("accounts", {})
        self._data.setdefault("sessions", {})
        if not self._views_registered:
            self._views_registered = True
            self.hass.http.register_view(NovaForgeAccountView(self))
            self.hass.http.register_view(NovaForgeMobileView(self))
        _LOGGER.info("NovaForge 账号中枢已启动（手机 App 可通过本 HA 登录与控制）")
        # 不阻塞 HA 启动：后台发布自动发现信息
        self.hass.async_create_task(self.async_publish_hub())
        # 把本机 HA 地址登记到云端家庭通讯录（手机端免填地址）
        self.hass.async_create_task(self.async_register_cloud_home())
        if self._unsub_publish is None:
            self._unsub_publish = async_track_time_interval(
                self.hass, self._async_publish_tick, timedelta(seconds=HUB_PUBLISH_INTERVAL)
            )
        if self._unsub_refresh is None:
            self._unsub_refresh = async_track_time_interval(
                self.hass, self.async_refresh_cloud_account, timedelta(seconds=CLOUD_REFRESH_INTERVAL)
            )
            self.hass.async_create_task(self.async_refresh_cloud_account())

    async def _async_publish_tick(self, _now: Any) -> None:
        await self.async_publish_hub()
        await self.async_register_cloud_home()

    async def async_register_cloud_home(self) -> dict[str, Any]:
        """用统一账号把本 HA 地址写进云端家庭通讯录。

        手机 App / 网页版登录同一个邮箱账号后即可自动发现这台家庭。
        """
        conf = self.cloud_entry
        if not (conf.get("email") and conf.get("token") and conf.get("tokenTs")):
            return {"ok": False, "error": "尚未登录 NovaForge 账号"}
        urls = self.hub_urls()
        if not urls:
            _LOGGER.warning(
                "NovaForge: 未配置内网/外网地址，手机无法自动发现本 HA"
                "（设置 → 系统 → 网络 中填写地址即可）"
            )
            return {"ok": False, "error": "HA 未配置可访问地址"}
        outcome = await self._cloud.async_register_home(
            {
                "email": conf.get("email"),
                "token": conf.get("token"),
                "tokenTs": conf.get("tokenTs"),
            },
            urls[0],
            self.hass.config.location_name or "NovaForge 家庭",
        )
        if outcome.get("ok"):
            _LOGGER.debug("NovaForge: 已在云端登记家庭地址 %s", urls[0])
        else:
            _LOGGER.warning(
                "NovaForge: 云端登记家庭地址失败：%s", outcome.get("message")
            )
        return outcome

    async def async_unload(self) -> None:
        if self._unsub_publish is not None:
            self._unsub_publish()
            self._unsub_publish = None
        if self._unsub_refresh is not None:
            self._unsub_refresh()
            self._unsub_refresh = None
        self._attachments.clear()

    async def async_save(self) -> None:
        await self._store.async_save(self._data)

    # ---------------- 统一账号服务（腾讯云开发云函数） ----------------

    @property
    def cloud(self) -> CloudAccount:
        """云端账号客户端。"""
        return self._cloud

    @property
    def cloud_entry(self) -> dict[str, Any]:
        return dict(self.entry.data.get("cloud") or {})

    def cloud_status(self) -> dict[str, Any]:
        """给手机端看的云端账号状态，不包含任何令牌。"""
        conf = self.cloud_entry
        return {
            "configured": bool(conf.get("email") and conf.get("token")),
            "email": str(conf.get("email") or ""),
            "name": str(conf.get("name") or ""),
            "endpoint": self._cloud.endpoint,
        }

    async def _async_issue_session(self, outcome: dict[str, Any]) -> dict[str, Any]:
        """云端校验通过后签发本 HA 的手机访问令牌。"""
        account = dict(outcome.get("account") or {})
        email = str(account.get("email") or "").strip().lower()
        if not email:
            return {"ok": False, "error": "账号服务未返回邮箱信息", "code": "BAD_DATA"}
        snapshot = {
            "id": str(account.get("id") or ""),
            "name": str(account.get("name") or ""),
            "homeName": str(account.get("homeName") or ""),
            "seed": account.get("seed") or 0,
            "admin": bool(account.get("admin")),
            "roles": account.get("roles") or [],
            "roleLabels": account.get("roleLabels") or [],
            "isRoot": bool(account.get("isRoot")),
            "builtin": bool(account.get("builtin")),
            "token": str(account.get("token") or ""),
            "tokenTs": int(account.get("tokenTs") or 0),
        }
        result = await self._create_session(
            email, provider="cloud", name=str(snapshot["name"]), extra={"cloud": snapshot}
        )
        result["ha"] = self.hass.config.location_name or "Home Assistant"
        return result

    async def async_cloud_login(self, payload: dict[str, Any]) -> dict[str, Any]:
        """手机端用云端账号登录本 HA：校验云端会话后签发本机会话。"""
        email = str(payload.get("email") or "").strip()
        token = str(payload.get("token") or "").strip()
        token_ts = payload.get("tokenTs") or payload.get("token_ts") or 0
        if not email or not token:
            return {"ok": False, "error": "缺少账号凭据，请先在 NovaForge App 登录", "code": "INVALID_PARAM"}
        outcome = await self._cloud.async_verify(email, token, token_ts)
        if not outcome.get("ok"):
            return {"ok": False, "error": outcome.get("message"), "code": outcome.get("code")}
        return await self._async_issue_session(outcome)

    async def async_refresh_cloud_account(self, _now: Any = None) -> None:
        """定时拿本机保存的云端会话向云函数续期，换回新的令牌与账号信息。"""
        conf = self.cloud_entry
        email = str(conf.get("email") or "").strip()
        token = str(conf.get("token") or "").strip()
        if not email or not token:
            return
        outcome = await self._cloud.async_verify(email, token, conf.get("tokenTs") or 0)
        if not outcome.get("ok"):
            if outcome.get("network_error"):
                _LOGGER.debug("云端账号续期失败（网络）：%s", outcome.get("message"))
            else:
                _LOGGER.warning("云端账号会话已失效：%s", outcome.get("message"))
            return
        account = dict(outcome.get("account") or {})
        new_conf = {
            **conf,
            "email": email,
            "name": str(account.get("name") or conf.get("name") or ""),
            "id": str(account.get("id") or conf.get("id") or ""),
            "token": str(account.get("token") or token),
            "tokenTs": int(account.get("tokenTs") or conf.get("tokenTs") or 0),
        }
        self.hass.config_entries.async_update_entry(
            self.entry, data={**self.entry.data, "cloud": new_conf}
        )

    # ---------------- GitHub Device Flow ----------------

    async def async_github_start(self) -> dict[str, Any]:
        session = async_get_clientsession(self.hass)
        try:
            async with session.post(
                "https://github.com/login/device/code",
                data={"client_id": GITHUB_CLIENT_ID, "scope": GITHUB_SCOPES},
                headers={"Accept": "application/json"},
                timeout=aiohttp.ClientTimeout(total=20),
            ) as resp:
                data = await resp.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            return {"ok": False, "error": f"无法连接 GitHub：{err}"}
        if not data.get("device_code"):
            return {"ok": False, "error": data.get("error_description") or "GitHub 发起授权失败"}
        sid = secrets.token_urlsafe(16)
        self._oauth[sid] = {
            "device_code": data["device_code"],
            "interval": int(data.get("interval") or 5),
            "expires": time.time() + OAUTH_TTL,
            "last_poll": 0.0,
        }
        return {
            "ok": True, "session": sid,
            "userCode": data.get("user_code"),
            "verificationUri": data.get("verification_uri") or "https://github.com/login/device",
        }

    async def async_github_poll(self, sid: str) -> dict[str, Any]:
        item = self._oauth.get(sid)
        if not item or item["expires"] < time.time():
            self._oauth.pop(sid, None)
            return {"ok": False, "error": "授权会话已过期，请重新开始"}
        if time.time() - item["last_poll"] < item["interval"]:
            return {"ok": True, "status": "pending"}
        item["last_poll"] = time.time()
        session = async_get_clientsession(self.hass)
        try:
            async with session.post(
                "https://github.com/login/oauth/access_token",
                data={
                    "client_id": GITHUB_CLIENT_ID,
                    "device_code": item["device_code"],
                    "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                },
                headers={"Accept": "application/json"},
                timeout=aiohttp.ClientTimeout(total=20),
            ) as resp:
                data = await resp.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            return {"ok": False, "error": f"无法连接 GitHub：{err}"}
        if data.get("error") == "authorization_pending":
            return {"ok": True, "status": "pending"}
        if data.get("error") == "slow_down":
            item["interval"] += 5
            return {"ok": True, "status": "pending"}
        if not data.get("access_token"):
            self._oauth.pop(sid, None)
            return {"ok": False, "error": data.get("error_description") or "GitHub 授权失败"}
        async with session.get(
            "https://api.github.com/user",
            headers={"Authorization": f"Bearer {data['access_token']}", "Accept": "application/json"},
            timeout=aiohttp.ClientTimeout(total=20),
        ) as resp:
            user = await resp.json(content_type=None)
        self._oauth.pop(sid, None)
        login = user.get("login") or "github-user"
        email = user.get("email") or f"{login}@github"
        result = await self._create_session(email, provider="github", name=user.get("name") or login)
        result["account"]["login"] = login
        return result

    # ---------------- 会话 ----------------

    async def _create_session(
        self,
        email: str,
        provider: str,
        name: str = "",
        key: str = "",
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """签发会话。key 为账号表主键（默认用 email），微信账号用内部 uuid。"""
        account_key = key or email
        account = self._data["accounts"].get(account_key) or {"createdAt": int(time.time())}
        account.update({"provider": provider, "name": name or account.get("name") or ""})
        if extra:
            account.update(extra)
        self._data["accounts"][account_key] = account
        now = int(time.time())
        expires_at = now + SESSION_TTL
        token = secrets.token_urlsafe(32)
        self._data["sessions"][token] = {
            "email": account_key,
            "provider": provider,
            "at": now,
            "expiresAt": expires_at,
            "account": {"email": email, **account},
        }
        await self.async_save()
        return {
            "ok": True,
            "token": token,
            "expiresAt": expires_at,
            "account": {"email": email, **account},
        }

    def session_email(self, token: str | None) -> str | None:
        item = self._data["sessions"].get(token or "")
        if not item:
            return None
        expires_at = int(item.get("expiresAt") or 0) or int(item["at"]) + SESSION_TTL
        if expires_at < time.time():
            self._data["sessions"].pop(token, None)
            return None
        return item["email"]

    async def async_logout(self, token: str) -> None:
        self._data["sessions"].pop(token, None)
        await self.async_save()

    # ---------------- 手机数据与控制 ----------------

    def bootstrap(self) -> dict[str, Any]:
        entities, scenes, automations = [], [], []
        for state in self.hass.states.async_all():
            domain = state.entity_id.split(".")[0]
            item = {
                "id": state.entity_id,
                "name": state.attributes.get("friendly_name") or state.entity_id,
                "state": state.state,
                "domain": domain,
            }
            if state.attributes.get("unit_of_measurement"):
                item["unit"] = state.attributes["unit_of_measurement"]
            if domain in CONTROLLABLE_DOMAINS and domain not in ("scene", "automation"):
                entities.append(item)
            elif domain in SENSOR_DOMAINS:
                entities.append(item)
            elif domain == "scene":
                scenes.append(item)
            elif domain == "automation":
                automations.append(item)
        return {
            "ok": True,
            "name": self.hass.config.location_name or "Home Assistant",
            "entities": entities,
            "scenes": scenes,
            "automations": automations,
        }

    async def async_call_service(self, payload: dict[str, Any]) -> dict[str, Any]:
        domain = str(payload.get("domain") or "")
        service = str(payload.get("service") or "")
        data = payload.get("data") or {}
        if domain not in CONTROLLABLE_DOMAINS:
            return {"ok": False, "error": f"不允许控制 {domain} 域"}
        if not service.replace("_", "").isalnum():
            return {"ok": False, "error": "非法服务名"}
        if not isinstance(data, dict):
            return {"ok": False, "error": "data 必须是对象"}
        try:
            await self.hass.services.async_call(domain, service, data, blocking=True)
        except Exception as err:  # HA 服务异常需透传给手机
            return {"ok": False, "error": str(err)}
        return {"ok": True}

    def _lan_prefix(self) -> str | None:
        """从 HA 自身地址推断所在 /24 网段，供手机做 WiFi 搜索。"""
        for url in (self.hass.config.internal_url, self.hass.config.external_url):
            if not url:
                continue
            host = urlsplit(url).hostname or ""
            parts = host.split(".")
            if (
                len(parts) == 4
                and all(part.isdigit() for part in parts)
                and parts[0] in ("10", "192", "172")
            ):
                return ".".join(parts[:3]) + "."
        return None

    async def async_scan(self, payload: dict[str, Any]) -> dict[str, Any]:
        """在局域网内探测 NovaForge 开发板，代替手机做 WiFi 搜索。"""
        prefix = str(payload.get("subnet") or "").strip() or self._lan_prefix()
        if not prefix or not prefix.endswith("."):
            return {"ok": False, "error": "无法确定局域网网段，请手动填写设备 IP"}
        session = async_get_clientsession(self.hass)
        sem = asyncio.Semaphore(64)
        found: list[dict[str, Any]] = []

        async def probe(num: int) -> None:
            host = f"{prefix}{num}"
            async with sem:
                try:
                    async with session.get(
                        f"http://{host}/api/info",
                        timeout=aiohttp.ClientTimeout(total=0.8),
                    ) as resp:
                        if resp.status != 200:
                            return
                        body = await resp.json(content_type=None)
                except Exception:
                    return
            if isinstance(body, dict) and (body.get("device_id") or body.get("novaforge")):
                found.append({
                    "host": host,
                    "port": 80,
                    "name": body.get("name") or body.get("device_id") or host,
                    "id": body.get("device_id") or "",
                })

        await asyncio.gather(*(probe(num) for num in range(1, 255)))
        return {"ok": True, "subnet": prefix, "devices": found}

    def ai_capabilities(self) -> dict[str, Any]:
        """只暴露是否已配置，不把任何密钥或知识库凭据发给手机。"""
        data = self._ai.capabilities()
        data["tencent"] = self._tencent.status().get("services") or {}
        return data

    async def async_attachment(self, request, email: str) -> dict[str, Any]:
        """接收一个 multipart 文件，在内存中短期保存，完成后随对话删除。"""
        now = time.time()
        self._attachments = {
            key: value for key, value in self._attachments.items()
            if value["expires"] > now
        }
        try:
            reader = await request.multipart()
        except (ValueError, aiohttp.ClientError) as err:
            return {"ok": False, "error": f"附件格式不正确：{err}"}
        async for part in reader:
            if part.name != "file":
                continue
            name = str(part.filename or "未命名文件").replace("\\", "/").split("/")[-1]
            mime = str(part.headers.get("Content-Type") or "").split(";", 1)[0].lower()
            guessed = mimetypes.guess_type(name)[0]
            if not mime or mime == "application/octet-stream":
                mime = guessed or mime or "application/octet-stream"
            chunks: list[bytes] = []
            size = 0
            while True:
                chunk = await part.read_chunk(64 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > MAX_ATTACHMENT_SIZE:
                    return {"ok": False, "error": "单个附件不能超过 12MB"}
                chunks.append(chunk)
            if not size:
                return {"ok": False, "error": "附件内容为空"}
            attachment_id = secrets.token_urlsafe(24)
            self._attachments[attachment_id] = {
                "owner": email,
                "name": name,
                "mime": mime,
                "data": b"".join(chunks),
                "expires": now + ATTACHMENT_TTL,
            }
            kind = "image" if mime in IMAGE_MIMES else "file"
            return {
                "ok": True,
                "attachment": {"id": attachment_id, "name": name, "type": kind, "mime": mime},
            }
        return {"ok": False, "error": "请求中没有文件"}

    async def async_chat(self, payload: dict[str, Any], email: str) -> dict[str, Any]:
        """模型、附件和腾讯知识库全部在扩展端处理，密钥不下发到小程序。"""
        text = str(payload.get("text") or "").strip()
        refs = payload.get("attachments") or []
        if not text and not refs:
            return {"ok": False, "error": "内容为空"}
        if not isinstance(refs, list) or len(refs) > 6:
            return {"ok": False, "error": "一次最多分析 6 个附件"}
        attachments: list[dict[str, Any]] = []
        consumed: list[str] = []
        for ref in refs:
            if not isinstance(ref, dict):
                return {"ok": False, "error": "附件参数不正确"}
            if ref.get("type") == "text":
                inline = str(ref.get("text") or "")[:50_000]
                if inline:
                    attachments.append({
                        "name": str(ref.get("name") or "聊天记录.txt"),
                        "mime": "text/plain",
                        "text": inline,
                    })
                continue
            attachment_id = str(ref.get("id") or "")
            item = self._attachments.get(attachment_id)
            if not item or item["owner"] != email or item["expires"] < time.time():
                return {"ok": False, "error": "附件不存在或已过期，请重新上传"}
            attachments.append(item)
            consumed.append(attachment_id)
        try:
            return await self._ai.async_chat(payload, attachments)
        finally:
            for attachment_id in consumed:
                self._attachments.pop(attachment_id, None)

    async def async_add_device(self, payload: dict[str, Any]) -> dict[str, Any]:
        host = str(payload.get("host") or "").strip()
        token = str(payload.get("token") or "").strip()
        port = int(payload.get("port") or 80)
        if not host or not token:
            return {"ok": False, "error": "缺少设备地址或控制授权码"}
        flow = await self.hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "user"}, data={"next_step_id": "device"}
        )
        result = await self.hass.config_entries.flow.async_configure(
            flow["flow_id"], {"host": host, "port": port, "token": token}
        )
        if result.get("type") == "create_entry":
            return {"ok": True, "title": result.get("title")}
        errors = result.get("errors") or {}
        return {"ok": False, "error": errors.get("base") or result.get("reason") or "添加失败"}


class NovaForgeAccountView(HomeAssistantView):
    """公开登录接口（无 HA 鉴权，本身即登录入口）。"""

    url = "/api/novaforge/account/{action}"
    name = "api:novaforge:account"
    requires_auth = False

    def __init__(self, hub: AccountHub) -> None:
        self.hub = hub

    async def get(self, request, action: str):
        """连通性探测：手机端扫描局域网时用它确认对端是本集成。"""
        if action == "ping":
            return self.json({
                "ok": True,
                "app": "novaforge",
                "name": self.hub.hass.config.location_name or "Home Assistant",
            })
        return self.json({"ok": False, "error": "unknown action"}, status_code=404)

    async def post(self, request, action: str):
        try:
            payload = await request.json()
        except ValueError:
            payload = {}
        if action == "cloud-login":
            return self.json(await self.hub.async_cloud_login(payload))
        if action == "token-login":
            return self.json(await self.hub.async_token_login(payload))
        if action == "github-start":
            return self.json(await self.hub.async_github_start())
        if action == "github-poll":
            return self.json(await self.hub.async_github_poll(str(payload.get("session") or "")))
        return self.json({"ok": False, "error": "unknown action"}, status_code=404)


class NovaForgeMobileView(HomeAssistantView):
    """手机 App 数据与控制接口（自验会话令牌）。"""

    url = "/api/novaforge/mobile/{action}"
    name = "api:novaforge:mobile"
    requires_auth = False

    def __init__(self, hub: AccountHub) -> None:
        self.hub = hub

    def _authorized(self, request) -> str | None:
        auth = request.headers.get("Authorization", "")
        return self.hub.session_email(auth.removeprefix("Bearer ").strip())

    async def get(self, request, action: str):
        email = self._authorized(request)
        if not email:
            return self.json({"ok": False, "error": "登录已失效"}, status_code=401)
        if action == "bootstrap":
            return self.json(self.hub.bootstrap())
        if action == "me":
            account = self.hub._data["accounts"].get(email) or {}
            return self.json({"ok": True, "account": {"email": email, **account},
                              "cloud": self.hub.cloud_status(),
                              "ha": self.hub.hass.config.location_name})
        if action == "capabilities":
            return self.json(self.hub.ai_capabilities())
        if action == "tencent":
            return self.json(self.hub.tencent.status())
        return self.json({"ok": False, "error": "unknown action"}, status_code=404)

    async def post(self, request, action: str):
        email = self._authorized(request)
        if not email:
            return self.json({"ok": False, "error": "登录已失效"}, status_code=401)
        if action == "attachment":
            return self.json(await self.hub.async_attachment(request, email))
        try:
            payload = await request.json()
        except ValueError:
            payload = {}
        if action == "service":
            return self.json(await self.hub.async_call_service(payload))
        if action == "add-device":
            return self.json(await self.hub.async_add_device(payload))
        if action == "chat":
            return self.json(await self.hub.async_chat(payload, email))
        if action == "tencent-doc-auth":
            return self.json(await self.hub.tencent.async_doc_auth(payload))
        if action == "tencent-doc":
            return self.json(await self.hub.tencent.async_doc_read(payload))
        if action == "tencent-meeting":
            return self.json(await self.hub.tencent.async_meeting_create(payload))
        if action == "tencent-meetings":
            return self.json(await self.hub.tencent.async_meeting_list(payload))
        if action == "tencent-meeting-cancel":
            return self.json(await self.hub.tencent.async_meeting_cancel(payload))
        if action == "scan":
            return self.json(await self.hub.async_scan(payload))
        if action == "logout":
            token = request.headers.get("Authorization", "").removeprefix("Bearer ").strip()
            await self.hub.async_logout(token)
            return self.json({"ok": True})
        return self.json({"ok": False, "error": "unknown action"}, status_code=404)
