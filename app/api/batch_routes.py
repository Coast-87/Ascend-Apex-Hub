"""Captain-managed, append-only competition stages."""

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.maintainer import Maintainer
from app.auth import Principal, require_scope
from app.db import get_session
from app.errors import ApiError
from app.platform import batches, facts
from app.platform.fact_models import FirstBatchHistory

router = APIRouter(prefix="/api/v1/batches", tags=["batches"])
Database = Annotated[Session, Depends(get_session)]
Reader = Annotated[Principal, Depends(require_scope("knowledge:read"))]


@router.get("")
def catalog(db: Database, p: Reader):
    return {
        "items": batches.list_batches(db, p),
        "default_batch_id": facts.default_batch_id(db, p),
    }


@router.post("", status_code=201)
def create(body: batches.Create, db: Database, p: Maintainer, request: Request):
    batches.from_request(db, p, request, "create")
    result = batches.create(db, p, body)
    db.commit()
    return result


def _change(db, p, request, batch_id, body, op_slug=None):
    if request.headers.get("X-Apex-Batch", batch_id) != batch_id:
        raise ApiError(409, "BATCH_CHANGED", "路径与已选批次不一致，请刷新")
    result = batches.change(
        db, p, batch_id, request.headers.get("X-Apex-Revision"), body, op_slug
    )
    db.commit()
    return result


@router.post("/{batch_id}/rounds", status_code=201)
def advance(
    batch_id: batches.BatchId,
    body: batches.Advance,
    request: Request,
    db: Database,
    p: Maintainer,
):
    return _change(db, p, request, batch_id, body)


@router.post("/{batch_id}/ops/{op_slug}/versions", status_code=201)
def new_version(
    batch_id: batches.BatchId,
    op_slug: facts.Slug,
    body: batches.Version,
    request: Request,
    db: Database,
    p: Maintainer,
):
    return _change(db, p, request, batch_id, body, op_slug)


@router.get("/b1/history")
def history(
    db: Database,
    p: Reader,
    request: Request,
    op_slug: facts.Slug | None = None,
    kind: Literal["operator", "submission", "probe"] | None = None,
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
):
    if request.headers.get("X-Apex-Batch", "b1") != "b1":
        raise ApiError(409, "BATCH_CHANGED", "请切换到第一批查看旧平台记录")
    query = select(FirstBatchHistory).filter_by(**facts.scope(p))
    if kind:
        query = query.filter_by(kind=kind)
    if op_slug:
        query = query.filter_by(op_slug=op_slug)
    items = db.scalars(
        query.order_by(FirstBatchHistory.created_at.desc(), FirstBatchHistory.id)
        .offset(offset)
        .limit(limit)
    )
    return {
        "items": [
            dict(
                kind=item.kind,
                op_slug=item.op_slug,
                legacy_id=item.legacy_id,
                created_at=item.created_at,
                data=item.data,
            )
            for item in items
        ]
    }
