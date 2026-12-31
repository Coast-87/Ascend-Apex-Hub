"""Competition selection is local to a request, never a shared 'active batch' flag."""

import re
from dataclasses import replace
from datetime import UTC, datetime
from typing import Annotated, Literal

from pydantic import Field, model_validator
from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import insert

from app.errors import ApiError
from app.platform import facts, ledger
from app.platform.fact_models import Workspace
from app.platform.ledger_models import Operator, Submission

BATCH_PATTERN = r"^[a-z][a-z0-9_-]{0,31}$"
BatchId = Annotated[str, Field(pattern=BATCH_PATTERN)]
Count = Annotated[int, Field(ge=1, le=4096, strict=True)]


class Create(facts.Input):
    batch_id: BatchId
    name: facts.Required = Field(max_length=64)
    mode: Literal["hidden", "public"]
    public_points: Count | None = None
    total_points: Count | None = None

    @model_validator(mode="after")
    def check_counts(self):
        if self.mode == "public":
            if (
                not self.public_points
                or not self.total_points
                or self.public_points > self.total_points
            ):
                raise ValueError("公开点模式须填写公开点数和总点数")
        elif self.public_points is not None or self.total_points is not None:
            raise ValueError("隐藏分布模式无需点数")
        return self


class Advance(facts.Input):
    label: facts.Required = Field(max_length=64)
    public_points: Count | None = None


class Version(facts.Input):
    reason: facts.Required = Field(max_length=500)


def _round(index, label, count):
    return dict(
        evaluation_round_id=index,
        label=label,
        public_points=count,
        started_at=datetime.now(UTC).isoformat(),
    )


def describe(row):
    rounds = (row and row.rounds) or [
        dict(
            evaluation_round_id=1, label="初始阶段", public_points=None, started_at=None
        )
    ]
    return dict(
        batch_id=row.batch_id if row else "b1",
        name=row.name if row else "第一批",
        read_only=row.read_only if row else False,
        revision=row.revision if row else 1,
        mode=row.mode if row else "hidden",
        evaluation_round_id=rounds[-1]["evaluation_round_id"],
        public_points=rounds[-1]["public_points"],
        total_points=row.total_points if row else None,
        rounds=rounds,
        problem_versions=row.problem_versions if row else {},
    )


def list_batches(db, p):
    result = [
        describe(row)
        for row in db.scalars(
            select(Workspace).filter_by(**facts.scope(p)).order_by(Workspace.batch_id)
        )
    ]
    if not any(x["batch_id"] == "b1" for x in result):
        result.insert(0, describe(None))
    return result


def _lock(db, p, batch_id, *, exclusive=False):
    # Readers/writers of different problems can run together. A change of stage
    # waits for existing writes, including dispatches, before checking pending IDs.
    fn = "pg_advisory_xact_lock" if exclusive else "pg_advisory_xact_lock_shared"
    db.execute(
        text(f"SELECT {fn}(hashtextextended(:k, 0))"),
        {"k": f"batch/{p.space_id}/{p.team_id}/{batch_id}"},
    )


def _changed():
    raise ApiError(
        409, "BATCH_CHANGED", "批次、评测阶段或题目版本已变化，请刷新并重新核对"
    )


def select_batch(
    db,
    p,
    batch_id=None,
    *,
    revision=None,
    round_id=None,
    write=False,
    require_revision=True,
):
    if batch_id is None:
        batch_id = facts.default_batch_id(db, p)
    if not re.fullmatch(BATCH_PATTERN, batch_id):
        raise ApiError(422, "INVALID_BATCH", "批次标识无效")
    selected = replace(p, batch_id=batch_id)
    # A read can span several SQL statements under READ COMMITTED. Keep the
    # selected revision stable until the overview has been assembled.
    _lock(db, p, batch_id)
    row = facts.workspace(db, selected)
    if row is None and batch_id != "b1":
        raise ApiError(404, "BATCH_NOT_FOUND", "该批次不存在")
    info = describe(row)
    if write and info["read_only"]:
        raise ApiError(409, "BATCH_READ_ONLY", "该批次已归档，仅供查询和复盘")
    if (revision is not None and str(revision) != str(info["revision"])) or (
        round_id is not None and str(round_id) != str(info["evaluation_round_id"])
    ):
        _changed()
    if write and require_revision and revision is None and info["revision"] != 1:
        _changed()
    return replace(
        selected,
        **{
            key: info[key]
            for key in (
                "revision",
                "evaluation_round_id",
                "problem_versions",
                "mode",
                "public_points",
            )
        },
    )


