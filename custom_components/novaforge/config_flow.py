"""Config flow for the NovaForge integration."""

from __future__ import annotations

import asyncio
import logging
from typing import Any
from urllib.parse import quote

import aiohttp
import voluptuous as vol

from homeassistant.components.zeroconf import ZeroconfServiceInfo
from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.const import CONF_HOST, CONF_PORT, CONF_TOKEN
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .cloud_account import DEFAULT_CLOUD_ENDPOINT, CloudAccount
from .const import (
    CONF_DEVICE_ID,
    DEFAULT_PORT,
    DOMAIN,
    GITHUB_CLIENT_ID,
    GITHUB_SCOPES,
)

_LOGGER = logging.getLogger(__name__)


async def _fetch_state(
    hass: HomeAssistant, host: str, port: int, token: str | None = None
) -> dict[str, Any] | None:
    """Fetch /api/state; None if unreachable or not NovaForge firmware.

    With a token, the device enforces it: a wrong token returns 403, mapped
    to {"_error": "invalid_token"} so the flow can show a dedicated error.
    """
    session = async_get_clientsession(hass)
    url = f"http://{host}:{port}/api/state"
    if token:
        url += f"?token={quote(token)}"
    try:
        async with asyncio.timeout(10):
            resp = await session.get(url)
            if resp.status == 403:
                return {"_error": "invalid_token"}
            if resp.status != 200:
                return None
            data = await resp.json(content_type=None)
    except (TimeoutError, aiohttp.ClientError, ValueError) as err:
        _LOGGER.debug("Cannot reach NovaForge device at %s:%s: %s", host, port, err)
        return None
    if not isinstance(data, dict) or data.get("fw") != "novaforge":
        return None
    return data


async def _github_device_start(hass: HomeAssistant) -> dict[str, Any]:
    """发起 GitHub Device Flow（不需要回调地址，适合 HA 与手机共用）。"""
    session = async_get_clientsession(hass)
    try:
        async with session.post(
            "https://github.com/login/device/code",
            data={"client_id": GITHUB_CLIENT_ID, "scope": GITHUB_SCOPES},
            headers={"Accept": "application/json"},
            timeout=aiohttp.ClientTimeout(total=20),
        ) as resp:
            data = await resp.json(content_type=None)
    except (aiohttp.ClientError, asyncio.TimeoutError) as err:
        return {"error": f"无法连接 GitHub：{err}"}
    if not isinstance(data, dict) or not data.get("device_code"):
        return {"error": str((data or {}).get("error_description") or "GitHub 发起授权失败")}
    return data


async def _github_device_poll(hass: HomeAssistant, device: dict[str, Any]) -> dict[str, Any]:
    """查询一次授权结果；pending 表示用户还没在 GitHub 上点同意。"""
    session = async_get_clientsession(hass)
    try:
        async with session.post(
            "https://github.com/login/oauth/access_token",
            data={
                "client_id": GITHUB_CLIENT_ID,
                "device_code": device["device_code"],
                "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
            },
            headers={"Accept": "application/json"},
            timeout=aiohttp.ClientTimeout(total=20),
        ) as resp:
            data = await resp.json(content_type=None)
    except (aiohttp.ClientError, asyncio.TimeoutError) as err:
        return {"error": f"无法连接 GitHub：{err}"}
    if data.get("error") in ("authorization_pending", "slow_down"):
        return {"error": "github_pending"}
    token = data.get("access_token")
    if not token:
        return {"error": "github_error"}
    try:
        async with session.get(
            "https://api.github.com/user",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
            timeout=aiohttp.ClientTimeout(total=20),
        ) as resp:
            user = await resp.json(content_type=None)
    except (aiohttp.ClientError, asyncio.TimeoutError):
        return {"error": "github_error"}
    login = (user or {}).get("login")
    if not login:
        return {"error": "github_error"}
    return {"token": token, "login": str(login)}


class NovaForgeConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle zeroconf discovery and manual setup for NovaForge devices."""

    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> NovaForgeOptionsFlow:
        """Return the AI options flow for the account hub."""
        return NovaForgeOptionsFlow(config_entry)

    def __init__(self) -> None:
        """Initialize the config flow."""
        self._host: str | None = None
        self._port: int = DEFAULT_PORT
        self._device_id: str | None = None
        self._name: str | None = None
        self._token: str | None = None
        self._github_device: dict[str, Any] | None = None
        self._cloud_error: str = ""

    async def async_step_zeroconf(
        self, discovery_info: ZeroconfServiceInfo
    ) -> ConfigFlowResult:
        """Handle a device discovered via _novaforge._tcp.local. mDNS."""
        props = {str(k).lower(): v for k, v in discovery_info.properties.items()}
        device_id = props.get("id")
        if not device_id:
            return self.async_abort(reason="no_device_id")

        self._device_id = str(device_id)
        self._host = str(discovery_info.host)
        self._port = discovery_info.port or DEFAULT_PORT
        self._name = str(props.get("name") or self._device_id)

        # 硬件 ID 是唯一键：同名设备、改名都不会冲突；
        # 已配置设备 IP 变化时自动更新地址
        await self.async_set_unique_id(self._device_id)
        self._abort_if_unique_id_configured(
            updates={CONF_HOST: self._host, CONF_PORT: self._port}
        )

        self.context["title_placeholders"] = {"name": self._name}
        return await self.async_step_zeroconf_confirm()

    async def async_step_zeroconf_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the device control token of a discovered device."""
        errors: dict[str, str] = {}
        if user_input is not None:
            token = str(user_input[CONF_TOKEN]).strip()
            data = await _fetch_state(self.hass, self._host or "", self._port, token)
            if data is None:
                errors["base"] = "cannot_connect"
            elif data.get("_error") == "invalid_token":
                errors["base"] = "invalid_token"
            else:
                self._token = token
                return self._create_entry()
        return self.async_show_form(
            step_id="zeroconf_confirm",
            data_schema=vol.Schema({vol.Required(CONF_TOKEN): str}),
            description_placeholders={
                "name": self._name or "NovaForge",
                "id": self._device_id or "",
            },
            errors=errors,
        )

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """入口菜单：账号中枢（手机 App 登录）或手动添加设备。"""
        return self.async_show_menu(
            step_id="user", menu_options=["github", "account", "device"]
        )

    async def async_step_github(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """绑定 GitHub 账号：手机用同一账号登录即可自动发现本 HA，无需填地址。"""
        errors: dict[str, str] = {}
        if self._github_device is None:
            started = await _github_device_start(self.hass)
            if "error" in started:
                return self.async_show_form(
                    step_id="github",
                    data_schema=vol.Schema({vol.Optional("retry", default=True): bool}),
                    description_placeholders={"code": "—", "url": "https://github.com/login/device"},
                    errors={"base": started["error"]},
                )
            self._github_device = started
        if user_input is not None:
            result = await _github_device_poll(self.hass, self._github_device)
            if "error" in result:
                errors["base"] = result["error"]
            else:
                await self.async_set_unique_id("account_github")
                self._abort_if_unique_id_configured()
                return self.async_create_entry(
                    title=f"NovaForge GitHub（{result['login']}）",
                    data={"hub": "github", "github": {"token": result["token"], "login": result["login"]}},
                )
        return self.async_show_form(
            step_id="github",
            data_schema=vol.Schema({vol.Required("authorized", default=True): bool}),
            description_placeholders={
                "code": str(self._github_device.get("user_code") or ""),
                "url": str(self._github_device.get("verification_uri") or "https://github.com/login/device"),
            },
            errors=errors,
        )

    async def async_step_account(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """用 NovaForge 统一账号登录，手机 App 随后免填地址自动发现本 HA。"""
        errors: dict[str, str] = {}
        await self.async_set_unique_id("account_hub")
        self._abort_if_unique_id_configured()
        if user_input is not None:
            email = str(user_input.get("email") or "").strip()
            password = str(user_input.get("password") or "")
            endpoint = str(user_input.get("cloud_endpoint") or "").strip()
            outcome = await CloudAccount(self.hass, endpoint).async_login(email, password)
            if outcome.get("ok"):
                account = dict(outcome.get("account") or {})
                await self._async_register_home(endpoint, account)
                return self._create_account_entry(account, email, endpoint)
            self._cloud_error = str(outcome.get("message") or "")
            code = str(outcome.get("code") or "")
            if outcome.get("network_error"):
                errors["base"] = "cannot_connect"
            elif code in ("BAD_CREDENTIALS", "ACCOUNT_DISABLED"):
                errors["base"] = "invalid_auth"
            elif code == "INVALID_PARAM":
                errors["base"] = "invalid_email"
            else:
                errors["base"] = "cloud_error"
        return self.async_show_form(
            step_id="account",
            data_schema=vol.Schema(
                {
                    vol.Required("email"): str,
                    vol.Required("password"): str,
                    vol.Optional("cloud_endpoint", default=""): str,
                }
            ),
            errors=errors,
            description_placeholders={
                "endpoint": DEFAULT_CLOUD_ENDPOINT,
                "error_detail": self._cloud_error or "—",
            },
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """账号中枢换账号或换云端地址时用这个流程。"""
        entry = self.hass.config_entries.async_get_entry(self.context["entry_id"])
        if entry is None or entry.data.get("hub") != "account":
            return self.async_abort(reason="not_account_hub")
        errors: dict[str, str] = {}
        current = dict(entry.data.get("cloud") or {})
        if user_input is not None:
            email = str(user_input.get("email") or "").strip()
            password = str(user_input.get("password") or "")
            endpoint = str(user_input.get("cloud_endpoint") or "").strip()
            outcome = await CloudAccount(self.hass, endpoint).async_login(email, password)
            if not outcome.get("ok"):
                self._cloud_error = str(outcome.get("message") or "")
                code = str(outcome.get("code") or "")
                if outcome.get("network_error"):
                    errors["base"] = "cannot_connect"
                elif code in ("BAD_CREDENTIALS", "ACCOUNT_DISABLED"):
                    errors["base"] = "invalid_auth"
                else:
                    errors["base"] = "cloud_error"
            else:
                account = dict(outcome.get("account") or {})
                cloud = self._cloud_data(account, email, endpoint)
                self.hass.config_entries.async_update_entry(
                    entry, data={**entry.data, "cloud": cloud}
                )
                return self.async_abort(reason="reconfigure_successful")
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=vol.Schema(
                {
                    vol.Required("email", default=str(current.get("email") or "")): str,
                    vol.Required("password"): str,
                    vol.Optional("cloud_endpoint", default=str(current.get("endpoint") or "")): str,
                }
            ),
            errors=errors,
            description_placeholders={
                "endpoint": DEFAULT_CLOUD_ENDPOINT,
                "error_detail": self._cloud_error or "—",
            },
        )

    @staticmethod
    def _cloud_data(account: dict[str, Any], email: str, endpoint: str) -> dict[str, Any]:
        """云端返回的账号 → 写进 config entry 的最小字段集（不含密码）。"""
        return {
            "email": str(account.get("email") or email).strip().lower(),
            "name": str(account.get("name") or ""),
            "id": str(account.get("id") or ""),
            "token": str(account.get("token") or ""),
            "tokenTs": int(account.get("tokenTs") or 0),
            "endpoint": endpoint,
        }

    def _create_account_entry(
        self, account: dict[str, Any], email: str, endpoint: str
    ) -> ConfigFlowResult:
        return self.async_create_entry(
            title="NovaForge 账号中枢",
            data={"hub": "account", "cloud": self._cloud_data(account, email, endpoint)},
        )

    async def async_step_device(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle manual setup by IP address."""
        errors: dict[str, str] = {}
        if user_input is not None:
            host = str(user_input[CONF_HOST]).strip()
            port = int(user_input.get(CONF_PORT) or DEFAULT_PORT)
            token = str(user_input[CONF_TOKEN]).strip()
            data = await _fetch_state(self.hass, host, port, token)
            if data is None:
                errors["base"] = "cannot_connect"
            elif data.get("_error") == "invalid_token":
                errors["base"] = "invalid_token"
            elif not data.get("id"):
                return self.async_abort(reason="no_device_id")
            else:
                self._device_id = str(data["id"])
                self._host = host
                self._port = port
                self._name = str(data.get("name") or self._device_id)
                self._token = token
                await self.async_set_unique_id(self._device_id)
                self._abort_if_unique_id_configured(
                    updates={CONF_HOST: host, CONF_PORT: port}
                )
                return self._create_entry()
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_HOST): str,
                    vol.Required(CONF_TOKEN): str,
                    vol.Optional(CONF_PORT, default=DEFAULT_PORT): vol.Coerce(int),
                }
            ),
            errors=errors,
        )

    def _create_entry(self) -> ConfigFlowResult:
        """Create the config entry."""
        return self.async_create_entry(
            title=self._name or self._device_id or "NovaForge",
            data={
                CONF_HOST: self._host,
                CONF_PORT: self._port,
                CONF_DEVICE_ID: self._device_id,
                CONF_TOKEN: self._token or "",
            },
        )


    async def _async_register_home(self, endpoint: str, account: dict[str, Any]) -> None:
        """登录成功后把本机 HA 地址写进云端通讯录，手机端即免填地址自动发现。"""
        ha_url = self._local_ha_url()
        if not ha_url:
            _LOGGER.info("没有可用的 HA 外部/内部地址，跳过家庭登记")
            return
        outcome = await CloudAccount(self.hass, endpoint).async_register_home(
            account, ha_url, self.hass.config.location_name or "NovaForge 家庭"
        )
        if not outcome.get("ok"):
            # 登记失败不阻断安装：用户仍可在 App 里手工输入地址
            _LOGGER.warning(
                "家庭地址登记失败（%s）：%s", outcome.get("code"), outcome.get("message")
            )

    def _local_ha_url(self) -> str:
        """取本机对外的 HA 地址，优先云端可访问的外部地址。"""
        for value in (
            getattr(self.hass.config, "external_url", None),
            getattr(self.hass.config, "internal_url", None),
        ):
            text = str(value or "").strip().rstrip("/")
            if text.startswith("http://") or text.startswith("https://"):
                return text
        return ""


class NovaForgeOptionsFlow(OptionsFlow):
    """Configure server-side AI providers without exposing credentials to clients."""

    def __init__(self, entry: ConfigEntry) -> None:
        self._entry = entry

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if self._entry.data.get("hub") != "account":
            return self.async_abort(reason="not_account_hub")

        defaults = {
            "qwen_api_key": "",
            "qwen_model": "qwen-turbo",
            "qwen_vision_model": "qwen-vl-plus",
            "qwen_base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
            "mimo_api_key": "",
            "mimo_model": "mimo-v2.6-pro",
            "mimo_base_url": "https://api.xiaomimimo.com/v1",
            "deepseek_api_key": "",
            "deepseek_model": "deepseek-chat",
            "glm_api_key": "",
            "glm_model": "glm-4-flash",
            "doubao_api_key": "",
            "doubao_model": "doubao-1-5-lite-32k",
            "kimi_api_key": "",
            "kimi_model": "moonshot-v1-8k",
            "hunyuan_api_key": "",
            "hunyuan_model": "hunyuan-turbos-latest",
            "tencent_secret_id": "",
            "tencent_secret_key": "",
            "tencent_knowledge_base_id": "",
            "tencent_region": "ap-guangzhou",
            "docs_client_id": "",
            "docs_client_secret": "",
            "docs_redirect_uri": "",
            "docs_access_token": "",
            "docs_refresh_token": "",
            "meeting_secret_id": "",
            "meeting_secret_key": "",
            "meeting_sdk_id": "",
            "meeting_user_id": "",
        }
        current = dict(self._entry.options.get("ai") or self._entry.data.get("ai") or {})

        if user_input is not None:
            ai = dict(current)
            for key in defaults:
                ai[key] = str(user_input.get(key) or "").strip()
            options = dict(self._entry.options)
            options["ai"] = ai
            return self.async_create_entry(title="", data=options)

        schema = {
            vol.Optional(key, default=str(current.get(key) or fallback)): str
            for key, fallback in defaults.items()
        }
        return self.async_show_form(step_id="init", data_schema=vol.Schema(schema))
