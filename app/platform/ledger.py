"""Transactional V3 ledger shared by REST, MCP and the local submission gateway.

Callers own the transaction. Lock order is policy -> operator -> submission. A
pending reservation pins the main lineage even if the editor lease later expires:
only the reserving agent can settle that already-approved platform write.
"""

import hashlib
import io
import json
import math
import re
import zipfile
from datetime import timedelta
from pathlib import PurePosixPath
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import func, or_, select, text
from sqlalchemy.dialects.postgresql import insert

from app.errors import ApiError
from app.platform.fact_models import Workspace
from app.platform.ledger_models import (
    LedgerAudit,
    LedgerPolicy,
    Operator,
    SourceGrant,
    Submission,
)

_DEFAULTS = dict(
    lock_minutes=30,
    daily_main=100,
    daily_probe=100,
    recovery_reserve=3,
    cutoff_locked=False,
)
KINDS = ("first", "retest", "retry", "restore")
TRACKS = ("main", "probe")


def _team(p):
    return {"space_id": p.space_id, "team_id": p.team_id}


def _batch(p):
    return {**_team(p), "batch_id": p.batch_id}


def _problem(p, op_slug, problem_version_id=None):
    """Resolve a team-local problem revision. Historical reads must be explicit."""
    slug = _slug(op_slug)
    current = p.problem_versions.get(slug, 1)
    version = current if problem_version_id is None else problem_version_id
    if not 1 <= version <= current:
        raise ApiError(404, "UNKNOWN_VERSION", "本批次不存在指定题目版本")
    return dict(op_slug=slug, problem_version_id=version)


def _context(row):
    return dict(
        batch_id=row.batch_id,
        problem_version_id=row.problem_version_id,
        evaluation_round_id=row.evaluation_round_id,
    )


def _rows(model, p):
    return select(model).filter_by(**_batch(p))


def _name(p):
    return (p.display_name or p.username or str(p.agent_id)[:8])[:128]


def _now(db):
    # PostgreSQL now() is the transaction start time, possibly before a lock wait.
    return db.scalar(select(func.clock_timestamp()))


def _locked(db, p, model, **key):
    values = {**_team(p), **key}
    db.execute(
        insert(model)
        .values(**values)
        .on_conflict_do_nothing(index_elements=list(values))
    )
    return db.scalars(
        select(model)
        .filter_by(**values)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).one()


def _slug(op_slug):
    if not isinstance(op_slug, str) or not re.fullmatch(
        r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,79}", op_slug
    ):
        raise ApiError(422, "INVALID_OPERATOR", "算子名称无效")
    return op_slug


def _operator(db, p, op_slug, problem_version_id=None):
    return _locked(
        db, p, Operator, batch_id=p.batch_id, **_problem(p, op_slug, problem_version_id)
    )


def audit(
    session,
    principal,
    action,
    op_slug=None,
    detail="",
    *,
    entry=None,
    problem_version_id=None,
):
    # The status Worker only has INSERT on the audit log, never SELECT/RETURNING.
    context = (
        _context(entry)
        if entry
        else dict(
            batch_id=principal.batch_id,
            problem_version_id=problem_version_id
            or principal.problem_versions.get(op_slug, 1),
            evaluation_round_id=principal.evaluation_round_id,
        )
    )
    session.execute(
        insert(LedgerAudit.__table__).values(
            id=uuid4(),
            **_team(principal),
            **context,
            action=action,
            op_slug=op_slug,
            actor=_name(principal),
            actor_id=principal.agent_id,
            detail=str(detail)[:4096],
            entry_id=entry.id if entry else None,
            submission_id=entry.submission_id if entry else None,
            created_at=func.clock_timestamp(),
        )
    )


def _audit_item(row):
    return dict(
        **_context(row),
        id=str(row.id),
        action=row.action,
        actor=row.actor,
        actor_id=str(row.actor_id),
        op_slug=row.op_slug,
        detail=row.detail,
        submission_id=row.submission_id,
        created_at=row.created_at.isoformat(),
    )


