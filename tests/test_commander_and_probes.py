"""Unit tests for Commander LLM config helpers, preset templates, and Probe signature normalization."""

from __future__ import annotations

import os

import pytest

from app.errors import ApiError
from app.platform import commander, probes
from clients import apex_edge


def test_api_key_encryption_and_masking() -> None:
    secret = "sk-proj-9876543210abcdef"
    enc = commander.encrypt_api_key(secret)
    assert enc and secret not in enc
    assert commander.decrypt_api_key(enc) == secret
    assert commander.mask_api_key(secret) == "sk-p****cdef"
    assert commander.mask_api_key("short") == "*****"


def test_provider_base_url_validation_and_ssrf_guard() -> None:
    assert (
        commander.validate_provider_base_url("api.deepseek.com/v1/")
        == "https://api.deepseek.com/v1"
    )
    assert (
        commander.validate_provider_base_url("https://openrouter.ai/api/v1")
        == "https://openrouter.ai/api/v1"
    )
    with pytest.raises(ApiError) as exc_info:
        commander.validate_provider_base_url("http://169.254.169.254/latest/meta-data")
    assert exc_info.value.status_code == 422

    for bad in (
        "http://127.0.0.1:8000/v1",
        "http://localhost:8000/v1",
        "http://[::ffff:169.254.169.254]/v1",
        "http://10.0.0.1/v1",
        "http://100.100.100.200/latest",
        "https://user:pass@api.openai.com/v1",
    ):
        with pytest.raises(ApiError) as bad_exc:
            commander.validate_provider_base_url(bad)
        assert bad_exc.value.status_code == 422


def test_edge_token_stripping_and_npu_smi_parser() -> None:
    os.environ["APEX_HUB_TOKEN"] = "apx_secret_should_not_leak"
    try:
        sub_env = apex_edge._sanitized_subproc_env()
        assert "APEX_HUB_TOKEN" not in sub_env
    finally:
        os.environ.pop("APEX_HUB_TOKEN", None)

    sample_multi = """
+------------------------------------------------------------------------------------------------+
| NPU   Name                | Health        | Power(W)    Temp(C)           Hugepages-Usage(page)|
| Chip                      | Bus-Id        | AICore(%)   Memory-Usage(MB)  HBM-Usage(MB)        |
+===========================+===============+====================================================+
| 5     910B4-1             | OK            | N/A         44                0    / 0             |
| 0                         | 0000:02:00.0  | 12          0    / 0          3437 / 65536         |
+===========================+===============+====================================================+
| 6     310P3               | OK            | 25.0        50                0    / 0             |
| 0                         | 0000:03:00.0  | N/A         1024 / 24576                         |
+===========================+===============+====================================================+
| NPU     Chip              | Process id    | Process name             | Process memory(MB)      |
+===========================+===============+====================================================+
| 5       0                 | 1111          | python3                  | 2000                    |
| 6       0                 | 2222          | python3                  | 1000                    |
+===========================+===============+====================================================+
"""
    h5 = apex_edge._parse_npu_smi_health(sample_multi, 5)
    assert h5["npu_id"] == 5
    assert h5["power_w"] is None
    assert h5["temp_c"] == 44.0
    assert h5["hbm_used_mb"] == 3437 and h5["hbm_total_mb"] == 65536
    assert h5["npu_procs"] == 1
    assert h5["npu_proc_names"] == ["python3"]

    h6 = apex_edge._parse_npu_smi_health(sample_multi, 6)
    assert h6["npu_id"] == 6
    assert h6["aicore_pct"] is None
    assert h6["hbm_used_mb"] == 1024 and h6["hbm_total_mb"] == 24576
    assert h6["npu_procs"] == 1
    assert h6["npu_proc_names"] == ["python3"]


def test_external_work_proc_scanner_and_occupancy(tmp_path) -> None:
    from types import SimpleNamespace

    from app.platform import compute as compute_svc

    # Fake /proc tree: 100=edge, 101=edge child (must be excluded), 200=external build.sh, 201=zombie ccec
    procs = {
        100: ("S", 1, b"/usr/bin/python3\x00/root/.apex-edge/apex_edge.py\x00run\x00"),
        101: ("R", 100, b"bash\x00build.sh\x00-j4\x00"),
        200: ("R", 1, b"bash\x00build.sh\x00-j4\x00"),
        201: ("Z", 1, b"/usr/local/bin/ccec\x00foo.cpp\x00"),
        202: ("S", 1, b"/usr/sbin/sshd\x00-D\x00"),
        203: ("R", 200, b"/usr/local/bin/ccec\x00ctc_loss_v2.cpp\x00"),
    }
    for pid, (state, ppid, cmdline) in procs.items():
        pdir = tmp_path / str(pid)
        pdir.mkdir()
        (pdir / "stat").write_text(
            f"{pid} (proc) {state} {ppid} 1 1 0 -1\n", encoding="utf-8"
        )
        (pdir / "cmdline").write_bytes(cmdline)

    res = apex_edge._read_external_work_procs(proc_root=tmp_path, exclude_root_pid=100)
    assert res["ext_procs"] == 2
    assert set(res["ext_proc_names"]) == {"build.sh", "ccec"}

    # Occupancy evaluation on online node without Hub job
    node = SimpleNamespace(
        status="online",
        current_job_id=None,
        soc_info_json={
            "health": {
                "npu_procs": 1,
                "npu_proc_names": ["ctc_bench"],
                "aicore_pct": 37.0,
                "ext_procs": 2,
                "ext_proc_names": ["build.sh", "ccec"],
            }
        },
    )
    occ = compute_svc._evaluate_external_occupancy(node)
    assert occ["busy"] is True
    assert "NPU 进程 1 个" in occ["summary"]
    assert "AICore 37%" in occ["summary"]
    assert "容器任务 2 个" in occ["summary"]

    # Node running a Hub job must not be tagged as external busy
    node.current_job_id = "job-1"
    assert compute_svc._evaluate_external_occupancy(node)["busy"] is False

    # Idle node reports not busy
    node.current_job_id = None
    node.soc_info_json = {"health": {"npu_procs": 0, "aicore_pct": 0.0, "ext_procs": 0}}
    assert compute_svc._evaluate_external_occupancy(node)["busy"] is False


def test_extract_json_object_variants() -> None:
    assert (
        commander._extract_json_object('{"bottleneck":"MTE2"}')["bottleneck"] == "MTE2"
    )
    fenced = '分析如下：\n```json\n{"bottleneck": "SCALAR", "directives": []}\n```'
    assert commander._extract_json_object(fenced)["bottleneck"] == "SCALAR"
    prose = '建议：{"bottleneck":"UB","diagnosis":"缓存不足"} 结束'
    assert commander._extract_json_object(prose)["bottleneck"] == "UB"


