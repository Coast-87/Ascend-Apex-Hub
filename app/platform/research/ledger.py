"""Transactional import, read-through linkage to Hub receipts and scoped queries."""

import json
import os
import re
from datetime import datetime, timezone
from uuid import UUID

from sqlalchemy import insert, select, text
from sqlalchemy.orm import Session

from app.auth import Principal
from app.errors import ApiError
from app.platform.models import (
    ExperimentRun,
    JudgeSubmission,
    JudgeSubmitter,
    OpConfig,
    OpSnapshot,
    ProbeAttempt,
    ProbeRecord,
    ResearchEntry,
)
from app.platform.probe_review import _receipt, _source_state

from .calculations import compute
from .index import consensus, fingerprint, graph, render, summary
from .schema import Batch, Entry, Lookup, Scope
from .scoring import stamp, unavailable

MAX_BATCH_BYTES = 2_000_000


def _invalid(message):
    raise ApiError(422, "INVALID_RESEARCH_ENTRY", message)


def _load(session, space_id, scope: Scope, *, as_of=None, recorded_before=None):
    identity = scope.model_dump()
    # History is immutable. Keep the ordering and scope checks in SQL without
    # loading a managed ORM object or a second copy of the scope for each row.
    stmt = select(
        ResearchEntry.entry_id,
        ResearchEntry.kind,
        ResearchEntry.fingerprint,
        ResearchEntry.actor_id,
        ResearchEntry.available_at,
        ResearchEntry.created_at,
        ResearchEntry.record_json,
        ResearchEntry.result_json,
    ).where(
        ResearchEntry.space_id == space_id,
        ResearchEntry.scope_hash == fingerprint(identity),
        ResearchEntry.scope_json == identity,
    )
    if as_of:
        stmt = stmt.where(ResearchEntry.available_at <= as_of)
    if recorded_before:
        stmt = stmt.where(ResearchEntry.created_at <= recorded_before)
    return {
        r.entry_id: r
        for r in session.execute(
            stmt.order_by(
                ResearchEntry.available_at,
                ResearchEntry.created_at,
                ResearchEntry.entry_id,
            )
        )
    }


def query(session: Session, space_id: UUID, q: Lookup):
    if q.view == "evidence_trace" and not q.entry_id:
        _invalid("evidence_trace requires entry_id")
    rows = _load(
        session, space_id, q.scope, as_of=q.as_of, recorded_before=q.recorded_before
    )
    return render(rows, q)


