"""A standalone NoneBot plugin for remotely controlling MAA."""

from __future__ import annotations

import asyncio

from fastapi import FastAPI
from nonebot import get_app, get_driver, get_plugin_config, logger, on_command, require
from nonebot.adapters import Message
from nonebot.adapters.onebot.v11 import (
    Bot,
    GroupMessageEvent,
    MessageEvent,
    PrivateMessageEvent,
)
from nonebot.drivers import ASGIMixin
from nonebot.params import CommandArg
from nonebot.plugin import PluginMetadata

from . import http_api
from .commands import PRIVATE_ONLY_COMMANDS, parse_user_command
from .config import Config
from .endpoints import resolve_maa_http_endpoints
from .http_routes import mount_maa_http_routes
from .store import MAX_PENDING_TASKS_PER_USER, MaaStore, NotifyTarget
from .tasks import (
    CONTROL_TASKS,
    MaaTaskSpec,
    build_stage_spec,
    expand_combat_specs,
    normalize_device_id,
    parse_raw_task,
    parse_stage_values,
    should_attach_screenshot,
)

require("nonebot_plugin_localstore")

import nonebot_plugin_localstore as localstore  # noqa: E402

config = get_plugin_config(Config)
store = MaaStore(localstore.get_plugin_data_file("maa_remote.sqlite3"))
http_api.plugin_config = config
http_api.maa_store = store
report_retry_task: asyncio.Task[None] | None = None
maa_remote_ready = False
DRIVER_REQUIRED = "MAA 远控需要 FastAPI 服务端驱动，请在宿主安装并配置 DRIVER=~fastapi。"

__plugin_meta__ = PluginMetadata(
    name="MAA 远控",
    description="通过 OneBot V11 在 QQ 中远程控制 MAA 并接收任务结果。",
    usage=(
        "私聊绑定：/maa bind <设备标识符> [别名]\n"
        "远控命令：/maa farm、/maa combat、/maa recruit 等\n"
        "设备、队列与协议任务：/maa status、/maa task <type> [params]\n"
        "滞留任务：/maa abandon <current|all>\n"
        "失败通知：/maa notify retry 或 /maa notify discard"
    ),
    type="application",
    homepage="https://github.com/TogetsuDo/nonebot-plugin-maa-remote",
    config=Config,
    supported_adapters={"~onebot.v11"},
)

maa = on_command("maa", aliases={"MAA"}, priority=5, block=True)


def notify_target(bot: Bot, event: MessageEvent) -> NotifyTarget:
    group_id = event.group_id if isinstance(event, GroupMessageEvent) else None
    return NotifyTarget(
        bot_id=int(bot.self_id),
        user_id=int(event.get_user_id()),
        group_id=group_id,
    )


def endpoint_instructions() -> str:
    endpoints = resolve_maa_http_endpoints(config, get_driver())
    hint = ""
    if endpoints.inferred_base:
        hint = "\n此地址按本机 host/port 推断；公网部署请配置 MAA_PUBLIC_BASE_URL，并使用 HTTPS。"
    return (
        "请在 MAA「远程控制」中配置：\n"
        f"获取任务端点：{endpoints.get_task_url}\n"
        f"汇报任务端点：{endpoints.report_status_url}\n"
        "用户标识符：你的 QQ 号。"
        f"{hint}"
    )


def format_pending_type_counts(counts: dict[str, int]) -> str:
    if not counts:
        return ""
    details = "、".join(f"{task_type}×{count}" for task_type, count in sorted(counts.items()))
    return f"未汇报任务明细：{details}"


async def status_text(user_id: str) -> str:
    devices = await store.list_devices(user_id)
    if not devices:
        return "尚未绑定 MAA 设备。请私聊使用「/maa bind <设备标识符>」。"

    active = await store.get_active_device(user_id)
    lines = [
        "已绑定设备：",
        *[store.format_device_line(record, active=record.device == active) for record in devices],
    ]
    if len(devices) > 1 and active is None:
        lines.append("请使用「/maa switch <设备标识符或别名>」选择目标设备。")

    pending = await store.pending_count_for_user(user_id)
    lines.append(f"未汇报 MAA 任务数：{pending}")
    pending_reports = await store.pending_report_count_for_user(user_id)
    failed_reports = await store.failed_report_count_for_user(user_id)
    lines.append(f"待自动发送结果通知：{max(0, pending_reports - failed_reports)}")
    lines.append(f"自动重试已停止、待处理的通知：{failed_reports}")
    lines.append(f"待处理额度：{pending + pending_reports}/{MAX_PENDING_TASKS_PER_USER}")
    evicted_reports = await store.evicted_failed_report_count_for_user(user_id)
    lines.append(f"最早失败通知淘汰数（累计）：{evicted_reports} 条；已淘汰内容不可恢复。")
    detail = format_pending_type_counts(await store.pending_type_counts(user_id))
    if detail:
        lines.append(detail)
    if active:
        device_pending = await store.pending_count_for_device(user_id, active)
        lines.append(f"当前设备未汇报任务：{device_pending}")
        polling = await store.was_seen(user_id, active, config.maa_seen_ttl_seconds)
        lines.append(
            "MAA 轮询：最近已连接"
            if polling
            else "MAA 轮询：未检测到；请核对用户标识符、端点和设备标识符。"
        )
    if pending:
        lines.append(
            "「/maa clear」只清除尚未下发任务；可私聊用「/maa abandon <current|all>」放弃滞留任务。"
            "放弃不会停止 MAA 执行，晚到汇报将无法关联。"
        )
    if failed_reports:
        lines.append("可私聊使用「/maa notify retry」恢复重试，或「/maa notify discard」永久清除。")
    return "\n".join(lines)


