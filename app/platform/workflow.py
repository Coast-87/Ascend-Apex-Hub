"""Stateful operator workflow, bucket leasing, CAS submission, and anti-loop engine (0-LLM)."""

from __future__ import annotations

import difflib
import hashlib
import io
import json
import math
import os
import re
import statistics
import tarfile
from datetime import datetime, timedelta, timezone
from typing import Any, Literal
from uuid import UUID, uuid4

from sqlalchemy import and_, case, func, or_, select, text, true, update
from sqlalchemy.orm import Session

from app.errors import ApiError
from app.platform import material_policy as policy
from app.platform.compute import NODE_HEARTBEAT_TIMEOUT_SECONDS
from app.platform.correlation import HEALTHY_RHO_THRESHOLD
from app.platform.events import emit_activity, serialize_activity
from app.platform.models import (
    ActivityEvent,
    BucketLease,
    EvalJob,
    ExperimentRun,
    JudgeSubmission,
    JudgeSubmitter,
    NpuNode,
    OpBucket,
    OpConfig,
    OpSnapshot,
    OpState,
    ProbeRecord,
    SkillRelease,
)
from app.platform.ranking import (
    DEFAULT_CONTEST_OPS,
    BoardMcpClient,
    compute_bucket_priority,
    compute_op_roi,
    compute_weighted_score_gap,
    determine_route_track,
    should_seal_large_bucket,
    trim_outlier_tbest,
)
from app.platform.snapshots import (
    SnapshotStore,
    make_tarball_from_files,
    validate_unified_diff,
)

LEVEL_ORDER: tuple[str, ...] = ("L1", "L2", "L3", "L4")
DEFAULT_LEASE_MINUTES = 90
MIN_LEASE_MINUTES = 30
MAX_LEASE_MINUTES = 180


def _effective_lease_minutes(
    op_cfg: OpConfig | None = None,
    requested_minutes: int | None = None,
) -> int:
    """Resolve lease duration (default 90m; configurable per op or request within 30..180m)."""
    raw: int | None = None
    if (
        requested_minutes is not None
        and isinstance(requested_minutes, int)
        and not isinstance(requested_minutes, bool)
    ):
        raw = requested_minutes
    elif op_cfg is not None and isinstance(op_cfg.bench_profile_json, dict):
        cfg_val = op_cfg.bench_profile_json.get("lease_minutes")
        if isinstance(cfg_val, int) and not isinstance(cfg_val, bool):
            raw = cfg_val
    if raw is None:
        return DEFAULT_LEASE_MINUTES
    return max(MIN_LEASE_MINUTES, min(MAX_LEASE_MINUTES, int(raw)))


MAX_OVERRIDE_FILES = 20
MAX_OVERRIDE_FILE_BYTES = 512 * 1024
MAX_OVERRIDE_TOTAL_BYTES = 1536 * 1024


def touch_agent_leases(
    session: Session,
    space_id: UUID,
    *,
    agent_id: str,
    op_slug: str | None = None,
) -> int:
    """Atomically renew active leases held by an active agent (0-row safe, no StaleDataError)."""
    clean_agent = (agent_id or "").strip()
    if not clean_agent:
        return 0
    now = _utcnow()
    clean_op = (op_slug or "").strip() or None
    ttl_min = DEFAULT_LEASE_MINUTES
    if clean_op:
        op_cfg = session.scalar(
            select(OpConfig).where(
                OpConfig.space_id == space_id, OpConfig.op_slug == clean_op
            )
        )
        ttl_min = _effective_lease_minutes(op_cfg)
    cutoff = now + timedelta(seconds=int(ttl_min * 60 * 0.8))
    new_exp = now + timedelta(minutes=ttl_min)
    stmt = (
        update(BucketLease)
        .where(
            BucketLease.space_id == space_id,
            BucketLease.holder_agent_id == clean_agent,
            BucketLease.expires_at > now,
            BucketLease.expires_at < cutoff,
        )
        .values(expires_at=new_exp)
    )
    if clean_op:
        stmt = stmt.where(BucketLease.op_slug == clean_op)
    result = session.execute(stmt)
    return int(result.rowcount or 0)


