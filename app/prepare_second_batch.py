"""Prepare b2 for the current memberships in one administrator transaction."""

import argparse
import json
import sys

from sqlalchemy import func, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.db import create_database_engine
from app.models import AuditEvent, Membership
from app.platform import batches, facts
from app.platform.fact_models import Workspace
from app.platform.ledger_models import Operator, Submission


class PreparationError(RuntimeError):
    """A failed precondition, safe to report without any team or member data."""


def _compatible(row: Workspace) -> bool:
    # A replay after a round advance or a problem change must preserve that work.
    return (
        not row.read_only
        and row.name == "第二批"
        and row.mode == "public"
        and row.total_points == 50
        and isinstance(row.rounds, list)
        and bool(row.rounds)
        and isinstance(row.rounds[0], dict)
        and row.rounds[0].get("evaluation_round_id") == 1
        and row.rounds[0].get("public_points") == 10
    )


def _check_team(db: Session, team: Membership) -> tuple[Workspace, Workspace | None]:
    scope = facts.scope(team)
    for batch_id in ("b1", "b2"):
        batches._lock(db, team, batch_id, exclusive=True)
    rows = {
        row.batch_id: row
        for row in db.scalars(
            select(Workspace)
            .filter_by(**scope)
            .where(Workspace.batch_id.in_(("b1", "b2")))
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    }
    if "b1" not in rows:
        raise PreparationError("有空间缺少第一批工作台，已取消切换")
    first, second = rows["b1"], rows.get("b2")
    if second is not None:
        if not _compatible(second):
            raise PreparationError("已有第二批配置冲突，已取消切换")
        if not first.read_only and (
            (second.cookie_expiry and second.cookie_expiry != first.cookie_expiry)
            or (second.last_warning and second.last_warning != first.last_warning)
        ):
            raise PreparationError("第二批已有不同的共享告警记录，已取消切换")
    if db.scalar(
        select(Submission.id)
        .filter_by(**scope, batch_id="b1")
        # An accepted receipt without a score is final but still needs a
        # follow-up report. Archiving would close that write path.
        .where((Submission.status == "pending") | (Submission.result == "UNSCORED"))
        .limit(1)
    ):
        raise PreparationError("第一批仍有未结算提测或缺分回执，请先完成对账和补分")
    if db.scalar(
        select(Operator.id)
        .filter_by(**scope, batch_id="b1")
        .where(Operator.expires_at > func.clock_timestamp())
        .limit(1)
    ):
        raise PreparationError("第一批仍有有效写锁，请先完成交接")
    return first, second


def prepare_second_batch(
    db: Session, *, apply: bool = False, expected_teams: int | None = None
) -> dict:
    """Check every pair before making changes. The caller owns the transaction."""
    # Keep the roster fixed from the count check through commit. The same lock
    # order across runs also serializes concurrent preparations at the first team.
    db.execute(text("LOCK TABLE memberships IN SHARE MODE"))
    teams = db.scalars(
        select(Membership).order_by(Membership.space_id, Membership.team_id)
    ).all()
    if not teams or (expected_teams is not None and len(teams) != expected_teams):
        raise PreparationError(f"空间数量不符合预期，实际为 {len(teams)}，已取消切换")
    plans = [_check_team(db, team) for team in teams]
    summary = dict(
        dry_run=not apply,
        teams=len(teams),
        create_b2=sum(second is None for _, second in plans),
        archive_b1=sum(not first.read_only for first, _ in plans),
    )
    if apply:
        for first, second in plans:
            create = second is None
            if first.read_only and not create:
                continue
            scope = facts.scope(first)
            if second is None:
                second = Workspace(
                    **scope,
                    batch_id="b2",
                    name="第二批",
                    mode="public",
                    total_points=50,
                    rounds=[batches._round(1, "初始阶段", 10)],
                )
                db.add(second)
            # Transfer only the shared alert window. Its original values stay
            # on the archived row, so a replay must never copy them back again.
            second.cookie_expiry = dict(first.cookie_expiry)
            second.last_warning = first.last_warning
            db.add(
                AuditEvent(
                    **scope,
                    action="batch.prepare_second",
                    entity_id=first.id,
                    details={"archive_b1": not first.read_only, "create_b2": create},
                )
            )
            first.read_only = True
        db.flush()
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(
        description="预检或执行第二批切换", allow_abbrev=False
    )
    parser.add_argument("--apply", action="store_true", help="预检通过后执行切换")
    parser.add_argument("--expected-teams", type=int, help="要求空间总数与此值一致")
    args = parser.parse_args()
    try:
        engine = create_database_engine()
        try:
            with Session(engine) as db, db.begin():
                db.execute(text("SET LOCAL lock_timeout = '5s'"))
                summary = prepare_second_batch(
                    db, apply=args.apply, expected_teams=args.expected_teams
                )
        finally:
            engine.dispose()
    except PreparationError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except (SQLAlchemyError, ValueError):
        print("数据库操作失败，请检查管理员连接、迁移版本和事务锁", file=sys.stderr)
        return 1
    print(json.dumps(summary, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
