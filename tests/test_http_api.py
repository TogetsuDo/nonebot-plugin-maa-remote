from __future__ import annotations

import asyncio
import importlib
import sqlite3

import httpx
from fastapi import FastAPI
from nonebot import get_app

import nonebot_plugin_maa_remote as plugin
from nonebot_plugin_maa_remote import http_api
from nonebot_plugin_maa_remote.config import Config
from nonebot_plugin_maa_remote.http_api import (
    GetTaskRequest,
    ReportStatusRequest,
    maa_get_task,
    maa_report_status,
    report_segments,
)
from nonebot_plugin_maa_remote.http_routes import mount_maa_http_routes
from nonebot_plugin_maa_remote.store import MaaStore, NotifyTarget
from nonebot_plugin_maa_remote.tasks import MaaTaskSpec

store_module = importlib.import_module("nonebot_plugin_maa_remote.store")

DEVICE = "c" * 32


def run(coro):
    return asyncio.run(coro)


def test_get_task_returns_only_verified_user_device_tasks(tmp_path, monkeypatch) -> None:
    async def scenario() -> None:
        store = MaaStore(tmp_path / "maa.sqlite3")
        await store.initialize()
        await store.touch_seen("1001", DEVICE, ttl=60)
        assert await store.bind_device("1001", "1001", DEVICE, 60) is None
        task_ids, error = await store.enqueue(
            "1001",
            [MaaTaskSpec("LinkStart")],
            NotifyTarget(bot_id="9001", user_id="1001"),
            attach_screenshot=False,
        )
        assert error is None
        monkeypatch.setattr(http_api, "maa_store", store)

        assert (await maa_get_task(GetTaskRequest(user="2002", device=DEVICE))).tasks == []
        assert (await maa_get_task(GetTaskRequest(user="1001", device="d" * 32))).tasks == []
        assert (await maa_get_task(GetTaskRequest(user="1001", device=DEVICE))).tasks == [
            {"id": task_ids[0], "type": "LinkStart"}
        ]
        await store.close()

    run(scenario())


def test_anonymous_polling_does_not_persist_and_seen_cache_is_bounded(
    tmp_path, monkeypatch
) -> None:
    async def scenario() -> None:
        path = tmp_path / "maa.sqlite3"
        with sqlite3.connect(path) as db:
            db.execute(
                """
                CREATE TABLE seen_devices (
                    user_id TEXT NOT NULL,
                    device_id TEXT NOT NULL,
                    last_seen REAL NOT NULL
                )
                """
            )
            db.execute(
                "INSERT INTO seen_devices VALUES (?, ?, ?)",
                ("99999999999999999999", "e" * 32, 1.0),
            )
        store = MaaStore(path)
        await store.initialize()
        monkeypatch.setattr(http_api, "maa_store", store)
        monkeypatch.setattr(store_module, "SEEN_DEVICE_CACHE_LIMIT", 16)

        request = GetTaskRequest(user="1001", device=DEVICE)
        await asyncio.gather(*(maa_get_task(request) for _ in range(20)))
        assert len(store._seen_devices) == 1
        assert await store.was_seen("1001", DEVICE, ttl=60)

        for index in range(40):
            await maa_get_task(GetTaskRequest(user=str(2000 + index), device=f"{index:032x}"))

        with sqlite3.connect(store.db_path) as db:
            persisted_seen_table = db.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'seen_devices'"
            ).fetchone()
        assert persisted_seen_table is None
        assert len(store._seen_devices) <= 16
        await store.close()

    run(scenario())


def test_report_status_notifies_only_after_matching_identity(tmp_path, monkeypatch) -> None:
    async def scenario() -> None:
        store = MaaStore(tmp_path / "maa.sqlite3")
        await store.initialize()
        await store.touch_seen("1001", DEVICE, ttl=60)
        assert await store.bind_device("1001", "1001", DEVICE, 60) is None
        task_ids, error = await store.enqueue(
            "1001",
            [MaaTaskSpec("LinkStart")],
            NotifyTarget(bot_id="9001", user_id="1001", group_id=7001),
            attach_screenshot=False,
        )
        assert error is None
        delivered = []

        async def capture(notify, segments, *, task_id=""):
            delivered.append((notify, task_id))

        monkeypatch.setattr(http_api, "maa_store", store)
        monkeypatch.setattr(http_api, "deliver_maa_notify", capture)

        await maa_report_status(
            ReportStatusRequest(
                user="2002",
                device=DEVICE,
                task=task_ids[0],
                status="SUCCESS",
            )
        )
        assert delivered == []
        assert len(await store.pending_tasks_for("1001", DEVICE)) == 1

        await maa_report_status(
            ReportStatusRequest(
                user="1001",
                device=DEVICE,
                task=task_ids[0],
                status="SUCCESS",
            )
        )
        await maa_report_status(
            ReportStatusRequest(
                user="1001",
                device=DEVICE,
                task=task_ids[0],
                status="SUCCESS",
            )
        )
        assert len(delivered) == 1
        assert delivered[0][0].group_id == 7001
        assert delivered[0][1] == task_ids[0]
        await store.close()

    run(scenario())


