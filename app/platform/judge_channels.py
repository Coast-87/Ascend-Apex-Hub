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
from app.platform.probe_budget import daily_used_on, reservation_fits
from app.platform.probe_plans import digest, lock_space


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
    return _operator_identity(
        principal,
        kind,
        label,
        policy.policy(principal.space_id),
        receipt=receipt,
        required=required,
    )


def _operator_identity(principal, kind, label, rules, *, receipt=False, required=False):
    """Check a loaded policy, including expiry, without accessing the policy file."""
    space = principal.space_id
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


def dispatch_key(
    db, principal, sender, sub, *, now, probe_verified=None, lock_promotion=False
):
    """Seal exactly the checked dependency chain, intended agent, operator and purpose."""
    from app.platform.judge import (
        _inspect_probe_dispatch,
        _is_probe_only_run,
        _promotion_check,
        _utcnow,
        resolve_problem_object_id,
    )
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
    probe = sender.kind == "probe"
    rollback = sub.action == "rollback_main"
    if (
        not snap
        or snap.space_id != space
        or snap.op_slug != sub.op_slug
        or sub.action not in ({"probe"} if probe else {"promote_main", "rollback_main"})
    ):
        policy.deny(space, "dispatch", "LOCAL_PURPOSE_MISMATCH", category="A")

    if lock_promotion:
        # Read the entire patch chain and recheck the deployment policy before
        # taking the shared budget lock. Only database work follows that lock.
        verified = {}
        material = policy.manifest(db, snap, required_track="main", verified=verified)
        rules = policy.policy(space)
        sender = _lock_confirmation(db, sub, sender)
        policy.lock_verified_snapshots(db, space, sub.op_slug, verified)
        now = _utcnow()

    run = (
        db.get(ExperimentRun, sub.run_id, populate_existing=lock_promotion)
        if sub.run_id
        else None
    )
    if (
        is_main_diagnostic_run(run)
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

    config = select(OpConfig).where(
        OpConfig.space_id == space, OpConfig.op_slug == sub.op_slug
    )
    if lock_promotion:
        # Hold the current configuration through reservation_fits and judge_send.
        # The reserve query cannot see a different revision from the promotion gate.
        config = config.with_for_update(read=True).execution_options(
            populate_existing=True
        )
    cfg = db.scalar(config)
    state = db.scalar(
        select(OpState)
        .where(OpState.space_id == space, OpState.op_slug == sub.op_slug)
        .execution_options(populate_existing=lock_promotion)
    )
    if not cfg or not state:
        policy.deny(space, "dispatch", "INCOMPLETE_MATERIAL")
    if probe:
        iso = get_probe_isolation_cfg(cfg, session=db)
        # Only pickup supplies a fresh verdict. Each read and confirmation
        # must check the live reference set, including unpromoted main versions.
        if probe_verified is None:
            code, _ = _inspect_probe_dispatch(db, space, sub, cfg, state)
            if code not in ("ALLOW_PROBE_B", "LEGACY"):
                policy.deny(space, "dispatch", code, actor=principal.agent_id)
            probe_verified = code == "ALLOW_PROBE_B"
        # Legacy mode has no proof of shell lineage or similarity checks.
        if (
            not probe_verified
            or not iso.is_strict
            or iso.probe_shell_rev is None
            or not state.best_snapshot_id
        ):
            policy.deny(space, "dispatch", "PROBE_ISOLATION_REQUIRED")
    elif not rollback:
        approved, _ = _promotion_check(
            db, space, run, cfg, state, sender=sender, now=now
        )
        if not approved:
            policy.deny(space, "dispatch", "PROMOTION_BLOCKED")
    if daily_used_on(sender, now) >= sender.daily_limit:
        policy.deny(space, "dispatch", "DAILY_LIMIT_REACHED")
    if lock_promotion:
        # Expiry can change while waiting for the sender, space or row locks.
        identity = _operator_identity(
            principal, sender.kind, sender.label, rules, required=True
        )
    else:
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


def _lock_confirmation(db, sub, sender):
    """Refresh the exact sender in the same node-before-space lock order as poll."""
    space = sub.space_id
    if sender is None:
        policy.deny(space, "dispatch", "MISSING_DISPATCH")
    binding = (sender.space_id, sender.kind, sender.label, sender.owner_user_id)
    sender = db.get(
        JudgeSubmitter,
        sub.submitter_id,
        with_for_update=True,
        populate_existing=True,
    )
    if not sender or binding != (
        sender.space_id,
        sender.kind,
        sender.label,
        sender.owner_user_id,
    ):
        policy.deny(space, "dispatch", "DISPATCH_CHANGED")
    lock_space(db, space)
    return sender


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
        or attempt.account_ref != str(sub.submitter_id)
        or attempt.op_slug != sub.op_slug
    ):
        policy.deny(space, "dispatch", "MISSING_DISPATCH")
    from app.platform.judge import _utcnow

    sender = db.get(JudgeSubmitter, sub.submitter_id)
    promotion = confirm and sub.action == "promote_main"
    now = _utcnow()
    key = dispatch_key(db, principal, sender, sub, now=now, lock_promotion=promotion)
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
        if not promotion:
            # Keep expensive probe comparisons outside the space lock.
            sender = _lock_confirmation(db, sub, sender)
        # Lock waits and material checks may have crossed UTC midnight.
        now = _utcnow()
        if not reservation_fits(db, sub, sender, now):
            policy.deny(
                space, "dispatch", "DISPATCH_QUOTA_CHANGED", actor=principal.agent_id
            )
        db.add(
            ProbeEvent(
                space_id=space,
                task_id=attempt.task_id,
                revision=1,
                actor_id=principal.agent_id,
                kind="judge_send",
                event_key=key,
                payload={
                    "submission_row_id": str(row_id),
                    "kind": sender.kind,
                    "period": now.date().isoformat(),
                },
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
