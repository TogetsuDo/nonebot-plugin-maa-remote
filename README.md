# nonebot-plugin-maa-remote

通过 NoneBot2 和 OneBot V11 在 QQ 中向 MAA 下发远程任务，并把执行结果发回原会话。插件独立运行，不依赖 Pallas-Bot。

本项目是基于 AGPL-3.0-or-later 许可的 `Pallas-Plugin-Maa` 改写的独立版本（修改日期：2026-12-13）。它不读取或迁移旧插件的数据。

## 安装

在 NoneBot 项目根目录执行：

```bash
nb plugin install nonebot-plugin-maa-remote
```

也可以用项目的包管理器安装，然后在 `pyproject.toml` 的 `[tool.nonebot]` 中启用模块：

```toml
[tool.nonebot]
plugins = ["nonebot_plugin_maa_remote"]
```

需要 OneBot V11 适配器和 FastAPI 驱动；插件包会声明对应依赖。配置 `DRIVER=~fastapi`，并按 NoneBot 项目说明加载 OneBot V11 适配器。

## 配置 MAA

默认端点为 `/maa/getTask` 和 `/maa/reportStatus`。将 Bot 的 HTTP 服务通过 HTTPS 反向代理对外开放，并在 MAA「远程控制」中填写：

- 获取任务：`https://你的域名/maa/getTask`
- 汇报任务：`https://你的域名/maa/reportStatus`
- 用户标识符：绑定此设备的 QQ 号
- 设备标识符：MAA 自动生成的设备标识符

MAA 远控接口没有身份认证或请求签名。`getTask` 会按请求中的 QQ 用户标识和设备 ID 查找已绑定设备；知道这两个值的人可以伪装设备轮询并取得待下发任务。`reportStatus` 会按任务 ID、用户标识和设备 ID 匹配任务；这些信息被获知后，来访者也可能伪造任务状态或结果。HTTPS 只保护传输过程，不验证请求者身份。优先将接口限制在 MAA 确实可访问的私网或 VPN；否则可在 MAA 能访问且兼容的前提下，使用高熵秘密路径并在反向代理配置访问控制。它们只能降低风险，不能替代身份认证，也不构成绝对安全保证。未绑定轮询使用有界内存缓存，不写数据库，但这不等于请求频率保护；公网仍建议在反向代理配置限流。两个端点都会在 JSON 解析前按实际流入字节数限额（无 `Content-Length` 也有效）：`getTask` 默认 64 KiB，`reportStatus` 默认 80 MiB。反向代理上限应不低于对应配置。应用限制按单请求计算、不限制并发；单个 ASGI 接收块到达应用前也可能已由服务端或代理缓冲，因此仍需配置代理硬上限及并发/速率限制。

| 环境变量 | 默认值 | 用途 |
| --- | --- | --- |
| `MAA_PUBLIC_BASE_URL` | 空 | 对外 HTTPS 基址；空时按 NoneBot host/port 推断，仅适合本机调试 |
| `MAA_GET_TASK_ENDPOINT` | 空 | 覆盖 MAA 获取任务完整 URL |
| `MAA_REPORT_STATUS_ENDPOINT` | 空 | 覆盖 MAA 汇报状态完整 URL |
| `MAA_GET_TASK_PATH` | `/maa/getTask` | 获取任务路由路径 |
| `MAA_REPORT_STATUS_PATH` | `/maa/reportStatus` | 汇报状态路由路径 |
| `MAA_GET_TASK_MAX_BODY_BYTES` | `65536` | `getTask` 最大请求体字节数 |
| `MAA_REPORT_MAX_BODY_BYTES` | `83886080` | `reportStatus` 最大请求体字节数；截图较大时可调高 |
| `MAA_ATTACH_SCREENSHOT` | `true` | 每次普通指令后自动追加截图任务 |
| `MAA_SEEN_TTL_SECONDS` | `86400` | 设备最近轮询记录的有效秒数 |
| `MAA_COMBAT_AUTO_PREPARE` | `true` | 作战前自动下发已保存的主关卡 |

修改路由路径后需重启 NoneBot。持久化数据使用 `nonebot-plugin-localstore` 的插件数据目录。

## 命令

绑定必须在私聊中进行；绑定者 QQ 号须与 MAA 用户标识符一致，且设备最近已向服务轮询。

