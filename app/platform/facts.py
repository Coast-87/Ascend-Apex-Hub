"""Shared manual facts. REST and MCP call the same service, under the caller's RLS scope."""

import hashlib
import math
import unicodedata
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, RootModel, model_validator
from sqlalchemy import case, select, text
from sqlalchemy.dialects.postgresql import insert

from app.errors import ApiError
from app.models import Space
from app.platform.fact_models import KnowledgeCandidate, Probe, Workspace
from app.platform.ledger import audit
from app.publisher.applicability import legacy_operators, release_visible
from app.publisher.schemas import ReleaseEntry, SearchContext
from app.publisher.search import scope_match
from app.publisher.service import get_head, load_snapshot, publish_entry

Slug = Annotated[str, Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,79}$")]
Required = Annotated[str, Field(min_length=1, max_length=4000, pattern=r"^[^\x00]+$")]
Category = Literal["operator", "hardware", "pitfall"]
Applicability = Literal["general", "batch"]
KnowledgeView = Literal["current", "general", "batch", "all"]
Version = Annotated[int, Field(ge=1, le=2**31 - 1)]


class Input(BaseModel):
    model_config = ConfigDict(
        extra="forbid", str_strip_whitespace=True, allow_inf_nan=False
    )


class Knowledge(Input):
    op_slug: Slug | None = None
    applicability: Applicability | None = None
    category: Category
    title: Required = Field(max_length=160)
    conditions: Required
    counterexample: Required
    evidence: Required
    content: Required

    @model_validator(mode="after")
    def check_applicability(self) -> Self:
        if self.applicability is None:
            self.applicability = "batch" if self.op_slug else "general"
        if self.op_slug and self.applicability == "general":
            raise ValueError("通用知识不可绑定具体赛题")
        return self


class Reservation(Input):
    op_slug: Slug
    hypothesis: Required = Field(max_length=1000)


class HiddenResult(Input):
    delta_est_hid: float
    delta_wall: float
    vis_times: list[Annotated[float, Field(ge=0)]] = Field(
        min_length=1, max_length=4096
    )
    buckets: dict[
        Annotated[str, Field(min_length=1, max_length=100, pattern=r"^[^\x00]+$")],
        Annotated[float, Field(ge=0)],
    ] = Field(min_length=1, max_length=256)
    conclusion: Required


class Point(Input):
    point_id: int = Field(ge=1, le=2**31 - 1, strict=True)
    time_i: float = Field(gt=0, strict=True)
    best_time_i: float = Field(gt=0, strict=True)
    shape: Required | None = Field(default=None, max_length=256)
    dtype: Required | None = Field(default=None, max_length=64)


class PublicResult(Input):
    points: list[Point] = Field(min_length=1, max_length=4096)
    conclusion: Required

    @model_validator(mode="after")
    def check_points(self) -> Self:
        if len({point.point_id for point in self.points}) != len(self.points):
            raise ValueError("同一组实测不能重复填写测试点")
        return self


class Result(RootModel[HiddenResult | PublicResult]):
    def for_round(self, principal) -> dict:
        public = principal.mode == "public"
        if public != isinstance(self.root, PublicResult):
            raise ApiError(422, "WRONG_EVALUATION_MODE", "回填字段与本批次评测方式不符")
        if not public:
            return self.root.model_dump()

        data = self.root.model_dump(exclude_none=True)
        data["points"].sort(key=lambda point: point["point_id"])
        for point in data["points"]:
            if point["point_id"] > (principal.public_points or 0):
                raise ApiError(422, "UNRELEASED_POINT", "该测试点在当前阶段尚未公开")
            ratio = point["time_i"] / point["best_time_i"]
            if not math.isfinite(ratio) or ratio <= 0:
                raise ApiError(422, "INVALID_TIMING", "测试点耗时比值超出范围")
            point["ratio"] = ratio
        data["vis_sum"] = sum(point["time_i"] for point in data["points"])
        if not math.isfinite(data["vis_sum"]):
            raise ApiError(422, "INVALID_TIMING", "测试点总耗时超出范围")
        return data


def scope(p):
    return {"space_id": p.space_id, "team_id": p.team_id}


def name(p):
    return p.display_name or p.username or str(p.agent_id)


def default_batch_id(db, p):
    # Only the explicit handover closes b1. Merely creating another batch does
    # not redirect requests for an existing team or affect other workspaces.
    archived = db.scalar(
        select(Workspace.read_only).filter_by(**scope(p), batch_id="b1")
    )
    return "b2" if archived else "b1"