def _normalize_override_rel_path(raw_path: Any) -> str:
    if not isinstance(raw_path, str):
        raise ApiError(422, "INVALID_FILE_OVERRIDE_PATH", "文件路径必须是字符串")
    if (
        not raw_path
        or any(ch in raw_path for ch in ("\x00", "\r", "\n", "\t"))
        or raw_path.startswith(("/", "\\"))
    ):
        raise ApiError(
            422,
            "INVALID_FILE_OVERRIDE_PATH",
            f"非法文件路径（禁止绝对路径或控制字符）：{raw_path!r}",
        )
    parts = [p for p in raw_path.replace("\\", "/").split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        raise ApiError(
            422,
            "INVALID_FILE_OVERRIDE_PATH",
            f"非法文件路径（禁止目录穿越）：{raw_path!r}",
        )
    return "/".join(parts)


def _extract_requested_files_from_tarball(
    tar_bytes: bytes, target_paths: set[str]
) -> dict[str, str]:
    """Read exact text contents for target_paths from a base tarball (supports non-C++ files & >256KiB)."""
    extracted: dict[str, str] = {}
    if not tar_bytes or not target_paths:
        return extracted
    with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:*") as tf:
        for member in tf.getmembers():
            if not member.isfile():
                continue
            parts = [
                p
                for p in member.name.replace("\\", "/").lstrip("/").split("/")
                if p not in ("", ".")
            ]
            if not parts or any(p == ".." for p in parts):
                continue
            rel = "/".join(parts)
            if rel not in target_paths:
                continue
            if member.size > MAX_OVERRIDE_FILE_BYTES:
                raise ApiError(
                    422,
                    "FILE_OVERRIDE_TOO_LARGE",
                    f"目标文件 {rel} 超过单文件大小上限（{MAX_OVERRIDE_FILE_BYTES} bytes）",
                )
            fh = tf.extractfile(member)
            if fh is None:
                continue
            raw_bytes = fh.read(MAX_OVERRIDE_FILE_BYTES + 1)
            if len(raw_bytes) > MAX_OVERRIDE_FILE_BYTES:
                raise ApiError(
                    422,
                    "FILE_OVERRIDE_TOO_LARGE",
                    f"目标文件 {rel} 超过单文件大小上限（{MAX_OVERRIDE_FILE_BYTES} bytes）",
                )
            if b"\x00" in raw_bytes:
                raise ApiError(
                    422,
                    "BINARY_FILE_OVERRIDE_UNSUPPORTED",
                    f"不支持通过 file_overrides 覆盖二进制文件：{rel}",
                )
            extracted[rel] = raw_bytes.decode("utf-8", errors="replace")
    return extracted


def _build_diff_from_file_overrides(
    session: Session,
    space_id: UUID,
    op_slug: str,
    ref_rev: int,
    file_overrides: dict[str, str],
) -> str:
    """Build a canonical UTF-8 unified diff from relative file overrides against ref_rev."""
    from app.platform.source_materialize import (
        apply_unified_diff_to_files,
        fetch_materialization_meta,
    )

    if not isinstance(file_overrides, dict) or not file_overrides:
        raise ApiError(
            422, "INVALID_FILE_OVERRIDES", "file_overrides 必须是非空相对路径映射"
        )
    if len(file_overrides) > MAX_OVERRIDE_FILES:
        raise ApiError(
            422,
            "TOO_MANY_FILE_OVERRIDES",
            f"单次 file_overrides 最多允许 {MAX_OVERRIDE_FILES} 个文件",
        )
    normalized_overrides: dict[str, str] = {}
    total_bytes = 0
    for raw_path, raw_content in file_overrides.items():
        rel = _normalize_override_rel_path(raw_path)
        if not isinstance(raw_content, str) or "\x00" in raw_content:
            raise ApiError(
                422,
                "INVALID_FILE_OVERRIDE_CONTENT",
                f"文件内容必须是不含空字节的文本：{rel}",
            )
        encoded_len = len(raw_content.encode("utf-8"))
        if encoded_len > MAX_OVERRIDE_FILE_BYTES:
            raise ApiError(
                422,
                "FILE_OVERRIDE_TOO_LARGE",
                f"文件 {rel} 超过单文件上限（{MAX_OVERRIDE_FILE_BYTES} bytes）",
            )
        total_bytes += encoded_len
        if total_bytes > MAX_OVERRIDE_TOTAL_BYTES:
            raise ApiError(
                422,
                "FILE_OVERRIDES_TOTAL_TOO_LARGE",
                f"file_overrides 总大小超过上限（{MAX_OVERRIDE_TOTAL_BYTES} bytes）",
            )
        normalized_overrides[rel] = raw_content

    ref_snap = session.scalar(
        select(OpSnapshot).where(
            OpSnapshot.space_id == space_id,
            OpSnapshot.op_slug == op_slug,
            OpSnapshot.rev == int(ref_rev),
        )
    )
    meta = (
        fetch_materialization_meta(session, space_id, op_slug, ref_snap)
        if ref_snap is not None
        else {}
    )
    if not meta or not meta.get("base_archive_path"):
        raise ApiError(
            409,
            "FILE_OVERRIDES_BASE_UNAVAILABLE",
            f"无法定位 {op_slug} rev={ref_rev} 的基线快照以生成补丁，请改传 diff_patch",
        )
    try:
        store = SnapshotStore()
        tar_bytes = store.read_snapshot(str(meta["base_archive_path"]))
        override_paths = set(normalized_overrides.keys())
        base_files = _extract_requested_files_from_tarball(tar_bytes, override_paths)
        for patch in list(meta.get("patch_chain") or []):
            if isinstance(patch, str) and patch.strip():
                base_files = apply_unified_diff_to_files(
                    base_files,
                    patch,
                    allowed_paths=override_paths,
                    max_file_bytes=MAX_OVERRIDE_FILE_BYTES,
                )
    except ApiError:
        raise
    except Exception as exc:
        raise ApiError(
            409,
            "FILE_OVERRIDES_BASE_UNAVAILABLE",
            f"无法读取 {op_slug} rev={ref_rev} 基线源码：{exc}",
        ) from exc

    chunks: list[str] = []
    for rel in sorted(normalized_overrides):
        raw_content = normalized_overrides[rel]
        old_text = base_files.get(rel)
        new_text = raw_content.replace("\r\n", "\n").replace("\r", "\n")
        if new_text and not new_text.endswith("\n"):
            new_text += "\n"
        if old_text is None:
            old_lines: list[str] = []
            fromfile = "/dev/null"
        else:
            norm_old = old_text.replace("\r\n", "\n").replace("\r", "\n")
            if norm_old and not norm_old.endswith("\n"):
                norm_old += "\n"
            if norm_old == new_text:
                continue
            old_lines = norm_old.splitlines(keepends=True)
            fromfile = f"a/{rel}"
        new_lines = new_text.splitlines(keepends=True)
        diff_lines = list(
            difflib.unified_diff(
                old_lines,
                new_lines,
                fromfile=fromfile,
                tofile=f"b/{rel}",
                n=3,
            )
        )
        if diff_lines:
            chunks.append(f"diff --git a/{rel} b/{rel}\n" + "".join(diff_lines))
    if not chunks:
        raise ApiError(
            422,
            "EMPTY_FILE_OVERRIDES_DIFF",
            "file_overrides 与基线源码无差异，无需提交空补丁",
        )
    return "".join(chunks)


STARTER_BUCKETS: tuple[tuple[str, str, str], ...] = (
    ("tiny_le16k", "TINY", "Tiny shapes (<=16K)"),
    ("med_16k_512k", "MED", "Medium shapes (16K~512K)"),
    ("large_gt1m", "LARGE", "Large shapes (>1M)"),
)

_BAND_TIEBREAK: dict[str, int] = {"TINY": 0, "MED": 1, "LARGE": 2}
_VALID_NEXT_ACTIONS = frozenset(
    {
        "continue",
        "escalate_arch",
        "needs_rebase",
        "calibrate_bench",
        "switch_bucket",
        "retry_measurement",
        "retry_infra",
        "manual_review",
        "halt",
    }
)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _snapshot_download_path(snapshot_id: UUID) -> str:
    return f"/api/v1/platform/snapshots/{snapshot_id}/download"


def _next_snapshot_rev(session: Session, space_id: UUID, op_slug: str) -> int:
    max_rev = session.scalar(
        select(func.max(OpSnapshot.rev)).where(
            OpSnapshot.space_id == space_id,
            OpSnapshot.op_slug == op_slug,
        )
    )
    return 0 if max_rev is None else int(max_rev) + 1


def _candidate_request_fingerprint(
    *,
    task_id: UUID,
    base_rev: int,
    diff_patch: str,
    hypothesis: str,
    strategy_tag: str,
    tarball_bytes: bytes | None,
    probe_id: UUID | None,
    target_signature: str,
    applied_rule_ids: list[str] | None = None,
) -> str:
    payload = {
        "task_id": str(task_id),
        "base_rev": int(base_rev),
        "diff_patch": diff_patch,
        "hypothesis": hypothesis,
        "strategy_tag": strategy_tag,
        "tarball_sha256": hashlib.sha256(tarball_bytes).hexdigest()
        if tarball_bytes is not None
        else None,
        "probe_id": str(probe_id) if probe_id is not None else None,
        "target_signature": target_signature,
        "applied_rule_ids": applied_rule_ids or [],
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _replayed_candidate_response(
    session: Session, run: ExperimentRun
) -> dict[str, Any]:
    snap = (
        session.get(OpSnapshot, run.snapshot_id)
        if run.snapshot_id is not None
        else None
    )
    job = session.scalar(
        select(EvalJob)
        .where(EvalJob.space_id == run.space_id, EvalJob.run_id == run.id)
        .order_by(EvalJob.created_at.asc())
        .limit(1)
    )
    return {
        "run_id": str(run.id),
        "op_slug": run.op_slug,
        "eval_job_id": str(job.id) if job is not None else None,
        "snapshot_id": str(snap.id) if snap is not None else None,
        "snapshot_rev": snap.rev if snap is not None else None,
        "decision": run.decision,
        "next_action": run.next_action,
        "base_rev": run.base_rev,
        "idempotent": True,
    }


def _load_skill_overlay_and_version(
    session: Session,
    space_id: UUID,
    *,
    for_probe_exploration: bool,
    client_skill_version: str,
) -> tuple[dict[str, Any], list[str], list[str], str]:
    default_overlay: dict[str, Any] = {
        "release_seq": 0,
        "status": "STABLE",
        "min_supported_core_ver": "1.0.0",
        "overlay_rules": [],
        "applied_rule_ids": [],
        "revoked_rule_ids": [],
        "rendered_md": "",
    }
    try:
        from app.platform import skill_engine
    except ImportError:
        return default_overlay, [], [], "OK"

    overlay = skill_engine.get_active_overlay(
        session,
        space_id,
        for_probe_exploration=for_probe_exploration,
    )
    applied_rule_ids = [str(r) for r in (overlay.get("applied_rule_ids") or [])]
    revoked_rule_ids = [str(r) for r in (overlay.get("revoked_rule_ids") or [])]
    min_supported = str(overlay.get("min_supported_core_ver") or "1.0.0")
    upgrade_action = skill_engine.check_skill_version(
        client_skill_version,
        min_supported=min_supported,
    )
    return overlay, applied_rule_ids, revoked_rule_ids, upgrade_action


def _extract_dominant_pipe(pmu_summary: dict[str, Any] | None) -> str:
    if not isinstance(pmu_summary, dict):
        return ""
    candidates: dict[str, float] = {}
    for key in ("vec", "aic_vec", "mte2", "mte3", "scalar", "mac", "cube"):
        val = pmu_summary.get(key)
        if val is None and isinstance(pmu_summary.get("pipe_ratios"), dict):
            val = pmu_summary["pipe_ratios"].get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool) and val > 0:
            norm = "vec" if key == "aic_vec" else ("mac" if key == "cube" else key)
            candidates[norm] = max(candidates.get(norm, 0.0), float(val))
    if not candidates:
        return ""
    return max(candidates, key=candidates.get)


def _fetch_kb_hits(
    session: Session,
    space_id: UUID,
    *,
    display_name: str,
    op_slug: str,
    archetype: str = "",
    dominant_pipe: str = "",
    size_band: str = "",
    error_codes: list[str] | None = None,
    limit: int = 8,
) -> list[dict[str, Any]]:
    try:
        from app.publisher.schemas import SearchContext, SearchRequest
        from app.publisher.search import rank_entries
        from app.publisher.service import get_head, load_snapshot

        head = get_head(session, space_id)
        if head.head_seq <= 0:
            return []
        entries = load_snapshot(session, space_id, release_seq=head.head_seq)
        if not entries:
            return []

        merged: dict[str, dict[str, Any]] = {}

        def _collect(req: SearchRequest) -> None:
            result = rank_entries(entries, req)
            for hit in result.items:
                eid = str(hit.entry.entry_id)
                if eid in merged:
                    continue
                merged[eid] = {
                    "entry_id": eid,
                    "revision": hit.entry.revision,
                    "grade": hit.entry.grade,
                    "enforcement": hit.entry.enforcement,
                    "scope_match": hit.scope_match,
                    "payload": hit.entry.payload,
                }

        # Pass 1: exact operator scope recall
        _collect(
            SearchRequest(
                release=head.head_seq,
                query=display_name or op_slug,
                context=SearchContext(
                    operator=display_name or op_slug,
                    error_codes=list(error_codes or [])[:6],
                ),
                limit=limit,
            )
        )
        # Pass 2: cross-op recall by hardware bottleneck archetype / dominant PMU pipe / size_band
        cross_terms = [
            t
            for t in (
                archetype.replace("_", " ").lower(),
                dominant_pipe.lower(),
                size_band.lower(),
            )
            if t
        ]
        if cross_terms or error_codes:
            _collect(
                SearchRequest(
                    release=head.head_seq,
                    query=" ".join(cross_terms),
                    context=SearchContext(
                        soc="Ascend910B",
                        arch="dav_c220",
                        error_codes=list(error_codes or [])[:6],
                    ),
                    limit=limit,
                )
            )
        return list(merged.values())[:limit]
    except Exception:
        return []


def _serialize_config(cfg: OpConfig) -> dict[str, Any]:
    return {
        "id": str(cfg.id),
        "op_slug": cfg.op_slug,
        "problem_id": cfg.problem_id,
        "display_name": cfg.display_name,
        "difficulty_weight": cfg.difficulty_weight,
        "cann_version": cfg.cann_version,
        "bench_profile_json": dict(cfg.bench_profile_json or {}),
        "auto_promote_main": cfg.auto_promote_main,
        "min_gain": cfg.min_gain,
        "large_shape_threshold_ratio": cfg.large_shape_threshold_ratio,
        "daily_reserve_count": cfg.daily_reserve_count,
        "rollback_locked": cfg.rollback_locked,
        "created_at": cfg.created_at.isoformat() if cfg.created_at else None,
        "updated_at": cfg.updated_at.isoformat() if cfg.updated_at else None,
    }


def _serialize_state(state: OpState) -> dict[str, Any]:
    dossier = state.dossier_json if isinstance(state.dossier_json, dict) else {}
    tracking = (
        dossier.get("score_tracking")
        if isinstance(dossier.get("score_tracking"), dict)
        else {}
    )
    live_score = tracking.get("live_main_score", state.main_best_score)
    peak_score = tracking.get("peak_recorded_score", state.main_best_score)
    return {
        "id": str(state.id),
        "op_slug": state.op_slug,
        "base_rev": state.base_rev,
        "best_snapshot_id": str(state.best_snapshot_id)
        if state.best_snapshot_id
        else None,
        "main_best_score": state.main_best_score,
        "live_main_score": live_score,
        "peak_recorded_score": peak_score,
        "main_best_hv": state.main_best_hv,
        "vis_mean": state.vis_mean,
        "est_hid": state.est_hid,
        "online_rank": state.online_rank,
        "leader_score": state.leader_score,
        "leader_score_clean": state.leader_score_clean,
        "target_cutoff": state.target_cutoff,
        "estimated_roi": state.estimated_roi,
        "route_track": state.route_track,
        "corr_rho": state.corr_rho,
        "corr_tau": state.corr_tau,
        "bench_mode": state.bench_mode,
        "no_gain_streak": state.no_gain_streak,
        "counterexample_streak": state.counterexample_streak,
        "last_new_signal_at": state.last_new_signal_at.isoformat()
        if state.last_new_signal_at
        else None,
        "calibration_task_json": state.calibration_task_json,
        "halt_report_json": state.halt_report_json,
        "last_board_sync_at": state.last_board_sync_at.isoformat()
        if state.last_board_sync_at
        else None,
        "updated_at": state.updated_at.isoformat() if state.updated_at else None,
    }


def _serialize_run_summary(run: ExperimentRun) -> dict[str, Any]:
    return {
        "id": str(run.id),
        "op_slug": run.op_slug,
        "bucket_id": str(run.bucket_id) if run.bucket_id else None,
        "level": run.level,
        "base_rev": run.base_rev,
        "snapshot_id": str(run.snapshot_id) if run.snapshot_id else None,
        "author_name": run.author_name,
        "agent_id": run.agent_id,
        "hypothesis": run.hypothesis,
        "strategy_tag": run.strategy_tag,
        "local_proxy": run.local_proxy,
        "guard_passed": run.guard_passed,
        "accuracy_passed": run.accuracy_passed,
        "sanitizer_passed": run.sanitizer_passed,
        "probe_scores": list(run.probe_scores_json or []),
        "probe_median_score": run.probe_median_score,
        "est_hid": run.est_hid,
        "hv": run.hv,
        "decision": run.decision,
        "next_action": run.next_action,
        "fail_reason": run.fail_reason,
        "is_counterexample": run.is_counterexample,
        "pmu_summary": dict(run.pmu_summary_json or {}),
        "created_at": run.created_at.isoformat() if run.created_at else None,
        "updated_at": run.updated_at.isoformat() if run.updated_at else None,
    }


def _build_halt_report(
    op_state: OpState,
    buckets: list[OpBucket],
    *,
    reason: str,
) -> dict[str, Any]:
    return {
        "op_slug": op_state.op_slug,
        "reason": reason,
        "no_gain_streak": op_state.no_gain_streak,
        "main_best_score": op_state.main_best_score,
        "main_best_hv": op_state.main_best_hv,
        "base_rev": op_state.base_rev,
        "route_track": op_state.route_track,
        "buckets": [
            {
                "bucket_key": b.bucket_key,
                "size_band": b.size_band,
                "status": b.status,
                "current_level": b.current_level,
                "fail_streak": b.fail_streak,
                "last_w_bi_ratio": b.last_w_bi_ratio,
                "tried_count": len(b.tried_strategies_json or []),
            }
            for b in buckets
        ],
        "halted_at": _utcnow().isoformat(),
    }


def ensure_default_ops(session: Session, space_id: UUID) -> list[OpConfig]:
    """Idempotently seed the 10 contest operators, initial rev-0 snapshots, states, and buckets."""
    existing = list(
        session.scalars(
            select(OpConfig)
            .where(OpConfig.space_id == space_id)
            .order_by(OpConfig.op_slug.asc())
        ).all()
    )
    if existing:
        return existing

    store = SnapshotStore()
    created: list[OpConfig] = []
    snapshots: list[OpSnapshot] = []

    for item in DEFAULT_CONTEST_OPS:
        op_slug = str(item["op_slug"])
        display_name = str(item["display_name"])
        weight = int(item.get("difficulty_weight", 1))

        cfg = OpConfig(
            id=uuid4(),
            space_id=space_id,
            op_slug=op_slug,
            problem_id=str(item["problem_id"])
            if item.get("problem_id") is not None
            else None,
            display_name=display_name,
            difficulty_weight=weight,
            cann_version="9.1.0",
            bench_profile_json={
                "problem_object_id": item.get("problem_object_id"),
                "canonical_name": item.get("canonical_name"),
                "testcase_count": int(item.get("testcase_count", 50)),
                "counterexamples": [],
            },
        )
        session.add(cfg)

        tarball = make_tarball_from_files(
            {
                "README.md": (
                    f"# {display_name} ({op_slug})\n\n"
                    "Initial baseline placeholder snapshot rev 0.\n"
                ).encode("utf-8")
            }
        )
        archive_path, archive_sha256 = store.save_snapshot(
            str(space_id),
            op_slug,
            0,
            tarball_bytes=tarball,
        )
        snap = OpSnapshot(
            id=uuid4(),
            space_id=space_id,
            op_slug=op_slug,
            rev=0,
            parent_rev=None,
            patch_text="",
            archive_path=archive_path,
            archive_sha256=archive_sha256,
            is_golden=True,
            summary="Initial baseline rev 0",
        )
        session.add(snap)
        snapshots.append(snap)
        created.append(cfg)

    # Flush the snapshot batch before states reference its IDs.
    session.flush()
    for cfg, snap in zip(created, snapshots, strict=True):
        op_slug = cfg.op_slug
        initial_roi = compute_op_roi(
            main_best_score=0.0,
            leader_score_clean=None,
            target_cutoff=None,
            difficulty_weight=cfg.difficulty_weight,
            online_rank=None,
        )
        from app.platform.commander import DEFAULT_OP_DOSSIERS

        def_arch = DEFAULT_OP_DOSSIERS.get(op_slug, {}).get("archetype", "MEMORY_BOUND")
        state = OpState(
            id=uuid4(),
            space_id=space_id,
            op_slug=op_slug,
            archetype=def_arch,
            base_rev=0,
            best_snapshot_id=snap.id,
            main_best_score=0.0,
            main_best_hv=0.0,
            estimated_roi=initial_roi,
            route_track="BASIC_ARCH",
            bench_mode="NORMAL",
        )
        session.add(state)

        for bucket_key, size_band, label in STARTER_BUCKETS:
            session.add(
                OpBucket(
                    id=uuid4(),
                    space_id=space_id,
                    op_slug=op_slug,
                    bucket_key=bucket_key,
                    size_band=size_band,
                    label=label,
                    status="OPEN",
                    current_level="L1",
                    fail_streak=0,
                    tried_strategies_json=[],
                    pmu_summary_json={},
                    priority_weight=1.0,
                )
            )

    session.flush()
    created.sort(key=lambda c: c.op_slug)
    return created


def reap_expired_leases(session: Session, space_id: UUID | None = None) -> int:
    """Delete expired bucket leases and emit a ``lease.expired`` activity event per space."""
    now = _utcnow()
    stmt = select(BucketLease).where(BucketLease.expires_at <= now)
    if space_id is not None:
        stmt = stmt.where(BucketLease.space_id == space_id)

    expired = list(session.scalars(stmt).all())
    if not expired:
        return 0

    by_space: dict[UUID, list[dict[str, Any]]] = {}
    for lease in expired:
        by_space.setdefault(lease.space_id, []).append(
            {
                "bucket_id": str(lease.bucket_id),
                "op_slug": lease.op_slug,
                "holder_name": lease.holder_name,
                "holder_agent_id": lease.holder_agent_id,
            }
        )
        session.delete(lease)

    session.flush()

    for sp_id, items in by_space.items():
        op_slugs = sorted({item["op_slug"] for item in items})
        emit_activity(
            session,
            space_id=sp_id,
            op_slug=op_slugs[0] if len(op_slugs) == 1 else None,
            actor_name="系统",
            kind="lease.expired",
            severity="warn",
            summary=f"已回收 {len(items)} 个过期租约（{', '.join(op_slugs)}）",
            payload={"expired_count": len(items), "leases": items},
        )

    return len(expired)


def _board_score_history(
    session: Session, space_id: UUID, start: datetime
) -> dict[str, list[dict[str, Any]]]:
    """Use the last observed score per operator and six-hour interval, without interpolation."""
    scores = func.jsonb_each(ActivityEvent.payload_json["op_scores"]).table_valued(
        "key", "value"
    )
    samples = (
        select(
            scores.c.key.label("slug"),
            scores.c.value.label("score"),
            ActivityEvent.created_at.label("at"),
            func.row_number()
            .over(
                partition_by=(
                    scores.c.key,
                    func.floor(func.extract("epoch", ActivityEvent.created_at) / 21600),
                ),
                order_by=(ActivityEvent.created_at.desc(), ActivityEvent.id.desc()),
            )
            .label("position"),
        )
        .select_from(ActivityEvent)
        .join(scores, true())
        .where(
            ActivityEvent.space_id == space_id,
            ActivityEvent.kind == "board.synced",
            ActivityEvent.created_at >= start,
            func.jsonb_typeof(ActivityEvent.payload_json["op_scores"]) == "object",
        )
        .subquery()
    )
    history: dict[str, list[dict[str, Any]]] = {}
    for slug, at, score in session.execute(
        select(samples.c.slug, samples.c.at, samples.c.score)
        .where(samples.c.position == 1)
        .order_by(samples.c.at)
    ):
        if type(score) in (float, int) and math.isfinite(score):
            history.setdefault(slug, []).append({"at": at.isoformat(), "score": score})
    return history


def _team_history(
    session: Session, space_id: UUID, start: datetime, metric: Literal["rank", "score"]
) -> list[dict[str, Any]]:
    """Last observation per hour. Partial board responses may omit either metric."""
    field = "team_rank" if metric == "rank" else "team_total_score"
    samples = (
        select(
            ActivityEvent.created_at.label("at"),
            ActivityEvent.payload_json[field].label("value"),
            func.row_number()
            .over(
                partition_by=func.date_trunc("hour", ActivityEvent.created_at),
                order_by=(ActivityEvent.created_at.desc(), ActivityEvent.id.desc()),
            )
            .label("position"),
        )
        .where(
            ActivityEvent.space_id == space_id,
            ActivityEvent.kind == "board.synced",
            ActivityEvent.created_at >= start,
            ActivityEvent.payload_json[field].astext.is_not(None),
        )
        .subquery()
    )
    history = []
    for at, value in session.execute(
        select(samples.c.at, samples.c.value)
        .where(samples.c.position == 1)
        .order_by(samples.c.at)
    ):
        if metric == "rank":
            if type(value) is not int or value <= 0:
                continue
        elif type(value) not in (float, int) or not math.isfinite(value):
            continue
        history.append({"at": at.isoformat(), metric: value})
    return history


def get_op_overview(
    session: Session,
    space_id: UUID,
    op_slug: str | None = None,
    *,
    include_score_history: bool = False,
    read_only: bool = False,
) -> dict[str, Any]:
    """Return workspace KPI summary, ROI-sorted operator cards, and recent activity feed."""
    cfg_stmt = select(OpConfig).where(OpConfig.space_id == space_id)
    all_configs = list(session.scalars(cfg_stmt))
    if not read_only:
        if not all_configs:
            all_configs = ensure_default_ops(session, space_id)
        reap_expired_leases(session, space_id)

    now = _utcnow()
    # The team KPIs need the entire roster even on a single-operator request.
    state_stmt = select(OpState).where(OpState.space_id == space_id)
    states_by_op = {s.op_slug: s for s in session.scalars(state_stmt)}
    bucket_stmt = select(OpBucket).where(OpBucket.space_id == space_id)
    lease_stmt = select(BucketLease).where(BucketLease.space_id == space_id)
    if read_only:
        lease_stmt = lease_stmt.where(BucketLease.expires_at > now)
    if op_slug is not None:
        bucket_stmt = bucket_stmt.where(OpBucket.op_slug == op_slug)
        lease_stmt = lease_stmt.where(BucketLease.op_slug == op_slug)

    # Keep historical observations and the latest sync notification inside the
    # same binding. An explicit clear also closes an implicit (default) binding.
    last_change = None
    if op_slug is None:
        last_change = session.scalar(
            select(func.max(ActivityEvent.created_at)).where(
                ActivityEvent.space_id == space_id,
                ActivityEvent.kind == "board.team_bound",
                or_(
                    ActivityEvent.payload_json["changed"].astext.is_distinct_from(
                        "false"
                    ),
                    ActivityEvent.payload_json["board_team_name"].astext.is_(None),
                ),
            )
        )

    # First-visit auto-pull: when no op has ever synced with the live board yet,
    # automatically pull once so the war-room opens with real standings immediately.
    if (
        not read_only
        and op_slug is None
        and last_change is None
        and states_by_op
        and all(st.last_board_sync_at is None for st in states_by_op.values())
        and os.getenv("APEX_AUTO_INITIAL_BOARD_SYNC", "1") != "0"
        and not os.getenv("PYTEST_CURRENT_TEST")
        # An empty first pull records the attempt but no per-operator timestamp.
        # Do not retry the external fetch on every overview/SSE refresh.
        and session.scalar(
            select(ActivityEvent.id)
            .where(
                ActivityEvent.space_id == space_id,
                ActivityEvent.kind == "board.synced",
            )
            .limit(1)
        )
        is None
    ):
        try:
            sync_board_for_space(session, space_id, actor_name="首次自动拉取")
            all_configs = list(session.scalars(cfg_stmt).all())
            states_by_op = {s.op_slug: s for s in session.scalars(state_stmt).all()}
        except Exception:
            pass

    buckets = list(session.scalars(bucket_stmt).all())
    leases = list(session.scalars(lease_stmt).all())

    buckets_by_id = {b.id: b for b in buckets}
    buckets_by_op: dict[str, list[OpBucket]] = {}
    for b in buckets:
        buckets_by_op.setdefault(b.op_slug, []).append(b)

    leases_by_op: dict[str, list[BucketLease]] = {}
    for lease in leases:
        leases_by_op.setdefault(lease.op_slug, []).append(lease)

    # KPI: agents (active MCP connections + active leases + recent experiment agents in last 30 min)
    recent_cutoff = now - timedelta(minutes=DEFAULT_LEASE_MINUTES)
    recent_agents = {
        agent
        for agent in session.scalars(
            select(ExperimentRun.agent_id)
            .distinct()
            .where(
                ExperimentRun.space_id == space_id,
                ExperimentRun.created_at >= recent_cutoff,
                ExperimentRun.agent_id != "",
            )
        ).all()
        if agent
    }
    lease_agents = {lease.holder_agent_id for lease in leases if lease.holder_agent_id}
    leases_by_holder: dict[str, list[dict[str, str]]] = {}
    for lease in leases:
        if lease.holder_agent_id:
            b = buckets_by_id.get(lease.bucket_id)
            leases_by_holder.setdefault(lease.holder_agent_id, []).append(
                {
                    "op_slug": lease.op_slug,
                    "bucket_key": b.bucket_key if b else str(lease.bucket_id),
                }
            )

    mcp_online_ids: set[str] = set()
    connected_agents: list[dict[str, Any]] = []
    try:
        from app.mcp_remote import get_active_mcp_stream_agent_ids

        active_stream_ids = get_active_mcp_stream_agent_ids(space_id)
    except Exception:
        active_stream_ids = set()

    mcp_cutoff = now - timedelta(minutes=15)
    try:
        with session.begin_nested():
            conn_rows = session.execute(
                text("SELECT hub_list_active_connections()")
            ).scalar()
        if isinstance(conn_rows, list):
            for item in conn_rows:
                if not isinstance(item, dict) or item.get("kind") != "token":
                    continue
                if item.get("status") in {"revoked", "expired"}:
                    continue
                endpoint = str(item.get("last_endpoint") or "")
                cid = str(item.get("id") or "")
                has_stream = cid in active_stream_ids
                is_mcp = "/api/mcp" in endpoint or has_stream
                if not is_mcp or not cid:
                    continue
                online_state = str(item.get("online_state") or "offline")
                seen_raw = item.get("last_seen_at")
                seen_recent = False
                if isinstance(seen_raw, str) and seen_raw:
                    try:
                        seen_dt = datetime.fromisoformat(
                            seen_raw.replace("Z", "+00:00")
                        )
                        if seen_dt.tzinfo is None:
                            seen_dt = seen_dt.replace(tzinfo=timezone.utc)
                        seen_recent = seen_dt >= mcp_cutoff
                    except ValueError:
                        seen_recent = False
                is_online = has_stream or online_state == "online" or seen_recent
                if is_online:
                    mcp_online_ids.add(cid)
                    connected_agents.append(
                        {
                            "id": cid,
                            "label": str(item.get("label") or "未命名 Agent"),
                            "owner_name": str(
                                item.get("owner_name")
                                or item.get("owner_username")
                                or "队员"
                            ),
                            "user_agent": str(item.get("user_agent") or "MCP Client"),
                            "last_seen_at": seen_raw,
                            "last_endpoint": endpoint or "GET /api/mcp",
                            "request_count": int(item.get("request_count") or 0),
                            "online_state": "online",
                            "has_active_stream": has_stream,
                            "leases": leases_by_holder.get(cid, []),
                        }
                    )
    except Exception:
        pass

    connected_agents.sort(
        key=lambda a: (
            1 if a.get("has_active_stream") else 0,
            str(a.get("last_seen_at") or ""),
        ),
        reverse=True,
    )
    online_agents = len(recent_agents | lease_agents | mcp_online_ids)

    # Match the pool's timeout without reaping nodes or requeuing jobs on a read.
    heartbeat_cutoff = now - timedelta(seconds=NODE_HEARTBEAT_TIMEOUT_SECONDS)
    nodes = (
        select(
            func.count().label("total"),
            func.count()
            .filter(
                NpuNode.status.in_(("online", "busy")),
                NpuNode.last_heartbeat >= heartbeat_cutoff,
            )
            .label("active"),
        )
        .where(NpuNode.space_id == space_id)
        .subquery()
    )
    # Match probe_budget.daily_used_on, including missing heartbeat timestamps.
    day_start = now.astimezone(timezone.utc).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    today_used = case(
        (JudgeSubmitter.last_heartbeat < day_start, 0),
        else_=JudgeSubmitter.daily_used,
    )
    quota = (
        select(
            func.count().label("main_submitters"),
            func.coalesce(func.sum(today_used), 0).label("used"),
            func.coalesce(func.sum(JudgeSubmitter.daily_limit), 50).label(
                "daily_limit"
            ),
        )
        .where(
            JudgeSubmitter.space_id == space_id,
            JudgeSubmitter.kind == "main",
        )
        .subquery()
    )
    latest_skill = (
        select(SkillRelease.release_seq, SkillRelease.status)
        .where(SkillRelease.space_id == space_id)
        .order_by(SkillRelease.release_seq.desc())
        .limit(1)
        .subquery()
    )
    stats = session.execute(
        select(nodes, quota, latest_skill).select_from(
            nodes.join(quota, true()).outerjoin(latest_skill, true())
        )
    ).one()
    total_npus, active_npus = stats.total, stats.active
    main_daily_used, main_daily_limit = stats.used, stats.daily_limit
    skill_release_seq = stats.release_seq or 0
    skill_status = stats.status or "NONE"

    # KPI: team_rank & gap_to_top10
    team_rank: int | None = None
    team_total_score: float | None = None
    leaderboard_top: list[dict[str, Any]] = []
    board_team_name: str | None = None
    for c in all_configs:
        prof = c.bench_profile_json or {}
        if board_team_name is None:
            btn = prof.get("board_team_name")
            if isinstance(btn, str) and btn.strip():
                board_team_name = btn.strip()
        if team_rank is None:
            tr = prof.get("team_rank")
            if isinstance(tr, int) and tr > 0:
                team_rank = tr
        if team_total_score is None:
            ts = prof.get("team_total_score")
            if isinstance(ts, (int, float)) and not isinstance(ts, bool):
                team_total_score = round(float(ts), 2)
        if not leaderboard_top:
            lb = prof.get("leaderboard_top")
            if isinstance(lb, list) and lb:
                leaderboard_top = [item for item in lb[:10] if isinstance(item, dict)]
    if board_team_name is None:
        env_team = (os.getenv("APEX_BOARD_TEAM_NAME") or "").strip()
        if env_team:
            board_team_name = env_team
    estimated_rank = team_rank is None
    if team_rank is None:
        weighted_ranks = [
            (int(st.online_rank), max(1, int(c.difficulty_weight)))
            for c in all_configs
            if (st := states_by_op.get(c.op_slug)) is not None
            and isinstance(st.online_rank, int)
            and st.online_rank > 0
        ]
        if weighted_ranks:
            total_w = sum(w for _, w in weighted_ranks)
            team_rank = max(1, round(sum(r * w for r, w in weighted_ranks) / total_w))

    stored_gap_to_top10: float | None = None
    for c in all_configs:
        g = (c.bench_profile_json or {}).get("team_gap_to_top10")
        if isinstance(g, (int, float)) and not isinstance(g, bool):
            stored_gap_to_top10 = round(float(g), 2)
            break

    cutoff_gaps: list[float] = []
    for c in all_configs:
        st = states_by_op.get(c.op_slug)
        if st is not None and st.target_cutoff is not None:
            gap = max(0.0, float(st.target_cutoff) - float(st.main_best_score))
            cutoff_gaps.append(gap * max(1, int(c.difficulty_weight)))
    gap_to_top10 = (
        stored_gap_to_top10
        if stored_gap_to_top10 is not None
        else (round(sum(cutoff_gaps), 2) if cutoff_gaps else None)
    )

    ops_out: list[dict[str, Any]] = []
    for cfg in all_configs:
        if op_slug is not None and cfg.op_slug != op_slug:
            continue
        st = states_by_op.get(cfg.op_slug)
        if st is None:
            continue
        op_buckets = buckets_by_op.get(cfg.op_slug, [])
        op_leases = leases_by_op.get(cfg.op_slug, [])

        active_leases_list = []
        for lease in op_leases:
            b = buckets_by_id.get(lease.bucket_id)
            rem_min = max(
                0.0, round((lease.expires_at - now).total_seconds() / 60.0, 1)
            )
            active_leases_list.append(
                {
                    "bucket_key": b.bucket_key if b else str(lease.bucket_id),
                    "holder_name": lease.holder_name,
                    "holder_agent_id": lease.holder_agent_id,
                    "remaining_minutes": rem_min,
                    "expires_at": lease.expires_at.isoformat()
                    if lease.expires_at
                    else None,
                }
            )

        bucket_counts = {
            "total": len(op_buckets),
            "OPEN": sum(1 for b in op_buckets if b.status == "OPEN"),
            "FLOOR_LOCKED": sum(1 for b in op_buckets if b.status == "FLOOR_LOCKED"),
            "SUFFICIENT": sum(1 for b in op_buckets if b.status == "SUFFICIENT"),
            "SATURATED": sum(1 for b in op_buckets if b.status == "SATURATED"),
            "leased": len(op_leases),
        }

        from app.platform.ranking import (
            compute_weighted_score_gap,
            default_soft_probe_cap,
        )

        st_dos = st.dossier_json if isinstance(st.dossier_json, dict) else {}
        st_frontier_raw = (
            st_dos.get("local_frontier")
            if isinstance(st_dos.get("local_frontier"), dict)
            else None
        )
        st_working_rev = (
            int(st_frontier_raw["working_rev"])
            if st_frontier_raw
            and isinstance(st_frontier_raw.get("working_rev"), int)
            and not isinstance(st_frontier_raw.get("working_rev"), bool)
            else None
        )
        st_frontier_compact = (
            {
                "opt_tag": st_frontier_raw.get("opt_tag") or "",
                "working_rev": st_working_rev,
                "frontier_seq": int(st_frontier_raw.get("frontier_seq") or 0),
                "momentum": st_frontier_raw.get("momentum") or "exploring",
                "active_direction": str(st_frontier_raw.get("active_direction") or "")[
                    :140
                ],
                "updated_at": st_frontier_raw.get("updated_at"),
            }
            if st_frontier_raw
            else None
        )
        st_tracking = (
            st_dos.get("score_tracking")
            if isinstance(st_dos.get("score_tracking"), dict)
            else {}
        )
        live_score = float(
            st_tracking.get("live_main_score", st.main_best_score) or 0.0
        )
        peak_score = float(
            st_tracking.get("peak_recorded_score", max(st.main_best_score, live_score))
            or 0.0
        )
        cfg_prof = (
            cfg.bench_profile_json if isinstance(cfg.bench_profile_json, dict) else {}
        )
        soft_cap = cfg_prof.get("soft_probe_cap")
        if not isinstance(soft_cap, int):
            soft_cap = default_soft_probe_cap(cfg.difficulty_weight)
        weighted_gap = compute_weighted_score_gap(
            live_main_score=live_score,
            target_score=st.target_cutoff,
            leader_score_clean=st.leader_score_clean,
            difficulty_weight=cfg.difficulty_weight,
        )

        ops_out.append(
            {
                "op_slug": cfg.op_slug,
                "display_name": cfg.display_name,
                "problem_id": cfg.problem_id,
                "problem_object_id": cfg_prof.get("problem_object_id"),
                "difficulty_weight": cfg.difficulty_weight,
                "base_rev": st.base_rev,
                "working_rev": st_working_rev,
                **(
                    {"local_frontier": st_frontier_compact}
                    if st_frontier_compact
                    else {}
                ),
                "best_snapshot_id": str(st.best_snapshot_id)
                if st.best_snapshot_id
                else None,
                "main_best_score": st.main_best_score,
                "last_board_sync_at": st.last_board_sync_at.isoformat()
                if st.last_board_sync_at
                else None,
                "live_main_score": live_score,
                "peak_recorded_score": peak_score,
                "weighted_score_gap": weighted_gap,
                "soft_probe_cap": soft_cap,
                "profile_version": int(cfg_prof.get("profile_version") or 1),
                "main_best_hv": st.main_best_hv,
                "vis_mean": st.vis_mean,
                "est_hid": st.est_hid,
                "online_rank": st.online_rank,
                "leader_score": st.leader_score,
                "leader_score_clean": st.leader_score_clean,
                "target_cutoff": st.target_cutoff,
                "estimated_roi": st.estimated_roi,
                "route_track": st.route_track,
                "corr_rho": st.corr_rho,
                "corr_tau": st.corr_tau,
                "bench_mode": st.bench_mode,
                "no_gain_streak": st.no_gain_streak,
                "rollback_locked": cfg.rollback_locked,
                "auto_promote_main": cfg.auto_promote_main,
                "min_gain": cfg.min_gain,
                "daily_reserve_count": cfg.daily_reserve_count,
                "large_shape_threshold_ratio": cfg.large_shape_threshold_ratio,
                "lease_minutes": _effective_lease_minutes(cfg),
                "active_leases": active_leases_list,
                "bucket_counts": bucket_counts,
            }
        )

    ops_out.sort(
        key=lambda item: (
            -float(item["estimated_roi"]),
            -int(item["difficulty_weight"]),
            str(item["op_slug"]),
        )
    )

    ev_stmt = select(ActivityEvent).where(
        ActivityEvent.space_id == space_id,
        or_(
            ActivityEvent.kind != "board.synced",
            ActivityEvent.severity != "info",
        ),
        or_(
            ActivityEvent.kind != "command_center.report",
            ActivityEvent.severity != "info",
            and_(
                ActivityEvent.payload_json["report_kind"].astext.is_distinct_from(
                    "progress"
                ),
                ActivityEvent.payload_json["report_kind"].astext.is_distinct_from(
                    "pending_approval"
                ),
            ),
        ),
    )
    if op_slug is not None:
        ev_stmt = ev_stmt.where(ActivityEvent.op_slug == op_slug)
    if last_change is not None:
        ev_stmt = ev_stmt.where(
            or_(
                ActivityEvent.kind != "board.synced",
                ActivityEvent.created_at >= last_change,
            )
        )
    recent_event_rows = list(
        session.scalars(
            ev_stmt.order_by(ActivityEvent.created_at.desc()).limit(35)
        ).all()
    )
    if op_slug is None:
        latest_sync = (
            select(ActivityEvent)
            .where(
                ActivityEvent.space_id == space_id,
                ActivityEvent.kind == "board.synced",
                ActivityEvent.severity == "info",
            )
            .order_by(ActivityEvent.created_at.desc())
            .limit(1)
        )
        if last_change is not None:
            latest_sync = latest_sync.where(ActivityEvent.created_at >= last_change)
        latest_sync_row = session.scalar(latest_sync)
        if latest_sync_row is not None:
            recent_event_rows.append(latest_sync_row)
            recent_event_rows.sort(
                key=lambda r: r.created_at or datetime.min.replace(tzinfo=timezone.utc),
                reverse=True,
            )
    recent_events = [serialize_activity(row) for row in recent_event_rows]

    # Never chart estimates or carry scores across board-team changes.
    rank_history = []
    team_score_history = []
    if op_slug is None:
        start = now - timedelta(days=30)
        if last_change is not None:
            start = max(start, last_change)
        if include_score_history:
            team_score_history = _team_history(session, space_id, start, "score")
            by_slug = _board_score_history(
                session, space_id, max(start, now - timedelta(days=7))
            )
            for item in ops_out:
                item["score_history"] = by_slug.get(item["op_slug"], [])
        rank_history = _team_history(session, space_id, start, "rank")
    kpi_payload = {
        "team_rank": team_rank,
        "team_total_score": team_total_score,
        "leaderboard_top": leaderboard_top,
        "estimated_rank": estimated_rank and team_rank is not None,
        "rank_history": rank_history,
        "team_score_history": team_score_history,
        "board_team_name": board_team_name,
        "gap_to_top10": gap_to_top10,
        "estimated_gap_to_top10": stored_gap_to_top10 is None
        and gap_to_top10 is not None,
        "online_agents": online_agents,
        "mcp_connected_agents": len(mcp_online_ids),
        "leased_agents": len(lease_agents),
        "active_npus": active_npus,
        "total_npus": total_npus,
        "main_submitters": stats.main_submitters,
        "main_daily_used": main_daily_used,
        "main_daily_limit": main_daily_limit,
        "skill_release_seq": skill_release_seq,
        "skill_status": skill_status,
    }
    try:
        from app.platform import skill_engine

        contest_kit_manifest: dict[str, Any] | None = (
            skill_engine.evaluate_contest_kit_status()
        )
    except Exception:
        contest_kit_manifest = None
    return {
        "kpi": kpi_payload,
        "summary": kpi_payload,
        "ops": ops_out,
        "connected_agents": connected_agents,
        "recent_events": recent_events,
        **({"contest_kit": contest_kit_manifest} if contest_kit_manifest else {}),
    }


def get_op_detail(session: Session, space_id: UUID, op_slug: str) -> dict[str, Any]:
    """Return complete operator detail drawer payload."""
    reap_expired_leases(session, space_id)
    now = _utcnow()

    cfg = session.scalar(
        select(OpConfig).where(
            OpConfig.space_id == space_id, OpConfig.op_slug == op_slug
        )
    )
    state = session.scalar(
        select(OpState).where(OpState.space_id == space_id, OpState.op_slug == op_slug)
    )
    if cfg is None or state is None:
        raise ApiError(404, "OP_NOT_FOUND", f"Operator '{op_slug}' was not found")

    bucket_rows = list(
        session.scalars(
            select(OpBucket)
            .where(OpBucket.space_id == space_id, OpBucket.op_slug == op_slug)
            .order_by(OpBucket.bucket_key.asc())
        ).all()
    )
    lease_rows = list(
        session.scalars(
            select(BucketLease).where(
                BucketLease.space_id == space_id, BucketLease.op_slug == op_slug
            )
        ).all()
    )
    leases_by_bucket = {lease.bucket_id: lease for lease in lease_rows}

    buckets_out: list[dict[str, Any]] = []
    for b in bucket_rows:
        lease = leases_by_bucket.get(b.id)
        lease_dict = None
        if lease is not None:
            remaining_seconds = max(0, int((lease.expires_at - now).total_seconds()))
            lease_dict = {
                "holder_user_id": str(lease.holder_user_id)
                if lease.holder_user_id
                else None,
                "holder_name": lease.holder_name,
                "holder_agent_id": lease.holder_agent_id,
                "base_rev": lease.base_rev,
                "progress_note": lease.progress_note,
                "leased_at": lease.leased_at.isoformat() if lease.leased_at else None,
                "expires_at": lease.expires_at.isoformat()
                if lease.expires_at
                else None,
                "remaining_seconds": remaining_seconds,
            }
        buckets_out.append(
            {
                "id": str(b.id),
                "bucket_key": b.bucket_key,
                "size_band": b.size_band,
                "label": b.label,
                "status": b.status,
                "current_level": b.current_level,
                "fail_streak": b.fail_streak,
                "tried_strategies": list(b.tried_strategies_json or []),
                "last_w_bi_ratio": b.last_w_bi_ratio,
                "floor_us": b.floor_us,
                "pmu_summary": dict(b.pmu_summary_json or {}),
                "priority_weight": b.priority_weight,
                "priority_score": compute_bucket_priority(
                    b.size_band,
                    b.last_w_bi_ratio,
                    b.current_level,
                    custom_weight=b.priority_weight,
                ),
                "lease": lease_dict,
                "updated_at": b.updated_at.isoformat() if b.updated_at else None,
            }
        )

    recent_run_rows = list(
        session.scalars(
            select(ExperimentRun)
            .where(
                ExperimentRun.space_id == space_id,
                ExperimentRun.op_slug == op_slug,
            )
            .order_by(ExperimentRun.created_at.desc())
            .limit(20)
        ).all()
    )

    corr_run_rows = list(
        session.scalars(
            select(ExperimentRun)
            .where(
                ExperimentRun.space_id == space_id,
                ExperimentRun.op_slug == op_slug,
                ExperimentRun.local_proxy.is_not(None),
            )
            .order_by(ExperimentRun.created_at.desc())
            .limit(50)
        ).all()
    )
    corr_run_rows.reverse()
    correlation_points = [
        {
            "run_id": str(r.id),
            "base_rev": r.base_rev,
            "local_proxy": r.local_proxy,
            "est_hid": r.est_hid,
            "probe_median_score": r.probe_median_score,
            "hv": r.hv,
            "is_counterexample": r.is_counterexample,
            "created_at": r.created_at.isoformat() if r.created_at else None,
        }
        for r in corr_run_rows
        if r.est_hid is not None or r.probe_median_score is not None
    ]

    snapshot_rows = list(
        session.scalars(
            select(OpSnapshot)
            .where(OpSnapshot.space_id == space_id, OpSnapshot.op_slug == op_slug)
            .order_by(OpSnapshot.rev.desc())
            .limit(20)
        ).all()
    )
    snapshots_out = [
        {
            "id": str(s.id),
            "rev": s.rev,
            "parent_rev": s.parent_rev,
            "archive_sha256": s.archive_sha256,
            "is_golden": s.is_golden,
            "summary": s.summary,
            "download_path": _snapshot_download_path(s.id),
            "created_at": s.created_at.isoformat() if s.created_at else None,
        }
        for s in snapshot_rows
    ]

    return {
        "config": _serialize_config(cfg),
        "state": _serialize_state(state),
        "buckets": buckets_out,
        "correlation_points": correlation_points,
        "snapshots": snapshots_out,
        "recent_runs": [_serialize_run_summary(r) for r in recent_run_rows],
    }


def _extract_board_ops_map(
    board_data: dict[str, Any], configs: list[OpConfig]
) -> tuple[dict[str, dict[str, Any]], int | None]:
    """Normalize flexible leaderboard JSON payloads (including ict.nerv-base.com MCP) into a dict keyed by ``op_slug``."""
    team_rank = board_data.get("team_rank")
    if not isinstance(team_rank, int):
        total_block = board_data.get("total")
        if isinstance(total_block, dict) and isinstance(total_block.get("rank"), int):
            team_rank = total_block["rank"]
        else:
            team_rank = None

    slug_lookup: dict[str, str] = {}
    for cfg in configs:
        slug_lookup[cfg.op_slug.lower()] = cfg.op_slug
        slug_lookup[cfg.display_name.lower()] = cfg.op_slug
        if "-" in cfg.op_slug:
            slug_lookup[cfg.op_slug.split("-", 1)[1].lower()] = cfg.op_slug
        if cfg.problem_id:
            slug_lookup[str(cfg.problem_id).lower()] = cfg.op_slug
        canonical = (cfg.bench_profile_json or {}).get("canonical_name")
        if isinstance(canonical, str) and canonical:
            slug_lookup[canonical.lower()] = cfg.op_slug

    normalized: dict[str, dict[str, Any]] = {}

    def _merge(resolved_slug: str, patch: dict[str, Any]) -> None:
        normalized.setdefault(resolved_slug, {}).update(patch)

    # 1. ict_list_boards: boards = [{boardId, kind, difficulty, leader: {score}}]
    raw_boards = board_data.get("boards")
    if isinstance(raw_boards, list):
        for item in raw_boards:
            if not isinstance(item, dict) or item.get("kind") == "total":
                continue
            bid = item.get("boardId") or item.get("slug") or item.get("title")
            resolved = slug_lookup.get(str(bid or "").lower())
            if not resolved:
                continue
            patch: dict[str, Any] = {}
            leader = item.get("leader")
            if isinstance(leader, dict) and isinstance(
                leader.get("score"), (int, float)
            ):
                patch["leader_score"] = float(leader["score"])
            if isinstance(item.get("difficulty"), int):
                patch["difficulty_weight"] = item["difficulty"]
            if patch:
                _merge(resolved, patch)

    # 2. ict_get_team: total.problems = {concatd: {rank, score}} + problems = [{slug, score, rank, leaderScore}]
    total_block = board_data.get("total")
    if isinstance(total_block, dict) and isinstance(total_block.get("problems"), dict):
        for key, val in total_block["problems"].items():
            if not isinstance(val, dict):
                continue
            resolved = slug_lookup.get(str(key).lower())
            if not resolved:
                continue
            patch = {}
            if isinstance(val.get("rank"), int):
                patch["online_rank"] = val["rank"]
            if isinstance(val.get("score"), (int, float)):
                patch["main_best_score"] = float(val["score"])
            if patch:
                _merge(resolved, patch)

    raw_problems = board_data.get("problems")
    if isinstance(raw_problems, list):
        for item in raw_problems:
            if not isinstance(item, dict):
                continue
            for field in ("slug", "boardId", "op_slug", "title", "display_name"):
                raw_key = item.get(field)
                if raw_key is not None:
                    resolved = slug_lookup.get(str(raw_key).lower())
                    if resolved:
                        patch = {}
                        if isinstance(item.get("rank"), int):
                            patch["online_rank"] = item["rank"]
                        if isinstance(item.get("score"), (int, float)):
                            patch["main_best_score"] = float(item["score"])
                        if isinstance(item.get("leaderScore"), (int, float)):
                            patch["leader_score"] = float(item["leaderScore"])
                        if isinstance(item.get("targetScore"), (int, float)):
                            patch["target_cutoff"] = float(item["targetScore"])
                        if patch:
                            _merge(resolved, patch)
                        break

    # 3. Generic / injected test payloads (ops dict/list or top-level keyed by slug)
    raw_ops = board_data.get("ops")
    if isinstance(raw_ops, dict):
        for key, val in raw_ops.items():
            if isinstance(val, dict):
                resolved = slug_lookup.get(str(key).lower())
                if resolved:
                    _merge(resolved, val)
    elif isinstance(raw_ops, list):
        for item in raw_ops:
            if not isinstance(item, dict):
                continue
            for field in (
                "op_slug",
                "problem_name",
                "display_name",
                "problem_id",
                "name",
                "slug",
                "boardId",
            ):
                raw_key = item.get(field)
                if raw_key is not None:
                    resolved = slug_lookup.get(str(raw_key).lower())
                    if resolved:
                        _merge(resolved, item)
                        break
    elif not raw_boards and not raw_problems and not isinstance(total_block, dict):
        for key, val in board_data.items():
            if isinstance(val, dict):
                resolved = slug_lookup.get(str(key).lower())
                if resolved:
                    _merge(resolved, val)

    return normalized, team_rank


def _extract_numeric_scores(raw: Any) -> list[float]:
    if not isinstance(raw, list):
        return []
    out: list[float] = []
    for item in raw:
        if isinstance(item, (int, float)) and not isinstance(item, bool):
            if math.isfinite(item):
                out.append(float(item))
        elif isinstance(item, dict):
            val = item.get("score")
            if (
                isinstance(val, (int, float))
                and not isinstance(val, bool)
                and math.isfinite(val)
            ):
                out.append(float(val))
    return out


def sync_board_for_space(
    session: Session,
    space_id: UUID,
    *,
    op_slug: str | None = None,
    board_data: dict[str, Any] | None = None,
    actor_name: str = "榜单同步",
    overwrite_scores: bool = False,
) -> dict[str, Any]:
    """Sync leaderboard data via BoardMcpClient (or injected ``board_data``), trim outliers, route track, and update ROI."""
    all_configs = ensure_default_ops(session, space_id)
    now = _utcnow()

    configs = [cfg for cfg in all_configs if op_slug is None or cfg.op_slug == op_slug]
    if op_slug is not None and not configs:
        raise ApiError(404, "OP_NOT_FOUND", f"Operator '{op_slug}' was not found")

    states_by_op = {
        s.op_slug: s
        for s in session.scalars(
            select(OpState).where(OpState.space_id == space_id)
        ).all()
    }

    errors: list[str] = []
    ops_payload: dict[str, dict[str, Any]] = {}
    team_rank: int | None = None
    team_total_score: float | None = None
    team_gap_to_top10: float | None = None
    leaderboard_top_entries: list[dict[str, Any]] = []

    if board_data is not None:
        ops_payload, team_rank = _extract_board_ops_map(board_data, configs)
        total = board_data.get("total")
        score = board_data.get("team_total_score")
        if isinstance(total, dict):
            score = total.get("score", score)
        if type(score) in (int, float) and math.isfinite(score):
            team_total_score = float(score)
    else:
        configured_team: str | None = None
        for c in configs:
            btn = (c.bench_profile_json or {}).get("board_team_name")
            if isinstance(btn, str) and btn.strip():
                configured_team = btn.strip()
                break
        client = BoardMcpClient(team_name=configured_team)

        # 1. Fetch board metadata & leader scores across all 10 problems in 1 call
        boards_res = client.list_boards()
        if boards_res.ok and isinstance(boards_res.data, dict):
            board_ops, _ = _extract_board_ops_map(boards_res.data, configs)
            for slug, item in board_ops.items():
                ops_payload.setdefault(slug, {}).update(item)
        elif not boards_res.ok and boards_res.error:
            errors.append(f"ict_list_boards: {boards_res.error}")

        # 2. Fetch bound team's total rank, total score, and per-problem ranks/scores
        if client.team_name:
            team_res = client.get_team()
            if team_res.ok and isinstance(team_res.data, dict):
                if team_res.data.get("ok") is False:
                    err_msg = (
                        team_res.data.get("error")
                        or team_res.data.get("message")
                        or f"未找到队名 '{client.team_name}'"
                    )
                    errors.append(f"ict_get_team: {err_msg}")
                else:
                    extracted_team_ops, extracted_rank = _extract_board_ops_map(
                        team_res.data, configs
                    )
                    for slug, item in extracted_team_ops.items():
                        ops_payload.setdefault(slug, {}).update(item)
                    if extracted_rank is not None:
                        team_rank = extracted_rank
                    elif isinstance(team_res.data.get("rank"), int):
                        team_rank = team_res.data["rank"]
                    total_blk = team_res.data.get("total")
                    if isinstance(total_blk, dict) and isinstance(
                        total_blk.get("score"), (int, float)
                    ):
                        team_total_score = float(total_blk["score"])
            elif not team_res.ok and team_res.error:
                errors.append(f"ict_get_team: {team_res.error}")

        # 3. Fetch Top-10 cutoff score on total board to compute exact gap_to_top10
        cutoff_res = client.analyze_cutoff(
            board_id="total", rank=10, team=client.team_name
        )
        if cutoff_res.ok and isinstance(cutoff_res.data, dict):
            top10_cutoff: float | None = None
            raw_cutoffs = cutoff_res.data.get("cutoffs")
            if isinstance(raw_cutoffs, list):
                for entry in raw_cutoffs:
                    if (
                        isinstance(entry, dict)
                        and entry.get("rank") == 10
                        and isinstance(entry.get("score"), (int, float))
                    ):
                        top10_cutoff = float(entry["score"])
                        break
            raw_leaders = (
                cutoff_res.data.get("top_teams")
                or cutoff_res.data.get("leaderboard")
                or cutoff_res.data.get("standings")
                or raw_cutoffs
            )
            if isinstance(raw_leaders, list):
                for entry in raw_leaders[:10]:
                    if not isinstance(entry, dict):
                        continue
                    rk = entry.get("rank")
                    sc = entry.get("score")
                    nm = (
                        entry.get("team")
                        or entry.get("team_name")
                        or entry.get("name")
                        or (f"第 {rk} 名线" if isinstance(rk, int) else "")
                    )
                    if isinstance(rk, int) and isinstance(sc, (int, float)):
                        leaderboard_top_entries.append(
                            {
                                "rank": rk,
                                "team": str(nm)[:80],
                                "score": round(float(sc), 2),
                            }
                        )
            if top10_cutoff is None and isinstance(
                cutoff_res.data.get("cutoffScore"), (int, float)
            ):
                top10_cutoff = float(cutoff_res.data["cutoffScore"])
            if top10_cutoff is not None and team_total_score is not None:
                team_gap_to_top10 = round(max(0.0, top10_cutoff - team_total_score), 2)
            cutoff_ops, _ = _extract_board_ops_map(cutoff_res.data, configs)
            for slug, item in cutoff_ops.items():
                ops_payload.setdefault(slug, {}).update(item)
        elif not cutoff_res.ok and cutoff_res.error:
            errors.append(f"ict_analyze_cutoff: {cutoff_res.error}")

        # P0-2: Direct CANNJudge /api/problems/{objectId}/ranking fallback for missing live scores
        if not os.getenv("PYTEST_CURRENT_TEST"):
            from app.platform.ranking import fetch_cannjudge_problem_ranking

            for cfg in configs:
                prof = (
                    cfg.bench_profile_json
                    if isinstance(cfg.bench_profile_json, dict)
                    else {}
                )
                if prof.get("enable_direct_ranking_sync") is False:
                    continue
                oid = str(prof.get("problem_object_id") or "").strip()
                cur_item = ops_payload.get(cfg.op_slug) or {}
                if not oid or (
                    cur_item.get("main_best_score") is not None
                    and cur_item.get("leader_score") is not None
                ):
                    continue
                cannjudge_uid = str(prof.get("cannjudge_user_id") or "").strip() or None
                rk_res = fetch_cannjudge_problem_ranking(
                    oid,
                    team_name=configured_team if cannjudge_uid else None,
                    user_id=cannjudge_uid,
                    max_pages=3 if cannjudge_uid else 1,
                )
                if rk_res.status_code == 429:
                    errors.append(
                        f"cannjudge_ranking({cfg.op_slug}): HTTP 429 (stopping batch)"
                    )
                    if isinstance(rk_res.data, dict):
                        merged = ops_payload.setdefault(cfg.op_slug, {})
                        for k, v in rk_res.data.items():
                            if v is not None and merged.get(k) is None:
                                merged[k] = v
                    break
                if rk_res.ok and isinstance(rk_res.data, dict):
                    merged = ops_payload.setdefault(cfg.op_slug, {})
                    for k, v in rk_res.data.items():
                        if v is not None and merged.get(k) is None:
                            merged[k] = v
                elif not rk_res.ok and rk_res.error:
                    errors.append(f"cannjudge_ranking({cfg.op_slug}): {rk_res.error}")

    synced_ops: list[dict[str, Any]] = []
    observed_scores: dict[str, float] = {}
    observed_score_changed = False
    any_signal_changed = False
    # A single-operator sync still observes the whole team's standing. All
    # profiles must agree, regardless of which one an overview reads first.
    team_fields: dict[str, Any] = {}
    if team_rank is not None:
        team_fields["team_rank"] = team_rank
    if team_gap_to_top10 is not None:
        team_fields["team_gap_to_top10"] = team_gap_to_top10
    if team_total_score is not None:
        team_fields["team_total_score"] = round(team_total_score, 2)
    if leaderboard_top_entries:
        team_fields["leaderboard_top"] = leaderboard_top_entries
    if team_fields:
        for cfg in all_configs:
            profile = cfg.bench_profile_json or {}
            if team_rank is not None and profile.get("team_rank") != team_rank:
                any_signal_changed = True
            if (
                team_total_score is not None
                and profile.get("team_total_score") != team_fields["team_total_score"]
            ):
                observed_score_changed = True
            cfg.bench_profile_json = {**profile, **team_fields}

    for cfg in configs:
        st = states_by_op.get(cfg.op_slug)
        incoming = ops_payload.get(cfg.op_slug, {})
        if st is None or not incoming:
            continue
        scores_list = _extract_numeric_scores(
            incoming.get("scores")
            or incoming.get("top_scores")
            or incoming.get("leaderboard")
        )
        rank_val = incoming.get("online_rank", incoming.get("rank"))
        has_rank = type(rank_val) is int and rank_val > 0
        observed = (
            bool(scores_list)
            or has_rank
            or any(
                incoming.get(field) is not None
                for field in (
                    "leader_score",
                    "leader_score_clean",
                    "target_cutoff",
                    "cutoff_score",
                    "vis_mean",
                    "est_hid",
                    "main_best_score",
                )
            )
        )
        # Board metadata can change ROI without providing an actual score or rank.
        weight = incoming.get("difficulty_weight")
        if type(weight) is int and weight > 0 and weight != cfg.difficulty_weight:
            cfg.difficulty_weight = weight
        elif not observed:
            continue
        signal_changed = False
        prev_leader_score = st.leader_score
        outliers: list[float] = []
        if scores_list:
            raw_leader, clean_leader, outliers = trim_outlier_tbest(scores_list)
            if raw_leader is not None and raw_leader != st.leader_score:
                st.leader_score = raw_leader
                signal_changed = True
            if clean_leader is not None and clean_leader != st.leader_score_clean:
                st.leader_score_clean = clean_leader
                signal_changed = True
        else:
            if incoming.get("leader_score") is not None:
                val = float(incoming["leader_score"])
                if val != st.leader_score:
                    st.leader_score = val
                    signal_changed = True
                if incoming.get("leader_score_clean") is None:
                    st.leader_score_clean = val
            if incoming.get("leader_score_clean") is not None:
                val = float(incoming["leader_score_clean"])
                if val != st.leader_score_clean:
                    st.leader_score_clean = val
                    signal_changed = True

        # C3: Detect sudden leader score jump > 3.0.
        # Under strict probe isolation, never send best_snapshot_id to probe accounts.
        if (
            prev_leader_score is not None
            and st.leader_score is not None
            and (float(st.leader_score) - float(prev_leader_score)) > 3.0
        ):
            from app.platform.probe_isolation import get_probe_isolation_cfg

            iso_cfg_sync = get_probe_isolation_cfg(cfg, session=session)
            jump_delta = round(float(st.leader_score) - float(prev_leader_score), 4)
            dos = dict(st.dossier_json or {})
            tr = dict(dos.get("score_tracking") or {})
            tr["leader_jump_delta"] = jump_delta
            tr["leader_jump_at"] = now.isoformat()
            if iso_cfg_sync.block_candidate_to_probe:
                tr["needs_base_reanchor"] = False
                dos["score_tracking"] = tr
                st.dossier_json = dos
                emit_activity(
                    session,
                    space_id=space_id,
                    op_slug=cfg.op_slug,
                    actor_name=actor_name or "榜单同步",
                    kind="op.leader_jumped_notice",
                    severity="warn",
                    summary=(
                        f"{cfg.op_slug} 榜首突变 +{jump_delta:.2f}"
                        f"（{float(prev_leader_score):.2f} → {float(st.leader_score):.2f}），"
                        "探针严格隔离已阻止自动将黄金快照发往探针号重锚定"
                    ),
                    payload={
                        "prev_leader_score": float(prev_leader_score),
                        "new_leader_score": float(st.leader_score),
                        "jump_delta": jump_delta,
                        "reanchor_queued": False,
                        "isolation_mode": iso_cfg_sync.mode,
                    },
                )
            else:
                tr["needs_base_reanchor"] = True
                dos["score_tracking"] = tr
                st.dossier_json = dos
                reanchor_queued = False
                if st.best_snapshot_id is not None:
                    from app.platform.models import JudgeSubmission

                    existing_reanchor = session.scalar(
                        select(JudgeSubmission.id)
                        .join(ExperimentRun, JudgeSubmission.run_id == ExperimentRun.id)
                        .where(
                            JudgeSubmission.space_id == space_id,
                            JudgeSubmission.op_slug == cfg.op_slug,
                            JudgeSubmission.queue_status.in_(("queued", "dispatched")),
                            ExperimentRun.strategy_tag == "probe_only:base_reanchor",
                        )
                        .limit(1)
                    )
                    if existing_reanchor is None and policy.external(
                        space_id, "base_reanchor", "probe", protected=("golden",)
                    ):
                        re_run = ExperimentRun(
                            space_id=space_id,
                            op_slug=cfg.op_slug,
                            bucket_id=None,
                            level="L1",
                            base_rev=st.base_rev,
                            snapshot_id=st.best_snapshot_id,
                            author_name="榜首突变重锚定",
                            agent_id="system:reanchor",
                            hypothesis=f"leader_score jumped +{jump_delta:.2f}; re-anchor base_hv on rev {st.base_rev}",
                            strategy_tag="probe_only:base_reanchor",
                            diff_patch="",
                            pmu_summary_json={
                                "_probe_only": True,
                                "_probe_kind": "hidden_score",
                                "_probe_priority": 0,
                            },
                            decision="queued_probe",
                            next_action="continue",
                        )
                        session.add(re_run)
                        session.flush()
                        session.add(
                            JudgeSubmission(
                                space_id=space_id,
                                op_slug=cfg.op_slug,
                                run_id=re_run.id,
                                action="probe",
                                target_kind="probe",
                                snapshot_id=st.best_snapshot_id,
                                queue_status="queued",
                                attempt_no=2,
                                total_attempts=1,
                            )
                        )
                        reanchor_queued = True
                emit_activity(
                    session,
                    space_id=space_id,
                    op_slug=cfg.op_slug,
                    actor_name=actor_name or "榜单同步",
                    kind="op.leader_jumped_reanchor",
                    severity="warn",
                    summary=(
                        f"{cfg.op_slug} 榜首突变 +{jump_delta:.2f}"
                        f"（{float(prev_leader_score):.2f} → {float(st.leader_score):.2f}），"
                        + (
                            "已自动入队 P0 base_rev 重锚定探针"
                            if reanchor_queued
                            else "已标记需重锚定 base_rev 的 base_hv"
                        )
                    ),
                    payload={
                        "prev_leader_score": float(prev_leader_score),
                        "new_leader_score": float(st.leader_score),
                        "jump_delta": jump_delta,
                        "reanchor_queued": reanchor_queued,
                    },
                )

        if incoming.get("target_cutoff") is not None:
            val = float(incoming["target_cutoff"])
            if val != st.target_cutoff:
                st.target_cutoff = val
                signal_changed = True
        elif incoming.get("cutoff_score") is not None:
            val = float(incoming["cutoff_score"])
            if val != st.target_cutoff:
                st.target_cutoff = val
                signal_changed = True

        if has_rank:
            if rank_val != st.online_rank:
                st.online_rank = rank_val
                signal_changed = True

        if incoming.get("vis_mean") is not None:
            st.vis_mean = float(incoming["vis_mean"])
        if incoming.get("est_hid") is not None:
            st.est_hid = float(incoming["est_hid"])
        if incoming.get("main_best_score") is not None:
            new_score = float(incoming["main_best_score"])
            observed_scores[cfg.op_slug] = new_score
            dos = dict(st.dossier_json or {})
            tr = dict(dos.get("score_tracking") or {})
            # A falling live score is a chart observation, not a new optimization
            # signal. Do not advance last_new_signal_at or wake a halted operator.
            if tr.get("live_main_score") != round(new_score, 4):
                observed_score_changed = True
            prev_peak = float(
                tr.get("peak_recorded_score")
                if isinstance(tr.get("peak_recorded_score"), (int, float))
                else st.main_best_score
            )
            tr["live_main_score"] = round(new_score, 4)
            tr["peak_recorded_score"] = round(
                max(prev_peak, float(st.main_best_score or 0.0), new_score), 4
            )
            tr["synced_at"] = now.isoformat()
            dos["score_tracking"] = tr
            st.dossier_json = dos
            if overwrite_scores or new_score > st.main_best_score:
                if new_score != st.main_best_score:
                    signal_changed = True
                st.main_best_score = new_score

        op_buckets = list(
            session.scalars(
                select(OpBucket).where(
                    OpBucket.space_id == space_id,
                    OpBucket.op_slug == cfg.op_slug,
                )
            ).all()
        )
        ratios = [
            float(b.last_w_bi_ratio)
            for b in op_buckets
            if b.last_w_bi_ratio is not None and math.isfinite(b.last_w_bi_ratio)
        ]
        min_w_bi = min(ratios) if ratios else None
        med_w_bi = float(statistics.median(ratios)) if ratios else None

        st.route_track = determine_route_track(
            online_rank=st.online_rank,
            min_w_bi_ratio=min_w_bi,
            median_w_bi_ratio=med_w_bi,
            vis_mean=st.vis_mean,
            est_hid=st.est_hid,
        )
        st_dos_roi = st.dossier_json if isinstance(st.dossier_json, dict) else {}
        st_tr_roi = (
            st_dos_roi.get("score_tracking")
            if isinstance(st_dos_roi.get("score_tracking"), dict)
            else {}
        )
        eff_live_roi = float(
            st_tr_roi.get("live_main_score", st.main_best_score) or 0.0
        )
        st.estimated_roi = compute_op_roi(
            main_best_score=eff_live_roi,
            leader_score_clean=st.leader_score_clean,
            target_cutoff=st.target_cutoff,
            difficulty_weight=cfg.difficulty_weight,
            online_rank=st.online_rank,
        )
        if signal_changed:
            any_signal_changed = True
            st.last_new_signal_at = now
        st.updated_at = now

        if not observed:
            continue
        st.last_board_sync_at = now
        synced_ops.append(
            {
                "op_slug": cfg.op_slug,
                "online_rank": st.online_rank,
                "leader_score": st.leader_score,
                "leader_score_clean": st.leader_score_clean,
                "outliers_trimmed": outliers,
                "target_cutoff": st.target_cutoff,
                "route_track": st.route_track,
                "estimated_roi": st.estimated_roi,
            }
        )

    session.flush()
    should_emit_sync = bool(any_signal_changed or observed_score_changed or errors)
    if not should_emit_sync:
        last_sync_at = session.scalar(
            select(ActivityEvent.created_at)
            .where(
                ActivityEvent.space_id == space_id,
                ActivityEvent.kind == "board.synced",
            )
            .order_by(ActivityEvent.created_at.desc())
            .limit(1)
        )
        if last_sync_at is None or (now - last_sync_at) >= timedelta(minutes=30):
            should_emit_sync = True

    if should_emit_sync:
        board_summary = f"已同步 {len(synced_ops)} 道题线上榜单"
        if team_rank is not None:
            board_summary += f"（总榜 #{team_rank}）"
        if errors:
            board_summary += f"（含 {len(errors)} 项同步告警）"
        emit_activity(
            session,
            space_id=space_id,
            op_slug=op_slug,
            actor_name=actor_name or "榜单同步",
            kind="board.synced",
            severity="info" if not errors else "warn",
            summary=board_summary,
            payload={
                "synced_count": len(synced_ops),
                "op_scores": observed_scores,
                "team_rank": team_rank,
                "team_total_score": team_fields.get("team_total_score"),
                "signal_changed": any_signal_changed,
                "errors": errors[:5],
            },
        )

    return {
        "synced_ops": synced_ops,
        "team_rank": team_rank,
        "errors": errors,
        "synced_at": now.isoformat(),
    }


def _has_new_signal_since_halt(op_state: OpState) -> bool:
    report = op_state.halt_report_json
    if not isinstance(report, dict):
        return False
    raw_halted = report.get("halted_at")
    if not isinstance(raw_halted, str) or not raw_halted.strip():
        return False
    try:
        halted_at = datetime.fromisoformat(raw_halted)
    except ValueError:
        return False
    if halted_at.tzinfo is None:
        halted_at = halted_at.replace(tzinfo=timezone.utc)
    if op_state.last_new_signal_at is None:
        return False
    last_sig = op_state.last_new_signal_at
    if last_sig.tzinfo is None:
        last_sig = last_sig.replace(tzinfo=timezone.utc)
    return last_sig > halted_at


def _enforce_anti_loop_halt(
    session: Session,
    space_id: UUID,
    op_state: OpState,
    *,
    now: datetime,
    actor_name: str,
) -> bool:
    """Anti-loop rule #3: keep halted/exhausted ops in HALT_FOR_HUMAN without new signal."""
    if op_state.bench_mode == "HALT_FOR_HUMAN":
        return True
    if op_state.bench_mode == "CALIBRATE_BENCH":
        return False

    had_halt = isinstance(op_state.halt_report_json, dict) and bool(
        op_state.halt_report_json.get("halted_at")
    )
    streak_exhausted = int(op_state.no_gain_streak or 0) >= 3
    if not (had_halt or streak_exhausted):
        return False
    if _has_new_signal_since_halt(op_state):
        return False

    reason = "no_new_signal_since_halt" if had_halt else "no_gain_streak_reached"
    op_state.bench_mode = "HALT_FOR_HUMAN"
    if not had_halt:
        all_buckets = list(
            session.scalars(
                select(OpBucket).where(
                    OpBucket.space_id == space_id,
                    OpBucket.op_slug == op_state.op_slug,
                )
            ).all()
        )
        op_state.halt_report_json = _build_halt_report(
            op_state, all_buckets, reason=reason
        )
    op_state.updated_at = now
    session.flush()
    reason_zh = (
        "停机后无新信号"
        if reason == "no_new_signal_since_halt"
        else "连续无收益次数达上限"
    )
    emit_activity(
        session,
        space_id=space_id,
        op_slug=op_state.op_slug,
        actor_name=actor_name or "系统",
        kind="op.halted",
        severity="warn",
        summary=f"{op_state.op_slug} 保持 HALT_FOR_HUMAN 停机状态（{reason_zh}）",
        payload={"reason": reason, "no_gain_streak": op_state.no_gain_streak},
    )
    return True


def _calibration_response(op_state: OpState) -> dict[str, Any]:
    return {
        "status": "CALIBRATE_BENCH",
        "task_kind": "CALIBRATE_BENCH",
        "op_slug": op_state.op_slug,
        "base_rev": op_state.base_rev,
        "corr_rho": op_state.corr_rho,
        "corr_tau": op_state.corr_tau,
        "calibration_task": op_state.calibration_task_json or {},
    }


def _halt_response(op_state: OpState) -> dict[str, Any]:
    return {
        "status": "HALT_FOR_HUMAN",
        "op_slug": op_state.op_slug,
        "halt_report": op_state.halt_report_json or {},
    }


def _select_unleased_open_bucket(
    session: Session, space_id: UUID, op_slug: str
) -> OpBucket | None:
    # Read and sort without holding every candidate row.  Lock one candidate at a
    # time in priority order, then re-check its status and lease after the lock.
    # This preserves the routing order while allowing concurrent claimers to fall
    # through to another free bucket instead of returning a false empty result.
    candidates = list(
        session.scalars(
            select(OpBucket).where(
                OpBucket.space_id == space_id,
                OpBucket.op_slug == op_slug,
                OpBucket.status == "OPEN",
            )
        ).all()
    )
    if not candidates:
        return None
    # L3 P2-1: Proactively seal any saturated LARGE buckets (>=0.95 w_bi_ratio)
    # even when higher-priority TINY/SMALL buckets will be selected first.
    open_candidates: list[OpBucket] = []
    for candidate in candidates:
        if should_seal_large_bucket(candidate.size_band, candidate.last_w_bi_ratio):
            sealed_row = session.scalar(
                select(OpBucket)
                .where(
                    OpBucket.space_id == space_id,
                    OpBucket.id == candidate.id,
                    OpBucket.status == "OPEN",
                )
                .with_for_update(skip_locked=True)
            )
            if sealed_row is not None and should_seal_large_bucket(
                sealed_row.size_band, sealed_row.last_w_bi_ratio
            ):
                sealed_row.status = "SUFFICIENT"
                sealed_row.updated_at = _utcnow()
                session.flush()
            continue
        open_candidates.append(candidate)
    if not open_candidates:
        return None
    open_candidates.sort(
        key=lambda b: (
            -compute_bucket_priority(
                b.size_band,
                b.last_w_bi_ratio,
                b.current_level,
                custom_weight=b.priority_weight,
            ),
            _BAND_TIEBREAK.get(b.size_band, 9),
            b.bucket_key,
        )
    )
    for candidate in open_candidates:
        locked = session.scalar(
            select(OpBucket)
            .where(
                OpBucket.space_id == space_id,
                OpBucket.id == candidate.id,
                OpBucket.status == "OPEN",
            )
            .with_for_update(skip_locked=True)
        )
        if locked is None:
            continue
        lease = session.scalar(
            select(BucketLease).where(
                BucketLease.space_id == space_id,
                BucketLease.bucket_id == locked.id,
            )
        )
        if lease is not None and lease.expires_at > _utcnow():
            continue
        # L3 P2-1: Seal saturated LARGE buckets automatically (>=0.95 w_bi_ratio)
        if should_seal_large_bucket(locked.size_band, locked.last_w_bi_ratio):
            locked.status = "SUFFICIENT"
            locked.updated_at = _utcnow()
            session.flush()
            continue
        return locked
    return None


def claim_task(
    session: Session,
    space_id: UUID,
    *,
    user_id: UUID | None,
    actor_name: str,
    agent_id: str,
    op_slug: str | None = None,
    prefer_bucket: str | None = None,
    client_skill_version: str = "1.0.0",
    client_contest_kit_version: str = "",
    client_contest_kit_sha256: str = "",
    handoff_ack: str = "",
    defer_source_materialize: bool = False,
    lease_minutes: int | None = None,
) -> dict[str, Any]:
    """Claim an exclusive bucket lease (default 90m) with ROI routing, calibration interception, and skill overlay."""
    ensure_default_ops(session, space_id)
    reap_expired_leases(session, space_id)
    now = _utcnow()

    cfg: OpConfig | None = None
    op_state: OpState | None = None
    chosen_bucket: OpBucket | None = None
    existing_own_lease: BucketLease | None = None

    if op_slug is not None:
        cfg = session.scalar(
            select(OpConfig).where(
                OpConfig.space_id == space_id, OpConfig.op_slug == op_slug
            )
        )
        op_state = session.scalar(
            select(OpState).where(
                OpState.space_id == space_id, OpState.op_slug == op_slug
            )
        )
        if cfg is None or op_state is None:
            raise ApiError(404, "OP_NOT_FOUND", f"Operator '{op_slug}' was not found")

        if _enforce_anti_loop_halt(
            session, space_id, op_state, now=now, actor_name=actor_name
        ):
            return _halt_response(op_state)

        if op_state.bench_mode == "CALIBRATE_BENCH":
            return _calibration_response(op_state)

        target_op_slug = cfg.op_slug
        if prefer_bucket is not None:
            pref_bucket = session.scalar(
                select(OpBucket).where(
                    OpBucket.space_id == space_id,
                    OpBucket.op_slug == target_op_slug,
                    OpBucket.bucket_key == prefer_bucket,
                )
            )
            if pref_bucket is None:
                raise ApiError(
                    404,
                    "BUCKET_NOT_FOUND",
                    f"Bucket '{prefer_bucket}' not found for operator '{target_op_slug}'",
                )
            existing_lease = session.scalar(
                select(BucketLease).where(
                    BucketLease.space_id == space_id,
                    BucketLease.bucket_id == pref_bucket.id,
                )
            )
            if existing_lease is not None:
                if existing_lease.holder_agent_id != agent_id:
                    rem_sec = max(
                        0, int((existing_lease.expires_at - now).total_seconds())
                    )
                    return {
                        "status": "BUCKET_LEASED",
                        "op_slug": target_op_slug,
                        "bucket_key": pref_bucket.bucket_key,
                        "holder_name": existing_lease.holder_name,
                        "holder_agent_id": existing_lease.holder_agent_id,
                        "remaining_seconds": rem_sec,
                    }
                existing_own_lease = existing_lease

            if pref_bucket.status != "OPEN":
                raise ApiError(
                    409,
                    "BUCKET_NOT_OPEN",
                    f"Bucket '{prefer_bucket}' is '{pref_bucket.status}' and cannot be claimed",
                )

            locked_pref = session.scalar(
                select(OpBucket)
                .where(OpBucket.id == pref_bucket.id)
                .with_for_update(skip_locked=True)
            )
            if locked_pref is None:
                return {
                    "status": "BUCKET_LEASED",
                    "op_slug": target_op_slug,
                    "bucket_key": pref_bucket.bucket_key,
                    "holder_name": "concurrent_worker",
                    "remaining_seconds": DEFAULT_LEASE_MINUTES * 60,
                }
            chosen_bucket = locked_pref
        else:
            chosen_bucket = _select_unleased_open_bucket(
                session, space_id, target_op_slug
            )
            if chosen_bucket is None:
                all_buckets = list(
                    session.scalars(
                        select(OpBucket).where(
                            OpBucket.space_id == space_id,
                            OpBucket.op_slug == target_op_slug,
                        )
                    ).all()
                )
                open_buckets = [b for b in all_buckets if b.status == "OPEN"]
                if open_buckets:
                    active = list(
                        session.scalars(
                            select(BucketLease).where(
                                BucketLease.space_id == space_id,
                                BucketLease.op_slug == target_op_slug,
                            )
                        ).all()
                    )
                    return {
                        "status": "ALL_BUCKETS_LEASED",
                        "op_slug": target_op_slug,
                        "active_leases": [
                            {
                                "bucket_id": str(le.bucket_id),
                                "holder_name": le.holder_name,
                                "remaining_seconds": max(
                                    0, int((le.expires_at - now).total_seconds())
                                ),
                            }
                            for le in active
                        ],
                    }
                op_state.bench_mode = "HALT_FOR_HUMAN"
                op_state.halt_report_json = _build_halt_report(
                    op_state, all_buckets, reason="no_open_buckets"
                )
                op_state.updated_at = now
                session.flush()
                emit_activity(
                    session,
                    space_id=space_id,
                    op_slug=target_op_slug,
                    actor_name=actor_name,
                    kind="op.halted",
                    severity="warn",
                    summary=f"{target_op_slug} 已进入 HALT_FOR_HUMAN 停机状态（已无 OPEN 桶位）",
                    payload={"reason": "no_open_buckets"},
                )
                return _halt_response(op_state)
    else:
        pairs = list(
            session.execute(
                select(OpConfig, OpState)
                .join(
                    OpState,
                    (OpConfig.space_id == OpState.space_id)
                    & (OpConfig.op_slug == OpState.op_slug),
                )
                .where(OpConfig.space_id == space_id)
                .order_by(
                    OpState.estimated_roi.desc(),
                    OpConfig.difficulty_weight.desc(),
                    OpConfig.op_slug.asc(),
                )
            ).all()
        )
        if not pairs:
            raise ApiError(404, "NO_OPS_CONFIGURED", "No operators found for space")

        # L3 P2-1: Hard ROI x Headroom scheduling across candidate ops
        def _op_hard_priority(
            item: tuple[OpConfig, OpState],
        ) -> tuple[float, float, str]:
            c_cfg, c_st = item
            w_gap = compute_weighted_score_gap(
                live_main_score=float(c_st.main_best_score or 0.0),
                target_score=c_st.target_cutoff,
                leader_score_clean=c_st.leader_score_clean,
                difficulty_weight=int(c_cfg.difficulty_weight or 1),
            )
            track_mult = {
                "BLIND_SPOT": 1.25,
                "FRAMEWORK_OPT": 1.1,
                "PARADIGM_SWAP": 1.0,
                "BASIC_ARCH": 1.05,
            }.get(str(c_st.route_track or ""), 1.0)
            return (
                -(w_gap * track_mult + float(c_st.estimated_roi or 0.0) * 0.1),
                -float(c_st.estimated_roi or 0.0),
                c_cfg.op_slug,
            )

        pairs.sort(key=_op_hard_priority)

        first_all_leased_slug: str | None = None
        first_halted_state: OpState | None = None
        first_calibrate_state: OpState | None = None

        for cand_cfg, cand_state in pairs:
            if _enforce_anti_loop_halt(
                session, space_id, cand_state, now=now, actor_name=actor_name
            ):
                if first_halted_state is None:
                    first_halted_state = cand_state
                continue

            if cand_state.bench_mode == "CALIBRATE_BENCH":
                if first_calibrate_state is None:
                    first_calibrate_state = cand_state
                continue

            if prefer_bucket is not None:
                pref_bucket = session.scalar(
                    select(OpBucket).where(
                        OpBucket.space_id == space_id,
                        OpBucket.op_slug == cand_cfg.op_slug,
                        OpBucket.bucket_key == prefer_bucket,
                        OpBucket.status == "OPEN",
                    )
                )
                if pref_bucket is None:
                    continue
                existing_lease = session.scalar(
                    select(BucketLease).where(
                        BucketLease.space_id == space_id,
                        BucketLease.bucket_id == pref_bucket.id,
                    )
                )
                if (
                    existing_lease is not None
                    and existing_lease.holder_agent_id != agent_id
                ):
                    if first_all_leased_slug is None:
                        first_all_leased_slug = cand_cfg.op_slug
                    continue
                locked_pref = session.scalar(
                    select(OpBucket)
                    .where(OpBucket.id == pref_bucket.id)
                    .with_for_update(skip_locked=True)
                )
                if locked_pref is None:
                    if first_all_leased_slug is None:
                        first_all_leased_slug = cand_cfg.op_slug
                    continue
                cfg = cand_cfg
                op_state = cand_state
                chosen_bucket = locked_pref
                existing_own_lease = existing_lease
                break

            picked = _select_unleased_open_bucket(session, space_id, cand_cfg.op_slug)
            if picked is not None:
                cfg = cand_cfg
                op_state = cand_state
                chosen_bucket = picked
                break

            all_buckets = list(
                session.scalars(
                    select(OpBucket).where(
                        OpBucket.space_id == space_id,
                        OpBucket.op_slug == cand_cfg.op_slug,
                    )
                ).all()
            )
            open_buckets = [b for b in all_buckets if b.status == "OPEN"]
            if open_buckets:
                if first_all_leased_slug is None:
                    first_all_leased_slug = cand_cfg.op_slug
                continue

            cand_state.bench_mode = "HALT_FOR_HUMAN"
            cand_state.halt_report_json = _build_halt_report(
                cand_state, all_buckets, reason="no_open_buckets"
            )
            cand_state.updated_at = now
            session.flush()
            emit_activity(
                session,
                space_id=space_id,
                op_slug=cand_cfg.op_slug,
                actor_name=actor_name,
                kind="op.halted",
                severity="warn",
                summary=f"{cand_cfg.op_slug} 已进入 HALT_FOR_HUMAN 停机状态（已无 OPEN 桶位）",
                payload={"reason": "no_open_buckets"},
            )
            if first_halted_state is None:
                first_halted_state = cand_state

        if chosen_bucket is None or cfg is None or op_state is None:
            if first_calibrate_state is not None:
                return _calibration_response(first_calibrate_state)
            if first_all_leased_slug is not None:
                active = list(
                    session.scalars(
                        select(BucketLease).where(
                            BucketLease.space_id == space_id,
                            BucketLease.op_slug == first_all_leased_slug,
                        )
                    ).all()
                )
                return {
                    "status": "ALL_BUCKETS_LEASED",
                    "op_slug": first_all_leased_slug,
                    "active_leases": [
                        {
                            "bucket_id": str(le.bucket_id),
                            "holder_name": le.holder_name,
                            "remaining_seconds": max(
                                0, int((le.expires_at - now).total_seconds())
                            ),
                        }
                        for le in active
                    ],
                }
            fallback_state = first_halted_state or pairs[0][1]
            return _halt_response(fallback_state)

    target_op_slug = cfg.op_slug

    # Enforce FORCE_HANDOFF uniformly across explicit op_slug AND auto-routed (op_slug=None) claims
    from app.platform import commander as commander_svc

    clean_handoff_ack = (handoff_ack or "").strip()[:400]
    handoff_gate = commander_svc.check_handoff_required(
        session,
        space_id,
        target_op_slug,
        agent_id=agent_id,
        bucket_key=chosen_bucket.bucket_key,
        handoff_ack=clean_handoff_ack,
    )
    if handoff_gate is not None:
        return {
            "status": "HANDOFF_REQUIRED",
            "op_slug": target_op_slug,
            "bucket_key": chosen_bucket.bucket_key,
            "directive": handoff_gate,
            "message": (
                "存在生效中的 FORCE_HANDOFF 指令，请先清理上下文/交接总结，"
                "再在 wf_claim_task 传入 handoff_ack（>=10 字交接说明）继续。"
            ),
        }

    lease_ttl_minutes = _effective_lease_minutes(cfg, lease_minutes)
    expires_at = now + timedelta(minutes=lease_ttl_minutes)
    if existing_own_lease is not None:
        existing_own_lease.base_rev = op_state.base_rev
        existing_own_lease.holder_user_id = user_id
        existing_own_lease.holder_name = actor_name[:80]
        existing_own_lease.expires_at = expires_at
        if clean_handoff_ack:
            existing_own_lease.leased_at = now
            existing_own_lease.progress_note = f"[handoff_ack] {clean_handoff_ack}"[
                :500
            ]
        lease = existing_own_lease
    else:
        lease = BucketLease(
            bucket_id=chosen_bucket.id,
            space_id=space_id,
            op_slug=target_op_slug,
            holder_user_id=user_id,
            holder_name=actor_name[:80],
            holder_agent_id=agent_id[:120],
            base_rev=op_state.base_rev,
            progress_note=f"[handoff_ack] {clean_handoff_ack}"[:500]
            if clean_handoff_ack
            else "",
            expires_at=expires_at,
        )
        session.add(lease)
    session.flush()

    golden_snap: OpSnapshot | None = None
    if op_state.best_snapshot_id is not None:
        golden_snap = session.get(OpSnapshot, op_state.best_snapshot_id)
    if golden_snap is None:
        golden_snap = session.scalar(
            select(OpSnapshot)
            .where(
                OpSnapshot.space_id == space_id,
                OpSnapshot.op_slug == target_op_slug,
                OpSnapshot.rev == op_state.base_rev,
            )
            .limit(1)
        )

    skill_overlay, applied_rule_ids, revoked_rule_ids, upgrade_action = (
        _load_skill_overlay_and_version(
            session,
            space_id,
            for_probe_exploration=(op_state.route_track != "BASIC_ARCH"),
            client_skill_version=client_skill_version,
        )
    )
    dominant_pipe = _extract_dominant_pipe(chosen_bucket.pmu_summary_json or {})
    recent_err_codes: list[str] = []
    try:
        for fr in session.scalars(
            select(ExperimentRun.fail_reason)
            .where(
                ExperimentRun.space_id == space_id,
                ExperimentRun.op_slug == target_op_slug,
                ExperimentRun.fail_reason != "",
            )
            .order_by(ExperimentRun.created_at.desc())
            .limit(3)
        ).all():
            for code in re.findall(r"\b\d{6}\b", str(fr or "")):
                if code not in recent_err_codes:
                    recent_err_codes.append(code)
    except Exception:
        recent_err_codes = []
    kb_hits = _fetch_kb_hits(
        session,
        space_id,
        display_name=cfg.display_name,
        op_slug=target_op_slug,
        archetype=str(op_state.archetype or ""),
        dominant_pipe=dominant_pipe,
        size_band=str(chosen_bucket.size_band or ""),
        error_codes=recent_err_codes[:6],
    )
    deferred_kb_audit: dict[str, Any] | None = None
    try:
        from app.platform.kb_audit import build_kb_audit_queue
        from app.platform.source_materialize import (
            fetch_materialization_meta,
            materialize_source_from_meta,
        )

        dos_raw = (
            op_state.dossier_json if isinstance(op_state.dossier_json, dict) else {}
        )
        headroom_map = (
            dos_raw.get("headroom_map")
            if isinstance(dos_raw.get("headroom_map"), list)
            else []
        )
        tried_tags = {
            str(e.get("strategy_tag") or "").strip()
            for e in (chosen_bucket.tried_strategies_json or [])
            if isinstance(e, dict)
        }
        mat_meta = (
            fetch_materialization_meta(session, space_id, target_op_slug, golden_snap)
            if golden_snap is not None
            else None
        )
        if defer_source_materialize:
            kb_audit = None
            deferred_kb_audit = {
                "mat_meta": mat_meta,
                "golden_snap_id": str(golden_snap.id) if golden_snap else None,
                "golden_mat_sha": golden_snap.materialized_sha256
                if golden_snap
                else None,
                "archetype": str(op_state.archetype or ""),
                "headroom_map": headroom_map,
                "kb_hits": kb_hits,
                "tried_tags": sorted(tried_tags),
            }
        else:
            mat_source_text = ""
            mat_file_sources: dict[str, str] | None = None
            if mat_meta:
                mat = materialize_source_from_meta(mat_meta)
                if mat.materialized:
                    mat_source_text = mat.source_text
                    mat_file_sources = mat.file_sources
                    if (
                        golden_snap is not None
                        and mat.sha256
                        and golden_snap.materialized_sha256 != mat.sha256
                    ):
                        golden_snap.materialized_sha256 = mat.sha256
            kb_audit = build_kb_audit_queue(
                source_text=mat_source_text,
                file_sources=mat_file_sources,
                archetype=str(op_state.archetype or ""),
                headroom_map=headroom_map,
                kb_hits=kb_hits,
                tried_strategy_tags=tried_tags,
            )
    except Exception:
        kb_audit = None
        deferred_kb_audit = None

    emit_activity(
        session,
        space_id=space_id,
        op_slug=target_op_slug,
        actor_name=actor_name,
        kind="lease.claimed",
        severity="info",
        summary=(
            f"已领取 {target_op_slug} / {chosen_bucket.bucket_key}"
            f"（{chosen_bucket.size_band} {chosen_bucket.current_level}，base_rev={op_state.base_rev}）租约"
            + (f" · handoff_ack={clean_handoff_ack[:80]}" if clean_handoff_ack else "")
        ),
        payload={
            "bucket_id": str(chosen_bucket.id),
            "bucket_key": chosen_bucket.bucket_key,
            "size_band": chosen_bucket.size_band,
            "current_level": chosen_bucket.current_level,
            "base_rev": op_state.base_rev,
            "agent_id": agent_id,
            **({"handoff_ack": clean_handoff_ack} if clean_handoff_ack else {}),
        },
    )

    if existing_own_lease is None or len(clean_handoff_ack) >= 10:
        commander_svc.auto_fulfill_directives(
            session,
            space_id,
            op_slug=target_op_slug,
            bucket_key=chosen_bucket.bucket_key,
            kinds={"FORCE_HANDOFF"},
            created_before=now,
            reason=(
                f"已交接确认（{clean_handoff_ack[:60]}）"
                if clean_handoff_ack
                else "新会话已认领接力"
            ),
            actor_name=actor_name,
        )

    try:
        from app.platform import skill_engine

        contest_kit_status: dict[str, Any] | None = (
            skill_engine.evaluate_contest_kit_status(
                client_version=client_contest_kit_version,
                client_sha256=client_contest_kit_sha256,
            )
        )
    except Exception:
        contest_kit_status = None

    return {
        "status": "CLAIMED",
        "task_id": str(chosen_bucket.id),
        "op_slug": target_op_slug,
        "bucket_id": str(chosen_bucket.id),
        "bucket_key": chosen_bucket.bucket_key,
        "size_band": chosen_bucket.size_band,
        "current_level": chosen_bucket.current_level,
        "base_rev": op_state.base_rev,
        "golden_snapshot": {
            "snapshot_id": str(golden_snap.id) if golden_snap else None,
            "rev": golden_snap.rev if golden_snap else op_state.base_rev,
            "sha256": golden_snap.archive_sha256 if golden_snap else "",
            "download_path": _snapshot_download_path(golden_snap.id)
            if golden_snap
            else None,
        },
        "pmu_summary": dict(chosen_bucket.pmu_summary_json or {}),
        "tried_strategies": list(chosen_bucket.tried_strategies_json or []),
        "kb_hits": kb_hits,
        **({"kb_audit": kb_audit} if kb_audit is not None else {}),
        **(
            {"_deferred_kb_audit": deferred_kb_audit}
            if deferred_kb_audit is not None
            else {}
        ),
        "skill_overlay": skill_overlay,
        "applied_rule_ids": applied_rule_ids,
        "revoked_rule_ids": revoked_rule_ids,
        "upgrade_action": upgrade_action,
        **({"contest_kit": contest_kit_status} if contest_kit_status else {}),
        "lease_expires_at": lease.expires_at.isoformat(),
        "route_track": op_state.route_track,
        "allow_probe": op_state.route_track != "BASIC_ARCH",
    }


def finalize_deferred_kb_audit(
    claim_res: dict[str, Any],
) -> tuple[str | None, str | None]:
    """Run tar/diff source materialization and KB audit outside the DB claim lock.

    Pops ``_deferred_kb_audit`` from ``claim_res``, populates ``kb_audit`` in place,
    and returns ``(golden_snap_id, materialized_sha256)`` when the cached hash needs
    a short follow-up DB update.
    """
    ctx = claim_res.pop("_deferred_kb_audit", None)
    if not isinstance(ctx, dict):
        return (None, None)
    try:
        from app.platform.kb_audit import build_kb_audit_queue
        from app.platform.source_materialize import materialize_source_from_meta

        mat_source_text = ""
        mat_file_sources: dict[str, str] | None = None
        new_sha: str | None = None
        mat_meta = ctx.get("mat_meta")
        if isinstance(mat_meta, dict) and mat_meta:
            mat = materialize_source_from_meta(mat_meta)
            if mat.materialized:
                mat_source_text = mat.source_text
                mat_file_sources = mat.file_sources
                if mat.sha256 and mat.sha256 != ctx.get("golden_mat_sha"):
                    new_sha = mat.sha256
        kb_audit = build_kb_audit_queue(
            source_text=mat_source_text,
            file_sources=mat_file_sources,
            archetype=str(ctx.get("archetype") or ""),
            headroom_map=ctx.get("headroom_map")
            if isinstance(ctx.get("headroom_map"), list)
            else [],
            kb_hits=ctx.get("kb_hits") if isinstance(ctx.get("kb_hits"), list) else [],
            tried_strategy_tags=set(ctx.get("tried_tags") or []),
        )
        if kb_audit is not None:
            claim_res["kb_audit"] = kb_audit
        snap_id = ctx.get("golden_snap_id")
        return (str(snap_id), new_sha) if (snap_id and new_sha) else (None, None)
    except Exception:
        return (None, None)


def persist_materialized_sha256(
    session: Session, space_id: UUID, snapshot_id: str, sha256: str
) -> None:
    """Persist materialized source hash on OpSnapshot in a short non-blocking update."""
    try:
        snap_uuid = UUID(snapshot_id)
    except ValueError:
        return
    snap = session.scalar(
        select(OpSnapshot).where(
            OpSnapshot.id == snap_uuid, OpSnapshot.space_id == space_id
        )
    )
    if snap is not None and snap.materialized_sha256 != sha256:
        snap.materialized_sha256 = sha256


def heartbeat_task(
    session: Session,
    space_id: UUID,
    *,
    task_id: UUID,
    agent_id: str,
    progress_note: str = "",
    frontier: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Extend a bucket lease atomically, optionally sync local frontier (OpState-first lock order), and detect base_rev drift."""
    lease = session.scalar(
        select(BucketLease).where(
            BucketLease.space_id == space_id,
            BucketLease.bucket_id == task_id,
        )
    )
    if lease is None:
        raise ApiError(
            404, "LEASE_NOT_FOUND", "Active bucket lease not found or already expired"
        )
    if lease.holder_agent_id != agent_id:
        raise ApiError(
            403,
            "LEASE_OWNER_MISMATCH",
            f"Bucket lease is held by '{lease.holder_agent_id}'",
        )

    now = _utcnow()
    lease_expires = (
        lease.expires_at.replace(tzinfo=timezone.utc)
        if lease.expires_at is not None and lease.expires_at.tzinfo is None
        else lease.expires_at
    )
    if lease_expires is not None and lease_expires <= now:
        raise ApiError(
            404, "LEASE_NOT_FOUND", "Active bucket lease not found or already expired"
        )

    lease_op_slug = lease.op_slug
    lease_holder_name = lease.holder_name
    lease_base_rev = lease.base_rev
    prev_note = (lease.progress_note or "").strip()
    clean_note = (progress_note or "").strip()[:500]

    # Lock OpState FIRST (via reconcile_local_frontier) before updating BucketLease to strictly obey
    # global lock order (OpState -> ... -> BucketLease) and prevent AB-BA deadlocks with sync_local_frontier.
    frontier_res: dict[str, Any] | None = None
    if isinstance(frontier, dict) and frontier:
        from app.platform import commander as commander_svc

        merged_frontier = dict(frontier)
        if clean_note and not merged_frontier.get("summary"):
            merged_frontier["summary"] = clean_note[:280]
        frontier_res = commander_svc.reconcile_local_frontier(
            session,
            space_id,
            lease_op_slug,
            frontier=merged_frontier,
            actor_name=lease_holder_name or agent_id[:8],
            agent_id=agent_id,
        )

    op_cfg_for_hb = session.scalar(
        select(OpConfig).where(
            OpConfig.space_id == space_id, OpConfig.op_slug == lease_op_slug
        )
    )
    new_expires = now + timedelta(minutes=_effective_lease_minutes(op_cfg_for_hb))
    update_vals: dict[str, Any] = {"expires_at": new_expires}
    if clean_note:
        update_vals["progress_note"] = clean_note
    upd_res = session.execute(
        update(BucketLease)
        .where(
            BucketLease.space_id == space_id,
            BucketLease.bucket_id == task_id,
            BucketLease.holder_agent_id == agent_id,
            BucketLease.expires_at > now,
        )
        .values(**update_vals)
    )
    if int(upd_res.rowcount or 0) == 0:
        raise ApiError(
            404, "LEASE_NOT_FOUND", "Active bucket lease not found or already expired"
        )

    if clean_note and clean_note != prev_note:
        bucket = session.get(OpBucket, task_id)
        bkey = bucket.bucket_key if bucket else str(task_id)[:8]
        emit_activity(
            session,
            space_id=space_id,
            op_slug=lease_op_slug,
            actor_name=lease_holder_name or agent_id[:8],
            kind="lease.progress",
            severity="info",
            summary=f"[{lease_op_slug} / {bkey}] {clean_note[:240]}",
            payload={
                "bucket_id": str(task_id),
                "bucket_key": bkey,
                "agent_id": agent_id,
                "progress_note": clean_note[:280],
            },
        )

    op_state = session.scalar(
        select(OpState).where(
            OpState.space_id == space_id,
            OpState.op_slug == lease_op_slug,
        )
    )
    current_base_rev = op_state.base_rev if op_state is not None else lease_base_rev
    needs_rebase = lease_base_rev != current_base_rev
    session.flush()

    out: dict[str, Any] = {
        "task_id": str(task_id),
        "op_slug": lease_op_slug,
        "needs_rebase": needs_rebase,
        "lease_base_rev": lease_base_rev,
        "current_base_rev": current_base_rev,
        "expires_at": new_expires.isoformat(),
    }
    if frontier_res is not None:
        out["local_frontier"] = frontier_res.get("local_frontier")
        if frontier_res.get("superseded_directive_ids"):
            out["superseded_directive_ids"] = frontier_res["superseded_directive_ids"]
        if frontier_res.get("cancelled_task_ids"):
            out["cancelled_task_ids"] = frontier_res["cancelled_task_ids"]
    return out


def sync_local_frontier(
    session: Session,
    space_id: UUID,
    *,
    op_slug: str,
    agent_id: str,
    actor_name: str = "Agent",
    user_id: UUID | None = None,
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
    task_id: UUID | None = None,
) -> dict[str, Any]:
    """Sync live local AI frontier state and optionally persist a lightweight non-golden working_rev snapshot."""
    clean_op = (op_slug or "").strip()
    if not clean_op:
        raise ApiError(422, "INVALID_OP_SLUG", "op_slug 不能为空")

    # Acquire OpState lock first (global lock order: OpState -> ... -> BucketLease)
    op_state = session.scalar(
        select(OpState)
        .where(OpState.space_id == space_id, OpState.op_slug == clean_op)
        .with_for_update()
    )
    if op_state is None:
        raise ApiError(404, "OP_NOT_FOUND", f"Operator '{clean_op}' was not found")

    prev_dos = dict(op_state.dossier_json or {})
    prev_lf = (
        prev_dos.get("local_frontier")
        if isinstance(prev_dos.get("local_frontier"), dict)
        else {}
    )
    prev_working_rev = (
        int(prev_lf["working_rev"])
        if isinstance(prev_lf.get("working_rev"), int)
        and not isinstance(prev_lf.get("working_rev"), bool)
        else None
    )

    new_working_rev: int | None = None
    snapshot_created = False
    changed_files: list[str] = []
    created_archive_rel = ""
    if file_overrides or (diff_patch or "").strip():
        if parent_rev is not None:
            ref_rev = int(parent_rev)
            parent_snap = session.scalar(
                select(OpSnapshot).where(
                    OpSnapshot.space_id == space_id,
                    OpSnapshot.op_slug == clean_op,
                    OpSnapshot.rev == ref_rev,
                )
            )
            if parent_snap is None:
                raise ApiError(
                    404,
                    "PARENT_SNAPSHOT_NOT_FOUND",
                    f"基线快照 rev={ref_rev} 不存在",
                )
        elif (
            prev_working_rev is not None
            and prev_working_rev >= int(op_state.base_rev)
            and session.scalar(
                select(OpSnapshot.id).where(
                    OpSnapshot.space_id == space_id,
                    OpSnapshot.op_slug == clean_op,
                    OpSnapshot.rev == prev_working_rev,
                )
            )
        ):
            ref_rev = prev_working_rev
            # Flatten onto base_rev for file_overrides once patch chain gets deep (prevents hitting 32-hop limit)
            if file_overrides and ref_rev > int(op_state.base_rev):
                from app.platform.source_materialize import fetch_materialization_meta

                ref_snap_chk = session.scalar(
                    select(OpSnapshot).where(
                        OpSnapshot.space_id == space_id,
                        OpSnapshot.op_slug == clean_op,
                        OpSnapshot.rev == ref_rev,
                    )
                )
                if ref_snap_chk is not None:
                    mat_chk = fetch_materialization_meta(
                        session, space_id, clean_op, ref_snap_chk
                    )
                    if len(list(mat_chk.get("patch_chain") or [])) >= 20:
                        ref_rev = int(op_state.base_rev)
        else:
            ref_rev = int(op_state.base_rev)

        effective_patch = (diff_patch or "").strip()
        if not effective_patch and file_overrides:
            changed_files = [
                _normalize_override_rel_path(p) for p in sorted(file_overrides.keys())
            ]
            try:
                effective_patch = _build_diff_from_file_overrides(
                    session, space_id, clean_op, ref_rev, file_overrides
                )
            except ApiError as exc:
                if exc.code == "EMPTY_FILE_OVERRIDES_DIFF":
                    # Code matches ref_rev verbatim; reuse ref_rev without creating a duplicate snapshot
                    effective_patch = ""
                    new_working_rev = ref_rev
                else:
                    raise
        if effective_patch:
            ok, reason = validate_unified_diff(effective_patch)
            if not ok:
                raise ApiError(
                    422, "INVALID_DIFF_PATCH", f"Invalid unified diff: {reason}"
                )
            if not changed_files:
                from app.platform.source_materialize import _strip_diff_prefix

                seen_p: list[str] = []
                lines_p = effective_patch.splitlines()
                for idx_l, ln in enumerate(lines_p):
                    if (
                        ln.startswith("--- ")
                        and idx_l + 1 < len(lines_p)
                        and lines_p[idx_l + 1].startswith("+++ ")
                    ):
                        tp = _strip_diff_prefix(
                            lines_p[idx_l + 1][4:]
                        ) or _strip_diff_prefix(ln[4:])
                        if tp and tp not in seen_p:
                            seen_p.append(tp)
                changed_files = seen_p[:12]

            next_rev = _next_snapshot_rev(session, space_id, clean_op)
            store = SnapshotStore()
            archive_path, archive_sha256 = store.save_snapshot(
                str(space_id),
                clean_op,
                next_rev,
                patch_text=effective_patch,
            )
            created_archive_rel = archive_path
            try:
                tag_label = (opt_tag or "wip").strip()[:48]
                snap_summary = f"[local_frontier:{tag_label}] {(summary or active_direction or '')[:380]}"
                snap = OpSnapshot(
                    space_id=space_id,
                    op_slug=clean_op,
                    rev=next_rev,
                    parent_rev=ref_rev,
                    patch_text=effective_patch,
                    archive_path=archive_path,
                    archive_sha256=archive_sha256,
                    author_user_id=user_id,
                    is_golden=False,
                    summary=snap_summary[:500],
                )
                session.add(snap)
                session.flush()
            except Exception:
                try:
                    orphan = store._resolve_within_root(created_archive_rel)
                    if orphan.is_file():
                        orphan.unlink(missing_ok=True)
                except Exception:
                    pass
                raise
            new_working_rev = next_rev
            snapshot_created = True

    # Atomically renew active (unexpired) leases held by this agent on this op (0-row safe, no StaleDataError)
    now = _utcnow()
    op_cfg = session.scalar(
        select(OpConfig).where(
            OpConfig.space_id == space_id, OpConfig.op_slug == clean_op
        )
    )
    ttl_min = _effective_lease_minutes(op_cfg)
    lease_upd_vals: dict[str, Any] = {"expires_at": now + timedelta(minutes=ttl_min)}
    if summary and summary.strip():
        lease_upd_vals["progress_note"] = summary.strip()[:500]
    lease_upd = (
        update(BucketLease)
        .where(
            BucketLease.space_id == space_id,
            BucketLease.op_slug == clean_op,
            BucketLease.holder_agent_id == agent_id,
            BucketLease.expires_at > now,
        )
        .values(**lease_upd_vals)
    )
    if task_id is not None:
        lease_upd = lease_upd.where(BucketLease.bucket_id == task_id)
    session.execute(lease_upd)

    frontier_payload: dict[str, Any] = {}
    if opt_tag:
        frontier_payload["opt_tag"] = opt_tag
    if active_direction is not None:
        frontier_payload["active_direction"] = active_direction
    if active_hypothesis is not None:
        frontier_payload["active_hypothesis"] = active_hypothesis
    if msprof_bottleneck is not None:
        frontier_payload["msprof_bottleneck"] = msprof_bottleneck
    if local_metrics is not None:
        frontier_payload["local_metrics"] = local_metrics
    if momentum:
        frontier_payload["momentum"] = momentum
    if recent_wins is not None:
        frontier_payload["recent_wins"] = recent_wins
    if recent_dead_ends is not None:
        frontier_payload["recent_dead_ends"] = recent_dead_ends
    if need_help is not None:
        frontier_payload["need_help"] = need_help
    if summary is not None:
        frontier_payload["summary"] = summary

    from app.platform import commander as commander_svc

    rec = commander_svc.reconcile_local_frontier(
        session,
        space_id,
        clean_op,
        frontier=frontier_payload,
        working_rev=new_working_rev,
        changed_files=changed_files or None,
        actor_name=actor_name,
        agent_id=agent_id,
    )
    lf_out = rec.get("local_frontier") or {}
    emit_activity(
        session,
        space_id=space_id,
        op_slug=clean_op,
        actor_name=(actor_name or agent_id[:8] or "Agent")[:80],
        kind="frontier.synced",
        severity="success" if snapshot_created else "info",
        summary=(
            f"[{clean_op}] 本地前沿同步 {lf_out.get('opt_tag') or 'wip'}"
            + (
                f" (working_rev={lf_out.get('working_rev')} vs base_rev={op_state.base_rev})"
                if lf_out.get("working_rev") is not None
                else ""
            )
            + (
                f" · {str(lf_out.get('active_direction') or '')[:100]}"
                if lf_out.get("active_direction")
                else ""
            )
        ),
        payload={
            "opt_tag": lf_out.get("opt_tag"),
            "working_rev": lf_out.get("working_rev"),
            "base_rev": op_state.base_rev,
            "frontier_seq": lf_out.get("frontier_seq"),
            "momentum": lf_out.get("momentum"),
            "snapshot_created": snapshot_created,
            "changed_files": changed_files,
        },
    )
    session.flush()
    return {
        "op_slug": clean_op,
        "base_rev": op_state.base_rev,
        "working_rev": lf_out.get("working_rev"),
        "snapshot_created": snapshot_created,
        "local_frontier": lf_out,
        "superseded_directive_ids": rec.get("superseded_directive_ids") or [],
        "cancelled_task_ids": rec.get("cancelled_task_ids") or [],
    }


def release_task(
    session: Session,
    space_id: UUID,
    *,
    task_id: UUID,
    agent_id: str,
    reason: str = "",
) -> dict[str, Any]:
    """Release an active bucket lease and emit ``lease.released``."""
    lease = session.scalar(
        select(BucketLease).where(
            BucketLease.space_id == space_id,
            BucketLease.bucket_id == task_id,
        )
    )
    if lease is None:
        raise ApiError(404, "LEASE_NOT_FOUND", "Active bucket lease not found")
    if agent_id and lease.holder_agent_id != agent_id:
        raise ApiError(
            403,
            "LEASE_OWNER_MISMATCH",
            f"Bucket lease is held by '{lease.holder_agent_id}'",
        )

    op_slug = lease.op_slug
    holder_name = lease.holder_name
    rel_bucket_key = session.scalar(
        select(OpBucket.bucket_key).where(OpBucket.id == task_id)
    )
    session.delete(lease)
    session.flush()

    emit_activity(
        session,
        space_id=space_id,
        op_slug=op_slug,
        actor_name=holder_name or "系统",
        kind="lease.released",
        severity="info",
        summary=f"已释放 {op_slug} 桶位租约" + (f"：{reason}" if reason else ""),
        payload={
            "task_id": str(task_id),
            "bucket_key": rel_bucket_key,
            "agent_id": agent_id,
            "reason": reason,
        },
    )

    from app.platform import commander as commander_svc

    auto_fulfilled = commander_svc.auto_fulfill_directives(
        session,
        space_id,
        op_slug=op_slug,
        bucket_key=rel_bucket_key,
        kinds={"FORCE_HANDOFF"},
        reason="租约已释放完成换班",
        actor_name=holder_name or "系统",
    )

    return {
        "released": True,
        "task_id": str(task_id),
        "op_slug": op_slug,
        "reason": reason,
        "auto_fulfilled_directives": auto_fulfilled,
    }


def _is_uuid_str(value: str) -> bool:
    try:
        UUID(str(value))
        return True
    except (ValueError, TypeError):
        return False


def _caller_holds_lease(
    lease: BucketLease,
    *,
    agent_id: str,
    user_id: UUID | None,
    actor_name: str,
) -> bool:
    if lease.holder_agent_id == agent_id:
        return True
    if (
        user_id is not None
        and lease.holder_user_id is not None
        and lease.holder_user_id == user_id
    ):
        return True
    if (
        user_id is None
        and lease.holder_user_id is None
        and actor_name
        and lease.holder_name == actor_name[:80]
        and _is_uuid_str(agent_id)
        and not _is_uuid_str(lease.holder_agent_id)
    ):
        return True
    return False


def submit_candidate(
    session: Session,
    space_id: UUID,
    *,
    user_id: UUID | None,
    actor_name: str,
    agent_id: str,
    task_id: UUID,
    base_rev: int,
    diff_patch: str = "",
    hypothesis: str = "",
    strategy_tag: str = "",
    tarball_bytes: bytes | None = None,
    applied_rule_ids: list[str] | None = None,
    probe_id: UUID | None = None,
    target_signature: str = "",
    request_id: str | None = None,
    experiment_key: str | None = None,
    force_retest: bool = False,
    command_task_id: UUID | None = None,
    mechanism_tags: list[str] | None = None,
    file_overrides: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Validate diff (or file_overrides), enforce CAS base_rev + strategy blacklist, persist snapshot, and queue EvalJob."""
    bucket = session.scalar(
        select(OpBucket).where(OpBucket.space_id == space_id, OpBucket.id == task_id)
    )
    if bucket is None:
        raise ApiError(404, "BUCKET_NOT_FOUND", f"Bucket '{task_id}' was not found")

    if not (diff_patch or "").strip() and file_overrides:
        diff_patch = _build_diff_from_file_overrides(
            session, space_id, bucket.op_slug, int(base_rev), file_overrides
        )

    clean_request_id = (request_id or "").strip()[:160]
    input_fingerprint = _candidate_request_fingerprint(
        task_id=task_id,
        base_rev=base_rev,
        diff_patch=diff_patch,
        hypothesis=hypothesis,
        strategy_tag=strategy_tag,
        tarball_bytes=tarball_bytes,
        probe_id=probe_id,
        target_signature=target_signature,
        applied_rule_ids=applied_rule_ids,
    )
    clean_experiment_key = (experiment_key or "").strip()[:160] or input_fingerprint
    request_fingerprint = f"{input_fingerprint}:{clean_experiment_key}:{force_retest}"
    request_meta_path = ExperimentRun.pmu_summary_json["_request"]
    if clean_request_id:
        session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:lock_key, 0))"),
            {"lock_key": f"candidate-request:{space_id}:{clean_request_id}"},
        )
        prior = session.scalar(
            select(ExperimentRun)
            .where(
                ExperimentRun.space_id == space_id,
                request_meta_path["requests"].has_key(clean_request_id),
            )
            .limit(1)
        )
        if prior is not None:
            saved_fingerprint = prior.pmu_summary_json["_request"]["requests"][
                clean_request_id
            ]
            if saved_fingerprint != request_fingerprint:
                raise ApiError(
                    409,
                    "IDEMPOTENCY_KEY_REUSED",
                    "request_id 已用于不同的候选内容",
                )
            return _replayed_candidate_response(session, prior)

    request_meta: dict[str, Any] = {
        "experiment_key": clean_experiment_key,
        "input_fingerprint": input_fingerprint,
    }
    if clean_request_id:
        request_meta["requests"] = {clean_request_id: request_fingerprint}

    ok, reason = validate_unified_diff(diff_patch)
    if not ok:
        raise ApiError(422, "INVALID_DIFF_PATCH", f"Invalid unified diff: {reason}")

    op_state = session.scalar(
        select(OpState)
        .where(OpState.space_id == space_id, OpState.op_slug == bucket.op_slug)
        .with_for_update()
    )
    if op_state is None:
        raise ApiError(
            404, "OP_NOT_FOUND", f"Operator state for '{bucket.op_slug}' was not found"
        )

    if op_state.bench_mode == "CALIBRATE_BENCH":
        raise ApiError(
            409,
            "CALIBRATE_BENCH_REQUIRED",
            f"Operator '{bucket.op_slug}' requires benchmark calibration before submitting candidates",
        )
    if op_state.bench_mode == "HALT_FOR_HUMAN":
        raise ApiError(
            409,
            "OP_HALTED",
            f"Operator '{bucket.op_slug}' is halted for human intervention",
        )

    if bucket.status != "OPEN":
        raise ApiError(
            409,
            "BUCKET_NOT_OPEN",
            f"Bucket '{bucket.bucket_key}' is '{bucket.status}' and cannot accept candidates",
        )

    now = _utcnow()
    lease = session.scalar(
        select(BucketLease).where(
            BucketLease.space_id == space_id,
            BucketLease.bucket_id == bucket.id,
        )
    )
    if (
        lease is not None
        and lease.expires_at > now
        and not _caller_holds_lease(
            lease, agent_id=agent_id, user_id=user_id, actor_name=actor_name
        )
    ):
        raise ApiError(
            409,
            "LEASE_NOT_HELD",
            f"Bucket '{bucket.bucket_key}' is actively leased by '{lease.holder_name or lease.holder_agent_id}'",
        )

    # Enforce active FORCE_HANDOFF directive against stale leases that predated the directive
    if lease is not None:
        from app.platform.models import CommanderDirective

        active_handoff = session.scalar(
            select(CommanderDirective)
            .where(
                CommanderDirective.space_id == space_id,
                CommanderDirective.op_slug == bucket.op_slug,
                CommanderDirective.directive_kind == "FORCE_HANDOFF",
                CommanderDirective.status == "active",
            )
            .order_by(CommanderDirective.created_at.desc())
            .limit(1)
        )
        if (
            active_handoff is not None
            and active_handoff.created_at is not None
            and lease.leased_at is not None
            and lease.leased_at < active_handoff.created_at
        ):
            raise ApiError(
                409,
                "FORCE_HANDOFF_REQUIRED",
                (
                    f"总指挥已对 {bucket.op_slug} 下发强制换班指令（{active_handoff.title}）："
                    "请先整理 <=10 行精简交接单并调用 wf_release_task 释放租约，再由新会话接力"
                ),
            )

    clean_rules = [str(r) for r in (applied_rule_ids or [])]

    if base_rev != op_state.base_rev:
        stale_run = ExperimentRun(
            space_id=space_id,
            op_slug=bucket.op_slug,
            bucket_id=bucket.id,
            level=bucket.current_level,
            base_rev=base_rev,
            author_user_id=user_id,
            author_name=actor_name[:80],
            agent_id=agent_id[:120],
            hypothesis=hypothesis,
            strategy_tag=strategy_tag[:80],
            diff_patch=diff_patch,
            applied_rule_ids_json=clean_rules,
            decision="needs_rebase",
            next_action="needs_rebase",
            fail_reason=f"Stale base_rev {base_rev} != current {op_state.base_rev}",
            pmu_summary_json={"_request": request_meta},
        )
        session.add(stale_run)
        session.flush()
        emit_activity(
            session,
            space_id=space_id,
            op_slug=bucket.op_slug,
            actor_name=actor_name,
            kind="run.needs_rebase",
            severity="warn",
            summary=(
                f"{bucket.op_slug} 基线版本已落后"
                f"（base_rev {base_rev} != {op_state.base_rev}），候选已标记为需要 Rebase"
            ),
            payload={
                "run_id": str(stale_run.id),
                "submitted_base_rev": base_rev,
                "expected_base_rev": op_state.base_rev,
            },
        )
        return {
            "run_id": str(stale_run.id),
            "op_slug": bucket.op_slug,
            "decision": "needs_rebase",
            "next_action": "needs_rebase",
            "expected_base_rev": op_state.base_rev,
        }

    norm_tag = strategy_tag.strip().lower()
    if norm_tag:
        for entry in bucket.tried_strategies_json or []:
            if not isinstance(entry, dict):
                continue
            if (
                entry.get("level") == bucket.current_level
                and str(entry.get("strategy_tag", "")).strip().lower() == norm_tag
            ):
                raise ApiError(
                    409,
                    "STRATEGY_BLACKLISTED",
                    (
                        f"Strategy '{strategy_tag}' was already falsified at "
                        f"{bucket.current_level} on bucket '{bucket.bucket_key}'"
                    ),
                )

    if not force_retest:
        session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:lock_key, 0))"),
            {
                "lock_key": (
                    f"candidate-experiment:{space_id}:{bucket.id}:{clean_experiment_key}"
                )
            },
        )
        for prior in session.scalars(
            select(ExperimentRun)
            .where(
                ExperimentRun.space_id == space_id,
                ExperimentRun.bucket_id == bucket.id,
                ExperimentRun.base_rev == base_rev,
                request_meta_path["experiment_key"].astext == clean_experiment_key,
                request_meta_path["input_fingerprint"].astext == input_fingerprint,
                or_(
                    ExperimentRun.decision.in_(
                        ("queued_eval", "running", "queued_probe", "queued_main")
                    ),
                    select(EvalJob.id)
                    .where(
                        EvalJob.space_id == space_id,
                        EvalJob.run_id == ExperimentRun.id,
                        EvalJob.status.in_(("queued", "running")),
                    )
                    .exists(),
                ),
            )
            .order_by(ExperimentRun.created_at.desc())
        ).all():
            prior_meta = (prior.pmu_summary_json or {}).get("_request")
            if (
                isinstance(prior_meta, dict)
                and prior_meta.get("experiment_key") == clean_experiment_key
            ):
                if clean_request_id:
                    prior.pmu_summary_json = {
                        **prior.pmu_summary_json,
                        "_request": {
                            **prior_meta,
                            "requests": {
                                **prior_meta.get("requests", {}),
                                clean_request_id: request_fingerprint,
                            },
                        },
                    }
                response = _replayed_candidate_response(session, prior)
                response["merged"] = True
                response["message"] = "相同实验已在途，已合并到现有运行"
                return response

    probe_link: dict[str, Any] = {}
    if probe_id is not None:
        from app.platform.probes import normalize_signature

        probe = session.scalar(
            select(ProbeRecord).where(
                ProbeRecord.space_id == space_id,
                ProbeRecord.id == probe_id,
                ProbeRecord.op_slug == bucket.op_slug,
            )
        )
        if probe is None:
            raise ApiError(404, "PROBE_NOT_FOUND", "该算子下找不到指定的探针预约")
        reusable_verified_probe = (
            probe.status == "completed"
            and not probe.is_noise_only
            and bool(
                str((probe.raw_metrics_json or {}).get("snapshot_sha256") or "").strip()
            )
        )
        if probe.status not in {"reserved", "running"} and not reusable_verified_probe:
            raise ApiError(409, "PROBE_ALREADY_FINALIZED", "探针预约已终结")
        if (
            target_signature.strip()
            and normalize_signature(probe.probe_kind, target_signature)
            != probe.target_signature
        ):
            raise ApiError(409, "PROBE_SIGNATURE_MISMATCH", "探针预约与目标签名不匹配")
        probe_link = {
            "probe_id": str(probe.id),
            "target_signature": probe.target_signature,
            **(
                {
                    "reused_completed_sha256": str(
                        (probe.raw_metrics_json or {}).get("snapshot_sha256") or ""
                    ).strip()
                }
                if reusable_verified_probe
                else {}
            ),
        }
    elif target_signature.strip():
        probe_link = {"target_signature": target_signature.strip()[:160]}

    next_rev = _next_snapshot_rev(session, space_id, bucket.op_slug)
    # P2-2: Auto-renew active lease on candidate submission to avoid mid-eval expiry
    if lease is not None and _caller_holds_lease(
        lease, agent_id=agent_id, user_id=user_id, actor_name=actor_name
    ):
        op_cfg_for_sub = session.scalar(
            select(OpConfig).where(
                OpConfig.space_id == space_id, OpConfig.op_slug == bucket.op_slug
            )
        )
        lease.expires_at = now + timedelta(
            minutes=_effective_lease_minutes(op_cfg_for_sub)
        )
    store = SnapshotStore()
    archive_path, archive_sha256 = store.save_snapshot(
        str(space_id),
        bucket.op_slug,
        next_rev,
        tarball_bytes=tarball_bytes,
        patch_text=diff_patch,
    )
    expected_reused_sha = str(probe_link.get("reused_completed_sha256") or "").strip()
    if expected_reused_sha and expected_reused_sha != archive_sha256:
        raise ApiError(
            409,
            "PROBE_SNAPSHOT_MISMATCH",
            "已完成的探针快照 SHA256 与当前候选快照不一致，禁止复用快车道",
        )
    snap = OpSnapshot(
        space_id=space_id,
        op_slug=bucket.op_slug,
        rev=next_rev,
        parent_rev=base_rev,
        patch_text=diff_patch,
        archive_path=archive_path,
        archive_sha256=archive_sha256,
        author_user_id=user_id,
        is_golden=False,
        summary=(hypothesis or strategy_tag or "Candidate snapshot")[:500],
    )
    session.add(snap)
    session.flush()

    clean_mech_tags: list[str] = [
        str(t).strip().lower()[:40] for t in (mechanism_tags or []) if str(t).strip()
    ][:10]
    if command_task_id is not None:
        from app.platform.models import CommandCenterTask

        linked_task = session.scalar(
            select(CommandCenterTask)
            .where(
                CommandCenterTask.space_id == space_id,
                CommandCenterTask.id == command_task_id,
            )
            .with_for_update()
        )
        if linked_task is None:
            raise ApiError(404, "TASK_NOT_FOUND", "绑定的工单 order_id 不存在")
        if linked_task.op_slug != bucket.op_slug:
            raise ApiError(
                409,
                "COMMAND_SCOPE_VIOLATION",
                f"工单锁定 {linked_task.op_slug}，不能绑定到 {bucket.op_slug} 的候选",
            )
        from app.platform.probe_protocol import legacy_mode

        if legacy_mode(linked_task.task_kind) != "implementation" or (
            linked_task.expires_at and linked_task.expires_at <= _utcnow()
        ):
            raise ApiError(
                409,
                "TASK_NOT_BINDABLE",
                "不能将测量、复核、过期或未明确开发类型的工单绑定到候选",
            )
        if linked_task.approval_status not in {"approved", "not_required"}:
            raise ApiError(
                409,
                "TASK_NOT_APPROVED",
                f"工单审批状态为 '{linked_task.approval_status}'，尚不可绑定执行",
            )
        if linked_task.status not in {"queued", "acknowledged", "running"}:
            raise ApiError(
                409,
                "TASK_NOT_BINDABLE",
                f"工单当前状态为 '{linked_task.status}'，无法绑定新候选",
            )
        if linked_task.target_agent_id and linked_task.target_agent_id != agent_id:
            raise ApiError(
                409,
                "TASK_OWNED_BY_OTHER",
                f"工单已由 '{linked_task.target_agent_id}' 认领",
            )
        if not clean_mech_tags and linked_task.mechanism_tags_json:
            clean_mech_tags = [
                str(t).strip().lower()[:40]
                for t in linked_task.mechanism_tags_json
                if str(t).strip()
            ][:10]

    initial_pmu: dict[str, Any] = {"_request": request_meta}
    if probe_link:
        initial_pmu["_probe_link"] = probe_link
    run = ExperimentRun(
        space_id=space_id,
        op_slug=bucket.op_slug,
        bucket_id=bucket.id,
        level=bucket.current_level,
        base_rev=base_rev,
        snapshot_id=snap.id,
        author_user_id=user_id,
        author_name=actor_name[:80],
        agent_id=agent_id[:120],
        hypothesis=hypothesis,
        strategy_tag=strategy_tag[:80],
        diff_patch=diff_patch,
        pmu_summary_json=initial_pmu,
        applied_rule_ids_json=clean_rules,
        command_task_id=command_task_id,
        mechanism_tags_json=clean_mech_tags,
        decision="queued_eval",
        next_action="continue",
    )
    session.add(run)
    session.flush()
    if command_task_id is not None:
        from app.platform import command_center as cc

        try:
            with session.begin_nested():
                task_row = session.get(CommandCenterTask, command_task_id)
                if task_row is not None and task_row.status in {
                    "queued",
                    "acknowledged",
                    "running",
                }:
                    if task_row.status == "queued":
                        cc.ack_task(
                            session,
                            space_id,
                            command_task_id,
                            agent_id=agent_id,
                            op_slug=bucket.op_slug,
                            focus_op_slug=bucket.op_slug,
                        )
                    cc.report_task_result(
                        session,
                        space_id,
                        command_task_id,
                        result={"run_id": str(run.id), "handoff": "order_submitted"},
                        status="waiting_evidence",
                        agent_id=agent_id,
                        op_slug=bucket.op_slug,
                        summary=f"已提交单变量候选 run={str(run.id)[:8]}，等待评测与裁决",
                        evidence_refs=[str(run.id)],
                    )
        except Exception as exc:
            import logging

            logging.getLogger(__name__).warning(
                "Failed to transition linked task %s for run %s: %s",
                command_task_id,
                run.id,
                exc,
            )

    eval_job = EvalJob(
        space_id=space_id,
        run_id=run.id,
        job_kind="eval",
        status="queued",
        step="queued",
        payload_json={
            "op_slug": bucket.op_slug,
            "bucket_id": str(bucket.id),
            "bucket_key": bucket.bucket_key,
            "size_band": bucket.size_band,
            "level": bucket.current_level,
            "base_rev": base_rev,
            "snapshot_id": str(snap.id),
            "snapshot_rev": snap.rev,
            "snapshot_sha256": snap.archive_sha256,
        },
    )
    session.add(eval_job)
    session.flush()

    emit_activity(
        session,
        space_id=space_id,
        op_slug=bucket.op_slug,
        actor_name=actor_name,
        kind="run.submitted",
        severity="info",
        summary=(
            f"已提交 {bucket.op_slug} / {bucket.bucket_key}（{bucket.current_level}）"
            f"候选补丁 rev {snap.rev}，已入队 NPU 评测"
        ),
        payload={
            "run_id": str(run.id),
            "eval_job_id": str(eval_job.id),
            "snapshot_id": str(snap.id),
            "snapshot_rev": snap.rev,
            "strategy_tag": strategy_tag,
        },
    )

    return {
        "run_id": str(run.id),
        "op_slug": bucket.op_slug,
        "eval_job_id": str(eval_job.id),
        "snapshot_id": str(snap.id),
        "snapshot_rev": snap.rev,
        "decision": run.decision,
        "next_action": run.next_action,
        "base_rev": base_rev,
    }