def recent_audits(
    session,
    principal,
    action=None,
    op_slug=None,
    submission_id=None,
    limit=100,
    *,
    problem_version_id=None,
    evaluation_round_id=None,
    all_versions=False,
):
    query = _rows(LedgerAudit, principal)
    if action is not None:
        query = query.where(
            LedgerAudit.action.in_([action] if isinstance(action, str) else action)
        )
    if op_slug:
        query = query.filter_by(op_slug=op_slug)
        if not all_versions and not submission_id and problem_version_id is None:
            problem_version_id = principal.problem_versions.get(op_slug, 1)
    if problem_version_id is not None:
        query = query.filter_by(problem_version_id=problem_version_id)
    if evaluation_round_id is not None:
        query = query.filter_by(evaluation_round_id=evaluation_round_id)
    if submission_id:
        query = query.filter_by(entry_id=_find(session, principal, submission_id).id)
    return [
        _audit_item(row)
        for row in session.scalars(
            query.order_by(LedgerAudit.created_at.desc()).limit(limit)
        )
    ]


def policy(session, principal):
    row = session.scalar(select(LedgerPolicy).filter_by(**_team(principal)))
    return {key: getattr(row, key, default) for key, default in _DEFAULTS.items()}


def update_policy(session, principal, **values):
    if values["recovery_reserve"] > values["daily_main"]:
        raise ApiError(422, "INVALID_RESERVE", "恢复预留不得大于主号总配额")
    row = _locked(session, principal, LedgerPolicy)
    for key in _DEFAULTS:
        setattr(row, key, values[key])
    audit(session, principal, "policy_updated", detail=json.dumps(values))
    return policy(session, principal)


def quota(session, principal):
    config = policy(session, principal)
    start = (
        _now(session)
        .astimezone(ZoneInfo("Asia/Shanghai"))
        .replace(hour=0, minute=0, second=0, microsecond=0)
    )
    rows = session.execute(
        select(Submission.track, Submission.kind, Submission.status, func.count())
        .filter_by(**_team(principal))
        .where(
            Submission.created_at >= start,
            Submission.created_at < start + timedelta(days=1),
            Submission.result.is_distinct_from("SUBMIT_ERROR"),
        )
        .group_by(Submission.track, Submission.kind, Submission.status)
    )
    totals = {track: dict.fromkeys((*KINDS, "used", "pending"), 0) for track in TRACKS}
    for track, kind, status, count in rows:
        totals[track][kind] += count
        totals[track]["used"] += count
        if status == "pending":
            totals[track]["pending"] += count
    for track, total in totals.items():
        total["limit"] = config[f"daily_{track}"]
        total["remaining"] = max(0, total["limit"] - total["used"])
    return dict(
        **totals,
        date=start.date().isoformat(),
        recovery_reserve=config["recovery_reserve"],
        cutoff_locked=config["cutoff_locked"],
    )


def _version(row):
    if row is None:
        return None
    return dict(
        **_context(row),
        id=str(row.id),
        rev=row.rev,
        op_slug=row.op_slug,
        track=row.track,
        kind=row.kind,
        status=row.status,
        result=row.result,
        score=row.score,
        submission_id=row.submission_id,
        sha256=row.sha256,
        created_at=row.created_at.isoformat(),
        finalized_at=row.finalized_at.isoformat() if row.finalized_at else None,
        actor=row.actor,
        parent_rev=row.parent_rev,
        git_parent=row.git_parent,
    )


def submissions(
    session, principal, *, limit=100, offset=0, all_versions=False, **filters
):
    if (slug := filters.get("op_slug")) and not (
        all_versions
        or filters.get("submission_id")
        or filters.get("problem_version_id")
    ):
        filters["problem_version_id"] = principal.problem_versions.get(slug, 1)
    query = _rows(Submission, principal).filter_by(
        **{k: v for k, v in filters.items() if v}
    )
    return [
        _version(row)
        for row in session.scalars(
            query.order_by(Submission.created_at.desc(), Submission.id)
            .offset(offset)
            .limit(limit)
        )
    ]


def _entry(db, p, key):
    return db.scalars(_rows(Submission, p).filter_by(id=key)).one() if key else None


