from __future__ import annotations

import asyncio
import json
import sqlite3
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeVar

from .tasks import MaaTaskSpec, build_task_payload, normalize_device_id

T = TypeVar("T")
SEEN_DEVICE_CACHE_LIMIT = 4096
MAX_PENDING_TASKS_PER_USER = 100
MAX_PENDING_REPORT_PAYLOAD_BYTES_PER_USER = 64 * 1024 * 1024
MAX_REPORT_NOTIFICATION_ATTEMPTS = 8
MAX_FAILED_REPORTS_PER_USER = 100
REPORT_NOTIFICATION_LEASE_SECONDS = 60
REPORT_RETRY_INTERVAL_SECONDS = 5


@dataclass(frozen=True, slots=True)
class NotifyTarget:
    bot_id: int
    user_id: int
    group_id: int | None = None


@dataclass(frozen=True, slots=True)
class PendingTask:
    task_id: str
    user: str
    device: str
    task_type: str
    params: str | None
    notify: NotifyTarget
    created_at: float


@dataclass(frozen=True, slots=True)
class PendingReport:
    task: PendingTask
    status: str
    payload: str
    payload_omitted: bool
    attempts: int
    claim_id: int
    last_error: str


@dataclass(frozen=True, slots=True)
class DeviceRecord:
    device: str
    alias: str
    last_seen: float


def pending_report_from_row(
    row: sqlite3.Row,
    *,
    attempts: int | None = None,
    claim_id: int | None = None,
) -> PendingReport:
    return PendingReport(
        task=PendingTask(
            task_id=str(row["task_id"]),
            user=str(row["user_id"]),
            device=str(row["device_id"]),
            task_type=str(row["task_type"]),
            params=row["params"],
            notify=NotifyTarget(
                bot_id=int(row["bot_id"]),
                user_id=int(row["notify_user_id"]),
                group_id=int(row["group_id"]) if row["group_id"] is not None else None,
            ),
            created_at=float(row["created_at"]),
        ),
        status=str(row["status"]),
        payload=str(row["payload"]),
        payload_omitted=bool(row["payload_omitted"]),
        attempts=int(row["attempts"]) if attempts is None else attempts,
        claim_id=int(row["claim_id"]) if claim_id is None else claim_id,
        last_error=str(row["last_error"]),
    )


def claim_report_row(
    db: sqlite3.Connection,
    row: sqlite3.Row,
    now: float,
) -> PendingReport | None:
    if (
        bool(row["failed"])
        or float(row["lease_until"]) > now
        or float(row["next_attempt_at"]) > now
    ):
        return None
    attempts = int(row["attempts"]) + 1
    claim_id = int(row["claim_id"]) + 1
    db.execute(
        """
        UPDATE pending_reports
        SET attempts = ?, claim_id = ?, lease_until = ?
        WHERE task_id = ?
        """,
        (attempts, claim_id, now + REPORT_NOTIFICATION_LEASE_SECONDS, row["task_id"]),
    )
    return pending_report_from_row(row, attempts=attempts, claim_id=claim_id)


def persist_report(
    db: sqlite3.Connection,
    task_row: sqlite3.Row,
    status: str,
    payload: str,
) -> None:
    task_type = str(task_row["task_type"])
    payload_omitted = False
    if task_type in {"CaptureImage", "CaptureImageNow"}:
        current_bytes = int(
            db.execute(
                """
                SELECT COALESCE(SUM(length(CAST(payload AS BLOB))), 0)
                FROM pending_reports
                WHERE user_id = ? AND task_type IN ('CaptureImage', 'CaptureImageNow')
                """,
                (task_row["user_id"],),
            ).fetchone()[0]
        )
        payload_bytes = (
            len(payload) if payload.isascii() else MAX_PENDING_REPORT_PAYLOAD_BYTES_PER_USER + 1
        )
        if (
            payload_bytes > MAX_PENDING_REPORT_PAYLOAD_BYTES_PER_USER
            or current_bytes + payload_bytes > MAX_PENDING_REPORT_PAYLOAD_BYTES_PER_USER
        ):
            payload = ""
            payload_omitted = True
    else:
        payload_omitted = task_type == "HeartBeat" and len(payload) > 500
        payload = payload[:500]

    db.execute(
        """
        INSERT INTO pending_reports (
            task_id, user_id, device_id, task_type, params,
            bot_id, notify_user_id, group_id, status, payload,
            payload_omitted, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (task_id) DO NOTHING
        """,
        (
            task_row["task_id"],
            task_row["user_id"],
            task_row["device_id"],
            task_type,
            task_row["params"],
            task_row["bot_id"],
            task_row["notify_user_id"],
            task_row["group_id"],
            status,
            payload,
            int(payload_omitted),
            task_row["created_at"],
        ),
    )


