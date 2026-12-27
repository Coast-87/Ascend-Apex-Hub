"""Synthetic, isolated cases for the shared evidence and scoring protocol."""

from copy import deepcopy
from types import SimpleNamespace

import pytest
from test_platform_refactor import (
    _extract_mcp_tool_payload,
    _parse_mcp_rpc_response,
)
from test_platform_refactor import platform_hub as platform_hub

from app.platform.research import scoring as s
from app.platform.research.handoff import convert
from app.platform.research.index import connected, consensus, graph, render
from app.platform.research.schema import Entry, Handoff, Lookup

URL = "/api/v1/probes/research/"
SCOPE = dict(
    platform="synthetic", competition_id="demo", problem_id="1", op_slug="demo"
)
T = "2025-01-01T00:00:00Z"
T1 = "2025-01-02T00:00:00Z"
T2 = "2025-01-03T00:00:00Z"
RULE = dict(
    rule_id="r",
    formula="log",
    base=1.5,
    cap=100,
    factor=1,
    bonus=0,
    total_cases=50,
    equal_weight=True,
    source="fixture",
    status="historical",
    public_ids=["one"],
    decimals=2,
)
SEG = dict(
    architecture="arm",
    era="epoch",
    window=[41, 80],
    model="M1",
    model_version="v1",
    score_band="mid",
    panel_hash="fixture",
    weights_ref="w",
)
XP = dict(
    anchor_id="a",
    toolchain="c",
    runner_hash="runner",
    batch_id="b",
    direction="forward",
    statistic="median",
    device="device",
    kernel_hash="kernel",
    host_hash="host",
    launch_count=80,
    **SEG,
)


def item(key, kind, data=None, at=T, **kw):
    return dict(id=key, kind=kind, data=data or {}, available_at=at, **kw)


def calc(key, op, inputs, data=None, at=T):
    kind = {"feedback": "feedback", "forecast": "prediction"}.get(op, "calculation")
    return item(key, kind, data, at=at, operation=op, inputs=inputs)


def snapshot(key, score=60, at=T):
    return item(
        key,
        "snapshot",
        dict(
            version_hash=key,
            submission_id="s" + key,
            submission_type="ordinary",
            rule_id="r",
            observed_at=at,
            actual_score=score,
            tbest_snapshot_id="tb",
            testset_id="panel",
            points=[dict(id="one", latency_us=3, tbest_us=2)],
        ),
        at,
        depends_on=["r"],
        execution="success",
        validity="valid",
    )


def panel():
    return [
        item("r", "rule", RULE),
        snapshot("base"),
        item(
            "x",
            "experiment",
            dict(XP, times={"one": 3}, version_hash="base"),
            validity="valid",
            execution="success",
        ),
        item(
            "y",
            "experiment",
            dict(XP, times={"one": 2}, version_hash="cand"),
            validity="valid",
            execution="success",
        ),
    ]


def prediction(key="p", model="M1"):
    return calc(
        key,
        "forecast",
        dict(rule="r", baseline="base", before="x", after="y"),
        dict(
            SEG,
            model=model,
            baseline_hash="base",
            candidate_hash="cand",
            anchor_id="a",
            kind="replay",
            data_cutoff=T1,
            mapping=[dict(id="one", reference_us=3, tbest_us=2, weight=1)],
        ),
        T1,
    )


def post(client, headers, entries, scope=SCOPE, **kw):
    return client.post(
        URL + "entries", headers=headers, json=dict(scope=scope, entries=entries, **kw)
    )


def read(client, headers, scope=SCOPE, **kw):
    r = client.post(URL + "query", headers=headers, json=dict(scope=scope, **kw))
    assert r.status_code == 200, r.text
    return r.json()


