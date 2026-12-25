"""Regression tests covering all intelligence loop fixes (zero external network/DB)."""

from __future__ import annotations

import inspect
import math
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.api.commander_routes import DirectiveBulkActionBody, ProbeCompleteBody
from app.errors import ApiError
from app.mcp_remote import wf_record_probe_result
from app.platform import commander, probes, skill_engine
from app.platform.command_center.supervisor import build_supervisor_report
from app.publisher import search as kb_search
from app.publisher.schemas import ReleaseEntry, SearchContext, SearchRequest


def test_builtin_commander_prompts_require_structured_memory_fields() -> None:
    by_key = {
        t["template_key"]: t["content_json"]["system_prompt"]
        for t in commander.BUILTIN_PROMPT_TEMPLATES
    }
    for key in (
        "commander_breakthrough",
        "supervisor_anti_hallucination",
        "probe_distiller",
    ):
        prompt = by_key[key]
        assert "headroom_updates" in prompt
        assert "hypothesis_updates" in prompt
        assert "new_probe_facts" in prompt


def test_supervisor_distinguishes_proposed_from_executing_tasks() -> None:
    snap_proposed = {
        "op_slug": "03-ctclossv2",
        "state": {
            "no_gain_streak": 0,
            "counterexample_streak": 0,
            "bench_mode": "NORMAL",
        },
        "tasks": [
            {"status": "proposed", "priority": 70, "title": "待审批任务1"},
            {"status": "proposed", "priority": 60, "title": "待审批任务2"},
        ],
        "reports": [],
    }
    rep = build_supervisor_report(snap_proposed)
    assert rep["report_kind"] == "pending_approval"
    assert rep["agent_status"] == "observing"
    assert "待队长审批" in rep["summary"]

    snap_mixed = {
        "op_slug": "03-ctclossv2",
        "state": {
            "no_gain_streak": 0,
            "counterexample_streak": 0,
            "bench_mode": "NORMAL",
        },
        "tasks": [
            {"status": "running", "priority": 80, "title": "执行中"},
            {"status": "proposed", "priority": 60, "title": "待审批"},
        ],
        "reports": [],
    }
    rep2 = build_supervisor_report(snap_mixed)
    assert rep2["report_kind"] == "progress"
    assert rep2["agent_status"] == "waiting_eval"
    assert "另有 1 个待审批" in rep2["summary"]


def test_probe_complete_body_and_mcp_expose_telemetry_fields() -> None:
    body = ProbeCompleteBody(
        op_slug="03-ctclossv2",
        target_signature="cand_v2",
        score=62.5,
        local_proxy=1.18,
        w_bi_ratio=0.96,
        bucket_key="large_512k_plus",
    )
    assert body.local_proxy == 1.18
    assert body.w_bi_ratio == 0.96
    assert body.bucket_key == "large_512k_plus"

    sig = inspect.signature(wf_record_probe_result)
    for param in ("local_proxy", "w_bi_ratio", "bucket_key"):
        assert param in sig.parameters

    bulk = DirectiveBulkActionBody(action="reject", op_slug="03-ctclossv2")
    assert bulk.action == "reject"
    assert bulk.op_slug == "03-ctclossv2"

    with pytest.raises(ValidationError):
        ProbeCompleteBody(op_slug="03-ctclossv2", local_proxy=-0.1)
    with pytest.raises(ValidationError):
        ProbeCompleteBody(op_slug="03-ctclossv2", w_bi_ratio=float("nan"))

    with pytest.raises(ApiError) as exc_info:
        commander.bulk_update_directives(
            SimpleNamespace(), uuid4(), action="approve", op_slug="03-ctclossv2"
        )
    assert exc_info.value.code == "DIRECTIVE_IDS_REQUIRED"


