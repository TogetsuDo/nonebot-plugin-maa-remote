from __future__ import annotations

import json
from typing import TypeVar

from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, ValidationError

from .config import Config
from .endpoints import normalize_http_path
from .http_api import (
    GetTaskRequest,
    GetTaskResponse,
    ReportStatusRequest,
    maa_get_task,
    maa_report_status,
)

RequestModel = TypeVar("RequestModel", bound=BaseModel)


async def parse_limited_json(
    request: Request,
    model: type[RequestModel],
    max_body_bytes: int,
) -> RequestModel:
    content_length = request.headers.get("content-length")
    if content_length is not None:
        try:
            declared_length = int(content_length)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid Content-Length") from exc
        if declared_length < 0:
            raise HTTPException(status_code=400, detail="Invalid Content-Length")
        if declared_length > max_body_bytes:
            raise HTTPException(status_code=413, detail="Request body too large")

    raw_body = bytearray()
    async for chunk in request.stream():
        if len(raw_body) + len(chunk) > max_body_bytes:
            raise HTTPException(status_code=413, detail="Request body too large")
        raw_body.extend(chunk)

    try:
        data = json.loads(raw_body)
        if not isinstance(data, dict):
            raise TypeError("JSON request body must be an object")
        return model(**data)
    except (json.JSONDecodeError, UnicodeDecodeError, TypeError, ValidationError) as exc:
        raise HTTPException(status_code=422, detail="Invalid JSON request body") from exc


def mount_maa_http_routes(app: FastAPI, config: Config) -> None:
    get_path = normalize_http_path(config.maa_get_task_path)
    report_path = normalize_http_path(config.maa_report_status_path)
    if get_path == report_path:
        raise ValueError("MAA getTask and reportStatus routes must be different")

    async def bounded_get_task(request: Request) -> GetTaskResponse:
        body = await parse_limited_json(
            request,
            GetTaskRequest,
            config.maa_get_task_max_body_bytes,
        )
        return await maa_get_task(body)

    async def bounded_report_status(request: Request) -> dict[str, str]:
        body = await parse_limited_json(
            request,
            ReportStatusRequest,
            config.maa_report_max_body_bytes,
        )
        return await maa_report_status(body)

    app.add_api_route(
        get_path,
        bounded_get_task,
        methods=["POST"],
        response_model=GetTaskResponse,
        name="maa_get_task",
        openapi_extra={
            "requestBody": {
                "required": True,
                "content": {"application/json": {"schema": GetTaskRequest.model_json_schema()}},
            }
        },
        responses={413: {"description": "Request body exceeds the configured limit"}},
    )
    app.add_api_route(
        report_path,
        bounded_report_status,
        methods=["POST"],
        name="maa_report_status",
        openapi_extra={
            "requestBody": {
                "required": True,
                "content": {
                    "application/json": {
                        "schema": ReportStatusRequest.model_json_schema(),
                    }
                },
            }
        },
        responses={413: {"description": "Request body exceeds the configured limit"}},
    )
