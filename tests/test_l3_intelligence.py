"""Unit tests covering L3 P0/P1/P2 intelligence upgrades (zero external LLM/network)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from app.errors import ApiError
from app.platform import brain_tools, kb_curator
from app.platform.command_center.council_worker import (
    ROLE_TOOL_NAMES,
    _extract_hypothesis_card,
)
from app.platform.command_center.executor import normalize_dialogue_output
from app.platform.command_center.supervisor import build_supervisor_report
from app.platform.kb_audit import build_kb_audit_queue
from app.platform.ranking import should_seal_large_bucket
from app.platform.snapshots import make_tarball_from_files
from app.platform.source_materialize import (
    apply_unified_diff_to_files,
    materialize_source_from_meta,
)
from clients.apex_coder_worker import (
    run_one_coder_round,
    select_next_work_item,
    validate_candidate_diff,
)


def test_source_materialize_applies_diff_and_caches(tmp_path) -> None:
    base_tar = make_tarball_from_files(
        {
            "op_host/demo_tiling.cpp": (
                "int tiling() {\n"
                "  SetKernelType(KERNEL_TYPE_AIV_ONLY);\n"
                "  return 0;\n"
                "}\n"
            ).encode("utf-8"),
            "op_kernel/demo.h": b"void Init() {\n  // missing InitSocState\n}\n",
        }
    )
    store_dir = tmp_path / "snapshots"
    rel_path = "space1/demo/r0.tar.gz"
    full_path = store_dir / rel_path
    full_path.parent.mkdir(parents=True, exist_ok=True)
    full_path.write_bytes(base_tar)

    patch = (
        "--- a/op_kernel/demo.h\n"
        "+++ b/op_kernel/demo.h\n"
        "@@ -1,3 +1,4 @@\n"
        " void Init() {\n"
        "+  InitSocState();\n"
        "   // missing InitSocState\n"
        " }\n"
    )
    meta = {
        "space_id": "space1",
        "op_slug": "demo",
        "target_rev": 1,
        "target_sha256": "abc123",
        "base_archive_path": rel_path,
        "base_sha256": "base123",
        "patch_chain": [patch],
    }
    mat = materialize_source_from_meta(meta, snapshot_root=store_dir)
    assert mat.materialized is True
    assert "InitSocState();" in mat.file_sources["op_kernel/demo.h"]
    assert "KERNEL_TYPE_AIV_ONLY" in mat.source_text

    # Second call hits disk cache cleanly
    cached = materialize_source_from_meta(meta, snapshot_root=store_dir)
    assert cached.materialized is True
    assert cached.sha256 == mat.sha256


def test_apply_unified_diff_blocks_path_traversal() -> None:
    files = {"op_kernel/a.h": "int x = 1;\n"}
    bad_patch = (
        "--- a/../../etc/passwd\n+++ b/../../etc/passwd\n@@ -0,0 +1 @@\n+hacked\n"
    )
    out = apply_unified_diff_to_files(files, bad_patch)
    assert list(out.keys()) == ["op_kernel/a.h"]


def test_kb_audit_reports_exact_locations_and_structured_kb_fingerprints() -> None:
    file_sources = {
        "op_host/foo_tiling.cpp": "int a = 1;\nSetKernelType(KERNEL_TYPE_AIV_ONLY);\n",
        "op_kernel/foo.h": "void Init() {\n  int b = 2;\n}\n",
    }
    source_text = "\n".join(file_sources.values())
    kb_hits = [
        {
            "entry_id": "kb-entry-12345678",
            "grade": "L2",
            "scope_match": "MATCH",
            "payload": {
                "claim": {"statement": "Enable custom vector unroll on TINY shapes"},
                "when_to_apply": "TINY_BOUND",
                "code_fingerprint": {
                    "missing_pattern": r"int a = 1;",
                    "file_glob": "*.cpp",
                },
            },
        }
    ]
    res = build_kb_audit_queue(
        source_text=source_text,
        file_sources=file_sources,
        archetype="TINY_BOUND",
        headroom_map=[{"size_band": "TINY", "weight": 0.7}],
        kb_hits=kb_hits,
    )
    assert res["source_inspected"] is True
    by_id = {item["rule_id"]: item for item in res["queue"]}
    assert "ovr-001" in by_id
    assert by_id["ovr-001"]["match_locations"][0] == {
        "file": "op_host/foo_tiling.cpp",
        "line": 2,
        "snippet": "SetKernelType(KERNEL_TYPE_AIV_ONLY);",
    }
    assert "neg-002" in by_id  # Full source allows InitSocState check
    assert "kb-entry-1234567" in by_id
    assert (
        by_id["kb-entry-1234567"]["match_locations"][0]["file"]
        == "op_host/foo_tiling.cpp"
    )


def test_validate_code_fingerprint_rejects_bad_and_redos() -> None:
    fp = kb_curator.validate_code_fingerprint(
        {"missing_pattern": r"KERNEL_TYPE_AIV_ONLY", "file_glob": "*.cpp"}
    )
    assert fp == {"missing_pattern": r"KERNEL_TYPE_AIV_ONLY", "file_glob": "*.cpp"}
    with pytest.raises(ApiError):
        kb_curator.validate_code_fingerprint({"missing_pattern": r"[unclosed"})
    with pytest.raises(ApiError):
        kb_curator.validate_code_fingerprint({"missing_pattern": r"(a+)+$"})
    with pytest.raises(ApiError):
        kb_curator.validate_code_fingerprint({"missing_pattern": r"((a+))+$"})
    with pytest.raises(ApiError):
        kb_curator.validate_code_fingerprint({"missing_pattern": r"(a|aa)+$"})


def test_council_worker_default_complete_identity() -> None:
    from app.platform.command_center import council_worker

    assert council_worker._complete is council_worker._default_complete


def test_list_published_kb_entries_ordering_and_empty(monkeypatch) -> None:
    from types import SimpleNamespace
    from uuid import uuid4

    from app.api import platform_routes
    from app.publisher import service as pub_service

    principal = SimpleNamespace(
        space_id=uuid4(), team_id=uuid4(), scopes={"knowledge:read"}
    )
    fake_session = SimpleNamespace(rollback=lambda: None)

    monkeypatch.setattr(
        pub_service,
        "get_head",
        lambda _s, _sid: SimpleNamespace(head_seq=0, invalidation_epoch=2),
    )
    empty = platform_routes.list_published_kb_entries(
        session=fake_session, principal=principal, offset=0, limit=50
    )
    assert empty == {
        "release_seq": 0,
        "invalidation_epoch": 2,
        "total": 0,
        "offset": 0,
        "limit": 50,
        "has_more": False,
        "items": [],
    }

    e_adv = SimpleNamespace(
        entry_id=uuid4(),
        revision=1,
        grade="L1",
        enforcement="advice",
        evidence_ids=[uuid4()],
        payload={"legacy_id": "HW-013", "claim": {"statement": "adv"}},
    )
    e_ban = SimpleNamespace(
        entry_id=uuid4(),
        revision=2,
        grade="L2",
        enforcement="hard_ban",
        evidence_ids=[uuid4(), uuid4()],
        payload={"legacy_id": "LAW-01", "claim": {"statement": "ban"}},
    )
    e_non_dict_claim = SimpleNamespace(
        entry_id=uuid4(),
        revision=1,
        grade="L1",
        enforcement="conditional_warn",
        evidence_ids=[],
        payload={"claim": "plain string claim"},
    )
    monkeypatch.setattr(
        pub_service,
        "get_head",
        lambda _s, _sid: SimpleNamespace(head_seq=6, invalidation_epoch=0),
    )
    monkeypatch.setattr(
        pub_service,
        "load_snapshot",
        lambda _s, _sid, *, release_seq: [e_adv, e_non_dict_claim, e_ban],
    )
    res = platform_routes.list_published_kb_entries(
        session=fake_session, principal=principal, offset=0, limit=50
    )
    assert res["release_seq"] == 6
    assert res["total"] == 3
    assert res["has_more"] is False
    assert [x["enforcement"] for x in res["items"]] == [
        "hard_ban",
        "conditional_warn",
        "advice",
    ]
    assert res["items"][0]["evidence_count"] == 2
    capped = platform_routes.list_published_kb_entries(
        session=fake_session, principal=principal, offset=0, limit=1
    )
    assert capped["total"] == 3
    assert capped["has_more"] is True
    assert len(capped["items"]) == 1
    assert capped["items"][0]["enforcement"] == "hard_ban"
    page2 = platform_routes.list_published_kb_entries(
        session=fake_session, principal=principal, offset=1, limit=2
    )
    assert page2["total"] == 3
    assert page2["has_more"] is False
    assert [x["enforcement"] for x in page2["items"]] == [
        "conditional_warn",
        "advice",
    ]


def test_brain_tools_role_subsets_and_new_specs() -> None:
    all_names = {s["function"]["name"] for s in brain_tools.BRAIN_TOOL_SPECS}
    assert {"query_kb", "inspect_run_telemetry"}.issubset(all_names)
    pa_specs = brain_tools.get_brain_tool_specs(ROLE_TOOL_NAMES["probe_analyst"])
    assert {s["function"]["name"] for s in pa_specs} == {
        "query_probe_table",
        "inspect_run_telemetry",
    }
    sup_specs = brain_tools.get_brain_tool_specs(ROLE_TOOL_NAMES["supervisor"])
    assert {s["function"]["name"] for s in sup_specs} == {
        "list_snapshot_files",
        "read_op_code_slice",
        "diff_snapshots",
        "query_kb",
    }


def test_council_extract_hypothesis_card() -> None:
    text_reply = (
        "综合实证建议先试 MIX_AIV_1_0。\n"
        "```json\n"
        + json.dumps(
            {
                "op_slug": "03-ctclossv2",
                "task_kind": "RUN_EXPERIMENT",
                "title": "切换 MIX_AIV_1_0",
                "hypothesis": "TINY 调度瓶颈占主导，改 MIX_AIV_1_0 预期 +5 分",
                "target_path": "op_host/ctc_tiling.cpp",
                "mechanism_tags": ["mix_aiv_1_0"],
                "expected_signal": "probe score > +2.0",
                "abort_rule": "mssanitizer fail or hv drop",
            },
            ensure_ascii=False,
        )
        + "\n```"
    )
    card = _extract_hypothesis_card(text_reply, "03-ctclossv2")
    assert card is not None
    assert card["op_slug"] == "03-ctclossv2"
    assert card["mechanism_tags"] == ["mix_aiv_1_0"]


def test_supervisor_no_longer_emits_dummy_probe_template() -> None:
    snap = {
        "op_slug": "03-ctclossv2",
        "state": {
            "no_gain_streak": 3,
            "counterexample_streak": 0,
            "bench_mode": "NORMAL",
            "dossier_json": {"infra_alerts": [{"status": "open"}]},
        },
        "tasks": [],
        "reports": [],
    }
    rep = build_supervisor_report(snap)
    assert rep["report_kind"] == "stagnation"
    assert rep["follow_up"]["target_path"] == "stagnation_diag:03-ctclossv2"
    facts_map = {f["name"]: f["value"] for f in rep["facts"]}
    assert facts_map["needs_deep_diagnosis"] is True
    assert facts_map["active_infra_alert_count"] == 1


def test_executor_auto_dispatch_single_op_low_risk() -> None:
    out = normalize_dialogue_output(
        {
            "answer": "先发起诊断探针，高风险禁令与代码实验保持待审批",
            "task_previews": [
                {
                    "op_slug": "03-ctclossv2",
                    "task_kind": "REQUEST_PROBE",
                    "title": "X-Ray 权重探针",
                    "goal": "低风险诊断",
                    "risk": "low",
                },
                {
                    "op_slug": "03-ctclossv2",
                    "task_kind": "RUN_EXPERIMENT",
                    "title": "尝试 MIX_AIV_1_0",
                    "goal": "单变量代码实验需确认",
                    "risk": "low",  # must still be forced high
                },
                {
                    "op_slug": "03-ctclossv2",
                    "task_kind": "BAN_HYPOTHESIS",
                    "title": "禁止半核",
                    "goal": "高风险拦截",
                    "risk": "low",  # must still be forced high
                },
            ],
        },
        focus_op_slug="03-ctclossv2",
        allowed_ops={"03-ctclossv2"},
        request_command=True,
    )
    by_kind = {t["task_kind"]: t for t in out["task_previews"]}
    assert by_kind["REQUEST_PROBE"]["execution_status"] == "proposed"
    assert by_kind["REQUEST_PROBE"]["approval_status"] == "pending"
    assert by_kind["RUN_EXPERIMENT"]["risk"] == "high"
    assert by_kind["RUN_EXPERIMENT"]["approval_status"] == "pending"
    assert by_kind["BAN_HYPOTHESIS"]["risk"] == "high"
    assert by_kind["BAN_HYPOTHESIS"]["approval_status"] == "pending"


def test_large_bucket_seal_threshold() -> None:
    assert should_seal_large_bucket("LARGE", 0.96) is True
    assert should_seal_large_bucket("LARGE", 0.94) is False
    assert should_seal_large_bucket("TINY", 0.99) is False


def test_coder_worker_select_validate_and_round(monkeypatch) -> None:
    claim = {
        "status": "CLAIMED",
        "task_id": str(uuid4()),
        "op_slug": "03-ctclossv2",
        "bucket_key": "tiny_le16k",
        "size_band": "TINY",
        "current_level": "L1",
        "base_rev": 3,
        "commander_block": {
            "force_handoff": False,
            "active_orders": [
                {
                    "order_id": str(uuid4()),
                    "title": "Enable MIX_AIV_1_0",
                    "task_kind": "RUN_EXPERIMENT",
                    "target_path": "op_host/ctc.cpp",
                    "mechanism_tags": ["mix_aiv_1_0"],
                    "status": "queued",
                }
            ],
        },
        "kb_audit": {"queue": [{"rule_id": "ovr-001", "title": "fallback"}]},
    }
    item = select_next_work_item(claim)
    assert item["source"] == "active_order"
    assert item["mechanism_tags"] == ["mix_aiv_1_0"]

    ok, _ = validate_candidate_diff(
        "--- a/op_host/ctc.cpp\n+++ b/op_host/ctc.cpp\n@@ -1 +1 @@\n-a\n+b\n"
    )
    assert ok is True
    bad, msg = validate_candidate_diff(
        "--- a/session.json\n+++ b/session.json\n@@ -1 +1 @@\n-a\n+b\n"
    )
    assert bad is False and "session.json" in msg

    calls: list[tuple[str, str]] = []

    class FakeClient:
        def request_json(self, method: str, path: str, body=None):
            calls.append((method, path))
            if path == "/api/v1/workflow/claim":
                return claim
            if path.endswith("/ack"):
                assert "op_slug" not in (body or {})
                return {"status": "acknowledged"}
            if path == "/api/v1/workflow/candidates":
                assert body["order_id"] == item["order_id"]
                assert body["mechanism_tags"] == ["mix_aiv_1_0"]
                return {"run_id": "run-123", "decision": "queued_eval"}
            if path == "/api/v1/workflow/runs/run-123":
                return {"decision": "promoted", "is_counterexample": False}
            if path == "/api/v1/kb/curation-propose":
                return {"id": "cur-1", "status": "pending_curate"}
            if path == "/api/v1/workflow/release":
                return {"released": True}
            raise AssertionError(f"unexpected call {method} {path}")

    monkeypatch.setattr(
        "clients.apex_coder_worker.invoke_coder_agent",
        lambda _argv, _payload, timeout=300.0: {
            "diff_patch": "--- a/op_host/ctc.cpp\n+++ b/op_host/ctc.cpp\n@@ -1 +1 @@\n-AIV_ONLY\n+MIX_AIV_1_0\n",
            "hypothesis": "switch to MIX_AIV_1_0",
            "strategy_tag": "mix_aiv_1_0",
            "mechanism_tags": ["mix_aiv_1_0"],
        },
    )
    out = run_one_coder_round(FakeClient(), ["/bin/echo"], sleep_fn=lambda _: None)
    assert out["status"] == "COMPLETED"
    assert out["decision"] == "promoted"
    assert ("POST", "/api/v1/kb/curation-propose") in calls
    assert ("POST", "/api/v1/workflow/release") in calls


def test_mcp_normalize_contract_kept_for_new_tools() -> None:
    from app.mcp_remote import _normalize_wf_response

    norm = _normalize_wf_response({"order_id": "o1", "status": "acknowledged"})
    assert set(("ok", "probe_id", "run_id", "error_code")).issubset(norm.keys())
    assert norm["ok"] is True
    assert norm["error_code"] is None


def test_simple_inspect_run_telemetry_handler() -> None:
    run = SimpleNamespace(
        id=uuid4(),
        base_rev=2,
        level="L1",
        strategy_tag="mix_aiv",
        mechanism_tags_json=["mix_aiv_1_0"],
        hypothesis="test",
        local_proxy=1.12,
        probe_median_score=68.5,
        est_hid=65.0,
        hv=1.08,
        guard_passed=True,
        accuracy_passed=True,
        sanitizer_passed=True,
        decision="promoted",
        next_action="continue",
        is_counterexample=False,
        fail_reason="",
        pmu_summary_json={"vec": 0.72, "_request": {"secret": "hidden"}},
        created_at=None,
    )

    class FakeSession:
        def scalars(self, _stmt):
            class _Res:
                def all(self):
                    return [run]

            return _Res()

    res = brain_tools._handle_inspect_run_telemetry(FakeSession(), uuid4(), "demo", {})
    assert res["count"] == 1
    assert res["runs"][0]["pmu_summary"] == {"vec": 0.72}
    assert "_request" not in res["runs"][0]["pmu_summary"]


def test_global_brain_tool_specs_and_council_access() -> None:
    names = {s["function"]["name"] for s in brain_tools.GLOBAL_BRAIN_TOOL_SPECS}
    assert {
        "get_roi_ranking",
        "list_active_orders",
        "get_compute_and_judge_health",
        "query_kb_curation_queue",
        "query_kb",
    }.issubset(names)
    assert "get_roi_ranking" in ROLE_TOOL_NAMES["commander"]
    assert "list_active_orders" in ROLE_TOOL_NAMES["commander"]


# ---------------------------------------------------------------------------
# PostgreSQL 17 + RLS End-to-End Integration Tests (executed in tests/integration.sh)
# ---------------------------------------------------------------------------


def _pg_engines():
    import os

    from sqlalchemy import create_engine

    admin_url = os.getenv("APEX_TEST_DB_URL")
    api_url = os.getenv("APEX_TEST_API_DB_URL")
    if not admin_url or not api_url:
        pytest.skip(
            "APEX_TEST_DB_URL and APEX_TEST_API_DB_URL required for PG RLS tests"
        )
    return create_engine(admin_url), create_engine(api_url)


def test_pg_kb_curator_full_lifecycle_and_worker_rls() -> None:
    from sqlalchemy import select, text
    from sqlalchemy.orm import Session

    from app.auth import Principal
    from app.models import AgentCredential, Membership, Proposal, Space, Team
    from app.platform.models import ExperimentRun, KbCurationItem, OpConfig, OpState

    admin_eng, api_eng = _pg_engines()
    space_a, space_b = uuid4(), uuid4()
    team_a, team_b = uuid4(), uuid4()
    cred_a = uuid4()
    op_slug = f"l3-op-{str(space_a)[:6]}"

    try:
        with Session(admin_eng) as s, s.begin():
            s.add_all(
                [
                    Space(id=space_a, slug=f"l3-sp-a-{str(space_a)[:8]}"),
                    Space(id=space_b, slug=f"l3-sp-b-{str(space_b)[:8]}"),
                    Team(id=team_a, slug=f"l3-tm-a-{str(team_a)[:8]}"),
                    Team(id=team_b, slug=f"l3-tm-b-{str(team_b)[:8]}"),
                ]
            )
            s.flush()
            s.add_all(
                [
                    Membership(space_id=space_a, team_id=team_a),
                    Membership(space_id=space_b, team_id=team_b),
                ]
            )
            s.flush()
            s.add_all(
                [
                    AgentCredential(
                        id=cred_a,
                        space_id=space_a,
                        team_id=team_a,
                        token_hash=f"hash-{cred_a.hex}",
                        scopes=[
                            "knowledge:read",
                            "proposals:write",
                            "evidence:write",
                            "maintainer:write",
                        ],
                        expires_at=datetime.now(UTC) + timedelta(days=1),
                        label="l3-maintainer",
                    ),
                    OpConfig(space_id=space_a, op_slug=op_slug, display_name="DemoOp"),
                    OpState(
                        space_id=space_a,
                        op_slug=op_slug,
                        archetype="TINY_BOUND",
                        base_rev=1,
                    ),
                    ExperimentRun(
                        space_id=space_a,
                        op_slug=op_slug,
                        strategy_tag="mix_aiv_1_0",
                        mechanism_tags_json=["mix_aiv_1_0"],
                        decision="promoted",
                    ),
                    ExperimentRun(
                        space_id=space_a,
                        op_slug=f"{op_slug}-2",
                        strategy_tag="mix_aiv_1_0",
                        mechanism_tags_json=["mix_aiv_1_0"],
                        decision="promoted",
                    ),
                ]
            )
            s.flush()
            enqueued = kb_curator.enqueue_from_mcp_propose(
                s,
                space_a,
                op_slug=op_slug,
                category="optimization",
                statement="Enable KERNEL_TYPE_MIX_AIV_1_0 for TINY_BOUND shapes",
                predicate="mix_aiv_1_0",
                effect="improvement",
                code_fingerprint={"missing_pattern": r"KERNEL_TYPE_AIV_ONLY"},
                when_to_apply="TINY_BOUND",
                mechanism_tags=["mix_aiv_1_0"],
                actor_name="ide-agent",
            )
            item_id = UUID(enqueued["id"])

        # Verify restricted apex_hub_worker role can read release tables + curate + scan
        with Session(admin_eng) as s, s.begin():
            s.execute(text("SET LOCAL ROLE apex_hub_worker"))
            s.execute(text("SELECT count(*) FROM release_heads")).scalar()
            s.execute(text("SELECT count(*) FROM releases")).scalar()
            s.execute(text("SELECT count(*) FROM release_entries")).scalar()
            kb_res = brain_tools._handle_query_kb(s, space_a, op_slug, {"query": "mix"})
            assert kb_res["release"] == 0
            scan = kb_curator.run_periodic_curation_scan(s, space_a)
            assert scan["by_kind"].get("GENERALIZE_CROSS_OP", 0) >= 1

        assert kb_curator.process_one_curation_cycle(admin_eng) is True

        # Verify apex_hub_api RLS isolation on kb_curation_items
        with Session(api_eng) as s, s.begin():
            s.execute(
                text("SELECT set_config('apex.space_id', :sid, true)"),
                {"sid": str(space_b)},
            )
            assert kb_curator.list_curation_items(s, space_b) == []

        with Session(api_eng) as s, s.begin():
            s.execute(
                text("SELECT set_config('apex.space_id', :sid, true)"),
                {"sid": str(space_a)},
            )
            s.execute(
                text("SELECT set_config('apex.team_id', :tid, true)"),
                {"tid": str(team_a)},
            )
            principal = Principal(
                space_id=space_a,
                team_id=team_a,
                agent_id=cred_a,
                scopes=frozenset(
                    {
                        "knowledge:read",
                        "proposals:write",
                        "evidence:write",
                        "maintainer:write",
                    }
                ),
                display_name="Captain",
            )
            approved = kb_curator.approve_curation_item(
                s,
                principal,
                item_id,
                when_not_to_apply="Pure Cube Matmul",
                note="verified in PG test",
            )
            assert approved["status"] == "approved"
            assert approved["proposal_id"] is not None
            prop = s.scalar(
                select(Proposal).where(Proposal.id == UUID(approved["proposal_id"]))
            )
            assert prop is not None
            assert prop.space_id == space_a and prop.team_id == team_a
            row = s.get(KbCurationItem, item_id)
            assert row is not None and row.team_id == team_a
    finally:
        with Session(admin_eng) as s, s.begin():
            for stmt in (
                "DELETE FROM kb_curation_items WHERE space_id IN (:a, :b)",
                "DELETE FROM release_heads WHERE space_id IN (:a, :b)",
                "DELETE FROM publication_outbox WHERE space_id IN (:a, :b)",
                "DELETE FROM release_files WHERE space_id IN (:a, :b)",
                "DELETE FROM release_entries WHERE space_id IN (:a, :b)",
                "DELETE FROM release_families WHERE space_id IN (:a, :b)",
                "DELETE FROM invalidations WHERE space_id IN (:a, :b)",
                "DELETE FROM releases WHERE space_id IN (:a, :b)",
                "DELETE FROM revision_evidence WHERE space_id IN (:a, :b)",
                "DELETE FROM knowledge_revisions WHERE space_id IN (:a, :b)",
                "DELETE FROM jobs WHERE space_id IN (:a, :b)",
                "DELETE FROM proposal_events WHERE space_id IN (:a, :b)",
                "DELETE FROM proposal_evidence WHERE space_id IN (:a, :b)",
                "DELETE FROM evidence_verifications WHERE space_id IN (:a, :b)",
                "DELETE FROM proposals WHERE space_id IN (:a, :b)",
                "DELETE FROM evidence WHERE space_id IN (:a, :b)",
                "DELETE FROM distillation_batches WHERE space_id IN (:a, :b)",
                "DELETE FROM audit_events WHERE space_id IN (:a, :b)",
                "DELETE FROM agent_credentials WHERE space_id IN (:a, :b)",
                "DELETE FROM memberships WHERE space_id IN (:a, :b)",
                "DELETE FROM spaces WHERE id IN (:a, :b)",
            ):
                s.execute(text(stmt), {"a": space_a, "b": space_b})
            s.execute(
                text("DELETE FROM teams WHERE id IN (:a, :b)"),
                {"a": team_a, "b": team_b},
            )
        admin_eng.dispose()
        api_eng.dispose()


def test_pg_order_binding_auto_closure_and_large_bucket_sealing(
    tmp_path, monkeypatch
) -> None:
    from sqlalchemy import text
    from sqlalchemy.orm import Session

    from app.models import Membership, Space, Team
    from app.platform import command_center as cc
    from app.platform import commander, workflow
    from app.platform.command_center.dispatcher import close_linked_command_task
    from app.platform.models import (
        CommandCenterTask,
        EvalJob,
        ExperimentRun,
        OpBucket,
        OpConfig,
        OpState,
    )

    monkeypatch.setenv("APEX_SNAPSHOT_DIR", str(tmp_path / "snaps"))
    admin_eng, _ = _pg_engines()
    space_id, team_id = uuid4(), uuid4()
    op_slug = f"l3-ord-{str(space_id)[:6]}"

    try:
        with Session(admin_eng) as s, s.begin():
            s.add_all(
                [
                    Space(id=space_id, slug=f"l3-ord-sp-{str(space_id)[:8]}"),
                    Team(id=team_id, slug=f"l3-ord-tm-{str(team_id)[:8]}"),
                ]
            )
            s.flush()
            s.add(Membership(space_id=space_id, team_id=team_id))
            s.add(
                OpConfig(
                    space_id=space_id,
                    op_slug=op_slug,
                    display_name="OrderOp",
                    difficulty_weight=3,
                )
            )
            s.add(
                OpState(
                    space_id=space_id,
                    op_slug=op_slug,
                    base_rev=1,
                    archetype="TINY_BOUND",
                )
            )
            large_b = OpBucket(
                space_id=space_id,
                op_slug=op_slug,
                bucket_key="large_gt1m",
                size_band="LARGE",
                label="Large",
                status="OPEN",
                last_w_bi_ratio=0.97,
            )
            tiny_b = OpBucket(
                space_id=space_id,
                op_slug=op_slug,
                bucket_key="tiny_le16k",
                size_band="TINY",
                label="Tiny",
                status="OPEN",
            )
            s.add_all([large_b, tiny_b])
            s.flush()
            task = cc.create_task(
                s,
                space_id,
                op_slug=op_slug,
                task_kind="RUN_EXPERIMENT",
                title="Switch to MIX_AIV_1_0",
                hypothesis="TINY launch bound",
                target_path="op_host/tiling.cpp",
                mechanism_tags=["mix_aiv_1_0"],
                abort_rule="sanitizer fail",
                approval_status="approved",
                status="queued",
                created_by="captain",
                focus_op_slug=op_slug,
                scope_policy="STRICT_OP",
            )
            order_id = UUID(task["id"])

            claimed = workflow.claim_task(
                s,
                space_id,
                user_id=None,
                actor_name="coder-1",
                agent_id="agent-coder-1",
                op_slug=op_slug,
            )
            assert claimed["status"] == "CLAIMED"
            assert claimed["bucket_key"] == "tiny_le16k"
            s.refresh(large_b)
            assert large_b.status == "SUFFICIENT"

            cblock = commander.get_commander_block(s, space_id, op_slug)
            assert len(cblock["active_orders"]) == 1
            assert cblock["active_orders"][0]["order_id"] == str(order_id)

            sub = workflow.submit_candidate(
                s,
                space_id,
                user_id=None,
                actor_name="coder-1",
                agent_id="agent-coder-1",
                task_id=UUID(claimed["task_id"]),
                base_rev=1,
                diff_patch="--- a/op_host/tiling.cpp\n+++ b/op_host/tiling.cpp\n@@ -1 +1 @@\n-AIV\n+MIX\n",
                hypothesis="switch MIX_AIV_1_0",
                strategy_tag="mix_aiv_1_0",
                command_task_id=order_id,
            )
            run = s.get(ExperimentRun, UUID(sub["run_id"]))
            assert run is not None
            assert run.command_task_id == order_id
            assert run.mechanism_tags_json == ["mix_aiv_1_0"]

            t_row = s.get(CommandCenterTask, order_id)
            assert t_row is not None and t_row.status == "waiting_evidence"

            # Mark run promoted with verified EvalJob evidence and close linked order strictly by run_id
            run.decision = "promoted"
            run.guard_passed = True
            run.accuracy_passed = True
            run.probe_median_score = 72.4
            s.add(
                EvalJob(
                    space_id=space_id,
                    run_id=run.id,
                    job_kind="eval",
                    status="passed",
                    finished_at=datetime.now(UTC),
                )
            )
            s.flush()
            assert close_linked_command_task(s, space_id, run, actor_id="judge") is True
            s.refresh(t_row)
            assert t_row.status == "verified"
            assert str(run.id) in (t_row.verification_json or {}).get(
                "evidence_refs", []
            )

            # Verify Global Read-Only Brain Tools with NON-EMPTY rows (OpState, Lease, Curation, Order)
            kb_curator.enqueue_from_mcp_propose(
                s,
                space_id,
                op_slug=op_slug,
                category="optimization",
                statement="Use MIX_AIV_1_0 on TINY_BOUND",
                predicate="mix_aiv_1_0",
                effect="improvement",
                mechanism_tags=["mix_aiv_1_0"],
                actor_name="coder-1",
            )
            cc.create_task(
                s,
                space_id,
                op_slug=op_slug,
                task_kind="REQUEST_PROBE",
                title="Probe TINY launch overhead",
                approval_status="approved",
                status="queued",
                created_by="captain",
                focus_op_slug=op_slug,
                scope_policy="STRICT_OP",
            )
            s.flush()

            roi_out = json.loads(
                brain_tools.execute_brain_tool(
                    s, space_id, None, "get_roi_ranking", {"limit": 5}
                )
            )
            assert roi_out["count"] >= 1
            assert roi_out["ops"][0]["op_slug"] == op_slug
            assert roi_out["ops"][0]["large_sealed"] is True

            health_out = json.loads(
                brain_tools.execute_brain_tool(
                    s, space_id, None, "get_compute_and_judge_health", {}
                )
            )
            assert "npu" in health_out and "judge" in health_out
            assert len(health_out["active_leases"]) >= 1
            assert health_out["active_leases"][0]["agent_id"] == "agent-coder-1"

            orders_out = json.loads(
                brain_tools.execute_brain_tool(
                    s, space_id, None, "list_active_orders", {}
                )
            )
            assert orders_out["count"] == 1
            assert orders_out["orders"][0]["task_kind"] == "REQUEST_PROBE"

            cur_out = json.loads(
                brain_tools.execute_brain_tool(
                    s, space_id, None, "query_kb_curation_queue", {}
                )
            )
            assert cur_out["count"] == 1
            assert cur_out["items"][0]["curation_kind"] == "STRUCTURIZE_DRAFT"

            # Regression test: sync_board_for_space with explicit board_data must not raise UnboundLocalError
            sb = workflow.sync_board_for_space(
                s,
                space_id,
                actor_name="captain",
                board_data={
                    "team_rank": 4,
                    "ops": {op_slug: {"main_best_score": 72.4, "leader_score": 82.0}},
                },
            )
            assert sb["team_rank"] == 4
    finally:
        with Session(admin_eng) as s, s.begin():
            for stmt in (
                "DELETE FROM memberships WHERE space_id = :sid",
                "DELETE FROM spaces WHERE id = :sid",
            ):
                s.execute(text(stmt), {"sid": space_id})
            s.execute(text("DELETE FROM teams WHERE id = :tid"), {"tid": team_id})
        admin_eng.dispose()