def _find(db, p, key):
    key = str(key)
    criterion = Submission.submission_id == key
    try:
        criterion = or_(criterion, Submission.id == UUID(key))
    except ValueError:
        pass
    rows = db.scalars(_rows(Submission, p).where(criterion)).all()
    if len(rows) != 1:
        raise ApiError(404, "SUBMISSION_NOT_FOUND", "未找到唯一的提测记录")
    return rows[0]


def _authored(p, row):
    return row and (
        row.actor_id == p.agent_id
        or (p.user_id is not None and p.user_id == row.author_id)
    )


def _grants(db, p):
    if p.user_id is None:
        return set()
    return set(
        db.execute(
            select(SourceGrant.op_slug, SourceGrant.problem_version_id).filter_by(
                **_batch(p), user_id=p.user_id
            )
        )
    )


def _mine(state, p):
    return state.holder_id == p.agent_id or (
        state.web_owner is not None
        and state.web_owner == p.user_id
        and state.delegated_agent == p.agent_id
    )


def _current_score(p, entry):
    if entry is not None and entry.evaluation_round_id == p.evaluation_round_id:
        return entry.score
    return None


def _needs_recalibration(p, golden):
    return golden is not None and golden.evaluation_round_id != p.evaluation_round_id


def _eligible(p, latest, golden):
    if (
        not latest
        or latest.status != "final"
        or latest.result != "AC"
        or _current_score(p, latest) is None
    ):
        return False
    if not golden:
        return True
    if _needs_recalibration(p, golden):
        # Only an explicit retest of these exact bytes establishes a new baseline.
        return latest.kind in {"retest", "restore"} and latest.sha256 == golden.sha256
    return latest.sha256 != golden.sha256 and latest.score >= golden.score


def _views(db, p, operators):
    ids = {
        key
        for op in operators
        for key in (op.latest_id, op.golden_id, op.previous_golden_id, op.pending_id)
        if key
    }
    entries = (
        {
            r.id: r
            for r in db.scalars(_rows(Submission, p).where(Submission.id.in_(ids)))
        }
        if ids
        else {}
    )
    grants = _grants(db, p)
    now = _now(db)
    for op in operators:
        historical = op.problem_version_id != p.problem_versions.get(op.op_slug, 1)
        lock = None
        if not historical and op.expires_at and op.expires_at > now:
            mine = _mine(op, p)
            lock = dict(
                id=str(op.lock_id) if mine else None,
                mine=mine,
                holder=op.holder_name,
                expires_at=op.expires_at.isoformat(),
            )
        golden = entries.get(op.golden_id)
        latest = entries.get(op.latest_id)
        yield dict(
            batch_id=p.batch_id,
            problem_version_id=op.problem_version_id,
            evaluation_round_id=p.evaluation_round_id,
            historical_version=historical,
            needs_recalibration=not historical and _needs_recalibration(p, golden),
            comparable_golden_score=None if historical else _current_score(p, golden),
            comparable_latest_score=None if historical else _current_score(p, latest),
            can_promote=not historical
            and not op.pending_id
            and _eligible(p, latest, golden),
            op_slug=op.op_slug,
            latest=_version(latest),
            golden=_version(golden),
            previous_golden=_version(entries.get(op.previous_golden_id)),
            pending=_version(entries.get(op.pending_id)),
            lock=lock,
            expected_parent_rev=latest.rev if latest else 0,
            golden_sha256=golden.sha256 if golden else None,
            can_read_source=bool(
                _authored(p, golden or latest)
                or (op.op_slug, op.problem_version_id) in grants
            ),
        )


def list_ops(session, principal):
    ops = [
        op
        for op in session.scalars(_rows(Operator, principal).order_by(Operator.op_slug))
        if op.problem_version_id == principal.problem_versions.get(op.op_slug, 1)
    ]
    return list(_views(session, principal, ops))


def overview(session, principal, op_slug, problem_version_id=None):
    problem = _problem(principal, op_slug, problem_version_id)
    op = session.scalar(_rows(Operator, principal).filter_by(**problem))
    view = next(_views(session, principal, [op or Operator(**problem)]))
    if view["historical_version"]:
        key = f"{op_slug}:{view['problem_version_id']}"
        view["note"] = (
            session.scalar(
                select(Workspace.notes[key].astext).filter_by(
                    **_team(principal), batch_id=principal.batch_id
                )
            )
            or ""
        )
    return view