def test_collect_correlation_series_orders_chronologically_and_dedupes_runs() -> None:
    t0 = datetime(2026, 12, 24, 1, 0, tzinfo=UTC)
    run_id_1 = uuid4()
    run_id_2 = uuid4()

    class FakeList:
        def __init__(self, items):
            self._items = items

        def all(self):
            return list(self._items)

    class FakeSession:
        def __init__(self):
            self.calls = 0

        def scalars(self, _stmt):
            self.calls += 1
            if self.calls == 1:
                # Two ExperimentRuns: older run_1 (normal), newer run_2 (normal)
                return FakeList(
                    [
                        SimpleNamespace(
                            id=run_id_2,
                            created_at=t0 + timedelta(minutes=30),
                            local_proxy=1.25,
                            est_hid=None,
                            probe_median_score=65.0,
                            is_counterexample=False,
                        ),
                        SimpleNamespace(
                            id=run_id_1,
                            created_at=t0 + timedelta(minutes=10),
                            local_proxy=1.10,
                            est_hid=None,
                            probe_median_score=60.0,
                            is_counterexample=False,
                        ),
                    ]
                )
            # Probes: old probe at t0 (counterexample=True) + duplicate probe linked to run_id_1
            return FakeList(
                [
                    SimpleNamespace(
                        id=uuid4(),
                        run_id=run_id_1,
                        probe_kind="hidden_score",
                        target_signature="dup_run1",
                        created_at=t0 + timedelta(minutes=11),
                        reported_at=t0 + timedelta(minutes=11),
                        est_hid=None,
                        score=60.0,
                        raw_metrics_json={
                            "local_proxy": 1.10,
                            "is_counterexample": True,
                        },
                    ),
                    SimpleNamespace(
                        id=uuid4(),
                        run_id=None,
                        probe_kind="hidden_score",
                        target_signature="old_ce",
                        created_at=t0,
                        reported_at=t0,
                        est_hid=None,
                        score=55.0,
                        raw_metrics_json={
                            "local_proxy": 1.20,
                            "is_counterexample": True,
                        },
                    ),
                ]
            )

    points, ce_flags = probes.collect_correlation_series(
        FakeSession(), uuid4(), "03-ctclossv2"
    )
    # Ordered chronologically: old_ce (t0) -> run_1 (t0+10m) -> run_2 (t0+30m); dup_run1 excluded
    assert points == [(1.20, 55.0), (1.10, 60.0), (1.25, 65.0)]
    assert ce_flags == [True, False, False]


def test_detect_noise_only_uses_empirical_repeat_spread_fallback(monkeypatch) -> None:
    class FakeResult:
        def __init__(self, items):
            self._items = items

        def all(self):
            return list(self._items)

    class FakeSession:
        def __init__(self):
            self.calls = 0

        def scalars(self, _stmt):
            self.calls += 1
            if self.calls == 1:
                # Only 1 node_noise probe (insufficient for primary spread)
                return FakeResult([SimpleNamespace(score=58.0)])
            # Repeated completed probes on same target_signature -> spread = 0.6
            return FakeResult(
                [
                    SimpleNamespace(target_signature="sig_a", score=60.4),
                    SimpleNamespace(target_signature="sig_a", score=59.8),
                    SimpleNamespace(target_signature="sig_edit", score=70.0),
                    SimpleNamespace(
                        target_signature="sig_edit", score=55.0
                    ),  # >5.0 ignored
                ]
            )

        def scalar(self, _stmt):
            return SimpleNamespace(score=60.0)

    sid = uuid4()
    assert (
        probes._detect_noise_only(
            FakeSession(), sid, "03-ctclossv2", 60.4, environment_key="env1"
        )
        is True
    )
    assert (
        probes._detect_noise_only(
            FakeSession(), sid, "03-ctclossv2", 61.5, environment_key="env1"
        )
        is False
    )


