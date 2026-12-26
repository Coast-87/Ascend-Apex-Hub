"""Deployment-controlled Judge credentials and single-dispatch artifact access."""

from sqlalchemy import select

from app.errors import ApiError
from app.platform import material_policy as policy
from app.platform.models import (
    ExperimentRun,
    JudgeSubmission,
    JudgeSubmitter,
    OpConfig,
    OpSnapshot,
    OpState,
    ProbeAttempt,
    ProbeEvent,
)
from app.platform.probe_plans import digest


def channels(principal):
    rules = policy.policy(principal.space_id)
    grant = policy.binding(principal, rules)
    node = grant.submitter if grant else None
    # Web sessions see status, never the submitter identity or its account pin.
    result = {
        kind: policy.enabled(rules, kind)
        and (node is None or node.kind == kind)
        and (kind != "main" or "maintainer:write" in principal.scopes)
        for kind in ("probe", "main")
    }
    if node and result[node.kind]:
        result["binding"] = node.model_dump()
    return result


def check_operator(principal, kind, label, *, receipt=False, required=False):
    """Keep legacy offline bookkeeping. Live lanes require their exact token and label."""
    space = principal.space_id
    rules = policy.policy(space)
    grant = policy.binding(principal, rules)
    node = grant.submitter if grant else None
    if (
        not node
        and not required
        and rules
        and not getattr(rules.judge_channels, kind)
        and not any(
            g.submitter and g.submitter.label == label for g in rules.subjects.values()
        )
    ):
        return None
    if (
        not node
        or principal.auth_method != "token"
        or node.kind != kind
        or node.label != label
        or (kind == "main" and "maintainer:write" not in principal.scopes)
    ):
        policy.deny(
            space, "judge", "SUBMITTER_IDENTITY_MISMATCH", actor=principal.agent_id
        )
    if not receipt and not policy.enabled(rules, kind):
        policy.deny(space, "judge", "EXTERNAL_GATE_DISABLED", actor=principal.agent_id)
    return rules.revision, grant.approval_id, node.account_fingerprint


def dispatch_key(db, principal, sender, sub, *, probe_verified):
    """Seal exactly the checked dependency chain, intended agent, operator and purpose."""
    from app.platform.judge import _is_probe_only_run, resolve_problem_object_id
    from app.platform.probe_gate import is_main_diagnostic_run
    from app.platform.probe_isolation import get_probe_isolation_cfg

    space = sub.space_id
    if (
        principal is None
        or principal.space_id != space
        or sender is None
        or sender.space_id != space
        or sender.owner_user_id != principal.user_id
        or sender.kind != sub.target_kind
    ):
        policy.deny(space, "dispatch", "SUBMITTER_IDENTITY_MISMATCH")
    identity = check_operator(principal, sender.kind, sender.label, required=True)
    snap = db.get(OpSnapshot, sub.snapshot_id) if sub.snapshot_id else None
    run = db.get(ExperimentRun, sub.run_id) if sub.run_id else None
    probe = sender.kind == "probe"
    rollback = sub.action == "rollback_main"
    if (
        not snap
        or snap.space_id != space
        or snap.op_slug != sub.op_slug
        or sub.action not in ({"probe"} if probe else {"promote_main", "rollback_main"})
        or is_main_diagnostic_run(run)
        or (sub.run_id and not run)
        or (
            run
            and (
                run.space_id != space
                or run.op_slug != sub.op_slug
                or _is_probe_only_run(run) != probe
            )
        )
        or (not rollback and (not run or run.snapshot_id != snap.id))
    ):
        policy.deny(space, "dispatch", "LOCAL_PURPOSE_MISMATCH", category="A")

    cfg = db.scalar(
        select(OpConfig).where(
            OpConfig.space_id == space, OpConfig.op_slug == sub.op_slug
        )
    )
    state = db.scalar(
        select(OpState).where(OpState.space_id == space, OpState.op_slug == sub.op_slug)
    )
    if not cfg or not state:
        policy.deny(space, "dispatch", "INCOMPLETE_MATERIAL")
    if probe:
        iso = get_probe_isolation_cfg(cfg, session=db)
        # Legacy mode has no proof of shell lineage or similarity checks.
        if (
            not probe_verified
            or not iso.is_strict
            or iso.probe_shell_rev is None
            or not state.best_snapshot_id
        ):
            policy.deny(space, "dispatch", "PROBE_ISOLATION_REQUIRED")
    elif not rollback:
        if run.base_rev != state.base_rev:
            policy.deny(space, "dispatch", "STALE_PROMOTION")
        # Queue admission may predate a rollback, local gate reversal or quota update.
        golden = (
            db.get(OpSnapshot, state.best_snapshot_id)
            if state.best_snapshot_id
            else None
        )
        if not (
            cfg.auto_promote_main
            and not cfg.rollback_locked
            and run.guard_passed is True
            and run.accuracy_passed is True
            and run.sanitizer_passed is True
            and sender.daily_used + 1 <= sender.daily_limit - cfg.daily_reserve_count
            and golden
            and golden.space_id == space
            and golden.op_slug == sub.op_slug
            and golden.track == "main"
            and (golden.archive_sha256 or "").strip()
        ):
            policy.deny(space, "dispatch", "PROMOTION_BLOCKED")
    if sender.daily_used >= sender.daily_limit:
        policy.deny(space, "dispatch", "DAILY_LIMIT_REACHED")
    material = policy.manifest(
        db, snap, required_track="probe_shell" if probe else "main"
    )
    return digest(
        "judge-v1",
        space,
        sub.id,
        sub.action,
        sub.run_id,
        sub.op_slug,
        principal.agent_id,
        sender.id,
        identity,
        cfg.problem_id,
        resolve_problem_object_id(cfg, sub.op_slug),
        state.best_snapshot_id,
        state.base_rev,
        [iso.probe_shell_rev, (cfg.bench_profile_json or {}).get("probe_isolation")]
        if probe
        else None,
        material["material_sha256"],
    )


