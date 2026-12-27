"""Run explicitly with PYTEST_ADDOPTS="-s tests/benchmark_hub.py" bash tests/integration.sh.

The wrapper creates an isolated PostgreSQL database. API timings include FastAPI,
authentication, database work and response serialization. Only backtest measures
pure computation. Set APEX_BENCHMARK_PROBES=200 for a large overview. Preparing
these tasks through the protocol takes longer than the timed reads.
"""

import os
from random import Random
from statistics import median
from time import perf_counter
from uuid import UUID

from sqlalchemy.orm import Session
from test_platform_refactor import platform_hub as platform_hub
from test_probe_overview_performance import _reviewed_plan
from test_probe_protocol import env as env
from test_research_backtest import history

from app.platform.research import scoring
from app.publisher.schemas import ReleaseEntry
from app.publisher.service import publish_snapshot


def measure(client, headers, path, body=None, *, repeats=3):
    timings = []
    for _ in range(repeats):
        start = perf_counter()
        if body is None:
            response = client.get("/api/v1/" + path, headers=headers)
        else:
            response = client.post("/api/v1/" + path, headers=headers, json=body)
        timings.append((perf_counter() - start) * 1000)
        assert response.status_code == 200, response.text[:500]
    print(f"{path} {median(timings):.2f} ms", flush=True)
    return response.json()


def test_workspace(platform_hub, monkeypatch):
    client, engine, [(space, _, headers, _), _] = platform_hub
    monkeypatch.delenv("APEX_EMBEDDING_URL", raising=False)
    entries = []
    for i in range(1000):
        # Twenty repeated pairs, plus entries with overlapping vocabulary.
        n = i // 2 * 2 if i < 40 else i
        entries.append(
            ReleaseEntry(
                entry_id=UUID(int=i + 1),
                revision=1,
                grade="L1",
                payload={
                    "category": "optimization",
                    "scope": {"soc": "synthetic"},
                    "claim": {
                        "subject": f"SyntheticOp{n % 10}",
                        "predicate": f"strategy_{n % 125}",
                        "effect": "improvement",
                        "statement": (
                            f"tile kernel_{n % 10} ub dtype_{n % 4} "
                            f"shape_{n % 31} stride_{n % 23} mode_{n % 97} "
                            f"window_{n} case{n} reduce_{n % 113}"
                        ),
                    },
                },
            )
        )
    with Session(engine) as db, db.begin():
        publish_snapshot(db, space, expected_head=0, entries=entries)
    measure(client, headers, "workflow/overview", repeats=1)
    measure(client, headers, "workflow/overview", repeats=9)
    measure(client, headers, "kb/entries", repeats=5)
    for q in ("", "ub tile", "case340"):
        print(f"query={q!r}", end=" ")
        hits = measure(client, headers, "search", {"release": 1, "query": q})
        assert len(hits["items"]) == (1 if q == "case340" else 20)
    assert (
        measure(client, headers, "kb/curation-runs", {}, repeats=1)["created_count"]
        == 20
    )
    assert measure(client, headers, "kb/curation-runs", {})["created_count"] == 0


def test_batch_scoring(platform_hub):
    client, _, [(_, _, headers, _), _] = platform_hub
    at = "2025-01-01T00:00:00Z"
    scope = dict(
        platform="synthetic", competition_id="demo", problem_id="1", op_slug="demo"
    )
    path = "probes/research/entries"
    rule = dict(
        id="rule",
        kind="rule",
        available_at=at,
        data=dict(formula="inverse", status="historical", cap=100),
    )
    calculations = [
        dict(
            id=f"score{i}",
            kind="calculation",
            operation="score_point",
            available_at=at,
            inputs={"rule": "rule"},
            data={"latency_us": 100 + i, "tbest_us": 100},
        )
        for i in range(500)
    ]
    timings = []
    for run in range(3):
        scope["problem_id"] = str(run)
        for start in range(0, 3000, 500):
            history = [
                dict(
                    id=f"m{i}",
                    kind="observation",
                    available_at=at,
                    data={"metric": "latency", "value": 100 + i},
                )
                for i in range(start, start + 500)
            ]
            if not start:
                history[0] = rule
            response = client.post(
                "/api/v1/" + path,
                headers=headers,
                json=dict(scope=scope, entries=history),
            )
            assert response.status_code == 200, response.text[:500]
        start = perf_counter()
        response = client.post(
            "/api/v1/" + path,
            headers=headers,
            json=dict(scope=scope, entries=calculations),
        )
        timings.append((perf_counter() - start) * 1000)
        assert response.status_code == 200, response.text[:500]
        data = response.json()
        assert data["new"] == 500 and data["duplicates"] == 0
        assert data["results"] == {
            f"score{i}": {"score": 100 * (100 / (100 + i))} for i in range(500)
        }
        print(f"write 500 scores {timings[-1]:.2f} ms", flush=True)
    print(f"median {median(timings):.2f} ms")
    measure(client, headers, "probes/research/query", dict(scope=scope))


def test_probe_overview(env):
    client, post, headers, *_ = env
    count = int(os.getenv("APEX_BENCHMARK_PROBES", "10"))
    for _ in range(count):
        _reviewed_plan(post, "p1", observations=3)
    data = measure(client, headers(), "command-center/probe-overview")
    assert len(data["tasks"]) == count
    assert all(task["review"]["confirmed"] == ["rank"] for task in data["tasks"])


def test_backtest():
    rows = history(1024)
    Random(42).shuffle(rows)
    timings = []
    for _ in range(3):
        start = perf_counter()
        result = scoring.backtest(rows)
        timings.append((perf_counter() - start) * 1000)
        assert result["evaluated_pairs"] == len(rows) - 3
    print(f"backtest {len(rows)} pairs {median(timings):.2f} ms")
