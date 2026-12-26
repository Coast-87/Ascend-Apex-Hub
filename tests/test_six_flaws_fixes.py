"""Regression tests covering all 6 production postmortem flaw fixes (zero external DB/network)."""

from __future__ import annotations

import asyncio
import inspect
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.api.commander_routes import ProbeCompleteBody
from app.mcp_remote import (
    AuthenticatedMcpApp,
    wf_claim_task,
    wf_get_op_overview,
    wf_record_probe_result,
    wf_submit_candidate,
    wf_submit_probe_only,
)
from app.platform import commander, judge, probes, workflow
from clients import apex_edge

# ---------------------------------------------------------------------------
# 1 & 2. Commander Dedup, Dead-End Conflict Prevention & Positive Override
# ---------------------------------------------------------------------------


def test_text_conflicts_with_dead_end_catches_dav_c220_and_avoids_generic_false_positive() -> (
    None
):
    dead_end = "暂停当前 dav_c220 lowering 签名 (CANN 9.1.0 无可用映射入口)"
    assert commander._text_conflicts_with_dead_end(
        "执行 dav_c220 指令降维优化 WO-185d7b-3", dead_end
    )
    assert not commander._text_conflicts_with_dead_end(
        "优化 kernel tiling fp16 内存对齐", dead_end
    )


def test_create_directive_deduplicates_active_ai_directives_and_sets_ttl() -> None:
    space_id = uuid4()
    existing = SimpleNamespace(
        id=uuid4(),
        space_id=space_id,
        op_slug="03-ctclossv2",
        bucket_key=None,
        ticket_id=None,
        source="ai_commander",
        directive_kind="REDIRECT",
        risk_level="low",
        title="锁定 mode2/T>128 与 PACK64 修复",
        body="old body",
        criteria_json={"work_order": {"target_path": "mode2/pack64"}},
        priority=80,
        status="active",
        created_by="总指挥",
        approved_by=None,
        expires_at=None,
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )

    class FakeScalars:
        def __init__(self, items):
            self._items = items

        def all(self):
            return list(self._items)

    class FakeSession:
        def __init__(self):
            self.added = []
            self.flushed = 0

        def scalars(self, _stmt):
            return FakeScalars([existing])

        def add(self, obj):
            self.added.append(obj)

        def flush(self):
            self.flushed += 1

    sess = FakeSession()
    res = commander.create_directive(
        sess,  # type: ignore[arg-type]
        space_id,
        op_slug="03-ctclossv2",
        directive_kind="REDIRECT",
        title="锁定 mode2/T>128 与 PACK64 修复",
        body="updated body",
        source="ai_commander",
        status="active",
        priority=85,
        criteria={"work_order": {"target_path": "mode2/pack64"}},
        actor_name="总指挥",
    )
    assert sess.added == []
    assert res["id"] == str(existing.id)
    assert existing.priority == 85
    assert existing.body == "updated body"
    assert existing.criteria_json["dedupe_hits"] == 2
    assert existing.expires_at is not None


def test_revoke_conflicting_ai_directives_on_dead_end() -> None:
    space_id = uuid4()
    conflicting = SimpleNamespace(
        id=uuid4(),
        space_id=space_id,
        op_slug="03-ctclossv2",
        source="ai_commander",
        status="active",
        directive_kind="REDIRECT",
        title="执行 dav_c220 指令降维",
        body="使用 dav_c220 lowering",
        criteria_json={
            "work_order": {
                "work_order_id": "WO-185d7b-3",
                "target_path": "dav_c220_lowering",
                "mechanism_tags": ["dav_c220"],
            }
        },
        updated_at=datetime.now(UTC),
    )
    unrelated = SimpleNamespace(
        id=uuid4(),
        space_id=space_id,
        op_slug="03-ctclossv2",
        source="ai_commander",
        status="active",
        directive_kind="REDIRECT",
        title="优化 Zero-TPipe 流水线",
        body="减少 TQue 同步开销",
        criteria_json={"work_order": {"target_path": "zero_tpipe"}},
        updated_at=datetime.now(UTC),
    )

    class FakeScalars:
        def __init__(self, items):
            self._items = items

        def all(self):
            return list(self._items)

    class FakeSession:
        def scalars(self, _stmt):
            return FakeScalars([conflicting, unrelated])

        def flush(self):
            pass

    revoked = commander._revoke_conflicting_ai_directives(
        FakeSession(),  # type: ignore[arg-type]
        space_id,
        "03-ctclossv2",
        "暂停当前 dav_c220 lowering 签名 (CANN 9.1.0 无可用映射入口)",
    )
    assert revoked == [str(conflicting.id)]
    assert conflicting.status == "revoked"
    assert "踩坑墓地" in conflicting.criteria_json["auto_revoked_reason"]
    assert unrelated.status == "active"


