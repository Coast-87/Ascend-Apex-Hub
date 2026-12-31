"""A single team can reuse general knowledge while changing tasks and test sets."""

import io
import json
from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from pydantic import ValidationError
from sqlalchemy.orm import Session

from app import mcp_bridge
from app.auth import resolve_agent, token_digest
from app.models import Evidence
from app.platform.fact_models import KnowledgeCandidate
from app.platform.facts import Result
from app.publisher.schemas import ReleaseEntry
from app.publisher.service import (
    get_head,
    invalidate_revision,
    load_snapshot,
    publish_snapshot,
    rollback_snapshot,
)

API = "/api/v1"
BATCHES = f"{API}/batches"
KB = f"{API}/facts/knowledge"
PROBES = f"{API}/facts/probes"
OP = "synthetic-05"
OBSERVATION = {
    "category": "hardware",
    "title": "合成观测",
    "content": "减少一次中间写回",
    "conditions": "合成硬件 A",
    "counterexample": "带宽未饱和时收益不明显",
    "evidence": "两组配对样本",
}
POINT = {"point_id": 1, "time_i": 3, "best_time_i": 2}
RESULT = {"points": [POINT], "conclusion": "合成公开点测量"}


def headers(team, batch="b1", revision=1, stage=1):
    return {
        **team[2],
        "X-Apex-Batch": batch,
        "X-Apex-Revision": str(revision),
        "X-Apex-Round": str(stage),
    }


def setup_second_batch(client, team):
    new = client.post(
        BATCHES,
        headers=headers(team),
        json={
            "batch_id": "b2",
            "name": "第二批",
            "mode": "public",
            "public_points": 10,
            "total_points": 50,
        },
    )
    assert new.is_success, new.text
    return headers(team, "b2")


def test_shared_and_local_approvals_and_version_history(platform_hub):
    client, admin, (team, other) = platform_hub
    first = headers(team)
    second = setup_second_batch(client, team)

    def propose(origin, **values):
        response = client.post(KB, headers=origin, json={**OBSERVATION, **values})
        assert response.status_code == 201, response.text
        assert response.json()["status"] == "pending"
        return response.json()["id"]

    def review(origin, id):
        return client.post(f"{KB}/{id}/review", headers=origin, json={"approve": True})

    def knowledge(origin, **params):
        response = client.get(KB, headers=origin, params=params)
        assert response.is_success, response.text
        return {item["id"] for item in response.json()["items"]}

    shared = propose(first)
    specific = propose(first, op_slug=OP)
    second_only = propose(second, applicability="batch")
    scoped = propose(second, op_slug=OP)
    assert (
        client.post(
            KB,
            headers=first,
            json={**OBSERVATION, "op_slug": OP, "applicability": "general"},
        ).status_code
        == 422
    )
    assert not knowledge(first, applicability="all")
    assert knowledge(second, status="pending") == {second_only, scoped}
    assert review(second, shared).status_code == 404
    assert review(second, specific).status_code == 404
    for origin, id in [
        (first, shared),
        (first, specific),
        (second, second_only),
        (second, scoped),
    ]:
        assert review(origin, id).status_code == 200
        assert review(origin, id).status_code == 409
    assert knowledge(first) == {shared, specific}
    assert knowledge(second) == {shared, second_only, scoped}
    assert knowledge(first, applicability="general") == {shared}
    assert knowledge(second, applicability="batch") == {second_only, scoped}
    assert knowledge(second, op_slug="other") == {shared, second_only}
    assert knowledge(second, applicability="all") == {
        shared,
        specific,
        second_only,
        scoped,
    }
    assert not knowledge(headers(other), applicability="all")
    pending = propose(second, op_slug=OP)
    upgrade = client.post(
        f"{BATCHES}/b2/ops/{OP}/versions",
        headers=second,
        json={"reason": "合成题目模板变更"},
    )
    assert upgrade.is_success, upgrade.text
    changed = headers(team, "b2", revision=2)
    assert review(changed, pending).status_code == 409
    assert knowledge(changed) == {shared, second_only}
    assert knowledge(changed, problem_version_id=1) == {shared, second_only, scoped}
    assert knowledge(first) == {shared, specific}
    # Only general entries enter the shared offline snapshot.
    with Session(admin) as db:
        assert get_head(db, team[0]).head_seq == 1
        assert [str(x.entry_id) for x in load_snapshot(db, team[0], release_seq=1)] == [
            shared
        ]