def workspace(db, p, *, lock=False, shared=False):
    # The writable default owns the single account-wide Cookie warning window.
    key = {**scope(p), "batch_id": default_batch_id(db, p) if shared else p.batch_id}
    query = select(Workspace).filter_by(**key)
    if lock:
        # The maintenance role can lock existing rows but cannot insert.
        query = query.with_for_update().execution_options(populate_existing=True)
        existing = db.scalar(query)
        if existing is not None:
            if existing.read_only:
                raise ApiError(409, "BATCH_READ_ONLY", "该批次已归档，仅供查询和复盘")
            return existing
        db.execute(
            insert(Workspace)
            .values(**key)
            .on_conflict_do_nothing(index_elements=list(key))
        )
    return db.scalar(query)


def update_cookie(session, principal, track, cookie_expires_at):
    if track not in ("main", "probe") or not cookie_expires_at.tzinfo:
        raise ApiError(422, "INVALID_CHANNEL", "需要通道和带时区的到期时间")
    row = workspace(session, principal, lock=True, shared=True)
    row.cookie_expiry = {
        **row.cookie_expiry,
        track: cookie_expires_at.astimezone(UTC).isoformat(),
    }
    warn_cookie(session, principal, row, datetime.now(UTC))


def cookie_status(row, now):
    result = []
    for track in ("main", "probe"):
        value = row.cookie_expiry.get(track) if row else None
        result.append(
            dict(
                track=track,
                expires_at=value,
                warning=bool(
                    value and datetime.fromisoformat(value) <= now + timedelta(hours=24)
                ),
            )
        )
    return result


def warn_cookie(session, p, row, now):
    # The caller holds the workspace row lock. One shared window covers both channels.
    if row.last_warning is not None and now - row.last_warning < timedelta(days=1):
        return
    tracks = [item["track"] for item in cookie_status(row, now) if item["warning"]]
    if tracks:
        row.last_warning = now
        audit(session, p, "cookie_expiring", None, ",".join(tracks))


def _manual(data, batch_id, problem_version_id):
    # 3.0 manual entries have no applicability field. Operator-specific ones
    # belonged to the first batch. Keep old signed payloads byte-for-byte intact.
    applies = data.get("applicability") or (
        "batch" if data.get("op_slug") else "general"
    )
    return {
        **data,
        "applicability": applies,
        "batch_id": batch_id if applies == "batch" else None,
        "problem_version_id": problem_version_id if data.get("op_slug") else None,
    }


def _candidate(row):
    return dict(
        **_manual(row.data, row.batch_id, row.problem_version_id),
        id=str(row.id),
        status=row.status,
        author=row.author,
        created_at=row.created_at.isoformat(),
    )


def propose(db, p, body: Knowledge):
    row = KnowledgeCandidate(
        **scope(p),
        batch_id=p.batch_id,
        problem_version_id=p.problem_versions.get(body.op_slug, 1),
        author=name(p),
        data=body.model_dump(),
    )
    db.add(row)
    db.flush()
    audit(db, p, "knowledge_proposed", body.op_slug, str(row.id))
    return _candidate(row)


def review(db, p, item_id, approve):
    row = db.scalar(
        select(KnowledgeCandidate)
        .filter_by(**scope(p), batch_id=p.batch_id, id=item_id)
        .with_for_update()
    )
    if row is None:
        raise ApiError(404, "NOT_FOUND", "候选不存在")
    if row.status != "pending":
        raise ApiError(409, "ALREADY_REVIEWED", "已处理该候选")
    if approve and row.problem_version_id != p.problem_versions.get(
        row.data.get("op_slug"), 1
    ):
        raise ApiError(
            409, "STALE_PROBLEM_VERSION", "题目已换版，请基于当前版本重新提审"
        )
    row.status = "published" if approve else "dismissed"
    data = _candidate(row)
    # A pending candidate from 3.0 is classified when it is reviewed. Only
    # approved general knowledge can enter the shared signed offline release.
    row.data = {**row.data, "applicability": data["applicability"]}
    if approve and data["applicability"] == "general":
        entry = ReleaseEntry(
            entry_id=item_id,
            revision=1,
            grade="L1",
            payload={
                "legacy_id": data["title"],
                "category": data["category"],
                "claim": {"subject": data["title"], "statement": data["content"]},
                "scope": {"operator": data["op_slug"]} if data["op_slug"] else {},
                "boundary": f"条件 {data['conditions']}。反例 {data['counterexample']}。实测 {data['evidence']}",
                "manual": data,
            },
        )
        head = get_head(db, p.space_id)
        publish_entry(
            db,
            p.space_id,
            expected_head=head.head_seq,
            expected_epoch=head.invalidation_epoch,
            entry=entry,
            policy_version=db.scalar(
                select(Space.policy_version).where(Space.id == p.space_id)
            ),
        )
    audit(
        db,
        p,
        "knowledge_published" if approve else "knowledge_dismissed",
        data["op_slug"],
        data["title"],
    )
    return data


