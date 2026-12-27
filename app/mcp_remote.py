"""Remote Streamable HTTP MCP Server mounted on FastAPI at `/api/mcp`.

Authenticates agent credentials and MCP OAuth access tokens before applying
PostgreSQL RLS and the material policy to workflow tools and skill resources.
"""

from __future__ import annotations

import asyncio
import json
import math
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import UUID

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from sqlalchemy import func, select, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from app import mcp_oauth
from app.auth import Principal, token_digest
from app.errors import ApiError
from app.models import AgentCredential
from app.platform import commander, probes, workflow
from app.platform.probe_plans import Ledger
from app.platform.probe_protocol import Preview, Save
from app.platform.probe_protocol import Request as ProbeRequest
from app.platform.research import ledger
from app.platform.research.schema import Lookup
from app.platform.skill_engine import (
    get_active_overlay,
    read_contest_kit_markdown,
    read_core_skill,
    read_probe_markdown,
)
from app.publisher.models import ReleaseHead
from app.publisher.schemas import SearchContext, SearchRequest
from app.publisher.search import search_entries

_NON_TERMINAL_DECISIONS = frozenset(
    {
        "pending",
        "running",
        "evaluating",
        "queued_eval",
        "queued_probe",
        "queued_main",
    }
)
_SEARCH_CONTEXT_FIELDS = frozenset(
    {
        "soc",
        "arch",
        "cann",
        "operator",
        "family",
        "dtype",
        "format",
        "layout",
        "total_bytes",
        "shape",
        "params",
        "error_codes",
        "purpose",
    }
)

_mcp_context: ContextVar[tuple[Engine, Principal] | None] = ContextVar(
    "_mcp_context", default=None
)
_ACTIVE_MCP_STREAMS: dict[tuple[UUID, UUID], int] = {}
_MCP_CONNECT_EVENT_TS: dict[tuple[UUID, UUID], float] = {}
_MCP_CONNECT_COOLDOWN_SEC = 600.0


def _maybe_emit_mcp_connected(
    engine: Engine,
    principal: Principal,
    *,
    user_agent: str,
    endpoint: str,
) -> None:
    """Emit at most one ``agent.mcp_connected`` live activity event per agent every 10 minutes."""
    key = (principal.space_id, principal.agent_id)
    now_mono = time.monotonic()
    prev_ts = _MCP_CONNECT_EVENT_TS.get(key)
    if prev_ts is not None and (now_mono - prev_ts) < _MCP_CONNECT_COOLDOWN_SEC:
        return
    _MCP_CONNECT_EVENT_TS[key] = now_mono

    try:
        from app.platform.events import emit_activity
        from app.platform.models import ActivityEvent

        ua_clean = (user_agent or "MCP Client").strip()[:80]
        agent_str = str(principal.agent_id)
        cutoff = datetime.now(timezone.utc) - timedelta(
            seconds=_MCP_CONNECT_COOLDOWN_SEC
        )
        with Session(engine, expire_on_commit=False) as ev_session:
            ev_session.execute(
                text(
                    "SELECT set_config('apex.space_id', :space, true), "
                    "set_config('apex.team_id', :team, true)"
                ),
                {"space": str(principal.space_id), "team": str(principal.team_id)},
            )
            recent_rows = list(
                ev_session.scalars(
                    select(ActivityEvent)
                    .where(
                        ActivityEvent.space_id == principal.space_id,
                        ActivityEvent.kind == "agent.mcp_connected",
                        ActivityEvent.created_at >= cutoff,
                    )
                    .order_by(ActivityEvent.created_at.desc())
                    .limit(30)
                ).all()
            )
            if any(
                isinstance(r.payload_json, dict)
                and str(r.payload_json.get("agent_id") or "") == agent_str
                for r in recent_rows
            ):
                return
            emit_activity(
                ev_session,
                space_id=principal.space_id,
                op_slug=None,
                actor_name=_actor_label(principal),
                kind="agent.mcp_connected",
                severity="info",
                summary=f"Agent 已接入 MCP（{ua_clean}）",
                payload={
                    "agent_id": agent_str,
                    "user_agent": ua_clean,
                    "endpoint": endpoint[:80],
                },
            )
            ev_session.commit()
    except Exception:
        pass


def get_active_mcp_stream_agent_ids(space_id: UUID) -> set[str]:
    """Return agent credential UUID strings currently holding an open /api/mcp stream."""
    return {
        str(agent_id)
        for (sid, agent_id), count in list(_ACTIVE_MCP_STREAMS.items())
        if sid == space_id and count > 0
    }


mcp_server = FastMCP(
    "Ascend Apex Platform",
    stateless_http=True,
    json_response=True,
    streamable_http_path="/",
    transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
)


def _parse_uuid(raw: str, label: str) -> UUID:
    try:
        return UUID(str(raw).strip())
    except (ValueError, TypeError, AttributeError) as exc:
        raise ToolError(f"INVALID_{label.upper()}: expected UUID, got {raw!r}") from exc


def _actor_label(principal: Principal) -> str:
    return (
        principal.display_name
        or principal.username
        or f"agent-{str(principal.agent_id)[:8]}"
    )[:80]