def _parent(db, p, op, expected_parent_rev, golden_sha256):
    latest = _entry(db, p, op.latest_id)
    golden = _entry(db, p, op.golden_id)
    if (
        type(expected_parent_rev) is not int
        or expected_parent_rev != (latest.rev if latest else 0)
        or golden_sha256 != (golden.sha256 if golden else None)
    ):
        raise ApiError(409, "STALE_PARENT", "主线或黄金版本已变化，请重新同步")
    return latest, golden


def _require_lock(db, p, op, lock_id, *, dispatch=False):
    # Only a browser that owns this lease can pass its opaque id to the CLI.
    # Other tokens of the same user cannot discover or release an unbound lease.
    may_delegate = (
        dispatch
        and op.web_owner is not None
        and op.web_owner == p.user_id
        and op.delegated_agent is None
    )
    if (
        not op.expires_at
        or op.expires_at <= _now(db)
        or not (_mine(op, p) or may_delegate)
        or str(lock_id) != str(op.lock_id)
    ):
        raise ApiError(409, "WRITE_LOCK_REQUIRED", "需要本人有效的单题写锁")


def _no_pending(op):
    if op.pending_id is not None:
        raise ApiError(409, "SUBMISSION_PENDING", "有尚未结算的提测，请先补齐回执")


def _renew(db, p, op):
    op.expires_at = _now(db) + timedelta(minutes=policy(db, p)["lock_minutes"])


def claim(session, principal, op_slug, expected_parent_rev, golden_sha256):
    op = _operator(session, principal, op_slug)
    _parent(session, principal, op, expected_parent_rev, golden_sha256)
    if op.expires_at and op.expires_at > _now(session):
        raise ApiError(409, "WRITE_LOCK_HELD", "本题已有写锁")
    op.lock_id = uuid4()
    op.holder_id = principal.agent_id
    op.holder_name = _name(principal)
    op.web_owner = principal.user_id if principal.auth_method == "session" else None
    op.delegated_agent = None
    _renew(session, principal, op)
    audit(session, principal, "lock_claimed", op_slug)
    return overview(session, principal, op_slug)


def heartbeat(session, principal, op_slug, lock_id):
    op = _operator(session, principal, op_slug)
    _require_lock(session, principal, op, lock_id)
    _renew(session, principal, op)
    return overview(session, principal, op_slug)


def release(session, principal, op_slug, lock_id, handoff):
    if (
        not handoff.strip()
        or len(handoff.splitlines()) > 10
        or len(handoff) > 2000
        or "\x00" in handoff
    ):
        raise ApiError(422, "INVALID_HANDOFF", "交接卡需 1–10 行，最多 2000 字")
    op = _operator(session, principal, op_slug)
    _require_lock(session, principal, op, lock_id)
    op.lock_id = None
    op.holder_id = None
    op.holder_name = None
    op.web_owner = None
    op.delegated_agent = None
    op.expires_at = None
    audit(session, principal, "handoff", op_slug, handoff.strip())
    return overview(session, principal, op_slug)


def promote(session, principal, op_slug, lock_id, expected_parent_rev, golden_sha256):
    op = _operator(session, principal, op_slug)
    _require_lock(session, principal, op, lock_id)
    _no_pending(op)
    latest, golden = _parent(session, principal, op, expected_parent_rev, golden_sha256)
    recalibrate = _needs_recalibration(principal, golden)
    if not _eligible(principal, latest, golden):
        if recalibrate:
            raise ApiError(
                409,
                "RECALIBRATION_REQUIRED",
                "请在当前评测阶段复测或恢复原黄金版，取得 AC 和分数后显式校准",
            )
        raise ApiError(
            409, "GOLDEN_NOT_ELIGIBLE", "仅允许验收本阶段未退化且不同于黄金版的 AC 提交"
        )
    # Recalibration replaces only the measured result, not the previous safe source.
    if not recalibrate:
        op.previous_golden_id = op.golden_id
    op.golden_id = latest.id
    audit(
        session,
        principal,
        "golden_recalibrated" if recalibrate else "golden_promoted",
        op_slug,
        f"rev {latest.rev} · {latest.score:g}",
        entry=latest,
    )
    return overview(session, principal, op_slug)


