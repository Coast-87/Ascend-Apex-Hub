"""NPU node pool management, per-card serialized EvalJob scheduling, and gate enforcement (0-LLM)."""

from __future__ import annotations

import math
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import case, or_, select, text
from sqlalchemy.orm import Session

from app.errors import ApiError
from app.platform import material_policy as policy
from app.platform.events import emit_activity
from app.platform.models import (
    EvalJob,
    ExperimentRun,
    NpuNode,
    OpBucket,
    OpConfig,
    OpSnapshot,
    OpState,
)
from app.platform.ranking import should_seal_large_bucket

VALID_NODE_MODES = frozenset({"local", "ssh", "auto", "runner"})
VALID_NODE_VISIBILITY = frozenset({"team_shared", "personal_only"})
VALID_NODE_STATUS = frozenset({"online", "busy", "offline"})
VALID_REPORT_STATUS = frozenset({"passed", "failed", "canceled"})
NODE_HEARTBEAT_TIMEOUT_SECONDS = 90

MAX_MAIN_BUCKET_REGRESSION_PCT = 1.5
MAX_HIGH_WEIGHT_BUCKET_REGRESSION_PCT = 3.0
MIN_LOCAL_SPEEDUP_PROXY = 1.01
MIN_RELAXED_PROXY = 0.98
MAX_INFRA_RETRIES = 2


def _strict_bool(value: Any) -> bool | None:
    """Parse a gate value without treating missing or truthy strings as a pass."""
    return value if isinstance(value, bool) else None


def _is_parse_failure(status: str, step: str, metrics: dict[str, Any]) -> bool:
    """Identify output-parse errors that must not pollute no_gain_streak (P2-1)."""
    failure_class = (
        str(metrics.get("failure_class") or metrics.get("error_class") or "")
        .strip()
        .lower()
    )
    if failure_class in {"parse", "parse_error", "output_parse"}:
        return True
    if step.strip().lower() in {"parse_error", "output_parse_error"}:
        return True
    return False


def _clear_resolved_harness_alerts(op_state: OpState | None, now: datetime) -> None:
    """Auto-clear stale missing_bench_harness alerts after a successful measurement (P2-1)."""
    if op_state is None:
        return
    dossier = op_state.dossier_json if isinstance(op_state.dossier_json, dict) else {}
    raw_alerts = dossier.get("infra_alerts")
    if not isinstance(raw_alerts, list) or not raw_alerts:
        return
    changed = False
    updated: list[Any] = []
    for item in raw_alerts:
        if isinstance(item, dict):
            code = str(item.get("code") or item.get("kind") or "").lower()
            if code in {
                "missing_bench_harness",
                "bench_harness_unavailable",
                "no_executable_npu_measurement",
            } and not item.get("resolved_at"):
                item = {**item, "resolved_at": now.isoformat(), "status": "resolved"}
                changed = True
        updated.append(item)
    if changed:
        op_state.dossier_json = {**dossier, "infra_alerts": updated}


def _check_relaxed_lane_eligible(
    session: Session,
    space_id: UUID,
    run: ExperimentRun,
    bucket: OpBucket | None,
) -> tuple[bool, bool, str]:
    """Return ``(relaxed_allowed, verified_fast_lane, reason)`` per P0-1 / C1 / Advantage 4."""
    from app.platform.models import ProbeRecord

    pmu = run.pmu_summary_json if isinstance(run.pmu_summary_json, dict) else {}
    link = pmu.get("_probe_link") if isinstance(pmu.get("_probe_link"), dict) else {}
    pid_raw = link.get("probe_id")
    if pid_raw:
        try:
            pid = UUID(str(pid_raw))
            probe = session.scalar(
                select(ProbeRecord).where(
                    ProbeRecord.space_id == space_id,
                    ProbeRecord.id == pid,
                    ProbeRecord.op_slug == run.op_slug,
                )
            )
        except ValueError:
            probe = None
        if (
            probe is not None
            and probe.status == "completed"
            and not probe.is_noise_only
        ):
            p_meta = (
                probe.raw_metrics_json
                if isinstance(probe.raw_metrics_json, dict)
                else {}
            )
            snap = session.get(OpSnapshot, run.snapshot_id) if run.snapshot_id else None
            p_sha = str(p_meta.get("snapshot_sha256") or "").strip()
            sha_ok = bool(
                snap and p_sha and p_sha == (snap.archive_sha256 or "").strip()
            )
            pass_count = int(p_meta.get("pass_count") or 0)
            if sha_ok:
                return True, pass_count >= 2, "verified_probe_sha256_match"
    if bucket is not None and bucket.current_level in ("L3", "L4"):
        return True, False, f"bucket_level_{bucket.current_level}"
    return False, False, ""


def _evaluate_dual_floor(
    metrics_data: dict[str, Any],
    op_cfg: OpConfig | None,
) -> list[str]:
    """C1 dual floor check: fail closed if telemetry missing; no high-weight bucket >3% reg; large shape >= TBE 95%."""
    failures: list[str] = []
    bucket_deltas = metrics_data.get("bucket_deltas")
    large_ratio = metrics_data.get("large_shape_tbe_ratio")
    has_bucket_deltas = isinstance(bucket_deltas, dict) and bool(bucket_deltas)
    has_large_ratio = (
        isinstance(large_ratio, (int, float))
        and not isinstance(large_ratio, bool)
        and math.isfinite(float(large_ratio))
    )
    if not has_bucket_deltas:
        failures.append("missing_dual_floor_telemetry:bucket_deltas")
    if not has_large_ratio:
        failures.append("missing_dual_floor_telemetry:large_shape_tbe_ratio")
    if not has_bucket_deltas and not has_large_ratio:
        return failures
    if has_bucket_deltas:
        for bkey, info in bucket_deltas.items():
            if not isinstance(info, dict):
                continue
            raw_w = info.get("weight")
            weight = (
                float(raw_w)
                if isinstance(raw_w, (int, float))
                and not isinstance(raw_w, bool)
                and math.isfinite(float(raw_w))
                else None
            )
            reg_pct = info.get("regression_pct")
            if (
                (weight is None or weight >= 0.2)
                and isinstance(reg_pct, (int, float))
                and not isinstance(reg_pct, bool)
                and math.isfinite(float(reg_pct))
                and float(reg_pct) > MAX_HIGH_WEIGHT_BUCKET_REGRESSION_PCT
            ):
                failures.append(
                    f"high_weight_bucket_regression:{bkey}={float(reg_pct):.2f}%>{MAX_HIGH_WEIGHT_BUCKET_REGRESSION_PCT:.1f}%"
                )
    min_large_ratio = (
        float(op_cfg.large_shape_threshold_ratio)
        if op_cfg is not None and op_cfg.large_shape_threshold_ratio
        else 0.95
    )
    if has_large_ratio and float(large_ratio) < min_large_ratio:
        failures.append(
            f"large_shape_below_tbe_floor:{float(large_ratio):.3f}<{min_large_ratio:.2f}"
        )
    return failures


def _measured_speedup(metrics: dict[str, Any]) -> float | None:
    """Require finite positive baseline and candidate measurements for a real pass."""
    for baseline_key, candidate_key in (
        ("baseline_latency_us", "latency_us"),
        ("baseline_time_us", "candidate_time_us"),
    ):
        baseline = metrics.get(baseline_key)
        candidate = metrics.get(candidate_key)
        if (
            isinstance(baseline, (int, float))
            and not isinstance(baseline, bool)
            and math.isfinite(float(baseline))
            and float(baseline) > 0
            and isinstance(candidate, (int, float))
            and not isinstance(candidate, bool)
            and math.isfinite(float(candidate))
            and float(candidate) > 0
        ):
            speedup = float(baseline) / float(candidate)
            return round(speedup, 4) if math.isfinite(speedup) else None
    return None


def _is_infrastructure_failure(status: str, step: str, metrics: dict[str, Any]) -> bool:
    """Identify failures that say nothing about the candidate strategy."""
    if status == "canceled":
        return True
    failure_class = (
        str(metrics.get("failure_class") or metrics.get("error_class") or "")
        .strip()
        .lower()
    )
    if failure_class in {"infrastructure", "infra", "node", "transient"}:
        return True
    if step.strip().lower() in {
        "edge_exception",
        "infra_error",
        "node_offline",
        "card_busy_local_lock",
        "dispatch_timeout",
        "dependency_missing",
        "cancelled",
        "canceled",
    }:
        return True
    error_text = str(metrics.get("error") or "").lower()
    return any(
        marker in error_text
        for marker in (
            "npu-smi",
            "connection",
            "timeout",
            "lock",
            "offline",
            "dependency",
        )
    )


def _attempt_matches(
    job: EvalJob,
    *,
    attempt_id: str | None,
    dispatch_attempt: int | None,
) -> bool:
    """Accept legacy first-dispatch reports, but require both generation fields after re-dispatch."""
    current_attempt = int(job.dispatch_attempt or 0)
    if current_attempt > 1 and (not attempt_id or dispatch_attempt is None):
        return False
    if attempt_id is not None and str(attempt_id) != str(job.dispatch_token or ""):
        return False
    if dispatch_attempt is not None:
        if type(dispatch_attempt) is not int or dispatch_attempt != current_attempt:
            return False
    return True


def _has_valid_ab_measurements(metrics: dict[str, Any], min_rounds: int = 1) -> bool:
    a_times = metrics.get("a_times_us")
    b_times = metrics.get("b_times_us")
    if not isinstance(a_times, list) or not isinstance(b_times, list):
        return False
    if len(a_times) < min_rounds or len(a_times) != len(b_times):
        return False
    return all(
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
        and float(value) > 0
        for value in [*a_times, *b_times]
    )


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _record_rule_feedback(
    session: Session,
    space_id: UUID,
    *,
    rule_ids: list[str],
    succeeded: bool,
    is_counterexample: bool = False,
) -> None:
    if not rule_ids:
        return
    try:
        from app.platform import skill_engine
    except ImportError:
        return
    skill_engine.record_rule_feedback(
        session,
        space_id,
        rule_ids,
        succeeded=succeeded,
        is_counterexample=is_counterexample,
    )