def _build_shape_bisect_xray_patch(
    op_slug: str,
    base_rev: int,
    target_signature: str,
    xray_spec: dict[str, Any] | None = None,
) -> str:
    """Inject a deterministic, auditable X-Ray shape_bisect template diff (P1-1)."""
    import json as _json

    spec = dict(xray_spec or {})
    payload = {
        "op_slug": op_slug,
        "base_rev": int(base_rev),
        "target_signature": target_signature,
        "probe_kind": "shape_bisect",
        "bucket_key": str(spec.get("bucket_key") or "auto"),
        "predicate": str(spec.get("predicate") or "totalBytes <= 16384"),
        "delay_ms": int(spec.get("delay_ms") or 100),
    }
    body_lines = _json.dumps(payload, indent=2, ensure_ascii=False).splitlines()
    added = "\n".join(f"+{ln}" for ln in body_lines)
    return (
        "--- /dev/null\n"
        "+++ b/xray_probe.json\n"
        f"@@ -0,0 +1,{len(body_lines)} @@\n"
        f"{added}\n"
    )


def submit_probe_only(
    session: Session,
    space_id: UUID,
    *,
    user_id: UUID | None,
    actor_name: str,
    agent_id: str,
    op_slug: str,
    base_rev: int,
    diff_patch: str = "",
    probe_kind: str = "shape_bisect",
    target_signature: str = "",
    hypothesis: str = "",
    directive_id: UUID | None = None,
    probe_id: UUID | None = None,
    parent_rev: int | None = None,
    file_overrides: dict[str, str] | None = None,
    paired_with_baseline: bool = False,
    force: bool = False,
    xray_spec: dict[str, Any] | None = None,
    problem_type: str = "P1",
    account_purpose: str = "probe_b_candidate",
) -> dict[str, Any]:
    """Lightweight probe/X-Ray direct lane skipping NPU rmit_bench (P1-1 + C2)."""
    from app.platform import probes as probes_svc
    from app.platform.models import JudgeSubmission
    from app.platform.probe_isolation import (
        count_effective_added_lines,
        get_probe_isolation_cfg,
        is_probe_shell_lineage,
    )

    clean_op = (op_slug or "").strip()
    if not clean_op:
        raise ApiError(422, "INVALID_OP_SLUG", "op_slug 不能为空")

    raw_kind = (probe_kind or "shape_bisect").strip()
    kind = raw_kind
    if kind not in {
        "shape_bisect",
        "cold_scalar",
        "hidden_score",
        "node_noise",
        "ab_verify",
        "custom",
    }:
        kind = "custom"

    if session is None and not (diff_patch or "").strip() and not file_overrides:
        raise ApiError(
            422, "EMPTY_DIFF_PATCH", "必须提供显式材料，不再从空补丁生成模板"
        )

    op_state = session.scalar(
        select(OpState).where(OpState.space_id == space_id, OpState.op_slug == clean_op)
    )
    if op_state is None:
        raise ApiError(404, "OP_NOT_FOUND", f"Operator '{clean_op}' was not found")
    if op_state.bench_mode == "HALT_FOR_HUMAN":
        raise ApiError(
            409,
            "OP_HALTED",
            f"Operator '{clean_op}' is halted for human intervention",
        )

    op_cfg_for_probe = session.scalar(
        select(OpConfig).where(
            OpConfig.space_id == space_id, OpConfig.op_slug == clean_op
        )
    )
    iso_cfg = get_probe_isolation_cfg(op_cfg_for_probe, session=session)
    effective_parent_rev = int(parent_rev) if parent_rev is not None else int(base_rev)
    clean_ptype = (problem_type or "P1").strip().upper()
    clean_purpose = (account_purpose or "probe_b_candidate").strip().lower()
    from app.platform.probe_gate import (
        CLASS_B_PROBLEM_TYPES,
        VALID_ACCOUNT_PURPOSES,
        record_dispatch_gate_audit,
    )

    if clean_purpose not in VALID_ACCOUNT_PURPOSES:
        raise ApiError(
            422, "INVALID_ACCOUNT_PURPOSE", f"无效的账号用途: {clean_purpose}"
        )
    if clean_purpose == "probe_read_only":
        record_dispatch_gate_audit(
            session,
            space_id=space_id,
            actor_id=user_id or op_state.id,
            op_slug=clean_op,
            submission_row_id=op_state.id,
            snapshot_id=None,
            allowed=False,
            code="READ_ONLY_ACCOUNT_FORBIDS_CODE_SUBMISSION",
            details={"account_purpose": clean_purpose},
            stage="l4_submit_probe_only",
        )
        raise ApiError(
            403,
            "READ_ONLY_ACCOUNT_FORBIDS_CODE_SUBMISSION",
            "只读探针账号严禁提交任何代码制品。",
        )
    if clean_purpose != "probe_b_candidate":
        record_dispatch_gate_audit(
            session,
            space_id=space_id,
            actor_id=user_id or op_state.id,
            op_slug=clean_op,
            submission_row_id=op_state.id,
            snapshot_id=None,
            allowed=False,
            code="PROBE_ACCOUNT_PURPOSE_FORBIDDEN",
            details={"account_purpose": clean_purpose},
            stage="l4_submit_probe_only",
        )
        raise ApiError(
            403,
            "PROBE_ACCOUNT_PURPOSE_FORBIDDEN",
            f"探针通道仅接受 account_purpose='probe_b_candidate'，当前 '{clean_purpose}' 禁止入队探针轨。",
        )
    if iso_cfg.is_strict:
        if clean_ptype not in CLASS_B_PROBLEM_TYPES:
            record_dispatch_gate_audit(
                session,
                space_id=space_id,
                actor_id=user_id or op_state.id,
                op_slug=clean_op,
                submission_row_id=op_state.id,
                snapshot_id=None,
                allowed=False,
                code="PROBE_PROBLEM_TYPE_FORBIDDEN",
                details={"problem_type": clean_ptype},
                stage="l4_submit_probe_only",
            )
            raise ApiError(
                403,
                "PROBE_PROBLEM_TYPE_FORBIDDEN",
                f"strict 探针隔离下仅允许 P1/P2/P6 进入探针轨，当前 problem_type='{clean_ptype}' 属 A 类材料，"
                "禁止进入探针通道。",
            )
        if iso_cfg.probe_shell_rev is None:
            raise ApiError(
                409,
                "PROBE_SHELL_NOT_INITIALIZED",
                f"算子 '{clean_op}' 尚未登记 probe_shell_rev，strict 探针隔离下禁止入队探针。",
            )
        if (
            raw_kind not in iso_cfg.allowed_probe_kinds
            or kind not in iso_cfg.allowed_probe_kinds
        ):
            raise ApiError(
                403,
                "PROBE_KIND_FORBIDDEN",
                f"strict 探针隔离模式下禁止 probe_kind='{raw_kind}'；"
                f"仅允许：{sorted(iso_cfg.allowed_probe_kinds)}。",
            )
        parent_snap = session.scalar(
            select(OpSnapshot).where(
                OpSnapshot.space_id == space_id,
                OpSnapshot.op_slug == clean_op,
                OpSnapshot.rev == effective_parent_rev,
            )
        )
        if parent_snap is None:
            raise ApiError(
                403,
                "PROBE_MAINLINE_PARENT_FORBIDDEN",
                f"探针父快照 rev={effective_parent_rev} 不属于 probe_shell 轨；"
                f"请改用 probe_shell_rev={iso_cfg.probe_shell_rev}。",
            )
        ok_lineage, lineage_reason = is_probe_shell_lineage(
            session,
            space_id,
            clean_op,
            parent_snap,
            iso_cfg.probe_shell_rev,
            op_state=op_state,
        )
        if not ok_lineage:
            raise ApiError(
                403,
                "PROBE_MAINLINE_PARENT_FORBIDDEN",
                f"探针父快照 rev={effective_parent_rev} 未通过 probe_shell 血统校验"
                f"（{lineage_reason}）；请改用 probe_shell_rev={iso_cfg.probe_shell_rev}。",
            )
    elif parent_rev is not None and effective_parent_rev != int(base_rev):
        parent_snap = session.scalar(
            select(OpSnapshot).where(
                OpSnapshot.space_id == space_id,
                OpSnapshot.op_slug == clean_op,
                OpSnapshot.rev == effective_parent_rev,
            )
        )
        if parent_snap is None:
            raise ApiError(
                404,
                "PARENT_SNAPSHOT_NOT_FOUND",
                f"增量基线快照 rev={effective_parent_rev} 不存在",
            )

    sig = (target_signature or "").strip() or f"{kind}:rev{effective_parent_rev}"
    effective_patch = diff_patch or ""
    xray_injected = False
    if not effective_patch.strip() and file_overrides:
        effective_patch = _build_diff_from_file_overrides(
            session, space_id, clean_op, effective_parent_rev, file_overrides
        )
    if effective_patch.strip():
        ok, reason = validate_unified_diff(effective_patch)
        if not ok:
            raise ApiError(422, "INVALID_DIFF_PATCH", f"Invalid unified diff: {reason}")
        if iso_cfg.is_strict:
            added_lines = count_effective_added_lines(effective_patch)
            if added_lines > iso_cfg.max_probe_added_lines:
                raise ApiError(
                    422,
                    "PROBE_PATCH_TOO_LARGE",
                    f"探针有效新增代码 {added_lines} 行超过上限 {iso_cfg.max_probe_added_lines} 行，"
                    "已拒绝入队以防夹带主力核心实现。",
                )
        policy.require_external(
            space_id,
            "probe_pair" if paired_with_baseline else "probe_only",
            "probe",
            unresolved=() if iso_cfg.is_strict else ("probe_shell",),
            protected=(
                "parent_rev",
                "file_overrides" if file_overrides else "diff_patch",
            ),
        )
    else:
        raise ApiError(
            422, "EMPTY_DIFF_PATCH", "必须提供显式材料，不再从空补丁生成模板"
        )

    reserve_res = probes_svc.reserve_probe(
        session,
        space_id,
        op_slug=clean_op,
        probe_kind=kind,
        target_signature=sig,
        hypothesis=hypothesis or f"probe_only {kind} on rev {effective_parent_rev}",
        author_name=actor_name,
        agent_id=agent_id,
        probe_id=probe_id,
        claim_own_reserved=True,
        force=force,
        directive_id=directive_id,
    )
    if reserve_res.get("action") == "SOFT_PROBE_CAP_REACHED":
        return {
            **reserve_res,
            "ok": False,
            "probe_id": None,
            "run_id": None,
            "error_code": "SOFT_PROBE_CAP_REACHED",
        }
    if reserve_res.get("action") in {"DUPLICATE_REUSED", "IN_FLIGHT_WAIT"}:
        reused_rec = (
            reserve_res.get("existing_record")
            or reserve_res.get("in_flight_record")
            or {}
        )
        return {
            "ok": True,
            "probe_id": reused_rec.get("id") if isinstance(reused_rec, dict) else None,
            "run_id": reused_rec.get("run_id")
            if isinstance(reused_rec, dict)
            else None,
            "error_code": None,
            **reserve_res,
        }

    probe_dict = reserve_res.get("probe") or {}
    probe_id_str = str(probe_dict.get("id") or "")
    now = _utcnow()

    # P2-2: Auto-renew any active leases held by this agent on this op
    probe_lease_ttl = _effective_lease_minutes(op_cfg_for_probe)
    for active_lease in session.scalars(
        select(BucketLease).where(
            BucketLease.space_id == space_id,
            BucketLease.op_slug == clean_op,
            BucketLease.holder_agent_id == agent_id,
        )
    ).all():
        active_lease.expires_at = now + timedelta(minutes=probe_lease_ttl)

    next_rev = _next_snapshot_rev(session, space_id, clean_op)
    store = SnapshotStore()
    archive_path, archive_sha256 = store.save_snapshot(
        str(space_id),
        clean_op,
        next_rev,
        patch_text=effective_patch,
    )
    snap = OpSnapshot(
        space_id=space_id,
        op_slug=clean_op,
        rev=next_rev,
        parent_rev=effective_parent_rev,
        patch_text=effective_patch,
        archive_path=archive_path,
        archive_sha256=archive_sha256,
        author_user_id=user_id,
        is_golden=False,
        track="probe_shell" if iso_cfg.is_strict else "main",
        summary=f"[probe_only:{kind}] {(hypothesis or sig)[:420]}",
    )
    session.add(snap)
    session.flush()

    priority_tier = 1 if kind == "ab_verify" else 2
    run = ExperimentRun(
        space_id=space_id,
        op_slug=clean_op,
        bucket_id=None,
        level="L1",
        base_rev=effective_parent_rev if iso_cfg.is_strict else int(base_rev),
        snapshot_id=snap.id,
        author_user_id=user_id,
        author_name=actor_name[:80],
        agent_id=agent_id[:120],
        hypothesis=(hypothesis or f"probe_only {kind}")[:500],
        strategy_tag=f"probe_only:{kind}"[:80],
        diff_patch=effective_patch,
        pmu_summary_json={
            "_probe_only": True,
            "_probe_kind": kind,
            "_probe_priority": priority_tier,
            "_xray_template_injected": xray_injected,
            "_probe_link": {
                "probe_id": probe_id_str,
                "target_signature": probe_dict.get("target_signature") or sig,
                "snapshot_sha256": archive_sha256,
            },
        },
        decision="queued_probe",
        next_action="continue",
    )
    session.add(run)
    session.flush()

    sub = JudgeSubmission(
        space_id=space_id,
        op_slug=clean_op,
        run_id=run.id,
        action="probe",
        target_kind="probe",
        snapshot_id=snap.id,
        queue_status="queued",
        attempt_no=1,
        total_attempts=1,
    )
    session.add(sub)
    session.flush()

    # Record snapshot_sha256 back onto ProbeRecord for C1 fast-lane binding
    if probe_id_str:
        try:
            p_row = session.get(ProbeRecord, UUID(probe_id_str))
            if p_row is not None:
                if p_row.status == "reserved":
                    p_row.status = "running"
                p_row.run_id = run.id
                p_row.judge_submission_id = sub.id
                p_row.raw_metrics_json = {
                    **dict(p_row.raw_metrics_json or {}),
                    "snapshot_sha256": archive_sha256,
                }
        except ValueError:
            pass

    paired_baseline_sub_id: str | None = None
    if paired_with_baseline:
        paired_snap_id: UUID | None = None
        paired_base_rev = op_state.base_rev
        if iso_cfg.is_strict:
            shell_snap = (
                session.scalar(
                    select(OpSnapshot).where(
                        OpSnapshot.space_id == space_id,
                        OpSnapshot.op_slug == clean_op,
                        OpSnapshot.rev == int(iso_cfg.probe_shell_rev),
                    )
                )
                if iso_cfg.probe_shell_rev is not None
                else None
            )
            if shell_snap is None or bool(shell_snap.is_golden):
                raise ApiError(
                    409,
                    "PROBE_SHELL_NOT_INITIALIZED",
                    f"算子 '{clean_op}' 的 probe_shell_rev={iso_cfg.probe_shell_rev} 不存在或被标记为黄金快照，无法配对基线探针。",
                )
            paired_snap_id = shell_snap.id
            paired_base_rev = int(shell_snap.rev)
        elif op_state.best_snapshot_id is not None:
            paired_snap_id = op_state.best_snapshot_id

        if paired_snap_id is not None:
            baseline_run = ExperimentRun(
                space_id=space_id,
                op_slug=clean_op,
                bucket_id=None,
                level="L1",
                base_rev=paired_base_rev,
                snapshot_id=paired_snap_id,
                author_user_id=user_id,
                author_name=actor_name[:80],
                agent_id=agent_id[:120],
                hypothesis=f"paired_baseline for probe {sig}"[:500],
                strategy_tag="probe_only:paired_baseline",
                diff_patch="",
                pmu_summary_json={
                    "_probe_only": True,
                    "_probe_kind": "node_noise",
                    "_probe_priority": 1,
                    "_paired_target_run_id": str(run.id),
                    "_paired_target_probe_id": probe_id_str,
                },
                decision="queued_probe",
                next_action="continue",
            )
            session.add(baseline_run)
            session.flush()
            baseline_sub = JudgeSubmission(
                space_id=space_id,
                op_slug=clean_op,
                run_id=baseline_run.id,
                action="probe",
                target_kind="probe",
                snapshot_id=paired_snap_id,
                queue_status="queued",
                attempt_no=1,
                total_attempts=1,
            )
            session.add(baseline_sub)
            session.flush()
            paired_baseline_sub_id = str(baseline_sub.id)
            run.pmu_summary_json = {
                **dict(run.pmu_summary_json or {}),
                "_paired_baseline": {
                    "baseline_run_id": str(baseline_run.id),
                    "baseline_submission_id": paired_baseline_sub_id,
                    "baseline_snapshot_id": str(paired_snap_id),
                    "status": "queued",
                },
            }

    emit_activity(
        session,
        space_id=space_id,
        op_slug=clean_op,
        actor_name=actor_name,
        kind="probe.direct_queued",
        severity="info",
        summary=(
            f"已入队轻量探针直通任务 {clean_op} · [{kind}] {sig}"
            f"（P{priority_tier}，跳过 NPU rmit_bench）"
        ),
        payload={
            "probe_id": probe_id_str,
            "run_id": str(run.id),
            "submission_row_id": str(sub.id),
            "probe_kind": kind,
            "priority_tier": priority_tier,
            **(
                {"paired_baseline_submission_id": paired_baseline_sub_id}
                if paired_baseline_sub_id
                else {}
            ),
        },
    )
    session.flush()
    return {
        "ok": True,
        "action": "QUEUED_PROBE_ONLY",
        "probe_id": probe_id_str or None,
        "run_id": str(run.id),
        "submission_row_id": str(sub.id),
        "snapshot_id": str(snap.id),
        "snapshot_rev": snap.rev,
        "parent_rev": effective_parent_rev,
        "snapshot_sha256": archive_sha256,
        "probe_kind": kind,
        "xray_template_injected": xray_injected,
        "priority": f"P{priority_tier}",
        **(
            {"paired_baseline_submission_id": paired_baseline_sub_id}
            if paired_baseline_sub_id
            else {}
        ),
        "error_code": None,
    }