def test_positive_probe_overrides_conflicting_ai_pause_directive(monkeypatch) -> None:
    space_id = uuid4()
    ai_pause = SimpleNamespace(
        id=uuid4(),
        space_id=space_id,
        op_slug="03-ctclossv2",
        source="ai_commander",
        approved_by=None,
        status="active",
        directive_kind="REDIRECT",
        title="暂停 Cold / mode 1 / LogTail 路径探索",
        body="近期 Cold 收益不明，暂停 Cold 优化（RunSmallFastCold / LogTail）",
        criteria_json={"work_order": {"target_path": "cold/logtail"}},
        updated_at=datetime.now(UTC),
    )
    emitted = []
    monkeypatch.setattr(commander, "emit_activity", lambda *a, **kw: emitted.append(kw))

    class FakeScalars:
        def __init__(self, items):
            self._items = items

        def all(self):
            return list(self._items)

    class FakeSession:
        def scalars(self, _stmt):
            return FakeScalars([ai_pause])

        def flush(self):
            pass

    overridden = commander.override_conflicting_ai_directives(
        FakeSession(),  # type: ignore[arg-type]
        space_id,
        "03-ctclossv2",
        evidence_text="opt50a 把 RunSmallFastCold 搬出 0x20000 L1I 悬崖，COLD=1 全线提速 2.8%-5.7%",
        probe_id=str(uuid4()),
        target_signature="opt50a_cold_l1i",
        mechanism_tags=["cold", "logtail"],
    )
    assert overridden == [str(ai_pause.id)]
    assert ai_pause.status == "revoked"
    assert "evidence_override" in ai_pause.criteria_json
    assert emitted and emitted[0]["kind"] == "commander.directive_overridden"


# ---------------------------------------------------------------------------
# 3. Denoising, Anchor Backfill & Paired Baseline Gate
# ---------------------------------------------------------------------------


def test_probe_complete_body_and_mcp_expose_paired_baseline_fields() -> None:
    body = ProbeCompleteBody(
        op_slug="03-ctclossv2",
        target_signature="opt41d",
        score=82.59,
        hv=0.985,
        vis_score=82.59,
        baseline_score=80.50,
        baseline_hv=0.970,
        node_id="fast_node_3",
    )
    assert body.hv == 0.985
    assert body.baseline_hv == 0.970
    assert body.node_id == "fast_node_3"

    sig = inspect.signature(wf_record_probe_result)
    for param in ("hv", "vis_score", "baseline_score", "baseline_hv", "node_id"):
        assert param in sig.parameters


