import asyncio
import os
import subprocess
import sys
import unittest
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
from fastapi import FastAPI, Request
from sqlalchemy import create_engine, select, text, update
from sqlalchemy.orm import Session

from app.auth import token_digest
from app.errors import ApiError, ApiRequestMiddleware, error_response, request_id
from app.governance.queue import claim_job, complete_job, renew_lease, retry_job
from app.governance.rules import Action, assess, claim_fingerprint
from app.governance.scope import Overlap, covers_scope, scope_overlap
from app.governance.verification import (
    VerificationResult,
    VerificationResultEvidence,
    VerificationTask,
    reap_expired_verification_tasks,
    record_verification_task,
)
from app.governance.verification_routes import router as verification_router
from app.models import (
    AgentCredential,
    AuditEvent,
    Base,
    Evidence,
    Job,
    Membership,
    Proposal,
    Space,
    Team,
)


def measured_scope(**overrides):
    return {
        "soc": "Ascend910B",
        "arch": "dav_c220",
        "cann": {"exact": "9.1.0"},
        "operator": {"in": ["SyntheticOp"]},
        "dtype": {"in": ["float16"]},
        "shape": [32, 128],
        "total_bytes": {"min": 8192, "max": 8192},
        **overrides,
    }


def observation(**overrides):
    return {
        "id": "evidence-a",
        "source_type": "direct_measurement",
        "verification_status": "verified",
        "experiment_id": "experiment-a",
        "workspace_id": "workspace-a",
        "round_id": "round-a",
        "problem_id": "problem-a",
        "operator": "SyntheticOp",
        "soc": "Ascend910B",
        "arch": "dav_c220",
        "cann": "9.1.0",
        "device_fingerprint": "synthetic-device-a",
        "compiler": "synthetic-compiler-a",
        "build_flags": [],
        "baseline_code_hash": "a" * 64,
        "candidate_code_hash": "b" * 64,
        "case_signature": "case-a",
        "dtype": "float16",
        "format": "ND",
        "shape": [32, 128],
        "total_bytes": 8192,
        "correctness_result": "passed",
        "build_vendor": "synthetic-local",
        "opp_path_verified": True,
        "profiling_protocol": "synthetic-profile",
        "warm": True,
        "first3": True,
        "repetition_count": 3,
        "measurement_unit": "us",
        "baseline_metrics": {"task_duration_us": 13},
        "candidate_metrics": {"task_duration_us": 9},
        "artifact_sha256": "c" * 64,
        **overrides,
    }


def proposal(**overrides):
    return {
        "operation": "propose_claim",
        "claim": {
            "subject": "synthetic.double_buffer",
            "predicate": "affects_latency",
            "effect": "improvement",
            "direction": "lower_is_better",
            "metric": "task_duration_us",
            "statement": "Synthetic measurement for the given shape.",
        },
        "scope": measured_scope(),
        "requested_grade": "L1",
        "evidence_ids": ["evidence-a", "evidence-b"],
        **overrides,
    }