def test_legacy_manual_entry_belongs_to_first_batch_and_respects_invalidation(
    platform_hub,
):
    client, admin, (team, _) = platform_hub
    first = headers(team)
    second = setup_second_batch(client, team)
    entry_id = uuid4()
    old = {**OBSERVATION, "op_slug": OP}
    with Session(admin) as db, db.begin():
        db.add(
            KnowledgeCandidate(
                id=entry_id,
                space_id=team[0],
                team_id=team[1],
                author="tester",
                data=old,
                status="published",
            )
        )
        publish_snapshot(
            db,
            team[0],
            expected_head=0,
            entries=[
                ReleaseEntry(
                    entry_id=entry_id,
                    revision=1,
                    grade="L1",
                    payload={
                        "manual": {
                            **old,
                            "id": str(entry_id),
                            "author": "tester",
                            "status": "published",
                        },
                        "claim": {"subject": "历史手工提案", "statement": "合成样本"},
                        "scope": {"operator": OP},
                    },
                )
            ],
        )
    result = client.get(KB, headers=first).json()["items"]
    assert len(result) == 1
    assert (result[0]["batch_id"], result[0]["problem_version_id"]) == ("b1", 1)
    assert not client.get(KB, headers=second).json()["items"]
    path = f"{API}/knowledge/{entry_id}?release=1"
    assert client.get(path, headers=first).is_success
    assert client.get(path, headers=second).status_code == 404
    assert not client.post(f"{API}/search", headers=second, json={"release": 1}).json()[
        "items"
    ]
    assert client.post(
        f"{BATCHES}/b1/ops/{OP}/versions", headers=first, json={"reason": "更新"}
    ).is_success
    assert client.get(path, headers=team[2]).status_code == 404
    assert not client.get(KB, headers=team[2]).json()["items"]
    assert (
        client.get(KB, headers=team[2], params={"problem_version_id": 1}).json()[
            "items"
        ]
        == result
    )
    with Session(admin) as db, db.begin():
        invalidate_revision(
            db,
            team[0],
            expected_head=1,
            entry_id=entry_id,
            revision=1,
            reason="不再适用",
        )
    assert not client.get(KB, headers=team[2], params={"applicability": "all"}).json()[
        "items"
    ]


@pytest.mark.parametrize(
    "points",
    [
        [],
        [POINT, POINT],
        [{**POINT, "point_id": True}],
        [{**POINT, "point_id": 0}],
        [{**POINT, "best_time_i": 0}],
        [{**POINT, "time_i": -1}],
        [{**POINT, "time_i": float("inf")}],
        [{**POINT, "ratio": 1}],
        [{**POINT, "shape": " "}],
    ],
)
def test_invalid_public_point_sets(points):
    with pytest.raises(ValidationError):
        Result.model_validate({**RESULT, "points": points})


def test_reservation_and_measurement_partition(platform_hub):
    client, _, (team, _) = platform_hub
    first = headers(team)
    second = setup_second_batch(client, team)

    def reserve(origin, hypothesis="Case A", slug=OP):
        return client.post(
            PROBES, headers=origin, json={"op_slug": slug, "hypothesis": hypothesis}
        )

    def fill(origin, record, body):
        return client.post(f"{PROBES}/{record['id']}/result", headers=origin, json=body)

    def probes(origin, **params):
        response = client.get(PROBES, headers=origin, params=params)
        assert response.is_success, response.text
        return response.json()["items"]

    hidden = reserve(first).json()
    assert hidden["mode"] == "hidden"
    assert not probes(second)
    public = reserve(second).json()
    assert public["batch_id"] == "b2" and public["is_current"]
    assert reserve(second, "case     a").status_code == 409
    assert fill(first, public, RESULT).status_code == 403
    assert fill(first, hidden, RESULT).status_code == 422
    assert (
        fill(
            second,
            public,
            {
                "delta_wall": 1,
                "delta_est_hid": 2,
                "vis_times": [1],
                "buckets": {"S": 3},
                "conclusion": "测试",
            },
        ).status_code
        == 422
    )
    assert (
        fill(
            second, public, {**RESULT, "points": [{**POINT, "point_id": 11}]}
        ).status_code
        == 422
    )
    details = [
        {**POINT, "point_id": 10, "time_i": 4, "dtype": "FP16", "shape": "1x2"},
        POINT,
    ]
    filled = fill(second, public, {**RESULT, "points": details})
    assert filled.status_code == 200, filled.text
    assert [pt["ratio"] for pt in filled.json()["points"]] == [1.5, 2]
    assert filled.json()["vis_sum"] == 7
    assert filled.json()["points"][1]["shape"] == "1x2"
    assert "delta_est_hid" not in filled.json()
    assert probes(first) == [hidden]
    retired = reserve(second, "旧阶段预约").json()
    step = client.post(
        BATCHES + "/b2/rounds",
        headers=second,
        json={"label": "新增公开点", "public_points": 20},
    )
    assert step.is_success, step.text
    later = headers(team, "b2", revision=2, stage=2)
    assert not probes(later)
    assert fill(later, retired, RESULT).status_code == 409
    assert reserve(second).status_code == 409
    new = reserve(later).json()
    assert new["evaluation_round_id"] == 2 and new["problem_version_id"] == 1
    assert all(not item["is_current"] for item in probes(later, evaluation_round_id=1))
    assert (
        fill(later, new, {**RESULT, "points": [{**POINT, "point_id": 20}]}).status_code
        == 200
    )
    unfilled = reserve(later, "旧题目预约").json()
    different = reserve(later, slug="synthetic-other").json()
    change = client.post(
        f"{BATCHES}/b2/ops/{OP}/versions", headers=later, json={"reason": "更换规格"}
    )
    assert change.is_success, change.text
    changed = headers(team, "b2", revision=3, stage=2)
    assert probes(changed) == [different]
    assert not probes(changed, op_slug=OP)
    assert fill(changed, unfilled, RESULT).status_code == 409
    assert {x["id"] for x in probes(changed, op_slug=OP, problem_version_id=1)} == {
        new["id"],
        unfilled["id"],
    }
    assert reserve(changed).json()["problem_version_id"] == 2
    assert probes(first) == [hidden]


