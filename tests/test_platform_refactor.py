"""Comprehensive unit and PostgreSQL 17 RLS integration tests for Ascend Apex Platform (Phases 1-4)."""

from __future__ import annotations

import base64
import json
import os
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from material_fixtures import enroll, simulated_judge
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.admin import create_private_space, issue_token
from app.api.platform_routes import router as platform_router
from app.auth import SCOPES, SESSION_COOKIE_NAME, Principal, get_principal
from app.db import get_session
from app.main import app
from app.mcp_remote import mcp_server
from app.platform import compute as compute_svc
from app.platform import probes, skill_engine
from app.platform.correlation import (
    assess_correlation,
    build_calibration_task,
    detect_counterexample,
    kendall_tau,
    spearman_rho,
)
from app.platform.models import (
    ActivityEvent,
    EvalJob,
    ExperimentRun,
    JudgeSubmission,
    JudgeSubmitter,
    NpuNode,
    OpState,
    ProbeFact,
    ProbeRecord,
    SkillRelease,
)
from app.platform.ranking import (
    compute_bucket_priority,
    compute_op_roi,
    determine_route_track,
    should_seal_large_bucket,
    trim_outlier_tbest,
)
from app.platform.snapshots import (
    SnapshotStore,
    make_tarball_from_files,
    validate_unified_diff,
)
from clients import apex_edge

REPO_ROOT = Path(__file__).resolve().parents[1]

SAMPLE_DIFF = (
    "--- a/op_kernel/demo.cpp\n"
    "+++ b/op_kernel/demo.cpp\n"
    "@@ -1,3 +1,3 @@\n"
    "-int tile = 64;\n"
    "+int tile = 128;\n"
)


# ---------------------------------------------------------------------------
# Pure Unit Tests (no PostgreSQL required; always run)
# ---------------------------------------------------------------------------


def test_correlation_spearman_kendall_and_calibration_trigger() -> None:
    # Exact monotonic Spearman rho & Kendall tau-b
    assert spearman_rho(
        [1.0, 2.0, 3.0, 4.0], [10.0, 20.0, 30.0, 40.0]
    ) == pytest.approx(1.0)
    assert spearman_rho(
        [1.0, 2.0, 3.0, 4.0], [40.0, 30.0, 20.0, 10.0]
    ) == pytest.approx(-1.0)
    assert kendall_tau([1.0, 2.0, 3.0, 4.0], [10.0, 20.0, 30.0, 40.0]) == pytest.approx(
        1.0
    )
    assert kendall_tau([1.0, 2.0, 3.0, 4.0], [40.0, 30.0, 20.0, 10.0]) == pytest.approx(
        -1.0
    )

    # Tie handling in Spearman & Kendall tau-b
    tied_rho = spearman_rho([1.0, 2.0, 2.0, 4.0], [10.0, 20.0, 25.0, 40.0])
    tied_tau = kendall_tau([1.0, 2.0, 2.0, 4.0], [10.0, 20.0, 25.0, 40.0])
    assert tied_rho is not None and 0.90 < tied_rho < 1.0
    assert tied_tau is not None and 0.85 < tied_tau < 1.0

    # Fewer than 3 points or zero variance returns None
    assert spearman_rho([1.0, 2.0], [3.0, 4.0]) is None
    assert kendall_tau([1.0, 2.0], [3.0, 4.0]) is None
    assert spearman_rho([2.0, 2.0, 2.0], [1.0, 2.0, 3.0]) is None
    assert kendall_tau([2.0, 2.0, 2.0], [1.0, 2.0, 3.0]) is None

    # HEALTHY when rho >= 0.50 and no counterexample streak
    healthy = assess_correlation(
        [(1.02, 60.0), (1.08, 64.0), (1.15, 68.0), (1.22, 72.0)],
        [False, False, False, False],
    )
    assert healthy.status == "HEALTHY"
    assert healthy.needs_calibration is False
    assert healthy.rho is not None and healthy.rho >= 0.50

    # CALIBRATE_BENCH triggered on low rho (< 0.30)
    low_rho = assess_correlation(
        [(1.05, 72.0), (1.10, 68.0), (1.20, 62.0), (1.30, 58.0)],
        [False, False, False, False],
    )
    assert low_rho.status == "CALIBRATE_BENCH"
    assert low_rho.needs_calibration is True
    assert low_rho.rho is not None and low_rho.rho < 0.30

    # detect_counterexample verifies local gain vs online hv/est_hid regression
    assert detect_counterexample(1.15, 0.90, 0.85, 70.0, 70.0) is True
    assert detect_counterexample(1.15, 0.90, 0.90, 70.0, 69.2) is True
    assert detect_counterexample(1.005, 0.90, 0.80, 70.0, 65.0) is False
    assert detect_counterexample(1.15, 0.90, 0.91, 70.0, 70.5) is False

    # CALIBRATE_BENCH triggered on 2 consecutive counterexamples even if rho >= 0.50
    ce_trigger = assess_correlation(
        [(1.01, 60.0), (1.05, 63.0), (1.12, 67.0), (1.20, 71.0)],
        [False, True, True],
    )
    assert ce_trigger.status == "CALIBRATE_BENCH"
    assert ce_trigger.needs_calibration is True
    assert ce_trigger.consecutive_counterexamples == 2

    # build_calibration_task produces deterministic checklist & completion contract
    task = build_calibration_task(
        "03-ctclossv2",
        [{"run_id": "r1", "local_proxy": 1.15, "hv": 0.82}],
        rho=0.18,
        tau=0.10,
    )
    assert task["task_type"] == "CALIBRATE_BENCH"
    assert task["op_slug"] == "03-ctclossv2"
    assert task["completion_tool"] == "wf_report_calibration"
    assert task["target_rho"] == pytest.approx(0.50)
    checklist_ids = {item["id"] for item in task["inspection_checklist"]}
    assert checklist_ids == {
        "cold_l2_host_table",
        "hot_kernel_text_l1i",
        "set_data_size_h2d",
        "missing_boundary_shapes",
    }


def test_ranking_outlier_trim_route_track_and_large_shape_sealing() -> None:
    # Outlier trimming strips extreme high-end outlier while preserving clean leader
    raw_leader, clean_leader, outliers = trim_outlier_tbest(
        [60.0, 61.2, 61.8, 62.5, 63.0, 99.8]
    )
    assert raw_leader == pytest.approx(99.8)
    assert clean_leader == pytest.approx(63.0)
    assert outliers == [pytest.approx(99.8)]

    raw_normal, clean_normal, no_outliers = trim_outlier_tbest(
        [60.0, 61.5, 62.0, 63.2, 64.0]
    )
    assert raw_normal == pytest.approx(64.0)
    assert clean_normal == pytest.approx(64.0)
    assert no_outliers == []

    # All 4 deterministic route tracks
    assert (
        determine_route_track(
            online_rank=75,
            min_w_bi_ratio=0.80,
            median_w_bi_ratio=0.85,
            vis_mean=70.0,
            est_hid=69.0,
        )
        == "BASIC_ARCH"
    )
    assert (
        determine_route_track(
            online_rank=30,
            min_w_bi_ratio=0.60,
            median_w_bi_ratio=0.70,
            vis_mean=70.0,
            est_hid=69.0,
        )
        == "BASIC_ARCH"
    )
    assert (
        determine_route_track(
            online_rank=35,
            min_w_bi_ratio=0.78,
            median_w_bi_ratio=0.82,
            vis_mean=72.0,
            est_hid=70.0,
        )
        == "PARADIGM_SWAP"
    )
    assert (
        determine_route_track(
            online_rank=12,
            min_w_bi_ratio=0.85,
            median_w_bi_ratio=0.90,
            vis_mean=78.0,
            est_hid=74.0,
        )
        == "FRAMEWORK_OPT"
    )
    assert (
        determine_route_track(
            online_rank=8,
            min_w_bi_ratio=0.93,
            median_w_bi_ratio=0.96,
            vis_mean=86.0,
            est_hid=74.0,
        )
        == "BLIND_SPOT"
    )

    # Large shape sealing at >= 0.95x
    assert should_seal_large_bucket("LARGE", 0.95) is True
    assert should_seal_large_bucket("large", 0.98) is True
    assert should_seal_large_bucket("LARGE", 0.949) is False
    assert should_seal_large_bucket("TINY", 0.99) is False
    assert should_seal_large_bucket("MED", 0.99) is False

    # Bucket priority tilts 70-80%+ of budget toward TINY + MED vs LARGE
    p_tiny = compute_bucket_priority("TINY", 0.50, "L1")
    p_med = compute_bucket_priority("MED", 0.50, "L1")
    p_large = compute_bucket_priority("LARGE", 0.50, "L1")
    assert p_tiny > p_med > p_large > 0.0
    tiny_med_share = (p_tiny + p_med) / (p_tiny + p_med + p_large)
    assert tiny_med_share >= 0.75
    assert compute_bucket_priority("LARGE", 0.96, "SUFFICIENT") == 0.0

    # Op ROI weights difficulty and rewards Top-1 strike distance
    roi_w1 = compute_op_roi(
        main_best_score=50.0,
        leader_score_clean=70.0,
        target_cutoff=65.0,
        difficulty_weight=1,
        online_rank=20,
    )
    roi_w3 = compute_op_roi(
        main_best_score=50.0,
        leader_score_clean=70.0,
        target_cutoff=65.0,
        difficulty_weight=3,
        online_rank=20,
    )
    assert roi_w3 == pytest.approx(roi_w1 * 3.0)

    roi_close_top1 = compute_op_roi(
        main_best_score=65.0,
        leader_score_clean=70.0,
        target_cutoff=60.0,
        difficulty_weight=2,
        online_rank=3,
    )
    roi_already_first = compute_op_roi(
        main_best_score=65.0,
        leader_score_clean=70.0,
        target_cutoff=60.0,
        difficulty_weight=2,
        online_rank=1,
    )
    assert roi_close_top1 > roi_already_first


def test_snapshot_store_immutability_sha256_and_traversal_guard(
    tmp_path: Path,
) -> None:
    # Deterministic tarball creation + archive traversal rejection
    tar_a = make_tarball_from_files({"b.txt": b"two", "a/c.txt": b"one"})
    tar_b = make_tarball_from_files({"a/c.txt": b"one", "b.txt": b"two"})
    assert tar_a == tar_b

    with pytest.raises(ValueError, match="traversal"):
        make_tarball_from_files({"../escape.txt": b"bad"})
    with pytest.raises(ValueError, match="Absolute"):
        make_tarball_from_files({"/etc/passwd": b"bad"})

    store = SnapshotStore(tmp_path / "snapshots")
    rel_path, sha_hex = store.save_snapshot(
        "space-alpha", "01-concatd", 1, tarball_bytes=tar_a
    )
    assert store.read_snapshot(rel_path, expected_sha256=sha_hex) == tar_a

    # Identical content is idempotent; mutating same rev raises FileExistsError
    assert store.save_snapshot("space-alpha", "01-concatd", 1, tarball_bytes=tar_a) == (
        rel_path,
        sha_hex,
    )
    different_tar = make_tarball_from_files({"a/c.txt": b"changed"})
    with pytest.raises(FileExistsError):
        store.save_snapshot("space-alpha", "01-concatd", 1, tarball_bytes=different_tar)

    # SHA-256 mismatch rejected
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        store.read_snapshot(rel_path, expected_sha256="0" * 64)

    # Path traversal guards on save and read
    with pytest.raises(ValueError):
        store.save_snapshot("../escape", "01-concatd", 1, tarball_bytes=tar_a)
    with pytest.raises(ValueError):
        store.save_snapshot("space-alpha", "../escape", 1, tarball_bytes=tar_a)
    with pytest.raises(ValueError):
        store.read_snapshot("../etc/passwd")
    with pytest.raises(ValueError):
        store.read_snapshot("/etc/passwd")
    with pytest.raises(ValueError):
        store.read_snapshot(r"space-alpha\01-concatd\rev_1.tar.gz")

    # Unified diff validation
    ok, msg = validate_unified_diff(SAMPLE_DIFF)
    assert ok is True and msg == "ok"
    assert validate_unified_diff("")[0] is False
    assert validate_unified_diff("just plain text without headers")[0] is False
    assert validate_unified_diff(SAMPLE_DIFF + "\x00")[0] is False
    oversized = SAMPLE_DIFF + ("+x" * (2 * 1024 * 1024))
    assert validate_unified_diff(oversized)[0] is False