def poll_run(session: Session, space_id: UUID, run_id: UUID) -> dict[str, Any]:
    """Return full run status, eval job metrics/logs, judge submissions, and deterministic next_action."""
    run = session.scalar(
        select(ExperimentRun).where(
            ExperimentRun.space_id == space_id,
            ExperimentRun.id == run_id,
        )
    )
    if run is None:
        raise ApiError(404, "RUN_NOT_FOUND", f"Experiment run '{run_id}' was not found")

    op_state = session.scalar(
        select(OpState).where(
            OpState.space_id == space_id,
            OpState.op_slug == run.op_slug,
        )
    )
    eval_job = session.scalar(
        select(EvalJob)
        .where(EvalJob.space_id == space_id, EvalJob.run_id == run.id)
        .order_by(EvalJob.created_at.desc())
        .limit(1)
    )
    submissions = list(
        session.scalars(
            select(JudgeSubmission)
            .where(
                JudgeSubmission.space_id == space_id,
                JudgeSubmission.run_id == run.id,
            )
            .order_by(JudgeSubmission.created_at.asc())
        ).all()
    )

    current_base_rev = op_state.base_rev if op_state is not None else run.base_rev
    next_action = (
        run.next_action if run.next_action in _VALID_NEXT_ACTIONS else "continue"
    )
    if op_state is not None:
        if op_state.bench_mode == "CALIBRATE_BENCH":
            next_action = "calibrate_bench"
        elif op_state.bench_mode == "HALT_FOR_HUMAN":
            next_action = "halt"
        elif run.decision == "needs_rebase" or (
            run.decision in ("queued_eval", "queued_probe", "queued_main")
            and run.base_rev != op_state.base_rev
        ):
            next_action = "needs_rebase"

    eval_dict = None
    if eval_job is not None:
        eval_dict = {
            "id": str(eval_job.id),
            "node_id": str(eval_job.node_id) if eval_job.node_id else None,
            "job_kind": eval_job.job_kind,
            "status": eval_job.status,
            "step": eval_job.step,
            "log_excerpt": eval_job.log_excerpt,
            "metrics": dict(eval_job.metrics_json or {}),
            "started_at": eval_job.started_at.isoformat()
            if eval_job.started_at
            else None,
            "finished_at": eval_job.finished_at.isoformat()
            if eval_job.finished_at
            else None,
        }

    submissions_out = [
        {
            "id": str(s.id),
            "action": s.action,
            "target_kind": s.target_kind,
            "queue_status": s.queue_status,
            "submission_id": s.submission_id,
            "status": s.status,
            "score": s.score,
            "est_hid": s.est_hid,
            "hv": s.hv,
            "attempt_no": s.attempt_no,
            "total_attempts": s.total_attempts,
            "error_message": s.error_message,
            "reported_at": s.reported_at.isoformat() if s.reported_at else None,
        }
        for s in submissions
    ]

    return {
        "run_id": str(run.id),
        "op_slug": run.op_slug,
        "bucket_id": str(run.bucket_id) if run.bucket_id else None,
        "level": run.level,
        "base_rev": run.base_rev,
        "current_base_rev": current_base_rev,
        "snapshot_id": str(run.snapshot_id) if run.snapshot_id else None,
        "decision": run.decision,
        "next_action": next_action,
        "hypothesis": run.hypothesis or "",
        "diff_patch": run.diff_patch or "",
        "fail_reason": run.fail_reason,
        "local_proxy": run.local_proxy,
        "guard_passed": run.guard_passed,
        "accuracy_passed": run.accuracy_passed,
        "sanitizer_passed": run.sanitizer_passed,
        "pmu_summary": dict(run.pmu_summary_json or {}),
        "probe_scores": list(run.probe_scores_json or []),
        "probe_median_score": run.probe_median_score,
        "est_hid": run.est_hid,
        "hv": run.hv,
        "is_counterexample": run.is_counterexample,
        "eval_job": eval_dict,
        "judge_submissions": submissions_out,
        "created_at": run.created_at.isoformat() if run.created_at else None,
        "updated_at": run.updated_at.isoformat() if run.updated_at else None,
    }