def _attach_receipt(session, space_id, scope, e):
    # The existing OpConfig identifies the problem, not the platform or contest.
    if scope.platform != os.getenv(
        "APEX_RESEARCH_PLATFORM"
    ) or scope.competition_id != os.getenv("APEX_RESEARCH_COMPETITION_ID"):
        _invalid("unbound deployment scope")
    configured = session.scalar(
        select(OpConfig.problem_id).where(
            OpConfig.space_id == space_id, OpConfig.op_slug == scope.op_slug
        )
    )
    if configured != scope.problem_id:
        _invalid("unbound problem")
    d = e.data
    if "judge_submission_id" in d:
        if set(d) - {"judge_submission_id", "rule_id", "testset_id"}:
            _invalid("use only a native receipt reference, testset and rule")
        sub = session.scalar(
            select(JudgeSubmission).where(
                JudgeSubmission.space_id == space_id,
                JudgeSubmission.op_slug == scope.op_slug,
                JudgeSubmission.id == UUID(d["judge_submission_id"]),
            )
        )
        if (
            not sub
            or sub.target_kind != "main"
            or sub.action not in ("promote_main", "rollback_main")
            or sub.queue_status != "completed"
            or (sub.status or "").lower() not in ("pass", "accepted")
            or not (sub.submission_id or "").strip()
            or sub.score is None
            or not 0 <= sub.score <= 100
            or not sub.snapshot_id
            or not sub.submitter_id
            or not sub.reported_at
            or not sub.dispatched_at
            or not sub.created_at
            <= sub.dispatched_at
            <= sub.reported_at
            <= e.available_at
        ):
            _invalid("ineligible main receipt")
        actor = session.get(JudgeSubmitter, sub.submitter_id)
        attempt = session.get(ProbeAttempt, sub.id)
        from app.platform.probe_plans import digest

        if (
            not actor
            or actor.space_id != space_id
            or actor.kind != "main"
            or not attempt
            or attempt.space_id != space_id
            or attempt.op_slug != scope.op_slug
            or attempt.origin != "judge"
            or attempt.state != "consumed"
            or attempt.actor_id != actor.id
            or attempt.receipt_key != digest("judge", sub.submission_id)
        ):
            _invalid("unverified dispatch identity")
        if sub.action == "promote_main":
            from app.platform.probe_gate import is_main_diagnostic_run

            run = session.get(ExperimentRun, sub.run_id) if sub.run_id else None
            if (
                not run
                or run.space_id != space_id
                or run.op_slug != scope.op_slug
                or run.snapshot_id != sub.snapshot_id
                or run.strategy_tag.startswith("probe_only")
                or (run.pmu_summary_json or {}).get("_probe_only")
                or is_main_diagnostic_run(run)
            ):
                _invalid("invalid candidate purpose or material")
        source = "ordinary" if sub.action == "promote_main" else "restore"
    else:
        source = "diagnostic"
        r = session.scalar(
            select(ProbeRecord).where(
                ProbeRecord.space_id == space_id,
                ProbeRecord.op_slug == scope.op_slug,
                ProbeRecord.id == UUID(e.data["probe_record_id"]),
            )
        )
        if not r or _source_state(r) not in ("completed", "attempt"):
            _invalid("no matching probe")
        sub = session.scalar(
            select(JudgeSubmission).where(
                JudgeSubmission.space_id == space_id,
                JudgeSubmission.op_slug == scope.op_slug,
                JudgeSubmission.submission_id == r.submission_id,
            )
        )
        if _receipt(r, sub) or not sub.reported_at or sub.reported_at > e.available_at:
            _invalid("ineligible probe receipt")
    d = e.data
    if d.get("submission_id", sub.submission_id) != sub.submission_id:
        _invalid("conflicting submission identity")
    if {
        "source_files",
        "version_hash",
        "kernel_hash",
        "host_hash",
        "materialized_sha256",
        "archive_sha256",
    } & d.keys():
        _invalid("cannot override receipt provenance")
    if sub.snapshot_id:
        snap = session.scalar(
            select(OpSnapshot).where(
                OpSnapshot.space_id == space_id,
                OpSnapshot.op_slug == scope.op_slug,
                OpSnapshot.id == sub.snapshot_id,
            )
        )
        if not snap:
            _invalid("missing code snapshot")
        d.update(
            archive_sha256=snap.archive_sha256,
            materialized_sha256=snap.materialized_sha256,
        )
        if snap.materialized_sha256:
            d["version_hash"] = snap.materialized_sha256
    if source != "diagnostic" and not re.fullmatch(
        "[a-f0-9]{64}", d.get("version_hash", "")
    ):
        _invalid("missing materialized version")
    times, best = sub.vis_times_json, sub.best_times_json
    d.update(
        submission_id=sub.submission_id,
        actual_score=sub.score,
        observed_at=sub.reported_at.isoformat(),
        submission_type=source,
        points=[
            {"id": k, "latency_us": v, "tbest_us": best.get(k)}
            for k, v in times.items()
        ],
        tbest_snapshot_id=fingerprint(best),
        hub_receipt_id=str(sub.id),
    )
    e.observed_at = sub.reported_at
    e.execution = "success"
    e.validity = "valid"