def test_thin_skill_size_and_csp_security_audit(tmp_path: Path) -> None:
    # Thin SKILL.md <= 75 lines
    skill_path = REPO_ROOT / "skills" / "ascend-apex-thin" / "SKILL.md"
    assert skill_path.is_file()
    skill_text = skill_path.read_text(encoding="utf-8")
    assert len(skill_text.splitlines()) <= 75
    assert "wf_get_op_overview" in skill_text
    assert "wf_claim_task" in skill_text
    assert "CALIBRATE_BENCH" in skill_text

    # Strict CSP + zero jargon audit across login.html, join.html, index.html
    for filename in ("login.html", "join.html", "index.html"):
        html_path = REPO_ROOT / "app" / "web" / filename
        assert html_path.is_file(), f"Missing web template: {html_path}"
        html = html_path.read_text(encoding="utf-8")
        assert not re.search(r"<script(?![^>]*\bsrc=)", html, re.IGNORECASE), (
            f"Inline <script> forbidden in {filename}"
        )
        assert not re.search(r"<style\b", html, re.IGNORECASE), (
            f"Inline <style> forbidden in {filename}"
        )
        assert not re.search(r"\bstyle\s*=", html, re.IGNORECASE), (
            f"Inline style= attribute forbidden in {filename}"
        )
        assert not re.search(r"https?://", html, re.IGNORECASE), (
            f"External CDN/HTTP URL forbidden in {filename}"
        )
        assert not re.search(r"\b(Space|Scope|Release|Epoch)\b", html, re.IGNORECASE), (
            f"Forbidden raw jargon found in {filename}"
        )

    # apex_edge.read_session_metadata NEVER leaks cannjudge_auth cookie values
    secret_cookie = "eyJhbGciOiJIUzI1NiJ9.SUPER_SECRET_CANNJUDGE_COOKIE_VALUE"
    session_file = tmp_path / "session.json"
    session_file.write_text(
        json.dumps(
            {
                "cannjudge_auth": secret_cookie,
                "cookie": f"cannjudge_auth={secret_cookie}",
                "cookies": [
                    {
                        "name": "cannjudge_auth",
                        "value": secret_cookie,
                        "expires_at": "2027-06-01T12:00:00+00:00",
                    }
                ],
                "user_id": "6ae7e6c81dac5d235b2c0fb9",
            }
        ),
        encoding="utf-8",
    )
    meta = apex_edge.read_session_metadata(session_file)
    serialized = json.dumps(meta)
    assert meta["exists"] is True
    assert meta["cookie_expires_at"] == "2027-06-01T12:00:00+00:00"
    assert meta["user_id_masked"] == "****0fb9"
    assert secret_cookie not in serialized
    assert "cannjudge_auth" not in serialized
    assert "6ae7e6c81dac5d235b2c0fb9" not in serialized

    # _strip_secret_fields drops cookie keys and blocks raw cookie strings
    cleaned = apex_edge._strip_secret_fields(
        {
            "label": "probe-1",
            "cookie_expires_at": "2027-06-01T12:00:00+00:00",
            "cannjudge_auth": secret_cookie,
            "cookie": "foo=bar",
        }
    )
    assert cleaned == {
        "label": "probe-1",
        "cookie_expires_at": "2027-06-01T12:00:00+00:00",
    }
    with pytest.raises(apex_edge.EdgeError, match="SECRET_LEAK_BLOCKED"):
        apex_edge._strip_secret_fields({"note": f"cannjudge_auth={secret_cookie}"})


def test_judge_zero_cookie_schema_rejection() -> None:
    """FastAPI must reject with 422 any payload containing cannjudge_auth or cookie."""
    mini_app = FastAPI()
    mini_app.include_router(platform_router)

    fake_principal = Principal(
        agent_id=uuid4(),
        space_id=uuid4(),
        team_id=uuid4(),
        scopes=SCOPES,
        user_id=uuid4(),
        username="auditor",
        display_name="Auditor",
    )

    def _dummy_session():
        yield None

    mini_app.dependency_overrides[get_session] = _dummy_session
    mini_app.dependency_overrides[get_principal] = lambda: fake_principal

    client = TestClient(mini_app)
    dummy_id = str(uuid4())
    cases = [
        (
            "/api/v1/judge/submitters/register",
            {"kind": "probe", "label": "p1", "cannjudge_auth": "secret-val"},
        ),
        (
            "/api/v1/judge/submitters/register",
            {"kind": "main", "label": "m1", "cookie": "cannjudge_auth=abc"},
        ),
        (
            f"/api/v1/judge/submitters/{dummy_id}/heartbeat",
            {"daily_used": 1, "cannjudge_auth": "secret-val"},
        ),
        (
            f"/api/v1/judge/submitters/{dummy_id}/heartbeat",
            {"daily_used": 1, "cookie": "secret=1"},
        ),
        (
            f"/api/v1/judge/submissions/{dummy_id}/report",
            {"status": "Pass", "score": 70.0, "cannjudge_auth": "secret-val"},
        ),
        (
            f"/api/v1/judge/submissions/{dummy_id}/report",
            {"status": "Pass", "score": 70.0, "cookie": "secret=1"},
        ),
        (
            "/api/v1/judge/report-local",
            {
                "run_id": dummy_id,
                "kind": "probe",
                "submission_id": "sub-1",
                "status": "Pass",
                "cannjudge_auth": "secret-val",
            },
        ),
        (
            "/api/v1/judge/report-local",
            {
                "run_id": dummy_id,
                "kind": "probe",
                "submission_id": "sub-1",
                "status": "Pass",
                "cookie": "secret=1",
            },
        ),
    ]
    for path, payload in cases:
        resp = client.post(path, json=payload)
        assert resp.status_code == 422, (
            f"{path} accepted forbidden payload: {resp.text}"
        )


# ---------------------------------------------------------------------------
# Full PostgreSQL 17 + RLS + FastAPI + Remote MCP Integration Tests
# ---------------------------------------------------------------------------


