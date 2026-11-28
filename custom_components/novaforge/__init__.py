"""The NovaForge integration."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PORT, CONF_TOKEN, Platform
from homeassistant.core import HomeAssistant

from .const import CONF_DEVICE_ID, DEFAULT_PORT, DOMAIN
from .coordinator import NovaForgeCoordinator

PLATFORMS: list[Platform] = [Platform.BINARY_SENSOR, Platform.SWITCH]


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up a NovaForge device or the account hub from a config entry."""
    if entry.data.get("hub") == "account":
        # 账号中枢：全 HA 仅一个，提供手机 App 登录与统一控制接口
        from .account import AccountHub

        hub = AccountHub(hass, entry)
        await hub.async_setup()
        hass.data.setdefault(DOMAIN, {})["account_hub"] = hub
        return True

    if entry.data.get("hub") == "github":
        # GitHub 绑定：账号中枢据此发布/刷新手机端自动发现信息
        hub = hass.data.get(DOMAIN, {}).get("account_hub")
        if hub is not None:
            hass.async_create_task(hub.async_publish_hub())
        return True

    coordinator = NovaForgeCoordinator(
        hass,
        host=str(entry.data[CONF_HOST]),
        port=int(entry.data.get(CONF_PORT, DEFAULT_PORT)),
        device_id=str(entry.data[CONF_DEVICE_ID]),
        token=str(entry.data.get(CONF_TOKEN, "")),
    )
    await coordinator.async_config_entry_first_refresh()

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a NovaForge config entry."""
    if entry.data.get("hub") in ("account", "github"):
        if entry.data.get("hub") == "account":
            hub = hass.data.get(DOMAIN, {}).pop("account_hub", None)
            if hub is not None:
                await hub.async_unload()
        return True
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        hass.data[DOMAIN].pop(entry.entry_id)
    return unload_ok
