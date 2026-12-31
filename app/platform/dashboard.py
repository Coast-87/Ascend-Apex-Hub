"""Team dashboard. Only an explicit sync or the scheduled worker calls the board."""

import logging
import math
import re
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.auth import Principal, set_team_context
from app.errors import ApiError
from app.platform import batches, facts, ledger, material_policy
from app.platform.fact_models import Device, FirstBatchHistory, Workspace
from app.platform.ranking import BoardMcpClient

LOG = logging.getLogger(__name__)
FEED = (
    "golden_promoted",
    "golden_recalibrated",
    "golden_restored",
    "handoff",
    "isolation_blocked",
    "knowledge_published",
)


def heartbeat(db, p, name, occupant):
    values = dict(
        **facts.scope(p),
        name=name,
        occupant=occupant,
        seen_at=datetime.now(UTC),
        reporter_id=p.agent_id,
    )
    stmt = insert(Device).values(**values)
    changed = db.scalar(
        stmt.on_conflict_do_update(
            index_elements=["space_id", "team_id", "name"],
            set_={
                "occupant": occupant,
                "seen_at": values["seen_at"],
                "reporter_id": p.agent_id,
            },
            where=(Device.reporter_id == p.agent_id)
            if "maintainer:write" not in p.scopes
            else True,
        ).returning(Device.id)
    )
    if changed is None:
        raise ApiError(403, "DEVICE_ALREADY_REGISTERED", "该卡已由其他状态上报端登记")


def _number(value):
    if type(value) in (int, float) and math.isfinite(value):
        return value
    return None


def _data(result):
    return (
        result.data
        if result.ok
        and isinstance(result.data, dict)
        and result.data.get("ok") is not False
        else {}
    )


def _records(value):
    return value if isinstance(value, list) else []


def check_board_ids(db, p, ops):
    ids = [item.board_id.casefold() for item in ops if item.board_id]
    if not ids:
        return
    db.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key,0))"),
        {"key": f"boards/{p.space_id}/{p.team_id}"},
    )
    other = db.scalars(
        select(Workspace.ops)
        .filter_by(**facts.scope(p))
        .where(Workspace.batch_id != p.batch_id)
    )
    used = {
        item["board_id"].casefold()
        for group in other
        for item in group
        if item.get("board_id")
    }
    if "total" in ids or len(set(ids)) != len(ids) or used.intersection(ids):
        raise ApiError(
            409, "BOARD_ID_CONFLICT", "单题榜单编号不能重复、跨批次共用或使用总榜编号"
        )


def _batch_board_ops(db, p, row, board):
    if not row:
        return []
    # A v3.0 cache may predate the second batch. Never reuse its automatically
    # discovered operators/scores once the same slug can represent another task.
    single = (
        row.batch_id == "b1"
        and row.revision == 1
        and db.scalar(
            select(Workspace.id)
            .filter_by(**facts.scope(p))
            .where(Workspace.batch_id != "b1")
            .limit(1)
        )
        is None
    )
    if single and not any(item.get("board_id") for item in row.ops):
        return board.get("ops") or row.ops
    scores = {
        item["board_id"]: item for item in board.get("ops", []) if item.get("board_id")
    }
    return [scores.get(item.get("board_id"), item) for item in row.ops]