async def handle_bind_command(user_id: str, value: str) -> None:
    parts = value.split(maxsplit=1)
    if not parts:
        await maa.finish("用法：/maa bind <设备标识符> [别名]")
    device_id = normalize_device_id(parts[0])
    alias = parts[1].strip() if len(parts) > 1 else ""
    if device_id is None:
        await maa.finish("设备标识符格式不正确，请复制 MAA 远控设置中的完整设备标识符。")
    error = await store.bind_device(
        user_id,
        user_id,
        device_id,
        config.maa_seen_ttl_seconds,
        alias=alias,
    )
    if error:
        await maa.finish(error)
    await maa.finish(f"已绑定设备 {alias or device_id}（当前选用）。\n{endpoint_instructions()}")


async def handle_device_command(action: str, user_id: str, value: str) -> None:
    if action == "endpoint":
        await maa.finish(endpoint_instructions())
    if action == "status":
        await maa.finish(await status_text(user_id))
    if action == "switch":
        if not value:
            await maa.finish("用法：/maa switch <设备标识符、别名或至少 8 位 id 前缀>")
        error = await store.set_active_device(user_id, value)
        if error:
            await maa.finish(error)
        device, _ = await store.resolve_bound_device(user_id, value)
        record = next(
            (item for item in await store.list_devices(user_id) if item.device == device),
            None,
        )
        label = f"{record.alias}（{device}）" if record and record.alias else device
        await maa.finish(f"当前 MAA 远控目标已切换为：{label}")
    if action == "alias":
        parts = value.split(maxsplit=1)
        if not parts:
            await maa.finish("用法：/maa alias <设备或别名> [新别名]")
        alias = parts[1] if len(parts) > 1 else ""
        error = await store.set_device_alias(user_id, parts[0], alias)
        if error:
            await maa.finish(error)
        await maa.finish("设备别名已更新。" if alias.strip() else "设备别名已清除。")


async def handle_clear_command(user_id: str, value: str) -> None:
    device = None
    if value:
        if value.casefold() not in {"current", "current-device"}:
            await maa.finish("用法：/maa clear [current]")
        device = await store.get_active_device(user_id)
        if not device:
            await maa.finish("尚未选择当前 MAA 设备。")
    removed = await store.clear_pending(user_id, device=device)
    left = await store.pending_count_for_user(user_id)
    pending_reports = await store.pending_report_count_for_user(user_id)
    failed_reports = await store.failed_report_count_for_user(user_id)
    scope = "当前设备上" if device else ""
    recovery = (
        "可用「/maa notify retry」恢复或「/maa notify discard」永久清除。" if failed_reports else ""
    )
    await maa.finish(
        f"已清除{scope}{removed} 条尚未下发的任务。已下发任务不会被清除。"
        f"本账号未汇报任务：{left} 条，待处理通知（含停止重试）：{pending_reports} 条，"
        f"自动重试已停止：{failed_reports} 条。{recovery}"
    )


async def handle_abandon_command(user_id: str, value: str) -> None:
    scope = value.casefold()
    if scope not in {"current", "all"}:
        await maa.finish("用法：/maa abandon <current|all>（仅私聊）")
    device = None
    if scope == "current":
        device = await store.get_active_device(user_id)
        if not device:
            await maa.finish("尚未选择当前 MAA 设备。")
    count = await store.abandon_dispatched_tasks(user_id, device=device)
    scope_label = "当前设备上" if device else ""
    await maa.finish(
        f"已在本地放弃{scope_label}{count} 条已下发任务。此操作不会停止 MAA 正在执行的任务；"
        "晚到的 reportStatus 将无法关联，结果通知无法恢复。"
    )


