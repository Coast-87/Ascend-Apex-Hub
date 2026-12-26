"""Durable asynchronous executor for the human-facing commander dialogue.

The HTTP API only writes a user message.  This module claims queued messages,
calls the configured OpenAI-compatible model outside a database transaction,
validates the structured result, creates scoped task previews, and persists an
assistant response.  It is intentionally synchronous at the worker boundary so
the existing maintenance worker can run it without introducing an event-loop
dependency into the database layer.
"""

from __future__ import annotations

import hashlib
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
    CommandCenterTask,
    CommandCenterThread,
    CommanderProfile,
    LlmProvider,
    OpConfig,
    OpState,
)

logger = logging.getLogger(__name__)

MAX_MESSAGE_ATTEMPTS = 3
CLAIM_LEASE_SECONDS = 15 * 60
AUTO_DISPATCH_TASK_KINDS = frozenset({"COLLECT_EVIDENCE"})


def _persist_legacy_directive(
    session: Session,
    *,
    space_id: UUID,
    message_id: UUID,
    preview: dict[str, Any],
    active: bool,
) -> dict[str, Any] | None:
    """Mirror a dialogue directive into the legacy CommanderDirective ledger."""
    kind = _clean(preview.get("kind") or preview.get("directive_kind"), 40).upper()
    if kind not in commander.VALID_DIRECTIVE_KINDS:
        return None
    op_slug = _clean(preview.get("op_slug"), 80)
    title = _clean(preview.get("title") or kind, 160)
    marker = str(message_id)
    directive_key = hashlib.sha256(
        "|".join(
            (
                marker,
                kind,
                op_slug,
                title,
                _clean(preview.get("body") or preview.get("goal"), 3000),
            )
        ).encode("utf-8")
    ).hexdigest()[:32]
    existing = list(
        session.scalars(
            select(commander.CommanderDirective).where(
                commander.CommanderDirective.space_id == space_id,
                commander.CommanderDirective.op_slug == op_slug,
                commander.CommanderDirective.source == "ai_commander",
            )
        ).all()
    )
    for row in existing:
        criteria = dict(row.criteria_json or {})
        if str(criteria.get("command_center_message_id")) != marker:
            continue
        existing_key = str(criteria.get("command_center_directive_key") or "")
        # Rows created by earlier compatibility versions only had the message
        # marker. Reuse the same kind/title pair even if the body changed on a
        # retry, while allowing distinct directives from the same message.
        if existing_key == directive_key or (
            row.directive_kind == kind and row.title == title
        ):
            return commander._serialize_directive(row)
    risk = _risk(preview.get("risk"), kind)
    status = "active" if active and risk == "low" else "pending_approval"
    return commander.create_directive(
        session,
        space_id,
        op_slug=op_slug,
        directive_kind=kind,
        title=title,
        body=_clean(preview.get("body") or preview.get("goal"), 3000),
        risk_level=risk,
        source="ai_commander",
        status=status,
        priority=_priority(preview.get("priority"), 80),
        criteria={
            "command_center_message_id": marker,
            "command_center_directive_key": directive_key,
            "command_center_task_title": title,
        },
        actor_name="总指挥执行器",
    )


def _now() -> datetime:
    return datetime.now(UTC)


def _clean(value: Any, limit: int = 1000) -> str:
    return str(value or "").strip()[:limit]


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _task_kind(value: Any) -> str:
    return _clean(value, 40).upper().replace("-", "_").replace(" ", "_")


def _risk(value: Any, kind: str) -> str:
    explicit_low = _clean(value, 16).lower() == "low"
    return "low" if explicit_low and kind in AUTO_DISPATCH_TASK_KINDS else "high"


def _priority(value: Any, default: int = 80) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError):
        parsed = default
    return max(1, min(parsed, 200))