def _fetch(team_name, configured):
    client = BoardMcpClient(team_name=team_name)
    team = _data(client.get_team())
    total = team["total"] if isinstance(team.get("total"), dict) else {}
    score = _number(total.get("score", team.get("team_total_score")))
    rank = total.get("rank", team.get("team_rank", team.get("rank")))
    if score is None or type(rank) is not int or rank <= 0:
        raise ApiError(
            502, "BOARD_UNAVAILABLE", "未取得绑定队伍的排名与总分，已保留上次结果"
        )
    cutoff = _data(client.analyze_cutoff(board_id="total", rank=10, team=team_name))
    top = _number(cutoff.get("cutoffScore"))
    for item in _records(cutoff.get("cutoffs")):
        if isinstance(item, dict) and item.get("rank") == 10:
            top = _number(item.get("score"))
    # A platform board ID may be identical to another batch's display slug.
    # Keep canonical keys separate from the single-batch discovery aliases.
    problems = {}
    aliases = {}
    results = total.get("problems")
    for key, record in (results if isinstance(results, dict) else {}).items():
        if isinstance(record, dict):
            board_id = record.get("boardId", key)
            if board_id:
                problems[str(board_id).casefold()] = record
            aliases[str(key).casefold()] = record
    for record in _records(team.get("problems")):
        if not isinstance(record, dict):
            continue
        if board_id := record.get("boardId"):
            problems[str(board_id).casefold()] = record
        if slug := record.get("slug") or record.get("op_slug"):
            aliases[str(slug).casefold()] = record
    leaders = {}
    leader_aliases = {}
    ops = [dict(item) for item in configured]
    for row in _records(_data(client.list_boards()).get("boards")):
        if not isinstance(row, dict) or row.get("kind") == "total":
            continue
        key = str(row.get("boardId") or row.get("slug") or "")
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,79}", key):
            continue
        leader = row.get("leader")
        best = _number(leader.get("score")) if isinstance(leader, dict) else None
        if row.get("boardId"):
            leaders[key.casefold()] = best
        if row.get("slug"):
            leader_aliases[str(row["slug"]).casefold()] = best
        if not configured:
            weight = _number(row.get("difficulty")) or 1
            ops.append(
                dict(
                    op_slug=key,
                    display_name=str(row.get("title") or key)[:120],
                    weight=max(1, min(weight, 100)),
                )
            )
    discovery = {**aliases, **problems}
    discovered_leaders = {**leader_aliases, **leaders}
    for op in ops:
        if board_id := op.get("board_id"):
            key = board_id.casefold()
            problem = problems.get(key, {})
            leader = leaders.get(key)
        else:
            key = op["op_slug"].casefold()
            names = (key, key.partition("-")[2], op["display_name"].casefold())
            problem = next((discovery[k] for k in names if k in discovery), {})
            leader = next(
                (
                    discovered_leaders[k]
                    for k in names
                    if discovered_leaders.get(k) is not None
                ),
                None,
            )
        op["leader_score"] = (
            leader if leader is not None else _number(problem.get("leaderScore"))
        )
        op["board_score"] = _number(problem.get("score"))
    return dict(
        score=score,
        rank=rank,
        at=datetime.now(UTC).isoformat(),
        gap_top10=round(max(0, top - score), 3) if top is not None else None,
        ops=ops,
    )