async def handle_notify_command(user_id: str, action: str) -> None:
    if action == "retry":
        count, error = await store.retry_failed_reports(user_id)
        if error:
            await maa.finish(error)
        if not count:
            await maa.finish("没有需要手动恢复的失败通知。")
        await maa.finish(f"已恢复 {count} 条失败通知，将重新开始自动重试。")
    if action == "discard":
        count = await store.clear_failed_reports(user_id)
        await maa.finish(f"已永久清除 {count} 条失败通知及其保留结果。")
    await maa.finish("用法：/maa notify retry|discard（仅私聊）")


async def command_task_specs(action: str, value: str, user_id: str) -> list[MaaTaskSpec]:
    if action in CONTROL_TASKS:
        return [CONTROL_TASKS[action]]
    if action == "task":
        spec, error = parse_raw_task(value)
        if error:
            await maa.finish(error)
        if spec is None:
            await maa.finish("用法：/maa task <type> [params]")
        return [spec]
    if action == "connect":
        if not value:
            await maa.finish("用法：/maa connect <连接地址>")
        return [MaaTaskSpec("Settings-ConnectAddress", value)]
    if action == "stage":
        stages = parse_stage_values(value)
        if stages is None:
            await maa.finish("用法：/maa stage <关卡...>，最多 4 个候选，使用 - 留空。")
        await store.set_stage_plan(user_id, stages)
        stage_spec = build_stage_spec(stages)
        if stage_spec is None:
            await maa.finish("请至少提供一个有效关卡。")
        return [stage_spec]
    await maa.finish(__plugin_meta__.usage)


async def enqueue_command_tasks(
    bot: Bot,
    event: MessageEvent,
    action: str,
    user_id: str,
    specs: list[MaaTaskSpec],
) -> None:
    stage_plan = await store.get_stage_plan(user_id) if action == "combat" else []
    specs = expand_combat_specs(
        specs,
        stage_plan=stage_plan,
        combat_auto_prepare=config.maa_combat_auto_prepare,
        command=action,
    )
    task_ids, error = await store.enqueue(
        user_id,
        specs,
        notify_target(bot, event),
        attach_screenshot=should_attach_screenshot(specs, config.maa_attach_screenshot),
    )
    if error:
        await maa.finish(error)
    task_names = "、".join(spec.task_type for spec in specs)
    logger.info("Bot [{}] queued MAA tasks [{}] for user [{}]", bot.self_id, task_names, user_id)
    await maa.finish(
        f"已向 MAA 排队 {len(specs)} 项任务：{task_names}（共 {len(task_ids)} 条，含自动截图时）。"
    )


@maa.handle()
async def handle_maa_command(
    bot: Bot,
    event: MessageEvent,
    args: Message = CommandArg(),
) -> None:
    if not maa_remote_ready:
        await maa.finish(DRIVER_REQUIRED)
        return
    parsed = parse_user_command(args.extract_plain_text())
    if parsed is None:
        await maa.finish(__plugin_meta__.usage)
    action, value = parsed
    user_id = event.get_user_id()
    if action in PRIVATE_ONLY_COMMANDS and not isinstance(event, PrivateMessageEvent):
        await maa.finish(f"「/maa {action}」仅限私聊使用。")

    if action == "bind":
        await handle_bind_command(user_id, value)
        return
    if action in {"endpoint", "status", "switch", "alias"}:
        await handle_device_command(action, user_id, value)
        return
    if action == "clear":
        await handle_clear_command(user_id, value)
        return
    if action == "abandon":
        await handle_abandon_command(user_id, value)
        return
    if action == "notify":
        await handle_notify_command(user_id, value)
        return

    specs = await command_task_specs(action, value, user_id)
    await enqueue_command_tasks(bot, event, action, user_id, specs)


@get_driver().on_startup
async def start_maa_remote() -> None:
    global maa_remote_ready, report_retry_task
    if not isinstance(get_driver(), ASGIMixin):
        logger.warning(DRIVER_REQUIRED)
        return
    app = get_app()
    if not isinstance(app, FastAPI):
        logger.warning(DRIVER_REQUIRED)
        return
    evicted_reports = await store.initialize()
    if evicted_reports:
        logger.warning(
            "初始化时按终态记录上限淘汰了最早的 [{}] 条失败通知；账号累计数可通过 /maa status 查看",
            evicted_reports,
        )
    mount_maa_http_routes(app, config)
    report_retry_task = asyncio.create_task(
        http_api.retry_pending_reports(),
        name="maa-report-retry",
    )
    maa_remote_ready = True
    logger.info("MAA remote routes are ready")


@get_driver().on_shutdown
async def stop_maa_remote() -> None:
    global maa_remote_ready, report_retry_task
    if not maa_remote_ready:
        return
    maa_remote_ready = False
    if report_retry_task is not None:
        report_retry_task.cancel()
        try:
            await report_retry_task
        except asyncio.CancelledError:
            pass
        report_retry_task = None
    await store.close()
