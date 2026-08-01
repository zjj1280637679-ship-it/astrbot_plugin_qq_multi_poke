# QQ 连续戳一戳

这是一个独立的 AstrBot QQ 连戳插件，不导入、不修改、也不要求安装其他插件。

支持 AstrBot `4.26.7`，适用于 OneBot v11（`aiocqhttp`）QQ 平台。

## 安装

在 AstrBot 插件市场安装，或在插件管理中使用本仓库地址安装：

```text
https://github.com/zjj1280637679-ship-it/astrbot_plugin_qq_multi_poke
```

## 使用方式

- 普通文字或语音经 ASR 转写后，由模型调用 `qq_multi_poke`，例如“戳他十下”。
- 备用指令：`/连戳 QQ号 [次数]`。

插件只允许当前私聊对象或当前群内可核验成员作为目标；禁止戳机器人自己。每次
`send_poke` 都会等待完成后再发下一次，默认间隔 450ms，首个错误即停止且不会
自动重试。普通用户默认最多 10 次，AstrBot 管理员默认最多 20 次。

## 独立性边界

- 唯一运行时依赖是 AstrBot 4.26.7 的插件 API 和当前 QQ 平台提供的 OneBot
  `send_poke` / `get_group_member_info` 动作。
- 插件使用自己的配置、限次、冷却、并发锁和目标黑名单。
- 插件不读取其他插件的数据文件或 Python 模块。
- 如果另一个全局治理插件主动裁剪陌生 LLM 工具，`/连戳` 备用指令仍属于本插件，
  但要让模型看到 `qq_multi_poke`，仍需由该治理插件的管理员决定是否放行。这是
  AstrBot 全局工具面的外部策略，不是本插件的代码依赖。

## 配置

可在 AstrBot WebUI 中设置默认次数、普通用户与管理员上限、调用间隔、目标冷却
时间以及目标黑名单。插件不需要第三方 Python 依赖。

## 许可

[MIT License](LICENSE)