@pytest.fixture
def platform_hub(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    admin_url = os.getenv("APEX_TEST_DB_URL")
    api_url = os.getenv("APEX_TEST_API_DB_URL")
    if not admin_url or not api_url:
        pytest.skip(
            "Configure APEX_TEST_DB_URL and APEX_TEST_API_DB_URL for PostgreSQL 17 RLS tests"
        )
    monkeypatch.setenv("APEX_DATABASE_URL", api_url)
    monkeypatch.setenv("APEX_SNAPSHOT_DIR", str(tmp_path / "snapshots"))
    monkeypatch.setenv("APEX_MATERIAL_POLICY_FILE", str(tmp_path / "policy.json"))

    administrator = create_engine(admin_url)
    identities: list[tuple[UUID, UUID, dict[str, str], str]] = []
    with Session(administrator) as database, database.begin():
        for label in ("team-a", "team-b"):
            slug = f"{label}-{uuid4().hex[:8]}"
            space_id, team_id = create_private_space(
                database, f"space-{slug}", f"team-{slug}"
            )
            agent_id, token = issue_token(
                database, space_id, team_id, list(SCOPES), label=f"captain-{label}"
            )
            enroll(space_id, agent_id)
            identities.append(
                (space_id, team_id, {"Authorization": f"Bearer {token}"}, token)
            )

    # StreamableHTTPSessionManager.run() guards against re-entry in the same process.
    if getattr(mcp_server, "_session_manager", None) is not None:
        mcp_server.session_manager._has_started = False  # type: ignore[attr-defined]

    with TestClient(app) as client:
        yield client, administrator, identities
    administrator.dispose()


def _reset_submitter_cooldown(administrator, submitter_id: str) -> None:
    """Backdate submitter last_submit_at so tests don't sleep 180 seconds."""
    with Session(administrator) as db, db.begin():
        sub = db.get(JudgeSubmitter, UUID(submitter_id))
        assert sub is not None
        sub.last_submit_at = datetime.now(UTC) - timedelta(seconds=300)
        sub.status = "online"


def _parse_mcp_rpc_response(response) -> dict[str, Any]:
    """Decode Streamable HTTP MCP JSON or SSE JSON-RPC 2.0 response."""
    assert response.status_code == 200, (
        f"MCP HTTP {response.status_code}: {response.text}"
    )
    ct = response.headers.get("content-type", "").lower()
    if "text/event-stream" in ct:
        for line in response.text.splitlines():
            stripped = line.strip()
            if stripped.startswith("data:"):
                raw = stripped[len("data:") :].strip()
                if raw and raw != "[DONE]":
                    parsed = json.loads(raw)
                    if isinstance(parsed, dict) and (
                        "result" in parsed or "error" in parsed
                    ):
                        return parsed
        raise AssertionError(f"No JSON-RPC payload in SSE stream: {response.text!r}")
    return response.json()


def _extract_mcp_tool_payload(rpc_body: dict[str, Any]) -> Any:
    assert "error" not in rpc_body, f"Unexpected MCP JSON-RPC error: {rpc_body}"
    result = rpc_body["result"]
    assert not result.get("isError"), f"MCP tool returned isError: {result}"
    if result.get("structuredContent") is not None:
        return result["structuredContent"]
    texts = [
        item["text"] for item in result.get("content", []) if item.get("type") == "text"
    ]
    joined = "\n".join(texts)
    return json.loads(joined)


def test_phase1_invite_join_quick_token_and_rls_isolation(platform_hub) -> None:
    client, administrator, identities = platform_hub
    space_a, _, headers_a, _ = identities[0]
    space_b, _, headers_b, _ = identities[1]

    # 1. Maintainer in Team A creates invite
    create_resp = client.post(
        "/api/v1/invites",
        headers=headers_a,
        json={"role": "contributor", "max_uses": 5, "expires_hours": 48},
    )
    assert create_resp.status_code == 201, create_resp.text
    invite = create_resp.json()
    code = invite["code"]
    assert code.startswith("inv_")
    assert invite["invite_url"].endswith(f"/join/{code}")

    # 2. Public preview (no auth required) shows team & role
    preview_resp = client.get(f"/api/v1/invites/{code}/preview")
    assert preview_resp.status_code == 200, preview_resp.text
    preview = preview_resp.json()
    assert preview["valid"] is True
    assert preview["role"] == "contributor"
    assert preview["remaining_uses"] == 5
    assert preview["team_slug"].startswith("team-team-a-")

    # 3. New member redeems invite -> gets apex_session cookie -> /auth/me -> quick-token
    member_username = f"alice_{uuid4().hex[:6]}"
    join_resp = client.post(
        f"/api/v1/invites/{code}/join",
        json={
            "username": member_username,
            "display_name": "Alice NPU",
            "password": "StrongPassword123!",
        },
    )
    assert join_resp.status_code == 201, join_resp.text
    session_cookie = join_resp.cookies.get(SESSION_COOKIE_NAME)
    assert session_cookie and session_cookie.startswith("aps_")

    # Verify /auth/me and zero-scope quick-token via the browser session cookie
    me_resp = client.get("/api/v1/auth/me")
    assert me_resp.status_code == 200, me_resp.text
    me_data = me_resp.json()
    assert me_data["user"]["username"] == member_username
    assert me_data["active_workspace"]["role"] == "contributor"

    enroll(identities[0][0], me_data["user"]["user_id"])
    qt_resp = client.post(
        "/api/v1/onboarding/quick-token",
        headers={"X-Apex-Requested-With": "web"},
        json={"label": "alice-agent", "days": 14},
    )
    assert qt_resp.status_code == 201, qt_resp.text
    qt_data = qt_resp.json()
    assert qt_data["token"].startswith("apx_")
    alice_headers = {"Authorization": f"Bearer {qt_data['token']}"}
    client.cookies.clear()

    # 4. Existing username cannot be hijacked (409 USERNAME_TAKEN)
    hijack_resp = client.post(
        f"/api/v1/invites/{code}/join",
        json={
            "username": member_username,
            "display_name": "Impostor",
            "password": "AnotherPassword999!",
        },
    )
    assert hijack_resp.status_code == 409
    assert hijack_resp.json()["code"] == "USERNAME_TAKEN"

    # 5. Populate Team A resources (ops, lease, run, node, submitter, skill release)
    unbound = client.get("/api/v1/workflow/overview", headers=alice_headers)
    assert unbound.status_code == 403 and unbound.json()["code"] == "UNBOUND_OR_EXPIRED"
    enroll(identities[0][0], qt_data["id"])
    ov_a = client.get("/api/v1/workflow/overview", headers=alice_headers)
    assert ov_a.status_code == 200
    assert len(ov_a.json()["ops"]) == 10

    claim_a = client.post(
        "/api/v1/workflow/claim",
        headers=alice_headers,
        json={"op_slug": "01-concatd", "agent_id": "alice-agent-1"},
    )
    assert claim_a.status_code == 200
    task_a_id = claim_a.json()["task_id"]

    cand_a = client.post(
        "/api/v1/workflow/candidates",
        headers=alice_headers,
        json={
            "task_id": task_a_id,
            "base_rev": 0,
            "diff_patch": SAMPLE_DIFF,
            "hypothesis": "Team A private candidate",
            "strategy_tag": "team_a_only",
        },
    )
    assert cand_a.status_code == 201
    run_a_id = cand_a.json()["run_id"]

    node_a = client.post(
        "/api/v1/compute/nodes/register",
        headers=alice_headers,
        json={"name": "team-a-npu-0", "mode": "local", "device_id": 0},
    )
    assert node_a.status_code == 201

    sub_a = client.post(
        "/api/v1/judge/submitters/register",
        headers=alice_headers,
        json={"kind": "probe", "label": "team-a-probe-1"},
    )
    assert sub_a.status_code == 201

    with Session(administrator) as db, db.begin():
        skill_engine.admit_candidate_rule(
            db,
            space_a,
            rule_id=f"rls_rule_{uuid4().hex[:8]}",
            source_kind="cross_op_win",
            scope_json={"operator": "01-concatd", "cann": "9.1.0"},
            action="DO",
            trigger_text="Team A private trigger",
            rule_text="Team A private optimization rule",
            evidence_ids=[run_a_id],
        )
        skill_engine.evolve_skills(db, space_a)

    # 6. Strict RLS isolation: Team B cannot see ANY of Team A's data
    invites_b = client.get("/api/v1/invites", headers=headers_b)
    assert invites_b.status_code == 200
    assert invites_b.json()["items"] == []

    # Team B trying to revoke Team A's invite gets 404
    assert (
        client.delete(f"/api/v1/invites/{invite['id']}", headers=headers_b).status_code
        == 404
    )

    # Team B cannot read Team A's run
    assert (
        client.get(f"/api/v1/workflow/runs/{run_a_id}", headers=headers_b).status_code
        == 404
    )
    assert client.get("/api/v1/compute/runs", headers=headers_b).json()["items"] == []

    # Team B sees zero nodes, zero submitters, zero skill releases from Team A
    assert client.get("/api/v1/compute/nodes", headers=headers_b).json()["items"] == []
    judge_b = client.get("/api/v1/judge/status", headers=headers_b).json()
    assert judge_b["submitters"] == []
    assert judge_b["submissions"] == []

    skills_b = client.get("/api/v1/skills/status", headers=headers_b).json()
    assert skills_b["releases"] == []
    assert skills_b["rules"] == []

    # Team B overview seeds its own ops with zero leases from Team A
    ov_b = client.get("/api/v1/workflow/overview", headers=headers_b).json()
    assert len(ov_b["ops"]) == 10
    assert all(op["active_leases"] == [] for op in ov_b["ops"])


def test_phase2_concurrent_bucket_lease_no_collision_and_cas_needs_rebase(
    platform_hub,
) -> None:
    client, _, identities = platform_hub
    _, _, headers_a, _ = identities[0]

    # 1. Overview seeds 10 ops and exposes both summary and kpi
    ov_resp = client.get("/api/v1/workflow/overview", headers=headers_a)
    assert ov_resp.status_code == 200, ov_resp.text
    ov = ov_resp.json()
    assert "summary" in ov and "kpi" in ov
    assert len(ov["ops"]) == 10

    # 2. Agent A and Agent B claim on 01-concatd -> different buckets, zero collision
    claim_a = client.post(
        "/api/v1/workflow/claim",
        headers=headers_a,
        json={"op_slug": "01-concatd", "agent_id": "agent-a"},
    ).json()
    claim_b = client.post(
        "/api/v1/workflow/claim",
        headers=headers_a,
        json={"op_slug": "01-concatd", "agent_id": "agent-b"},
    ).json()
    assert claim_a["status"] == "CLAIMED"
    assert claim_b["status"] == "CLAIMED"
    assert claim_a["bucket_key"] == "tiny_le16k"
    assert claim_b["bucket_key"] == "med_16k_512k"
    assert claim_a["bucket_id"] != claim_b["bucket_id"]

    # 3. Agent B explicitly requesting Agent A's bucket gets BUCKET_LEASED with holder & TTL
    collision = client.post(
        "/api/v1/workflow/claim",
        headers=headers_a,
        json={
            "op_slug": "01-concatd",
            "prefer_bucket": "tiny_le16k",
            "agent_id": "agent-b",
        },
    ).json()
    assert collision["status"] == "BUCKET_LEASED"
    assert collision["holder_agent_id"] == "agent-a"
    assert collision["holder_name"]
    assert collision["remaining_seconds"] > 0

    # 4. Sync board with injected outlier tbest
    sync_resp = client.post(
        "/api/v1/workflow/ops/01-concatd/sync-board",
        headers=headers_a,
        json={
            "board_data": {
                "team_rank": 14,
                "ops": {
                    "01-concatd": {
                        "online_rank": 25,
                        "target_cutoff": 65.0,
                        "scores": [58.0, 60.0, 61.5, 62.0, 63.0, 99.5],
                    }
                },
            }
        },
    )
    assert sync_resp.status_code == 200, sync_resp.text
    overview = client.get("/api/v1/workflow/overview", headers=headers_a).json()
    assert overview["summary"]["rank_history"][-1]["rank"] == 14
    synced = sync_resp.json()["synced_ops"][0]
    assert synced["leader_score"] == pytest.approx(99.5)
    assert synced["leader_score_clean"] == pytest.approx(63.0)
    assert synced["outliers_trimmed"] == [pytest.approx(99.5)]

    # 5. Advance base_rev via baseline snapshot -> CAS rejects stale base_rev=0 with needs_rebase
    baseline_tar = make_tarball_from_files({"op_kernel/concat.cpp": b"// rev 1\n"})
    snap_resp = client.post(
        "/api/v1/workflow/ops/01-concatd/snapshots",
        headers=headers_a,
        json={
            "tarball_b64": base64.b64encode(baseline_tar).decode("ascii"),
            "summary": "Golden rev 1 baseline",
            "mark_golden": True,
        },
    )
    assert snap_resp.status_code == 201, snap_resp.text
    snap_info = snap_resp.json()
    assert snap_info["base_rev"] == 1
    golden_id_before = snap_info["snapshot_id"]

    stale_submit = client.post(
        "/api/v1/workflow/candidates",
        headers=headers_a,
        json={
            "task_id": claim_b["task_id"],
            "base_rev": 0,
            "diff_patch": SAMPLE_DIFF,
            "hypothesis": "Stale candidate against rev 0",
            "strategy_tag": "stale_test",
        },
    )
    assert stale_submit.status_code == 201, stale_submit.text
    stale_body = stale_submit.json()
    assert stale_body["decision"] == "needs_rebase"
    assert stale_body["next_action"] == "needs_rebase"
    assert stale_body["expected_base_rev"] == 1

    # Golden snapshot untouched
    detail_after_cas = client.get(
        "/api/v1/workflow/ops/01-concatd", headers=headers_a
    ).json()
    assert detail_after_cas["state"]["base_rev"] == 1
    assert detail_after_cas["state"]["best_snapshot_id"] == golden_id_before

    # 6. Anti-loop unidirectional escalation (2 gate failures at L1 -> L2) + strategy blacklist 409
    node_id = client.post(
        "/api/v1/compute/nodes/register",
        headers=headers_a,
        json={"name": "phase2-npu-0", "mode": "local", "device_id": 0},
    ).json()["id"]

    # Failure #1 with strategy_tag="vec_unroll_v1"
    sub1 = client.post(
        "/api/v1/workflow/candidates",
        headers=headers_a,
        json={
            "task_id": claim_a["task_id"],
            "base_rev": 1,
            "diff_patch": SAMPLE_DIFF,
            "hypothesis": "Try vec unroll v1",
            "strategy_tag": "vec_unroll_v1",
        },
    )
    assert sub1.status_code == 201, sub1.text
    job1 = client.post(
        f"/api/v1/compute/nodes/{node_id}/poll-job", headers=headers_a
    ).json()["job"]
    assert job1 is not None
    rep1 = client.post(
        f"/api/v1/compute/jobs/{job1['job_id']}/report",
        headers=headers_a,
        json={
            "status": "failed",
            "step": "accuracy",
            "metrics": {
                "guard_passed": True,
                "accuracy_passed": False,
                "sanitizer_passed": True,
            },
        },
    ).json()
    assert rep1["decision"] == "gate_failed"

    # Re-submitting same blacklisted strategy at L1 returns 409 STRATEGY_BLACKLISTED
    dup = client.post(
        "/api/v1/workflow/candidates",
        headers=headers_a,
        json={
            "task_id": claim_a["task_id"],
            "base_rev": 1,
            "diff_patch": SAMPLE_DIFF,
            "hypothesis": "Retry blacklisted strategy",
            "strategy_tag": "vec_unroll_v1",
        },
    )
    assert dup.status_code == 409
    assert dup.json()["code"] == "STRATEGY_BLACKLISTED"

    # Failure #2 with a different tag at L1 -> escalates bucket to L2!
    sub2 = client.post(
        "/api/v1/workflow/candidates",
        headers=headers_a,
        json={
            "task_id": claim_a["task_id"],
            "base_rev": 1,
            "diff_patch": SAMPLE_DIFF,
            "hypothesis": "Try vec unroll v2",
            "strategy_tag": "vec_unroll_v2",
        },
    )
    assert sub2.status_code == 201, sub2.text
    job2 = client.post(
        f"/api/v1/compute/nodes/{node_id}/poll-job", headers=headers_a
    ).json()["job"]
    assert job2 is not None
    rep2 = client.post(
        f"/api/v1/compute/jobs/{job2['job_id']}/report",
        headers=headers_a,
        json={
            "status": "failed",
            "step": "sanitizer",
            "metrics": {
                "guard_passed": True,
                "accuracy_passed": True,
                "sanitizer_passed": False,
            },
        },
    ).json()
    assert rep2["decision"] == "gate_failed"
    assert rep2["next_action"] == "escalate_arch"

    detail_esc = client.get("/api/v1/workflow/ops/01-concatd", headers=headers_a).json()
    tiny_bucket = next(
        b for b in detail_esc["buckets"] if b["bucket_key"] == "tiny_le16k"
    )
    assert tiny_bucket["current_level"] == "L2"
    assert tiny_bucket["fail_streak"] == 0


def test_phase3_npu_pool_serial_dispatch_large_shape_sufficient_and_calibrate_bench(
    platform_hub,
    monkeypatch,
) -> None:
    simulated_judge(monkeypatch)
    client, administrator, identities = platform_hub
    space_a, _, headers_a, _ = identities[0]

    # Seed ops and opt this legacy probe-calibration test into legacy mode
    assert client.get("/api/v1/workflow/overview", headers=headers_a).status_code == 200
    assert (
        client.patch(
            "/api/v1/workflow/ops/03-ctclossv2/config",
            headers=headers_a,
            json={
                "bench_profile_patch": {
                    "probe_isolation": {
                        "mode": "legacy",
                        "allow_candidate_to_probe": True,
                    }
                }
            },
        ).status_code
        == 200
    )

    # 1. Register team_shared & personal_only NPU nodes
    shared_node = client.post(
        "/api/v1/compute/nodes/register",
        headers=headers_a,
        json={
            "name": "npu-shared-0",
            "mode": "local",
            "device_id": 0,
            "visibility": "team_shared",
            "soc_info": {"soc": "910B4", "aiv_cores": 40},
        },
    )
    assert shared_node.status_code == 201, shared_node.text
    shared_id = shared_node.json()["id"]

    personal_node = client.post(
        "/api/v1/compute/nodes/register",
        headers=headers_a,
        json={
            "name": "npu-personal-1",
            "mode": "ssh",
            "device_id": 1,
            "visibility": "personal_only",
        },
    )
    assert personal_node.status_code == 201, personal_node.text

    # 2. Claim LARGE bucket on 03-ctclossv2, submit candidate, verify strict per-card serialization
    large_claim = client.post(
        "/api/v1/workflow/claim",
        headers=headers_a,
        json={
            "op_slug": "03-ctclossv2",
            "prefer_bucket": "large_gt1m",
            "agent_id": "agent-large",
        },
    ).json()
    assert large_claim["status"] == "CLAIMED"

    cand_large = client.post(
        "/api/v1/workflow/candidates",
        headers=headers_a,
        json={
            "task_id": large_claim["task_id"],
            "base_rev": 0,
            "diff_patch": SAMPLE_DIFF,
            "hypothesis": "Vectorize large CTC path",
            "strategy_tag": "large_vec_opt",
        },
    ).json()

    # First poll gets the job; second concurrent poll on same busy card returns job: None
    first_poll = client.post(
        f"/api/v1/compute/nodes/{shared_id}/poll-job", headers=headers_a
    ).json()
    assert first_poll["job"] is not None
    assert first_poll["job"]["run_id"] == cand_large["run_id"]

    second_poll = client.post(
        f"/api/v1/compute/nodes/{shared_id}/poll-job", headers=headers_a
    ).json()
    assert second_poll["job"] is None

    # 3. Report eval with LARGE w_bi_ratio=0.96 -> large_gt1m auto-sealed as SUFFICIENT!
    rep_large = client.post(
        f"/api/v1/compute/jobs/{first_poll['job']['job_id']}/report",
        headers=headers_a,
        json={
            "status": "passed",
            "step": "done",
            "metrics": {
                "guard_passed": True,
                "accuracy_passed": True,
                "sanitizer_passed": True,
                "measurement_status": "measured",
                "baseline_latency_us": 100.5,
                "latency_us": 100.0,
                "local_proxy": 1.005,
                "w_bi_ratio": 0.96,
            },
        },
    )
    assert rep_large.status_code == 200, rep_large.text

    detail = client.get("/api/v1/workflow/ops/03-ctclossv2", headers=headers_a).json()
    large_bucket = next(b for b in detail["buckets"] if b["bucket_key"] == "large_gt1m")
    assert large_bucket["status"] == "SUFFICIENT"
    assert large_bucket["last_w_bi_ratio"] == pytest.approx(0.96)

    # 4. Offline node reaping requeues running EvalJob
    tiny_claim = client.post(
        "/api/v1/workflow/claim",
        headers=headers_a,
        json={
            "op_slug": "03-ctclossv2",
            "prefer_bucket": "tiny_le16k",
            "agent_id": "agent-tiny",
        },
    ).json()
    reap_cand = client.post(
        "/api/v1/workflow/candidates",
        headers=headers_a,
        json={
            "task_id": tiny_claim["task_id"],
            "base_rev": 0,
            "diff_patch": SAMPLE_DIFF,
            "hypothesis": "Candidate to test offline reap",
            "strategy_tag": "reap_test_1",
        },
    ).json()
    reap_job = client.post(
        f"/api/v1/compute/nodes/{shared_id}/poll-job", headers=headers_a
    ).json()["job"]
    assert reap_job is not None

    with Session(administrator) as db, db.begin():
        node_row = db.get(NpuNode, UUID(shared_id))
        assert node_row is not None
        node_row.last_heartbeat = datetime.now(UTC) - timedelta(seconds=180)
        reaped = compute_svc.reap_offline_nodes(db, space_a, timeout_seconds=90)
        assert reaped == 1
        db.refresh(node_row)
        job_row = db.get(EvalJob, UUID(reap_job["job_id"]))
        assert node_row.status == "offline"
        assert node_row.current_job_id is None
        assert job_row is not None and job_row.status == "queued"

    # Bring shared node back online via heartbeat and cancel/finish the test job
    assert (
        client.post(
            f"/api/v1/compute/nodes/{shared_id}/heartbeat",
            headers=headers_a,
            json={},
        ).status_code
        == 200
    )

    # 5. Two consecutive counterexample probe reports -> CALIBRATE_BENCH lock -> calibrate unlocks!
    # Record an existing authorized dispatch before reconciling its local result.
    with Session(administrator) as db, db.begin():
        sender = JudgeSubmitter(
            space_id=space_a, kind="main", label="simulated-previous"
        )
        db.add(sender)
        db.flush()
        run = db.get(ExperimentRun, UUID(reap_cand["run_id"]))
        row = JudgeSubmission(
            space_id=space_a,
            op_slug=run.op_slug,
            action="promote_main",
            target_kind="main",
            run_id=run.id,
            snapshot_id=run.snapshot_id,
            queue_status="queued",
        )
        db.add(row)
        db.flush()
        from app.platform import judge

        prev = judge.poll_judge_submission(db, space_a, sender.id)
        assert prev["submission_row_id"] == str(row.id)
    # First establish baseline main_best_hv=0.90 & est_hid=68.0 via report-local
    assert (
        client.post(
            "/api/v1/judge/report-local",
            headers=headers_a,
            json={
                "run_id": reap_cand["run_id"],
                "kind": "main",
                "submission_row_id": prev["submission_row_id"],
                "submission_id": "baseline-main-0",
                "status": "Pass",
                "score": 68.0,
                "hv": 0.90,
                "est_hid": 68.0,
            },
        ).status_code
        == 200
    )

    probe_sub = client.post(
        "/api/v1/judge/submitters/register",
        headers=headers_a,
        json={"kind": "probe", "label": "phase3-probe-0"},
    ).json()
    probe_id = probe_sub["id"]

    # Helper to run 1 candidate -> NPU pass with local_proxy=1.15 -> probe reports dropped hv=0.80
    # Use the already-requeued job for counterexample #1
    polled_ce1 = client.post(
        f"/api/v1/compute/nodes/{shared_id}/poll-job", headers=headers_a
    ).json()["job"]
    assert polled_ce1 is not None
    client.post(
        f"/api/v1/compute/jobs/{polled_ce1['job_id']}/report",
        headers=headers_a,
        json={
            "status": "passed",
            "node_id": polled_ce1["node_id"],
            "attempt_id": polled_ce1["attempt_id"],
            "dispatch_attempt": polled_ce1["dispatch_attempt"],
            "metrics": {
                "guard_passed": True,
                "accuracy_passed": True,
                "sanitizer_passed": True,
                "measurement_status": "measured",
                "local_proxy": 1.15,
                "baseline_latency_us": 100.0,
                "latency_us": 80.0,
            },
        },
    )
    pj1 = client.post(
        f"/api/v1/judge/submitters/{probe_id}/poll", headers=headers_a
    ).json()["job"]
    assert pj1 is not None
    rep_pj1 = client.post(
        f"/api/v1/judge/submissions/{pj1['submission_row_id']}/report",
        headers=headers_a,
        json={
            "submission_id": "ce-probe-1",
            "status": "Pass",
            "score": 66.0,
            "hv": 0.80,
            "est_hid": 65.0,
        },
    ).json()
    assert rep_pj1["bench_mode"] == "NORMAL"

    # Counterexample #2: read updated base_rev (advanced by baseline report-local main)
    # and submit a fresh candidate -> NPU pass local_proxy=1.18 -> probe hv=0.78
    cur_rev = client.get("/api/v1/workflow/ops/03-ctclossv2", headers=headers_a).json()[
        "state"
    ]["base_rev"]
    cand_ce2 = client.post(
        "/api/v1/workflow/candidates",
        headers=headers_a,
        json={
            "task_id": tiny_claim["task_id"],
            "base_rev": cur_rev,
            "diff_patch": SAMPLE_DIFF,
            "hypothesis": "Second overfit candidate",
            "strategy_tag": "overfit_local_2",
        },
    ).json()
    assert cand_ce2["decision"] == "queued_eval"
    polled_ce2 = client.post(
        f"/api/v1/compute/nodes/{shared_id}/poll-job", headers=headers_a
    ).json()["job"]
    assert polled_ce2 is not None
    client.post(
        f"/api/v1/compute/jobs/{polled_ce2['job_id']}/report",
        headers=headers_a,
        json={
            "status": "passed",
            "metrics": {
                "guard_passed": True,
                "accuracy_passed": True,
                "sanitizer_passed": True,
                "measurement_status": "measured",
                "local_proxy": 1.18,
                "baseline_latency_us": 100.0,
                "latency_us": 80.0,
            },
        },
    )

    # Verify 180s cooldown blocks immediate poll before resetting timestamp
    blocked_poll = client.post(
        f"/api/v1/judge/submitters/{probe_id}/poll", headers=headers_a
    ).json()
    assert blocked_poll["job"] is None

    _reset_submitter_cooldown(administrator, probe_id)
    pj2 = client.post(
        f"/api/v1/judge/submitters/{probe_id}/poll", headers=headers_a
    ).json()["job"]
    assert pj2 is not None
    rep_pj2 = client.post(
        f"/api/v1/judge/submissions/{pj2['submission_row_id']}/report",
        headers=headers_a,
        json={
            "submission_id": "ce-probe-2",
            "status": "Pass",
            "score": 65.0,
            "hv": 0.78,
            "est_hid": 64.0,
        },
    ).json()
    assert rep_pj2["bench_mode"] == "CALIBRATE_BENCH"
    assert rep_pj2["run_decision"] == "calibrate_bench"

    # claim_task now intercepts and returns CALIBRATE_BENCH task!
    cal_claim = client.post(
        "/api/v1/workflow/claim",
        headers=headers_a,
        json={"op_slug": "03-ctclossv2", "agent_id": "agent-cal"},
    ).json()
    assert cal_claim["status"] == "CALIBRATE_BENCH"
    assert cal_claim["task_kind"] == "CALIBRATE_BENCH"
    assert cal_claim["calibration_task"]["completion_tool"] == "wf_report_calibration"

    # Low verified_rho (< 0.50) rejected with 422
    bad_cal = client.post(
        "/api/v1/workflow/calibrate",
        headers=headers_a,
        json={
            "op_slug": "03-ctclossv2",
            "counterexample_spec": {"added_shapes": [[1, 16, 5]]},
            "verified_rho": 0.35,
        },
    )
    assert bad_cal.status_code == 422

    # Calibrating with verified_rho = 0.72 unlocks back to NORMAL!
    good_cal = client.post(
        "/api/v1/workflow/calibrate",
        headers=headers_a,
        json={
            "op_slug": "03-ctclossv2",
            "counterexample_spec": {
                "added_shapes": [[1, 16, 5], [10, 1, 5]],
                "cold_probe_enabled": True,
            },
            "verified_rho": 0.72,
            "verified_tau": 0.65,
        },
    )
    assert good_cal.status_code == 200, good_cal.text
    cal_res = good_cal.json()
    assert cal_res["bench_mode"] == "NORMAL"
    assert cal_res["corr_rho"] == pytest.approx(0.72)


def test_probe_review_is_scoped_read_only_and_opt_in(platform_hub, monkeypatch) -> None:
    client, admin, identities = platform_hub
    space_id, _, headers, token = identities[0]
    slug = "demo-synthetic"
    times = {f"case_{i}": 3.0 for i in range(1, 6)}
    with Session(admin) as db, db.begin():
        sub = JudgeSubmission(
            space_id=space_id,
            op_slug=slug,
            submission_id="example-123",
            queue_status="completed",
            status="Pass",
            action="probe",
            target_kind="probe",
            score=68,
            vis_times_json=times,
            best_times_json=dict.fromkeys(times, 2),
        )
        db.add(sub)
        db.flush()
        row = ProbeRecord(
            space_id=space_id,
            op_slug=slug,
            judge_submission_id=sub.id,
            submission_id=sub.submission_id,
            status="completed",
            score=68,
            vis_times_json=times,
            target_signature="example",
            raw_metrics_json={"_judge_sample": True},
        )
        db.add(row)
        db.flush()
        for i in range(2):
            db.add(
                ProbeFact(
                    space_id=space_id,
                    op_slug=slug,
                    probe_record_id=row.id,
                    fact_text=f"observation {i}",
                    target_signature="example",
                )
            )
    url = f"/api/v1/probes?op_slug={slug}"
    original = client.get(url, headers=headers).json()
    assert "review" not in original
    assert client.get(url + "&review=invalid", headers=headers).status_code == 422
    url += "&review=log1p5_5_of_50"
    payload = client.get(url, headers=headers).json()
    review = payload.pop("review")
    assert payload == original
    touches = []
    monkeypatch.setattr(
        "app.mcp_remote._best_effort_touch_leases",
        lambda *args, **kwargs: touches.append(kwargs["op_slug"]),
    )

    def query(**extra):
        response = client.post(
            "/api/mcp",
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/json, text/event-stream",
            },
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "wf_query_probes",
                    "arguments": {"op_slug": slug, **extra},
                },
            },
        )
        return _extract_mcp_tool_payload(_parse_mcp_rpc_response(response))

    assert query(review="log1p5_5_of_50")["review"] == review
    assert query(review="evidence")["review"]["linked_receipt_count"] == 1
    assert not touches
    assert "review" not in query()
    assert touches == [slug]
    assert review["linked_receipt_count"] == 1
    assert review["sources"][0]["scenario"]["hidden_mean"] == 70
    assert len(review["sources"][0]["records"][0]["fact_ids"]) == 2
    assert client.get(url, headers=identities[1][2]).json()["review"]["sources"] == []
    assert (
        client.get(url.replace(slug, "other"), headers=headers).json()["review"][
            "sources"
        ]
        == []
    )


