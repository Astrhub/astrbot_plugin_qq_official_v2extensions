# astrbot_plugin_qq_official_v2extensions

可选的 QQ 官方 V2 扩展插件。它依赖本体 `astrhub/astrbot_plugin_qq_official_v2adapter` 的 `qq-events`、`qq-extension` 和 `qq-native`。

`v2menu` 和 `v2menu kb` 在 `qq_official_v2` 与 `qq_official_v2_webhook` 上调用本体菜单服务。插件不持有键盘票据，不导入本体 `v2` 包，不访问本体数据库或连接。

群工具由本插件注册。授权、入群 flag 和操作账本都在扩展内；QQ 读写走 `qq-native` 具名方法。工具只接受这两个平台上的群事件，并用 `qq_v2_reply_ref` 的签名来源绑定操作者和群。宿主管理员看 `event.is_admin()`，群管理还要读到当前操作者的 `owner` 或 `admin`。写操作用扩展生成的 operation id，`rejected`、`unknown` 和 `partial` 只返回已有结果。