def report_calibration(
    session: Session,
    space_id: UUID,
    *,
    op_slug: str,
    actor_name: str,
    counterexample_spec: dict[str, Any],
    verified_rho: float,
    verified_tau: float | None = None,
) -> dict[str, Any]:
    """Unlock ``CALIBRATE_BENCH`` mode once local benchmark achieves verified ``rho >= 0.50``."""
    if not math.isfinite(verified_rho) or float(verified_rho) < HEALTHY_RHO_THRESHOLD:
        raise ApiError(
            422,
            "CALIBRATION_RHO_TOO_LOW",
            (
                f"Benchmark calibration requires verified Spearman rho >= "
                f"{HEALTHY_RHO_THRESHOLD:.2f}, got {verified_rho}"
            ),
        )

    cfg = session.scalar(
        select(OpConfig).where(
            OpConfig.space_id == space_id, OpConfig.op_slug == op_slug
        )
    )
    op_state = session.scalar(
        select(OpState).where(OpState.space_id == space_id, OpState.op_slug == op_slug)
    )
    if cfg is None or op_state is None:
        raise ApiError(404, "OP_NOT_FOUND", f"Operator '{op_slug}' was not found")

    now = _utcnow()
    op_state.bench_mode = "NORMAL"
    op_state.corr_rho = float(verified_rho)
    if verified_tau is not None and math.isfinite(verified_tau):
        op_state.corr_tau = float(verified_tau)
    op_state.counterexample_streak = 0
    op_state.calibration_task_json = None
    op_state.last_new_signal_at = now
    op_state.updated_at = now

    profile = dict(cfg.bench_profile_json or {})
    existing_ces = list(profile.get("counterexamples") or [])
    existing_ces.append(
        {
            **dict(counterexample_spec or {}),
            "calibrated_by": actor_name,
            "verified_rho": float(verified_rho),
            "verified_tau": float(verified_tau) if verified_tau is not None else None,
            "recorded_at": now.isoformat(),
        }
    )
    profile["counterexamples"] = existing_ces
    cfg.bench_profile_json = profile
    cfg.updated_at = now
    session.flush()

    emit_activity(
        session,
        space_id=space_id,
        op_slug=op_slug,
        actor_name=actor_name,
        kind="bench.calibrated",
        severity="success",
        summary=(
            f"{op_slug} 本地 Bench 校准通过（验证 ρ={verified_rho:.3f}），已恢复 NORMAL 模式"
        ),
        payload={
            "verified_rho": float(verified_rho),
            "verified_tau": verified_tau,
            "counterexamples_count": len(existing_ces),
        },
    )

    return {
        "op_slug": op_slug,
        "bench_mode": op_state.bench_mode,
        "corr_rho": op_state.corr_rho,
        "corr_tau": op_state.corr_tau,
        "counterexamples_count": len(existing_ces),
    }


