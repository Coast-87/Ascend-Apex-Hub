"""H11 Web admin backend contracts (T12) and H12 legacy migration / shadow observe / rollout (T07, T13)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import event, func, select
from sqlalchemy.orm import Session
from test_probe_protocol import cmd, permit, request
from test_probe_protocol import env as env
from test_probe_protocol import measured_plan as measured_plan

from app.platform import workflow
from app.platform.models import (
    OpConfig,
    ProbeAttempt,
    ProbeEvent,
    ProbeFact,
    ProbeRecord,
    ResearchEntry,
)

PROTO_URL = "/api/v1/command-center/probe-protocol"


def _seed_legacy_data(engine, space, *, problem_id="prob-101"):
    with Session(engine) as db, db.begin():
        workflow.ensure_default_ops(db, space)
        cfgs = list(
            db.scalars(
                select(OpConfig)
                .where(OpConfig.space_id == space)
                .order_by(OpConfig.op_slug)
            ).all()
        )
        cfg = cfgs[0]
        cfg2 = cfgs[1]
        op1 = cfg.op_slug
        op2 = cfg2.op_slug
        cfg.problem_id = problem_id
        # Second op with missing problem_id to test quarantine (never fabricate identity!)
        cfg2.problem_id = None

        now = datetime.now(UTC)
        rec1 = ProbeRecord(
            space_id=space,
            op_slug=op1,
            probe_kind="shape_bisect",
            target_signature="totalNum<=4096",
            status="completed",
            score=66.10,
            est_hid=65.46,
            submission_id="sub-1001",
            conclusion="仅测到 totalNum，声称完整还原全部样本",
            author_name="legacy-user",
            created_at=now - timedelta(hours=3),
            reported_at=now - timedelta(hours=2),
        )
        # Duplicate submission_id on same op -> must be flagged as conflict
        rec_dup = ProbeRecord(
            space_id=space,
            op_slug=op1,
            probe_kind="hidden_score",
            target_signature="dup-sig",
            status="completed",
            score=66.10,
            submission_id="sub-1001",
            conclusion="duplicate receipt",
            author_name="legacy-user",
            created_at=now - timedelta(hours=2),
            reported_at=now - timedelta(hours=1),
        )
        # In-flight legacy record (must stay intact for reconciliation)
        rec_inflight = ProbeRecord(
            space_id=space,
            op_slug=op1,
            probe_kind="cold_scalar",
            target_signature="inflight-sig",
            status="running",
            author_name="legacy-user",
            created_at=now - timedelta(minutes=10),
        )
        # Missing identity op record -> quarantined
        rec_missing_id = ProbeRecord(
            space_id=space,
            op_slug=op2,
            probe_kind="hidden_score",
            target_signature="no-problem-id",
            status="completed",
            score=52.0,
            author_name="legacy-user",
            created_at=now - timedelta(hours=1),
        )
        db.add_all([rec1, rec_dup, rec_inflight, rec_missing_id])
        db.flush()

        # Legacy verified fact with overclaim text -> imported as pending review + overclaim metadata
        fact_ok = ProbeFact(
            space_id=space,
            op_slug=op1,
            probe_record_id=rec1.id,
            target_signature="totalNum<=4096",
            fact_text="totalNum 覆盖已达 100% 还原全部样本",
            category="shape_constraint",
            confidence="high",
            status="verified",
            created_by="legacy-user",
        )
        # Deprecated fact -> excluded, NEVER injected
        fact_dep = ProbeFact(
            space_id=space,
            op_slug=op1,
            probe_record_id=rec1.id,
            target_signature="old-sig",
            fact_text="废弃的旧推测",
            category="general",
            confidence="low",
            status="deprecated",
            created_by="legacy-user",
        )
        # Cross-op mixed fact -> quarantined!
        fact_cross = ProbeFact(
            space_id=space,
            op_slug=op2,
            probe_record_id=rec1.id,
            target_signature="cross-op",
            fact_text="错挂算子的事实",
            category="general",
            confidence="medium",
            status="verified",
            created_by="legacy-user",
        )
        db.add_all([fact_ok, fact_dep, fact_cross])
        db.flush()
        return {
            "op1": op1,
            "op2": op2,
            "rec1_id": str(rec1.id),
            "rec_inflight_id": str(rec_inflight.id),
            "fact_ok_id": str(fact_ok.id),
            "fact_dep_id": str(fact_dep.id),
            "fact_cross_id": str(fact_cross.id),
        }


def test_h11_web_assets_csp_and_governance_permissions(env):
    c, post, h, engine, space, runner, _ = env
    with Session(engine) as db, db.begin():
        workflow.ensure_default_ops(db, space)

    # Static page & assets served with strict CSP and coordinated cache version
    page = c.get("/manage")
    assert page.status_code == 200
    assert "v3/main.js?v=10" in page.text
    assert "apex-v3.css?v=10" in page.text
    assert "script-src 'self'" in page.headers.get("content-security-policy", "")

    for asset in (
        "/manage/assets/v3/probe-tasks.js",
        "/manage/assets/v3/probe-review.js",
        "/manage/assets/v3/research.js",
        "/manage/assets/v3/scoring.js",
        "/manage/assets/v3/probe-policy.js",
    ):
        r = c.get(asset)
        assert r.status_code == 200, asset

    # Non-maintainer (actor 1): safe status read allowed, sensitive read & all governance/migration writes denied 403!
    st_contrib = c.get("/api/v1/probe-governance/status", headers=h(1))
    assert st_contrib.status_code == 200
    st_body = st_contrib.json()
    assert st_body["permissions"]["is_maintainer"] is False
    assert st_body["material_policy"]["external_enabled"] is False
    assert st_body["material_policy"]["external_budget"] == 0
    assert "active_subjects_by_role" not in st_body["material_policy"]

    assert c.get("/api/v1/probe-governance/detail", headers=h(1)).status_code == 403
    assert (
        c.get("/api/v1/probe-governance/migration/inventory", headers=h(1)).status_code
        == 403
    )
    assert (
        c.get("/api/v1/probe-governance/migration/verify", headers=h(1)).status_code
        == 403
    )
    assert (
        c.put(
            "/api/v1/probe-governance/mode",
            headers=h(1),
            json={"mode": "observe", "reason": "unauthorized"},
        ).status_code
        == 403
    )
    assert (
        c.post(
            "/api/v1/probe-governance/migration/run",
            headers=h(1),
            json={"dry_run": True},
        ).status_code
        == 403
    )
    assert (
        c.post(
            "/api/v1/probe-governance/observe/compare",
            headers=h(1),
            json={"op_slug": "01-concatd", "target_signature": "sig-1"},
        ).status_code
        == 403
    )

    # Maintainer (actor 0) can inspect governance status & detail, and update rollout mode with audit trail
    st_admin = c.get("/api/v1/probe-governance/status", headers=h(0)).json()
    assert st_admin["permissions"]["is_maintainer"] is True
    assert st_admin["skill_packages"]["probe"]["version"] == "1.0.0"

    upd = c.put(
        "/api/v1/probe-governance/mode",
        headers=h(0),
        json={
            "mode": "observe",
            "op_slug": "01-concatd",
            "reason": "shadow verification on 01-concatd",
            "policy_version": "h12-v1",
            "rollback_point": "legacy",
        },
    )
    assert upd.status_code == 200
    assert upd.json()["op_modes"]["01-concatd"] == "observe"
    assert upd.json()["preserves_h10_isolation"] is True
    assert upd.json()["external_budget"] == 0

    # Cross-space isolation (actor 2 in other space must NOT see space 1's rollout mode!)
    other_st = c.get("/api/v1/probe-governance/status", headers=h(2)).json()
    assert other_st["protocol_mode"]["op_modes"] == {}


def test_h11_probe_overview_stop_separation_and_unit_budget(env, measured_plan):
    c, post, h, engine, space, runner, _ = env
    doc = measured_plan(task_limit=3)
    task_id = str(UUID(doc["task_id"]))
    post(doc)
    post(permit(doc, runner, n=3))
    req = post(request(doc, variant="A", question_ids=["rank"]), actor=1)
    attempt_id = req["attempt_id"]
    # Claim attempt so it is actively in-flight; stop moves it to uncertain (awaiting reconciliation)
    post(cmd(doc, "claim", attempt_id=attempt_id), actor=1)

    # Request stop while an attempt is in-flight -> stop_requested=True, stopped=False!
    post(cmd(doc, "stop", reason="cancelled"))
    ov1 = c.get("/api/v1/command-center/probe-overview", headers=h(0)).json()
    t1 = next(t for t in ov1["tasks"] if t["task_id"] == task_id)
    assert t1["stop_requested"] is True
    assert t1["stopped"] is False
    assert t1["open_attempts"] == 1
    assert ov1["budget"]["attempts"]["unit"] == "attempts"
    limits = ov1["budget"]["attempts"]["limits"]
    assert {x["level"]: x["key"] for x in limits} == {
        "space": "all",
        "operator": "demo",
        "account": "runner",
    }
    assert ov1["budget"]["judge_submissions"]["unit"] == "judge_submissions"
    assert ov1["budget"]["judge_submissions"]["external_budget"] == 0
    assert ov1["budget"]["attempts"]["pending_reconciliation"] == 1

    # Reconcile/settle the uncertain attempt with receipt -> now stopped=True!
    post(
        cmd(doc, "consumed", attempt_id=attempt_id, receipt="rcpt-1"),
        actor=1,
    )
    ov2 = c.get("/api/v1/command-center/probe-overview", headers=h(0)).json()
    t2 = next(t for t in ov2["tasks"] if t["task_id"] == task_id)
    assert t2["stop_requested"] is True
    assert t2["stopped"] is True
    assert t2["open_attempts"] == 0
    assert ov2["budget"]["attempts"]["consumed"] == 1

    # Other space cannot see this task
    ov_other = c.get("/api/v1/command-center/probe-overview", headers=h(2)).json()
    assert ov_other["tasks"] == []


MIGRATE = "/api/v1/probe-governance/migration/run"


def _import_previewed_batch(client, headers, batch_size):
    options = {"batch_size": batch_size}
    preview = client.post(MIGRATE, headers=headers, json={**options, "dry_run": True})
    assert preview.status_code == 200, preview.text
    return client.post(
        MIGRATE,
        headers=headers,
        json={
            **options,
            "dry_run": False,
            "expected_digest": preview.json()["preview_digest"],
        },
    )


def test_migration_requires_current_preview_before_any_write(env, monkeypatch):
    c, _, h, engine, space, _, _ = env
    monkeypatch.setenv("APEX_RESEARCH_PLATFORM", "cannjudge-sim")
    monkeypatch.setenv("APEX_RESEARCH_COMPETITION_ID", "comp-2026")
    ids = _seed_legacy_data(engine, space)

    def counts():
        with Session(engine) as db:
            return tuple(
                db.scalar(
                    select(func.count())
                    .select_from(model)
                    .where(model.space_id == space)
                )
                for model in (ResearchEntry, ProbeEvent, ProbeAttempt)
            )

    before = counts()
    for extra in (
        {},
        {"expected_digest": None},
        {"expected_digest": ""},
        {"expected_digest": "x" * 64},
    ):
        refused = c.post(MIGRATE, headers=h(), json={"dry_run": False, **extra})
        assert refused.status_code == 422
        assert refused.json()["code"] == "MIGRATION_PREVIEW_REQUIRED"
        assert counts() == before

    preview = c.post(
        MIGRATE, headers=h(), json={"dry_run": True, "batch_size": 1}
    ).json()
    assert preview["would_import"] == 1
    submit = {
        "dry_run": False,
        "batch_size": 1,
        "expected_digest": preview["preview_digest"],
    }
    assert (
        c.post(MIGRATE, headers=h(), json={**submit, "batch_size": 2}).status_code
        == 409
    )
    with Session(engine) as db, db.begin():
        db.get(ProbeRecord, UUID(ids["rec1_id"])).est_hid = 12.34
    stale = c.post(MIGRATE, headers=h(), json=submit)
    assert stale.status_code == 409
    assert stale.json()["code"] == "MIGRATION_PREVIEW_STALE"
    assert counts() == before
    assert _import_previewed_batch(c, h(), 1).json()["imported"] == 1


def test_h12_migration_m1_to_m5_idempotent_quarantine_and_rollback(env, monkeypatch):
    c, post, h, engine, space, runner, _ = env
    monkeypatch.setenv("APEX_RESEARCH_PLATFORM", "cannjudge-sim")
    monkeypatch.setenv("APEX_RESEARCH_COMPETITION_ID", "comp-2026")
    ids = _seed_legacy_data(engine, space)

    op1, op2 = ids["op1"], ids["op2"]

    # M1: Inventory
    inv_res = c.get("/api/v1/probe-governance/migration/inventory", headers=h(0))
    assert inv_res.status_code == 200
    inv = inv_res.json()
    assert inv["totals"]["probe_records"] == 4
    assert inv["totals"]["in_flight_records"] == 1
    assert inv["totals"]["deprecated_facts"] == 1
    assert inv["totals"]["cross_op_facts"] == 1
    assert inv["per_op"][op1]["scope_ready"] is True
    assert inv["per_op"][op2]["scope_ready"] is False
    assert "problem_id" in inv["per_op"][op2]["missing_identity_fields"]

    # M2: Dry-run performs ZERO business writes
    with Session(engine) as db:
        before_entries = db.scalar(
            select(func.count(ResearchEntry.id)).where(ResearchEntry.space_id == space)
        )
        before_events = db.scalar(
            select(func.count(ProbeEvent.id)).where(ProbeEvent.space_id == space)
        )
    dry_res = c.post(
        "/api/v1/probe-governance/migration/run",
        headers=h(0),
        json={"dry_run": True, "batch_size": 2},
    )
    assert dry_res.status_code == 200
    dry = dry_res.json()
    assert dry["dry_run"] is True
    assert dry["writes_performed"] == 0
    assert dry["would_import"] == 2
    assert dry["remaining_after_batch"] == 1  # rec1, rec_inflight, fact_ok = 3 total
    assert dry["quarantined_count"] == 2  # rec_missing_id + fact_cross
    assert dry["deprecated_excluded_count"] == 1
    assert dry["conflicts_count"] == 1  # rec_dup same submission_id
    with Session(engine) as db:
        assert (
            db.scalar(
                select(func.count(ResearchEntry.id)).where(
                    ResearchEntry.space_id == space
                )
            )
            == before_entries
        )
        assert (
            db.scalar(
                select(func.count(ProbeEvent.id)).where(ProbeEvent.space_id == space)
            )
            == before_events
        )

    # Stale expected_digest returns 409
    stale = c.post(
        "/api/v1/probe-governance/migration/run",
        headers=h(0),
        json={
            "dry_run": False,
            "batch_size": 10,
            "expected_digest": "0" * 64,
        },
    )
    assert stale.status_code == 409

    # M3: Batched import (batch_size=2, then remainder batch) -> zero new on replay
    b1 = c.post(
        "/api/v1/probe-governance/migration/run",
        headers=h(0),
        json={
            "dry_run": False,
            "batch_size": 2,
            "expected_digest": dry["preview_digest"],
        },
    )
    assert b1.status_code == 200
    assert b1.json()["failed_batches"] == [], b1.json()
    assert b1.json()["imported"] == 2
    assert b1.json()["remaining_after_batch"] == 1

    b2 = _import_previewed_batch(c, h(0), 10)
    assert b2.status_code == 200
    assert b2.json()["imported"] == 1
    assert b2.json()["remaining_after_batch"] == 0

    # Replay MUST produce zero new rows
    replay = _import_previewed_batch(c, h(0), 10)
    assert replay.status_code == 200
    assert replay.json()["imported"] == 0
    assert replay.json()["duplicates_skipped"] == 3

    # Verify incremental new record after watermark is picked up cleanly
    with Session(engine) as db, db.begin():
        db.add(
            ProbeRecord(
                space_id=space,
                op_slug=op1,
                probe_kind="node_noise",
                target_signature="incremental-after-watermark",
                status="completed",
                score=70.2,
                author_name="legacy-user",
            )
        )
    inc = _import_previewed_batch(c, h(0), 10)
    assert inc.status_code == 200
    assert inc.json()["imported"] == 1

    # M4: Verify consistency, overclaim preservation, legacy verified stays pending, deprecated excluded
    ver = c.get("/api/v1/probe-governance/migration/verify", headers=h(0)).json()
    assert ver["passed"] is True
    assert ver["mapped_count"] == 4
    assert ver["missing_entries"] == []
    assert ver["auto_confirmed_legacy_violations"] == []
    assert ver["leaked_deprecated_violations"] == []

    # Check scopes API & research query on migrated entries
    scopes_resp = c.get(
        f"/api/v1/probes/research/scopes?op_slug={op1}", headers=h(0)
    ).json()
    assert len(scopes_resp["scopes"]) == 1
    scope = scopes_resp["scopes"][0]["scope"]
    q_resp = c.post(
        "/api/v1/probes/research/query",
        headers=h(0),
        json={
            "scope": scope,
            "view": "operator_overview",
            "role": "planning",
            "level": 3,
        },
    ).json()
    fact_entry = next(
        x for x in q_resp["items"] if x["id"] == f"legacy-fact-{ids['fact_ok_id']}"
    )
    assert fact_entry["acceptance"] == "pending"
    assert fact_entry["record"]["data"]["legacy_verified"] is True
    assert fact_entry["record"]["data"]["overclaim_preserved"] is True
    assert fact_entry["record"]["data"]["overall_restoration"] == "UNKNOWN"
    assert f"legacy-fact-{ids['fact_dep_id']}" not in {x["id"] for x in q_resp["items"]}

    # Original in-flight ProbeRecord untouched and still reconcilable via legacy /probes/complete
    comp = c.post(
        "/api/v1/probes/complete",
        headers=h(0),
        json={
            "probe_id": ids["rec_inflight_id"],
            "status": "completed",
            "score": 68.5,
            "conclusion": "in-flight reconciled cleanly",
        },
    )
    assert comp.status_code == 200

    # Shadow observe comparison: ZERO attempts, ZERO budget deductions, ZERO mutations!
    with Session(engine) as db:
        att_before = db.scalar(
            select(func.count(ProbeAttempt.id)).where(ProbeAttempt.space_id == space)
        )
    # Note: probe_kind matches shape_bisect on rec1 for shadow legacy fidelity
    obs = c.post(
        "/api/v1/probe-governance/observe/compare",
        headers=h(0),
        json={
            "op_slug": op1,
            "probe_kind": "shape_bisect",
            "target_signature": "totalNum<=4096",
            "execution_mode": "EXTERNAL_MEASUREMENT",
            "record_diff": True,
        },
    )
    assert obs.status_code == 200
    ob = obs.json()
    assert ob["legacy_decision"] == "DUPLICATE_REUSED"
    assert ob["v2_decision"] == "DENIED_EXTERNAL_DISABLED"
    assert ob["diverged"] is True
    assert ob["shadow_side_effects"] == {
        "attempts_created": 0,
        "budget_deducted": 0,
        "external_calls": 0,
        "records_mutated": 0,
    }
    with Session(engine) as db:
        assert (
            db.scalar(
                select(func.count(ProbeAttempt.id)).where(
                    ProbeAttempt.space_id == space
                )
            )
            == att_before
        )

    # Rollout enforce -> rollback legacy preserves research history & H10 invariants
    c.put(
        "/api/v1/probe-governance/mode",
        headers=h(0),
        json={"mode": "enforce", "op_slug": op1, "reason": "canary enforce"},
    )
    rb = c.put(
        "/api/v1/probe-governance/mode",
        headers=h(0),
        json={
            "mode": "legacy",
            "op_slug": op1,
            "reason": "rollback drill",
            "rollback_point": "legacy",
        },
    )
    assert rb.status_code == 200
    assert rb.json()["effective_mode"] == "legacy"
    assert rb.json()["preserves_h10_isolation"] is True
    # Research history preserved after rollback
    with Session(engine) as db:
        assert (
            db.scalar(
                select(func.count(ResearchEntry.id)).where(
                    ResearchEntry.space_id == space
                )
            )
            == 4
        )


def test_h12_mid_batch_savepoint_rollback_and_resume(env, monkeypatch):
    """If one batch fails inside savepoint, prior batches stay intact and resume succeeds."""
    c, _, h, engine, space, _, _ = env
    monkeypatch.setenv("APEX_RESEARCH_PLATFORM", "cannjudge-sim")
    monkeypatch.setenv("APEX_RESEARCH_COMPETITION_ID", "comp-2026")
    ids = _seed_legacy_data(engine, space)

    from app.platform.research import ledger as research_ledger

    orig_ingest = research_ledger.ingest
    calls = {"n": 0}

    def flaky_ingest(session, principal, batch):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("simulated mid-batch failure")
        return orig_ingest(session, principal, batch)

    monkeypatch.setattr(research_ledger, "ingest", flaky_ingest)
    r_fail = _import_previewed_batch(c, h(0), 2)
    assert r_fail.status_code == 200
    assert r_fail.json()["imported"] == 0
    failures = r_fail.json()["failed_batches"]
    assert len(failures) == 1
    assert failures[0]["error"] == "MIGRATION_BATCH_FAILED"
    assert "simulated mid-batch failure" not in r_fail.text
    with Session(engine) as db:
        audit = db.scalars(
            select(ProbeEvent.payload).where(
                ProbeEvent.space_id == space,
                ProbeEvent.kind == "migration_batch",
                ProbeEvent.payload["batch_id"].as_string() == r_fail.json()["batch_id"],
            )
        ).one()
        assert audit["failed_batches"] == failures
        assert "simulated mid-batch failure" not in str(audit)

    # Resume after transient failure imports cleanly with zero partial corruption
    r_ok = _import_previewed_batch(c, h(0), 10)
    assert r_ok.status_code == 200
    assert r_ok.json()["failed_batches"] == []
    assert r_ok.json()["imported"] == 3
    ver = c.get(
        f"/api/v1/probe-governance/migration/verify?op_slug={ids['op1']}",
        headers=h(0),
    ).json()
    assert ver["passed"] is True
    assert ver["mapped_count"] == 3


def test_review_fixes_conflicted_parent_fact_and_overview_accuracy(
    env, monkeypatch, measured_plan
):
    """Regression tests for independent review P1/P2 fixes."""
    c, post, h, engine, space, runner, _ = env
    monkeypatch.setenv("APEX_RESEARCH_PLATFORM", "cannjudge-sim")
    monkeypatch.setenv("APEX_RESEARCH_COMPETITION_ID", "comp-2026")
    ids = _seed_legacy_data(engine, space)
    op1 = ids["op1"]

    # Attach a ProbeFact pointing to the duplicate-submission conflicted ProbeRecord
    with Session(engine) as db, db.begin():
        dup_rec = db.scalar(
            select(ProbeRecord).where(
                ProbeRecord.space_id == space,
                ProbeRecord.op_slug == op1,
                ProbeRecord.target_signature == "dup-sig",
            )
        )
        db.add(
            ProbeFact(
                space_id=space,
                op_slug=op1,
                probe_record_id=dup_rec.id,
                target_signature="dup-sig",
                fact_text="fact referencing conflicted duplicate record",
                category="general",
                confidence="low",
                status="verified",
                created_by="legacy-user",
            )
        )

    # Dry-run & import MUST NOT fail the whole op1 batch; conflicted parent fact is quarantined
    dry = c.post(
        "/api/v1/probe-governance/migration/run",
        headers=h(0),
        json={"dry_run": True, "op_slug": op1, "batch_size": 20},
    ).json()
    assert any(q["reason"] == "parent_record_conflicted" for q in dry["quarantined"])
    imp = c.post(
        "/api/v1/probe-governance/migration/run",
        headers=h(0),
        json={
            "dry_run": False,
            "op_slug": op1,
            "batch_size": 20,
            "expected_digest": dry["preview_digest"],
        },
    ).json()
    assert imp["failed_batches"] == []
    assert imp["imported"] == 3

    # observe_compare rejects invalid execution_mode with 422
    bad_obs = c.post(
        "/api/v1/probe-governance/observe/compare",
        headers=h(0),
        json={
            "op_slug": op1,
            "target_signature": "sig-bad",
            "execution_mode": "bogus_mode",
        },
    )
    assert bad_obs.status_code == 422

    # probe_overview links real CommandCenterTask status and respects space-wide charged budget under op filter
    doc = measured_plan(task_limit=3)
    task_id = str(UUID(doc["task_id"]))
    post(doc)
    post(permit(doc, runner, n=2))
    post(request(doc, variant="A", question_ids=["rank"]), actor=1)

    ov_other_op = c.get(
        f"/api/v1/command-center/probe-overview?op_slug={op1}", headers=h(0)
    ).json()
    # Even when filtered to op1 (which has 0 attempts), space_limit(2) - space_charged(1) == 1
    assert ov_other_op["budget"]["attempts"]["available"] == 1

    ov_all = c.get("/api/v1/command-center/probe-overview", headers=h(0)).json()
    t = next(x for x in ov_all["tasks"] if x["task_id"] == task_id)
    assert t["task_status"] == "queued"


def test_migration_late_failure_rolls_back_counters_and_watermark(env, monkeypatch):
    c, _, h, engine, space, _, _ = env
    monkeypatch.setenv("APEX_RESEARCH_PLATFORM", "cannjudge-sim")
    monkeypatch.setenv("APEX_RESEARCH_COMPETITION_ID", "comp-2026")
    _seed_legacy_data(engine, space)

    def fail_map(mapper, connection, row):
        if row.space_id == space and row.kind == "migration_map":
            raise RuntimeError("synthetic map failure")

    event.listen(ProbeEvent, "after_insert", fail_map)
    try:
        result = _import_previewed_batch(c, h(), 10).json()
    finally:
        event.remove(ProbeEvent, "after_insert", fail_map)
    with Session(engine) as db:
        audit = db.scalars(
            select(ProbeEvent.payload).where(
                ProbeEvent.space_id == space, ProbeEvent.kind == "migration_batch"
            )
        ).one()
        for data in (result, audit):
            assert data["failed_batches"][0]["count"] == 3
            assert data["imported"] == data["replayed_zero_new"] == 0
            assert data["watermarks"] == {}
            assert data["remaining_after_batch"] == 3
        assert not db.scalar(
            select(ResearchEntry.id).where(ResearchEntry.space_id == space)
        )
        assert not db.scalar(
            select(ProbeEvent.id).where(
                ProbeEvent.space_id == space, ProbeEvent.kind == "migration_map"
            )
        )
    assert _import_previewed_batch(c, h(), 10).json()["imported"] == 3


def test_migration_quarantines_invalid_rows_and_verifies_scope(env, monkeypatch):
    c, _, h, engine, space, _, _ = env
    monkeypatch.setenv("APEX_RESEARCH_PLATFORM", "cannjudge-sim")
    monkeypatch.setenv("APEX_RESEARCH_COMPETITION_ID", "comp-2026")
    ids = _seed_legacy_data(engine, space)
    with Session(engine) as db, db.begin():
        db.get(ProbeRecord, UUID(ids["rec1_id"])).status = "cancelled"
        other = db.scalar(
            select(OpConfig).where(
                OpConfig.space_id == space, OpConfig.op_slug == ids["op2"]
            )
        )
        other.problem_id = "bad\nidentity"
        db.add(
            ProbeRecord(
                space_id=space,
                op_slug=ids["op1"],
                probe_kind="custom",
                target_signature="bad\nkey",
                status="completed",
                author_name="user",
            )
        )
        db.add(
            ProbeFact(
                space_id=space,
                op_slug=ids["op1"],
                probe_record_id=UUID(ids["rec1_id"]),
                target_signature="bad\nkey",
                fact_text="malformed",
                category="general",
                confidence="low",
                status="verified",
                created_by="user",
            )
        )
    root = "/api/v1/probe-governance/migration/"
    dry = c.post(
        root + "run", headers=h(), json={"dry_run": True, "batch_size": 10}
    ).json()
    assert sum(x["reason"] == "invalid_legacy_entry" for x in dry["quarantined"]) == 2
    assert any(
        x.get("missing") == ["problem_id"] and x["op_slug"] == ids["op2"]
        for x in dry["quarantined"]
    )
    assert _import_previewed_batch(c, h(), 10).json()["imported"] == 3
    assert c.get(root + "verify", headers=h()).json()["passed"]
    eid = "legacy-rec-" + ids["rec1_id"]
    with Session(engine) as db, db.begin():
        row = db.scalars(
            select(ResearchEntry).where(
                ResearchEntry.space_id == space, ResearchEntry.entry_id == eid
            )
        ).one()
        assert row.record_json["execution"] == "interrupted"
        # An existing entry with the same id in another scope cannot fulfil the map.
        from app.platform.research.index import fingerprint

        row.scope_json = dict(row.scope_json, problem_id="other")
    assert not c.get(root + "verify", headers=h()).json()["passed"]
    with Session(engine) as db, db.begin():
        row = db.scalars(
            select(ResearchEntry).where(
                ResearchEntry.space_id == space, ResearchEntry.entry_id == eid
            )
        ).one()
        row.scope_hash = fingerprint(row.scope_json)
    verify = c.get(root + "verify", headers=h()).json()
    assert not verify["passed"] and verify["missing_entries"] == [eid]