class GovernanceTests(unittest.TestCase):
    def test_scope_overlap_proves_units_and_exclusive_bounds(self):
        left = {"total_bytes": {"max": 1, "max_inclusive": False, "unit": "MiB"}}
        right = {"total_bytes": {"min": 1024, "unit": "KiB"}}
        self.assertEqual(scope_overlap(left, right), Overlap.DISJOINT)
        self.assertEqual(
            scope_overlap(left, {"total_bytes": {"max": 1500, "unit": "KiB"}}),
            Overlap.OVERLAP,
        )
        self.assertEqual(
            scope_overlap({"layout": {"unknown": True}}, right), Overlap.UNKNOWN
        )
        self.assertFalse(
            covers_scope({"total_bytes": 8192}, {"total_bytes": {"min": 8192}})
        )

    def test_scope_covers_only_explicit_and_or_branches(self):
        two_shapes = {
            "and": [
                {"soc": "synthetic"},
                {"or": [{"shape": [1, 2]}, {"shape": [1, 4]}]},
            ]
        }
        one_shape = {"soc": "synthetic", "shape": {"exact": "1x4"}}
        self.assertEqual(scope_overlap(two_shapes, one_shape), Overlap.OVERLAP)
        self.assertTrue(covers_scope(two_shapes, one_shape))
        self.assertFalse(covers_scope(one_shape, two_shapes))

    def test_l1_uses_only_verified_in_scope_evidence(self):
        self.assertEqual(
            assess(proposal(), [observation()], []).action, Action.CREATE_ENTRY
        )
        for unsuitable in (
            observation(verification_status="unverified"),
            observation(source_type="derived"),
            observation(total_bytes=4096),
            observation(warm=False),
            observation(opp_path_verified=False),
        ):
            with self.subTest(unsuitable=unsuitable):
                self.assertEqual(
                    assess(proposal(), [unsuitable], []).action, Action.NEEDS_EVIDENCE
                )
        unknown = proposal(scope=measured_scope(layout={"unknown": True}))
        self.assertEqual(
            assess(unknown, [observation()], []).action, Action.NEEDS_EVIDENCE
        )

    def test_l2_rejects_artifact_duplication_renames_and_same_problem(self):
        first = observation()
        same_artifact = observation(
            id="evidence-b", problem_id="problem-b", case_signature="case-b"
        )
        renamed = observation(
            id="evidence-b", problem_id="problem-b", artifact_sha256="d" * 64
        )
        same_problem = observation(
            id="evidence-b", case_signature="case-b", artifact_sha256="d" * 64
        )
        for second in (same_artifact, renamed, same_problem):
            decision = assess(proposal(requested_grade="L2"), [first, second], [])
            self.assertEqual(
                decision.reason_codes,
                ("INDEPENDENT_CROSS_PROBLEM_REPLICATION_REQUIRED",),
            )
        independent = observation(
            id="evidence-b",
            problem_id="problem-b",
            case_signature="case-b",
            artifact_sha256="d" * 64,
        )
        self.assertEqual(
            assess(proposal(requested_grade="L2"), [first, independent], []).action,
            Action.CREATE_ENTRY,
        )

    def test_conflict_classifies_verified_overlap_and_protected_rule(self):
        candidate = proposal()
        previous = {
            "entry_id": "prior-id",
            "revision": 1,
            "scope": measured_scope(),
            "claim": {**candidate["claim"], "effect": "regression"},
        }
        confirmed = assess(candidate, [observation()], [previous])
        self.assertEqual(confirmed.action, Action.MARK_DISPUTED)
        self.assertEqual(
            confirmed.verification_spec["required_evidence"]["repetition_count"], 3
        )
        unknown = {**previous, "scope": measured_scope(layout={"unknown": True})}
        self.assertEqual(
            assess(candidate, [observation()], [unknown]).action,
            Action.REQUEST_VERIFICATION,
        )
        protected = {**previous, "enforcement": "hard_ban"}
        self.assertEqual(
            assess(candidate, [], [protected]).action, Action.PROTECTED_REVIEW
        )
        self.assertEqual(
            assess(candidate, [], [previous]).action, Action.NEEDS_EVIDENCE
        )

    def test_merge_only_independent_evidence_without_widening(self):
        candidate = proposal()
        initial = assess(candidate, [observation()], [])
        prior = {
            "entry_id": "prior-id",
            "revision": 1,
            "payload": candidate,
            "evidence_ids": initial.evidence_ids,
            "evidence_fingerprints": initial.evidence_fingerprints,
        }
        renamed = observation(id="evidence-b", case_signature="case-b")
        self.assertEqual(assess(candidate, [renamed], [prior]).action, Action.REJECT)
        independent = observation(
            id="evidence-b", case_signature="case-b", artifact_sha256="d" * 64
        )
        merged = assess(candidate, [independent], [prior])
        self.assertEqual(merged.action, Action.MERGE_EVIDENCE)
        self.assertEqual(merged.evidence_ids, ("evidence-b",))

    def test_release_rendering_preserves_source_identity(self):
        candidate = proposal(boundary="Synthetic source boundary")
        first = assess(candidate, [observation()], [])
        released = {
            "entry_id": "prior-id",
            "revision": 1,
            "evidence_ids": first.evidence_ids,
            "payload": {
                **candidate,
                "claim": {
                    **candidate["claim"],
                    "statement": "Rendered from verified effect",
                },
                "boundary": "Applies to the structured scope",
                "source_claim_hash": claim_fingerprint(candidate),
                "evidence_fingerprints": first.evidence_fingerprints,
            },
        }
        independent = observation(
            id="evidence-b", case_signature="case-b", artifact_sha256="d" * 64
        )
        self.assertEqual(
            assess(candidate, [independent], [released]).action, Action.MERGE_EVIDENCE
        )
        changed_statement = {
            **candidate,
            "claim": {**candidate["claim"], "statement": "Changed user statement"},
        }
        changed_boundary = {**candidate, "boundary": "Changed user boundary"}
        for changed in (changed_statement, changed_boundary):
            self.assertEqual(
                assess(changed, [independent], [released]).action,
                Action.REQUEST_VERIFICATION,
            )