def test_evolve_skills_calls_mark_stale_scope_rules_without_double_publish(
    monkeypatch,
) -> None:
    called: list[dict] = []

    def fake_mark_stale(
        _session,
        _space_id,
        *,
        active_cann,
        active_soc=None,
        publish=True,
        bump_epoch=True,
    ):
        called.append(
            {
                "active_cann": active_cann,
                "active_soc": active_soc,
                "publish": publish,
                "bump_epoch": bump_epoch,
            }
        )
        return 2

    epoch_bumps: list[int] = []
    monkeypatch.setattr(skill_engine, "mark_stale_scope_rules", fake_mark_stale)
    monkeypatch.setattr(
        skill_engine,
        "_bump_invalidation_epoch",
        lambda _s, _sid: epoch_bumps.append(1) or 9,
    )
    monkeypatch.setattr(
        skill_engine,
        "_publish_skill_release",
        lambda _s, _sid: (SimpleNamespace(release_seq=13, status="STABLE"), True),
    )

    class EmptyResult:
        def __init__(self, items=None):
            self._items = list(items or [])

        def __iter__(self):
            return iter(self._items)

        def all(self):
            return list(self._items)

    class FakeSession:
        def __init__(self):
            self.idx = 0

        def scalars(self, _stmt):
            self.idx += 1
            if self.idx == 1:
                return EmptyResult(
                    [SimpleNamespace(op_slug="03-ctclossv2", cann_version="9.1.0")]
                )
            return EmptyResult([])

        def scalar(self, _stmt):
            return 0

        def flush(self):
            return None

    res = skill_engine.evolve_skills(FakeSession(), uuid4())
    assert called == [
        {
            "active_cann": "9.1.0",
            "active_soc": None,
            "publish": False,
            "bump_epoch": False,
        }
    ]
    assert res["stale_demoted"] == 2
    assert res["invalidation_epoch"] == 9
    assert len(epoch_bumps) == 1


def test_search_bm25_synonyms_and_optional_embedding_rerank(monkeypatch) -> None:
    e1 = ReleaseEntry(
        entry_id=uuid4(),
        revision=1,
        grade="L2",
        enforcement="advice",
        evidence_ids=[],
        payload={
            "claim": {
                "statement": "Enable KERNEL_TYPE_MIX_AIV_1_0 to reduce TINY dispatch floor"
            },
            "scope": {"soc": "910b"},
        },
    )
    e2 = ReleaseEntry(
        entry_id=uuid4(),
        revision=1,
        grade="L2",
        enforcement="advice",
        evidence_ids=[],
        payload={
            "claim": {
                "statement": "Use DataCopyPad for unaligned tail copies on MED/LARGE shapes"
            },
            "scope": {"soc": "910b"},
        },
    )

    # Synonym match: 混合核 -> MIX_AIV_1_0
    req = SearchRequest(
        release=1,
        query="混合核",
        context=SearchContext(soc="910b"),
        limit=10,
    )
    res = kb_search.rank_entries([e1, e2], req)
    assert len(res.items) == 1
    assert res.items[0].entry.entry_id == e1.entry_id

    # Optional embedding rerank blends cosine similarity cleanly when configured
    kb_search._EMBED_CACHE.clear()
    monkeypatch.setenv("APEX_EMBEDDING_URL", "https://embed.example.com/v1")
    monkeypatch.setenv("APEX_EMBEDDING_MODEL", "test-embed")
    dns_flags: list[bool] = []
    monkeypatch.setattr(
        commander,
        "validate_provider_base_url",
        lambda raw, *, resolve_dns=False: dns_flags.append(resolve_dns) or raw,
    )

    def fake_post(url, *, headers, json, timeout, trust_env, follow_redirects):
        assert url == "https://embed.example.com/v1/embeddings"
        vecs = []
        for txt in json["input"]:
            if "datacopypad" in txt.lower() or "尾块" in txt.lower():
                vecs.append({"embedding": [1.0, 0.0]})
            else:
                vecs.append({"embedding": [0.0, 1.0]})
        return SimpleNamespace(status_code=200, json=lambda: {"data": vecs})

    monkeypatch.setattr(kb_search.httpx, "post", fake_post)
    boosts = kb_search._optional_embedding_rerank(
        "尾块搬运优化", [(e1.entry_id, "mix_aiv"), (e2.entry_id, "datacopypad")]
    )
    assert dns_flags == [True]
    assert boosts[e2.entry_id] > boosts.get(e1.entry_id, 0.0)

    # Reject NaN embedding vectors cleanly without poisoning cache
    kb_search._EMBED_CACHE.clear()
    monkeypatch.setattr(
        kb_search.httpx,
        "post",
        lambda *a, **kw: SimpleNamespace(
            status_code=200,
            json=lambda: {
                "data": [{"embedding": [math.nan, 1.0]}, {"embedding": [1.0, 0.0]}]
            },
        ),
    )
    assert kb_search._optional_embedding_rerank("q", [(e1.entry_id, "d")]) == {}
    assert len(kb_search._EMBED_CACHE) == 0


