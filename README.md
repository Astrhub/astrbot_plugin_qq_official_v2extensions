# astrbot_plugin_qq_official_v2extensions

可选的 QQ 官方 V2 扩展插件。它依赖本体 `astrhub/astrbot_plugin_qq_official_v2adapter`，服务就绪后通过 `qq-events` 绑定本插件，再调用 `qq-extension.command_catalog` 读取命令目录。

当前版本不注册 `v2menu`、群工具或控制页面，也不导入本体的 `v2` 包。本体还没有提供 `qq-extension` 时，插件保持未绑定，不访问本体数据库或网络连接。

读取目录时传入当次事件的 `qq_v2_ref` 和场景。需要会话自己的唤醒前缀或插件开关时，同时传入该事件的 `unified_msg_origin`。插件不保存 `generation` 或 `owner_token`。
