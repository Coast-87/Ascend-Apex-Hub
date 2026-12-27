"""Landing page rollups on two isolated synthetic workspaces."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

from material_fixtures import enroll
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_platform_refactor import platform_hub as platform_hub

from app.admin import issue_token
from app.auth import hash_password
from app.models import UserMembership
from app.platform.models import (
    ActivityEvent,
    CommandCenterTask,
    JudgeSubmitter,
    NpuNode,
    User,
)


def test_an_old_tab_cannot_load_the_new_workspace_with_the_old_header(platform_hub):
    client, engine, identities = platform_hub
    username, password = f"dashboard-{uuid4().hex}", uuid4().hex
    with Session(engine) as db, db.begin():
        user = User(
            username=username,
            display_name="Synthetic",
            password_hash=hash_password(password),
        )
        db.add(user)
        db.flush()
        for space, team, *_ in identities:
            db.add(UserMembership(user_id=user.id, space_id=space, team_id=team))
            enroll(space, user.id)

    login = client.post(
        "/api/v1/auth/login", json={"username": username, "password": password}
    ).json()
    active = login["active_workspace"]
    user_id = login["user"]["user_id"]
    headers = {
        "X-Apex-Workspace": f"{user_id}/{active['space_id']}/{active['team_id']}"
    }
    assert client.get("/api/v1/dashboard", headers=headers).is_success
    other = next(w for w in login["workspaces"] if w["space_id"] != active["space_id"])
    client.post(
        "/api/v1/auth/switch-workspace",
        json={"space_id": other["space_id"], "team_id": other["team_id"]},
        headers={"X-Apex-Requested-With": "web"},
    ).raise_for_status()
    for path in ("/api/v1/dashboard", "/api/v1/workflow/overview"):
        stale = client.get(path, headers=headers)
        assert stale.status_code == 403 and stale.json()["code"] == "SESSION_CHANGED"
        assert client.get(path).is_success
    headers["X-Apex-Requested-With"] = "web"
    for method, path, body in (
        ("POST", "/api/v1/onboarding/quick-token", {"label": "test", "days": 7}),
        ("PATCH", "/api/v1/auth/profile", {"display_name": "Changed"}),
    ):
        stale = client.request(method, path, headers=headers, json=body)
        assert stale.status_code == 403 and stale.json()["code"] == "SESSION_CHANGED"


def test_overview_discards_previous_utc_day_usage(platform_hub, monkeypatch):
    client, engine, [(space, _, headers, _), _] = platform_hub
    now = datetime.now(UTC)
    monkeypatch.setattr("app.platform.workflow._utcnow", lambda: now)
    with Session(engine) as db, db.begin():
        for label, used, stamp in (
            ("yesterday", 9, now - timedelta(days=1)),
            ("today", 3, now),
            ("missing", 2, None),
        ):
            db.add(
                JudgeSubmitter(
                    space_id=space,
                    kind="main",
                    label=label,
                    daily_used=used,
                    last_heartbeat=stamp,
                )
            )
    response = client.get("/api/v1/workflow/overview", headers=headers)
    assert response.json()["kpi"]["main_daily_used"] == 5


def test_dashboard_filters_before_limiting_and_respects_role(platform_hub, monkeypatch):
    client, engine, [(space, team, captain, _), (_, _, other, _)] = platform_hub
    now = datetime.now(UTC)
    with Session(engine) as db, db.begin():
        reader_id, reader = issue_token(db, space, team, ["knowledge:read"])
        blocked_id, blocked = issue_token(db, space, team, ["proposals:write"])

        def order(title, status, priority=100, **kwargs):
            db.add(
                CommandCenterTask(
                    space_id=space,
                    op_slug="demo",
                    task_kind="REDIRECT",
                    title=title,
                    priority=priority,
                    status=status,
                    **kwargs,
                )
            )

        order("expired", "proposed", approval_status="pending", expires_at=now)
        order("draft", "proposed")
        order("queued", "queued")
        order("rejected", "failed")
        order("review", "proposed", 10, approval_status="pending")
        for n in range(4):
            order(f"evidence-{n}", "waiting_evidence", n)
            order(
                f"finished-{n}",
                "verified",
                n,
                completed_at=now - timedelta(minutes=n),
            )

    url = "/api/v1/dashboard"
    assert client.get(url).status_code == 401
    reader_header = {"Authorization": f"Bearer {reader}"}
    assert client.get(url, headers=reader_header).json()["code"] == "UNBOUND_OR_EXPIRED"
    enroll(space, reader_id, blocked_id)
    no_read = client.get(url, headers={"Authorization": f"Bearer {blocked}"})
    assert no_read.status_code == 403 and no_read.json()["code"] == "FORBIDDEN"
    data = client.get(url, headers=captain).json()
    assert data["can_review"] is True
    assert data["pending"]["total"] == 5
    assert [x["title"] for x in data["pending"]["items"]] == [
        "review",
        "evidence-3",
        "evidence-2",
    ]
    assert data["completed"]["total"] == 4
    assert [x["title"] for x in data["completed"]["items"]] == [
        "finished-0",
        "finished-1",
        "finished-2",
    ]
    for item in data["pending"]["items"] + data["completed"]["items"]:
        assert "result_json" not in item
        detail = client.get(
            f"/api/v1/command-center/tasks/{item['id']}", headers=captain
        ).json()
        assert detail["title"] == item["title"]
    read_only = client.get(url, headers=reader_header).json()
    assert read_only == {**data, "can_review": False}
    isolated = client.get(url, headers=other).json()
    assert isolated["pending"] == isolated["completed"] == {"items": [], "total": 0}
    monkeypatch.delenv("APEX_MATERIAL_POLICY_FILE")
    denied = client.get(url, headers=captain)
    assert (
        denied.status_code == 403
        and denied.json()["code"] == "MATERIAL_POLICY_REQUIRED"
    )


def test_dashboard_counts_only_identified_910b_with_fresh_heartbeats(platform_hub):
    client, engine, [(space, _, captain, _), (_, _, other, _)] = platform_hub
    with Session(engine) as db, db.begin():
        for name, status, age in [
            ("Ascend910B2", "online", 0),
            ("910B4-1", "busy", 0),
            ("Ascend 910B", "offline", 0),
            ("910b", "online", 240),
            ("Ascend910A", "online", 0),
            ("Ascend-detected", "online", 0),
            ("unreported", "online", 0),
        ]:
            db.add(
                NpuNode(
                    space_id=space,
                    name=name,
                    soc_info_json={"soc_name": name} if name != "unreported" else {},
                    status=status,
                    last_heartbeat=datetime.now(UTC) - timedelta(seconds=age),
                )
            )
    url = "/api/v1/dashboard"
    assert client.get(url, headers=captain).json()["npu_910b"] == {
        "total": 4,
        "online": 2,
    }
    assert client.get(url, headers=other).json()["npu_910b"] == {
        "total": 0,
        "online": 0,
    }
    with Session(engine) as db:
        assert (
            db.scalar(
                select(NpuNode.status).where(
                    NpuNode.space_id == space, NpuNode.name == "910b"
                )
            )
            == "online"
        )


def test_observed_team_scores_and_ranks_are_independent_and_scoped(platform_hub):
    client, engine, [(space, _, captain, _), (_, _, other, _)] = platform_hub
    overview = "/api/v1/workflow/overview"
    assert not client.get(overview, headers=captain).json()["kpi"]["team_score_history"]
    then = datetime.now(UTC).replace(minute=0, second=0, microsecond=0) - timedelta(
        hours=3
    )
    with Session(engine) as db, db.begin():
        for minute, value in [
            (-60 * 24 * 31, {"team_total_score": 5}),
            (1, {"team_total_score": 20}),
            (2, {"team_total_score": 0}),
            (3, {"team_rank": 17}),
            (65, {"team_rank": 11}),
        ]:
            db.add(
                ActivityEvent(
                    space_id=space,
                    kind="board.synced",
                    summary="Synthetic standings",
                    payload_json=value,
                    created_at=then + timedelta(minutes=minute),
                )
            )
    # Scores can change without a rank change. A partial sync never implies zero.
    for score in [527.4, 523.1]:
        client.post(
            "/api/v1/workflow/sync-board",
            headers=captain,
            json={"board_data": {"team_total_score": score}},
        ).raise_for_status()
    kpi = client.get(overview, headers=captain).json()["kpi"]
    assert kpi["team_total_score"] == 523.1
    assert [x["score"] for x in kpi["team_score_history"]] == [0, 523.1]
    assert [x["rank"] for x in kpi["rank_history"]] == [17, 11]
    assert not client.get(overview, headers=other).json()["kpi"]["team_score_history"]
    client.put(
        "/api/v1/workflow/board-config",
        headers=captain,
        json={"board_team_name": "new-board-team", "sync_now": False},
    ).raise_for_status()
    reset = client.get(overview, headers=captain).json()["kpi"]
    assert reset["team_total_score"] is None
    assert reset["team_score_history"] == reset["rank_history"] == []