| 命令 | 说明 |
| --- | --- |
| `/maa bind <设备标识符> [别名]` | 私聊绑定设备 |
| `/maa status` | 查看设备、轮询状态和未汇报任务 |
| `/maa endpoint` | 显示 MAA 端点和配置提示 |
| `/maa switch <设备、别名或至少 8 位 id 前缀>` | 切换当前设备 |
| `/maa alias <设备或别名> [新别名]` | 设置别名；省略新别名则清除 |
| `/maa clear [current]` | 清除尚未经 `getTask` 下发的任务；已下发任务保留到收到汇报 |
| `/maa abandon <current|all>` | 私聊放弃当前设备或所有设备的本地滞留任务；不会停止 MAA 执行 |
| `/maa notify retry` | 重新启动失败通知的自动重试（私聊） |
| `/maa notify discard` | 永久删除已停止重试的通知及其结果（私聊） |
| `/maa farm`、`/maa wake`、`/maa combat` | 一键长草、唤醒、作战 |
| `/maa recruit`、`/maa base`、`/maa mall`、`/maa rewards` | 公招、基建、信用商店、领取奖励 |
| `/maa roguelike`、`/maa reclamation` | 自动肉鸽、生息演算 |
| `/maa screenshot`、`/maa screenshot-now` | 排队截图、立即截图 |
| `/maa stop`、`/maa heartbeat` | 停止当前任务、查询任务心跳 |
| `/maa gacha-once`、`/maa gacha-ten` | 公招单抽、十连 |
| `/maa connect <地址>` | 修改 MAA 连接地址 |
| `/maa stage <关卡...>` | 保存最多 4 个主关卡候选并下发第一个 |
| `/maa task <type> [params]` | 按 MAA 协议 type 下发高级任务 |

支持 MAA 远控协议中的 `LinkStart`、子项任务、`Toolbox-*`、`Settings-ConnectAddress`、`Settings-Stage1`、`CaptureImage`、`CaptureImageNow`、`StopTask` 和 `HeartBeat`。旧协议输入别名 `LinkStart-Reclamation` 与 `Settings-ConnectionAddress` 会规范化为当前 type。

绑定设备、设备别名、当前设备、关卡候选、待执行任务及待发送结果写入本地 SQLite。未绑定设备的轮询只存入进程内、最多 4096 项的短期缓存，不写数据库；Bot 重启后设备需重新轮询才能新绑定。每个 QQ 的未汇报任务与所有待处理通知（包括自动重试已停止的通知）合计最多 100 项；超限时整批拒绝。`getTask` 返回任务与记录“已下发”在同一事务内完成；重复轮询仍返回相同 ID，依协议由 MAA 去重。`/maa clear` 只删除尚未返回给 MAA 的任务。对长期没有 `reportStatus` 的已下发任务，可私聊 `/maa abandon current`（当前设备）或 `/maa abandon all` 删除本地等待记录；这不会取消 MAA 正在执行的任务，晚到的汇报将无法关联，操作不可恢复。升级时无法判断旧任务是否已下发，因此旧库中的未汇报任务会保守地视为已下发；迁移在同一事务内添加 `dispatched_at` 并回填，避免崩溃后留下未标记任务。

汇报必须同时匹配任务 id、MAA 用户标识符和设备标识符；结果先写入 SQLite 再确认接收。通知最多自动尝试 8 次，之后标记为“自动重试已停止”，仍保留在待处理额度内；可私聊用 `/maa notify retry` 重启一个最多 8 次的周期，或用 `/maa notify discard` 永久删除当前保留的失败通知。每 QQ 最多保留最新的 100 条终态失败通知；超过上限时按最早创建时间淘汰旧记录，`/maa status` 显示累计淘汰数，淘汰的通知结果不可恢复。升级时若旧库已超过上限，也会按此规则清理并保留计数。删除或淘汰释放的 SQLite 页可供后续写入复用，但数据库文件不会自动缩小；此方案限制逻辑记录和截图数据，不承诺旧数据库文件立即减小。MAA 不保证重试失败的 `reportStatus`：任一端点超过请求体上限都会返回 413，可能导致任务滞留或结果丢失；`reportStatus` 超限后可用 `/maa abandon current` 或 `/maa abandon all` 放弃本地滞留关联，但不会停止 MAA 执行。若需支持更大的截图，调高 `MAA_REPORT_MAX_BODY_BYTES` 并同步调整代理上限。OneBot 发送已成功但 Bot 在清除 outbox 前崩溃，或发送确认丢失时，恢复重试可能产生重复通知；无法保证跨 SQLite 与 OneBot 的 exactly-once。

新版本用 `/maa ...` 命令替代原有 Pallas 中文口令；不会迁移旧 Pallas 配置、绑定信息或内存队列。

## 开发与验证

```bash
uv sync --all-groups
uv run pytest
uv run ruff check .
uv run ruff format --check .
uv build
```

社区商店上架需先发布 PyPI 包并提供公开项目主页，再从 [NoneBot 插件商店](https://nonebot.dev/store/plugins) 提交插件信息申请。本地项目尚未创建远程仓库或发布版本。
