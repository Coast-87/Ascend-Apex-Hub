from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Query, Response
from sqlalchemy.orm import Session

from app.auth import Principal, require_scope
from app.db import get_session
from app.publisher.applicability import release_visible
from app.publisher.schemas import (
    FAMILY_FILE_PREFIX,
    MAX_FAMILY_SLUG_LENGTH,
    MAX_SEQUENCE,
    ContextTag,
    FamilyRegistry,
    InvalidationPage,
    ReleaseEntry,
    ReleaseManifest,
    SearchRequest,
    SearchResult,
)
from app.publisher.search import search_entries
from app.publisher.service import (
    PublisherError,
    get_entry,
    get_file,
    get_release,
    list_families,
    list_invalidations,
)

router = APIRouter(prefix="/api/v1", tags=["releases"])
Database = Annotated[Session, Depends(get_session)]
Reader = Annotated[Principal, Depends(require_scope("knowledge:read"))]
ReleaseSequence = Annotated[int, Path(gt=0, le=MAX_SEQUENCE)]


@router.get("/releases/latest", response_model_exclude_unset=True)
def latest_manifest(
    session: Database, principal: Reader, response: Response
) -> ReleaseManifest:
    response.headers["Cache-Control"] = "no-store"
    return get_release(session, principal.space_id)


@router.get("/releases/{seq}/manifest", response_model_exclude_unset=True)
def release_manifest(
    seq: ReleaseSequence, session: Database, principal: Reader, response: Response
) -> ReleaseManifest:
    response.headers["Cache-Control"] = "no-store"
    return get_release(session, principal.space_id, seq)


@router.get("/releases/{seq}/files/{file_id}")
def release_file(
    seq: ReleaseSequence,
    file_id: Annotated[
        str,
        Path(min_length=1, max_length=len(FAMILY_FILE_PREFIX) + MAX_FAMILY_SLUG_LENGTH),
    ],
    session: Database,
    principal: Reader,
) -> Response:
    record = get_file(session, principal.space_id, release_seq=seq, file_id=file_id)
    return Response(
        record.content,
        media_type=record.content_type,
        headers={
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "ETag": f'"{record.sha256}"',
        },
    )


@router.get("/invalidations")
def invalidations(
    session: Database,
    principal: Reader,
    response: Response,
    after_epoch: Annotated[int, Query(ge=0, le=MAX_SEQUENCE)] = 0,
    limit: Annotated[int, Query(ge=1, le=100)] = 100,
) -> InvalidationPage:
    response.headers["Cache-Control"] = "no-store"
    return list_invalidations(
        session, principal.space_id, after_epoch=after_epoch, limit=limit
    )


@router.post("/search")
def search(
    body: SearchRequest, session: Database, principal: Reader, response: Response
) -> SearchResult:
    response.headers["Cache-Control"] = "no-store"
    return search_entries(session, principal, body)


@router.get("/families")
def families(
    release: Annotated[int, Query(gt=0, le=MAX_SEQUENCE)],
    session: Database,
    principal: Reader,
    response: Response,
) -> FamilyRegistry:
    response.headers["Cache-Control"] = "no-store"
    return list_families(session, principal.space_id, release_seq=release)


@router.get("/knowledge/{entry_id}")
def knowledge_entry(
    entry_id: UUID,
    release: Annotated[int, Query(gt=0, le=MAX_SEQUENCE)],
    session: Database,
    principal: Reader,
    response: Response,
    op_slug: ContextTag | None = None,
) -> ReleaseEntry:
    response.headers["Cache-Control"] = "no-store"
    entry = get_entry(session, principal.space_id, entry_id, release_seq=release)
    if not release_visible(entry, principal, operator=op_slug):
        raise PublisherError(404, "NOT_FOUND", "Knowledge entry was not found")
    return entry
