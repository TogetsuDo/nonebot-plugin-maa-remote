from __future__ import annotations

PRIVATE_ONLY_COMMANDS = frozenset({"bind", "endpoint", "switch", "alias", "abandon", "notify"})


def parse_user_command(text: str) -> tuple[str, str] | None:
    line = (text or "").strip()
    if not line:
        return None
    parts = line.split(maxsplit=1)
    return parts[0].casefold(), parts[1].strip() if len(parts) > 1 else ""
