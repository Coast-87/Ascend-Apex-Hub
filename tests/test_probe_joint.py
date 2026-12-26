"""End-to-end synthetic Hub protocol, adapter, review and evidence tests."""

import json
import sys
from concurrent.futures import ThreadPoolExecutor

import pytest
from test_probe_protocol import URL, cmd, permit, plan, request
from test_probe_protocol import env as env
from test_probe_protocol import measured_plan as measured_plan

from clients import apex_probe_runner as runner


def offer():
    return dict(
        protocol_version="2",
        evidence_version="1",
        op_slug="demo",
        probe_kind="shape_bisect",
        problem_types=["P1"],
        capabilities=["trace"],
        materials=["fixture"],
        routes=["offline"],
        environments=["sim"],
    )


def begin(post, actor, d):
    post(d)
    post(permit(d, actor))
    reservation = post(request(d), 1)
    return d, reservation


def decision(d, key, **changes):
    return {
        **cmd(
            d,
            "review_claim",
            claim_id=key,
            claim_revision=1,
            question_id=key,
            acceptance="accepted",
            verdict="confirmed",
            value_state="VALUE",
            grade="B",
            reason="checked",
            details={"attribute": key},
        ),
        **changes,
    }


def test_adapter_and_review(env, tmp_path, monkeypatch, measured_plan):
    c, post, h, _, _, actor, _ = env
    d, r = begin(post, actor, measured_plan())
    a = offer()
    for k in ["problem_types", "capabilities", "materials", "routes", "environments"]:
        assert not c.post(
            URL + "/offers", headers=h(1), json=dict(a, **{k: ["P3"]})
        ).json()["items"]
    assert not c.post(URL + "/offers", headers=h(), json=a).json()["items"]
    assert (
        c.post(URL + "/offers", headers=h(1), json=dict(a, unexpected=1)).status_code
        == 422
    )
    item = c.post(URL + "/offers", headers=h(1), json=a).json()["items"][0]
    pickup = {
        **a,
        **{k: item[k] for k in ("attempt_id", "task_id", "revision", "offer")},
    }
    assert (
        c.post(
            URL + "/pickup", headers=h(1), json=dict(pickup, offer="other")
        ).status_code
        == 409
    )
    script = tmp_path / "fixture.py"
    count = tmp_path / "calls"
    script.write_text(
        """import json,sys
d=json.load(sys.stdin)
assert d["plan"]["execution_mode"]=="device_measurement"
with open(sys.argv[1],"a") as f:f.write("x")
print(json.dumps({"evidence_version":"1","observations":[dict(observation_id="rank-1",question_ids=["rank"],measured_at="2023-01-01T00:00:00Z",value=3,unit="axes",window="warm",version="A",hit="yes")]}))
""",
        encoding="utf-8",
    )
    config = tmp_path / "cfg.json"
    a.pop("op_slug")
    a.pop("probe_kind")
    config.write_text(
        json.dumps(
            {
                "demo": {
                    "shape_bisect": dict(
                        a, argv=[sys.executable, str(script), str(count)]
                    )
                }
            }
        )
    )

    class Client:
        lost = False

        def request_json(self, method, url, payload):
            response = c.post(url, json=payload, headers=h(1))
            assert response.status_code == 200, response.text
            if url.endswith("/report") and not self.lost:
                self.lost = True
                raise runner.EdgeError("disconnect", "lost", retryable=True)
            return response.json()

    monkeypatch.setattr(runner.time, "sleep", lambda _: None)
    client = Client()
    assert runner.run_one(client, runner.read_adapters(config), timeout=5)
    assert not runner.run_one(client, runner.read_adapters(config), timeout=5)
    assert count.read_text() == "x" and client.lost
    # Reusing an authentic receipt id must not authenticate a new reading.
    extra = cmd(
        d,
        "observation",
        observation_id="late",
        question_ids=["rank"],
        request_id=item["request_id"],
        attempt_id=item["attempt_id"],
        source="local-" + item["attempt_id"],
        measured_at="2023-01-01T00:00:00Z",
        value=4,
        unit="axes",
        window="warm",
        version="A",
        hit="yes",
    )
    assert "OBSERVATION_NOT_IN_RECEIPT" in str(post(extra, 1, 409))
    assert c.post(URL + "/pickup", headers=h(1), json=pickup).status_code == 409
    post(
        cmd(
            d,
            "claim_record",
            claim_id="rank",
            question_id="rank",
            claim_revision=1,
            value="3",
            observation_ids=["rank-1"],
            conditions="small",
        ),
        1,
    )
    review = decision(d, "rank", grade="A")
    post(review, 1, 403)
    assert post(dict(review, dry_run=True))["dry_run"]
    path = URL + "/" + d["task_id"]
    assert c.get(path, headers=h()).json()["review"]["status"] == "pending"
    with ThreadPoolExecutor(2) as pool:
        res = list(
            pool.map(
                lambda x: c.post(URL, headers=h(), json=dict(review, reason=x)),
                ["x", "y"],
            )
        )
    assert sorted(x.status_code for x in res) == [200, 409]
    status = c.get(path, headers=h()).json()["review"]
    assert status["confirmed"] == ["rank"] and status["remaining"] == ["dtype"]
    post(dict(review, acceptance="withdrawn", reason="new contrary evidence"))
    assert not c.get(path, headers=h()).json()["review"]["confirmed"]


