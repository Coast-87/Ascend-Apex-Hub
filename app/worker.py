import argparse
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from uuid import UUID, uuid4

from sqlalchemy import and_, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.db import create_database_engine
from app.governance.queue import Lease, claim_job, complete_job, lock_lease, retry_job
from app.governance.rules import Action, Decision, assess, claim_fingerprint
from app.governance.verification import (
    reap_expired_verification_tasks,
    record_verification_task,
)
from app.models import (
    AuditEvent,
    Evidence,
    EvidenceVerification,
    Proposal,
    ProposalEvent,
    ProposalEvidence,
    Space,
)
from app.publisher.schemas import ReleaseEntry
from app.publisher.service import (
    PublisherError,
    get_head,
    load_snapshot,
    next_revision,
    publish_entry,
)

logger = logging.getLogger(__name__)
PUBLISHABLE = {
    Action.CREATE_ENTRY,
    Action.SPLIT_SCOPE,
    Action.MERGE_EVIDENCE,
    Action.CREATE_REVISION,
}


def _authorized_evidence(session: Session, proposal: Proposal) -> list[dict]:
    rows = session.execute(
        select(Evidence, EvidenceVerification.evidence_id)
        .join(ProposalEvidence, ProposalEvidence.evidence_id == Evidence.id)
        .outerjoin(
            EvidenceVerification,
            and_(
                EvidenceVerification.evidence_id == Evidence.id,
                EvidenceVerification.space_id == Evidence.space_id,
                EvidenceVerification.team_id == Evidence.team_id,
            ),
        )
        .where(
            ProposalEvidence.proposal_id == proposal.id,
            Evidence.space_id == proposal.space_id,
            Evidence.team_id == proposal.team_id,
        )
    )
    return [
        {
            **item.payload,
            "id": str(item.id),
            "verification_status": "verified"
            if verified_id is not None
            else "unverified",
        }
        for item, verified_id in rows
    ]


def _release_entry(
    session: Session,
    proposal: Proposal,
    decision: Decision,
    snapshot: list[ReleaseEntry],
) -> ReleaseEntry:
    evidence_ids = {UUID(evidence_id) for evidence_id in decision.evidence_ids}
    claim = dict(proposal.payload["claim"])
    grade = proposal.payload["requested_grade"]
    fallback_stmt = {
        "improvement": "核验的配对实测支持该指标改善。",
        "regression": "核验的配对实测记录到该指标退化。",
        "neutral": "核验的配对实测未确认该指标有明确变化。",
        "unsupported": "核验的实验记录显示该方案未通过正确性检查。",
        "compatible": "核验的实验记录显示该方案通过正确性检查。",
        "required": "核验的实验记录支持结构化命题。",
    }.get(claim["effect"], "核验的实验记录支持该结构化命题。")
    claim["statement"] = str(claim.get("statement") or "").strip() or fallback_stmt
    payload = {
        "category": proposal.payload["category"],
        "claim": claim,
        "scope": proposal.payload["scope"],
        "boundary": str(proposal.payload.get("boundary") or "").strip()
        or "发布结论仅适用于列出的已核验实验条件。",
        "source_claim_hash": claim_fingerprint(proposal.payload),
    }
    payload["evidence_fingerprints"] = sorted(set(decision.evidence_fingerprints))
    if decision.action not in {Action.MERGE_EVIDENCE, Action.CREATE_REVISION}:
        return ReleaseEntry(
            entry_id=uuid4(),
            revision=1,
            payload=payload,
            grade=grade,
            evidence_ids=sorted(evidence_ids),
        )

    target = next(
        entry for entry in snapshot if str(entry.entry_id) == decision.targets[0]["id"]
    )
    evidence_ids.update(target.evidence_ids)
    fingerprints = set(target.payload.get("evidence_fingerprints", [])) | set(
        decision.evidence_fingerprints
    )
    return ReleaseEntry(
        entry_id=target.entry_id,
        revision=next_revision(session, proposal.space_id, target.entry_id),
        payload={**target.payload, "evidence_fingerprints": sorted(fingerprints)},
        grade="L2" if "L2" in {target.grade, grade} else "L1",
        enforcement=target.enforcement,
        evidence_ids=sorted(evidence_ids),
    )