def test_scope_replay_trace_withdrawal(platform_hub):
    client, _, teams = platform_hub
    headers = teams[0][2]
    chain = panel() + [
        calc("split", "public_hidden_split", dict(rule="r", snapshot="base")),
        prediction(),
        prediction("zero", "M0"),
        prediction("shift", "M2"),
        snapshot("cand", 57, T2),
        calc(
            "f",
            "feedback",
            dict(prediction="p", baseline="base", candidate="cand"),
            at=T2,
        ),
        calc("why", "explain_error", dict(feedback="f"), dict(bounds={"E03": 1}), T2),
    ]
    assert post(client, headers, chain, dry_run=True).json()["new"] == len(chain)
    assert not read(client, headers)["items"]
    reply = post(client, headers, chain)
    assert reply.status_code == 200, reply.text
    results = reply.json()["results"]
    assert results["split"]["hidden_remainder"] == pytest.approx(59)
    assert results["p"]["delta_estimate"] == pytest.approx(50)
    assert results["zero"]["delta_estimate"] == 0
    assert results["shift"]["delta_estimate"] == pytest.approx(50)
    assert results["f"]["direction_match"] is False
    assert results["why"]["E10_min_unexplained"] == pytest.approx(52)
    assert post(client, headers, chain).json()["duplicates"] == len(chain)
    assert not read(client, teams[1][2])["items"]
    for field in SCOPE:
        other = dict(SCOPE, **{field: "another"})
        assert not read(client, headers, other)["items"]
        assert post(client, headers, [chain[-1]], scope=other).status_code == 422
    assert (
        post(
            client, headers, [item("unique", "question"), item("r", "rule", {})]
        ).status_code
        == 409
    )
    assert read(client, headers)["total"] == len(chain)
    assert read(client, headers, as_of=T1)["summary"]["version_pairs"] == 0
    revision = item(
        "withdraw",
        "revision",
        {"action": "withdraw"},
        T2,
        supersedes="r",
        reason="fixture",
    )
    assert post(client, headers, [revision]).status_code == 200
    res = read(client, headers, view="evidence_trace", entry_id="r", level=3)
    by_id = {i["id"]: i for i in res["items"]}
    assert by_id["r"]["applicability"] == "withdrawn"
    assert by_id["p"]["applicability"] == "review"
    assert by_id["p"]["result"] == results["p"]
    assert by_id["f"]["applicability"] == "review"
    assert "x" not in by_id
    assert (
        read(client, headers, as_of=T1, view="prediction_review")["items"][0][
            "applicability"
        ]
        == "current"
    )
    assert post(
        client,
        headers,
        [calc("blocked", "score_snapshot", dict(rule="r", snapshot="base"), at=T2)],
    ).json()["results"]["blocked"]["missing"]


def test_private_evidence_mcp_and_conflict(platform_hub):
    client, _, teams = platform_hub
    _, _, h, token = teams[0]
    entries = [
        item(
            "ref",
            "evidence",
            dict(approved_ref="opaque", artifact_hash="do-not-expose"),
            restricted=True,
            execution="success",
            validity="valid",
        )
    ]
    for k, v in (("ca", 0), ("cb", 1)):
        entries.append(
            item(
                k,
                "claim",
                {"value": v},
                subject="public:1",
                attribute="size",
                grade="B",
                verdict="confirmed",
                value_state="VALUE",
                supports=["ref"],
            )
        )
    res = post(client, h, entries)
    assert res.status_code == 200, res.text
    q = read(client, h, level=3)
    assert q["summary"]["conflicts"] == 2
    assert "do-not-expose" not in str(q)
    assert (
        post(
            client,
            h,
            [
                item(
                    "bad",
                    "evidence",
                    dict(approved_ref="opaque", source_ref="secret"),
                    restricted=True,
                )
            ],
        ).status_code
        == 422
    )
    rpc = client.post(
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
                "arguments": {"research": {"scope": SCOPE, "level": 3}},
            },
        },
    )
    body = _extract_mcp_tool_payload(_parse_mcp_rpc_response(rpc))
    assert body["summary"] == q["summary"]
    assert "do-not-expose" not in str(body)


def test_repeated_source_calibration_and_panels(platform_hub):
    client, _, teams = platform_hub
    h = teams[0][2]
    bad = prediction("bad")
    bad["data"]["calibration_required"] = True
    mismatch = prediction("wrong")
    mismatch["data"]["window"] = [1, 40]
    entries = panel() + [
        bad,
        mismatch,
        item(
            "other",
            "experiment",
            dict(XP, times={"one": 1}, device="another", version_hash="cand"),
        ),
        calc("cross", "compare_versions", dict(baseline="x", candidate="other")),
        calc("same", "compare_versions", dict(baseline="x", candidate="y")),
        calc("split", "score_snapshot", dict(rule="r", snapshot="base")),
        calc("pt", "score_point", dict(rule="r"), dict(latency_us=1, tbest_us=2)),
        calc(
            "sensitivity",
            "score_sensitivity",
            dict(rule="r"),
            dict(score=70, share=0.2, reductions=[0.02], target=85),
        ),
    ]
    result = post(client, h, entries).json()["results"]
    assert result["bad"]["missing"] == ["calibration_ref"]
    assert result["wrong"]["missing"]
    assert result["cross"]["status"] == "不可比"
    assert result["same"]["time_delta_us"] == -1
    assert result["pt"]["score"] == 100
    assert result["sensitivity"]["max_gain"] == 6


