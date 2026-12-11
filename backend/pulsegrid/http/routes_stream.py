"""字节流：间隔树、入箱、预览、入册。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from pulsegrid.http.deps import get_principal
from pulsegrid.pipeline.hexbody import HexSyntax
from pulsegrid.pipeline.ioa_guard import DraftConflict, IoaGuardError
from pulsegrid.security.hmac_session import Principal

router = APIRouter()


class PreviewBody(BaseModel):
    hex_body: str = Field(min_length=2, max_length=20000)
    note: str = Field(default="", max_length=200)


class IngestBody(BaseModel):
    batch_no: str = Field(min_length=1, max_length=40)
    hex_body: str = Field(min_length=2, max_length=20000)
    note: str = Field(default="", max_length=200)
    source_draft_id: int | None = Field(default=None, ge=1)
    revision_target_ioa: int | None = Field(default=None, ge=0, le=16777215)


@router.get("/yard")
def yard(request: Request, principal: Principal = Depends(get_principal)) -> dict:
    del principal
    return request.app.state.yard.to_tree()


@router.get("/inbox")
def inbox(request: Request, principal: Principal = Depends(get_principal)) -> dict:
    del principal
    return {"rows": request.app.state.store.list_inbox()}


@router.post("/preview")
def preview(body: PreviewBody, request: Request, principal: Principal = Depends(get_principal)) -> dict:
    try:
        return request.app.state.pipeline.preview(body.hex_body, body.note, principal.badge)
    except HexSyntax as exc:
        raise HTTPException(status_code=400, detail=exc.message) from exc


@router.post("/ingest")
def ingest(body: IngestBody, request: Request, principal: Principal = Depends(get_principal)) -> dict:
    try:
        return request.app.state.pipeline.ingest(
            badge=principal.badge,
            batch_no=body.batch_no.strip(),
            hex_body=body.hex_body,
            note=body.note,
            source_draft_id=body.source_draft_id,
            revision_target_ioa=body.revision_target_ioa,
        )
    except HexSyntax as exc:
        raise HTTPException(status_code=400, detail=exc.message) from exc
    except DraftConflict as exc:
        raise HTTPException(status_code=409, detail=exc.message) from exc
    except IoaGuardError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