def from_request(db, p, request, endpoint):
    headers = request.headers
    batch = headers.get("X-Apex-Batch")
    # Finished receipts can arrive late, including a missing score. These paths
    # use the immutable reservation's batch/agent, never a fresh operator state.
    reconcile = endpoint in {"request_status", "report", "not_received"}
    write = request.method in {"PUT", "PATCH", "POST", "DELETE"}
    return select_batch(
        db,
        p,
        batch,
        revision=None if reconcile else headers.get("X-Apex-Revision"),
        round_id=None if reconcile else headers.get("X-Apex-Round"),
        # Reference lookup begins a new local submission. Historical source
        # and evidence downloads are separate, read-only ledger endpoints.
        write=(write and endpoint != "search") or endpoint == "get_reference",
        require_revision=not reconcile
        and endpoint not in {"cookie", "device", "save_policy", "get_reference"},
    )


def create(db, p, body):
    _lock(db, p, body.batch_id, exclusive=True)
    if body.batch_id == "b1":
        raise ApiError(409, "BATCH_EXISTS", "第一批已存在")
    added = db.scalar(
        insert(Workspace)
        .values(
            **facts.scope(p),
            batch_id=body.batch_id,
            name=body.name,
            mode=body.mode,
            total_points=body.total_points,
            rounds=[_round(1, "初始阶段", body.public_points)],
        )
        .on_conflict_do_nothing()
        .returning(Workspace.id)
    )
    if not added:
        raise ApiError(409, "BATCH_EXISTS", "该批次已存在")
    actor = replace(p, batch_id=body.batch_id)
    ledger.audit(db, actor, "batch_created", detail=body.name)
    return describe(facts.workspace(db, actor))


def change(db, p, batch_id, revision, body, op_slug=None):
    _lock(db, p, batch_id, exclusive=True)
    actor = select_batch(db, p, batch_id, revision=revision, write=True)
    if revision is None:
        _changed()
    row = facts.workspace(db, actor, lock=True)
    scope = {**facts.scope(p), "batch_id": batch_id}
    pending = select(Submission.id).filter_by(**scope, status="pending")
    if op_slug:
        pending = pending.filter_by(op_slug=op_slug)
    if db.scalar(pending.limit(1)):
        raise ApiError(409, "SUBMISSION_PENDING", "存在未结算的提测，完成核账后再切换")
    if op_slug:
        version = actor.problem_versions.get(op_slug, 1)
        if db.scalar(
            select(Operator.id)
            .filter_by(**scope, op_slug=op_slug, problem_version_id=version)
            .where(Operator.expires_at > func.clock_timestamp())
        ):
            raise ApiError(409, "WRITE_LOCK_HELD", "请先交接当前写锁，再创建新版题目")
        row.problem_versions = {**row.problem_versions, op_slug: version + 1}
        if op_slug in row.notes:
            # ':' is never valid in a slug. Keep the earlier note read-only.
            notes = dict(row.notes)
            notes[f"{op_slug}:{version}"] = notes.pop(op_slug)
            row.notes = notes
        actor = replace(actor, problem_versions=row.problem_versions)
        ledger.audit(db, actor, "problem_version_created", op_slug, body.reason)
    else:
        count = body.public_points
        if (
            actor.mode == "public"
            and (not count or not actor.public_points < count <= row.total_points)
        ) or (actor.mode == "hidden" and count is not None):
            raise ApiError(
                422,
                "INVALID_POINT_COUNT",
                "公开点数必须增加且不超过总数，隐藏分布模式不填点数",
            )
        new_round = _round(actor.evaluation_round_id + 1, body.label, count)
        row.rounds = [*describe(row)["rounds"], new_round]
        actor = replace(actor, evaluation_round_id=new_round["evaluation_round_id"])
        ledger.audit(db, actor, "round_advanced", detail=body.label)
    # Keep historical observations, never calculate ROI or a delta from stale scores.
    # The platform feed has no guaranteed stage tag. Reconfirm the board
    # mapping after a stage change, or just the affected problem on a new version.
    row.ops = [
        {k: v for k, v in item.items() if k != "board_id"}
        if not op_slug or item["op_slug"] == op_slug
        else item
        for item in row.ops
    ]
    row.revision += 1
    row.standings = {}
    return describe(row)