def test_signed_operator_experience_is_scoped_before_ranking(
    platform_hub, monkeypatch, tmp_path
):
    client, admin, (team, _) = platform_hub
    first = headers(team)
    second = setup_second_batch(client, team)
    key = tmp_path / "synthetic.pem"
    key.write_bytes(
        Ed25519PrivateKey.generate().private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    monkeypatch.setenv("APEX_SNAPSHOT_SIGNING_KEY", str(key))
    monkeypatch.setenv("APEX_SNAPSHOT_SIGNING_KEY_ID", "test")
    evidence_id = uuid4()

    def record(
        label, scope, *, enforcement="advice", category="hardware-laws", evidence=False
    ):
        return ReleaseEntry(
            entry_id=uuid4(),
            revision=1,
            grade="L1",
            enforcement=enforcement,
            evidence_ids=[evidence_id] if evidence else [],
            payload={
                "claim": {"subject": label, "statement": "合成经验"},
                "scope": scope,
                "category": category,
            },
        )

    multi = [
        record("array", {"operator": [OP, "another"]}),
        record("nested-array", {"and": [{"or": [{"operator": [OP, "another"]}]}]}),
        record("grouped", {"operator": [[OP], ["another"]]}),
        record("set", {"operator": {"in": [OP, "another"]}}, evidence=True),
    ]
    local = [
        record("name", {"operator": OP}, category="operator"),
        record("archivedfixture", {"operator": {"exact": OP.upper()}}),
        record("nested", {"and": [{"or": [{"operator": OP}, {"dtype": "float16"}]}]}),
        *multi,
    ]
    shared = [
        record("device", {"soc": "synthetic"}),
        record("all", {"operator": {"all": True}}),
        record("ban", {"operator": {"exact": OP}}, enforcement="hard_ban"),
        record(
            "rule",
            {"operator": {"in": [OP]}, "soc": "synthetic"},
            enforcement="protected_rule",
        ),
    ]
    with Session(admin) as db, db.begin():
        principal = resolve_agent(db, token_digest(team[3]))
        db.add(
            Evidence(
                id=evidence_id,
                space_id=team[0],
                team_id=team[1],
                actor_id=principal.agent_id,
                idempotency_key=uuid4().hex,
                payload_hash="1" * 64,
                artifact_sha256="2" * 64,
                payload={"operator": OP},
            )
        )
        db.flush()
        original = publish_snapshot(
            db,
            team[0],
            expected_head=0,
            allow_protected_seed=True,
            entries=local + shared,
        )
        assert original.signature
    manifest_path = f"{API}/releases/1/manifest"
    original_bytes = client.get(manifest_path, headers=first).content

    def facts(origin, **params):
        response = client.get(KB, headers=origin, params={"op_slug": OP, **params})
        return {item["id"]: item for item in response.json()["items"]}

    def search(origin, release=1, **params):
        body = {"release": release, "context": {"operator": OP}, **params}
        response = client.post(f"{API}/search", headers=origin, json=body)
        assert response.is_success, response.text
        return response.json()

    def check(origin, expected, release=1):
        page = search(origin, release, limit=len(expected))
        assert page["next_cursor"] is None
        assert {item["entry"]["entry_id"] for item in page["items"]} == expected
        assert set(facts(origin)) == expected
        for entry in local + shared:
            detail = client.get(
                f"{API}/knowledge/{entry.entry_id}?release={release}", headers=origin
            )
            if str(entry.entry_id) in expected:
                assert detail.json() == entry.model_dump(mode="json")
            else:
                assert (
                    detail.status_code == 404 and detail.json()["code"] == "NOT_FOUND"
                )

    old_ids = {str(entry.entry_id) for entry in local}
    common = {str(entry.entry_id) for entry in shared}
    check(first, old_ids | common)
    check(second, common)
    historical = facts(second, applicability="all")
    assert historical[str(local[-1].entry_id)]["evidence"] == str(evidence_id)
    assert {historical[k]["batch_id"] for k in old_ids} == {"b1"}
    assert {historical[k]["problem_version_id"] for k in old_ids} == {1}
    assert set(facts(first, applicability="batch")) == old_ids
    assert set(facts(first, applicability="general")) == common
    [hit] = search(first, query="archivedfixture")["items"]
    assert hit["entry"]["entry_id"] == str(local[1].entry_id)
    assert not search(second, query="archivedfixture")["items"]
    assert {x["title"] for x in facts(second, op_slug="unrelated").values()} == {
        "device",
        "all",
    }
    rpc = client.post(
        "/api/mcp",
        headers={**team[2], "Accept": "application/json, text/event-stream"},
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "wf_query_kb",
                "arguments": {"op_slug": OP, "batch_id": "b2"},
            },
        },
    )
    remote = rpc.json()["result"]["structuredContent"]["items"]
    assert {item["id"] for item in remote} == common
    assert {
        (item["enforcement"], item["scope_match"])
        for item in remote
        if item["title"] in ("ban", "rule")
    } == {("hard_ban", "MATCH"), ("protected_rule", "UNKNOWN")}

    proposed = client.post(KB, headers=second, json=OBSERVATION).json()["id"]
    assert client.post(
        f"{KB}/{proposed}/review", headers=second, json={"approve": True}
    ).is_success
    check(second, common | {proposed}, release=2)
    check(first, common | old_ids | {proposed}, release=2)
    manifest = client.get(f"{API}/releases/2/manifest", headers=second).json()
    assert not old_ids.intersection(file["id"] for file in manifest["files"])
    assert client.post(
        f"{BATCHES}/b1/ops/{OP}/versions", headers=first, json={"reason": "换题"}
    ).is_success
    check(team[2], common | {proposed}, release=2)
    assert set(facts(team[2], op_slug="")) == common | {proposed}
    unaffected = facts(team[2], op_slug="another")
    for entry in multi:
        assert str(entry.entry_id) in unaffected
        url = f"{API}/knowledge/{entry.entry_id}"
        assert client.get(
            url, headers=team[2], params={"release": 2, "op_slug": "another"}
        ).json() == entry.model_dump(mode="json")
        for origin, slug in (
            (team[2], OP),
            (team[2], "unrelated"),
            (second, "another"),
        ):
            params = {"release": 2, "op_slug": slug}
            assert client.get(url, headers=origin, params=params).status_code == 404
    assert old_ids <= set(facts(team[2], problem_version_id=1))
    assert client.get(manifest_path, headers=team[2]).content == original_bytes
    with Session(admin) as db, db.begin():
        invalidate_revision(
            db,
            team[0],
            expected_head=2,
            entry_id=local[0].entry_id,
            revision=1,
            reason="作废",
        )
        rollback_snapshot(db, team[0], expected_head=2, target_seq=1)
    check(second, common, release=3)
    assert set(facts(team[2], problem_version_id=1)) == common | (
        old_ids - {str(local[0].entry_id)}
    )


