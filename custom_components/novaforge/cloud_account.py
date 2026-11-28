"""NovaForge 统一账号服务客户端（腾讯云开发 CloudBase 云函数）。

本集成不自建任何账号体系：
- 注册、登录、找回密码、会话校验全部由云开发平台上的 login 云函数完成；
- 密码只在云端校验，Home Assistant 侧只保存云端签发的会话令牌（token + tokenTs）；
- 云函数与微信小程序、鸿蒙端、Windows 端共用同一份账号库，登录一次处处可识别。

云函数统一返回：{"ok": bool, "code": str, "message": str, "data": {...}}
本模块对外统一归一为：{"ok", "account", "code", "message", "network_error"}，不向上抛异常。
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
from typing import Any

import aiohttp

from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

_LOGGER = logging.getLogger(__name__)

# 云开发环境 very-squid-d5gwcdki10d56d962（ap-shanghai）的 login 云函数 HTTP 访问地址
DEFAULT_CLOUD_ENDPOINT = (
    "https://very-squid-d5gwcdki10d56d962-1454056908.ap-shanghai.app.tcloudbase.com/login"
)
CLOUD_ENDPOINT_ENV = "NOVAFORGE_CLOUD_ENDPOINT"

CONNECT_TIMEOUT = 15
TOTAL_TIMEOUT = 25
SESSION_TTL_MS = 30 * 24 * 60 * 60 * 1000  # 云函数会话 30 天

EMAIL_PATTERN = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")

# 云端错误码 → 面向用户的中文说明（云端已给中文时优先用云端的）
ERROR_MESSAGES: dict[str, str] = {
    "BAD_CREDENTIALS": "邮箱未注册或密码不正确",
    "EMAIL_TAKEN": "该邮箱已注册，请直接登录",
    "RATE_LIMITED": "操作太频繁，请稍后再试",
    "ACCOUNT_DISABLED": "账号已被停用",
    "CLOUD_UNAVAILABLE": "云端数据库暂不可用，请稍后重试",
    "RECOVERY_FAILED": "密保词不正确",
    "RECOVERY_NOT_SET": "该账号未设置密保词，无法自助找回",
    "INVALID_PARAM": "提交的信息不完整",
    "INTERNAL": "账号服务内部错误，请稍后重试",
    "NETWORK": "连不上账号服务，请检查网络后重试",
}


def normalize_email(email: Any) -> str:
    """邮箱统一去空格转小写，云端按小写比对。"""
    return str(email or "").strip().lower()


def is_valid_email(email: str) -> bool:
    return bool(EMAIL_PATTERN.match(email or ""))


def has_valid_token(token: str | None, token_ts: Any) -> bool:
    """本地快速判断云端会话是否仍在有效期内。"""
    if not token:
        return False
    try:
        issued = int(token_ts or 0)
    except (TypeError, ValueError):
        return False
    if issued <= 0:
        return False
    # tokenTs 兼容秒与毫秒两种口径
    issued_ms = issued * 1000 if issued < 10**12 else issued
    import time

    return time.time() * 1000 - issued_ms < SESSION_TTL_MS


def _failure(code: str, message: str = "", network: bool = False) -> dict[str, Any]:
    return {
        "ok": False,
        "account": None,
        "code": code,
        "message": message or ERROR_MESSAGES.get(code) or "账号服务返回未知错误",
        "network_error": network,
    }


class CloudAccount:
    """云函数账号客户端，一个 config entry 一个实例。"""

    def __init__(self, hass: HomeAssistant, endpoint: str = "") -> None:
        self.hass = hass
        self._endpoint = str(endpoint or "").strip()

    @property
    def endpoint(self) -> str:
        """端点优先级：config entry → 环境变量 → 内置默认。"""
        return (
            self._endpoint
            or str(os.environ.get(CLOUD_ENDPOINT_ENV) or "").strip()
            or DEFAULT_CLOUD_ENDPOINT
        )

    async def async_call(
        self, action: str, require_account: bool = True, **fields: Any
    ) -> dict[str, Any]:
        """调用云函数并归一结果。"""
        body: dict[str, Any] = {"action": action}
        body.update({key: value for key, value in fields.items() if value is not None})
        session = async_get_clientsession(self.hass)
        try:
            async with session.post(
                self.endpoint,
                json=body,
                headers={"Content-Type": "application/json", "X-NF-Client": "ha"},
                timeout=aiohttp.ClientTimeout(
                    total=TOTAL_TIMEOUT, connect=CONNECT_TIMEOUT
                ),
            ) as resp:
                status = resp.status
                try:
                    reply = await resp.json(content_type=None)
                except (aiohttp.ContentTypeError, ValueError):
                    text = await resp.text()
                    _LOGGER.warning("账号服务返回非 JSON（HTTP %s）：%s", status, text[:200])
                    return _failure("NETWORK", "账号服务返回异常内容，请稍后重试", network=True)
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            _LOGGER.debug("调用账号服务失败：%s", err)
            return _failure("NETWORK", network=True)

        if not isinstance(reply, dict):
            return _failure("NETWORK", "账号服务返回异常内容，请稍后重试", network=True)
        if reply.get("ok") is True:
            data = reply.get("data") or {}
            account = data.get("account") if isinstance(data, dict) else None
            if require_account and not isinstance(account, dict):
                _LOGGER.debug("账号服务成功但缺少 account 字段：%s", action)
                return _failure("BAD_DATA", "账号服务返回数据不完整，请稍后重试")
            return {
                "ok": True,
                "account": account if isinstance(account, dict) else {},
                "data": data if isinstance(data, dict) else {},
                "code": str(reply.get("code") or "OK"),
                "message": "",
                "network_error": False,
            }
        code = str(reply.get("code") or "INTERNAL")
        message = str(reply.get("message") or reply.get("error") or "").strip()
        if reply.get("error") and not message:
            message = str(reply["error"])
        return _failure(code, message)

    async def async_login(self, email: Any, password: Any) -> dict[str, Any]:
        mail = normalize_email(email)
        pwd = str(password or "")
        if not is_valid_email(mail):
            return _failure("INVALID_PARAM", "请输入有效的邮箱地址")
        if not pwd:
            return _failure("INVALID_PARAM", "请输入密码")
        return await self.async_call("email-login", email=mail, password=pwd)

    async def async_register(
        self, email: Any, password: Any, name: Any = "", security_word: Any = ""
    ) -> dict[str, Any]:
        mail = normalize_email(email)
        pwd = str(password or "")
        nick = str(name or "").strip() or mail.split("@")[0]
        word = str(security_word or "").strip()
        if not is_valid_email(mail):
            return _failure("INVALID_PARAM", "请输入有效的邮箱地址")
        if len(pwd) < 6:
            return _failure("INVALID_PARAM", "密码至少 6 位")
        if len(word) < 2:
            return _failure("INVALID_PARAM", "请填写至少 2 个字的密保词，用于找回密码")
        return await self.async_call(
            "email-register", email=mail, password=pwd, name=nick, securityWord=word
        )

    async def async_recover(
        self, email: Any, security_word: Any, new_password: Any
    ) -> dict[str, Any]:
        mail = normalize_email(email)
        if not is_valid_email(mail):
            return _failure("INVALID_PARAM", "请输入有效的邮箱地址")
        if len(str(new_password or "")) < 6:
            return _failure("INVALID_PARAM", "密码至少 6 位")
        return await self.async_call(
            "email-recover",
            email=mail,
            securityWord=str(security_word or "").strip(),
            newPassword=str(new_password or ""),
        )

    async def async_verify(self, email: Any, token: Any, token_ts: Any) -> dict[str, Any]:
        """校验并续期云端会话，云函数会回传刷新后的 account。"""
        mail = normalize_email(email)
        token_text = str(token or "").strip()
        if not is_valid_email(mail) or not token_text:
            return _failure("INVALID_PARAM", "缺少登录凭据，请重新登录")
        try:
            issued = int(token_ts or 0)
        except (TypeError, ValueError):
            issued = 0
        if issued <= 0:
            return _failure("INVALID_PARAM", "缺少登录凭据，请重新登录")
        return await self.async_call(
            "session-verify", email=mail, token=token_text, tokenTs=issued
        )

    async def async_server_info(self) -> dict[str, Any]:
        return await self.async_call("server-info", require_account=False)

    async def async_register_home(
        self, account: dict[str, Any], ha_url: Any, ha_name: Any = ""
    ) -> dict[str, Any]:
        """把本机 HA 地址登记到云端家庭通讯录。

        手机端用同一账号登录后即可直接发现这台家庭，无需手工输入地址。
        """
        info = account or {}
        email = str(info.get("email") or "").strip()
        token = str(info.get("token") or "")
        token_ts = info.get("tokenTs")
        url = str(ha_url or "").strip()
        if not email or not token or not token_ts:
            return _failure("INVALID_PARAM", "缺少云端会话，无法登记家庭")
        if not url:
            return _failure("INVALID_PARAM", "缺少本机地址，无法登记家庭")
        return await self.async_call(
            "home-register",
            require_account=False,
            email=email,
            token=token,
            tokenTs=token_ts,
            haUrl=url,
            haName=str(ha_name or "").strip(),
            provider="ha",
        )