def _published_items(db, p, context, applicability, problem_version_id):
    head = get_head(db, p.space_id)
    if head.head_seq:
        for entry in load_snapshot(db, p.space_id, release_seq=head.head_seq):
            if not release_visible(
                entry,
                p,
                operator=context.operator,
                applicability=applicability,
                problem_version_id=problem_version_id,
            ):
                continue
            match = scope_match(entry, context)
            if match != "NO_MATCH":
                yield _published(entry, match, context.operator)

    if applicability == "general":
        return
    # An old candidate without an explicit scope belongs to the release above.
    # Do not revive it after invalidation or rollback by reading its status here.
    query = (
        select(KnowledgeCandidate)
        .filter_by(**scope(p), status="published")
        .where(KnowledgeCandidate.data["applicability"].astext == "batch")
    )
    if applicability != "all":
        query = query.filter_by(batch_id=p.batch_id)
    for row in db.scalars(query.order_by(KnowledgeCandidate.created_at.desc())):
        data = _candidate(row)
        if not _applies(data, p, applicability, problem_version_id):
            continue
        slug = data.get("op_slug")
        if slug and context.operator and slug != context.operator:
            continue
        yield {
            **data,
            "grade": "L1",
            "enforcement": "advice",
            "scope": {"operator": slug} if slug else {},
            "scope_match": "MATCH" if slug and context.operator else "UNKNOWN",
        }


def _applies(item, p, applicability, problem_version_id):
    if item["applicability"] == "general":
        return applicability != "batch"
    if applicability == "general":
        return False
    if applicability != "all" and item["batch_id"] != p.batch_id:
        return False
    if not item.get("op_slug"):
        return True
    if problem_version_id is not None:
        return item["problem_version_id"] == problem_version_id
    return applicability == "all" or item[
        "problem_version_id"
    ] == p.problem_versions.get(item["op_slug"], 1)


def knowledge(
    db,
    p,
    op_slug=None,
    q="",
    category=None,
    status="published",
    applicability="current",
    problem_version_id=None,
):
    if status == "pending":
        if "maintainer:write" not in p.scopes:
            raise ApiError(403, "FORBIDDEN", "待审列表仅向队长开放")
        rows = db.scalars(
            select(KnowledgeCandidate)
            .filter_by(**scope(p), batch_id=p.batch_id, status=status)
            .order_by(KnowledgeCandidate.created_at.desc())
        )
        candidates = (
            _candidate(row)
            for row in rows
            if not op_slug or row.data.get("op_slug") in (None, op_slug)
        )
        items = (
            item
            for item in candidates
            if _applies(item, p, applicability, problem_version_id)
        )
    else:
        context = SearchContext(operator=op_slug or None)
        items = _published_items(db, p, context, applicability, problem_version_id)
    return {
        "items": [
            item
            for item in items
            if (not category or item["category"] == category)
            and (not q or q.casefold() in " ".join(map(str, item.values())).casefold())
        ]
    }


def _published(entry, match, requested_operator):
    payload = entry.payload
    scope_data = payload.get("scope") or {}
    operators = legacy_operators(entry)
    meta = dict(
        grade=entry.grade,
        enforcement=entry.enforcement,
        scope=scope_data,
        scope_match=match,
        applicability="batch" if operators else "general",
        batch_id="b1" if operators else None,
        problem_version_id=1 if operators else None,
    )
    if payload.get("manual"):
        return {**payload["manual"], **meta}
    # Conditions outside the supplied context are UNKNOWN, never an unconditional ban.
    claim = payload.get("claim") or {}
    operator = scope_data.get("operator") if isinstance(scope_data, dict) else None
    if operators:
        operator = requested_operator or (operators[0] if len(operators) == 1 else None)
    return dict(
        **meta,
        id=str(entry.entry_id),
        op_slug=operator if isinstance(operator, str) else None,
        category="pitfall"
        if entry.enforcement == "hard_ban"
        else ("operator" if operators or operator else "hardware"),
        title=claim.get("subject") or payload.get("legacy_id") or str(entry.entry_id),
        content=claim.get("statement", ""),
        conditions=str(scope_data),
        counterexample=payload.get("boundary", ""),
        evidence=", ".join(map(str, entry.evidence_ids)),
        author="Skill",
        created_at=None,
        status="published",
    )