def test_get_op_dossier_returns_headroom_map_and_hypotheses(monkeypatch) -> None:
    monkeypatch.setattr(commander, "ensure_builtin_templates", lambda _s, _sid: False)
    monkeypatch.setattr(commander, "get_op_probe_context", lambda _s, _sid, _op: {})
    monkeypatch.setattr(commander, "list_directives", lambda _s, _sid, **kw: [])

    fake_state = SimpleNamespace(
        archetype="SERIAL_DP_BRANCH",
        dossier_json={
            "dead_ends": ["old_dead"],
            "headroom_map": [{"path": "TINY", "headroom_pts": 8.5}],
            "hypotheses": [{"key": "h1", "status": "proposed"}],
        },
    )
    fake_session = SimpleNamespace(scalar=lambda _stmt: fake_state)
    res = commander.get_op_dossier(fake_session, uuid4(), "03-ctclossv2")
    assert res["dossier"]["headroom_map"] == [{"path": "TINY", "headroom_pts": 8.5}]
    assert res["dossier"]["hypotheses"] == [{"key": "h1", "status": "proposed"}]


def test_apex_edge_cli_supports_probe_role() -> None:
    from clients import apex_edge

    parser = apex_edge.build_parser()
    ns = parser.parse_args(
        [
            "run",
            "--role",
            "probe",
            "--probe-adapters",
            "/tmp/adapters.json",
            "--probe-timeout",
            "300",
        ]
    )
    assert ns.role == "probe"
    assert ns.probe_adapters == "/tmp/adapters.json"
    assert ns.probe_timeout == 300


def test_v3_frontend_exposes_llm_propose_bulk_directives_and_tickets() -> None:
    root = Path(__file__).resolve().parent.parent / "app" / "web"
    html = (root / "index.html").read_text(encoding="utf-8")
    kb_js = (root / "assets" / "v3" / "kb.js").read_text(encoding="utf-8")
    ai_js = (root / "assets" / "v3" / "ai.js").read_text(encoding="utf-8")

    assert "btn-kb-llm-propose" in html
    assert "btn-ai-scan-tickets" in html
    assert "rail-pending-directives-box" in html
    assert "rail-tickets-box" in html
    assert "probe-rec-local-proxy" in html
    assert "/api/v1/skills/llm-propose?max_rules=3" in kb_js
    assert "/api/v1/commander/directives/bulk-action" in ai_js
    assert "/api/v1/commander/tickets/scan" in ai_js

    main_js = (root / "assets" / "v3" / "main.js").read_text(encoding="utf-8")
    home_js = (root / "assets" / "v3" / "home.js").read_text(encoding="utf-8")
    api_js = (root / "assets" / "v3" / "api.js").read_text(encoding="utf-8")
    assert "ssePendingRefresh" in main_js
    assert "focusout" in main_js
    assert "/api/v1/skills/status" in home_js
    assert "kbStage: 'active'" in api_js


