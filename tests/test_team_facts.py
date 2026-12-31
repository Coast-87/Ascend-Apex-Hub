"""V3 integrated read and write contracts, without any network services."""

import io
import os
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from material_fixtures import enroll
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.admin import issue_token
from app.platform import dashboard
from app.platform.fact_models import Workspace
from app.platform.ranking import BoardSyncResult
from app.publisher.service import load_snapshot

OP = "05-multilabelmarginloss"
PREFIX = "/api/v1"


def member(admin, team):
    with Session(admin) as db, db.begin():
        agent, token = issue_token(db, *team[:2], ["knowledge:read", "proposals:write"])
    enroll(team[0], agent)
    return {"Authorization": f"Bearer {token}"}


def test_knowledge_publication(platform_hub):
    c, admin, (a, b) = platform_hub
    writer = member(admin, a)
    path = PREFIX + "/facts/knowledge"
    body = dict(
        applicability="general",
        title="合成测量",
        category="hardware",
        conditions="910B",
        counterexample="小矩阵无改善",
        evidence="合成样例 A/B 12/10us",
        content="适用条件内减少重读",
    )
    for field in ("conditions", "counterexample", "evidence"):
        assert (
            c.post(path, json={**body, field: " "}, headers=writer).status_code == 422
        )
    proposed = c.post(path, json=body, headers=writer)
    assert proposed.status_code == 201, proposed.text
    assert proposed.json()["status"] == "pending"
    assert not c.get(path, headers=writer).json()["items"]
    assert c.get(path + "?status=pending", headers=writer).status_code == 403
    assert len(c.get(path + "?status=pending", headers=a[2]).json()["items"]) == 1
    review = f"{path}/{proposed.json()['id']}/review"
    assert c.post(review, json={"approve": True}, headers=b[2]).status_code == 404
    assert c.post(review, json={"approve": True}, headers=writer).status_code == 403
    accepted = c.post(review, json={"approve": True}, headers=a[2])
    assert accepted.status_code == 200, accepted.text
    assert c.post(review, json={"approve": True}, headers=a[2]).status_code == 409
    items = c.get(path + "?q=910B&category=hardware", headers=writer).json()["items"]
    assert items == [
        {
            **accepted.json(),
            "scope": {},
            "scope_match": "UNKNOWN",
            "grade": "L1",
            "enforcement": "advice",
        }
    ]
    assert not c.get(path, headers=b[2]).json()["items"]
    with Session(admin) as db:
        assert (
            load_snapshot(db, a[0], release_seq=1)[0].payload["manual"]
            == accepted.json()
        )
    events = c.get(PREFIX + "/dashboard", headers=writer).json()["events"]
    assert [x["action"] for x in events] == ["knowledge_published"]


def test_reservation_race_and_fill(platform_hub):
    c, admin, (a, b) = platform_hub
    writer = member(admin, a)
    path = PREFIX + "/facts/probes"

    def send(hypothesis):
        return c.post(
            path, headers=writer, json=dict(op_slug=OP, hypothesis=hypothesis)
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(send, ["DELTA   X", "delta x"]))
    assert sorted(r.status_code for r in results) == [201, 409]
    probe = next(x.json() for x in results if x.status_code == 201)
    assert probe["mine"] and probe["status"] == "reserved"
    assert not c.get(path, headers=b[2]).json()["items"]
    assert not c.get(path, headers=a[2]).json()["items"][0]["mine"]
    result = dict(
        delta_est_hid=0.2,
        delta_wall=-2,
        vis_times=[20, 21],
        buckets={"tiny": 1, "large": 1},
        conclusion="各占一半",
    )
    url = f"{path}/{probe['id']}/result"
    assert c.post(url, headers=member(admin, a), json=result).status_code == 403
    assert c.post(url, headers=writer, json=result).json()["status"] == "completed"
    assert c.post(url, headers=writer, json=result).status_code == 409
    assert send("DELTA x").status_code == 409
    assert c.get(path, headers=a[2]).json()["items"][0]["buckets"] == result["buckets"]


