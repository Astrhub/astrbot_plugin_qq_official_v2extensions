# astrbot_plugin_qq_official_v2extensions

可选的 QQ 官方 V2 扩展插件。它依赖本体 `astrhub/astrbot_plugin_qq_official_v2adapter`。服务就绪后通过 `qq-events` 绑定本插件。普通 `v2menu` 由扩展调用 `qq-extension.menu_page`，`v2menu kb` 由扩展调用本体 `qq-extension.send_menu_keyboard`。

`v2menu` 和 `v2menu md` 只在 `qq_official_v2` 与 `qq_official_v2_webhook` 上调用 `menu_page` 后发送。`v2menu kb` 在同一平台、真实唤醒且已取得绑定和 `qq_v2_reply_ref` 时调用 `send_menu_keyboard`；未绑定或没有 reply ref 时返回，由本体兼容桥处理。服务异常不在扩展侧重发。插件不持有键盘票据，不导入本体 `v2` 包，不访问本体数据库或连接。
`menu_page` 传入当次事件的 `qq_v2_ref`。`send_menu_keyboard` 传入 `qq_v2_reply_ref` 的副本、场景和查询；`unified_msg_origin` 只在非空字符串时放入 options。调用超过 30 秒抛出超时，不重发。插件不保存 `generation` 或 `owner_token`。
