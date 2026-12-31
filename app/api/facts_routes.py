from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from pydantic import StrictBool
from sqlalchemy.orm import Session

from app.api.maintainer import Maintainer
from app.auth import Principal, require_scope
from app.db import get_session
from app.platform import facts

router = APIRouter(prefix="/api/v1/facts", tags=["facts"])
DB = Annotated[Session, Depends(get_session)]
Reader = Annotated[Principal, Depends(require_scope("knowledge:read"))]
Writer = Annotated[Principal, Depends(require_scope("proposals:write"))]


class Review(facts.Input):
    approve: StrictBool


@router.get("/knowledge")
def knowledge(
    db: DB,
    p: Reader,
    op_slug: str = Query("", max_length=96),
    q: str = Query("", max_length=500),
    category: str = "",
    status: Literal["published", "pending"] = "published",
    applicability: facts.KnowledgeView = "current",
    problem_version_id: facts.Version | None = None,
):
    return facts.knowledge(
        db, p, op_slug, q, category, status, applicability, problem_version_id
    )


@router.post("/knowledge", status_code=201)
def propose(body: facts.Knowledge, db: DB, p: Writer):
    item = facts.propose(db, p, body)
    db.commit()
    return item


@router.post("/knowledge/{item_id}/review")
def review(item_id: UUID, body: Review, db: DB, p: Maintainer):
    result = facts.review(db, p, item_id, body.approve)
    db.commit()
    return result


@router.get("/probes")
def probes(
    db: DB,
    p: Reader,
    op_slug: str = Query("", max_length=96),
    evaluation_round_id: facts.Version | None = None,
    problem_version_id: facts.Version | None = None,
):
    return facts.probes(db, p, op_slug, evaluation_round_id, problem_version_id)


@router.post("/probes", status_code=201)
def reserve(body: facts.Reservation, db: DB, p: Writer):
    result = facts.reserve(db, p, body)
    db.commit()
    return result


@router.post("/probes/{item_id}/result")
def complete(item_id: UUID, body: facts.Result, db: DB, p: Writer):
    result = facts.complete(db, p, item_id, body)
    db.commit()
    return result