def test_evaluate_auto_promote_main_trusts_same_node_paired_delta_hv(
    monkeypatch,
) -> None:
    space_id = uuid4()
    snap_id = uuid4()
    op_cfg = SimpleNamespace(
        space_id=space_id,
        op_slug="03-ctclossv2",
        min_gain=0.5,
        daily_reserve_count=1,
        auto_promote_main=True,
        rollback_locked=False,
        bench_profile_json={
            "min_hv_gain": 0.0,
            "probe_isolation": {"mode": "legacy", "allow_candidate_to_probe": True},
        },
    )
    # Cross-node main_best_hv is higher (1.02) than raw run.hv (0.99),
    # but same-node paired_delta_hv is +0.025 (genuine gain on slower node).
    op_state = SimpleNamespace(
        space_id=space_id,
        op_slug="03-ctclossv2",
        base_rev=1,
        main_best_score=80.0,
        main_best_hv=1.02,
        best_snapshot_id=snap_id,
        dossier_json={"score_tracking": {"live_main_score": 80.0}},
    )
    run = SimpleNamespace(
        id=uuid4(),
        space_id=space_id,
        op_slug="03-ctclossv2",
        base_rev=1,
        probe_median_score=82.59,
        hv=0.99,
        guard_passed=True,
        accuracy_passed=True,
        sanitizer_passed=True,
        pmu_summary_json={
            "_paired_baseline": {
                "status": "completed",
                "baseline_score": 80.1,
                "baseline_hv": 0.965,
                "paired_delta_score": 2.49,
                "paired_delta_hv": 0.025,
            }
        },
    )
    probe_sub = SimpleNamespace(
        queue_status="completed", status="Pass", total_attempts=1
    )
    main_sub = SimpleNamespace(
        space_id=space_id,
        kind="main",
        daily_used=2,
        daily_limit=20,
        status="online",
        last_heartbeat=None,
    )
    golden_snap = SimpleNamespace(
        id=snap_id,
        space_id=space_id,
        op_slug=run.op_slug,
        track="main",
        archive_sha256="a" * 64,
    )

    monkeypatch.setattr(
        judge, "_verified_fast_lane_probe_ok", lambda *a, **kw: (False, None)
    )

    class FakeScalars:
        def __init__(self, items):
            self._items = items

        def all(self):
            return list(self._items)

    class FakeSession:
        def __init__(self):
            self.scalar_calls = 0
            self.scalars_calls = 0

        def scalar(self, _stmt):
            self.scalar_calls += 1
            return op_cfg if self.scalar_calls == 1 else op_state

        def scalars(self, _stmt):
            self.scalars_calls += 1
            return FakeScalars([probe_sub] if self.scalars_calls == 1 else [main_sub])

        def get(self, _model, _pk):
            return golden_snap

    ok, reasons = judge.evaluate_auto_promote_main(
        FakeSession(),  # type: ignore[arg-type]
        space_id,
        run,  # type: ignore[arg-type]
    )
    assert ok is True
    assert reasons == []


def test_probe_anchor_backfill_populates_unset_op_state_metrics() -> None:
    space_id = uuid4()
    op_state = SimpleNamespace(
        space_id=space_id,
        op_slug="03-ctclossv2",
        main_best_hv=0.0,
        vis_mean=None,
        est_hid=None,
        updated_at=datetime.now(UTC),
    )
    rec = SimpleNamespace(
        id=uuid4(),
        op_slug="03-ctclossv2",
        probe_kind="hidden_score",
        target_signature="opt41d_probe",
        est_hid=78.4,
        score=81.2,
        raw_metrics_json={},
    )

    class FakeSession:
        def __init__(self):
            self.calls = 0

        def scalar(self, _stmt):
            self.calls += 1
            return op_state if self.calls == 1 else None

        def flush(self):
            pass

    out = probes._sync_probe_correlation_and_bucket_sealing(
        FakeSession(),  # type: ignore[arg-type]
        space_id,
        rec,  # type: ignore[arg-type]
        local_proxy=None,
        w_bi_ratio=None,
        bucket_key=None,
        hv=0.962,
        vis_score=82.59,
        actor_name="tester",
    )
    assert op_state.main_best_hv == pytest.approx(0.962)
    assert op_state.vis_mean == pytest.approx(82.59)
    assert op_state.est_hid == pytest.approx(78.4)
    assert out["anchors_backfilled"]["main_best_hv"] == pytest.approx(0.962)


# ---------------------------------------------------------------------------
# 4. Probe Self-Deadlock Fix, Patch Resilience & MCP POST SSE Keepalive
# ---------------------------------------------------------------------------


