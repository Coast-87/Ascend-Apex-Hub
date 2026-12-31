"""Competition context through authenticated REST and MCP entry points."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier
from uuid import uuid4

import pytest
from material_fixtures import enroll
from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.admin import issue_token
from app.auth import Principal
from app.platform import batches, dashboard
from app.platform.fact_models import FirstBatchHistory
from app.platform.ranking import BoardSyncResult

BATCHES = "/api/v1/batches"
DASH = "/api/v1/dashboard"
POLICY = "/api/v1/ledger/policy"
OP = "synthetic-05"
NOTE = f"{DASH}/ops/{OP}/note"
STAGE = f"{BATCHES}/b2/rounds"
VERSION = f"{BATCHES}/b2/ops/{OP}/versions"
PUBLIC = dict(
    batch_id="b2", name="第二批", mode="public", public_points=10, total_points=50
)
ADVANCE = dict(label="放点", public_points=20)
REV = "X-Apex-Revision"


def create_second(client, first):
    result = client.post(BATCHES, headers=first, json=PUBLIC)
    assert result.status_code == 201, result.text
    assert result.json()["revision"] == 1
    return {**first, "X-Apex-Batch": "b2", REV: "1"}


def test_catalog_defaults_and_captain_only_changes(platform_hub):
    client, admin, (a, other) = platform_hub
    first = a[2]
    with Session(admin) as db, db.begin():
        agent, token = issue_token(db, *a[:2], ["knowledge:read", "proposals:write"])
    enroll(a[0], agent)
    member = {"Authorization": f"Bearer {token}", REV: "1"}

    def catalog(headers):
        return client.get(BATCHES, headers=headers).json()["items"]

    [initial] = catalog(member)
    assert initial["batch_id"] == "b1" and initial["mode"] == "hidden"
    assert initial["revision"] == initial["evaluation_round_id"] == 1
    assert client.get(DASH, headers=first).json()["batch"] == initial
    assert client.post(BATCHES, headers=member, json=PUBLIC).status_code == 403
    for points in (None, 0, 51, True):
        invalid = {**PUBLIC, "public_points": points}
        assert client.post(BATCHES, headers=first, json=invalid).status_code == 422
    second = create_second(client, first)
    assert [x["batch_id"] for x in catalog(member)] == ["b1", "b2"]
    assert catalog(other[2]) == [initial]
    assert client.get(DASH, headers={**second, **other[2]}).status_code == 404
    for batch_id in ("b1", "b2"):
        duplicate = client.post(
            BATCHES, headers=first, json={**PUBLIC, "batch_id": batch_id}
        )
        assert (
            duplicate.status_code == 409 and duplicate.json()["code"] == "BATCH_EXISTS"
        )
    for path, body in ((STAGE, ADVANCE), (VERSION, {"reason": "模板变更"})):
        assert client.post(path, headers=member, json=body).status_code == 403
        for headers in (first, {**second, REV: "0"}, {**second, "X-Apex-Batch": "b1"}):
            assert client.post(path, headers=headers, json=body).status_code == 409
    assert (
        client.post(
            f"{BATCHES}/b1/rounds", headers={**first, REV: "1"}, json=ADVANCE
        ).status_code
        == 422
    )
    for count in (None, 9, 10, 51):
        invalid = {**ADVANCE, "public_points": count}
        assert client.post(STAGE, headers=second, json=invalid).status_code == 422
    assert [x["revision"] for x in catalog(member)] == [1, 1]


def test_concurrent_round_uses_revision_once_and_fences_old_writes(platform_hub):
    client, _, (a, _) = platform_hub
    second = create_second(client, a[2])
    start = Barrier(2, timeout=5)

    def advance(count):
        start.wait()
        return client.post(
            STAGE, headers=second, json={**ADVANCE, "public_points": count}
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = sorted(pool.map(advance, (20, 50)), key=lambda r: r.status_code)
    success, conflict = responses
    assert success.status_code == 201 and conflict.status_code == 409
    assert conflict.json()["code"] == "BATCH_CHANGED"
    missing = {**a[2], "X-Apex-Batch": "b2"}
    state = client.get(DASH, headers=missing).json()["batch"]
    assert state == success.json()
    assert state["revision"] == state["evaluation_round_id"] == 2
    assert [r["public_points"] for r in state["rounds"]] == [10, state["public_points"]]
    assert state["public_points"] in (20, 50)
    current = {**second, REV: "2", "X-Apex-Round": "2"}
    for headers in (missing, second, {**current, "X-Apex-Round": "1"}):
        rejected = client.put(NOTE, headers=headers, json={"text": "过期"})
        assert (
            rejected.status_code == 409 and rejected.json()["code"] == "BATCH_CHANGED"
        )
    assert not client.get(DASH, headers=current).json()["ops"]
    assert client.put(NOTE, headers=current, json={"text": "本阶段"}).is_success
    assert client.post(VERSION, headers=current, json={"reason": "规格变更"}).is_success
    current[REV] = "3"
    assert not client.get(DASH, headers=current).json()["ops"]
    path = f"/api/v1/ledger/ops/{OP}?problem_version_id=1"
    assert client.get(path, headers=current).json()["note"] == "本阶段"


def test_board_and_notes_isolate_while_cookie_devices_and_policy_are_shared(
    platform_hub, monkeypatch
):
    client, _, (a, _) = platform_hub
    first = a[2]
    second = create_second(client, first)
    now = datetime.now(UTC)

    def read(headers):
        return client.get(DASH, headers=headers).json()

    def fetch(team, ops):
        return dict(at=now.isoformat(), rank=1, score={"A": 40, "B": 81}[team], ops=ops)

    monkeypatch.setattr(dashboard, "_fetch", fetch)
    board = DASH + "/board"
    active = {**first, REV: "1"}
    try:
        for headers, label in ((first, "A"), (second, "B")):
            assert client.put(NOTE, headers=headers, json={"text": label}).is_success
            assert client.put(
                board, headers=headers, json={"team_name": label}
            ).is_success
            assert client.post(DASH + "/sync", headers=headers).is_success
        assert read(first)["trend"][0]["score"] == 40
        assert read(second)["trend"][0]["score"] == 81
        assert client.post(
            f"{BATCHES}/b1/rounds", headers=active, json={"label": "复测"}
        ).is_success
        active[REV] = "2"
        assert not read(first)["trend"] and read(first)["score"] is None
        assert read(second)["score"] == 81
        assert client.post(DASH + "/sync", headers=active).is_success
        assert [p["revision"] for p in read(first)["trend"]] == [2]
    finally:
        # Other tests run worker maintenance over every bound team.
        for headers in (active, second):
            assert client.put(board, headers=headers, json={"team_name": ""}).is_success

    expires = (now + timedelta(days=3)).isoformat()
    assert client.put(
        DASH + "/device", headers=first, json={"name": "card", "occupant": "Tester"}
    ).is_success
    for track, headers in (("main", first), ("probe", second)):
        assert client.put(
            DASH + "/cookie",
            headers=headers,
            json={"track": track, "expires_at": expires},
        ).is_success
    policy = client.get(POLICY, headers=first).json()
    policy["daily_main"] = 1234
    assert client.put(POLICY, headers=first, json=policy).is_success
    assert client.get(POLICY, headers=second).json() == policy
    for headers, label in ((first, "A"), (second, "B")):
        summary = read(headers)
        assert summary["ops"][0]["note"] == label
        assert summary["nodes"] == [
            {"name": "card", "occupant": "Tester", "online": True}
        ]
        assert [x["expires_at"] for x in summary["cookies"]] == [expires, expires]
    assert client.post(VERSION, headers=second, json={"reason": "换题"}).is_success
    assert not read({**second, REV: "2"})["ops"]
    assert read(first)["ops"][0]["note"] == "A"


def test_mcp_defaults_overview_and_stale_revision(platform_hub):
    client, _, (a, _) = platform_hub
    second = create_second(client, a[2])

    def call(tool, **args):
        return client.post(
            "/api/mcp",
            headers={**a[2], "Accept": "application/json, text/event-stream"},
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "wf_" + tool, "arguments": args},
            },
        ).json()["result"]

    overview = call("get_op_overview")["structuredContent"]
    assert overview["batch"]["batch_id"] == "b1"
    assert [b["batch_id"] for b in overview["batches"]] == ["b1", "b2"]
    assert client.post(STAGE, headers=second, json=ADVANCE).is_success
    args = dict(op_slug=OP, batch_id="b2")
    batch = call("get_op_overview", **args)["structuredContent"]["batch"]
    assert batch["revision"] == 2 and batch["public_points"] == 20
    for stale in ({}, {"revision": 1}):
        error = call("reserve_probe", **args, **stale, hypothesis="旧阶段")
        assert error["isError"] and "BATCH_CHANGED" in error["content"][0]["text"]
    assert not call("query_probes", **args)["structuredContent"]["items"]
    result = call("reserve_probe", **args, revision=2, hypothesis="新阶段")
    assert not result["isError"]
    [item] = call("query_probes", **args)["structuredContent"]["items"]
    assert item["batch_id"] == "b2" and item["evaluation_round_id"] == 2
    assert not call("query_probes", op_slug=OP)["structuredContent"]["items"]


def test_first_batch_history_is_private_and_requires_first_batch(platform_hub):
    client, admin, (a, b) = platform_hub
    second = create_second(client, a[2])
    with Session(admin) as db, db.begin():
        db.add(
            FirstBatchHistory(
                space_id=a[0],
                team_id=a[1],
                kind="probe",
                op_slug=OP,
                legacy_id=uuid4(),
                data={"conclusion": "归档"},
            )
        )
    history = f"{BATCHES}/b1/history"
    [item] = client.get(
        history, headers=a[2], params={"op_slug": OP, "kind": "probe"}
    ).json()["items"]
    assert item["data"] == {"conclusion": "归档"}
    assert client.get(history, headers=second).status_code == 409
    assert not client.get(history, headers=b[2]).json()["items"]
    for headers, visible in ((a[2], True), (second, False), (b[2], False)):
        assert client.get(DASH, headers=headers).json()["has_legacy_history"] is visible


def test_read_holds_revision_until_whole_overview_finishes(platform_hub):
    client, admin, (a, _) = platform_hub
    second = create_second(client, a[2])
    p = Principal(uuid4(), a[0], a[1], frozenset())
    with Session(admin) as reader, reader.begin():
        selected = batches.select_batch(reader, p, "b2")
        with (
            Session(admin) as writer,
            pytest.raises(OperationalError) as blocked,
            writer.begin(),
        ):
            writer.execute(text("SET LOCAL lock_timeout = '200ms'"))
            batches.change(writer, p, "b2", "1", batches.Version(reason="新版"), OP)
        assert blocked.value.orig.sqlstate == "55P03"
        batch = dashboard.dashboard_summary(reader, selected)["batch"]
        assert batch["revision"] == selected.revision == 1
        assert batch["problem_versions"] == {}
    assert (
        client.post(VERSION, headers=second, json={"reason": "新版"}).status_code == 201
    )


def test_board_needs_unambiguous_problem_id_after_split_or_stage_change(
    platform_hub, monkeypatch
):
    client, _, (a, _) = platform_hub
    first = a[2]
    board = DASH + "/board"
    responses = {
        "ict_get_team": {
            "total": {
                "score": 99,
                "rank": 9,
                "problems": {OP: {"score": 42}, "p2": {"score": 8}},
            },
            "problems": [{"slug": "p2", "score": 42}],
        },
        "ict_list_boards": {
            "boards": [
                {"boardId": OP, "leader": {"score": 44}},
                {"boardId": "p2", "leader": {"score": 17}},
                {"slug": "p2", "leader": {"score": 70}},
            ]
        },
        "ict_analyze_cutoff": {},
    }
    monkeypatch.setattr(
        dashboard.BoardMcpClient,
        "call_tool",
        lambda self, tool, args: BoardSyncResult(True, tool, data=responses[tool]),
    )
    problem = dict(op_slug=OP, weight=2, display_name="共同题名")

    def summary(headers, *, sync=True):
        if sync:
            assert client.post(DASH + "/sync", headers=headers).is_success
        result = client.get(DASH, headers=headers).json()
        assert result["score"] == 99
        return result["ops"]

    def bind(headers, ops):
        return client.put(
            board, headers=headers, json={"team_name": "合成战队", "ops": ops}
        )

    assert bind(first, [problem]).is_success
    assert summary(first)[0]["roi"] == 4
    second = create_second(client, first)
    try:
        assert summary(first, sync=False)[0]["roi"] is None
        assert bind(second, []).is_success and not summary(second)
        assert bind(second, [problem]).is_success
        assert summary(second)[0].get("board_score") is None
        assert bind(first, [{**problem, "board_id": OP}]).is_success
        assert bind(second, [{**problem, "board_id": OP.upper()}]).status_code == 409
        assert bind(second, [{**problem, "board_id": "p2"}]).is_success
        assert summary(first)[0]["roi"] == 4
        assert summary(second)[0]["roi"] == 18
        # A keyed record can also explicitly name a different board. Neither
        # it nor an unnumbered name match should count as the requested score.
        results = responses["ict_get_team"]["total"]["problems"]
        results["p2"]["boardId"] = "other"
        ambiguous = summary(second)[0]
        assert ambiguous["board_score"] is None and ambiguous["roi"] is None
        results["other"] = {"boardId": "p2", "score": 11}
        assert summary(second)[0]["roi"] == 12
        assert client.post(STAGE, headers=second, json=ADVANCE).is_success
        second[REV] = "2"
        op = summary(second)[0]
        assert (
            not op.get("board_id")
            and op.get("board_score") is None
            and op["roi"] is None
        )
        assert summary(first)[0]["roi"] == 4
        assert bind(second, [{**problem, "board_id": "p2"}]).is_success
        assert client.post(VERSION, headers=second, json={"reason": "新版"}).is_success
        second[REV] = "3"
        assert summary(second)[0]["roi"] is None
    finally:
        for h in (first, second):
            assert client.put(board, headers=h, json={"team_name": ""}).is_success
