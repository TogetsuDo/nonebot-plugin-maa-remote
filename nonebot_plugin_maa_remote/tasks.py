from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

DEVICE_HEX32 = re.compile(r"^[0-9a-f]{32}$")
DEVICE_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


@dataclass(frozen=True, slots=True)
class MaaTaskSpec:
    task_type: str
    params: str | None = None


LINK_START_SUBTYPES = frozenset(
    {
        "LinkStart-Base",
        "LinkStart-WakeUp",
        "LinkStart-Combat",
        "LinkStart-Recruiting",
        "LinkStart-Mall",
        "LinkStart-Mission",
        "LinkStart-AutoRoguelike",
        "LinkStart-Reclamation",
    }
)
SETTINGS_TYPES = frozenset({"Settings-ConnectAddress", "Settings-Stage1"})
LEGACY_TYPE_ALIASES = {
    "LinkStart-Reclamation": "Toolbox-Reclamation",
    "Settings-ConnectionAddress": "Settings-ConnectAddress",
}
TOOLBOX_TYPES = frozenset({"Toolbox-GachaOnce", "Toolbox-GachaTenTimes", "Toolbox-Reclamation"})
IMMEDIATE_TYPES = frozenset({"CaptureImageNow", "StopTask", "HeartBeat"})
ALLOWED_REMOTE_TASK_TYPES = (
    frozenset({"LinkStart", "CaptureImage"})
    | LINK_START_SUBTYPES
    | SETTINGS_TYPES
    | TOOLBOX_TYPES
    | IMMEDIATE_TYPES
    | frozenset(LEGACY_TYPE_ALIASES)
)
TASK_TYPES_WITHOUT_AUTO_SCREENSHOT = IMMEDIATE_TYPES | frozenset({"CaptureImage"}) | SETTINGS_TYPES
STAGE_SETTING_MAX = 4

CONTROL_TASKS = {
    "farm": MaaTaskSpec("LinkStart"),
    "wake": MaaTaskSpec("LinkStart-WakeUp"),
    "combat": MaaTaskSpec("LinkStart"),
    "recruit": MaaTaskSpec("LinkStart-Recruiting"),
    "base": MaaTaskSpec("LinkStart-Base"),
    "mall": MaaTaskSpec("LinkStart-Mall"),
    "rewards": MaaTaskSpec("LinkStart-Mission"),
    "roguelike": MaaTaskSpec("LinkStart-AutoRoguelike"),
    "reclamation": MaaTaskSpec("Toolbox-Reclamation"),
    "screenshot": MaaTaskSpec("CaptureImage"),
    "screenshot-now": MaaTaskSpec("CaptureImageNow"),
    "stop": MaaTaskSpec("StopTask"),
    "heartbeat": MaaTaskSpec("HeartBeat"),
    "gacha-once": MaaTaskSpec("Toolbox-GachaOnce"),
    "gacha-ten": MaaTaskSpec("Toolbox-GachaTenTimes"),
}


def normalize_device_id(raw: str) -> str | None:
    text = (raw or "").strip().lower()
    compact = text.replace("-", "")
    if DEVICE_HEX32.fullmatch(compact) and ("-" not in text or DEVICE_UUID.fullmatch(text)):
        return compact
    return None


def canonical_remote_task_type(raw: str) -> str | None:
    raw_type = (raw or "").strip().casefold()
    types = {task_type.casefold(): task_type for task_type in ALLOWED_REMOTE_TASK_TYPES}
    task_type = types.get(raw_type)
    return LEGACY_TYPE_ALIASES.get(task_type, task_type) if task_type else None


def parse_raw_task(text: str) -> tuple[MaaTaskSpec | None, str | None]:
    parts = (text or "").strip().split(maxsplit=1)
    if not parts:
        return None, "用法：/maa task <type> [params]"

    raw_type = parts[0]
    task_type = canonical_remote_task_type(raw_type)
    if task_type is None:
        return None, f"不支持的 MAA task type：{raw_type}"

    params = parts[1].strip() if len(parts) > 1 else None
    if task_type in SETTINGS_TYPES:
        if not params:
            return None, f"{task_type} 需要 params。"
        return MaaTaskSpec(task_type, params), None
    if params:
        return None, f"{task_type} 不接受 params。"
    return MaaTaskSpec(task_type), None


def parse_stage_values(raw: str) -> list[str] | None:
    values = [part for part in re.split(r"[,，\s]+", (raw or "").strip()) if part]
    stages = ["" if part in {"-", "—", "空"} else part for part in values[:STAGE_SETTING_MAX]]
    return stages if stages and any(stages) else None


def build_stage_spec(stages: list[str]) -> MaaTaskSpec | None:
    primary = next((stage for stage in stages if stage), None)
    return MaaTaskSpec("Settings-Stage1", primary) if primary else None


def expand_combat_specs(
    specs: list[MaaTaskSpec],
    *,
    stage_plan: list[str],
    combat_auto_prepare: bool,
    command: str = "",
) -> list[MaaTaskSpec]:
    is_combat = (command or "").casefold() == "combat" or any(
        spec.task_type == "LinkStart-Combat" for spec in specs
    )
    if (
        not combat_auto_prepare
        or not is_combat
        or any(spec.task_type == "Settings-Stage1" for spec in specs)
    ):
        return specs
    stage_spec = build_stage_spec(stage_plan)
    return [stage_spec, *specs] if stage_spec else specs


def should_attach_screenshot(specs: list[MaaTaskSpec], enabled: bool) -> bool:
    return bool(enabled and specs and specs[-1].task_type not in TASK_TYPES_WITHOUT_AUTO_SCREENSHOT)


def build_task_payload(task_id: str, spec: MaaTaskSpec) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": task_id,
        "type": canonical_remote_task_type(spec.task_type) or spec.task_type,
    }
    if spec.params is not None:
        payload["params"] = spec.params
    return payload
