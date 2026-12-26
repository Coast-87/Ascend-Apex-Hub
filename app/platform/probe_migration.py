"""H12: Legacy probe data inventory, dry-run/batched append-only migration, verification, and shadow observe diff."""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections import Counter, defaultdict
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from pydantic import ValidationError
from sqlalchemy import func, select, tuple_
from sqlalchemy.orm import Session

from app.auth import Principal
from app.errors import ApiError
from app.platform import (
    commander,
    probe_governance,
    probe_guidance,
    probe_plans,
    probe_protocol,
    probes,
)
from app.platform.models import (
    CommandCenterTask,
    ExperimentRun,
    JudgeSubmission,
    OpConfig,
    ProbeEvent,
    ProbeFact,
    ProbeRecord,
    ResearchEntry,
)
from app.platform.research import ledger as research_ledger
from app.platform.research.index import fingerprint
from app.platform.research.schema import Batch, Entry, Scope

MIGRATION_TASK_ID = UUID("00000000-0000-4000-8000-00000000a120")

# Patterns that over-claim full sample restoration from totalNum / single attribute only
_TOTALNUM_ONLY_RE = re.compile(r"totalnum|总点数|尺寸", re.IGNORECASE)
_FULL_CLAIM_RE = re.compile(
    r"完整还原|全部还原|整体还原|100%\s*还原|已还原全部", re.IGNORECASE
)


def _require_maintainer(principal: Principal) -> None:
    if "maintainer:write" not in principal.scopes:
        raise ApiError(
            403, "MAINTAINER_REQUIRED", "仅维护者可执行历史迁移、复核或影子对比"
        )


def _sha256(obj: Any) -> str:
    raw = json.dumps(obj, sort_keys=True, ensure_ascii=False, default=str).encode(
        "utf-8"
    )
    return hashlib.sha256(raw).hexdigest()


def _resolve_scope(
    cfg: OpConfig | None,
    op_slug: str,
    scope_defaults: dict[str, str] | None = None,
) -> tuple[Scope | None, list[str]]:
    """Resolve real scope without fabricating platform/competition/problem identity."""
    defaults = scope_defaults or {}
    platform = (
        defaults.get("platform") or os.getenv("APEX_RESEARCH_PLATFORM") or ""
    ).strip()
    competition_id = (
        defaults.get("competition_id")
        or os.getenv("APEX_RESEARCH_COMPETITION_ID")
        or ""
    ).strip()
    problem_id = (
        str(cfg.problem_id).strip()
        if cfg is not None and cfg.problem_id is not None
        else ""
    )
    missing: list[str] = []
    if not platform:
        missing.append("platform")
    if not competition_id:
        missing.append("competition_id")
    if not problem_id:
        missing.append("problem_id")
    if missing:
        return None, missing
    try:
        scope = Scope(
            platform=platform,
            competition_id=competition_id,
            problem_id=problem_id,
            op_slug=op_slug,
        )
    except ValidationError as exc:
        # Only identify unusable fields, never return their raw values.
        return None, [str(e["loc"][0]) for e in exc.errors() if e["loc"]]
    return scope, []


def _existing_mappings(session: Session, space_id: UUID) -> dict[str, dict[str, Any]]:
    rows = session.scalars(
        select(ProbeEvent)
        .where(
            ProbeEvent.space_id == space_id,
            ProbeEvent.task_id == MIGRATION_TASK_ID,
            ProbeEvent.kind == "migration_map",
        )
        .order_by(ProbeEvent.created_at.asc(), ProbeEvent.id.asc())
    ).all()
    out: dict[str, dict[str, Any]] = {}
    for r in rows:
        p = r.payload if isinstance(r.payload, dict) else {}
        legacy_key = str(p.get("legacy_key") or "")
        if legacy_key:
            out[legacy_key] = p
    return out


def _detect_overclaim_metadata(text: str) -> dict[str, Any]:
    """Preserve raw historical claim while flagging invalid single-attribute overall coverage claims."""
    if _TOTALNUM_ONLY_RE.search(text or "") and _FULL_CLAIM_RE.search(text or ""):
        return {
            "overclaim_preserved": True,
            "confirmed_attributes": ["totalNum"],
            "untested_attributes": ["dtype", "rank", "stride", "mask", "layout"],
            "overall_restoration": "UNKNOWN",
            "note": "历史原文保留；仅证实 totalNum 时其余属性仍未测，整体还原率未知",
        }
    return {}