def test_kb_auto_publish_publishes_dedupes_and_respects_protected_rules(
    monkeypatch,
) -> None:
    from types import SimpleNamespace
    from uuid import uuid4

    from app.platform import kb_curator
    from app.publisher.schemas import HeadStatus, ReleaseEntry

    space_id = uuid4()
    published_entries: list[ReleaseEntry] = []
    emitted: list[dict] = []

    class _FakeSession:
        def scalar(self, _stmt):
            return 1

        def flush(self):
            pass

        def begin_nested(self):
            from contextlib import nullcontext

            return nullcontext()

    monkeypatch.setattr(
        kb_curator,
        "get_head",
        lambda _s, _sid: HeadStatus(
            head_seq=len(published_entries), invalidation_epoch=0
        ),
    )
    monkeypatch.setattr(
        kb_curator,
        "load_snapshot",
        lambda _s, _sid, *, release_seq: list(published_entries),
    )
    monkeypatch.setattr(
        kb_curator,
        "_ensure_audit_proposal",
        lambda *_a, **_kw: [],
    )
    monkeypatch.setattr(
        kb_curator,
        "emit_activity",
        lambda _s, **kw: emitted.append(kw),
    )

    def _fake_publish(_s, _sid, *, entry, **_kw):
        published_entries.append(entry)
        return SimpleNamespace(release_seq=len(published_entries))

    monkeypatch.setattr(kb_curator, "publish_entry", _fake_publish)

    # 1. Normal optimization item -> auto-published immediately
    item1 = SimpleNamespace(
        id=uuid4(),
        space_id=space_id,
        team_id=None,
        op_slug="01-concatd",
        curation_kind="STRUCTURIZE_DRAFT",
        source_kind="mcp_propose",
        source_run_id=None,
        title="[回流] 01-concatd · mix_aiv",
        draft_payload_json={
            "category": "optimization",
            "claim": {
                "subject": "01-concatd",
                "predicate": "mix_aiv",
                "metric": "score",
                "direction": "higher_is_better",
                "effect": "improvement",
                "statement": "Switch to MIX_AIV_1_0 for TINY_BOUND shapes",
            },
            "scope": {
                "soc": "Ascend910B",
                "arch": "dav_c220",
                "cann": "9.1.0",
                "operator": "01-concatd",
            },
            "when_to_apply": "TINY_BOUND",
        },
        evidence_payload_json={},
        target_entry_ids_json=[],
        status="ready_review",
        proposal_id=None,
        reviewed_by="",
        review_note="",
        updated_at=None,
    )
    assert kb_curator._auto_publish_curation_item(_FakeSession(), item1) is True
    assert item1.status == "approved"
    assert len(published_entries) == 1
    assert published_entries[0].enforcement == "advice"
    assert emitted[-1]["kind"] == "kb.published"

    # 2. Duplicate item -> auto-deduped without publishing a duplicate entry
    item_dup = SimpleNamespace(
        **{
            **item1.__dict__,
            "id": uuid4(),
            "status": "ready_review",
            "draft_payload_json": {
                k: v
                for k, v in item1.draft_payload_json.items()
                if not k.startswith("published_")
            },
        }
    )
    assert kb_curator._auto_publish_curation_item(_FakeSession(), item_dup) is True
    assert item_dup.status == "approved"
    assert len(published_entries) == 1
    assert emitted[-1]["kind"] == "kb.auto_deduped"

    # 3. Protected hard_ban rule -> auto-publish blocked and kept for maintainer review
    protected_id = uuid4()
    published_entries.append(
        ReleaseEntry(
            entry_id=protected_id,
            revision=1,
            payload={
                "category": "hardware_laws",
                "claim": {
                    "subject": "02-protected-op",
                    "predicate": "no_ub_overflow",
                    "metric": "score",
                    "direction": "higher_is_better",
                    "effect": "required",
                    "statement": "Never exceed 192KB UB",
                },
                "scope": {
                    "soc": "Ascend910B",
                    "arch": "dav_c220",
                    "cann": "9.1.0",
                    "operator": "02-protected-op",
                },
            },
            grade="L2",
            enforcement="hard_ban",
            evidence_ids=[],
        )
    )
    item_prot = SimpleNamespace(
        **{
            **item1.__dict__,
            "id": uuid4(),
            "op_slug": "02-protected-op",
            "status": "ready_review",
            "target_entry_ids_json": [str(protected_id)],
            "draft_payload_json": {
                "category": "optimization",
                "claim": {
                    "subject": "02-protected-op",
                    "predicate": "override_ub",
                    "metric": "score",
                    "direction": "higher_is_better",
                    "effect": "improvement",
                    "statement": "Try larger UB",
                },
                "scope": {
                    "soc": "Ascend910B",
                    "arch": "dav_c220",
                    "cann": "9.1.0",
                    "operator": "02-protected-op",
                },
            },
        }
    )
    assert kb_curator._auto_publish_curation_item(_FakeSession(), item_prot) is False
    assert item_prot.status == "ready_review"
    assert item_prot.draft_payload_json["auto_publish_blocked"] is True
    assert len(published_entries) == 2

    # 4. MERGE_DUPLICATES should not be silently swallowed by dedupe
    item_merge = SimpleNamespace(
        **{
            **item1.__dict__,
            "id": uuid4(),
            "curation_kind": "MERGE_DUPLICATES",
            "status": "ready_review",
            "draft_payload_json": {
                k: v
                for k, v in item1.draft_payload_json.items()
                if not k.startswith("published_")
            },
        }
    )
    assert kb_curator._auto_publish_curation_item(_FakeSession(), item_merge) is False
    assert item_merge.draft_payload_json["auto_publish_blocked"] is True
    assert (
        item_merge.draft_payload_json["auto_publish_block_reason"]
        == "MANUAL_RECONCILIATION_REQUIRED"
    )

    # 5. Permanent PublisherError marks auto_publish_blocked to prevent worker spin
    from app.publisher.service import PublisherError

    monkeypatch.setattr(
        kb_curator,
        "publish_entry",
        lambda *_a, **_kw: (_ for _ in ()).throw(
            PublisherError(422, "SCHEMA_INVALID", "too large")
        ),
    )
    item_err = SimpleNamespace(
        **{
            **item1.__dict__,
            "id": uuid4(),
            "op_slug": "09-other",
            "status": "ready_review",
            "draft_payload_json": {
                "category": "optimization",
                "claim": {
                    "subject": "09-other",
                    "predicate": "big_rule",
                    "metric": "score",
                    "direction": "higher_is_better",
                    "effect": "improvement",
                    "statement": "Unique oversized payload test",
                },
                "scope": {
                    "soc": "Ascend910B",
                    "arch": "dav_c220",
                    "cann": "9.1.0",
                    "operator": "09-other",
                },
            },
        }
    )
    assert kb_curator._auto_publish_curation_item(_FakeSession(), item_err) is False
    assert item_err.draft_payload_json["auto_publish_blocked"] is True
    assert item_err.draft_payload_json["auto_publish_block_reason"] == "SCHEMA_INVALID"


