from __future__ import annotations

import asyncio
from typing import Any

from nonebot import get_bot, logger
from nonebot.adapters.onebot.v11 import Message, MessageSegment
from pydantic import BaseModel, Field

from .config import plugin_config
from .store import (
    REPORT_RETRY_INTERVAL_SECONDS,
    MaaStore,
    NotifyTarget,
    PendingReport,
    PendingTask,
)
from .tasks import normalize_device_id

maa_store: MaaStore | None = None


class GetTaskRequest(BaseModel):
    user: str = ""
    device: str = ""


class GetTaskResponse(BaseModel):
    tasks: list[dict[str, Any]] = Field(default_factory=list)


class ReportStatusRequest(BaseModel):
    user: str = ""
    device: str = ""
    task: str = ""
    status: str = ""
    payload: str = ""


async def maa_get_task(body: GetTaskRequest) -> GetTaskResponse:
    device = normalize_device_id(body.device)
    user = body.user.strip()
    store = maa_store
    if store is None or not device or not user.isascii() or not user.isdecimal() or len(user) > 20:
        return GetTaskResponse()

    await store.touch_seen(user, device, plugin_config.maa_seen_ttl_seconds)
    return GetTaskResponse(tasks=await store.poll_tasks_for(user, device))


async def maa_report_status(body: ReportStatusRequest) -> dict[str, str]:
    store = maa_store
    if store is None:
        return {"message": "ok"}
    report = await store.accept_report(
        body.task,
        body.user,
        body.device,
        body.status,
        body.payload,
    )
    if report is None:
        return {"message": "ok"}

    await deliver_pending_report(report)
    return {"message": "ok"}


def report_segments(
    task: PendingTask,
    status: str,
    payload: str,
    *,
    payload_omitted: bool = False,
) -> Message:
    lines = [f"MAA 任务 {task.task_id} 已结束：{status}"]
    if payload_omitted:
        lines.append("附加数据未完整保存（内容超出限制或存储额度已满）。")
    if task.task_type == "HeartBeat":
        lines.append(f"正在执行的任务：{payload or '（当前无顺序任务）'}")
        return Message(MessageSegment.text("\n".join(lines)))
    if task.task_type in {"CaptureImage", "CaptureImageNow"} and payload:
        return Message(
            [
                MessageSegment.text("\n".join([*lines, "截图如下："])),
                MessageSegment.image(f"base64://{payload}"),
            ]
        )
    if payload:
        lines.append(payload[:500])
    return Message(MessageSegment.text("\n".join(lines)))


async def deliver_pending_report(report: PendingReport) -> None:
    store = maa_store
    if store is None:
        return
    error = await deliver_maa_notify(
        report.task.notify,
        report_segments(
            report.task,
            report.status,
            report.payload,
            payload_omitted=report.payload_omitted,
        ),
        task_id=report.task.task_id,
    )
    if error is None:
        await store.complete_report(report.task.task_id, report.claim_id)
        logger.info(
            "MAA task [{}] result [{}] was delivered to user [{}]",
            report.task.task_id,
            report.status,
            report.task.user,
        )
        return
    stopped, evicted = await store.fail_report(report.task.task_id, report.claim_id, error)
    if evicted:
        logger.warning(
            "MAA terminal notification cap evicted [{}] oldest result(s) for user [{}]",
            evicted,
            report.task.user,
        )
    if stopped:
        logger.error(
            "MAA task [{}] result notification reached the retry limit; "
            "use /maa notify retry or /maa notify discard: {}",
            report.task.task_id,
            error,
        )
    else:
        logger.warning(
            "MAA task [{}] result notification failed and will be retried: {}",
            report.task.task_id,
            error,
        )


async def retry_pending_reports() -> None:
    while True:
        await retry_pending_reports_once()
        await asyncio.sleep(REPORT_RETRY_INTERVAL_SECONDS)


async def retry_pending_reports_once(*, now: float | None = None) -> None:
    store = maa_store
    if store is None:
        return
    try:
        reports = await store.claim_pending_reports(now=now)
    except Exception:
        logger.exception("MAA result retry worker failed")
        return
    for report in reports:
        try:
            await deliver_pending_report(report)
        except Exception:
            logger.exception(
                "MAA result retry failed for task [{}]",
                report.task.task_id,
            )


async def deliver_maa_notify(
    notify: NotifyTarget,
    message: Message,
    *,
    task_id: str = "",
) -> str | None:
    try:
        bot = get_bot(str(notify.bot_id))
    except Exception as exc:
        logger.warning("MAA result notification could not reach Bot [{}]: {}", notify.bot_id, exc)
        return str(exc)[:500] or "Bot is unavailable"
    try:
        if notify.group_id is not None:
            await bot.send_group_msg(group_id=notify.group_id, message=message)
        else:
            await bot.send_private_msg(user_id=notify.user_id, message=message)
        return None
    except Exception as exc:
        logger.warning("MAA result delivery failed for task [{}]: {}", task_id, exc)
        return str(exc)[:500] or "message delivery failed"