def test_reserve_probe_allows_claiming_own_reserved_without_self_deadlock(
    monkeypatch,
) -> None:
    space_id = uuid4()
    own_probe_id = uuid4()
    existing_reserved = SimpleNamespace(
        id=own_probe_id,
        space_id=space_id,
        op_slug="03-ctclossv2",
        probe_kind="ab_verify",
        target_signature="opt50a_cold",
        hypothesis="test cold move",
        author_name="agent-alpha",
        status="reserved",
        run_id=None,
        judge_submission_id=None,
        submission_id=None,
        attempt_no=None,
        total_attempts=None,
        score=None,
        vis_times_json=None,
        est_hid=None,
        node_noise_tag=None,
        is_noise_only=False,
        conclusion="",
        raw_metrics_json={"_author_agent_id": "agent-uuid-1"},
        created_at=datetime.now(UTC),
        reported_at=None,
        updated_at=datetime.now(UTC),
    )

    class FakeScalars:
        def __init__(self, items):
            self._items = items

        def all(self):
            return list(self._items)

    class FakeSession:
        def __init__(self):
            self.scalar_calls = 0

        def execute(self, *_a, **_kw):
            pass

        def scalars(self, _stmt):
            return FakeScalars([])

        def scalar(self, _stmt):
            self.scalar_calls += 1
            # 1: completed_rec -> None; 2: in_flight -> existing_reserved
            return None if self.scalar_calls == 1 else existing_reserved

        def flush(self):
            pass

    monkeypatch.setattr(commander, "check_banned_hypothesis", lambda *a, **kw: None)

    # Same agent claiming own reservation via submit_probe_only succeeds (no IN_FLIGHT_WAIT)
    res_own = probes.reserve_probe(
        FakeSession(),  # type: ignore[arg-type]
        space_id,
        op_slug="03-ctclossv2",
        probe_kind="ab_verify",
        target_signature="opt50a_cold",
        author_name="agent-alpha",
        agent_id="agent-uuid-1",
        claim_own_reserved=True,
    )
    assert res_own["action"] == "RESERVED"
    assert res_own["claimed_existing_reservation"] is True
    assert existing_reserved.status == "running"

    # Another agent passing Agent A's probe_id must NOT hijack Agent A's reservation
    existing_reserved.status = "reserved"
    res_hijack = probes.reserve_probe(
        FakeSession(),  # type: ignore[arg-type]
        space_id,
        op_slug="03-ctclossv2",
        probe_kind="ab_verify",
        target_signature="opt50a_cold",
        author_name="agent-beta",
        agent_id="agent-uuid-2",
        probe_id=own_probe_id,
        claim_own_reserved=True,
    )
    assert res_hijack["action"] == "IN_FLIGHT_WAIT"
    assert existing_reserved.status == "reserved"
    assert probes.RESERVED_TTL_MINUTES == 15


def test_apply_patch_chain_handles_git_octal_chinese_paths_and_recount(
    tmp_path: Path,
) -> None:
    cjk_dir = tmp_path / "算子源码"
    cjk_dir.mkdir()
    target_file = cjk_dir / "kernel.cpp"
    target_file.write_text("int a = 1;\nint b = 2;\nint c = 3;\n", encoding="utf-8")

    # Git default C-style octal-escaped UTF-8 path for "算子源码/kernel.cpp"
    octal_path = "".join(f"\\{b:03o}" for b in "算子源码".encode("utf-8"))
    patch_text = (
        f'diff --git "a/{octal_path}/kernel.cpp" "b/{octal_path}/kernel.cpp"\r\n'
        f'--- "a/{octal_path}/kernel.cpp"\r\n'
        f'+++ "b/{octal_path}/kernel.cpp"\r\n'
        "@@ -1,3 +1,3 @@\r\n"
        " int a = 1;\r\n"
        "-int b = 2;\r\n"
        "+int b = 42;\r\n"
        " int c = 3;\r\n"
    )
    normalized = apex_edge._normalize_unified_diff(patch_text)
    assert "a/算子源码/kernel.cpp" in normalized
    assert "\r" not in normalized

    apex_edge._apply_patch_chain(tmp_path, [patch_text])
    assert "int b = 42;" in target_file.read_text(encoding="utf-8")

    # Hunk body lines starting with '--- /' or '+++ /' (e.g. deleted '-- /' comment) must NOT trigger false positive
    hunk_body_patch = (
        "diff --git a/op.sql b/op.sql\n"
        "--- a/op.sql\n"
        "+++ b/op.sql\n"
        "@@ -1,2 +1,2 @@\n"
        "--- /old/comment\n"
        "+++ /new/line\n"
        " SELECT 1;\n"
    )
    assert "--- /old/comment" in apex_edge._normalize_unified_diff(hunk_body_patch)

    # Reject path traversal and control-character injection in diff headers
    for bad_patch in (
        'diff --git "a/../escape.cpp" "b/../escape.cpp"\n--- a/../escape.cpp\n+++ b/../escape.cpp\n',
        '--- "a/foo\\012bar.cpp"\n+++ "b/foo\\012bar.cpp"\n',
        "--- /etc/passwd\n+++ /etc/passwd\n",
    ):
        with pytest.raises(apex_edge.EdgeError) as exc_info:
            apex_edge._normalize_unified_diff(bad_patch)
        assert exc_info.value.code == "INVALID_PATCH_PATH"