def test_board_device_and_cookie_window(platform_hub, monkeypatch):
    c, admin, (a, b) = platform_hub
    path = PREFIX + "/dashboard"

    def read():
        return c.get(path, headers=a[2]).json()

    writer = member(admin, a)
    assert (
        c.put(path + "/announcement", headers=writer, json={"text": "空"}).status_code
        == 403
    )
    assert c.put(
        path + "/announcement", headers=a[2], json={"text": "已验 A"}
    ).is_success
    assert c.put(
        path + f"/ops/{OP}/note", headers=writer, json={"text": "需复核 B"}
    ).is_success
    assert c.put(
        path + "/board",
        headers=a[2],
        json={
            "team_name": "test",
            "ops": [dict(op_slug=OP, display_name="Demo", weight=3)],
        },
    ).is_success
    responses = {
        "ict_get_team": dict(
            total=dict(score=43.1, rank=14, problems={"demo": {"score": 35}})
        ),
        "ict_list_boards": dict(boards=[dict(boardId="demo", leader={"score": 55})]),
        "ict_analyze_cutoff": dict(cutoffScore=50),
    }
    monkeypatch.setattr(
        dashboard.BoardMcpClient,
        "call_tool",
        lambda self, tool, args: BoardSyncResult(True, tool, data=responses[tool]),
    )
    assert c.post(path + "/sync", headers=a[2]).is_success
    assert c.put(
        path + "/device", headers=writer, json={"name": "910B-0", "occupant": "test"}
    ).is_success
    assert read()["ops"][0]["roi"] == 60
    assert read()["gap_top10"] == 6.9
    assert read()["nodes"][0] == {"name": "910B-0", "occupant": "test", "online": True}
    assert read()["announcement"] == "已验 A"
    assert read()["ops"][0]["note"] == "需复核 B"
    assert not c.get(path, headers=b[2]).json()["nodes"]
    now = datetime.now(UTC)

    def warn(track):
        return c.put(
            path + "/cookie",
            headers=writer,
            json=dict(track=track, expires_at=now.isoformat()),
        ).status_code

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert set(pool.map(warn, ["main", "probe"] * 3)) == {200}

    def alerts():
        return c.get(
            PREFIX + "/ledger/audits?action=cookie_expiring", headers=a[2]
        ).json()["items"]

    assert len(alerts()) == 1
    assert all(x["warning"] for x in read()["cookies"])
    assert read()["events"] == []
    with Session(admin) as db, db.begin():
        row = db.scalar(select(Workspace).filter_by(space_id=a[0]))
        row.last_warning = now - timedelta(hours=24)
        row.trend = [
            dict(at=(now - timedelta(hours=24)).isoformat(), score=41.1, rank=17)
        ]
    worker = create_engine(os.environ["APEX_TEST_WORKER_DB_URL"])
    try:
        actual_fetch = dashboard._fetch
        checked_out = []

        def fetch_without_connection(*args):
            checked_out.append(worker.pool.checkedout())
            return actual_fetch(*args)

        with monkeypatch.context() as patch:
            patch.setattr(dashboard, "_fetch", fetch_without_connection)
            dashboard.maintenance(worker)
            dashboard.maintenance(worker)
        assert checked_out == [0, 0]
    finally:
        worker.dispose()
    assert len(alerts()) == 2
    assert read()["rank_delta_24h"] == 3 and read()["score_delta_24h"] == 2
    for broken in ({}, {"total": "unavailable"}):
        responses["ict_get_team"] = broken
        assert c.post(path + "/sync", headers=a[2]).status_code == 502
        assert read()["rank"] == 14
    assert c.put(path + "/board", headers=a[2], json={"team_name": "other"}).is_success
    assert not read()["trend"] and read()["rank"] is None