def check_submission(
    session,
    principal,
    *,
    op_slug,
    track,
    kind,
    lock_id=None,
    expected_parent_rev=None,
    golden_sha256=None,
):
    """Pin the cross-track history and quota before performing the isolation check."""
    _slug(op_slug)
    if (
        track not in TRACKS
        or kind not in KINDS
        or (kind == "restore" and track != "main")
    ):
        raise ApiError(422, "INVALID_SUBMISSION", "轨道或提测类型无效")
    config = _locked(session, principal, LedgerPolicy)
    if track == "main":
        op = _operator(session, principal, op_slug)
        _require_lock(session, principal, op, lock_id, dispatch=True)
        _no_pending(op)
        _, golden = _parent(session, principal, op, expected_parent_rev, golden_sha256)
        if kind == "restore" and not golden:
            raise ApiError(409, "NO_GOLDEN", "尚无可恢复黄金版")
    if config.cutoff_locked and kind != "restore":
        raise ApiError(409, "CUTOFF_LOCKED", "已启用截榜保护，仅允许恢复")
    reserve_count = (
        config.recovery_reserve if track == "main" and kind != "restore" else 0
    )
    if quota(session, principal)[track]["remaining"] <= reserve_count:
        raise ApiError(409, "QUOTA_EXHAUSTED", "今日可用配额已耗尽或已为恢复预留")


def _canonical(value):
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def _digest(files):
    return hashlib.sha256(_canonical(files)).hexdigest()


def _validate_files(files):
    if not files or not all(isinstance(v, str) for v in files.values()):
        raise ApiError(422, "EMPTY_SNAPSHOT", "请提供完整源码")
    for path in files:
        parsed = PurePosixPath(path)
        if (
            not parsed.parts
            or parsed.is_absolute()
            or ".." in parsed.parts
            or str(parsed) != path
            or any(c in path for c in ("\\", ":", "\x00"))
        ):
            raise ApiError(422, "INVALID_PATH", "源码路径无效")


def reserve(
    session,
    principal,
    *,
    op_slug,
    track,
    kind,
    request_id,
    files,
    git_parent,
    tests,
    lock_id=None,
    expected_parent_rev=None,
    golden_sha256=None,
):
    _validate_files(files)
    check_submission(
        session,
        principal,
        op_slug=op_slug,
        track=track,
        kind=kind,
        lock_id=lock_id,
        expected_parent_rev=expected_parent_rev,
        golden_sha256=golden_sha256,
    )
    # Receipt and request IDs remain unique across the team, just like the quota.
    if session.scalar(
        select(Submission.id).filter_by(**_team(principal), request_id=request_id)
    ):
        raise ApiError(409, "REQUEST_ALREADY_RESERVED", "重复请求，请核对原提测流水")
    op = _operator(session, principal, op_slug)
    digest = _digest(files)
    if kind == "restore" and digest != golden_sha256:
        raise ApiError(409, "RESTORE_MISMATCH", "恢复材料与黄金版本不一致")
    if kind == "restore":
        golden = _entry(session, principal, op.golden_id)
        tests = {
            **tests,
            "restore_from": golden.submission_id,
            "golden_tests": _public_tests(golden),
        }
    rev = (
        session.scalar(
            select(func.max(Submission.rev)).filter_by(
                **_batch(principal), **_problem(principal, op_slug), track=track
            )
        )
        or 0
    )
    entry = Submission(
        **_batch(principal),
        **_problem(principal, op_slug),
        evaluation_round_id=principal.evaluation_round_id,
        request_id=request_id,
        track=track,
        kind=kind,
        actor_id=principal.agent_id,
        author_id=principal.user_id,
        actor=_name(principal),
        rev=rev + 1,
        parent_rev=expected_parent_rev if track == "main" else None,
        golden_sha256=golden_sha256 if track == "main" else None,
        git_parent=git_parent,
        sha256=digest,
        files=files,
        tests=tests,
        created_at=_now(session),
    )
    session.add(entry)
    session.flush()
    if track == "main":
        op.pending_id = entry.id
        if op.web_owner and principal.agent_id != op.holder_id:
            op.delegated_agent = principal.agent_id
    audit(session, principal, "submission_reserved", op_slug, kind, entry=entry)
    return _version(entry)