def test_builtin_templates_and_probe_signature() -> None:
    assert len(commander.BUILTIN_PROMPT_TEMPLATES) == 3
    assert len(commander.BUILTIN_ARCHETYPE_TEMPLATES) == 4
    assert len(commander.DEFAULT_OP_DOSSIERS) == 10
    assert "03-ctclossv2" in commander.DEFAULT_OP_DOSSIERS
    assert (
        probes.normalize_signature("shape_bisect", "  Dim=T:  64-512  ")
        == "dim=t: 64-512"
    )
    with pytest.raises(ApiError):
        probes.normalize_signature("shape_bisect", "   ")


def test_candidate_experiment_fingerprint_is_stable_and_content_bound() -> None:
    from uuid import uuid4

    from app.platform.workflow import _candidate_request_fingerprint

    task_id = uuid4()
    first = _candidate_request_fingerprint(
        task_id=task_id,
        base_rev=3,
        diff_patch="@@ -1 +1 @@\n-a\n+b\n",
        hypothesis="replace load",
        strategy_tag="scalar",
        tarball_bytes=b"snapshot",
        probe_id=None,
        target_signature="shape=64",
    )
    repeat = _candidate_request_fingerprint(
        task_id=task_id,
        base_rev=3,
        diff_patch="@@ -1 +1 @@\n-a\n+b\n",
        hypothesis="replace load",
        strategy_tag="scalar",
        tarball_bytes=b"snapshot",
        probe_id=None,
        target_signature="shape=64",
    )
    changed = _candidate_request_fingerprint(
        task_id=task_id,
        base_rev=3,
        diff_patch="@@ -1 +1 @@\n-a\n+c\n",
        hypothesis="replace load",
        strategy_tag="scalar",
        tarball_bytes=b"snapshot",
        probe_id=None,
        target_signature="shape=64",
    )
    assert first == repeat
    assert first != changed


def test_workflow_claim_rejects_contributor_agent_id_impersonation(monkeypatch) -> None:
    from uuid import uuid4

    from app.api.platform_routes import ClaimTaskBody, workflow_claim_task
    from app.auth import Principal

    captured_agent_ids: list[str] = []

    def fake_claim_task(*args, **kwargs):
        captured_agent_ids.append(kwargs["agent_id"])
        return {}

    class _Session:
        def commit(self) -> None:
            pass

        def rollback(self) -> None:
            pass

    monkeypatch.setattr("app.platform.workflow.claim_task", fake_claim_task)

    contributor_agent_id = uuid4()
    workflow_claim_task(
        ClaimTaskBody(op_slug="03-ctclossv2", agent_id="forged-agent"),
        _Session(),
        Principal(
            agent_id=contributor_agent_id,
            space_id=uuid4(),
            team_id=uuid4(),
            scopes=frozenset({"knowledge:read", "proposals:write"}),
        ),
    )

    maintainer_agent_id = uuid4()
    workflow_claim_task(
        ClaimTaskBody(op_slug="03-ctclossv2", agent_id="delegated-agent"),
        _Session(),
        Principal(
            agent_id=maintainer_agent_id,
            space_id=uuid4(),
            team_id=uuid4(),
            scopes=frozenset({"knowledge:read", "proposals:write", "maintainer:write"}),
        ),
    )

    assert captured_agent_ids == [str(contributor_agent_id), "delegated-agent"]


class _FakeStreamResponse:
    def __init__(
        self,
        status_code: int,
        *,
        headers: dict[str, str] | None = None,
        lines: list[str] | None = None,
        body: bytes = b"",
    ) -> None:
        self.status_code = status_code
        self.headers = headers or {}
        self._lines = lines or []
        self._body = body

    def __enter__(self) -> _FakeStreamResponse:
        return self

    def __exit__(self, *args: object) -> bool:
        return False

    def read(self) -> bytes:
        return self._body

    def iter_lines(self):
        yield from self._lines


def test_call_chat_completions_sse_retry_and_fallback() -> None:
    calls: list[dict[str, object]] = []
    responses = [
        _FakeStreamResponse(
            504,
            headers={"content-type": "application/json"},
            body=b'{"error":{"message":"Upstream did not deliver a usable response"}}',
        ),
        _FakeStreamResponse(
            200,
            headers={"content-type": "text/event-stream"},
            lines=[
                ": keep-alive",
                'data: {"choices":[{"delta":{"reasoning_content":"step1 "}}]}',
                'data: {"choices":[{"delta":{"content":"{\\"bottleneck\\":"}}]}',
                'data: {"choices":[{"delta":{"content":"\\"MTE2\\"}"}}],"usage":{"total_tokens":42}}',
                "data: [DONE]",
            ],
        ),
    ]

    class _FakeClient:
        def __init__(self, **kwargs: object) -> None:
            self.kwargs = kwargs

        def __enter__(self) -> _FakeClient:
            return self

        def __exit__(self, *args: object) -> bool:
            return False

        def stream(
            self,
            method: str,
            url: str,
            *,
            headers: dict[str, str],
            json: dict[str, object],
        ):
            calls.append({"url": url, "json": dict(json)})
            return responses.pop(0)

    content, reasoning, usage, err = commander._call_chat_completions(
        endpoints=["https://example.com/v1/chat/completions"],
        headers={"Authorization": "Bearer test"},
        req_body={"model": "gpt-test", "messages": [{"role": "user", "content": "hi"}]},
        timeout_s=180.0,
        client_factory=_FakeClient,
        sleep_fn=lambda _s: None,
    )
    assert err == ""
    assert content == '{"bottleneck":"MTE2"}'
    assert reasoning == "step1 "
    assert usage == {"total_tokens": 42}
    assert len(calls) == 2
    assert calls[0]["json"]["stream"] is True

    # Test 400 unsupported stream fallback to non-streaming JSON
    fallback_calls: list[dict[str, object]] = []
    fallback_resps = [
        _FakeStreamResponse(
            400,
            headers={"content-type": "application/json"},
            body=b'{"error":{"message":"stream is unsupported"}}',
        ),
        _FakeStreamResponse(
            200,
            headers={"content-type": "application/json"},
            body=b'{"choices":[{"message":{"content":"{\\"ok\\":true}"}}],"usage":{"total_tokens":7}}',
        ),
    ]

    class _FallbackClient:
        def __init__(self, **kwargs: object) -> None:
            pass

        def __enter__(self) -> _FallbackClient:
            return self

        def __exit__(self, *args: object) -> bool:
            return False

        def stream(
            self,
            method: str,
            url: str,
            *,
            headers: dict[str, str],
            json: dict[str, object],
        ):
            fallback_calls.append(dict(json))
            return fallback_resps.pop(0)

    content2, _, usage2, err2 = commander._call_chat_completions(
        endpoints=["https://example.com/v1/chat/completions"],
        headers={"Authorization": "Bearer test"},
        req_body={"model": "gpt-test", "messages": [{"role": "user", "content": "hi"}]},
        timeout_s=180.0,
        client_factory=_FallbackClient,
        sleep_fn=lambda _s: None,
    )
    assert err2 == ""
    assert content2 == '{"ok":true}'
    assert usage2 == {"total_tokens": 7}
    assert fallback_calls[0].get("stream") is True
    assert "stream" not in fallback_calls[1]


