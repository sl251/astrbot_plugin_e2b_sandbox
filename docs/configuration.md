# 配置参考

[返回首页](../README.md)

插件配置首屏仅显示 **6 项常用设置 + 4 个默认折叠的下拉分组**（保留全部平铺兼容键并在首次加载时无损迁移，旧版升级不丢失任何设置）：

### 1. 常用设置（默认直接可见）

| 配置项 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `e2b_api_keys` | 字符串列表 | 空 | 每行一个 E2B API Key（支持 `e2b_xxx # 主力号` 添加备注）；新沙箱轮询，旧沙箱绑定原 Key |
| `proxy` | 字符串 | 空 | 能直连 E2B 时留空，否则填写 AstrBot 所在环境可访问的代理地址 |
| `sandbox_scope` | 字符串 | `session` | 群聊隔离方式：`session`（全群共享）或 `group_member`（成员独立） |
| `enable_user_whitelist` | 布尔值 | `true` | 开启后仅白名单用户可用（名单为空时无人可用，群规则设为「允许全群」的群除外）；关闭则对所有人开放 |
| `user_whitelist` | 字符串列表 | 空 | 白名单用户 ID（如 QQ 号），仅在开启白名单时显示 |
| `billing_preset` | 字符串 | `off` | E2B 规格计费预设：可选 `off`（不估算）、`e2b_2c512m`、`e2b_2c1g`、`e2b_2c4g`、`e2b_4c8g`、`e2b_8c8g`或 `custom` 自定义费率 |
| `estimated_hourly_usd` | 浮点数 | `0.0` | 自定义每小时费率（美元），仅在选择 `billing_preset = custom` 时显示 |

### 2. 折叠分组：用量限制与预算（`quota_settings`）

| 配置项 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `monthly_budget_usd` | 浮点数 | `0.0` | 每月预估预算上限（美元，`0` 不限制；选择「不估算费用」时预算停用，已填金额会保留） |
| `user_daily_calls` / `group_daily_calls` | 整数 | `0` | 个人 / 群聊每日调用次数上限（`0` 不限制，按 UTC 重置） |
| `user_daily_runtime` / `group_daily_runtime` / `global_daily_runtime` | 整数 | `0` | 个人 / 群聊 / 全局每日运行秒数上限（`0` 不限制；`3600` = 1 小时，`86400` = 24 小时） |
| `user_cooldown_seconds` / `group_cooldown_seconds` | 整数 | `0` | 个人 / 群聊调用最小间隔秒数（`0` 不限制） |

### 3. 折叠分组：并发与休眠（`runtime_settings`）

| 配置项 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `max_running_sandboxes` | 整数 | `3` | 同时运行沙箱上限（`1–20`；休眠不占名额） |
| `timeout` | 整数 | `60` | 单次代码执行超时（秒，最小 `5`） |
| `idle_pause_seconds` | 整数 | `30` | 无任务空闲后自动休眠秒数（`5–3600`） |
| `paused_sandbox_retention_hours` | 整数 | `12` | 休眠保留时长（小时，`1–720`），到期自动销毁 |
| `max_queue_size` / `queue_wait_timeout` | 整数 | `10` / `15` | 满载排队上限（`0–100`）与最长等待秒数（`1–120`） |
| `allow_keep_running` | 布尔值 | `false` | 是否允许模型在执行后保持沙箱运行（空闲暂停仍生效） |

### 4. 折叠分组：文件与输出（`file_settings`）

| 配置项 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `max_output_length` | 整数 | `2000` | 返回给模型的文本输出上限（字符，`200–20000`） |
| `max_upload_file_size_mb` / `max_return_file_size_mb` | 整数 | `20` / `5` | 单个附件上传（`1–100` MB）与结果回传（`1–50` MB）上限 |
| `file_retention_hours` | 整数 | `24` | 本地 `exports/` 缓存保留时长（小时，`1–168`） |
| `execution_history_days` | 整数 | `30` | 脱敏执行历史保留天数（`7–365`），不含代码与附件 |

### 5. 折叠分组：模型工具与兼容（`tool_settings`）

| 配置项 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `default_template` | 字符串 | 空 | 仅适用于 E2B。显式指定的模板优先，其次用账号模板，最后使用此默认值 |
| `prefer_e2b_for_code` | 布尔值 | `true` | 开启后日常计算、绘图和附件任务优先引导走云端沙箱 |
| `hide_restricted_local_tools` | 布尔值 | `true` | 会话为 `local` 且要求管理员时，为非管理员隐藏本机命令执行工具 |
| `e2b_api_key` | 字符串 | 空 | 旧版单 Key 升级迁移用，新安装留空即可 |

## 费用估算与预算

费用估算默认关闭。选择与实际沙箱规格相符的 `billing_preset`，或使用 `custom` 填写每小时费率，再按需设置月预算。该预设只影响插件的费用估算，不会改变云端沙箱规格。

日用量按 UTC 重置。启用时长限制或预算后，插件会根据剩余额度控制新建、恢复及运行中的沙箱，并尝试暂停超限实例。受网络延迟、外部操作和暂停状态未确认等因素影响，实际用量可能超出估算。插件统计不等同于 E2B 账单，也不会读取账户赠送额度。
