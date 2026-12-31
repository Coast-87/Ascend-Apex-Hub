"""Only teams that completed the handover have a new default and frozen b1."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.platform import dashboard
from app.platform.fact_models import FirstBatchHistory, Workspace

API = "/api/v1"
BATCH = f"{API}/batches"
DASH = f"{API}/dashboard"
OP = "synthetic-5"
PROBES = f"{API}/facts/probes"
HYPOTHESIS = {"op_slug": OP, "hypothesis": "合成历史观察"}


@pytest.fixture
def switched(platform_hub):
    client, engine, (a, b) = platform_hub
    normal = a[2]
    assert client.put(
        f"{DASH}/ops/{OP}/note", headers=normal, json={"text": "原备注"}
    ).is_success
    assert client.post(PROBES, headers=normal, json=HYPOTHESIS).is_success
    assert client.post(
        BATCH,
        headers=normal,
        json=dict(
            batch_id="b2",
            name="第二批",
            mode="public",
            public_points=10,
            total_points=50,
        ),
    ).is_success
    with Session(engine) as db, db.begin():
        first = db.scalar(
            select(Workspace).filter_by(space_id=a[0], team_id=a[1], batch_id="b1")
        )
        first.read_only = True
        first.team_name = "synthetic-old-board"
        db.add(
            FirstBatchHistory(
                space_id=a[0],
                team_id=a[1],
                op_slug=OP,
                kind="probe",
                data={"conclusion": "历史报告"},
                legacy_id=uuid4(),
            )
        )
    return (
        client,
        normal,
        {**normal, "X-Apex-Batch": "b1", "X-Apex-Revision": "1"},
        b[2],
    )


def test_default_and_explicit_history(switched):
    client, current, old, other = switched
    catalog = client.get(BATCH, headers=current).json()
    assert catalog["default_batch_id"] == "b2"
    assert [(b["batch_id"], b["read_only"]) for b in catalog["items"]] == [
        ("b1", True),
        ("b2", False),
    ]
    assert client.get(BATCH, headers=other).json()["default_batch_id"] == "b1"
    view = client.get(DASH, headers=current).json()
    assert view["batch"] == catalog["items"][1]
    assert view["batch"]["public_points"] == 10 and view["batch"]["total_points"] == 50
    assert view["ops"] == [] and not view["has_legacy_history"]
    assert not client.get(PROBES, headers=current).json()["items"]
    assert client.get(PROBES, headers=old).json()["items"][0]["batch_id"] == "b1"
    assert client.post(PROBES, headers=current, json=HYPOTHESIS).is_success
    assert client.get(PROBES, headers=current).json()["items"][0]["batch_id"] == "b2"
    assert client.put(
        f"{DASH}/ops/{OP}/note", headers=current, json={"text": "新备注"}
    ).is_success
    assert client.get(DASH, headers=current).json()["ops"][0]["note"] == "新备注"
    first = client.get(DASH, headers=old).json()
    assert first["batch"] == catalog["items"][0] and first["ops"][0]["note"] == "原备注"
    assert first["has_legacy_history"]
    history = f"{BATCH}/b1/history"
    assert (
        client.get(history, headers=old).json()["items"][0]["data"]["conclusion"]
        == "历史报告"
    )
    assert (
        client.get(history, headers={**current, "X-Apex-Batch": "b2"}).status_code
        == 409
    )


def test_rest_rejects_first_batch_writes_including_stale_tabs(switched):
    client, _, old, _ = switched
    cases = [
        ("PUT", f"{DASH}/ops/{OP}/note", {"text": "不应保存"}),
        ("PUT", f"{DASH}/announcement", {"text": "不应保存"}),
        ("PUT", f"{DASH}/board", {"team_name": "synthetic"}),
        ("POST", f"{DASH}/sync", {}),
        (
            "PUT",
            f"{DASH}/cookie",
            dict(track="main", expires_at=datetime.now(UTC).isoformat()),
        ),
        ("POST", PROBES, HYPOTHESIS),
        (
            "POST",
            f"{API}/ledger/ops/{OP}/claim",
            dict(expected_parent_rev=0, golden_sha256=None),
        ),
        ("POST", f"{API}/submissions/check", {}),
        ("POST", f"{API}/submissions/report", {}),
        ("POST", f"{BATCH}/b1/rounds", {"label": "新阶段"}),
        ("POST", f"{BATCH}/b1/ops/{OP}/versions", {"reason": "新版本"}),
        ("POST", BATCH, dict(batch_id="b3", name="第三批", mode="hidden")),
    ]
    for method, path, body in cases:
        result = client.request(method, path, headers=old, json=body)
        assert (
            result.status_code == 409 and result.json()["code"] == "BATCH_READ_ONLY"
        ), (path, result.text)
    assert len(client.get(BATCH, headers=old).json()["items"]) == 2
    reference = client.get(
        f"{API}/submissions/reference/{OP}", headers=old, params={"track": "main"}
    )
    assert (
        reference.status_code == 409 and reference.json()["code"] == "BATCH_READ_ONLY"
    )
    assert client.get(DASH, headers=old).json()["ops"][0]["note"] == "原备注"


def test_mcp_defaults_and_first_batch_rejection(switched):
    client, current, _, _ = switched

    def call(name, **args):
        return client.post(
            "/api/mcp",
            headers={**current, "Accept": "application/json, text/event-stream"},
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": name, "arguments": args},
            },
        ).json()["result"]

    assert call("wf_get_op_overview")["structuredContent"]["batch"]["batch_id"] == "b2"
    assert call("wf_get_op_overview", batch_id="b1")["structuredContent"]["batch"][
        "read_only"
    ]
    assert call("wf_query_probes", batch_id="b1")["structuredContent"]["items"]
    assert not call("wf_reserve_probe", **HYPOTHESIS)["isError"]
    for name, body in [
        ("wf_reserve_probe", HYPOTHESIS),
        ("wf_claim_task", dict(op_slug=OP, expected_parent_rev=0, golden_sha256=None)),
        ("wf_sync_submission", dict(action="report", body={})),
    ]:
        result = call(name, batch_id="b1", **body)
        assert result["isError"] and "BATCH_READ_ONLY" in result["content"][0]["text"]


def test_archived_team_is_skipped_by_board_sync(switched, platform_hub, monkeypatch):
    client, current, old, _ = switched
    _, engine, (a, _) = platform_hub
    seen = []

    def observe(_, p):
        seen.append((p.space_id, p.batch_id))

    monkeypatch.setattr(dashboard, "sync_board", observe)
    expiry = (datetime.now(UTC) + timedelta(hours=2)).isoformat()
    assert client.put(
        f"{DASH}/cookie", headers=current, json=dict(track="main", expires_at=expiry)
    ).is_success
    dashboard.maintenance(engine)
    assert (a[0], "b1") not in seen
    with Session(engine) as db:
        rows = {
            row.batch_id: row
            for row in db.scalars(
                select(Workspace).filter_by(space_id=a[0], team_id=a[1])
            )
        }
        assert rows["b1"].cookie_expiry == {} and rows["b1"].last_warning is None
        assert rows["b2"].cookie_expiry["main"] == expiry and rows["b2"].last_warning
    assert client.get(DASH, headers=old).json()["cookies"][0]["expires_at"] == expiry
