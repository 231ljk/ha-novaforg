"""Constants for the NovaForge integration."""
from __future__ import annotations

DOMAIN = "novaforge"
NAME = "NovaForge"
MANUFACTURER = "NovaForge"

CLOUD_ENDPOINT_DEFAULT = (
    "https://very-squid-d5gwcdki10d56d962-1454056908.ap-shanghai.app.tcloudbase.com/login"
)

CONF_EMAIL = "email"
CONF_PASSWORD = "password"
CONF_HA_URL = "ha_url"
CONF_DEVICE_ID = "device_id"
CONF_TOKEN = "token"
CONF_PIN = "pin"

DEFAULT_PORT = 80
SCAN_TIMEOUT = 3
UPDATE_INTERVAL = 30
REGISTER_INTERVAL = 1800