def test_probe_reservation_matches_environment_before_limiting(
    platform_hub, monkeypatch
) -> None:
    client, administrator, identities = platform_hub
    space_id, _, headers, _ = identities[0]
    target = {
        "op_slug": "01-concatd",
        "target_signature": "shape=64",
        "environment": {"device": "910B", "shape": [64]},
    }
    response = client.post("/api/v1/probes/reserve", headers=headers, json=target)
    assert response.status_code == 200, response.text
    reservation_id = response.json()["probe"]["id"]
    with Session(administrator) as db, db.begin():
        db.add_all(
            [
                ProbeRecord(
                    space_id=space_id,
                    op_slug="01-concatd",
                    probe_kind="hidden_score",
                    target_signature="shape=64",
                    status="reserved",
                    raw_metrics_json={
                        "_scope_environment": probes.normalize_environment(
                            {"device": f"other-{index}", "shape": [64]}
                        )
                    },
                )
                for index in range(51)
            ]
        )

    reply = client.post("/api/v1/probes/reserve", headers=headers, json=target).json()
    assert reply["action"] == "IN_FLIGHT_WAIT"
    assert reply["in_flight_record"]["id"] == reservation_id

    completed = client.post(
        "/api/v1/probes/complete",
        headers=headers,
        json={**target, "score": 50.0, "conclusion": "合成样本回报"},
    ).json()
    assert completed["probe"]["id"] == reservation_id
    assert completed["facts"] == [] and completed["acceptance"] == "pending"
    with Session(administrator) as db, db.begin():
        old = db.get(ProbeRecord, UUID(reservation_id))
        assert old is not None
        old.is_noise_only = True

    reply = client.post("/api/v1/probes/reserve", headers=headers, json=target).json()
    assert reply["action"] == "PROCEED"
    assert reply["probe"]["id"] != reservation_id
    current_id = reply["probe"]["id"]

    with Session(administrator) as db, db.begin():
        db.query(ProbeRecord).filter(
            ProbeRecord.space_id == space_id, ProbeRecord.id != UUID(current_id)
        ).update({ProbeRecord.status: "completed"}, synchronize_session=False)
        active = db.get(ProbeRecord, UUID(current_id))
        assert active is not None
        # Keep database/connection latency out of the exact TTL boundary.
        boundary = datetime.now(UTC)
        active.created_at = boundary - timedelta(minutes=15)
        monkeypatch.setattr(probes, "_utcnow", lambda: boundary)

    with Session(administrator) as db:
        context = probes.get_op_probe_context(db, space_id, target["op_slug"])
        assert [item["id"] for item in context["in_flight_probes"]] == [current_id]
        assert not context["probe_facts"]
        monkeypatch.setattr(
            probes, "_utcnow", lambda: boundary + timedelta(microseconds=1)
        )
        assert not probes.get_op_probe_context(db, space_id, target["op_slug"])[
            "in_flight_probes"
        ]


