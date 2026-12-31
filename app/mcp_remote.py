"""Remote Streamable HTTP MCP Server mounted on FastAPI at `/api/mcp`.

Authenticates agent credentials and MCP OAuth access tokens before applying
PostgreSQL RLS and the material policy to workflow tools and skill resources.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from typing import Annotated, Any, Literal
from uuid import UUID

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import Field, ValidationError
from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app import mcp_oauth
from app.api.ledger_routes import Promotion
from app.auth import Principal, resolve_agent, set_team_context, token_digest
from app.errors import ApiError
from app.platform import batches, dashboard, facts, ledger, submission
from app.platform.skill_engine import (
    read_contest_kit_markdown,
    read_core_skill,
    read_probe_markdown,
)

_mcp_context: ContextVar[tuple[Engine, Principal] | None] = ContextVar(
    "_mcp_context", default=None
)
mcp_server = FastMCP(
    "Ascend Apex Platform",
    stateless_http=True,
    json_response=True,
    streamable_http_path="/",
    transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
)


@contextmanager
def _scoped_session(
    required_scope: str | None = "knowledge:read",
    *,
    batch_id: str | None = None,
    revision: int | None = None,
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
    try:
        with Session(engine, expire_on_commit=False) as session:
            set_team_context(session, principal)
            selected = batches.select_batch(
                session,
                principal,
                batch_id,
                revision=revision,
                write=required_scope == "proposals:write",
            )
            yield session, selected
            session.commit()
    except ApiError as exc:
        raise ToolError(f"{exc.code}: {exc.message}") from None
    except ValidationError:
        raise ToolError("SCHEMA_INVALID: 参数无效") from None
    except SQLAlchemyError:
        raise ToolError("DATABASE_ERROR: 数据库操作失败") from None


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
                    principal = resolve_agent(auth_session, digest)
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
        except Exception:
            pass

        forward_scope = scope
        if not scope.get("path"):
            forward_scope = {**scope, "path": "/"}

        ctx_token = _mcp_context.set((engine, principal))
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
            _mcp_context.reset(ctx_token)


def create_mcp_asgi_app(app_state_getter: Callable[[], Any]) -> AuthenticatedMcpApp:
    """Create the authenticated Streamable HTTP MCP ASGI app and initialize session manager."""
    inner_app = mcp_server.streamable_http_app()
    return AuthenticatedMcpApp(inner_app, app_state_getter)


@mcp_server.tool()
def wf_get_op_overview(
    op_slug: facts.Slug | None = None,
    batch_id: batches.BatchId | None = None,
    problem_version_id: facts.Version | None = None,
) -> dict[str, Any]:
    """查看批次、评测阶段、题目版本、父版和写锁。省略批次时进入战队默认批次。省略题号列出所有批次，写入前核对 batch.read_only 和 batch.revision。"""
    with _scoped_session(batch_id=batch_id) as (db, p):
        summary = dashboard.dashboard_summary(db, p)
        if op_slug:
            record = ledger.overview(
                db, p, op_slug, problem_version_id=problem_version_id
            )
            extra = next((op for op in summary["ops"] if op["op_slug"] == op_slug), {})
            return {
                **({} if record["historical_version"] else extra),
                **record,
                "announcement": summary["announcement"],
                "batch": summary["batch"],
            }
        return {
            "batch": summary["batch"],
            "batches": batches.list_batches(db, p),
            "ops": summary["ops"],
            "versions": ledger.list_ops(db, p),
            "announcement": summary["announcement"],
            "quota": ledger.quota(db, p),
        }


@mcp_server.tool()
def wf_query_kb(
    op_slug: Annotated[str, Field(max_length=96)] = "",
    q: Annotated[str, Field(max_length=500)] = "",
    category: facts.Category | None = None,
    batch_id: batches.BatchId | None = None,
    applicability: facts.KnowledgeView = "current",
    problem_version_id: facts.Version | None = None,
) -> dict[str, Any]:
    """检索已发布的人工知识、适用条件、反例和实测证据。"""
    with _scoped_session(batch_id=batch_id) as (db, p):
        return facts.knowledge(
            db,
            p,
            op_slug,
            q,
            category,
            applicability=applicability,
            problem_version_id=problem_version_id,
        )


@mcp_server.tool()
def wf_query_probes(
    op_slug: str = "",
    batch_id: batches.BatchId | None = None,
    evaluation_round_id: facts.Version | None = None,
    problem_version_id: facts.Version | None = None,
) -> dict[str, Any]:
    """读取探针预约、桶图与实测结论，免锁。"""
    with _scoped_session(batch_id=batch_id) as (db, p):
        return facts.probes(db, p, op_slug, evaluation_round_id, problem_version_id)


@mcp_server.tool()
def wf_claim_task(
    op_slug: facts.Slug,
    expected_parent_rev: int,
    golden_sha256: str | None,
    batch_id: batches.BatchId | None = None,
    revision: facts.Version = 1,
) -> dict[str, Any]:
    """领取单题唯一写锁。首次父版为 0，黄金 SHA 为 null。"""
    with _scoped_session("proposals:write", batch_id=batch_id, revision=revision) as (
        db,
        p,
    ):
        return ledger.claim(db, p, op_slug, expected_parent_rev, golden_sha256)


@mcp_server.tool()
def wf_heartbeat(
    op_slug: facts.Slug,
    lock_id: UUID,
    batch_id: batches.BatchId | None = None,
    revision: facts.Version = 1,
) -> dict[str, Any]:
    """续期本人写锁，查询不会延长租约。"""
    with _scoped_session("proposals:write", batch_id=batch_id, revision=revision) as (
        db,
        p,
    ):
        return ledger.heartbeat(db, p, op_slug, lock_id)


@mcp_server.tool()
def wf_release_task(
    op_slug: facts.Slug,
    lock_id: UUID,
    handoff: str,
    batch_id: batches.BatchId | None = None,
    revision: facts.Version = 1,
) -> dict[str, Any]:
    """交接时写明版本、下一步和风险，不超过 10 行。"""
    with _scoped_session("proposals:write", batch_id=batch_id, revision=revision) as (
        db,
        p,
    ):
        return ledger.release(db, p, op_slug, lock_id, handoff)


@mcp_server.tool()
def wf_reserve_probe(
    op_slug: facts.Slug,
    hypothesis: str = "",
    check: dict | None = None,
    batch_id: batches.BatchId | None = None,
    revision: facts.Version = 1,
) -> dict[str, Any]:
    """预约独立壳探针。已有预约时通过 check 提供含 reservation_id 的预检参数，只检查合规性。"""
    with _scoped_session("proposals:write", batch_id=batch_id, revision=revision) as (
        db,
        p,
    ):
        if check is not None:
            return submission.check(
                db, p, {**check, "op_slug": op_slug, "track": "probe"}
            )
        return facts.reserve(
            db, p, facts.Reservation(op_slug=op_slug, hypothesis=hypothesis)
        )


@mcp_server.tool()
def wf_sync_submission(
    action: Literal["report", "promote"],
    body: dict,
    batch_id: batches.BatchId | None = None,
    revision: facts.Version = 1,
) -> dict[str, Any]:
    """report 补录本 Agent 经统一 CLI 授权的提测回执。promote 需 op_slug、lock_id 和父版校验，显式推进黄金版。"""
    with _scoped_session("proposals:write", batch_id=batch_id, revision=revision) as (
        db,
        p,
    ):
        if action == "report":
            return submission.report(db, p, body)
        data = dict(body)
        slug = data.pop("op_slug", None)
        return ledger.promote(
            db, p, slug, **Promotion.model_validate(data).model_dump()
        )


@mcp_server.tool()
def wf_submit_fact(
    kind: Literal["knowledge", "probe"],
    body: dict,
    batch_id: batches.BatchId | None = None,
    revision: facts.Version = 1,
) -> dict[str, Any]:
    """提交通用或批次知识候选。预约回填按模式传 points 与 conclusion，或隐藏分布的观测与桶图。"""
    with _scoped_session("proposals:write", batch_id=batch_id, revision=revision) as (
        db,
        p,
    ):
        if kind == "knowledge":
            return facts.propose(db, p, facts.Knowledge.model_validate(body))
        data = dict(body)
        rid = data.pop("reservation_id", None)
        return facts.complete(db, p, rid, facts.Result.model_validate(data))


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
