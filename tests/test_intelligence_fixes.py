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