def handoff():
    return dict(
        scope=SCOPE,
        summary=dict(
            operator="demo",
            question_id="q",
            batch_id="batch",
            source_map={"receipt": "redacted"},
            protocol_version="1.0",
            future_field=42,
        ),
        available_at=T1,
        tables={
            "costs": [
                dict(
                    request_id=str(i),
                    execution="成功" if i < 4 else "失败",
                    observation_id=str(i),
                )
                for i in range(5)
            ],
            "observations": [
                dict(
                    observation_id=str(i),
                    source_id="receipt",
                    execution="成功",
                    validity="有效",
                    submission_id=str(i),
                    version_hash="same",
                    observed_at=T,
                )
                for i in range(4)
            ],
            "conclusions": [
                dict(
                    conclusion_id="c",
                    claim="width",
                    scope="case1",
                    grade="B",
                    verdict="范围确认",
                    value="4B",
                    observation_ids="0;1",
                )
            ],
        },
    )


def test_handoff_migration_and_roles(platform_hub):
    client, _, teams = platform_hub
    h = teams[0][2]
    raw = handoff()
    for dry_run in (True, False, False):
        response = client.post(
            URL + "handoff", headers=h, json=dict(raw, dry_run=dry_run)
        )
        assert response.status_code == 200, response.text
        audit = response.json()["audit"]
        assert audit["counts"]["request"] == 5
        assert audit["distinct_receipts"] == 4
        assert audit["distinct_versions"] == 1
    assert not response.json()["new"]
    for role in ("probe", "planning", "optimization"):
        assert read(client, h, role=role, view="handoff")["items"]
    claims = [
        x for x in read(client, h, view="case_profile")["items"] if x["kind"] == "claim"
    ]
    assert len(claims) == 1 and claims[0]["summary"]["value"] == "4B"


def test_missing_identity_and_multi_solution():
    raw = handoff()
    del raw["summary"]["question_id"]
    assert convert(Handoff(**raw)).entries[0].kind == "quarantine"
    assert consensus(
        [{"width": 4, "dtype": "f32"}, {"width": 4, "dtype": "i32", "extra": 0}]
    ) == {"width": 4}
    assert not consensus([{"x": 0}, {"x": False}])


def test_stale_dependencies_do_not_touch_independent_dimensions():
    records = [
        item("input", "observation", context={"testset": "p"}),
        item("route", "experiment", context={"host": "h"}),
        item("decision", "decision", depends_on=["route"]),
    ]
    entries = {r["id"]: Entry(**r) for r in records}
    states, _ = graph(entries, {"testset": "p", "host": "different"})
    assert states == {"route": "historical", "decision": "review"}
    assert connected(entries, "decision") == {"decision", "route"}


@pytest.mark.parametrize(
    "ratio,expected", [(0.5, 100), (1, 100), (1.5, 50), (2, 36.91), (1000, 5.54)]
)
def test_log_fixture(ratio, expected):
    assert s.score_point(ratio, 1, RULE) == pytest.approx(expected, abs=0.01)


def test_disjoint_groups_and_feedback_zero():
    g = dict(members=["1"], basis="verified", hit=True, weight=0.4, mean_delta=5)
    assert s.group_contribution([g])["delta_estimate"] is None
    assert s.group_contribution([g, g])["missing"]
    assert s.feedback({"delta_estimate": 1}, 60, 60)["recovery_pct"] is None


def test_temporal_holdout_and_m0():
    rows = [
        dict(
            SEG,
            scope="s",
            rule_id="r",
            baseline_hash="base",
            candidate_hash=str(i),
            delta_estimate=1,
            actual_delta=2,
            data_cutoff=f"2025-01-0{i}T00:00:00Z",
            available_at=f"2025-01-0{i}T01:00:00Z",
        )
        for i in range(1, 6)
    ]
    fit = s.calibrate(rows, rows[3])
    assert fit["n"] == 3 and fit["slope"] == 2
    assert s.backtest(rows)["m0_mae"] == 2
    assert s.backtest(rows + [rows[-1]])["missing"]
    dirty = deepcopy(rows)
    dirty[0]["available_at"] = T
    with pytest.raises(ValueError):
        s.backtest(dirty)