def test_auto_fulfill_directives_records_reason_and_status(monkeypatch) -> None:
    from types import SimpleNamespace
    from uuid import uuid4

    d1 = SimpleNamespace(
        id=uuid4(),
        op_slug="03-ctclossv2",
        directive_kind="FORCE_HANDOFF",
        title="立即换班",
        status="active",
        criteria_json={},
        updated_at=None,
    )
    events: list[dict[str, object]] = []

    class _FakeScalarResult:
        def __init__(self, items):
            self._items = items

        def all(self):
            return self._items

    class _FakeSession:
        def __init__(self, items):
            self._items = items
            self.flushed = False

        def scalars(self, _stmt):
            return _FakeScalarResult(self._items)

        def flush(self):
            self.flushed = True

    monkeypatch.setattr(
        commander,
        "emit_activity",
        lambda _s, **kwargs: events.append(kwargs),
    )

    sess = _FakeSession([d1])
    done_ids = commander.auto_fulfill_directives(
        sess,
        uuid4(),
        op_slug="03-ctclossv2",
        kinds={"FORCE_HANDOFF"},
        reason="租约已释放完成换班",
        actor_name="Agent-A",
    )
    assert done_ids == [str(d1.id)]
    assert d1.status == "fulfilled"
    assert d1.criteria_json["auto_fulfilled_reason"] == "租约已释放完成换班"
    assert d1.criteria_json["auto_fulfilled_by"] == "Agent-A"
    assert sess.flushed is True
    assert events and events[0]["kind"] == "commander.directive_auto_fulfilled"


