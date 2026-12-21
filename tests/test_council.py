import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, text
from sqlalchemy.orm import Session
from test_council_storage import bind
from test_council_storage import council_db as council_db

from app.auth import Principal, get_principal
from app.db import get_session
from app.main import app
from app.platform import commander
from app.platform.command_center import council_worker
from app.platform.command_center.council_worker import process_one_council
from app.platform.models import CommanderProfile, LlmProvider, OpBucket, OpConfig


@pytest.fixture
def room(council_db, monkeypatch):
    admin, api, owners = council_db
    space = owners[0]["space_id"]
    with Session(admin) as s, s.begin():
        p = LlmProvider(
            space_id=space,
            name="test",
            base_url="https://example.org",
            default_model="synthetic",
            api_key_enc="synthetic",
        )
        s.add(p)
        s.flush()
        s.add(CommanderProfile(space_id=space, name="test", provider_id=p.id))
        s.add(OpConfig(space_id=space, op_slug="test", display_name="Synthetic"))
        s.flush()
        for bucket in ("B1", "B2"):
            s.add(
                OpBucket(
                    space_id=space, op_slug="test", bucket_key=bucket, label=bucket
                )
            )

    def worker_role(conn):
        conn.execute(text("SET LOCAL ROLE apex_hub_worker"))

    event.listen(admin, "begin", worker_role)

    def database():
        with Session(api) as s:
            bind(s, owners[0])
            yield s

    def member():
        return Principal(
            **owners[0],
            agent_id=owners[0]["user_id"],
            auth_method="session",
            scopes=frozenset(["proposals:write"]),
        )

    monkeypatch.setitem(app.dependency_overrides, get_session, database)
    monkeypatch.setitem(app.dependency_overrides, get_principal, member)
    monkeypatch.setattr(commander, "validate_provider_base_url", lambda url, **kw: url)
    monkeypatch.setattr(commander, "decrypt_api_key", lambda _: "test")
    calls = []

    def reply(**kw):
        messages = kw["req_body"]["messages"]
        material = json.loads(messages[-1]["content"].split("\n")[1])
        calls.append(
            dict(
                messages=messages,
                reports=material["受邀顾问意见"],
                agreement=material["已确认个人约定"],
                history=[
                    json.loads(m["content"])
                    for m in messages
                    if m["role"] == "assistant"
                ],
            )
        )
        return "synthetic reply", "hidden", {}, ""

    monkeypatch.setattr(council_worker, "_complete", reply)
    c = TestClient(
        app,
        base_url="http://testserver/api/v1/council/",
        headers={"X-Apex-Requested-With": "web"},
    )
    yield c, lambda: process_one_council(admin), calls, owners
    event.remove(admin, "begin", worker_role)


def setup(c, **topic):
    r = c.post("threads", json=topic)
    assert r.status_code == 200, r.text
    path = "threads/" + r.json()["thread_id"]
    data = c.get("", params=topic)
    assert data.status_code == 200, data.text
    return path, dict(
        evidence=data.json()["evidence"], revision=data.json()["revision"]
    )


def question(v, *roles):
    return dict(
        **v,
        request_id=str(uuid4()),
        participants=roles or ["commander"],
        question="synthetic",
    )


def test_council_handoff(room):
    c, process, calls, owners = room
    path, v = setup(c)
    body = question(v, "supervisor", "probe_analyst", "commander")
    with ThreadPoolExecutor(2) as pool:
        a, b = pool.map(lambda _: c.post(path + "/rounds", json=body), range(2))
    assert a.status_code == b.status_code == 200 and a.json() == b.json()
    assert (
        c.post(path + "/rounds", json=body | dict(question="other")).status_code == 409
    )
    assert c.post(path + "/rounds", json=question(v)).status_code == 409
    assert process()
    data = c.get("").json()["rounds"]
    assert len(data) == 1 and data[0]["status"] == "completed", data
    assert (
        len(calls) == 3
        and len(calls[-1]["reports"]) == 2
        and not any(x["reports"] for x in calls[:2])
    )
    assert [x["姓名"] for x in calls[-1]["reports"]] == ["回声", "知衡"]
    assert "hidden" not in str(data)
    assert c.post(path + "/rounds", json=question(v, "supervisor")).is_success
    assert process() and len(calls[-1]["history"]) == 1
    messages = calls[-1]["messages"]
    assert [x["role"] for x in messages] == ["system", "user", "assistant", "user"]
    assert messages[1]["content"] == body["question"]
    assert "凌峰" in messages[2]["content"]
    owners.reverse()
    assert c.get("").json()["threads"] == []
    assert c.delete(path).status_code == 404
    owners.reverse()
    assert c.delete(path).is_success
    assert not c.get("").json()["rounds"]