def test_build_diff_from_file_overrides_real_tarball_and_security(
    monkeypatch, tmp_path: Path
) -> None:
    from app.errors import ApiError
    from app.platform.snapshots import SnapshotStore, make_tarball_from_files

    space_id = uuid4()
    store = SnapshotStore(root_dir=tmp_path)
    tar_bytes = make_tarball_from_files(
        {
            "CMakeLists.txt": b"project(demo)\nset(FOO 1)\n",
            "op_kernel/k.cpp": b"int x = 1;\n",
        }
    )
    rel_path, sha = store.save_snapshot(
        str(space_id), "03-ctclossv2", 1, tarball_bytes=tar_bytes
    )
    fake_snap = SimpleNamespace(
        id=uuid4(),
        space_id=space_id,
        op_slug="03-ctclossv2",
        rev=1,
        archive_path=rel_path,
        archive_sha256=sha,
        patch_text="",
        parent_rev=None,
    )
    monkeypatch.setattr(workflow, "SnapshotStore", lambda: store)

    class FakeSession:
        def scalar(self, _stmt):
            return fake_snap

    # Overwriting non-C++ CMakeLists.txt with './' prefix generates in-place diff (NOT /dev/null)
    diff = workflow._build_diff_from_file_overrides(
        FakeSession(),  # type: ignore[arg-type]
        space_id,
        "03-ctclossv2",
        1,
        {"./CMakeLists.txt": "project(demo)\nset(FOO 2)\n"},
    )
    assert "--- a/CMakeLists.txt" in diff
    assert "+++ b/CMakeLists.txt" in diff
    assert "/dev/null" not in diff
    assert "+set(FOO 2)" in diff

    # Path traversal, absolute paths, and control characters must be rejected
    for bad_path in ("/etc/passwd", "../escape.cpp", "a\nb.cpp"):
        with pytest.raises(ApiError) as exc_info:
            workflow._build_diff_from_file_overrides(
                FakeSession(),  # type: ignore[arg-type]
                space_id,
                "03-ctclossv2",
                1,
                {bad_path: "x\n"},
            )
        assert exc_info.value.code == "INVALID_FILE_OVERRIDE_PATH"


def test_mcp_post_sse_keepalive_and_proxy_timeouts(monkeypatch, tmp_path) -> None:
    sent_messages: list[dict] = []

    async def fake_inner(scope, receive, send):
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"text/event-stream")],
            }
        )
        await asyncio.sleep(0.06)
        await send(
            {
                "type": "http.response.body",
                "body": b"data: ok\n\n",
                "more_body": False,
            }
        )

    real_sleep = asyncio.sleep

    async def fast_sleep(delay):
        await real_sleep(0.02 if delay >= 1.0 else delay)

    monkeypatch.setattr(asyncio, "sleep", fast_sleep)

    from app import mcp_remote

    fake_cred = SimpleNamespace(
        id=uuid4(),
        space_id=uuid4(),
        team_id=uuid4(),
        scopes=["knowledge:read"],
        owner_user_id=uuid4(),
        label="tester",
    )

    from material_fixtures import enroll

    monkeypatch.setenv("APEX_MATERIAL_POLICY_FILE", str(tmp_path / "policy.json"))
    enroll(fake_cred.space_id, fake_cred.id)

    class FakeAuthSession:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, *_a, **_kw):
            pass

        def scalar(self, *_a, **_kw):
            return fake_cred

    monkeypatch.setattr(mcp_remote, "Session", lambda *_a, **_kw: FakeAuthSession())

    app_wrapper = AuthenticatedMcpApp(
        fake_inner, lambda: SimpleNamespace(database_engine=object())
    )

    async def _run():
        token = "apx_" + "a" * 44
        scope = {
            "type": "http",
            "method": "POST",
            "path": "/api/mcp",
            "headers": [(b"authorization", f"Bearer {token}".encode())],
        }

        async def _recv():
            return {"type": "http.request", "body": b"{}", "more_body": False}

        async def _send(msg):
            sent_messages.append(msg)

        await app_wrapper(scope, _recv, _send)

    asyncio.run(_run())
    keepalives = [m for m in sent_messages if m.get("body") == b": keepalive\n\n"]
    assert len(keepalives) >= 1

    dockerfile_txt = Path("Dockerfile").read_text(encoding="utf-8")
    assert "--timeout-keep-alive" in dockerfile_txt
    caddy_txt = Path("docs/caddy-snippet.Caddyfile").read_text(encoding="utf-8")
    assert "keepalive 90s" in caddy_txt


# ---------------------------------------------------------------------------
# 5. Lease TTL (90m) & Silent Auto-Renewal
# ---------------------------------------------------------------------------