def _probe(row, p):
    return dict(
        id=str(row.id),
        op_slug=row.op_slug,
        batch_id=row.batch_id,
        problem_version_id=row.problem_version_id,
        evaluation_round_id=row.evaluation_round_id,
        mode=p.mode,
        is_current=(
            row.evaluation_round_id == p.evaluation_round_id
            and row.problem_version_id == p.problem_versions.get(row.op_slug, 1)
        ),
        hypothesis=row.hypothesis,
        mine=row.owner_id == (p.user_id or p.agent_id),
        author=row.author,
        status="completed"
        if row.result
        else "expired"
        if row.expires_at <= datetime.now(UTC)
        else "reserved",
        created_at=row.created_at.isoformat(),
        expires_at=row.expires_at.isoformat(),
        **(row.result or {}),
    )


def probes(db, p, op_slug=None, evaluation_round_id=None, problem_version_id=None):
    query = select(Probe).filter_by(
        **scope(p),
        batch_id=p.batch_id,
        evaluation_round_id=evaluation_round_id or p.evaluation_round_id,
    )
    if op_slug:
        query = query.where(Probe.op_slug == op_slug)
    if problem_version_id is not None:
        version = problem_version_id
    elif op_slug or not p.problem_versions:
        version = p.problem_versions.get(op_slug, 1)
    else:
        version = case(p.problem_versions, value=Probe.op_slug, else_=1)
    query = query.where(Probe.problem_version_id == version)
    return {
        "items": [
            _probe(row, p)
            for row in db.scalars(query.order_by(Probe.created_at.desc()))
        ]
    }


def probe_scope(p, op_slug) -> dict:
    return {
        **scope(p),
        "batch_id": p.batch_id,
        "op_slug": op_slug,
        "problem_version_id": p.problem_versions.get(op_slug, 1),
        "evaluation_round_id": p.evaluation_round_id,
    }


def reserve(db, p, body: Reservation):
    normalized = " ".join(
        unicodedata.normalize("NFKC", body.hypothesis).casefold().split()
    )
    key = hashlib.sha256(normalized.encode()).hexdigest()
    identity = {**probe_scope(p, body.op_slug), "key": key}
    # Serialize only matching hypotheses, including the first ever reservation.
    db.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:k,0))"),
        {"k": "/".join(map(str, identity.values()))},
    )
    now = datetime.now(UTC)
    existing = db.scalar(
        select(Probe)
        .filter_by(**identity)
        .where((Probe.result.is_not(None)) | (Probe.expires_at > now))
    )
    if existing:
        raise ApiError(409, "DUPLICATE_PROBE", f"已有相同预约或结论 {existing.id}")
    row = Probe(
        **identity,
        hypothesis=body.hypothesis,
        author=name(p),
        owner_id=p.user_id or p.agent_id,
        expires_at=now + timedelta(days=1),
    )
    db.add(row)
    db.flush()
    return _probe(row, p)


def _reservation(db, p, reservation_id, *, allow_captain=False):
    try:
        rid = UUID(str(reservation_id))
    except ValueError as e:
        raise ApiError(422, "INVALID_RESERVATION", "请提供有效的探针预约 ID") from e
    row = db.scalar(
        select(Probe)
        .filter_by(**scope(p), batch_id=p.batch_id, id=rid)
        .with_for_update()
    )
    if (
        not row
        or row.owner_id != (p.user_id or p.agent_id)
        and not (allow_captain and "maintainer:write" in p.scopes)
    ):
        raise ApiError(403, "NOT_RESERVED", "未持有该预约")
    view = _probe(row, p)
    if not view["is_current"]:
        raise ApiError(
            409, "STALE_RESERVATION", "该预约属于历史题目版本或评测阶段，请重新预约"
        )
    if view["status"] != "reserved":
        raise ApiError(409, "RESERVATION_CLOSED", "预约已过期或已回填")
    return row


def check_reservation(session, principal, op_slug, reservation_id):
    row = _reservation(session, principal, reservation_id)
    if row.op_slug != op_slug:
        raise ApiError(409, "WRONG_OPERATOR", "预约题目不匹配")


def complete(db, p, reservation_id, body: Result):
    row = _reservation(db, p, reservation_id, allow_captain=True)
    row.result = body.for_round(p)
    audit(db, p, "probe_completed", row.op_slug, str(row.id))
    return _probe(row, p)