def test_unavailable_evidence_cannot_outvote_valid_claims():
    supports = [item("s1", "observation"), item("s2", "observation")]
    claims = [
        item(
            "c" + str(i),
            "claim",
            {"value": i},
            supports=["s" + str(i)],
            subject="p",
            attribute="width",
            grade="B",
            verdict="confirmed",
            value_state="VALUE",
        )
        for i in (1, 2)
    ]
    rev = item(
        "rev",
        "revision",
        {"action": "withdraw"},
        T1,
        supersedes="s1",
        reason="correction",
    )
    records = {r["id"]: Entry(**r) for r in supports + claims + [rev]}
    state, conflicts = graph(records, {})
    assert state["c1"] == "review" and "c2" not in state and not conflicts


def test_restricted_archive_is_not_saved_in_quarantine():
    raw = handoff()
    raw["tables"]["observations"][0].update(restricted=True, secret="internal")
    for missing in (False, True):
        if missing:
            del raw["summary"]["question_id"]
        with pytest.raises(ValueError):
            convert(Handoff(**raw))


def test_real_ledger_binding_and_rls(platform_hub, monkeypatch):
    from datetime import datetime, timezone

    from sqlalchemy.orm import Session

    from app.admin import issue_token
    from app.platform.models import JudgeSubmission, OpConfig, ProbeRecord

    client, admin, teams = platform_hub
    sid, tid, h, _ = teams[0]
    with Session(admin) as db, db.begin():
        db.add(
            OpConfig(space_id=sid, op_slug="demo", display_name="Demo", problem_id="1")
        )
        sub = JudgeSubmission(
            space_id=sid,
            op_slug="demo",
            submission_id="synthetic",
            target_kind="probe",
            action="probe",
            queue_status="completed",
            status="Pass",
            score=61,
            vis_times_json={"one": 3},
            best_times_json={"one": 2},
            reported_at=datetime(2024, 1, 1, tzinfo=timezone.utc),
        )
        db.add(sub)
        db.flush()
        r = ProbeRecord(
            space_id=sid,
            op_slug="demo",
            judge_submission_id=sub.id,
            submission_id="synthetic",
            score=61,
            status="completed",
            vis_times_json={"one": 3},
            target_signature="test",
            raw_metrics_json={"_judge_sample": True},
        )
        db.add(r)
        db.flush()
        rid = str(r.id)
        agent, token = issue_token(
            db, sid, tid, ["knowledge:read", "proposals:write"], label="contributor"
        )
        writer, write_only = issue_token(
            db, sid, tid, ["proposals:write"], label="write-only"
        )
    from material_fixtures import enroll

    enroll(sid, agent, writer)
    member = {"Authorization": "Bearer " + token}
    monkeypatch.setenv("APEX_RESEARCH_PLATFORM", "synthetic")
    monkeypatch.setenv("APEX_RESEARCH_COMPETITION_ID", "demo")
    snap = item(
        "linked", "snapshot", dict(probe_record_id=rid, rule_id="r"), depends_on=["r"]
    )
    entries = [item("r", "rule", RULE), snap]
    assert (
        post(client, {"Authorization": "Bearer " + write_only}, entries).status_code
        == 403
    )
    for status in ("verified", "已验证"):
        res = post(client, member, [item("r", "rule", dict(RULE, status=status))])
        assert res.status_code in (403, 422)
    for k in SCOPE:
        assert (
            post(client, h, entries, scope=dict(SCOPE, **{k: "other"})).status_code
            == 422
        )
    assert (
        post(
            client,
            h,
            [entries[0], dict(snap, data=dict(snap["data"], version_hash="untrusted"))],
        ).status_code
        == 422
    )
    assert post(client, h, entries).status_code == 200
    view = read(client, h, level=3)
    linked = next(x for x in view["items"] if x["id"] == "linked")
    assert linked["record"]["data"]["actual_score"] == 61
    assert "version_hash" not in linked["record"]["data"]
    claim = item(
        "c",
        "claim",
        {"value": 4},
        supports=["q"],
        grade="B",
        subject="p",
        attribute="w",
        value_state="VALUE",
        verdict="confirmed",
    )
    assert post(client, h, [item("q", "question"), claim]).status_code == 422
    assert (
        post(
            client, h, [item("q", "observation", execution="pending"), claim]
        ).status_code
        == 422
    )
    assert (
        post(
            client,
            member,
            [
                item(
                    "rev",
                    "revision",
                    {"action": "withdraw"},
                    T1,
                    supersedes="r",
                    reason="test",
                )
            ],
        ).status_code
        == 403
    )