def test_llm_skill_propose_auto_activates_without_manual_review(monkeypatch) -> None:
    import json
    from types import SimpleNamespace
    from uuid import uuid4

    from app.platform import commander as commander_svc
    from app.platform import skill_engine

    space_id = uuid4()
    added: list[object] = []
    published: list[bool] = []
    emitted: list[dict] = []

    class _FakeScalars:
        def __init__(self, rows):
            self._rows = rows

        def all(self):
            return list(self._rows)

        def __iter__(self):
            return iter(self._rows)

    class _FakeSession:
        def __init__(self):
            self._calls = 0

        def scalar(self, _stmt):
            return SimpleNamespace(
                id=uuid4(),
                base_url="https://api.example.com/v1",
                api_key_enc="enc",
                default_model="demo-model",
                is_active=True,
            )

        def scalars(self, _stmt):
            self._calls += 1
            # First call returns recent_runs so digest is non-empty; others return empty
            if self._calls == 1:
                return _FakeScalars(
                    [
                        SimpleNamespace(
                            id=uuid4(),
                            op_slug="01-concatd",
                            decision="promoted",
                            strategy_tag="mix_aiv",
                            hypothesis="Use MIX_AIV_1_0",
                            local_proxy=1.2,
                            probe_median_score=85.0,
                        )
                    ]
                )
            return _FakeScalars([])

        def get(self, _model, _key):
            return None

        def add(self, obj):
            added.append(obj)

        def flush(self):
            pass

    monkeypatch.setattr(
        commander_svc, "_select_commander_profile", lambda *_a, **_kw: None
    )
    monkeypatch.setattr(
        commander_svc, "validate_provider_base_url", lambda url, **_kw: url
    )
    monkeypatch.setattr(commander_svc, "decrypt_api_key", lambda _enc: "sk-test")
    monkeypatch.setattr(
        commander_svc,
        "_call_chat_completions",
        lambda **_kw: (
            json.dumps(
                {
                    "summary": "提炼 1 条有效规则",
                    "rules": [
                        {
                            "action": "DO",
                            "source_kind": "cross_op_win",
                            "op_slugs": ["01-concatd"],
                            "trigger_text": "TINY_BOUND 算子且仍使用 AIV_ONLY",
                            "rule_text": "优先切换 KERNEL_TYPE_MIX_AIV_1_0",
                            "rationale": "实测晋升至 85.0 分",
                        }
                    ],
                },
                ensure_ascii=False,
            ),
            "",
            {},
            None,
        ),
    )
    monkeypatch.setattr(
        skill_engine,
        "_publish_skill_release",
        lambda *_a, **_kw: (
            published.append(True) or SimpleNamespace(release_seq=7),
            True,
        ),
    )
    monkeypatch.setattr(
        skill_engine, "_emit_activity", lambda *_a, **kw: emitted.append(kw)
    )

    res = skill_engine.propose_skill_rules_with_llm(
        _FakeSession(), space_id, max_rules=3
    )
    assert res["proposed_count"] == 1
    assert res["auto_activated_count"] == 1
    assert res["release_seq"] == 7
    assert res["rules"][0]["state"] == "ACTIVE"
    assert published == [True]
    assert emitted and emitted[-1]["kind"] == "skill.llm_proposed"


