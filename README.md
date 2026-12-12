# astrbot_plugin_qq_official_v2extensions

可选的 QQ 官方 V2 扩展插件。它依赖本体 `astrhub/astrbot_plugin_qq_official_v2adapter`。服务就绪后通过 `qq-events` 绑定本插件，再调用 `qq-extension.menu_page` 显示 `v2menu`。

`v2menu` 和 `v2menu md` 只在 `qq_official_v2` 与 `qq_official_v2_webhook` 上调用 `menu_page` 后发送。`v2menu kb` 不调用该服务，仍由本体兼容桥签发键盘。服务未绑定、代次过期或没有 owner token 时直接报错，不本地拼帮助文本。Markdown 被 QQ 明确拒绝时，用 `plain=true` 再取纯文本。插件不传入管理员标记，不导入本体 `v2` 包，不访问本体数据库或连接。
`menu_page` 传入当次事件的 `qq_v2_ref`、场景和 `unified_msg_origin`。插件不保存 `generation` 或 `owner_token`。