def _is_auto_verifiable_measurement(payload: dict) -> bool:
    if payload.get("source_type") != "direct_measurement":
        return False
    if payload.get("opp_path_verified") is not True:
        return False
    if payload.get("correctness_result") not in {"passed", "failed"}:
        return False
    reps = payload.get("repetition_count")
    if type(reps) is not int or reps < 3:
        return False
    if not payload.get("artifact_sha256"):
        return False
    return True


def _auto_verify_linked_evidence(session: Session, proposal: Proposal) -> int:
    rows = session.execute(
        select(Evidence, EvidenceVerification.evidence_id)
        .join(ProposalEvidence, ProposalEvidence.evidence_id == Evidence.id)
        .outerjoin(
            EvidenceVerification,
            and_(
                EvidenceVerification.evidence_id == Evidence.id,
                EvidenceVerification.space_id == Evidence.space_id,
                EvidenceVerification.team_id == Evidence.team_id,
            ),
        )
        .where(
            ProposalEvidence.proposal_id == proposal.id,
            Evidence.space_id == proposal.space_id,
            Evidence.team_id == proposal.team_id,
        )
    )
    verified = 0
    for item, existing_ver in rows:
        if existing_ver is None and _is_auto_verifiable_measurement(item.payload or {}):
            session.add(
                EvidenceVerification(
                    evidence_id=item.id,
                    space_id=item.space_id,
                    team_id=item.team_id,
                    reason="AUTO_VERIFIED_BY_GOVERNOR",
                )
            )
            session.add(
                AuditEvent(
                    space_id=item.space_id,
                    team_id=item.team_id,
                    action="evidence.verified",
                    entity_id=item.id,
                    details={"reason": "AUTO_VERIFIED_BY_GOVERNOR", "auto": True},
                )
            )
            verified += 1
    if verified:
        session.flush()
    return verified


def _decide(
    session: Session,
    lease: Lease,
    *,
    publish: bool,
    auto_verify_evidence: bool = False,
) -> None:
    if lock_lease(session, lease.job_id, lease.lease_token) is None:
        return
    proposal = session.get(Proposal, lease.proposal_id)
    if proposal is None:
        raise RuntimeError("Missing leased proposal")
    head = get_head(session, proposal.space_id)
    policy_version = session.scalar(
        select(Space.policy_version).where(Space.id == proposal.space_id)
    )
    snapshot = (
        load_snapshot(session, proposal.space_id, release_seq=head.head_seq)
        if head.head_seq
        else []
    )
    if proposal.payload.get("operation") == "propose_family":
        decision = Decision(
            Action.PROTECTED_REVIEW,
            ("FAMILY_REVIEW_REQUIRED",),
            base_head_seq=head.head_seq,
        )
    else:
        if auto_verify_evidence:
            _auto_verify_linked_evidence(session, proposal)
        decision = assess(
            {**proposal.payload, "base_head_seq": head.head_seq},
            _authorized_evidence(session, proposal),
            [entry.model_dump(mode="json") for entry in snapshot],
        )

    reason = decision.reason_codes[0]
    state = {
        Action.NEEDS_EVIDENCE: "needs_evidence",
        Action.REQUEST_VERIFICATION: "needs_evidence",
        Action.MARK_DISPUTED: "disputed",
        Action.REJECT: "rejected",
    }.get(decision.action, "reviewing")
    if decision.action in PUBLISHABLE and publish:
        entry = _release_entry(session, proposal, decision, snapshot)
        actual = publish_entry(
            session,
            proposal.space_id,
            expected_head=head.head_seq,
            expected_epoch=head.invalidation_epoch,
            entry=entry,
            policy_version=policy_version,
        )
        proposal.published_release = actual.release_seq
        state = "accepted"
        try:
            from app.platform.events import emit_activity

            stmt_preview = str(
                (proposal.payload.get("claim") or {}).get("statement") or ""
            )[:120]
            with session.begin_nested():
                emit_activity(
                    session,
                    space_id=proposal.space_id,
                    op_slug=str(
                        (proposal.payload.get("scope") or {}).get("operator") or ""
                    )[:80]
                    or None,
                    actor_name="governor",
                    kind="kb.published",
                    severity="success",
                    summary=f"治理引擎已自动发布知识条目（v{actual.release_seq}）：{stmt_preview or proposal.id}",
                    payload={
                        "proposal_id": str(proposal.id),
                        "entry_id": str(entry.entry_id),
                        "release_seq": int(actual.release_seq),
                    },
                )
        except Exception:
            pass
    elif decision.action in PUBLISHABLE:
        reason = "SHADOW_REVIEW"

    if not complete_job(
        session, lease.job_id, lease.lease_token, details={"decision": decision.action}
    ):
        raise LeaseExpired("Job lease expired during assessment")
    proposal.status = state
    record_verification_task(session, proposal, decision)
    session.add(
        ProposalEvent(
            space_id=proposal.space_id,
            team_id=proposal.team_id,
            proposal_id=proposal.id,
            state=state,
            reason_code=reason,
        )
    )
    session.add(
        AuditEvent(
            space_id=proposal.space_id,
            team_id=proposal.team_id,
            action="governance.assessed",
            entity_id=proposal.id,
            details={
                "decision": asdict(decision),
                "published_release": proposal.published_release,
                "shadow": not publish,
            },
        )
    )