def test_llm_skill_propose_detects_conflict_with_opposite_incumbent(
    monkeypatch,
) -> None:
    import json
    from types import SimpleNamespace
    from uuid import uuid4

    from app.platform import commander as commander_svc
    from app.platform import skill_engine

    space_id = uuid4()
    incumbent = SimpleNamespace(
        rule_id="inc_avoid_01",
        action="AVOID",
        state="ACTIVE",
        scope_json={
            "llm_candidate": True,
            "operator": "01-concatd",
            "cann_version": "9.1.0",
            "rationale": "old reason",
        },
    )
    added: list[object] = []

    class _FakeScalars:
        def __init__(self, rows):
            self._rows = rows

        def all(self):
            return list(self._rows)

        def __iter__(self):
            return iter(self._rows)

    class _FakeSession:
        def __init__(self):
            self._calls = 0

        def scalar(self, _stmt):
            return SimpleNamespace(
                id=uuid4(),
                base_url="https://api.example.com/v1",
                api_key_enc="enc",
                default_model="demo-model",
                is_active=True,
            )

        def scalars(self, _stmt):
            self._calls += 1
            if self._calls == 1:
                return _FakeScalars(
                    [
                        SimpleNamespace(
                            id=uuid4(),
                            op_slug="01-concatd",
                            decision="promoted",
                            strategy_tag="mix_aiv",
                            hypothesis="Use MIX_AIV_1_0",
                            local_proxy=1.2,
                            probe_median_score=85.0,
                        )
                    ]
                )
            if self._calls == 6:
                return _FakeScalars([incumbent])
            return _FakeScalars([])

        def get(self, _model, _key):
            return None

        def add(self, obj):
            if getattr(obj, "id", None) is None and hasattr(obj, "job_kind"):
                obj.id = uuid4()
            added.append(obj)

        def flush(self):
            pass

    monkeypatch.setattr(
        commander_svc, "_select_commander_profile", lambda *_a, **_kw: None
    )
    monkeypatch.setattr(
        commander_svc, "validate_provider_base_url", lambda url, **_kw: url
    )
    monkeypatch.setattr(commander_svc, "decrypt_api_key", lambda _enc: "sk-test")
    monkeypatch.setattr(
        commander_svc,
        "_call_chat_completions",
        lambda **_kw: (
            json.dumps(
                {
                    "summary": "冲突测试规则",
                    "rules": [
                        {
                            "action": "DO",
                            "source_kind": "cross_op_win",
                            "op_slugs": ["01-concatd"],
                            "trigger_text": "01-concatd 小张量",
                            "rule_text": "启用新策略",
                            "rationale": "new reason",
                        }
                    ],
                },
                ensure_ascii=False,
            ),
            "",
            {},
            None,
        ),
    )
    monkeypatch.setattr(skill_engine, "_emit_activity", lambda *_a, **_kw: None)

    res = skill_engine.propose_skill_rules_with_llm(
        _FakeSession(), space_id, max_rules=3
    )
    assert res["proposed_count"] == 1
    assert res["auto_activated_count"] == 0
    assert res["conflicts_queued_count"] == 1
    assert res["rules"][0]["state"] == "CANDIDATE"
