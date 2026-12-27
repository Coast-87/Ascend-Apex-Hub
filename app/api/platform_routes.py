"""Platform REST and SSE endpoints for workflow, compute pool, judge arbitration, and skills."""

from __future__ import annotations

import asyncio
import base64
import binascii
import inspect
import json
from collections import deque
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import and_, func, or_, select, text, tuple_
from sqlalchemy.orm import Session

from app.api.maintainer import Maintainer
from app.auth import Principal, bearer, get_principal, require_scope, token_digest
from app.db import get_session
from app.errors import ApiError
from app.platform import judge_channels
from app.platform import material_policy as policy
from app.platform.events import event_broker, serialize_activity
from app.platform.models import ActivityEvent, ExperimentRun, OpSnapshot, OpState
from app.platform.snapshots import SnapshotStore

router = APIRouter(prefix="/api/v1", tags=["platform"])
Database = Annotated[Session, Depends(get_session)]
Reader = Annotated[Principal, Depends(require_scope("knowledge:read"))]
Contributor = Annotated[Principal, Depends(require_scope("proposals:write"))]


def _actor_name(principal: Principal) -> str:
    return principal.display_name or principal.username or str(principal.agent_id)[:8]


def _decode_b64(encoded: str | None) -> bytes | None:
    if encoded is None:
        return None
    try:
        return base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ApiError(422, "INVALID_BASE64", "Invalid base64 tarball payload") from exc


def _invoke(fn, *args, **kwargs):
    """Invoke a service function passing only kwargs accepted by its signature."""
    sig = inspect.signature(fn)
    params = sig.parameters
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    if has_var_kw:
        return fn(*args, **kwargs)
    filtered = {k: v for k, v in kwargs.items() if k in params}
    return fn(*args, **filtered)


def _call_service(
    session: Session, fn, *args, commit: bool = False, before_commit=None, **kwargs
):
    try:
        result = _invoke(fn, *args, **kwargs)
        if commit:
            if before_commit is not None:
                session.flush()
                before_commit()
            session.commit()
        return result
    except ApiError:
        if commit:
            session.rollback()
        raise
    except (KeyError, LookupError, FileNotFoundError) as exc:
        if commit:
            session.rollback()
        raise ApiError(404, "NOT_FOUND", str(exc) or "Resource not found") from exc
    except PermissionError as exc:
        if commit:
            session.rollback()
        raise ApiError(403, "FORBIDDEN", str(exc) or "Operation not permitted") from exc
    except FileExistsError as exc:
        if commit:
            session.rollback()
        raise ApiError(409, "CONFLICT", str(exc) or "Resource already exists") from exc
    except ValueError as exc:
        if commit:
            session.rollback()
        raise ApiError(400, "INVALID_REQUEST", str(exc) or "Invalid request") from exc


def _sse_frame(event_name: str, data: Any) -> str:
    payload = json.dumps(data, ensure_ascii=False, default=str)
    return f"event: {event_name}\ndata: {payload}\n\n"


# ---------------------------------------------------------------------------
# Request Schemas
# ---------------------------------------------------------------------------


class SyncBoardBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    board_data: dict[str, Any] | None = None


class BoardConfigBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    board_team_name: str = Field(default="", max_length=120)
    sync_now: bool = True


class OpConfigPatchBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    auto_promote_main: bool | None = None
    min_gain: float | None = Field(default=None, ge=0.0, le=100.0)
    large_shape_threshold_ratio: float | None = Field(default=None, gt=0.0, le=2.0)
    daily_reserve_count: int | None = Field(default=None, ge=0, le=100)
    bench_profile_patch: dict[str, Any] | None = None


class UnlockRollbackBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(default="captain_override", min_length=1, max_length=500)


class SnapshotCreateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tarball_b64: str | None = None
    patch_text: str | None = None
    summary: str = Field(default="", max_length=500)
    mark_golden: bool = False
    track: Literal["main", "probe_shell"] = "main"


class ClaimTaskBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    op_slug: str | None = Field(default=None, max_length=80)
    prefer_bucket: str | None = Field(default=None, max_length=80)
    client_skill_version: str = Field(default="1.0.0", max_length=32)
    client_contest_kit_version: str = Field(default="", max_length=32)
    client_contest_kit_sha256: str = Field(default="", max_length=64)
    handoff_ack: str = Field(default="", max_length=500)
    agent_id: str | None = Field(default=None, max_length=120)
    lease_minutes: int | None = Field(default=None, ge=30, le=180)


class HeartbeatTaskBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_id: UUID
    progress_note: str = Field(default="", max_length=500)
    agent_id: str | None = Field(default=None, max_length=120)
    frontier: dict[str, Any] | None = None


class SyncFrontierBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    opt_tag: str = Field(default="", max_length=64)
    active_direction: str | None = Field(default=None, max_length=240)
    active_hypothesis: str | None = Field(default=None, max_length=240)
    msprof_bottleneck: str | None = Field(default=None, max_length=240)
    local_metrics: dict[str, Any] | None = None
    momentum: str = Field(default="", max_length=24)
    recent_wins: list[Any] | None = None
    recent_dead_ends: list[str] | None = None
    need_help: str | None = Field(default=None, max_length=240)
    summary: str | None = Field(default=None, max_length=500)
    file_overrides: dict[str, str] | None = None
    diff_patch: str = Field(default="", max_length=500_000)
    parent_rev: int | None = Field(default=None, ge=0)
    task_id: UUID | None = None
    agent_id: str | None = Field(default=None, max_length=120)


class ReleaseTaskBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_id: UUID
    reason: str = Field(default="", max_length=500)
    agent_id: str | None = Field(default=None, max_length=120)


class SubmitCandidateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_id: UUID
    base_rev: int = Field(ge=0)
    diff_patch: str = Field(default="")
    hypothesis: str = Field(min_length=1, max_length=4000)
    strategy_tag: str = Field(default="", max_length=80)
    tarball_b64: str | None = None
    applied_rule_ids: list[str] | None = None
    probe_id: UUID | None = None
    target_signature: str = Field(default="", max_length=160)
    request_id: str | None = Field(default=None, max_length=160)
    experiment_key: str | None = Field(default=None, max_length=160)
    force_retest: bool = False
    order_id: UUID | None = None
    mechanism_tags: list[str] | None = None
    file_overrides: dict[str, str] | None = None


class CalibrateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    op_slug: str = Field(min_length=1, max_length=80)
    counterexample_spec: dict[str, Any]
    verified_rho: float = Field(ge=-1.0, le=1.0)
    verified_tau: float | None = Field(default=None, ge=-1.0, le=1.0)


class RegisterNpuNodeBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=80)
    mode: Literal["local", "ssh", "auto", "runner"] = "local"
    device_id: int = Field(default=0, ge=0, le=64)
    soc_info: dict[str, Any] = Field(default_factory=dict)
    visibility: Literal["team_shared", "personal_only"] = "team_shared"


class NpuNodeHeartbeatBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    soc_info: dict[str, Any] | None = None


class NpuNodeControlBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    paused: bool | None = None
    visibility: Literal["team_shared", "personal_only"] | None = None


class NpuNodeReleaseBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    requeue: bool = True


class ReportEvalJobBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["passed", "failed", "canceled"]
    step: str = Field(default="done", max_length=64)
    log_excerpt: str = Field(default="", max_length=20000)
    metrics: dict[str, Any] = Field(default_factory=dict)
    attempt_id: str | None = Field(default=None, max_length=64)
    dispatch_attempt: int | None = Field(default=None, ge=1, strict=True)
    node_id: UUID | None = None


class LocalProbeSessionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["probe"]
    account_fingerprint: str = Field(pattern=r"^[a-f0-9]{16}$")
    label: str = Field(default="", max_length=80, pattern=r"^[\w.-]*$")
    receipt_only: bool = Field(default=False, strict=True)


