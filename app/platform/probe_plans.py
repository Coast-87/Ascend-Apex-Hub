"""Transactional planning and accounting. No network or machine calls in this service."""

import hashlib
import json
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.auth import Principal
from app.errors import ApiError
from app.platform import command_center as cc
from app.platform import probe_protocol as wire
from app.platform.models import (
    CommandCenterTask,
    OpState,
)
from app.platform.models import ProbeAttempt as Attempt
from app.platform.models import ProbeEvent as Event

OPEN = ("reserved", "claimed", "uncertain")


def digest(*values):
    return hashlib.sha256(
        json.dumps(
            values,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
            default=str,
        ).encode()
    ).hexdigest()


def lock_space(db, space):
    # One lock order for all five shared limits. Never hold this across I/O.
    db.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:name,0))"),
        {"name": f"probe-budget:{space}"},
    )


def lock_judge_budget(db, space, acquire):
    """Wait without pinning a stale deployment policy across a contested lock."""
    current = db.info.get("judge_policy_guard")
    if current is None:
        acquire(db, space)
        return
    # End the waiting lock's lifetime before reading the deployment file. A
    # nonblocking reacquire closes the wait window. Never fall back to waiting
    # on a checked snapshot or to reading the policy under the budget lock.
    for _ in range(3):
        with db.begin_nested() as waiting:
            acquire(db, space)
            waiting.rollback()
        if not current():
            raise ApiError(403, "PROBE_ENROLLMENT_REVOKED", "探针接入策略已变更或过期")
        if db.scalar(
            text("SELECT pg_try_advisory_xact_lock(hashtextextended(:name,0))"),
            {"name": f"probe-budget:{space}"},
        ):
            return
    raise ApiError(409, "BUDGET_BUSY", "预算锁繁忙，未完成本次授权")


def check(ok, code, status=409):
    if not ok:
        raise ApiError(
            status, code, "探针协议校验未通过，请核对身份、范围、授权和已有记录"
        )


def utcnow():
    return datetime.now(UTC)


def question_key(space, save, q):
    return digest(
        "question-v2",
        space,
        save.brief.scope.model_dump(),
        save.brief.baseline,
        save.brief.target_signature.strip(),
        save.plan.observable,
        q.model_dump(exclude={"question_id"}),
        save.plan.window,
        save.plan.environment,
        save.plan.material_ref,
        save.plan.control,
        save.plan.error_requirement,
    )


def execution_key(space, save, variant):
    # No question labels, task ids, routing labels or retry flags in the work identity.
    b, p = save.brief, save.plan
    return digest(
        "execution-v2",
        space,
        b.scope.model_dump(),
        b.baseline,
        b.probe_kind,
        b.target_signature.strip(),
        p.execution_mode,
        p.environment,
        p.window,
        p.material_ref,
        p.observable,
        p.control,
        variant,
    )


def preview(cmd):
    plan = cmd.plan
    check(cmd.revision == plan.revision, "REVISION_MISMATCH")
    needs = []
    if plan.execution_mode in wire.MEASUREMENT:
        needs = [
            name
            for name in (
                "required_capabilities",
                "environment",
                "window",
                "material_ref",
                "gate_snapshot_id",
                "account_purpose",
                "route_ref",
                "authorization_ref",
                "expected_cost",
            )
            if not getattr(plan, name)
        ]
    elif plan.gate_snapshot_id is not None and plan.account_purpose is None:
        needs.append("account_purpose")
    if plan.account_purpose == "main_diagnostic":
        if not plan.human_confirmed:
            needs.append("human_confirmed")
        if not plan.authorization_ref:
            needs.append("authorization_ref")
        if not plan.overwrite_impact or plan.overwrite_impact == "unknown":
            needs.append("overwrite_impact")
        if plan.diagnostic_budget < 1:
            needs.append("diagnostic_budget")
        if plan.overwrite_impact == "overwrites_latest_with_recovery":
            if plan.recovery_budget < 1:
                needs.append("recovery_budget")
            if plan.recovery_target_rev is None:
                needs.append("recovery_target_rev")
        needs = list(dict.fromkeys(needs))
    return {
        "execution_mode": plan.execution_mode,
        "role": wire.ROLES[plan.execution_mode],
        "missing": needs,
        "executable": False,
        "protocol_version": "2",
    }