def test_phase4_full_closed_loop_probe_auto_promote_rollback_and_skill_canary(
    platform_hub,
    monkeypatch,
) -> None:
    simulated_judge(monkeypatch)
    client, administrator, identities = platform_hub
    space_a, _, headers_a, _ = identities[0]

    # Seed ops and opt this legacy closed-loop test into legacy probe-to-promote mode
    assert client.get("/api/v1/workflow/overview", headers=headers_a).status_code == 200
    assert (
        client.patch(
            "/api/v1/workflow/ops/01-concatd/config",
            headers=headers_a,
            json={
                "bench_profile_patch": {
                    "probe_isolation": {
                        "mode": "legacy",
                        "allow_candidate_to_probe": True,
                    }
                }
            },
        ).status_code
        == 200
    )

    # 1. Register probe submitter (cookie expiring in 12h -> warning event!) & main submitter
    soon_expiry = (datetime.now(UTC) + timedelta(hours=12)).isoformat()
    safe_expiry = (datetime.now(UTC) + timedelta(days=5)).isoformat()

    probe_reg = client.post(
        "/api/v1/judge/submitters/register",
        headers=headers_a,
        json={
            "kind": "probe",
            "label": "probe-local-1",
            "cookie_expires_at": soon_expiry,
            "daily_used": 0,
            "daily_limit": 50,
        },
    )
    assert probe_reg.status_code == 201, probe_reg.text
    probe_data = probe_reg.json()
    assert probe_data["cookie_expiring_soon"] is True
    probe_id = probe_data["id"]

    with Session(administrator) as db:
        warn_events = list(
            db.scalars(
                select(ActivityEvent).where(
                    ActivityEvent.space_id == space_a,
                    ActivityEvent.kind == "judge.cookie_expiring",
                )
            )
        )
        assert len(warn_events) >= 1

    main_reg = client.post(
        "/api/v1/judge/submitters/register",
        headers=headers_a,
        json={
            "kind": "main",
            "label": "main-local-1",
            "cookie_expires_at": safe_expiry,
            "daily_used": 0,
            "daily_limit": 50,
        },
    )
    assert main_reg.status_code == 201, main_reg.text
    main_id = main_reg.json()["id"]

    node_id = client.post(
        "/api/v1/compute/nodes/register",
        headers=headers_a,
        json={"name": "phase4-npu-0", "mode": "local", "device_id": 0},
    ).json()["id"]

    # 2. Submit candidate on med_16k_512k -> NPU eval passes with borderline expected_gain=1.5 -> multi-run probe (>=2)!
    claim1 = client.post(
        "/api/v1/workflow/claim",
        headers=headers_a,
        json={
            "op_slug": "01-concatd",
            "prefer_bucket": "med_16k_512k",
            "agent_id": "agent-p4",
        },
    ).json()
    assert claim1["status"] == "CLAIMED"

    reservation = client.post(
        "/api/v1/probes/reserve",
        headers=headers_a,
        json={
            "op_slug": "01-concatd",
            "target_signature": "mte2-coalesced-med",
            "environment": {"device": "910B", "dtype": "float32", "shape": [128]},
        },
    ).json()["probe"]

    cand1 = client.post(
        "/api/v1/workflow/candidates",
        headers=headers_a,
        json={
            "task_id": claim1["task_id"],
            "base_rev": 0,
            "diff_patch": SAMPLE_DIFF,
            "hypothesis": "Coalesced MTE2 load for med shapes",
            "strategy_tag": "mte2_coalesce_v1",
            "probe_id": reservation["id"],
        },
    ).json()
    run1_id = cand1["run_id"]

    job1 = client.post(
        f"/api/v1/compute/nodes/{node_id}/poll-job", headers=headers_a
    ).json()["job"]
    assert job1 is not None
    eval1 = client.post(
        f"/api/v1/compute/jobs/{job1['job_id']}/report",
        headers=headers_a,
        json={
            "status": "passed",
            "metrics": {
                "guard_passed": True,
                "accuracy_passed": True,
                "sanitizer_passed": True,
                "measurement_status": "measured",
                "local_proxy": 1.25,
                "baseline_latency_us": 100.0,
                "latency_us": 80.0,
                "expected_gain": 1.5,
            },
        },
    ).json()
    assert eval1["decision"] == "queued_probe"

    # 3. Poll & report multi-run probe attempts (72.4, 72.8, hv=0.88, est_hid=71.5) -> auto-queues promote_main!
    probe_job_1 = client.post(
        f"/api/v1/judge/submitters/{probe_id}/poll", headers=headers_a
    ).json()["job"]
    assert probe_job_1 is not None
    assert probe_job_1["total_attempts"] >= 2
    assert probe_job_1["attempt_no"] == 1

    rep_p1 = client.post(
        f"/api/v1/judge/submissions/{probe_job_1['submission_row_id']}/report",
        headers=headers_a,
        json={
            "submission_id": "probe-1001",
            "status": "Pass",
            "score": 72.4,
            "hv": 0.88,
            "est_hid": 71.5,
        },
    ).json()
    assert rep_p1["attempts_done"] == 1
    with Session(administrator) as db:
        linked = db.get(ProbeRecord, UUID(reservation["id"]))
        assert linked is not None
        assert linked.status == "reserved"
        assert linked.score is None

    _reset_submitter_cooldown(administrator, probe_id)
    probe_job_2 = client.post(
        f"/api/v1/judge/submitters/{probe_id}/poll", headers=headers_a
    ).json()["job"]
    assert probe_job_2 is not None
    assert probe_job_2["attempt_no"] == 2

    rep_p2 = client.post(
        f"/api/v1/judge/submissions/{probe_job_2['submission_row_id']}/report",
        headers=headers_a,
        json={
            "submission_id": "probe-1002",
            "status": "Pass",
            "score": 72.8,
            "hv": 0.88,
            "est_hid": 71.5,
        },
    ).json()
    assert rep_p2["run_decision"] == "queued_main"
    with Session(administrator) as db:
        rows = list(
            db.scalars(
                select(ProbeRecord)
                .where(
                    ProbeRecord.space_id == space_a, ProbeRecord.run_id == UUID(run1_id)
                )
                .order_by(ProbeRecord.attempt_no)
            )
        )
        samples = [row for row in rows if row.judge_submission_id is not None]
        assert [row.attempt_no for row in samples] == [1, 2]
        assert [row.submission_id for row in samples] == ["probe-1001", "probe-1002"]
        assert [row.score for row in samples] == pytest.approx([72.4, 72.8])
        linked = db.get(ProbeRecord, UUID(reservation["id"]))
        assert linked is not None
        assert linked.status == "completed"
        assert linked.total_attempts == 2
        assert linked.score == pytest.approx(72.6)

    # 4. Main submitter polls & reports Pass 73.0 -> base_rev advances, golden snapshot updated, op.promoted emitted!
    main_job_1 = client.post(
        f"/api/v1/judge/submitters/{main_id}/poll", headers=headers_a
    ).json()["job"]
    assert main_job_1 is not None
    assert main_job_1["action"] == "promote_main"
    promoted_snap_id = main_job_1["snapshot_id"]

    main_rep_1 = client.post(
        f"/api/v1/judge/submissions/{main_job_1['submission_row_id']}/report",
        headers=headers_a,
        json={
            "submission_id": "main-2001",
            "status": "Pass",
            "score": 73.0,
            "hv": 0.89,
            "est_hid": 71.8,
        },
    ).json()
    assert main_rep_1["run_decision"] == "promoted"
    assert main_rep_1["base_rev"] == 1
    assert main_rep_1["main_best_score"] == pytest.approx(73.0)

    with Session(administrator) as db:
        st = db.scalar(
            select(OpState).where(
                OpState.space_id == space_a, OpState.op_slug == "01-concatd"
            )
        )
        assert st is not None
        assert str(st.best_snapshot_id) == promoted_snap_id
        promoted_events = list(
            db.scalars(
                select(ActivityEvent).where(
                    ActivityEvent.space_id == space_a,
                    ActivityEvent.kind == "op.promoted",
                )
            )
        )
        assert len(promoted_events) >= 1

    # 5. Simulate main regression: next promote_main reports drop > 1.5 (69.0 vs 73.0) -> auto rollback_main + rollback_locked=True!
    cand2 = client.post(
        "/api/v1/workflow/candidates",
        headers=headers_a,
        json={
            "task_id": claim1["task_id"],
            "base_rev": 1,
            "diff_patch": SAMPLE_DIFF,
            "hypothesis": "Aggressive unroll that regresses main",
            "strategy_tag": "aggr_unroll_v2",
        },
    ).json()
    assert cand2["decision"] == "queued_eval"

    job2 = client.post(
        f"/api/v1/compute/nodes/{node_id}/poll-job", headers=headers_a
    ).json()["job"]
    assert job2 is not None
    client.post(
        f"/api/v1/compute/jobs/{job2['job_id']}/report",
        headers=headers_a,
        json={
            "status": "passed",
            "metrics": {
                "guard_passed": True,
                "accuracy_passed": True,
                "sanitizer_passed": True,
                "measurement_status": "measured",
                "local_proxy": 1.30,
                "baseline_latency_us": 100.0,
                "latency_us": 80.0,
            },
        },
    )

    _reset_submitter_cooldown(administrator, probe_id)
    probe_job_3 = client.post(
        f"/api/v1/judge/submitters/{probe_id}/poll", headers=headers_a
    ).json()["job"]
    assert probe_job_3 is not None
    rep_p3 = client.post(
        f"/api/v1/judge/submissions/{probe_job_3['submission_row_id']}/report",
        headers=headers_a,
        json={
            "submission_id": "probe-1003",
            "status": "Pass",
            "score": 75.0,
            "hv": 0.90,
            "est_hid": 73.5,
        },
    ).json()
    assert rep_p3["run_decision"] == "queued_probe"
    assert rep_p3["grey_zone_retest_queued"] is True

    _reset_submitter_cooldown(administrator, probe_id)
    probe_job_3b = client.post(
        f"/api/v1/judge/submitters/{probe_id}/poll", headers=headers_a
    ).json()["job"]
    assert probe_job_3b is not None
    assert probe_job_3b["attempt_no"] == 2
    assert probe_job_3b["total_attempts"] == 2
    rep_p3b = client.post(
        f"/api/v1/judge/submissions/{probe_job_3b['submission_row_id']}/report",
        headers=headers_a,
        json={
            "submission_id": "probe-1003b",
            "status": "Pass",
            "score": 75.0,
            "hv": 0.90,
            "est_hid": 73.5,
        },
    ).json()
    assert rep_p3b["run_decision"] == "queued_main"

    _reset_submitter_cooldown(administrator, main_id)
    main_job_2 = client.post(
        f"/api/v1/judge/submitters/{main_id}/poll", headers=headers_a
    ).json()["job"]
    assert main_job_2 is not None
    assert main_job_2["action"] == "promote_main"

    main_rep_2 = client.post(
        f"/api/v1/judge/submissions/{main_job_2['submission_row_id']}/report",
        headers=headers_a,
        json={
            "submission_id": "main-2002",
            "status": "Pass",
            "score": 69.0,
            "hv": 0.85,
            "est_hid": 68.0,
        },
    ).json()
    assert main_rep_2["run_decision"] == "rolled_back"
    assert main_rep_2["rollback_locked"] is True

    # Verify rollback_main was automatically queued with the golden snapshot from rev 1
    _reset_submitter_cooldown(administrator, main_id)
    rb_job = client.post(
        f"/api/v1/judge/submitters/{main_id}/poll", headers=headers_a
    ).json()["job"]
    assert rb_job is not None
    assert rb_job["action"] == "rollback_main"
    assert rb_job["snapshot_id"] == promoted_snap_id

    # 6. Captain unlocks rollback lock
    unlock_resp = client.post(
        "/api/v1/workflow/ops/01-concatd/unlock-rollback",
        headers=headers_a,
        json={"reason": "verified_golden_restored"},
    )
    assert unlock_resp.status_code == 200, unlock_resp.text
    assert unlock_resp.json()["rollback_locked"] is False

    # 7. Skill hot-update & 6-gate denoising loop
    with Session(administrator) as db, db.begin():
        # Gate 2: reject no-evidence rule
        rejected_rule, rej_code = skill_engine.admit_candidate_rule(
            db,
            space_a,
            rule_id="no_ev_rule",
            source_kind="cross_op_win",
            scope_json={"operator": "01-concatd", "cann": "9.1.0"},
            action="DO",
            trigger_text="unverified intuition",
            rule_text="guess without evidence",
            evidence_ids=[],
        )
        assert rejected_rule is None
        assert rej_code == "REJECTED_NO_EVIDENCE"

        # Admit evidenced rule -> CANARY -> 3 clean runs auto-promote to ACTIVE / STABLE
        good_rule_id = f"good_rule_{uuid4().hex[:6]}"
        good_rule, good_code = skill_engine.admit_candidate_rule(
            db,
            space_a,
            rule_id=good_rule_id,
            source_kind="cross_op_win",
            scope_json={"operator": "01-concatd", "cann": "9.1.0", "soc": "910B4"},
            action="DO",
            trigger_text="med shape MTE2 coalescing",
            rule_text="Align GM loads to 32B sectors on med shapes",
            evidence_ids=[run1_id],
        )
        assert good_rule is not None and good_rule.state == "CANARY"
        assert good_code == "ADMITTED_CANARY"
        evo1 = skill_engine.evolve_skills(db, space_a)
        assert evo1["release_status"] == "CANARY"

        for _ in range(3):
            fb = skill_engine.record_rule_feedback(
                db, space_a, [good_rule_id], succeeded=True
            )
        assert good_rule_id in fb["promoted"]
        db.refresh(good_rule)
        assert good_rule.state == "ACTIVE"
        latest_rel = db.scalar(
            select(SkillRelease)
            .where(SkillRelease.space_id == space_a)
            .order_by(SkillRelease.release_seq.desc())
            .limit(1)
        )
        assert latest_rel is not None and latest_rel.status == "STABLE"

        # Gate 4: 10-dim scope conflict (AVOID vs ACTIVE DO on overlapping scope) -> auto-queues ab_verify job!
        conflict_rule_id = f"conflict_rule_{uuid4().hex[:6]}"
        conflict_rule, conflict_code = skill_engine.admit_candidate_rule(
            db,
            space_a,
            rule_id=conflict_rule_id,
            source_kind="gate_fail_cluster",
            scope_json={"operator": "01-concatd", "cann": "9.1.0", "soc": "910B4"},
            action="AVOID",
            trigger_text="med shape MTE2 coalescing conflict",
            rule_text="Avoid 32B sector alignment on med shapes",
            evidence_ids=["ev-conflict-1", "ev-conflict-2", "ev-conflict-3"],
        )
        assert conflict_code == "CONFLICT_AB_QUEUED"
        assert conflict_rule is not None and conflict_rule.state == "CANDIDATE"
        assert conflict_rule.conflict_verify_job_id is not None
        ab_job = db.get(EvalJob, conflict_rule.conflict_verify_job_id)
        assert ab_job is not None
        assert ab_job.job_kind == "ab_verify"
        assert ab_job.status == "queued"

        # Gate 5: bad canary rule auto-rejects & revokes CANARY release!
        bad_rule_id = f"bad_canary_{uuid4().hex[:6]}"
        bad_rule, bad_code = skill_engine.admit_candidate_rule(
            db,
            space_a,
            rule_id=bad_rule_id,
            source_kind="counterexample_cluster",
            scope_json={"operator": "03-ctclossv2", "cann": "9.1.0"},
            action="DO",
            trigger_text="risky unroll",
            rule_text="Unroll inner loop 16x unconditionally",
            evidence_ids=["ev-bad-1"],
        )
        assert bad_code == "ADMITTED_CANARY"
        skill_engine.evolve_skills(db, space_a)
        skill_engine.record_rule_feedback(
            db, space_a, [bad_rule_id], succeeded=False, is_counterexample=True
        )
        rb_fb = skill_engine.record_rule_feedback(
            db, space_a, [bad_rule_id], succeeded=False, is_counterexample=True
        )
        assert bad_rule_id in rb_fb["rolled_back"]
        assert bad_rule is not None
        db.refresh(bad_rule)
        assert bad_rule.state == "AUTO_REJECTED"
        revoked_rels = list(
            db.scalars(
                select(SkillRelease).where(
                    SkillRelease.space_id == space_a,
                    SkillRelease.status == "REVOKED",
                )
            )
        )
        assert len(revoked_rels) >= 1

    # 8. Real-time SSE endpoint (?once=true) returns text/event-stream with event: hello
    sse_resp = client.get("/api/v1/events/stream?once=true", headers=headers_a)
    assert sse_resp.status_code == 200
    assert sse_resp.headers["content-type"].startswith("text/event-stream")
    assert "event: hello" in sse_resp.text
    assert "event: activity" in sse_resp.text