def _call_workflow(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    try:
        return fn(*args, **kwargs)
    except ApiError as exc:
        raise ToolError(f"{exc.code}: {exc.message}") from exc
    except FileExistsError as exc:
        raise ToolError(f"CONFLICT: {exc}") from exc
    except ValueError as exc:
        raise ToolError(f"INVALID_REQUEST: {exc}") from exc


@contextmanager
def _scoped_session(
    required_scope: str | None = "knowledge:read",
) -> Iterator[tuple[Session, Principal]]:
    ctx = _mcp_context.get()
    if ctx is None:
        raise ToolError("UNAUTHENTICATED: missing MCP request authentication context")
    engine, principal = ctx
    from app.platform.material_policy import authorize

    try:
        authorize(principal, "mcp", channel="mcp")
    except ApiError as exc:
        raise ToolError(exc.code) from None
    if required_scope and required_scope not in principal.scopes:
        raise ToolError(f"FORBIDDEN: missing required scope '{required_scope}'")
    with Session(engine, expire_on_commit=False) as session:
        session.execute(
            text(
                "SELECT set_config('apex.space_id', :space, true), "
                "set_config('apex.team_id', :team, true)"
            ),
            {"space": str(principal.space_id), "team": str(principal.team_id)},
        )
        try:
            yield session, principal
            session.commit()
        except Exception:
            session.rollback()
            raise


def _extract_header(scope: dict[str, Any], name: bytes) -> str:
    target = name.lower()
    for raw_key, raw_val in scope.get("headers") or ():
        if raw_key.lower() == target:
            try:
                return raw_val.decode("latin-1")
            except Exception:
                return ""
    return ""


async def _send_json_error(
    send: Any, status_code: int, code: str, message: str, *, invalid: bool = False
) -> None:
    body = json.dumps({"code": code, "message": message}).encode("utf-8")
    headers = [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(body)).encode("ascii")),
        (b"cache-control", b"no-store"),
    ]
    if status_code == 401:
        headers.append(
            (b"www-authenticate", mcp_oauth.challenge(invalid).encode("ascii"))
        )
    await send(
        {
            "type": "http.response.start",
            "status": status_code,
            "headers": headers,
        }
    )
    await send({"type": "http.response.body", "body": body, "more_body": False})


class AuthenticatedMcpApp:
    """Validate both Bearer credential types before entering FastMCP."""

    def __init__(
        self,
        inner_app: Any,
        app_state_getter: Callable[[], Any],
    ) -> None:
        self._inner_app = inner_app
        self._app_state_getter = app_state_getter

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self._inner_app(scope, receive, send)
            return

        auth_header = _extract_header(scope, b"authorization").strip()
        scheme, _, token = auth_header.partition(" ")
        if (
            scheme.lower() != "bearer"
            or not token.startswith(("apx_", mcp_oauth.ACCESS_PREFIX))
            or not 40 <= len(token) <= 128
            or not token.isascii()
        ):
            await _send_json_error(
                send,
                401,
                "UNAUTHENTICATED",
                "A valid MCP Bearer credential is required",
                invalid=bool(auth_header),
            )
            return

        state = self._app_state_getter()
        engine: Engine | None = getattr(state, "database_engine", None)
        if engine is None:
            await _send_json_error(
                send,
                503,
                "SERVICE_UNAVAILABLE",
                "Database engine is not initialized",
            )
            return

        digest = token_digest(token)
        principal: Principal | None = None
        try:
            with Session(engine, expire_on_commit=False) as auth_session:
                if token.startswith(mcp_oauth.ACCESS_PREFIX):
                    principal = mcp_oauth.resolve_access(auth_session, digest)
                else:
                    auth_session.execute(
                        text("SELECT set_config('apex.token_hash', :digest, true)"),
                        {"digest": digest},
                    )
                    credential = auth_session.scalar(
                        select(AgentCredential).where(
                            AgentCredential.token_hash == digest,
                            AgentCredential.revoked_at.is_(None),
                            AgentCredential.expires_at > func.now(),
                        )
                    )
                    if credential is not None:
                        auth_session.execute(
                            text(
                                "SELECT set_config('apex.space_id', :space, true), "
                                "set_config('apex.team_id', :team, true)"
                            ),
                            {
                                "space": str(credential.space_id),
                                "team": str(credential.team_id),
                            },
                        )
                        principal = Principal(
                            agent_id=credential.id,
                            space_id=credential.space_id,
                            team_id=credential.team_id,
                            scopes=frozenset(credential.scopes),
                            user_id=credential.owner_user_id,
                            display_name=credential.label,
                            auth_method="token",
                        )
        except ApiError as exc:
            await _send_json_error(send, 403, exc.code, "Material access denied")
            return
        except Exception:
            await _send_json_error(
                send,
                503,
                "SERVICE_UNAVAILABLE",
                "Unable to verify credential against database",
            )
            return

        if principal is None:
            await _send_json_error(
                send,
                401,
                "UNAUTHENTICATED",
                "Invalid, expired, or revoked MCP credential",
                invalid=True,
            )
            return

        from app.auth import credential_guard
        from app.platform.material_policy import response_guard

        try:
            guard = response_guard(principal, "mcp", "mcp")
            scope.setdefault("state", {})["material_guard"] = credential_guard(
                engine, principal, digest, guard
            )
        except ApiError as exc:
            await _send_json_error(send, 403, exc.code, "Material access denied")
            return
        # Best-effort connection telemetry touch (never blocks MCP call)
        try:
            fwd = _extract_header(scope, b"x-forwarded-for").split(",")[0].strip()
            client_pair = scope.get("client")
            ip = (fwd or (str(client_pair[0]) if client_pair else ""))[:64]
            ua = _extract_header(scope, b"user-agent")[:200]
            with engine.begin() as conn:
                conn.execute(
                    text("SELECT hub_touch_agent_connection(:cid, :ip, :ua, :ep)"),
                    {
                        "cid": principal.agent_id,
                        "ip": ip,
                        "ua": ua,
                        "ep": f"{scope.get('method', 'POST')} /api/mcp",
                    },
                )
            _maybe_emit_mcp_connected(
                engine,
                principal,
                user_agent=ua,
                endpoint=f"{scope.get('method', 'POST')} /api/mcp",
            )
        except Exception:
            pass

        forward_scope = scope
        if not scope.get("path"):
            forward_scope = {**scope, "path": "/"}

        ctx_token = _mcp_context.set((engine, principal))
        stream_key = (principal.space_id, principal.agent_id)
        is_stream = str(scope.get("method", "")).upper() == "GET"
        if is_stream:
            _ACTIVE_MCP_STREAMS[stream_key] = _ACTIVE_MCP_STREAMS.get(stream_key, 0) + 1

        # P1-3: Periodic SSE keepalive comments (: keepalive\n\n every 15s) on BOTH GET and POST
        # text/event-stream responses to prevent Caddy/NAT idle disconnects & intermittent EOF
        sse_lock = asyncio.Lock()
        sse_started = False
        sse_closed = False
        keepalive_task: asyncio.Task[None] | None = None

        async def _send_with_keepalive(message: dict[str, Any]) -> None:
            nonlocal sse_started, sse_closed, keepalive_task
            msg_type = message.get("type")
            if msg_type == "http.response.start":
                headers = message.get("headers") or []
                is_sse = any(
                    k.lower() == b"content-type" and b"text/event-stream" in v.lower()
                    for k, v in headers
                )
                await send(message)
                if is_sse:
                    sse_started = True

                    async def _heartbeat() -> None:
                        while not sse_closed:
                            await asyncio.sleep(15.0)
                            if sse_closed:
                                break
                            async with sse_lock:
                                if sse_closed:
                                    break
                                try:
                                    await send(
                                        {
                                            "type": "http.response.body",
                                            "body": b": keepalive\n\n",
                                            "more_body": True,
                                        }
                                    )
                                except Exception:
                                    break

                    keepalive_task = asyncio.create_task(_heartbeat())
                return
            if msg_type == "http.response.body" and sse_started:
                async with sse_lock:
                    if not message.get("more_body", False):
                        sse_closed = True
                    await send(message)
                return
            await send(message)

        try:
            await self._inner_app(forward_scope, receive, _send_with_keepalive)
        finally:
            sse_closed = True
            if keepalive_task is not None and not keepalive_task.done():
                keepalive_task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await keepalive_task
            if is_stream:
                rem = _ACTIVE_MCP_STREAMS.get(stream_key, 1) - 1
                if rem <= 0:
                    _ACTIVE_MCP_STREAMS.pop(stream_key, None)
                else:
                    _ACTIVE_MCP_STREAMS[stream_key] = rem
            _mcp_context.reset(ctx_token)


