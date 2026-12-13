from nonebot import get_plugin_config
from pydantic import BaseModel, Field


class Config(BaseModel, extra="ignore"):
    maa_public_base_url: str = ""
    maa_get_task_endpoint: str = ""
    maa_report_status_endpoint: str = ""
    maa_get_task_path: str = "/maa/getTask"
    maa_report_status_path: str = "/maa/reportStatus"
    maa_get_task_max_body_bytes: int = Field(default=64 * 1024, ge=1)
    maa_report_max_body_bytes: int = Field(default=80 * 1024 * 1024, ge=1)
    maa_attach_screenshot: bool = True
    maa_seen_ttl_seconds: int = Field(default=86400, ge=1)
    maa_combat_auto_prepare: bool = True


plugin_config = get_plugin_config(Config)