def _reserved(db, p, id):
    row = db.scalar(_rows(Submission, p).filter_by(id=id, actor_id=p.agent_id))
    if row is None:
        raise ApiError(404, "RESERVATION_NOT_FOUND", "未找到本人预扣流水")
    return row


def get_reserved(session, principal, id):
    row = _reserved(session, principal, id)
    return {**_version(row), "tests": row.tests}


def report(session, principal, *, id, submission_id, result, score, receipt):
    """Accept retries only for byte-equivalent JSON receipts and the original caller."""
    if not result or (score is not None and not math.isfinite(score)):
        raise ApiError(422, "INVALID_RECEIPT", "回执格式无效")
    if not submission_id and result != "SUBMIT_ERROR":
        raise ApiError(422, "MISSING_SUBMISSION_ID", "缺少平台提交 ID")
    submission_id = submission_id or None
    _locked(session, principal, LedgerPolicy)
    row = _reserved(session, principal, id)
    op = _operator(session, principal, row.op_slug, row.problem_version_id)
    session.refresh(row, with_for_update=True)
    # A delayed leaderboard score may complete the same verified Pass receipt
    # once. It cannot move any pointer or unlock a subsequent submission.
    if (
        row.result == "UNSCORED"
        and row.status == "final"
        and row.score is None
        and row.submission_id == submission_id
        and result == "AC"
        and score is not None
        and score >= 0
        and receipt.get("score") == score
        and _canonical({**row.receipt, "score": None})
        == _canonical({**receipt, "score": None})
    ):
        row.result, row.score, row.receipt = result, score, receipt
        audit(session, principal, "score_recorded", row.op_slug, str(score), entry=row)
        return _version(row)
    if row.status == "final" or row.result == result:
        if (
            row.submission_id == submission_id
            and row.result == result
            and row.score == score
            and _canonical(row.receipt) == _canonical(receipt)
        ):
            return _version(row)
        raise ApiError(409, "RECEIPT_CONFLICT", "回放与原回执不一致")
    if (
        row.problem_version_id != principal.problem_versions.get(row.op_slug, 1)
        or row.evaluation_round_id != principal.evaluation_round_id
    ):
        raise ApiError(
            409,
            "RESERVATION_CLOSED",
            "预扣所属题目版本或评测阶段已变化，请先核对原流水",
        )
    if row.submission_id and (
        row.submission_id != submission_id or result == "SUBMIT_ERROR"
    ):
        raise ApiError(409, "RECEIPT_CONFLICT", "不得替换平台提交 ID 或撤销已计费流水")
    if submission_id and session.scalar(
        select(Submission.id)
        .filter_by(**_team(principal), submission_id=submission_id)
        .where(Submission.id != row.id)
    ):
        raise ApiError(409, "DUPLICATE_SUBMISSION_ID", "平台提交 ID 已入账")
    if row.track == "main" and row.id != op.pending_id:
        raise ApiError(409, "RESERVATION_CLOSED", "预扣流水已关闭")
    row.submission_id = submission_id
    row.result = result
    row.receipt = receipt
    row.score = score
    if result != "PENDING":
        row.status = "final"
        row.finalized_at = _now(session)
    if row.track == "main":
        if result != "SUBMIT_ERROR":
            op.latest_id = row.id
        if row.status == "final":
            op.pending_id = None
        if row.kind == "restore" and result == "AC":
            audit(
                session,
                principal,
                "golden_restored",
                row.op_slug,
                f"rev {row.rev}",
                entry=row,
            )
    audit(session, principal, "receipt_recorded", row.op_slug, result, entry=row)
    return _version(row)


def list_grants(session, principal, op_slug=None, problem_version_id=None):
    query = _rows(SourceGrant, principal)
    if op_slug:
        query = query.filter_by(op_slug=op_slug)
    if problem_version_id is not None:
        query = query.filter_by(problem_version_id=problem_version_id)
    return [
        dict(
            op_slug=row.op_slug,
            user_id=str(row.user_id),
            batch_id=row.batch_id,
            problem_version_id=row.problem_version_id,
        )
        for row in session.scalars(query)
        if problem_version_id is not None
        or row.problem_version_id == principal.problem_versions.get(row.op_slug, 1)
    ]