def create_mcp_asgi_app(app_state_getter: Callable[[], Any]) -> AuthenticatedMcpApp:
    """Create the authenticated Streamable HTTP MCP ASGI app and initialize session manager."""
    inner_app = mcp_server.streamable_http_app()
    return AuthenticatedMcpApp(inner_app, app_state_getter)


# ---------------------------------------------------------------------------
# 8 Coarse-Grained Workflow Tools (Single Source of Truth: app.platform.workflow)
# ---------------------------------------------------------------------------


def _normalize_wf_response(
    payload: dict[str, Any],
    *,
    ok: bool = True,
    probe_id: str | None = None,
    run_id: str | None = None,
    error_code: str | None = None,
) -> dict[str, Any]:
    """Guarantee top-level ``ok``, ``probe_id``, ``run_id``, ``error_code`` on wf_* responses (P1-3)."""
    resolved_probe_id = probe_id if probe_id is not None else payload.get("probe_id")
    if not resolved_probe_id:
        for nested_key in ("probe", "existing_record", "in_flight_record"):
            nested = payload.get(nested_key)
            if isinstance(nested, dict) and nested.get("id"):
                resolved_probe_id = str(nested["id"])
                break
    resolved_run_id = run_id if run_id is not None else payload.get("run_id")
    resolved_err = error_code if error_code is not None else payload.get("error_code")
    resolved_ok = bool(payload.get("ok", ok)) and not resolved_err
    return {
        **payload,
        "ok": resolved_ok,
        "probe_id": str(resolved_probe_id) if resolved_probe_id else None,
        "run_id": str(resolved_run_id) if resolved_run_id else None,
        "error_code": str(resolved_err) if resolved_err else None,
    }


def _best_effort_touch_leases(
    session: Session,
    principal: Principal,
    op_slug: str | None = None,
) -> None:
    """Silently renew caller's active leases inside an isolated savepoint (never fails read/write tools)."""
    if principal.auth_method == "oauth" and mcp_oauth.WRITE not in principal.scopes:
        return
    try:
        with session.begin_nested():
            workflow.touch_agent_leases(
                session,
                principal.space_id,
                agent_id=str(principal.agent_id),
                op_slug=op_slug,
            )
    except Exception:
        pass


@mcp_server.tool()
def wf_get_op_overview(
    op_slug: str | None = None,
    compact: bool = True,
) -> dict[str, Any]:
    """Return workflow overview for one operator or the ROI-ranked team operator summary (compact by default to save context)."""
    with _scoped_session() as (session, principal):
        if op_slug:
            _best_effort_touch_leases(session, principal, op_slug=op_slug)
        result = _call_workflow(
            workflow.get_op_overview,
            session,
            principal.space_id,
            op_slug=op_slug,
            read_only=principal.auth_method == "oauth"
            and mcp_oauth.WRITE not in principal.scopes,
        )
        ops = list(result.get("ops") or [])
        recommended = next(
            (
                item["op_slug"]
                for item in ops
                if item.get("bench_mode") != "HALT_FOR_HUMAN"
            ),
            ops[0]["op_slug"] if ops else None,
        )
        commander_block = (
            commander.get_commander_block(
                session, principal.space_id, op_slug, compact=compact
            )
            if op_slug
            else None
        )
        if compact:
            raw_kpi = dict(result.get("kpi") or {})
            raw_kpi.pop("rank_history", None)
            if op_slug:
                raw_kpi.pop("leaderboard_top", None)
            raw_events = list(result.get("recent_events") or [])
            compact_events = [
                {
                    "at": ev.get("created_at"),
                    "kind": ev.get("kind"),
                    "severity": ev.get("severity"),
                    "op_slug": ev.get("op_slug"),
                    "summary": str(ev.get("summary") or "")[:180],
                }
                for ev in raw_events[:8]
                if isinstance(ev, dict)
            ]
            return _normalize_wf_response(
                {
                    "space_id": str(principal.space_id),
                    "kpi": raw_kpi,
                    "operators": ops,
                    "recommended_op_slug": recommended,
                    "recent_events": compact_events,
                    **({"commander_block": commander_block} if commander_block else {}),
                }
            )
        return _normalize_wf_response(
            {
                **result,
                "space_id": str(principal.space_id),
                "operators": ops,
                "recommended_op_slug": recommended,
                **({"commander_block": commander_block} if commander_block else {}),
            }
        )