def test_stdio_batch_selection_stays_in_headers(monkeypatch):
    opener = Mock()
    opener.open.side_effect = lambda *a, **kw: io.BytesIO(b"{}")
    monkeypatch.setenv("APEX_HUB_TOKEN", "synthetic")
    monkeypatch.setenv("APEX_HUB_URL", "https://test.invalid")
    monkeypatch.setattr(mcp_bridge, "build_opener", lambda *args: opener)
    for kwargs, expected in (
        ({}, None),
        ({"batch_id": "b1"}, "b1"),
        ({"batch_id": "b2"}, "b2"),
    ):
        mcp_bridge.kb_search(1, **kwargs)
        mcp_bridge.kb_get(UUID(int=1), 1, **kwargs)
        search, detail = [call.args[0] for call in opener.open.call_args_list[-2:]]
        assert "batch_id" not in json.loads(search.data)
        assert detail.data is None and detail.full_url.endswith("?release=1")
        assert all(
            request.get_header("X-apex-batch") == expected
            for request in (search, detail)
        )
    mcp_bridge.kb_get(UUID(int=1), 2, batch_id="b2", op_slug="another")
    request = opener.open.call_args.args[0]
    assert request.get_header("X-apex-batch") == "b2"
    assert request.full_url.endswith("?release=2&op_slug=another")