def inventory(
    session: Session,
    principal: Principal,
    *,
    op_slug: str | None = None,
    scope_defaults: dict[str, str] | None = None,
) -> dict[str, Any]:
    """M1: Inventory legacy probe records, facts, submissions, in-flight tasks, orphans, and templates."""
    _require_maintainer(principal)
    space_id = principal.space_id

    op_stmt = select(OpConfig).where(OpConfig.space_id == space_id)
    if op_slug:
        op_stmt = op_stmt.where(OpConfig.op_slug == op_slug)
    configs = {
        c.op_slug: c for c in session.scalars(op_stmt.order_by(OpConfig.op_slug))
    }

    rec_stmt = select(ProbeRecord).where(ProbeRecord.space_id == space_id)
    fact_stmt = select(ProbeFact).where(ProbeFact.space_id == space_id)
    sub_stmt = select(JudgeSubmission).where(JudgeSubmission.space_id == space_id)
    task_stmt = select(CommandCenterTask).where(CommandCenterTask.space_id == space_id)
    run_stmt = select(ExperimentRun).where(ExperimentRun.space_id == space_id)
    if op_slug:
        rec_stmt = rec_stmt.where(ProbeRecord.op_slug == op_slug)
        fact_stmt = fact_stmt.where(ProbeFact.op_slug == op_slug)
        sub_stmt = sub_stmt.where(JudgeSubmission.op_slug == op_slug)
        task_stmt = task_stmt.where(CommandCenterTask.op_slug == op_slug)
        run_stmt = run_stmt.where(ExperimentRun.op_slug == op_slug)

    records = session.scalars(
        rec_stmt.order_by(ProbeRecord.created_at, ProbeRecord.id)
    ).all()
    facts = session.scalars(
        fact_stmt.order_by(ProbeFact.created_at, ProbeFact.id)
    ).all()
    subs = session.scalars(sub_stmt).all()
    tasks = session.scalars(task_stmt).all()
    run_count = int(
        session.scalar(select(func.count()).select_from(run_stmt.subquery())) or 0
    )

    record_ids = {r.id for r in records}
    record_ops = {r.id: r.op_slug for r in records}
    # When op_slug filtered, resolve cross-op parent records within the same space
    missing_parent_ids = {
        f.probe_record_id
        for f in facts
        if f.probe_record_id is not None and f.probe_record_id not in record_ids
    }
    if missing_parent_ids:
        for pid, pop in session.execute(
            select(ProbeRecord.id, ProbeRecord.op_slug).where(
                ProbeRecord.space_id == space_id,
                ProbeRecord.id.in_(missing_parent_ids),
            )
        ).all():
            record_ids.add(pid)
            record_ops[pid] = pop
    mappings = _existing_mappings(session, space_id)

    per_op: dict[str, dict[str, Any]] = defaultdict(
        lambda: {
            "records": 0,
            "in_flight_records": 0,
            "facts_active": 0,
            "facts_deprecated": 0,
            "orphan_facts": 0,
            "cross_op_facts": 0,
            "judge_submissions": 0,
            "in_flight_tasks": 0,
            "mapped_items": 0,
            "scope_ready": False,
            "missing_identity_fields": [],
        }
    )

    orphan_facts: list[str] = []
    cross_op_facts: list[str] = []
    in_flight_records: list[str] = []
    for r in records:
        slot = per_op[r.op_slug]
        slot["records"] += 1
        if r.status in {"reserved", "queued", "running"}:
            slot["in_flight_records"] += 1
            in_flight_records.append(str(r.id))
        if f"record:{r.id}" in mappings:
            slot["mapped_items"] += 1

    for f in facts:
        slot = per_op[f.op_slug]
        if f.status == "deprecated":
            slot["facts_deprecated"] += 1
        else:
            slot["facts_active"] += 1
        if f.probe_record_id is not None:
            if f.probe_record_id not in record_ids:
                slot["orphan_facts"] += 1
                orphan_facts.append(str(f.id))
            elif record_ops.get(f.probe_record_id) != f.op_slug:
                slot["cross_op_facts"] += 1
                cross_op_facts.append(str(f.id))
        if f"fact:{f.id}" in mappings:
            slot["mapped_items"] += 1

    for s in subs:
        per_op[s.op_slug]["judge_submissions"] += 1
    for t in tasks:
        if t.op_slug and t.status in {
            "proposed",
            "queued",
            "acknowledged",
            "running",
            "waiting_evidence",
        }:
            per_op[t.op_slug]["in_flight_tasks"] += 1

    for slug in sorted(set(configs.keys()) | set(per_op.keys())):
        scope, missing = _resolve_scope(configs.get(slug), slug, scope_defaults)
        per_op[slug]["scope_ready"] = scope is not None
        per_op[slug]["missing_identity_fields"] = missing

    tpl_review = probe_guidance.review_defaults(
        session,
        space_id,
        commander.BUILTIN_PROMPT_TEMPLATES,
        actor_name=principal.display_name or "maintainer",
        dry_run=True,
    )
    research_count = int(
        session.scalar(
            select(func.count(ResearchEntry.id)).where(
                ResearchEntry.space_id == space_id
            )
        )
        or 0
    )

    digest_payload = {
        "records": [
            (str(r.id), r.status, r.updated_at.isoformat() if r.updated_at else "")
            for r in records
        ],
        "facts": [
            (str(f.id), f.status, f.updated_at.isoformat() if f.updated_at else "")
            for f in facts
        ],
        "mapped": sorted(mappings.keys()),
    }
    return {
        "space_id": str(space_id),
        "op_slug": op_slug,
        "inventory_digest": _sha256(digest_payload),
        "totals": {
            "probe_records": len(records),
            "in_flight_records": len(in_flight_records),
            "probe_facts": len(facts),
            "active_facts": sum(1 for f in facts if f.status != "deprecated"),
            "deprecated_facts": sum(1 for f in facts if f.status == "deprecated"),
            "orphan_facts": len(orphan_facts),
            "cross_op_facts": len(cross_op_facts),
            "judge_submissions": len(subs),
            "experiment_runs": run_count,
            "existing_research_entries": research_count,
            "mapped_legacy_items": len(mappings),
        },
        "per_op": dict(sorted(per_op.items())),
        "orphan_fact_ids": orphan_facts[:50],
        "cross_op_fact_ids": cross_op_facts[:50],
        "in_flight_record_ids": in_flight_records[:50],
        "template_review_digest": tpl_review.get("digest"),
        "template_actions": Counter(
            item.get("action") for item in tpl_review.get("items", [])
        ),
        "rollout": probe_governance.current_rollout_mode(
            session, space_id, op_slug=op_slug
        ),
    }