def test_clear_preserves_task_already_returned_to_maa(tmp_path, monkeypatch) -> None:
    async def scenario() -> None:
        store = MaaStore(tmp_path / "maa.sqlite3")
        await store.initialize()
        await store.touch_seen("1001", DEVICE, ttl=60)
        assert await store.bind_device("1001", "1001", DEVICE, 60) is None
        task_ids, error = await store.enqueue(
            "1001",
            [MaaTaskSpec("LinkStart")],
            NotifyTarget(bot_id=9001, user_id=1001),
            attach_screenshot=False,
        )
        assert error is None
        monkeypatch.setattr(http_api, "maa_store", store)

        response = await maa_get_task(GetTaskRequest(user="1001", device=DEVICE))
        assert [task["id"] for task in response.tasks] == task_ids
        assert await store.clear_pending("1001") == 0

        async def fail_delivery(notify, message, *, task_id=""):
            return "Bot unavailable"

        monkeypatch.setattr(http_api, "deliver_maa_notify", fail_delivery)
        await maa_report_status(
            ReportStatusRequest(
                user="1001",
                device=DEVICE,
                task=task_ids[0],
                status="SUCCESS",
            )
        )
        assert await store.pending_tasks_for("1001", DEVICE) == []
        assert await store.pending_report_count_for_user("1001") == 1
        await store.close()

    run(scenario())


def test_poll_and_clear_race_keeps_reportable_tasks(tmp_path) -> None:
    async def scenario() -> None:
        path = tmp_path / "maa.sqlite3"
        poll_store = MaaStore(path)
        await poll_store.initialize()
        await poll_store.touch_seen("1001", DEVICE, ttl=60)
        assert await poll_store.bind_device("1001", "1001", DEVICE, 60) is None
        task_ids, error = await poll_store.enqueue(
            "1001",
            [MaaTaskSpec("LinkStart")],
            NotifyTarget(bot_id=9001, user_id=1001),
            attach_screenshot=False,
        )
        assert error is None
        clear_store = MaaStore(path)
        await clear_store.initialize()

        tasks, removed = await asyncio.gather(
            poll_store.poll_tasks_for("1001", DEVICE),
            clear_store.clear_pending("1001"),
        )
        if tasks:
            assert [task["id"] for task in tasks] == task_ids
            assert removed == 0
            assert (
                await poll_store.accept_report(
                    task_ids[0],
                    "1001",
                    DEVICE,
                    "SUCCESS",
                    "",
                )
                is not None
            )
        else:
            assert removed == 1
            assert (
                await poll_store.accept_report(
                    task_ids[0],
                    "1001",
                    DEVICE,
                    "SUCCESS",
                    "",
                )
                is None
            )

        await clear_store.close()
        await poll_store.close()

    run(scenario())


def test_report_status_retries_failed_notification_from_persistent_outbox(
    tmp_path, monkeypatch
) -> None:
    async def scenario() -> None:
        path = tmp_path / "maa.sqlite3"
        store = MaaStore(path)
        await store.initialize()
        await store.touch_seen("1001", DEVICE, ttl=60)
        assert await store.bind_device("1001", "1001", DEVICE, 60) is None
        task_ids, error = await store.enqueue(
            "1001",
            [MaaTaskSpec("LinkStart")],
            NotifyTarget(bot_id="9001", user_id="1001"),
            attach_screenshot=False,
        )
        assert error is None
        attempts = []

        async def fail_then_succeed(notify, message, *, task_id=""):
            attempts.append((notify, message, task_id))
            return "OneBot is offline" if len(attempts) == 1 else None

        monkeypatch.setattr(http_api, "maa_store", store)
        monkeypatch.setattr(http_api, "deliver_maa_notify", fail_then_succeed)
        body = ReportStatusRequest(
            user="1001",
            device=DEVICE,
            task=task_ids[0],
            status="FAILED",
            payload="MAA task error",
        )

        await maa_report_status(body)
        assert len(attempts) == 1
        assert "FAILED" in attempts[0][1].extract_plain_text()
        await maa_report_status(body)
        assert len(attempts) == 1
        assert await store.pending_tasks_for("1001", DEVICE) == []
        assert await store.pending_report_count_for_user("1001") == 1
        await store.close()

        reopened = MaaStore(path)
        await reopened.initialize()
        monkeypatch.setattr(http_api, "maa_store", reopened)
        with sqlite3.connect(path) as db:
            last_error = db.execute(
                "SELECT last_error FROM pending_reports WHERE task_id = ?",
                (task_ids[0],),
            ).fetchone()[0]
        assert last_error == "OneBot is offline"
        await http_api.retry_pending_reports_once(now=10**12)

        assert len(attempts) == 2
        assert "FAILED" in attempts[1][1].extract_plain_text()
        assert "MAA task error" in attempts[1][1].extract_plain_text()
        assert await reopened.claim_pending_reports(now=10**12) == []
        assert await reopened.pending_report_count_for_user("1001") == 0
        await reopened.close()

    run(scenario())