@mcp_server.tool()
def wf_claim_task(
    op_slug: str | None = None,
    prefer_bucket: str | None = None,
    client_skill_version: str = "1.0.0",
    client_contest_kit_version: str = "",
    client_contest_kit_sha256: str = "",
    handoff_ack: str = "",
    lease_minutes: int | None = None,
) -> dict[str, Any]:
    """Claim an exclusive bucket lease (default 90m; configurable 30..180m) with skill/contest-kit version handshake and FORCE_HANDOFF gate.

    Pass local contest-kit version/sha256 (from ~/.gemini/config/skills/ascendc-op-contest-kit/.apex_skill_meta.json,
    or 'none' if not installed yet) so Hub returns INSTALL_REQUIRED / UPGRADE_REQUIRED / UP_TO_DATE.
    If FORCE_HANDOFF is active for your current lease, pass handoff_ack (>=10 chars) summarizing reset/handoff.
    """
    with _scoped_session("proposals:write") as (session, principal):
        from app.platform.material_policy import authorize

        try:
            authorize(principal, "workflow_claim_task", channel="mcp")
        except ApiError as exc:
            raise ToolError(exc.code) from None
        res = _call_workflow(
            workflow.claim_task,
            session,
            principal.space_id,
            user_id=principal.user_id,
            actor_name=_actor_label(principal),
            agent_id=str(principal.agent_id),
            op_slug=op_slug,
            prefer_bucket=prefer_bucket,
            client_skill_version=client_skill_version,
            client_contest_kit_version=client_contest_kit_version,
            client_contest_kit_sha256=client_contest_kit_sha256,
            handoff_ack=handoff_ack,
            defer_source_materialize=True,
            lease_minutes=lease_minutes,
        )
        target_op = res.get("op_slug") or op_slug
        cmd_block = (
            commander.get_commander_block(
                session, principal.space_id, str(target_op), compact=True
            )
            if target_op
            else None
        )
    snap_id, new_sha = workflow.finalize_deferred_kb_audit(res)
    if snap_id and new_sha:
        try:
            with _scoped_session("proposals:write") as (cache_session, cache_principal):
                workflow.persist_materialized_sha256(
                    cache_session, cache_principal.space_id, snap_id, new_sha
                )
        except Exception:
            pass
    return _normalize_wf_response(
        {
            **res,
            "claimed": res.get("status") == "CLAIMED",
            **({"commander_block": cmd_block} if cmd_block else {}),
        }
    )


def _compact_report_text(raw: str, max_chars: int = 360) -> str:
    """Normalize downstream report text into a clean compact summary without raw log bloat."""
    lines = [ln.strip() for ln in (raw or "").splitlines() if ln.strip()]
    joined = " | ".join(lines)
    return joined[:max_chars]


