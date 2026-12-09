from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.auth import Principal, require_scope
from app.db import get_session
from app.governance.verification import VerificationTask
from app.models import (
    AuditEvent,
    DistillationBatch,
    Evidence,
    Job,
    Proposal,
    Space,
    Team,
)

router = APIRouter(prefix="/api/v1", tags=["flow"])


@router.get("/flow")
def flow_status(
    session: Annotated[Session, Depends(get_session)],
    principal: Annotated[Principal, Depends(require_scope("knowledge:read"))],
):
    owner = {"space_id": principal.space_id, "team_id": principal.team_id}
    batches, evidence, active_governance_leases = session.execute(
        select(
            select(func.count())
            .select_from(DistillationBatch)
            .filter_by(**owner)
            .scalar_subquery(),
            select(func.count())
            .select_from(Evidence)
            .filter_by(**owner)
            .scalar_subquery(),
            select(func.count())
            .select_from(Job)
            .filter_by(**owner, status="running")
            .where(Job.lease_until > func.now())
            .scalar_subquery(),
        )
    ).one()
    proposals = {
        state: count
        for state, count in session.execute(
            select(Proposal.status, func.count())
            .filter_by(**owner)
            .group_by(Proposal.status)
        )
    }
    verification = {
        state: count
        for state, count in session.execute(
            select(VerificationTask.status, func.count())
            .filter_by(**owner)
            .group_by(VerificationTask.status)
        )
    }
    return {
        "batches": batches,
        "evidence": evidence,
        "active_governance_leases": active_governance_leases,
        "proposals": proposals,
        "verification": verification,
    }