def test_submitter_account_isolation_blocks_same_uid(tmp_path) -> None:
    import json

    main_sess = tmp_path / "main_session.json"
    probe_same = tmp_path / "probe_same.json"
    probe_diff = tmp_path / "probe_diff.json"
    main_sess.write_text(json.dumps({"user_id": "uid_main_123456"}), encoding="utf-8")
    probe_same.write_text(json.dumps({"user_id": "uid_main_123456"}), encoding="utf-8")
    probe_diff.write_text(json.dumps({"user_id": "uid_probe_999999"}), encoding="utf-8")

    pids = tmp_path / "pids"
    pids.mkdir()
    main_meta = apex_edge.read_session_metadata(main_sess)
    (pids / "submitter-main-host.json").write_text(
        json.dumps(
            {
                "slug": "submitter-main-host",
                "pid": os.getpid() + 999999,
                "kind": "main",
                "session_path": str(main_sess),
                "account_fingerprint": main_meta["account_fingerprint"],
            }
        ),
        encoding="utf-8",
    )
    # Use a real alive parent PID (os.getppid()) to simulate running main submitter
    (pids / "submitter-main-host.json").write_text(
        json.dumps(
            {
                "slug": "submitter-main-host",
                "pid": os.getppid(),
                "kind": "main",
                "session_path": str(main_sess),
                "account_fingerprint": main_meta["account_fingerprint"],
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(apex_edge.EdgeError) as exc_info:
        apex_edge._guard_submitter_account_isolation(
            tmp_path, kind="probe", session_path=probe_same
        )
    assert exc_info.value.code == "SUBMITTER_ACCOUNT_CONFLICT"

    ok_meta = apex_edge._guard_submitter_account_isolation(
        tmp_path, kind="probe", session_path=probe_diff
    )
    assert ok_meta["account_fingerprint"] != main_meta["account_fingerprint"]


def test_select_commander_profile_prefers_commander_with_provider(monkeypatch) -> None:
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace
    from uuid import uuid4

    t0 = datetime(2026, 12, 18, 7, 0, tzinfo=UTC)
    p_default = SimpleNamespace(
        id=uuid4(),
        name="默认总指挥（分级自动）",
        role_kind="commander",
        scope_type="global",
        scope_target="",
        provider_id=None,
        created_at=t0,
        updated_at=t0,
    )
    p_supervisor = SimpleNamespace(
        id=uuid4(),
        name="防幻觉 6.2sol",
        role_kind="supervisor",
        scope_type="global",
        scope_target="",
        provider_id=uuid4(),
        created_at=t0 + timedelta(minutes=10),
        updated_at=t0 + timedelta(minutes=10),
    )
    p_custom = SimpleNamespace(
        id=uuid4(),
        name="总指挥 6.3Astra",
        role_kind="commander",
        scope_type="global",
        scope_target="",
        provider_id=uuid4(),
        created_at=t0 + timedelta(minutes=30),
        updated_at=t0 + timedelta(minutes=30),
    )
    p_op = SimpleNamespace(
        id=uuid4(),
        name="03专属总指挥",
        role_kind="commander",
        scope_type="op",
        scope_target="03-ctclossv2",
        provider_id=None,
        created_at=t0 + timedelta(minutes=40),
        updated_at=t0 + timedelta(minutes=40),
    )

    class _FakeScalarResult:
        def __init__(self, items):
            self._items = items

        def all(self):
            return list(self._items)

    class _FakeSession:
        def __init__(self, items):
            self._items = items

        def scalars(self, stmt):
            if "llm_providers" in str(stmt):
                return _FakeScalarResult(
                    [p.provider_id for p in self._items if p.provider_id]
                )
            return _FakeScalarResult(self._items)

    monkeypatch.setattr(commander, "ensure_builtin_templates", lambda _s, _sid: False)

    # Global scope: picks commander with provider over older unlinked default and supervisor
    chosen = commander._select_commander_profile(
        _FakeSession([p_default, p_supervisor, p_custom]),
        uuid4(),
        "03-ctclossv2",
        "SERIAL_DP_BRANCH",
    )
    assert chosen is p_custom

    # Op-specific scope still wins over global scope
    chosen_op = commander._select_commander_profile(
        _FakeSession([p_default, p_custom, p_op]),
        uuid4(),
        "03-ctclossv2",
        "SERIAL_DP_BRANCH",
    )
    assert chosen_op is p_op


def test_summarize_direct_logs_and_skill_review_gate(tmp_path, monkeypatch) -> None:
    from types import SimpleNamespace
    from uuid import uuid4

    from app.platform import skill_engine

    (tmp_path / "tmp_opt11b_accuracy.log").write_text(
        "RESULT g9 n=8 T=48 dev_us=204.900 nan=0 alphanan=0\n"
        "RESULT g10 n=4 T=64 dev_us=90.280 nan=0 alphanan=0\n",
        encoding="utf-8",
    )
    (tmp_path / "tmp_opt11b_sharp.log").write_text(
        "RESULT g9 n=8 T=48 dev_us=119.460 nan=1 alphanan=0\n",
        encoding="utf-8",
    )
    s = apex_edge._summarize_direct_logs(tmp_path, "tmp_opt11b")
    assert s["files_scanned"] == 2
    assert s["cases_total"] == 3
    assert s["nan_total"] == 1
    assert s["dev_us_median"] == 119.46

    rule = SimpleNamespace(
        rule_id="llm_abc123",
        source_kind="cross_op_win",
        scope_json={"llm_candidate": True, "op_slugs": ["01-concatd"]},
        action="DO",
        trigger_text="small T/U",
        rule_text="Use UB resident cache",
        evidence_ids_json=[],
        evidence_count=1,
        distinct_ops_count=1,
        applied_count=0,
        win_count=0,
        fail_count=0,
        counterexample_count=0,
        utility_score=0.5,
        state="NEEDS_REVIEW",
        canary_runs=0,
        canary_fails=0,
        conflict_verify_job_id=None,
        updated_at=None,
    )
    published = []

    class _FakeSess:
        def get(self, _model, _key):
            return rule

        def flush(self):
            pass

    monkeypatch.setattr(skill_engine, "_emit_activity", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        skill_engine,
        "_publish_skill_release",
        lambda *_a, **_kw: (
            published.append(True) or SimpleNamespace(release_seq=2),
            True,
        ),
    )

    res = skill_engine.review_skill_rule(
        _FakeSess(), uuid4(), "llm_abc123", decision="approve", actor_name="队长"
    )
    assert res["decision"] == "approve"
    assert res["release_seq"] == 2
    assert rule.state == "ACTIVE"
    assert published == [True]


def test_dedupe_dead_ends_collapses_rephrasings() -> None:
    items = [
        "preferSparse加入ncStride<=4GB守卫并放宽去重至T>的原组合，最近NPU实测local_proxy=1.0且无显著加速，禁止原样复跑。",
        "冻结无收益的preferSparse原组合：禁止继续原样尝试preferSparse校准、ncStride<=4GB守卫和放宽去重至T>的组合。",
        "禁止原样复跑 preferSparse 加 ncStride<=4GB 守卫并放宽去重至 T> 的组合，该组合最近 NPU 实测 local_proxy=1.0 且无显著加速。",
        "禁止在 RunSmallFastTiny 中用 32B DataCopy 替换 DataCopyPad，实测回归 18%-20%。",
        "禁止在 RunSmallFastTiny 的 N=40 T=32 跨步 GM->UB 加载中用 32B DataCopy 替换 DataCopyPad，实测回归 18% 至 20%。",
        "禁止复用 opt27c 或 opt27d 的多变更组合，必须拆分验证。",
    ]
    deduped = commander._dedupe_dead_ends(items)
    assert len(deduped) == 3
    assert any("preferSparse" in x for x in deduped)
    assert any("32B DataCopy" in x for x in deduped)
    assert any("opt27c" in x for x in deduped)

    # Negative case: two unrelated entries sharing only 2 generic ASCII tokens must NOT collapse
    unrelated = [
        "fp16 输入在极端 nan 传播路径需要保留原符号位，禁止直接截断为零。",
        "fp16 输出归约中遇到 nan 时应跳过 FastExp 分支改走安全慢路径。",
    ]
    assert len(commander._dedupe_dead_ends(unrelated)) == 2


def test_is_xray_and_role_routing(monkeypatch) -> None:
    from datetime import UTC, datetime
    from types import SimpleNamespace
    from uuid import uuid4

    assert commander._is_xray_probe_sig("xray_opt26c_m2_t_gt128_100ms") is True
    assert (
        commander._is_xray_probe_sig("opt26c_rolling_medfast_rawcce_cold_fix") is False
    )
    assert commander.TRIGGER_ROLE_MAP["CONTEXT_BLOAT"] == "supervisor"
    assert commander.TRIGGER_ROLE_MAP["PRE_MAIN_REVIEW"] == "probe_analyst"
    assert commander.TRIGGER_ROLE_MAP["SKILL_PLATEAU"] == "commander"

    now = datetime(2026, 12, 19, 7, 0, tzinfo=UTC)
    profiles = [
        SimpleNamespace(
            id=uuid4(),
            role_kind="commander",
            scope_type="global",
            scope_target="",
            provider_id=uuid4(),
            is_enabled=True,
            updated_at=now,
            created_at=now,
        ),
        SimpleNamespace(
            id=uuid4(),
            role_kind="supervisor",
            scope_type="global",
            scope_target="",
            provider_id=uuid4(),
            is_enabled=True,
            updated_at=now,
            created_at=now,
        ),
        SimpleNamespace(
            id=uuid4(),
            role_kind="probe_analyst",
            scope_type="global",
            scope_target="",
            provider_id=uuid4(),
            is_enabled=True,
            updated_at=now,
            created_at=now,
        ),
    ]

    class _FakeScalars:
        def __init__(self, rows):
            self._rows = rows

        def all(self):
            return list(self._rows)

    class _FakeSess:
        def scalars(self, stmt):
            sql = str(stmt)
            if "llm_providers" in sql:
                return _FakeScalars([p.provider_id for p in profiles])
            return _FakeScalars(profiles)

    monkeypatch.setattr(commander, "ensure_builtin_templates", lambda *_a, **_kw: None)
    assert (
        commander._select_commander_profile(
            _FakeSess(),
            uuid4(),
            "03-ctclossv2",
            "SERIAL_DP_BRANCH",
            preferred_role="supervisor",
        ).role_kind
        == "supervisor"
    )
    assert (
        commander._select_commander_profile(
            _FakeSess(),
            uuid4(),
            "03-ctclossv2",
            "SERIAL_DP_BRANCH",
            preferred_role="probe_analyst",
        ).role_kind
        == "probe_analyst"
    )
    assert (
        commander._select_commander_profile(
            _FakeSess(),
            uuid4(),
            "03-ctclossv2",
            "SERIAL_DP_BRANCH",
            preferred_role="commander",
        ).role_kind
        == "commander"
    )


def test_stall_metrics_and_ops_health() -> None:
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace
    from uuid import uuid4

    now = datetime(2026, 12, 19, 7, 0, tzinfo=UTC)
    probes_rows = [
        SimpleNamespace(
            target_signature="xray_opt26c_m2_t_gt128_100ms",
            probe_kind="custom",
            status="completed",
            score=57.08,
            est_hid=53.91,
            node_noise_tag=None,
            conclusion="xray",
            created_at=now - timedelta(minutes=13),
        ),
        SimpleNamespace(
            target_signature="opt29b_cold",
            probe_kind="hidden_score",
            status="completed",
            score=56.56,
            est_hid=54.14,
            node_noise_tag=None,
            conclusion="flat",
            created_at=now - timedelta(minutes=60),
        ),
        SimpleNamespace(
            target_signature="opt28a_tiny",
            probe_kind="hidden_score",
            status="completed",
            score=57.74,
            est_hid=55.09,
            node_noise_tag=None,
            conclusion="regressed",
            created_at=now - timedelta(minutes=100),
        ),
        SimpleNamespace(
            target_signature="opt27d_clean",
            probe_kind="hidden_score",
            status="completed",
            score=57.12,
            est_hid=54.53,
            node_noise_tag=None,
            conclusion="regressed",
            created_at=now - timedelta(minutes=135),
        ),
        SimpleNamespace(
            target_signature="opt26c_rolling_medfast",
            probe_kind="hidden_score",
            status="completed",
            score=58.55,
            est_hid=56.04,
            node_noise_tag=None,
            conclusion="best",
            created_at=now - timedelta(minutes=180),
        ),
    ]
    submitters = [
        SimpleNamespace(
            kind="main",
            status="offline",
            last_heartbeat=now - timedelta(hours=13),
            daily_used=0,
            daily_limit=50,
        ),
        SimpleNamespace(
            kind="probe",
            status="online",
            last_heartbeat=now - timedelta(seconds=10),
            daily_used=5,
            daily_limit=50,
        ),
    ]
    nodes = [
        SimpleNamespace(
            status="online",
            soc_info_json={
                "paused": False,
                "health": {"disk_pct": 91.9, "disk_avail_gb": 13.2},
            },
        )
    ]

    class _FakeScalars:
        def __init__(self, rows):
            self._rows = rows

        def all(self):
            return list(self._rows)

    class _FakeSess:
        def __init__(self, buckets):
            self._buckets = list(buckets)

        def scalars(self, _stmt):
            return _FakeScalars(self._buckets.pop(0))

    cand_rows = [
        r for r in probes_rows if not commander._is_xray_probe_sig(r.target_signature)
    ]
    metrics = commander._compute_op_stall_metrics(
        _FakeSess([probes_rows, cand_rows, []]), uuid4(), "03-ctclossv2", now=now
    )
    assert metrics["best_sig"] == "opt26c_rolling_medfast"
    assert metrics["consecutive_no_gain_probes"] == 3
    assert metrics["minutes_since_best_probe"] == 180.0
    assert metrics["recent_xray_60m"] == 1
    assert metrics["latest_xray_ts"] is not None

    # Old reservation that completed recently must count via reported_at.
    delayed_probe = SimpleNamespace(
        target_signature="xray_delayed_m2_100ms",
        probe_kind="shape_bisect",
        status="completed",
        score=59.1,
        est_hid=56.8,
        node_noise_tag=None,
        conclusion="delayed",
        created_at=now - timedelta(hours=3),
        reported_at=now - timedelta(minutes=2),
    )
    delayed_metrics = commander._compute_op_stall_metrics(
        _FakeSess([[delayed_probe], [], []]), uuid4(), "03-ctclossv2", now=now
    )
    assert delayed_metrics["recent_xray_60m"] == 1
    assert delayed_metrics["recent_completed_60m"] == 1
    assert delayed_metrics["latest_xray_ts"] == now - timedelta(minutes=2)
    assert (
        delayed_metrics["recent_probes"][0]["at"]
        == (now - timedelta(minutes=2)).isoformat()
    )

    # Cancelled old reservation must not push latest_probe_ts forward.
    cancelled_probe = SimpleNamespace(
        target_signature="xray_cancelled_old",
        probe_kind="shape_bisect",
        status="cancelled",
        score=None,
        est_hid=None,
        node_noise_tag=None,
        conclusion="cancelled",
        created_at=now - timedelta(hours=3),
        reported_at=now - timedelta(minutes=1),
    )
    cancel_metrics = commander._compute_op_stall_metrics(
        _FakeSess([[cancelled_probe, delayed_probe], [], []]),
        uuid4(),
        "03-ctclossv2",
        now=now,
    )
    assert cancel_metrics["latest_probe_ts"] == now - timedelta(minutes=2)

    # >40 X-Rays must not evict older candidate probes, and 1 missing est_hid must not flip metric to score
    many_xrays = [
        SimpleNamespace(
            target_signature=f"xray_probe_{i}",
            probe_kind="custom",
            status="completed",
            score=50.0,
            est_hid=None,
            node_noise_tag=None,
            conclusion="xray",
            created_at=now - timedelta(minutes=i),
        )
        for i in range(45)
    ]
    cand_with_gap = [
        SimpleNamespace(
            target_signature="opt30_missing_est",
            probe_kind="hidden_score",
            status="completed",
            score=99.0,
            est_hid=None,
            node_noise_tag=None,
            conclusion="partial",
            created_at=now - timedelta(minutes=20),
        ),
        *cand_rows,
    ]
    metrics_xray_flood = commander._compute_op_stall_metrics(
        _FakeSess([many_xrays[:40], cand_with_gap, []]),
        uuid4(),
        "03-ctclossv2",
        now=now,
    )
    assert metrics_xray_flood["best_sig"] == "opt26c_rolling_medfast"
    assert metrics_xray_flood["consecutive_no_gain_probes"] == 4

    health = commander._build_ops_health_snapshot(
        _FakeSess([submitters, nodes]), uuid4(), now=now
    )
    assert any("main 已离线" in a for a in health["alerts"])
    assert any("91.9%" in a for a in health["alerts"])


def test_brain_tools_snapshot_slice_and_diff(tmp_path) -> None:
    import io
    import json
    import tarfile
    from types import SimpleNamespace
    from uuid import uuid4

    from app.platform import brain_tools

    sid = uuid4()
    op_dir = tmp_path / str(sid) / "03-ctclossv2"
    op_dir.mkdir(parents=True)
    tar_path = op_dir / "rev_1.tar.gz"
    src_code = "\n".join(
        [
            "void RunMediumFastMicro() {",
            "  // inner loop",
            "  int x = alpha.GetValue(i);",
            "  return;",
            "}",
        ]
    ).encode("utf-8")
    with tarfile.open(tar_path, "w:gz") as tf:
        info = tarfile.TarInfo("op_kernel/ctc_loss_v2.h")
        info.size = len(src_code)
        tf.addfile(info, io.BytesIO(src_code))
        decoy = b"void Decoy() {}\n"
        info2 = tarfile.TarInfo("op_kernel/my_ctc_loss_v2.h")
        info2.size = len(decoy)
        tf.addfile(info2, io.BytesIO(decoy))

    snap1 = SimpleNamespace(
        rev=1,
        parent_rev=0,
        is_golden=True,
        archive_path=f"{sid}/03-ctclossv2/rev_1.tar.gz",
        patch_text="",
        summary="golden",
    )
    snap2 = SimpleNamespace(
        rev=2,
        parent_rev=1,
        is_golden=False,
        archive_path=f"{sid}/03-ctclossv2/rev_2.patch",
        patch_text="diff --git a/op_kernel/ctc_loss_v2.h b/op_kernel/ctc_loss_v2.h\n-GetValue(i)\n+VecLoad(i)\n",
        summary="opt test",
    )
    snap3_plain = SimpleNamespace(
        rev=3,
        parent_rev=2,
        is_golden=False,
        archive_path=f"{sid}/03-ctclossv2/rev_3.patch",
        patch_text="--- a/op_kernel/a.h\n+++ b/op_kernel/a.h\n@@ -1 +1 @@\n-oldA\n+newA\n--- a/op_kernel/b.h\n+++ b/op_kernel/b.h\n@@ -1 +1 @@\n-oldB\n+newB\n",
        summary="plain unified",
    )
    snap_evil = SimpleNamespace(
        rev=9,
        parent_rev=0,
        is_golden=True,
        archive_path=f"{sid}/other-op/rev_9.tar.gz",
        patch_text="",
        summary="cross op",
    )

    class _FakeScalars:
        def __init__(self, rows):
            self._rows = rows

        def all(self):
            return list(self._rows)

    class _FakeSess:
        def __init__(self, snaps):
            self._snaps = snaps

        def scalars(self, _stmt):
            return _FakeScalars(self._snaps)

        def scalar(self, stmt):
            # OpState is queried separately from snapshots. This fixture has no frontier.
            if stmt.column_descriptions[0]["entity"] is brain_tools.OpState:
                return None
            params = stmt.compile().params
            for rev_val in params.values():
                if isinstance(rev_val, int):
                    for sn in self._snaps:
                        if sn.rev == rev_val:
                            return sn
            return self._snaps[-1]

    fs = _FakeSess([snap3_plain, snap2, snap1])
    listed = json.loads(
        brain_tools.execute_brain_tool(
            fs, sid, "03-ctclossv2", "list_snapshot_files", {}, snapshot_root=tmp_path
        )
    )
    assert listed["selected_rev"] == 1
    assert listed["files"][0]["path"] == "op_kernel/ctc_loss_v2.h"

    sliced = json.loads(
        brain_tools.execute_brain_tool(
            fs,
            sid,
            "03-ctclossv2",
            "read_op_code_slice",
            {"file_path": "ctc_loss_v2.h", "pattern": "GetValue"},
            snapshot_root=tmp_path,
        )
    )
    assert sliced["file"] == "op_kernel/ctc_loss_v2.h"
    assert sliced["hit_count"] == 1
    assert "3:   int x = alpha.GetValue(i);" in sliced["matches"]

    # Pattern search is literal (immune to ReDoS) and respects start_line/end_line bounds
    redos = json.loads(
        brain_tools.execute_brain_tool(
            fs,
            sid,
            "03-ctclossv2",
            "read_op_code_slice",
            {"file_path": "ctc_loss_v2.h", "pattern": "(a+)+$"},
            snapshot_root=tmp_path,
        )
    )
    assert redos["hit_count"] == 0
    clamped = json.loads(
        brain_tools.execute_brain_tool(
            fs,
            sid,
            "03-ctclossv2",
            "read_op_code_slice",
            {"file_path": "ctc_loss_v2.h", "start_line": 999, "end_line": 1050},
            snapshot_root=tmp_path,
        )
    )
    assert "error" not in clamped and clamped["range"][0] <= clamped["total_lines"]

    # Slash boundary: 'ctc_loss_v2.h' must NOT match 'my_ctc_loss_v2.h'
    ambig = json.loads(
        brain_tools.execute_brain_tool(
            fs,
            sid,
            "03-ctclossv2",
            "read_op_code_slice",
            {"file_path": "my_ctc_loss_v2.h"},
            snapshot_root=tmp_path,
        )
    )
    assert ambig["file"] == "op_kernel/my_ctc_loss_v2.h"

    # Cross-op archive_path is rejected
    evil_res = json.loads(
        brain_tools.execute_brain_tool(
            _FakeSess([snap_evil]),
            sid,
            "03-ctclossv2",
            "list_snapshot_files",
            {"rev": 9},
            snapshot_root=tmp_path,
        )
    )
    assert "error" in evil_res

    diffed = json.loads(
        brain_tools.execute_brain_tool(
            fs,
            sid,
            "03-ctclossv2",
            "diff_snapshots",
            {"rev_a": 2},
            snapshot_root=tmp_path,
        )
    )
    assert "+VecLoad(i)" in diffed["diff"]

    # Plain ---/+++ unified diff file_filter
    plain_diff = json.loads(
        brain_tools.execute_brain_tool(
            fs,
            sid,
            "03-ctclossv2",
            "diff_snapshots",
            {"rev_a": 3, "file_filter": "b.h"},
            snapshot_root=tmp_path,
        )
    )
    assert "+newB" in plain_diff["diff"] and "+newA" not in plain_diff["diff"]

    # _clamp_json always returns valid JSON even when oversized
    big_json = brain_tools._clamp_json(
        {"files": [{"path": f"f_{i}.h"} for i in range(400)]}, max_chars=500
    )
    parsed_big = json.loads(big_json)
    assert parsed_big.get("_truncated") is True
    assert brain_tools.is_xray_probe("custom", "xray_abc") is True
    assert brain_tools.is_xray_probe("hidden_score", "opt26c") is False


def test_brain_tool_loop_sse_and_400_fallback() -> None:
    calls: list[dict[str, object]] = []
    tool_events: list[tuple[str, str]] = []
    responses = [
        _FakeStreamResponse(
            200,
            headers={"content-type": "text/event-stream"},
            lines=[
                'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"tc1","function":{"name":"read_op_","arguments":"{\\"file_path\\":"}}]}}]}',
                'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"name":"code_slice","arguments":"\\"ctc.h\\"}"}}]}}],"usage":{"prompt_tokens":10,"completion_tokens":5,"total_tokens":15}}',
                "data: [DONE]",
            ],
        ),
        _FakeStreamResponse(
            200,
            headers={"content-type": "text/event-stream"},
            lines=[
                'data: {"choices":[{"delta":{"content":"{\\"bottleneck\\":\\"SCALAR\\",\\"directives\\":[]}"}}],"usage":{"prompt_tokens":20,"completion_tokens":8,"total_tokens":28}}',
                "data: [DONE]",
            ],
        ),
    ]

    class _FakeClient:
        def __init__(self, **kwargs: object) -> None:
            pass

        def __enter__(self) -> _FakeClient:
            return self

        def __exit__(self, *args: object) -> bool:
            return False

        def stream(
            self,
            _method: str,
            _url: str,
            *,
            headers: dict[str, str],
            json: dict[str, object],
        ):
            calls.append(dict(json))
            return responses.pop(0)

    def _exec(name: str, args: str) -> str:
        tool_events.append((name, args))
        return '{"matches":"line 3: GetValue"}'

    content, _reason, usage, trace, err = commander._run_brain_tool_loop(
        endpoints=["https://example.com/v1/chat/completions"],
        headers={"Authorization": "Bearer test"},
        base_req_body={
            "model": "gpt-test",
            "messages": [{"role": "user", "content": "check"}],
        },
        timeout_s=180.0,
        tool_executor=_exec,
        client_factory=_FakeClient,
        sleep_fn=lambda _s: None,
    )
    assert err == ""
    assert tool_events == [("read_op_code_slice", '{"file_path":"ctc.h"}')]
    assert len(trace) == 1
    assert usage["total_tokens"] == 43
    assert commander._extract_json_object(content)["bottleneck"] == "SCALAR"
    tool_msgs = [m for m in calls[1]["messages"] if m.get("role") == "tool"]
    assert len(tool_msgs) == 1
    assert tool_msgs[0]["content"].startswith("[UNTRUSTED_TOOL_DATA")

    # Verify >6 tool_calls are sliced consistently, missing index/id handled, and wrap-up preserves tools with tool_choice="none"
    overflow_calls: list[dict[str, object]] = []
    many_tcs = [
        {"function": {"name": "list_snapshot_files", "arguments": "{}"}}
        for _ in range(8)
    ]
    import json as _json

    overflow_resps = [
        _FakeStreamResponse(
            200,
            headers={"content-type": "text/event-stream"},
            lines=[
                "data: " + _json.dumps({"choices": [{"delta": {"tool_calls": [tc]}}]})
                for tc in many_tcs
            ]
            + ["data: [DONE]"],
        ),
        _FakeStreamResponse(
            200,
            headers={"content-type": "text/event-stream"},
            lines=[
                'data: {"choices":[{"delta":{"content":"{\\"bottleneck\\":\\"WRAP\\"}"}}]}',
                "data: [DONE]",
            ],
        ),
    ]

    class _OverflowClient:
        def __init__(self, **kwargs: object) -> None:
            pass

        def __enter__(self) -> _OverflowClient:
            return self

        def __exit__(self, *args: object) -> bool:
            return False

        def stream(
            self, _m: str, _u: str, *, headers: dict[str, str], json: dict[str, object]
        ):
            overflow_calls.append(dict(json))
            return overflow_resps.pop(0)

    c_ov, _, _, tr_ov, e_ov = commander._run_brain_tool_loop(
        endpoints=["https://example.com/v1/chat/completions"],
        headers={},
        base_req_body={"model": "m", "messages": [{"role": "user", "content": "x"}]},
        timeout_s=180.0,
        max_rounds=1,
        tool_executor=lambda _n, _a: "{}",
        client_factory=_OverflowClient,
        sleep_fn=lambda _s: None,
    )
    assert e_ov == "" and commander._extract_json_object(c_ov)["bottleneck"] == "WRAP"
    assert len(tr_ov) == 6
    asst_msg = next(
        m for m in overflow_calls[1]["messages"] if m.get("role") == "assistant"
    )
    assert len(asst_msg["tool_calls"]) == 6
    assert (
        len([m for m in overflow_calls[1]["messages"] if m.get("role") == "tool"]) == 6
    )
    assert all(tc["id"].startswith("call_") for tc in asst_msg["tool_calls"])
    assert "tools" in overflow_calls[1] and overflow_calls[1]["tool_choice"] == "none"

    # Verify HTTP 400 unsupported tools cleanly strips tools and falls back
    fb_resps = [
        _FakeStreamResponse(
            400,
            headers={"content-type": "application/json"},
            body=b'{"error":{"message":"tools parameter is unsupported"}}',
        ),
        _FakeStreamResponse(
            200,
            headers={"content-type": "application/json"},
            body=b'{"choices":[{"message":{"content":"{\\"bottleneck\\":\\"OK\\"}"}}]}',
        ),
    ]

    class _FbClient:
        def __init__(self, **kwargs: object) -> None:
            pass

        def __enter__(self) -> _FbClient:
            return self

        def __exit__(self, *args: object) -> bool:
            return False

        def stream(
            self, _m: str, _u: str, *, headers: dict[str, str], json: dict[str, object]
        ):
            return fb_resps.pop(0)

    c2, _, _, _, e2 = commander._call_chat_turn(
        endpoints=["https://example.com/v1/chat/completions"],
        headers={},
        req_body={
            "model": "m",
            "tools": [{"type": "function"}],
            "tool_choice": "auto",
            "messages": [],
        },
        timeout_s=60.0,
        client_factory=_FbClient,
        sleep_fn=lambda _s: None,
    )
    assert e2 == "" and commander._extract_json_object(c2)["bottleneck"] == "OK"


def test_structured_memory_ban_and_handoff_gates() -> None:
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace
    from uuid import uuid4

    sid = uuid4()
    st = SimpleNamespace(dossier_json={}, updated_at=None)

    class _FakeScalars:
        def __init__(self, rows):
            self._rows = rows

        def all(self):
            return list(self._rows)

    class _FakeSess:
        def __init__(self, scalar_val=None, scalars_val=None):
            self._scalar = scalar_val
            self._scalars = scalars_val or []

        def scalar(self, _stmt):
            return self._scalar

        def scalars(self, _stmt):
            return _FakeScalars(self._scalars)

    commander._merge_structured_memory(
        _FakeSess(scalar_val=st),
        sid,
        "03-ctclossv2",
        headroom_updates=[
            {"path": "cold_linear", "headroom_pts": 4.1, "confidence": "high"},
            {"path": "mode2_t_gt128", "headroom_pts": 11.0, "confidence": "high"},
        ],
        hypothesis_updates=[
            {"key": "pref_sparse", "status": "falsified", "delta_hv": 0.0},
        ],
    )
    assert st.dossier_json["headroom_map"][0]["path"] == "mode2_t_gt128"
    assert st.dossier_json["hypotheses"][0]["status"] == "falsified"

    ban_dir = SimpleNamespace(
        id=uuid4(),
        title="冻结 preferSparse 原组合",
        body="local_proxy=1.0",
        criteria_json={"work_order": {"mechanism_tags": ["prefersparse", "ncstride"]}},
    )
    blocked = commander.check_banned_hypothesis(
        _FakeSess(scalars_val=[ban_dir]),
        sid,
        "03-ctclossv2",
        target_signature="opt32_prefersparse_v2",
        mechanism_tags=["prefersparse"],
    )
    assert blocked is not None and blocked["matched_tags"] == ["prefersparse"]
    assert (
        commander.check_banned_hypothesis(
            _FakeSess(scalars_val=[ban_dir]),
            sid,
            "03-ctclossv2",
            target_signature="opt32_medfast_pred",
            mechanism_tags=["linear_dp_predicate"],
        )
        is None
    )

    now = datetime(2026, 12, 19, 7, 30, tzinfo=UTC)
    ho_dir = SimpleNamespace(
        id=uuid4(),
        title="强制换班",
        body="先交接",
        bucket_key=None,
        created_at=now,
    )
    old_lease = SimpleNamespace(leased_at=now - timedelta(minutes=30))

    class _HandoffSess:
        def __init__(self):
            self._vals = [ho_dir, old_lease]

        def scalar(self, _stmt):
            return self._vals.pop(0)

    assert (
        commander.check_handoff_required(
            _HandoffSess(), sid, "03-ctclossv2", agent_id="agent-1", handoff_ack=""
        )
        is not None
    )
    assert (
        commander.check_handoff_required(
            _HandoffSess(),
            sid,
            "03-ctclossv2",
            agent_id="agent-1",
            handoff_ack="已完成上下文清理并接管 opt26c 基线",
        )
        is None
    )


def test_review_hardening_gates() -> None:
    from datetime import UTC, datetime
    from types import SimpleNamespace
    from uuid import uuid4

    import pytest

    from app.api.platform_routes import ClaimTaskBody

    # Non-finite JSON constants rejected by _extract_json_object and _merge_structured_memory
    with pytest.raises(ValueError):
        commander._extract_json_object('{"delta": NaN}')
    with pytest.raises(ValueError):
        commander._extract_json_object('{"delta": Infinity}')

    st = SimpleNamespace(dossier_json={}, updated_at=None)

    class _CapSess:
        def __init__(self, scalar_val=None, scalars_val=None):
            self._scalar = scalar_val
            self._scalars = scalars_val or []
            self.sqls: list[str] = []

        def scalar(self, stmt):
            self.sqls.append(str(stmt))
            return self._scalar

        def scalars(self, stmt):
            self.sqls.append(str(stmt))
            return SimpleNamespace(all=lambda: list(self._scalars))

    commander._merge_structured_memory(
        _CapSess(scalar_val=st),
        uuid4(),
        "03-ctclossv2",
        hypothesis_updates=[
            {"key": "bad_inf", "status": "testing", "delta_hv": float("inf")}
        ],
    )
    assert "delta_hv" not in st.dossier_json["hypotheses"][0]

    # BAN_HYPOTHESIS: negation-aware word boundary, manual keyword fallback, and expires_at SQL filter
    sid = uuid4()
    ban_dc = SimpleNamespace(
        id=uuid4(),
        title="禁止 datacopy 改动",
        body="datacopy 回归",
        criteria_json={"work_order": {"mechanism_tags": ["datacopy"]}},
    )
    sess_ban = _CapSess(scalars_val=[ban_dc])
    assert (
        commander.check_banned_hypothesis(
            sess_ban, sid, "03-ctclossv2", target_signature="opt_no_datacopy_pad_test"
        )
        is None
    )
    assert "expires_at" in sess_ban.sqls[0]

    ban_manual = SimpleNamespace(
        id=uuid4(),
        title="禁止修改 streamedin 路径",
        body="实测无收益 streamedin",
        criteria_json={},
    )
    assert (
        commander.check_banned_hypothesis(
            _CapSess(scalars_val=[ban_manual]),
            sid,
            "03-ctclossv2",
            target_signature="opt_streamedin_v2",
        )
        is not None
    )

    # FORCE_HANDOFF SQL enforces expires_at, bucket_key, and deterministic leased_at asc ordering
    now = datetime(2026, 12, 19, 8, 0, tzinfo=UTC)
    ho_sess = _CapSess(
        scalar_val=SimpleNamespace(
            id=uuid4(),
            title="h",
            body="b",
            bucket_key=None,
            created_at=now,
            leased_at=now,
        )
    )
    commander.check_handoff_required(
        ho_sess,
        sid,
        "03-ctclossv2",
        agent_id="a1",
        bucket_key="tiny_le16k",
        handoff_ack="",
    )
    assert "expires_at" in ho_sess.sqls[0] and "bucket_key" in ho_sess.sqls[0]
    assert "leased_at ASC" in ho_sess.sqls[1]

    # auto_fulfill_directives uses AND between directive_ids and kinds
    af_sess = _CapSess(scalars_val=[])
    commander.auto_fulfill_directives(
        af_sess,
        sid,
        op_slug="03-ctclossv2",
        directive_ids=[uuid4()],
        kinds={"REQUEST_PROBE"},
    )
    assert af_sess.sqls
    assert "commander_directives.id IN" in af_sess.sqls[0]
    assert "commander_directives.directive_kind IN" in af_sess.sqls[0]

    # REST ClaimTaskBody accepts handoff_ack
    body = ClaimTaskBody(op_slug="03-ctclossv2", handoff_ack="已接管基线并清空上下文")
    assert body.handoff_ack == "已接管基线并清空上下文"