def test_mcp_exactly_nine_actions_and_no_legacy_routes(platform_hub):
    c, _, (a, b) = platform_hub

    def rpc(method, **params):
        return c.post(
            "/api/mcp",
            headers={**a[2], "Accept": "application/json, text/event-stream"},
            json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
        ).json()["result"]

    assert {t["name"] for t in rpc("tools/list")["tools"]} == {
        "wf_get_op_overview",
        "wf_claim_task",
        "wf_heartbeat",
        "wf_release_task",
        "wf_query_probes",
        "wf_query_kb",
        "wf_reserve_probe",
        "wf_sync_submission",
        "wf_submit_fact",
    }
    assert len(rpc("resources/list")["resources"]) == 3
    for url in (
        "/command-center",
        "/workflow/overview",
        "/compute/nodes",
        "/skills/overlay.md",
        "/probes/research/entries",
        "/judge/status",
        "/edge/apex_edge.py",
    ):
        assert c.get(PREFIX + url, headers=a[2]).status_code == 404

    def call(tool, **args):
        result = rpc("tools/call", name="wf_" + tool, arguments={"op_slug": OP, **args})
        assert not result["isError"], result
        return result["structuredContent"]

    lock = call("claim_task", expected_parent_rev=0, golden_sha256=None)["lock"]["id"]
    assert call("heartbeat", lock_id=lock)["lock"]["mine"]
    call("reserve_probe", hypothesis="synthetic")
    assert len(call("query_probes")["items"]) == 1
    assert call("get_op_overview")["lock"]["id"] == lock
    assert not call("release_task", lock_id=lock, handoff="r0\n校准\n风险低")["lock"]
    assert (
        c.get(PREFIX + "/dashboard", headers=a[2]).json()["events"][0]["action"]
        == "handoff"
    )
    assert not c.get(PREFIX + "/dashboard", headers=b[2]).json()["events"]


@pytest.mark.parametrize(
    "route,entry",
    [
        ("tools/cookie.zip", "cannjudge-cookie-ext/manifest.json"),
        ("skills/probe.zip", "ascend-apex-probe/scripts/probe_math.py"),
        ("skills/contest-kit.zip", "ascendc-op-contest-kit/SKILL.md"),
    ],
)
def test_downloads_private(platform_hub, monkeypatch, route, entry):
    c, _, (a, _) = platform_hub
    url = PREFIX + "/" + route
    result = c.get(url, headers=a[2])
    assert entry in zipfile.ZipFile(io.BytesIO(result.content)).namelist()
    policy = Path(os.environ["APEX_MATERIAL_POLICY_FILE"])
    policy.chmod(0o666)
    assert c.get(url, headers=a[2]).status_code == 403
    monkeypatch.delenv("APEX_MATERIAL_POLICY_FILE")
    assert c.get(url, headers=a[2]).status_code == 403


def test_structured_operator_scope_and_enforcement_in_web_and_mcp(platform_hub):
    from uuid import uuid4

    from app.publisher.schemas import ReleaseEntry
    from app.publisher.service import publish_snapshot

    client, admin, (a, _) = platform_hub
    scope = {"operator": {"in": [OP, "another"]}}
    with Session(admin) as db, db.begin():
        publish_snapshot(
            db,
            a[0],
            expected_head=0,
            expected_epoch=0,
            allow_protected_seed=True,
            entries=[
                ReleaseEntry(
                    entry_id=uuid4(),
                    revision=1,
                    grade="L1",
                    enforcement="hard_ban",
                    payload={
                        "claim": {"subject": "合成禁令", "statement": "仅在范围内拦截"},
                        "scope": scope,
                    },
                ),
                ReleaseEntry(
                    entry_id=uuid4(),
                    revision=1,
                    grade="L1",
                    enforcement="protected_rule",
                    payload={
                        "claim": {"subject": "合成规则", "statement": "硬件需复核"},
                        "scope": {**scope, "soc": {"exact": "synthetic"}},
                    },
                ),
            ],
        )
    path = PREFIX + "/facts/knowledge"
    assert not client.get(path, headers=a[2], params={"op_slug": "unrelated"}).json()[
        "items"
    ]
    items = client.get(path, headers=a[2], params={"op_slug": OP}).json()["items"]
    assert {(x["grade"], x["enforcement"], x["scope_match"]) for x in items} == {
        ("L1", "hard_ban", "MATCH"),
        ("L1", "protected_rule", "UNKNOWN"),
    }
    assert all(x["scope"]["operator"] == scope["operator"] for x in items)
    rpc = client.post(
        "/api/mcp",
        headers={**a[2], "Accept": "application/json, text/event-stream"},
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "wf_query_kb", "arguments": {"op_slug": OP}},
        },
    )
    assert rpc.json()["result"]["structuredContent"]["items"] == items


def test_cli_download_uses_the_same_team_gate(platform_hub):
    client, _, (a, _) = platform_hub
    path = PREFIX + "/submissions/apex_submit.py"
    assert client.get(path).status_code == 401
    assert (
        client.get(path, headers=a[2]).content
        == Path("clients/apex_submit.py").read_bytes()
    )
    Path(os.environ["APEX_MATERIAL_POLICY_FILE"]).chmod(0o666)
    assert client.get(path, headers=a[2]).status_code == 403
