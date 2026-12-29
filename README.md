<div align="center">
  <a href="https://nonebot.dev/">
    <img src="https://raw.githubusercontent.com/fllesser/nonebot-plugin-template/refs/heads/resource/.docs/NoneBotPlugin.svg" width="310" alt="NoneBot 插件">
  </a>
  <h1>✨ nonebot-plugin-maa-remote ✨</h1>
  <p>通过 NoneBot2 和 OneBot V11 在 QQ 中向 MAA 下发远程任务，并接收执行结果。</p>
  <p>
    <a href="./LICENSE"><img src="https://img.shields.io/github/license/TogetsuDo/nonebot-plugin-maa-remote.svg" alt="AGPL-3.0-or-later"></a>
    <a href="https://www.python.org/"><img src="https://img.shields.io/badge/python-3.10%2B-blue.svg" alt="Python 3.10+"></a>
    <a href="https://github.com/astral-sh/uv"><img src="https://img.shields.io/badge/package%20manager-uv-black?style=flat-square&amp;logo=uv" alt="uv"></a>
    <a href="https://github.com/astral-sh/ruff"><img src="https://img.shields.io/badge/code%20style-ruff-black?style=flat-square&amp;logo=ruff" alt="Ruff"></a>
  </p>
</div>

## 📖 介绍

通过 QQ 远程控制运行中的 MAA，支持绑定多台设备、下发作战和基建等任务，并接收执行状态与截图。

## 💿 安装

在 NoneBot 项目根目录使用 NB-CLI 安装：

```bash
nb plugin install nonebot-plugin-maa-remote
```

也可以使用 pip 安装：

```bash
pip install nonebot-plugin-maa-remote
```

使用 pip 安装后，需要在 `pyproject.toml` 的 `[tool.nonebot]` 中启用插件：

```toml
[tool.nonebot]
plugins = ["nonebot_plugin_maa_remote"]
```

<details>
<summary>从 Git 仓库安装</summary>

```bash
uv add "nonebot-plugin-maa-remote @ git+https://github.com/TogetsuDo/nonebot-plugin-maa-remote"
```

安装后同样需要在 `pyproject.toml` 中启用插件。

</details>

