from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.auth import Principal, require_scope
from app.db import get_session
from app.governance.verification import VerificationTask
from app.models import (
    DistillationBatch,
    Evidence,
    Job,
    Proposal,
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
