from __future__ import annotations

import pytest
from nonebot import get_driver

from nonebot_plugin_maa_remote.config import Config
from nonebot_plugin_maa_remote.endpoints import (
    normalize_http_path,
    normalize_http_url,
    resolve_maa_http_endpoints,
)


def test_endpoint_paths_and_full_url_overrides() -> None:
    config = Config(
        maa_public_base_url="https://maa.example.test/root/",
        maa_get_task_path="remote/getTask",
        maa_report_status_endpoint="https://maa.example.test/report",
    )
    endpoints = resolve_maa_http_endpoints(config, get_driver())
    assert endpoints.get_task_url == "https://maa.example.test/root/remote/getTask"
    assert endpoints.report_status_url == "https://maa.example.test/report"
    assert not endpoints.inferred_base


def test_endpoint_configuration_rejects_non_http_schemes_and_query_paths() -> None:
    with pytest.raises(ValueError):
        normalize_http_url("javascript:alert(1)")
    with pytest.raises(ValueError):
        normalize_http_path("/maa/getTask?debug=true")