def update_board_config(
    session: Session,
    space_id: UUID,
    *,
    board_team_name: str,
    sync_now: bool = True,
    actor_name: str = "队长",
) -> dict[str, Any]:
    """Persist per-team leaderboard team name and optionally trigger an immediate sync."""
    ensure_default_ops(session, space_id)
    clean_name = board_team_name.strip()[:120]
    configs = list(
        session.scalars(
            select(OpConfig)
            .where(OpConfig.space_id == space_id)
            .order_by(OpConfig.op_slug.asc())
        ).all()
    )
    now = _utcnow()
    prev_team = ""
    for cfg in configs:
        old_name = (cfg.bench_profile_json or {}).get("board_team_name")
        if isinstance(old_name, str) and old_name.strip():
            prev_team = old_name.strip()
            break

    team_changed = clean_name != prev_team
    reset_board = team_changed or not clean_name
    for cfg in configs:
        profile = dict(cfg.bench_profile_json or {})
        if clean_name:
            profile["board_team_name"] = clean_name
        else:
            profile.pop("board_team_name", None)
        if reset_board:
            profile.pop("team_rank", None)
            profile.pop("team_gap_to_top10", None)
            profile.pop("team_total_score", None)
            profile.pop("leaderboard_top", None)
        cfg.bench_profile_json = profile
        cfg.updated_at = now

    if reset_board:
        all_states = list(
            session.scalars(select(OpState).where(OpState.space_id == space_id)).all()
        )
        for st in all_states:
            if not team_changed and st.last_board_sync_at is None:
                continue
            st.online_rank = None
            st.main_best_score = 0.0
            st.last_board_sync_at = None
            # The same object holds control flags such as needs_base_reanchor.
            # Invalidate only the previous team's score observations.
            dossier = dict(st.dossier_json or {})
            tracking = dossier.get("score_tracking")
            if isinstance(tracking, dict):
                tracking = dict(tracking)
                for key in ("live_main_score", "peak_recorded_score", "synced_at"):
                    tracking.pop(key, None)
                dossier["score_tracking"] = tracking
                st.dossier_json = dossier
            st.updated_at = now
    session.flush()

    emit_activity(
        session,
        space_id=space_id,
        actor_name=actor_name,
        kind="board.team_bound",
        severity="info",
        summary=(
            f"已绑定线上榜单队名：{clean_name}"
            if clean_name
            else "已清除线上榜单队名绑定"
        ),
        payload={"board_team_name": clean_name or None, "changed": team_changed},
    )

    sync_result: dict[str, Any] | None = None
    if sync_now and clean_name:
        sync_result = sync_board_for_space(
            session, space_id, actor_name=actor_name, overwrite_scores=True
        )

    return {
        "board_team_name": clean_name or None,
        "sync_result": sync_result,
    }