def _prepare(e, session, principal, batch, rows, now, review):
    d = e.data
    if e.available_at > now:
        _invalid("future availability")
    if not e.restricted and contains_restricted(d):
        _invalid("submit an approved reference instead of restricted data")
    if e.restricted:
        if (
            e.kind != "evidence"
            or set(d) - {"approved_ref", "artifact_hash"}
            or not isinstance(d.get("approved_ref"), str)
            or not re.fullmatch(r"[\w.-]{1,128}", d["approved_ref"])
        ):
            _invalid("restricted material requires an opaque approved reference only")
        if e.subject or e.attribute or e.reason or e.context:
            _invalid("unexpected restricted metadata")
    if (
        e.acceptance in ("withdrawn", "accepted", "returned", "partial")
        or e.supersedes
        or e.kind == "acceptance"
    ):
        if "maintainer:write" not in principal.scopes:
            raise ApiError(403, "FORBIDDEN", "Review requires maintainer permission")
    if e.supersedes:
        old = rows[e.supersedes]
        if e.kind not in (old.kind, "revision"):
            _invalid("replacement kind mismatch")
        if any(r.record_json["supersedes"] == e.supersedes for r in rows.values()):
            _invalid("target already revised")
    if any(rows[x].available_at > e.available_at for x in e.links):
        _invalid("dependency unavailable at observation cutoff")
    if e.kind == "rule" and d.get("status") not in (
        "verified",
        "historical",
        "candidate",
        "partial",
        "expired",
    ):
        _invalid("unknown rule status")
    if (
        e.kind == "rule"
        and d.get("status") == "verified"
        and "maintainer:write" not in principal.scopes
    ):
        raise ApiError(
            403, "FORBIDDEN", "Rule verification requires maintainer permission"
        )
    if e.kind == "rule" and d.get("rule_id", e.id) != e.id:
        _invalid("rule identity mismatch")
    if e.kind == "snapshot":
        if "judge_submission_id" in d and "maintainer:write" not in principal.scopes:
            raise ApiError(
                403, "FORBIDDEN", "Native main receipts require maintainer review"
            )
        if "probe_record_id" in d or "judge_submission_id" in d:
            _attach_receipt(session, principal.space_id, batch.scope, e)
        elif (
            not d.get("submission_id")
            or not d.get("observed_at")
            or stamp(d["observed_at"]) > e.available_at.timestamp()
        ):
            _invalid("snapshot requires a dated receipt")
        else:
            d.pop("hub_receipt_id", None)
            if session.scalar(
                select(JudgeSubmission.id).where(
                    JudgeSubmission.space_id == principal.space_id,
                    JudgeSubmission.submission_id == d["submission_id"],
                )
            ):
                _invalid("known Hub receipt needs native provenance")
        if (
            not d.get("tbest_snapshot_id")
            or not d.get("rule_id")
            or d["rule_id"] not in e.depends_on
            or rows[d["rule_id"]].kind != "rule"
        ):
            _invalid("snapshot needs rule dependency and TBest identity")
        for row in rows.values():
            prior = row.record_json["data"]
            if (
                row.kind == "snapshot"
                and prior.get("submission_id") == d["submission_id"]
                and not e.supersedes
            ):
                if prior.get("version_hash") != d.get("version_hash") or (
                    prior.get("tbest_snapshot_id") == d["tbest_snapshot_id"]
                    and prior.get("actual_score") != d.get("actual_score")
                ):
                    _invalid("same receipt conflicts with previous snapshot")
    if e.kind in ("experiment", "snapshot", "rule"):
        for field in ("platform", "competition_id", "problem_id", "op_slug"):
            if field in d and d[field] != getattr(batch.scope, field):
                _invalid("scope mismatch")
        for field in (
            "testset_id",
            "panel_hash",
            "device",
            "toolchain",
            "statistic",
            "runner_hash",
            "host_hash",
            "kernel_hash",
            "rule_id",
            "tbest_snapshot_id",
        ):
            if isinstance(d.get(field), str) and d[field].strip():
                if e.context.get(field, d[field]) != d[field]:
                    _invalid("contradictory scope conditions")
                e.context[field] = d[field]
        if e.kind == "rule":
            e.context["rule_id"] = e.id
    if e.kind == "experiment" and "window" in d:
        window = d["window"]
        if (
            not isinstance(window, list)
            or len(window) != 2
            or not all(type(i) is int for i in window)
            or not 1 <= window[0] <= window[1] <= d["launch_count"]
        ):
            _invalid("invalid inclusive launch window")
    if "source_files" in d:
        files = d["source_files"]
        if (
            not isinstance(files, dict)
            or not files
            or any(
                not path
                or path.startswith("/")
                or ":" in path
                or "\\" in path
                or any(part in (".", "..", "") for part in path.split("/"))
                or not re.fullmatch("[a-f0-9]{64}", h)
                for path, h in files.items()
            )
        ):
            _invalid("expected relative paths and SHA256 values")
        if d.get("version_hash", fingerprint(files)) != fingerprint(files):
            _invalid("source manifest mismatch")
        d["version_hash"] = fingerprint(files)
    for k in ("version_hash", "artifact_hash", "submission_id", "run_id"):
        if k in d and (not isinstance(d[k], str) or not d[k].strip()):
            _invalid("invalid identity")
    if e.kind == "claim" and e.verdict in ("confirmed", "range"):
        if not any(
            rows[k].kind
            in (
                "observation",
                "evidence",
                "snapshot",
                "experiment",
                "relation",
                "calculation",
            )
            and rows[k].record_json["execution"] == "success"
            and rows[k].record_json["validity"] == "valid"
            and not rows[k].result_json.get("missing")
            for k in e.supports
        ):
            _invalid("confirmation needs a successful valid measurement")
    if e.kind == "claim" and e.grade == "A":
        if not any(
            rows[k].kind in ("evidence", "observation", "snapshot")
            and rows[k].record_json["validity"] == "valid"
            and (
                re.fullmatch(
                    "[a-f0-9]{64}", rows[k].record_json["data"].get("artifact_hash", "")
                )
                or (
                    rows[k].kind == "snapshot"
                    and rows[k].record_json["data"].get("hub_receipt_id")
                )
            )
            for k in e.supports
        ):
            _invalid("grade A needs a direct, fingerprinted source")
    if e.kind == "claim" and e.verdict == "confirmed":
        for key in e.supports:
            source = rows[key]
            if source.kind == "relation" and "solutions" in source.record_json["data"]:
                agreed = source.result_json["consensus"]
                if e.attribute not in agreed or fingerprint(
                    agreed[e.attribute]
                ) != fingerprint(False if e.value_state == "FALSE" else d["value"]):
                    _invalid("attribute not shared by all solutions")
    if e.kind == "relation" and "solutions" in d:
        if not isinstance(d["solutions"], list):
            _invalid("expected a list of feasible solutions")
        return {
            "consensus": consensus(d["solutions"]),
            "solution_count": len(d["solutions"]),
        }
    if e.operation:
        if any(
            rows[k].kind == "snapshot"
            and (
                rows[k].record_json["validity"] != "valid"
                or rows[k].record_json["execution"] != "success"
            )
            for k in e.parents
        ):
            return unavailable("unverified snapshot")
        status = review(e.parents)
        if any(k in status or rows[k].record_json["restricted"] for k in e.parents):
            return unavailable("withdrawn, unresolved or restricted input")
        if e.kind == "prediction":
            cutoff = stamp(d["data_cutoff"])
            if cutoff > e.available_at.timestamp():
                _invalid("prediction precedes data cutoff")
            if d.get("kind") == "prospective":
                if any(
                    r.kind == "snapshot"
                    and r.record_json["data"].get("version_hash")
                    == d.get("candidate_hash")
                    for r in rows.values()
                ):
                    _invalid("target already known")
                e.available_at = now
            if any(rows[k].available_at.timestamp() > cutoff for k in e.parents):
                return unavailable("future input")
        return compute(e, rows, fingerprint(batch.scope.model_dump()), now)
    return {}