def _plan_legacy_items(
    session: Session,
    space_id: UUID,
    *,
    op_slug: str | None = None,
    scope_defaults: dict[str, str] | None = None,
) -> dict[str, Any]:
    configs = {
        c.op_slug: c
        for c in session.scalars(select(OpConfig).where(OpConfig.space_id == space_id))
    }
    rec_stmt = select(ProbeRecord).where(ProbeRecord.space_id == space_id)
    fact_stmt = select(ProbeFact).where(ProbeFact.space_id == space_id)
    if op_slug:
        rec_stmt = rec_stmt.where(ProbeRecord.op_slug == op_slug)
        fact_stmt = fact_stmt.where(ProbeFact.op_slug == op_slug)

    records = session.scalars(
        rec_stmt.order_by(ProbeRecord.created_at.asc(), ProbeRecord.id.asc())
    ).all()
    facts = session.scalars(
        fact_stmt.order_by(ProbeFact.created_at.asc(), ProbeFact.id.asc())
    ).all()
    record_by_id = {r.id: r for r in records}
    missing_parent_ids = {
        f.probe_record_id
        for f in facts
        if f.probe_record_id is not None and f.probe_record_id not in record_by_id
    }
    extra_parent_ops: dict[UUID, str] = {}
    if missing_parent_ids:
        for pid, pop in session.execute(
            select(ProbeRecord.id, ProbeRecord.op_slug).where(
                ProbeRecord.space_id == space_id,
                ProbeRecord.id.in_(missing_parent_ids),
            )
        ).all():
            extra_parent_ops[pid] = pop
    mappings = _existing_mappings(session, space_id)

    planned: list[dict[str, Any]] = []
    duplicates: list[dict[str, Any]] = []
    quarantined: list[dict[str, Any]] = []
    deprecated_excluded: list[dict[str, Any]] = []
    conflicts: list[dict[str, Any]] = []
    seen_submissions: dict[tuple[str, str], str] = {}
    conflicted_record_ids: set[UUID] = set()
    quarantined_record_ids: set[UUID] = set()

    for r in records:
        legacy_key = f"record:{r.id}"
        sub_id = (r.submission_id or "").strip()
        if legacy_key in mappings:
            if sub_id:
                seen_submissions.setdefault((r.op_slug, sub_id), legacy_key)
            duplicates.append(
                {
                    "legacy_key": legacy_key,
                    "entry_id": mappings[legacy_key].get("entry_id"),
                }
            )
            continue
        scope, missing = _resolve_scope(
            configs.get(r.op_slug), r.op_slug, scope_defaults
        )
        if scope is None:
            quarantined_record_ids.add(r.id)
            quarantined.append(
                {
                    "legacy_key": legacy_key,
                    "op_slug": r.op_slug,
                    "reason": "missing_scope_identity",
                    "missing": missing,
                }
            )
            continue
        if sub_id:
            sub_key = (r.op_slug, sub_id)
            if sub_key in seen_submissions:
                conflicted_record_ids.add(r.id)
                conflicts.append(
                    {
                        "legacy_key": legacy_key,
                        "op_slug": r.op_slug,
                        "reason": "duplicate_submission_id",
                        "submission_id": sub_id,
                        "first_legacy_key": seen_submissions[sub_key],
                    }
                )
                continue
            seen_submissions[sub_key] = legacy_key

        now = datetime.now(UTC)
        entry_id = f"legacy-rec-{r.id}"
        raw_avail = r.reported_at or r.updated_at or r.created_at or now
        available_at = min(raw_avail, now)
        observed_at = (
            min(r.created_at, available_at)
            if r.created_at is not None
            else available_at
        )
        exec_map = {
            "completed": "success",
            "failed": "failed",
            "cancelled": "interrupted",
            "reserved": "pending",
            "queued": "pending",
            "running": "running",
        }
        execution = exec_map.get(r.status or "", "unknown")
        validity = (
            "invalid"
            if r.is_noise_only
            else (
                "partial"
                if execution == "success" and r.score is not None
                else "unknown"
            )
        )
        rm = r.raw_metrics_json if isinstance(r.raw_metrics_json, dict) else {}
        safe_rm = {
            k: v
            for k, v in rm.items()
            if k
            in {
                "vis_score",
                "hv",
                "baseline_score",
                "baseline_hv",
                "paired_delta_score",
                "paired_delta_hv",
                "paired_node_id",
                "local_proxy",
                "w_bi_ratio",
            }
        }
        overclaim = _detect_overclaim_metadata(r.conclusion or "")
        try:
            entry = Entry(
                id=entry_id,
                kind="observation",
                subject=r.target_signature or r.probe_kind or r.op_slug,
                attribute=r.probe_kind or "legacy_probe",
                observed_at=observed_at,
                available_at=available_at,
                execution=execution,  # type: ignore[arg-type]
                validity=validity,  # type: ignore[arg-type]
                verdict="unknown",
                acceptance="pending",
                grade="D",
                value_state="VALUE" if r.score is not None else "UNKNOWN",
                data={
                    "legacy_source": "probe_record",
                    "legacy_id": str(r.id),
                    "legacy_status": r.status,
                    "legacy_probe_kind": r.probe_kind,
                    "target_signature": r.target_signature,
                    "score": r.score,
                    "est_hid": r.est_hid,
                    "is_noise_only": bool(r.is_noise_only),
                    "node_noise_tag": r.node_noise_tag,
                    **({"submission_id": sub_id} if sub_id else {}),
                    "conclusion_raw": (r.conclusion or "")[:500],
                    "metrics": safe_rm,
                    **overclaim,
                },
            )
        except ValidationError:
            quarantined_record_ids.add(r.id)
            quarantined.append(
                {
                    "legacy_key": legacy_key,
                    "op_slug": r.op_slug,
                    "reason": "invalid_legacy_entry",
                }
            )
            continue
        planned.append(
            {
                "legacy_key": legacy_key,
                "legacy_kind": "probe_record",
                "legacy_id": str(r.id),
                "op_slug": r.op_slug,
                "entry_id": entry_id,
                "scope": scope,
                "entry": entry,
                "source_fingerprint": _sha256(
                    [
                        str(r.id),
                        r.status,
                        r.score,
                        r.conclusion,
                        sub_id,
                        r.created_at,
                        r.reported_at,
                        r.updated_at,
                    ]
                ),
                "watermark": (
                    (r.created_at or available_at).isoformat(),
                    str(r.id),
                ),
            }
        )

    for f in facts:
        legacy_key = f"fact:{f.id}"
        if legacy_key in mappings:
            duplicates.append(
                {
                    "legacy_key": legacy_key,
                    "entry_id": mappings[legacy_key].get("entry_id"),
                }
            )
            continue
        if f.status == "deprecated":
            deprecated_excluded.append(
                {
                    "legacy_key": legacy_key,
                    "op_slug": f.op_slug,
                    "reason": "deprecated_not_injected",
                }
            )
            continue
        # Cross-op mixed, orphan, or conflicted/quarantined parent record quarantine
        if f.probe_record_id is not None:
            parent = record_by_id.get(f.probe_record_id)
            parent_op = (
                parent.op_slug
                if parent is not None
                else extra_parent_ops.get(f.probe_record_id)
            )
            if parent_op is None:
                quarantined.append(
                    {
                        "legacy_key": legacy_key,
                        "op_slug": f.op_slug,
                        "reason": "orphan_probe_record_ref",
                        "probe_record_id": str(f.probe_record_id),
                    }
                )
                continue
            if parent_op != f.op_slug:
                quarantined.append(
                    {
                        "legacy_key": legacy_key,
                        "op_slug": f.op_slug,
                        "reason": "cross_op_record_mismatch",
                        "record_op_slug": parent_op,
                    }
                )
                continue
            if f.probe_record_id in conflicted_record_ids:
                quarantined.append(
                    {
                        "legacy_key": legacy_key,
                        "op_slug": f.op_slug,
                        "reason": "parent_record_conflicted",
                        "probe_record_id": str(f.probe_record_id),
                    }
                )
                continue
            if f.probe_record_id in quarantined_record_ids:
                quarantined.append(
                    {
                        "legacy_key": legacy_key,
                        "op_slug": f.op_slug,
                        "reason": "parent_record_quarantined",
                        "probe_record_id": str(f.probe_record_id),
                    }
                )
                continue

        scope, missing = _resolve_scope(
            configs.get(f.op_slug), f.op_slug, scope_defaults
        )
        if scope is None:
            quarantined.append(
                {
                    "legacy_key": legacy_key,
                    "op_slug": f.op_slug,
                    "reason": "missing_scope_identity",
                    "missing": missing,
                }
            )
            continue

        now = datetime.now(UTC)
        entry_id = f"legacy-fact-{f.id}"
        raw_avail = f.updated_at or f.created_at or now
        available_at = min(raw_avail, now)
        observed_at = (
            min(f.created_at, available_at)
            if f.created_at is not None
            else available_at
        )
        overclaim = _detect_overclaim_metadata(f.fact_text or "")
        # Legacy verified/pinned retains old semantics in data, never auto-promoted to accepted confirmed claim
        supports = [f"legacy-rec-{f.probe_record_id}"] if f.probe_record_id else []
        try:
            entry = Entry(
                id=entry_id,
                kind="claim",
                subject=f.target_signature or f.op_slug,
                attribute=f.category or "legacy_fact",
                observed_at=observed_at,
                available_at=available_at,
                execution="unknown",
                validity="unknown",
                verdict="unknown",
                acceptance="pending",
                grade="D",
                value_state="UNKNOWN",
                supports=supports,
                reason="legacy_migration_pending_review",
                data={
                    "legacy_source": "probe_fact",
                    "legacy_id": str(f.id),
                    "legacy_status": f.status,
                    "legacy_verified": f.status in {"verified", "pinned"},
                    "legacy_pinned": f.status == "pinned",
                    "legacy_confidence": f.confidence,
                    "fact_text_raw": (f.fact_text or "")[:600],
                    "target_signature": f.target_signature,
                    "created_by": f.created_by,
                    **overclaim,
                },
            )
        except ValidationError:
            quarantined.append(
                {
                    "legacy_key": legacy_key,
                    "op_slug": f.op_slug,
                    "reason": "invalid_legacy_entry",
                }
            )
            continue
        planned.append(
            {
                "legacy_key": legacy_key,
                "legacy_kind": "probe_fact",
                "legacy_id": str(f.id),
                "op_slug": f.op_slug,
                "entry_id": entry_id,
                "scope": scope,
                "entry": entry,
                "source_fingerprint": _sha256(
                    [
                        str(f.id),
                        f.status,
                        f.fact_text,
                        f.target_signature,
                        f.created_at,
                        f.updated_at,
                    ]
                ),
                "watermark": (
                    (f.created_at or available_at).isoformat(),
                    str(f.id),
                ),
            }
        )

    preview_digest = _sha256(
        {
            "planned": [
                (
                    x["legacy_key"],
                    x["source_fingerprint"],
                    x["scope"].model_dump(),
                    x["entry"].model_dump(exclude={"observed_at", "available_at"}),
                )
                for x in planned
            ],
            "duplicates": [x["legacy_key"] for x in duplicates],
            "quarantined": quarantined,
            "conflicts": conflicts,
            "deprecated": [x["legacy_key"] for x in deprecated_excluded],
        }
    )
    return {
        "planned": planned,
        "duplicates": duplicates,
        "quarantined": quarantined,
        "deprecated_excluded": deprecated_excluded,
        "conflicts": conflicts,
        "preview_digest": preview_digest,
    }


