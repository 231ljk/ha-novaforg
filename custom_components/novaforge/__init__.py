"""The NovaForge integration."""

from __future__ import annotations

import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PORT, Platform
from homeassistant.core import HomeAssistant, callback

from .const import CONF_DEVICE_ID, CONF_TOKEN, DEFAULT_PORT, DOMAIN

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [Platform.BINARY_SENSOR, Platform.SWITCH]


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up a NovaForge device, or the account hub that everything leans on."""
    domain_data = hass.data.setdefault(DOMAIN, {})

    if entry.data.get("hub") == "account":
        # 账号中枢：整台 HA 只保留一个，统一云账号登录、家庭登记与手机端接口
        from .account import AccountHub

        hub = AccountHub(hass, entry)
        await hub.async_setup()
        domain_data["account_hub"] = hub
        return True

    from .coordinator import NovaForgeCoordinator

    coordinator = NovaForgeCoordinator(
        hass,
        host=str(entry.data[CONF_HOST]),
        port=int(entry.data.get(CONF_PORT, DEFAULT_PORT)),
        device_id=str(entry.data.get(CONF_DEVICE_ID, entry.data[CONF_HOST])),
        token=str(entry.data.get(CONF_TOKEN, "")),
    )
    await coordinator.async_config_entry_first_refresh()

    domain_data[entry.entry_id] = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    hub = domain_data.get("account_hub")
    if hub is not None:
        hass.async_create_task(_async_register_home(hub))
    return True


async def _async_register_home(hub) -> None:
    """把本机地址同步到云端家庭通讯录，失败只告警不阻断。"""
    try:
        await hub.async_register_cloud_home()
    except Exception as err:  # noqa: BLE001
        _LOGGER.debug("登记家庭地址失败：%s", err)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a NovaForge config entry."""
    domain_data = hass.data.get(DOMAIN)

    if entry.data.get("hub") == "account":
        hub = (domain_data or {}).pop("account_hub", None)
        if hub is not None:
            await hub.async_unload()
        return True

    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok and domain_data is not None:
        domain_data.pop(entry.entry_id, None)
    return unload_ok


@callback
def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """旧版 v1 条目统一迁移到 2.0.0 结构。"""
    if entry.version > 1:
        return True
    data = dict(entry.data)
    if entry.data.get("hub") == "github":
        # GitHub 发布链路在 2.0.0 已并入账号中枢，独立条目直接作废
        hass.async_create_task(hass.config_entries.async_remove(entry.entry_id))
        return True
    data.setdefault(CONF_TOKEN, "")
    hass.config_entries.async_update_entry(entry, data=data, version=1)
    return True
