# AstrBot E2B 云沙箱插件

![Version](https://img.shields.io/badge/Version-1.8.0-blueviolet)
![AstrBot](https://img.shields.io/badge/AstrBot-%3E%3D4.9.2-orange)
![Python](https://img.shields.io/badge/Python-3.10%2B-blue)
![License](https://img.shields.io/badge/License-AGPL--3.0-green)

面向 AstrBot 的大模型与 Agent 云端执行基础设施，基于 [E2B](https://e2b.dev/) 提供独立的 Python 运行环境、会话级状态管理和文件交互能力

模型通过工具调用执行代码、读写文件并获取运行结果，计算任务在云端完成，与 AstrBot 宿主机分离，支持 Windows、Linux 和 Docker 部署

## 功能

- **云端执行**：为模型提供独立的 Python 运行环境，支持代码执行、依赖安装和网络访问
- **文件交互**：支持聊天附件上传、生成文件及多张图片回传
- **会话持久化**：多轮工具调用共享沙箱内的文件与变量，支持自动休眠、恢复和销毁
- **资源调度**：多 API Key 轮询、故障切换、并发控制与请求排队
- **访问控制**：用户白名单、群聊规则及成员级沙箱隔离
- **可观测性**：WebUI 控制台、运行统计、执行历史、费用估算及用量限制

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

4. 保存配置并重载插件。建议先私聊测试

**不用开启 AstrBot 自带的沙箱。** 在「设置 → 普通配置 → 使用电脑能力 → 运行环境」中选择 `none` 即可；仍需要本机执行功能时可选择 `local`，并保留本机执行需要管理员的限制

如果手动限制了人格的可用工具，请确认启用了 `e2b_sandbox_*` 工具

<details>
<summary>依赖没有自动安装？</summary>

在运行 AstrBot 的 Python 环境中执行：

```bash
pip install 'e2b-code-interpreter>=2.3.0,<3.0.0'
```

</details>

## 管理控制台

入口：AstrBot WebUI → 插件 → E2B 云沙箱插件 → dashboard

| 页签 | 用途 |
| --- | --- |
| 运行监控 | 查看执行记录、成功率、耗时、运行时长和预估费用，检查配置问题 |
| 沙箱实例 | 查看沙箱状态、手动休眠或销毁、核对云端实例 |
| 群聊规则 | 单独设置各群的隔离方式与白名单例外 |
| Key 与配额 | 查看 Key 状态、并发和用量限制，管理 Key 退役 |

查看本地运行统计不会唤醒休眠中的沙箱。用量限制和预算可在插件设置中调整，默认不限制

## 费用

E2B 按沙箱实际运行时间收费，暂停期间不收取运行费用。Hobby 套餐无月费，提供一次性 $100 用量额度；部分新账号可能需要支付 $5 验证银行卡，该款项计入用量额度且不可退款

| 套餐 | 月费 | 同时运行上限 | 单次连续运行 |
| --- | --- | --- | --- |
| Hobby | $0 + 用量费 | 10 台 | 1 小时 |
| Pro | $150 + 用量费 | 100 台（可扩展） | 24 小时 |

以官方默认规格（2 vCPU / 512 MiB）为例，运行费用约为 $0.00003025/秒（$0.1089/小时）。每天运行 50 次、每次 20 秒，一个月约 $0.91

以上仅为 E2B 运行费用估算，不含模型 API 费用及其他额外运行时间。实际费用取决于沙箱规格和运行时长。插件内的费用估算需手动启用，不代表官方账单，也不改变沙箱规格

定价核对日期：2026-12-04。最新套餐及费率以 [E2B 官方定价](https://e2b.dev/pricing) 为准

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