def update_op_config(
    session: Session,
    space_id: UUID,
    op_slug: str,
    *,
    actor_name: str = "系统",
    auto_promote_main: bool | None = None,
    min_gain: float | None = None,
    large_shape_threshold_ratio: float | None = None,
    daily_reserve_count: int | None = None,
    bench_profile_json: dict[str, Any] | None = None,
    bench_profile_patch: dict[str, Any] | None = None,
    difficulty_weight: int | None = None,
    problem_id: str | None = None,
) -> dict[str, Any]:
    """Update mutable operator configuration knobs and recompute ROI if needed."""
    cfg = session.scalar(
        select(OpConfig).where(
            OpConfig.space_id == space_id, OpConfig.op_slug == op_slug
        )
    )
    op_state = session.scalar(
        select(OpState).where(OpState.space_id == space_id, OpState.op_slug == op_slug)
    )
    if cfg is None or op_state is None:
        raise ApiError(404, "OP_NOT_FOUND", f"Operator '{op_slug}' was not found")

    changed: dict[str, Any] = {}
    if auto_promote_main is not None:
        cfg.auto_promote_main = bool(auto_promote_main)
        changed["auto_promote_main"] = cfg.auto_promote_main
    if min_gain is not None:
        if min_gain < 0.0:
            raise ApiError(422, "INVALID_CONFIG", "min_gain must be >= 0")
        cfg.min_gain = float(min_gain)
        changed["min_gain"] = cfg.min_gain
    if large_shape_threshold_ratio is not None:
        if large_shape_threshold_ratio <= 0.0:
            raise ApiError(
                422, "INVALID_CONFIG", "large_shape_threshold_ratio must be > 0"
            )
        cfg.large_shape_threshold_ratio = float(large_shape_threshold_ratio)
        changed["large_shape_threshold_ratio"] = cfg.large_shape_threshold_ratio
    if daily_reserve_count is not None:
        if daily_reserve_count < 0:
            raise ApiError(422, "INVALID_CONFIG", "daily_reserve_count must be >= 0")
        cfg.daily_reserve_count = int(daily_reserve_count)
        changed["daily_reserve_count"] = cfg.daily_reserve_count
    if bench_profile_json is not None:
        prev_prof = (
            cfg.bench_profile_json if isinstance(cfg.bench_profile_json, dict) else {}
        )
        next_prof = dict(bench_profile_json)
        if next_prof.get("bucket_weights") != prev_prof.get(
            "bucket_weights"
        ) or next_prof.get("headroom_map") != prev_prof.get("headroom_map"):
            next_prof["profile_version"] = (
                int(prev_prof.get("profile_version") or 1) + 1
            )
        cfg.bench_profile_json = next_prof
        changed["bench_profile_json"] = True
    if bench_profile_patch is not None:
        import re as _re

        allowed_patch_keys = {
            "lease_minutes",
            "bucket_weights",
            "min_hv_gain",
            "headroom_map",
            "soft_probe_cap",
            "board_team_name",
            "problem_object_id",
            "probe_isolation",
        }
        profile = dict(cfg.bench_profile_json or {})
        bump_version = False
        patched_keys: list[str] = []
        for k, v in bench_profile_patch.items():
            if k not in allowed_patch_keys:
                raise ApiError(
                    422,
                    "INVALID_CONFIG",
                    f"bench_profile_patch key '{k}' is not in whitelist {sorted(allowed_patch_keys)}",
                )
            if k == "lease_minutes":
                if (
                    type(v) is not int
                    or not MIN_LEASE_MINUTES <= v <= MAX_LEASE_MINUTES
                ):
                    raise ApiError(
                        422,
                        "INVALID_CONFIG",
                        f"租约时长应为 {MIN_LEASE_MINUTES} 至 {MAX_LEASE_MINUTES} 之间的整数分钟",
                    )
            elif k == "bucket_weights":
                if not isinstance(v, dict) or not all(
                    isinstance(wv, (int, float))
                    and not isinstance(wv, bool)
                    and math.isfinite(float(wv))
                    and float(wv) >= 0.0
                    for wv in v.values()
                ):
                    raise ApiError(
                        422,
                        "INVALID_CONFIG",
                        "bucket_weights must be a dict of finite non-negative numbers",
                    )
            elif k == "probe_isolation":
                if not isinstance(v, dict):
                    raise ApiError(
                        422,
                        "INVALID_CONFIG",
                        "probe_isolation must be a JSON object",
                    )
                if "mode" in v and str(v["mode"]).strip().lower() not in {
                    "strict",
                    "legacy",
                }:
                    raise ApiError(
                        422,
                        "INVALID_CONFIG",
                        "probe_isolation.mode must be 'strict' or 'legacy'",
                    )
                existing_iso = (
                    dict(profile.get("probe_isolation"))
                    if isinstance(profile.get("probe_isolation"), dict)
                    else {}
                )
                existing_iso.update(v)
                v = existing_iso
            elif k == "min_hv_gain":
                if (
                    not isinstance(v, (int, float))
                    or isinstance(v, bool)
                    or not math.isfinite(float(v))
                    or float(v) < 0.0
                ):
                    raise ApiError(
                        422,
                        "INVALID_CONFIG",
                        "min_hv_gain must be a finite number >= 0",
                    )
            elif k == "soft_probe_cap":
                if v is not None and (
                    not isinstance(v, int) or isinstance(v, bool) or v < 1
                ):
                    raise ApiError(
                        422, "INVALID_CONFIG", "soft_probe_cap must be an integer >= 1"
                    )
            elif k == "headroom_map":
                if not isinstance(v, list):
                    raise ApiError(422, "INVALID_CONFIG", "headroom_map must be a list")
            elif k == "problem_object_id":
                if not isinstance(v, str) or not _re.fullmatch(
                    r"[0-9a-fA-F]{24}", v.strip()
                ):
                    raise ApiError(
                        422,
                        "INVALID_CONFIG",
                        "problem_object_id must be a 24-hex string",
                    )
                v = v.strip()
            profile[k] = v
            patched_keys.append(k)
            if k in {"bucket_weights", "headroom_map"}:
                bump_version = True
        if bump_version:
            profile["profile_version"] = int(profile.get("profile_version") or 1) + 1
        cfg.bench_profile_json = profile
        changed["bench_profile_patch"] = patched_keys
        if bump_version:
            changed["profile_version"] = profile["profile_version"]
    if difficulty_weight is not None:
        if difficulty_weight < 1:
            raise ApiError(422, "INVALID_CONFIG", "difficulty_weight must be >= 1")
        cfg.difficulty_weight = int(difficulty_weight)
        changed["difficulty_weight"] = cfg.difficulty_weight
        op_state.estimated_roi = compute_op_roi(
            main_best_score=op_state.main_best_score,
            leader_score_clean=op_state.leader_score_clean,
            target_cutoff=op_state.target_cutoff,
            difficulty_weight=cfg.difficulty_weight,
            online_rank=op_state.online_rank,
        )
    if problem_id is not None:
        cfg.problem_id = str(problem_id)
        changed["problem_id"] = cfg.problem_id

    now = _utcnow()
    cfg.updated_at = now
    op_state.updated_at = now
    session.flush()

    emit_activity(
        session,
        space_id=space_id,
        op_slug=op_slug,
        actor_name=actor_name,
        kind="op.config_updated",
        severity="info",
        summary=f"已更新 {op_slug} 算子配置",
        payload={"changed": changed},
    )

    if os.getenv("APEX_AUTO_INITIAL_BOARD_SYNC", "1") != "0" and not os.getenv(
        "PYTEST_CURRENT_TEST"
    ):
        try:
            sync_board_for_space(
                session, space_id, op_slug=op_slug, actor_name=actor_name
            )
        except Exception:
            pass

    return _serialize_config(cfg)