def test_feedback_requires_reference_values_and_valid_totals(platform_hub):
    client, _, teams = platform_hub
    h = teams[0][2]
    assert post(client, h, panel() + [prediction()]).status_code == 200
    for i in (1, 2):
        cand = snapshot("cand", 200 if i == 1 else 62, T2)
        if i == 2:
            cand["data"]["points"][0]["tbest_us"] = 4
        f = calc(
            "f",
            "feedback",
            dict(prediction="p", baseline="base", candidate="cand"),
            at=T2,
        )
        assert post(client, h, [cand, f], dry_run=True).json()["results"]["f"][
            "missing"
        ]


def test_dynamic_version_reference():
    a = dict(
        scope="same",
        rule=RULE,
        observed_at=T,
        submission_id="1",
        snapshot_id="old",
        tbest_snapshot_id="ref1",
        testset_id="t",
        points=[dict(id="one", latency_us=3, tbest_us=2)],
    )
    b = dict(
        a,
        submission_id="2",
        snapshot_id="new",
        tbest_snapshot_id="ref2",
        points=[dict(id="one", latency_us=2.9, tbest_us=1.8)],
    )
    result = s.compare_versions(a, b)
    assert result["own_delta"] < 0 < result["common_delta"]
    assert s.compare_versions(a, dict(b, testset_id="other"))["status"] == "不可比"
    assert s.score_snapshot(dict(a, rule=dict(RULE, until=T)))["missing"]
    score = s.score_snapshot(
        dict(
            a,
            rule=dict(
                RULE,
                total_cases=2,
                equal_weight=False,
                weights={"one": 3, "hidden": 1},
                factor=2,
                bonus=3,
            ),
            actual_score=93,
        )
    )
    assert score["public_contribution"] == pytest.approx(75) and score[
        "hidden_mean"
    ] == pytest.approx(30)


def test_model_groups_and_incomplete_coverage(platform_hub):
    client, _, teams = platform_hub
    h = teams[0][2]
    p = prediction(model="M3")
    p["inputs"]["groups"] = "g"
    members = [dict(members=["a"], weight=0.6, basis="given", hit=True, mean_delta=2)]
    for expected in (None, 2.4):
        ev = item(
            "g",
            "evidence",
            dict(**SEG, groups=members, baseline_hash="base", candidate_hash="cand"),
            validity="valid",
            execution="success",
        )
        group = calc("d", "group_contribution", {"groups": "g"})
        response = post(client, h, panel() + [ev, p, group], dry_run=True)
        assert response.status_code == 200, response.text
        results = response.json()["results"]
        for key in ("p", "d"):
            assert results[key]["delta_estimate"] == pytest.approx(expected)
        members.append(
            dict(members=["b"], weight=0.4, basis="given", hit=True, mean_delta=3)
        )


def test_rolling_calibration_does_not_rewrite_frozen_estimate(platform_hub):
    client, _, teams = platform_hub
    h = teams[0][2]
    entries = panel()[:3]
    history = {}
    for i in range(1, 5):
        v = f"candidate{i}"
        cutoff = f"2025-01-0{i + 1}T01:00:00Z"
        after = f"2025-01-0{i + 1}T02:00:00Z"
        entries.append(
            item(
                v + "-local",
                "experiment",
                dict(XP, version_hash=v, times={"one": 2}),
                validity="valid",
                execution="success",
            )
        )
        p = prediction("p" + v)
        p["data"].update(candidate_hash=v, data_cutoff=cutoff)
        p["available_at"] = cutoff
        p["inputs"]["after"] = v + "-local"
        if i == 4:
            entries.append(
                calc(
                    "fit",
                    "calibrate",
                    dict(history),
                    dict(SEG, rule_id="r", candidate_hash=v, data_cutoff=cutoff),
                    cutoff,
                )
            )
            p["inputs"]["fit"] = "fit"
        entries.extend(
            [
                p,
                snapshot(v, 65, after),
                calc(
                    "f" + v,
                    "feedback",
                    dict(prediction="p" + v, baseline="base", candidate=v),
                    at=after,
                ),
            ]
        )
        history[v] = "f" + v
    entries.append(calc("test", "backtest", history, at="2025-01-06T00:00:00Z"))
    r = post(client, h, entries)
    assert r.status_code == 200, r.text
    results = r.json()["results"]
    assert results["fit"]["n"] == 3
    assert results["fcandidate4"]["delta_estimate"] == pytest.approx(5)
    assert results["fcandidate4"]["raw_delta"] == pytest.approx(50)
    assert results["fcandidate4"]["delta_error"] == pytest.approx(0)
    assert results["test"]["mae"] == pytest.approx(0)
    assert results["test"]["m0_mae"] == 5


