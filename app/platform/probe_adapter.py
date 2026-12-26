"""Opt-in local adapter handshake. A discovery response never claims a lease."""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field
from sqlalchemy import select

from app.platform import probe_protocol as wire
from app.platform.probe_plans import Attempt, Ledger, check, digest, lock_space
from app.platform.research.schema import Key, Strict


class Adapter(Strict):
    protocol_version: Literal["2"]
    evidence_version: Literal["1"]
    op_slug: Key
    probe_kind: Key
    problem_types: Annotated[
        list[Literal["P1", "P2", "P3", "P4", "P5", "P6"]],
        Field(min_length=1, max_length=6),
    ]
    capabilities: wire.RequiredRefs
    materials: wire.RequiredRefs
    environments: wire.RequiredRefs
    routes: wire.RequiredRefs


class Pickup(Adapter):
    task_id: UUID
    revision: wire.Rev
    attempt_id: UUID
    offer: Key


class Report(Strict):
    protocol_version: Literal["2"]
    evidence_version: Literal["1"]
    task_id: UUID
    revision: wire.Rev
    attempt_id: UUID
    receipt: Key
    execution: Literal["success", "failed", "interrupted"]
    observations: list[wire.Observation] = Field(max_length=64)
    failure: Key | None = None


def _offer(ledger, attempt, adapter):
    row = ledger.latest()
    if (
        not row
        or row.revision != attempt.revision
        or not ledger.is_runner(row.revision)
    ):
        return
    doc = wire.Save.model_validate(row.payload["document"])
    p, b = doc.plan, doc.brief
    if (
        p.execution_mode != "device_measurement"
        or p.gate_snapshot_id is None
        or p.account_purpose is None
        or b.scope.op_slug != adapter.op_slug
        or b.probe_kind != adapter.probe_kind
        or p.material_ref not in adapter.materials
        or p.route_ref not in adapter.routes
        or p.environment not in adapter.environments
        or not set(p.required_capabilities) <= set(adapter.capabilities)
    ):
        return
    req = ledger.find("request", attempt.actor_id, attempt.request_id).payload[
        "document"
    ]
    qs = [q.model_dump() for q in b.questions if q.question_id in req["question_ids"]]
    if not all(q["problem_type"] in adapter.problem_types for q in qs):
        return
    work = dict(
        protocol_version="2",
        evidence_version="1",
        task_id=str(ledger.task),
        revision=row.revision,
        request_id=attempt.request_id,
        attempt_id=str(attempt.id),
        variant=req["variant"],
        purpose=req["purpose"],
        scope=b.scope.model_dump(),
        probe_kind=b.probe_kind,
        target_signature=b.target_signature,
        baseline=b.baseline,
        questions=qs,
        plan=p.model_dump(mode="json", exclude={"authorization_ref"}),
    )
    return {**work, "offer": digest(work)}


def negotiate(db, principal, adapter):
    claiming = isinstance(adapter, Pickup)
    if claiming:
        lock_space(db, principal.space_id)
    from app.platform.probe_plans import utcnow

    stmt = select(Attempt).where(
        Attempt.space_id == principal.space_id,
        Attempt.actor_id == principal.agent_id,
        Attempt.op_slug == adapter.op_slug,
        Attempt.state == "reserved",
        Attempt.origin == "protocol",
        Attempt.lease_until > utcnow(),
    )
    if claiming:
        stmt = stmt.where(
            Attempt.id == adapter.attempt_id,
            Attempt.task_id == adapter.task_id,
            Attempt.revision == adapter.revision,
        )
    items = []
    for attempt in db.scalars(stmt.order_by(Attempt.lease_until, Attempt.id)):
        ledger = Ledger(db, principal, attempt.task_id)
        work = _offer(ledger, attempt, adapter)
        if not work:
            continue
        if claiming:
            check(work["offer"] == adapter.offer, "OFFER_CHANGED")
            ledger.apply(
                wire.Move(
                    protocol_version="2",
                    task_id=adapter.task_id,
                    revision=adapter.revision,
                    attempt_id=attempt.id,
                    action="claim",
                )
            )
            return work
        items.append(work)
        if len(items) >= 16:
            break
    check(not claiming, "NO_COMPATIBLE_ATTEMPT")
    return {
        "protocol_version": "2",
        "items": items,
        "status": "offered" if items else "waiting_compatible_runner",
    }


def report(db, principal, body):
    ledger = Ledger(db, principal, body.task_id)
    lock_space(db, ledger.space)
    attempt = ledger.attempt(body)
    check(attempt.actor_id == ledger.actor, "ACTOR_NOT_AUTHORIZED", 403)
    doc = body.model_dump(mode="json")
    prior = ledger.find("adapter_report", body.attempt_id)
    if prior:
        check(prior.payload == doc, "REPORT_CONFLICT")
        return {"replayed": True, "execution": body.execution}
    success = body.execution == "success"
    check(
        success == bool(body.observations) and success != bool(body.failure),
        "MISSING_RESULT",
        422,
    )
    check(
        len({o.observation_id for o in body.observations}) == len(body.observations),
        "DUPLICATE_OBSERVATION",
        422,
    )
    check(attempt.state in {"claimed", "uncertain"}, "INVALID_ATTEMPT_TRANSITION")
    ledger.apply(
        wire.Move(
            protocol_version="2",
            task_id=body.task_id,
            revision=body.revision,
            attempt_id=body.attempt_id,
            action="consumed",
            receipt=body.receipt,
        )
    )
    for o in body.observations:
        check(
            (o.task_id, o.revision, o.attempt_id, o.request_id, o.source)
            == (
                body.task_id,
                body.revision,
                attempt.id,
                attempt.request_id,
                body.receipt,
            ),
            "SOURCE_MISMATCH",
        )
        ledger.apply(o)
    ledger.record("adapter_report", (body.attempt_id,), body.revision, doc)
    return {"replayed": False, "execution": body.execution, "acceptance": "pending"}