def test_consensus_ranges_and_unresolved(env):
    c, post, h, *_ = env
    d = plan("historical_import")
    qs = d["brief"]["questions"]
    qs.append(dict(qs[0], question_id="count", attribute="count"))
    post(d)
    post(
        cmd(
            d,
            "observation",
            observation_id="a",
            question_ids=["rank", "count"],
            measured_at="2023-01-01T00:00:00Z",
            source="source1",
            value=3,
            unit="axes",
            window="warm",
            version="A",
            hit="yes",
        )
    )
    for k, v in [("rank", "3"), ("count", "2..4"), ("dtype", None)]:
        post(
            cmd(
                d,
                "claim_record",
                claim_id=k,
                claim_revision=1,
                question_id=k,
                observation_ids=["a"] if v else [],
                value=v,
                unknown=None if v else "not measured",
                conditions="small",
            )
        )
    doc = decision(d, "rank")
    for bad in ([], [{"rank": "3"}, {"rank": "4"}], [{"other": "3"}]):
        post(dict(doc, solutions=bad), code=409)
    solutions = [{"rank": "3", "count": "2"}, {"rank": "3", "count": "4"}]
    post(dict(doc, solutions=solutions, relaxed_solutions=[{"rank": "4"}]), code=409)
    doc = dict(doc, solutions=solutions, relaxed_solutions=solutions)
    post(doc)
    assert post(doc)["replayed"]
    post(decision(d, "count", verdict="range", interval=[4, 2]), code=409)
    post(decision(d, "count", verdict="range", interval=[2, 4]))
    post(
        decision(
            d,
            "dtype",
            verdict="unknown",
            acceptance="returned",
            grade="UNKNOWN",
            value_state="UNTESTED",
        )
    )
    status = c.get(URL + "/" + d["task_id"], headers=h()).json()["review"]
    assert status == dict(
        confirmed=["rank"],
        resolved=["count", "rank"],
        remaining=["dtype"],
        status="partial",
    )
    post(
        cmd(
            d,
            "claim_record",
            claim_id="dtype",
            question_id="dtype",
            claim_revision=2,
            observation_ids=[],
            unknown="not identifiable",
            conditions="small",
        )
    )
    post(
        decision(
            d,
            "dtype",
            claim_revision=2,
            verdict="unknown",
            grade="UNKNOWN",
            value_state="UNKNOWN",
        )
    )
    status = c.get(URL + "/" + d["task_id"], headers=h()).json()["review"]
    assert status["status"] == "accepted" and status["confirmed"] == ["rank"]