def test_evaluation_never_upgrades_scenarios():
    history = [
        dict(
            SEG,
            rule_id="r",
            scope="s",
            kind="prospective",
            prediction_id=f"p{i}",
            candidate_hash=str(i),
            baseline_hash="base",
            baseline_submission_id="a",
            candidate_submission_id=str(i),
            actual_delta=2,
            abs_score_error=0.2,
            abs_delta_error=0.2,
            direction_match=True,
            interval_hit=True,
        )
        for i in range(4)
    ]
    policy = dict(
        segment=dict(SEG, rule_id="r"),
        predictions={f"p{i}": ["base", str(i)] for i in range(4)},
        criteria=dict(
            minimum_pairs=4,
            min_direction_accuracy=0.8,
            max_score_mae=1,
            max_delta_mae=1,
            min_interval_coverage=0.8,
        ),
    )
    assert s.validate_frozen(history, policy)["level"] == "E4"
    history[0]["interval_hit"] = None
    assert s.validate_frozen(history, policy)["level"] == "E3"
    assert s.validate_frozen(history[:-1], policy)["missing"]
    assert s.validate_frozen(history, dict(policy, segment={}))["missing"]
    policy["criteria"]["minimum_pairs"] = 5
    assert s.validate_frozen(history, policy)["level"] == "E2"
    history[0]["kind"] = "replay"
    assert s.validate_frozen(history, policy)["missing"]


def test_pre_submission_freeze_cannot_be_backdated(platform_hub):
    from datetime import datetime, timezone

    client, _, teams = platform_hub
    h = teams[0][2]
    assert post(client, h, panel()).status_code == 200
    p = prediction()
    p["data"]["kind"] = "prospective"
    assert post(client, h, [p], dry_run=True).json()["results"]["p"]["missing"]
    now = datetime.now(timezone.utc).isoformat()
    p["data"]["data_cutoff"] = now
    p["available_at"] = now
    r = post(client, h, [p])
    assert r.status_code == 200, r.text
    assert r.json()["results"]["p"]["created_at"] >= now
    assert post(client, h, [p]).json()["duplicates"] == 1
    assert (
        post(client, h, [dict(p, data=dict(p["data"], model="M0"))]).status_code == 409
    )


def test_disallow_mislabeled_architecture_and_fully_public_bad_total(platform_hub):
    client, _, teams = platform_hub
    h = teams[0][2]
    p = prediction()
    p["data"]["architecture"] = "other"
    assert post(client, h, panel() + [p], dry_run=True).json()["results"]["p"][
        "missing"
    ]
    entries = panel()
    entries[0]["data"] = dict(RULE, total_cases=1)
    entries[1]["data"]["actual_score"] = 50
    f = calc(
        "f", "feedback", dict(prediction="p", baseline="base", candidate="cand"), at=T2
    )
    result = post(
        client, h, entries + [prediction(), snapshot("cand", 200, T2), f], dry_run=True
    ).json()["results"]
    assert result["f"]["missing"] == ["invalid scoring snapshot"]


def test_partial_solutions_only_certify_common_attributes(platform_hub):
    client, _, teams = platform_hub
    h = teams[0][2]
    relation = item(
        "s",
        "relation",
        {"solutions": [{"width": 4, "dtype": "a"}, {"width": 4, "dtype": "b"}]},
        execution="success",
        validity="valid",
    )
    c = item(
        "width",
        "claim",
        {"value": 4},
        subject="case4",
        attribute="width",
        supports=["s"],
        grade="B",
        verdict="confirmed",
        value_state="VALUE",
    )
    assert post(client, h, [relation, c]).status_code == 200
    assert (
        post(
            client, h, [dict(c, id="dtype", attribute="dtype", data={"value": "a"})]
        ).status_code
        == 422
    )