class LeaseExpired(Exception):
    pass


def process_one(
    engine, *, publish: bool = False, auto_verify_evidence: bool = False
) -> bool:
    with Session(engine) as session, session.begin():
        reap_expired_verification_tasks(session)
        lease = claim_job(session)
    if lease is None:
        return False
    try:
        with Session(engine) as session, session.begin():
            _decide(
                session,
                lease,
                publish=publish,
                auto_verify_evidence=auto_verify_evidence,
            )
    except LeaseExpired:
        logger.info("Lease expired for job %s", lease.job_id)
    except (PublisherError, OperationalError) as error:
        reason = (
            error.code if isinstance(error, PublisherError) else "DATABASE_UNAVAILABLE"
        )
        with Session(engine) as session, session.begin():
            retry_job(session, lease.job_id, lease.lease_token, reason=reason)
    return True


BOARD_SYNC_INTERVAL_SEC = 150.0
SKILL_EVOLVE_INTERVAL_SEC = 60.0
COMMANDER_SCAN_INTERVAL_SEC = 60.0
KB_CURATION_SCAN_INTERVAL_SEC = 300.0


def _kb_curator_enabled() -> bool:
    import os

    return os.getenv("APEX_KB_CURATOR_ENABLED", "1").strip().lower() not in {
        "0",
        "false",
        "no",
        "off",
    }


def process_one_kb_curation(engine) -> bool:
    """Process one pending KB curation item deterministically."""
    if not _kb_curator_enabled():
        return False
    from app.platform.kb_curator import process_one_curation_cycle

    return process_one_curation_cycle(engine)


def run_kb_curation_scan_all(engine) -> None:
    """Run periodic KB curation scans across all spaces."""
    if not _kb_curator_enabled():
        return
    from app.platform.kb_curator import run_periodic_curation_scan

    with Session(engine) as session:
        space_ids = list(session.scalars(select(Space.id)))
    for space_id in space_ids:
        try:
            with Session(engine) as session, session.begin():
                run_periodic_curation_scan(session, space_id)
        except Exception:
            logger.exception("KB curation scan failed for space %s", space_id)


