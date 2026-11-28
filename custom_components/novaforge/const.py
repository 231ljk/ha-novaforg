"""Constants for the NovaForge integration."""

DOMAIN = "novaforge"

CONF_DEVICE_ID = "device_id"

DEFAULT_PORT = 80

# 手机与 HA 插件共用的同一个 GitHub OAuth 应用（Device Flow，无需回调地址）
GITHUB_CLIENT_ID = "Ov23liGYZuxISGkahFRw"
GITHUB_SCOPES = "read:user gist"
GITHUB_API = "https://api.github.com"
GIST_FILE = "novaforge-hub.json"