@mcp_server.tool()
def wf_heartbeat(
    task_id: str,
    progress_note: str = "",
    fulfilled_directive_ids: list[str] | None = None,
    frontier: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Extend an active bucket lease, optionally sync structured local frontier state (opt_tag, active_direction, local_metrics, momentum, recent_wins, recent_dead_ends, need_help), and check base_rev/commander_block. Keep progress_note a distilled <=80-token summary (no raw logs)."""
    bucket_uuid = _parse_uuid(task_id, "task_id")
    clean_note = _compact_report_text(progress_note, max_chars=280)
    fulfill_uuids = [
        _parse_uuid(d, "fulfilled_directive_ids")
        for d in (fulfilled_directive_ids or [])
        if str(d).strip()
    ]
    with _scoped_session("proposals:write") as (session, principal):
        res = _call_workflow(
            workflow.heartbeat_task,
            session,
            principal.space_id,
            task_id=bucket_uuid,
            agent_id=str(principal.agent_id),
            progress_note=clean_note,
            frontier=frontier if isinstance(frontier, dict) else None,
        )
        target_op = res.get("op_slug")
        auto_fulfilled: list[str] = []
        if fulfill_uuids and target_op:
            auto_fulfilled = commander.auto_fulfill_directives(
                session,
                principal.space_id,
                op_slug=str(target_op),
                directive_ids=fulfill_uuids,
                kinds={"REDIRECT", "REQUEST_PROBE"},
                reason=clean_note or "Agent 心跳回报指令已完成",
                actor_name=_actor_label(principal),
            )
        cmd_block = (
            commander.get_commander_block(
                session, principal.space_id, str(target_op), compact=True
            )
            if target_op
            else None
        )
        return _normalize_wf_response(
            {
                "ok": True,
                **res,
                **(
                    {"auto_fulfilled_directives": auto_fulfilled}
                    if auto_fulfilled
                    else {}
                ),
                **({"commander_block": cmd_block} if cmd_block else {}),
            }
        )


@mcp_server.tool()
def wf_sync_frontier(
    op_slug: str,
    opt_tag: str = "",
    active_direction: str | None = None,
    active_hypothesis: str | None = None,
    msprof_bottleneck: str | None = None,
    local_metrics: dict[str, Any] | None = None,
    momentum: str = "",
    recent_wins: list[Any] | None = None,
    recent_dead_ends: list[str] | None = None,
    need_help: str | None = None,
    summary: str | None = None,
    file_overrides: dict[str, str] | None = None,
    diff_patch: str = "",
    parent_rev: int | None = None,
    task_id: str | None = None,
) -> dict[str, Any]:
    """Sync live local AI optimization frontier and optional lightweight working_rev code checkpoint (is_golden=False) so Hub & AI Commander stay aligned with local progress without touching golden base_rev."""
    task_uuid = _parse_uuid(task_id, "task_id") if task_id else None
    with _scoped_session("proposals:write") as (session, principal):
        res = _call_workflow(
            workflow.sync_local_frontier,
            session,
            principal.space_id,
            op_slug=op_slug,
            agent_id=str(principal.agent_id),
            actor_name=_actor_label(principal),
            user_id=principal.user_id,
            opt_tag=opt_tag,
            active_direction=active_direction,
            active_hypothesis=active_hypothesis,
            msprof_bottleneck=msprof_bottleneck,
            local_metrics=local_metrics if isinstance(local_metrics, dict) else None,
            momentum=momentum,
            recent_wins=recent_wins if isinstance(recent_wins, list) else None,
            recent_dead_ends=(
                recent_dead_ends if isinstance(recent_dead_ends, list) else None
            ),
            need_help=need_help,
            summary=_compact_report_text(summary, max_chars=280)
            if summary is not None
            else None,
            file_overrides=file_overrides if isinstance(file_overrides, dict) else None,
            diff_patch=diff_patch or "",
            parent_rev=parent_rev,
            task_id=task_uuid,
        )
        cmd_block = commander.get_commander_block(
            session, principal.space_id, str(res["op_slug"]), compact=True
        )
        return _normalize_wf_response(
            {
                "ok": True,
                **res,
                "commander_block": cmd_block,
            }
        )


@mcp_server.tool()
def wf_query_kb(
    scope: dict[str, Any] | None = None,
    query: str = "",
    limit: int = 20,
) -> dict[str, Any]:
    """Search the team's latest published Layer 1 knowledge release."""
    with _scoped_session() as (session, principal):
        head = session.get(ReleaseHead, principal.space_id)
        if head is None or head.head_seq is None or int(head.head_seq) <= 0:
            return {
                "release": 0,
                "items": [],
                "next_cursor": None,
                "message": "No Layer 1 knowledge release published yet",
            }

        raw_scope = scope if isinstance(scope, dict) else {}
        ctx_kwargs: dict[str, Any] = {}
        extra_params: dict[str, Any] = {}
        for key, value in raw_scope.items():
            if value is None:
                continue
            if key in _SEARCH_CONTEXT_FIELDS:
                ctx_kwargs[key] = value
            elif isinstance(value, (str, int, float)) and not isinstance(value, bool):
                extra_params[key] = value

        if extra_params:
            existing_params = (
                dict(ctx_kwargs.get("params") or {})
                if isinstance(ctx_kwargs.get("params"), dict)
                else {}
            )
            existing_params.update(extra_params)
            ctx_kwargs["params"] = existing_params

        try:
            context = SearchContext.model_validate(ctx_kwargs)
        except Exception:
            # Graceful fallback if caller supplies non-standard scope values
            context = SearchContext()

        safe_limit = max(1, min(int(limit or 20), 50))
        req = SearchRequest(
            release=int(head.head_seq),
            query=(query or "")[:500],
            context=context,
            limit=safe_limit,
            cursor=0,
        )
        result = search_entries(session, principal.space_id, req)
        return _normalize_wf_response(result.model_dump(mode="json"))


@mcp_server.tool()
def wf_submit_candidate(
    task_id: str,
    base_rev: int,
    diff_patch: str = "",
    hypothesis: str = "",
    strategy_tag: str = "",
    probe_id: str | None = None,
    target_signature: str = "",
    fulfilled_directive_ids: list[str] | None = None,
    request_id: str | None = None,
    experiment_key: str | None = None,
    force_retest: bool = False,
    order_id: str | None = None,
    mechanism_tags: list[str] | None = None,
    file_overrides: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Submit a single-variable diff patch (or file_overrides) on base_rev. Summarize hypothesis locally first (<=120 tok: '[PMU bottleneck] + [change] + [expected gain]'; never paste raw build/profiler logs). Pass optional order_id/mechanism_tags to bind & auto-close a CommandCenterTask, probe_id/target_signature to auto-close a reserved probe, or fulfilled_directive_ids to mark commander directives completed."""
    bucket_uuid = _parse_uuid(task_id, "task_id")
    probe_uuid = _parse_uuid(probe_id, "probe_id") if probe_id else None
    order_uuid = _parse_uuid(order_id, "order_id") if order_id else None
    fulfill_uuids = [
        _parse_uuid(d, "fulfilled_directive_ids")
        for d in (fulfilled_directive_ids or [])
        if str(d).strip()
    ]
    clean_hypothesis = _compact_report_text(hypothesis, max_chars=360)
    if not clean_hypothesis:
        raise ToolError(
            "HYPOTHESIS_REQUIRED: non-empty single-variable hypothesis is required"
        )

    with _scoped_session("proposals:write") as (session, principal):
        overlay = get_active_overlay(
            session, principal.space_id, for_probe_exploration=True
        )
        applied_rule_ids = list(overlay.get("applied_rule_ids") or [])
        res = _call_workflow(
            workflow.submit_candidate,
            session,
            principal.space_id,
            user_id=principal.user_id,
            actor_name=_actor_label(principal),
            agent_id=str(principal.agent_id),
            task_id=bucket_uuid,
            base_rev=int(base_rev),
            diff_patch=diff_patch,
            hypothesis=clean_hypothesis,
            strategy_tag=(strategy_tag or "").strip()[:80],
            applied_rule_ids=applied_rule_ids,
            probe_id=probe_uuid,
            target_signature=(target_signature or "").strip()[:160],
            request_id=(request_id or "").strip()[:160] or None,
            experiment_key=(experiment_key or "").strip()[:160] or None,
            force_retest=force_retest,
            command_task_id=order_uuid,
            mechanism_tags=mechanism_tags,
            file_overrides=file_overrides,
        )
        target_op = res.get("op_slug")
        auto_fulfilled: list[str] = []
        if fulfill_uuids and target_op and res.get("decision") == "queued_eval":
            auto_fulfilled = commander.auto_fulfill_directives(
                session,
                principal.space_id,
                op_slug=str(target_op),
                directive_ids=fulfill_uuids,
                kinds={"REDIRECT", "REQUEST_PROBE"},
                reason=f"已按指令提交候选（{strategy_tag or 'candidate'}）",
                actor_name=_actor_label(principal),
            )
        cmd_block = (
            commander.get_commander_block(
                session, principal.space_id, str(target_op), compact=True
            )
            if target_op
            else None
        )
        return _normalize_wf_response(
            {
                "accepted": res.get("decision") == "queued_eval",
                **res,
                "applied_rule_ids": applied_rule_ids,
                **(
                    {"auto_fulfilled_directives": auto_fulfilled}
                    if auto_fulfilled
                    else {}
                ),
                **({"commander_block": cmd_block} if cmd_block else {}),
            }
        )


@mcp_server.tool()
def wf_submit_probe_only(
    op_slug: str,
    base_rev: int,
    diff_patch: str = "",
    probe_kind: str = "shape_bisect",
    target_signature: str = "",
    hypothesis: str = "",
    directive_id: str | None = None,
    probe_id: str | None = None,
    parent_rev: int | None = None,
    file_overrides: dict[str, str] | None = None,
    paired_with_baseline: bool = False,
    force: bool = False,
    xray_spec: dict[str, Any] | None = None,
    problem_type: str = "P1",
    account_purpose: str = "probe_b_candidate",
) -> dict[str, Any]:
    """Submit explicit authorized probe materials strictly rooted on `probe_shell_rev` (skipping NPU rmit_bench). Under strict probe isolation, mainline `base_rev`/`parent_rev`, non-P1/P2/P6 `problem_type`, `probe_read_only`, `ab_verify`, empty templates, and patches exceeding `max_probe_added_lines` are rejected; pass `probe_shell_rev` from `commander_block.probe_isolation`. Automatically claims caller's own prior wf_reserve_probe reservation without IN_FLIGHT_WAIT self-lock."""
    did = _parse_uuid(directive_id, "directive_id") if directive_id else None
    pid = _parse_uuid(probe_id, "probe_id") if probe_id else None
    clean_hyp = _compact_report_text(hypothesis, max_chars=360)
    with _scoped_session("proposals:write") as (session, principal):
        res = _call_workflow(
            workflow.submit_probe_only,
            session,
            principal.space_id,
            user_id=principal.user_id,
            actor_name=_actor_label(principal),
            agent_id=str(principal.agent_id),
            op_slug=op_slug,
            base_rev=int(base_rev),
            diff_patch=diff_patch,
            probe_kind=probe_kind,
            target_signature=target_signature,
            hypothesis=clean_hyp,
            directive_id=did,
            probe_id=pid,
            parent_rev=int(parent_rev) if parent_rev is not None else None,
            file_overrides=file_overrides,
            paired_with_baseline=paired_with_baseline,
            force=force,
            xray_spec=xray_spec,
            problem_type=problem_type,
            account_purpose=account_purpose,
        )
        return _normalize_wf_response(res)


@mcp_server.tool()
def wf_gate_evaluate(
    op_slug: str,
    probe_kind: str = "shape_bisect",
    problem_type: str = "P1",
    account_purpose: str = "probe_b_candidate",
    snapshot_id: str | None = None,
    parent_rev: int | None = None,
    diff_patch: str = "",
    file_overrides: dict[str, str] | None = None,
    paired_with_main_baseline: bool = False,
    overwrite_impact: str = "unknown",
    human_confirmed: bool = False,
    diagnostic_budget: int = 0,
    recovery_budget: int = 0,
    recovery_target_rev: int | None = None,
    authorization_ref: str | None = None,
    expires_at: str | None = None,
) -> dict[str, Any]:
    """Run deterministic C01-C03 A/B probe classification gate and record an immutable redacted C03 audit entry (external_budget=0)."""
    from datetime import datetime

    from app.platform import probe_gate

    snap_uuid = _parse_uuid(snapshot_id, "snapshot_id") if snapshot_id else None
    exp_dt = None
    if expires_at:
        raw_exp = expires_at.strip()
        if raw_exp.endswith("Z"):
            raw_exp = raw_exp[:-1] + "+00:00"
        try:
            exp_dt = datetime.fromisoformat(raw_exp)
        except ValueError as exc:
            raise ToolError(f"INVALID_EXPIRES_AT: {exc}") from exc
    with _scoped_session("proposals:write") as (session, principal):
        res = _call_workflow(
            probe_gate.evaluate_gate,
            session,
            principal,
            op_slug=op_slug,
            probe_kind=probe_kind,
            problem_type=problem_type,
            account_purpose=account_purpose,
            snapshot_id=snap_uuid,
            parent_rev=int(parent_rev) if parent_rev is not None else None,
            diff_patch=diff_patch,
            file_overrides=file_overrides,
            paired_with_main_baseline=paired_with_main_baseline,
            overwrite_impact=overwrite_impact,
            human_confirmed=human_confirmed,
            diagnostic_budget=int(diagnostic_budget),
            recovery_budget=int(recovery_budget),
            recovery_target_rev=int(recovery_target_rev)
            if recovery_target_rev is not None
            else None,
            authorization_ref=authorization_ref,
            expires_at=exp_dt,
            record_audit=True,
        )
        return _normalize_wf_response(res)


@mcp_server.tool()
def wf_gate_audits(
    op_slug: str | None = None,
    limit: int = 20,
) -> dict[str, Any]:
    """Maintainer-only read of redacted C03 A/B probe gate audit entries (never exposes source code or secrets)."""
    from app.platform import probe_gate

    with _scoped_session("knowledge:read") as (session, principal):
        res = _call_workflow(
            probe_gate.list_gate_audits,
            session,
            principal,
            op_slug=op_slug,
            limit=max(1, min(200, int(limit))),
        )
        return _normalize_wf_response(res)


@mcp_server.tool()
def wf_poll_run(run_id: str) -> dict[str, Any]:
    """Poll evaluation status, gate telemetry, and judge verdict for an experiment run (silently renews active lease)."""
    run_uuid = _parse_uuid(run_id, "run_id")
    with _scoped_session() as (session, principal):
        res = _call_workflow(workflow.poll_run, session, principal.space_id, run_uuid)
        _best_effort_touch_leases(session, principal, op_slug=res.get("op_slug"))
        return _normalize_wf_response(
            {
                **res,
                "terminal": res.get("decision") not in _NON_TERMINAL_DECISIONS,
            }
        )


@mcp_server.tool()
def wf_report_calibration(
    op_slug: str,
    counterexample_spec: dict[str, Any],
    verified_rho: float,
    verified_tau: float | None = None,
) -> dict[str, Any]:
    """Report calibrated local benchmark correlation to clear CALIBRATE_BENCH mode."""
    if not isinstance(verified_rho, (int, float)) or isinstance(verified_rho, bool):
        raise ToolError("INVALID_RHO: verified_rho must be a finite float in [-1, 1]")
    rho_val = float(verified_rho)
    if not math.isfinite(rho_val) or not -1.0 <= rho_val <= 1.0:
        raise ToolError("INVALID_RHO: verified_rho must be in [-1.0, 1.0]")

    tau_val: float | None = None
    if verified_tau is not None:
        if not isinstance(verified_tau, (int, float)) or isinstance(verified_tau, bool):
            raise ToolError(
                "INVALID_TAU: verified_tau must be a finite float in [-1, 1]"
            )
        tau_val = float(verified_tau)
        if not math.isfinite(tau_val) or not -1.0 <= tau_val <= 1.0:
            raise ToolError("INVALID_TAU: verified_tau must be in [-1.0, 1.0]")

    if not isinstance(counterexample_spec, dict):
        raise ToolError("INVALID_SPEC: counterexample_spec must be a JSON object")

    with _scoped_session("proposals:write") as (session, principal):
        res = _call_workflow(
            workflow.report_calibration,
            session,
            principal.space_id,
            op_slug=op_slug,
            actor_name=_actor_label(principal),
            counterexample_spec=counterexample_spec,
            verified_rho=rho_val,
            verified_tau=tau_val,
        )
        return _normalize_wf_response(
            {
                "ok": True,
                "restored": res.get("bench_mode") == "NORMAL",
                **res,
            }
        )


@mcp_server.tool()
def wf_release_task(task_id: str, reason: str = "") -> dict[str, Any]:
    """Release an active bucket lease cleanly. Summarize reason as '[verified] | [blocker/root cause] | [next step]' (<=120 tok, no raw logs) for handoff."""
    bucket_uuid = _parse_uuid(task_id, "task_id")
    clean_reason = _compact_report_text(reason, max_chars=360)
    with _scoped_session("proposals:write") as (session, principal):
        agent_arg = (
            "" if "maintainer:write" in principal.scopes else str(principal.agent_id)
        )
        return _normalize_wf_response(
            _call_workflow(
                workflow.release_task,
                session,
                principal.space_id,
                task_id=bucket_uuid,
                agent_id=agent_arg,
                reason=clean_reason,
            )
        )


@mcp_server.tool()
def wf_query_probes(
    op_slug: str | None = None,
    review: probes.ReviewMode | None = None,
    research: Lookup | None = None,
    protocol_task_id: str | None = None,
) -> dict[str, Any]:
    """Query shared probe facts and recent records. Optional review='evidence' groups by linked receipt, not fact count.
    'log1p5_5_of_50' also models 5/50 equal-weight points under a historical log rule, not live scoring or hit evidence.
    Alternatively supply research with a scope to read the evidence index or frozen calculations without renewing leases.
    """
    with _scoped_session("knowledge:read") as (session, principal):
        if protocol_task_id is not None:
            if review or research or op_slug:
                raise ToolError("INVALID_REQUEST: use exactly one scoped query")
            history = _call_workflow(
                Ledger(
                    session,
                    principal,
                    _parse_uuid(protocol_task_id, "protocol_task_id"),
                ).history
            )
            return _normalize_wf_response(history)
        if research is not None:
            if review or (op_slug and research.scope.op_slug != op_slug):
                raise ToolError("INVALID_REQUEST: conflicting review mode or scope")
            return _normalize_wf_response(
                _call_workflow(ledger.query, session, principal.space_id, research)
            )
        if op_slug and review is None:
            _best_effort_touch_leases(session, principal, op_slug=op_slug)
        return _normalize_wf_response(
            _call_workflow(
                probes.query_probes,
                session,
                principal.space_id,
                op_slug=op_slug,
                review=review,
            )
        )


@mcp_server.tool()
def wf_reserve_probe(
    op_slug: str,
    target_signature: str,
    probe_kind: str | None = None,
    hypothesis: str = "",
    force: bool = False,
    directive_id: str | None = None,
    mechanism_tags: list[str] | None = None,
    override_ban: bool = False,
    environment: dict[str, Any] | None = None,
    protocol: Preview | Save | ProbeRequest | None = None,
) -> dict[str, Any]:
    """Reserve a probe before submitting; enforces BAN_HYPOTHESIS gates, reuses completed facts (DUPLICATE_REUSED), or merges in-flight probes (IN_FLIGHT_WAIT)."""
    clean_hyp = _compact_report_text(hypothesis, max_chars=360)
    did = _parse_uuid(directive_id, "directive_id") if directive_id else None
    with _scoped_session("proposals:write") as (session, principal):
        if protocol is not None:
            if any(
                (
                    directive_id,
                    force,
                    override_ban,
                    environment,
                    mechanism_tags,
                    hypothesis,
                )
            ):
                raise ToolError(
                    "INVALID_REQUEST: do not mix legacy execution flags and protocol"
                )
            service = Ledger(session, principal, protocol.task_id)
            if isinstance(protocol, ProbeRequest):
                row = service.find("save", protocol.task_id, protocol.revision)
                if not row:
                    raise ToolError("PLAN_NOT_FOUND")
                service.authorize_reader(row)
                brief = Save.model_validate(row.payload["document"]).brief
            else:
                brief = protocol.brief
            if (
                brief.scope.op_slug != op_slug
                or brief.target_signature != target_signature
                or (probe_kind and probe_kind != brief.probe_kind)
            ):
                raise ToolError("INVALID_REQUEST: task scope mismatch")
            return _normalize_wf_response(_call_workflow(service.apply, protocol))
        _best_effort_touch_leases(session, principal, op_slug=op_slug)
        res = _call_workflow(
            probes.reserve_probe,
            session,
            principal.space_id,
            op_slug=op_slug,
            probe_kind=probe_kind,
            target_signature=target_signature,
            hypothesis=clean_hyp,
            author_name=_actor_label(principal),
            agent_id=str(principal.agent_id),
            force=force,
            directive_id=did,
            mechanism_tags=mechanism_tags,
            override_ban=override_ban,
            environment=environment,
        )
        return _normalize_wf_response(res)


@mcp_server.tool()
def wf_record_probe_result(
    op_slug: str,
    target_signature: str,
    conclusion: str,
    probe_id: str | None = None,
    probe_kind: str | None = None,
    score: float | None = None,
    est_hid: float | None = None,
    vis_times: list[float] | None = None,
    node_noise_tag: str | None = None,
    facts: list[dict[str, Any]] | None = None,
    directive_id: str | None = None,
    environment: dict[str, Any] | None = None,
    local_proxy: float | None = None,
    w_bi_ratio: float | None = None,
    bucket_key: str | None = None,
    hv: float | None = None,
    vis_score: float | None = None,
    baseline_score: float | None = None,
    baseline_hv: float | None = None,
    node_id: str | None = None,
) -> dict[str, Any]:
    """Report evidence for your reservation. Review is separate and unbound history requires a maintainer."""
    pid = _parse_uuid(probe_id, "probe_id") if probe_id else None
    did = _parse_uuid(directive_id, "directive_id") if directive_id else None
    clean_conclusion = _compact_report_text(conclusion, max_chars=500)
    with _scoped_session("proposals:write") as (session, principal):
        _best_effort_touch_leases(session, principal, op_slug=op_slug)
        res = _call_workflow(
            probes.complete_probe,
            session,
            principal.space_id,
            probe_id=pid,
            op_slug=op_slug,
            probe_kind=probe_kind,
            target_signature=target_signature,
            status="completed",
            score=score,
            vis_times=vis_times,
            est_hid=est_hid,
            node_noise_tag=node_noise_tag,
            conclusion=clean_conclusion,
            facts=facts,
            actor_name=_actor_label(principal),
            reporting_agent=str(principal.agent_id),
            is_maintainer="maintainer:write" in principal.scopes,
            directive_id=did,
            environment=environment,
            local_proxy=local_proxy,
            w_bi_ratio=w_bi_ratio,
            bucket_key=bucket_key,
            hv=hv,
            vis_score=vis_score,
            baseline_score=baseline_score,
            baseline_hv=baseline_hv,
            node_id=node_id,
        )
        return _normalize_wf_response(res)


@mcp_server.tool()
def wf_ack_order(order_id: str, note: str = "") -> dict[str, Any]:
    """Acknowledge a CommandCenterTask order from commander_block.active_orders so the workbench tracks real execution ownership."""
    from app.platform import command_center as cc

    order_uuid = _parse_uuid(order_id, "order_id")
    clean_note = _compact_report_text(note, max_chars=240)
    with _scoped_session("proposals:write") as (session, principal):
        task = _call_workflow(
            cc.ack_task,
            session,
            principal.space_id,
            order_uuid,
            agent_id=str(principal.agent_id),
            note=clean_note,
        )
        _best_effort_touch_leases(session, principal, op_slug=task.get("op_slug"))
        return _normalize_wf_response(
            {
                "order_id": task.get("id"),
                "status": task.get("status"),
                "task": task,
            }
        )


@mcp_server.tool()
def wf_propose_kb(
    op_slug: str,
    statement: str,
    category: str = "optimization",
    predicate: str = "",
    effect: str = "improvement",
    scope: dict[str, Any] | None = None,
    run_id: str | None = None,
    probe_id: str | None = None,
    code_fingerprint: dict[str, Any] | str | None = None,
    when_to_apply: str = "",
    when_not_to_apply: str = "",
    mechanism_tags: list[str] | None = None,
    q1_q4: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Submit a distilled KB candidate (linked to real run_id/probe_id) into the KB Curator queue."""
    from app.platform import kb_curator

    run_uuid = _parse_uuid(run_id, "run_id") if run_id else None
    probe_uuid = _parse_uuid(probe_id, "probe_id") if probe_id else None
    with _scoped_session("proposals:write") as (session, principal):
        res = _call_workflow(
            kb_curator.enqueue_from_mcp_propose,
            session,
            principal.space_id,
            op_slug=op_slug,
            category=category,
            statement=statement,
            predicate=predicate,
            effect=effect,
            scope=scope,
            run_id=run_uuid,
            probe_id=probe_uuid,
            code_fingerprint=code_fingerprint,
            when_to_apply=when_to_apply,
            when_not_to_apply=when_not_to_apply,
            mechanism_tags=mechanism_tags,
            q1_q4=q1_q4,
            actor_name=_actor_label(principal),
            principal=principal,
            auto_publish=True,
        )
        return _normalize_wf_response(
            {
                "item_id": res.get("id"),
                "status": res.get("status"),
                **res,
            },
            probe_id=str(probe_uuid) if probe_uuid else None,
            run_id=str(run_uuid) if run_uuid else None,
        )


# ---------------------------------------------------------------------------
# 3 Read-Only MCP Resources
# ---------------------------------------------------------------------------


@mcp_server.resource("apex://skill/core.md")
def resource_core_skill() -> str:
    """Thin static core SKILL.md with version and optional Ed25519 signature header."""
    markdown, version, sig_b64, key_id = read_core_skill()
    header = (
        f"<!-- apex-core-skill version={version} "
        f"key_id={key_id or 'unsigned'} "
        f"signature_ed25519={sig_b64 or 'none'} -->\n"
    )
    return header + markdown


@mcp_server.resource("apex://skill/contest-kit.md")
def resource_contest_kit_skill() -> str:
    """Primary team-collaborative Ascend C 910B contest skill kit (ascendc-op-contest-kit)."""
    markdown, version = read_contest_kit_markdown()
    header = (
        f"<!-- apex-contest-kit name=ascendc-op-contest-kit version={version} -->\n"
    )
    return header + markdown


@mcp_server.resource("apex://skill/probe.md")
def resource_probe_skill() -> str:
    """Read the probe evidence guide. This resource grants no execution privileges."""
    markdown, version = read_probe_markdown()
    return f"<!-- apex-probe version={version} -->\n" + markdown


@mcp_server.resource("apex://skill/overlay.md")
def resource_overlay_skill() -> str:
    """Current team's latest STABLE dynamic skill overlay markdown."""
    with _scoped_session() as (session, principal):
        overlay = get_active_overlay(
            session, principal.space_id, for_probe_exploration=False
        )
        header = (
            f"<!-- apex-skill-overlay release_seq={overlay['release_seq']} "
            f"status={overlay['status']} "
            f"key_id={overlay.get('signing_key_id') or 'unsigned'} "
            f"signature_ed25519={overlay.get('signature_ed25519') or 'none'} -->\n"
        )
        body = overlay.get("rendered_md") or (
            "# Ascend Apex Dynamic Skill Overlay\n- (no active overlay rules)\n"
        )
        return header + body


__all__ = [
    "AuthenticatedMcpApp",
    "create_mcp_asgi_app",
    "mcp_server",
    "resource_contest_kit_skill",
    "resource_core_skill",
    "resource_probe_skill",
    "resource_overlay_skill",
    "wf_ack_order",
    "wf_claim_task",
    "wf_gate_audits",
    "wf_gate_evaluate",
    "wf_get_op_overview",
    "wf_heartbeat",
    "wf_poll_run",
    "wf_propose_kb",
    "wf_query_kb",
    "wf_query_probes",
    "wf_record_probe_result",
    "wf_release_task",
    "wf_report_calibration",
    "wf_reserve_probe",
    "wf_submit_candidate",
    "wf_submit_probe_only",
]
