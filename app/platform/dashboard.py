"""Small read models for the landing page's review queue and hardware meter."""

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from app.platform.compute import NODE_HEARTBEAT_TIMEOUT_SECONDS
from app.platform.models import CommandCenterTask, NpuNode


def _work_orders(session: Session, space_id: UUID, now: datetime) -> dict[str, Any]:
    # The board assigns work to agents. Reviews are shared by the team's
    # maintainers, and a display name is not a reliable user identifier.
    task = CommandCenterTask
    verified = task.status == "verified"
    approval = and_(
        task.status == "proposed",
        task.approval_status == "pending",
        or_(task.expires_at.is_(None), task.expires_at > now),
    )
    # completed_at is null for active orders. Show the most recent verifications
    # and the highest-priority open reviews, counted in the same snapshot.
    rows = (
        select(
            task.id,
            task.op_slug,
            task.title,
            task.status,
            task.approval_status,
            task.created_by,
            task.updated_at,
            task.completed_at,
            func.count().over(partition_by=verified).label("total"),
            func.row_number()
            .over(
                partition_by=verified,
                order_by=(
                    task.completed_at.desc().nulls_last(),
                    task.priority.desc(),
                    task.created_at.desc(),
                    task.id,
                ),
            )
            .label("position"),
        )
        .where(
            task.space_id == space_id,
            or_(approval, task.status == "waiting_evidence", verified),
        )
        .subquery()
    )
    top = select(rows).where(rows.c.position <= 3).order_by(rows.c.position)
    lanes = {key: {"total": 0, "items": []} for key in ("pending", "completed")}
    for row in session.execute(top).mappings():
        lane = lanes["completed" if row["status"] == "verified" else "pending"]
        item = dict(row)
        item.pop("position")
        lane["total"] = item.pop("total")
        lane["items"].append(item)
    return lanes


def dashboard_summary(
    session: Session, space_id: UUID, *, can_review: bool
) -> dict[str, Any]:
    now = datetime.now(UTC)
    heartbeat_cutoff = now - timedelta(seconds=NODE_HEARTBEAT_TIMEOUT_SECONDS)
    # Edge reports names like Ascend910B2 and 910B4-1. Unknown models still
    # count toward the general NPU pool in /workflow/overview, never as 910B.
    chips = session.execute(
        select(
            func.count().label("total"),
            func.count()
            .filter(
                NpuNode.status.in_(("online", "busy")),
                NpuNode.last_heartbeat >= heartbeat_cutoff,
            )
            .label("online"),
        ).where(
            NpuNode.space_id == space_id,
            func.btrim(NpuNode.soc_info_json["soc_name"].astext).regexp_match(
                r"^(Ascend[ _-]?)?910B([0-9]+(-[0-9]+)?)?$", flags="i"
            ),
        )
    ).one()
    return {
        "can_review": can_review,
        "npu_910b": {"total": chips.total, "online": chips.online},
        **_work_orders(session, space_id, now),
    }
