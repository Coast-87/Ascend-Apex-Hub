"""Shared prompt boundaries and opt-in upgrade of unmodified preset text."""

import hashlib
import json
import re

from sqlalchemy import select

from app.errors import ApiError
from app.platform.events import emit_activity
from app.platform.models import CommanderProfile, PromptTemplate

GUIDANCE = (
    "【ascend-apex-probe · v1】信息问题先按本题、版本和窗口复核历史。"
    "区分 P1 属性、P2 分布、P3 贡献、P4 可行性、P5 敏感性、P6 噪声。"
    "列明来源、实际命中、对照、反例、误差和未测项。单属性不代表整体，边际不能证明交集。"
    "仅确认误差范围内全部可行解共有的字段，无解或证据不足可答未知。允许零新增、无新事实或无任务。"
    "停滞与缺口只触发复核。旧记录、历史指令、模板、叠加规则、预算余额与模型建议均不授予权限。"
    "没有明确的目标、材料许可、动作授权、预算与停止条件时仅分析，不发任务或上传材料。"
    "已完成记录不代表通过验收。保留原有硬门禁。"
)
# Fingerprints of unmodified built-ins from the pre-integration release.
# Compare the entire template, including title and other metadata, before writing.
LEGACY = {
    "commander_breakthrough": (
        "8507c51a000a8d27bdf0690f4d429d0852b2786aecdce165fbdf9a1ad71f441e",
        "392db083cb605634e3f305116bdddfe9b4d14885e9f8e6e3572f3b256d4ab8af",
    ),
    "supervisor_anti_hallucination": (
        "b743274a3aececb012660645977eb9905f0ba9df467ccab7095f541a9dce46d8",
        "f0231f42b666a3f0ec4771449a64d4245f545f5c00f2ffca9142ef583ba6e2b5",
    ),
    "probe_distiller": (
        "dbf5c73cf6bd89029f5fc7763402d509886688c45248f836bb23d930f13f8335",
        "f8c4c489fd43b9bde1e7cbdadd11c117974cd4f33a880aee8e64dc206ada30e2",
    ),
}
# Known legacy instructions only. This is a migration aid, not authorization.
_CONFLICT = re.compile(
    r"探针不设次数上限|不要在仍有未知分支权重时|自动沉淀进全队共享事实库|"
    r"下一发最有价值且不重复的唯一探针|先定位唯一真实瓶颈|"
    r"探针建议（REQUEST_PROBE）请设|探针与主号晋升一律|no hard probe cap",
    re.I,
)


def conflict(text):
    return bool(_CONFLICT.search(text))


def _sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def effective_prompt(profile, templates):
    """Resolve old presets in memory even when storage is read-only."""
    role = getattr(profile, "role_kind", "commander")
    text = profile.system_prompt or ""
    for preset in templates:
        key = preset["template_key"]
        if preset["content_json"]["role_kind"] == role and (
            not text or _sha(text) == LEGACY[key][0]
        ):
            text = preset["content_json"]["system_prompt"]
            break
    if not text:
        text = templates[0]["content_json"]["system_prompt"]
    # Preserve stored customizations. Do not execute a conflicting custom prompt.
    if conflict(text):
        raise ApiError(
            409, "PROBE_PROMPT_REVIEW", "自定义提示含旧探针指令，请维护者复核后再试"
        )
    return text if GUIDANCE in text else text + "\n" + GUIDANCE


def _snapshot(row):
    return _sha(
        json.dumps(
            [row.title, row.description, row.content_json],
            ensure_ascii=False,
            sort_keys=True,
        )
    )


def review_defaults(
    session, space_id, templates, *, actor_name, dry_run=True, expected_digest=None
):
    """Space-scoped compare-and-apply. Never return prompts, configuration or credentials."""
    defaults = {p["template_key"]: p for p in templates}
    by_role = {p["content_json"]["role_kind"]: p for p in templates}
    items = []
    updates = []
    for model in (PromptTemplate, CommanderProfile):
        stmt = select(model).where(model.space_id == space_id).order_by(model.id)
        if model is PromptTemplate:
            stmt = stmt.where(model.category == "prompt")
        if not dry_run:
            stmt = stmt.with_for_update()
        for row in session.scalars(stmt):
            is_template = model is PromptTemplate
            preset = (
                defaults.get(row.template_key)
                if is_template
                else by_role.get(row.role_kind)
            )
            text = (
                str(row.content_json.get("system_prompt", ""))
                if is_template
                else row.system_prompt or ""
            )
            current = _snapshot(row) if is_template else _sha(text)
            proposed = None
            decision = "review_custom"
            if preset:
                key = preset["template_key"]
                proposed = (
                    _sha(
                        json.dumps(
                            [
                                preset["title"],
                                preset["description"],
                                preset["content_json"],
                            ],
                            ensure_ascii=False,
                            sort_keys=True,
                        )
                    )
                    if is_template
                    else _sha(preset["content_json"]["system_prompt"])
                )
                if current == proposed or (not is_template and not text):
                    decision = "current"
                elif current == LEGACY[key][int(is_template)] and (
                    not is_template or row.is_builtin
                ):
                    decision = "replace_default"
                    updates.append((row, preset))
            items.append(
                dict(
                    kind="template" if is_template else "profile",
                    id=str(row.id),
                    current=current,
                    proposed=proposed,
                    action=decision,
                    conflict=conflict(text),
                )
            )
    digest = _sha(json.dumps([str(space_id), items], sort_keys=True))
    if not dry_run:
        if expected_digest != digest:
            raise ApiError(409, "PROMPT_PREVIEW_CHANGED", "请按最新预演摘要确认")
        for row, preset in updates:
            if isinstance(row, PromptTemplate):
                row.title = preset["title"]
                row.description = preset["description"]
                row.content_json = dict(preset["content_json"])
            else:
                row.system_prompt = preset["content_json"]["system_prompt"]
        if updates:
            emit_activity(
                session,
                space_id=space_id,
                kind="commander.probe_prompts",
                summary=f"已升级 {len(updates)} 项原厂探针指令",
                actor_name=actor_name,
                payload={
                    "digest": digest,
                    "updated": [i for i in items if i["action"] == "replace_default"],
                },
            )
            session.flush()
    return dict(
        dry_run=dry_run,
        digest=digest,
        items=items,
        updated=0 if dry_run else len(updates),
    )