def _task_preview_from_item(
    item: dict[str, Any], *, default_op_slug: str | None, directive: bool = False
) -> dict[str, Any]:
    kind = _task_kind(
        item.get("task_kind") or item.get("kind") or item.get("directive_kind")
    )
    if not kind:
        kind = "DIRECTIVE" if directive else "WORK"
    title = _clean(item.get("title") or item.get("name") or kind, 160)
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
        "risk": _risk(item.get("risk"), kind),
    }


def _preview_key(preview: dict[str, Any]) -> tuple[str | None, str, str]:
    return preview["op_slug"], preview["title"], preview["task_kind"]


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
    previews: dict[tuple[str | None, str, str], dict[str, Any]] = {}
    directive_previews: dict[tuple[str | None, str, str], dict[str, Any]] = {}
    rejected: list[dict[str, Any]] = []

    for raw in raw_tasks:
        if not isinstance(raw, dict):
            continue
        preview = _task_preview_from_item(raw, default_op_slug=default_op)
        existing = previews.setdefault(_preview_key(preview), preview)
        if preview["risk"] == "high":
            existing["risk"] = "high"

    for raw in raw_directives:
        if not isinstance(raw, dict):
            continue
        kind = _task_kind(raw.get("kind") or raw.get("directive_kind")) or "DIRECTIVE"
        proposed = _task_preview_from_item(
            {**raw, "task_kind": kind}, default_op_slug=default_op, directive=True
        )
        key = _preview_key(proposed)
        preview = previews.setdefault(key, proposed)
        if proposed["risk"] == "high":
            preview["risk"] = "high"
        if not preview["goal"]:
            preview["goal"] = proposed["goal"]
        directive_previews.setdefault(
            key,
            {
                "kind": kind,
                "title": proposed["title"],
                "op_slug": proposed["op_slug"],
                "body": _clean(raw.get("body") or proposed["goal"], 3000),
                "priority": proposed["priority"],
            },
        )

    # Some providers put the details into an untyped task and its operation
    # into a same-title directive. Attach the details only when the operation
    # is unambiguous within that op.
    for key in directive_previews:
        op_slug, title, _kind = key
        untyped_key = (op_slug, title, "WORK")
        if untyped_key == key or untyped_key not in previews:
            continue
        if sum(other[:2] == key[:2] for other in directive_previews) != 1:
            continue
        details = previews.pop(untyped_key)
        preview = previews[key]
        for field, value in details.items():
            if field not in {"task_kind", "risk"} and value and not preview[field]:
                preview[field] = value
        if details["risk"] == "high":
            preview["risk"] = "high"

    valid: list[dict[str, Any]] = []
    directives: list[dict[str, Any]] = []
    for key, preview in previews.items():
        target = preview.get("op_slug")
        if default_op and target != default_op:
            rejected.append(
                {
                    "title": preview["title"],
                    "reason": "COMMAND_SCOPE_VIOLATION",
                    "message": f"当前对话锁定 {default_op}，不能生成 {target or '未指定题目'} 的任务",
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
        if target not in allowed_ops:
            rejected.append(
                {
                    "title": preview["title"],
                    "reason": "UNKNOWN_OP",
                    "message": f"题目 {target} 不在当前战局中",
                }
            )
            continue
        directive = directive_previews.get(key)
        if directive is not None:
            directives.append({**directive, "risk": preview["risk"]})
        can_dispatch = request_command and preview["risk"] == "low"
        preview["approval_status"] = "not_required" if can_dispatch else "pending"
        preview["execution_status"] = "queued" if can_dispatch else "proposed"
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
    focus_op_slug: str | None,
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
        f"严格锁定题目 {focus_op_slug}。任何任务、指令、探针或建议都必须属于该题。"
        if focus_op_slug
        else "当前是全局会话。可以比较十道题，但每个任务必须显式写出 op_slug。"
    )
    system_prompt = commander.probe_guidance.effective_prompt(
        profile, commander.BUILTIN_PROMPT_TEMPLATES
    )
    system_prompt += (
        "\n你现在服务于总指挥对话窗口。必须严格返回 JSON 对象，不要使用 Markdown。"
        "JSON 字段固定为 answer、decision、task_previews、directive_previews。"
        "task_previews 每项使用 op_slug、task_kind、title、goal、hypothesis、target_path、"
        "mechanism_tags、expected_signal、abort_rule、evidence_required、target_agent_id、"
        "priority、risk。directive_previews 每项使用 kind、risk、title、body、op_slug。"
        "只读复核或未明确请求下发时，两个预览数组均留空。不可将新增测量或未知材料标为低风险。"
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


def _message_focus(
    thread: CommandCenterThread, message: CommandCenterMessage
) -> str | None:
    return thread.focus_op_slug or message.focus_op_slug


def _history_query(message: CommandCenterMessage, focus_op_slug: str | None):
    previous = or_(
        CommandCenterMessage.created_at < message.created_at,
        (
            (CommandCenterMessage.created_at == message.created_at)
            & (CommandCenterMessage.id < message.id)
        ),
    )
    return (
        select(CommandCenterMessage)
        .where(
            CommandCenterMessage.space_id == message.space_id,
            CommandCenterMessage.thread_id == message.thread_id,
            CommandCenterMessage.focus_op_slug == focus_op_slug,
            previous,
        )
        .order_by(
            CommandCenterMessage.created_at.desc(), CommandCenterMessage.id.desc()
        )
        .limit(12)
    )


def _load_message_payload(
    engine, message_id: UUID, attempt: int
) -> dict[str, Any] | None:
    with Session(engine) as session:
        message = session.scalar(
            select(CommandCenterMessage).where(
                CommandCenterMessage.id == message_id,
                CommandCenterMessage.processing_status == "running",
                CommandCenterMessage.attempt_count == attempt,
            )
        )
        if message is None:
            return None
        thread = session.scalar(
            select(CommandCenterThread).where(
                CommandCenterThread.space_id == message.space_id,
                CommandCenterThread.id == message.thread_id,
            )
        )
        if thread is None:
            raise ApiError(404, "THREAD_NOT_FOUND", "对话线程不存在")
        focus = _message_focus(thread, message)
        context = cc.build_context(
            session,
            message.space_id,
            focus_scope="op" if focus else "global",
            focus_op_slug=focus,
            max_reports=8,
            max_tasks=12,
        )
        profile = _select_dialogue_profile(session, message.space_id, focus)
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
        history_rows = session.scalars(_history_query(message, focus)).all()
        history = [
            {"role": row.role, "content": row.content[:4000]}
            for row in reversed(history_rows)
        ]
        body, prompt_meta = _build_prompt(
            profile=profile,
            message=message,
            focus_op_slug=focus,
            context=context,
            history=history,
        )
        body["model"] = model
        return {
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
            "space_id": message.space_id,
            "focus_op_slug": focus,
        }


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
    if row.attempt_count >= MAX_MESSAGE_ATTEMPTS:
        _record_failure(session, row, "总指挥消息最后一次执行超时", now=now)
        return row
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
    return row.id if row is not None and row.processing_status == "running" else None


def _lock_running_attempt(
    session: Session, message_id: UUID, attempt_count: int
) -> CommandCenterMessage | None:
    return session.scalar(
        select(CommandCenterMessage)
        .where(
            CommandCenterMessage.id == message_id,
            CommandCenterMessage.processing_status == "running",
            CommandCenterMessage.attempt_count == attempt_count,
        )
        .with_for_update()
    )


def _record_failure(
    session: Session,
    message: CommandCenterMessage,
    message_text: str,
    *,
    now: datetime,
) -> None:
    retryable = message.attempt_count < MAX_MESSAGE_ATTEMPTS
    message.processing_status = "failed"
    message.error_message = message_text
    message.response_json = {
        **(message.response_json or {}),
        "status": "failed",
        "error": message_text,
        "retryable": retryable,
    }
    message.completed_at = None if retryable else now
    message.available_at = now + timedelta(
        seconds=min(60, 5 * message.attempt_count) if retryable else 0
    )
    thread = session.get(CommandCenterThread, message.thread_id)
    focus = message.focus_op_slug
    if thread is not None:
        focus = _message_focus(thread, message)
        thread.summary_json = {
            **(thread.summary_json or {}),
            "last_error": message_text,
        }
    diagnostics = {
        "message_id": str(message.id),
        "attempt_count": message.attempt_count,
        "retryable": retryable,
    }
    cc._set_presence(
        session,
        message.space_id,
        agent_id="commander",
        role="commander",
        op_slug=focus,
        status="blocked",
        blocked_reason=message_text,
        last_report=(
            "总指挥消息处理失败，等待重试"
            if retryable
            else "总指挥消息处理失败，已达到重试上限"
        ),
        metadata=diagnostics,
    )
    emit_activity(
        session,
        space_id=message.space_id,
        op_slug=focus,
        actor_name="总指挥执行器",
        kind="command_center.message_failed",
        severity="error",
        summary=f"总指挥消息处理失败：{message_text[:220]}",
        payload=diagnostics,
    )


def _persist_failure(
    engine, message_id: UUID, attempt_count: int, error: Exception
) -> None:
    message_text = str(error)[:1000] or type(error).__name__
    with Session(engine) as session, session.begin():
        message = _lock_running_attempt(session, message_id, attempt_count)
        if message is not None:
            _record_failure(session, message, message_text, now=_now())


def _persist_success(
    engine,
    message_id: UUID,
    attempt_count: int,
    result: dict[str, Any],
    context_meta: dict[str, Any],
) -> None:
    with Session(engine) as session, session.begin():
        message = _lock_running_attempt(session, message_id, attempt_count)
        if message is None:
            return
        thread = session.get(CommandCenterThread, message.thread_id)
        if thread is None:
            raise ApiError(404, "THREAD_NOT_FOUND", "对话线程不存在")
        focus = _message_focus(thread, message)
        allowed_ops = set(
            session.scalars(
                select(OpState.op_slug)
                .where(OpState.space_id == message.space_id)
                .union(
                    select(OpConfig.op_slug).where(
                        OpConfig.space_id == message.space_id
                    )
                )
            )
        )
        request_command = bool(message.response_json.get("request_command"))
        normalized = normalize_dialogue_output(
            result.get("payload") or {},
            focus_op_slug=focus,
            allowed_ops=allowed_ops,
            request_command=request_command,
        )
        created_tasks: list[dict[str, Any]] = []
        legacy_directives: list[dict[str, Any]] = []
        legacy_by_key: dict[tuple[str, str, str], dict[str, Any]] = {}
        for directive in (
            (normalized.get("directive_previews") or []) if request_command else []
        ):
            mirrored = _persist_legacy_directive(
                session,
                space_id=message.space_id,
                message_id=message.id,
                preview=directive,
                active=request_command and directive["risk"] == "low",
            )
            if mirrored is not None:
                legacy_directives.append(mirrored)
                legacy_by_key[
                    (mirrored["op_slug"], mirrored["title"], mirrored["directive_kind"])
                ] = mirrored
        for preview in normalized["task_previews"] if request_command else []:
            try:
                created = cc.create_task(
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
                legacy = legacy_by_key.get(
                    (preview["op_slug"], preview["title"], preview["task_kind"])
                )
                if legacy is not None:
                    task_row = session.get(CommandCenterTask, UUID(created["id"]))
                    if task_row is not None:
                        task_row.result_json = {
                            **dict(task_row.result_json or {}),
                            "legacy_directive_id": legacy["id"],
                        }
                        created["result"] = dict(task_row.result_json)
                created_tasks.append({**created, "risk": preview["risk"]})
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
        normalized["action_cards"] = [
            {
                "card_type": "order",
                "task_id": item["id"],
                "op_slug": item.get("op_slug"),
                "task_kind": item.get("task_kind"),
                "title": item.get("title"),
                "target_path": item.get("target_path") or "",
                "target_agent_id": item.get("target_agent_id") or "",
                "status": item.get("status"),
                "approval_status": item.get("approval_status"),
                "risk": item.get("risk") or "medium",
            }
            for item in created_tasks
        ]
        normalized["legacy_directives"] = legacy_directives
        normalized["legacy_directive_ids"] = [item["id"] for item in legacy_directives]
        normalized["context_meta"] = context_meta
        normalized["status"] = "completed"
        actor_id = message.response_json.get("actor_id")
        message.response_json = {
            **normalized,
            **({"actor_id": actor_id} if actor_id else {}),
        }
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
    """Process one queued message or close one exhausted claim."""
    with Session(engine) as session, session.begin():
        claimed = _claim_message(session, message_id=message_id)
        if claimed is None:
            return False
        if claimed.processing_status == "failed":
            return True
        claimed_id = claimed.id
        attempt_count = claimed.attempt_count
    try:
        payload = _load_message_payload(engine, claimed_id, attempt_count)
        if payload is None:
            return True
        endpoints = commander._candidate_api_urls(
            payload["base_url"], "chat/completions"
        )
        headers = {
            "Authorization": f"Bearer {payload['api_key']}",
            "Content-Type": "application/json",
        }
        tool_trace: list[dict[str, Any]] = []
        focus_op = payload.get("focus_op_slug")
        from sqlalchemy import text as _sa_text

        from app.platform.brain_tools import (
            BRAIN_TOOL_SPECS,
            GLOBAL_BRAIN_TOOL_NAMES,
            GLOBAL_BRAIN_TOOL_SPECS,
            fetch_brain_tool_metadata,
            run_brain_tool_io,
        )

        space_id_val = payload["space_id"]
        active_tools = BRAIN_TOOL_SPECS if focus_op else GLOBAL_BRAIN_TOOL_SPECS

        def _tool_exec(fn_name: str, fn_args: str) -> str:
            if not focus_op and fn_name not in GLOBAL_BRAIN_TOOL_NAMES:
                return json.dumps(
                    {"error": f"全局会话不可调用单题工具: {fn_name}"},
                    ensure_ascii=False,
                )
            try:
                parsed_args = json.loads(fn_args) if (fn_args or "").strip() else {}
            except json.JSONDecodeError:
                return json.dumps(
                    {"error": "工具参数不是合法 JSON"}, ensure_ascii=False
                )
            if not isinstance(parsed_args, dict):
                return json.dumps(
                    {"error": "工具参数必须是 JSON 对象"}, ensure_ascii=False
                )
            with Session(engine) as tool_sess:
                tool_sess.execute(
                    _sa_text("SELECT set_config('apex.space_id', :sid, true)"),
                    {"sid": str(space_id_val)},
                )
                meta = fetch_brain_tool_metadata(
                    tool_sess, space_id_val, focus_op, fn_name, parsed_args
                )
            return run_brain_tool_io(meta, space_id_val, focus_op, fn_name, parsed_args)

        raw, _reasoning, usage, tool_trace, error = commander._run_brain_tool_loop(
            endpoints=endpoints,
            headers=headers,
            base_req_body=payload["body"],
            timeout_s=payload["timeout_sec"],
            tool_executor=_tool_exec,
            tools=active_tools,
            max_rounds=4,
        )
        if error:
            raise ApiError(502, "COMMANDER_LLM_FAILED", error)
        parsed = commander._extract_json_object(raw)
        _persist_success(
            engine,
            claimed_id,
            attempt_count,
            {"payload": parsed},
            {
                **payload["prompt_meta"],
                "usage": usage or {},
                "tool_trace": tool_trace,
            },
        )
    except Exception as error:
        logger.exception("Command-center message processing failed: %s", claimed_id)
        _persist_failure(engine, claimed_id, attempt_count, error)
    return True


__all__ = [
    "claim_next_message",
    "normalize_dialogue_output",
    "process_one_command_center_message",
]
