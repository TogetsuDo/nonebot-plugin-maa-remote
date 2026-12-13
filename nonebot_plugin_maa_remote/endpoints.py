from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from .config import Config


def normalize_http_path(raw: str) -> str:
    path = (raw or "").strip()
    if not path:
        raise ValueError("MAA route path cannot be empty")
    if not path.startswith("/"):
        path = f"/{path}"
    if "?" in path or "#" in path:
        raise ValueError("MAA route path must not include a query or fragment")
    return path


def normalize_http_url(raw: str) -> str | None:
    value = (raw or "").strip()
    if not value:
        return None
    if "://" not in value:
        parsed = urlsplit(value)
        if parsed.scheme and not (not parsed.netloc and parsed.path.isdecimal()):
            raise ValueError("MAA endpoint URLs must use HTTP or HTTPS")
        value = f"http://{value}"
    parsed = urlsplit(value)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("MAA endpoint URLs must use HTTP or HTTPS")
    return value.rstrip("/")


@dataclass(frozen=True, slots=True)
class MaaHttpEndpoints:
    get_task_url: str
    report_status_url: str
    inferred_base: bool


def resolve_maa_http_endpoints(config: Config, driver: Any) -> MaaHttpEndpoints:
    get_path = normalize_http_path(config.maa_get_task_path)
    report_path = normalize_http_path(config.maa_report_status_path)
    get_override = normalize_http_url(config.maa_get_task_endpoint)
    report_override = normalize_http_url(config.maa_report_status_endpoint)
    if get_override and report_override:
        return MaaHttpEndpoints(get_override, report_override, inferred_base=False)

    base = normalize_http_url(config.maa_public_base_url)
    inferred = base is None
    if base is None:
        host = str(getattr(driver.config, "host", None) or "127.0.0.1")
        if host in {"0.0.0.0", "::"}:
            host = "127.0.0.1"
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        port = getattr(driver.config, "port", None) or 8080
        base = f"http://{host}:{port}"

    return MaaHttpEndpoints(
        get_task_url=get_override or f"{base}{get_path}",
        report_status_url=report_override or f"{base}{report_path}",
        inferred_base=inferred,
    )