def _card_key(node: NpuNode) -> str:
    """Canonical physical card identity (host + device_id) to block multi-alias crowding."""
    info = node.soc_info_json or {}
    raw_host = (
        info.get("card_host")
        or info.get("ssh_host")
        or info.get("hostname")
        or node.name
        or str(node.id)
    )
    host = str(raw_host).strip().lower() or str(node.id)
    return f"{host}:dev{int(node.device_id)}"


def _is_node_paused(node: NpuNode) -> bool:
    return bool((node.soc_info_json or {}).get("paused"))


def _evaluate_external_occupancy(node: NpuNode) -> dict[str, Any]:
    """Detect non-Hub workloads occupying this NPU/container so UI reflects it and scheduler yields."""
    empty = {
        "busy": False,
        "summary": None,
        "reasons": [],
        "npu_procs": 0,
        "ext_procs": 0,
        "proc_names": [],
    }
    if node.status == "offline" or node.current_job_id is not None:
        return empty
    info = node.soc_info_json or {}
    raw = info.get("health") if isinstance(info.get("health"), dict) else {}
    if not raw:
        return empty

    try:
        npu_procs = max(0, int(raw.get("npu_procs") or 0))
    except (TypeError, ValueError):
        npu_procs = 0
    try:
        ext_procs = max(0, int(raw.get("ext_procs") or 0))
    except (TypeError, ValueError):
        ext_procs = 0
    aicore_raw = raw.get("aicore_pct")
    aicore_pct = float(aicore_raw) if isinstance(aicore_raw, (int, float)) else 0.0

    proc_names: list[str] = []
    for key in ("npu_proc_names", "ext_proc_names"):
        vals = raw.get(key)
        if isinstance(vals, list):
            for v in vals:
                s = str(v or "").strip()
                if s and s not in proc_names and len(proc_names) < 5:
                    proc_names.append(s)

    reasons: list[str] = []
    if npu_procs > 0:
        reasons.append(f"NPU 进程 {npu_procs} 个")
    if aicore_pct >= 5.0:
        reasons.append(f"AICore {aicore_pct:.0f}%")
    if ext_procs > 0:
        reasons.append(f"容器任务 {ext_procs} 个")

    if not reasons:
        return empty

    name_hint = f" ({', '.join(proc_names[:3])})" if proc_names else ""
    summary = f"外部占用 · {' · '.join(reasons)}{name_hint}"
    return {
        "busy": True,
        "summary": summary,
        "reasons": reasons,
        "npu_procs": npu_procs,
        "ext_procs": ext_procs,
        "proc_names": proc_names,
    }