class Ledger:
    def __init__(self, db: Session, principal: Principal, task_id: UUID):
        self.db = db
        self.principal = principal
        self.space = principal.space_id
        self.actor = principal.agent_id
        self.scopes = principal.scopes
        self.admin = "maintainer:write" in principal.scopes
        self.task = task_id
        self.now = utcnow()

    def events(self, kind=None):
        stmt = select(Event).where(Event.space_id == self.space)
        return stmt.where(Event.kind == kind) if kind else stmt

    def find(self, kind, *key):
        return self.db.scalar(self.events(kind).where(Event.event_key == digest(*key)))

    def record(self, kind, key, revision, payload, question=None, task=None):
        row = Event(
            space_id=self.space,
            task_id=task or self.task,
            revision=revision,
            kind=kind,
            event_key=digest(*key),
            actor_id=self.actor,
            payload=payload,
            question_key=question,
        )
        self.db.add(row)
        self.db.flush()
        return row

    def latest(self):
        return self.db.scalar(
            self.events("save")
            .where(Event.task_id == self.task)
            .order_by(Event.revision.desc())
            .limit(1)
        )

    def authorize_reader(self, row):
        check(row is not None, "PLAN_NOT_FOUND", 404)
        if self.admin or self.actor == row.actor_id:
            return
        check(self.is_runner(row.revision), "PLAN_NOT_FOUND", 404)

    def history(self):
        row = self.latest()
        self.authorize_reader(row)
        from app.platform.probe_acceptance import progress

        status = progress(self, wire.Save.model_validate(row.payload["document"]))
        rows = self.db.scalars(
            self.events()
            .where(
                Event.task_id == self.task,
                Event.kind.notin_(("judge_transition", "unsent")),
            )
            .order_by(Event.created_at, Event.id)
        )
        return {
            "task_id": str(self.task),
            "revision": row.revision,
            "review": status,
            "events": [
                {
                    "kind": r.kind,
                    "revision": r.revision,
                    "actor": str(r.actor_id),
                    "at": r.created_at,
                    "record": r.payload,
                }
                for r in rows
                if self.admin
                or self.actor == row.actor_id
                or r.revision == row.revision
            ],
        }

    def save(self, cmd, latest):
        info = preview(cmd)
        if latest:
            check(latest.actor_id == self.actor, "NOT_PLAN_OWNER", 403)
            old = wire.Save.model_validate(latest.payload["document"])
            check(
                old.brief == cmd.brief
                and old.plan.plan_id == cmd.plan.plan_id
                and latest.revision + 1 == cmd.revision,
                "INVALID_PLAN_PARENT",
            )
            check(
                not self.find("stop", self.task, latest.revision)
                or self.find("stop", self.task, latest.revision).payload["reason"]
                == "revoked",
                "TASK_STOPPED",
            )
            self.interrupt(latest.revision)
            command_id = latest.payload["command_task_id"]
        else:
            check(cmd.revision == 1, "MISSING_PARENT")
            b = cmd.brief
            result = cc.create_task(
                self.db,
                self.space,
                op_slug=b.scope.op_slug,
                task_kind="PROBE_V2",
                title=b.goal[:160],
                goal=b.goal,
                hypothesis=cmd.plan.hypothesis,
                target_path=b.target_signature,
                abort_rule=b.abort_rule,
                expires_at=b.deadline,
                created_by=str(self.actor),
            )
            command_id = result["id"]
        linked = self.db.get(CommandCenterTask, UUID(command_id))
        check(
            linked.space_id == self.space and linked.status == "queued", "TASK_STOPPED"
        )
        linked.hypothesis = cmd.plan.hypothesis
        linked.result_json = {
            "handoff": "protocol_v2",
            "task_id": str(self.task),
            "revision": cmd.revision,
            "mode": cmd.plan.execution_mode,
        }
        result = {
            **info,
            "task_id": str(self.task),
            "command_task_id": command_id,
            "revision": cmd.revision,
        }
        self.record(
            "save",
            (self.task, cmd.revision),
            cmd.revision,
            {"document": cmd.model_dump(mode="json"), **result},
        )
        return result

    def _audit(self, a, reason):
        from app.platform.probe_budget import transition

        transition(self.db, a, reason, self.actor)

    def interrupt(self, rev):
        for a in self.db.scalars(
            select(Attempt).where(
                Attempt.space_id == self.space,
                Attempt.task_id == self.task,
                Attempt.revision == rev,
                Attempt.state.in_(("reserved", "claimed")),
            )
        ):
            a.state = "released" if a.state == "reserved" else "uncertain"
            self._audit(a, "plan_stopped")

    def live(self, save, latest):
        check(latest.revision == save.revision, "SUPERSEDED_PLAN")
        check(
            self.now < save.brief.deadline
            and not self.find("stop", self.task, save.revision),
            "PLAN_STOPPED",
        )
        linked = self.db.get(CommandCenterTask, UUID(latest.payload["command_task_id"]))
        check(
            linked
            and linked.status == "queued"
            and linked.space_id == self.space
            and linked.op_slug == save.brief.scope.op_slug,
            "TASK_STOPPED",
        )

    def _enforce_plan_gate(
        self,
        save,
        *,
        authorization_ref=None,
        expires_at=None,
        permit_maintainer_verified: bool = False,
    ) -> dict | None:
        p = save.plan
        ptypes = [q.problem_type for q in save.brief.questions]
        if p.execution_mode in wire.MEASUREMENT:
            check(p.account_purpose is not None, "MISSING_ACCOUNT_PURPOSE")
            check(p.gate_snapshot_id is not None, "MISSING_GATE_SNAPSHOT")
        elif p.account_purpose is None:
            return None
        from app.platform import probe_gate

        # Highest-sensitivity problem_type wins across all questions in the brief (P4/P5/P3 > P1/P2/P6)
        chosen_ptype = next(
            (pt for pt in ("P4", "P5", "P3") if pt in ptypes),
            ptypes[0] if ptypes else "P1",
        )
        gate_res = probe_gate.evaluate_gate(
            self.db,
            self.principal,
            op_slug=save.brief.scope.op_slug,
            probe_kind=save.brief.probe_kind,
            problem_type=chosen_ptype,
            account_purpose=p.account_purpose,
            snapshot_id=p.gate_snapshot_id,
            overwrite_impact=p.overwrite_impact or "unknown",
            human_confirmed=bool(p.human_confirmed),
            diagnostic_budget=int(p.diagnostic_budget),
            recovery_budget=int(p.recovery_budget),
            recovery_target_rev=p.recovery_target_rev,
            authorization_ref=authorization_ref or p.authorization_ref,
            expires_at=expires_at,
            record_audit=False,
            permit_maintainer_verified=permit_maintainer_verified,
        )
        if gate_res["gate_decision"] not in ("ALLOW_PROBE_B", "ROUTE_MAIN_A"):
            probe_gate.persist_gate_audit_independent(
                self.db,
                space_id=self.space,
                actor_id=self.actor,
                payload=gate_res,
            )
            raise ApiError(
                403 if gate_res["gate_decision"] == "DENY" else 409,
                f"PROBE_GATE_{gate_res['gate_decision']}",
                "C01–C03 探针门控拦截："
                + ", ".join(gate_res["missing_items"] or gate_res["rules_triggered"]),
            )
        ev = probe_gate.record_gate_audit(
            self.db,
            space_id=self.space,
            actor_id=self.actor,
            payload=gate_res,
        )
        gate_res["audit_id"] = str(ev.id)
        return gate_res

    def permit(self, cmd, save):
        check(self.admin, "MAINTAINER_REQUIRED", 403)
        p = save.plan
        check(
            not preview(save)["missing"]
            and cmd.authorization_ref == p.authorization_ref,
            "MISSING_EXECUTION_CONDITIONS",
        )
        check(
            cmd.role == wire.ROLES[p.execution_mode]
            and set(p.required_capabilities) <= set(cmd.capabilities),
            "CAPABILITY_MISMATCH",
            403,
        )
        check(self.now < cmd.expires_at <= save.brief.deadline, "INVALID_EXPIRY")
        check(
            not self.find("permit", self.task, cmd.revision)
            and not self.find("permit_ref", cmd.authorization_ref),
            "PERMIT_ALREADY_BOUND",
        )
        gate_res = self._enforce_plan_gate(
            save,
            authorization_ref=cmd.authorization_ref,
            expires_at=cmd.expires_at,
        )
        if p.execution_mode == "external_measurement":
            from app.platform.material_policy import require_external

            require_external(
                self.space,
                "permit",
                "probe",
                unresolved=("material_ref",),
                actor=self.actor,
            )
        if p.execution_mode in wire.MEASUREMENT:
            self.authorize_caps(save, cmd)
        self.record(
            "permit_ref",
            (cmd.authorization_ref,),
            cmd.revision,
            {"ref": cmd.authorization_ref},
        )
        # Keep permit event payload strictly compliant with wire.Permit (extra="forbid")
        self.record(
            "permit",
            (self.task, cmd.revision),
            cmd.revision,
            cmd.model_dump(mode="json"),
        )
        out = {"authorized_role": cmd.role, "expires_at": cmd.expires_at}
        if gate_res is not None:
            self.record(
                "permit_gate",
                (self.task, cmd.revision),
                cmd.revision,
                {
                    "authorization_ref": cmd.authorization_ref,
                    "gate_audit_id": gate_res.get("audit_id"),
                    "gate_decision": gate_res["gate_decision"],
                    "material_class": gate_res["material_class"],
                    "isolate_from_promote_main": gate_res["isolate_from_promote_main"],
                    "exclude_from_scoring_calibration": gate_res[
                        "exclude_from_scoring_calibration"
                    ],
                },
            )
            out["gate_decision"] = gate_res["gate_decision"]
            out["gate_audit_id"] = gate_res.get("audit_id")
            out["isolate_from_promote_main"] = gate_res["isolate_from_promote_main"]
            out["exclude_from_scoring_calibration"] = gate_res[
                "exclude_from_scoring_calibration"
            ]
        return out

    def granted(self, save):
        p = save.plan
        row = self.find("permit", self.task, save.revision)
        check(row, "PERMIT_REQUIRED", 403)
        g = wire.Permit.model_validate(row.payload)
        check(
            g.actor_id == self.actor
            and g.role == wire.ROLES[p.execution_mode]
            and set(p.required_capabilities) <= set(g.capabilities),
            "ACTOR_NOT_AUTHORIZED",
            403,
        )
        check(self.now < g.expires_at, "PERMIT_EXPIRED", 403)
        if p.execution_mode == "external_measurement":
            from app.platform.material_policy import require_external

            require_external(
                self.space,
                "authorization",
                "probe",
                unresolved=("material_ref",),
                actor=self.actor,
            )
        from app.platform.probe_acceptance import progress

        check(progress(self, save)["status"] != "accepted", "TASK_ALREADY_RESOLVED")
        halted = self.db.scalar(
            select(OpState.bench_mode).where(
                OpState.space_id == self.space,
                OpState.op_slug == save.brief.scope.op_slug,
            )
        )
        check(halted != "HALT_FOR_HUMAN", "OP_HALTED")
        if p.execution_mode in wire.MEASUREMENT:
            self._recheck_measurement_gate(save, g, row.actor_id)
        return g

    def _recheck_measurement_gate(self, save, grant, issuer):
        """Reservations, claims and renewals require the original material approval."""
        proof = self.find("permit_gate", self.task, save.revision)
        check(
            proof is not None
            and proof.actor_id == issuer
            and isinstance(proof.payload, dict)
            and proof.payload.get("authorization_ref") == grant.authorization_ref
            and proof.payload.get("gate_decision") in ("ALLOW_PROBE_B", "ROUTE_MAIN_A"),
            "PERMIT_GATE_REQUIRED",
            403,
        )
        try:
            audit_id = UUID(proof.payload["gate_audit_id"])
        except (KeyError, TypeError, ValueError, AttributeError):
            raise ApiError(
                403, "PERMIT_GATE_REQUIRED", "缺少有效的材料审批记录"
            ) from None
        prior = self.db.scalar(
            self.events("gate_decision").where(
                Event.id == audit_id, Event.actor_id == issuer
            )
        )
        check(
            prior is not None and isinstance(prior.payload, dict),
            "PERMIT_GATE_REQUIRED",
            403,
        )
        approved = prior.payload
        lineage = approved.get("lineage_proof") or {}
        check(
            save.plan.gate_snapshot_id is not None
            and save.plan.account_purpose is not None
            and isinstance(lineage, dict)
            and lineage.get("snapshot_id") == str(save.plan.gate_snapshot_id)
            and lineage.get("artifact_manifest_sha256")
            and approved.get("account_purpose") == save.plan.account_purpose
            and approved.get("authorization_ref")
            == grant.authorization_ref
            == save.plan.authorization_ref
            and approved.get("gate_decision") == proof.payload["gate_decision"],
            "PERMIT_GATE_MISMATCH",
            403,
        )
        current = self._enforce_plan_gate(
            save,
            authorization_ref=grant.authorization_ref,
            expires_at=grant.expires_at,
            permit_maintainer_verified=True,
        )
        check(
            current["gate_decision"] == approved["gate_decision"]
            and current["lineage_proof"]["artifact_manifest_sha256"]
            == lineage["artifact_manifest_sha256"],
            "GATE_MATERIAL_CHANGED",
        )

    def available(self, save, grant):
        from app.platform.probe_budget import remaining

        limits = {
            "space": grant.limits.space,
            "account": grant.limits.account,
            "operator": grant.limits.operator,
            "task": save.brief.task_limit,
            "plan": grant.limits.plan,
        }
        return remaining(
            self.db,
            self.space,
            self.now,
            grant.account_ref,
            save.brief.scope.op_slug,
            limits,
            task_id=self.task,
            revision=save.revision,
        )

    def authorize_caps(self, save, g):
        # Bind once per shared scope and period. Only a maintainer-issued policy is used.
        for name, scope in (
            ("space", "all"),
            ("account", g.account_ref),
            ("operator", save.brief.scope.op_slug),
        ):
            key = (self.now.date().isoformat(), name, scope)
            limit = getattr(g.limits, name)
            existing = self.find("limit", *key)
            if existing:
                check(existing.payload["limit"] == limit, "INCONSISTENT_SHARED_LIMIT")
            else:
                self.record(
                    "limit",
                    key,
                    save.revision,
                    {"level": name, "key": scope, "limit": limit, "period": key[0]},
                )

    def matching(self, save, ids):
        found = {}
        for q in save.brief.questions:
            if q.question_id not in ids:
                continue
            k = question_key(self.space, save, q)
            rows = self.db.scalars(
                self.events("allow_reuse")
                .where(Event.question_key == k)
                .order_by(Event.created_at.desc())
            )
            for r in rows:
                body = r.payload
                ref = (r.task_id, body["claim_id"], body["claim_revision"])
                if self.find("withdraw_reuse", *ref) or self.find(
                    "claim_record",
                    r.task_id,
                    body["claim_id"],
                    body["claim_revision"] + 1,
                ):
                    continue
                if datetime.fromisoformat(body["valid_until"]) <= self.now:
                    continue
                from app.platform.probe_acceptance import can_reuse

                if not can_reuse(self, *ref):
                    continue
                claim = self.find("claim_record", *ref)
                found[q.question_id] = {
                    "claim_id": body["claim_id"],
                    "revision": body["claim_revision"],
                    "task_id": str(r.task_id),
                    "reason": body["reason"],
                    "valid_until": body["valid_until"],
                    "value": claim.payload["value"],
                    "sources": claim.payload["observation_ids"],
                }
                break
        return found

    def request(self, cmd, save):
        ids = set(cmd.question_ids)
        check(
            len(ids) == len(cmd.question_ids) and ids <= self.questions.keys(),
            "UNKNOWN_QUESTION",
            422,
        )
        key = execution_key(self.space, save, cmd.variant)
        mode = save.plan.execution_mode
        check(
            self.admin or self.owner or self.is_runner(cmd.revision),
            "NOT_PLAN_OWNER",
            403,
        )
        inflight = self.db.scalar(
            select(Attempt).where(
                Attempt.space_id == self.space,
                Attempt.execution_key == key,
                Attempt.state.in_(OPEN),
            )
        )
        out = {
            "request_id": cmd.request_id,
            "execution_key": key,
            "task_id": str(self.task),
            "revision": cmd.revision,
        }
        if inflight and mode in wire.MEASUREMENT:
            out.update(action="IN_FLIGHT_WAIT", research={"resolution": "in_flight"})
        else:
            known = self.matching(save, ids)
            remaining = sorted(ids - known.keys())
            if known or mode not in wire.MEASUREMENT:
                resolution = (
                    ("partial" if remaining else "covered") if known else "review_only"
                )
                out.update(
                    action="DUPLICATE_REUSED" if known else "PROCEED",
                    research={
                        "resolution": resolution,
                        "known": known,
                        "remaining": remaining,
                    },
                    executable=False,
                )
            else:
                g = self.granted(save)
                check(
                    cmd.purpose in g.purposes and cmd.variant in g.variants,
                    "PURPOSE_NOT_AUTHORIZED",
                    403,
                )
                self.authorize_caps(save, g)
                remaining_limits = self.available(save, g)
                check(min(remaining_limits.values()) > 0, "HARD_BUDGET_EXHAUSTED")
                from app.platform.probes import soft_limit

                capped = soft_limit(
                    self.db, self.space, save.brief.scope.op_slug, self.now
                )
                if capped and not (cmd.force and g.allow_soft_override):
                    out.update(
                        **capped,
                        research={"resolution": "soft_limit"},
                        executable=False,
                    )
                    self.record(
                        "request",
                        (self.actor, cmd.request_id),
                        cmd.revision,
                        {"document": cmd.model_dump(mode="json"), "response": out},
                    )
                    return out
                midnight = self.now.replace(
                    hour=0, minute=0, second=0, microsecond=0
                ) + timedelta(days=1)
                expiry = min(self.now + timedelta(minutes=15), g.expires_at, midnight)
                a = Attempt(
                    origin="protocol",
                    space_id=self.space,
                    actor_id=self.actor,
                    task_id=self.task,
                    revision=cmd.revision,
                    execution_key=key,
                    request_id=cmd.request_id,
                    op_slug=save.brief.scope.op_slug,
                    account_ref=g.account_ref,
                    period=self.now.date().isoformat(),
                    state="reserved",
                    lease_until=expiry,
                )
                self.db.add(a)
                self.db.flush()
                self._audit(a, cmd.purpose)
                out.update(
                    action="RESERVED",
                    attempt_id=str(a.id),
                    lease_until=expiry.isoformat(),
                    remaining={k: v - 1 for k, v in remaining_limits.items()},
                    research={"resolution": "reserved"},
                )
        self.record(
            "request",
            (self.actor, cmd.request_id),
            cmd.revision,
            {"document": cmd.model_dump(mode="json"), "response": out},
        )
        return out

    def is_runner(self, rev):
        permit = self.find("permit", self.task, rev)
        return (
            permit is not None
            and permit.payload["actor_id"] == str(self.actor)
            and self.now < datetime.fromisoformat(permit.payload["expires_at"])
            and not self.find("stop", self.task, rev)
            and self.latest().revision == rev
        )

    def attempt(self, cmd):
        a = self.db.scalar(
            select(Attempt).where(
                Attempt.space_id == self.space,
                Attempt.task_id == self.task,
                Attempt.revision == cmd.revision,
                Attempt.origin == "protocol",
                Attempt.id == cmd.attempt_id,
            )
        )
        check(a and (a.actor_id == self.actor or self.admin), "ATTEMPT_NOT_FOUND", 404)
        return a

    def move(self, cmd, save, latest):
        a = self.attempt(cmd)
        action = cmd.action
        if action in ("claim", "renew"):
            self.live(save, latest)
            g = self.granted(save)
            check(
                a.state == ("reserved" if action == "claim" else "claimed"),
                "NOT_CLAIMABLE",
            )
            a.lease_until = min(self.now + timedelta(minutes=15), g.expires_at)
            a.state = "claimed"
        elif action == a.state:
            if action == "consumed":
                check(a.receipt_key == digest(cmd.receipt), "RECEIPT_CHANGED")
            return {"state": a.state, "replayed": True}
        elif action == "released":
            check(
                a.state == "reserved"
                or (a.state in ("claimed", "uncertain") and self.admin),
                "RELEASE_REQUIRES_PROOF",
            )
            a.state = "released"
        elif action == "uncertain":
            check(a.state == "claimed", "INVALID_ATTEMPT_TRANSITION")
            a.state = "uncertain"
        else:
            check(a.state in ("claimed", "uncertain"), "INVALID_ATTEMPT_TRANSITION")
            key = digest(cmd.receipt)
            check(
                not self.db.scalar(
                    select(Attempt.id).where(
                        Attempt.space_id == self.space, Attempt.receipt_key == key
                    )
                ),
                "RECEIPT_ALREADY_BOUND",
            )
            a.state = "consumed"
            a.receipt_key = key
        self._audit(a, cmd.reason or cmd.receipt or action)
        return {
            "state": a.state,
            "attempt_id": str(a.id),
            "lease_until": a.lease_until.isoformat(),
            "replayed": False,
        }

    def evidence(self, cmd, save):
        key = None
        if isinstance(cmd, wire.Observation):
            check(
                len(set(cmd.question_ids)) == len(cmd.question_ids)
                and set(cmd.question_ids) <= self.questions.keys(),
                "UNKNOWN_QUESTION",
            )
            check(cmd.measured_at <= self.now, "FUTURE_OBSERVATION")
            if cmd.attempt_id:
                a = self.attempt(cmd)
                check(
                    a.state == "consumed"
                    and a.request_id == cmd.request_id
                    and digest(cmd.source) == a.receipt_key,
                    "SOURCE_MISMATCH",
                )
                # A sealed adapter return can be replayed but cannot acquire new readings.
                report = self.find("adapter_report", cmd.attempt_id)
                if report:
                    check(
                        cmd.model_dump(mode="json") in report.payload["observations"],
                        "OBSERVATION_NOT_IN_RECEIPT",
                    )
                req = self.find("request", a.actor_id, a.request_id)
                check(
                    set(cmd.question_ids)
                    <= set(req.payload["document"]["question_ids"]),
                    "OUTSIDE_REQUEST",
                )
            else:
                check(
                    self.admin
                    and save.plan.execution_mode
                    in ("historical_import", "review_only"),
                    "IMPORT_REQUIRES_MAINTAINER",
                    403,
                )
            ref = (self.task, cmd.observation_id)
        elif isinstance(cmd, wire.Claim):
            check(
                self.admin or self.owner or self.is_runner(save.revision),
                "NOT_PLAN_OWNER",
                403,
            )
            check(cmd.question_id in self.questions, "UNKNOWN_QUESTION")
            ref = (self.task, cmd.claim_id, cmd.claim_revision)
            if cmd.claim_revision > 1:
                prev = self.find(
                    "claim_record", self.task, cmd.claim_id, cmd.claim_revision - 1
                )
                check(
                    prev and prev.payload["question_id"] == cmd.question_id,
                    "INVALID_CLAIM_PARENT",
                )
            for obs in cmd.observation_ids + cmd.counterevidence:
                row = self.find("observation", self.task, obs)
                check(
                    row
                    and row.revision == cmd.revision
                    and cmd.question_id in row.payload["question_ids"],
                    "INVALID_OBSERVATION",
                )
            for dep in cmd.dependencies:
                check(
                    dep != cmd.claim_id
                    and self.find("claim_record", self.task, dep, 1),
                    "INVALID_DEPENDENCY",
                )
        else:
            check(self.admin, "MAINTAINER_REQUIRED", 403)
            ref = (self.task, cmd.claim_id, cmd.claim_revision)
            claim = self.find("claim_record", *ref)
            check(claim and claim.revision == cmd.revision, "UNKNOWN_CLAIM")
            if cmd.action == "allow_reuse":
                from app.platform.probe_acceptance import can_reuse

                check(can_reuse(self, *ref), "REVIEW_REQUIRED")
                check(
                    cmd.valid_until
                    and cmd.valid_until > self.now
                    and save.plan.environment
                    and save.plan.material_ref
                    and claim.payload["conditions"]
                    == self.questions[claim.payload["question_id"]].condition
                    and claim.payload["value"]
                    and not claim.payload["counterevidence"]
                    and not claim.payload["dependencies"],
                    "NOT_REUSABLE",
                )
                check(
                    not self.find(
                        "claim_record", self.task, cmd.claim_id, cmd.claim_revision + 1
                    ),
                    "SUPERSEDED_CLAIM",
                )
                for obs in claim.payload["observation_ids"]:
                    obj = self.find("observation", self.task, obs).payload
                    check(
                        obj["hit"] == "yes"
                        and not obj["missing_reason"]
                        and obj["window"] == save.plan.window
                        and obj["version"] == save.brief.baseline,
                        "NOT_COMPARABLE",
                    )
                key = question_key(
                    self.space, save, self.questions[claim.payload["question_id"]]
                )
            else:
                check(self.find("allow_reuse", *ref), "NO_REUSE_PERMISSION")
        doc = cmd.model_dump(mode="json")
        old = self.find(cmd.action, *ref)
        if old:
            check(old.payload == doc, "IMMUTABLE_RECORD")
        else:
            self.record(cmd.action, ref, cmd.revision, doc, key)
        return {"action": cmd.action, "replayed": bool(old), "revision": cmd.revision}

    def apply(self, cmd):
        check(cmd.task_id == self.task, "TASK_MISMATCH")
        if isinstance(cmd, wire.Preview):
            return preview(cmd)
        check("proposals:write" in self.scopes or self.admin, "WRITE_REQUIRED", 403)
        lock_space(self.db, self.space)
        self.now = utcnow()
        latest = self.latest()
        if isinstance(cmd, wire.Request):
            prior = self.find("request", self.actor, cmd.request_id)
            if prior:
                check(
                    prior.payload["document"] == cmd.model_dump(mode="json"),
                    "REQUEST_ID_CONFLICT",
                )
                return prior.payload["response"]
        if isinstance(cmd, wire.Save):
            return self.save(cmd, latest)
        check(latest, "PLAN_NOT_FOUND", 404)
        self.owner = self.actor == latest.actor_id
        row = self.find("save", self.task, cmd.revision)
        check(row, "PLAN_NOT_FOUND", 404)
        save = wire.Save.model_validate(row.payload["document"])
        self.questions = {q.question_id: q for q in save.brief.questions}
        from app.platform.probe_budget import expire_attempts

        if not isinstance(cmd, wire.Review) or not cmd.dry_run:
            expire_attempts(self.db, self.space, self.now)
        if isinstance(cmd, wire.Review):
            from app.platform.probe_acceptance import review

            return review(self, self.principal, save, cmd)
        if isinstance(cmd, wire.Move):
            return self.move(cmd, save, latest)
        if isinstance(cmd, (wire.Observation, wire.Claim, wire.Reuse)):
            return self.evidence(cmd, save)
        self.live(save, latest)
        if isinstance(cmd, wire.Permit):
            return self.permit(cmd, save)
        if isinstance(cmd, wire.Stop):
            check(self.admin or self.owner, "NOT_PLAN_OWNER", 403)
            self.record(
                "stop",
                (self.task, cmd.revision),
                cmd.revision,
                cmd.model_dump(mode="json"),
            )
            self.interrupt(cmd.revision)
            if cmd.reason != "revoked":
                linked = self.db.get(
                    CommandCenterTask, UUID(latest.payload["command_task_id"])
                )
                cc._transition_task(
                    self.db,
                    linked,
                    "cancelled",
                    actor_id=str(self.actor),
                    reason=cmd.reason,
                )
            return {"stopped": True}
        return self.request(cmd, save)