@router.get("/activity")
def team_activity(
    session: Annotated[Session, Depends(get_session)],
    principal: Annotated[Principal, Depends(require_scope("knowledge:read"))],
):
    owner = {"space_id": principal.space_id, "team_id": principal.team_id}
    space_slug = session.scalar(
        select(Space.slug).where(Space.id == principal.space_id)
    )
    team_slug = session.scalar(select(Team.slug).where(Team.id == principal.team_id))

    title_expr = func.left(
        func.coalesce(
            Proposal.payload["claim"]["statement"].as_string(),
            Proposal.payload["family"]["display_name"].as_string(),
        ),
        160,
    )

    running_jobs = session.execute(
        select(
            Job.id.label("id"),
            Job.proposal_id.label("proposal_id"),
            Job.status.label("status"),
            Job.attempts.label("attempts"),
            Job.max_attempts.label("max_attempts"),
            Job.lease_until.label("lease_until"),
            Job.created_at.label("created_at"),
            Proposal.actor_id.label("actor_id"),
            Proposal.payload["operation"].as_string().label("operation"),
            Proposal.payload["claim"]["subject"].as_string().label("subject"),
            title_expr.label("title"),
        )
        .join(
            Proposal,
            (Proposal.space_id == Job.space_id)
            & (Proposal.team_id == Job.team_id)
            & (Proposal.id == Job.proposal_id),
        )
        .where(
            Job.space_id == principal.space_id,
            Job.team_id == principal.team_id,
            Job.status.in_(("running", "pending")),
        )
        .order_by(Job.status.desc(), Job.created_at.desc())
        .limit(12)
    ).mappings()

    open_verifications = session.execute(
        select(
            VerificationTask.id.label("id"),
            VerificationTask.proposal_id.label("proposal_id"),
            VerificationTask.status.label("status"),
            VerificationTask.claimed_by.label("actor_id"),
            VerificationTask.claimed_profile.label("profile"),
            VerificationTask.attempts.label("attempts"),
            VerificationTask.max_attempts.label("max_attempts"),
            VerificationTask.lease_until.label("lease_until"),
            VerificationTask.created_at.label("created_at"),
            Proposal.payload["claim"]["subject"].as_string().label("subject"),
            title_expr.label("title"),
        )
        .join(
            Proposal,
            (Proposal.space_id == VerificationTask.space_id)
            & (Proposal.team_id == VerificationTask.team_id)
            & (Proposal.id == VerificationTask.proposal_id),
        )
        .where(
            VerificationTask.space_id == principal.space_id,
            VerificationTask.team_id == principal.team_id,
            VerificationTask.status.in_(("running", "pending")),
        )
        .order_by(VerificationTask.status.desc(), VerificationTask.created_at.desc())
        .limit(12)
    ).mappings()

    active_work = [{"kind": "governance_job", **dict(row)} for row in running_jobs] + [
        {"kind": "verification_task", **dict(row)} for row in open_verifications
    ]

    # Per-agent activity aggregation
    agents_map: dict[str, dict] = {}

    def ensure_agent(actor_uuid):
        key = str(actor_uuid)
        if key not in agents_map:
            agents_map[key] = {
                "actor_id": key,
                "proposals": 0,
                "evidence": 0,
                "batches": 0,
                "active_verifications": 0,
                "last_action": None,
                "last_summary": None,
                "last_seen_at": None,
            }
        return agents_map[key]

    def bump_seen(
        entry: dict, ts, action: str | None = None, summary: str | None = None
    ):
        if ts is None:
            return
        if entry["last_seen_at"] is None or ts > entry["last_seen_at"]:
            entry["last_seen_at"] = ts
            if action:
                entry["last_action"] = action
            if summary:
                entry["last_summary"] = summary

    for actor_id, count, latest_ts in session.execute(
        select(Proposal.actor_id, func.count(), func.max(Proposal.created_at))
        .filter_by(**owner)
        .group_by(Proposal.actor_id)
    ):
        entry = ensure_agent(actor_id)
        entry["proposals"] = count
        bump_seen(entry, latest_ts, "proposal.received")

    for actor_id, count, latest_ts in session.execute(
        select(Evidence.actor_id, func.count(), func.max(Evidence.created_at))
        .filter_by(**owner)
        .group_by(Evidence.actor_id)
    ):
        entry = ensure_agent(actor_id)
        entry["evidence"] = count
        bump_seen(entry, latest_ts, "evidence.received")

    for actor_id, count, latest_ts in session.execute(
        select(
            DistillationBatch.actor_id,
            func.count(),
            func.max(DistillationBatch.created_at),
        )
        .filter_by(**owner)
        .group_by(DistillationBatch.actor_id)
    ):
        entry = ensure_agent(actor_id)
        entry["batches"] = count
        bump_seen(entry, latest_ts, "batch.received")

    for actor_id, count, latest_ts in session.execute(
        select(
            VerificationTask.claimed_by,
            func.count(),
            func.max(VerificationTask.created_at),
        )
        .filter_by(**owner, status="running")
        .where(VerificationTask.claimed_by.is_not(None))
        .group_by(VerificationTask.claimed_by)
    ):
        entry = ensure_agent(actor_id)
        entry["active_verifications"] = count
        bump_seen(entry, latest_ts, "verification.claimed")

    # Enrich each agent with their latest proposal title if available
    latest_proposals = session.execute(
        select(
            Proposal.actor_id,
            title_expr.label("title"),
            Proposal.payload["claim"]["subject"].as_string().label("subject"),
            Proposal.created_at,
        )
        .filter_by(**owner)
        .order_by(Proposal.created_at.desc())
        .limit(40)
    ).mappings()
    for row in latest_proposals:
        entry = ensure_agent(row["actor_id"])
        if not entry["last_summary"]:
            entry["last_summary"] = row["title"] or row["subject"]

    recent_audit = session.execute(
        select(
            AuditEvent.id,
            AuditEvent.actor_id,
            AuditEvent.action,
            AuditEvent.entity_id,
            AuditEvent.details,
            AuditEvent.created_at,
        )
        .filter_by(**owner)
        .order_by(AuditEvent.created_at.desc(), AuditEvent.id.desc())
        .limit(24)
    ).mappings()
    recent_events = [dict(row) for row in recent_audit]

    for ev in recent_events:
        if ev["actor_id"] is not None:
            entry = ensure_agent(ev["actor_id"])
            bump_seen(entry, ev["created_at"], ev["action"])

    label_rows = session.execute(
        text("SELECT actor_id, label FROM hub_team_agent_labels()")
    ).all()
    label_map = {str(actor_id): label for actor_id, label in label_rows if label}

    for item in active_work:
        actor_key = str(item["actor_id"]) if item.get("actor_id") else None
        item["actor_label"] = label_map.get(actor_key) if actor_key else None
    for ev in recent_events:
        actor_key = str(ev["actor_id"]) if ev.get("actor_id") else None
        ev["actor_label"] = label_map.get(actor_key) if actor_key else None
    for entry in agents_map.values():
        entry["label"] = label_map.get(entry["actor_id"])

    agents = sorted(
        agents_map.values(),
        key=lambda item: (
            item["active_verifications"],
            item["last_seen_at"].timestamp() if item["last_seen_at"] else 0,
        ),
        reverse=True,
    )

    return {
        "space_id": principal.space_id,
        "space_slug": space_slug,
        "team_id": principal.team_id,
        "team_slug": team_slug,
        "active_work": active_work,
        "agents": agents,
        "recent_events": recent_events,
    }