def _parse_iso_dt(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (ValueError, TypeError):
        return None


def _merge_soc_info(
    existing: dict[str, Any] | None, incoming: dict[str, Any]
) -> dict[str, Any]:
    """Merge incoming telemetry while preserving server-managed control flags."""
    prev = dict(existing or {})
    merged = dict(incoming)
    if prev.get("paused"):
        merged["paused"] = True
    req_at = prev.get("cleanup_requested_at")
    if req_at:
        last_clean = merged.get("last_cleanup")
        cleaned_dt = (
            _parse_iso_dt(last_clean.get("cleaned_at"))
            if isinstance(last_clean, dict)
            else None
        )
        req_dt = _parse_iso_dt(req_at)
        if cleaned_dt is None or (req_dt is not None and cleaned_dt < req_dt):
            merged["cleanup_requested_at"] = str(req_at)
    return merged


def _evaluate_node_health(node: NpuNode) -> dict[str, Any]:
    """Derive structured health score, status, reasons, and dispatch guardrail."""
    info = node.soc_info_json or {}
    raw = info.get("health") if isinstance(info.get("health"), dict) else {}
    last_clean = (
        info.get("last_cleanup") if isinstance(info.get("last_cleanup"), dict) else None
    )
    req_dt = _parse_iso_dt(info.get("cleanup_requested_at"))
    cleaned_dt = _parse_iso_dt(last_clean.get("cleaned_at")) if last_clean else None
    cleanup_pending = bool(
        req_dt is not None and (cleaned_dt is None or cleaned_dt < req_dt)
    )

    if node.status == "offline" or not raw:
        return {
            "level": "unknown",
            "score": None,
            "reasons": [],
            "auto_blocked": False,
            "cleanup_pending": cleanup_pending,
            "last_cleanup": last_clean,
            **dict(raw),
        }

    score = 100
    level = "healthy"
    reasons: list[str] = []
    auto_blocked = False

    def _raise_level(target: str) -> None:
        nonlocal level
        order = {"healthy": 0, "warn": 1, "critical": 2}
        if order.get(target, 0) > order.get(level, 0):
            level = target

    card_health = str(raw.get("card_health") or "").strip().upper()
    if card_health and card_health != "OK":
        score -= 50
        _raise_level("critical")
        reasons.append(f"芯片状态异常 ({card_health})")

    hbm_pct = raw.get("hbm_pct")
    if isinstance(hbm_pct, (int, float)):
        if hbm_pct >= 95:
            score -= 35
            _raise_level("critical")
            reasons.append(f"显存爆满 ({hbm_pct:.0f}%)")
        elif hbm_pct >= 85:
            score -= 15
            _raise_level("warn")
            reasons.append(f"显存偏高 ({hbm_pct:.0f}%)")

    ram_pct = raw.get("ram_pct")
    if isinstance(ram_pct, (int, float)):
        if ram_pct >= 95:
            score -= 30
            _raise_level("critical")
            reasons.append(f"运存爆满 ({ram_pct:.0f}%)")
        elif ram_pct >= 85:
            score -= 12
            _raise_level("warn")
            reasons.append(f"运存偏高 ({ram_pct:.0f}%)")

    disk_pct = raw.get("disk_pct")
    disk_avail_gb = raw.get("disk_avail_gb")
    if (isinstance(disk_pct, (int, float)) and disk_pct >= 95) or (
        isinstance(disk_avail_gb, (int, float)) and disk_avail_gb < 5.0
    ):
        score -= 40
        _raise_level("critical")
        avail_txt = (
            f"剩 {disk_avail_gb:.1f}G"
            if isinstance(disk_avail_gb, (int, float))
            else ""
        )
        reasons.append(f"存储告急 ({disk_pct or 0:.0f}% {avail_txt})".strip())
    elif isinstance(disk_pct, (int, float)) and disk_pct >= 85:
        score -= 18
        _raise_level("warn")
        avail_txt = (
            f"剩 {disk_avail_gb:.1f}G"
            if isinstance(disk_avail_gb, (int, float))
            else ""
        )
        reasons.append(f"存储偏高 ({disk_pct:.0f}% {avail_txt})".strip())

    temp_c = raw.get("temp_c")
    if isinstance(temp_c, (int, float)):
        if temp_c >= 92:
            score -= 25
            _raise_level("critical")
            reasons.append(f"温度过高 ({temp_c:.0f}°C)")
        elif temp_c >= 82:
            score -= 10
            _raise_level("warn")
            reasons.append(f"温度偏高 ({temp_c:.0f}°C)")

    garbage_mb = raw.get("garbage_mb")
    if isinstance(garbage_mb, (int, float)) and garbage_mb >= 512:
        score -= 10
        _raise_level("warn")
        reasons.append(f"临时垃圾偏多 ({garbage_mb:.0f} MB)")

    return {
        "level": level,
        "score": max(0, min(100, int(score))),
        "reasons": reasons,
        "auto_blocked": auto_blocked,
        "cleanup_pending": cleanup_pending,
        "last_cleanup": last_clean,
        **dict(raw),
    }


def _serialize_node(
    node: NpuNode,
    *,
    current_job_summary: str | None = None,
    running_seconds: int | None = None,
) -> dict[str, Any]:
    health = _evaluate_node_health(node)
    ext_occ = _evaluate_external_occupancy(node)
    return {
        "id": str(node.id),
        "space_id": str(node.space_id),
        "name": node.name,
        "mode": node.mode,
        "device_id": node.device_id,
        "card_key": _card_key(node),
        "paused": _is_node_paused(node),
        "external_busy": bool(ext_occ["busy"]),
        "external_busy_summary": ext_occ["summary"],
        "external_procs": int(ext_occ["npu_procs"] + ext_occ["ext_procs"]),
        "external_proc_names": list(ext_occ["proc_names"]),
        "health": health,
        "cleanup_requested": bool(health.get("cleanup_pending")),
        "soc_info": dict(node.soc_info_json or {}),
        "owner_user_id": str(node.owner_user_id) if node.owner_user_id else None,
        "visibility": node.visibility,
        "status": node.status,
        "current_job_id": str(node.current_job_id) if node.current_job_id else None,
        "current_job_summary": current_job_summary,
        "running_seconds": running_seconds,
        "last_heartbeat": node.last_heartbeat.isoformat()
        if node.last_heartbeat
        else None,
        "created_at": node.created_at.isoformat() if node.created_at else None,
    }


def register_npu_node(
    session: Session,
    space_id: UUID,
    *,
    name: str,
    mode: str = "local",
    device_id: int = 0,
    soc_info: dict[str, Any] | None = None,
    owner_user_id: UUID | None = None,
    visibility: str = "team_shared",
    actor_name: str = "算力调度",
    is_maintainer: bool = False,
) -> dict[str, Any]:
    """Register or re-register an NPU compute node in the workspace pool."""
    clean_name = (name or "").strip()[:80]
    if not clean_name:
        raise ApiError(422, "INVALID_NODE_NAME", "NPU node name must be non-empty")
    if mode not in VALID_NODE_MODES:
        raise ApiError(422, "INVALID_NODE_MODE", f"Unsupported node mode '{mode}'")
    if visibility not in VALID_NODE_VISIBILITY:
        raise ApiError(
            422, "INVALID_NODE_VISIBILITY", f"Unsupported visibility '{visibility}'"
        )

    now = _utcnow()
    node = session.scalar(
        select(NpuNode).where(
            NpuNode.space_id == space_id,
            NpuNode.name == clean_name,
        )
    )
    if node is None:
        node = NpuNode(
            space_id=space_id,
            name=clean_name,
            mode=mode,
            device_id=int(device_id),
            soc_info_json=dict(soc_info or {}),
            owner_user_id=owner_user_id,
            visibility=visibility,
            status="online",
            current_job_id=None,
            last_heartbeat=now,
        )
        session.add(node)
    else:
        if (
            not is_maintainer
            and node.owner_user_id is not None
            and owner_user_id is not None
            and node.owner_user_id != owner_user_id
        ):
            raise ApiError(
                403,
                "NODE_OWNED_BY_OTHER",
                f"节点名 '{clean_name}' 已由其他成员持有，请更换节点名或由队长操作",
            )
        node.mode = mode
        node.device_id = int(device_id)
        if soc_info is not None:
            node.soc_info_json = _merge_soc_info(node.soc_info_json, soc_info)
        if owner_user_id is not None and (node.owner_user_id is None or is_maintainer):
            node.owner_user_id = owner_user_id
        node.visibility = visibility
        if node.current_job_id is None:
            node.status = "online"
        node.last_heartbeat = now

    session.flush()
    emit_activity(
        session,
        space_id=space_id,
        actor_name=actor_name,
        kind="node.registered",
        severity="info",
        summary=f"NPU 节点 {clean_name} 已上线（{visibility}，{mode}，dev {device_id}）",
        payload={
            "node_id": str(node.id),
            "name": clean_name,
            "mode": mode,
            "device_id": int(device_id),
            "visibility": visibility,
        },
    )
    return _serialize_node(node)


def heartbeat_npu_node(
    session: Session,
    space_id: UUID,
    node_id: UUID,
    *,
    soc_info: dict[str, Any] | None = None,
    status: str | None = None,
) -> dict[str, Any]:
    """Refresh an NPU node heartbeat and optional telemetry."""
    node = session.scalar(
        select(NpuNode).where(NpuNode.space_id == space_id, NpuNode.id == node_id)
    )
    if node is None:
        raise ApiError(404, "NODE_NOT_FOUND", f"NPU node '{node_id}' was not found")

    node.last_heartbeat = _utcnow()
    if soc_info is not None:
        node.soc_info_json = _merge_soc_info(node.soc_info_json, soc_info)
    if status is not None:
        if status not in VALID_NODE_STATUS:
            raise ApiError(422, "INVALID_NODE_STATUS", f"Invalid status '{status}'")
        if node.current_job_id is None or status == "busy":
            node.status = status
    elif node.status == "offline":
        node.status = "busy" if node.current_job_id is not None else "online"

    session.flush()
    return _serialize_node(node)


def reap_offline_nodes(
    session: Session,
    space_id: UUID | None = None,
    timeout_seconds: int = NODE_HEARTBEAT_TIMEOUT_SECONDS,
) -> int:
    """Mark stale NPU nodes offline and requeue their running EvalJobs."""
    cutoff = _utcnow() - timedelta(seconds=max(1, int(timeout_seconds)))
    stmt = select(NpuNode).where(
        NpuNode.status != "offline",
        NpuNode.last_heartbeat < cutoff,
    )
    if space_id is not None:
        stmt = stmt.where(NpuNode.space_id == space_id)

    stale_nodes = list(session.scalars(stmt).all())
    if not stale_nodes:
        return 0

    for node in stale_nodes:
        node.status = "offline"
        job_stmt = select(EvalJob).where(
            EvalJob.space_id == node.space_id,
            EvalJob.status == "running",
            or_(
                EvalJob.node_id == node.id,
                EvalJob.id == node.current_job_id
                if node.current_job_id is not None
                else False,
            ),
        )
        running_jobs = list(session.scalars(job_stmt).all())
        requeued_ids: list[str] = []
        for job in running_jobs:
            job.status = "queued"
            job.node_id = None
            job.step = "requeued_after_node_offline"
            job.started_at = None
            requeued_ids.append(str(job.id))
        node.current_job_id = None
        session.flush()

        emit_activity(
            session,
            space_id=node.space_id,
            actor_name="算力调度",
            kind="node.offline",
            severity="warn",
            summary=(
                f"NPU 节点 {node.name} 心跳超时（>{timeout_seconds}s）已标记离线，"
                f"已自动重排 {len(requeued_ids)} 个运行中任务"
                if requeued_ids
                else f"NPU 节点 {node.name} 心跳超时（>{timeout_seconds}s）已标记离线"
            ),
            payload={
                "node_id": str(node.id),
                "node_name": node.name,
                "requeued_job_ids": requeued_ids,
            },
        )

    return len(stale_nodes)


def list_npu_nodes(
    session: Session, space_id: UUID, *, reap_stale: bool = True
) -> list[dict[str, Any]]:
    """List NPU nodes in ``space_id`` with live running job summaries."""
    if reap_stale:
        reap_offline_nodes(session, space_id)
    now = _utcnow()
    nodes = list(
        session.scalars(
            select(NpuNode)
            .where(NpuNode.space_id == space_id)
            .order_by(NpuNode.created_at.asc())
        ).all()
    )
    job_ids = [n.current_job_id for n in nodes if n.current_job_id is not None]
    jobs_by_id: dict[UUID, EvalJob] = {}
    runs_by_id: dict[UUID, ExperimentRun] = {}
    if job_ids:
        jobs = list(
            session.scalars(
                select(EvalJob).where(
                    EvalJob.space_id == space_id, EvalJob.id.in_(job_ids)
                )
            ).all()
        )
        jobs_by_id = {j.id: j for j in jobs}
        run_ids = [j.run_id for j in jobs if j.run_id is not None]
        if run_ids:
            runs_by_id = {
                r.id: r
                for r in session.scalars(
                    select(ExperimentRun).where(
                        ExperimentRun.space_id == space_id,
                        ExperimentRun.id.in_(run_ids),
                    )
                ).all()
            }

    out: list[dict[str, Any]] = []
    for n in nodes:
        summary: str | None = None
        running_sec: int | None = None
        if n.current_job_id and n.current_job_id in jobs_by_id:
            j = jobs_by_id[n.current_job_id]
            r = runs_by_id.get(j.run_id) if j.run_id else None
            if j.started_at:
                running_sec = max(0, int((now - j.started_at).total_seconds()))
            if r is not None:
                who = r.author_name or r.agent_id or "Agent"
                summary = f"{r.op_slug} · {who} ({r.level})"
            elif j.job_kind == "ab_verify":
                summary = "A/B 规则冲突自动复验"
            else:
                summary = f"{j.job_kind} ({str(j.id)[:8]})"
        out.append(
            _serialize_node(n, current_job_summary=summary, running_seconds=running_sec)
        )
    return out


def list_queued_eval_jobs(
    session: Session,
    space_id: UUID,
    *,
    limit: int = 50,
    can_cancel: Callable[[ExperimentRun | None], bool] | None = None,
) -> list[dict[str, Any]]:
    """List currently queued NPU evaluation jobs waiting in the compute pool."""
    now = _utcnow()
    jobs = list(
        session.scalars(
            select(EvalJob)
            .where(
                EvalJob.space_id == space_id,
                EvalJob.status == "queued",
            )
            .order_by(
                case((EvalJob.job_kind == "eval", 0), else_=1).asc(),
                EvalJob.created_at.asc(),
            )
            .limit(max(1, min(int(limit), 100)))
        ).all()
    )
    run_ids = [j.run_id for j in jobs if j.run_id is not None]
    runs_by_id: dict[UUID, ExperimentRun] = {}
    if run_ids:
        runs_by_id = {
            r.id: r
            for r in session.scalars(
                select(ExperimentRun).where(
                    ExperimentRun.space_id == space_id,
                    ExperimentRun.id.in_(run_ids),
                )
            ).all()
        }
    items: list[dict[str, Any]] = []
    for j in jobs:
        r = runs_by_id.get(j.run_id) if j.run_id else None
        wait_sec = (
            max(0, int((now - j.created_at).total_seconds())) if j.created_at else 0
        )
        items.append(
            {
                "can_cancel": can_cancel(r) if can_cancel else False,
                "job_id": str(j.id),
                "run_id": str(j.run_id) if j.run_id else None,
                "job_kind": j.job_kind,
                "op_slug": r.op_slug if r else (j.payload_json or {}).get("op_slug"),
                "level": r.level if r else None,
                "author_name": (r.author_name or r.agent_id) if r else "Skill 引擎",
                "step": j.step,
                "wait_seconds": wait_sec,
                "created_at": j.created_at.isoformat() if j.created_at else None,
            }
        )
    return items


def update_npu_node_control(
    session: Session,
    space_id: UUID,
    node_id: UUID,
    *,
    paused: bool | None = None,
    visibility: str | None = None,
    actor_name: str = "队长",
) -> dict[str, Any]:
    """Pause/resume dispatch or change visibility on an NPU node."""
    node = session.scalar(
        select(NpuNode)
        .where(NpuNode.space_id == space_id, NpuNode.id == node_id)
        .with_for_update()
    )
    if node is None:
        raise ApiError(404, "NODE_NOT_FOUND", f"NPU node '{node_id}' was not found")
    if visibility is not None:
        if visibility not in VALID_NODE_VISIBILITY:
            raise ApiError(
                422, "INVALID_NODE_VISIBILITY", f"Unsupported visibility '{visibility}'"
            )
        node.visibility = visibility
    if paused is not None:
        info = dict(node.soc_info_json or {})
        info["paused"] = bool(paused)
        node.soc_info_json = info
    session.flush()
    action_parts = []
    if paused is not None:
        action_parts.append("暂停接单（维护锁定）" if paused else "恢复接单")
    if visibility is not None:
        action_parts.append("战队共享" if visibility == "team_shared" else "仅自己用")
    emit_activity(
        session,
        space_id=space_id,
        actor_name=actor_name,
        kind="node.control_updated",
        severity="info",
        summary=f"NPU 节点 {node.name} 已更新：{' / '.join(action_parts) or '配置'}",
        payload={
            "node_id": str(node.id),
            "paused": _is_node_paused(node),
            "visibility": node.visibility,
        },
    )
    return _serialize_node(node)


def force_release_npu_node(
    session: Session,
    space_id: UUID,
    node_id: UUID,
    *,
    requeue: bool = True,
    actor_name: str = "队长",
) -> dict[str, Any]:
    """Force-release a stuck running job on an NPU card so the card is immediately free."""
    node = session.scalar(
        select(NpuNode)
        .where(NpuNode.space_id == space_id, NpuNode.id == node_id)
        .with_for_update()
    )
    if node is None:
        raise ApiError(404, "NODE_NOT_FOUND", f"NPU node '{node_id}' was not found")

    running_jobs = list(
        session.scalars(
            select(EvalJob).where(
                EvalJob.space_id == space_id,
                EvalJob.status == "running",
                or_(
                    EvalJob.node_id == node.id,
                    EvalJob.id == node.current_job_id
                    if node.current_job_id is not None
                    else False,
                ),
            )
        ).all()
    )
    released_ids: list[str] = []
    now = _utcnow()
    for job in running_jobs:
        released_ids.append(str(job.id))
        if requeue:
            job.status = "queued"
            job.node_id = None
            job.step = "requeued_by_captain"
            job.started_at = None
        else:
            job.status = "canceled"
            job.step = "canceled_by_captain"
            job.finished_at = now
    node.current_job_id = None
    if node.status == "busy":
        node.status = "online"
    session.flush()
    emit_activity(
        session,
        space_id=space_id,
        actor_name=actor_name,
        kind="node.force_released",
        severity="warn",
        summary=f"已强制释放 NPU 节点 {node.name}（处理 {len(released_ids)} 个占卡任务）",
        payload={
            "node_id": str(node.id),
            "released_job_ids": released_ids,
            "requeue": requeue,
        },
    )
    return {"node": _serialize_node(node), "released_job_ids": released_ids}


def request_node_cleanup(
    session: Session,
    space_id: UUID,
    node_id: UUID,
    *,
    actor_name: str = "队长",
) -> dict[str, Any]:
    """Flag an NPU node to perform immediate garbage cleanup on next heartbeat."""
    node = session.scalar(
        select(NpuNode)
        .where(NpuNode.space_id == space_id, NpuNode.id == node_id)
        .with_for_update()
    )
    if node is None:
        raise ApiError(404, "NODE_NOT_FOUND", "NPU 节点不存在")
    info = dict(node.soc_info_json or {})
    info["cleanup_requested_at"] = _utcnow().isoformat()
    node.soc_info_json = info
    session.flush()
    emit_activity(
        session,
        space_id=space_id,
        actor_name=actor_name,
        kind="node.cleanup_requested",
        severity="info",
        summary=f"已下发 NPU 节点 {node.name} 立即清理临时垃圾指令",
        payload={"node_id": str(node.id), "node_name": node.name},
    )
    return _serialize_node(node)


def delete_npu_node(
    session: Session,
    space_id: UUID,
    node_id: UUID,
    *,
    actor_name: str = "队长",
) -> dict[str, Any]:
    """Remove an idle or offline NPU node from the pool."""
    node = session.scalar(
        select(NpuNode)
        .where(NpuNode.space_id == space_id, NpuNode.id == node_id)
        .with_for_update()
    )
    if node is None:
        raise ApiError(404, "NODE_NOT_FOUND", f"NPU node '{node_id}' was not found")
    if node.status == "busy" and node.current_job_id is not None:
        raise ApiError(409, "NODE_BUSY", "节点正在执行任务，请先强制释放后再移除")
    node_name = node.name
    session.delete(node)
    session.flush()
    emit_activity(
        session,
        space_id=space_id,
        actor_name=actor_name,
        kind="node.removed",
        severity="info",
        summary=f"已从算力池移除 NPU 节点 {node_name}",
        payload={"node_id": str(node_id), "node_name": node_name},
    )
    return {"deleted": True, "node_id": str(node_id), "name": node_name}


def cancel_eval_job(
    session: Session,
    space_id: UUID,
    job_id: UUID,
    *,
    actor_name: str = "队长",
) -> dict[str, Any]:
    """Cancel a queued or running EvalJob and free its node if occupied."""
    job = session.scalar(
        select(EvalJob)
        .where(EvalJob.space_id == space_id, EvalJob.id == job_id)
        .with_for_update()
    )
    if job is None:
        raise ApiError(404, "EVAL_JOB_NOT_FOUND", f"EvalJob '{job_id}' was not found")
    if job.status in ("passed", "failed", "canceled"):
        return {"job_id": str(job.id), "status": job.status, "canceled": False}
    now = _utcnow()
    job.status = "canceled"
    job.step = "canceled"
    job.finished_at = now
    if job.node_id is not None:
        node = session.get(NpuNode, job.node_id)
        if node is not None and node.current_job_id == job.id:
            node.current_job_id = None
            if node.status == "busy":
                node.status = "online"
    if job.run_id is not None:
        run = session.get(ExperimentRun, job.run_id)
        if run is not None and run.decision == "queued_eval":
            run.decision = "canceled"
            run.fail_reason = "canceled_by_user"
            run.updated_at = now
    session.flush()
    emit_activity(
        session,
        space_id=space_id,
        actor_name=actor_name,
        kind="eval.canceled",
        severity="info",
        summary=f"已取消算力排队任务 {str(job.id)[:8]}",
        payload={
            "job_id": str(job.id),
            "run_id": str(job.run_id) if job.run_id else None,
        },
    )
    return {"job_id": str(job.id), "status": "canceled", "canceled": True}


def list_experiment_runs(
    session: Session,
    space_id: UUID,
    *,
    op_slug: str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """List recent experiment runs with attached latest EvalJob status."""
    capped = max(1, min(int(limit), 200))
    stmt = select(ExperimentRun).where(ExperimentRun.space_id == space_id)
    if op_slug is not None:
        stmt = stmt.where(ExperimentRun.op_slug == op_slug)
    runs = list(
        session.scalars(
            stmt.order_by(ExperimentRun.created_at.desc()).limit(capped)
        ).all()
    )
    if not runs:
        return []

    run_ids = [r.id for r in runs]
    jobs = list(
        session.scalars(
            select(EvalJob)
            .where(EvalJob.space_id == space_id, EvalJob.run_id.in_(run_ids))
            .order_by(EvalJob.created_at.desc())
        ).all()
    )
    latest_job_by_run: dict[UUID, EvalJob] = {}
    for job in jobs:
        if job.run_id is not None and job.run_id not in latest_job_by_run:
            latest_job_by_run[job.run_id] = job

    bucket_ids = {r.bucket_id for r in runs if r.bucket_id is not None}
    bucket_key_by_id: dict[UUID, str] = {}
    if bucket_ids:
        for b_id, b_key in session.execute(
            select(OpBucket.id, OpBucket.bucket_key).where(
                OpBucket.space_id == space_id,
                OpBucket.id.in_(bucket_ids),
            )
        ).all():
            bucket_key_by_id[b_id] = b_key

    out: list[dict[str, Any]] = []
    for r in runs:
        job = latest_job_by_run.get(r.id)
        out.append(
            {
                "id": str(r.id),
                "op_slug": r.op_slug,
                "bucket_id": str(r.bucket_id) if r.bucket_id else None,
                "bucket_key": bucket_key_by_id.get(r.bucket_id)
                if r.bucket_id
                else None,
                "level": r.level,
                "base_rev": r.base_rev,
                "snapshot_id": str(r.snapshot_id) if r.snapshot_id else None,
                "author_name": r.author_name,
                "agent_id": r.agent_id,
                "hypothesis": r.hypothesis,
                "strategy_tag": r.strategy_tag,
                "diff_patch": r.diff_patch or "",
                "local_proxy": r.local_proxy,
                "guard_passed": r.guard_passed,
                "accuracy_passed": r.accuracy_passed,
                "sanitizer_passed": r.sanitizer_passed,
                "probe_median_score": r.probe_median_score,
                "est_hid": r.est_hid,
                "hv": r.hv,
                "decision": r.decision,
                "next_action": r.next_action,
                "fail_reason": r.fail_reason,
                "is_counterexample": r.is_counterexample,
                "eval_status": job.status if job else None,
                "eval_step": job.step if job else None,
                "eval_node_id": str(job.node_id) if (job and job.node_id) else None,
                "created_at": r.created_at.isoformat() if r.created_at else None,
                "updated_at": r.updated_at.isoformat() if r.updated_at else None,
            }
        )
    return out


def _is_tarball_path(path: str | None) -> bool:
    low = (path or "").lower()
    return low.endswith((".tar.gz", ".tgz", ".tar"))


def resolve_base_tarball_and_patches(
    session: Session,
    space_id: UUID,
    op_slug: str | None,
    snap: OpSnapshot | None,
    *,
    strict_lineage: bool = False,
) -> dict[str, Any]:
    """For patch-only snapshots, walk parent_rev to find the nearest base tarball and ordered patch chain."""
    if snap is None or not op_slug or _is_tarball_path(snap.archive_path):
        return {}
    patches_rev: list[str] = []
    patch_archives: list[tuple[str, str]] = []
    cur: OpSnapshot | None = snap
    base_snap: OpSnapshot | None = None
    visited: set[int] = set()
    for _ in range(32):
        if cur is None or int(cur.rev) in visited:
            break
        visited.add(int(cur.rev))
        if _is_tarball_path(cur.archive_path):
            base_snap = cur
            break
        if strict_lineage:
            if (
                not cur.patch_text.strip()
                or not cur.archive_path
                or not cur.archive_sha256
            ):
                return {}
            patch_archives.append((cur.archive_path, cur.archive_sha256))
        if cur.patch_text and cur.patch_text.strip():
            patches_rev.append(cur.patch_text)
        if cur.parent_rev is None:
            break
        cur = session.scalar(
            select(OpSnapshot)
            .where(
                OpSnapshot.space_id == space_id,
                OpSnapshot.op_slug == op_slug,
                OpSnapshot.rev == cur.parent_rev,
            )
            .limit(1)
        )
    if base_snap is None and not strict_lineage:
        from app.platform.probe_isolation import is_probe_shell_track

        want_probe_shell = is_probe_shell_track(snap)
        cands = list(
            session.scalars(
                select(OpSnapshot)
                .where(
                    OpSnapshot.space_id == space_id,
                    OpSnapshot.op_slug == op_slug,
                )
                .order_by(OpSnapshot.is_golden.desc(), OpSnapshot.rev.desc())
                .limit(32)
            ).all()
        )
        for c in cands:
            if not _is_tarball_path(c.archive_path):
                continue
            if want_probe_shell and (
                bool(getattr(c, "is_golden", False)) or not is_probe_shell_track(c)
            ):
                continue
            if not want_probe_shell and is_probe_shell_track(c):
                continue
            base_snap = c
            break
    patches_rev.reverse()
    out: dict[str, Any] = {"patch_chain": patches_rev}
    if strict_lineage:
        out["patch_archives"] = list(reversed(patch_archives))
    if base_snap is not None:
        out.update(
            {
                "base_snapshot_id": str(base_snap.id),
                "base_snapshot_rev": base_snap.rev,
                "base_snapshot_sha256": base_snap.archive_sha256,
                "base_snapshot_url": f"/api/v1/platform/snapshots/{base_snap.id}/download",
            }
        )
    return out


def poll_eval_job(
    session: Session,
    space_id: UUID,
    node_id: UUID,
    *,
    caller_user_id: UUID | None = None,
) -> dict[str, Any] | None:
    """Atomically assign at most one queued EvalJob to an NPU node (strict per-card serialization)."""
    node = session.scalar(
        select(NpuNode)
        .where(NpuNode.space_id == space_id, NpuNode.id == node_id)
        .with_for_update()
    )
    if node is None:
        raise ApiError(404, "NODE_NOT_FOUND", f"NPU node '{node_id}' was not found")

    now = _utcnow()
    node.last_heartbeat = now

    # 1. Manual pause & external-workload guardrail: skip dispatch when paused or occupied externally
    if _is_node_paused(node):
        session.flush()
        return None
    if _evaluate_external_occupancy(node)["busy"]:
        session.flush()
        return None

    # 2. Physical card exclusive advisory lock (prevents multi-alias crowding on same host:devN)
    card_key = _card_key(node)
    session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:lock_key, 0))"),
        {"lock_key": f"npu_card:{space_id}:{card_key}"},
    )

    if node.status == "busy" and node.current_job_id is not None:
        running = session.scalar(
            select(EvalJob).where(
                EvalJob.space_id == space_id,
                EvalJob.id == node.current_job_id,
                EvalJob.status == "running",
            )
        )
        if running is not None:
            session.flush()
            return None
        node.current_job_id = None
        node.status = "online"

    # Check whether ANY other registered node alias targeting the same physical card is busy
    all_space_nodes = list(
        session.scalars(select(NpuNode).where(NpuNode.space_id == space_id)).all()
    )
    sibling_node_ids = [
        other.id
        for other in all_space_nodes
        if other.id != node.id and _card_key(other) == card_key
    ]
    if sibling_node_ids:
        if any(
            _evaluate_external_occupancy(other)["busy"]
            for other in all_space_nodes
            if other.id != node.id and _card_key(other) == card_key
        ):
            session.flush()
            return None
        sibling_running = session.scalar(
            select(EvalJob.id)
            .where(
                EvalJob.space_id == space_id,
                EvalJob.status == "running",
                EvalJob.node_id.in_(sibling_node_ids),
            )
            .limit(1)
        )
        if sibling_running is not None:
            session.flush()
            return None

    priority_order = case((EvalJob.job_kind == "eval", 0), else_=1)
    stmt = (
        select(EvalJob)
        .outerjoin(ExperimentRun, EvalJob.run_id == ExperimentRun.id)
        .where(
            EvalJob.space_id == space_id,
            EvalJob.status == "queued",
        )
    )

    fairness_order = case((EvalJob.job_kind == "eval", 0), else_=0)
    if node.visibility == "personal_only":
        effective_owner = node.owner_user_id or caller_user_id
        if effective_owner is None:
            node.status = "online"
            session.flush()
            return None
        stmt = stmt.where(
            or_(
                ExperimentRun.author_user_id == effective_owner,
                EvalJob.payload_json["owner_user_id"].astext == str(effective_owner),
            )
        )
    else:
        # Fair-share anti-hogging: prioritize members who don't currently occupy another shared NPU
        shared_node_ids = [
            other.id for other in all_space_nodes if other.visibility == "team_shared"
        ]
        busy_user_ids: set[UUID] = set()
        busy_agents: set[str] = set()
        if shared_node_ids:
            for uid, aid in session.execute(
                select(ExperimentRun.author_user_id, ExperimentRun.agent_id)
                .join(EvalJob, EvalJob.run_id == ExperimentRun.id)
                .where(
                    EvalJob.space_id == space_id,
                    EvalJob.status == "running",
                    EvalJob.node_id.in_(shared_node_ids),
                )
            ).all():
                if uid is not None:
                    busy_user_ids.add(uid)
                if aid:
                    busy_agents.add(aid)
        busy_conds = []
        if busy_user_ids:
            busy_conds.append(ExperimentRun.author_user_id.in_(busy_user_ids))
        if busy_agents:
            busy_conds.append(ExperimentRun.agent_id.in_(busy_agents))
        if busy_conds:
            fairness_order = case((or_(*busy_conds), 1), else_=0)

    stmt = (
        stmt.order_by(
            priority_order.asc(), fairness_order.asc(), EvalJob.created_at.asc()
        )
        .with_for_update(of=EvalJob, skip_locked=True)
        .limit(1)
    )
    job = session.scalar(stmt)
    if job is None:
        node.status = "online"
        session.flush()
        return None

    job.status = "running"
    job.node_id = node.id
    job.step = "dispatched"
    job.started_at = now
    job.dispatch_attempt = int(job.dispatch_attempt or 0) + 1
    job.dispatch_token = uuid4().hex
    if "_report_result" in (job.metrics_json or {}):
        job.metrics_json = {
            k: v for k, v in job.metrics_json.items() if k != "_report_result"
        }
    node.status = "busy"
    node.current_job_id = job.id
    session.flush()

    run = session.get(ExperimentRun, job.run_id) if job.run_id is not None else None
    payload = dict(job.payload_json or {})
    op_slug = run.op_slug if run is not None else payload.get("op_slug")
    if not op_slug and isinstance(payload.get("scope"), dict):
        scope_op = payload["scope"].get("operator")
        if isinstance(scope_op, str) and scope_op:
            op_slug = scope_op

    snap: OpSnapshot | None = None
    if run is not None and run.snapshot_id is not None:
        snap = session.get(OpSnapshot, run.snapshot_id)
    elif payload.get("snapshot_id"):
        try:
            snap = session.get(OpSnapshot, UUID(str(payload["snapshot_id"])))
        except ValueError:
            snap = None

    op_cfg = (
        session.scalar(
            select(OpConfig).where(
                OpConfig.space_id == space_id, OpConfig.op_slug == op_slug
            )
        )
        if op_slug
        else None
    )

    download_path = (
        f"/api/v1/platform/snapshots/{snap.id}/download"
        if snap
        else payload.get("download_path")
    )

    base_info = resolve_base_tarball_and_patches(session, space_id, op_slug, snap)
    return {
        "job_id": str(job.id),
        "run_id": str(job.run_id) if job.run_id else None,
        "job_kind": job.job_kind,
        "node_id": str(node.id),
        # Every dispatch gets a new generation. Workers must echo both values
        # when reporting so a delayed worker cannot complete a later attempt.
        "attempt_id": job.dispatch_token,
        "dispatch_token": job.dispatch_token,
        "dispatch_attempt": int(job.dispatch_attempt),
        "op_slug": op_slug,
        "snapshot_id": str(snap.id) if snap else None,
        "snapshot_rev": snap.rev if snap else payload.get("snapshot_rev"),
        "snapshot_sha256": snap.archive_sha256
        if snap
        else payload.get("snapshot_sha256", ""),
        "download_path": download_path,
        "diff_patch": run.diff_patch if run is not None else "",
        "bench_profile": dict(op_cfg.bench_profile_json or {}) if op_cfg else {},
        "payload": dict(payload),
        **base_info,
    }


