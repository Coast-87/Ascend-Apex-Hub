"""Bounded facts and history shared by the private council API and worker."""

import hashlib
import json

from sqlalchemy import select

from app.errors import ApiError
from app.platform.models import (
    CouncilRound,
    ExperimentRun,
    OpBucket,
    OpConfig,
    OpState,
    ProbeRecord,
)
from app.publisher.service import get_head

OPEN = ("queued", "running")


def encode(data):
    return json.dumps(data, ensure_ascii=False, sort_keys=True, default=str)


def snapshot(s, space_id, op, bucket):
    """Fingerprint just the facts provided to participants. No leases, clock or events."""
    if op and not s.scalar(
        select(OpConfig.id).filter_by(space_id=space_id, op_slug=op)
    ):
        raise ApiError(404, "UNKNOWN_OP", "算子不存在")
    buckets = (
        dict(
            s.execute(
                select(OpBucket.bucket_key, OpBucket.id)
                .filter_by(space_id=space_id, op_slug=op)
                .order_by(OpBucket.bucket_key)
            ).all()
        )
        if op
        else {}
    )
    if bucket and bucket not in buckets:
        raise ApiError(404, "UNKNOWN_BUCKET", "分桶不存在")
    query = select(OpState).filter_by(space_id=space_id).order_by(OpState.op_slug)
    if op:
        query = query.filter_by(op_slug=op)
    facts = dict(
        op=op,
        bucket=bucket,
        bucket_id=str(buckets.get(bucket, "")),
        knowledge=get_head(s, space_id).model_dump(),
        standings=[
            dict(
                op=x.op_slug,
                rev=x.base_rev,
                snapshot=str(x.best_snapshot_id or ""),
                score=x.main_best_score,
                rank=x.online_rank,
                mode=x.bench_mode,
                archetype=x.archetype,
            )
            for x in s.scalars(query.limit(40))
        ],
    )
    if bucket:
        b = s.get(OpBucket, buckets[bucket])
        facts["bucket_state"] = dict(
            status=b.status,
            level=b.current_level,
            failures=b.fail_streak,
            floor_us=b.floor_us,
        )
    if op:
        runs = select(ExperimentRun).filter_by(space_id=space_id, op_slug=op)
        probes = select(ProbeRecord).filter_by(
            space_id=space_id, op_slug=op, status="completed", is_noise_only=False
        )
        if bucket:
            runs = runs.filter_by(bucket_id=buckets[bucket])
            probes = probes.where(
                ProbeRecord.run_id.in_(runs.with_only_columns(ExperimentRun.id))
            )
        facts["runs"] = [
            dict(
                id=str(x.id),
                rev=x.base_rev,
                strategy=x.strategy_tag,
                hypothesis=x.hypothesis[:160],
                proxy=x.local_proxy,
                guard=x.guard_passed,
                accuracy=x.accuracy_passed,
                decision=x.decision,
            )
            for x in s.scalars(
                runs.order_by(ExperimentRun.created_at.desc(), ExperimentRun.id).limit(
                    5
                )
            )
        ]
        facts["probes"] = [
            dict(
                id=str(x.id),
                run=str(x.run_id or ""),
                score=x.score,
                estimate=x.est_hid,
                target=x.target_signature,
            )
            for x in s.scalars(
                probes.order_by(ProbeRecord.reported_at.desc(), ProbeRecord.id).limit(5)
            )
        ]
    return hashlib.sha256(encode(facts).encode()).hexdigest(), facts, list(buckets)


def valid(r, book, evidence):
    return r.evidence == evidence and r.revision == book.revision


def history(s, r, book):
    """Stop at the first break. Keep speakers together even when excerpting."""
    rows = s.scalars(
        select(CouncilRound)
        .filter_by(thread_id=r.thread_id)
        .where(CouncilRound.id != r.id)
        .order_by(CouncilRound.created_at.desc(), CouncilRound.id.desc())
        .limit(12)
    )
    turns = []
    for old in rows:
        if old.status != "completed" or not valid(old, book, r.evidence):
            break
        short = len(turns) >= 3
        turns.append(
            dict(
                id=str(old.id),
                excerpt=short,
                question=old.question[:100] if short else old.question,
                answers={
                    a["role"]: a["text"][:140] if short else a["text"]
                    for a in old.result["answers"]
                },
            )
        )
    return turns
