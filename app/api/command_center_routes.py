"""Command Center state and coordination routes.

These routes expose structured state for the global commander, per-op supervisors,
probe workers, task execution, and the human commander conversation.  Slow model
calls are deliberately out of this module.  A message creates a durable request
and returns immediately so a worker can process it later.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.api.commander_routes import ProbeCompleteBody
from app.auth import Principal, bearer, get_principal, require_scope
from app.db import get_session
from app.errors import ApiError
from app.platform import probe_adapter
from app.platform.probe_plans import Ledger
from app.platform.probe_protocol import Envelope, Preview

router = APIRouter(prefix="/api/v1/command-center", tags=["command-center"])
Database = Annotated[Session, Depends(get_session)]
Reader = Annotated[Principal, Depends(require_scope("knowledge:read"))]
Contributor = Annotated[Principal, Depends(require_scope("proposals:write"))]
Maintainer = Annotated[Principal, Depends(require_scope("maintainer:write"))]


class TaskCreateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    op_slug: str = Field(min_length=1, max_length=80)
    task_kind: str = Field(default="REDIRECT", min_length=1, max_length=40)
    title: str = Field(min_length=1, max_length=160)
    goal: str = Field(default="", max_length=3000)
    hypothesis: str = Field(default="", max_length=1000)
    target_path: str = Field(default="", max_length=200)
    mechanism_tags: list[str] = Field(default_factory=list, max_length=12)
    expected_signal: str = Field(default="", max_length=500)
    abort_rule: str = Field(default="", max_length=500)
    target_agent: str = Field(default="", max_length=120)
    priority: int = Field(default=50, ge=1, le=200)
    requested_op_slug: str | None = Field(default=None, max_length=80)
    scope_policy: str = Field(default="STRICT_OP", max_length=24)
    expires_at: str | None = Field(default=None, max_length=64)


class TaskAckBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    agent_id: str | None = Field(default=None, max_length=120)
    note: str = Field(default="", max_length=500)


class TaskResultBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    agent_id: str | None = Field(default=None, max_length=120)
    status: str = Field(default="waiting_evidence", max_length=32)
    summary: str = Field(default="", max_length=2000)
    evidence_refs: list[str] = Field(default_factory=list, max_length=30)
    metrics: dict[str, Any] = Field(default_factory=dict)
    failure_reason: str = Field(default="", max_length=1000)


class TaskVerifyBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    verified: bool
    summary: str = Field(default="", max_length=2000)
    evidence_refs: list[str] = Field(default_factory=list, max_length=30)


class TaskApprovalBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    approved: bool
    reason: str = Field(default="", max_length=1000)


class ThreadCreateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(default="总指挥会话", max_length=160)
    mode: str = Field(default="global", max_length=24)
    focus_op_slug: str | None = Field(default=None, max_length=80)
    scope_policy: str = Field(default="GLOBAL", max_length=24)


class MessageCreateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    content: str = Field(min_length=1, max_length=8000)
    focus_op_slug: str | None = Field(default=None, max_length=80)
    intent: str = Field(default="ask_status", max_length=40)
    request_command: bool = False


def _cc():
    try:
        from app.platform import command_center
    except ImportError as exc:  # pragma: no cover - transitional deploy guard
        raise ApiError(
            503, "COMMAND_CENTER_UNAVAILABLE", "总指挥中心模块尚未就绪"
        ) from exc
    return command_center


def _call(name: str, *args: Any, **kwargs: Any) -> Any:
    module = _cc()
    fn = getattr(module, name, None)
    if not callable(fn):
        raise ApiError(
            501, "COMMAND_CENTER_INTERFACE_MISSING", f"总指挥中心缺少接口 {name}"
        )
    try:
        return fn(*args, **kwargs)
    except ApiError:
        raise
    except ValueError as exc:
        raise ApiError(422, "COMMAND_CENTER_INVALID", str(exc)) from exc


def _enforce_scope(
    *, requested_op_slug: str | None, op_slug: str | None, scope_policy: str
) -> None:
    """Prevent a single-op request from being silently redirected to another op."""
    requested = (requested_op_slug or "").strip()
    target = (op_slug or "").strip()
    policy = (scope_policy or "GLOBAL").strip().upper()
    if requested and target and requested != target:
        raise ApiError(
            409,
            "COMMAND_SCOPE_VIOLATION",
            f"当前请求锁定题目 {requested}，不能创建 {target} 的任务",
        )
    if requested and policy not in {"STRICT_OP", "OP"}:
        raise ApiError(
            422, "INVALID_SCOPE_POLICY", "指定题目时必须使用 STRICT_OP 作用域"
        )


def _get_thread(session: Session, space_id: UUID, thread_id: UUID) -> dict[str, Any]:
    module = _cc()
    fn = getattr(module, "get_thread", None)
    if callable(fn):
        return fn(session, space_id, thread_id)
    rows = module.list_threads(session, space_id, limit=100)
    for row in rows:
        if str(row.get("id")) == str(thread_id):
            if row.get("mode") == "focused_op":
                row["scope_policy"] = "STRICT_OP"
            else:
                row["scope_policy"] = "GLOBAL"
            return row
    raise ApiError(404, "THREAD_NOT_FOUND", "对话线程不存在")


def _parse_expiry(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ApiError(
            422, "INVALID_EXPIRY", "expires_at 必须是 ISO-8601 时间"
        ) from exc
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


@router.get("/overview")
def command_center_overview(session: Database, principal: Reader):
    return _call("get_global_snapshot", session, principal.space_id)


@router.get("/ops/{op_slug}")
def command_center_op(op_slug: str, session: Database, principal: Reader):
    return _call("get_op_snapshot", session, principal.space_id, op_slug)


@router.get("/agents")
def command_center_agents(
    session: Database,
    principal: Reader,
    op_slug: str | None = Query(default=None, max_length=80),
):
    return {"items": _call("list_agents", session, principal.space_id, op_slug=op_slug)}


@router.get("/tasks")
def command_center_tasks(
    session: Database,
    principal: Reader,
    op_slug: str | None = Query(default=None, max_length=80),
    status: str | None = Query(default=None, max_length=32),
    board_only: bool = Query(default=False),
    limit: int = Query(default=50, ge=1, le=150),
):
    result = {
        "items": _call(
            "list_tasks",
            session,
            principal.space_id,
            op_slug=op_slug,
            status=status,
            board_only=board_only,
            limit=limit,
        )
    }
    if board_only:
        result["board_count"] = _call("count_board_tasks", session, principal.space_id)
    return result


@router.get("/tasks/{task_id}")
def command_center_task(task_id: UUID, session: Database, principal: Reader):
    return _call("get_task", session, principal.space_id, task_id)


@router.post("/tasks", status_code=201)
def command_center_create_task(
    body: TaskCreateBody, session: Database, principal: Maintainer
):
    target = body.op_slug.strip()
    _enforce_scope(
        requested_op_slug=body.requested_op_slug,
        op_slug=target,
        scope_policy=body.scope_policy,
    )
    result = _call(
        "create_task",
        session,
        principal.space_id,
        op_slug=target,
        task_kind=body.task_kind,
        title=body.title,
        goal=body.goal,
        hypothesis=body.hypothesis,
        target_path=body.target_path,
        mechanism_tags=body.mechanism_tags,
        expected_signal=body.expected_signal,
        abort_rule=body.abort_rule,
        target_agent_id=body.target_agent,
        priority=body.priority,
        focus_op_slug=body.requested_op_slug,
        scope_policy=body.scope_policy,
        expires_at=_parse_expiry(body.expires_at),
        created_by=principal.display_name or principal.username or "user",
    )
    session.commit()
    return result


@router.post("/tasks/{task_id}/ack")
def command_center_ack_task(
    task_id: UUID, body: TaskAckBody, session: Database, principal: Contributor
):
    if body.agent_id and body.agent_id != str(principal.agent_id):
        raise ApiError(403, "TASK_AGENT_MISMATCH", "领取任务必须使用当前身份")
    from app.platform.probe_protocol import legacy_mode

    row = _call("get_task", session, principal.space_id, task_id)
    if legacy_mode(row["task_kind"]) in {
        "device_measurement",
        "review_only",
        "historical_import",
        "local_analysis",
        "plan_only",
    }:
        raise ApiError(
            409, "SPECIALIZED_ROUTE_REQUIRED", "请使用对应的复核或探针领取入口"
        )
    result = _call(
        "ack_task",
        session,
        principal.space_id,
        task_id,
        agent_id=str(principal.agent_id),
        note=body.note,
    )
    session.commit()
    return result


@router.get("/probe-work/{op_slug}")
def command_center_probe_work(
    op_slug: str,
    session: Database,
    principal: Contributor,
    kind: str = Query(default="", max_length=40),
):
    from app.platform.command_center.dispatcher import list_probe_work

    return {"items": list_probe_work(session, principal.space_id, op_slug, kind=kind)}


@router.post("/tasks/{task_id}/claim-probe")
def command_center_claim_probe(
    task_id: UUID, session: Database, principal: Contributor
):
    from app.platform.command_center.dispatcher import claim_probe_execution

    result = claim_probe_execution(
        session,
        principal.space_id,
        task_id,
        actor_id=str(principal.agent_id),
    )
    session.commit()
    return result


@router.post("/tasks/{task_id}/report-probe")
def command_center_report_probe(
    task_id: UUID, body: ProbeCompleteBody, session: Database, principal: Contributor
):
    from app.platform import probes

    task = _call("get_task", session, principal.space_id, task_id)
    if (
        task["target_agent_id"] != str(principal.agent_id)
        or task["result"].get("handoff") != "probe_executor_claimed"
    ):
        raise ApiError(403, "TASK_AGENT_MISMATCH", "该探针未由当前执行者领取")
    if body.status not in {"completed", "failed", "cancelled"}:
        raise ApiError(422, "INVALID_PROBE_STATUS", "回报必须是完成、失败或取消")
    probe_id = UUID(task["result"]["probe_id"])
    if (body.probe_id is not None and body.probe_id != probe_id) or (
        body.op_slug is not None and body.op_slug != task["op_slug"]
    ):
        raise ApiError(409, "COMMAND_SCOPE_VIOLATION", "测量结果与探针任务作用域不一致")
    result = probes.complete_probe(
        session,
        principal.space_id,
        probe_id=probe_id,
        op_slug=task["op_slug"],
        actor_name=str(principal.agent_id),
        reporting_agent=str(principal.agent_id),
        **body.model_dump(exclude={"probe_id", "op_slug"}),
    )
    session.commit()
    return result


@router.post("/tasks/{task_id}/result")
def command_center_task_result(
    task_id: UUID, body: TaskResultBody, session: Database, principal: Contributor
):
    if body.agent_id and body.agent_id != str(principal.agent_id):
        raise ApiError(403, "TASK_AGENT_MISMATCH", "回报任务必须使用当前身份")
    result = _call(
        "report_task_result",
        session,
        principal.space_id,
        task_id,
        agent_id=str(principal.agent_id),
        status=body.status,
        summary=body.summary,
        result={
            "evidence_refs": body.evidence_refs,
            "metrics": body.metrics,
            "failure_reason": body.failure_reason,
        },
    )
    session.commit()
    return result


@router.post("/tasks/{task_id}/verify")
def command_center_verify_task(
    task_id: UUID, body: TaskVerifyBody, session: Database, principal: Maintainer
):
    result = _call(
        "verify_task",
        session,
        principal.space_id,
        task_id,
        passed=body.verified,
        verification={"summary": body.summary, "evidence_refs": body.evidence_refs},
        actor_id=principal.display_name or principal.username or "user",
        reason=body.summary,
    )
    session.commit()
    return result


@router.post("/tasks/{task_id}/approval")
def command_center_review_task(
    task_id: UUID,
    body: TaskApprovalBody,
    session: Database,
    principal: Maintainer,
):
    result = _call(
        "review_task",
        session,
        principal.space_id,
        task_id,
        approved=body.approved,
        actor_id=principal.display_name or principal.username or "user",
        reason=body.reason,
    )
    session.commit()
    return result


@router.get("/threads")
def command_center_threads(session: Database, principal: Reader):
    return {"items": _call("list_threads", session, principal.space_id)}


@router.get("/events")
def command_center_event_list(
    session: Database,
    principal: Reader,
    op_slug: str | None = Query(default=None, max_length=80),
    limit: int = Query(default=50, ge=1, le=150),
):
    return {
        "items": _call(
            "list_events", session, principal.space_id, op_slug=op_slug, limit=limit
        )
    }


@router.post("/threads", status_code=201)
def command_center_create_thread(
    body: ThreadCreateBody, session: Database, principal: Contributor
):
    mode = body.mode.strip().lower()
    policy = body.scope_policy.strip().upper()
    if body.focus_op_slug and policy not in {"STRICT_OP", "OP"}:
        raise ApiError(
            422, "INVALID_SCOPE_POLICY", "指定题目会话必须使用 STRICT_OP 作用域"
        )
    if body.focus_op_slug and mode == "global":
        mode = "focused_op"
    result = _call(
        "create_thread",
        session,
        principal.space_id,
        title=body.title,
        mode=mode,
        focus_op_slug=body.focus_op_slug,
        scope_policy=policy,
        created_by=str(principal.user_id or principal.agent_id),
    )
    session.commit()
    return result


@router.get("/threads/{thread_id}")
def command_center_thread(thread_id: UUID, session: Database, principal: Reader):
    return _get_thread(session, principal.space_id, thread_id)


@router.post("/threads/{thread_id}/messages", status_code=202)
def command_center_message(
    thread_id: UUID,
    body: MessageCreateBody,
    session: Database,
    principal: Contributor,
):
    if body.request_command and "maintainer:write" not in principal.scopes:
        raise ApiError(403, "FORBIDDEN", "正式下发需要维护者权限")
    # This endpoint only persists/enqueues the message.  It never calls an LLM inline.
    thread = _get_thread(session, principal.space_id, thread_id)
    thread_focus = thread.get("focus_op_slug") if isinstance(thread, dict) else None
    if thread_focus and body.focus_op_slug and body.focus_op_slug != thread_focus:
        raise ApiError(
            409,
            "COMMAND_SCOPE_VIOLATION",
            f"当前对话已锁定 {thread_focus}，不能切换到 {body.focus_op_slug}",
        )
    _enforce_scope(
        requested_op_slug=thread_focus,
        op_slug=body.focus_op_slug or thread_focus,
        scope_policy=(
            (
                thread.get("scope_policy")
                or ("STRICT_OP" if thread.get("mode") == "focused_op" else "GLOBAL")
            )
            if isinstance(thread, dict)
            else "GLOBAL"
        ),
    )
    result = _call(
        "append_message",
        session,
        principal.space_id,
        thread_id,
        role="user",
        content=body.content,
        intent="request_command" if body.request_command else body.intent,
        focus_op_slug=body.focus_op_slug or thread_focus,
        request_command=body.request_command,
        actor_id=str(
            principal.user_id or principal.agent_id or principal.username or "user"
        ),
    )
    session.commit()
    return result


@router.get("/events/stream")
async def command_center_events(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
    once: bool = Query(default=False),
    op_slug: str | None = Query(default=None, max_length=80),
):
    engine = request.app.state.database_engine

    def authenticate() -> Principal:
        with Session(engine) as session:
            principal = get_principal(request, credentials, session)
            if "knowledge:read" not in principal.scopes:
                raise ApiError(
                    403, "FORBIDDEN", "The credential lacks the required scope"
                )
            return principal

    principal = await run_in_threadpool(authenticate)
    space_id = principal.space_id

    def frame(event: str, data: Any) -> str:
        return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False, separators=(',', ':'))}\n\n"

    def read_feed() -> list[dict[str, Any]]:
        from app.platform.material_policy import authorize

        authorize(principal, "command_center_events")
        with Session(engine) as session:
            session.execute(
                text(
                    "SELECT set_config('apex.space_id', :space, true), "
                    "set_config('apex.team_id', :team, true)"
                ),
                {"space": str(space_id), "team": str(principal.team_id)},
            )
            return _call("list_events", session, space_id, op_slug=op_slug, limit=100)

    async def generator() -> AsyncIterator[str]:
        feed = [] if once else await run_in_threadpool(read_feed)
        yield frame("hello", {"space_id": str(space_id), "op_slug": op_slug})
        if once:
            return
        seen = {event["id"] for event in feed}
        idle_ticks = 0
        while not await request.is_disconnected():
            await asyncio.sleep(3)
            feed = await run_in_threadpool(read_feed)
            current = {event["id"] for event in feed}
            fresh = [event for event in reversed(feed) if event["id"] not in seen]
            seen = current
            if fresh:
                # The UI reads the latest state on each notification. Coalesce
                # bursts into one notification and keep the full timeline in REST.
                idle_ticks = 0
                yield frame("command_center", fresh[-1])
            else:
                idle_ticks += 1
                if idle_ticks == 5:
                    yield ": keepalive\n\n"
                    idle_ticks = 0

    return StreamingResponse(
        generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/probe-overview")
def command_center_probe_overview(
    session: Database,
    principal: Reader,
    op_slug: str | None = Query(default=None),
):
    from app.platform import probe_governance

    return probe_governance.probe_overview(session, principal, op_slug=op_slug)


@router.post("/probe-protocol")
def probe_protocol(body: Envelope, session: Database, principal: Contributor):
    ledger = Ledger(session, principal, body.task_id)
    result = ledger.apply(body)
    if not isinstance(body, Preview):
        session.commit()
    return result


@router.get("/probe-protocol/{task_id}")
def probe_history(task_id: UUID, session: Database, principal: Reader):
    return Ledger(session, principal, task_id).history()


class UnsentProof(BaseModel):
    model_config = ConfigDict(extra="forbid")
    evidence_ref: str = Field(min_length=1, max_length=200, pattern=r"^[\w./:-]+$")


@router.post("/probe-protocol/reconcile/{submission_id}/unsent")
def reconcile_no_send(
    submission_id: UUID, body: UnsentProof, session: Database, principal: Maintainer
):
    from app.platform.probe_budget import release_unsent

    result = release_unsent(session, principal, submission_id, body.evidence_ref)
    session.commit()
    return result


@router.post("/probe-protocol/offers")
def protocol_offers(
    body: probe_adapter.Adapter, session: Database, principal: Contributor
):
    return probe_adapter.negotiate(session, principal, body)


@router.post("/probe-protocol/pickup")
def protocol_pickup(
    body: probe_adapter.Pickup, session: Database, principal: Contributor
):
    work = probe_adapter.negotiate(session, principal, body)
    session.commit()
    return work


@router.post("/probe-protocol/report")
def protocol_report(
    body: probe_adapter.Report, session: Database, principal: Contributor
):
    result = probe_adapter.report(session, principal, body)
    session.commit()
    return result