def _status_row(db, p):
    # Status maintenance can update existing observations only. It has no INSERT grant.
    return db.scalar(
        select(Workspace)
        .filter_by(**facts.scope(p), batch_id=p.batch_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )


def sync_board(db, p):
    row = facts.workspace(db, p)
    if row and row.read_only:
        raise ApiError(409, "BATCH_READ_ONLY", "该批次已归档，仅供查询和复盘")
    if not row or not row.team_name:
        raise ApiError(409, "BOARD_UNBOUND", "请先绑定榜单队名")
    team_name = row.team_name
    ops = [dict(item) for item in row.ops]
    previous = row.standings.get("at")
    revision = row.revision
    # This endpoint only read the configuration. Release its connection before I/O.
    db.rollback()
    result = _fetch(team_name, ops)
    set_team_context(db, p)
    row = _status_row(db, p)
    if (
        not row
        or row.read_only
        or row.revision != revision
        or row.team_name != team_name
        or row.ops != ops
        or row.standings.get("at") != previous
    ):
        raise ApiError(409, "BOARD_CHANGED", "榜单配置已变更，请重新同步")
    result["ops"] = _batch_board_ops(db, p, row, result)
    row.standings = result
    point = {k: result[k] for k in ("rank", "score", "at")}
    point.update(
        revision=revision,
        evaluation_round_id=batches.describe(row)["evaluation_round_id"],
    )

    # One sample per five minutes. Retain two days for the rolling 24 h delta.
    def bucket(iso):
        return int(datetime.fromisoformat(iso).timestamp()) // 300

    history = [
        x
        for x in row.trend
        if x.get("revision", 1) != revision or bucket(x["at"]) < bucket(point["at"])
    ]
    row.trend = history[-575:] + [point]
    return point


def maintenance(engine):
    with Session(engine) as db:
        teams = db.execute(
            select(
                Workspace.space_id,
                Workspace.team_id,
                Workspace.team_name,
                Workspace.batch_id,
            ).where(Workspace.read_only.is_(False))
        ).all()
    for space, team, bound, batch_id in teams:
        p = Principal(
            UUID(int=0), space, team, frozenset(), display_name="Hub", batch_id=batch_id
        )
        try:
            with Session(engine) as db, db.begin():
                if batch_id == facts.default_batch_id(db, p):
                    row = _status_row(db, p)
                    if row and not row.read_only:
                        facts.warn_cookie(db, p, row, datetime.now(UTC))
            if bound:
                with Session(engine) as db:
                    sync_board(db, p)
                    db.commit()
        except ApiError as e:
            LOG.warning("Status refresh skipped for %s (%s)", space, e.code)
        except Exception as exc:
            LOG.error("Status refresh failed for %s (%s)", space, type(exc).__name__)


def dashboard_summary(db, p):
    now = datetime.now(UTC)
    rules = material_policy.policy(p.space_id)
    row = facts.workspace(db, p)
    board = row.standings if row else {}
    trend = (
        [point for point in row.trend if point.get("revision", 1) == row.revision]
        if row and board
        else []
    )
    shared = facts.workspace(db, p, shared=True)
    past = next(
        (
            x
            for x in reversed(trend)
            if timedelta(hours=24)
            <= now - datetime.fromisoformat(x["at"])
            <= timedelta(hours=25)
        ),
        None,
    )
    nodes = []
    for node in db.scalars(
        select(Device).filter_by(**facts.scope(p)).order_by(Device.name)
    ):
        online = now - node.seen_at < timedelta(seconds=90)
        nodes.append(
            dict(
                name=node.name, online=online, occupant=node.occupant if online else ""
            )
        )
    events = [
        dict(
            at=x["created_at"],
            action=x["action"],
            batch_id=x["batch_id"],
            problem_version_id=x["problem_version_id"],
            evaluation_round_id=x["evaluation_round_id"],
            op_slug=x["op_slug"],
            actor=x["actor"],
            detail=x["detail"],
        )
        for x in ledger.recent_audits(db, p, action=FEED, limit=60)
    ]
    latest = {
        item["op_slug"]: item["comparable_latest_score"]
        for item in ledger.list_ops(db, p)
    }
    ops = {item["op_slug"]: dict(item) for item in _batch_board_ops(db, p, row, board)}
    for slug in set(latest) | {
        key for key in (row.notes if row else {}) if ":" not in key
    }:
        ops.setdefault(slug, dict(op_slug=slug, display_name=slug, weight=1))
    for slug, item in ops.items():
        leader = item.setdefault("leader_score", None)
        score = item.get("board_score")
        if score is None:
            score = latest.get(slug)
        item.update(
            note=row.notes.get(slug, "") if row else "",
            problem_version_id=p.problem_versions.get(slug, 1),
            roi=round(max(0, leader - score) * item["weight"], 4)
            if leader is not None and score is not None
            else None,
        )
    return dict(
        batch=batches.describe(row),
        has_legacy_history=p.batch_id == "b1"
        and db.scalar(select(FirstBatchHistory.id).filter_by(**facts.scope(p)).limit(1))
        is not None,
        announcement=row.announcement if row else "",
        team_name=row.team_name if row else "",
        rank=board.get("rank"),
        score=board.get("score"),
        gap_top10=board.get("gap_top10"),
        trend=trend,
        board_synced_at=board.get("at"),
        score_delta_24h=round(board["score"] - past["score"], 4) if past else None,
        rank_delta_24h=past["rank"] - board["rank"] if past else None,
        ops=sorted(ops.values(), key=lambda x: (-(x["roi"] or 0), x["op_slug"])),
        nodes=nodes,
        cookies=[
            {**channel, "enabled": material_policy.enabled(rules, channel["track"])}
            for channel in facts.cookie_status(shared, now)
        ],
        events=events,
    )
