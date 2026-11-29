---
AIGC:
    Label: "1"
    ContentProducer: 001191440300708461136T1XGW3
    ProduceID: 698792bbe4e82ee6ccb56d3c5baba08b_d1c6a3cceb8711f1aa8b525400dc9a98
    ReservedCode1: rDCtbrirbgk2hTLP4O+yD/FM500oKK5cdeq09+pZ3EPe9K0u0sE9obIWdRuXmb2s14c6IiiZvoKzzR05zJBSkXINkt8z51Jb755wYNlB9yFk1BaoWK92Vnmh8nuBeBBVYMJQE1x5Y8nshF+ogJH+Ewm84JMXmSl4rugzIxZiYxHLpI1XQwoij8L1JWM=
    ContentPropagator: 001191440300708461136T1XGW3
    PropagateID: 698792bbe4e82ee6ccb56d3c5baba08b_d1c6a3cceb8711f1aa8b525400dc9a98
    ReservedCode2: rDCtbrirbgk2hTLP4O+yD/FM500oKK5cdeq09+pZ3EPe9K0u0sE9obIWdRuXmb2s14c6IiiZvoKzzR05zJBSkXINkt8z51Jb755wYNlB9yFk1BaoWK92Vnmh8nuBeBBVYMJQE1x5Y8nshF+ogJH+Ewm84JMXmSl4rugzIxZiYxHLpI1XQwoij8L1JWM=
---

# NovaForge for Home Assistant

NovaForge Studio 烧录的 ESP32 固件内置局域网 HTTP API 与 mDNS 广播，本集成把设备接进 Home Assistant：自动发现设备，输出引脚生成开关、输入引脚生成二元传感器。**不需要 MQTT Broker**，也不用刷 ESPHome / Tasmota。

2.0.0 起集成不再自带任何账号系统：登录、注册、会话续期、找回密码全部由腾讯云开发（CloudBase）上的 `login` 云函数统一完成，与手机 App、浏览器插件共用同一份账号与家庭通讯录。

## 三步安装

1. 点官网下载页的「下载 HA 集成源码」按钮，把 `novaforge-ha-2.0.0.zip` 下载到电脑并解压
2. 把解压出来的 `custom_components/novaforge` 整个文件夹，复制到 HA 配置目录下的 `custom_components/` 里
3. 重启 Home Assistant，打开「设置 → 设备与服务 → 添加集成」，搜索 **NovaForge**

也可以走 HACS：Custom repositories 填 `https://github.com/231ljk/ha-novaforg`，类别选 Integration。

## 配置流程（只有三步）

| 步骤 | 要填什么 | 说明 |
| --- | --- | --- |
| 1. 账号 | 邮箱 + 密码 | 与手机端同一账号；第一次用勾选「我是新用户，帮我创建账号」，同一表单内直接建号（密码 ≥ 6 位，另设密保词用于找回） |
| 2. 设备 | 选一台自动扫描到的设备 | 没扫到就先跳过，之后「添加集成」再补；也可手动填 IP 与设备口令 |
| 3. 完成 | — | 登录成功即把本机 HA 地址登记到云端家庭通讯录，手机端同账号免填地址 |

## 目录结构（2.0.0）

```
custom_components/novaforge/
├── __init__.py          入口：账号中枢 + 设备协调器
├── const.py             常量（域、端点、轮询周期）
├── cloud_account.py     云函数账号客户端（唯一账号通道）
├── account.py           账号中枢：会话签发、家庭登记、手机端接口
├── config_flow.py       单入口配置流程：账号 → 设备 → 完成
├── coordinator.py       设备状态轮询与写控制
├── switch.py            输出引脚 → switch
├── binary_sensor.py     输入引脚 → binary_sensor
├── ai_gateway.py        AI 能力网关
├── tencent_services.py  腾讯生态服务
├── manifest.json        2.0.0，local_polling
├── strings.json         源文案
└── translations/        en / zh-Hans
```

`_legacy_v1/` 存放已废弃的旧开发服务器与早期自建账号代码，不参与发布，也不会被打进源码包。

## 账号安全

- 密码只在云端校验，HA 侧仅保存云端签发的会话令牌（`token` + `tokenTs`），不落密码
- 会话约 30 天，集成每天自动 `session-verify` 续期，失败只记日志不影响本地设备控制
- 旧的 SMTP 邮箱服务器、Gitee OAuth、微信 AppSecret 换 openid 等方案已彻底移除

## 从旧版升级

2.0.0 为全新代码结构，升级步骤：删除旧的 NovaForge 集成条目 → 重启 → 重新添加集成并用统一账号登录。已接入的 ESP32 设备固件无需改动。

## 兼容性

- Home Assistant 2024.6 及以上
- 设备与 HA 在同一局域网；`/api/state` 可匿名只读，`/api/set` 校验烧录时写入的设备令牌
*（内容由AI生成，仅供参考）*