def test_native_ordinary_feedback_and_corrections(platform_hub, monkeypatch):
    """Historical intake, a prospective freeze, two real-shaped synthetic rows, then withdrawal."""
    from datetime import datetime, timezone

    from sqlalchemy.orm import Session

    from app.platform import probe_budget
    from app.platform.models import (
        ExperimentRun,
        JudgeSubmission,
        JudgeSubmitter,
        OpConfig,
        OpSnapshot,
    )

    client, admin, teams = platform_hub
    space, _, headers, _ = teams[0]
    monkeypatch.setenv("APEX_RESEARCH_PLATFORM", SCOPE["platform"])
    monkeypatch.setenv("APEX_RESEARCH_COMPETITION_ID", SCOPE["competition_id"])

    def now():
        return datetime.now(timezone.utc)

    with Session(admin) as db, db.begin():
        db.add(
            OpConfig(
                space_id=space, op_slug="demo", display_name="Demo", problem_id="1"
            )
        )
        actor = JudgeSubmitter(space_id=space, kind="main", label="fixture")
        db.add(actor)
        db.flush()
        actor_id = actor.id

    def receipt(i, version, diagnostic=False, restore=False):
        with Session(admin) as db, db.begin():
            actor = db.get(JudgeSubmitter, actor_id)
            snap = OpSnapshot(
                space_id=space,
                op_slug="demo",
                rev=i,
                materialized_sha256=version,
                archive_sha256="c" * 64,
            )
            db.add(snap)
            db.flush()
            run = ExperimentRun(
                space_id=space,
                op_slug="demo",
                snapshot_id=snap.id,
                strategy_tag="probe_only:custom" if diagnostic else "experiment",
            )
            db.add(run)
            db.flush()
            sub = JudgeSubmission(
                space_id=space,
                op_slug="demo",
                submitter_id=actor_id,
                submission_id="main-" + str(i),
                snapshot_id=snap.id,
                run_id=run.id,
                queue_status="completed",
                target_kind="main",
                action="rollback_main" if restore else "promote_main",
                status="Pass",
                score=60 + i,
                vis_times_json={"one": 3},
                best_times_json={"one": 2},
                dispatched_at=now(),
                reported_at=now(),
            )
            db.add(sub)
            db.flush()
            assert probe_budget.reserve_dispatch(db, sub, actor, now()) == "reserved"
            probe_budget.settle_dispatch(db, sub, now())
            return str(sub.id)

    def ref(k, sid):
        return item(
            k,
            "snapshot",
            dict(judge_submission_id=sid, rule_id="r", testset_id="panel"),
            at=now().isoformat(),
            depends_on=["r"],
        )

    raw = handoff()
    for dry in (True, False, False):
        resp = client.post(
            URL + "handoff", headers=headers, json=dict(raw, dry_run=dry)
        )
        assert resp.status_code == 200, resp.text
    assert resp.json()["new"] == 0
    src = panel()
    a, b = "a" * 64, "b" * 64
    src[1] = ref("base", receipt(1, a))
    src[2]["data"]["version_hash"] = a
    src[3]["data"]["version_hash"] = b
    res = post(client, headers, src)
    assert res.status_code == 200, res.text
    p = prediction()
    p["available_at"] = now().isoformat()
    p["data"].update(
        kind="prospective",
        data_cutoff=p["available_at"],
        baseline_hash=a,
        candidate_hash=b,
    )
    res = post(client, headers, [p])
    assert (
        res.status_code == 200 and res.json()["results"]["p"]["candidate_hash"] == b
    ), res.text
    bad = ref("diagnostic", receipt(2, b, diagnostic=True))
    assert post(client, headers, [bad]).status_code == 422
    good = ref("cand", receipt(3, b))
    forged = deepcopy(good)
    forged["data"]["actual_score"] = 100
    assert post(client, headers, [forged]).status_code == 422

    def feedback(k, v):
        return calc(
            k,
            "feedback",
            dict(prediction="p", baseline="base", candidate=v),
            at=now().isoformat(),
        )

    restored = ref("restored", receipt(4, b, restore=True))
    res = post(
        client,
        headers,
        [good, feedback("f", "cand"), restored, feedback("rf", "restored")],
    )
    assert res.status_code == 200, res.text
    out = res.json()["results"]
    assert out["f"]["actual_delta"] == 2 and out["f"]["receipt_basis"] == "native", out
    assert out["rf"]["missing"]
    correction = item(
        "fix",
        "revision",
        {"action": "withdraw"},
        at=now().isoformat(),
        supersedes="cand",
        reason="wrong reference",
    )
    assert post(client, headers, [correction]).status_code == 200
    assert post(client, headers, [feedback("again", "cand")]).json()["results"][
        "again"
    ]["missing"]
    assert read(client, headers, view="prediction_review")["items"]


def _reviewed_claim(*decisions):
    rows = [
        item("ev", "observation"),
        item(
            "fact",
            "claim",
            {"value": 1},
            subject="x",
            attribute="width",
            supports=["ev"],
            verdict="confirmed",
            validity="valid",
            grade="B",
            value_state="VALUE",
        ),
        *decisions,
    ]
    view = render(
        {r["id"]: SimpleNamespace(record_json=r, result_json={}) for r in rows},
        Lookup(scope=SCOPE),
    )
    return next(x for x in view["items"] if x["id"] == "fact")