def active_dispatch(db, principal, row_id, *, confirm=False):
    """Authorize material reads and a single final send, never an arbitrary snapshot."""
    space = principal.space_id
    sub = db.scalar(
        select(JudgeSubmission)
        .where(JudgeSubmission.id == row_id, JudgeSubmission.space_id == space)
        .with_for_update()
    )
    attempt = db.get(ProbeAttempt, row_id)
    if (
        not sub
        or sub.queue_status != "dispatched"
        or sub.status
        or sub.submission_id
        or not sub.dispatched_at
        or not sub.submitter_id
        or not attempt
        or attempt.space_id != space
        or attempt.origin != "judge"
        or attempt.state != "uncertain"
        or attempt.actor_id != sub.submitter_id
    ):
        policy.deny(space, "dispatch", "MISSING_DISPATCH")
    sender = db.get(JudgeSubmitter, sub.submitter_id)
    # Only a dispatch sealed after the final gate has this execution key.
    key = dispatch_key(db, principal, sender, sub, probe_verified=True)
    if key != attempt.execution_key:
        policy.deny(space, "dispatch", "DISPATCH_CHANGED")
    if db.scalar(
        select(ProbeEvent.id).where(
            ProbeEvent.space_id == space,
            ProbeEvent.kind == "judge_send",
            ProbeEvent.event_key == key,
        )
    ):
        raise ApiError(
            409, "SEND_ALREADY_AUTHORIZED", "本次任务已经确认发送，请核对回执"
        )
    if confirm:
        db.add(
            ProbeEvent(
                space_id=space,
                task_id=attempt.task_id,
                revision=1,
                actor_id=principal.agent_id,
                kind="judge_send",
                event_key=key,
                payload={"submission_row_id": str(row_id), "kind": sender.kind},
            )
        )
        db.flush()
    return sub


def _sealed_attempt(db, sub):
    attempt = db.get(ProbeAttempt, sub.id)
    if not attempt or attempt.execution_key == digest("judge", sub.space_id, sub.id):
        return None
    return attempt


def _pickup_actor(db, attempt):
    return db.scalar(
        select(ProbeEvent.actor_id).where(
            ProbeEvent.space_id == attempt.space_id,
            ProbeEvent.kind == "judge_transition",
            ProbeEvent.event_key == attempt.execution_key,
        )
    )


def receipt_operator(db, principal, sender, sub):
    """Keep the legacy owner's reconciliation path separate from judge-v1 credentials."""
    attempt = _sealed_attempt(db, sub)
    if attempt is None:
        grant = policy.binding(principal, policy.policy(sub.space_id))
        if not grant or grant.role != "internal":
            policy.deny(sub.space_id, "report", "SUBMITTER_IDENTITY_MISMATCH")
        return None
    if _pickup_actor(db, attempt) != principal.agent_id:
        policy.deny(sub.space_id, "report", "SUBMITTER_IDENTITY_MISMATCH")
    return check_operator(
        principal, sender.kind, sender.label, receipt=True, required=True
    )


def require_send_receipt(db, sub, submission_id):
    """Return True for confirmed judge-v1 receipts. Old dispatches retain their contract."""
    attempt = _sealed_attempt(db, sub)
    if attempt is None:
        return False
    if not submission_id or not db.scalar(
        select(ProbeEvent.id).where(
            ProbeEvent.space_id == sub.space_id,
            ProbeEvent.kind == "judge_send",
            ProbeEvent.event_key == attempt.execution_key,
            ProbeEvent.actor_id == _pickup_actor(db, attempt),
        )
    ):
        policy.deny(sub.space_id, "report", "UNCONFIRMED_DISPATCH")
    return True
