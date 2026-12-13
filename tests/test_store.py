from __future__ import annotations

import asyncio
import importlib
import sqlite3

import pytest

from nonebot_plugin_maa_remote.store import MaaStore, NotifyTarget
from nonebot_plugin_maa_remote.tasks import MaaTaskSpec

store_module = importlib.import_module("nonebot_plugin_maa_remote.store")
DEVICE_A = "a" * 32
DEVICE_B = "b" * 32


def run(coro):
    return asyncio.run(coro)


def test_binding_requires_matching_qq_and_recent_maa_poll(tmp_path) -> None:
    async def scenario() -> None:
        store = MaaStore(tmp_path / "maa.sqlite3")
        await store.initialize()
        await store.touch_seen("1001", DEVICE_A, ttl=60)

        assert await store.bind_device("1001", "2002", DEVICE_A, 60) is not None
        assert await store.list_devices("1001") == []
        assert await store.bind_device("1001", "1001", DEVICE_B, 60) is not None
        assert await store.bind_device("1001", "1001", DEVICE_A, 60) is None
        assert await store.get_active_device("1001") == DEVICE_A
        await store.close()

    run(scenario())


def test_devices_stage_plan_and_pending_tasks_survive_reopen(tmp_path) -> None:
    async def scenario() -> None:
        path = tmp_path / "maa.sqlite3"
        store = MaaStore(path)
        await store.initialize()
        await store.touch_seen("1001", DEVICE_A, ttl=60)
        assert await store.bind_device("1001", "1001", DEVICE_A, 60) is None
        await store.set_stage_plan("1001", ["1-7", "CE-5"])
        task_ids, error = await store.enqueue(
            "1001",
            [MaaTaskSpec("LinkStart")],
            NotifyTarget(bot_id="9001", user_id="1001", group_id="7001"),
            attach_screenshot=True,
        )
        assert error is None
        assert len(task_ids) == 2
        await store.close()

        reopened = MaaStore(path)
        await reopened.initialize()
        tasks = await reopened.pending_tasks_for("1001", DEVICE_A)
        assert [task["type"] for task in tasks] == ["LinkStart", "CaptureImage"]
        assert await reopened.pending_tasks_for("2002", DEVICE_A) == []
        assert await reopened.pending_tasks_for("1001", DEVICE_B) == []
        assert await reopened.get_stage_plan("1001") == ["1-7", "CE-5"]
        assert await reopened.get_active_device("1001") == DEVICE_A
        await reopened.close()

    run(scenario())


def test_report_identity_mismatch_cannot_consume_another_users_task(tmp_path) -> None:
    async def scenario() -> None:
        store = MaaStore(tmp_path / "maa.sqlite3")
        await store.initialize()
        await store.touch_seen("1001", DEVICE_A, ttl=60)
        assert await store.bind_device("1001", "1001", DEVICE_A, 60) is None
        task_ids, error = await store.enqueue(
            "1001",
            [MaaTaskSpec("LinkStart")],
            NotifyTarget(bot_id="9001", user_id="1001", group_id=7001),
            attach_screenshot=False,
        )
        assert error is None
        task_id = task_ids[0]

        assert await store.accept_report(task_id, "2002", DEVICE_A, "SUCCESS", "") is None
        assert await store.accept_report(task_id, "1001", DEVICE_B, "SUCCESS", "") is None
        assert len(await store.pending_tasks_for("1001", DEVICE_A)) == 1

        reported = await store.accept_report(task_id, "1001", DEVICE_A, "SUCCESS", "")
        assert reported is not None
        assert reported.task.notify.group_id == 7001
        assert await store.pending_tasks_for("1001", DEVICE_A) == []
        assert await store.accept_report(task_id, "1001", DEVICE_A, "SUCCESS", "") is None
        await store.complete_report(task_id, reported.claim_id)
        assert await store.accept_report(task_id, "1001", DEVICE_A, "SUCCESS", "") is None
        await store.close()

    run(scenario())


