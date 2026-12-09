"""HTTP 요청 본문의 형식과 크기를 검사한다."""

import json
from collections.abc import AsyncIterator
from typing import Any

from fastapi import Request
from starlette.formparsers import MultiPartException, MultiPartParser

from app.core.contracts import validate
from app.core.exceptions import AppError, require

MAX_JSON_BYTES = 2_000_000
MAX_MULTIPART_BYTES = 51_000_000
MAX_FILE_BYTES = 50_000_000


class MultipartLimit(MultiPartException):
    pass


async def bounded_stream(
    request: Request, limit: int, *, multipart: bool = False
) -> AsyncIterator[bytes]:
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            if multipart:
                raise MultipartLimit("request too large")
            raise AppError("FILE_SIZE_LIMIT", 413)
        yield chunk


async def read_request_body(request: Request, operation: dict[str, Any]) -> Any:
    """인증 확인 이후 계약에 맞게 본문을 읽고 검증한다."""
    content = operation.get("requestBody", {}).get("content", {})
    body = {}
    if "application/json" in content:
        limit = min(
            MAX_JSON_BYTES, operation.get("x-request-max-bytes", MAX_JSON_BYTES)
        )
        raw = b"".join([chunk async for chunk in bounded_stream(request, limit)])
        if raw:
            try:
                body = json.loads(raw)
            except ValueError:
                raise AppError("VALIDATION_ERROR", 422) from None
        validate(content["application/json"]["schema"], body)
    elif "application/octet-stream" in content:
        buf = bytearray()
        async for chunk in request.stream():
            buf.extend(chunk)
            require(len(buf) <= MAX_FILE_BYTES, "FILE_SIZE_LIMIT", 413)
        return bytes(buf)
    elif "multipart/form-data" in content:
        template_upload = operation.get("operationId") in {
            "createMyTemplate",
            "createMyTemplateVersion",
        }
        try:
            form = await MultiPartParser(
                request.headers,
                bounded_stream(request, MAX_MULTIPART_BYTES, multipart=True),
                max_files=2 if template_upload else 1,
                max_fields=20,
            ).parse()
        except MultipartLimit:
            raise AppError("FILE_SIZE_LIMIT", 413) from None
        except MultiPartException:
            raise AppError("VALIDATION_ERROR", 400) from None
        try:
            body = dict(form)
            if template_upload:
                require(
                    set(body) == {"metadata", "markdown", "docx"}
                    and all(len(form.getlist(key)) == 1 for key in body)
                    and isinstance(body["metadata"], str)
                    and all(hasattr(body[key], "read") for key in ("markdown", "docx")),
                    "VALIDATION_ERROR",
                    422,
                )
                validate(
                    content["multipart/form-data"]["schema"],
                    {**body, "markdown": "binary", "docx": "binary"},
                )
                for key in ("markdown", "docx"):
                    body[key] = await body[key].read(MAX_FILE_BYTES + 1)
                    require(len(body[key]) <= MAX_FILE_BYTES, "FILE_SIZE_LIMIT", 413)
                return body
            for key in ("seq", "offset_ms", "duration_ms"):
                try:
                    body[key] = int(body[key])
                except ValueError, TypeError, KeyError:
                    raise AppError("VALIDATION_ERROR", 422) from None
            require(hasattr(body.get("file"), "read"), "VALIDATION_ERROR", 422)
            validate(
                content["multipart/form-data"]["schema"],
                {**body, "file": "binary"},
            )
            body["file"] = await body["file"].read(MAX_FILE_BYTES + 1)
            require(len(body["file"]) <= MAX_FILE_BYTES, "FILE_SIZE_LIMIT", 413)
        finally:
            await form.close()
    return body
