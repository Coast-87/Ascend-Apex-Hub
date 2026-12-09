import argparse
import logging
import time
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
    try:
        while True:
            processed = process_one(
                engine,
                publish=args.publish,
                auto_verify_evidence=args.auto_verify_evidence,
            )
            if args.once:
                return
            if not processed:
                time.sleep(2)
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
