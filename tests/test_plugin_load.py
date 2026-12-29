from __future__ import annotations

import subprocess
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def test_plugin_loads_with_only_nonebot_and_onebot_v11() -> None:
    script = """
import importlib
import sys
import nonebot

nonebot.init(driver="~fastapi")
plugin = nonebot.load_plugin("nonebot_plugin_maa_remote")
module = importlib.import_module("nonebot_plugin_maa_remote")

assert plugin is not None
assert module.__plugin_meta__.type == "application"
assert module.__plugin_meta__.supported_adapters == {"~onebot.v11"}
assert not any(name == "pallas" or name.startswith("pallas.") for name in sys.modules)
"""
    subprocess.run(
        [sys.executable, "-c", script],
        cwd=PROJECT_ROOT,
        check=True,
        capture_output=True,
        text=True,
    )


def test_fastapi_host_startup_and_routes(tmp_path) -> None:
    script = """
import importlib
import nonebot
from fastapi.testclient import TestClient

nonebot.init(driver="~fastapi", localstore_data_dir="data")
assert nonebot.load_plugin("nonebot_plugin_maa_remote") is not None
plugin = importlib.import_module("nonebot_plugin_maa_remote")
db_path = plugin.store.db_path
assert not db_path.exists()
with TestClient(nonebot.get_app()) as client:
    assert plugin.maa_remote_ready
    assert db_path.is_file()
    assert plugin.report_retry_task is not None
    response = client.post(
        "/maa/getTask", json={"user":"1001", "device":"a" * 32}
    )
    assert response.status_code == 200, response.text
    assert response.json() == {"tasks": []}, response.text
    response = client.post(
        "/maa/reportStatus",
        json={"user":"1001", "device":"a" * 32, "task":"missing", "status":"SUCCESS"},
    )
    assert response.status_code == 200, response.text
assert not plugin.maa_remote_ready
assert plugin.report_retry_task is None
assert plugin.store._db is None
"""
    subprocess.run(
        [sys.executable, "-c", script], cwd=tmp_path, check=True, capture_output=True, text=True
    )


def test_unsupported_hosts_do_not_initialize_remote_control(tmp_path) -> None:
    script = """
import asyncio
import importlib
import sys
import nonebot
from starlette.applications import Starlette

host = sys.argv[1]
nonebot.init(driver="~none" if host == "none" else "~fastapi", localstore_data_dir="data")
driver = nonebot.get_driver()
if host == "starlette":
    driver._server_app = Starlette()
assert nonebot.load_plugin("nonebot_plugin_maa_remote") is not None
plugin = importlib.import_module("nonebot_plugin_maa_remote")
db_path = plugin.store.db_path

async def scenario():
    await driver._lifespan.startup()
    assert not plugin.maa_remote_ready
    assert not db_path.exists()
    assert plugin.report_retry_task is None

    # A registered command must not enqueue work when HTTP routes are unavailable.
    replies = []
    async def finish(message):
        replies.append(message)
    plugin.maa.finish = finish
    await plugin.handle_maa_command(None, None, None)
    assert replies == [plugin.DRIVER_REQUIRED], replies
    await driver._lifespan.shutdown()
    assert not db_path.exists()
    if host == "starlette":
        assert not nonebot.get_app().routes

asyncio.run(scenario())
"""
    for host in ("none", "starlette"):
        path = tmp_path / host
        path.mkdir()
        result = subprocess.run(
            [sys.executable, "-c", script, host],
            cwd=path,
            check=True,
            capture_output=True,
            text=True,
        )
        assert "MAA 远控需要 FastAPI 服务端驱动" in result.stdout