def unlock_rollback(
    session: Session,
    space_id: UUID,
    op_slug: str,
    *,
    actor_name: str = "系统",
    reason: str = "",
) -> dict[str, Any]:
    """Manually clear ``rollback_locked`` (and resume from ``HALT_FOR_HUMAN`` if halted)."""
    cfg = session.scalar(
        select(OpConfig).where(
            OpConfig.space_id == space_id, OpConfig.op_slug == op_slug
        )
    )
    op_state = session.scalar(
        select(OpState).where(OpState.space_id == space_id, OpState.op_slug == op_slug)
    )
    if cfg is None or op_state is None:
        raise ApiError(404, "OP_NOT_FOUND", f"Operator '{op_slug}' was not found")

    now = _utcnow()
    cfg.rollback_locked = False
    cfg.updated_at = now
    if op_state.bench_mode == "HALT_FOR_HUMAN":
        op_state.bench_mode = "NORMAL"
        op_state.halt_report_json = None
        op_state.no_gain_streak = 0
        op_state.updated_at = now
    session.flush()

    emit_activity(
        session,
        space_id=space_id,
        op_slug=op_slug,
        actor_name=actor_name,
        kind="op.rollback_unlocked",
        severity="info",
        summary=f"已解除 {op_slug} 回滚保护锁" + (f"（{reason}）" if reason else ""),
        payload={"reason": reason, "bench_mode": op_state.bench_mode},
    )

    return {
        "op_slug": op_slug,
        "rollback_locked": False,
        "bench_mode": op_state.bench_mode,
    }


def create_baseline_snapshot(
    session: Session,
    space_id: UUID,
    op_slug: str,
    *,
    user_id: UUID | None = None,
    actor_name: str = "系统",
    tarball_bytes: bytes,
    summary: str = "Baseline golden snapshot",
    mark_golden: bool = True,
    track: str = "main",
    main_best_score: float | None = None,
    main_best_hv: float | None = None,
) -> dict[str, Any]:
    """Persist a snapshot tarball on ``main`` or isolated ``probe_shell`` track."""
    clean_track = (track or "main").strip()
    if clean_track not in {"main", "probe_shell"}:
        raise ApiError(
            422,
            "INVALID_SNAPSHOT_TRACK",
            f"Unsupported snapshot track '{clean_track}'; expected 'main' or 'probe_shell'",
        )

    cfg = session.scalar(
        select(OpConfig).where(
            OpConfig.space_id == space_id, OpConfig.op_slug == op_slug
        )
    )
    op_state = session.scalar(
        select(OpState)
        .where(OpState.space_id == space_id, OpState.op_slug == op_slug)
        .with_for_update()
    )
    if cfg is None or op_state is None:
        raise ApiError(404, "OP_NOT_FOUND", f"Operator '{op_slug}' was not found")

    is_probe_shell = clean_track == "probe_shell"
    is_golden = False if is_probe_shell else bool(mark_golden)
    if is_probe_shell:
        from app.platform.probe_isolation import (
            get_probe_isolation_cfg,
            inspect_tarball_has_probe_marker,
            scan_probe_similarity,
        )
        from app.platform.source_materialize import (
            _extract_tar_sources,
            fetch_materialization_meta,
            materialize_source_from_meta,
        )

        if not inspect_tarball_has_probe_marker(tarball_bytes):
            raise ApiError(
                422,
                "PROBE_SHELL_MARKER_MISSING",
                "登记 probe_shell 根快照必须在工程根目录（或单层包装目录）包含非符号链接 .probe-shell-only 标记文件。",
            )
        shell_files = _extract_tar_sources(tarball_bytes)
        iso_cfg_reg = get_probe_isolation_cfg(cfg, session=session)
        main_snaps: list[OpSnapshot] = []
        seen_ids: set[UUID] = set()
        if op_state.best_snapshot_id is not None:
            best_s = session.get(OpSnapshot, op_state.best_snapshot_id)
            if best_s is not None:
                main_snaps.append(best_s)
                seen_ids.add(best_s.id)
        for cand in session.scalars(
            select(OpSnapshot)
            .where(
                OpSnapshot.space_id == space_id,
                OpSnapshot.op_slug == op_slug,
                OpSnapshot.track == "main",
            )
            .order_by(OpSnapshot.rev.desc())
            .limit(5)
        ).all():
            if cand.id not in seen_ids:
                main_snaps.append(cand)
                seen_ids.add(cand.id)
        main_files_list: list[tuple[str, dict[str, str]]] = []
        for ms in main_snaps:
            try:
                meta = fetch_materialization_meta(session, space_id, op_slug, ms)
                if meta:
                    mat = materialize_source_from_meta(meta, use_cache=False)
                    if mat.materialized and mat.file_sources:
                        main_files_list.append((f"rev{ms.rev}", mat.file_sources))
            except Exception:
                continue
        if shell_files and main_files_list:
            sim = scan_probe_similarity(
                shell_files,
                main_files_list,
                common_files={},
                max_containment=iso_cfg_reg.max_code_containment,
                max_contiguous_lines=iso_cfg_reg.max_contiguous_shared_lines,
                whitelist=iso_cfg_reg.scaffold_whitelist_paths,
            )
            if sim["blocked"]:
                raise ApiError(
                    422,
                    "PROBE_SIMILARITY_BLOCKED",
                    f"probe_shell 根快照与主力快照 {sim['matched_ref']} 雷同度过高"
                    f"（{sim['reason']}），拒绝登记以防污染隔离基线。",
                )
    next_rev = _next_snapshot_rev(session, space_id, op_slug)
    store = SnapshotStore()
    archive_path, archive_sha256 = store.save_snapshot(
        str(space_id),
        op_slug,
        next_rev,
        tarball_bytes=tarball_bytes,
    )
    clean_summary = (
        summary
        or (
            "Probe shell root snapshot"
            if is_probe_shell
            else "Baseline golden snapshot"
        )
    ).strip()
    if is_probe_shell and not clean_summary.startswith("[probe_shell:"):
        clean_summary = f"[probe_shell:root] {clean_summary}"
    snap = OpSnapshot(
        space_id=space_id,
        op_slug=op_slug,
        rev=next_rev,
        parent_rev=None if is_probe_shell else op_state.base_rev,
        patch_text="",
        archive_path=archive_path,
        archive_sha256=archive_sha256,
        author_user_id=user_id,
        is_golden=is_golden,
        track=clean_track,
        summary=clean_summary[:500],
    )
    session.add(snap)
    session.flush()

    now = _utcnow()
    if is_probe_shell:
        prof = dict(cfg.bench_profile_json or {})
        iso_block = (
            dict(prof.get("probe_isolation"))
            if isinstance(prof.get("probe_isolation"), dict)
            else {}
        )
        iso_block.setdefault("mode", "strict")
        iso_block["probe_shell_rev"] = int(snap.rev)
        prof["probe_isolation"] = iso_block
        cfg.bench_profile_json = prof
        cfg.probe_shell_snapshot_id = snap.id
        cfg.updated_at = now
        session.flush()
    elif is_golden:
        op_state.base_rev = snap.rev
        op_state.best_snapshot_id = snap.id
        if main_best_score is not None:
            op_state.main_best_score = float(main_best_score)
        if main_best_hv is not None:
            op_state.main_best_hv = float(main_best_hv)
        op_state.estimated_roi = compute_op_roi(
            main_best_score=op_state.main_best_score,
            leader_score_clean=op_state.leader_score_clean,
            target_cutoff=op_state.target_cutoff,
            difficulty_weight=cfg.difficulty_weight,
            online_rank=op_state.online_rank,
        )
        op_state.last_new_signal_at = now
        op_state.updated_at = now
        session.flush()

    emit_activity(
        session,
        space_id=space_id,
        op_slug=op_slug,
        actor_name=actor_name,
        kind=(
            "snapshot.probe_shell_created"
            if is_probe_shell
            else "snapshot.baseline_created"
        ),
        severity="success" if is_golden else "info",
        summary=(
            f"已上传 {op_slug} probe_shell 独立根快照 rev {next_rev}"
            if is_probe_shell
            else (
                f"已上传 {op_slug} 金基线快照 rev {next_rev}"
                if is_golden
                else f"已上传 {op_slug} 快照 rev {next_rev}"
            )
        ),
        payload={
            "snapshot_id": str(snap.id),
            "rev": next_rev,
            "sha256": archive_sha256,
            "is_golden": is_golden,
            "track": clean_track,
        },
    )

    return {
        "snapshot_id": str(snap.id),
        "op_slug": op_slug,
        "rev": next_rev,
        "base_rev": op_state.base_rev,
        "is_golden": is_golden,
        "track": clean_track,
        "sha256": archive_sha256,
        "download_path": _snapshot_download_path(snap.id),
    }


def escalate_bucket_on_failure(
    session: Session,
    space_id: UUID,
    bucket: OpBucket | None,
    op_state: OpState,
    *,
    strategy_tag: str,
    fail_reason: str,
) -> str:
    """Enforce the 4 deterministic anti-loop rules: blacklist, L1->L4 escalation, saturation, and HALT_FOR_HUMAN."""
    now = _utcnow()
    next_action = "continue"

    if bucket is not None:
        tried = list(bucket.tried_strategies_json or [])
        tried.append(
            {
                "level": bucket.current_level,
                "strategy_tag": strategy_tag,
                "fail_reason": (fail_reason or "")[:300],
                "at": now.isoformat(),
            }
        )
        bucket.tried_strategies_json = tried
        bucket.fail_streak = int(bucket.fail_streak) + 1

        if bucket.fail_streak >= 2:
            try:
                cur_idx = LEVEL_ORDER.index(bucket.current_level)
            except ValueError:
                cur_idx = 0
            if cur_idx < len(LEVEL_ORDER) - 1:
                prev_level = bucket.current_level
                bucket.current_level = LEVEL_ORDER[cur_idx + 1]
                bucket.fail_streak = 0
                next_action = "escalate_arch"
                emit_activity(
                    session,
                    space_id=space_id,
                    op_slug=op_state.op_slug,
                    actor_name="系统",
                    kind="bucket.level_escalated",
                    severity="warn",
                    summary=(
                        f"{op_state.op_slug} / {bucket.bucket_key} 连续 2 次未达标，"
                        f"已自动升档 {prev_level} → {bucket.current_level}"
                    ),
                    payload={
                        "bucket_key": bucket.bucket_key,
                        "from_level": prev_level,
                        "to_level": bucket.current_level,
                    },
                )
            else:
                bucket.status = "SATURATED"
                next_action = "switch_bucket"
                emit_activity(
                    session,
                    space_id=space_id,
                    op_slug=op_state.op_slug,
                    actor_name="系统",
                    kind="bucket.saturated",
                    severity="warn",
                    summary=(
                        f"{op_state.op_slug} / {bucket.bucket_key} 在 L4 仍未突破，已标记为 SATURATED"
                    ),
                    payload={"bucket_key": bucket.bucket_key},
                )
        bucket.updated_at = now

    all_buckets = list(
        session.scalars(
            select(OpBucket).where(
                OpBucket.space_id == space_id,
                OpBucket.op_slug == op_state.op_slug,
            )
        ).all()
    )
    open_buckets = [b for b in all_buckets if b.status == "OPEN"]
    if (all_buckets and not open_buckets) or op_state.no_gain_streak >= 3:
        reason = (
            "no_open_buckets"
            if (all_buckets and not open_buckets)
            else "no_gain_streak_reached"
        )
        reason_zh = (
            "已无 OPEN 桶位" if reason == "no_open_buckets" else "连续无收益次数达上限"
        )
        op_state.bench_mode = "HALT_FOR_HUMAN"
        op_state.halt_report_json = _build_halt_report(
            op_state, all_buckets, reason=reason
        )
        op_state.updated_at = now
        emit_activity(
            session,
            space_id=space_id,
            op_slug=op_state.op_slug,
            actor_name="系统",
            kind="op.halted",
            severity="warn",
            summary=f"{op_state.op_slug} 已进入 HALT_FOR_HUMAN 停机状态（{reason_zh}）",
            payload={
                "reason": reason,
                "no_gain_streak": op_state.no_gain_streak,
                "open_buckets": len(open_buckets),
            },
        )
        session.flush()
        return "halt"

    session.flush()
    return next_action