def test_council_revision(room):
    c, process, calls, _ = room
    topic = dict(op_slug="test", bucket_key="B1")
    path, v = setup(c, **topic)
    note = dict(**v, note="private", confirmed=True)
    assert c.put(path + "/memory", json=note).is_success
    assert c.put(path + "/memory", json=note).status_code == 409
    assert c.get("", params=topic | dict(bucket_key="B2")).json()["note"] == ""
    assert c.post(path + "/rounds", json=question(v)).status_code == 409
    path, v = setup(c, **topic)
    assert c.post(path + "/rounds", json=question(v)).is_success
    assert (
        process() and calls[-1]["agreement"] == "private" and not calls[-1]["history"]
    )
    assert c.post(path + "/rounds", json=question(v)).is_success
    assert c.put(path + "/memory", json=dict(**v, note="", confirmed=True)).is_success
    assert process() and len(calls) == 1
    assert c.get("", params=topic).json()["rounds"][-1]["status"] == "stale"
    assert c.post(path + "/rounds", json=question(v | dict(revision=2))).is_success
    assert process() and not calls[-1]["agreement"] and not calls[-1]["history"]
    assert "private" not in str(calls[-1]["messages"])


def test_council_late_and_partial(room, monkeypatch):
    c, process, calls, _ = room
    path, v = setup(c)
    rid = c.post(path + "/rounds", json=question(v)).json()["id"]

    def cancel(**kw):
        assert c.post("rounds/" + rid + "/cancel").is_success
        return "late", "", {}, ""

    monkeypatch.setattr(council_worker, "_complete", cancel)
    assert process()
    r = c.get("").json()["rounds"][-1]
    assert r["status"] == "cancelled" and not r["result"]

    def partial(**kw):
        if "回声" in kw["req_body"]["messages"][0]["content"]:
            raise TimeoutError("private data")
        return "test", "", {}, ""

    monkeypatch.setattr(council_worker, "_complete", partial)
    assert c.post(
        path + "/rounds", json=question(v, "commander", "probe_analyst")
    ).is_success
    assert process()
    r = c.get("").json()["rounds"][-1]
    assert r["status"] == "partial" and "private data" not in str(r)


def test_facts_change_during_call(room, council_db, monkeypatch):
    c, process, calls, _ = room
    engine, _, owners = council_db
    topic = dict(op_slug="test", bucket_key="B1")
    path, v = setup(c, **topic)
    assert c.put(
        path + "/memory", json=dict(**v, confirmed=True, note="check dimensions")
    ).is_success
    v["revision"] = 1
    assert c.post(path + "/rounds", json=question(v)).is_success

    def change(**kw):
        with Session(engine) as s, s.begin():
            s.execute(text("RESET ROLE"))
            b = (
                s.query(OpBucket)
                .filter_by(space_id=owners[0]["space_id"], **topic)
                .one()
            )
            b.fail_streak += 1
        return "stale reply", "", {}, ""

    monkeypatch.setattr(council_worker, "_complete", change)
    assert process()
    data = c.get("", params=topic).json()
    assert data["note"] and not data["note_current"]
    assert data["rounds"][0]["status"] == "stale" and not data["rounds"][0]["result"]
    assert c.post(path + "/rounds", json=question(v)).status_code == 409


def test_changed_session_and_revoked_permissions(room, council_db):
    c, process, calls, owners = room
    engine, _, _ = council_db
    assert (
        c.get("", headers={"X-Apex-Council": "old/workspace/session"}).status_code
        == 403
    )
    path, v = setup(c)
    assert c.post(path + "/rounds", json=question(v)).is_success
    with Session(engine) as s, s.begin():
        s.execute(text("RESET ROLE"))
        s.execute(
            text("UPDATE user_memberships SET role='reader' WHERE user_id=:user_id"),
            owners[0],
        )
    assert process() and not calls
    assert c.get("").json()["rounds"][0]["status"] == "cancelled"


def test_history_excerpts_and_new_thread(room):
    c, process, calls, _ = room
    path, v = setup(c)
    for _ in range(5):
        assert c.post(path + "/rounds", json=question(v)).is_success
        assert process()
    assert [t["摘录"] for t in calls[-1]["history"]] == [True, False, False, False]
    path, v = setup(c)
    assert c.post(path + "/rounds", json=question(v)).is_success
    assert process() and not calls[-1]["history"]


def test_private_transport_bounds():
    def request(response, url="https://example.org/v1/chat/completions", **opts):
        return asyncio.run(
            council_worker._request(
                endpoints=[url],
                headers={},
                req_body={},
                transport=httpx.MockTransport(lambda _: response),
                **opts,
            )
        )

    payload = {"choices": [{"message": {"content": "ok"}}]}
    assert request(httpx.Response(200, json=payload))[0] == "ok"
    sse = 'data: {"choices":[{"delta":{"content":"ok"}}]}\n\ndata: [DONE]\n\n'
    assert request(httpx.Response(200, text=sse))[0] == "ok"
    with pytest.raises(ValueError, match="HTTPS"):
        request(None, url="http://example.org")
    with pytest.raises(ValueError, match="too large"):
        request(httpx.Response(200, json=payload), max_bytes=10)

    class Slow(httpx.AsyncByteStream):
        async def __aiter__(self):
            for _ in range(20):
                yield b" "
                await asyncio.sleep(0.01)

    with pytest.raises(TimeoutError):
        request(
            httpx.Response(
                200, headers={"content-type": "application/json"}, stream=Slow()
            ),
            timeout_s=0.05,
        )
