"""Session-only consultations. Never publish messages to the shared activity stream."""

from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert

from app.api.command_center_routes import Contributor, Database
from app.errors import ApiError
from app.platform.command_center.council import OPEN, snapshot, valid
from app.platform.models import CouncilNotebook as Book
from app.platform.models import CouncilRound as Round
from app.platform.models import CouncilThread as Thread
from app.platform.models import OpConfig

router = APIRouter(prefix="/api/v1/council", tags=["council"])


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Topic(Input):
    op_slug: str = Field(default="", max_length=80)
    bucket_key: str = Field(default="", max_length=80)


class Version(Input):
    evidence: str = Field(min_length=64, max_length=64)
    revision: int = Field(ge=0)


class Question(Version):
    request_id: UUID
    question: str = Field(min_length=1, max_length=4000)
    participants: list[Literal["commander", "supervisor", "probe_analyst"]] = Field(
        min_length=1, max_length=3
    )


class Memory(Version):
    note: str = Field(max_length=500)
    confirmed: Literal[True]


def identity(s: Database, p: Contributor, response: Response, request: Request):
    if p.auth_method != "session" or not p.user_id:
        raise ApiError(403, "LOGIN_REQUIRED", "请用个人账号登录")
    # A session cookie can switch accounts/workspaces in a different browser tab.
    expected = request.headers.get("X-Apex-Council")
    if expected and expected != f"{p.user_id}/{p.space_id}/{p.team_id}":
        raise ApiError(403, "SESSION_CHANGED", "登录身份或战队已变化，请重新加载页面")
    response.headers["Cache-Control"] = "private, no-store"
    s.execute(
        text("SELECT set_config('apex.user_id',:uid,true)"), {"uid": str(p.user_id)}
    )
    return dict(space_id=p.space_id, team_id=p.team_id, user_id=p.user_id)


Owner = Annotated[dict, Depends(identity)]


def missing():
    raise ApiError(404, "THREAD_NOT_FOUND", "会话不存在或已删除")


def locked(s, owner, thread_id):
    t = s.scalar(select(Thread).filter_by(**owner, id=thread_id).with_for_update())
    if not t:
        missing()
    return s.scalar(select(Book).filter_by(**owner, id=t.notebook_id).with_for_update())


def check(s, b, v):
    evidence, _, _ = snapshot(s, b.space_id, b.op_slug, b.bucket_key)
    if not valid(v, b, evidence):
        raise ApiError(409, "STALE_CONTEXT", "证据或记忆有变化，请核对后再试")


@router.get("")
def view(
    s: Database,
    owner: Owner,
    op_slug: str = "",
    bucket_key: str = "",
    thread_id: UUID | None = None,
):
    evidence, facts, buckets = snapshot(s, owner["space_id"], op_slug, bucket_key)
    book = s.scalar(
        select(Book).filter_by(**owner, op_slug=op_slug, bucket_key=bucket_key)
    )
    threads = []
    if book:
        first = (
            select(Round.question)
            .where(Round.thread_id == Thread.id)
            .order_by(Round.created_at, Round.id)
            .limit(1)
            .scalar_subquery()
        )
        threads = [
            dict(id=i, title=(q or "新会话")[:25], created_at=at)
            for i, at, q in s.execute(
                select(Thread.id, Thread.created_at, first)
                .filter_by(**owner, notebook_id=book.id)
                .order_by(Thread.created_at.desc(), Thread.id)
            )
        ]
    current = thread_id or (threads[0]["id"] if threads else None)
    if current and not any(t["id"] == current for t in threads):
        missing()
    rounds = []
    if current:
        rows = s.scalars(
            select(Round)
            .filter_by(**owner, thread_id=current)
            .order_by(Round.created_at.desc(), Round.id.desc())
            .limit(51)
        )
        rounds = [
            dict(
                id=r.id,
                request_id=r.request_id,
                question=r.question,
                participants=r.participants,
                status=r.status,
                created_at=r.created_at,
                revision=r.revision,
                evidence=r.evidence,
                current=valid(r, book, evidence),
                result=r.result,
            )
            for r in rows
        ]
    return dict(
        ops=list(
            s.scalars(
                select(OpConfig.op_slug)
                .filter_by(space_id=owner["space_id"])
                .order_by(OpConfig.op_slug)
            )
        ),
        threads=threads,
        thread_id=current,
        rounds=rounds[:50][::-1],
        truncated=len(rounds) > 50,
        evidence=evidence,
        sources=facts,
        buckets=buckets,
        note=book.note if book else "",
        revision=book.revision if book else 0,
        note_current=bool(book and book.note and book.evidence == evidence),
    )


@router.post("/threads")
def create(body: Topic, s: Database, owner: Owner):
    snapshot(s, owner["space_id"], body.op_slug, body.bucket_key)
    key = owner | body.model_dump()
    s.execute(insert(Book).values(**key).on_conflict_do_nothing())
    t = Thread(**owner, notebook_id=s.scalar(select(Book.id).filter_by(**key)))
    s.add(t)
    s.flush()
    result = dict(thread_id=t.id)
    s.commit()
    return result


