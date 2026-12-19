# AstrBot 多云沙箱插件

[![Release](https://img.shields.io/github/v/release/sl251/astrbot_plugin_e2b_sandbox?color=blueviolet)](https://github.com/sl251/astrbot_plugin_e2b_sandbox/releases/latest)
[![Stars](https://img.shields.io/github/stars/sl251/astrbot_plugin_e2b_sandbox)](https://github.com/sl251/astrbot_plugin_e2b_sandbox/stargazers)
![AstrBot](https://img.shields.io/badge/AstrBot-%3E%3D4.9.2-orange)
![Python](https://img.shields.io/badge/Python-3.10%2B-blue)
[![License](https://img.shields.io/github/license/sl251/astrbot_plugin_e2b_sandbox)](LICENSE)

为 AstrBot 提供独立的 Python 云沙箱。可接入 [E2B](https://e2b.dev/)、Freestyle、Blaxel 和 E2B 兼容端点，按会话复用环境。

模型通过工具调用执行代码、读写文件并获取运行结果，计算任务在云端完成，与 AstrBot 宿主机分离，支持 Windows、Linux 和 Docker 部署

## 功能

- **云端执行**：为模型提供独立的 Python 运行环境，支持代码执行、依赖安装和网络访问
- **文件交互**：支持聊天附件上传、生成文件及多张图片回传
- **会话持久化**：会话复用沙箱，休眠后的文件和变量保留能力取决于供应商
- **资源调度**：多云凭据池、账号调度、故障切换、并发控制与请求排队
- **访问控制**：用户白名单、群聊规则及成员级沙箱隔离
- **可观测性**：WebUI 控制台、运行统计、执行历史、费用估算及用量限制

## 架构

```mermaid
flowchart LR
    U["LLM / Agent"] <-->|工具调用| A["AstrBot"]
    subgraph Host["AstrBot 宿主机"]
        A <--> P["多云沙箱插件"]
        P -.- W["WebUI 控制台"]
    end
    P <-->|代码 / 文件| C["云沙箱供应商（默认 E2B）"]
    C --- S["Sandbox A / B / N"]
```

## 管理控制台

在 AstrBot WebUI 打开「插件 → 多云沙箱 → dashboard」。

![多云沙箱控制台](docs/assets/dashboard.png)

在「沙箱实例」查看生命周期、凭据和执行记录。查看本地统计不会唤醒休眠沙箱

## 安装与配置

1. 在 AstrBot 插件市场安装，或使用仓库地址：

   ```text
   https://github.com/sl251/astrbot_plugin_e2b_sandbox
   ```

2. 使用 E2B 时，在 [E2B 控制台](https://console.e2b.dev/) 创建 API Key。使用其他供应商时，在插件的「云服务」中添加独立账号即可。
3. 打开插件配置，填写以下内容：

   | 设置 | 怎么填 |
   | --- | --- |
   | E2B API Keys | 仅填 E2B 的 Key，每行一个，使用其他供应商可留空 |
   | 代理地址 | 能直连 E2B 就留空，否则填写 AstrBot 所在环境可访问的代理 |
   | 白名单用户 ID | 填写自己的用户 ID（如 QQ 号）。白名单默认开启且为空，不填写就无法正常试用（允许全群的例外规则除外） |

4. 保存配置并重载插件，建议先私聊测试

**不用开启 AstrBot 自带的沙箱** 在「设置 → 普通配置 → 使用电脑能力 → 运行环境」中选择 `none` 即可；仍需要本机执行功能时可选择 `local`，并保留本机执行需要管理员的限制

### 模型工具

模型通过 `cloud_sandbox_run_python_code` 执行 Python。插件为新会话选择供应商，后续调用沿用该会话的沙箱。AstrBot 自带沙箱和本机运行环境各自独立，不能直接读取本插件的文件。

| 用途 | 模型可见的工具 |
| --- | --- |
| 执行代码，自动创建或复用 | `cloud_sandbox_run_python_code` |
| 查看状态和管理实例 | `cloud_sandbox_status`、`cloud_sandbox_create`、`cloud_sandbox_pause`、`cloud_sandbox_resume`、`cloud_sandbox_kill` |
| 列出和回传文件 | `cloud_sandbox_list_files`、`cloud_sandbox_send_file` |

新安装在 AstrBot 人格中选择 `cloud_sandbox_*`。升级安装保留原有 `e2b_sandbox_*` 注册名、权限和人格选择，插件在处理模型请求时把已启用的工具映射为新名称。无需重复勾选或迁移数据库。手写提示词中的旧工具名请同步替换。

附件上传目录由实际供应商决定。代码中可用 `os.path.join(SANDBOX_UPLOAD_DIR, "data.csv")` 定位文件，先导入 `os`。

<details>
<summary>依赖没有自动安装？</summary>

在运行 AstrBot 的 Python 环境中执行：

```bash
pip install 'e2b-code-interpreter>=2.3.0,<3.0.0'
```

</details>

### 首次试用

私聊发「用多云沙箱生成一份三行的示例 CSV，先不用发送」。确认生成后，再让它用沙箱跑一次简单计算，最后说「把前面那份 CSV 发给我」。在控制台的「概览」里可以确认是否真的调用了沙箱

从 v1.8.1 起，同一会话里先前导出的文件可以在后续轮次继续回传。后续执行没有生成文件或报错，不会清空旧列表；文件过期或插件重载后不再保留在列表里

## 多云供应商

原有的 `e2b_api_keys`、`e2b_api_key` 配置和已有 E2B 会话继续使用。在「云服务 → 添加账号」接入供应商。要给已有账号追加 Key，请点开该账号，选择「添加 Key」。同一账号下的 Key 共享额度

| 供应商 ID | Python 执行方式 | 休眠支持 |
| --- | --- | --- |
| `e2b`（默认） | 原生 Code Interpreter | 随 SDK 能力提供 |
| `freestyle` | MicroVM 内的常驻 Python Worker | 支持，达到保留上限时跳过该账号，保留已有工作区 |
| `e2b_compatible` | 原生 Code Interpreter 或常驻 Python Worker | 按端点与账号能力配置，包含 Novita 预设和自定义端点 |
| `blaxel` | MicroVM 内的常驻 Python Worker | 由云端自动待机，任务结束后释放插件名额 |

Blaxel 的[控制面状态](https://docs.blaxel.ai/knowledge-base/configuration-and-operation/understanding-sandbox-active-vs-standby-states-and-billing)在运行和待机时均为 `DEPLOYED`。面板中的「本地空闲」表示插件已释放并发名额，云端活动和费用请以 Blaxel 控制台为准。再次执行时会重新申请名额并复用原实例。

- 新会话支持免费优先、固定优先级、轮询和最少负载。优先级数字越小越优先。自动付费默认关闭，可在「云服务 → 策略」选择「仅免费账号均不可用时」或「允许混合调度」。混合调度可能优先使用付费账号。旧版已开启自动付费的配置继续按混合调度处理。
- 账号状态和最近一次连接测试分别显示。「可分配」指该账号符合默认新会话规则。点击运行数量或「查看绑定实例」可以按账号筛选。「测试全部」会逐个检查有启用 Key 的账号，每个账号测试一把 Key，不创建新实例。
- Freestyle 免费分组本地已休眠 10 台时，优先尝试其他符合规则的账号。没有备选时，可恢复已有实例或在确认文件已保存后手动清理。付费分组不套用该预设。到期清理仍按原保留期限执行。
- 自定义 E2B 兼容端点无余额依据时显示「未知」。只有同时有余额和费率时才估算可运行时间。
- 在「访问控制」为群聊指定供应商或账号，在「云服务」试算新会话分配结果。直接指定付费账号时，即使禁止自动付费也可能使用该账号。只调整新会话分配时，群聊隔离保持原设置。删除账号前请先解除绑定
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

- 默认群聊使用共享沙箱（`session`），群成员之间没有文件隔离。处理个人文件时建议切换为成员独立模式（`group_member`），并注意文件会上传至实际选中的供应商
- 默认在执行结束后请求暂停。暂停失败时保留运行名额，不支持暂停的沙箱会在空闲清理时销毁。已休眠或本地空闲的沙箱默认保留 12 小时，请及时保存重要文件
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