def test_remote_streamable_http_mcp_tools_and_resources(platform_hub) -> None:
    client, _, identities = platform_hub
    _, _, headers_a, token_a = identities[0]

    # Seed the 10 ops in Team A first
    assert client.get("/api/v1/workflow/overview", headers=headers_a).status_code == 200

    # 1. /api/mcp rejects unauthenticated request with 401
    unauth = client.post(
        "/api/mcp",
        headers={"Accept": "application/json, text/event-stream"},
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
    )
    assert unauth.status_code == 401

    mcp_headers = {
        "Authorization": f"Bearer {token_a}",
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }

    # 2. initialize
    init_resp = client.post(
        "/api/mcp",
        headers=mcp_headers,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "pytest-mcp", "version": "1.0.0"},
            },
        },
    )
    init_rpc = _parse_mcp_rpc_response(init_resp)
    assert "result" in init_rpc
    assert init_rpc["result"]["serverInfo"]["name"] == "Ascend Apex Platform"

    # 3. tools/list -> exact 12 wf_* tools, including probe reservation, recording, and probe-only lane
    tools_resp = client.post(
        "/api/mcp",
        headers=mcp_headers,
        json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
    )
    tools_rpc = _parse_mcp_rpc_response(tools_resp)
    tool_names = {t["name"] for t in tools_rpc["result"]["tools"]}
    assert tool_names == {
        "wf_get_op_overview",
        "wf_claim_task",
        "wf_heartbeat",
        "wf_sync_frontier",
        "wf_query_kb",
        "wf_query_probes",
        "wf_reserve_probe",
        "wf_record_probe_result",
        "wf_submit_candidate",
        "wf_submit_probe_only",
        "wf_poll_run",
        "wf_report_calibration",
        "wf_release_task",
        "wf_ack_order",
        "wf_propose_kb",
        "wf_gate_evaluate",
        "wf_gate_audits",
    }

    # 4. resources/list -> apex://skill/core.md and apex://skill/overlay.md
    res_resp = client.post(
        "/api/mcp",
        headers=mcp_headers,
        json={"jsonrpc": "2.0", "id": 3, "method": "resources/list", "params": {}},
    )
    res_rpc = _parse_mcp_rpc_response(res_resp)
    resource_uris = {r["uri"] for r in res_rpc["result"]["resources"]}
    assert {"apex://skill/core.md", "apex://skill/overlay.md"} <= resource_uris

    # 5. Call wf_get_op_overview end-to-end
    ov_call = client.post(
        "/api/mcp",
        headers=mcp_headers,
        json={
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "wf_get_op_overview", "arguments": {}},
        },
    )
    ov_payload = _extract_mcp_tool_payload(_parse_mcp_rpc_response(ov_call))
    assert len(ov_payload["operators"]) == 10
    assert ov_payload["recommended_op_slug"] is not None

    # 6. Call wf_claim_task end-to-end
    claim_call = client.post(
        "/api/mcp",
        headers=mcp_headers,
        json={
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {
                "name": "wf_claim_task",
                "arguments": {
                    "op_slug": "01-concatd",
                    "client_skill_version": "1.0.0",
                },
            },
        },
    )
    claim_payload = _extract_mcp_tool_payload(_parse_mcp_rpc_response(claim_call))
    assert claim_payload["claimed"] is True
    assert claim_payload["op_slug"] == "01-concatd"
    assert claim_payload["bucket_key"] == "tiny_le16k"
    assert claim_payload["upgrade_action"] == "OK"
    assert "skill_overlay" in claim_payload


