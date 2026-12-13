from __future__ import annotations

import pytest

from nonebot_plugin_maa_remote.commands import (
    PRIVATE_ONLY_COMMANDS,
    parse_user_command,
)


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("bind abc alias", ("bind", "abc alias")),
        ("TASK Settings-Stage1 1-7", ("task", "Settings-Stage1 1-7")),
        ("farm", ("farm", "")),
    ],
)
def test_user_command_parser(line: str, expected: tuple[str, str]) -> None:
    assert parse_user_command(line) == expected


def test_binding_and_device_management_are_private_only() -> None:
    assert PRIVATE_ONLY_COMMANDS == {"bind", "endpoint", "switch", "alias", "abandon", "notify"}
    assert parse_user_command("   ") is None


def test_abandon_command_is_private_only_and_scopes_current_device() -> None:
    assert "abandon" in PRIVATE_ONLY_COMMANDS
    assert parse_user_command("abandon") == ("abandon", "")
    assert parse_user_command("abandon current") == ("abandon", "current")
    assert parse_user_command("abandon all") == ("abandon", "all")


def test_failed_notification_management_is_private_only() -> None:
    assert "notify" in PRIVATE_ONLY_COMMANDS
    assert parse_user_command("notify retry") == ("notify", "retry")
    assert parse_user_command("notify discard") == ("notify", "discard")