def test_concurrent_duplicate_report_status_is_delivered_once(tmp_path, monkeypatch) -> None:
    async def scenario() -> None:
        store = MaaStore(tmp_path / "maa.sqlite3")
        await store.initialize()
        await store.touch_seen("1001", DEVICE, ttl=60)
        assert await store.bind_device("1001", "1001", DEVICE, 60) is None
        task_ids, error = await store.enqueue(
            "1001",
            [MaaTaskSpec("LinkStart")],
            NotifyTarget(bot_id="9001", user_id="1001"),
            attach_screenshot=False,
        )
        assert error is None
        attempts = 0
        delivering = asyncio.Event()
        release = asyncio.Event()

        async def pause_delivery(notify, message, *, task_id=""):
            nonlocal attempts
            attempts += 1
            delivering.set()
            await release.wait()

        monkeypatch.setattr(http_api, "maa_store", store)
        monkeypatch.setattr(http_api, "deliver_maa_notify", pause_delivery)
        body = ReportStatusRequest(
            user="1001",
            device=DEVICE,
            task=task_ids[0],
            status="SUCCESS",
        )
        first = asyncio.create_task(maa_report_status(body))
        await delivering.wait()
        await maa_report_status(body)
        assert attempts == 1

        release.set()
        await first
        await maa_report_status(body)
        assert attempts == 1
        await store.close()

    run(scenario())


def test_screenshot_payload_is_omitted_when_outbox_quota_is_exceeded(tmp_path, monkeypatch) -> None:
    async def scenario() -> None:
        monkeypatch.setattr(
            store_module,
            "MAX_PENDING_REPORT_PAYLOAD_BYTES_PER_USER",
            8,
        )
        store = MaaStore(tmp_path / "maa.sqlite3")
        await store.initialize()
        await store.touch_seen("1001", DEVICE, ttl=60)
        assert await store.bind_device("1001", "1001", DEVICE, 60) is None
        task_ids, error = await store.enqueue(
            "1001",
            [
                MaaTaskSpec("LinkStart"),
                MaaTaskSpec("CaptureImage"),
                MaaTaskSpec("CaptureImage"),
            ],
            NotifyTarget(bot_id="9001", user_id="1001"),
            attach_screenshot=False,
        )
        assert error is None

        assert (
            await store.accept_report(
                task_ids[0],
                "1001",
                DEVICE,
                "SUCCESS",
                "abcdefgh",
            )
            is not None
        )
        screenshot = await store.accept_report(
            task_ids[1],
            "1001",
            DEVICE,
            "SUCCESS",
            "12345678",
        )
        assert screenshot is not None
        assert screenshot.payload == "12345678"
        assert not screenshot.payload_omitted
        report = await store.accept_report(
            task_ids[2],
            "1001",
            DEVICE,
            "FAILED",
            "x",
        )
        assert report is not None
        assert report.payload == ""
        assert report.payload_omitted
        message = report_segments(
            report.task,
            report.status,
            report.payload,
            payload_omitted=report.payload_omitted,
        )
        assert "FAILED" in message.extract_plain_text()
        assert "存储额度已满" in message.extract_plain_text()
        await store.close()

    run(scenario())


def test_status_shows_total_queue_quota_including_pending_reports(tmp_path, monkeypatch) -> None:
    async def scenario() -> None:
        monkeypatch.setattr(store_module, "MAX_REPORT_NOTIFICATION_ATTEMPTS", 1)
        store = MaaStore(tmp_path / "maa.sqlite3")
        await store.initialize()
        await store.touch_seen("1001", DEVICE, ttl=60)
        assert await store.bind_device("1001", "1001", DEVICE, 60) is None
        task_ids, error = await store.enqueue(
            "1001",
            [MaaTaskSpec("LinkStart")] * 2,
            NotifyTarget(bot_id=9001, user_id=1001),
            attach_screenshot=False,
        )
        assert error is None
        report = await store.accept_report(task_ids[0], "1001", DEVICE, "SUCCESS", "")
        assert report is not None
        assert await store.fail_report(task_ids[0], report.claim_id, "offline") == (True, 0)
        with sqlite3.connect(store.db_path) as db:
            db.execute(
                "INSERT INTO report_evictions (user_id, evicted_count) VALUES (?, ?)",
                ("1001", 3),
            )
        monkeypatch.setattr(plugin, "store", store)

        text = await plugin.status_text("1001")
        assert "未汇报 MAA 任务数：1" in text
        assert "待自动发送结果通知：0" in text
        assert "自动重试已停止、待处理的通知：1" in text
        assert "待处理额度：2/100" in text
        assert "最早失败通知淘汰数（累计）：3 条；已淘汰内容不可恢复。" in text
        await store.close()

    run(scenario())


