"""Durable asynchronous executor for the human-facing commander dialogue.

The HTTP API only writes a user message.  This module claims queued messages,
calls the configured OpenAI-compatible model outside a database transaction,
validates the structured result, creates scoped task previews, and persists an
assistant response.  It is intentionally synchronous at the worker boundary so
the existing maintenance worker can run it without introducing an event-loop
dependency into the database layer.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.errors import ApiError
from app.platform import command_center as cc
from app.platform import commander
from app.platform.events import emit_activity
from app.platform.models import (
    CommandCenterMessage,
    CommandCenterThread,
    CommanderProfile,
    LlmProvider,
    OpState,
)

logger = logging.getLogger(__name__)

MAX_MESSAGE_ATTEMPTS = 3
CLAIM_LEASE_SECONDS = 15 * 60


def _now() -> datetime:
    return datetime.now(UTC)


def _clean(value: Any, limit: int = 1000) -> str:
    return str(value or "").strip()[:limit]


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _risk(value: Any) -> str:
    return "high" if _clean(value, 16).lower() == "high" else "low"


def _priority(value: Any, default: int = 80) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = default
    return max(1, min(parsed, 200))


def _task_preview_from_item(
    item: dict[str, Any], *, default_op_slug: str | None, directive: bool = False
) -> dict[str, Any]:
    kind = _clean(
        item.get("task_kind") or item.get("kind") or item.get("directive_kind"), 40
    )
    if not kind:
        kind = "directive" if directive else "work"
    title = _clean(item.get("title") or item.get("name") or kind, 200)
    goal = _clean(item.get("goal") or item.get("body") or item.get("description"), 4000)
    return {
        "op_slug": _clean(
            item.get("op_slug") or item.get("target_op_slug") or default_op_slug, 80
        )
        or None,
        "task_kind": kind,
        "title": title,
        "goal": goal,
        "hypothesis": _clean(item.get("hypothesis"), 600),
        "target_path": _clean(item.get("target_path"), 200),
        "mechanism_tags": [
            _clean(tag, 40).lower()
            for tag in _as_list(item.get("mechanism_tags"))
            if _clean(tag, 40)
        ][:12],
        "expected_signal": _clean(
            item.get("expected_signal") or item.get("signal"), 500
        ),
        "abort_rule": _clean(item.get("abort_rule"), 500),
        "evidence_required": _as_list(item.get("evidence_required"))[:32],
        "target_agent_id": _clean(
            item.get("target_agent_id") or item.get("target_agent"), 120
        ),
        "priority": _priority(item.get("priority"), 80),
        "risk": _risk(item.get("risk")),
        "directive_kind": _clean(item.get("directive_kind") or item.get("kind"), 40),
    }


def normalize_dialogue_output(
    payload: dict[str, Any],
    *,
    focus_op_slug: str | None,
    allowed_ops: set[str],
    request_command: bool,
) -> dict[str, Any]:
    """Normalize and scope-check a model response before any task is written."""
    default_op = _clean(focus_op_slug, 80) or None
    raw_tasks = _as_list(payload.get("task_previews") or payload.get("tasks"))
    raw_directives = _as_list(
        payload.get("directive_previews") or payload.get("directives")
    )
    previews: list[dict[str, Any]] = []
    directive_preview_map: dict[int, dict[str, Any]] = {}
    rejected: list[dict[str, Any]] = []

    for raw in raw_tasks:
        if not isinstance(raw, dict):
            continue
        preview = _task_preview_from_item(raw, default_op_slug=default_op)
        previews.append(preview)

    for raw in raw_directives:
        if not isinstance(raw, dict):
            continue
        directive = dict(raw)
        directive["kind"] = _clean(
            directive.get("kind") or directive.get("directive_kind"), 40
        )
        directive["risk"] = _risk(directive.get("risk"))
        directive["op_slug"] = (
            _clean(
                directive.get("op_slug")
                or directive.get("target_op_slug")
                or default_op,
                80,
            )
            or None
        )
        if not any(
            p["title"] == _clean(directive.get("title"), 200)
            and p["op_slug"] == directive["op_slug"]
            for p in previews
        ):
            directive_preview = _task_preview_from_item(
                directive, default_op_slug=default_op, directive=True
            )
            previews.append(directive_preview)
            directive_preview_map[id(directive_preview)] = directive

    valid: list[dict[str, Any]] = []
    directives: list[dict[str, Any]] = []
    for preview in previews:
        target = preview.get("op_slug")
        if focus_op_slug and target != focus_op_slug:
            rejected.append(
                {
                    "title": preview["title"],
                    "reason": "COMMAND_SCOPE_VIOLATION",
                    "message": f"当前对话锁定 {focus_op_slug}，不能生成 {target or '未指定题目'} 的任务",
                }
            )
            continue
        if not target:
            rejected.append(
                {
                    "title": preview["title"],
                    "reason": "INVALID_TASK_SCOPE",
                    "message": "任务必须明确指定题目",
                }
            )
            continue
        if allowed_ops and target not in allowed_ops:
            rejected.append(
                {
                    "title": preview["title"],
                    "reason": "UNKNOWN_OP",
                    "message": f"题目 {target} 不在当前战局中",
                }
            )
            continue
        directive = directive_preview_map.get(id(preview))
        if directive is not None:
            directives.append(directive)
        preview["approval_status"] = (
            "not_required"
            if request_command and preview["risk"] == "low"
            else "pending"
        )
        preview["execution_status"] = (
            "queued" if request_command and preview["risk"] == "low" else "proposed"
        )
        valid.append(preview)

    requires_confirmation = bool(
        valid and (not request_command or any(p["risk"] == "high" for p in valid))
    )
    answer = _clean(
        payload.get("answer")
        or payload.get("response")
        or payload.get("diagnosis")
        or payload.get("message"),
        6000,
    )
    decision = _clean(payload.get("decision") or payload.get("bottleneck"), 1200)
    return {
        "answer": answer or "总指挥已完成判断，请查看结构化任务预览。",
        "decision": decision,
        "focus_op_slug": default_op,
        "scope_policy": "STRICT_OP" if default_op else "GLOBAL",
        "task_previews": valid,
        "directive_previews": directives,
        "rejected_items": rejected,
        "requires_confirmation": requires_confirmation,
        "request_command": bool(request_command),
    }


def _select_dialogue_profile(
    session: Session, space_id: UUID, focus_op_slug: str | None
) -> CommanderProfile | None:
    if focus_op_slug:
        state = session.scalar(
            select(OpState).where(
                OpState.space_id == space_id, OpState.op_slug == focus_op_slug
            )
        )
        archetype = state.archetype if state else "MEMORY_BOUND"
        return commander._select_commander_profile(
            session,
            space_id,
            focus_op_slug,
            archetype,
            preferred_role="commander",
        )
    commander.ensure_builtin_templates(session, space_id)
    return session.scalar(
        select(CommanderProfile)
        .where(
            CommanderProfile.space_id == space_id,
            CommanderProfile.is_enabled.is_(True),
            CommanderProfile.role_kind == "commander",
        )
        .order_by(CommanderProfile.updated_at.desc(), CommanderProfile.created_at.asc())
    )


def _build_prompt(
    *,
    profile: CommanderProfile,
    message: CommandCenterMessage,
    thread: CommandCenterThread,
    context: dict[str, Any],
    history: list[dict[str, str]],
) -> tuple[dict[str, Any], dict[str, Any]]:
    cfg = dict(profile.context_config_json or {})
    max_context_tokens = commander.resolve_max_context_tokens(cfg)
    snapshot_text = json.dumps(context, ensure_ascii=False, default=str)
    snapshot_text, context_tokens = commander.truncate_to_tokens(
        snapshot_text, max_context_tokens
    )
    history_text = json.dumps(history[-12:], ensure_ascii=False)
    scope_text = (
        f"严格锁定题目 {thread.focus_op_slug}。任何任务、指令、探针或建议都必须属于该题。"
        if thread.focus_op_slug
        else "当前是全局会话。可以比较十道题，但每个任务必须显式写出 op_slug。"
    )
    system_prompt = (
        profile.system_prompt
        or commander.BUILTIN_PROMPT_TEMPLATES[0]["content_json"]["system_prompt"]
    )
    system_prompt += (
        "\n你现在服务于总指挥对话窗口。必须严格返回 JSON 对象，不要使用 Markdown。"
        "JSON 字段固定为 answer、decision、task_previews、directive_previews。"
        "task_previews 每项使用 op_slug、task_kind、title、goal、hypothesis、target_path、"
        "mechanism_tags、expected_signal、abort_rule、evidence_required、target_agent_id、"
        "priority、risk。directive_previews 每项使用 kind、risk、title、body、op_slug。"
        "没有任务时 task_previews 返回空数组。不要编造战报中不存在的事实。"
        f"\n作用域规则：{scope_text}"
    )
    user_prompt = (
        f"用户消息：{message.content}\n"
        f"用户意图：{message.intent}\n"
        f"是否请求正式下发：{bool(message.response_json.get('request_command'))}\n"
        f"历史对话：{history_text}\n"
        f"客观战局上下文：{snapshot_text}"
    )
    max_output = commander._safe_int(
        cfg.get("max_output_tokens"), 2048, lo=200, hi=32768
    )
    temperature = commander._safe_float(cfg.get("temperature"), 0.2, lo=0.0, hi=2.0)
    body: dict[str, Any] = {
        "model": (profile.model_name or "").strip(),
        "temperature": temperature,
        "max_tokens": max_output,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
    }
    reasoning_effort = _clean(cfg.get("reasoning_effort"), 20).lower()
    if reasoning_effort:
        body["reasoning_effort"] = reasoning_effort
    return body, {"context_tokens": context_tokens, "scope_text": scope_text}


def _load_message_payload(
    engine, message_id: UUID
) -> tuple[dict[str, Any], dict[str, Any]]:
    with Session(engine) as session:
        message = session.scalar(
            select(CommandCenterMessage).where(CommandCenterMessage.id == message_id)
        )
        if message is None:
            raise ApiError(404, "MESSAGE_NOT_FOUND", "总指挥消息不存在")
        thread = session.scalar(
            select(CommandCenterThread).where(
                CommandCenterThread.space_id == message.space_id,
                CommandCenterThread.id == message.thread_id,
            )
        )
        if thread is None:
            raise ApiError(404, "THREAD_NOT_FOUND", "对话线程不存在")
        focus_scope = "op" if thread.focus_op_slug else "global"
        context = cc.build_context(
            session,
            message.space_id,
            focus_scope=focus_scope,
            focus_op_slug=thread.focus_op_slug,
            max_reports=8,
            max_tasks=12,
        )
        profile = _select_dialogue_profile(
            session, message.space_id, thread.focus_op_slug
        )
        if profile is None:
            raise ApiError(422, "NO_COMMANDER_PROFILE", "请先启用总指挥模型配置")
        provider = (
            session.scalar(
                select(LlmProvider).where(
                    LlmProvider.space_id == message.space_id,
                    LlmProvider.id == profile.provider_id,
                    LlmProvider.is_active.is_(True),
                )
            )
            if profile.provider_id
            else session.scalar(
                select(LlmProvider)
                .where(
                    LlmProvider.space_id == message.space_id,
                    LlmProvider.is_active.is_(True),
                )
                .order_by(LlmProvider.created_at.asc())
            )
        )
        if provider is None or not provider.api_key_enc:
            raise ApiError(422, "NO_LLM_PROVIDER", "尚未配置可用的模型 API")
        model = (profile.model_name or provider.default_model or "").strip()
        if not model:
            raise ApiError(422, "NO_MODEL_SELECTED", "请为总指挥配置指定模型名称")
        history_rows = list(
            session.scalars(
                select(CommandCenterMessage)
                .where(
                    CommandCenterMessage.thread_id == thread.id,
                    CommandCenterMessage.id != message.id,
                )
                .order_by(CommandCenterMessage.created_at.desc())
                .limit(12)
            ).all()
        )
        history = [
            {"role": row.role, "content": row.content[:4000]}
            for row in reversed(history_rows)
        ]
        body, prompt_meta = _build_prompt(
            profile=profile,
            message=message,
            thread=thread,
            context=context,
            history=history,
        )
        body["model"] = model
        return (
            {
                "message_id": message.id,
                "space_id": message.space_id,
                "thread_id": thread.id,
                "focus_op_slug": thread.focus_op_slug,
                "request_command": bool(message.response_json.get("request_command")),
                "body": body,
                "base_url": commander.validate_provider_base_url(
                    provider.base_url, resolve_dns=True
                ),
                "api_key": commander.decrypt_api_key(provider.api_key_enc),
                "timeout_sec": commander._safe_float(
                    (profile.context_config_json or {}).get("timeout_sec"),
                    180.0,
                    lo=10.0,
                    hi=600.0,
                ),
                "prompt_meta": prompt_meta,
            },
            context,
        )


def _claim_message(
    session: Session, *, message_id: UUID | None = None
) -> CommandCenterMessage | None:
    now = _now()
    stale_before = now - timedelta(seconds=CLAIM_LEASE_SECONDS)
    stmt = select(CommandCenterMessage).where(
        CommandCenterMessage.role == "user",
        or_(
            (
                CommandCenterMessage.processing_status.in_(("queued", "failed"))
                & (CommandCenterMessage.available_at <= now)
                & (CommandCenterMessage.attempt_count < MAX_MESSAGE_ATTEMPTS)
            ),
            (
                (CommandCenterMessage.processing_status == "running")
                & (CommandCenterMessage.claimed_at < stale_before)
            ),
        ),
    )
    if message_id is not None:
        stmt = stmt.where(CommandCenterMessage.id == message_id)
    row = session.scalar(
        stmt.order_by(CommandCenterMessage.created_at.asc())
        .with_for_update(skip_locked=True)
        .limit(1)
    )
    if row is None:
        return None
    row.processing_status = "running"
    row.attempt_count = int(row.attempt_count or 0) + 1
    row.claimed_at = now
    row.error_message = ""
    cc._set_presence(
        session,
        row.space_id,
        agent_id="commander",
        role="commander",
        op_slug=row.focus_op_slug,
        status="planning",
        last_report="正在读取单题客观战报并生成结构化判断",
        metadata={"message_id": str(row.id), "attempt_count": row.attempt_count},
    )
    session.flush()
    return row


def claim_next_message(
    session: Session, *, message_id: UUID | None = None
) -> UUID | None:
    row = _claim_message(session, message_id=message_id)
    return row.id if row is not None else None


def _persist_failure(engine, message_id: UUID, error: Exception) -> None:
    message_text = str(error)[:1000] or type(error).__name__
    with Session(engine) as session, session.begin():
        message = session.scalar(
            select(CommandCenterMessage)
            .where(CommandCenterMessage.id == message_id)
            .with_for_update()
        )
        if message is None:
            return
        message.processing_status = "failed"
        message.error_message = message_text
        message.response_json = {
            "status": "failed",
            "error": message_text,
            "retryable": int(message.attempt_count or 0) < MAX_MESSAGE_ATTEMPTS,
        }
        message.available_at = _now() + timedelta(
            seconds=min(60, 5 * int(message.attempt_count or 1))
        )
        thread = session.get(CommandCenterThread, message.thread_id)
        if thread is not None:
            thread.summary_json = {
                **dict(thread.summary_json or {}),
                "last_error": message_text,
            }
        cc._set_presence(
            session,
            message.space_id,
            agent_id="commander",
            role="commander",
            op_slug=message.focus_op_slug,
            status="blocked",
            blocked_reason=message_text,
            last_report="总指挥消息处理失败，等待重试或修正模型配置",
            metadata={
                "message_id": str(message.id),
                "attempt_count": message.attempt_count,
            },
        )
        emit_activity(
            session,
            space_id=message.space_id,
            op_slug=message.focus_op_slug,
            actor_name="总指挥执行器",
            kind="command_center.message_failed",
            severity="error",
            summary=f"总指挥消息处理失败：{message_text[:220]}",
            payload={
                "message_id": str(message.id),
                "attempt_count": message.attempt_count,
            },
        )


def _persist_success(
    engine, message_id: UUID, result: dict[str, Any], context_meta: dict[str, Any]
) -> None:
    with Session(engine) as session, session.begin():
        message = session.scalar(
            select(CommandCenterMessage)
            .where(CommandCenterMessage.id == message_id)
            .with_for_update()
        )
        if message is None:
            return
        if message.processing_status == "completed":
            return
        thread = session.get(CommandCenterThread, message.thread_id)
        if thread is None:
            raise ApiError(404, "THREAD_NOT_FOUND", "对话线程不存在")
        focus = thread.focus_op_slug
        allowed_ops = {
            str(item.get("op_slug"))
            for item in (result.get("context_ops") or [])
            if isinstance(item, dict) and item.get("op_slug")
        }
        normalized = normalize_dialogue_output(
            result.get("payload") or {},
            focus_op_slug=focus,
            allowed_ops=allowed_ops,
            request_command=bool(message.response_json.get("request_command")),
        )
        created_tasks: list[dict[str, Any]] = []
        for preview in normalized["task_previews"]:
            try:
                created_tasks.append(
                    cc.create_task(
                        session,
                        message.space_id,
                        op_slug=preview["op_slug"],
                        task_kind=preview["task_kind"],
                        title=preview["title"],
                        goal=preview["goal"],
                        hypothesis=preview["hypothesis"],
                        target_path=preview["target_path"],
                        mechanism_tags=preview["mechanism_tags"],
                        expected_signal=preview["expected_signal"],
                        abort_rule=preview["abort_rule"],
                        evidence_required=preview["evidence_required"],
                        target_agent_id=preview["target_agent_id"],
                        priority=preview["priority"],
                        approval_status=preview["approval_status"],
                        status=preview["execution_status"],
                        created_by="commander-dialogue",
                        focus_op_slug=focus,
                        scope_policy="STRICT_OP" if focus else "GLOBAL",
                    )
                )
            except ApiError as error:
                normalized["rejected_items"].append(
                    {
                        "title": preview["title"],
                        "reason": error.code,
                        "message": error.message,
                    }
                )
        normalized["created_tasks"] = created_tasks
        normalized["created_task_ids"] = [item["id"] for item in created_tasks]
        normalized["context_meta"] = context_meta
        normalized["status"] = "completed"
        message.response_json = normalized
        message.processing_status = "completed"
        message.completed_at = _now()
        message.error_message = ""
        cc._set_presence(
            session,
            message.space_id,
            agent_id="commander",
            role="commander",
            op_slug=focus,
            status="reporting",
            last_report=normalized["answer"],
            metadata={
                "message_id": str(message.id),
                "created_task_ids": normalized["created_task_ids"],
            },
        )
        thread.summary_json = {
            **dict(thread.summary_json or {}),
            "last_answer": normalized["answer"][:1000],
            "last_message_id": str(message.id),
        }
        cc.append_message(
            session,
            message.space_id,
            message.thread_id,
            role="assistant",
            content=normalized["answer"],
            intent="commander_answer",
            focus_op_slug=focus,
            response=normalized,
            processing_status="completed",
            actor_id="commander",
        )
        emit_activity(
            session,
            space_id=message.space_id,
            op_slug=focus,
            actor_name="总指挥执行器",
            kind="command_center.message_completed",
            severity="success",
            summary="总指挥已完成对话分析并生成结构化预览",
            payload={
                "message_id": str(message.id),
                "created_task_ids": normalized["created_task_ids"],
                "requires_confirmation": normalized["requires_confirmation"],
            },
        )


def process_one_command_center_message(
    engine, *, message_id: UUID | None = None
) -> bool:
    """Claim and process one message. Returns False when the queue is empty."""
    with Session(engine) as session, session.begin():
        claimed_id = claim_next_message(session, message_id=message_id)
        if claimed_id is None:
            return False
    try:
        payload, context = _load_message_payload(engine, claimed_id)
        raw, _reasoning, usage, error = commander._call_chat_completions(
            endpoints=commander._candidate_api_urls(
                payload["base_url"], "chat/completions"
            ),
            headers={
                "Authorization": f"Bearer {payload['api_key']}",
                "Content-Type": "application/json",
            },
            req_body=payload["body"],
            timeout_s=payload["timeout_sec"],
        )
        if error:
            raise ApiError(502, "COMMANDER_LLM_FAILED", error)
        parsed = commander._extract_json_object(raw)
        result = {
            "payload": parsed,
            "context_ops": context.get("ops") or [],
            "usage": usage,
        }
        _persist_success(
            engine,
            claimed_id,
            result,
            {**payload["prompt_meta"], "usage": usage or {}},
        )
    except Exception as error:
        logger.exception("Command-center message processing failed: %s", claimed_id)
        _persist_failure(engine, claimed_id, error)
    return True


__all__ = [
    "claim_next_message",
    "normalize_dialogue_output",
    "process_one_command_center_message",
]