@unittest.skipUnless(
    os.getenv("APEX_GOVERNANCE_TEST_URL") or os.getenv("APEX_TEST_DB_URL"),
    "requires disposable PostgreSQL schema",
)
class PostgreSQLGovernanceTests(unittest.TestCase):
    def setUp(self):
        url = os.getenv("APEX_GOVERNANCE_TEST_URL") or os.environ["APEX_TEST_DB_URL"]
        namespace = f"test_governance_{uuid4().hex}"
        admin = create_engine(url)
        self.addCleanup(admin.dispose)
        with admin.begin() as connection:
            connection.execute(text(f"CREATE SCHEMA {namespace}"))

        def drop_schema():
            with admin.begin() as connection:
                connection.execute(text(f"DROP SCHEMA {namespace} CASCADE"))

        self.addCleanup(drop_schema)
        connection_options = {"options": f"-c search_path={namespace}"}
        self.engine = create_engine(url, connect_args=connection_options)
        self.addCleanup(self.engine.dispose)
        api_url = os.getenv("APEX_TEST_API_DB_URL")
        self.api_engine = self.engine
        if api_url:
            # Reuse the shipped RLS migrations in this schema, leaving the integration
            # suite's queue and public-schema fixtures independent of these tests.
            subprocess.run(
                [sys.executable, "-m", "alembic", "upgrade", "head"],
                env={
                    **os.environ,
                    "APEX_DATABASE_URL": url,
                    "PGOPTIONS": connection_options["options"],
                },
                check=True,
                timeout=45,
            )
            with admin.begin() as connection:
                connection.execute(
                    text(f"GRANT USAGE ON SCHEMA {namespace} TO apex_hub_api")
                )
            self.api_engine = create_engine(api_url, connect_args=connection_options)
            self.addCleanup(self.api_engine.dispose)
        else:
            Base.metadata.create_all(self.engine)

    def test_concurrent_claim_recovery_fencing_and_dead_letter(self):
        engine = self.engine
        first_id, second_id, same_team_id = self._seed_jobs(engine)

        with Session(engine) as first_session, first_session.begin():
            first = claim_job(first_session)
            self.assertEqual(first.job_id, first_id)
            with Session(engine) as second_session, second_session.begin():
                # The highest-priority row is locked by the first transaction.
                second = claim_job(second_session)
                self.assertEqual(second.job_id, same_team_id)
                self.assertTrue(
                    complete_job(second_session, same_team_id, second.lease_token)
                )

        with Session(engine) as session, session.begin():
            session.execute(
                update(Job)
                .where(Job.id == first_id)
                .values(lease_until=datetime.now(UTC) - timedelta(seconds=1))
            )
            # The team with no recent claim receives a turn ahead of the expired retry.
            next_team = claim_job(session)
            self.assertEqual(next_team.job_id, second_id)
            self.assertTrue(
                retry_job(
                    session,
                    second_id,
                    next_team.lease_token,
                    reason="SYNTHETIC_FINAL_FAILURE",
                )
            )

        with Session(engine) as session, session.begin():
            recovered = claim_job(session)
            self.assertEqual(recovered.job_id, first_id)
            self.assertEqual(recovered.attempts, 2)
            self.assertNotEqual(recovered.lease_token, first.lease_token)
            self.assertIsNone(renew_lease(session, first_id, first.lease_token))
            self.assertFalse(complete_job(session, first_id, first.lease_token))
            self.assertFalse(
                retry_job(session, first_id, first.lease_token, reason="STALE")
            )
            self.assertTrue(complete_job(session, first_id, recovered.lease_token))

        with Session(engine) as session:
            self.assertEqual(session.get(Job, first_id).status, "completed")
            self.assertEqual(session.get(Job, second_id).status, "dead")
            claimed = session.scalars(
                select(AuditEvent).where(
                    AuditEvent.entity_id == first_id,
                    AuditEvent.action == "governance.job.claimed",
                )
            ).all()
            self.assertCountEqual(
                [event.details["recovered_expired_lease"] for event in claimed],
                [False, True],
            )

    def test_verification_http_checks_owner_profile_evidence_and_replay(self):
        engine = self.engine
        token_a, token_b = "apx_" + "a" * 40, "apx_" + "b" * 40
        first_id, second_id, _ = self._seed_jobs(engine, token_a, token_b)
        supplied = proposal()
        prior = {
            "entry_id": "prior-id",
            "revision": 1,
            "payload": {
                **supplied,
                "claim": {**supplied["claim"], "effect": "regression"},
            },
        }
        decision = assess(supplied, [observation()], [prior])
        self.assertEqual(decision.action, Action.MARK_DISPUTED)
        evidence_ids = [uuid4(), uuid4()]
        with Session(engine) as session, session.begin():
            first, second = (
                session.get(Proposal, session.get(Job, job_id).proposal_id)
                for job_id in (first_id, second_id)
            )
            task_id = record_verification_task(session, first, decision)
            self.assertEqual(
                record_verification_task(session, first, decision), task_id
            )
            for item, evidence_id in zip((first, second), evidence_ids, strict=True):
                session.add(
                    Evidence(
                        id=evidence_id,
                        space_id=item.space_id,
                        team_id=item.team_id,
                        actor_id=item.actor_id,
                        idempotency_key=str(evidence_id),
                        payload_hash="c" * 64,
                        artifact_sha256="d" * 64,
                        payload=observation(),
                    )
                )

        api = FastAPI()
        api.state.database_engine = self.api_engine
        api.add_middleware(ApiRequestMiddleware)
        api.include_router(verification_router)

        @api.exception_handler(ApiError)
        async def handle_error(request: Request, error: ApiError):
            return error_response(error, request_id(request))

        async def exercise():
            profile = {
                "soc": "Ascend910B",
                "arch": "dav_c220",
                "cann": "9.1.0",
                "operator": "SyntheticOp",
                "dtype": "float16",
                "shape": [32, 128],
                "total_bytes": 8192,
            }
            owner = {"Authorization": f"Bearer {token_a}"}
            outsider = {"Authorization": f"Bearer {token_b}"}
            body = {
                "profile": profile,
                "resources_available": True,
                "available_seconds": 600,
            }
            base = "/api/v1/verification-tasks"
            claim_url = f"{base}/{task_id}/claim"
            results_url = f"{base}/{task_id}/results"
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=api), base_url="http://testserver"
            ) as client:
                owned = await client.get(base, headers=owner, params=profile)
                self.assertEqual(owned.status_code, 200, owned.text)
                self.assertEqual(
                    [item["id"] for item in owned.json()["items"]], [str(task_id)]
                )
                self.assertEqual(
                    (await client.get(base, headers=outsider, params=profile)).json()[
                        "items"
                    ],
                    [],
                )
                self.assertEqual(
                    (
                        await client.post(claim_url, headers=outsider, json=body)
                    ).status_code,
                    404,
                )
                mismatch = {**body, "profile": {**profile, "cann": "1.0.0"}}
                self.assertEqual(
                    (
                        await client.post(claim_url, headers=owner, json=mismatch)
                    ).status_code,
                    422,
                )
                insufficient = {**body, "available_seconds": 60}
                self.assertEqual(
                    (
                        await client.post(claim_url, headers=owner, json=insufficient)
                    ).status_code,
                    422,
                )
                claim = await client.post(claim_url, headers=owner, json=body)
                self.assertEqual(claim.status_code, 200, claim.text)
                lease_token = claim.json()["lease_token"]
                self.assertEqual(
                    (await client.post(claim_url, headers=owner, json=body)).json()[
                        "lease_token"
                    ],
                    lease_token,
                )
                with Session(engine) as session, session.begin():
                    session.execute(
                        update(VerificationTask)
                        .where(VerificationTask.id == task_id)
                        .values(lease_until=datetime.now(UTC) - timedelta(seconds=1))
                    )
                renewed = await client.post(claim_url, headers=owner, json=body)
                self.assertEqual(renewed.status_code, 200, renewed.text)
                self.assertNotEqual(renewed.json()["lease_token"], lease_token)
                result_body = {
                    "lease_token": lease_token,
                    "outcome": "passed",
                    "summary": "synthetic result",
                    "evidence_ids": [str(evidence_ids[0])],
                }
                blocked_lease = await client.post(
                    results_url, headers=owner, json=result_body
                )
                self.assertEqual(blocked_lease.status_code, 409)
                result_body["lease_token"] = renewed.json()["lease_token"]
                result_body["evidence_ids"] = [str(evidence_ids[1])]
                blocked_evidence = await client.post(
                    results_url, headers=owner, json=result_body
                )
                self.assertEqual(blocked_evidence.status_code, 422)
                result_body["evidence_ids"] = [str(evidence_ids[0])]
                result = await client.post(results_url, headers=owner, json=result_body)
                self.assertEqual(result.status_code, 201, result.text)
                self.assertEqual(result.json()["status"], "server_received")
                replay = await client.post(results_url, headers=owner, json=result_body)
                self.assertEqual(replay.status_code, 200, replay.text)
                self.assertEqual(replay.json()["result_id"], result.json()["result_id"])

        asyncio.run(exercise())
        with Session(engine) as session:
            result = session.scalars(select(VerificationResult)).one()
            linked = session.scalars(select(VerificationResultEvidence)).one()
            self.assertEqual(
                (linked.result_id, linked.evidence_id), (result.id, evidence_ids[0])
            )

        with Session(engine) as session, session.begin():
            completed = session.get(VerificationTask, task_id)
            exhausted = VerificationTask(
                space_id=completed.space_id,
                team_id=completed.team_id,
                proposal_id=completed.proposal_id,
                decision_hash="e" * 64,
                spec=completed.spec,
                status="running",
                claimed_by=result.actor_id,
                claimed_profile={},
                attempts=3,
                max_attempts=3,
                lease_token=uuid4(),
                lease_until=datetime.now(UTC) - timedelta(seconds=1),
            )
            session.add(exhausted)
            self.assertEqual(reap_expired_verification_tasks(session), 1)
            self.assertEqual((exhausted.status, exhausted.lease_token), ("dead", None))

    @staticmethod
    def _seed_jobs(engine, token_a=None, token_b=None):
        first_space, second_space, first_team, second_team = (uuid4() for _ in range(4))
        first_actor, second_actor = uuid4(), uuid4()
        expires_at = datetime.now(UTC) + timedelta(days=1)
        with Session(engine) as session, session.begin():
            session.add_all(
                [
                    Space(id=first_space, slug="test-lease-a"),
                    Space(id=second_space, slug="test-lease-b"),
                    Team(id=first_team, slug="team-a"),
                    Team(id=second_team, slug="team-b"),
                ]
            )
            session.flush()
            session.add_all(
                Membership(space_id=space, team_id=team)
                for space, team in (
                    (first_space, first_team),
                    (second_space, second_team),
                )
            )
            session.flush()
            session.add_all(
                [
                    AgentCredential(
                        id=first_actor,
                        space_id=first_space,
                        team_id=first_team,
                        token_hash=token_digest(token_a) if token_a else "a" * 64,
                        scopes=["verification:claim"],
                        expires_at=expires_at,
                    ),
                    AgentCredential(
                        id=second_actor,
                        space_id=second_space,
                        team_id=second_team,
                        token_hash=token_digest(token_b) if token_b else "b" * 64,
                        scopes=["verification:claim"],
                        expires_at=expires_at,
                    ),
                ]
            )
            session.flush()
            job_ids = []
            for space, team, actor, priority, attempts in (
                (first_space, first_team, first_actor, 20, 3),
                (second_space, second_team, second_actor, 0, 1),
                (first_space, first_team, first_actor, 10, 3),
            ):
                proposal_id, job_id = uuid4(), uuid4()
                session.add(
                    Proposal(
                        id=proposal_id,
                        space_id=space,
                        team_id=team,
                        actor_id=actor,
                        idempotency_key=str(proposal_id),
                        payload_hash="c" * 64,
                        payload={},
                    )
                )
                session.flush()
                session.add(
                    Job(
                        id=job_id,
                        space_id=space,
                        team_id=team,
                        proposal_id=proposal_id,
                        job_key=str(proposal_id),
                        priority=priority,
                        max_attempts=attempts,
                    )
                )
                job_ids.append(job_id)
        return tuple(job_ids)
