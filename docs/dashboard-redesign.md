# 云沙箱控制台

控制台位于 AstrBot 的插件页面，使用宿主主题、原生控件和静态资源。保留现有桥接接口及内容安全策略，无需前端构建。

| 页签 | 操作 |
| --- | --- |
| 概览 | 查看执行趋势、计费时长、近期执行、供应商状态与提醒 |
| 沙箱实例 | 查找实例、核对云端、查看生命周期、文件与执行记录，休眠或销毁实例 |
| 云服务 | 按账号管理凭据与额度，设置并试算新会话调度 |
| 访问控制 | 管理默认权限、共享模式与群聊例外，可绑定供应商或指定账号 |
| 设置 | 调整并发、生命周期、预算、文件上限，管理扩展、导出诊断 |

## 管理账号

- 「添加账号」始终创建独立账号。给现有账号追加凭据时，打开该账号的详情抽屉，选择「添加 Key」。原生插件配置中的凭据仍从配置管理。
- 账号名下的 Key 共用一笔额度。美元余额标注来源，Freestyle 的 VM 数量单独显示。未知余额没有按零处理。
- 账号状态只影响当前账号。抽屉下方的供应商状态会影响同一适配器的所有账号，包含共用 E2B 兼容适配器的 Novita 和自定义端点，修改时需确认范围。
- 「调度试算」调用服务端的 `simulate_routing`，展示首选、备选和跳过原因。它不会创建实例或移动轮询位置。已有实例继续绑定原账号。
- 关闭付费回退后，自动调度跳过付费账号。群聊直接绑定付费账号仍可命中，选择和试算时都会提醒。

## 回归测试

```sh
python -m unittest discover -s tests -v
python tests/browser/dashboard_test_host.py --port 18724 --density many
python tests/browser/dashboard_test_host.py --port 18725 --density few
python tests/browser/dashboard_test_host.py --port 18726 --density empty
node tests/browser/dashboard-smoke.cjs /path/to/screenshots
```

分别在三个终端启动回环测试服务，再运行浏览器脚本。脚本依赖 Playwright Core，可通过 `E2B_BROWSER` 指定 Chromium 或 Edge。测试使用临时 SQLite 和合成数据，覆盖五个页签、明暗主题、空态与密集列表、账号级新增和停新、凭据增删、余额校准、群聊绑定、策略保存与试算。测试服务拒绝真实云端操作。
