from __future__ import annotations

import json

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import ValidationError

from app.config import get_settings
from app.deps import get_current_subject, require_sandbox
from app.schemas.common import ApiEnvelope, ok
from app.schemas.state import ImportStateRequest, ImportStateResponse, SessionState
from app.services.state import state_service

router = APIRouter(prefix="/sandbox/{sandbox_id}", tags=["state"])


def _format_pydantic_error(exc: ValidationError) -> str:
    issues: list[str] = []
    for error in exc.errors():
        loc = ".".join(str(part) for part in error.get("loc", []))
        label = loc or "request"
        issues.append(f"{label}: {error.get('msg', 'invalid value')}")
    return "; ".join(issues) or "request validation failed"


async def _read_bounded_body(request: Request, max_bytes: int) -> bytes:
    content_length = request.headers.get("content-length")
    if content_length is not None:
        try:
            declared = int(content_length)
        except ValueError:
            declared = -1
        if declared > max_bytes:
            raise HTTPException(
                status_code=413,
                detail=f"state payload exceeds maximum size of {max_bytes} bytes",
            )

    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(
                status_code=413,
                detail=f"state payload exceeds maximum size of {max_bytes} bytes",
            )
        chunks.append(chunk)
    return b"".join(chunks)


@router.get("/state", response_model=ApiEnvelope[SessionState])
async def export_state(
    include_local_storage: bool = Query(default=True),
    subject: str = Depends(get_current_subject),
    sandbox=Depends(require_sandbox),
) -> ApiEnvelope[SessionState]:
    del subject
    return ok(await state_service.export_state(sandbox, include_local_storage=include_local_storage))


@router.post("/state", response_model=ApiEnvelope[ImportStateResponse])
async def import_state(
    request: Request,
    subject: str = Depends(get_current_subject),
    sandbox=Depends(require_sandbox),
) -> ApiEnvelope[ImportStateResponse]:
    del subject
    settings = get_settings()
    raw_body = await _read_bounded_body(request, settings.state_max_bytes)
    try:
        parsed = json.loads(raw_body)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=422, detail="invalid JSON body") from exc

    try:
        payload = ImportStateRequest.model_validate(parsed)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=_format_pydantic_error(exc)) from exc

    return ok(await state_service.import_state(sandbox, payload))
