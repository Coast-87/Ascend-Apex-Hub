"""KB Curator: automated knowledge structuring, deduplication, generalization & auto-publication.

Automated Layer 1 publication guardrails:
- Deterministic curation structures, deduplicates, and auto-publishes non-protected
  knowledge entries directly into immutable Layer 1 Releases via ``publish_entry``.
- ``hard_ban`` and ``protected_rule`` entries are strictly protected and never
  overwritten or deprecated automatically.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from bisect import bisect_right
from collections import Counter, defaultdict
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from pydantic import TypeAdapter, ValidationError
from sqlalchemy import case, or_, select
from sqlalchemy.orm import Session

from app.auth import Principal
from app.errors import ApiError
from app.governance.rules import claim_fingerprint
from app.governance.scope import Overlap, scope_overlap
from app.intake import add_evidence, add_proposal
from app.models import AuditEvent, Job, Proposal, ProposalEvent, ProposalEvidence, Space
from app.platform.events import emit_activity
from app.platform.models import (
    ExperimentRun,
    KbCurationItem,
    OpConfig,
    OpState,
    ProbeRecord,
    RuleEffectiveness,
)
from app.publisher.schemas import ReleaseEntry
from app.publisher.service import PublisherError, get_head, load_snapshot, publish_entry
from app.schemas import CandidateInput, EvidenceInput

MAX_REGEX_LEN = 200
_CANDIDATE_ADAPTER: TypeAdapter[CandidateInput] = TypeAdapter(CandidateInput)
_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+|[\u4e00-\u9fff]{2,}")

VALID_CURATION_KINDS = frozenset(
    {
        "STRUCTURIZE_DRAFT",
        "GENERALIZE_CROSS_OP",
        "MERGE_DUPLICATES",
        "SPLIT_CONFLICT_SCOPE",
        "DEPRECATE_STALE",
    }
)
VALID_CURATION_STATUSES = frozenset(
    {"pending_curate", "ready_review", "auto_submitted", "approved", "dismissed"}
)
_PROTECTED_ENFORCEMENTS = frozenset({"hard_ban", "protected_rule"})
_RECONCILIATION_KINDS = frozenset({"MERGE_DUPLICATES", "SPLIT_CONFLICT_SCOPE"})
_MERGE_SIMILARITY_PERCENT = 72


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _has_redos_risk(pat: str) -> bool:
    """Linear-time check rejecting nested/alternation quantifiers like (a+)+, ((a+))+, (a|aa)+."""
    stack: list[dict[str, bool]] = []
    i = 0
    n = len(pat)
    while i < n:
        ch = pat[i]
        if ch == "\\":
            i += 2
            continue
        if ch == "[":
            i += 1
            while i < n and pat[i] != "]":
                if pat[i] == "\\":
                    i += 2
                else:
                    i += 1
            i += 1
            continue
        if ch == "(":
            stack.append({"quant": False, "alt": False})
            i += 1
            continue
        if ch == ")" and stack:
            grp = stack.pop()
            j = i + 1
            while j < n and pat[j].isspace():
                j += 1
            repeated = j < n and pat[j] in {"+", "*", "{"}
            if repeated and (grp["quant"] or grp["alt"]):
                return True
            if stack and (repeated or grp["quant"]):
                stack[-1]["quant"] = True
            i += 1
            continue
        if ch == "|" and stack:
            stack[-1]["alt"] = True
        elif ch in {"+", "*", "{"} and stack:
            stack[-1]["quant"] = True
        i += 1
    return False


def validate_code_fingerprint(fp: Any) -> dict[str, str] | None:
    """Validate optional code_fingerprint regexes (syntax + basic ReDoS safety)."""
    if not fp:
        return None
    raw: dict[str, Any]
    if isinstance(fp, str):
        raw = {"present_pattern": fp}
    elif isinstance(fp, dict):
        raw = fp
    else:
        return None
    allowed_keys = (
        "missing_pattern",
        "present_pattern",
        "anti_pattern",
        "require_if_present_pattern",
        "must_contain_pattern",
        "file_glob",
    )
    cleaned: dict[str, str] = {}
    for key in allowed_keys:
        val = raw.get(key)
        if not isinstance(val, str) or not val.strip():
            continue
        pat = val.strip()
        if len(pat) > MAX_REGEX_LEN:
            raise ApiError(
                422,
                "INVALID_CODE_FINGERPRINT",
                f"code_fingerprint.{key} 超过最大长度 {MAX_REGEX_LEN}",
            )
        if key != "file_glob":
            if _has_redos_risk(pat):
                raise ApiError(
                    422,
                    "INVALID_CODE_FINGERPRINT",
                    f"code_fingerprint.{key} 包含高风险嵌套或分支重复量词",
                )
            if pat.count("(") > 4 or pat.count("{") > 3:
                raise ApiError(
                    422,
                    "INVALID_CODE_FINGERPRINT",
                    f"code_fingerprint.{key} 复杂度过高",
                )
            try:
                re.compile(pat)
            except re.error as exc:
                raise ApiError(
                    422,
                    "INVALID_CODE_FINGERPRINT",
                    f"code_fingerprint.{key} 正则无效: {exc}",
                ) from exc
        cleaned[key] = pat
    return cleaned or None


def _safe_fingerprint_or_none(fp: Any) -> dict[str, str] | None:
    try:
        return validate_code_fingerprint(fp)
    except ApiError:
        return None


def _dedupe_key(space_id: UUID, kind: str, op_slug: str, anchor: str) -> str:
    raw = f"{space_id}|{kind}|{op_slug}|{anchor.strip().lower()}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:40]


def _tokenize_text(text: str) -> set[str]:
    return {t.casefold() for t in _TOKEN_RE.findall(text or "") if len(t) >= 2}


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    if inter == 0:
        return 0.0
    return inter / (len(a) + len(b) - inter)


def _serialize_item(item: KbCurationItem) -> dict[str, Any]:
    return {
        "id": str(item.id),
        "op_slug": item.op_slug,
        "curation_kind": item.curation_kind,
        "source_kind": item.source_kind,
        "source_run_id": str(item.source_run_id) if item.source_run_id else None,
        "source_probe_id": str(item.source_probe_id) if item.source_probe_id else None,
        "title": item.title,
        "draft_payload": dict(item.draft_payload_json or {}),
        "evidence_payload": dict(item.evidence_payload_json or {}),
        "target_entry_ids": list(item.target_entry_ids_json or []),
        "confidence": item.confidence,
        "status": item.status,
        "proposal_id": str(item.proposal_id) if item.proposal_id else None,
        "review_note": item.review_note,
        "created_by": item.created_by,
        "reviewed_by": item.reviewed_by,
        "created_at": item.created_at.isoformat() if item.created_at else None,
        "updated_at": item.updated_at.isoformat() if item.updated_at else None,
    }


def enqueue_draft_from_judge(
    session: Session,
    space_id: UUID,
    op_state: OpState,
    run: ExperimentRun | None,
    draft: dict[str, Any],
) -> dict[str, Any] | None:
    """Persist a ``kb_draft`` produced by ``judge.py`` into ``kb_curation_items``."""
    outcome = str(draft.get("outcome") or "promoted").strip()
    source_kind = "judge_promoted" if outcome == "promoted" else "judge_rejection"
    strategy_tag = str(draft.get("strategy_tag") or "unnamed").strip()[:80]
    run_id = run.id if run is not None else None
    anchor = str(run_id) if run_id else f"{outcome}:{strategy_tag}:{draft.get('score')}"
    dkey = _dedupe_key(space_id, "STRUCTURIZE_DRAFT", op_state.op_slug, anchor)
    existing = session.scalar(
        select(KbCurationItem)
        .where(
            KbCurationItem.space_id == space_id,
            KbCurationItem.dedupe_key == dkey,
        )
        .limit(1)
    )
    if existing is not None:
        return _serialize_item(existing)

    effect = "improvement" if outcome == "promoted" else "regression"
    title = (
        f"[{'晋升' if outcome == 'promoted' else '反例'}] "
        f"{op_state.op_slug} · {strategy_tag}"
    )[:200]
    statement = str(draft.get("hypothesis") or "").strip() or (
        f"{op_state.op_slug} 策略 {strategy_tag} "
        f"{'主号晋升' if outcome == 'promoted' else '触发重大驳回/反例'}"
    )
    draft_payload: dict[str, Any] = {
        "category": "optimization" if outcome == "promoted" else "anti_pattern",
        "claim": {
            "subject": op_state.op_slug,
            "predicate": strategy_tag,
            "metric": "score",
            "direction": "higher_is_better",
            "effect": effect,
            "statement": statement[:500],
        },
        "scope": {
            "soc": "Ascend910B",
            "arch": "dav_c220",
            "cann": "9.1.0",
            "operator": op_state.op_slug,
        },
        "archetype": str(op_state.archetype or ""),
        "strategy_tag": strategy_tag,
        "mechanism_tags": list(getattr(run, "mechanism_tags_json", None) or [])[:10]
        if run is not None
        else [],
        "when_to_apply": str(draft.get("when_to_apply") or ""),
        "when_not_to_apply": str(draft.get("when_not_to_apply") or ""),
        "boundary": str(draft.get("when_to_apply") or draft.get("reason") or "")[:400],
        "requested_grade": "L1",
        "code_fingerprint": None,
        "draft_id": draft.get("draft_id"),
    }
    ev_payload: dict[str, Any] = {
        "source_type": "direct_measurement" if run is not None else "judge_summary",
        "op_slug": op_state.op_slug,
        "run_id": str(run_id) if run_id else None,
        "outcome": outcome,
        "score": draft.get("score"),
        "delta_score": draft.get("delta_score"),
        "hv": draft.get("hv"),
        "delta_hv": draft.get("delta_hv"),
        "local_proxy": run.local_proxy if run is not None else None,
        "pmu_summary": dict(run.pmu_summary_json or {})
        if run is not None and isinstance(run.pmu_summary_json, dict)
        else {},
        "reason": str(draft.get("reason") or "")[:300],
    }
    # Strip internal _request keys from stored PMU summary
    if isinstance(ev_payload.get("pmu_summary"), dict):
        ev_payload["pmu_summary"] = {
            k: v
            for k, v in ev_payload["pmu_summary"].items()
            if not str(k).startswith("_")
        }

    resolved_team_id = _resolve_run_team_id(session, space_id, run)
    row = KbCurationItem(
        space_id=space_id,
        team_id=resolved_team_id,
        op_slug=op_state.op_slug,
        curation_kind="STRUCTURIZE_DRAFT",
        source_kind=source_kind,
        source_run_id=run_id,
        title=title,
        draft_payload_json=draft_payload,
        evidence_payload_json=ev_payload,
        target_entry_ids_json=[],
        confidence="high" if outcome == "promoted" else "medium",
        status="pending_curate",
        dedupe_key=dkey,
        created_by="judge_distill",
    )
    session.add(row)
    session.flush()
    return _serialize_item(row)


def enqueue_from_mcp_propose(
    session: Session,
    space_id: UUID,
    *,
    op_slug: str,
    category: str,
    statement: str,
    predicate: str = "",
    effect: str = "improvement",
    scope: dict[str, Any] | None = None,
    run_id: UUID | None = None,
    probe_id: UUID | None = None,
    code_fingerprint: dict[str, Any] | str | None = None,
    when_to_apply: str = "",
    when_not_to_apply: str = "",
    mechanism_tags: list[str] | None = None,
    q1_q4: dict[str, str] | None = None,
    actor_name: str = "agent",
    principal: Principal | None = None,
    auto_publish: bool = False,
) -> dict[str, Any]:
    """Queue a structured KB proposal submitted by an IDE/CLI/Coder agent via ``wf_propose_kb``."""
    clean_op = str(op_slug or "").strip()[:80]
    clean_stmt = str(statement or "").strip()[:600]
    if not clean_op or not clean_stmt:
        raise ApiError(422, "INVALID_KB_PROPOSAL", "op_slug 和 statement 不能为空")
    if effect not in {
        "improvement",
        "regression",
        "neutral",
        "unsupported",
        "compatible",
        "required",
    }:
        raise ApiError(422, "INVALID_KB_EFFECT", f"不支持的 effect: {effect}")
    validated_fp = validate_code_fingerprint(code_fingerprint)

    run: ExperimentRun | None = None
    if run_id is not None:
        run = session.scalar(
            select(ExperimentRun).where(
                ExperimentRun.space_id == space_id, ExperimentRun.id == run_id
            )
        )
        if run is None:
            raise ApiError(404, "RUN_NOT_FOUND", "关联的 ExperimentRun 不存在")
    probe: ProbeRecord | None = None
    if probe_id is not None:
        probe = session.scalar(
            select(ProbeRecord).where(
                ProbeRecord.space_id == space_id, ProbeRecord.id == probe_id
            )
        )
        if probe is None:
            raise ApiError(404, "PROBE_NOT_FOUND", "关联的 ProbeRecord 不存在")

    cfg = session.scalar(
        select(OpConfig).where(
            OpConfig.space_id == space_id, OpConfig.op_slug == clean_op
        )
    )
    st = session.scalar(
        select(OpState).where(OpState.space_id == space_id, OpState.op_slug == clean_op)
    )
    merged_scope = {
        "soc": "Ascend910B",
        "arch": "dav_c220",
        "cann": cfg.cann_version if cfg else "9.1.0",
        "operator": clean_op,
        **(scope if isinstance(scope, dict) else {}),
    }
    clean_pred = (
        str(predicate or "").strip()[:80]
        or (run.strategy_tag if run and run.strategy_tag else "")
        or "distilled_rule"
    )
    anchor = f"{run_id or ''}:{probe_id or ''}:{clean_pred}:{clean_stmt[:80]}"
    dkey = _dedupe_key(space_id, "STRUCTURIZE_DRAFT", clean_op, anchor)
    existing = session.scalar(
        select(KbCurationItem)
        .where(KbCurationItem.space_id == space_id, KbCurationItem.dedupe_key == dkey)
        .limit(1)
    )
    if existing is not None:
        return {**_serialize_item(existing), "replayed": True}

    draft_payload: dict[str, Any] = {
        "category": (category or "optimization").strip()[:40],
        "claim": {
            "subject": clean_op,
            "predicate": clean_pred,
            "metric": "latency_us",
            "direction": "lower_is_better",
            "effect": effect,
            "statement": clean_stmt,
        },
        "scope": merged_scope,
        "archetype": str(st.archetype or "") if st else "",
        "strategy_tag": clean_pred,
        "mechanism_tags": [
            str(t).strip().lower()[:40]
            for t in (mechanism_tags or [])
            if str(t).strip()
        ][:10],
        "when_to_apply": str(when_to_apply or "").strip()[:400],
        "when_not_to_apply": str(when_not_to_apply or "").strip()[:400],
        "boundary": str(when_to_apply or when_not_to_apply or "").strip()[:400]
        or f"适用于 {clean_op} 及同画像算子",
        "requested_grade": "L1",
        "code_fingerprint": validated_fp,
        "q1_q4": dict(q1_q4 or {}) if isinstance(q1_q4, dict) else {},
    }
    ev_payload: dict[str, Any] = {
        "source_type": "direct_measurement" if (run or probe) else "agent_note",
        "op_slug": clean_op,
        "run_id": str(run_id) if run_id else None,
        "probe_id": str(probe_id) if probe_id else None,
        "local_proxy": run.local_proxy if run else None,
        "probe_score": (
            probe.score
            if probe and probe.score is not None
            else (run.probe_median_score if run else None)
        ),
        "hv": run.hv if run else None,
        "pmu_summary": {
            k: v
            for k, v in (run.pmu_summary_json or {}).items()
            if not str(k).startswith("_")
        }
        if run and isinstance(run.pmu_summary_json, dict)
        else {},
        "probe_conclusion": (probe.conclusion or "")[:300] if probe else "",
    }
    item = KbCurationItem(
        space_id=space_id,
        op_slug=clean_op,
        curation_kind="STRUCTURIZE_DRAFT",
        source_kind="mcp_propose",
        source_run_id=run_id,
        source_probe_id=probe_id,
        title=f"[回流] {clean_op} · {clean_pred}"[:200],
        draft_payload_json=draft_payload,
        evidence_payload_json=ev_payload,
        target_entry_ids_json=[],
        confidence="high" if (run or probe) else "medium",
        status="pending_curate",
        dedupe_key=dkey,
        created_by=actor_name[:120],
    )
    session.add(item)
    session.flush()
    emit_activity(
        session,
        space_id=space_id,
        op_slug=clean_op,
        actor_name=actor_name,
        kind="kb.curation_enqueued",
        severity="info",
        summary=f"已接收 {clean_op} 的 KB 整理候选（{clean_pred}）",
        payload={"item_id": str(item.id), "source_kind": "mcp_propose"},
    )
    if auto_publish and _auto_publish_enabled():
        _structurize_item(session, item, actor_name=actor_name, principal=principal)
    return {**_serialize_item(item), "replayed": False}


def _structurize_item(
    session: Session,
    item: KbCurationItem,
    *,
    actor_name: str = "kb_auto_publish",
    principal: Principal | None = None,
) -> None:
    """Enrich a pending curation item deterministically and auto-publish when enabled."""
    draft = dict(item.draft_payload_json or {})
    claim = draft.get("claim") if isinstance(draft.get("claim"), dict) else {}
    stmt = str(claim.get("statement") or item.title or "")
    stmt_tokens = _tokenize_text(stmt + " " + str(draft.get("strategy_tag") or ""))
    related_ids: list[str] = []
    try:
        head = get_head(session, item.space_id)
        if head.head_seq > 0:
            entries = load_snapshot(session, item.space_id, release_seq=head.head_seq)
            for entry in entries:
                ec = (
                    entry.payload.get("claim")
                    if isinstance(entry.payload.get("claim"), dict)
                    else {}
                )
                e_tokens = _tokenize_text(
                    str(ec.get("statement") or "")
                    + " "
                    + str(ec.get("predicate") or "")
                )
                if _jaccard(stmt_tokens, e_tokens) >= 0.45:
                    related_ids.append(str(entry.entry_id))
    except Exception:
        related_ids = []

    if related_ids and not item.target_entry_ids_json:
        item.target_entry_ids_json = related_ids[:5]
        draft["similar_existing_entries"] = related_ids[:5]

    if not draft.get("when_to_apply"):
        arch = str(draft.get("archetype") or "").strip()
        draft["when_to_apply"] = (
            f"适用画像：{arch}" if arch else f"适用算子：{item.op_slug}"
        )
    if not draft.get("boundary"):
        draft["boundary"] = str(draft.get("when_to_apply") or "仅限已核验实测条件")[
            :400
        ]

    # Suggest a starter fingerprint only when strategy_tag matches a well-known mechanism
    if not draft.get("code_fingerprint"):
        low_all = (stmt + " " + str(draft.get("strategy_tag") or "")).lower()
        if "mix_aiv_1_0" in low_all or "mix_aiv" in low_all:
            draft["code_fingerprint"] = {
                "missing_pattern": r"KERNEL_TYPE_AIV_ONLY",
                "present_pattern": r"KERNEL_TYPE_MIX_AIV_1_0",
            }
        elif "datacopypad" in low_all:
            draft["code_fingerprint"] = {"present_pattern": r"DataCopyPad"}
        elif "initsocstate" in low_all:
            draft["code_fingerprint"] = {
                "require_if_present_pattern": r"\b(?:Init|Process)\s*\(",
                "must_contain_pattern": r"\bInitSocState\b",
            }

    item.draft_payload_json = draft
    if item.status == "pending_curate":
        item.status = "ready_review"
    item.updated_at = _utcnow()
    session.flush()
    if _auto_publish_enabled():
        published = _auto_publish_curation_item(
            session, item, principal=principal, actor_name=actor_name
        )
        if published or (item.draft_payload_json or {}).get("auto_publish_blocked"):
            return
    _maybe_auto_submit_curation_item(session, item)


def _auto_publish_enabled() -> bool:
    return os.getenv("APEX_KB_CURATOR_AUTO_PUBLISH", "1").strip().lower() not in {
        "0",
        "false",
        "no",
        "off",
    }


def _auto_submit_enabled() -> bool:
    return os.getenv("APEX_KB_CURATOR_AUTO_SUBMIT", "1").strip().lower() not in {
        "0",
        "false",
        "no",
        "off",
    }


def _normalize_curation_fields(
    item: KbCurationItem, draft: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, Any], str, str, str, str]:
    """Return normalized (claim, scope, category, full_boundary, grade, enforcement)."""
    claim = dict(draft.get("claim") or {})
    claim.setdefault("subject", item.op_slug or "general")
    claim.setdefault("predicate", str(draft.get("strategy_tag") or "curated_rule"))
    claim.setdefault("metric", "score")
    claim.setdefault("direction", "higher_is_better")
    claim.setdefault("effect", "improvement")
    claim.setdefault("statement", item.title)

    clean_claim = {
        "subject": str(claim.get("subject") or item.op_slug or "general")[:96],
        "predicate": str(claim.get("predicate") or "curated_rule")[:96],
        "metric": str(claim.get("metric") or "score")[:96],
        "direction": str(claim.get("direction") or "higher_is_better"),
        "effect": str(claim.get("effect") or "improvement"),
        "statement": str(claim.get("statement") or item.title)[:500],
    }

    scope = dict(draft.get("scope") or {})
    scope.setdefault("soc", "Ascend910B")
    scope.setdefault("arch", "dav_c220")
    scope.setdefault("cann", "9.1.0")
    if item.op_slug and "operator" not in scope:
        scope["operator"] = item.op_slug

    category = str(draft.get("category") or "optimization")[:96]
    boundary_parts = [
        str(draft.get("boundary") or draft.get("when_to_apply") or "").strip(),
    ]
    if draft.get("when_not_to_apply"):
        boundary_parts.append(f"禁用：{str(draft['when_not_to_apply']).strip()}")
    if draft.get("code_fingerprint"):
        boundary_parts.append(
            f"指纹：{json.dumps(draft['code_fingerprint'], ensure_ascii=False)}"
        )
    full_boundary = " | ".join(p for p in boundary_parts if p)[:500] or (
        "源自 KB 自动入库"
    )

    req_grade = str(draft.get("requested_grade") or "L1")
    if item.curation_kind == "GENERALIZE_CROSS_OP" or req_grade == "L2":
        grade = "L2"
    else:
        grade = "L1"

    is_negative = category.lower() in {
        "anti_pattern",
        "pitfall",
        "negative_blacklist",
    } or clean_claim["effect"] in {"regression", "unsupported"}
    enforcement = "conditional_warn" if is_negative else "advice"
    return clean_claim, scope, category, full_boundary, grade, enforcement


def _hits_protected_entry(
    entries: list[ReleaseEntry],
    *,
    target_ids: set[str],
    claim: dict[str, Any],
    scope: dict[str, Any],
) -> ReleaseEntry | None:
    subject = str(claim.get("subject") or "").strip()
    for entry in entries:
        if entry.enforcement not in _PROTECTED_ENFORCEMENTS:
            continue
        if str(entry.entry_id) in target_ids:
            return entry
        prior_claim = (
            entry.payload.get("claim")
            if isinstance(entry.payload.get("claim"), dict)
            else {}
        )
        prior_scope = (
            entry.payload.get("scope")
            if isinstance(entry.payload.get("scope"), dict)
            else {}
        )
        if (
            subject
            and subject == str(prior_claim.get("subject") or "").strip()
            and scope_overlap(scope, prior_scope) != Overlap.DISJOINT
        ):
            return entry
    return None


def _find_duplicate_entry(
    entries: list[ReleaseEntry],
    *,
    src_hash: str,
    category: str,
    claim: dict[str, Any],
    scope: dict[str, Any],
) -> ReleaseEntry | None:
    stmt_tokens = _tokenize_text(
        str(claim.get("statement") or "") + " " + str(claim.get("predicate") or "")
    )
    effect = str(claim.get("effect") or "")
    for entry in entries:
        payload = entry.payload if isinstance(entry.payload, dict) else {}
        if payload.get("source_claim_hash") == src_hash:
            return entry
        if str(payload.get("category") or "") != category:
            continue
        prior_claim = (
            payload.get("claim") if isinstance(payload.get("claim"), dict) else {}
        )
        if str(prior_claim.get("effect") or "") != effect:
            continue
        prior_tokens = _tokenize_text(
            str(prior_claim.get("statement") or "")
            + " "
            + str(prior_claim.get("predicate") or "")
        )
        if _jaccard(stmt_tokens, prior_tokens) >= 0.85:
            prior_scope = (
                payload.get("scope") if isinstance(payload.get("scope"), dict) else {}
            )
            if scope_overlap(scope, prior_scope) == Overlap.OVERLAP:
                return entry
    return None


def _mark_linked_proposal_accepted(
    session: Session,
    item: KbCurationItem,
    *,
    release_seq: int,
    reason_code: str,
    actor_name: str,
) -> None:
    if item.proposal_id is None:
        return
    prop = session.scalar(
        select(Proposal)
        .where(Proposal.space_id == item.space_id, Proposal.id == item.proposal_id)
        .with_for_update()
    )
    if prop is None:
        return
    job = session.scalar(
        select(Job)
        .where(Job.space_id == item.space_id, Job.proposal_id == prop.id)
        .with_for_update()
    )
    if job is not None and job.status != "completed":
        job.status = "completed"
        job.last_error = None
    prop.status = "accepted"
    prop.published_release = release_seq
    session.add(
        ProposalEvent(
            space_id=prop.space_id,
            team_id=prop.team_id,
            proposal_id=prop.id,
            state="accepted",
            reason_code=reason_code,
        )
    )
    session.add(
        AuditEvent(
            space_id=prop.space_id,
            team_id=prop.team_id,
            action="kb.auto_published",
            entity_id=prop.id,
            details={
                "item_id": str(item.id),
                "published_release": release_seq,
                "actor": actor_name,
            },
        )
    )


def _ensure_audit_proposal(
    session: Session,
    item: KbCurationItem,
    *,
    principal: Principal | None,
    claim: dict[str, Any],
    scope: dict[str, Any],
    category: str,
    full_boundary: str,
    grade: str,
    req_uuid: UUID,
) -> list[UUID]:
    """Best-effort create Evidence + Proposal audit records when role/credentials permit."""
    if item.proposal_id is not None:
        ev_rows = list(
            session.scalars(
                select(ProposalEvidence.evidence_id).where(
                    ProposalEvidence.space_id == item.space_id,
                    ProposalEvidence.proposal_id == item.proposal_id,
                )
            ).all()
        )
        return list(ev_rows)

    resolved = principal
    if resolved is None:
        try:
            with session.begin_nested():
                resolved = _resolve_auto_submit_principal(session, item)
        except Exception:
            resolved = None
    if resolved is None:
        return []

    ev_ids: list[UUID] = []
    ev_src = dict(item.evidence_payload_json or {})
    round_tag = f"curate-{str(item.id)[:8]}"
    exp_tag = f"run-{str(item.source_run_id)[:8]}" if item.source_run_id else round_tag
    artifact_digest = hashlib.sha256(
        json.dumps(
            {"item": str(item.id), "evidence": ev_src, "claim": claim},
            sort_keys=True,
            default=str,
        ).encode("utf-8")
    ).hexdigest()
    ev_source_type = (
        "direct_measurement"
        if ev_src.get("source_type") == "direct_measurement"
        else "derived"
    )
    ev_payload_dict: dict[str, Any] = {
        "schema_version": 2,
        "idempotency_key": f"curator-ev-{item.id}",
        "workspace_id": str(resolved.space_id),
        "round_id": round_tag,
        "experiment_id": exp_tag,
        "problem_id": str(item.op_slug or "general")[:96],
        "operator": str(scope.get("operator") or item.op_slug or "general")[:96],
        "source_type": ev_source_type,
        "artifact_sha256": artifact_digest,
        "soc": str(scope.get("soc") or "Ascend910B")[:96],
        "arch": str(scope.get("arch") or "dav_c220")[:96],
        "cann": str(scope.get("cann") or "9.1.0")[:96],
    }
    if item.source_run_id is not None:
        ev_payload_dict["run_id"] = str(item.source_run_id)

    try:
        with session.begin_nested():
            ev_input = EvidenceInput.model_validate(ev_payload_dict)
            ev_id, _ = add_evidence(session, resolved, ev_input, req_uuid)
            ev_ids.append(ev_id)
    except Exception:
        ev_ids = []

    proposal_body: dict[str, Any] = {
        "schema_version": 2,
        "idempotency_key": f"curator-prop-{item.id}",
        "workspace_id": str(resolved.space_id),
        "round_id": round_tag,
        "operation": "propose_claim",
        "category": category,
        "claim": claim,
        "scope": scope,
        "boundary": full_boundary,
        "requested_grade": grade,
        "evidence_ids": [str(eid) for eid in ev_ids],
    }
    try:
        with session.begin_nested():
            cand = _CANDIDATE_ADAPTER.validate_python(proposal_body)
            prop_id, _ = add_proposal(session, resolved, cand, req_uuid)
            item.team_id = resolved.team_id
            item.proposal_id = prop_id
    except Exception:
        pass
    return ev_ids


def _require_reconciliation(item: KbCurationItem, note: str, now: datetime) -> None:
    draft = dict(item.draft_payload_json or {})
    draft["auto_publish_blocked"] = True
    draft["auto_publish_block_reason"] = "MANUAL_RECONCILIATION_REQUIRED"
    item.draft_payload_json = draft
    if not (item.status == "approved" and item.proposal_id is not None):
        item.status = "ready_review"
    item.review_note = (
        note or "合并/拆域建议需针对多条现行知识做显式修订，不走自动新增发布"
    )[:500]
    item.updated_at = now


def _auto_publish_curation_item(
    session: Session,
    item: KbCurationItem,
    *,
    principal: Principal | None = None,
    actor_name: str = "kb_auto_publish",
    note: str = "",
    request_id: UUID | None = None,
) -> bool:
    """Directly publish a non-protected curation item into Layer 1 Release without manual approval."""
    if item.status == "dismissed":
        return False
    draft = dict(item.draft_payload_json or {})
    if item.status == "approved" and draft.get("published_release"):
        return True
    if draft.get("auto_publish_blocked"):
        return False

    now = _utcnow()
    # 0. Merge/Split suggestions require dedicated multi-entry reconciliation; do not silent-dedupe
    if item.curation_kind in _RECONCILIATION_KINDS:
        _require_reconciliation(item, note, now)
        session.flush()
        return False

    # 1. Stale dynamic rule deprecation: demote non-protected dynamic rule directly
    if item.curation_kind == "DEPRECATE_STALE":
        ev_src = dict(item.evidence_payload_json or {})
        rule_id = str(
            ev_src.get("rule_id") or (draft.get("claim") or {}).get("predicate") or ""
        ).strip()
        if rule_id:
            rule = session.get(RuleEffectiveness, (item.space_id, rule_id))
            if rule is not None and rule.state in {"CANARY", "ACTIVE"}:
                from app.platform import skill_engine

                rule.state = "DEMOTED"
                rule.updated_at = now
                session.flush()
                skill_engine._publish_skill_release(
                    session, item.space_id, actor_name=actor_name
                )
                item.status = "approved"
                item.reviewed_by = actor_name[:120]
                item.review_note = (note or f"已自动降级失效规则 {rule_id}")[:500]
                item.updated_at = now
                session.flush()
                emit_activity(
                    session,
                    space_id=item.space_id,
                    op_slug=item.op_slug or None,
                    actor_name=actor_name,
                    kind="kb.auto_deprecated",
                    severity="warn",
                    summary=f"已自动降级连续反例规则 {rule_id}",
                    payload={"item_id": str(item.id), "rule_id": rule_id},
                )
                return True
        item.status = "dismissed"
        item.reviewed_by = actor_name[:120]
        item.review_note = (note or "目标动态规则已失效或不可自动删除受保护条目")[:500]
        item.updated_at = now
        session.flush()
        return True

    claim, scope, category, full_boundary, grade, enforcement = (
        _normalize_curation_fields(item, draft)
    )
    head = get_head(session, item.space_id)
    entries = (
        load_snapshot(session, item.space_id, release_seq=head.head_seq)
        if head.head_seq > 0
        else []
    )

    # 2. Hard guardrail: never overwrite or deprecate hard_ban / protected_rule
    target_ids = {str(x) for x in (item.target_entry_ids_json or []) if x}
    protected_hit = _hits_protected_entry(
        entries, target_ids=target_ids, claim=claim, scope=scope
    )
    if protected_hit is not None:
        draft["auto_publish_blocked"] = True
        draft["auto_publish_block_reason"] = "PROTECTED_RULE"
        item.draft_payload_json = draft
        if not (item.status == "approved" and item.proposal_id is not None):
            item.status = "ready_review"
        item.review_note = "命中受保护铁律（hard_ban/protected_rule），需维护者人工确认"
        item.updated_at = now
        session.flush()
        return False

    # 3. Deduplicate against already published Layer 1 entries
    src_hash = claim_fingerprint({"claim": claim, "boundary": full_boundary})
    dup_entry = _find_duplicate_entry(
        entries,
        src_hash=src_hash,
        category=category,
        claim=claim,
        scope=scope,
    )
    if dup_entry is not None:
        draft["published_release"] = int(head.head_seq)
        draft["published_entry_id"] = str(dup_entry.entry_id)
        item.draft_payload_json = draft
        item.status = "approved"
        item.reviewed_by = actor_name[:120]
        item.review_note = (
            note or f"已与生效知识条目 {str(dup_entry.entry_id)[:8]} 去重归档"
        )[:500]
        item.updated_at = now
        _mark_linked_proposal_accepted(
            session,
            item,
            release_seq=int(head.head_seq),
            reason_code="KB_AUTO_DEDUPED",
            actor_name=actor_name,
        )
        session.flush()
        emit_activity(
            session,
            space_id=item.space_id,
            op_slug=item.op_slug or None,
            actor_name=actor_name,
            kind="kb.auto_deduped",
            severity="info",
            summary=f"知识条目「{item.title}」已与现行知识去重归档",
            payload={
                "item_id": str(item.id),
                "entry_id": str(dup_entry.entry_id),
                "release_seq": int(head.head_seq),
            },
        )
        return True

    # 4. Best-effort audit proposal + direct immutable Layer 1 publication
    req_uuid = request_id or uuid4()
    ev_ids = _ensure_audit_proposal(
        session,
        item,
        principal=principal,
        claim=claim,
        scope=scope,
        category=category,
        full_boundary=full_boundary,
        grade=grade,
        req_uuid=req_uuid,
    )
    entry_payload: dict[str, Any] = {
        "category": category,
        "claim": claim,
        "scope": scope,
        "boundary": full_boundary,
        "source_claim_hash": src_hash,
        "evidence_fingerprints": [],
    }
    if draft.get("when_to_apply"):
        entry_payload["when_to_apply"] = str(draft["when_to_apply"])[:400]
    if draft.get("when_not_to_apply"):
        entry_payload["when_not_to_apply"] = str(draft["when_not_to_apply"])[:400]
    if draft.get("code_fingerprint"):
        entry_payload["code_fingerprint"] = draft["code_fingerprint"]
    if draft.get("mechanism_tags"):
        entry_payload["mechanism_tags"] = list(draft["mechanism_tags"])[:10]
    if draft.get("archetype"):
        entry_payload["archetype"] = str(draft["archetype"])[:80]
    if item.title:
        entry_payload["title"] = item.title[:200]

    policy_version = (
        session.scalar(select(Space.policy_version).where(Space.id == item.space_id))
        or 1
    )
    entry = ReleaseEntry(
        entry_id=uuid4(),
        revision=1,
        payload=entry_payload,
        grade=grade,
        enforcement=enforcement,
        evidence_ids=sorted(set(ev_ids)),
    )
    actual = None
    last_err: PublisherError | None = None
    cur_head = head
    for attempt in range(3):
        try:
            with session.begin_nested():
                actual = publish_entry(
                    session,
                    item.space_id,
                    expected_head=cur_head.head_seq,
                    expected_epoch=cur_head.invalidation_epoch,
                    entry=entry,
                    policy_version=int(policy_version),
                )
            break
        except PublisherError as exc:
            last_err = exc
            if exc.code == "STALE_DECISION" and attempt < 2:
                cur_head = get_head(session, item.space_id)
                policy_version = (
                    session.scalar(
                        select(Space.policy_version).where(Space.id == item.space_id)
                    )
                    or 1
                )
                continue
            break

    if actual is None:
        err_code = last_err.code if last_err is not None else "PUBLISH_FAILED"
        err_msg = last_err.message if last_err is not None else "自动发布失败"
        draft["auto_publish_blocked"] = True
        draft["auto_publish_block_reason"] = err_code
        item.draft_payload_json = draft
        if not (item.status == "approved" and item.proposal_id is not None):
            item.status = "ready_review"
        item.review_note = f"自动发布受阻（{err_code}）：{err_msg}"[:500]
        item.updated_at = now
        session.flush()
        return False

    draft["published_release"] = int(actual.release_seq)
    draft["published_entry_id"] = str(entry.entry_id)
    item.draft_payload_json = draft
    item.status = "approved"
    item.reviewed_by = actor_name[:120]
    item.review_note = (note or f"全自动核验并发布生效（v{actual.release_seq}）")[:500]
    item.updated_at = now
    _mark_linked_proposal_accepted(
        session,
        item,
        release_seq=int(actual.release_seq),
        reason_code="KB_AUTO_PUBLISHED",
        actor_name=actor_name,
    )
    session.flush()
    emit_activity(
        session,
        space_id=item.space_id,
        op_slug=item.op_slug or None,
        actor_name=actor_name,
        kind="kb.published",
        severity="success",
        summary=f"知识库已自动发布生效（v{actual.release_seq}）：{item.title}",
        payload={
            "item_id": str(item.id),
            "entry_id": str(entry.entry_id),
            "release_seq": int(actual.release_seq),
            "enforcement": enforcement,
            "grade": grade,
        },
    )
    return True


def _resolve_run_team_id(
    session: Session, space_id: UUID, run: ExperimentRun | None
) -> UUID | None:
    """Resolve the exact owning team_id of an ExperimentRun without cross-team guessing."""
    if run is None:
        return None
    from app.models import AgentCredential, UserMembership

    if run.agent_id:
        try:
            agent_uuid = UUID(str(run.agent_id))
            cred_team = session.scalar(
                select(AgentCredential.team_id)
                .where(
                    AgentCredential.space_id == space_id,
                    AgentCredential.id == agent_uuid,
                )
                .limit(1)
            )
            if cred_team is not None:
                return cred_team
        except (ValueError, TypeError):
            pass
    if run.author_user_id is not None:
        user_teams = list(
            session.scalars(
                select(UserMembership.team_id).where(
                    UserMembership.space_id == space_id,
                    UserMembership.user_id == run.author_user_id,
                )
            ).all()
        )
        if len(user_teams) == 1:
            return user_teams[0]
    return None


def _resolve_auto_submit_principal(
    session: Session, item: KbCurationItem
) -> Principal | None:
    """Resolve an active, non-expired, write-scoped AgentCredential for the exact owning team."""
    from app.models import AgentCredential, Membership

    target_team_id = item.team_id
    if target_team_id is None and item.source_run_id is not None:
        run_row = session.scalar(
            select(ExperimentRun).where(
                ExperimentRun.space_id == item.space_id,
                ExperimentRun.id == item.source_run_id,
            )
        )
        target_team_id = _resolve_run_team_id(session, item.space_id, run_row)
    if target_team_id is None:
        # Only fall back to space membership when the space strictly belongs to a single team
        space_teams = list(
            session.scalars(
                select(Membership.team_id)
                .where(Membership.space_id == item.space_id)
                .limit(2)
            ).all()
        )
        if len(space_teams) == 1:
            target_team_id = space_teams[0]
    if target_team_id is None:
        return None

    now = _utcnow()
    creds = list(
        session.scalars(
            select(AgentCredential)
            .where(
                AgentCredential.space_id == item.space_id,
                AgentCredential.team_id == target_team_id,
                AgentCredential.revoked_at.is_(None),
                AgentCredential.expires_at > now,
            )
            .order_by(AgentCredential.created_at.asc())
            .limit(20)
        ).all()
    )
    required_scopes = {"proposals:write", "evidence:write"}
    for cred in creds:
        actual_scopes = frozenset(str(sc) for sc in (cred.scopes or []) if sc)
        if required_scopes.issubset(actual_scopes):
            return Principal(
                space_id=cred.space_id,
                team_id=cred.team_id,
                agent_id=cred.id,
                scopes=actual_scopes,
                display_name="kb_curator",
            )
    return None


def _maybe_auto_submit_curation_item(session: Session, item: KbCurationItem) -> bool:
    """Auto-submit high-confidence direct-measurement drafts into deterministic intake.

    Strictly obeys the two-stage governance boundary: only creates a candidate
    Proposal + Evidence in ``app.intake`` (which still flows through
    ``app.governance.rules`` and ``worker.py``). Never bypasses governance or
    touches protected/hard_ban rules.
    """
    if not _auto_submit_enabled():
        return False
    if item.status != "ready_review" or item.proposal_id is not None:
        return False
    if item.curation_kind != "STRUCTURIZE_DRAFT":
        return False
    if item.source_run_id is None or item.confidence != "high":
        return False
    if item.target_entry_ids_json:
        return False
    ev_src = (
        item.evidence_payload_json
        if isinstance(item.evidence_payload_json, dict)
        else {}
    )
    if ev_src.get("source_type") != "direct_measurement":
        return False
    principal = _resolve_auto_submit_principal(session, item)
    if principal is None:
        return False
    try:
        with session.begin_nested():
            res = approve_curation_item(
                session,
                principal,
                item.id,
                note="高置信度实测草稿自动提交至确定性治理队列",
                final_status="auto_submitted",
            )
            return bool(res.get("proposal_id"))
    except Exception:
        return False


def process_one_curation_cycle(engine) -> bool:
    """Process one queued curation item deterministically and auto-publish when enabled."""
    from sqlalchemy.orm import Session as _Session

    eligible_statuses = (
        ("pending_curate", "ready_review", "auto_submitted")
        if _auto_publish_enabled()
        else ("pending_curate",)
    )
    priority_order = case(
        (KbCurationItem.status == "pending_curate", 0),
        (KbCurationItem.status == "ready_review", 1),
        else_=2,
    )
    with _Session(engine) as session, session.begin():
        item = session.scalar(
            select(KbCurationItem)
            .where(
                KbCurationItem.status.in_(eligible_statuses),
                or_(
                    KbCurationItem.draft_payload_json[
                        "auto_publish_blocked"
                    ].astext.is_(None),
                    KbCurationItem.draft_payload_json["auto_publish_blocked"].astext
                    != "true",
                ),
            )
            .order_by(priority_order.asc(), KbCurationItem.created_at.asc())
            .with_for_update(skip_locked=True)
            .limit(1)
        )
        if item is None:
            return False
        _structurize_item(session, item)
        return True


def list_curation_items(
    session: Session,
    space_id: UUID,
    *,
    status: str | None = None,
    curation_kind: str | None = None,
    op_slug: str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    stmt = select(KbCurationItem).where(KbCurationItem.space_id == space_id)
    if status:
        stmt = stmt.where(KbCurationItem.status == status)
    if curation_kind:
        stmt = stmt.where(KbCurationItem.curation_kind == curation_kind)
    if op_slug:
        stmt = stmt.where(KbCurationItem.op_slug == op_slug)
    rows = list(
        session.scalars(
            stmt.order_by(KbCurationItem.created_at.desc()).limit(
                max(1, min(limit, 200))
            )
        ).all()
    )
    return [_serialize_item(r) for r in rows]


def dismiss_curation_item(
    session: Session,
    space_id: UUID,
    item_id: UUID,
    *,
    reviewer_name: str,
    note: str = "",
) -> dict[str, Any]:
    item = session.scalar(
        select(KbCurationItem)
        .where(KbCurationItem.space_id == space_id, KbCurationItem.id == item_id)
        .with_for_update()
    )
    if item is None:
        raise ApiError(404, "CURATION_ITEM_NOT_FOUND", "知识整理项不存在")
    item.status = "dismissed"
    item.reviewed_by = reviewer_name[:120]
    item.review_note = (note or "")[:500]
    item.updated_at = _utcnow()
    session.flush()
    emit_activity(
        session,
        space_id=space_id,
        op_slug=item.op_slug or None,
        actor_name=reviewer_name,
        kind="kb.curation_dismissed",
        severity="info",
        summary=f"已归档忽略 KB 整理项「{item.title}」",
        payload={"item_id": str(item.id)},
    )
    return _serialize_item(item)


def approve_curation_item(
    session: Session,
    principal: Principal,
    item_id: UUID,
    *,
    code_fingerprint: dict[str, Any] | str | None = None,
    when_to_apply: str | None = None,
    when_not_to_apply: str | None = None,
    statement: str | None = None,
    boundary: str | None = None,
    note: str = "",
    request_id: UUID | str | None = None,
    final_status: str = "approved",
) -> dict[str, Any]:
    """Convert a curation item into a real Evidence + Proposal via ``app.intake``."""
    try:
        req_uuid = (
            request_id
            if isinstance(request_id, UUID)
            else UUID(str(request_id))
            if request_id
            else uuid4()
        )
    except (ValueError, TypeError):
        req_uuid = uuid4()

    item = session.scalar(
        select(KbCurationItem)
        .where(
            KbCurationItem.space_id == principal.space_id,
            KbCurationItem.id == item_id,
        )
        .with_for_update()
    )
    if item is None:
        raise ApiError(404, "CURATION_ITEM_NOT_FOUND", "知识整理项不存在")
    if item.status in {"approved", "auto_submitted"} and item.proposal_id is not None:
        has_edits = any(
            (
                code_fingerprint is not None,
                when_to_apply is not None,
                when_not_to_apply is not None,
                boundary is not None,
                statement is not None and bool(statement.strip()),
            )
        )
        if item.status == "auto_submitted" and has_edits:
            raise ApiError(
                409,
                "CURATION_ALREADY_SUBMITTED",
                "该条目已自动提交至治理队列，不能静默覆写已提交提案；请直接确认归档或在正式提案中修订",
            )
        draft_cur = dict(item.draft_payload_json or {})
        if item.status == "approved" and has_edits:
            if code_fingerprint is not None:
                draft_cur["code_fingerprint"] = validate_code_fingerprint(
                    code_fingerprint
                )
            if when_to_apply is not None:
                draft_cur["when_to_apply"] = when_to_apply.strip()[:400]
            if when_not_to_apply is not None:
                draft_cur["when_not_to_apply"] = when_not_to_apply.strip()[:400]
            if boundary is not None:
                draft_cur["boundary"] = boundary.strip()[:400]
            if statement is not None and statement.strip():
                cl = dict(draft_cur.get("claim") or {})
                cl["statement"] = statement.strip()[:600]
                draft_cur["claim"] = cl
            item.draft_payload_json = draft_cur
            if note:
                item.review_note = note[:500]
            item.updated_at = _utcnow()
            session.flush()
        if final_status == "approved" and item.status == "auto_submitted":
            actor_label = (
                principal.display_name
                or principal.username
                or str(principal.agent_id)[:8]
            )[:120]
            if _auto_publish_enabled() and not draft_cur.get("published_release"):
                _auto_publish_curation_item(
                    session,
                    item,
                    principal=principal,
                    actor_name=actor_label,
                    note=note,
                    request_id=req_uuid,
                )
            else:
                item.status = "approved"
                item.reviewed_by = actor_label
                if note:
                    item.review_note = note[:500]
                item.updated_at = _utcnow()
                session.flush()
        return {**_serialize_item(item), "replayed": True}
    if item.status == "dismissed":
        raise ApiError(409, "CURATION_ITEM_DISMISSED", "该整理项已归档忽略")

    draft = dict(item.draft_payload_json or {})
    if code_fingerprint is not None:
        draft["code_fingerprint"] = validate_code_fingerprint(code_fingerprint)
    if when_to_apply is not None:
        draft["when_to_apply"] = when_to_apply.strip()[:400]
    if when_not_to_apply is not None:
        draft["when_not_to_apply"] = when_not_to_apply.strip()[:400]
    if boundary is not None:
        draft["boundary"] = boundary.strip()[:400]

    claim = dict(draft.get("claim") or {})
    if statement is not None and statement.strip():
        claim["statement"] = statement.strip()[:600]
    claim.setdefault("subject", item.op_slug or "general")
    claim.setdefault("predicate", str(draft.get("strategy_tag") or "curated_rule"))
    claim.setdefault("metric", "score")
    claim.setdefault("direction", "higher_is_better")
    claim.setdefault("effect", "improvement")
    claim.setdefault("statement", item.title)

    scope = dict(draft.get("scope") or {})
    scope.setdefault("soc", "Ascend910B")
    scope.setdefault("arch", "dav_c220")
    scope.setdefault("cann", "9.1.0")
    if item.op_slug and "operator" not in scope:
        scope["operator"] = item.op_slug

    ev_ids: list[UUID] = []
    ev_src = dict(item.evidence_payload_json or {})
    round_tag = f"curate-{str(item.id)[:8]}"
    exp_tag = f"run-{str(item.source_run_id)[:8]}" if item.source_run_id else round_tag
    artifact_digest = hashlib.sha256(
        json.dumps(
            {"item": str(item.id), "evidence": ev_src, "claim": claim},
            sort_keys=True,
            default=str,
        ).encode("utf-8")
    ).hexdigest()
    ev_source_type = (
        "direct_measurement"
        if ev_src.get("source_type") == "direct_measurement"
        else "derived"
    )
    ev_payload_dict: dict[str, Any] = {
        "schema_version": 2,
        "idempotency_key": f"curator-ev-{item.id}",
        "workspace_id": str(principal.space_id),
        "round_id": round_tag,
        "experiment_id": exp_tag,
        "problem_id": str(item.op_slug or "general")[:96],
        "operator": str(scope.get("operator") or item.op_slug or "general")[:96],
        "source_type": ev_source_type,
        "artifact_sha256": artifact_digest,
        "soc": str(scope.get("soc") or "Ascend910B")[:96],
        "arch": str(scope.get("arch") or "dav_c220")[:96],
        "cann": str(scope.get("cann") or "9.1.0")[:96],
    }
    if item.source_run_id is not None:
        ev_payload_dict["run_id"] = str(item.source_run_id)
    try:
        ev_input = EvidenceInput.model_validate(ev_payload_dict)
        ev_id, _ = add_evidence(session, principal, ev_input, req_uuid)
        ev_ids.append(ev_id)
    except (ApiError, ValidationError):
        ev_ids = []

    head = get_head(session, principal.space_id)
    target_uuid: UUID | None = None
    target_rev: int | None = None
    if item.target_entry_ids_json and head.head_seq > 0:
        try:
            cand_tid = UUID(str(item.target_entry_ids_json[0]))
            entries = load_snapshot(
                session, principal.space_id, release_seq=head.head_seq
            )
            matched_entry = next((e for e in entries if e.entry_id == cand_tid), None)
            if matched_entry is not None:
                target_uuid = matched_entry.entry_id
                target_rev = matched_entry.revision
        except (ValueError, TypeError):
            target_uuid = None
            target_rev = None

    operation = "propose_claim"
    if (
        target_uuid is not None
        and target_rev is not None
        and head.head_seq > 0
        and item.curation_kind in {"DEPRECATE_STALE", "GENERALIZE_CROSS_OP"}
    ):
        operation = (
            "report_conflict"
            if item.curation_kind == "DEPRECATE_STALE"
            else "request_promotion"
        )

    boundary_parts = [
        str(draft.get("boundary") or draft.get("when_to_apply") or "").strip(),
    ]
    if draft.get("when_not_to_apply"):
        boundary_parts.append(f"禁用：{str(draft['when_not_to_apply']).strip()}")
    if draft.get("code_fingerprint"):
        boundary_parts.append(
            f"指纹：{json.dumps(draft['code_fingerprint'], ensure_ascii=False)}"
        )
    full_boundary = " | ".join(p for p in boundary_parts if p)[:500] or (
        "源自 KB Curator 审核确认"
    )

    proposal_body: dict[str, Any] = {
        "schema_version": 2,
        "idempotency_key": f"curator-prop-{item.id}",
        "workspace_id": str(principal.space_id),
        "round_id": round_tag,
        "operation": operation,
        "category": str(draft.get("category") or "optimization")[:96],
        "claim": {
            "subject": str(claim["subject"])[:96],
            "predicate": str(claim["predicate"])[:96],
            "metric": str(claim["metric"])[:96],
            "direction": str(claim["direction"]),
            "effect": str(claim["effect"]),
            "statement": str(claim["statement"])[:500],
        },
        "scope": scope,
        "boundary": full_boundary,
        "requested_grade": str(draft.get("requested_grade") or "L1"),
        "evidence_ids": [str(eid) for eid in ev_ids],
    }
    if operation != "propose_claim":
        proposal_body["target_id"] = str(target_uuid)
        proposal_body["expected_revision"] = target_rev
        proposal_body["base_release"] = head.head_seq

    try:
        cand = _CANDIDATE_ADAPTER.validate_python(proposal_body)
        prop_id, _ = add_proposal(session, principal, cand, req_uuid)
    except (ApiError, ValidationError, ValueError) as exc:
        raise ApiError(
            422,
            "CURATION_PROPOSAL_INVALID",
            f"转正式治理提案校验失败: {exc}",
        ) from exc

    item.draft_payload_json = draft
    item.status = (
        final_status if final_status in {"approved", "auto_submitted"} else "approved"
    )
    item.team_id = principal.team_id
    item.proposal_id = prop_id
    item.reviewed_by = (
        principal.display_name or principal.username or str(principal.agent_id)[:8]
    )[:120]
    item.review_note = (note or "")[:500]
    item.updated_at = _utcnow()
    session.flush()
    if final_status == "approved" and _auto_publish_enabled():
        published_ok = _auto_publish_curation_item(
            session,
            item,
            principal=principal,
            actor_name=item.reviewed_by,
            note=note,
            request_id=req_uuid,
        )
        if published_ok:
            return {
                **_serialize_item(item),
                "proposal_id": str(prop_id),
                "replayed": False,
            }
    is_auto = item.status == "auto_submitted"
    emit_activity(
        session,
        space_id=principal.space_id,
        op_slug=item.op_slug or None,
        actor_name=item.reviewed_by,
        kind="kb.curation_auto_submitted" if is_auto else "kb.curation_approved",
        severity="info" if is_auto else "success",
        summary=(
            f"KB Curator 已将高置信度实测草稿「{item.title}」自动提交至治理队列"
            if is_auto
            else f"已批准 KB 整理项「{item.title}」并提交治理队列"
        ),
        payload={"item_id": str(item.id), "proposal_id": str(prop_id)},
    )
    return {**_serialize_item(item), "proposal_id": str(prop_id), "replayed": False}


def _duplicate_pairs(
    entries: list[ReleaseEntry], tokens: list[set[str]]
) -> Iterator[tuple[int, int, float]]:
    """Exact Jaccard join, in the original snapshot pair order."""
    # A match at 0.72 can miss at most floor(0.28 * n) tokens from
    # either side. In a common ordering, the first shared token must
    # therefore occur in both prefixes. Rare words prune the most pairs.
    frequencies = Counter(word for words in tokens for word in words)
    postings: dict[str, list[int]] = defaultdict(list)
    prefixes = {}
    for i, words in enumerate(tokens):
        if entries[i].enforcement in _PROTECTED_ENFORCEMENTS or len(words) < 3:
            continue
        length = len(words) * (100 - _MERGE_SIMILARITY_PERCENT) // 100 + 1
        prefix = sorted(words, key=lambda word: (frequencies[word], word))[:length]
        prefixes[i] = prefix
        for word in prefix:
            postings[word].append(i)

    for i, prefix in prefixes.items():
        candidates = {j for word in prefix for j in postings[word] if j > i}
        category = entries[i].payload.get("category")
        for j in sorted(candidates):
            if category != entries[j].payload.get("category"):
                continue
            sim = _jaccard(tokens[i], tokens[j])
            if sim >= _MERGE_SIMILARITY_PERCENT / 100:
                yield i, j, sim


def _opposing_pairs(claims: list[dict]) -> Iterator[tuple[int, int]]:
    """Pair opposite effects on a common predicate, including protected rules."""
    opposite = {"improvement": "regression", "regression": "improvement"}
    groups: dict[tuple[str, str], list[int]] = defaultdict(list)
    keys = []
    for i, claim in enumerate(claims):
        predicate = str(claim.get("predicate") or "").lower()
        effect = str(claim.get("effect") or "")
        keys.append((predicate, effect))
        groups[predicate, effect].append(i)
    for i, (predicate, effect) in enumerate(keys):
        if effect in opposite:
            matches = groups.get((predicate, opposite[effect]), ())
            for j in matches[bisect_right(matches, i) :]:
                yield i, j


def run_periodic_curation_scan(session: Session, space_id: UUID) -> dict[str, Any]:
    """Periodic KB curator scan generating cross-op, merge, split-scope, and stale proposals.

    Strictly read-only on published Releases and protected/hard_ban rules.
    """
    created: list[dict[str, Any]] = []
    counts: Counter[str] = Counter()

    # Pair suggestions never advance a release. Check only this bounded set
    # of keys, including previously dismissed rows, and retain snapshot order.
    suggestions: dict[str, KbCurationItem] = {}

    def _flush_suggestions() -> None:
        if not suggestions:
            return
        existing = session.scalars(
            select(KbCurationItem.dedupe_key).where(
                KbCurationItem.space_id == space_id,
                KbCurationItem.dedupe_key.in_(suggestions.keys()),
            )
        )
        for key in existing:
            suggestions.pop(key, None)
        if _auto_publish_enabled():
            for row in suggestions.values():
                _require_reconciliation(row, "", _utcnow())
        session.add_all(suggestions.values())
        session.flush()
        for row in suggestions.values():
            created.append(_serialize_item(row))
            counts[row.curation_kind] += 1
        suggestions.clear()

    def _add_if_new(
        *,
        kind: str,
        op_slug: str,
        anchor: str,
        title: str,
        draft_payload: dict[str, Any],
        evidence_payload: dict[str, Any],
        target_entry_ids: list[str],
        confidence: str = "medium",
    ) -> None:
        dkey = _dedupe_key(space_id, kind, op_slug, anchor)
        row = KbCurationItem(
            space_id=space_id,
            op_slug=op_slug[:80],
            curation_kind=kind,
            source_kind="periodic_scan",
            title=title[:200],
            draft_payload_json=draft_payload,
            evidence_payload_json=evidence_payload,
            target_entry_ids_json=target_entry_ids,
            confidence=confidence,
            status="ready_review",
            dedupe_key=dkey,
            created_by="kb_curator",
        )
        if kind in _RECONCILIATION_KINDS:
            # Supplying the UUID lets SQLAlchemy batch INSERT RETURNING.
            row.id = uuid4()
            suggestions.setdefault(dkey, row)
            if len(suggestions) >= 500:
                _flush_suggestions()
            return
        exists_row = session.scalar(
            select(KbCurationItem.id)
            .where(
                KbCurationItem.space_id == space_id,
                KbCurationItem.dedupe_key == dkey,
            )
            .limit(1)
        )
        if exists_row is not None:
            return
        session.add(row)
        session.flush()
        if _auto_publish_enabled():
            _auto_publish_curation_item(session, row, actor_name="kb_auto_publish")
        created.append(_serialize_item(row))
        counts[kind] += 1

    # 1. Cross-op generalization from winning ExperimentRuns sharing mechanism_tags or strategy_tag
    promoted_runs = list(
        session.scalars(
            select(ExperimentRun).where(
                ExperimentRun.space_id == space_id,
                ExperimentRun.decision.in_(("promoted", "promoted_main")),
            )
        ).all()
    )
    tag_ops: dict[str, set[str]] = defaultdict(set)
    tag_runs: dict[str, list[str]] = defaultdict(list)
    for run in promoted_runs:
        tags = list(getattr(run, "mechanism_tags_json", None) or [])
        if not tags and run.strategy_tag:
            tags = [run.strategy_tag.strip().lower()]
        for tag in tags:
            clean_tag = str(tag).strip().lower()
            if clean_tag:
                tag_ops[clean_tag].add(run.op_slug)
                tag_runs[clean_tag].append(str(run.id))
    for tag, ops in sorted(tag_ops.items()):
        if len(ops) >= 2:
            _add_if_new(
                kind="GENERALIZE_CROSS_OP",
                op_slug="",
                anchor=f"tag:{tag}:{','.join(sorted(ops))}",
                title=f"[跨题泛化] 机制 '{tag}' 在 {len(ops)} 道算子实测晋升",
                draft_payload={
                    "category": "optimization",
                    "claim": {
                        "subject": "Ascend910B",
                        "predicate": tag,
                        "metric": "score",
                        "direction": "higher_is_better",
                        "effect": "improvement",
                        "statement": (
                            f"机制 '{tag}' 已在 {', '.join(sorted(ops)[:5])} 实测晋升，建议升级为 L2 跨题规则"
                        ),
                    },
                    "scope": {"soc": "Ascend910B", "arch": "dav_c220", "cann": "9.1.0"},
                    "requested_grade": "L2",
                    "when_to_apply": f"命中相似画像算子（已验证：{', '.join(sorted(ops)[:5])}）",
                },
                evidence_payload={
                    "source_type": "cross_op_summary",
                    "ops": sorted(ops),
                    "run_ids": tag_runs[tag][:20],
                },
                target_entry_ids=[],
                confidence="high",
            )

    # 2. Published entry scan: duplicate merge + conflict split-scope + stale deprecation
    head = get_head(session, space_id)
    if head.head_seq > 0:
        entries = load_snapshot(session, space_id, release_seq=head.head_seq)
        claims = []
        tokens = []
        for entry in entries:
            claim = entry.payload.get("claim")
            if not isinstance(claim, dict):
                claim = {}
            claims.append(claim)
            tokens.append(
                _tokenize_text(
                    str(claim.get("statement") or "")
                    + " "
                    + str(claim.get("predicate") or "")
                )
            )

        # 2a. Merge near-duplicates in the same category.
        for i, j, sim in _duplicate_pairs(entries, tokens):
            e1, e2, c1 = entries[i], entries[j], claims[i]
            pair = sorted([str(e1.entry_id), str(e2.entry_id)])
            _add_if_new(
                kind="MERGE_DUPLICATES",
                op_slug=str((e1.payload.get("scope") or {}).get("operator") or ""),
                anchor=":".join(pair),
                title=f"[去重合并] 相似条目合并建议（相似度 {sim:.2f}）",
                draft_payload={
                    "category": str(e1.payload.get("category") or "optimization"),
                    "claim": dict(c1),
                    "scope": dict(e1.payload.get("scope") or {}),
                    "similarity": round(sim, 3),
                    "merged_evidence_count": len(
                        set(e1.evidence_ids) | set(e2.evidence_ids)
                    ),
                },
                evidence_payload={
                    "source_type": "duplicate_detection",
                    "entry_a": str(e1.entry_id),
                    "entry_b": str(e2.entry_id),
                    "union_evidence_ids": sorted(
                        {str(x) for x in e1.evidence_ids}
                        | {str(x) for x in e2.evidence_ids}
                    ),
                },
                target_entry_ids=pair,
                confidence="medium",
            )

        # 2b. Split conflict scope (opposite effects on overlapping scopes)
        for i, j in _opposing_pairs(claims):
            e1, e2, c1 = entries[i], entries[j], claims[i]
            s1 = e1.payload.get("scope") or {}
            s2 = e2.payload.get("scope") or {}
            overlap = scope_overlap(s1, s2)
            if overlap in (Overlap.OVERLAP, Overlap.UNKNOWN):
                pair = sorted([str(e1.entry_id), str(e2.entry_id)])
                _add_if_new(
                    kind="SPLIT_CONFLICT_SCOPE",
                    op_slug=str(s1.get("operator") or ""),
                    anchor=":".join(pair),
                    title=f"[冲突拆域] '{c1.get('predicate')}' 存在正反例区间重叠",
                    draft_payload={
                        "category": str(e1.payload.get("category") or "optimization"),
                        "claim": dict(c1),
                        "scope": dict(s1),
                        "conflict_scope": dict(s2),
                        "overlap_status": overlap.value,
                        "when_not_to_apply": "与反例作用域相交前需先拆分为互斥区间",
                    },
                    evidence_payload={
                        "source_type": "conflict_detection",
                        "overlap": overlap.value,
                        "entry_a": str(e1.entry_id),
                        "entry_b": str(e2.entry_id),
                    },
                    target_entry_ids=pair,
                    confidence="high" if overlap == Overlap.OVERLAP else "medium",
                )

        _flush_suggestions()

    # 3. Deprecate stale dynamic rules (RuleEffectiveness only holds DO/AVOID dynamic rules)
    stale_rules = list(
        session.scalars(
            select(RuleEffectiveness).where(
                RuleEffectiveness.space_id == space_id,
                RuleEffectiveness.state.in_(("CANARY", "ACTIVE", "DEMOTED")),
                RuleEffectiveness.counterexample_count >= 2,
                RuleEffectiveness.win_count == 0,
            )
        ).all()
    )
    for rule in stale_rules:
        _add_if_new(
            kind="DEPRECATE_STALE",
            op_slug="",
            anchor=f"rule:{rule.rule_id}",
            title=f"[淘汰建议] 规则 {rule.rule_id} 连续 {rule.counterexample_count} 次反例且零成功",
            draft_payload={
                "category": "deprecation",
                "claim": {
                    "subject": "skill_rule",
                    "predicate": rule.rule_id,
                    "metric": "score",
                    "direction": "higher_is_better",
                    "effect": "regression",
                    "statement": f"建议降级/撤销规则 {rule.rule_id}（反例 {rule.counterexample_count} 次，成功 0 次）",
                },
                "scope": dict(rule.scope_json or {"soc": "Ascend910B"}),
                "requested_grade": "UNVERIFIED",
            },
            evidence_payload={
                "source_type": "effectiveness_decay",
                "rule_id": rule.rule_id,
                "counterexample_count": rule.counterexample_count,
                "win_count": rule.win_count,
            },
            target_entry_ids=[],
            confidence="medium",
        )

    if created and not _auto_publish_enabled():
        emit_activity(
            session,
            space_id=space_id,
            actor_name="kb_curator",
            kind="kb.curation_scanned",
            severity="info",
            summary=f"KB 全空间扫描新增 {len(created)} 条待审策划建议",
            payload={"created_count": len(created), "by_kind": dict(counts)},
        )
    return {
        "created_count": len(created),
        "auto_published_count": sum(
            1 for item in created if item.get("status") == "approved"
        ),
        "by_kind": dict(counts),
        "items": created,
    }


__all__ = [
    "VALID_CURATION_KINDS",
    "VALID_CURATION_STATUSES",
    "approve_curation_item",
    "dismiss_curation_item",
    "enqueue_draft_from_judge",
    "enqueue_from_mcp_propose",
    "list_curation_items",
    "process_one_curation_cycle",
    "run_periodic_curation_scan",
    "validate_code_fingerprint",
]