def migrate_legacy(
    session: Session,
    principal: Principal,
    *,
    op_slug: str | None = None,
    batch_size: int = 50,
    dry_run: bool = True,
    expected_digest: str | None = None,
    scope_defaults: dict[str, str] | None = None,
    batch_id: str | None = None,
) -> dict[str, Any]:
    """M2 (dry_run=True) & M3 (dry_run=False): Idempotent batched append-only migration.

    Preserves original ProbeRecord/ProbeFact/JudgeSubmission rows untouched.
    dry_run performs zero business writes, reservations, lease renewals, or external calls.
    """
    _require_maintainer(principal)
    if batch_size < 1 or batch_size > 500:
        raise ApiError(422, "INVALID_BATCH_SIZE", "batch_size 必须在 1 到 500 之间")

    if not dry_run and (
        not isinstance(expected_digest, str)
        or not re.fullmatch(r"[0-9a-f]{64}", expected_digest)
    ):
        raise ApiError(
            422,
            "MIGRATION_PREVIEW_REQUIRED",
            "正式导入须提供本批预演返回的 64 位小写十六进制 expected_digest",
        )

    plan = _plan_legacy_items(
        session,
        principal.space_id,
        op_slug=op_slug,
        scope_defaults=scope_defaults,
    )
    # Bind the confirmation to the scope and batch the maintainer actually previewed.
    preview_digest = _sha256(
        [principal.space_id, op_slug, batch_size, plan["preview_digest"]]
    )
    if not dry_run and expected_digest != preview_digest:
        raise ApiError(
            409,
            "MIGRATION_PREVIEW_STALE",
            "预演后源数据已发生变化，请重新执行预演并确认最新摘要",
        )

    selected = plan["planned"][:batch_size]
    remaining = max(0, len(plan["planned"]) - len(selected))
    run_batch_id = batch_id or f"mig-{uuid4().hex[:12]}"

    if dry_run:
        return {
            "dry_run": True,
            "batch_id": run_batch_id,
            "preview_digest": preview_digest,
            "would_import": len(selected),
            "remaining_after_batch": remaining,
            "duplicates_skipped": len(plan["duplicates"]),
            "quarantined_count": len(plan["quarantined"]),
            "deprecated_excluded_count": len(plan["deprecated_excluded"]),
            "conflicts_count": len(plan["conflicts"]),
            "sample_entries": [
                {
                    "legacy_key": x["legacy_key"],
                    "entry_id": x["entry_id"],
                    "op_slug": x["op_slug"],
                    "kind": x["entry"].kind,
                    "overclaim_preserved": bool(
                        x["entry"].data.get("overclaim_preserved")
                    ),
                }
                for x in selected[:20]
            ],
            "quarantined": plan["quarantined"][:50],
            "conflicts": plan["conflicts"][:50],
            "deprecated_excluded": plan["deprecated_excluded"][:50],
            "writes_performed": 0,
        }

    # Group selected entries by Scope (preserving ordering so records precede facts!)
    by_scope: dict[tuple[str, str, str, str], list[dict[str, Any]]] = defaultdict(list)
    for item in selected:
        sc: Scope = item["scope"]
        by_scope[(sc.platform, sc.competition_id, sc.problem_id, sc.op_slug)].append(
            item
        )

    imported_count = 0
    replayed_count = 0
    failed_items: list[dict[str, Any]] = []
    watermarks: dict[str, Any] = {}

    for _scope_key, group in by_scope.items():
        scope = group[0]["scope"]
        batch = Batch(
            scope=scope,
            entries=[g["entry"] for g in group],
            dry_run=False,
            producer="legacy_migration",
            protocol_version="1",
        )
        try:
            with session.begin_nested():
                res = research_ledger.ingest(session, principal, batch)
                batch_new = int(res.get("new", 0))
                batch_replayed = int(res.get("duplicates", 0))
                batch_watermarks = {}
                for g in group:
                    ev_key = probe_plans.digest("migration_map", g["legacy_key"])
                    existing_map = session.scalar(
                        select(ProbeEvent.id).where(
                            ProbeEvent.space_id == principal.space_id,
                            ProbeEvent.kind == "migration_map",
                            ProbeEvent.event_key == ev_key,
                        )
                    )
                    if existing_map is None:
                        session.add(
                            ProbeEvent(
                                space_id=principal.space_id,
                                task_id=MIGRATION_TASK_ID,
                                actor_id=principal.agent_id,
                                revision=1,
                                kind="migration_map",
                                event_key=ev_key,
                                payload={
                                    "batch_id": run_batch_id,
                                    "legacy_key": g["legacy_key"],
                                    "legacy_kind": g["legacy_kind"],
                                    "legacy_id": g["legacy_id"],
                                    "op_slug": g["op_slug"],
                                    "entry_id": g["entry_id"],
                                    "scope": scope.model_dump(),
                                    "source_fingerprint": g["source_fingerprint"],
                                    "watermark": list(g["watermark"]),
                                },
                            )
                        )
                    batch_watermarks[g["op_slug"]] = list(g["watermark"])
                session.flush()
        except Exception:
            remaining += len(group)
            # Shared by the API response and the audit log. Driver errors can
            # contain SQL parameters or the original private record.
            failed_items.append(
                {
                    "op_slug": scope.op_slug,
                    "count": len(group),
                    "error": "MIGRATION_BATCH_FAILED",
                }
            )

        else:
            # Count a group only after the savepoint itself has committed.
            imported_count += batch_new
            replayed_count += batch_replayed
            watermarks.update(batch_watermarks)

    # Record batch audit event
    session.add(
        ProbeEvent(
            space_id=principal.space_id,
            task_id=MIGRATION_TASK_ID,
            actor_id=principal.agent_id,
            revision=1,
            kind="migration_batch",
            event_key=probe_plans.digest("migration_batch", run_batch_id, uuid4()),
            payload={
                "batch_id": run_batch_id,
                "op_slug": op_slug,
                "preview_digest": preview_digest,
                "imported": imported_count,
                "replayed_zero_new": replayed_count,
                "remaining_after_batch": remaining,
                "duplicates_skipped": len(plan["duplicates"]),
                "quarantined_count": len(plan["quarantined"]),
                "deprecated_excluded_count": len(plan["deprecated_excluded"]),
                "conflicts_count": len(plan["conflicts"]),
                "failed_batches": failed_items,
                "watermarks": watermarks,
            },
        )
    )
    session.flush()
    return {
        "dry_run": False,
        "batch_id": run_batch_id,
        "preview_digest": preview_digest,
        "imported": imported_count,
        "replayed_zero_new": replayed_count,
        "remaining_after_batch": remaining,
        "duplicates_skipped": len(plan["duplicates"]),
        "quarantined_count": len(plan["quarantined"]),
        "deprecated_excluded_count": len(plan["deprecated_excluded"]),
        "conflicts_count": len(plan["conflicts"]),
        "failed_batches": failed_items,
        "watermarks": watermarks,
    }


