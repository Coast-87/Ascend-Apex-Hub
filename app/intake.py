import hashlib
import json
from uuid import UUID

from sqlalchemy import and_, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.auth import Principal
from app.errors import ApiError
from app.models import (
    AuditEvent,
    DistillationBatch,
    Evidence,
    Job,
    Proposal,
    ProposalEvent,
    ProposalEvidence,
)
from app.schemas import BatchInput, CandidateInput, EvidenceInput, ProtocolModel


def _payload(model: ProtocolModel) -> tuple[dict, str]:
    payload = model.model_dump(mode="json", by_alias=True, exclude_none=True)
    payload_bytes = json.dumps(
        payload,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    ).encode()
    return payload, hashlib.sha256(payload_bytes).hexdigest()


def _same_payload(stored_hash: str, incoming_hash: str) -> None:
    if stored_hash != incoming_hash:
        raise ApiError(
            409,
            "IDEMPOTENCY_CONFLICT",
            "The key or round already has a different payload",
        )


def _ownership(principal: Principal) -> dict:
    return {"space_id": principal.space_id, "team_id": principal.team_id}


def audit(
    session: Session,
    principal: Principal,
    entity_id: UUID,
    action: str,
    identifier: UUID,
    details: dict,
) -> None:
    session.execute(
        insert(AuditEvent.__table__)
        .inline()
        .values(
            **_ownership(principal),
            actor_id=principal.agent_id,
            action=action,
            entity_id=entity_id,
            details=details,
            request_id=identifier,
        )
    )


def _require_evidence(session: Session, principal: Principal, ids: list[UUID]) -> None:
    if not ids:
        return
    visible = set(
        session.scalars(
            select(Evidence.id)
            .filter_by(**_ownership(principal))
            .where(Evidence.id.in_(ids))
        )
    )
    if visible != set(ids):
        raise ApiError(
            422, "EVIDENCE_REQUIRED", "One or more evidence references are unavailable"
        )


def add_evidence(
    session: Session, principal: Principal, item: EvidenceInput, identifier: UUID
) -> tuple[UUID, bool]:
    payload, digest = _payload(item)
    owner = _ownership(principal)
    evidence_id = session.scalar(
        insert(Evidence)
        .values(
            **owner,
            actor_id=principal.agent_id,
            idempotency_key=item.idempotency_key,
            payload=payload,
            payload_hash=digest,
            artifact_sha256=item.artifact_sha256,
        )
        .on_conflict_do_nothing(
            index_elements=["space_id", "team_id", "idempotency_key"]
        )
        .returning(Evidence.id)
    )
    if evidence_id is not None:
        audit(session, principal, evidence_id, "evidence.received", identifier, {})
        return evidence_id, False
    existing = session.scalars(
        select(Evidence).filter_by(**owner, idempotency_key=item.idempotency_key)
    ).one()
    _same_payload(existing.payload_hash, digest)
    return existing.id, True


def add_proposal(
    session: Session,
    principal: Principal,
    item: CandidateInput,
    identifier: UUID,
    *,
    batch_id: UUID | None = None,
) -> tuple[UUID, bool]:
    payload, digest = _payload(item)
    owner = _ownership(principal)
    _require_evidence(session, principal, item.evidence_ids)
    proposal_id = session.scalar(
        insert(Proposal)
        .values(
            **owner,
            idempotency_key=item.idempotency_key,
            actor_id=principal.agent_id,
            payload=payload,
            payload_hash=digest,
            batch_id=batch_id,
            base_release=item.base_release,
            expected_revision=item.expected_revision,
        )
        .on_conflict_do_nothing(
            index_elements=["space_id", "team_id", "idempotency_key"]
        )
        .returning(Proposal.id)
    )
    if proposal_id is None:
        existing = session.scalars(
            select(Proposal).filter_by(**owner, idempotency_key=item.idempotency_key)
        ).one()
        _same_payload(existing.payload_hash, digest)
        if batch_id is not None and existing.batch_id != batch_id:
            raise ApiError(
                409,
                "IDEMPOTENCY_CONFLICT",
                "A proposal key is already bound to another submission",
            )
        return existing.id, True

    session.add_all(
        ProposalEvidence(**owner, proposal_id=proposal_id, evidence_id=evidence_id)
        for evidence_id in item.evidence_ids
    )
    session.add(Job(**owner, proposal_id=proposal_id, job_key=f"govern:{proposal_id}"))
    session.add(
        ProposalEvent(
            **owner,
            proposal_id=proposal_id,
            state="pending",
            reason_code="RECEIVED",
            request_id=identifier,
        )
    )
    audit(session, principal, proposal_id, "proposal.received", identifier, {})
    return proposal_id, False


def add_batch(
    session: Session, principal: Principal, batch: BatchInput, identifier: UUID
) -> tuple[UUID, list[UUID], bool]:
    payload, digest = _payload(batch)
    owner = _ownership(principal)
    _require_evidence(session, principal, batch.evidence_refs)
    batch_id = session.scalar(
        insert(DistillationBatch)
        .values(
            **owner,
            actor_id=principal.agent_id,
            workspace_id=batch.workspace_id,
            round_id=batch.round_id,
            idempotency_key=batch.idempotency_key,
            payload=payload,
            payload_hash=digest,
        )
        .on_conflict_do_nothing()
        .returning(DistillationBatch.id)
    )
    if batch_id is None:
        existing = session.scalars(
            select(DistillationBatch)
            .filter_by(**owner)
            .where(
                or_(
                    DistillationBatch.idempotency_key == batch.idempotency_key,
                    and_(
                        DistillationBatch.workspace_id == batch.workspace_id,
                        DistillationBatch.round_id == batch.round_id,
                    ),
                )
            )
        ).all()
        if len(existing) != 1:
            raise ApiError(
                409,
                "IDEMPOTENCY_CONFLICT",
                "The key and the round refer to different batches",
            )
        _same_payload(existing[0].payload_hash, digest)
        ids_by_key = {
            key: proposal_id
            for key, proposal_id in session.execute(
                select(Proposal.idempotency_key, Proposal.id).filter_by(
                    **owner, batch_id=existing[0].id
                )
            )
        }
        return (
            existing[0].id,
            [ids_by_key[item.idempotency_key] for item in batch.proposals],
            True,
        )

    # Each transaction obtains overlapping proposal keys in the same order.
    ids_by_key = {
        item.idempotency_key: add_proposal(
            session, principal, item, identifier, batch_id=batch_id
        )[0]
        for item in sorted(
            batch.proposals, key=lambda proposal: proposal.idempotency_key
        )
    }
    audit(
        session,
        principal,
        batch_id,
        "batch.received",
        identifier,
        {"proposal_count": len(ids_by_key)},
    )
    return (
        batch_id,
        [ids_by_key[item.idempotency_key] for item in batch.proposals],
        False,
    )


def get_proposal(session: Session, principal: Principal, proposal_id: UUID) -> Proposal:
    proposal = session.scalar(
        select(Proposal).filter_by(**_ownership(principal), id=proposal_id)
    )
    if proposal is None:
        raise ApiError(404, "PROPOSAL_NOT_FOUND", "Proposal unavailable")
    return proposal