def test_failed_attempt_can_resolve_unknown_without_confirmation(env, measured_plan):
    c, post, h, _, _, actor, _ = env
    d, r = begin(post, actor, measured_plan())
    post(cmd(d, "claim", attempt_id=r["attempt_id"]), 1)
    report = cmd(
        d,
        "failed",
        attempt_id=r["attempt_id"],
        evidence_version="1",
        receipt="failed-once",
        execution="failed",
        failure="timeout",
        observations=[],
    )
    del report["action"]
    assert c.post(URL + "/report", headers=h(1), json=report).status_code == 200
    assert (
        c.post(
            URL + "/report", headers=h(1), json=dict(report, receipt="fake")
        ).status_code
        == 409
    )
    post(
        cmd(
            d,
            "claim_record",
            claim_id="rank",
            question_id="rank",
            claim_revision=1,
            unknown="no timing",
            observation_ids=[],
            conditions="small",
        )
    )
    res = post(
        decision(
            d,
            "rank",
            verdict="unknown",
            grade="UNKNOWN",
            value_state="UNKNOWN",
            failure_attempt=r["attempt_id"],
        )
    )
    assert res["execution"] == "failed" and res["acceptance"] == "accepted"
    assert (
        c.get(URL + "/" + d["task_id"], headers=h()).json()["review"]["confirmed"] == []
    )


@pytest.mark.parametrize(
    "result",
    [
        "{}",
        '{"score": NaN}',
        '{"facts":[]}',
        '{"unknown":1}',
        '{"vis_times":[Infinity]}',
    ],
)
def test_legacy_rejects_invalid_result(monkeypatch, result):
    from types import SimpleNamespace

    def fake(argv, **kwargs):
        assert set(json.loads(kwargs["input"])) == {
            "task_id",
            "probe_id",
            "op_slug",
            "probe_kind",
            "target_signature",
            "goal",
            "hypothesis",
            "abort_rule",
        }
        return SimpleNamespace(stdout=result)

    monkeypatch.setattr(runner.subprocess, "run", fake)
    d = plan()
    assert (
        runner.measure(
            ["synthetic"],
            dict(
                d["brief"],
                id=d["task_id"],
                op_slug="demo",
                hypothesis="test",
                result=dict(probe=d["brief"], probe_id="id"),
            ),
            timeout=1,
        )["status"]
        == "failed"
    )


def test_mcp_preview_and_read_do_not_create_attempts(env):
    from test_platform_refactor import (
        _extract_mcp_tool_payload,
        _parse_mcp_rpc_response,
    )

    c, post, h, engine, space, actor, clock = env
    d = plan("review_only")

    def invoke(tool, args):
        resp = c.post(
            "/api/mcp",
            headers={**h(), "Accept": "application/json, text/event-stream"},
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": tool, "arguments": args},
            },
        )
        assert resp.status_code == 200, resp.text
        return _extract_mcp_tool_payload(_parse_mcp_rpc_response(resp))

    args = dict(
        op_slug="demo", target_signature="panel", protocol=dict(d, action="preview")
    )
    assert not invoke("wf_reserve_probe", args)["executable"]
    post(d)
    out = invoke("wf_query_probes", dict(protocol_task_id=d["task_id"]))
    assert out["ok"] and len(out["events"]) == 1


def test_multi_question_handoff_keeps_receipts_and_scope(env):
    from test_research import handoff

    c, _, h, *_ = env
    raw = handoff()
    del raw["summary"]["question_id"]
    raw["summary"]["question_ids"] = ["width", "rank"]
    raw["tables"]["conclusions"][0]["question_id"] = "width"
    raw["tables"]["conclusions"].append(
        dict(
            conclusion_id="r",
            scope="case1",
            claim="rank",
            question_id="rank",
            observation_ids="0",
            value="UNKNOWN",
        )
    )
    for o in raw["tables"]["observations"]:
        o["question_ids"] = ["width", "rank"]
        o["submission_id"] = "single"
    for dry in [True, False, False]:
        res = c.post(
            "/api/v1/probes/research/handoff", headers=h(), json=dict(raw, dry_run=dry)
        )
        assert res.status_code == 200, res.text
        out = res.json()
        assert out["audit"]["distinct_receipts"] == 1
        assert out["audit"]["counts"]["question"] == 2
    assert not out["new"]
    raw["tables"]["observations"][0]["question_ids"] = ["width"]
    out = c.post(
        "/api/v1/probes/research/handoff", headers=h(), json=dict(raw, dry_run=True)
    ).json()
    assert out["audit"]["counts"]["quarantine"] == 1