def test_lease_ttl_defaults_to_90m_and_touch_renews_when_under_80_pct() -> None:
    assert workflow.DEFAULT_LEASE_MINUTES == 90
    cfg_custom = SimpleNamespace(bench_profile_json={"lease_minutes": 120})
    assert workflow._effective_lease_minutes(cfg_custom) == 120
    assert workflow._effective_lease_minutes(cfg_custom, requested_minutes=600) == 180
    assert workflow._effective_lease_minutes(None, requested_minutes=10) == 30

    space_id = uuid4()

    class FakeExecResult:
        def __init__(self, rowcount: int):
            self.rowcount = rowcount

    class FakeSession:
        def __init__(self):
            self.executed = []

        def scalar(self, _stmt):
            return cfg_custom

        def execute(self, stmt):
            self.executed.append(stmt)
            return FakeExecResult(1)

    sess = FakeSession()
    renewed = workflow.touch_agent_leases(
        sess,  # type: ignore[arg-type]
        space_id,
        agent_id="agent-1",
        op_slug="03-ctclossv2",
    )
    assert renewed == 1
    assert len(sess.executed) == 1


# ---------------------------------------------------------------------------
# 6. Compact Overview & MCP Tool Signatures
# ---------------------------------------------------------------------------


def test_mcp_signatures_expose_compact_and_incremental_params() -> None:
    ov_sig = inspect.signature(wf_get_op_overview)
    assert "compact" in ov_sig.parameters
    assert ov_sig.parameters["compact"].default is True

    claim_sig = inspect.signature(wf_claim_task)
    assert "lease_minutes" in claim_sig.parameters

    cand_sig = inspect.signature(wf_submit_candidate)
    assert "file_overrides" in cand_sig.parameters

    probe_sig = inspect.signature(wf_submit_probe_only)
    for p in ("probe_id", "parent_rev", "file_overrides", "paired_with_baseline"):
        assert p in probe_sig.parameters


def test_compact_commander_block_trims_bloat(monkeypatch) -> None:
    space_id = uuid4()
    long_body = "x" * 1000
    fake_dossier = {
        "op_slug": "03-ctclossv2",
        "archetype": "MEMORY_BOUND",
        "dossier": {
            "hard_constraints": "C" * 800,
            "dead_ends": [f"dead_end_{i} " + "z" * 120 for i in range(12)],
            "headroom_map": [{"k": i} for i in range(10)],
            "hypotheses": [{"h": i} for i in range(12)],
        },
        "active_directives": [
            {
                "id": str(uuid4()),
                "directive_kind": "REDIRECT",
                "priority": 85,
                "source": "ai_commander",
                "title": f"Directive {i}",
                "body": long_body,
                "criteria": {
                    "work_order": {
                        "work_order_id": f"WO-{i}",
                        "target_path": f"path/{i}",
                        "verification_status": "open",
                    },
                    "verbose_blob": "V" * 600,
                },
            }
            for i in range(10)
        ],
        "probe_context": {
            "probe_facts": [
                {
                    "id": str(uuid4()),
                    "category": "ab_verify",
                    "target_signature": f"sig_{i}",
                    "fact_text": "F" * 400,
                    "pinned": False,
                }
                for i in range(12)
            ],
            "in_flight_probes": [{"id": str(i)} for i in range(10)],
            "probe_count": 12,
        },
    }
    monkeypatch.setattr(commander, "get_op_dossier", lambda *a, **kw: fake_dossier)
    monkeypatch.setattr(commander, "_hot_active_orders", lambda *a, **kw: [])

    class FakeScalars:
        def all(self):
            return []

    class FakeSession:
        def scalars(self, _stmt):
            return FakeScalars()

    full_block = commander.get_commander_block(
        FakeSession(),  # type: ignore[arg-type]
        space_id,
        "03-ctclossv2",
        compact=False,
    )
    compact_block = commander.get_commander_block(
        FakeSession(),  # type: ignore[arg-type]
        space_id,
        "03-ctclossv2",
        compact=True,
    )
    assert len(compact_block["active_directives"]) == 6
    assert len(compact_block["active_directives"][0]["body"]) <= 201
    assert "criteria" not in compact_block["active_directives"][0]
    assert "work_order" in compact_block["active_directives"][0]
    assert len(compact_block["probe_facts"]) == 8
    assert "reporting_rule" not in compact_block
    assert len(str(compact_block)) < len(str(full_block)) * 0.45