需要 OneBot V11 适配器和 FastAPI 服务端驱动。插件直接依赖 FastAPI，但不替宿主选择或安装 NoneBot 驱动扩展。请在宿主 NoneBot 项目安装 FastAPI 驱动（例如 `uv add "nonebot2[fastapi]"` 或 `pip install "nonebot2[fastapi]"`），配置 `DRIVER=~fastapi`（也可与其他驱动组合），并按 [NoneBot 文档](https://nonebot.dev/docs/)配置 OneBot V11 适配器。若宿主没有 FastAPI 应用，插件会记录警告并停用远控功能，不阻塞其他插件启动。

## ⚙️ 配置 MAA

默认端点为 `/maa/getTask` 和 `/maa/reportStatus`。让 MAA 能访问 Bot 的 HTTP 服务，并在 MAA「远程控制」中填写对应地址、用户标识符和设备标识符：

| MAA 配置 | 默认值 |
| --- | --- |
| 获取任务 | `https://你的域名/maa/getTask` |
| 汇报任务 | `https://你的域名/maa/reportStatus` |
| 用户标识符 | 绑定该设备的 QQ 号 |
| 设备标识符 | MAA 自动生成的设备标识符 |

### 安全说明

> [!IMPORTANT]
> MAA 远控接口没有身份认证或请求签名。知道 QQ 用户标识和设备 ID 的人可伪装 `getTask` 轮询并取得待下发任务；知道任务 ID、用户标识和设备 ID 的人也可能伪造 `reportStatus`。HTTPS 只保护传输，不验证请求者身份。

优先通过 MAA 可访问的私网或 VPN 暴露接口；否则可在兼容前提下使用高熵秘密路径，并在反向代理配置访问控制。这些措施只能降低风险，不保证绝对安全。未绑定轮询的内存缓存不提供频率保护，公网还应配置反代限流。

请求体会在 JSON 解析前按实际字节数限制（无 `Content-Length` 也有效）：`getTask` 默认 64 KiB，`reportStatus` 默认 80 MiB。该限制按单请求计算、不限制并发；ASGI 服务或代理可能预先缓冲数据，因此仍需配置反代硬上限、并发和速率限制。

### 配置项

以下配置可通过 NoneBot 配置提供。修改路由路径后需重启 NoneBot；持久化数据存放在 `nonebot-plugin-localstore` 的插件数据目录。

| 环境变量 | 默认值 | 用途 |
| --- | --- | --- |
| `MAA_PUBLIC_BASE_URL` | 空 | 对外 HTTP(S) 基址；为空时按 NoneBot host/port 推断，默认仅适合本机调试 |
| `MAA_GET_TASK_ENDPOINT` | 空 | 覆盖 MAA 获取任务完整 URL |
| `MAA_REPORT_STATUS_ENDPOINT` | 空 | 覆盖 MAA 汇报状态完整 URL |
| `MAA_GET_TASK_PATH` | `/maa/getTask` | 获取任务路由路径 |
| `MAA_REPORT_STATUS_PATH` | `/maa/reportStatus` | 汇报任务路由路径 |
| `MAA_GET_TASK_MAX_BODY_BYTES` | `65536` | `getTask` 最大请求体字节数（64 KiB） |
| `MAA_REPORT_MAX_BODY_BYTES` | `83886080` | `reportStatus` 最大请求体字节数（80 MiB）；截图较大时可调高 |
| `MAA_ATTACH_SCREENSHOT` | `true` | 普通指令后自动追加截图任务 |
| `MAA_SEEN_TTL_SECONDS` | `86400` | 设备最近轮询记录的有效秒数 |
| `MAA_COMBAT_AUTO_PREPARE` | `true` | 作战前自动下发已保存的主关卡 |

配置示例，放入 NoneBot 项目的 `.env` 配置文件，并将域名替换为自己的地址：

```dotenv
DRIVER=~fastapi
MAA_PUBLIC_BASE_URL=https://bot.example.com
MAA_GET_TASK_PATH=/maa/getTask
MAA_REPORT_STATUS_PATH=/maa/reportStatus
MAA_GET_TASK_MAX_BODY_BYTES=65536
MAA_REPORT_MAX_BODY_BYTES=83886080
MAA_ATTACH_SCREENSHOT=true
MAA_SEEN_TTL_SECONDS=86400
MAA_COMBAT_AUTO_PREPARE=true
```

反向代理的请求体上限应不低于对应配置。若需支持更大的截图，应同时调高 `MAA_REPORT_MAX_BODY_BYTES` 和代理上限。

## 💬 命令

通过 `/maa` 使用插件命令。绑定者的 QQ 号必须与 MAA 用户标识符一致，且设备最近已向服务轮询；表中标注「仅私聊」的命令不能在群聊中使用。

| 命令 | 说明 |
| --- | --- |
| `/maa bind <设备标识符> [别名]`（仅私聊） | 绑定最近轮询过的设备 |
| `/maa status` | 查看设备、轮询状态、未汇报任务及通知额度 |
| `/maa endpoint`（仅私聊） | 显示 MAA 端点和配置提示 |
| `/maa switch <设备、别名或至少 8 位 id 前缀>`（仅私聊） | 切换当前设备 |
| `/maa alias <设备或别名> [新别名]`（仅私聊） | 设置别名；省略新别名则清除 |
| `/maa clear [current]` | 清除尚未由 `getTask` 下发的任务；不带参数清除所有设备的未下发任务，`current` 限定当前设备 |
| `/maa abandon <current\|all>`（仅私聊） | 放弃当前设备或所有设备的本地已下发任务；不会停止 MAA 执行 |
| `/maa notify retry`（仅私聊） | 重新启动失败通知的自动重试 |
| `/maa notify discard`（仅私聊） | 永久删除已停止重试的通知及其保留结果 |
| `/maa farm`、`/maa wake`、`/maa combat` | 一键长草、唤醒、作战 |
| `/maa recruit`、`/maa base`、`/maa mall`、`/maa rewards` | 公招、基建、信用商店、领取奖励 |
| `/maa roguelike`、`/maa reclamation` | 自动肉鸽、生息演算 |
| `/maa screenshot`、`/maa screenshot-now` | 排队截图、立即截图 |
| `/maa stop`、`/maa heartbeat` | 请求停止当前任务、查询任务心跳 |
| `/maa gacha-once`、`/maa gacha-ten` | 公招单抽、十连 |
| `/maa connect <地址>` | 修改 MAA 连接地址 |
| `/maa stage <关卡...>` | 保存最多 4 个主关卡候选并下发第一个 |
| `/maa task <type> [params]` | 按支持的 MAA 协议 type 下发高级任务 |

高级任务支持 `LinkStart` 及其已支持子项、`Toolbox-GachaOnce`、`Toolbox-GachaTenTimes`、`Toolbox-Reclamation`、`Settings-ConnectAddress`、`Settings-Stage1`、`CaptureImage`、`CaptureImageNow`、`StopTask` 和 `HeartBeat`。旧协议输入别名 `LinkStart-Reclamation` 与 `Settings-ConnectionAddress` 会规范化为当前 type。

## 📦 任务与通知

- 设备、关卡、任务和通知保存在本地 SQLite；未绑定设备的轮询只进程内缓存（最多 4096 项），Bot 重启后需重新轮询才能绑定。
- 每个 QQ 的未汇报任务与待处理通知合计最多 100 项，超限时整批拒绝。`getTask` 返回任务和标记已下发在同一事务完成；重复轮询返回相同 ID，由 MAA 去重。
- `/maa clear` 只删除尚未下发的任务（默认所有设备，`current` 限当前设备）。已下发任务长期未汇报时，可私聊 `/maa abandon current|all` 清除本地等待记录。
- 汇报须匹配任务 ID、用户标识和设备 ID；结果写入 SQLite 后才确认。通知自动重试最多 8 次，停止后仍占额度；私聊 `/maa notify retry` 可再启动一个最多 8 次的周期。
- 每个 QQ 最多保留 100 条终态失败通知；超限淘汰最早记录，`/maa status` 显示累计数。启动时超额旧记录也会清理并计数。
- 请求体超限会返回 413；MAA 不保证重试失败的 `reportStatus`，因此可能造成任务滞留或结果丢失。
- OneBot 发送成功但 Bot 在清除 outbox 前崩溃，或发送确认丢失时，恢复重试可能产生重复通知；无法保证跨 SQLite 与 OneBot 的 exactly-once。

> [!WARNING]
> `/maa abandon` 不会停止 MAA 正在执行的任务；晚到汇报无法关联，结果不可恢复。`/maa notify discard` 和自动淘汰也会永久删除失败通知结果。

## 🧪 开发

```bash
uv sync --all-groups
uv run pytest
uv run ruff check .
uv run ruff format --check .
uv build
```

## 📄 来源与许可证

本插件由牛牛的 [Pallas-Plugin-Maa](https://github.com/PallasBot/Plugin-Maa) 独立改写，遵循 AGPL-3.0-or-later 许可，完整许可文本见 [LICENSE](./LICENSE)。

感谢 [MaaAssistantArknights](https://github.com/MaaAssistantArknights/MaaAssistantArknights) 项目及其贡献者提供 MAA 与远程控制功能。