def test_no_unbound_side_effects(env):
    c, _, h, *_ = env
    body = dict(
        op_slug="demo",
        probe_kind="shape_bisect",
        target_signature="same",
        score=50,
        conclusion="suggestion",
        raw_metrics={"headroom_map": [], "bucket_weights": {"all": 1}},
    )
    url = "/api/v1/probes/"
    assert (
        c.post(
            url + "facts",
            headers=h(1),
            json={"op_slug": "demo", "status": "other", "fact_text": "unchecked"},
        ).status_code
        == 422
    )
    assert c.post(url + "complete", headers=h(1), json=body).status_code == 403
    reserved = c.post(
        url + "reserve",
        headers=h(1),
        json={k: body[k] for k in ("op_slug", "probe_kind", "target_signature")},
    ).json()
    imported = c.post(url + "complete", headers=h(), json=body).json()
    assert imported["probe"]["id"] != reserved["probe"]["id"]
    assert imported["facts"] == [] and imported["auto_fulfilled_directives"] == []
    assert imported["acceptance"] == "pending"


def test_legacy_timeout_and_empty_template(monkeypatch):
    from subprocess import TimeoutExpired

    from app.errors import ApiError
    from app.platform import workflow

    def timeout(*args, **kwargs):
        raise TimeoutExpired("fixture", 1)

    monkeypatch.setattr(runner.subprocess, "run", timeout)
    b = plan()["brief"]
    task = dict(
        b, id="t", op_slug="demo", hypothesis="test", result=dict(probe=b, probe_id="a")
    )
    assert runner.measure(["synthetic"], task, timeout=1)["status"] == "failed"
    with pytest.raises(ApiError) as failure:
        workflow.submit_probe_only(
            None,
            None,
            user_id=None,
            actor_name="sample",
            agent_id="sample",
            op_slug="sample",
            base_rev=1,
            xray_spec={"bucket_key": "old"},
        )
    assert failure.value.code == "EMPTY_DIFF_PATCH"


def test_no_adapter_downgrade():
    calls = []

    class Old:
        def request_json(self, method, url, body):
            calls.append(url)
            return {"items": []}

    a = offer()
    with pytest.raises(ValueError, match="V2"):
        runner.run_one(
            Old(), {("demo", "shape_bisect"): dict(a, argv=[sys.executable])}, timeout=1
        )
    assert calls == [URL + "/offers"]


def test_legacy_report_does_not_publish_or_tune(env):
    from sqlalchemy import select
    from sqlalchemy.orm import Session

    from app.platform.commander import auto_fulfill_directives
    from app.platform.models import CommanderDirective, OpConfig, OpState, ProbeFact

    c, _, h, engine, space, *_ = env
    with Session(engine) as db, db.begin():
        db.add(
            OpConfig(
                space_id=space,
                op_slug="demo",
                problem_id="1",
                display_name="demo",
                bench_profile_json={"bucket_weights": {"x": 1}},
            )
        )
        db.add(
            OpState(
                space_id=space,
                op_slug="demo",
                dossier_json={"headroom_map": ["original"]},
            )
        )
        dr = CommanderDirective(
            space_id=space,
            op_slug="demo",
            title="sample",
            directive_kind="REQUEST_PROBE",
            status="active",
            source="human_captain",
            risk_level="low",
        )
        db.add(dr)
        db.flush()
        assert not auto_fulfill_directives(
            db, space, op_slug="demo", directive_ids=[dr.id]
        )
        assert dr.status == "active"
    reply = c.post(
        "/api/v1/probes/complete",
        headers=h(),
        json=dict(
            op_slug="demo",
            probe_kind="shape_bisect",
            target_signature="same",
            score=85,
            conclusion="free text",
            facts=[{"fact_text": "unchecked"}],
            raw_metrics={
                "headroom_map": ["new"],
                "bucket_weights": {"y": 5},
                "w_bi_ratio": 2,
            },
        ),
    )
    assert reply.status_code == 200, reply.text
    with Session(engine) as db:
        assert db.scalar(
            select(OpConfig).where(OpConfig.space_id == space)
        ).bench_profile_json == {"bucket_weights": {"x": 1}}
        assert db.scalar(
            select(OpState).where(OpState.space_id == space)
        ).dossier_json == {"headroom_map": ["original"]}
        assert db.scalar(select(ProbeFact).where(ProbeFact.space_id == space)) is None