def contains_restricted(value):
    if isinstance(value, dict):
        return value.get("restricted", False) not in (False, "false", None, "") or any(
            contains_restricted(v) for v in value.values()
        )
    if isinstance(value, list):
        return any(contains_restricted(v) for v in value)
    return False


def _check_json(value):
    raw = json.dumps(value, ensure_ascii=False, allow_nan=False)
    if len(raw.encode()) > MAX_BATCH_BYTES or "\\u0000" in raw:
        _invalid("oversized or invalid JSON")


def ingest(session: Session, principal: Principal, batch: Batch):
    """Stable scoped lock; validation precedes insertion, including for dry runs."""
    if not {"knowledge:read", "proposals:write"} <= principal.scopes:
        raise ApiError(
            403, "FORBIDDEN", "Research imports require read and write scopes"
        )
    identity = batch.scope.model_dump()
    token = fingerprint(identity)
    session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:scope,0))"),
        {"scope": f"research:{principal.space_id}:{token}"},
    )
    rows = _load(session, principal.space_id, batch.scope)
    now = datetime.now(timezone.utc)
    metadata = batch.model_dump(exclude={"entries", "scope", "dry_run"})
    new = []
    results = {}
    entries = {}
    pending = list(rows.values())
    unreviewed = set()
    status = None

    def review(parents=None):
        nonlocal status
        # Validate only at the original review points, so earlier permission
        # and conflict errors still take precedence over later graph errors.
        for row in pending:
            entry = Entry.model_validate(row.record_json)
            entries[row.entry_id] = entry
            # Claims, reviews and replacements can change earlier records.
            if entry.kind in ("claim", "acceptance") or entry.supersedes:
                status = None
        pending.clear()
        # Independent calculations can share the graph of their inputs.
        # Always rebuild for the final audit and before using a new result.
        if status is None or parents is None or not parents.isdisjoint(unreviewed):
            status, _ = graph(entries, {})
            unreviewed.clear()
        return status

    try:
        _check_json(batch.model_dump(mode="json"))
        for original in batch.entries:
            e = original.model_copy(deep=True)
            key = e.id
            digest = fingerprint([metadata, e.model_dump(mode="json")])
            if key in rows:
                if digest != rows[key].fingerprint:
                    raise ApiError(
                        409,
                        "RESEARCH_ID_CONFLICT",
                        "Reused identifier with different content; append a revision",
                    )
                results[key] = rows[key].result_json
                continue
            if any(k not in rows for k in e.links):
                _invalid("missing or out-of-scope dependency")
            result = _prepare(e, session, principal, batch, rows, now, review)
            _check_json(result)
            e.data["_origin"] = metadata
            values = dict(
                space_id=principal.space_id,
                scope_hash=token,
                scope_json=identity,
                entry_id=key,
                kind=e.kind,
                fingerprint=digest,
                actor_id=principal.agent_id,
                available_at=e.available_at,
                created_at=now,
                record_json=e.model_dump(mode="json"),
                result_json=result,
            )
            rows[key] = ResearchEntry(**values)
            pending.append(rows[key])
            unreviewed.add(key)
            results[key] = result
            new.append(values)
        status = review()
        counts = summary(entries, {k: r.result_json for k, r in rows.items()}, status)
    except (
        ValueError,
        KeyError,
        TypeError,
        ArithmeticError,
        AttributeError,
        IndexError,
        RecursionError,
    ) as exc:
        raise ApiError(
            422, "INVALID_RESEARCH_ENTRY", "Invalid research data or scoring inputs"
        ) from exc
    if not batch.dry_run:
        session.flush()
        if new:
            # No generated IDs are needed. Emit one INSERT for the validated
            # batch instead of one INSERT RETURNING round trip per row.
            session.execute(insert(ResearchEntry).values(new))
    return {
        "dry_run": batch.dry_run,
        "new": len(new),
        "duplicates": len(batch.entries) - len(new),
        "results": results,
        "audit": counts,
    }