def test_legacy_tasks_are_conservatively_kept_during_delivery_state_migration(tmp_path) -> None:
    async def scenario() -> None:
        path = tmp_path / "maa.sqlite3"
        with sqlite3.connect(path) as db:
            db.execute(
                """
                CREATE TABLE pending_tasks (
                    task_id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    device_id TEXT NOT NULL,
                    task_type TEXT NOT NULL,
                    params TEXT,
                    bot_id INTEGER NOT NULL,
                    notify_user_id INTEGER NOT NULL,
                    group_id INTEGER,
                    created_at REAL NOT NULL
                )
                """
            )
            db.execute(
                """
                INSERT INTO pending_tasks VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                ("legacy-task", "1001", DEVICE_A, "LinkStart", None, 9001, 1001, None, 1.0),
            )
            db.execute(
                """
                CREATE TABLE pending_reports (
                    task_id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    device_id TEXT NOT NULL,
                    task_type TEXT NOT NULL,
                    params TEXT,
                    bot_id INTEGER NOT NULL,
                    notify_user_id INTEGER NOT NULL,
                    group_id INTEGER,
                    status TEXT NOT NULL,
                    payload TEXT NOT NULL DEFAULT '',
                    payload_omitted INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    next_attempt_at REAL NOT NULL DEFAULT 0,
                    lease_until REAL NOT NULL DEFAULT 0,
                    last_error TEXT NOT NULL DEFAULT ''
                )
                """
            )
            db.execute(
                """
                INSERT INTO pending_reports VALUES (
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                )
                """,
                (
                    "legacy-report",
                    "1001",
                    DEVICE_A,
                    "LinkStart",
                    None,
                    9001,
                    1001,
                    None,
                    "FAILED",
                    "old payload",
                    0,
                    2.0,
                    2,
                    0,
                    0,
                    "old error",
                ),
            )

        store = MaaStore(path)
        await store.initialize()
        await store.touch_seen("1001", DEVICE_A, ttl=60)
        assert await store.bind_device("1001", "1001", DEVICE_A, 60) is None
        assert await store.clear_pending("1001") == 0
        assert [task["id"] for task in await store.poll_tasks_for("1001", DEVICE_A)] == [
            "legacy-task"
        ]
        reports = await store.claim_pending_reports(now=10**12)
        assert len(reports) == 1
        assert reports[0].task.task_id == "legacy-report"
        assert reports[0].claim_id == 1
        assert reports[0].last_error == "old error"
        await store.close()

    run(scenario())


def test_dispatched_at_migration_rolls_back_column_and_backfill_together(tmp_path) -> None:
    async def scenario() -> None:
        path = tmp_path / "maa.sqlite3"
        with sqlite3.connect(path) as db:
            db.execute(
                """
                CREATE TABLE pending_tasks (
                    task_id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    device_id TEXT NOT NULL,
                    task_type TEXT NOT NULL,
                    params TEXT,
                    bot_id INTEGER NOT NULL,
                    notify_user_id INTEGER NOT NULL,
                    group_id INTEGER,
                    created_at REAL NOT NULL
                )
                """
            )
            db.execute(
                "INSERT INTO pending_tasks VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("legacy-task", "1001", DEVICE_A, "LinkStart", None, 9001, 1001, None, 42.0),
            )
            db.execute(
                """
                CREATE TRIGGER reject_backfill BEFORE UPDATE ON pending_tasks
                BEGIN SELECT RAISE(ABORT, 'migration test failure'); END
                """
            )

        store = MaaStore(path)
        with pytest.raises(sqlite3.IntegrityError, match="migration test failure"):
            await store.initialize()

        with sqlite3.connect(path) as db:
            columns = {row[1] for row in db.execute("PRAGMA table_info(pending_tasks)")}
            assert "dispatched_at" not in columns
            assert db.execute("SELECT task_id, created_at FROM pending_tasks").fetchone() == (
                "legacy-task",
                42.0,
            )
            db.execute("DROP TRIGGER reject_backfill")

        reopened = MaaStore(path)
        assert await reopened.initialize() == 0
        with sqlite3.connect(path) as db:
            assert db.execute(
                "SELECT dispatched_at FROM pending_tasks WHERE task_id = 'legacy-task'"
            ).fetchone() == (42.0,)
        await reopened.close()

    run(scenario())


def test_terminal_report_storage_is_capped_and_oldest_evictions_are_counted(
    tmp_path, monkeypatch
) -> None:
    async def scenario() -> None:
        monkeypatch.setattr(store_module, "MAX_REPORT_NOTIFICATION_ATTEMPTS", 1)
        monkeypatch.setattr(store_module, "MAX_FAILED_REPORTS_PER_USER", 2)
        store = MaaStore(tmp_path / "maa.sqlite3")
        await store.initialize()
        await store.touch_seen("1001", DEVICE_A, ttl=60)
        assert await store.bind_device("1001", "1001", DEVICE_A, 60) is None
        task_ids = []

        for _ in range(3):
            new_ids, error = await store.enqueue(
                "1001",
                [MaaTaskSpec("LinkStart")],
                NotifyTarget(bot_id=9001, user_id=1001),
                attach_screenshot=False,
            )
            assert error is None
            task_ids.extend(new_ids)
            report = await store.accept_report(
                new_ids[0],
                "1001",
                DEVICE_A,
                "FAILED",
                "result",
            )
            assert report is not None
            _, evicted = await store.fail_report(
                new_ids[0],
                report.claim_id,
                "offline",
            )
            assert evicted == (1 if len(task_ids) == 3 else 0)

        assert await store.failed_report_count_for_user("1001") == 2
        assert await store.pending_report_count_for_user("1001") == 2
        assert await store.evicted_failed_report_count_for_user("1001") == 1
        with sqlite3.connect(store.db_path) as db:
            retained = [
                row[0]
                for row in db.execute(
                    """
                    SELECT task_id FROM pending_reports
                    WHERE user_id = '1001' AND failed = 1
                    ORDER BY created_at, rowid
                    """
                )
            ]
        assert retained == task_ids[1:]

        assert await store.clear_failed_reports("1001") == 2
        assert await store.evicted_failed_report_count_for_user("1001") == 1
        await store.close()

    run(scenario())


def test_startup_prunes_legacy_terminal_report_overflow(tmp_path, monkeypatch) -> None:
    async def scenario() -> None:
        monkeypatch.setattr(store_module, "MAX_FAILED_REPORTS_PER_USER", 2)
        path = tmp_path / "maa.sqlite3"
        store = MaaStore(path)
        await store.initialize()
        with sqlite3.connect(path) as db:
            for index in range(3):
                db.execute(
                    """
                    INSERT INTO pending_reports (
                        task_id, user_id, device_id, task_type, bot_id, notify_user_id,
                        status, payload, created_at, failed
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
                    """,
                    (
                        f"old-{index}",
                        "1001",
                        DEVICE_A,
                        "LinkStart",
                        9001,
                        1001,
                        "FAILED",
                        "",
                        index,
                    ),
                )
        await store.close()

        reopened = MaaStore(path)
        assert await reopened.initialize() == 1
        assert await reopened.failed_report_count_for_user("1001") == 2
        assert await reopened.evicted_failed_report_count_for_user("1001") == 1
        await reopened.close()

    run(scenario())


def test_failed_reports_stop_retrying_and_support_manual_recovery(tmp_path, monkeypatch) -> None:
    async def scenario() -> None:
        monkeypatch.setattr(store_module, "MAX_REPORT_NOTIFICATION_ATTEMPTS", 2)
        store = MaaStore(tmp_path / "maa.sqlite3")
        await store.initialize()
        await store.touch_seen("1001", DEVICE_A, ttl=60)
        assert await store.bind_device("1001", "1001", DEVICE_A, 60) is None
        task_ids, error = await store.enqueue(
            "1001",
            [MaaTaskSpec("LinkStart")],
            NotifyTarget(bot_id=9001, user_id=1001),
            attach_screenshot=False,
        )
        assert error is None
        first = await store.accept_report(task_ids[0], "1001", DEVICE_A, "SUCCESS", "")
        assert first is not None
        assert await store.fail_report(task_ids[0], first.claim_id, "offline") == (False, 0)

        future = 10**12
        second = await store.claim_pending_reports(now=future)
        assert len(second) == 1
        assert second[0].attempts == 2
        assert await store.fail_report(task_ids[0], second[0].claim_id, "still offline") == (
            True,
            0,
        )
        terminal_claim_id = second[0].claim_id
        assert await store.claim_pending_reports(now=future + 1) == []
        assert await store.pending_report_count_for_user("1001") == 1
        assert await store.failed_report_count_for_user("1001") == 1

        count, error = await store.retry_failed_reports("1001")
        assert (count, error) == (1, None)
        retried = await store.claim_pending_reports(now=future + 2)
        assert len(retried) == 1
        assert retried[0].attempts == 1
        assert retried[0].claim_id > terminal_claim_id

        assert await store.fail_report(task_ids[0], retried[0].claim_id, "offline again") == (
            False,
            0,
        )
        final_attempt = await store.claim_pending_reports(now=future + 3)
        assert len(final_attempt) == 1
        assert final_attempt[0].attempts == 2
        await store.complete_report(task_ids[0], first.claim_id)
        assert await store.fail_report(task_ids[0], first.claim_id, "stale failure") == (
            False,
            0,
        )
        await store.complete_report(task_ids[0], terminal_claim_id)
        assert await store.fail_report(task_ids[0], terminal_claim_id, "stale retry") == (
            False,
            0,
        )
        assert await store.pending_report_count_for_user("1001") == 1
        assert await store.fail_report(task_ids[0], final_attempt[0].claim_id, "still offline") == (
            True,
            0,
        )
        assert await store.clear_failed_reports("1001") == 1
        assert await store.failed_report_count_for_user("1001") == 0
        await store.close()

    run(scenario())


def test_terminal_failed_reports_count_toward_queue_quota_and_retry_respects_quota(
    tmp_path, monkeypatch
) -> None:
    async def scenario() -> None:
        monkeypatch.setattr(store_module, "MAX_REPORT_NOTIFICATION_ATTEMPTS", 2)
        store = MaaStore(tmp_path / "maa.sqlite3")
        await store.initialize()
        await store.touch_seen("1001", DEVICE_A, ttl=60)
        assert await store.bind_device("1001", "1001", DEVICE_A, 60) is None
        task_ids, error = await store.enqueue(
            "1001",
            [MaaTaskSpec("LinkStart")] * 99,
            NotifyTarget(bot_id=9001, user_id=1001),
            attach_screenshot=False,
        )
        assert error is None
        first = await store.accept_report(task_ids[0], "1001", DEVICE_A, "SUCCESS", "")
        assert first is not None
        assert await store.fail_report(task_ids[0], first.claim_id, "offline") == (False, 0)
        second = await store.claim_pending_reports(now=10**12)
        assert len(second) == 1
        assert await store.fail_report(task_ids[0], second[0].claim_id, "offline") == (True, 0)

        new_ids, error = await store.enqueue(
            "1001",
            [MaaTaskSpec("LinkStart")] * 2,
            NotifyTarget(bot_id=9001, user_id=1001),
            attach_screenshot=False,
        )
        assert new_ids == []
        assert error is not None
        count, error = await store.retry_failed_reports("1001")
        assert (count, error) == (1, None)
        assert await store.pending_report_count_for_user("1001") == 1
        new_ids, error = await store.enqueue(
            "1001",
            [MaaTaskSpec("LinkStart")],
            NotifyTarget(bot_id=9001, user_id=1001),
            attach_screenshot=False,
        )
        assert error is None
        assert len(new_ids) == 1
        _, error = await store.enqueue(
            "1001",
            [MaaTaskSpec("LinkStart")],
            NotifyTarget(bot_id=9001, user_id=1001),
            attach_screenshot=False,
        )
        assert error is not None
        await store.close()

    run(scenario())


def test_enqueue_uses_device_selected_after_a_stale_selection(tmp_path, monkeypatch) -> None:
    async def scenario() -> None:
        store = MaaStore(tmp_path / "maa.sqlite3")
        await store.initialize()
        await store.touch_seen("1001", DEVICE_A, ttl=60)
        await store.touch_seen("1001", DEVICE_B, ttl=60)
        assert await store.bind_device("1001", "1001", DEVICE_A, 60) is None
        assert await store.bind_device("1001", "1001", DEVICE_B, 60) is None
        assert await store.set_active_device("1001", DEVICE_A) is None

        stale_device = await store.get_active_device("1001")
        assert stale_device == DEVICE_A
        assert await store.set_active_device("1001", DEVICE_B) is None

        async def stale_selection(owner_id: str) -> str:
            return stale_device

        monkeypatch.setattr(store, "get_active_device", stale_selection)
        task_ids, error = await store.enqueue(
            "1001",
            [MaaTaskSpec("LinkStart")],
            NotifyTarget(bot_id=9001, user_id=1001),
            attach_screenshot=False,
        )
        assert error is None
        assert task_ids
        assert await store.pending_tasks_for("1001", DEVICE_A) == []
        assert [task["id"] for task in await store.pending_tasks_for("1001", DEVICE_B)] == task_ids
        await store.close()

    run(scenario())


def test_concurrent_switch_and_enqueue_keep_task_on_one_bound_device(tmp_path) -> None:
    async def scenario() -> None:
        path = tmp_path / "maa.sqlite3"
        enqueue_store = MaaStore(path)
        switch_store = MaaStore(path)
        await enqueue_store.initialize()
        await switch_store.initialize()
        await enqueue_store.touch_seen("1001", DEVICE_A, ttl=60)
        await enqueue_store.touch_seen("1001", DEVICE_B, ttl=60)
        assert await enqueue_store.bind_device("1001", "1001", DEVICE_A, 60) is None
        assert await enqueue_store.bind_device("1001", "1001", DEVICE_B, 60) is None
        assert await enqueue_store.set_active_device("1001", DEVICE_A) is None

        start = asyncio.Event()

        async def enqueue():
            await start.wait()
            return await enqueue_store.enqueue(
                "1001",
                [MaaTaskSpec("LinkStart")],
                NotifyTarget(bot_id=9001, user_id=1001),
                attach_screenshot=False,
            )

        async def switch():
            await start.wait()
            return await switch_store.set_active_device("1001", DEVICE_B)

        enqueue_task = asyncio.create_task(enqueue())
        switch_task = asyncio.create_task(switch())
        start.set()
        (task_ids, enqueue_error), switch_error = await asyncio.gather(enqueue_task, switch_task)

        assert enqueue_error is None
        assert switch_error is None
        assert await enqueue_store.get_active_device("1001") == DEVICE_B
        tasks_a = await enqueue_store.pending_tasks_for("1001", DEVICE_A)
        tasks_b = await enqueue_store.pending_tasks_for("1001", DEVICE_B)
        assert (tasks_a == [{"id": task_ids[0], "type": "LinkStart"}]) != (
            tasks_b == [{"id": task_ids[0], "type": "LinkStart"}]
        )

        await switch_store.close()
        await enqueue_store.close()

    run(scenario())


def test_abandon_only_deletes_dispatched_tasks_and_late_report_is_ignored(tmp_path) -> None:
    async def scenario() -> None:
        store = MaaStore(tmp_path / "maa.sqlite3")
        await store.initialize()
        await store.touch_seen("1001", DEVICE_A, ttl=60)
        assert await store.bind_device("1001", "1001", DEVICE_A, 60) is None
        task_ids, error = await store.enqueue(
            "1001",
            [MaaTaskSpec("LinkStart"), MaaTaskSpec("LinkStart")],
            NotifyTarget(bot_id=9001, user_id=1001),
            attach_screenshot=False,
        )
        assert error is None
        assert [task["id"] for task in await store.poll_tasks_for("1001", DEVICE_A)] == task_ids

        assert await store.abandon_dispatched_tasks("1001", device=DEVICE_A) == 2
        assert await store.pending_count_for_user("1001") == 0
        assert await store.accept_report(task_ids[0], "1001", DEVICE_A, "SUCCESS", "") is None
        await store.close()

    run(scenario())


def test_stale_report_attempt_cannot_release_or_complete_newer_claim(tmp_path) -> None:
    async def scenario() -> None:
        store = MaaStore(tmp_path / "maa.sqlite3")
        await store.initialize()
        await store.touch_seen("1001", DEVICE_A, ttl=60)
        assert await store.bind_device("1001", "1001", DEVICE_A, 60) is None
        task_ids, error = await store.enqueue(
            "1001",
            [MaaTaskSpec("LinkStart")],
            NotifyTarget(bot_id=9001, user_id=1001),
            attach_screenshot=False,
        )
        assert error is None
        first = await store.accept_report(task_ids[0], "1001", DEVICE_A, "SUCCESS", "")
        assert first is not None

        future = 10**12
        second = await store.claim_pending_reports(now=future)
        assert len(second) == 1
        assert second[0].attempts == first.attempts + 1

        assert await store.fail_report(task_ids[0], first.claim_id, "stale failure") == (
            False,
            0,
        )
        await store.complete_report(task_ids[0], first.claim_id)
        assert await store.claim_pending_reports(now=future + 1) == []
        assert await store.pending_report_count_for_user("1001") == 1

        await store.complete_report(task_ids[0], second[0].claim_id)
        assert await store.pending_report_count_for_user("1001") == 0
        await store.close()

    run(scenario())


def test_enqueue_limit_counts_auto_screenshot_and_rejects_whole_batch(tmp_path) -> None:
    async def scenario() -> None:
        store = MaaStore(tmp_path / "maa.sqlite3")
        await store.initialize()
        await store.touch_seen("1001", DEVICE_A, ttl=60)
        assert await store.bind_device("1001", "1001", DEVICE_A, 60) is None
        task_ids, error = await store.enqueue(
            "1001",
            [MaaTaskSpec("LinkStart")] * 99,
            NotifyTarget(bot_id=9001, user_id=1001),
            attach_screenshot=False,
        )
        assert error is None
        assert len(task_ids) == 99

        task_ids, error = await store.enqueue(
            "1001",
            [MaaTaskSpec("LinkStart")],
            NotifyTarget(bot_id=9001, user_id=1001),
            attach_screenshot=True,
        )
        assert task_ids == []
        assert error is not None
        assert "最多 100 条" in error
        assert "未添加" in error
        assert await store.pending_count_for_user("1001") == 99
        await store.close()

    run(scenario())


def test_enqueue_limit_allows_normal_screenshot_batch_at_boundary(tmp_path) -> None:
    async def scenario() -> None:
        store = MaaStore(tmp_path / "maa.sqlite3")
        await store.initialize()
        await store.touch_seen("1001", DEVICE_A, ttl=60)
        assert await store.bind_device("1001", "1001", DEVICE_A, 60) is None
        task_ids, error = await store.enqueue(
            "1001",
            [MaaTaskSpec("LinkStart")] * 98,
            NotifyTarget(bot_id=9001, user_id=1001),
            attach_screenshot=False,
        )
        assert error is None
        assert len(task_ids) == 98

        task_ids, error = await store.enqueue(
            "1001",
            [MaaTaskSpec("LinkStart")],
            NotifyTarget(bot_id=9001, user_id=1001),
            attach_screenshot=True,
        )
        assert error is None
        assert len(task_ids) == 2
        assert await store.pending_count_for_user("1001") == 100
        await store.close()

    run(scenario())


def test_enqueue_limit_includes_reports_waiting_for_notification(tmp_path) -> None:
    async def scenario() -> None:
        store = MaaStore(tmp_path / "maa.sqlite3")
        await store.initialize()
        await store.touch_seen("1001", DEVICE_A, ttl=60)
        assert await store.bind_device("1001", "1001", DEVICE_A, 60) is None
        task_ids, error = await store.enqueue(
            "1001",
            [MaaTaskSpec("LinkStart")] * 99,
            NotifyTarget(bot_id=9001, user_id=1001),
            attach_screenshot=False,
        )
        assert error is None
        report = await store.accept_report(task_ids[0], "1001", DEVICE_A, "SUCCESS", "")
        assert report is not None
        assert await store.pending_count_for_user("1001") == 98
        assert await store.pending_report_count_for_user("1001") == 1

        new_ids, error = await store.enqueue(
            "1001",
            [MaaTaskSpec("LinkStart")],
            NotifyTarget(bot_id=9001, user_id=1001),
            attach_screenshot=True,
        )
        assert new_ids == []
        assert error is not None
        assert "未添加" in error
        assert await store.pending_count_for_user("1001") == 98
        assert await store.pending_report_count_for_user("1001") == 1
        await store.close()

    run(scenario())


def test_concurrent_enqueue_batches_cannot_exceed_limit_or_partially_commit(tmp_path) -> None:
    async def scenario() -> None:
        path = tmp_path / "maa.sqlite3"
        store = MaaStore(path)
        await store.initialize()
        await store.touch_seen("1001", DEVICE_A, ttl=60)
        assert await store.bind_device("1001", "1001", DEVICE_A, 60) is None
        task_ids, error = await store.enqueue(
            "1001",
            [MaaTaskSpec("LinkStart")] * 98,
            NotifyTarget(bot_id=9001, user_id=1001),
            attach_screenshot=False,
        )
        assert error is None
        assert len(task_ids) == 98

        second_store = MaaStore(path)
        await second_store.initialize()
        results = await asyncio.gather(
            store.enqueue(
                "1001",
                [MaaTaskSpec("LinkStart")],
                NotifyTarget(bot_id=9001, user_id=1001),
                attach_screenshot=True,
            ),
            second_store.enqueue(
                "1001",
                [MaaTaskSpec("LinkStart")],
                NotifyTarget(bot_id=9001, user_id=1001),
                attach_screenshot=True,
            ),
        )
        assert sum(error is None for _, error in results) == 1
        assert sum(len(ids) for ids, _ in results) == 2
        assert await store.pending_count_for_user("1001") == 100
        await second_store.close()
        await store.close()

    run(scenario())