def test_dependency_requires_fresh_claim_after_correction(env):
    c, post, h, *_ = env
    d = plan("historical_import")
    post(d)
    post(
        cmd(
            d,
            "observation",
            observation_id="o",
            question_ids=["rank", "dtype"],
            source="archive",
            measured_at="2023-01-01T00:00:00Z",
            value=3,
            unit="axes",
            window="warm",
            version="A",
            hit="yes",
        )
    )

    def record(k, rev):
        post(
            cmd(
                d,
                "claim_record",
                question_id=k,
                claim_id=k,
                claim_revision=rev,
                conditions="small",
                value="3",
                observation_ids=["o"],
                dependencies=["rank"] if k == "dtype" else [],
            )
        )

    record("rank", 1)
    post(decision(d, "rank"))
    record("dtype", 1)
    record("rank", 2)
    parent = post(decision(d, "rank", claim_revision=2))
    post(decision(d, "dtype"), code=409)
    record("dtype", 2)
    child = post(decision(d, "dtype", claim_revision=2))
    assert child["dependencies"] == [parent["entry_id"]]
    path = URL + "/" + d["task_id"]
    assert c.get(path, headers=h()).json()["review"]["confirmed"] == ["dtype", "rank"]
    post(
        decision(
            d,
            "rank",
            claim_revision=2,
            acceptance="withdrawn",
            reason="source invalidated",
        )
    )
    assert not c.get(path, headers=h()).json()["review"]["confirmed"]


@pytest.mark.parametrize(
    "fault",
    [
        "pickup",
        "required",
        "hit",
        "missing",
        "timestamp",
        "questions",
        "rejected",
        "future",
    ],
)
def test_v2_invalid_pickup_or_evidence_closes_claim(
    env, monkeypatch, fault, measured_plan
):
    from types import SimpleNamespace
    from uuid import UUID

    from sqlalchemy.orm import Session

    from app.platform.models import ProbeAttempt

    c, post, h, engine, _, actor, _ = env
    _, reservation = begin(post, actor, measured_plan())
    adapter = offer()
    calls = []
    reports = []

    class Client:
        def request_json(self, method, url, body):
            if url.endswith("/report"):
                reports.append(body)
                if fault == "rejected" and body["execution"] == "success":
                    # Simulate the server refusing a newer/unsupported result shape.
                    bad = c.post(url, headers=h(1), json=dict(body, unknown="x"))
                    assert bad.status_code == 422
                    raise runner.EdgeError("validation", status_code=422)
            response = c.post(url, json=body, headers=h(1))
            if fault == "future" and body.get("execution") == "success":
                assert (
                    response.status_code == 409
                    and response.json()["code"] == "FUTURE_OBSERVATION"
                )
                raise runner.EdgeError(
                    response.json()["code"], status_code=response.status_code
                )
            assert response.status_code == 200, response.text
            doc = response.json()
            if fault == "pickup" and url.endswith("/pickup"):
                doc.pop("plan")
            return doc

    def fake_run(*args, **kwargs):
        calls.append(1)
        obs = dict(
            observation_id="rank",
            question_ids=["rank"],
            measured_at="2023-01-01T00:00:00Z",
            value=3,
            unit="axes",
            window="warm",
            version="A",
            hit="yes",
        )
        if fault == "required":
            del obs["window"]
        elif fault == "hit":
            obs["hit"] = "maybe"
        elif fault == "missing":
            obs["missing_reason"] = "cannot be combined"
        elif fault == "timestamp":
            obs["measured_at"] = "2024-01-01"
        elif fault == "future":
            obs["measured_at"] = "2099-01-01T00:00:00Z"
        elif fault == "questions":
            obs["question_ids"] = ["unrequested"]
        return SimpleNamespace(
            stdout=json.dumps(dict(evidence_version="1", observations=[obs]))
        )

    monkeypatch.setattr(runner.subprocess, "run", fake_run)
    config = dict(adapter, argv=["synthetic"])
    assert runner._run_v2(
        Client(), adapter["op_slug"], adapter["probe_kind"], config, 1
    )
    assert len(calls) == (0 if fault == "pickup" else 1)
    assert [r["execution"] for r in reports] == (
        ["success", "failed"] if fault in ("rejected", "future") else ["failed"]
    )
    assert len({r["receipt"] for r in reports}) == 1 and not reports[-1]["observations"]
    with Session(engine) as db:
        assert db.get(ProbeAttempt, UUID(reservation["attempt_id"])).state == "consumed"
