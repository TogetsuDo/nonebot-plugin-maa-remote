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