def verify_migration(
    session: Session,
    principal: Principal,
    *,
    op_slug: str | None = None,
    scope_defaults: dict[str, str] | None = None,
) -> dict[str, Any]:
    """M4: Cross-check legacy records, mappings, deprecated isolation, duplicate receipts, and in-flight state."""
    _require_maintainer(principal)
    space_id = principal.space_id
    mappings = _existing_mappings(session, space_id)
    if op_slug:
        mappings = {k: v for k, v in mappings.items() if v.get("op_slug") == op_slug}

    expected = {
        (fingerprint(v.get("scope")), str(v.get("entry_id") or "")): v.get("scope")
        for v in mappings.values()
    }
    found_rows = (
        {
            (row.scope_hash, row.entry_id): row
            for row in session.scalars(
                select(ResearchEntry).where(
                    ResearchEntry.space_id == space_id,
                    tuple_(ResearchEntry.scope_hash, ResearchEntry.entry_id).in_(
                        list(expected)
                    ),
                )
            )
            if row.scope_json == expected[(row.scope_hash, row.entry_id)]
        }
        if expected
        else {}
    )

    missing_entries = sorted(eid for _, eid in expected.keys() - found_rows.keys())
    auto_confirmed_legacy = [
        eid
        for (_, eid), row in found_rows.items()
        if isinstance(row.record_json, dict)
        and row.record_json.get("kind") == "claim"
        and row.record_json.get("acceptance") == "accepted"
        and (row.record_json.get("data") or {}).get("legacy_source") == "probe_fact"
    ]
    deprecated_fact_ids = {
        f"legacy-fact-{fid}"
        for fid in session.scalars(
            select(ProbeFact.id).where(
                ProbeFact.space_id == space_id,
                ProbeFact.status == "deprecated",
            )
        ).all()
    }
    leaked_deprecated = sorted(deprecated_fact_ids & {eid for _, eid in found_rows})

    plan = _plan_legacy_items(
        session, space_id, op_slug=op_slug, scope_defaults=scope_defaults
    )
    batches = session.scalars(
        select(ProbeEvent)
        .where(
            ProbeEvent.space_id == space_id,
            ProbeEvent.task_id == MIGRATION_TASK_ID,
            ProbeEvent.kind == "migration_batch",
        )
        .order_by(ProbeEvent.created_at.desc())
        .limit(10)
    ).all()

    return {
        "space_id": str(space_id),
        "op_slug": op_slug,
        "mapped_count": len(mappings),
        "verified_entries_present": len(found_rows),
        "missing_entries": missing_entries,
        "auto_confirmed_legacy_violations": auto_confirmed_legacy,
        "leaked_deprecated_violations": leaked_deprecated,
        "pending_to_import": len(plan["planned"]),
        "quarantined_count": len(plan["quarantined"]),
        "conflicts_count": len(plan["conflicts"]),
        "deprecated_excluded_count": len(plan["deprecated_excluded"]),
        "passed": (
            not missing_entries and not auto_confirmed_legacy and not leaked_deprecated
        ),
        "recent_batches": [
            {
                "at": b.created_at.isoformat() if b.created_at else None,
                **(b.payload if isinstance(b.payload, dict) else {}),
            }
            for b in batches
        ],
    }