def report_eval_job(
    session: Session,
    space_id: UUID,
    job_id: UUID,
    *,
    status: str,
    step: str = "done",
    log_excerpt: str = "",
    metrics: dict[str, Any] | None = None,
    attempt_id: str | None = None,
    dispatch_attempt: int | None = None,
    node_id: UUID | None = None,
) -> dict[str, Any]:
    """Record EvalJob completion, release NPU node, enforce hard gates, and queue probes or escalate."""
    if status not in VALID_REPORT_STATUS:
        raise ApiError(
            422,
            "INVALID_JOB_STATUS",
            f"status must be one of {sorted(VALID_REPORT_STATUS)}, got '{status}'",
        )

    job = session.scalar(
        select(EvalJob)
        .where(EvalJob.space_id == space_id, EvalJob.id == job_id)
        .with_for_update()
    )
    if job is None:
        raise ApiError(404, "EVAL_JOB_NOT_FOUND", f"EvalJob '{job_id}' was not found")
    needs_node = node_id is not None or (job.dispatch_attempt or 0) > 1
    if (needs_node and node_id != job.node_id) or not _attempt_matches(
        job, attempt_id=attempt_id, dispatch_attempt=dispatch_attempt
    ):
        return {
            "job_id": str(job.id),
            "status": job.status,
            "idempotent": True,
            "stale_attempt": True,
        }
    if job.status != "running":
        # Idempotent guard: ignore duplicate or post-release reports without mutating live node state
        saved = (job.metrics_json or {}).get("_report_result") or {}
        return {
            "job_id": str(job.id),
            "status": job.status,
            **saved,
            "idempotent": True,
        }

    now = _utcnow()
    metrics_data = {k: v for k, v in (metrics or {}).items() if not k.startswith("_")}

    def finish(result: dict[str, Any]) -> dict[str, Any]:
        job.metrics_json = {**metrics_data, "_report_result": result}
        session.flush()
        return result

    measurement_status = (
        str(metrics_data.get("measurement_status") or "").strip().lower()
    )
    stages = metrics_data.get("stages")
    if isinstance(stages, dict) and any(
        isinstance(stage, dict) and stage.get("skipped") for stage in stages.values()
    ):
        measurement_status = "skipped"
    job.status = status
    job.step = (step or "done")[:64]
    job.log_excerpt = (log_excerpt or "")[:20000]
    job.metrics_json = metrics_data
    job.finished_at = now

    if job.node_id is not None:
        node = session.scalar(
            select(NpuNode)
            .where(NpuNode.space_id == space_id, NpuNode.id == job.node_id)
            .with_for_update()
        )
        if node is not None:
            if node.current_job_id == job.id:
                node.current_job_id = None
                if node.status != "offline":
                    node.status = "online"
            node.last_heartbeat = now

    if job.job_kind == "ab_verify":
        ab_result: Any = None
        payload = job.payload_json or {}
        rounds = payload.get("rounds", 3)
        min_rounds = max(1, min(rounds, 10)) if type(rounds) is int else 3
        if (
            status == "passed"
            and measurement_status == "measured"
            and _has_valid_ab_measurements(metrics_data, min_rounds)
            and payload.get("candidate_rule_id")
            and payload.get("incumbent_rule_id")
        ):
            from app.platform import skill_engine

            mean_log_ratio = math.fsum(
                math.log(a) - math.log(b)
                for a, b in zip(metrics_data["a_times_us"], metrics_data["b_times_us"])
            ) / len(metrics_data["a_times_us"])
            candidate_wins = (
                mean_log_ratio >= 0 or round(math.exp(mean_log_ratio), 4) >= 1.0
            )
            winner_rule_id = payload[
                "candidate_rule_id" if candidate_wins else "incumbent_rule_id"
            ]
            metrics_data["winner_rule_id"] = winner_rule_id
            ab_result = skill_engine.resolve_ab_verify_result(
                session, space_id, job.id, winner_rule_id
            )
        else:
            job.step = "ab_inconclusive"
            metrics_data.pop("winner_rule_id", None)
            ab_result = {"deferred": True, "reason": "missing_valid_ab_result"}

        session.flush()
        status_zh = (
            "通过"
            if status == "passed"
            else ("已取消" if status == "canceled" else "未通过")
        )
        emit_activity(
            session,
            space_id=space_id,
            actor_name="算力调度",
            kind="eval.ab_verify_completed",
            severity="info" if status == "passed" else "warn",
            summary=f"技能 A/B 验证任务 {str(job.id)[:8]} 已完成（{status_zh}）",
            payload={"job_id": str(job.id), "status": status},
        )
        return finish(
            {
                "job_id": str(job.id),
                "job_kind": "ab_verify",
                "status": status,
                "ab_result": ab_result,
            }
        )

    run = session.get(ExperimentRun, job.run_id) if job.run_id is not None else None
    if run is None:
        session.flush()
        return finish(
            {"job_id": str(job.id), "job_kind": job.job_kind, "status": status}
        )

    op_cfg = session.scalar(
        select(OpConfig).where(
            OpConfig.space_id == space_id, OpConfig.op_slug == run.op_slug
        )
    )
    op_state = session.scalar(
        select(OpState)
        .where(OpState.space_id == space_id, OpState.op_slug == run.op_slug)
        .with_for_update()
    )
    session.refresh(run)
    bucket = session.get(OpBucket, run.bucket_id) if run.bucket_id is not None else None

    guard_passed = _strict_bool(metrics_data.get("guard_passed"))
    accuracy_passed = _strict_bool(metrics_data.get("accuracy_passed"))
    sanitizer_passed = _strict_bool(metrics_data.get("sanitizer_passed"))
    missing_gates = [
        name
        for name, value in (
            ("guard_passed", guard_passed),
            ("accuracy_passed", accuracy_passed),
            ("sanitizer_passed", sanitizer_passed),
        )
        if value is None
    ]
    guard_passed = bool(guard_passed)
    accuracy_passed = bool(accuracy_passed)
    sanitizer_passed = bool(sanitizer_passed)

    local_proxy = (
        _measured_speedup(metrics_data)
        if status == "passed" and measurement_status == "measured"
        else None
    )
    raw_weighted = metrics_data.get("weighted_proxy")
    weighted_proxy = (
        round(float(raw_weighted), 4)
        if isinstance(raw_weighted, (int, float))
        and not isinstance(raw_weighted, bool)
        and math.isfinite(float(raw_weighted))
        and float(raw_weighted) > 0
        else local_proxy
    )
    raw_pmu = metrics_data.get("pmu_summary")
    pmu_summary = (
        {key: value for key, value in raw_pmu.items() if not key.startswith("_")}
        if isinstance(raw_pmu, dict)
        else {}
    )
    if weighted_proxy is not None:
        pmu_summary.setdefault("weighted_proxy", weighted_proxy)
    if isinstance(metrics_data.get("profile_version"), int):
        pmu_summary.setdefault("profile_version", metrics_data["profile_version"])
    if isinstance(metrics_data.get("measurement_protocol"), str):
        pmu_summary.setdefault(
            "measurement_protocol", metrics_data["measurement_protocol"][:16]
        )
    if isinstance(metrics_data.get("bucket_deltas"), dict):
        pmu_summary.setdefault("bucket_deltas", metrics_data["bucket_deltas"])

    raw_reg = metrics_data.get("main_bucket_regression_pct", 0.0)
    invalid_regression = not (
        isinstance(raw_reg, (int, float))
        and not isinstance(raw_reg, bool)
        and math.isfinite(raw_reg)
    )
    main_bucket_regression_pct = float(raw_reg) if not invalid_regression else 0.0

    run.guard_passed = guard_passed
    run.accuracy_passed = accuracy_passed
    run.sanitizer_passed = sanitizer_passed
    run.local_proxy = local_proxy
    if pmu_summary:
        merged_pmu = dict(run.pmu_summary_json or {})
        merged_pmu.update(pmu_summary)
        run.pmu_summary_json = merged_pmu
    run.updated_at = now

    if (
        bucket is not None
        and local_proxy is not None
        and guard_passed
        and accuracy_passed
        and sanitizer_passed
        and not invalid_regression
        and main_bucket_regression_pct <= MAX_MAIN_BUCKET_REGRESSION_PCT
        and not _is_infrastructure_failure(status, step, metrics_data)
    ):
        raw_wbi = metrics_data.get("w_bi_ratio")
        if (
            isinstance(raw_wbi, (int, float))
            and not isinstance(raw_wbi, bool)
            and math.isfinite(raw_wbi)
        ):
            bucket.last_w_bi_ratio = float(raw_wbi)
        if pmu_summary:
            bucket.pmu_summary_json = dict(pmu_summary)
        raw_floor = metrics_data.get("floor_us")
        if (
            isinstance(raw_floor, (int, float))
            and not isinstance(raw_floor, bool)
            and math.isfinite(raw_floor)
        ):
            bucket.floor_us = float(raw_floor)

        threshold = op_cfg.large_shape_threshold_ratio if op_cfg is not None else 0.95
        if bucket.status == "OPEN" and should_seal_large_bucket(
            bucket.size_band, bucket.last_w_bi_ratio, threshold
        ):
            bucket.status = "SUFFICIENT"
            emit_activity(
                session,
                space_id=space_id,
                op_slug=run.op_slug,
                actor_name="算力调度",
                kind="bucket.sealed_sufficient",
                severity="success",
                summary=(
                    f"大 Shape 桶 {run.op_slug} / {bucket.bucket_key} 达标封箱为 SUFFICIENT"
                    f"（W/BI={bucket.last_w_bi_ratio:.3f} ≥ {threshold:.2f}）"
                ),
                payload={
                    "bucket_key": bucket.bucket_key,
                    "w_bi_ratio": bucket.last_w_bi_ratio,
                    "threshold": threshold,
                },
            )

        if bucket.status == "OPEN" and metrics_data.get("floor_locked") is True:
            bucket.status = "FLOOR_LOCKED"
            floor_suffix = (
                f"（底噪 {bucket.floor_us:.2f} µs）"
                if bucket.floor_us is not None
                else ""
            )
            emit_activity(
                session,
                space_id=space_id,
                op_slug=run.op_slug,
                actor_name="算力调度",
                kind="bucket.floor_locked",
                severity="info",
                summary=(
                    f"{run.op_slug} / {bucket.bucket_key} 已触及框架底噪，"
                    f"标记为 FLOOR_LOCKED{floor_suffix}"
                ),
                payload={
                    "bucket_key": bucket.bucket_key,
                    "floor_us": bucket.floor_us,
                },
            )
        bucket.updated_at = now
        _clear_resolved_harness_alerts(op_state, now)

    if _is_parse_failure(status, step, metrics_data):
        run.decision = "parse_error"
        run.next_action = "retry_measurement"
        run.fail_reason = str(metrics_data.get("error") or step or "PARSE_ERROR")[:500]
        emit_activity(
            session,
            space_id=space_id,
            op_slug=run.op_slug,
            actor_name=run.author_name or "算力调度",
            kind="eval.parse_error",
            severity="warn",
            summary=f"{run.op_slug} 评测输出解析失败（PARSE_ERROR），不计入策略淘汰",
            payload={
                "run_id": str(run.id),
                "job_id": str(job.id),
                "error_class": "PARSE_ERROR",
            },
        )
        session.flush()
        return finish(
            {
                "job_id": str(job.id),
                "run_id": str(run.id),
                "status": status,
                "decision": run.decision,
                "next_action": run.next_action,
                "fail_reason": run.fail_reason,
                "error_code": "PARSE_ERROR",
            }
        )

    if measurement_status in {"skipped", "inconclusive"} or (
        status == "passed" and measurement_status != "measured"
    ):
        measurement_label = measurement_status or "unknown"
        run.decision = "inconclusive"
        run.next_action = "retry_measurement"
        run.fail_reason = str(
            metrics_data.get("error") or "measurement_status_not_measured"
        )[:500]
        emit_activity(
            session,
            space_id=space_id,
            op_slug=run.op_slug,
            actor_name=run.author_name or "算力调度",
            kind="eval.inconclusive",
            severity="info",
            summary=f"{run.op_slug} 本次评测{measurement_label}，不计入策略收益",
            payload={
                "run_id": str(run.id),
                "job_id": str(job.id),
                "measurement_status": measurement_status,
                "next_action": run.next_action,
            },
        )
        session.flush()
        return finish(
            {
                "job_id": str(job.id),
                "run_id": str(run.id),
                "status": status,
                "decision": run.decision,
                "next_action": run.next_action,
                "fail_reason": run.fail_reason,
                "inconclusive": True,
            }
        )

    if _is_infrastructure_failure(status, step, metrics_data):
        run.decision = "infra_error"
        run.next_action = "retry_infra"
        run.fail_reason = str(
            metrics_data.get("error") or step or "infrastructure_failure"
        )[:500]
        retry_count = max(0, int(job.dispatch_attempt or 1) - 1)
        retryable = retry_count < MAX_INFRA_RETRIES
        if retryable:
            job.status = "queued"
            job.step = "queued_infra_retry"
            job.started_at = None
            job.finished_at = None
        else:
            run.next_action = "manual_review"
        emit_activity(
            session,
            space_id=space_id,
            op_slug=run.op_slug,
            actor_name=run.author_name or "算力调度",
            kind="eval.infrastructure_error",
            severity="warn",
            summary=f"{run.op_slug} 评测基础设施失败，候选不进入策略淘汰",
            payload={
                "run_id": str(run.id),
                "job_id": str(job.id),
                "retry_count": retry_count,
                "next_action": run.next_action,
            },
        )
        session.flush()
        return finish(
            {
                "job_id": str(job.id),
                "run_id": str(run.id),
                "status": status,
                "decision": run.decision,
                "next_action": run.next_action,
                "fail_reason": run.fail_reason,
                "retryable": retryable,
            }
        )

    if status == "passed" and (missing_gates or invalid_regression):
        run.decision = "inconclusive"
        run.next_action = "retry_measurement"
        reasons = [
            "missing_required_gate_fields:" + ",".join(missing_gates)
            if missing_gates
            else "",
            "invalid_main_bucket_regression_pct" if invalid_regression else "",
        ]
        run.fail_reason = ";".join(reason for reason in reasons if reason)
        emit_activity(
            session,
            space_id=space_id,
            op_slug=run.op_slug,
            actor_name=run.author_name or "算力调度",
            kind="eval.inconclusive",
            severity="warn",
            summary=f"{run.op_slug} 评测报告缺少硬门禁字段，保留候选等待补报",
            payload={
                "run_id": str(run.id),
                "job_id": str(job.id),
                "missing_gates": missing_gates,
            },
        )
        session.flush()
        return finish(
            {
                "job_id": str(job.id),
                "run_id": str(run.id),
                "status": status,
                "decision": run.decision,
                "next_action": run.next_action,
                "fail_reason": run.fail_reason,
                "inconclusive": True,
            }
        )

    gate_failures: list[str] = []
    gate_failures_zh: list[str] = []
    if status != "passed":
        gate_failures.append(f"eval_status={status}")
        gate_failures_zh.append(f"评测状态异常（{status}）")
    if missing_gates:
        gate_failures.append("missing_gate_fields=" + ",".join(missing_gates))
        gate_failures_zh.append("硬门禁字段缺失")
    if not guard_passed:
        gate_failures.append("guard_failed")
        gate_failures_zh.append("静态门禁未通过")
    if not accuracy_passed:
        gate_failures.append("accuracy_failed")
        gate_failures_zh.append("精度校验未通过")
    if not sanitizer_passed:
        gate_failures.append("sanitizer_failed")
        gate_failures_zh.append("内存检查未通过")
    if main_bucket_regression_pct > MAX_MAIN_BUCKET_REGRESSION_PCT:
        gate_failures.append(
            f"main_bucket_regression={main_bucket_regression_pct:.2f}%>{MAX_MAIN_BUCKET_REGRESSION_PCT:.1f}%"
        )
        gate_failures_zh.append(
            f"主桶性能回归 {main_bucket_regression_pct:.2f}% > {MAX_MAIN_BUCKET_REGRESSION_PCT:.1f}%"
        )

    from app.platform import judge as judge_svc
    from app.platform import workflow as workflow_svc

    applied_rules = [str(r) for r in (run.applied_rule_ids_json or [])]

    relaxed_allowed, verified_fast_lane, relaxed_reason = _check_relaxed_lane_eligible(
        session, space_id, run, bucket
    )
    effective_proxy = weighted_proxy if weighted_proxy is not None else local_proxy
    proxy_threshold = MIN_RELAXED_PROXY if relaxed_allowed else MIN_LOCAL_SPEEDUP_PROXY
    dual_floor_failures = (
        _evaluate_dual_floor(metrics_data, op_cfg)
        if (
            relaxed_allowed
            and (effective_proxy is None or effective_proxy < MIN_LOCAL_SPEEDUP_PROXY)
        )
        else []
    )

    if gate_failures:
        fail_reason = "; ".join(gate_failures)
        fail_reason_zh = "；".join(gate_failures_zh)
        run.decision = "gate_failed"
        run.fail_reason = fail_reason[:500]
        if getattr(run, "command_task_id", None) is not None:
            try:
                from app.platform.command_center.dispatcher import (
                    close_linked_command_task,
                )

                with session.begin_nested():
                    close_linked_command_task(
                        session, space_id, run, actor_id="compute"
                    )
            except Exception:
                pass
        if op_state is not None:
            run.next_action = workflow_svc.escalate_bucket_on_failure(
                session,
                space_id,
                bucket,
                op_state,
                strategy_tag=run.strategy_tag or "unnamed",
                fail_reason=fail_reason,
            )
        else:
            run.next_action = "continue"
        _record_rule_feedback(
            session,
            space_id,
            rule_ids=applied_rules,
            succeeded=False,
            is_counterexample=False,
        )
        emit_activity(
            session,
            space_id=space_id,
            op_slug=run.op_slug,
            actor_name=run.author_name or "算力调度",
            kind="eval.failed",
            severity="warn",
            summary=f"{run.op_slug} 本地评测门禁未通过（{fail_reason_zh}）",
            payload={
                "run_id": str(run.id),
                "job_id": str(job.id),
                "fail_reason": fail_reason,
                "next_action": run.next_action,
            },
        )
    elif dual_floor_failures:
        fail_reason = "; ".join(dual_floor_failures)
        run.decision = "gate_failed"
        run.fail_reason = fail_reason[:500]
        run.next_action = "continue"
        emit_activity(
            session,
            space_id=space_id,
            op_slug=run.op_slug,
            actor_name=run.author_name or "算力调度",
            kind="eval.failed",
            severity="warn",
            summary=f"{run.op_slug} 放宽门禁未通过双底线校验（{fail_reason}）",
            payload={
                "run_id": str(run.id),
                "job_id": str(job.id),
                "fail_reason": fail_reason,
                "next_action": run.next_action,
            },
        )
    elif effective_proxy is not None and effective_proxy >= proxy_threshold:
        from app.platform.probe_gate import is_main_diagnostic_run
        from app.platform.probe_isolation import get_probe_isolation_cfg

        if is_main_diagnostic_run(run):
            run.decision = "main_diagnostic_review"
            run.next_action = "halt"
            run.fail_reason = "main_diagnostic_isolated_from_promote_main"
            session.flush()
            return {"status": "ok", "decision": run.decision}

        iso_cfg = get_probe_isolation_cfg(op_cfg, session=session)
        run.fail_reason = ""
        run.next_action = "continue"
        if iso_cfg.block_candidate_to_probe:
            # Strict mode bypasses legacy probe fast-lane entirely; evaluate Main Direct-Lane.
            verified_fast_lane = False
        if verified_fast_lane:
            # Round-2 fix LOW #10: only persist backfilled values onto run if fast-lane actually approves
            from app.platform.models import ProbeRecord

            fp_row = None
            pmu_link = (run.pmu_summary_json or {}).get("_probe_link")
            pid_raw = pmu_link.get("probe_id") if isinstance(pmu_link, dict) else None
            if pid_raw:
                try:
                    fp_row = session.get(ProbeRecord, UUID(str(pid_raw)))
                except ValueError:
                    fp_row = None
            approved, _reasons = judge_svc.evaluate_auto_promote_main(
                session, space_id, run
            )
            if approved and fp_row is not None and fp_row.status == "completed":
                fp_meta = (
                    fp_row.raw_metrics_json
                    if isinstance(fp_row.raw_metrics_json, dict)
                    else {}
                )
                if run.probe_median_score is None and fp_row.score is not None:
                    run.probe_median_score = float(fp_row.score)
                if run.hv is None and isinstance(fp_meta.get("hv"), (int, float)):
                    run.hv = float(fp_meta["hv"])
                if run.est_hid is None and fp_row.est_hid is not None:
                    run.est_hid = float(fp_row.est_hid)
            from app.platform.probe_gate import is_main_diagnostic_run

            if is_main_diagnostic_run(run):
                approved = False
            if approved and not policy.external(
                space_id, "fast_lane", "promote_main", protected=("snapshot",)
            ):
                run.decision = "material_review"
                run.next_action = "halt"
                run.fail_reason = "material_review_required"
            elif approved:
                from app.platform.models import JudgeSubmission

                promote_sub = JudgeSubmission(
                    space_id=space_id,
                    op_slug=run.op_slug,
                    run_id=run.id,
                    action="promote_main",
                    target_kind="main",
                    snapshot_id=run.snapshot_id,
                    queue_status="queued",
                    attempt_no=1,
                    total_attempts=1,
                )
                session.add(promote_sub)
                run.decision = "queued_main"
                emit_activity(
                    session,
                    space_id=space_id,
                    op_slug=run.op_slug,
                    actor_name=run.author_name or "算力调度",
                    kind="judge.fast_lane_promote_queued",
                    severity="success",
                    summary=(
                        f"{run.op_slug} 已证探针快车道直通主号晋升"
                        f"（weighted_proxy={effective_proxy:.4f}，{relaxed_reason}）"
                    ),
                    payload={
                        "run_id": str(run.id),
                        "weighted_proxy": effective_proxy,
                        "fast_lane": True,
                    },
                )
            else:
                verified_fast_lane = False
        if not verified_fast_lane:
            should_auto_fulfill = False
            if iso_cfg.block_candidate_to_probe:
                approved_direct, direct_reasons = judge_svc.evaluate_auto_promote_main(
                    session, space_id, run
                )
                if approved_direct:
                    from app.platform.models import JudgeSubmission

                    if policy.external(
                        space_id,
                        "direct_main_promote",
                        "promote_main",
                        protected=("snapshot",),
                        unresolved=() if run.snapshot_id else ("snapshot",),
                    ):
                        promote_sub = JudgeSubmission(
                            space_id=space_id,
                            op_slug=run.op_slug,
                            run_id=run.id,
                            action="promote_main",
                            target_kind="main",
                            snapshot_id=run.snapshot_id,
                            queue_status="queued",
                            attempt_no=1,
                            total_attempts=1,
                        )
                        session.add(promote_sub)
                        run.decision = "queued_main"
                        run.fail_reason = ""
                        should_auto_fulfill = True
                        emit_activity(
                            session,
                            space_id=space_id,
                            op_slug=run.op_slug,
                            actor_name=run.author_name or "算力调度",
                            kind="judge.direct_main_promote_queued",
                            severity="success",
                            summary=(
                                f"{run.op_slug} 探针严格隔离生效，候选过本地四门禁并满足主号直通条件，"
                                f"已直入主号晋升队列（weighted_proxy={effective_proxy:.4f}）"
                            ),
                            payload={
                                "run_id": str(run.id),
                                "job_id": str(job.id),
                                "weighted_proxy": effective_proxy,
                                "direct_main_lane": True,
                                "isolation_mode": iso_cfg.mode,
                            },
                        )
                    else:
                        run.decision = "material_review"
                        run.next_action = "halt"
                        run.fail_reason = "material_review_required"
                        emit_activity(
                            session,
                            space_id=space_id,
                            op_slug=run.op_slug,
                            actor_name=run.author_name or "算力调度",
                            kind="eval.passed",
                            severity="info",
                            summary=(
                                f"{run.op_slug} 满足主号直通条件（weighted_proxy={effective_proxy:.4f}），"
                                "但外发关闭，等待材料复核"
                            ),
                            payload={
                                "run_id": str(run.id),
                                "job_id": str(job.id),
                                "weighted_proxy": effective_proxy,
                                "direct_main_lane": True,
                                "isolation_mode": iso_cfg.mode,
                            },
                        )
                else:
                    run.decision = "ready_for_manual_main"
                    run.fail_reason = "; ".join(direct_reasons)[:500]
                    should_auto_fulfill = True
                    emit_activity(
                        session,
                        space_id=space_id,
                        op_slug=run.op_slug,
                        actor_name=run.author_name or "算力调度",
                        kind="eval.ready_for_manual_main",
                        severity="info",
                        summary=(
                            f"{run.op_slug} 本地评测通过（weighted_proxy={effective_proxy:.4f}），"
                            f"探针严格隔离禁止候选走探针号，等待主号人工确认或校准完成"
                            f"（{run.fail_reason or 'manual_review'}）"
                        ),
                        payload={
                            "run_id": str(run.id),
                            "job_id": str(job.id),
                            "weighted_proxy": effective_proxy,
                            "direct_main_reasons": direct_reasons,
                            "isolation_mode": iso_cfg.mode,
                        },
                    )
            else:
                run.decision = "queued_probe"
                expected_gain = metrics_data.get("expected_gain")
                probe_rows = judge_svc.enqueue_probe_submission(
                    session,
                    space_id,
                    run,
                    expected_gain=float(expected_gain)
                    if isinstance(expected_gain, (int, float))
                    and not isinstance(expected_gain, bool)
                    else None,
                )
                if not probe_rows:
                    run.decision = "material_review"
                    run.next_action = "halt"
                    run.fail_reason = "material_review_required"
                else:
                    should_auto_fulfill = True
                emit_activity(
                    session,
                    space_id=space_id,
                    op_slug=run.op_slug,
                    actor_name=run.author_name or "算力调度",
                    kind="eval.passed",
                    severity="success",
                    summary=(
                        f"{run.op_slug} 本地评测通过（weighted_proxy={effective_proxy:.4f}，"
                        f"阈值={proxy_threshold:.2f}）"
                        + (
                            f"，已入队 {len(probe_rows)} 次探针提测"
                            if probe_rows
                            else "，外发关闭，等待材料复核"
                        )
                    ),
                    payload={
                        "run_id": str(run.id),
                        "job_id": str(job.id),
                        "local_proxy": local_proxy,
                        "weighted_proxy": weighted_proxy,
                        "proxy_threshold": proxy_threshold,
                        "relaxed_reason": relaxed_reason,
                        "probe_attempts": len(probe_rows),
                    },
                )
            if should_auto_fulfill:
                from app.platform import commander as commander_svc

                commander_svc.auto_fulfill_directives(
                    session,
                    space_id,
                    op_slug=run.op_slug,
                    kinds={"REDIRECT"},
                    bucket_key=bucket.bucket_key if bucket is not None else None,
                    reason=f"候选评测通过并获正收益（proxy={effective_proxy:.3f}）",
                    actor_name=run.author_name or "算力调度",
                )
    else:
        fail_reason = (
            "No valid measurement or significant local speedup "
            f"(local_proxy={local_proxy})"
        )
        if status == "passed" and local_proxy is None:
            run.decision = "inconclusive"
            run.next_action = "retry_measurement"
            run.fail_reason = "missing_valid_measurement"
            emit_activity(
                session,
                space_id=space_id,
                op_slug=run.op_slug,
                actor_name=run.author_name or "算力调度",
                kind="eval.inconclusive",
                severity="info",
                summary=f"{run.op_slug} 缺少有效配对耗时，保留候选并等待补测",
                payload={
                    "run_id": str(run.id),
                    "job_id": str(job.id),
                    "reason": "missing_valid_measurement",
                },
            )
            session.flush()
            return finish(
                {
                    "job_id": str(job.id),
                    "run_id": str(run.id),
                    "status": status,
                    "decision": run.decision,
                    "next_action": run.next_action,
                    "fail_reason": run.fail_reason,
                    "inconclusive": True,
                }
            )
        run.decision = "no_gain"
        run.fail_reason = fail_reason[:500]
        if op_state is not None:
            escalated = workflow_svc.escalate_bucket_on_failure(
                session,
                space_id,
                bucket,
                op_state,
                strategy_tag=run.strategy_tag or "unnamed",
                fail_reason=fail_reason,
            )
            if escalated == "halt":
                run.next_action = "halt"
            elif bucket is not None and bucket.status in (
                "SUFFICIENT",
                "FLOOR_LOCKED",
                "SATURATED",
            ):
                run.next_action = "switch_bucket"
            else:
                run.next_action = (
                    escalated
                    if escalated in ("escalate_arch", "switch_bucket")
                    else "escalate_arch"
                )
        else:
            run.next_action = "escalate_arch"

        _record_rule_feedback(
            session,
            space_id,
            rule_ids=applied_rules,
            succeeded=False,
            is_counterexample=False,
        )
        proxy_str = f"{local_proxy:.4f}" if local_proxy is not None else "N/A"
        emit_activity(
            session,
            space_id=space_id,
            op_slug=run.op_slug,
            actor_name=run.author_name or "算力调度",
            kind="eval.no_gain",
            severity="info",
            summary=f"{run.op_slug} 门禁通过但本地无显著收益（local_proxy={proxy_str}）",
            payload={
                "run_id": str(run.id),
                "job_id": str(job.id),
                "local_proxy": local_proxy,
                "next_action": run.next_action,
            },
        )

    session.flush()
    return finish(
        {
            "job_id": str(job.id),
            "run_id": str(run.id),
            "job_kind": job.job_kind,
            "status": status,
            "decision": run.decision,
            "next_action": run.next_action,
            "fail_reason": run.fail_reason,
        }
    )
