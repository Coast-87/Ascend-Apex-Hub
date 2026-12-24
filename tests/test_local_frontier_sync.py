"""Regression tests for Local-First frontier sync, working_rev materialization, and full_auto fixes."""

from __future__ import annotations

import io
import json
import tarfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.api.platform_routes import HeartbeatTaskBody, SyncFrontierBody
from app.errors import ApiError
from app.mcp_remote import wf_heartbeat, wf_sync_frontier
from app.platform import brain_tools, commander, workflow
from app.platform.models import CommandCenterTaskEvent
from app.platform.snapshots import SnapshotStore


def _make_tar_bytes(files: dict[str, str | bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for rel, content in files.items():
            raw = content if isinstance(content, bytes) else content.encode("utf-8")
            info = tarfile.TarInfo(name=rel)
            info.size = len(raw)
            tf.addfile(info, io.BytesIO(raw))
    return buf.getvalue()


class _FakeScalars:
    def __init__(self, items):
        self._items = list(items)

    def all(self):
        return list(self._items)


def test_build_live_local_frontier_edge_cases() -> None:
    now = datetime.now(UTC)
    naive_now = now.replace(tzinfo=None)

    # 1. Hub base_rev advanced past working_rev (5 <= 10) -> local_ahead_of_hub MUST be False
    lf_behind = commander._build_live_local_frontier(
        {
            "local_frontier": {
                "opt_tag": "opt50b",
                "working_rev": 5,
                "base_rev_at_sync": 1,
                "active_direction": "COLD=1",
                "recent_wins": ["opt50b +4%"],
                "updated_at": now.isoformat(),
            }
        },
        base_rev=10,
        now=naive_now,
    )
    assert lf_behind is not None
    assert lf_behind["is_fresh"] is True
    assert lf_behind["local_ahead_of_hub"] is False
    assert lf_behind["base_rev_at_sync"] == 1

    # 2. base_rev_at_sync == 0 must be preserved (not overwritten by base_rev=3)
    lf_zero = commander._build_live_local_frontier(
        {
            "local_frontier": {
                "opt_tag": "opt1",
                "working_rev": None,
                "base_rev_at_sync": 0,
                "active_direction": "init",
                "updated_at": now.isoformat(),
            }
        },
        base_rev=3,
        now=now,
    )
    assert lf_zero is not None
    assert lf_zero["base_rev_at_sync"] == 0
    assert lf_zero["local_ahead_of_hub"] is False

    # 3. Stale frontier (>360m) -> is_fresh=False and local_ahead_of_hub=False
    lf_stale = commander._build_live_local_frontier(
        {
            "local_frontier": {
                "opt_tag": "opt50b",
                "working_rev": 9,
                "base_rev_at_sync": 1,
                "updated_at": (now - timedelta(hours=8)).isoformat(),
            }
        },
        base_rev=1,
        now=now,
    )
    assert lf_stale is not None
    assert lf_stale["is_fresh"] is False
    assert lf_stale["local_ahead_of_hub"] is False

    # 4. Malformed JSONB types must not crash
    lf_bad = commander._build_live_local_frontier(
        {
            "local_frontier": {
                "frontier_seq": "bad",
                "milestone_seq": True,
                "working_rev": "not_an_int",
                "base_rev_at_sync": "bad",
                "recent_wins": "not_a_list",
                "recent_dead_ends": 123,
                "changed_files": "single_str",
                "updated_at": "invalid_ts",
            }
        },
        base_rev=2,
        now=now,
    )
    assert lf_bad is not None
    assert lf_bad["frontier_seq"] == 0
    assert lf_bad["milestone_seq"] == 0
    assert lf_bad["working_rev"] is None
    assert lf_bad["recent_wins"] == []
    assert lf_bad["recent_dead_ends"] == []
    assert lf_bad["changed_files"] == []


def test_reconcile_local_frontier_merges_memory_and_protects_manual_and_mirrored_tasks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    space_id = uuid4()
    now = datetime.now(UTC)
    ticket_id = uuid4()

    op_state = SimpleNamespace(
        space_id=space_id,
        op_slug="03-ctclossv2",
        base_rev=1,
        dossier_json={
            "dead_ends": ["old_dead_end"],
            "hypotheses": [],
        },
        last_new_signal_at=None,
        updated_at=now - timedelta(hours=1),
    )

    ai_pending_redirect = SimpleNamespace(
        id=uuid4(),
        space_id=space_id,
        op_slug="03-ctclossv2",
        ticket_id=ticket_id,
        source="ai_commander",
        approved_by=None,
        status="pending_approval",
        directive_kind="REDIRECT",
        criteria_json={},
        created_at=now - timedelta(minutes=20),
        updated_at=now - timedelta(minutes=20),
    )
    ai_active_probe = SimpleNamespace(
        id=uuid4(),
        space_id=space_id,
        op_slug="03-ctclossv2",
        ticket_id=None,
        source="ai_commander",
        approved_by=None,
        status="active",
        directive_kind="REQUEST_PROBE",
        criteria_json={"milestone_seq_at_issue": 0},
        created_at=now - timedelta(minutes=15),
        updated_at=now - timedelta(minutes=15),
    )
    stale_ticket = SimpleNamespace(
        id=ticket_id,
        space_id=space_id,
        op_slug="03-ctclossv2",
        status="pending_approval",
        resolution_summary="",
        updated_at=now - timedelta(minutes=20),
    )
    # 1. AI-proposed task (source_report_id set) -> SHOULD be cancelled + event logged + result_json updated
    ai_stale_task = SimpleNamespace(
        id=uuid4(),
        space_id=space_id,
        op_slug="03-ctclossv2",
        task_kind="REDIRECT",
        source_report_id=uuid4(),
        source_council_round_id=None,
        status="proposed",
        approval_status="pending",
        result_json={},
        completed_at=None,
        created_at=now - timedelta(minutes=10),
        updated_at=now - timedelta(minutes=10),
    )
    # 2. Protected BAN_HYPOTHESIS task -> MUST NOT be cancelled
    protected_ban_task = SimpleNamespace(
        id=uuid4(),
        space_id=space_id,
        op_slug="03-ctclossv2",
        task_kind="BAN_HYPOTHESIS",
        source_report_id=uuid4(),
        source_council_round_id=None,
        status="proposed",
        approval_status="pending",
        result_json={},
        completed_at=None,
        created_at=now - timedelta(minutes=10),
        updated_at=now - timedelta(minutes=10),
    )
    # 3. Task mirroring a protected (un-revoked) directive -> MUST NOT be cancelled
    mirrored_protected_task = SimpleNamespace(
        id=uuid4(),
        space_id=space_id,
        op_slug="03-ctclossv2",
        task_kind="REDIRECT",
        source_report_id=uuid4(),
        source_council_round_id=None,
        status="proposed",
        approval_status="pending",
        result_json={"legacy_directive_id": str(uuid4())},
        completed_at=None,
        created_at=now - timedelta(minutes=10),
        updated_at=now - timedelta(minutes=10),
    )
    # 4. Manual task with no AI source -> MUST NOT be cancelled
    manual_task = SimpleNamespace(
        id=uuid4(),
        space_id=space_id,
        op_slug="03-ctclossv2",
        task_kind="manual",
        source_report_id=None,
        source_council_round_id=None,
        status="proposed",
        approval_status="pending",
        result_json={},
        completed_at=None,
        created_at=now - timedelta(minutes=10),
        updated_at=now - timedelta(minutes=10),
    )

    emitted: list[dict] = []
    added_objs: list = []
    monkeypatch.setattr(commander, "emit_activity", lambda _s, **kw: emitted.append(kw))

    scalar_calls = {"n": 0}
    scalars_calls = {"n": 0}

    class FakeSession:
        def scalar(self, _stmt):
            scalar_calls["n"] += 1
            if scalar_calls["n"] == 1:
                return op_state
            if scalar_calls["n"] == 2:
                return None  # no remaining pending_approval directives on ticket_id
            if scalar_calls["n"] == 3:
                return stale_ticket
            return None

        def scalars(self, _stmt):
            scalars_calls["n"] += 1
            if scalars_calls["n"] == 1:
                return _FakeScalars([ai_pending_redirect, ai_active_probe])
            if scalars_calls["n"] == 2:
                return _FakeScalars(
                    [
                        ai_stale_task,
                        protected_ban_task,
                        mirrored_protected_task,
                        manual_task,
                    ]
                )
            return _FakeScalars([])

        def add(self, obj):
            added_objs.append(obj)

        def flush(self):
            pass

    res = commander.reconcile_local_frontier(
        FakeSession(),  # type: ignore[arg-type]
        space_id,
        "03-ctclossv2",
        frontier={
            "opt_tag": "opt50b",
            "active_direction": "RunSmallFastCold out of 0x20000 L1 cliff",
            "active_hypothesis": "Keep COLD=1 outside 128KB L1 eviction boundary",
            "msprof_bottleneck": "scalar stall on COLD=1",
            "local_metrics": {"delta_pct": 4.2, "vis_score": 82.59},
            "recent_wins": [
                {
                    "opt_tag": "opt50b",
                    "target_path": "COLD=1",
                    "summary": "RunSmallFastCold L1 cliff fix +2.8%~5.7%",
                    "delta_pct": 4.2,
                }
            ],
            "recent_dead_ends": ["unroll_factor_8_ub_spill"],
        },
        working_rev=5,
        changed_files=["op_kernel/ctc_loss_v2.cpp"],
        actor_name="local-ai",
        agent_id="agent-1",
    )

    lf = res["local_frontier"]
    assert lf["opt_tag"] == "opt50b"
    assert lf["working_rev"] == 5
    assert lf["frontier_seq"] == 1
    assert lf["milestone_seq"] == 1
    assert lf["momentum"] == "advancing"
    assert lf["local_ahead_of_hub"] is True
    assert "unroll_factor_8_ub_spill" in op_state.dossier_json["dead_ends"]
    assert any(
        h.get("status") == "proven" and "opt50b" in str(h.get("key"))
        for h in op_state.dossier_json["hypotheses"]
    )
    assert ai_pending_redirect.status == "revoked"
    assert ai_active_probe.status == "revoked"
    assert stale_ticket.status == "dismissed"
    # Only ai_stale_task was cancelled, with result_json & CommandCenterTaskEvent
    assert ai_stale_task.status == "cancelled"
    assert ai_stale_task.approval_status == "rejected"
    assert "auto_superseded_reason" in ai_stale_task.result_json
    assert protected_ban_task.status == "proposed"
    assert mirrored_protected_task.status == "proposed"
    assert manual_task.status == "proposed"
    assert len(res["superseded_directive_ids"]) == 2
    assert res["cancelled_task_ids"] == [str(ai_stale_task.id)]
    assert any(isinstance(o, CommandCenterTaskEvent) for o in added_objs)
    assert any(e["kind"] == "commander.frontier_reconciled" for e in emitted)


def test_get_commander_block_compact_preserves_advisory_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    space_id = uuid4()
    monkeypatch.setattr(
        commander,
        "get_op_dossier",
        lambda _s, _sid, _op: {
            "archetype": "MEMORY_BOUND",
            "dossier": {
                "hard_constraints": "",
                "dead_ends": [],
                "headroom_map": [],
                "hypotheses": [],
                "local_frontier": {
                    "opt_tag": "opt50b",
                    "working_rev": 5,
                    "frontier_seq": 2,
                    "momentum": "advancing",
                    "local_ahead_of_hub": True,
                    "active_direction": "COLD=1",
                },
            },
            "probe_context": {
                "probe_facts": [],
                "in_flight_probes": [],
                "probe_count": 0,
            },
            "active_directives": [
                {
                    "id": str(uuid4()),
                    "directive_kind": "REDIRECT",
                    "priority": 75,
                    "source": "ai_commander",
                    "title": "顺势探索 MTE2 预取",
                    "body": "advisory suggestion",
                    "criteria": {"advisory": True},
                }
            ],
        },
    )
    monkeypatch.setattr(commander, "_hot_active_orders", lambda *_a, **_k: [])

    class FakeSession:
        def scalars(self, _stmt):
            return _FakeScalars([])

    blk = commander.get_commander_block(
        FakeSession(),  # type: ignore[arg-type]
        space_id,
        "03-ctclossv2",
        compact=True,
    )
    assert blk["active_directives"][0]["advisory"] is True
    assert blk["local_frontier"]["opt_tag"] == "opt50b"


def test_brain_tools_reads_materialized_working_rev_and_handles_add_delete_binary_oversize_and_stale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    space_id = uuid4()
    op_slug = "03-ctclossv2"
    monkeypatch.setenv("APEX_SNAPSHOT_DIR", str(tmp_path))
    store = SnapshotStore()

    base_cpp = "int RunSmallFastCold() {\n    return 1;\n}\n"
    obsolete_cpp = "int obsolete() { return 0; }\n"
    tar_bytes = _make_tar_bytes(
        {
            "op_kernel/./ctc_loss_v2.cpp": base_cpp,
            "op_kernel/obsolete.cpp": obsolete_cpp,
            "op_kernel/bin_blob.dat": b"\x00\x01\x02\x03binary",
        }
    )
    tar_rel, _ = store.save_snapshot(str(space_id), op_slug, 1, tarball_bytes=tar_bytes)

    patch_text = (
        "diff --git a/op_kernel/ctc_loss_v2.cpp b/op_kernel/ctc_loss_v2.cpp\n"
        "--- a/op_kernel/ctc_loss_v2.cpp\n"
        "+++ b/op_kernel/ctc_loss_v2.cpp\n"
        "@@ -1,3 +1,4 @@\n"
        " int RunSmallFastCold() {\n"
        "-    return 1;\n"
        "+    // opt50b: move out of 0x20000 L1 cliff\n"
        "+    return 50;\n"
        " }\n"
        "diff --git a/op_kernel/new_helper.h b/op_kernel/new_helper.h\n"
        "--- /dev/null\n"
        "+++ b/op_kernel/new_helper.h\n"
        "@@ -0,0 +1,2 @@\n"
        "+#pragma once\n"
        "+constexpr int kOptTag = 50;\n"
        "diff --git a/op_kernel/obsolete.cpp b/op_kernel/obsolete.cpp\n"
        "--- a/op_kernel/obsolete.cpp\n"
        "+++ /dev/null\n"
        "@@ -1,1 +0,0 @@\n"
        "-int obsolete() { return 0; }\n"
    )
    patch_rel, _ = store.save_snapshot(str(space_id), op_slug, 5, patch_text=patch_text)

    snap_1 = SimpleNamespace(
        rev=1,
        parent_rev=None,
        is_golden=True,
        archive_path=tar_rel,
        patch_text="",
        summary="golden rev 1",
    )
    snap_5 = SimpleNamespace(
        rev=5,
        parent_rev=1,
        is_golden=False,
        archive_path=patch_rel,
        patch_text=patch_text,
        summary="[local_frontier:opt50b] L1 cliff fix",
    )
    op_state = SimpleNamespace(
        base_rev=1,
        dossier_json={
            "local_frontier": {
                "opt_tag": "opt50b",
                "working_rev": 5,
                "frontier_seq": 2,
            }
        },
    )

    monkeypatch.setattr(
        brain_tools,
        "fetch_materialization_meta",
        lambda _s, _sid, _op, _snap: {
            "base_archive_path": tar_rel,
            "patch_chain": [patch_text],
        },
    )

    scalar_seq = iter([op_state, snap_5])

    class FakeSession:
        def scalars(self, _stmt):
            return _FakeScalars([snap_5, snap_1])

        def scalar(self, _stmt):
            return next(scalar_seq)

    meta, snap_list = brain_tools._select_tar_snapshot_meta(
        FakeSession(),  # type: ignore[arg-type]
        space_id,
        op_slug,
        rev=None,
    )
    assert meta is not None
    assert meta["rev"] == 5
    assert meta["is_working_frontier"] is True
    assert meta["opt_tag"] == "opt50b"

    listed = brain_tools._handle_list_snapshot_files(
        meta, snap_list, space_id, op_slug, store
    )
    listed_paths = {f["path"] for f in listed["files"]}
    assert "op_kernel/ctc_loss_v2.cpp" in listed_paths
    assert "op_kernel/new_helper.h" in listed_paths
    assert "op_kernel/obsolete.cpp" not in listed_paths
    assert "op_kernel/obsolete.cpp" in listed["deleted_files"]

    # Normalized member path matches patch path -> reads patched lines
    sliced = brain_tools._handle_read_code_slice(
        meta, space_id, op_slug, {"file_path": "ctc_loss_v2.cpp"}, store
    )
    assert sliced["rev"] == 5
    assert "opt50b: move out of 0x20000 L1 cliff" in sliced["content"]
    assert "return 50;" in sliced["content"]

    # Newly added file in patch is readable
    added_slice = brain_tools._handle_read_code_slice(
        meta, space_id, op_slug, {"file_path": "new_helper.h"}, store
    )
    assert "kOptTag = 50" in added_slice["content"]

    # Deleted file returns explicit error
    del_slice = brain_tools._handle_read_code_slice(
        meta, space_id, op_slug, {"file_path": "obsolete.cpp"}, store
    )
    assert "被删除" in del_slice["error"]

    # Binary file error must NOT be swallowed even if referenced in a patch
    bin_meta = {
        **meta,
        "patch_chain": [
            "--- /dev/null\n+++ b/op_kernel/bin_blob.dat\n@@ -0,0 +1 @@\n+fake\n"
        ],
    }
    bin_slice = brain_tools._handle_read_code_slice(
        bin_meta, space_id, op_slug, {"file_path": "bin_blob.dat"}, store
    )
    assert "二进制" in bin_slice["error"]

    # Oversized patched file returns explicit error (no silent fallback to unpatched base)
    monkeypatch.setattr(brain_tools, "MAX_TAR_SINGLE_FILE_BYTES", 20)
    over_slice = brain_tools._handle_read_code_slice(
        meta, space_id, op_slug, {"file_path": "new_helper.h"}, store
    )
    assert "过大" in over_slice["error"]

    # When Hub base_rev (10) > working_rev (5), default rev=None falls back to latest golden tar (snap_1)
    op_state_ahead = SimpleNamespace(
        base_rev=10,
        dossier_json={"local_frontier": {"opt_tag": "old", "working_rev": 5}},
    )

    class FakeSessionAhead:
        def scalars(self, _stmt):
            return _FakeScalars([snap_5, snap_1])

        def scalar(self, _stmt):
            return op_state_ahead

    meta_ahead, _ = brain_tools._select_tar_snapshot_meta(
        FakeSessionAhead(),  # type: ignore[arg-type]
        space_id,
        op_slug,
        rev=None,
    )
    assert meta_ahead is not None
    assert meta_ahead["rev"] == 1
    assert meta_ahead["is_working_frontier"] is False


def test_heartbeat_task_locks_op_state_before_atomic_lease_update(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    space_id = uuid4()
    bucket_id = uuid4()
    now = datetime.now(UTC)
    call_order: list[str] = []

    lease = SimpleNamespace(
        bucket_id=bucket_id,
        space_id=space_id,
        op_slug="03-ctclossv2",
        holder_agent_id="agent-1",
        holder_name="LocalAI",
        base_rev=1,
        progress_note="prev",
        expires_at=now + timedelta(minutes=20),
    )

    def _fake_reconcile(_s, _sid, _op, **_kw):
        call_order.append("reconcile_op_state_first")
        return {
            "local_frontier": {"opt_tag": "opt50b", "frontier_seq": 2},
            "superseded_directive_ids": [],
            "cancelled_task_ids": [],
        }

    monkeypatch.setattr(commander, "reconcile_local_frontier", _fake_reconcile)
    monkeypatch.setattr(workflow, "emit_activity", lambda *_a, **_k: None)

    scalar_seq = iter([lease, None, SimpleNamespace(base_rev=1)])

    class FakeSession:
        def scalar(self, _stmt):
            return next(scalar_seq)

        def execute(self, _stmt):
            call_order.append("atomic_update_bucket_lease")
            return SimpleNamespace(rowcount=1)

        def get(self, _model, _pk):
            return SimpleNamespace(bucket_key="tiny_le16k")

        def flush(self):
            pass

    res = workflow.heartbeat_task(
        FakeSession(),  # type: ignore[arg-type]
        space_id,
        task_id=bucket_id,
        agent_id="agent-1",
        progress_note="opt50b running",
        frontier={"opt_tag": "opt50b", "momentum": "exploring"},
    )
    assert call_order == ["reconcile_op_state_first", "atomic_update_bucket_lease"]
    assert res["local_frontier"]["opt_tag"] == "opt50b"


def test_sync_local_frontier_creates_non_golden_working_rev_and_reuses_on_empty_diff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    space_id = uuid4()
    op_slug = "03-ctclossv2"
    monkeypatch.setenv("APEX_SNAPSHOT_DIR", str(tmp_path))

    op_state = SimpleNamespace(
        space_id=space_id,
        op_slug=op_slug,
        base_rev=1,
        best_snapshot_id=uuid4(),
        dossier_json={},
        last_new_signal_at=None,
        updated_at=datetime.now(UTC),
    )
    orig_best_snap_id = op_state.best_snapshot_id

    sample_patch = (
        "diff --git a/op_kernel/k.cpp b/op_kernel/k.cpp\n"
        "--- a/op_kernel/k.cpp\n"
        "+++ b/op_kernel/k.cpp\n"
        "@@ -1,2 +1,2 @@\n"
        "-int x = 1;\n"
        "+int x = 2;\n"
    )
    monkeypatch.setattr(
        workflow,
        "_build_diff_from_file_overrides",
        lambda _s, _sid, _op, _ref, _ov: sample_patch,
    )
    monkeypatch.setattr(workflow, "_next_snapshot_rev", lambda _s, _sid, _op: 7)
    monkeypatch.setattr(workflow, "emit_activity", lambda _s, **_kw: None)
    monkeypatch.setattr(
        commander,
        "reconcile_local_frontier",
        lambda _s, _sid, _op, **kw: {
            "local_frontier": {
                "opt_tag": kw["frontier"].get("opt_tag", ""),
                "working_rev": kw["working_rev"],
                "frontier_seq": 1,
                "momentum": "advancing",
                "active_direction": kw["frontier"].get("active_direction", ""),
            },
            "superseded_directive_ids": ["d-old"],
            "cancelled_task_ids": [],
        },
    )

    added_objs: list = []
    executed: list = []

    class FakeSession:
        def scalar(self, _stmt):
            if not getattr(self, "_got_state", False):
                self._got_state = True
                return op_state
            return None

        def execute(self, stmt):
            executed.append(stmt)
            return SimpleNamespace(rowcount=0)

        def add(self, obj):
            added_objs.append(obj)

        def flush(self):
            pass

    res = workflow.sync_local_frontier(
        FakeSession(),  # type: ignore[arg-type]
        space_id,
        op_slug=op_slug,
        agent_id="agent-local",
        actor_name="LocalAI",
        opt_tag="opt50b",
        active_direction="COLD=1 L1 cliff",
        file_overrides={"op_kernel/k.cpp": "int x = 2;\n"},
        recent_wins=["opt50b +4.2%"],
    )

    assert res["base_rev"] == 1
    assert op_state.base_rev == 1
    assert op_state.best_snapshot_id == orig_best_snap_id
    assert res["working_rev"] == 7
    assert res["snapshot_created"] is True
    assert res["superseded_directive_ids"] == ["d-old"]
    assert len(added_objs) == 1
    assert added_objs[0].is_golden is False
    assert added_objs[0].rev == 7
    assert added_objs[0].parent_rev == 1
    assert len(executed) == 1  # atomic update(BucketLease)

    # Empty diff on file_overrides reuses ref_rev without creating duplicate snapshot
    def _raise_empty(*_a, **_k):
        raise ApiError(422, "EMPTY_FILE_OVERRIDES_DIFF", "no diff")

    monkeypatch.setattr(workflow, "_build_diff_from_file_overrides", _raise_empty)
    added_objs.clear()
    res2 = workflow.sync_local_frontier(
        FakeSession(),  # type: ignore[arg-type]
        space_id,
        op_slug=op_slug,
        agent_id="agent-local",
        actor_name="LocalAI",
        opt_tag="opt50b",
        file_overrides={"op_kernel/k.cpp": "int x = 1;\n"},
    )
    assert res2["snapshot_created"] is False
    assert res2["working_rev"] == 1
    assert added_objs == []


def test_text_conflicts_with_frontier_wins_allows_incremental_redirect_and_blocks_revert() -> (
    None
):
    lf = {
        "active_direction": "RunSmallFastCold COLD=1 L1 cliff",
        "recent_wins": [
            {
                "opt_tag": "opt50b",
                "target_path": "COLD=1",
                "summary": "RunSmallFastCold +4.2%",
            }
        ],
    }
    # Incremental follow-up REDIRECT referencing opt50b / COLD=1 -> MUST NOT be blocked!
    assert (
        commander._text_conflicts_with_frontier_wins(
            "在 opt50b 基础上优化 MTE2 预取窗口 COLD=1",
            lf,
            directive_kind="REDIRECT",
        )
        is None
    )
    # Revert REDIRECT -> MUST be blocked!
    assert (
        commander._text_conflicts_with_frontier_wins(
            "停止并回退 RunSmallFastCold 改动",
            lf,
            directive_kind="REDIRECT",
        )
        is not None
    )
    # BAN_HYPOTHESIS on winning identifier -> MUST be blocked!
    assert (
        commander._text_conflicts_with_frontier_wins(
            "禁止 RunSmallFastCold",
            lf,
            directive_kind="BAN_HYPOTHESIS",
        )
        is not None
    )


def test_execute_commander_full_auto_and_frontier_conflict_guards(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    space_id = uuid4()
    ticket_id = uuid4()
    prof_id = uuid4()
    prov_id = uuid4()
    now = datetime.now(UTC)

    prof = SimpleNamespace(
        id=prof_id,
        space_id=space_id,
        name="总指挥 full_auto",
        role_kind="commander",
        auto_mode="full_auto",
        provider_id=prov_id,
        model_name="gpt-test",
        system_prompt="test",
        context_config_json={},
        daily_calls_date=now.strftime("%Y-%m-%d"),
        daily_calls_used=0,
        daily_call_limit=50,
        updated_at=now,
    )
    prov = SimpleNamespace(
        id=prov_id,
        space_id=space_id,
        is_active=True,
        base_url="https://api.example.com/v1",
        api_key_enc="enc",
        default_model="gpt-test",
    )
    ticket = SimpleNamespace(
        id=ticket_id,
        space_id=space_id,
        op_slug="03-ctclossv2",
        bucket_key="tiny_le16k",
        trigger_kind="STUCK_NO_GAIN",
        severity="high",
        summary="test",
        status="open",
        profile_id=prof_id,
        trigger_payload_json={},
        brief_snapshot_json=None,
        llm_response_json=None,
        resolution_summary="",
        created_at=now,
        updated_at=now,
    )
    op_state = SimpleNamespace(
        space_id=space_id,
        op_slug="03-ctclossv2",
        archetype="MEMORY_BOUND",
        base_rev=1,
        dossier_json={
            "dead_ends": [],
            "local_frontier": {
                "frontier_seq": 3,
                "milestone_seq": 2,
                "opt_tag": "opt50b",
                "working_rev": 5,
                "base_rev_at_sync": 1,
                "momentum": "advancing",
                "active_direction": "RunSmallFastCold COLD=1 L1 cliff",
                "recent_wins": [
                    {
                        "opt_tag": "opt50b",
                        "target_path": "COLD=1",
                        "summary": "RunSmallFastCold +4.2%",
                    }
                ],
                "updated_at": now.isoformat(),
            },
        },
    )

    llm_json = {
        "bottleneck": "scalar",
        "diagnosis": "follow local frontier",
        "directives": [
            # Conflicts with local advancing win (RunSmallFastCold) -> skipped!
            {
                "kind": "BAN_HYPOTHESIS",
                "risk": "high",
                "title": "禁止继续碰 RunSmallFastCold",
                "body": "revert cold",
                "mechanism_tags": ["runsmallfastcold"],
            },
            # Follow-up REDIRECT referencing opt50b -> NOT blocked, full_auto activates + advisory=True
            {
                "kind": "REDIRECT",
                "title": "在 opt50b 基础上评估下一跳 MTE2 预取窗口",
                "body": "follow on top of opt50b",
            },
            # Valid BAN_HYPOTHESIS with mechanism_tags -> full_auto activates directly!
            {
                "kind": "BAN_HYPOTHESIS",
                "risk": "high",
                "title": "禁止 8x 循环展开导致 UB 溢出",
                "body": "ub spill",
                "mechanism_tags": ["unroll_8x_ub_spill"],
            },
            # Tagless BAN_HYPOTHESIS -> MUST stay pending_approval even in full_auto!
            {
                "kind": "BAN_HYPOTHESIS",
                "risk": "high",
                "title": "模糊禁令无标签",
                "body": "no tags",
                "mechanism_tags": [],
            },
            # ESCALATE_HUMAN -> MUST stay pending_approval even in full_auto!
            {
                "kind": "ESCALATE_HUMAN",
                "risk": "high",
                "title": "请队长决定是否切换主线算法",
                "body": "human decision needed",
            },
        ],
    }

    monkeypatch.setattr(commander, "_select_commander_profile", lambda *a, **k: prof)
    monkeypatch.setattr(commander, "validate_provider_base_url", lambda url, **_k: url)
    monkeypatch.setattr(commander, "decrypt_api_key", lambda _enc: "sk-test")
    monkeypatch.setattr(
        commander,
        "build_supervisor_brief",
        lambda *_a, **_k: {
            "op_slug": "03-ctclossv2",
            "live_local_frontier": commander._build_live_local_frontier(
                op_state.dossier_json, base_rev=1, now=now
            ),
            "plateau_analysis": {"is_breakthrough": False},
            "ops_health": {"alerts": []},
        },
    )
    monkeypatch.setattr(
        commander,
        "_run_brain_tool_loop",
        lambda **_k: (json.dumps(llm_json, ensure_ascii=False), "", {}, [], None),
    )
    monkeypatch.setattr(commander, "_merge_structured_memory", lambda *_a, **_k: None)
    monkeypatch.setattr(commander, "auto_fulfill_directives", lambda *_a, **_k: [])
    monkeypatch.setattr(
        "app.platform.command_center.ingest_report", lambda *_a, **_k: None
    )

    created: list[dict] = []
    monkeypatch.setattr(
        commander,
        "create_directive",
        lambda _s, _sid, **kw: created.append(kw) or {"id": str(uuid4()), **kw},
    )

    # Phase 1: ticket, op_state, prof, prov | Phase 3: op_state (LOCKED FIRST), ticket
    scalar_seq = iter([ticket, op_state, prof, prov, op_state, ticket])

    class FakeSession:
        def get_bind(self):
            return None

        def scalar(self, _stmt):
            return next(scalar_seq)

        def flush(self):
            pass

    out = commander.run_commander_for_ticket(
        FakeSession(),  # type: ignore[arg-type]
        space_id,
        ticket_id,
        manage_tx=False,
    )

    assert len(created) == 4
    by_title = {c["title"]: c for c in created}
    assert any(
        "与本地正收益前沿冲突" in s.get("reason", "")
        for s in (ticket.llm_response_json or {}).get(
            "skipped_conflicting_directives", []
        )
    )
    redir = by_title["在 opt50b 基础上评估下一跳 MTE2 预取窗口"]
    assert redir["status"] == "active"
    assert redir["risk_level"] == "low"
    assert redir["criteria"]["advisory"] is True
    assert redir["criteria"]["milestone_seq_at_issue"] == 2
    assert by_title["禁止 8x 循环展开导致 UB 溢出"]["status"] == "active"
    assert by_title["模糊禁令无标签"]["status"] == "pending_approval"
    assert by_title["请队长决定是否切换主线算法"]["status"] == "pending_approval"
    assert out["ticket"]["status"] == "pending_approval"


def test_run_commander_staleness_uses_milestone_seq_not_keepalive_heartbeat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    space_id = uuid4()
    now = datetime.now(UTC)

    def _run_case(
        *, brief_mseq: int, after_fseq: int, after_mseq: int
    ) -> tuple[list[dict], dict]:
        ticket_id = uuid4()
        prof_id = uuid4()
        prov_id = uuid4()
        prof = SimpleNamespace(
            id=prof_id,
            space_id=space_id,
            name="总指挥 full_auto",
            role_kind="commander",
            auto_mode="full_auto",
            provider_id=prov_id,
            model_name="gpt-test",
            system_prompt="test",
            context_config_json={},
            daily_calls_date=now.strftime("%Y-%m-%d"),
            daily_calls_used=0,
            daily_call_limit=50,
            updated_at=now,
        )
        prov = SimpleNamespace(
            id=prov_id,
            space_id=space_id,
            is_active=True,
            base_url="https://api.example.com/v1",
            api_key_enc="enc",
            default_model="gpt-test",
        )
        ticket = SimpleNamespace(
            id=ticket_id,
            space_id=space_id,
            op_slug="03-ctclossv2",
            bucket_key="tiny_le16k",
            trigger_kind="STUCK_NO_GAIN",
            severity="high",
            summary="stale test",
            status="open",
            profile_id=prof_id,
            trigger_payload_json={},
            brief_snapshot_json=None,
            llm_response_json=None,
            resolution_summary="",
            created_at=now,
            updated_at=now,
        )
        op_state_after = SimpleNamespace(
            space_id=space_id,
            op_slug="03-ctclossv2",
            archetype="MEMORY_BOUND",
            base_rev=1,
            dossier_json={
                "dead_ends": [],
                "local_frontier": {
                    "frontier_seq": after_fseq,
                    "milestone_seq": after_mseq,
                    "opt_tag": "opt51",
                    "working_rev": 8,
                    "base_rev_at_sync": 1,
                    "momentum": "stuck",
                    "updated_at": now.isoformat(),
                },
            },
        )
        llm_json = {
            "bottleneck": "scalar",
            "diagnosis": "unblock local",
            "directives": [
                {"kind": "REDIRECT", "title": "解困方向建议", "body": "try alt path"}
            ],
        }
        monkeypatch.setattr(
            commander, "_select_commander_profile", lambda *a, **k: prof
        )
        monkeypatch.setattr(
            commander, "validate_provider_base_url", lambda url, **_k: url
        )
        monkeypatch.setattr(commander, "decrypt_api_key", lambda _enc: "sk-test")
        monkeypatch.setattr(
            commander,
            "build_supervisor_brief",
            lambda *_a, **_k: {
                "op_slug": "03-ctclossv2",
                "live_local_frontier": {
                    "frontier_seq": 1,
                    "milestone_seq": brief_mseq,
                    "opt_tag": "opt50b",
                },
                "plateau_analysis": {"is_breakthrough": False},
                "ops_health": {"alerts": []},
            },
        )
        monkeypatch.setattr(
            commander,
            "_run_brain_tool_loop",
            lambda **_k: (json.dumps(llm_json, ensure_ascii=False), "", {}, [], None),
        )
        monkeypatch.setattr(
            commander, "_merge_structured_memory", lambda *_a, **_k: None
        )
        monkeypatch.setattr(
            "app.platform.command_center.ingest_report", lambda *_a, **_k: None
        )
        created: list[dict] = []
        monkeypatch.setattr(
            commander,
            "create_directive",
            lambda _s, _sid, **kw: created.append(kw) or {"id": str(uuid4()), **kw},
        )
        scalar_seq = iter([ticket, op_state_after, prof, prov, op_state_after, ticket])

        class FakeSession:
            def get_bind(self):
                return None

            def scalar(self, _stmt):
                return next(scalar_seq)

            def flush(self):
                pass

        out = commander.run_commander_for_ticket(
            FakeSession(),  # type: ignore[arg-type]
            space_id,
            ticket_id,
            manage_tx=False,
        )
        return created, out

    # Case A: Keepalive heartbeat bumped frontier_seq (1 -> 4) but milestone_seq stayed 1 -> MUST NOT drop rescue directive!
    created_keepalive, _ = _run_case(brief_mseq=1, after_fseq=4, after_mseq=1)
    assert len(created_keepalive) == 1

    # Case B: Milestone actually advanced (milestone_seq 1 -> 2) -> stale REDIRECT dropped!
    created_advanced, out_adv = _run_case(brief_mseq=1, after_fseq=2, after_mseq=2)
    assert created_advanced == []
    assert out_adv["ticket"]["status"] == "resolved"


def test_mcp_and_route_schemas_accept_frontier_parameters() -> None:
    hb = HeartbeatTaskBody(
        task_id=uuid4(),
        progress_note="opt50b ok",
        frontier={"opt_tag": "opt50b", "momentum": "advancing"},
    )
    assert hb.frontier == {"opt_tag": "opt50b", "momentum": "advancing"}

    sf = SyncFrontierBody(
        opt_tag="opt50b",
        active_direction="COLD=1",
        file_overrides={"op_kernel/k.cpp": "int main() {}\n"},
    )
    assert sf.opt_tag == "opt50b"
    assert callable(wf_heartbeat)
    assert callable(wf_sync_frontier)