def prune_failed_reports(db: sqlite3.Connection, user_id: str) -> int:
    count = int(
        db.execute(
            "SELECT COUNT(*) FROM pending_reports WHERE user_id = ? AND failed = 1",
            (user_id,),
        ).fetchone()[0]
    )
    excess = count - MAX_FAILED_REPORTS_PER_USER
    if excess <= 0:
        return 0

    rows = db.execute(
        """
        SELECT task_id FROM pending_reports
        WHERE user_id = ? AND failed = 1
        ORDER BY created_at, rowid
        LIMIT ?
        """,
        (user_id, excess),
    ).fetchall()
    db.executemany(
        "DELETE FROM pending_reports WHERE task_id = ?",
        [(row["task_id"],) for row in rows],
    )
    db.execute(
        """
        INSERT INTO report_evictions (user_id, evicted_count)
        VALUES (?, ?)
        ON CONFLICT (user_id) DO UPDATE
        SET evicted_count = report_evictions.evicted_count + excluded.evicted_count
        """,
        (user_id, len(rows)),
    )
    return len(rows)


class MaaStore:
    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self._db: sqlite3.Connection | None = None
        self._lock = asyncio.Lock()
        self._seen_lock = asyncio.Lock()
        self._seen_devices: OrderedDict[tuple[str, str], float] = OrderedDict()

    async def initialize(self) -> int:
        async with self._lock:
            return await asyncio.to_thread(self._initialize_sync)

    async def close(self) -> None:
        async with self._lock:
            await asyncio.to_thread(self._close_sync)

    def _initialize_sync(self) -> int:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.db_path, check_same_thread=False)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA foreign_keys=ON")
        try:
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS devices (
                    user_id TEXT NOT NULL,
                    device_id TEXT NOT NULL,
                    alias TEXT NOT NULL DEFAULT '',
                    last_seen REAL NOT NULL,
                    PRIMARY KEY (user_id, device_id)
                );
                CREATE UNIQUE INDEX IF NOT EXISTS devices_alias_unique
                ON devices (user_id, alias) WHERE alias <> '';
                CREATE TABLE IF NOT EXISTS user_state (
                    user_id TEXT PRIMARY KEY,
                    active_device TEXT,
                    stage_plan TEXT NOT NULL DEFAULT '[]'
                );
                CREATE TABLE IF NOT EXISTS pending_tasks (
                    task_id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    device_id TEXT NOT NULL,
                    task_type TEXT NOT NULL,
                    params TEXT,
                    bot_id INTEGER NOT NULL,
                    notify_user_id INTEGER NOT NULL,
                    group_id INTEGER,
                    created_at REAL NOT NULL,
                    dispatched_at REAL
                );
                CREATE INDEX IF NOT EXISTS pending_tasks_owner
                ON pending_tasks (user_id, device_id, created_at);
                CREATE TABLE IF NOT EXISTS pending_reports (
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
                    claim_id INTEGER NOT NULL DEFAULT 0,
                    next_attempt_at REAL NOT NULL DEFAULT 0,
                    lease_until REAL NOT NULL DEFAULT 0,
                    last_error TEXT NOT NULL DEFAULT '',
                    failed INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS pending_reports_due
                ON pending_reports (next_attempt_at, lease_until, created_at);
                CREATE INDEX IF NOT EXISTS pending_reports_user
                ON pending_reports (user_id);
                CREATE TABLE IF NOT EXISTS report_evictions (
                    user_id TEXT PRIMARY KEY,
                    evicted_count INTEGER NOT NULL DEFAULT 0
                );
                """
            )
            db.execute("BEGIN IMMEDIATE")
            task_columns = {
                str(row["name"]) for row in db.execute("PRAGMA table_info(pending_tasks)")
            }
            if "dispatched_at" not in task_columns:
                db.execute("ALTER TABLE pending_tasks ADD COLUMN dispatched_at REAL")
                db.execute("UPDATE pending_tasks SET dispatched_at = created_at")
            report_columns = {
                str(row["name"]) for row in db.execute("PRAGMA table_info(pending_reports)")
            }
            if "failed" not in report_columns:
                db.execute(
                    "ALTER TABLE pending_reports ADD COLUMN failed INTEGER NOT NULL DEFAULT 0"
                )
            if "claim_id" not in report_columns:
                db.execute(
                    "ALTER TABLE pending_reports ADD COLUMN claim_id INTEGER NOT NULL DEFAULT 0"
                )
            users = db.execute(
                "SELECT DISTINCT user_id FROM pending_reports WHERE failed = 1"
            ).fetchall()
            evicted_count = sum(prune_failed_reports(db, str(row["user_id"])) for row in users)
            db.execute("DROP TABLE IF EXISTS seen_devices")
            db.commit()
        except Exception:
            if db.in_transaction:
                db.rollback()
            db.close()
            raise
        self._db = db
        return evicted_count

    def _close_sync(self) -> None:
        if self._db is not None:
            self._db.close()
            self._db = None

    def _connection(self) -> sqlite3.Connection:
        if self._db is None:
            raise RuntimeError("MAA store has not been initialized")
        return self._db

    async def _run(self, callback: Callable[[], T]) -> T:
        async with self._lock:
            return await asyncio.to_thread(callback)

    async def touch_seen(self, user: str, device: str, ttl: int) -> None:
        user_id = user.strip()
        device_id = normalize_device_id(device)
        if not user_id.isascii() or not user_id.isdecimal() or len(user_id) > 20 or not device_id:
            return
        now = time.monotonic()
        cutoff = now - ttl
        key = (user_id, device_id)
        async with self._seen_lock:
            while self._seen_devices:
                oldest_key, oldest_seen = next(iter(self._seen_devices.items()))
                if oldest_seen >= cutoff:
                    break
                self._seen_devices.pop(oldest_key)
            self._seen_devices[key] = now
            self._seen_devices.move_to_end(key)
            while len(self._seen_devices) > SEEN_DEVICE_CACHE_LIMIT:
                self._seen_devices.popitem(last=False)

    async def was_seen(self, user: str, device: str, ttl: int) -> bool:
        user_id = user.strip()
        device_id = normalize_device_id(device)
        if not user_id.isascii() or not user_id.isdecimal() or len(user_id) > 20 or not device_id:
            return False
        now = time.monotonic()
        key = (user_id, device_id)
        async with self._seen_lock:
            last_seen = self._seen_devices.get(key)
            if last_seen is None:
                return False
            if now - last_seen > ttl:
                del self._seen_devices[key]
                return False
            return True

    async def bind_device(
        self,
        owner_id: str,
        user: str,
        device: str,
        ttl: int,
        *,
        alias: str = "",
    ) -> str | None:
        owner = owner_id.strip()
        request_user = user.strip()
        device_id = normalize_device_id(device)
        name = alias.strip()
        if not owner or owner != request_user:
            return "MAA 用户标识符必须是发起绑定者的 QQ 号。"
        if not device_id:
            return "设备标识符格式不正确，请复制 MAA 远控设置中的完整设备标识符。"
        if len(name) > 32:
            return "设备别名最长 32 个字符。"
        if not await self.was_seen(request_user, device_id, ttl):
            return "未检测到此设备最近向 MAA 远控端点轮询，请先配置并保存端点。"

        now = time.time()

        def operation() -> str | None:
            db = self._connection()
            alias_name = name
            db.execute("BEGIN IMMEDIATE")
            try:
                current = db.execute(
                    "SELECT alias FROM devices WHERE user_id = ? AND device_id = ?",
                    (owner, device_id),
                ).fetchone()
                if not alias_name and current:
                    alias_name = str(current["alias"])
                if alias_name:
                    duplicate = db.execute(
                        """
                        SELECT 1 FROM devices
                        WHERE user_id = ? AND alias = ? AND device_id <> ?
                        """,
                        (owner, alias_name, device_id),
                    ).fetchone()
                    if duplicate:
                        db.rollback()
                        return f"设备别名「{alias_name}」已被其他设备使用。"

                db.execute(
                    """
                    INSERT INTO devices (user_id, device_id, alias, last_seen)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT (user_id, device_id) DO UPDATE SET
                        alias = excluded.alias,
                        last_seen = excluded.last_seen
                    """,
                    (owner, device_id, alias_name, now),
                )
                db.execute(
                    """
                    INSERT INTO user_state (user_id, active_device)
                    VALUES (?, ?)
                    ON CONFLICT (user_id) DO UPDATE SET active_device = excluded.active_device
                    """,
                    (owner, device_id),
                )
                db.commit()
                return None
            except Exception:
                db.rollback()
                raise

        return await self._run(operation)

    async def list_devices(self, owner_id: str) -> list[DeviceRecord]:
        owner = owner_id.strip()

        def operation() -> list[DeviceRecord]:
            rows = (
                self._connection()
                .execute(
                    """
                SELECT device_id, alias, last_seen FROM devices
                WHERE user_id = ? ORDER BY rowid
                """,
                    (owner,),
                )
                .fetchall()
            )
            return [
                DeviceRecord(
                    device=str(row["device_id"]),
                    alias=str(row["alias"]),
                    last_seen=float(row["last_seen"]),
                )
                for row in rows
            ]

        return await self._run(operation)

    async def get_active_device(self, owner_id: str) -> str | None:
        owner = owner_id.strip()

        def operation() -> str | None:
            db = self._connection()
            row = db.execute(
                "SELECT active_device FROM user_state WHERE user_id = ?",
                (owner,),
            ).fetchone()
            active = (
                normalize_device_id(str(row["active_device"]))
                if row and row["active_device"]
                else None
            )
            if (
                active
                and db.execute(
                    "SELECT 1 FROM devices WHERE user_id = ? AND device_id = ?",
                    (owner, active),
                ).fetchone()
            ):
                return active
            devices = db.execute(
                "SELECT device_id FROM devices WHERE user_id = ? ORDER BY rowid",
                (owner,),
            ).fetchall()
            if len(devices) != 1:
                return None
            selected = str(devices[0]["device_id"])
            with db:
                db.execute(
                    """
                    INSERT INTO user_state (user_id, active_device)
                    VALUES (?, ?)
                    ON CONFLICT (user_id) DO UPDATE SET active_device = excluded.active_device
                    """,
                    (owner, selected),
                )
            return selected

        return await self._run(operation)

    async def resolve_bound_device(self, owner_id: str, ref: str) -> tuple[str | None, str | None]:
        text = (ref or "").strip()
        devices = await self.list_devices(owner_id)
        if not text:
            return None, "请提供设备标识符、别名或 id 前缀。"
        if not devices:
            return None, "尚未绑定 MAA 设备。"

        normalized = normalize_device_id(text)
        if normalized and any(item.device == normalized for item in devices):
            return normalized, None
        by_alias = [item.device for item in devices if item.alias == text]
        if len(by_alias) == 1:
            return by_alias[0], None
        if len(by_alias) > 1:
            return None, "设备别名重复，请改用设备标识符。"
        prefix = text.lower().replace("-", "")
        if len(prefix) < 8 or not all(char in "0123456789abcdef" for char in prefix):
            return None, "未找到该设备；可使用完整设备标识符或至少 8 位十六进制前缀。"
        matches = [item.device for item in devices if item.device.startswith(prefix)]
        if len(matches) == 1:
            return matches[0], None
        if len(matches) > 1:
            return None, "前缀匹配到多台设备，请使用更长的前缀或别名。"
        return None, "未找到该设备。"

    async def set_active_device(self, owner_id: str, ref: str) -> str | None:
        owner = owner_id.strip()
        device, error = await self.resolve_bound_device(owner, ref)
        if error:
            return error
        if device is None:
            return "未找到该设备。"

        def operation() -> None:
            db = self._connection()
            with db:
                db.execute(
                    """
                    INSERT INTO user_state (user_id, active_device)
                    VALUES (?, ?)
                    ON CONFLICT (user_id) DO UPDATE SET active_device = excluded.active_device
                    """,
                    (owner, device),
                )

        await self._run(operation)
        return None

    async def set_device_alias(self, owner_id: str, ref: str, alias: str) -> str | None:
        owner = owner_id.strip()
        device, error = await self.resolve_bound_device(owner, ref)
        if error:
            return error
        if device is None:
            return "未找到该设备。"
        name = alias.strip()
        if len(name) > 32:
            return "设备别名最长 32 个字符。"

        def operation() -> str | None:
            db = self._connection()
            duplicate = db.execute(
                """
                SELECT 1 FROM devices
                WHERE user_id = ? AND alias = ? AND device_id <> ?
                """,
                (owner, name, device),
            ).fetchone()
            if name and duplicate:
                return f"设备别名「{name}」已被其他设备使用。"
            with db:
                db.execute(
                    """
                    UPDATE devices SET alias = ?
                    WHERE user_id = ? AND device_id = ?
                    """,
                    (name, owner, device),
                )
            return None

        return await self._run(operation)

    async def set_stage_plan(self, owner_id: str, stages: list[str]) -> None:
        owner = owner_id.strip()
        payload = json.dumps(stages[:4], ensure_ascii=False)

        def operation() -> None:
            db = self._connection()
            with db:
                db.execute(
                    """
                    INSERT INTO user_state (user_id, stage_plan)
                    VALUES (?, ?)
                    ON CONFLICT (user_id) DO UPDATE SET stage_plan = excluded.stage_plan
                    """,
                    (owner, payload),
                )

        await self._run(operation)

    async def get_stage_plan(self, owner_id: str) -> list[str]:
        owner = owner_id.strip()

        def operation() -> list[str]:
            row = (
                self._connection()
                .execute(
                    "SELECT stage_plan FROM user_state WHERE user_id = ?",
                    (owner,),
                )
                .fetchone()
            )
            if not row:
                return []
            try:
                stages: Any = json.loads(row["stage_plan"])
            except (TypeError, json.JSONDecodeError):
                return []
            if not isinstance(stages, list):
                return []
            return [item.strip() for item in stages[:4] if isinstance(item, str)]

        return await self._run(operation)

    async def enqueue(
        self,
        owner_id: str,
        specs: list[MaaTaskSpec],
        notify: NotifyTarget,
        *,
        attach_screenshot: bool,
    ) -> tuple[list[str], str | None]:
        owner = owner_id.strip()
        actual_specs = list(specs)
        if (
            attach_screenshot
            and actual_specs
            and actual_specs[-1].task_type not in {"CaptureImage", "CaptureImageNow"}
        ):
            actual_specs.append(MaaTaskSpec("CaptureImage"))
        now = time.time()

        def operation() -> tuple[list[str], str | None]:
            db = self._connection()
            db.execute("BEGIN IMMEDIATE")
            try:
                state = db.execute(
                    "SELECT active_device FROM user_state WHERE user_id = ?",
                    (owner,),
                ).fetchone()
                device = (
                    normalize_device_id(str(state["active_device"]))
                    if state and state["active_device"]
                    else None
                )
                if (
                    device
                    and not db.execute(
                        "SELECT 1 FROM devices WHERE user_id = ? AND device_id = ?",
                        (owner, device),
                    ).fetchone()
                ):
                    device = None
                if device is None:
                    devices = db.execute(
                        "SELECT device_id FROM devices WHERE user_id = ? ORDER BY rowid",
                        (owner,),
                    ).fetchall()
                    if len(devices) > 1:
                        db.rollback()
                        return [], "已绑定多台 MAA 设备，请先使用「/maa switch <设备>」选择目标。"
                    if not devices:
                        db.rollback()
                        return [], "尚未绑定 MAA 设备，请在私聊中使用「/maa bind <设备标识符>」。"
                    device = str(devices[0]["device_id"])
                    db.execute(
                        """
                        INSERT INTO user_state (user_id, active_device)
                        VALUES (?, ?)
                        ON CONFLICT (user_id) DO UPDATE SET active_device = excluded.active_device
                        """,
                        (owner, device),
                    )
                row = db.execute(
                    """
                    SELECT
                        (SELECT COUNT(*) FROM pending_tasks WHERE user_id = ?)
                        + (SELECT COUNT(*) FROM pending_reports WHERE user_id = ?) AS count
                    """,
                    (owner, owner),
                ).fetchone()
                pending_count = int(row["count"])
                if pending_count + len(actual_specs) > MAX_PENDING_TASKS_PER_USER:
                    db.rollback()
                    return (
                        [],
                        f"MAA 待处理最多 {MAX_PENDING_TASKS_PER_USER} 条"
                        f"（任务与所有待处理通知合计）；当前 {pending_count} 条，"
                        f"本次需 {len(actual_specs)} 条，未添加。"
                        "请清理未下发任务、放弃滞留的已下发任务，或处理已停止重试的通知。",
                    )

                task_ids: list[str] = []
                for index, spec in enumerate(actual_specs):
                    task_id = str(uuid.uuid4())
                    task_ids.append(task_id)
                    db.execute(
                        """
                        INSERT INTO pending_tasks (
                            task_id, user_id, device_id, task_type, params,
                            bot_id, notify_user_id, group_id, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            task_id,
                            owner,
                            device,
                            spec.task_type,
                            spec.params,
                            notify.bot_id,
                            notify.user_id,
                            notify.group_id,
                            now + index / 1_000_000,
                        ),
                    )
                db.commit()
                return task_ids, None
            except Exception:
                db.rollback()
                raise

        return await self._run(operation)

    async def pending_tasks_for(self, user: str, device: str) -> list[dict[str, Any]]:
        user_id = user.strip()
        device_id = normalize_device_id(device)
        if not user_id or not device_id:
            return []

        def operation() -> list[dict[str, Any]]:
            rows = (
                self._connection()
                .execute(
                    """
                SELECT task_id, task_type, params FROM pending_tasks
                WHERE user_id = ? AND device_id = ?
                ORDER BY created_at, rowid
                """,
                    (user_id, device_id),
                )
                .fetchall()
            )
            return [
                build_task_payload(
                    str(row["task_id"]),
                    MaaTaskSpec(str(row["task_type"]), row["params"]),
                )
                for row in rows
            ]

        return await self._run(operation)

    async def poll_tasks_for(self, user: str, device: str) -> list[dict[str, Any]]:
        user_id = user.strip()
        device_id = normalize_device_id(device)
        if not user_id or not device_id:
            return []
        now = time.time()

        def operation() -> list[dict[str, Any]]:
            db = self._connection()
            if not db.execute(
                "SELECT 1 FROM devices WHERE user_id = ? AND device_id = ?",
                (user_id, device_id),
            ).fetchone():
                return []
            rows = db.execute(
                """
                SELECT task_id, task_type, params, dispatched_at FROM pending_tasks
                WHERE user_id = ? AND device_id = ?
                ORDER BY created_at, rowid
                """,
                (user_id, device_id),
            ).fetchall()

            def payloads(task_rows: list[sqlite3.Row]) -> list[dict[str, Any]]:
                return [
                    build_task_payload(
                        str(row["task_id"]),
                        MaaTaskSpec(str(row["task_type"]), row["params"]),
                    )
                    for row in task_rows
                ]

            if not rows or all(row["dispatched_at"] is not None for row in rows):
                return payloads(rows)

            db.execute("BEGIN IMMEDIATE")
            try:
                if not db.execute(
                    "SELECT 1 FROM devices WHERE user_id = ? AND device_id = ?",
                    (user_id, device_id),
                ).fetchone():
                    db.rollback()
                    return []
                rows = db.execute(
                    """
                    SELECT task_id, task_type, params FROM pending_tasks
                    WHERE user_id = ? AND device_id = ?
                    ORDER BY created_at, rowid
                    """,
                    (user_id, device_id),
                ).fetchall()
                db.execute(
                    """
                    UPDATE pending_tasks
                    SET dispatched_at = COALESCE(dispatched_at, ?)
                    WHERE user_id = ? AND device_id = ?
                    """,
                    (now, user_id, device_id),
                )
                db.commit()
                return payloads(rows)
            except Exception:
                db.rollback()
                raise

        return await self._run(operation)

    async def accept_report(
        self,
        task_id: str,
        user: str,
        device: str,
        status: str,
        payload: str,
    ) -> PendingReport | None:
        user_id = user.strip()
        device_id = normalize_device_id(device)
        report_id = task_id.strip()
        if (
            not report_id
            or not user_id.isascii()
            or not user_id.isdecimal()
            or len(user_id) > 20
            or not device_id
        ):
            return None

        now = time.time()
        report_status = status.strip()[:32] or "UNKNOWN"

        def operation() -> PendingReport | None:
            db = self._connection()
            db.execute("BEGIN IMMEDIATE")
            try:
                task_row = db.execute(
                    """
                    SELECT * FROM pending_tasks
                    WHERE task_id = ? AND user_id = ? AND device_id = ?
                    """,
                    (report_id, user_id, device_id),
                ).fetchone()
                if task_row is not None:
                    persist_report(db, task_row, report_status, payload)
                    db.execute(
                        """
                        DELETE FROM pending_tasks
                        WHERE task_id = ? AND user_id = ? AND device_id = ?
                        """,
                        (report_id, user_id, device_id),
                    )

                report_row = db.execute(
                    """
                    SELECT * FROM pending_reports
                    WHERE task_id = ? AND user_id = ? AND device_id = ?
                    """,
                    (report_id, user_id, device_id),
                ).fetchone()
                if report_row is None:
                    db.rollback()
                    return None
                report = claim_report_row(db, report_row, now)
                db.commit()
                return report
            except Exception:
                db.rollback()
                raise

        return await self._run(operation)

    async def claim_pending_reports(
        self,
        *,
        limit: int = 1,
        now: float | None = None,
    ) -> list[PendingReport]:
        current_time = time.time() if now is None else now
        batch_limit = max(1, min(limit, 100))

        def operation() -> list[PendingReport]:
            db = self._connection()
            db.execute("BEGIN IMMEDIATE")
            try:
                rows = db.execute(
                    """
                    SELECT * FROM pending_reports
                    WHERE failed = 0 AND next_attempt_at <= ? AND lease_until <= ?
                    ORDER BY created_at, task_id LIMIT ?
                    """,
                    (current_time, current_time, batch_limit),
                ).fetchall()
                reports = [
                    report
                    for row in rows
                    if (report := claim_report_row(db, row, current_time)) is not None
                ]
                db.commit()
                return reports
            except Exception:
                db.rollback()
                raise

        return await self._run(operation)

    async def complete_report(self, task_id: str, claim_id: int) -> None:
        report_id = task_id.strip()

        def operation() -> None:
            db = self._connection()
            with db:
                db.execute(
                    "DELETE FROM pending_reports WHERE task_id = ? AND claim_id = ?",
                    (report_id, claim_id),
                )

        await self._run(operation)

    async def fail_report(self, task_id: str, claim_id: int, error: str) -> tuple[bool, int]:
        report_id = task_id.strip()
        now = time.time()
        error_text = error.strip()[:500]

        def operation() -> tuple[bool, int]:
            db = self._connection()
            db.execute("BEGIN IMMEDIATE")
            try:
                row = db.execute(
                    """
                    SELECT attempts, user_id FROM pending_reports
                    WHERE task_id = ? AND claim_id = ? AND failed = 0
                    """,
                    (report_id, claim_id),
                ).fetchone()
                if row is None:
                    db.rollback()
                    return False, 0
                attempts = int(row["attempts"])
                terminal = attempts >= MAX_REPORT_NOTIFICATION_ATTEMPTS
                delay = min(300, 2 ** min(attempts, 8))
                cursor = db.execute(
                    """
                    UPDATE pending_reports
                    SET lease_until = 0, next_attempt_at = ?, last_error = ?, failed = ?
                    WHERE task_id = ? AND claim_id = ? AND failed = 0
                    """,
                    (
                        0 if terminal else now + delay,
                        error_text,
                        int(terminal),
                        report_id,
                        claim_id,
                    ),
                )
                evicted = (
                    prune_failed_reports(db, str(row["user_id"]))
                    if terminal and cursor.rowcount == 1
                    else 0
                )
                db.commit()
                return terminal and cursor.rowcount == 1, evicted
            except Exception:
                db.rollback()
                raise

        return await self._run(operation)

    async def pending_count_for_user(self, owner_id: str) -> int:
        owner = owner_id.strip()

        def operation() -> int:
            row = (
                self._connection()
                .execute(
                    "SELECT COUNT(*) AS count FROM pending_tasks WHERE user_id = ?",
                    (owner,),
                )
                .fetchone()
            )
            return int(row["count"])

        return await self._run(operation)

    async def pending_report_count_for_user(self, owner_id: str) -> int:
        owner = owner_id.strip()

        def operation() -> int:
            row = (
                self._connection()
                .execute(
                    """
                    SELECT COUNT(*) AS count FROM pending_reports
                    WHERE user_id = ?
                    """,
                    (owner,),
                )
                .fetchone()
            )
            return int(row["count"])

        return await self._run(operation)

    async def evicted_failed_report_count_for_user(self, owner_id: str) -> int:
        owner = owner_id.strip()

        def operation() -> int:
            row = (
                self._connection()
                .execute(
                    "SELECT evicted_count FROM report_evictions WHERE user_id = ?",
                    (owner,),
                )
                .fetchone()
            )
            return int(row["evicted_count"]) if row else 0

        return await self._run(operation)

    async def failed_report_count_for_user(self, owner_id: str) -> int:
        owner = owner_id.strip()

        def operation() -> int:
            row = (
                self._connection()
                .execute(
                    """
                    SELECT COUNT(*) AS count FROM pending_reports
                    WHERE user_id = ? AND failed = 1
                    """,
                    (owner,),
                )
                .fetchone()
            )
            return int(row["count"])

        return await self._run(operation)

    async def retry_failed_reports(self, owner_id: str) -> tuple[int, str | None]:
        owner = owner_id.strip()

        def operation() -> tuple[int, str | None]:
            db = self._connection()
            db.execute("BEGIN IMMEDIATE")
            try:
                failed_count = int(
                    db.execute(
                        "SELECT COUNT(*) FROM pending_reports WHERE user_id = ? AND failed = 1",
                        (owner,),
                    ).fetchone()[0]
                )
                if not failed_count:
                    db.commit()
                    return 0, None
                active_count = int(
                    db.execute(
                        """
                        SELECT
                            (SELECT COUNT(*) FROM pending_tasks WHERE user_id = ?)
                            + (
                                SELECT COUNT(*) FROM pending_reports
                                WHERE user_id = ? AND failed = 0
                            )
                        """,
                        (owner, owner),
                    ).fetchone()[0]
                )
                if active_count + failed_count > MAX_PENDING_TASKS_PER_USER:
                    db.rollback()
                    return (
                        0,
                        f"当前失败通知恢复后会超过 {MAX_PENDING_TASKS_PER_USER} 条待处理额度；"
                        "请先清理未下发任务、放弃滞留任务或清除其他待处理通知。",
                    )
                cursor = db.execute(
                    """
                    UPDATE pending_reports
                    SET failed = 0, attempts = 0, claim_id = claim_id + 1, next_attempt_at = 0,
                        lease_until = 0, last_error = ''
                    WHERE user_id = ? AND failed = 1
                    """,
                    (owner,),
                )
                db.commit()
                return cursor.rowcount, None
            except Exception:
                db.rollback()
                raise

        return await self._run(operation)

    async def clear_failed_reports(self, owner_id: str) -> int:
        owner = owner_id.strip()

        def operation() -> int:
            db = self._connection()
            db.execute("BEGIN IMMEDIATE")
            try:
                cursor = db.execute(
                    "DELETE FROM pending_reports WHERE user_id = ? AND failed = 1",
                    (owner,),
                )
                db.commit()
                return cursor.rowcount
            except Exception:
                db.rollback()
                raise

        return await self._run(operation)

    async def pending_count_for_device(self, owner_id: str, device: str) -> int:
        owner = owner_id.strip()
        device_id = normalize_device_id(device)
        if not device_id:
            return 0

        def operation() -> int:
            row = (
                self._connection()
                .execute(
                    """
                SELECT COUNT(*) AS count FROM pending_tasks
                WHERE user_id = ? AND device_id = ?
                """,
                    (owner, device_id),
                )
                .fetchone()
            )
            return int(row["count"])

        return await self._run(operation)

    async def pending_type_counts(
        self, owner_id: str, *, device: str | None = None
    ) -> dict[str, int]:
        owner = owner_id.strip()
        device_id = normalize_device_id(device) if device else None

        def operation() -> dict[str, int]:
            if device_id:
                rows = (
                    self._connection()
                    .execute(
                        """
                    SELECT task_type, COUNT(*) AS count FROM pending_tasks
                    WHERE user_id = ? AND device_id = ? GROUP BY task_type
                    """,
                        (owner, device_id),
                    )
                    .fetchall()
                )
            else:
                rows = (
                    self._connection()
                    .execute(
                        """
                    SELECT task_type, COUNT(*) AS count FROM pending_tasks
                    WHERE user_id = ? GROUP BY task_type
                    """,
                        (owner,),
                    )
                    .fetchall()
                )
            return {str(row["task_type"]): int(row["count"]) for row in rows}

        return await self._run(operation)

    async def clear_pending(self, owner_id: str, *, device: str | None = None) -> int:
        owner = owner_id.strip()
        device_id = normalize_device_id(device) if device else None

        def operation() -> int:
            db = self._connection()
            with db:
                if device_id:
                    cursor = db.execute(
                        """
                        DELETE FROM pending_tasks
                        WHERE user_id = ? AND device_id = ? AND dispatched_at IS NULL
                        """,
                        (owner, device_id),
                    )
                else:
                    cursor = db.execute(
                        "DELETE FROM pending_tasks WHERE user_id = ? AND dispatched_at IS NULL",
                        (owner,),
                    )
            return cursor.rowcount

        return await self._run(operation)

    async def abandon_dispatched_tasks(self, owner_id: str, *, device: str | None = None) -> int:
        owner = owner_id.strip()
        device_id = normalize_device_id(device) if device else None

        def operation() -> int:
            db = self._connection()
            db.execute("BEGIN IMMEDIATE")
            try:
                if device_id:
                    cursor = db.execute(
                        """
                        DELETE FROM pending_tasks
                        WHERE user_id = ? AND device_id = ? AND dispatched_at IS NOT NULL
                        """,
                        (owner, device_id),
                    )
                else:
                    cursor = db.execute(
                        """
                        DELETE FROM pending_tasks
                        WHERE user_id = ? AND dispatched_at IS NOT NULL
                        """,
                        (owner,),
                    )
                db.commit()
                return cursor.rowcount
            except Exception:
                db.rollback()
                raise

        return await self._run(operation)

    @staticmethod
    def format_device_line(record: DeviceRecord, *, active: bool) -> str:
        marker = "（当前）" if active else ""
        identifier = record.device[:8] + "…" if len(record.device) > 12 else record.device
        label = f"{record.alias} [{identifier}]" if record.alias else identifier
        return f"- {label}{marker}"