def grant(session, principal, op_slug, user_id, allowed, problem_version_id=None):
    op = _operator(session, principal, op_slug, problem_version_id)
    members = session.scalar(text("SELECT hub_list_team_accounts()")) or []
    if not any(
        str(user_id) == str(row["user_id"]) and (not allowed or not row["disabled_at"])
        for row in members
    ):
        raise ApiError(404, "MEMBER_NOT_FOUND", "未找到目标战队成员")
    key = dict(
        op_slug=op_slug, problem_version_id=op.problem_version_id, user_id=user_id
    )
    row = session.scalar(_rows(SourceGrant, principal).filter_by(**key))
    if allowed and not row:
        session.add(SourceGrant(**_batch(principal), **key))
    elif row and not allowed:
        session.delete(row)
    audit(
        session,
        principal,
        "source_granted" if allowed else "source_revoked",
        op_slug,
        str(user_id),
        problem_version_id=op.problem_version_id,
    )
    return dict(
        op_slug=op_slug,
        user_id=str(user_id),
        allowed=allowed,
        batch_id=op.batch_id,
        problem_version_id=op.problem_version_id,
    )


def _may_read(db, p, row):
    return bool(
        _authored(p, row) or (row.op_slug, row.problem_version_id) in _grants(db, p)
    )


def _read(db, p, row, action):
    # Holding a lease alone never confers access to another person's materials.
    if not _may_read(db, p, row):
        raise ApiError(403, "SOURCE_FORBIDDEN", "仅提交负责人或本题授权成员可读取源码")
    files = row.files
    if _digest(files) != row.sha256:
        raise ApiError(409, "SNAPSHOT_MISMATCH", "源码快照校验失败")
    audit(db, p, action, row.op_slug, entry=row)
    return files


def golden_files(session, principal, op_slug):
    op = session.scalar(
        _rows(Operator, principal).filter_by(**_problem(principal, op_slug))
    )
    if not op or not op.golden_id:
        raise ApiError(409, "NO_GOLDEN", "尚无可恢复黄金版")
    return _read(
        session, principal, _entry(session, principal, op.golden_id), "source_read"
    )


def source(session, principal, id):
    row = _find(session, principal, id)
    return dict(
        **_context(row),
        files=_read(session, principal, row, "source_read"),
        sha256=row.sha256,
    )


def _public_tests(row):
    return {
        key: value
        for key, value in row.tests.items()
        if key not in {"_approval", "_reservation"}
    }


def export_evidence(session, principal, id):
    row = _find(session, principal, id)
    files = _read(session, principal, row, "source_exported")
    parent = None
    if row.parent_rev:
        parent = session.scalars(
            _rows(Submission, principal).filter_by(
                op_slug=row.op_slug,
                problem_version_id=row.problem_version_id,
                track=row.track,
                rev=row.parent_rev,
            )
        ).one()
    audits = session.scalars(
        _rows(LedgerAudit, principal)
        .filter_by(entry_id=row.id)
        .order_by(LedgerAudit.created_at)
    )
    manifest = {
        **_version(row),
        "parent": _version(parent),
        "golden_sha256": row.golden_sha256,
        "request_id": str(row.request_id),
        "actor_id": str(row.actor_id),
        "author_id": str(row.author_id) if row.author_id else None,
        "file_sha256": {
            path: hashlib.sha256(data.encode()).hexdigest()
            for path, data in files.items()
        },
    }
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("manifest.json", _canonical(manifest))
        archive.writestr(
            "tests.json",
            _canonical(_public_tests(row)),
        )
        archive.writestr("receipt.json", _canonical(row.receipt))
        archive.writestr("audit.json", _canonical([_audit_item(a) for a in audits]))
        for path, content in files.items():
            archive.writestr(f"source/{path}", content.encode())
    return data.getvalue()


def audit_access_denial(session, principal, id, code):
    row = _find(session, principal, id)
    audit(session, principal, "source_denied", row.op_slug, code, entry=row)


def can_read(session, principal, id):
    row = _find(session, principal, id)
    return _may_read(session, principal, row)