def test_apex_edge_cli_and_worker_end_to_end(platform_hub, tmp_path) -> None:
    """Exercise clients/apex_edge.py against a live uvicorn server + worker maintenance."""
    import socket
    import subprocess
    import sys
    import threading
    import time

    import uvicorn

    from app.worker import run_platform_maintenance

    _, administrator, identities = platform_hub
    _, _, headers, raw_token = identities[0]

    # Pick an ephemeral localhost port and launch live uvicorn server
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]

    config = uvicorn.Config(
        app, host="127.0.0.1", port=port, log_level="error", lifespan="off"
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        base_url = f"http://127.0.0.1:{port}"
        for _ in range(50):
            if server.started:
                break
            time.sleep(0.05)
        assert server.started

        edge_script = str(REPO_ROOT / "clients" / "apex_edge.py")
        # 1. sync-skill downloads thin SKILL.md atomically
        skill_target = tmp_path / "synced_SKILL.md"
        rc_sync = subprocess.run(
            [
                sys.executable,
                edge_script,
                "sync-skill",
                "--hub-url",
                base_url,
                "--token",
                raw_token,
                "--target",
                str(skill_target),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert rc_sync.returncode == 0, rc_sync.stderr
        assert skill_target.is_file()
        assert "ascend-apex-thin" in skill_target.read_text(encoding="utf-8")

        # 2. Seed a candidate run so NPU edge runner picks up and executes an eval job
        import httpx

        with httpx.Client(base_url=base_url, headers=headers, timeout=10.0) as hc:
            assert hc.get("/api/v1/workflow/overview").status_code == 200
            claim = hc.post(
                "/api/v1/workflow/claim",
                json={"op_slug": "01-concatd", "agent_id": "edge-e2e-agent"},
            )
            assert claim.status_code == 200
            task_id = claim.json()["task_id"]
            cand = hc.post(
                "/api/v1/workflow/candidates",
                json={
                    "task_id": task_id,
                    "base_rev": 0,
                    "diff_patch": SAMPLE_DIFF,
                    "hypothesis": "Edge E2E test",
                    "strategy_tag": "edge_e2e_v1",
                },
            )
            assert cand.status_code == 201
            run_id = cand.json()["run_id"]

        # Create a mock local session file with cookie + expires_at (verify cookie never leaks)
        sess_file = tmp_path / "session.json"
        sess_file.write_text(
            json.dumps(
                {
                    "cannjudge_auth": "SUPER_SECRET_NEVER_SEND",
                    "user_id": "probe-user-1234",
                    "expires_at": "2027-01-01T00:00:00+00:00",
                }
            ),
            encoding="utf-8",
        )

        # 3. Run apex_edge --role both --once with a custom eval-cmd returning local_proxy=1.22
        eval_stub = tmp_path / "eval_stub.py"
        eval_stub.write_text(
            "import json; print(json.dumps({'status':'passed','local_proxy':1.22,"
            "'guard_passed':True,'accuracy_passed':True,'sanitizer_passed':True,"
            "'baseline_latency_us':100.0,'latency_us':80.0,'expected_gain':3.5}))\n",
            encoding="utf-8",
        )
        submit_stub = tmp_path / "submit_stub.py"
        submit_stub.write_text(
            "import json; print(json.dumps({'submission_id':'sub-edge-1','status':'Pass',"
            "'score':74.5,'est_hid':73.2,'hv':0.91,'daily_used':2}))\n",
            encoding="utf-8",
        )
        rc_edge = subprocess.run(
            [
                sys.executable,
                edge_script,
                "run",
                "--role",
                "both",
                "--hub-url",
                base_url,
                "--token",
                raw_token,
                "--name",
                "edge-e2e-npu",
                "--kind",
                "probe",
                "--label",
                "edge-e2e-probe",
                "--session",
                str(sess_file),
                "--eval-cmd",
                f"{sys.executable} {eval_stub}",
                "--submit-cmd",
                f"{sys.executable} {submit_stub}",
                "--once",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert (
            rc_edge.returncode != 0
            and "EXTERNAL_GATE_DISABLED" in rc_edge.stderr + rc_edge.stdout
        )
        # The separate local NPU channel still works without any submitter/session.
        rc_npu = subprocess.run(
            [
                sys.executable,
                edge_script,
                "run",
                "--role",
                "npu",
                "--hub-url",
                base_url,
                "--token",
                raw_token,
                "--name",
                "edge-e2e-npu",
                "--eval-cmd",
                f"{sys.executable} {eval_stub}",
                "--once",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert rc_npu.returncode == 0, rc_npu.stderr
        assert "SUPER_SECRET_NEVER_SEND" not in rc_edge.stdout
        assert "SUPER_SECRET_NEVER_SEND" not in rc_edge.stderr

        # 4. Also exercise report-local manual fallback CLI
        result_file = tmp_path / "local_result.json"
        result_file.write_text(
            json.dumps(
                {
                    "submission_id": "sub-local-manual-1",
                    "status": "Pass",
                    "score": 74.8,
                    "est_hid": 73.5,
                    "hv": 0.92,
                }
            ),
            encoding="utf-8",
        )
        rc_local = subprocess.run(
            [
                sys.executable,
                edge_script,
                "report-local",
                "--hub-url",
                base_url,
                "--token",
                raw_token,
                "--run-id",
                run_id,
                "--kind",
                "probe",
                "--result-json",
                str(result_file),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert rc_local.returncode == 0, rc_local.stderr

        # 5. Exercise worker platform maintenance pass
        maint = run_platform_maintenance(administrator, sync_board=False)
        assert maint["spaces"] >= 2
        assert maint["skills_evolved"] >= 2
    finally:
        server.should_exit = True
        thread.join(timeout=5)


def test_review_fixes_regression(platform_hub, monkeypatch) -> None:
    """Verify Critical & High review fixes: MCP snapshot+owner_user_id, personal_only NPU,
    judge idempotency + SUBMIT_ERROR non-rollback, and contributor permission boundaries."""
    simulated_judge(monkeypatch)
    client, _, identities = platform_hub
    _, _, cap_headers, _ = identities[0]

    # Create two real contributor accounts via invite + quick-token so Bearer tokens carry owner_user_id
    inv = client.post(
        "/api/v1/invites",
        headers=cap_headers,
        json={"role": "contributor", "max_uses": 5, "expires_hours": 24},
    ).json()
    code = inv["code"]

    user_tokens: list[tuple[str, dict[str, str]]] = []
    for name in ("bob", "carol"):
        uname = f"{name}_{uuid4().hex[:6]}"
        j = client.post(
            f"/api/v1/invites/{code}/join",
            json={
                "username": uname,
                "display_name": name.title(),
                "password": "StrongPassword123!",
            },
        )
        assert j.status_code == 201, j.text
        enroll(
            identities[0][0], client.get("/api/v1/auth/me").json()["user"]["user_id"]
        )
        qt = client.post(
            "/api/v1/onboarding/quick-token",
            headers={"X-Apex-Requested-With": "web"},
            json={"label": f"{name}-agent", "days": 7},
        )
        assert qt.status_code == 201, qt.text
        enroll(identities[0][0], qt.json()["id"])
        tok = qt.json()["token"]
        user_tokens.append((tok, {"Authorization": f"Bearer {tok}"}))
        client.cookies.clear()

    bob_token, bob_headers = user_tokens[0]
    _, carol_headers = user_tokens[1]

    # H1.2: Contributor cannot upload baseline golden snapshots (requires Maintainer)
    snap_denied = client.post(
        "/api/v1/workflow/ops/01-concatd/snapshots",
        headers=bob_headers,
        json={
            "patch_text": SAMPLE_DIFF,
            "summary": "unauthorized",
            "mark_golden": True,
        },
    )
    assert snap_denied.status_code == 403

    # C1.1 & C1.3: Bob claims & submits via /api/mcp -> real snapshot persisted + owner_user_id set
    mcp_headers = {
        "Authorization": f"Bearer {bob_token}",
        "Accept": "application/json, text/event-stream",
    }
    ov_call = client.post(
        "/api/mcp",
        headers=mcp_headers,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "wf_get_op_overview", "arguments": {}},
        },
    )
    assert ov_call.status_code == 200
    claim_call = client.post(
        "/api/mcp",
        headers=mcp_headers,
        json={
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "wf_claim_task", "arguments": {"op_slug": "01-concatd"}},
        },
    )
    claim_res = _extract_mcp_tool_payload(_parse_mcp_rpc_response(claim_call))
    assert claim_res["claimed"] is True
    bob_task_id = claim_res["task_id"]

    # H1.1: Carol cannot hijack/release Bob's lease even if she passes Bob's agent_id
    hijack_rel = client.post(
        "/api/v1/workflow/release",
        headers=carol_headers,
        json={"task_id": bob_task_id, "reason": "hijack", "agent_id": "forged-bob"},
    )
    assert hijack_rel.status_code in (403, 404, 409)

    sub_call = client.post(
        "/api/mcp",
        headers=mcp_headers,
        json={
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "wf_submit_candidate",
                "arguments": {
                    "task_id": bob_task_id,
                    "base_rev": claim_res["base_rev"],
                    "diff_patch": SAMPLE_DIFF,
                    "hypothesis": "MCP snapshot persistence test",
                    "strategy_tag": "mcp_snap_v1",
                },
            },
        },
    )
    sub_res = _extract_mcp_tool_payload(_parse_mcp_rpc_response(sub_call))
    assert sub_res["snapshot_id"] is not None

    # C1.3: Carol's personal_only NPU must NOT pick up Bob's job, while Bob's personal_only NPU DOES!
    carol_npu = client.post(
        "/api/v1/compute/nodes/register",
        headers=carol_headers,
        json={
            "name": "carol-personal",
            "mode": "local",
            "device_id": 0,
            "visibility": "personal_only",
        },
    ).json()["id"]
    bob_npu = client.post(
        "/api/v1/compute/nodes/register",
        headers=bob_headers,
        json={
            "name": "bob-personal",
            "mode": "local",
            "device_id": 0,
            "visibility": "personal_only",
        },
    ).json()["id"]

    assert (
        client.post(
            f"/api/v1/compute/nodes/{carol_npu}/poll-job", headers=carol_headers
        ).json()["job"]
        is None
    )
    bob_job = client.post(
        f"/api/v1/compute/nodes/{bob_npu}/poll-job", headers=bob_headers
    ).json()["job"]
    assert bob_job is not None
    assert bob_job["snapshot_id"] == sub_res["snapshot_id"]
    assert bob_job["download_path"]

    # H2.2 & C2.5: Opt into legacy probe flow to verify probe poll idempotency + SUBMIT_ERROR non-rollback
    assert (
        client.patch(
            "/api/v1/workflow/ops/01-concatd/config",
            headers=cap_headers,
            json={
                "bench_profile_patch": {
                    "probe_isolation": {
                        "mode": "legacy",
                        "allow_candidate_to_probe": True,
                    }
                }
            },
        ).status_code
        == 200
    )
    client.post(
        f"/api/v1/compute/jobs/{bob_job['job_id']}/report",
        headers=bob_headers,
        json={
            "status": "passed",
            "metrics": {
                "guard_passed": True,
                "accuracy_passed": True,
                "sanitizer_passed": True,
                "measurement_status": "measured",
                "local_proxy": 1.25,
                "baseline_latency_us": 100.0,
                "latency_us": 80.0,
                "expected_gain": 3.5,
            },
        },
    )
    probe_id = client.post(
        "/api/v1/judge/submitters/register",
        headers=cap_headers,
        json={"kind": "probe", "label": "reg-probe"},
    ).json()["id"]
    pj = client.post(
        f"/api/v1/judge/submitters/{probe_id}/poll", headers=cap_headers
    ).json()["job"]
    assert pj is not None
    r1 = client.post(
        f"/api/v1/judge/submissions/{pj['submission_row_id']}/report",
        headers=cap_headers,
        json={
            "submission_id": "idem-1",
            "status": "Pass",
            "score": 70.0,
            "hv": 0.85,
            "est_hid": 69.0,
        },
    )
    assert r1.status_code == 200
    r2 = client.post(
        f"/api/v1/judge/submissions/{pj['submission_row_id']}/report",
        headers=cap_headers,
        json={
            "submission_id": "idem-1",
            "status": "Pass",
            "score": 70.0,
            "hv": 0.85,
            "est_hid": 69.0,
        },
    )
    assert r2.status_code == 200
    assert r2.json().get("replayed") is True


def test_contest_kit_manifest_and_status_handshake():
    from app.platform import skill_engine

    manifest = skill_engine.get_contest_kit_manifest()
    assert manifest["name"] == "ascendc-op-contest-kit"
    assert manifest["version"] == skill_engine.CONTEST_KIT_VERSION
    assert len(manifest["sha256"]) == 64
    assert len(manifest["zip_sha256"]) == 64
    assert manifest["file_count"] >= 5

    s_missing = skill_engine.evaluate_contest_kit_status(client_version="none")
    assert s_missing["action"] == "INSTALL_REQUIRED"

    s_unreported = skill_engine.evaluate_contest_kit_status()
    assert s_unreported["action"] == "AUTO_SYNC_IF_NEEDED"

    s_old = skill_engine.evaluate_contest_kit_status(
        client_version="2.4.0", client_sha256="0" * 64
    )
    assert s_old["action"] == "UPGRADE_REQUIRED"

    s_current = skill_engine.evaluate_contest_kit_status(
        client_version=manifest["version"],
        client_sha256=manifest["sha256"],
    )
    assert s_current["action"] == "UP_TO_DATE"


def test_apex_edge_contest_kit_auto_install_and_auto_update(tmp_path):
    import hashlib
    import importlib.util
    import io
    import zipfile

    from app.platform import skill_engine

    edge_path = REPO_ROOT / "clients" / "apex_edge.py"
    spec = importlib.util.spec_from_file_location("apex_edge_auto_sync_test", edge_path)
    assert spec and spec.loader
    edge = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(edge)

    zip_v1, ver_v1 = skill_engine.build_contest_kit_zip()
    manifest_v1 = skill_engine.get_contest_kit_manifest()

    # Build a simulated upgraded v2.5.1 bundle with modified SKILL.md and one removed file
    buf_v2 = io.BytesIO()
    v2_files = {
        "SKILL.md": b'---\nname: ascendc-op-contest-kit\nversion: "2.5.1"\n---\n# Updated\n',
        "scripts/guard_check.py": b"#!/usr/bin/env python3\nprint('v251')\n",
    }
    h2 = hashlib.sha256()
    with zipfile.ZipFile(buf_v2, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        for rel in sorted(v2_files):
            data = v2_files[rel]
            h2.update(rel.encode("utf-8"))
            h2.update(b"\x00")
            h2.update(data)
            h2.update(b"\x00")
            info = zipfile.ZipInfo(filename=f"ascendc-op-contest-kit/{rel}")
            zf.writestr(info, data)
    zip_v2 = buf_v2.getvalue()
    manifest_v2 = {
        "name": "ascendc-op-contest-kit",
        "version": "2.5.1",
        "sha256": h2.hexdigest(),
        "zip_sha256": hashlib.sha256(zip_v2).hexdigest(),
        "file_count": len(v2_files),
        "files": sorted(v2_files),
    }

    class FakeClient:
        def __init__(self) -> None:
            self.manifest = manifest_v1
            self.zip_bytes = zip_v1
            self.zip_ver = ver_v1
            self.downloads = 0

        def request_json(self, method: str, path: str, *_a, **_kw):
            assert method == "GET" and path == "/api/v1/skills/contest-kit/manifest"
            return dict(self.manifest)

        def request_bytes(self, method: str, path: str, **_kw):
            assert method == "GET" and path == "/api/v1/skills/contest-kit.zip"
            self.downloads += 1
            return self.zip_bytes, {
                "X-Skill-Version": self.zip_ver,
                "X-Skill-Sha256": self.manifest["sha256"],
                "X-Skill-Zip-Sha256": self.manifest["zip_sha256"],
            }

    fake = FakeClient()
    skill_dir = tmp_path / "ascendc-op-contest-kit"

    # 1. Missing locally -> auto-install
    r1 = edge.ensure_contest_kit_synced(fake, skill_dir, force=False)
    assert r1["status"] == "installed"
    assert r1["downloaded"] is True
    assert fake.downloads == 1
    assert (skill_dir / "SKILL.md").is_file()
    assert (skill_dir / ".apex_skill_meta.json").is_file()

    # 2. Already installed & unchanged -> skip download
    r2 = edge.ensure_contest_kit_synced(fake, skill_dir, force=False)
    assert r2["status"] == "up_to_date"
    assert r2["downloaded"] is False
    assert fake.downloads == 1

    # 3. Hub publishes v2.5.1 -> auto-update & clean removed files
    fake.manifest = manifest_v2
    fake.zip_bytes = zip_v2
    fake.zip_ver = "2.5.1"
    r3 = edge.ensure_contest_kit_synced(fake, skill_dir, force=False)
    assert r3["status"] == "updated"
    assert r3["downloaded"] is True
    assert r3["previous_version"] == ver_v1
    assert r3["version"] == "2.5.1"
    assert fake.downloads == 2
    assert "# Updated" in (skill_dir / "SKILL.md").read_text(encoding="utf-8")
    assert not (skill_dir / "scripts" / "msprof_xray.py").exists()

    # 4. Subsequent check on v2.5.1 -> up_to_date no-op
    r4 = edge.ensure_contest_kit_synced(fake, skill_dir, force=False)
    assert r4["status"] == "up_to_date"
    assert r4["downloaded"] is False
    assert fake.downloads == 2


def test_candidate_merge_replay_and_eval_retry_generation(platform_hub) -> None:
    client, _, identities = platform_hub
    _, _, headers, _ = identities[0]
    claim = client.post(
        "/api/v1/workflow/claim",
        headers=headers,
        json={"op_slug": "01-concatd", "agent_id": "agent-replay"},
    ).json()
    assert claim["status"] == "CLAIMED"
    candidate = {
        "task_id": claim["task_id"],
        "base_rev": 0,
        "diff_patch": SAMPLE_DIFF,
        "hypothesis": "Independent input",
        "strategy_tag": "retry-generation",
        "request_id": "request-a",
    }

    def submit(body):
        response = client.post(
            "/api/v1/workflow/candidates", headers=headers, json=body
        )
        assert response.status_code == 201, response.text
        return response.json()

    created = submit(candidate)
    alias = {**candidate, "request_id": "request-b"}
    merged = submit(alias)
    assert merged["run_id"] == created["run_id"]
    assert merged["merged"] is True

    node = client.post(
        "/api/v1/compute/nodes/register",
        headers=headers,
        json={"name": "retry-test", "mode": "local", "device_id": 0},
    ).json()

    def poll():
        return client.post(
            f"/api/v1/compute/nodes/{node['id']}/poll-job", headers=headers
        ).json()["job"]

    def report(job, status, metrics):
        result = client.post(
            f"/api/v1/compute/jobs/{job['job_id']}/report",
            headers=headers,
            json={
                "node_id": job["node_id"],
                "attempt_id": job["attempt_id"],
                "dispatch_attempt": job["dispatch_attempt"],
                "status": status,
                "metrics": metrics,
            },
        )
        assert result.status_code == 200, result.text
        return result.json()

    first = poll()
    assert first["run_id"] == created["run_id"]
    failure = report(
        first, "failed", {"failure_class": "infrastructure", "retry_count": 99}
    )
    assert failure["decision"] == "infra_error"
    assert failure["retryable"] is True
    second = poll()
    assert second["job_id"] == first["job_id"]
    assert second["dispatch_attempt"] == first["dispatch_attempt"] + 1
    assert report(first, "failed", {})["stale_attempt"] is True

    measurement = {
        "measurement_status": "measured",
        "guard_passed": True,
        "accuracy_passed": True,
        "sanitizer_passed": True,
        "baseline_latency_us": 100.0,
        "latency_us": 110.0,
        "local_proxy": 1.25,
        "pmu_summary": {"cycles": 100, "_request": {"requests": {}}},
    }
    outcome = report(second, "passed", measurement)
    assert outcome["decision"] == "no_gain"
    replay = report(second, "passed", measurement)
    assert replay["idempotent"] is True
    assert replay["decision"] == outcome["decision"]
    assert submit(alias)["run_id"] == created["run_id"]

    mismatched = client.post(
        "/api/v1/workflow/candidates",
        headers=headers,
        json={**alias, "force_retest": True},
    )
    assert mismatched.status_code == 409
    assert mismatched.json()["code"] == "IDEMPOTENCY_KEY_REUSED"


def test_rank_binding_boundary(platform_hub):
    client, _, identities = platform_hub
    _, _, headers, _ = identities[0]

    def bind(name):
        assert client.put(
            "/api/v1/workflow/board-config",
            headers=headers,
            json={"board_team_name": name, "sync_now": False},
        ).is_success

    def sample():
        assert client.post(
            "/api/v1/workflow/ops/01-concatd/sync-board",
            headers=headers,
            json={
                "board_data": {
                    "team_rank": 14,
                    "ops": {"01-concatd": {"online_rank": 25}},
                }
            },
        ).is_success

    def ranks():
        return [
            x["rank"]
            for x in client.get("/api/v1/workflow/overview", headers=headers).json()[
                "summary"
            ]["rank_history"]
        ]

    bind("alpha")
    sample()
    bind("alpha")
    assert ranks() == [14]
    bind("beta")
    assert not ranks()
    sample()
    bind("")
    assert not ranks()


def test_dashboard_tracks_only_observed_scores_in_current_binding(platform_hub):
    client, engine, identities = platform_hub
    space, _, headers, _ = identities[0]
    slug = "01-concatd"
    path = "/api/v1/workflow/overview"

    def history(actor):
        body = client.get(path, headers=actor).json()
        assert body["kpi"]["main_submitters"] == 0
        by_slug = {op["op_slug"]: op for op in body["ops"]}
        assert not by_slug["02-confusiontransposed"]["score_history"]
        return [p["score"] for p in by_slug[slug]["score_history"]]

    assert not history(headers)
    with Session(engine) as db, db.begin():
        from app.platform.models import ActivityEvent

        for age, value in ((9, 1.0), (4, 0), (2, 76.25)):
            db.add(
                ActivityEvent(
                    space_id=space,
                    kind="board.synced",
                    summary="Synthetic scores",
                    payload_json={"op_scores": {slug: value}},
                    created_at=datetime.now(UTC) - timedelta(days=age),
                )
            )

    response = client.post(
        f"/api/v1/workflow/ops/{slug}/sync-board",
        headers=headers,
        json={"board_data": {"ops": {slug: {"main_best_score": 78.65}}}},
    )
    assert response.is_success
    assert history(headers) == [0, 76.25, 78.65]
    assert not history(identities[1][2])
    assert client.put(
        "/api/v1/workflow/board-config",
        headers=headers,
        json={"board_team_name": "new-binding", "sync_now": False},
    ).is_success
    assert not history(headers)


def test_settings_lease_duration_patch(platform_hub):
    client, _, identities = platform_hub
    _, _, headers, _ = identities[0]
    slug = "01-concatd"

    def patch(minutes):
        return client.patch(
            f"/api/v1/workflow/ops/{slug}/config",
            headers=headers,
            json={"bench_profile_patch": {"lease_minutes": minutes}},
        )

    client.get("/api/v1/workflow/overview", headers=headers).raise_for_status()
    for valid in [30, 90, 180]:
        assert patch(valid).is_success
    for invalid in [29, 181, True, 42.5, "75", None]:
        assert patch(invalid).status_code == 422
    overview = client.get("/api/v1/workflow/overview", headers=headers).json()
    op = next(item for item in overview["ops"] if item["op_slug"] == slug)
    assert op["lease_minutes"] == 180


@pytest.mark.parametrize(
    ("before", "after"), [("alpha", "beta"), ("alpha", ""), (None, "")]
)
def test_overview_discards_previous_board_observations(platform_hub, before, after):
    from app.platform.models import OpConfig

    client, engine, identities = platform_hub
    space, _, headers, _ = identities[0]
    slug = "01-concatd"

    def bind(name):
        client.put(
            "/api/v1/workflow/board-config",
            headers=headers,
            json={"board_team_name": name, "sync_now": False},
        ).raise_for_status()

    def sync(score):
        client.post(
            f"/api/v1/workflow/ops/{slug}/sync-board",
            headers=headers,
            json={
                "board_data": {
                    "team_rank": 8,
                    "ops": {slug: {"online_rank": 3, "main_best_score": score}},
                }
            },
        ).raise_for_status()

    def overview():
        body = client.get("/api/v1/workflow/overview", headers=headers).json()
        return body, next(op for op in body["ops"] if op["op_slug"] == slug)

    if before:
        bind(before)
    sync(74.5)
    state_query = select(OpState).where(
        OpState.space_id == space, OpState.op_slug == slug
    )
    with Session(engine) as db, db.begin():
        cfg = db.scalars(
            select(OpConfig).where(OpConfig.space_id == space, OpConfig.op_slug == slug)
        ).one()
        cfg.bench_profile_json = {
            **cfg.bench_profile_json,
            "team_total_score": 666.0,
            "leaderboard_top": [{"team": "alpha", "rank": 8, "score": 666.0}],
        }
        st = db.scalars(state_query).one()
        st.dossier_json = {
            **st.dossier_json,
            "score_tracking": {
                **st.dossier_json["score_tracking"],
                "needs_base_reanchor": True,
            },
        }

    if before:
        bind(before)
    body, op = overview()
    assert body["kpi"]["team_total_score"] == 666.0
    assert op["peak_recorded_score"] == 74.5

    bind(after)
    body, op = overview()
    assert body["kpi"]["team_total_score"] is None
    assert body["kpi"]["leaderboard_top"] == []
    assert body["kpi"]["rank_history"] == []
    assert not any(e["kind"] == "board.synced" for e in body["recent_events"])
    assert op["score_history"] == []
    assert op["last_board_sync_at"] is None
    assert op["online_rank"] is None
    assert op["live_main_score"] == op["peak_recorded_score"] == 0.0

    sync(39.0)
    _, op = overview()
    assert op["peak_recorded_score"] == 39.0
    assert [sample["score"] for sample in op["score_history"]] == [39.0]
    with Session(engine) as db:
        st = db.scalars(state_query).one()
        assert st.dossier_json["score_tracking"]["needs_base_reanchor"] is True


def test_overview_records_score_drop_without_advancing_halt_signal(platform_hub):
    client, engine, identities = platform_hub
    space, _, headers, _ = identities[0]
    slug = "01-concatd"
    state_query = select(OpState).where(
        OpState.space_id == space, OpState.op_slug == slug
    )

    def sync(score):
        client.post(
            f"/api/v1/workflow/ops/{slug}/sync-board",
            headers=headers,
            json={"board_data": {"ops": {slug: {"main_best_score": score}}}},
        ).raise_for_status()

    sync(80.0)
    with Session(engine) as db:
        first_signal = db.scalars(state_query).one().last_new_signal_at
        assert first_signal is not None
    sync(61.25)
    sync(61.25)
    with Session(engine) as db:
        assert db.scalars(state_query).one().last_new_signal_at == first_signal
        events = list(
            db.scalars(
                select(ActivityEvent)
                .where(
                    ActivityEvent.space_id == space,
                    ActivityEvent.kind == "board.synced",
                )
                .order_by(ActivityEvent.created_at)
            )
        )
        assert [e.payload_json["op_scores"][slug] for e in events] == [80.0, 61.25]
        assert events[-1].payload_json["signal_changed"] is False

    body = client.get("/api/v1/workflow/overview", headers=headers).json()
    op = next(op for op in body["ops"] if op["op_slug"] == slug)
    assert op["main_best_score"] == op["peak_recorded_score"] == 80.0
    assert op["live_main_score"] == op["score_history"][-1]["score"] == 61.25


def test_overview_excludes_stale_heartbeats_without_reaping_nodes(platform_hub):
    client, engine, identities = platform_hub
    space, _, headers, _ = identities[0]
    now = datetime.now(UTC)
    stale = now - timedelta(seconds=compute_svc.NODE_HEARTBEAT_TIMEOUT_SECONDS + 10)
    with Session(engine) as db, db.begin():
        for status, heartbeat in [
            ("online", now),
            ("busy", now),
            ("offline", now),
            ("online", stale),
            ("busy", stale),
        ]:
            db.add(
                NpuNode(
                    space_id=space,
                    name=f"{status}-{'stale' if heartbeat == stale else 'fresh'}",
                    status=status,
                    last_heartbeat=heartbeat,
                )
            )

    kpi = client.get("/api/v1/workflow/overview", headers=headers).json()["kpi"]
    assert (kpi["active_npus"], kpi["total_npus"]) == (2, 5)
    with Session(engine) as db:
        statuses = db.scalars(
            select(NpuNode.status).where(
                NpuNode.space_id == space, NpuNode.last_heartbeat == stale
            )
        )
        assert set(statuses) == {"online", "busy"}


def test_compute_queue_visibility_and_cancellation_scope(platform_hub):
    client, engine, identities = platform_hub
    space, team, captain, _ = identities[0]
    with Session(engine) as db, db.begin():
        peer_id, token = issue_token(
            db, space, team, ["knowledge:read", "proposals:write"], label="peer"
        )
        enroll(space, peer_id)
        job = EvalJob(space_id=space, payload_json={"op_slug": "01-concatd"})
        db.add(job)
        db.flush()
        job_id = str(job.id)
    peer = {"Authorization": f"Bearer {token}"}
    url = "/api/v1/compute/nodes"
    assert client.get(url, headers=identities[1][2]).json()["queue_depth"] == 0
    for headers, allowed in [(captain, True), (peer, False)]:
        result = client.get(url, headers=headers).json()
        assert result["queue_depth"] == 1
        assert result["queued_jobs"][0]["job_id"] == job_id
        assert result["queued_jobs"][0]["can_cancel"] is allowed
    cancel = f"/api/v1/compute/jobs/{job_id}/cancel"
    assert client.post(cancel, headers=peer).status_code == 403
    assert client.post(cancel, headers=captain).json()["canceled"]
    assert client.get(url, headers=captain).json()["queue_depth"] == 0


def test_task_board_filters_before_limit(platform_hub):
    from app.platform import command_center

    client, engine, identities = platform_hub
    space, _, headers, _ = identities[0]
    with Session(engine) as db, db.begin():
        for status, priority in [("verified", 100), ("blocked", 30), ("proposed", 20)]:
            command_center.create_task(
                db,
                space,
                op_slug="01-concatd",
                focus_op_slug="01-concatd",
                task_kind="RUN_EXPERIMENT",
                title="test task",
                priority=priority,
                status=status,
            )
    url = "/api/v1/command-center/tasks"
    assert client.get(url, headers=headers).json()["items"][0]["status"] == "verified"
    board = client.get(f"{url}?board_only=true&limit=2", headers=headers).json()
    assert board["board_count"] == 2
    other = client.get(f"{url}?board_only=true&op_slug=02-other", headers=headers)
    assert other.json() == {"items": [], "board_count": 2}
    assert [t["status"] for t in board["items"]] == ["blocked", "proposed"]
    assert not client.get(f"{url}?board_only=true", headers=identities[1][2]).json()[
        "items"
    ]


def test_single_op_sync_refreshes_team_standings_without_touching_other_ops(
    platform_hub, monkeypatch
):
    from app.platform import workflow
    from app.platform.models import OpConfig
    from app.platform.ranking import BoardSyncResult

    client, engine, identities = platform_hub
    space, _, headers, _ = identities[0]
    first, second = "01-concatd", "02-confusiontransposed"
    total = {"rank": 19, "score": 512.5}
    rankings = {first: {"rank": 17}, second: {"rank": 21}}

    class Board:
        def __init__(self, team_name):
            self.team_name = "synthetic"

        def list_boards(self):
            return BoardSyncResult(ok=True, tool="list_boards", data={})

        def get_team(self):
            return BoardSyncResult(
                ok=True,
                tool="get_team",
                data={"total": {**total, "problems": rankings}},
            )

        def analyze_cutoff(self, **kwargs):
            return BoardSyncResult(
                ok=True,
                tool="analyze_cutoff",
                data={"cutoffs": [{"rank": 10, "score": 540.0}]},
            )

    monkeypatch.setattr(workflow, "BoardMcpClient", Board)
    client.post("/api/v1/workflow/sync-board", headers=headers).raise_for_status()
    url = "/api/v1/workflow/overview"
    previous = client.get(url, headers=headers).json()
    assert previous["kpi"]["team_rank"] == 19
    old_first = next(op for op in previous["ops"] if op["op_slug"] == first)

    total.update(rank=12, score=536.0)
    rankings[first]["rank"] = 8
    rankings[second]["rank"] = 9
    updated = client.post(
        f"/api/v1/workflow/ops/{second}/sync-board", headers=headers
    ).json()
    assert [row["op_slug"] for row in updated["synced_ops"]] == [second]
    current = client.get(url, headers=headers).json()
    kpi = current["kpi"]
    assert kpi["team_rank"] == kpi["rank_history"][-1]["rank"] == 12
    assert kpi["team_total_score"] == 536.0
    assert kpi["gap_to_top10"] == 4.0
    by_slug = {op["op_slug"]: op for op in current["ops"]}
    assert by_slug[first]["last_board_sync_at"] == old_first["last_board_sync_at"]
    assert by_slug[first]["online_rank"] == 17
    assert by_slug[second]["online_rank"] == 9
    with Session(engine) as db:
        for cfg in db.scalars(select(OpConfig).where(OpConfig.space_id == space)):
            profile = cfg.bench_profile_json
            assert profile["team_rank"] == 12
            assert profile["team_total_score"] == 536.0
            assert profile["team_gap_to_top10"] == 4.0


def test_board_sync_counts_only_observed_operators(platform_hub):
    client, _, identities = platform_hub
    _, _, headers, _ = identities[0]
    slug = "01-concatd"

    def sync(data):
        response = client.post(
            "/api/v1/workflow/sync-board", headers=headers, json={"board_data": data}
        )
        response.raise_for_status()
        return response.json()

    result = sync(
        {
            "total": {"rank": 10, "score": 532.1},
            "ops": {
                slug: {"main_best_score": 0},
                "02-confusiontransposed": {"online_rank": None},
                "03-ctclossv2": {"scores": []},
            },
        }
    )
    assert [row["op_slug"] for row in result["synced_ops"]] == [slug]
    assert sync({})["synced_ops"] == []
    assert sync({"team_rank": 8})["synced_ops"] == []
    current = client.get("/api/v1/workflow/overview", headers=headers).json()
    assert current["kpi"]["team_rank"] == 8
    assert current["kpi"]["team_total_score"] == 532.1
    stamps = {
        op["op_slug"]: op["last_board_sync_at"]
        for op in current["ops"]
        if op["last_board_sync_at"]
    }
    assert stamps == {slug: result["synced_at"]}


def test_overview_does_not_repeat_empty_initial_board_pull(platform_hub, monkeypatch):
    from app.platform import workflow

    client, _, identities = platform_hub
    _, _, headers, _ = identities[0]
    original_sync = workflow.sync_board_for_space
    pulls = []

    def empty_pull(session, space_id, **kwargs):
        pulls.append(space_id)
        return original_sync(session, space_id, board_data={}, **kwargs)

    monkeypatch.setattr(workflow, "sync_board_for_space", empty_pull)
    monkeypatch.setenv("APEX_AUTO_INITIAL_BOARD_SYNC", "1")
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    for _ in range(2):
        current = client.get("/api/v1/workflow/overview", headers=headers).json()
        assert not any(op["last_board_sync_at"] for op in current["ops"])
    assert len(pulls) == 1
