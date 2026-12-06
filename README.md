# AstrBot E2B 云沙箱插件

[![Release](https://img.shields.io/github/v/release/sl251/astrbot_plugin_e2b_sandbox?color=blueviolet)](https://github.com/sl251/astrbot_plugin_e2b_sandbox/releases/latest)
[![Stars](https://img.shields.io/github/stars/sl251/astrbot_plugin_e2b_sandbox)](https://github.com/sl251/astrbot_plugin_e2b_sandbox/stargazers)
![AstrBot](https://img.shields.io/badge/AstrBot-%3E%3D4.9.2-orange)
![Python](https://img.shields.io/badge/Python-3.10%2B-blue)
[![License](https://img.shields.io/github/license/sl251/astrbot_plugin_e2b_sandbox)](LICENSE)

面向 AstrBot 的大模型与 Agent 云端执行基础设施，通过默认的 [E2B](https://e2b.dev/) 或其他沙箱供应商提供独立的 Python 运行环境、会话级状态管理和文件交互能力

模型通过工具调用执行代码、读写文件并获取运行结果，计算任务在云端完成，与 AstrBot 宿主机分离，支持 Windows、Linux 和 Docker 部署

## 功能

- **云端执行**：为模型提供独立的 Python 运行环境，支持代码执行、依赖安装和网络访问
- **文件交互**：支持聊天附件上传、生成文件及多张图片回传
- **会话持久化**：多轮工具调用共享沙箱内的文件与变量，支持自动休眠、恢复和销毁
- **资源调度**：多云凭据池、账号调度、故障切换、并发控制与请求排队
- **访问控制**：用户白名单、群聊规则及成员级沙箱隔离
- **可观测性**：WebUI 控制台、运行统计、执行历史、费用估算及用量限制

## 架构

```mermaid
flowchart LR
    U["LLM / Agent"] <-->|工具调用| A["AstrBot"]
    subgraph Host["AstrBot 宿主机"]
        A <--> P["E2B 沙箱插件"]
        P -.- W["WebUI 控制台"]
    end
    P <-->|代码 / 文件| C["云沙箱供应商（默认 E2B）"]
    C --- S["Sandbox A / B / N"]
```

## 管理控制台

入口：AstrBot WebUI → 插件 → E2B 云沙箱插件 → dashboard

![E2B 云沙箱控制台](docs/assets/dashboard.png)

运行监控、沙箱实例、群聊规则、云商与密钥四个页签。可查看运行统计、实例、费用估算和配置体检，也可管理云商账号、测试连接、校准额度与试算路由。查看本地统计不会唤醒休眠沙箱

## 安装与配置

1. 在 AstrBot 插件市场安装，或使用仓库地址：

   ```text
   https://github.com/sl251/astrbot_plugin_e2b_sandbox
   ```

2. 前往 [E2B 控制台](https://console.e2b.dev/) 注册并创建 API Key
3. 打开插件配置，填写以下内容：

   | 设置 | 怎么填 |
   | --- | --- |
   | E2B API Keys | 填入刚创建的 Key，每行一个 |
   | 代理地址 | 能直连 E2B 就留空，否则填写 AstrBot 所在环境可访问的代理 |
   | 白名单用户 ID | 填写自己的用户 ID（如 QQ 号）。白名单默认开启且为空，不填写就无法正常试用（允许全群的例外规则除外） |

4. 保存配置并重载插件，建议先私聊测试

**不用开启 AstrBot 自带的沙箱** 在「设置 → 普通配置 → 使用电脑能力 → 运行环境」中选择 `none` 即可；仍需要本机执行功能时可选择 `local`，并保留本机执行需要管理员的限制

如果手动限制了人格的可用工具，请确认启用了 `e2b_sandbox_*` 工具

<details>
<summary>依赖没有自动安装？</summary>

在运行 AstrBot 的 Python 环境中执行：

```bash
pip install 'e2b-code-interpreter>=2.3.0,<3.0.0'
```

</details>

### 首次试用

私聊发「用 E2B 云沙箱生成一份三行的示例 CSV，先不用发送」。确认生成后，再让它用沙箱跑一次简单计算，最后说「把前面那份 CSV 发给我」。在控制台的「运行监控」里可以确认是否真的调用了沙箱

从 v1.8.1 起，同一会话里先前导出的文件可以在后续轮次继续回传。后续执行没有生成文件或报错，不会清空旧列表；文件过期或插件重载后不再保留在列表里

## 多云供应商

原有的 `e2b_api_keys`、`e2b_api_key` 配置和已有 E2B 会话继续使用。要添加其他供应商，打开控制台「云商与密钥」配置账号

| 供应商 ID | Python 执行方式 | 休眠支持 |
| --- | --- | --- |
| `e2b`（默认） | 原生 Code Interpreter | 随 SDK 能力提供 |
| `freestyle` | MicroVM 内的常驻 Python Worker | 支持，已保存实例可按上限清理 |
| `e2b_compatible` | 原生 Code Interpreter 或常驻 Python Worker | 按端点与账号能力配置，包含 Novita 预设和自定义端点 |
| `blaxel` | MicroVM 内的常驻 Python Worker | 支持 |

- 新会话可按免费优先、固定优先级、轮询或最少负载调度。付费账号自动回退默认关闭
- 群聊规则可设为 `auto`，也可用 `provider:<id>` 或 `account:<id>` 绑定供应商或账号。供应商和账号均可设为启用、停新或停用
- 控制台标明额度来源，包括官方查询、管理员校准、本地估算和未知。供应商定价及额度以各自账户为准
- 第三方 Python 包可通过 `astrbot_sandbox.providers` 注册扩展，经管理员批准后加载。详见 [Provider 扩展开发指南](docs/provider_extension_guide.md)

## E2B 费用

- Hobby 套餐无月费，提供一次性 **$100 用量额度**
- 默认规格（2 vCPU / 512 MiB）约 **$0.109/小时**，按沙箱实际运行秒数计费
- 插件默认在执行结束后自动休眠，暂停期间不收取运行费用

<details>
<summary>套餐与计费细节</summary>

| 套餐 | 月费 | 同时运行上限 | 单次连续运行 |
| --- | --- | --- | --- |
| Hobby | $0 + 用量费 | 10 台 | 1 小时 |
| Pro | $150 + 用量费 | 100 台（可扩展） | 24 小时 |

部分新账号需要一次性支付 $5 验证银行卡，该费用计入用量额度，不可退款

默认规格每秒约 $0.00003025，每天累计运行 1000 秒，一个月约 $0.91，不含模型 API 费用

插件内的费用估算需手动开启，所选预设不会改变云端沙箱规格，估算也不代表实际账单

</details>

定价核对日期：2026-12-04，以 [E2B 官方定价](https://e2b.dev/pricing) 为准

## 使用须知

- 默认群聊使用共享沙箱（`session`），群成员之间没有文件隔离。处理个人文件时建议切换为成员独立模式（`group_member`），并注意文件会上传至 E2B
- 默认执行完成后自动休眠，仍在运行的空闲沙箱会在 30 秒后暂停；休眠超过 12 小时后自动销毁，重要文件请及时保存
- 默认同时运行 3 台沙箱，单个附件上传上限 20 MB，单个回传文件上限 5 MB，可在设置中调整
- 支持关联同一聊天中 30 分钟内发送的附件，首次测试建议使用不含隐私的数据
- 插件对宿主机附件下载和本地文件访问设有安全限制；建议保留白名单及 AstrBot 本机执行权限限制

## 更多文档

- [完整配置参考](docs/configuration.md)
- [进阶使用与维护](docs/advanced.md)：沙箱生命周期、多 Key 管理、自定义模板、旧版迁移与状态备份
- [更新日志](CHANGELOG.md)
- [问题反馈](https://github.com/sl251/astrbot_plugin_e2b_sandbox/issues)

## 鸣谢

感谢 [@xboHodx](https://github.com/xboHodx)、[@IMAUZSA](https://github.com/IMAUZSA) 和 [@LiYH2008](https://github.com/LiYH2008) 在开发过程中提供的反馈与建议

如果插件对你有帮助，欢迎点个 Star

## 许可证

[AGPL-3.0](LICENSE)