def test_both_http_endpoints_enforce_body_limits_with_and_without_content_length(
    monkeypatch,
) -> None:
    async def scenario() -> None:
        monkeypatch.setattr(http_api, "maa_store", None)
        assert Config().maa_report_max_body_bytes > 64 * 1024 * 1024
        assert Config().maa_get_task_max_body_bytes <= 64 * 1024
        app = FastAPI()
        mount_maa_http_routes(
            app,
            Config(
                maa_get_task_path="/getTask",
                maa_report_status_path="/reportStatus",
                maa_get_task_max_body_bytes=2,
                maa_report_max_body_bytes=2,
            ),
        )
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://testserver",
        ) as client:
            for path in ("/getTask", "/reportStatus"):
                accepted = await client.post(
                    path,
                    content=b"{}",
                    headers={"content-type": "application/json"},
                )
                assert accepted.status_code == 200

                content_length_oversize = await client.post(
                    path,
                    content=b"{} ",
                    headers={"content-type": "application/json"},
                )
                assert content_length_oversize.status_code == 413

                async def chunks():
                    yield b"{"
                    yield b"} "

                streamed_oversize = await client.post(
                    path,
                    content=chunks(),
                    headers={"content-type": "application/json"},
                )
                assert "content-length" not in streamed_oversize.request.headers
                assert streamed_oversize.status_code == 413

    run(scenario())


def test_task_returned_before_report_413_can_be_explicitly_abandoned(tmp_path, monkeypatch) -> None:
    async def scenario() -> None:
        store = MaaStore(tmp_path / "maa.sqlite3")
        await store.initialize()
        await store.touch_seen("1001", DEVICE, ttl=60)
        assert await store.bind_device("1001", "1001", DEVICE, 60) is None
        task_ids, error = await store.enqueue(
            "1001",
            [MaaTaskSpec("LinkStart")],
            NotifyTarget(bot_id=9001, user_id=1001),
            attach_screenshot=False,
        )
        assert error is None
        monkeypatch.setattr(http_api, "maa_store", store)

        app = FastAPI()
        mount_maa_http_routes(
            app,
            Config(
                maa_get_task_path="/getTask",
                maa_report_status_path="/reportStatus",
                maa_get_task_max_body_bytes=1024,
                maa_report_max_body_bytes=2,
            ),
        )
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            polled = await client.post(
                "/getTask",
                json={"user": "1001", "device": DEVICE},
            )
            assert polled.status_code == 200
            assert [item["id"] for item in polled.json()["tasks"]] == task_ids
            rejected = await client.post(
                "/reportStatus",
                content=b'{"payload":"too large"}',
                headers={"content-type": "application/json"},
            )
            assert rejected.status_code == 413

        assert await store.pending_count_for_user("1001") == 1
        assert await store.abandon_dispatched_tasks("1001") == 1
        assert await store.pending_count_for_user("1001") == 0
        assert await store.accept_report(task_ids[0], "1001", DEVICE, "SUCCESS", "") is None
        await store.close()

    run(scenario())


def test_fastapi_routes_are_mounted_at_configured_paths() -> None:
    app = get_app()
    mount_maa_http_routes(
        app,
        Config(
            maa_get_task_path="/custom/getTask",
            maa_report_status_path="/custom/reportStatus",
        ),
    )
    paths = {route.path for route in app.routes}
    assert "/custom/getTask" in paths
    assert "/custom/reportStatus" in paths
    openapi = app.openapi()["paths"]
    get_operation = openapi["/custom/getTask"]["post"]
    report_operation = openapi["/custom/reportStatus"]["post"]
    assert (
        get_operation["requestBody"]["content"]["application/json"]["schema"]["properties"][
            "device"
        ]["type"]
        == "string"
    )
    assert (
        report_operation["requestBody"]["content"]["application/json"]["schema"]["properties"][
            "payload"
        ]["type"]
        == "string"
    )
    assert "413" in get_operation["responses"]
    assert "413" in report_operation["responses"]
