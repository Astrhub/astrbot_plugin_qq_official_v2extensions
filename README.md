# QQ 官方 V2 扩展插件 (astrbot_plugin_qq_official_v2extensions)

为 QQ 官方 V2 适配器提供 `v2menu` 聊天菜单、消息键盘和群管理工具。全部功能在 AstrBot 插件配置中按需开启。
> [!TIP]
> 本插件依赖 [QQ 官方 V2 适配器](https://github.com/Astrhub/astrbot_plugin_qq_official_v2adapter)，需要先安装并配置适配器。

## 环境要求

| 依赖 | 版本要求 | 说明 |
| --- | --- | --- |
| AstrBot | `>= 4.30.4` | 插件配置、事件与 LLM 工具 |
| QQ 官方 V2 适配器 | `>= 1.3.1, < 2` | 提供 `qq-extension`、`qq-events` 和 `qq-native` 服务 |

## 功能

- 聊天菜单：`v2menu` 查看纯文本帮助，`v2menu md` 查看 Markdown 帮助，`v2menu kb` 发送消息键盘。
- 群工具：10 个查询工具默认开启，5 个群管理写操作默认关闭，可分别勾选启用。
- 权限控制：群管理操作和消息历史查询允许 QQ 群主、群管理员或当前会话中的 AstrBot 管理员执行，入群策略查询仅限当前会话中的 AstrBot 管理员，普通成员默认只能查询自己的资料。
- 操作记录：群管理写入记录和入群审批凭证由本插件保存，结果未知或部分成功时不会自动重放。

## 安装

### 两种方式
**插件市场**：搜索 `QQ 官方 V2 扩展` 并安装。

**链接安装**： 在 AstrBot 插件管理中选择“从 Git 仓库安装”，输入：

   ```text
   https://github.com/Astrhub/astrbot_plugin_qq_official_v2extensions
   ```

安装并启用本插件后，在插件配置中调整菜单和群工具选项，保存后插件自动重载。

## 配置

### 聊天菜单

| 配置项 | 类型 | 默认值 | 说明 |
| --- | --- | ---: | --- |
| `chat.menu_enabled` | bool | `true` | 响应 `v2menu` 命令 |
| `chat.keyboard_allowed` | bool | `true` | 允许 `v2menu kb` 发送消息键盘，需要适配器启用“回调按钮键盘” |

### 群工具

| 配置项 | 类型 | 默认值 | 说明 |
| --- | --- | ---: | --- |
| `group_tools.query_tools` | list | 全部 10 项 | 启用的查询工具：群信息、成员资料、成员列表、搜索近期成员、消息历史、禁言列表、群黑名单、入群申请、入群策略、操作结果 |
| `group_tools.write_tools` | list | 空 | 勾选后开放的群管理操作：禁言成员、移出成员、修改黑名单、审批入群、撤回群消息；撤回权限和消息时限由 QQ 官方接口判定 |
| `group_tools.member_profile_readers` | string | `group_admin` | 谁可以查看其他成员资料；可选 `group_admin`（群管理者，含当前会话中的 AstrBot 管理员）或 `everyone`（全体群成员） |

### 高级设置

| 配置项 | 类型 | 默认值 | 范围 | 说明 |
| --- | --- | ---: | --- | --- |
| `advanced.keyboard_timeout_seconds` | int | `30` | 1–120 | 键盘发送等待超时；超时后停止等待，不重复发送 |
| `advanced.cache_seconds` | int | `0` | 0–3600 | 成员资料缓存时间；`0` 表示每次查询 QQ，管理员身份始终实时核验 |
| `advanced.approval_ttl_seconds` | int | `300` | 30–3600 | 入群审批凭证有效期；过期后需要重新查询待审批申请 |

## 使用

### 聊天菜单

在已配置的 QQ V2 会话中发送：

```text
v2menu
v2menu md
v2menu kb
```

菜单只对 `qq_official_v2`（WebSocket）和 `qq_official_v2_webhook`（Webhook）事件生效。群聊中需要按会话规则唤醒机器人，例如 @机器人或引用机器人已发送的消息。

使用 `v2menu kb` 需要在适配器设置中开启“启用回调按钮键盘”。

### 群工具

群工具只在当前 QQ V2 群聊中执行，通过适配器的 `qq-native` 服务读取和操作 QQ；查询结果中的成员与群标识保持为字符串 OpenID。

- 查询工具：查看群信息、当前成员资料、成员列表、近期成员搜索、消息历史、禁言列表、群黑名单、入群申请、入群策略和操作结果。
- 管理操作：禁言成员、移出成员、修改群黑名单、审批入群和撤回群消息；仅在勾选后开放，并且需要机器人拥有对应 QQ 权限。
- QQ 群主、群管理员或当前会话中的 AstrBot 管理员可以使用群管理查询、消息历史查询与写操作；入群策略查询仅限当前会话中的 AstrBot 管理员。
- 审批入群前请先开启“入群申请”查询。移出成员和修改黑名单是两个独立操作。
- 普通成员默认只能查询自己的成员资料；其他成员资料由 `group_tools.member_profile_readers` 控制。

### 操作结果与凭证

群管理写入记录和审批凭证使用插件 KV 保存。审批凭证过期后，请重新查询待审批的申请。消息撤回必须使用历史查询返回的真实 QQ `message_id`，不能使用 AstrBot 本地历史 ID。结果未知或只完成一部分时，请使用“操作结果”工具按原操作 ID 查询，不要重复提交。

## 限制与排障

- 仅支持 QQ 官方 V2 平台（WebSocket 或 Webhook）；其他平台不会触发菜单或群工具。
- 群工具不会跨群执行，也不能替代 QQ 权限或管理员身份校验。
- 结果未知、部分成功或回执读取失败时不会自动重放；先按原操作 ID 查询结果。
- 菜单和键盘只发送到当前 QQ V2 会话，不能绕过适配器的来源和代次约束。

## 许可

本项目使用 [AGPL-3.0](LICENSE)。