@router.post("/threads/{thread_id}/rounds")
def ask(thread_id: UUID, body: Question, s: Database, owner: Owner):
    b = locked(s, owner, thread_id)
    key = dict(**owner, thread_id=thread_id)
    r = s.scalar(select(Round).filter_by(**key, request_id=body.request_id))
    params = body.model_dump()
    params["participants"] = list(dict.fromkeys(body.participants))
    if r:
        if any(getattr(r, k) != v for k, v in params.items()):
            raise ApiError(409, "REQUEST_REUSED", "请使用新的请求编号")
        return dict(id=r.id)
    check(s, b, body)
    if s.scalar(select(Round.id).filter_by(**key).where(Round.status.in_(OPEN))):
        raise ApiError(409, "IN_PROGRESS", "当前会话还有人正在回复")
    r = Round(**key, **params)
    s.add(r)
    s.flush()
    result = dict(id=r.id)
    s.commit()
    return result


@router.put("/threads/{thread_id}/memory")
def remember(thread_id: UUID, body: Memory, s: Database, owner: Owner):
    b = locked(s, owner, thread_id)
    check(s, b, body)
    b.note = body.note
    b.revision += 1
    b.evidence = body.evidence if body.note else ""
    result = dict(revision=b.revision)
    s.commit()
    return result


@router.post("/rounds/{round_id}/cancel")
def cancel(round_id: UUID, s: Database, owner: Owner):
    r = s.scalar(select(Round).filter_by(**owner, id=round_id).with_for_update())
    if not r:
        missing()
    if r.status in OPEN:
        r.status = "cancelled"
    result = dict(status=r.status)
    s.commit()
    return result


@router.delete("/threads/{thread_id}")
def remove(thread_id: UUID, s: Database, owner: Owner):
    t = s.scalar(select(Thread).filter_by(**owner, id=thread_id).with_for_update())
    if not t:
        missing()
    s.delete(t)
    s.commit()
    return dict(deleted=True)


class PromoteCouncilTaskBody(Input):
    op_slug: str | None = Field(default=None, max_length=80)
    task_kind: str | None = Field(default=None, max_length=40)
    title: str | None = Field(default=None, max_length=200)
    hypothesis: str | None = Field(default=None, max_length=600)
    target_path: str | None = Field(default=None, max_length=200)
    mechanism_tags: list[str] | None = None
    expected_signal: str | None = Field(default=None, max_length=500)
    abort_rule: str | None = Field(default=None, max_length=500)
    priority: int = Field(default=80, ge=1, le=200)


@router.post("/rounds/{round_id}/promote-task", status_code=201)
def promote_round_to_task(
    round_id: UUID,
    body: PromoteCouncilTaskBody,
    s: Database,
    owner: Owner,
    p: Contributor,
):
    """Explicitly promote one private council hypothesis card into a public work order.

    Never copies private conversation history into shared tables.
    """
    from app.platform import command_center as cc
    from app.platform.models import CommandCenterTask

    r = s.scalar(select(Round).filter_by(**owner, id=round_id))
    if not r:
        missing()
    card = dict((r.result or {}).get("hypothesis_card") or {})
    sources = dict((r.result or {}).get("sources") or {})
    op_slug = (body.op_slug or card.get("op_slug") or sources.get("op") or "").strip()
    if not op_slug:
        raise ApiError(422, "OP_SLUG_REQUIRED", "转为正式工单必须指定具体算子 op_slug")
    hypothesis = (body.hypothesis or card.get("hypothesis") or "").strip()
    if not hypothesis:
        raise ApiError(422, "HYPOTHESIS_REQUIRED", "请填写明确的单变量假设")
    title = (body.title or card.get("title") or hypothesis[:80]).strip()
    task_kind = (
        (body.task_kind or card.get("task_kind") or "RUN_EXPERIMENT").strip().upper()
    )
    is_maintainer = "maintainer:write" in p.scopes
    from app.platform.probe_protocol import legacy_mode

    mode = legacy_mode(task_kind)
    can_auto_queue = mode == "review_only" or (
        is_maintainer and mode == "implementation"
    )
    actor = p.display_name or p.username or str(p.agent_id)[:8]
    created = cc.create_task(
        s,
        owner["space_id"],
        op_slug=op_slug,
        task_kind=task_kind,
        title=title,
        goal=hypothesis,
        hypothesis=hypothesis,
        target_path=(body.target_path or card.get("target_path") or "").strip(),
        mechanism_tags=body.mechanism_tags
        if body.mechanism_tags is not None
        else list(card.get("mechanism_tags") or []),
        expected_signal=(
            body.expected_signal or card.get("expected_signal") or ""
        ).strip(),
        abort_rule=(body.abort_rule or card.get("abort_rule") or "").strip(),
        priority=body.priority,
        approval_status="approved" if can_auto_queue else "pending",
        status="queued" if can_auto_queue else "proposed",
        created_by=f"council-promote:{actor}"[:120],
        focus_op_slug=op_slug,
        scope_policy="STRICT_OP",
    )
    row = s.get(CommandCenterTask, UUID(created["id"]))
    if row is not None:
        row.source_council_round_id = r.id
    s.commit()
    return {"task": created, "source_council_round_id": str(r.id)}