def run_platform_maintenance(
    engine,
    *,
    sync_board: bool = False,
    evolve_skills_flag: bool = True,
    scan_commander: bool = False,
) -> dict:
    """Run deterministic platform maintenance across all spaces.

    Reaps expired bucket leases, reaps offline NPU nodes, reaps stale judge
    submissions, optionally evolves skills, synchronizes leaderboard metrics,
    and runs anomaly/commander ticket scans.
    """
    from app.platform import commander, compute, judge, probes, skill_engine, workflow

    summary: dict[str, int] = {
        "spaces": 0,
        "expired_leases_reaped": 0,
        "offline_nodes_reaped": 0,
        "stale_submissions_reaped": 0,
        "expired_probes_reaped": 0,
        "skills_evolved": 0,
        "boards_synced": 0,
        "commander_tickets_opened": 0,
        "commander_tickets_executed": 0,
    }
    with Session(engine) as session:
        space_ids = list(session.scalars(select(Space.id)).all())

    summary["spaces"] = len(space_ids)
    for space_id in space_ids:
        try:
            with Session(engine) as session, session.begin():
                reap_leases_fn = getattr(workflow, "reap_expired_leases", None)
                if callable(reap_leases_fn):
                    reaped = reap_leases_fn(session, space_id)
                    if isinstance(reaped, int):
                        summary["expired_leases_reaped"] += reaped

                reap_nodes_fn = getattr(compute, "reap_offline_nodes", None) or getattr(
                    compute, "reap_stale_nodes", None
                )
                if callable(reap_nodes_fn):
                    offline = reap_nodes_fn(session, space_id)
                    if isinstance(offline, int):
                        summary["offline_nodes_reaped"] += offline

                reap_judge_fn = getattr(judge, "reap_stale_judge_submissions", None)
                if callable(reap_judge_fn):
                    stale_subs = reap_judge_fn(session, space_id)
                    if isinstance(stale_subs, int):
                        summary["stale_submissions_reaped"] += stale_subs
                    elif isinstance(stale_subs, dict):
                        summary["stale_submissions_reaped"] += int(
                            stale_subs.get("requeued_submissions", 0)
                            + stale_subs.get("uncertain_submissions", 0)
                        )

                reap_probes_fn = getattr(probes, "reap_expired_probes", None)
                if callable(reap_probes_fn):
                    reaped_p = reap_probes_fn(session, space_id)
                    if isinstance(reaped_p, int):
                        summary["expired_probes_reaped"] += reaped_p

                if evolve_skills_flag:
                    evolve_fn = getattr(skill_engine, "evolve_skills", None)
                    if callable(evolve_fn):
                        res = evolve_fn(session, space_id)
                        if res:
                            summary["skills_evolved"] += 1

                if sync_board:
                    sync_fn = getattr(workflow, "sync_board_for_space", None)
                    if callable(sync_fn):
                        sync_fn(session, space_id, overwrite_scores=True)
                        summary["boards_synced"] += 1
        except Exception:
            logger.exception("Platform maintenance failed for space %s", space_id)

        # Isolate commander anomaly scan + LLM calls outside deterministic maintenance transaction
        if scan_commander:
            try:
                with Session(engine, expire_on_commit=False) as cmd_session:
                    cmd_res = commander.run_commander_maintenance(cmd_session, space_id)
                    summary["commander_tickets_opened"] += int(
                        cmd_res.get("tickets_opened", 0)
                    )
                    summary["commander_tickets_executed"] += int(
                        cmd_res.get("tickets_executed", 0)
                    )
            except Exception:
                logger.exception("Commander maintenance failed for space %s", space_id)

    return summary


def process_one_command_center_message(engine) -> bool:
    """Consume one human commander dialogue message outside the API request path."""
    from app.platform.command_center.executor import (
        process_one_command_center_message as process,
    )

    return process(engine)


def process_one_command_center_task(engine) -> bool:
    """Dispatch one approved Command Center task outside the API request path."""
    from app.platform.command_center.dispatcher import (
        dispatch_one_command_center_task,
    )

    return dispatch_one_command_center_task(engine)


def process_one_supervisor_cycle(engine) -> bool:
    """Run one bounded per-op supervisor cycle outside governance maintenance."""
    from app.platform.command_center.supervisor import (
        process_one_supervisor_cycle as process,
    )

    return process(engine)


