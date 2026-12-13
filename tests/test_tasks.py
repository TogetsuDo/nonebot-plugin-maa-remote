from __future__ import annotations

import pytest

from nonebot_plugin_maa_remote.tasks import (
    CONTROL_TASKS,
    MaaTaskSpec,
    build_task_payload,
    expand_combat_specs,
    parse_raw_task,
    parse_stage_values,
)


@pytest.mark.parametrize(
    ("command", "task_type"),
    [
        ("farm", "LinkStart"),
        ("wake", "LinkStart-WakeUp"),
        ("combat", "LinkStart"),
        ("recruit", "LinkStart-Recruiting"),
        ("base", "LinkStart-Base"),
        ("mall", "LinkStart-Mall"),
        ("rewards", "LinkStart-Mission"),
        ("roguelike", "LinkStart-AutoRoguelike"),
        ("reclamation", "Toolbox-Reclamation"),
        ("screenshot", "CaptureImage"),
        ("screenshot-now", "CaptureImageNow"),
        ("stop", "StopTask"),
        ("heartbeat", "HeartBeat"),
        ("gacha-once", "Toolbox-GachaOnce"),
        ("gacha-ten", "Toolbox-GachaTenTimes"),
    ],
)
def test_every_control_action_maps_to_a_remote_task(command: str, task_type: str) -> None:
    assert CONTROL_TASKS[command] == MaaTaskSpec(task_type)


def test_legacy_task_names_are_normalized_and_settings_require_params() -> None:
    assert parse_raw_task("LinkStart-Reclamation") == (
        MaaTaskSpec("Toolbox-Reclamation"),
        None,
    )
    assert parse_raw_task("Settings-ConnectionAddress 127.0.0.1:5555") == (
        MaaTaskSpec("Settings-ConnectAddress", "127.0.0.1:5555"),
        None,
    )
    assert parse_raw_task("Settings-Stage1") == (None, "Settings-Stage1 需要 params。")
    assert parse_raw_task("StopTask extra") == (None, "StopTask 不接受 params。")
    assert parse_raw_task("UnknownTask")[0] is None


def test_stage_setting_is_bounded_and_combat_uses_saved_primary_stage() -> None:
    stages = parse_stage_values("1-7，CE-5 - 2-3 3-4 4-5")
    assert stages == ["1-7", "CE-5", "", "2-3"]
    assert expand_combat_specs(
        [MaaTaskSpec("LinkStart")],
        stage_plan=stages,
        combat_auto_prepare=True,
        command="combat",
    ) == [MaaTaskSpec("Settings-Stage1", "1-7"), MaaTaskSpec("LinkStart")]


def test_protocol_payload_contains_canonical_type_and_optional_params() -> None:
    assert build_task_payload("task-1", MaaTaskSpec("Settings-ConnectionAddress", "host")) == {
        "id": "task-1",
        "type": "Settings-ConnectAddress",
        "params": "host",
    }