@pytest.mark.parametrize("action", ["withdraw", "review", "supersede"])
def test_inactive_acceptance_cannot_confirm_parent(action):
    accepted = item("ok", "acceptance", depends_on=["fact"], acceptance="accepted")
    assert _reviewed_claim(accepted)["usable_as_confirmed"]
    change = dict(supersedes="ok", reason="recheck")
    if action == "supersede":
        new = item(
            "next", "acceptance", depends_on=["fact"], acceptance="pending", **change
        )
    else:
        new = item("next", "revision", {"action": action}, **change)
    for decisions in [(accepted, new), (new, accepted)]:
        claim = _reviewed_claim(*decisions)
        assert claim["acceptance"] == "pending"
        assert claim["acceptance_id"] != "ok"
        assert not claim["usable_as_confirmed"]


def test_withdrawal_outranks_return_and_retracted_return_is_inactive():
    back = item("back", "acceptance", depends_on=["fact"], acceptance="returned")
    gone = item("gone", "acceptance", depends_on=["fact"], acceptance="withdrawn")
    for decisions in [(gone, back), (back, gone)]:
        claim = _reviewed_claim(*decisions)
        assert claim["applicability"] == claim["acceptance"] == "withdrawn"
        assert claim["acceptance_id"] == "gone"
    undo = item(
        "undo", "revision", {"action": "withdraw"}, supersedes="back", reason="error"
    )
    assert _reviewed_claim(back, undo)["applicability"] == "current"
    returned = item("undo", "acceptance", depends_on=["gone"], acceptance="returned")
    for decisions in [(gone, returned), (returned, gone)]:
        restored = _reviewed_claim(*decisions)
        assert restored["applicability"] == "current"
        assert restored["acceptance_id"] is None


def test_empty_public_points_are_unavailable():
    result = s.score_snapshot(
        dict(
            scope="same",
            rule=dict(RULE, public_ids=[]),
            observed_at=T,
            submission_id="1",
            snapshot_id="v",
            tbest_snapshot_id="ref",
            testset_id="t",
            points=[],
        )
    )
    assert result["status"] == "不可计算" and result["missing"]


def test_batch_scores_reuse_only_unchanged_inputs(monkeypatch):
    from unittest.mock import Mock
    from uuid import uuid4

    from app.auth import SCOPES, Principal
    from app.platform.research import ledger
    from app.platform.research.schema import Batch

    principal = Principal(uuid4(), uuid4(), uuid4(), SCOPES)
    session = Mock()
    session.execute.return_value = []
    counted_graph = Mock(wraps=graph)
    monkeypatch.setattr(ledger, "graph", counted_graph)

    def score(key, **extra):
        return dict(
            calc(key, "score_point", {"rule": "r"}, {"latency_us": 2, "tbest_us": 2}),
            **extra,
        )

    def preview(entries):
        return ledger.ingest(
            session, principal, Batch(scope=SCOPE, entries=entries, dry_run=True)
        )["results"]

    rule = item("r", "rule", RULE)
    independent = [score(f"p{i}") for i in range(50)]
    out = preview([rule, *independent])
    assert out == {"r": {}, **{f"p{i}": {"score": 100} for i in range(50)}}
    assert counted_graph.call_count == 2  # shared input graph and final audit
    out = preview(
        [
            rule,
            score("ok"),
            score("failed", execution="failed"),
            score("from_failed", depends_on=["failed"]),
            score("still_ok"),
            item("review", "acceptance", acceptance="returned", depends_on=["r"]),
            score("after_review"),
            item(
                "withdraw",
                "revision",
                {"action": "withdraw"},
                supersedes="review",
                reason="synthetic",
            ),
            score("restored"),
            item(
                "new_rule",
                "rule",
                dict(RULE, rule_id="new_rule"),
                supersedes="r",
                reason="replacement",
            ),
            score("after_replacement"),
        ]
    )
    for key in ("ok", "still_ok", "restored"):
        assert out[key] == {"score": 100}
    for key in ("from_failed", "after_review", "after_replacement"):
        assert out[key]["missing"] == ["withdrawn, unresolved or restricted input"]
    assert all(
        not getattr(call.args[0], "is_insert", False)
        for call in session.execute.call_args_list
    )

    from app.errors import ApiError

    invalid = item("exp", "experiment", {"device": "x" * 201})
    with pytest.raises(ApiError) as error:
        preview([invalid, item("exp", "experiment")])
    assert error.value.code == "RESEARCH_ID_CONFLICT"
    with pytest.raises(ApiError) as error:
        preview([invalid, rule, score("unrelated")])
    assert error.value.code == "INVALID_RESEARCH_ENTRY"
