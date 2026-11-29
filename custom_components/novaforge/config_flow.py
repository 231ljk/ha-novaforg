"""NovaForge 配置流程：统一云账号 + 设备接入，一个入口三步内完成。"""

from __future__ import annotations

import asyncio
import socket
from ipaddress import ip_network
from typing import Any

import aiohttp
import voluptuous as vol

from homeassistant import config_entries
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.core import callback
from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .cloud_account import CloudAccount, normalize_email
from .const import (
    CONF_DEVICE_ID,
    CONF_EMAIL,
    CONF_HA_URL,
    CONF_PASSWORD,
    CONF_TOKEN,
    DEFAULT_PORT,
    DOMAIN,
    SCAN_TIMEOUT,
)
from .coordinator import NovaForgeCoordinator

ACCOUNT_UNIQUE_ID = f"{DOMAIN}_account"
SKIP_DEVICE = "__skip__"


def _lan_ip() -> str:
    """取本机在局域网内的出口地址。"""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("8.8.8.8", 80))
        return sock.getsockname()[0]
    except OSError:
        return ""
    finally:
        sock.close()


def _clean_host(raw: Any) -> str:
    text = str(raw or "").strip()
    for prefix in ("http://", "https://"):
        if text.startswith(prefix):
            text = text[len(prefix) :]
    return text.strip("/").split("/")[0].split(":")[0]


class NovaForgeConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """账号登录与设备接入。"""

    VERSION = 1

    def __init__(self) -> None:
        self._session: dict[str, Any] = {}
        self._device: dict[str, Any] = {}
        self._hosts: list[str] = []

    # ---------- 账号 ----------
    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """第一步：用 NovaForge 账号登录（与手机端同一账号）。"""
        errors: dict[str, str] = {}
        existing = self._account_entry()
        if existing is not None:
            self._session = {
                CONF_EMAIL: existing.data.get(CONF_EMAIL, ""),
                "token": existing.data.get("token", ""),
                "tokenTs": existing.data.get("tokenTs", 0),
                "name": existing.data.get("name", ""),
            }
            return await self.async_step_device()

        if user_input is not None:
            cloud = CloudAccount(self.hass)
            email = normalize_email(user_input.get(CONF_EMAIL))
            password = str(user_input.get(CONF_PASSWORD) or "")
            if user_input.get("create_account"):
                return await self.async_step_register(
                    {CONF_EMAIL: email, CONF_PASSWORD: password}
                )
            result = await cloud.async_login(email, password)
            if result["ok"]:
                self._session = self._session_from(result["account"], email)
                return await self.async_step_device()
            errors["base"] = self._error_key(result)
            if result.get("code") == "BAD_CREDENTIALS":
                errors["base"] = "not_registered"

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_EMAIL): str,
                    vol.Required(CONF_PASSWORD): str,
                    vol.Optional("create_account", default=False): bool,
                }
            ),
            errors=errors,
            description_placeholders={"name": "NovaForge"},
        )

    async def async_step_register(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """新用户注册：邮箱 + 密码 + 密保词。"""
        errors: dict[str, str] = {}
        if user_input is not None:
            cloud = CloudAccount(self.hass)
            email = normalize_email(user_input.get(CONF_EMAIL))
            password = str(user_input.get(CONF_PASSWORD) or "")
            result = await cloud.async_register(
                email, password, user_input.get("name", ""), user_input.get("security_word", "")
            )
            if result["ok"]:
                self._session = self._session_from(result["account"], email)
                return await self.async_step_device()
            errors["base"] = self._error_key(result)

        return self.async_show_form(
            step_id="register",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_EMAIL, default=self._session.get(CONF_EMAIL, "")): str,
                    vol.Required(CONF_PASSWORD, default=self._session.get(CONF_PASSWORD, "")): str,
                    vol.Optional("name", default=""): str,
                    vol.Required("security_word"): str,
                }
            ),
            errors=errors,
        )

    # ---------- 设备 ----------
    async def async_step_device(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """第二步：选择家庭里的 NovaForge 设备。"""
        errors: dict[str, str] = {}
        if user_input is not None:
            host = str(user_input.get(CONF_HOST) or "").strip()
            if host == SKIP_DEVICE:
                return await self._async_finish(skip_device=True)
            host = _clean_host(host)
            port = int(user_input.get(CONF_PORT) or DEFAULT_PORT)
            data = {
                CONF_HOST: host,
                CONF_PORT: port,
                CONF_DEVICE_ID: str(user_input.get(CONF_DEVICE_ID) or host),
                CONF_TOKEN: str(user_input.get(CONF_TOKEN) or ""),
                CONF_HA_URL: str(user_input.get(CONF_HA_URL) or ""),
            }
            if await self._async_probe(host, port, data[CONF_TOKEN]):
                self._device = data
                return await self._async_finish()
            errors["base"] = "cannot_connect"

        if not self._hosts:
            self._hosts = await self._async_discover()
        options = [{"value": host, "label": f"NovaForge（{host}）"} for host in self._hosts]
        options.append({"value": SKIP_DEVICE, "label": "先跳过，稍后再添加设备"})
        default = self._hosts[0] if self._hosts else SKIP_DEVICE

        return self.async_show_form(
            step_id="device",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_HOST, default=default): vol.In(
                        {item["value"]: item["label"] for item in options}
                    ),
                    vol.Optional(CONF_PORT, default=DEFAULT_PORT): int,
                    vol.Optional(CONF_DEVICE_ID, default=""): str,
                    vol.Optional(CONF_TOKEN, default=""): str,
                    vol.Optional(CONF_HA_URL, default=""): str,
                }
            ),
            errors=errors,
            description_placeholders={"found": str(len(self._hosts))},
        )

    async def _async_discover(self) -> list[str]:
        """扫描局域网内的 NovaForge 设备。"""
        try:
            local_ip = await self.hass.async_add_executor_job(_lan_ip)
        except Exception:  # noqa: BLE001
            return []
        if not local_ip:
            return []
        try:
            network = ip_network(f"{local_ip}/24", strict=False)
        except ValueError:
            return []
        session = async_get_clientsession(self.hass)
        timeout = aiohttp.ClientTimeout(total=SCAN_TIMEOUT)

        async def probe(host: str) -> str | None:
            try:
                async with session.get(f"http://{host}/api/state", timeout=timeout) as resp:
                    if resp.status != 200:
                        return None
                    payload = await resp.json(content_type=None)
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
                return None
            if isinstance(payload, dict) and (
                payload.get("device_id") or payload.get("firmware") or "novaforge" in str(payload).lower()
            ):
                return host
            return None

        hosts = [str(host) for host in network.hosts()]
        results = await asyncio.gather(*(probe(host) for host in hosts), return_exceptions=True)
        return [item for item in results if isinstance(item, str)]

    async def _async_probe(self, host: str, port: int, token: str) -> bool:
        try:
            coordinator = NovaForgeCoordinator(
                self.hass,
                host=host,
                port=port,
                device_id=host,
                token=token,
            )
            await coordinator.async_config_entry_first_refresh()
        except Exception:  # noqa: BLE001
            return False
        return True

    async def _async_finish(self, skip_device: bool = False) -> FlowResult:
        """落库：先确保账号中枢存在，再创建设备条目。"""
        if self._account_entry() is None and self._session:
            await self._async_create_account_entry()
        if skip_device:
            return self.async_abort(reason="account_only")
        return self.async_create_entry(
            title=f"NovaForge {self._device.get(CONF_DEVICE_ID, '')}",
            data=self._device,
        )

    async def _async_create_account_entry(self) -> None:
        payload = {
            "hub": "account",
            CONF_EMAIL: self._session.get(CONF_EMAIL, ""),
            "token": self._session.get("token", ""),
            "tokenTs": self._session.get("tokenTs", 0),
            "name": self._session.get("name", ""),
        }
        result = await self.hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "account"}, data=payload
        )
        if result.get("type") is not config_entries.FlowResultType.CREATE_ENTRY:
            return

    # ---------- source=account ----------
    async def async_step_account(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """内部来源：由设备流程一并创建账号中枢。"""
        if user_input:
            await self.async_set_unique_id(ACCOUNT_UNIQUE_ID)
            self._abort_if_unique_id_configured()
            data = dict(user_input)
            data["hub"] = "account"
            return self.async_create_entry(title="NovaForge 账号", data=data)
        return self.async_abort(reason="account_only")

    # ---------- 工具 ----------
    def _account_entry(self) -> config_entries.ConfigEntry | None:
        for entry in self.hass.config_entries.async_entries(DOMAIN):
            if entry.data.get("hub") == "account":
                return entry
        return None

    @staticmethod
    def _session_from(account: dict[str, Any], email: str) -> dict[str, Any]:
        return {
            CONF_EMAIL: str(account.get("email") or email),
            "token": str(account.get("token") or ""),
            "tokenTs": account.get("tokenTs") or account.get("token_ts") or 0,
            "name": str(account.get("name") or ""),
        }

    @staticmethod
    def _error_key(result: dict[str, Any]) -> str:
        if result.get("network_error"):
            return "cannot_connect"
        code = str(result.get("code") or "")
        mapping = {
            "BAD_CREDENTIALS": "invalid_auth",
            "EMAIL_TAKEN": "email_taken",
            "RATE_LIMITED": "rate_limited",
            "CLOUD_UNAVAILABLE": "cannot_connect",
            "INVALID_PARAM": "invalid_param",
        }
        return mapping.get(code, "unknown")

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: config_entries.ConfigEntry) -> config_entries.OptionsFlow:
        return NovaForgeOptionsFlow(config_entry)