def observe_compare(
    session: Session,
    principal: Principal,
    *,
    op_slug: str,
    probe_kind: str = "hidden_score",
    target_signature: str,
    goal: str = "",
    hypothesis: str = "",
    force: bool = False,
    execution_mode: str = "review_only",
    record_diff: bool = True,
) -> dict[str, Any]:
    """Shadow observe mode: compare legacy vs V2 decision with ZERO extra execution, budget, or external calls."""
    _require_maintainer(principal)
    space_id = principal.space_id
    sig = target_signature.strip()
    if not sig:
        raise ApiError(422, "SIGNATURE_REQUIRED", "target_signature 不能为空")

    valid_modes = set(probe_protocol.ROLES.keys())
    clean_mode = (execution_mode or "").strip().lower()
    if clean_mode not in valid_modes:
        raise ApiError(
            422,
            "INVALID_EXECUTION_MODE",
            f"execution_mode 必须为 {', '.join(sorted(valid_modes))}",
        )
    clean_kind = (probe_kind or "hidden_score").strip()

    # Read-only legacy decision simulation aligned with probes.reserve_probe (no DB writes!)
    now = datetime.now(UTC)
    existing_rec = session.scalar(
        select(ProbeRecord)
        .where(
            ProbeRecord.space_id == space_id,
            ProbeRecord.op_slug == op_slug,
            ProbeRecord.probe_kind == clean_kind,
            ProbeRecord.target_signature == sig,
            *probes._reusable_probe_conditions(),
        )
        .order_by(ProbeRecord.created_at.desc())
        .limit(1)
    )
    in_flight = session.scalar(
        select(ProbeRecord)
        .where(
            ProbeRecord.space_id == space_id,
            ProbeRecord.op_slug == op_slug,
            ProbeRecord.probe_kind == clean_kind,
            ProbeRecord.target_signature == sig,
            probes._active_in_flight_clause(now),
        )
        .order_by(ProbeRecord.created_at.desc())
        .limit(1)
    )
    legacy_action = "PROCEED"
    if in_flight is not None:
        legacy_action = "IN_FLIGHT_WAIT"
    elif existing_rec is not None and not force:
        legacy_action = "DUPLICATE_REUSED"
    else:
        capped = probes.soft_limit(session, space_id, op_slug, now)
        if capped and not force:
            legacy_action = "SOFT_PROBE_CAP_REACHED"

    # Read-only V2 protocol decision simulation (no DB writes, no budget deduction!)
    inferred_mode = probe_protocol.legacy_mode(clean_kind)
    v2_blocked_reason = None
    if clean_mode == "external_measurement":
        v2_blocked_reason = "EXTERNAL_GATE_DISABLED"
        v2_action = "DENIED_EXTERNAL_DISABLED"
    elif clean_mode in {"review_only", "plan_only"}:
        v2_action = "REVIEW_ONLY_ZERO_EXECUTION"
    elif in_flight is not None:
        v2_action = "IN_FLIGHT_WAIT"
    elif existing_rec is not None:
        v2_action = "REUSE_CANDIDATE_PENDING_COMPATIBILITY"
    else:
        v2_action = "PLAN_REQUIRED_WITH_EXPLICIT_PERMIT"

    diverged = legacy_action != v2_action
    diff_payload = {
        "op_slug": op_slug,
        "probe_kind": clean_kind,
        "target_signature": sig[:160],
        "requested_mode": clean_mode,
        "inferred_legacy_mode": inferred_mode,
        "force_flag": bool(force),
        "legacy_decision": legacy_action,
        "v2_decision": v2_action,
        "v2_blocked_reason": v2_blocked_reason,
        "diverged": diverged,
        "shadow_side_effects": {
            "attempts_created": 0,
            "budget_deducted": 0,
            "external_calls": 0,
            "records_mutated": 0,
        },
        "rollout_mode": probe_governance.current_rollout_mode(
            session, space_id, op_slug=op_slug
        )["effective_mode"],
    }
    if record_diff:
        session.add(
            ProbeEvent(
                space_id=space_id,
                task_id=MIGRATION_TASK_ID,
                actor_id=principal.agent_id,
                revision=1,
                kind="observe_diff",
                event_key=probe_plans.digest("observe_diff", op_slug, sig, uuid4()),
                payload=diff_payload,
            )
        )
        session.flush()
    return diff_payload