def _run_commander_scan(engine) -> None:
    """Run legacy anomaly decisions independently of the deterministic cycles."""
    from app.platform import commander

    with Session(engine) as session:
        space_ids = list(session.scalars(select(Space.id)))
    for space_id in space_ids:
        try:
            with Session(engine, expire_on_commit=False) as session:
                commander.run_commander_maintenance(session, space_id)
        except Exception:
            logger.exception("Commander maintenance failed for space %s", space_id)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Process durable knowledge governance jobs"
    )
    parser.add_argument("--once", action="store_true")
    parser.add_argument(
        "--publish",
        action="store_true",
        help="Enable deterministic publication in this worker",
    )
    parser.add_argument(
        "--auto-verify-evidence",
        action="store_true",
        help="Automatically verify compliant direct_measurement evidence",
    )
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    engine = create_database_engine()
    last_board_sync: float | None = None
    last_skill_evolve: float | None = None
    last_commander_scan: float | None = None
    last_kb_curation_scan: float | None = None
    from app.platform.command_center.council_worker import process_one_council

    council = None
    model_workers = ThreadPoolExecutor(max_workers=3, thread_name_prefix="commander")
    dialogue = None
    scan = None
    try:
        while True:
            try:
                processed = process_one(
                    engine,
                    publish=args.publish,
                    auto_verify_evidence=args.auto_verify_evidence,
                )
            except Exception:
                logger.exception("Knowledge governance worker cycle failed")
                processed = False
            try:
                if args.once:
                    processed = process_one_council(engine) or processed
                elif council is None or council.done():
                    previous = council
                    council = model_workers.submit(process_one_council, engine)
                    if previous is not None:
                        processed = previous.result() or processed
            except Exception:
                logger.exception("Council worker cycle failed")
            command_center_processed = False
            try:
                if args.once:
                    command_center_processed = process_one_command_center_message(
                        engine
                    )
                elif dialogue is None or dialogue.done():
                    previous = dialogue
                    dialogue = model_workers.submit(
                        process_one_command_center_message, engine
                    )
                    if previous is not None:
                        command_center_processed = previous.result()
            except Exception:
                logger.exception("Command-center worker cycle failed")
            try:
                command_center_task_processed = process_one_command_center_task(engine)
            except Exception:
                logger.exception("Command-center task dispatch cycle failed")
                command_center_task_processed = False
            try:
                supervisor_processed = process_one_supervisor_cycle(engine)
            except Exception:
                logger.exception("Supervisor worker cycle failed")
                supervisor_processed = False
            try:
                kb_curation_processed = process_one_kb_curation(engine)
            except Exception:
                logger.exception("KB curation worker cycle failed")
                kb_curation_processed = False
            now = time.monotonic()
            should_scan_kb_curation = (
                args.once
                or last_kb_curation_scan is None
                or (now - last_kb_curation_scan) >= KB_CURATION_SCAN_INTERVAL_SEC
            )
            if should_scan_kb_curation:
                try:
                    run_kb_curation_scan_all(engine)
                except Exception:
                    logger.exception("Periodic KB curation scan failed")
                last_kb_curation_scan = now
            should_sync_board = (
                args.once
                or last_board_sync is None
                or (now - last_board_sync) >= BOARD_SYNC_INTERVAL_SEC
            )
            should_evolve_skills = (
                args.once
                or last_skill_evolve is None
                or (now - last_skill_evolve) >= SKILL_EVOLVE_INTERVAL_SEC
            )
            should_scan_commander = (
                args.once
                or last_commander_scan is None
                or (now - last_commander_scan) >= COMMANDER_SCAN_INTERVAL_SEC
            )
            if (
                not args.once
                and should_scan_commander
                and (scan is None or scan.done())
            ):
                previous_scan = scan
                scan = model_workers.submit(_run_commander_scan, engine)
                last_commander_scan = now
                if previous_scan is not None:
                    try:
                        previous_scan.result()
                    except Exception:
                        logger.exception("Commander scan failed")
            run_platform_maintenance(
                engine,
                sync_board=should_sync_board,
                evolve_skills_flag=should_evolve_skills,
                scan_commander=args.once,
            )
            if (
                command_center_processed
                or command_center_task_processed
                or supervisor_processed
                or kb_curation_processed
            ):
                # The worker loop reports this through normal logging and then
                # immediately checks for another queued dialogue message.
                processed = True
            if should_sync_board:
                last_board_sync = now
            if should_evolve_skills:
                last_skill_evolve = now
            if args.once:
                return
            if not processed:
                time.sleep(2)
    finally:
        model_workers.shutdown(wait=True, cancel_futures=True)
        engine.dispose()


if __name__ == "__main__":
    main()