class NovaForgeOptionsFlow(config_entries.OptionsFlow):
    """只暴露账号续期与家庭地址登记。"""

    def __init__(self, entry: config_entries.ConfigEntry) -> None:
        self._entry = entry

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            cloud = CloudAccount(self.hass)
            email = normalize_email(user_input.get(CONF_EMAIL))
            password = str(user_input.get(CONF_PASSWORD) or "")
            if password:
                result = await cloud.async_login(email, password)
                if not result["ok"]:
                    errors["base"] = NovaForgeConfigFlow._error_key(result)
                    return self.async_show_form(step_id="init", data_schema=self._schema(), errors=errors)
                account = result["account"]
                data = dict(self._entry.data)
                data.update(
                    {
                        CONF_EMAIL: str(account.get("email") or email),
                        "token": str(account.get("token") or ""),
                        "tokenTs": account.get("tokenTs") or account.get("token_ts") or 0,
                        "name": str(account.get("name") or ""),
                    }
                )
                self.hass.config_entries.async_update_entry(self._entry, data=data)
            return self.async_create_entry(title="", data={})
        return self.async_show_form(step_id="init", data_schema=self._schema())

    def _schema(self) -> vol.Schema:
        return vol.Schema(
            {
                vol.Required(CONF_EMAIL, default=self._entry.data.get(CONF_EMAIL, "")): str,
                vol.Optional(CONF_PASSWORD, default=""): str,
            }
        )