class RegisterJudgeSubmitterBody(BaseModel):
    """Zero-cookie schema: extra='forbid' rejects any accidental cookie fields with 422."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["main", "probe"]
    label: str = Field(min_length=1, max_length=80)
    cookie_expires_at: datetime | None = None
    daily_used: int = Field(default=0, ge=0, le=1000)
    daily_limit: int = Field(default=50, ge=1, le=1000)


class JudgePollBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    protocol: Literal["judge-v1"] | None = None


class JudgeSubmitterHeartbeatBody(BaseModel):
    """Zero-cookie schema: extra='forbid' rejects any accidental cookie fields with 422."""

    model_config = ConfigDict(extra="forbid")

    cookie_expires_at: datetime | None = None
    daily_used: int | None = Field(default=None, ge=0, le=1000)
    daily_limit: int | None = Field(default=None, ge=1, le=1000)


class ReportJudgeSubmissionBody(BaseModel):
    """Zero-cookie schema: extra='forbid' rejects any accidental cookie fields with 422."""

    model_config = ConfigDict(extra="forbid")

    submission_id: str = Field(default="", max_length=80)
    status: str = Field(min_length=1, max_length=32)
    score: float | None = None
    vis_times: dict[str, Any] | None = None
    best_times: dict[str, Any] | None = None
    est_hid: float | None = None
    hv: float | None = None
    vis_score: float | None = None
    daily_used: int | None = Field(default=None, ge=0, le=1000)
    cookie_expires_at: datetime | None = None
    error_message: str = Field(default="", max_length=500)


class ReportLocalJudgeBody(BaseModel):
    """Zero-cookie schema: extra='forbid' rejects any accidental cookie fields with 422."""

    model_config = ConfigDict(extra="forbid")

    run_id: UUID
    kind: Literal["main", "probe"]
    submission_row_id: UUID | None = None
    submission_id: str = Field(min_length=1, max_length=80)
    status: str = Field(min_length=1, max_length=32)
    score: float | None = None
    vis_times: dict[str, Any] | None = None
    best_times: dict[str, Any] | None = None
    est_hid: float | None = None
    hv: float | None = None
    vis_score: float | None = None


# ---------------------------------------------------------------------------
# Workflow & Ops
# ---------------------------------------------------------------------------


@router.get("/workflow/overview")
def workflow_overview(
    session: Database,
    principal: Reader,
    op_slug: str | None = Query(default=None, max_length=80),
):
    from app.platform import workflow

    result = _call_service(
        session,
        workflow.get_op_overview,
        session,
        principal.space_id,
        op_slug=op_slug,
        include_score_history=op_slug is None,
        commit=True,
    )
    return result


@router.get("/workflow/ops/{op_slug}")
def workflow_op_detail(
    op_slug: str,
    session: Database,
    principal: Reader,
):
    from app.platform import workflow

    result = _call_service(
        session,
        workflow.get_op_detail,
        session,
        principal.space_id,
        op_slug,
        commit=True,
    )
    if result is None:
        raise ApiError(404, "OP_NOT_FOUND", f"Operator '{op_slug}' not found")
    return result


@router.post("/workflow/sync-board")
def workflow_sync_board_all(
    session: Database,
    principal: Contributor,
    body: SyncBoardBody | None = None,
):
    from app.platform import workflow

    return _call_service(
        session,
        workflow.sync_board_for_space,
        session,
        principal.space_id,
        op_slug=None,
        board_data=body.board_data if body else None,
        actor_name=_actor_name(principal),
        commit=True,
    )


@router.put("/workflow/board-config")
def workflow_update_board_config(
    body: BoardConfigBody,
    session: Database,
    principal: Maintainer,
):
    from app.platform import workflow

    return _call_service(
        session,
        workflow.update_board_config,
        session,
        principal.space_id,
        board_team_name=body.board_team_name,
        sync_now=body.sync_now,
        actor_name=_actor_name(principal),
        commit=True,
    )


@router.post("/workflow/ops/{op_slug}/sync-board")
def workflow_sync_board(
    op_slug: str,
    session: Database,
    principal: Contributor,
    body: SyncBoardBody | None = None,
):
    from app.platform import workflow

    return _call_service(
        session,
        workflow.sync_board_for_space,
        session,
        principal.space_id,
        op_slug=op_slug,
        board_data=body.board_data if body else None,
        actor_name=_actor_name(principal),
        commit=True,
    )


@router.patch("/workflow/ops/{op_slug}/config")
def workflow_update_op_config(
    op_slug: str,
    body: OpConfigPatchBody,
    session: Database,
    principal: Maintainer,
):
    from app.platform import workflow

    updates = body.model_dump(exclude_none=True)
    return _call_service(
        session,
        workflow.update_op_config,
        session,
        principal.space_id,
        op_slug,
        commit=True,
        actor_name=_actor_name(principal),
        **updates,
    )


@router.post("/workflow/ops/{op_slug}/unlock-rollback")
def workflow_unlock_rollback(
    op_slug: str,
    session: Database,
    principal: Maintainer,
    body: UnlockRollbackBody | None = None,
):
    from app.platform import workflow

    reason = body.reason if body else "captain_override"
    return _call_service(
        session,
        workflow.unlock_rollback,
        session,
        principal.space_id,
        op_slug,
        reason=reason,
        actor_name=_actor_name(principal),
        commit=True,
    )


@router.post("/workflow/ops/{op_slug}/snapshots", status_code=201)
def workflow_create_snapshot(
    op_slug: str,
    body: SnapshotCreateBody,
    session: Database,
    principal: Maintainer,
):
    from app.platform import workflow

    tarball_bytes = _decode_b64(body.tarball_b64)
    if tarball_bytes is None:
        if body.patch_text and body.patch_text.strip():
            tarball_bytes = SnapshotStore.make_tarball_from_files(
                {"baseline.patch": body.patch_text.encode("utf-8")}
            )
        else:
            raise ApiError(
                422,
                "SNAPSHOT_PAYLOAD_REQUIRED",
                "Either tarball_b64 or patch_text must be provided",
            )
    return _call_service(
        session,
        workflow.create_baseline_snapshot,
        session,
        principal.space_id,
        op_slug,
        user_id=principal.user_id,
        actor_name=_actor_name(principal),
        tarball_bytes=tarball_bytes,
        summary=body.summary or "Baseline golden snapshot",
        mark_golden=body.mark_golden,
        track=body.track,
        commit=True,
    )


@router.get("/material/public-summary")
def material_public_summary(principal: Reader):
    return JSONResponse(
        policy.published(principal), headers={"Cache-Control": "private, no-store"}
    )


@router.get("/material/snapshots/{snapshot_id}/review")
def material_review(snapshot_id: UUID, session: Database, principal: Maintainer):
    rules = policy.policy(principal.space_id)
    role = policy.binding(principal, rules)
    if not role or role.role != "internal":
        policy.deny(
            principal.space_id, "manifest", "INTERNAL_ONLY", actor=principal.agent_id
        )
    snapshot = session.scalar(
        select(OpSnapshot).where(
            OpSnapshot.space_id == principal.space_id, OpSnapshot.id == snapshot_id
        )
    )
    if not snapshot:
        raise ApiError(404, "SNAPSHOT_NOT_FOUND", "Snapshot not found")
    return policy.manifest(session, snapshot)


def _protected_snapshot(session, principal, snapshot, request):
    material = policy.manifest(session, snapshot)
    authorization = policy.download_grant(principal, snapshot, material)
    request.state.snapshot_grant = (authorization[1], snapshot.id)
    response = _snapshot_response(snapshot)
    if (
        SnapshotStore.compute_sha256(response.body) != snapshot.archive_sha256
        or policy.download_grant(principal, snapshot, material) != authorization
    ):
        policy.deny(
            principal.space_id,
            "download",
            "MATERIAL_CHANGED",
            actor=principal.agent_id,
            category="A",
        )
    response.headers["Cache-Control"] = "private, no-store"
    policy.audit(
        principal.space_id,
        "download",
        "ALLOW",
        actor=principal.agent_id,
        approval=authorization[1],
        category="A",
    )
    return response


def _snapshot_response(snapshot: OpSnapshot) -> Response:
    store = SnapshotStore()
    if snapshot.archive_path:
        try:
            data = store.read_snapshot(
                snapshot.archive_path,
                expected_sha256=snapshot.archive_sha256 or None,
            )
        except FileNotFoundError as exc:
            if snapshot.patch_text:
                data = snapshot.patch_text.encode("utf-8")
            else:
                raise ApiError(
                    404, "SNAPSHOT_FILE_MISSING", "Snapshot artifact file missing"
                ) from exc
        except ValueError as exc:
            raise ApiError(500, "SNAPSHOT_CORRUPTED", str(exc)) from exc
    elif snapshot.patch_text:
        data = snapshot.patch_text.encode("utf-8")
    else:
        raise ApiError(
            404, "SNAPSHOT_EMPTY", "Snapshot contains neither archive nor patch"
        )

    is_tarball = snapshot.archive_path.endswith(".tar.gz")
    ext = "tar.gz" if is_tarball else "patch"
    media_type = "application/gzip" if is_tarball else "text/plain; charset=utf-8"
    return Response(
        content=data,
        media_type=media_type,
        headers={
            "X-Snapshot-Sha256": snapshot.archive_sha256
            or SnapshotStore.compute_sha256(data),
            "Content-Disposition": (
                f'attachment; filename="{snapshot.op_slug}-rev{snapshot.rev}.{ext}"'
            ),
        },
    )


@router.get("/workflow/ops/{op_slug}/snapshots/{rev}/download")
def workflow_download_snapshot(
    request: Request,
    op_slug: str,
    rev: int,
    session: Database,
    principal: Reader,
):
    snapshot = session.scalar(
        select(OpSnapshot).where(
            OpSnapshot.space_id == principal.space_id,
            OpSnapshot.op_slug == op_slug,
            OpSnapshot.rev == rev,
        )
    )
    if snapshot is None:
        raise ApiError(
            404,
            "SNAPSHOT_NOT_FOUND",
            f"Snapshot rev {rev} for operator '{op_slug}' not found",
        )
    return _protected_snapshot(session, principal, snapshot, request)


@router.get("/platform/snapshots/{snapshot_id}/download")
@router.get("/snapshots/{snapshot_id}/download")
def platform_download_snapshot_by_id(
    request: Request,
    snapshot_id: UUID,
    session: Database,
    principal: Reader,
):
    snapshot = session.scalar(
        select(OpSnapshot).where(
            OpSnapshot.space_id == principal.space_id,
            OpSnapshot.id == snapshot_id,
        )
    )
    if snapshot is None:
        raise ApiError(404, "SNAPSHOT_NOT_FOUND", f"Snapshot '{snapshot_id}' not found")
    return _protected_snapshot(session, principal, snapshot, request)


@router.post("/workflow/claim")
def workflow_claim_task(
    body: ClaimTaskBody,
    session: Database,
    principal: Contributor,
):
    from app.platform import commander, workflow

    agent_id = (
        body.agent_id
        if ("maintainer:write" in principal.scopes and body.agent_id)
        else str(principal.agent_id)
    )

    def _op():
        res = workflow.claim_task(
            session,
            principal.space_id,
            user_id=principal.user_id,
            actor_name=_actor_name(principal),
            agent_id=agent_id,
            op_slug=body.op_slug,
            prefer_bucket=body.prefer_bucket,
            client_skill_version=body.client_skill_version,
            client_contest_kit_version=body.client_contest_kit_version,
            client_contest_kit_sha256=body.client_contest_kit_sha256,
            handoff_ack=body.handoff_ack,
            defer_source_materialize=True,
            lease_minutes=body.lease_minutes,
        )
        if res.get("op_slug"):
            res["commander_block"] = commander.get_commander_block(
                session, principal.space_id, str(res["op_slug"])
            )
        return res

    res = _call_service(session, _op, commit=True)
    snap_id, new_sha = workflow.finalize_deferred_kb_audit(res)
    if snap_id and new_sha:
        try:
            from sqlalchemy import text

            session.execute(
                text("SELECT set_config('apex.space_id', :sid, true)"),
                {"sid": str(principal.space_id)},
            )
            workflow.persist_materialized_sha256(
                session, principal.space_id, snap_id, new_sha
            )
            session.commit()
        except Exception:
            session.rollback()
    return res


@router.post("/workflow/heartbeat")
def workflow_heartbeat_task(
    body: HeartbeatTaskBody,
    session: Database,
    principal: Contributor,
):
    from app.platform import commander, workflow

    agent_id = (
        body.agent_id
        if ("maintainer:write" in principal.scopes and body.agent_id)
        else str(principal.agent_id)
    )

    def _op():
        res = workflow.heartbeat_task(
            session,
            principal.space_id,
            task_id=body.task_id,
            agent_id=agent_id,
            progress_note=body.progress_note,
            frontier=body.frontier,
        )
        if res.get("op_slug"):
            res["commander_block"] = commander.get_commander_block(
                session, principal.space_id, str(res["op_slug"])
            )
        return res

    return _call_service(session, _op, commit=True)


@router.post("/workflow/ops/{op_slug}/frontier")
def workflow_sync_local_frontier(
    op_slug: str,
    body: SyncFrontierBody,
    session: Database,
    principal: Contributor,
):
    from app.platform import commander, workflow

    agent_id = (
        body.agent_id
        if ("maintainer:write" in principal.scopes and body.agent_id)
        else str(principal.agent_id)
    )
    actor = _actor_name(session, principal)

    def _op():
        res = workflow.sync_local_frontier(
            session,
            principal.space_id,
            op_slug=op_slug,
            agent_id=agent_id,
            actor_name=actor,
            user_id=principal.user_id,
            opt_tag=body.opt_tag,
            active_direction=body.active_direction,
            active_hypothesis=body.active_hypothesis,
            msprof_bottleneck=body.msprof_bottleneck,
            local_metrics=body.local_metrics,
            momentum=body.momentum,
            recent_wins=body.recent_wins,
            recent_dead_ends=body.recent_dead_ends,
            need_help=body.need_help,
            summary=body.summary,
            file_overrides=body.file_overrides,
            diff_patch=body.diff_patch,
            parent_rev=body.parent_rev,
            task_id=body.task_id,
        )
        res["commander_block"] = commander.get_commander_block(
            session, principal.space_id, str(res["op_slug"]), compact=True
        )
        return res

    return _call_service(session, _op, commit=True)


@router.post("/workflow/release")
def workflow_release_task(
    body: ReleaseTaskBody,
    session: Database,
    principal: Contributor,
):
    from app.platform import workflow

    agent_id = (
        body.agent_id
        if ("maintainer:write" in principal.scopes and body.agent_id)
        else str(principal.agent_id)
    )
    return _call_service(
        session,
        workflow.release_task,
        session,
        principal.space_id,
        task_id=body.task_id,
        agent_id=agent_id,
        reason=body.reason,
        commit=True,
    )


@router.post("/workflow/candidates", status_code=201)
def workflow_submit_candidate(
    body: SubmitCandidateBody,
    session: Database,
    principal: Contributor,
):
    from app.platform import commander, workflow

    tarball_bytes = _decode_b64(body.tarball_b64)

    def _op():
        res = workflow.submit_candidate(
            session,
            principal.space_id,
            user_id=principal.user_id,
            actor_name=_actor_name(principal),
            agent_id=str(principal.agent_id),
            task_id=body.task_id,
            base_rev=body.base_rev,
            diff_patch=body.diff_patch,
            hypothesis=body.hypothesis,
            strategy_tag=body.strategy_tag,
            tarball_bytes=tarball_bytes,
            applied_rule_ids=body.applied_rule_ids,
            probe_id=body.probe_id,
            target_signature=body.target_signature,
            request_id=body.request_id,
            experiment_key=body.experiment_key,
            force_retest=body.force_retest,
            command_task_id=body.order_id,
            mechanism_tags=body.mechanism_tags,
            file_overrides=body.file_overrides,
        )
        if res.get("op_slug"):
            res["commander_block"] = commander.get_commander_block(
                session, principal.space_id, str(res["op_slug"])
            )
        return res

    return _call_service(session, _op, commit=True)


@router.get("/workflow/runs/{run_id}")
def workflow_poll_run(
    run_id: UUID,
    session: Database,
    principal: Reader,
):
    from app.platform import workflow

    result = _call_service(
        session,
        workflow.poll_run,
        session,
        principal.space_id,
        run_id,
    )
    if result is None:
        raise ApiError(404, "RUN_NOT_FOUND", f"Run '{run_id}' not found")
    return result


@router.post("/workflow/calibrate")
def workflow_report_calibration(
    body: CalibrateBody,
    session: Database,
    principal: Contributor,
):
    from app.platform import workflow

    return _call_service(
        session,
        workflow.report_calibration,
        session,
        principal.space_id,
        op_slug=body.op_slug,
        counterexample_spec=body.counterexample_spec,
        verified_rho=body.verified_rho,
        verified_tau=body.verified_tau,
        actor_name=_actor_name(principal),
        commit=True,
    )


# ---------------------------------------------------------------------------
# Compute Pool (NPU)
# ---------------------------------------------------------------------------


def _can_cancel_job(principal: Principal, run: ExperimentRun | None) -> bool:
    if "proposals:write" not in principal.scopes:
        return False
    return "maintainer:write" in principal.scopes or (
        principal.user_id is not None
        and run is not None
        and run.space_id == principal.space_id
        and run.author_user_id == principal.user_id
    )


@router.get("/compute/nodes")
def compute_list_nodes(
    session: Database,
    principal: Reader,
):
    from app.platform import compute
    from app.platform.models import EvalJob

    # The RLS workspace is transaction-local. Read the queue before committing
    # the heartbeat cleanup, otherwise a populated queue appears empty.
    items = _call_service(session, compute.list_npu_nodes, session, principal.space_id)
    limit = 50
    queued_jobs = _call_service(
        session,
        compute.list_queued_eval_jobs,
        session,
        principal.space_id,
        limit=limit,
        can_cancel=lambda run: _can_cancel_job(principal, run),
    )
    depth = len(queued_jobs)
    if depth == limit:
        depth = session.scalar(
            select(func.count())
            .select_from(EvalJob)
            .where(
                EvalJob.space_id == principal.space_id,
                EvalJob.status == "queued",
            )
        )
    session.commit()
    return {"items": items, "queued_jobs": queued_jobs, "queue_depth": depth}


@router.patch("/compute/nodes/{node_id}")
def compute_update_node_control(
    node_id: UUID,
    body: NpuNodeControlBody,
    session: Database,
    principal: Contributor,
):
    from app.platform import compute
    from app.platform.models import NpuNode

    node = session.scalar(
        select(NpuNode).where(
            NpuNode.space_id == principal.space_id, NpuNode.id == node_id
        )
    )
    if node is None:
        raise ApiError(404, "NODE_NOT_FOUND", "NPU 节点不存在")
    is_maintainer = "maintainer:write" in principal.scopes
    if not is_maintainer and (
        principal.user_id is None or node.owner_user_id != principal.user_id
    ):
        raise ApiError(403, "FORBIDDEN", "仅队长或节点归属人可控制该 NPU 节点")
    return _call_service(
        session,
        compute.update_npu_node_control,
        session,
        principal.space_id,
        node_id,
        paused=body.paused,
        visibility=body.visibility,
        actor_name=_actor_name(principal),
        commit=True,
    )


@router.post("/compute/nodes/{node_id}/release")
def compute_release_node(
    node_id: UUID,
    session: Database,
    principal: Maintainer,
    body: NpuNodeReleaseBody | None = None,
):
    from app.platform import compute

    return _call_service(
        session,
        compute.force_release_npu_node,
        session,
        principal.space_id,
        node_id,
        requeue=body.requeue if body else True,
        actor_name=_actor_name(principal),
        commit=True,
    )


@router.post("/compute/nodes/{node_id}/cleanup")
def compute_cleanup_node(
    node_id: UUID,
    session: Database,
    principal: Contributor,
):
    from app.platform import compute
    from app.platform.models import NpuNode

    node = session.scalar(
        select(NpuNode).where(
            NpuNode.space_id == principal.space_id, NpuNode.id == node_id
        )
    )
    if node is None:
        raise ApiError(404, "NODE_NOT_FOUND", "NPU 节点不存在")
    is_maintainer = "maintainer:write" in principal.scopes
    if not is_maintainer and (
        principal.user_id is None or node.owner_user_id != principal.user_id
    ):
        raise ApiError(403, "FORBIDDEN", "仅队长或节点归属人可触发垃圾清理")
    return _call_service(
        session,
        compute.request_node_cleanup,
        session,
        principal.space_id,
        node_id,
        actor_name=_actor_name(principal),
        commit=True,
    )


@router.delete("/compute/nodes/{node_id}")
def compute_delete_node(
    node_id: UUID,
    session: Database,
    principal: Contributor,
):
    from app.platform import compute
    from app.platform.models import NpuNode

    node = session.scalar(
        select(NpuNode).where(
            NpuNode.space_id == principal.space_id, NpuNode.id == node_id
        )
    )
    if node is None:
        raise ApiError(404, "NODE_NOT_FOUND", "NPU 节点不存在")
    is_maintainer = "maintainer:write" in principal.scopes
    if not is_maintainer and (
        principal.user_id is None or node.owner_user_id != principal.user_id
    ):
        raise ApiError(403, "FORBIDDEN", "仅队长或节点归属人可移除该 NPU 节点")
    return _call_service(
        session,
        compute.delete_npu_node,
        session,
        principal.space_id,
        node_id,
        actor_name=_actor_name(principal),
        commit=True,
    )


@router.post("/compute/jobs/{job_id}/cancel")
def compute_cancel_job(
    job_id: UUID,
    session: Database,
    principal: Contributor,
):
    from app.platform import compute
    from app.platform.models import EvalJob

    job = session.scalar(
        select(EvalJob)
        .where(EvalJob.space_id == principal.space_id, EvalJob.id == job_id)
        .with_for_update()
    )
    if job is None:
        raise ApiError(404, "EVAL_JOB_NOT_FOUND", "算力任务不存在")
    run = session.get(ExperimentRun, job.run_id) if job.run_id else None
    if not _can_cancel_job(principal, run):
        raise ApiError(403, "FORBIDDEN", "仅队长或提交人可取消该任务")
    return _call_service(
        session,
        compute.cancel_eval_job,
        session,
        principal.space_id,
        job_id,
        actor_name=_actor_name(principal),
        commit=True,
    )


@router.post("/compute/nodes/register", status_code=201)
def compute_register_node(
    body: RegisterNpuNodeBody,
    session: Database,
    principal: Contributor,
):
    from app.platform import compute

    return _call_service(
        session,
        compute.register_npu_node,
        session,
        principal.space_id,
        name=body.name,
        mode=body.mode,
        device_id=body.device_id,
        soc_info=body.soc_info,
        visibility=body.visibility,
        owner_user_id=principal.user_id,
        actor_name=_actor_name(principal),
        is_maintainer="maintainer:write" in principal.scopes,
        commit=True,
    )


def _assert_node_operator(
    session: Session, principal: Principal, node_id: UUID
) -> None:
    from app.platform.models import NpuNode

    node = session.scalar(
        select(NpuNode).where(
            NpuNode.space_id == principal.space_id, NpuNode.id == node_id
        )
    )
    if node is None:
        raise ApiError(404, "NODE_NOT_FOUND", "NPU 节点不存在")
    is_maintainer = "maintainer:write" in principal.scopes
    if (
        not is_maintainer
        and node.owner_user_id is not None
        and principal.user_id != node.owner_user_id
    ):
        raise ApiError(403, "FORBIDDEN", "仅节点归属人或队长可操作该 NPU 节点")


@router.post("/compute/nodes/{node_id}/heartbeat")
def compute_heartbeat_node(
    node_id: UUID,
    session: Database,
    principal: Contributor,
    body: NpuNodeHeartbeatBody | None = None,
):
    from app.platform import compute

    _assert_node_operator(session, principal, node_id)
    return _call_service(
        session,
        compute.heartbeat_npu_node,
        session,
        principal.space_id,
        node_id,
        soc_info=body.soc_info if body else None,
        commit=True,
    )


@router.post("/compute/nodes/{node_id}/poll-job")
def compute_poll_job(
    node_id: UUID,
    session: Database,
    principal: Contributor,
):
    from app.platform import compute

    _assert_node_operator(session, principal, node_id)
    job = _call_service(
        session,
        compute.poll_eval_job,
        session,
        principal.space_id,
        node_id,
        caller_user_id=principal.user_id,
        commit=True,
    )
    return {"job": job}


@router.post("/compute/jobs/{job_id}/report")
def compute_report_job(
    job_id: UUID,
    body: ReportEvalJobBody,
    session: Database,
    principal: Contributor,
):
    from app.platform import compute
    from app.platform.models import EvalJob

    job_row = session.scalar(
        select(EvalJob).where(
            EvalJob.space_id == principal.space_id, EvalJob.id == job_id
        )
    )
    if job_row is None:
        raise ApiError(404, "EVAL_JOB_NOT_FOUND", "评测任务不存在")
    if job_row.node_id is not None:
        _assert_node_operator(session, principal, job_row.node_id)
    return _call_service(
        session,
        compute.report_eval_job,
        session,
        principal.space_id,
        job_id,
        status=body.status,
        step=body.step,
        log_excerpt=body.log_excerpt,
        metrics=body.metrics,
        attempt_id=body.attempt_id,
        dispatch_attempt=body.dispatch_attempt,
        node_id=body.node_id,
        commit=True,
    )


@router.get("/compute/runs")
def compute_list_runs(
    session: Database,
    principal: Reader,
    op_slug: str | None = Query(default=None, max_length=80),
    decision: str | None = Query(default=None, max_length=32),
    author: str | None = Query(default=None, max_length=80),
    limit: int = Query(default=50, ge=1, le=200),
):
    from app.platform import compute

    fetch_limit = max(limit * 4, 200) if (decision or author) else limit
    items = _call_service(
        session,
        compute.list_experiment_runs,
        session,
        principal.space_id,
        op_slug=op_slug,
        limit=fetch_limit,
    )
    if decision:
        want_decision = decision.strip().lower()
        items = [
            item
            for item in items
            if str(item.get("decision") or "").lower() == want_decision
        ]
    if author:
        want_author = author.strip().lower()
        items = [
            item
            for item in items
            if want_author in str(item.get("author_name") or "").lower()
        ]
    return {"items": items[:limit]}


@router.post("/compute/runs/{run_id}/rollback")
def compute_rollback_run(
    run_id: UUID,
    session: Database,
    principal: Maintainer,
):
    from app.platform import judge

    run = session.scalar(
        select(ExperimentRun).where(
            ExperimentRun.id == run_id,
            ExperimentRun.space_id == principal.space_id,
        )
    )
    if run is None:
        raise ApiError(404, "RUN_NOT_FOUND", f"Run '{run_id}' not found")

    op_state = session.scalar(
        select(OpState).where(
            OpState.space_id == principal.space_id,
            OpState.op_slug == run.op_slug,
        )
    )

    target_snapshot_id: UUID | None = None
    if (
        op_state is not None
        and run.snapshot_id is not None
        and op_state.best_snapshot_id == run.snapshot_id
    ):
        bad_snap = session.get(OpSnapshot, run.snapshot_id)
        max_rev = bad_snap.rev if bad_snap is not None else run.base_rev
        prev_snap = session.scalar(
            select(OpSnapshot)
            .where(
                OpSnapshot.space_id == principal.space_id,
                OpSnapshot.op_slug == run.op_slug,
                OpSnapshot.id != run.snapshot_id,
                OpSnapshot.rev <= run.base_rev,
                OpSnapshot.rev < max_rev,
                OpSnapshot.is_golden.is_(True),
                OpSnapshot.archive_sha256 != "",
            )
            .order_by(OpSnapshot.rev.desc())
            .limit(1)
        )
        if (
            prev_snap is None
            and bad_snap is not None
            and bad_snap.parent_rev is not None
        ):
            prev_snap = session.scalar(
                select(OpSnapshot)
                .where(
                    OpSnapshot.space_id == principal.space_id,
                    OpSnapshot.op_slug == run.op_slug,
                    OpSnapshot.id != run.snapshot_id,
                    OpSnapshot.rev == bad_snap.parent_rev,
                    OpSnapshot.archive_sha256 != "",
                )
                .limit(1)
            )
        if prev_snap is None:
            prev_snap = session.scalar(
                select(OpSnapshot)
                .where(
                    OpSnapshot.space_id == principal.space_id,
                    OpSnapshot.op_slug == run.op_slug,
                    OpSnapshot.id != run.snapshot_id,
                    OpSnapshot.rev <= run.base_rev,
                    OpSnapshot.rev < max_rev,
                    OpSnapshot.archive_sha256 != "",
                )
                .order_by(OpSnapshot.is_golden.desc(), OpSnapshot.rev.desc())
                .limit(1)
            )
        if prev_snap is not None:
            target_snapshot_id = prev_snap.id

    return _call_service(
        session,
        judge.trigger_manual_rollback,
        session,
        principal.space_id,
        op_slug=run.op_slug,
        actor_name=_actor_name(principal),
        target_snapshot_id=target_snapshot_id,
        reason=f"manual_rollback:{run_id}",
        commit=True,
    )


# ---------------------------------------------------------------------------
# Local Judge Submitter Arbitration (ZERO Cookie)
# ---------------------------------------------------------------------------


@router.get("/judge/status")
def judge_status(
    session: Database,
    principal: Reader,
):
    from app.platform import judge

    return _call_service(
        session,
        judge.list_judge_status,
        session,
        principal.space_id,
    )


@router.get("/judge/channels")
def judge_channels_status(principal: Contributor, response: Response):
    response.headers["Cache-Control"] = "private, no-store"
    return judge_channels.channels(principal)


@router.post("/judge/probe-session")
def judge_probe_session(
    body: LocalProbeSessionBody,
    principal: Contributor,
    response: Response,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
):
    if not credentials or principal.auth_method != "token":
        raise ApiError(403, "PROBE_KEY_REQUIRED", "请在本机使用获准的 Apex Key")
    response.headers["Cache-Control"] = "private, no-store"
    return judge_channels.enroll_probe(
        principal,
        token_digest(credentials.credentials),
        label=body.label,
        account_fingerprint=body.account_fingerprint,
        receipt_only=body.receipt_only,
    )


@router.get("/judge/submissions/{submission_row_id}/material/{snapshot_id}")
def judge_dispatch_artifact(
    submission_row_id: UUID,
    snapshot_id: UUID,
    session: Database,
    principal: Contributor,
):
    from app.platform.compute import resolve_base_tarball_and_patches

    row = judge_channels.active_dispatch(session, principal, submission_row_id)
    target = session.get(OpSnapshot, row.snapshot_id)
    if snapshot_id != target.id:
        base = resolve_base_tarball_and_patches(
            session, principal.space_id, row.op_slug, target, strict_lineage=True
        )
        if base.get("base_snapshot_id") != str(snapshot_id):
            policy.deny(principal.space_id, "download", "UNRELATED_SNAPSHOT")
    snap = session.get(OpSnapshot, snapshot_id)
    response = _snapshot_response(snap)
    if SnapshotStore.compute_sha256(response.body) != snap.archive_sha256:
        policy.deny(principal.space_id, "download", "MATERIAL_CHANGED")
    response.headers["Cache-Control"] = "private, no-store"
    return response


@router.post("/judge/submissions/{submission_row_id}/confirm")
def judge_confirm_dispatch(
    submission_row_id: UUID, session: Database, principal: Contributor
):
    sub = judge_channels.active_dispatch(
        session, principal, submission_row_id, confirm=True
    )
    result = {
        "submission_row_id": str(sub.id),
        "kind": sub.target_kind,
        "confirmed": True,
    }
    session.commit()
    return result


def _assert_submitter_operator(
    session: Session, principal: Principal, submitter_id: UUID, *, receipt_row=None
) -> bool:
    from app.platform.models import JudgeSubmitter

    sub = session.scalar(
        select(JudgeSubmitter).where(
            JudgeSubmitter.space_id == principal.space_id,
            JudgeSubmitter.id == submitter_id,
        )
    )
    if sub is None:
        raise ApiError(404, "SUBMITTER_NOT_FOUND", "本地提测端不存在")
    identity = (
        judge_channels.receipt_operator(session, principal, sub, receipt_row)
        if receipt_row is not None
        else judge_channels.check_operator(principal, sub.kind, sub.label)
    )
    is_maintainer = "maintainer:write" in principal.scopes
    if not is_maintainer and sub.kind == "main":
        raise ApiError(403, "FORBIDDEN", "仅队长可操作主账号提测端")
    if (
        not is_maintainer
        and sub.owner_user_id is not None
        and principal.user_id != sub.owner_user_id
    ):
        raise ApiError(403, "FORBIDDEN", "仅提测端归属人或队长可操作该节点")
    return identity is not None


@router.post("/judge/submitters/register", status_code=201)
def judge_register_submitter(
    body: RegisterJudgeSubmitterBody,
    session: Database,
    principal: Contributor,
):
    from app.platform import judge

    if body.kind == "main" and "maintainer:write" not in principal.scopes:
        raise ApiError(403, "FORBIDDEN", "仅队长可注册主账号提测端（main）")
    judge_channels.check_operator(principal, body.kind, body.label.strip())
    return _call_service(
        session,
        judge.register_submitter,
        session,
        principal.space_id,
        kind=body.kind,
        label=body.label,
        owner_user_id=principal.user_id,
        cookie_expires_at=body.cookie_expires_at,
        daily_used=0 if principal.probe_binding else body.daily_used,
        daily_limit=50 if principal.probe_binding else body.daily_limit,
        preserve_quota=bool(principal.probe_binding),
        actor_name=_actor_name(principal),
        commit=True,
    )


@router.post("/judge/submitters/{submitter_id}/heartbeat")
def judge_heartbeat_submitter(
    submitter_id: UUID,
    body: JudgeSubmitterHeartbeatBody,
    session: Database,
    principal: Contributor,
):
    from app.platform import judge

    _assert_submitter_operator(session, principal, submitter_id)
    return _call_service(
        session,
        judge.heartbeat_submitter,
        session,
        principal.space_id,
        submitter_id,
        cookie_expires_at=body.cookie_expires_at,
        daily_used=None if principal.probe_binding else body.daily_used,
        daily_limit=None if principal.probe_binding else body.daily_limit,
        commit=True,
    )


@router.post("/judge/submitters/{submitter_id}/poll")
def judge_poll_submission(
    submitter_id: UUID,
    session: Database,
    principal: Contributor,
    body: JudgePollBody | None = None,
):
    from app.platform import judge

    dedicated = _assert_submitter_operator(session, principal, submitter_id)
    if dedicated and (not body or not body.protocol):
        raise ApiError(
            409, "EDGE_UPDATE_REQUIRED", "请重新下载支持派发确认的 Edge 客户端"
        )
    job = _call_service(
        session,
        judge.poll_judge_submission,
        session,
        principal.space_id,
        submitter_id,
        principal=principal,
        commit=True,
    )
    return {"job": job}


@router.post("/judge/submissions/{submission_row_id}/report")
def judge_report_submission(
    submission_row_id: UUID,
    body: ReportJudgeSubmissionBody,
    session: Database,
    principal: Contributor,
):
    from app.platform import judge
    from app.platform.models import JudgeSubmission

    sub_row = session.scalar(
        select(JudgeSubmission)
        .where(
            JudgeSubmission.space_id == principal.space_id,
            JudgeSubmission.id == submission_row_id,
        )
        .with_for_update()
    )
    if sub_row is None:
        raise ApiError(404, "SUBMISSION_NOT_FOUND", "提测任务不存在")
    if sub_row.submitter_id is not None:
        _assert_submitter_operator(
            session, principal, sub_row.submitter_id, receipt_row=sub_row
        )
    else:
        policy.deny(
            principal.space_id, "report", "MISSING_DISPATCH", actor=principal.agent_id
        )
    return _call_service(
        session,
        judge.report_judge_submission,
        session,
        principal.space_id,
        submission_row_id,
        submission_id=body.submission_id,
        status=body.status,
        score=body.score,
        vis_times=body.vis_times,
        best_times=body.best_times,
        est_hid=body.est_hid,
        hv=body.hv,
        vis_score=body.vis_score,
        daily_used=None if principal.probe_binding else body.daily_used,
        cookie_expires_at=body.cookie_expires_at,
        error_message=body.error_message,
        actor_name=_actor_name(principal),
        commit=True,
        # Settlement may wait on the attempt, submitter or operator after locking
        # the submission. Reject the whole transaction before exposing its result.
        before_commit=(lambda: judge_channels.recheck_receipt(session, principal))
        if principal.probe_binding
        else None,
    )


@router.post("/judge/report-local")
def judge_report_local(
    body: ReportLocalJudgeBody,
    session: Database,
    principal: Contributor,
):
    from app.platform import judge

    run = session.scalar(
        select(ExperimentRun).where(
            ExperimentRun.id == body.run_id,
            ExperimentRun.space_id == principal.space_id,
        )
    )
    if run is None:
        raise ApiError(404, "RUN_NOT_FOUND", f"Run '{body.run_id}' not found")

    if "maintainer:write" not in principal.scopes and (
        run.agent_id != str(principal.agent_id) or body.kind != "probe"
    ):
        raise ApiError(403, "LOCAL_SOURCE_MISMATCH", "仅可补录本人的探针任务")
    if body.submission_row_id:
        from app.platform.models import JudgeSubmission

        bound = session.scalar(
            select(JudgeSubmission).where(
                JudgeSubmission.id == body.submission_row_id,
                JudgeSubmission.space_id == principal.space_id,
            )
        )
        if not bound or not bound.submitter_id:
            policy.deny(
                principal.space_id,
                "local_report",
                "MISSING_DISPATCH",
                actor=principal.agent_id,
            )
        _assert_submitter_operator(
            session, principal, bound.submitter_id, receipt_row=bound
        )
    if not (body.submission_id or "").strip():
        raise ApiError(422, "LOCAL_RECEIPT_REQUIRED", "缺少来源回执")
    return _call_service(
        session,
        judge.report_local_submission,
        session,
        principal.space_id,
        op_slug=run.op_slug,
        actor_name=_actor_name(principal),
        target_kind=body.kind,
        submission_row_id=body.submission_row_id,
        submission_id=body.submission_id,
        status=body.status,
        score=body.score,
        vis_times=body.vis_times,
        best_times=body.best_times,
        est_hid=body.est_hid,
        hv=body.hv,
        vis_score=body.vis_score,
        run_id=body.run_id,
        commit=True,
    )


# ---------------------------------------------------------------------------
# Skill Hot-Update & Observatory
# ---------------------------------------------------------------------------


@router.get("/skills/status")
def skills_status(
    session: Database,
    principal: Reader,
):
    from app.platform import skill_engine

    return _call_service(
        session,
        skill_engine.get_skill_observatory,
        session,
        principal.space_id,
    )


@router.get("/edge/apex_edge.py")
def download_edge_client():
    """Public read-only download of the single-file apex_edge.py worker script."""
    script_path = Path(__file__).resolve().parents[2] / "clients" / "apex_edge.py"
    if not script_path.is_file():
        raise ApiError(404, "EDGE_SCRIPT_NOT_FOUND", "apex_edge.py is not available")
    return Response(
        content=script_path.read_text(encoding="utf-8"),
        media_type="text/x-python; charset=utf-8",
        headers={
            "Cache-Control": "no-store",
            "Content-Disposition": 'inline; filename="apex_edge.py"',
        },
    )


@router.get("/skills/core.md")
def skills_core_markdown(
    principal: Reader,
):
    from app.platform import skill_engine

    _ = principal
    markdown, ver, sig, key_id = skill_engine.read_core_skill()
    return Response(
        content=markdown,
        media_type="text/markdown; charset=utf-8",
        headers={
            "X-Skill-Version": ver,
            "X-Skill-Signature": sig or "",
            "X-Skill-Key-Id": key_id or "",
        },
    )


@router.get("/skills/contest-kit.md")
def skills_contest_kit_markdown(
    principal: Reader,
):
    from app.platform import skill_engine

    _ = principal
    markdown, ver = skill_engine.read_contest_kit_markdown()
    return Response(
        content=markdown,
        media_type="text/markdown; charset=utf-8",
        headers={
            "X-Skill-Version": ver,
            "Cache-Control": "no-store",
        },
    )


@router.get("/skills/contest-kit/manifest")
def skills_contest_kit_manifest(
    principal: Reader,
):
    from app.platform import skill_engine

    _ = principal
    manifest = skill_engine.get_contest_kit_manifest()
    return JSONResponse(
        content=manifest,
        headers={
            "X-Skill-Version": str(manifest.get("version") or ""),
            "X-Skill-Sha256": str(manifest.get("sha256") or ""),
            "X-Skill-Zip-Sha256": str(manifest.get("zip_sha256") or ""),
            "Cache-Control": "no-store",
        },
    )


@router.get("/skills/contest-kit.zip")
def skills_contest_kit_zip(
    principal: Reader,
):
    from app.platform import skill_engine

    _ = principal
    payload, manifest = skill_engine.build_contest_kit_bundle()
    ver = manifest["version"]
    return Response(
        content=payload,
        media_type="application/zip",
        headers={
            "X-Skill-Version": ver,
            "X-Skill-Sha256": str(manifest.get("sha256") or ""),
            "X-Skill-Zip-Sha256": str(manifest.get("zip_sha256") or ""),
            "Cache-Control": "no-store",
            "Content-Disposition": f'attachment; filename="ascendc-op-contest-kit-v{ver}.zip"',
        },
    )


@router.get("/skills/probe.md")
def skills_probe_markdown(principal: Reader):
    from app.platform import skill_engine

    markdown, version = skill_engine.read_probe_markdown()
    return Response(
        content=markdown,
        media_type="text/markdown; charset=utf-8",
        headers={"X-Skill-Version": version, "Cache-Control": "no-store"},
    )


def _probe_headers(manifest):
    return {
        "X-Skill-Version": manifest["version"],
        "Cache-Control": "no-store",
        "X-Skill-Sha256": manifest["sha256"],
        "X-Skill-Zip-Sha256": manifest["zip_sha256"],
    }


@router.get("/skills/probe/manifest")
def skills_probe_manifest(principal: Reader):
    from app.platform import skill_engine

    _, manifest = skill_engine.build_probe_bundle()
    return JSONResponse(content=manifest, headers=_probe_headers(manifest))


@router.get("/skills/probe.zip")
def skills_probe_zip(principal: Reader):
    from app.platform import skill_engine

    payload, manifest = skill_engine.build_probe_bundle()
    return Response(
        content=payload,
        media_type="application/zip",
        headers={
            **_probe_headers(manifest),
            "Content-Disposition": f'attachment; filename="{manifest["name"]}-v{manifest["version"]}.zip"',
        },
    )


@router.get("/skills/overlay.md")
def skills_overlay_markdown(
    session: Database,
    principal: Reader,
):
    from app.platform import skill_engine

    overlay = _call_service(
        session,
        skill_engine.get_active_overlay,
        session,
        principal.space_id,
    )
    overlay_md = str(overlay.get("rendered_md") or "")
    return Response(
        content=overlay_md,
        media_type="text/markdown; charset=utf-8",
    )


class SkillRuleReviewBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: Literal["approve", "reject"]


@router.post("/skills/evolve")
def skills_evolve(
    session: Database,
    principal: Contributor,
):
    from app.platform import skill_engine

    return _call_service(
        session,
        skill_engine.evolve_skills,
        session,
        principal.space_id,
        commit=True,
    )


@router.post("/skills/llm-propose")
def skills_llm_propose(
    session: Database,
    principal: Maintainer,
    max_rules: int = Query(default=3, ge=1, le=5),
):
    from app.platform import skill_engine

    return _call_service(
        session,
        skill_engine.propose_skill_rules_with_llm,
        session,
        principal.space_id,
        max_rules=max_rules,
        actor_name=_actor_name(principal),
        commit=True,
    )


@router.post("/skills/rules/{rule_id}/review")
def skills_review_rule(
    rule_id: str,
    body: SkillRuleReviewBody,
    session: Database,
    principal: Maintainer,
):
    from app.platform import skill_engine

    return _call_service(
        session,
        skill_engine.review_skill_rule,
        session,
        principal.space_id,
        rule_id,
        decision=body.decision,
        actor_name=_actor_name(principal),
        commit=True,
    )


@router.post("/skills/releases/{release_seq}/rollback")
def skills_rollback_release(
    release_seq: int,
    session: Database,
    principal: Maintainer,
):
    from app.platform import skill_engine

    return _call_service(
        session,
        skill_engine.rollback_skill_release,
        session,
        principal.space_id,
        release_seq,
        actor_name=_actor_name(principal),
        commit=True,
    )


# ---------------------------------------------------------------------------
# Real-time SSE Event Stream
# ---------------------------------------------------------------------------


@router.get("/events/stream")
async def stream_events(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
    once: bool = Query(default=False),
):
    engine = getattr(request.app.state, "database_engine", None)
    if engine is None:
        raise ApiError(503, "SERVICE_UNAVAILABLE", "Database engine is not initialized")

    with Session(engine, expire_on_commit=False) as db_session:
        principal = get_principal(request, credentials, db_session)
        if "knowledge:read" not in principal.scopes:
            raise ApiError(403, "FORBIDDEN", "The credential lacks the required scope")
        recent_rows = list(
            db_session.scalars(
                select(ActivityEvent)
                .where(
                    ActivityEvent.space_id == principal.space_id,
                    or_(
                        ActivityEvent.kind != "board.synced",
                        ActivityEvent.severity != "info",
                    ),
                    or_(
                        ActivityEvent.kind != "command_center.report",
                        ActivityEvent.severity != "info",
                        and_(
                            ActivityEvent.payload_json[
                                "report_kind"
                            ].astext.is_distinct_from("progress"),
                            ActivityEvent.payload_json[
                                "report_kind"
                            ].astext.is_distinct_from("pending_approval"),
                        ),
                    ),
                )
                .order_by(ActivityEvent.created_at.desc(), ActivityEvent.id.desc())
                .limit(25)
            ).all()
        )
        latest_sync = db_session.scalar(
            select(ActivityEvent)
            .where(
                ActivityEvent.space_id == principal.space_id,
                ActivityEvent.kind == "board.synced",
                ActivityEvent.severity == "info",
            )
            .order_by(ActivityEvent.created_at.desc())
            .limit(1)
        )
        if latest_sync is not None:
            recent_rows.append(latest_sync)
        recent_rows.sort(
            key=lambda r: r.created_at or datetime.min.replace(tzinfo=timezone.utc)
        )
        initial_events = [serialize_activity(row) for row in recent_rows]
        initial_cursor = datetime.now(timezone.utc) - timedelta(seconds=2)
        space_id = principal.space_id

    async def event_generator():
        yield _sse_frame(
            "hello",
            {
                "space_id": str(space_id),
                "recent_count": len(initial_events),
            },
        )
        seen_order: deque[str] = deque()
        seen_ids: set[str] = set()
        last_seen_db = (initial_cursor, UUID(int=0))

        def _remember(ev_id_raw: Any) -> bool:
            ev_key = str(ev_id_raw or "")
            if ev_key:
                if ev_key in seen_ids:
                    return False
                seen_ids.add(ev_key)
                seen_order.append(ev_key)
                while len(seen_order) > 300:
                    old_key = seen_order.popleft()
                    seen_ids.discard(old_key)
            return True

        for item in initial_events:
            _remember(item.get("id"))
            yield _sse_frame("activity", item)

        if once:
            return

        sub = event_broker.subscribe(space_id)
        pending_read = asyncio.create_task(sub.__anext__())
        keepalive_ticks = 0
        try:
            while True:
                if await request.is_disconnected():
                    return
                if pending_read.done():
                    try:
                        item = pending_read.result()
                    except StopAsyncIteration:
                        return
                    pending_read = asyncio.create_task(sub.__anext__())
                    if not _remember(item.get("id")):
                        continue
                    yield _sse_frame("activity", item)
                    continue
                try:
                    await asyncio.wait_for(asyncio.shield(pending_read), timeout=4.0)
                except asyncio.TimeoutError:
                    pass
                except StopAsyncIteration:
                    return
                else:
                    continue

                # Cross-process DB bridge: pick up events emitted by separate governor worker process
                new_items: list[dict[str, Any]] = []
                try:
                    with Session(engine, expire_on_commit=False) as poll_sess:
                        poll_sess.execute(
                            text("SELECT set_config('apex.space_id', :sid, true)"),
                            {"sid": str(space_id)},
                        )
                        rows = list(
                            poll_sess.scalars(
                                select(ActivityEvent)
                                .where(
                                    ActivityEvent.space_id == space_id,
                                    tuple_(ActivityEvent.created_at, ActivityEvent.id)
                                    > last_seen_db,
                                    or_(
                                        ActivityEvent.kind != "command_center.report",
                                        ActivityEvent.severity != "info",
                                        and_(
                                            ActivityEvent.payload_json[
                                                "report_kind"
                                            ].astext.is_distinct_from("progress"),
                                            ActivityEvent.payload_json[
                                                "report_kind"
                                            ].astext.is_distinct_from(
                                                "pending_approval"
                                            ),
                                        ),
                                    ),
                                )
                                .order_by(
                                    ActivityEvent.created_at.asc(),
                                    ActivityEvent.id.asc(),
                                )
                                .limit(50)
                            ).all()
                        )
                        new_items = [serialize_activity(r) for r in rows]
                        if rows:
                            last_seen_db = (rows[-1].created_at, rows[-1].id)
                except Exception:
                    new_items = []

                emitted_any = False
                for item in new_items:
                    if not _remember(item.get("id")):
                        continue
                    yield _sse_frame("activity", item)
                    emitted_any = True

                keepalive_ticks += 1
                if not emitted_any and keepalive_ticks >= 5:
                    keepalive_ticks = 0
                    yield ": keepalive\n\n"
        finally:
            if not pending_read.done():
                pending_read.cancel()
            with suppress(asyncio.CancelledError, StopAsyncIteration):
                await pending_read
            await sub.aclose()

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


# ---------------------------------------------------------------------------
# KB Curator Endpoints (L3 P0-3)
# ---------------------------------------------------------------------------


class ApproveCurationBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code_fingerprint: dict[str, Any] | str | None = None
    when_to_apply: str | None = Field(default=None, max_length=400)
    when_not_to_apply: str | None = Field(default=None, max_length=400)
    statement: str | None = Field(default=None, max_length=600)
    boundary: str | None = Field(default=None, max_length=400)
    note: str = Field(default="", max_length=500)


class DismissCurationBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    note: str = Field(default="", max_length=500)


class ProposeKbCurationBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    op_slug: str = Field(min_length=1, max_length=80)
    statement: str = Field(min_length=1, max_length=600)
    category: str = Field(default="optimization", max_length=40)
    predicate: str = Field(default="", max_length=80)
    effect: str = Field(default="improvement", max_length=32)
    scope: dict[str, Any] | None = None
    run_id: UUID | None = None
    probe_id: UUID | None = None
    code_fingerprint: dict[str, Any] | str | None = None
    when_to_apply: str = Field(default="", max_length=400)
    when_not_to_apply: str = Field(default="", max_length=400)
    mechanism_tags: list[str] | None = None
    q1_q4: dict[str, str] | None = None


@router.post("/kb/curation-propose", status_code=201)
def propose_kb_curation_item(
    body: ProposeKbCurationBody,
    session: Database,
    principal: Contributor,
):
    from app.platform import kb_curator

    return _call_service(
        session,
        kb_curator.enqueue_from_mcp_propose,
        session,
        principal.space_id,
        op_slug=body.op_slug,
        category=body.category,
        statement=body.statement,
        predicate=body.predicate,
        effect=body.effect,
        scope=body.scope,
        run_id=body.run_id,
        probe_id=body.probe_id,
        code_fingerprint=body.code_fingerprint,
        when_to_apply=body.when_to_apply,
        when_not_to_apply=body.when_not_to_apply,
        mechanism_tags=body.mechanism_tags,
        q1_q4=body.q1_q4,
        actor_name=_actor_name(principal),
        principal=principal,
        auto_publish=True,
        commit=True,
    )


_KB_ENFORCEMENT_ORDER = {
    "hard_ban": 0,
    "protected_rule": 1,
    "conditional_warn": 2,
    "advice": 3,
}


@router.get("/kb/entries")
def list_published_kb_entries(
    session: Database,
    principal: Reader,
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=1000, ge=1, le=1000),
):
    from app.publisher.service import get_head, load_snapshot

    def _load() -> dict[str, Any]:
        head = get_head(session, principal.space_id)
        if head.head_seq <= 0:
            return {
                "release_seq": 0,
                "invalidation_epoch": head.invalidation_epoch,
                "total": 0,
                "offset": offset,
                "limit": limit,
                "has_more": False,
                "items": [],
            }
        entries = load_snapshot(session, principal.space_id, release_seq=head.head_seq)
        serialized = [
            {
                "entry_id": str(entry.entry_id),
                "revision": int(entry.revision),
                "grade": entry.grade,
                "enforcement": entry.enforcement,
                "evidence_count": len(entry.evidence_ids),
                "payload": entry.payload,
            }
            for entry in entries
        ]

        def _sort_key(item: dict[str, Any]) -> tuple[int, str]:
            payload = item["payload"] if isinstance(item["payload"], dict) else {}
            claim = (
                payload.get("claim") if isinstance(payload.get("claim"), dict) else {}
            )
            anchor = (
                payload.get("legacy_id") or claim.get("subject") or item["entry_id"]
            )
            return (
                _KB_ENFORCEMENT_ORDER.get(str(item["enforcement"]), 9),
                str(anchor).lower(),
            )

        serialized.sort(key=_sort_key)
        page = serialized[offset : offset + limit]
        return {
            "release_seq": int(head.head_seq),
            "invalidation_epoch": int(head.invalidation_epoch),
            "total": len(serialized),
            "offset": offset,
            "limit": limit,
            "has_more": (offset + len(page)) < len(serialized),
            "items": page,
        }

    return _call_service(session, _load)


@router.get("/kb/curation-queue")
def list_kb_curation_queue(
    session: Database,
    principal: Reader,
    status: str | None = Query(default=None, max_length=32),
    curation_kind: str | None = Query(default=None, max_length=40),
    op_slug: str | None = Query(default=None, max_length=80),
    limit: int = Query(default=50, ge=1, le=200),
):
    from app.platform import kb_curator

    items = _call_service(
        session,
        kb_curator.list_curation_items,
        session,
        principal.space_id,
        status=status,
        curation_kind=curation_kind,
        op_slug=op_slug,
        limit=limit,
    )
    return {"items": items}


@router.post("/kb/curation-queue/{item_id}/approve")
def approve_kb_curation_item(
    item_id: UUID,
    body: ApproveCurationBody,
    request: Request,
    session: Database,
    principal: Maintainer,
):
    from app.errors import request_id as get_req_id
    from app.platform import kb_curator

    return _call_service(
        session,
        kb_curator.approve_curation_item,
        session,
        principal,
        item_id,
        code_fingerprint=body.code_fingerprint,
        when_to_apply=body.when_to_apply,
        when_not_to_apply=body.when_not_to_apply,
        statement=body.statement,
        boundary=body.boundary,
        note=body.note,
        request_id=get_req_id(request),
        commit=True,
    )


@router.post("/kb/curation-queue/{item_id}/dismiss")
def dismiss_kb_curation_item(
    item_id: UUID,
    body: DismissCurationBody,
    session: Database,
    principal: Maintainer,
):
    from app.platform import kb_curator

    return _call_service(
        session,
        kb_curator.dismiss_curation_item,
        session,
        principal.space_id,
        item_id,
        reviewer_name=_actor_name(principal),
        note=body.note,
        commit=True,
    )


@router.post("/kb/curation-runs")
def trigger_kb_curation_run(
    session: Database,
    principal: Maintainer,
):
    from app.platform import kb_curator

    return _call_service(
        session,
        kb_curator.run_periodic_curation_scan,
        session,
        principal.space_id,
        commit=True,
    )