def _friendly_client_name(user_agent: str | None, kind: str) -> str:
    ua = (user_agent or "").strip()
    low = ua.lower()
    if kind == "web":
        if "edg/" in low:
            return "Edge 浏览器"
        if "chrome/" in low:
            return "Chrome 浏览器"
        if "safari/" in low and "chrome/" not in low:
            return "Safari 浏览器"
        if "firefox/" in low:
            return "Firefox 浏览器"
        return "网页控制台"
    if "python-httpx" in low or "mcp" in low:
        return "MCP / Python 客户端"
    if "python-urllib" in low or "python" in low:
        return "Skill CLI / Python"
    if "curl/" in low:
        return "curl 命令行"
    if "mozilla/" in low:
        return "浏览器 API 调用"
    return ua[:36] if ua else "未知客户端"


def _friendly_endpoint(endpoint: str | None) -> str:
    ep = (endpoint or "").strip()
    if not ep:
        return "暂无调用记录"
    if ep == "网页控制台":
        return ep
    mapping = [
        ("/api/v1/search", "检索知识库"),
        ("/api/v1/releases", "同步知识快照"),
        ("/api/v1/invalidations", "检查撤销更新"),
        ("/api/v1/distillation-batches", "上传四问蒸馏"),
        ("/api/v1/proposals", "提交 / 查看提案"),
        ("/api/v1/evidence", "上传实测证据"),
        ("/api/v1/verification-tasks", "复验任务"),
        ("/api/v1/status", "查看状态心跳"),
        ("/api/v1/connections", "查看在线连接"),
    ]
    for path_key, label in mapping:
        if path_key in ep:
            return label
    return ep


@router.get("/connections")
def list_connections(
    session: Annotated[Session, Depends(get_session)],
    principal: Annotated[Principal, Depends(require_scope("knowledge:read"))],
):
    raw_items = session.execute(
        text("SELECT hub_list_active_connections()")
    ).scalar_one()
    items = []
    summary = {
        "total": 0,
        "online": 0,
        "recent": 0,
        "offline": 0,
        "never": 0,
        "web_online": 0,
        "token_online": 0,
    }
    for row in raw_items or []:
        kind = row.get("kind", "token")
        state = row.get("online_state", "never")
        summary["total"] += 1
        if state in summary:
            summary[state] += 1
        if state == "online":
            if kind == "web":
                summary["web_online"] += 1
            else:
                summary["token_online"] += 1
        items.append(
            {
                **row,
                "client_name": _friendly_client_name(row.get("user_agent"), kind),
                "action_label": _friendly_endpoint(row.get("last_endpoint")),
                "is_current": (
                    (kind == "token" and str(row.get("id")) == str(principal.agent_id))
                    or (
                        kind == "web"
                        and principal.user_id is not None
                        and str(row.get("user_id")) == str(principal.user_id)
                    )
                ),
            }
        )
    return {"items": items, "summary": summary}
