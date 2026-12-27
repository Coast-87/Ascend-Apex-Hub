"""Check indexed candidates against exhaustive matching, including ordered ties."""

from itertools import combinations
from random import Random
from uuid import UUID

import pytest
from sqlalchemy.orm import Session
from test_platform_refactor import platform_hub as platform_hub

from app.platform import kb_curator as kb
from app.publisher.schemas import ReleaseEntry
from app.publisher.service import publish_snapshot


def test_jaccard_join_preserves_all_pairs_and_order(monkeypatch):
    rng = Random(444)
    vocab = [f"term{i}" for i in range(60)]
    tokens = [set(vocab[:25]), set(vocab[:18]), set(vocab[:17])]
    tokens.extend(set(rng.sample(vocab, rng.randrange(35))) for _ in range(100))
    tokens.extend(s | {"other"} for s in tokens[:75])
    entries = [
        ReleaseEntry(
            entry_id=UUID(int=i),
            revision=1,
            grade="L1",
            enforcement="advice"
            if i < 3
            else rng.choice(
                ["advice", "conditional_warn", "hard_ban", "protected_rule"]
            ),
            payload={
                "category": None if i < 3 else rng.choice([None, "op", ["other"]])
            },
        )
        for i in range(len(tokens))
    ]
    expected = []
    for i, j in combinations(range(len(tokens)), 2):
        left, right = entries[i], entries[j]
        if (
            min(len(tokens[i]), len(tokens[j])) < 3
            or left.enforcement in {"hard_ban", "protected_rule"}
            or right.enforcement in {"hard_ban", "protected_rule"}
            or left.payload["category"] != right.payload["category"]
        ):
            continue
        similarity = len(tokens[i] & tokens[j]) / len(tokens[i] | tokens[j])
        if similarity >= 0.72:
            expected.append((i, j, similarity))
    assert expected[0] == (0, 1, 0.72)
    assert list(kb._duplicate_pairs(entries, tokens)) == expected

    def unexpected(*args):
        raise AssertionError("Disjoint prefixes should prune the pair")

    monkeypatch.setattr(kb, "_jaccard", unexpected)
    sparse = [{"shared", "common", f"op{i}"} for i in range(len(entries))]
    assert not list(kb._duplicate_pairs(entries, sparse))


def test_opposing_effects_keep_predicate_lowercase_and_snapshot_order():
    claims = [
        {"predicate": pred, "effect": effect}
        for pred in ("FP16", "", "fp16", "Fp16", None, "fp16 ")
        for effect in ("improvement", "regression", "unknown", None)
    ]
    expected = [
        (i, j)
        for (i, a), (j, b) in combinations(enumerate(claims), 2)
        if {a["effect"], b["effect"]} == {"improvement", "regression"}
        and (a["predicate"] or "").lower() == (b["predicate"] or "").lower()
    ]
    assert list(kb._opposing_pairs(claims)) == expected


@pytest.mark.parametrize("auto_publish", ["0", "1"])
def test_scan_batches_pairs_keeps_review_and_replay(
    platform_hub, monkeypatch, auto_publish
):
    client, engine, [(space, _, headers, _), (_, _, other, _)] = platform_hub
    monkeypatch.setenv("APEX_KB_CURATOR_AUTO_PUBLISH", auto_publish)
    entries = [
        ReleaseEntry(
            entry_id=UUID(int=i + 1),
            revision=1,
            grade="L1",
            enforcement="hard_ban" if i == 33 else "advice",
            payload={
                "category": "optimization",
                "scope": {"operator": "synthetic"},
                "claim": {
                    "predicate": "copy",
                    "effect": "regression" if i == 33 else "improvement",
                    "statement": "repeat synthetic example",
                },
            },
        )
        for i in range(34)
    ]
    with Session(engine) as db, db.begin():
        publish_snapshot(
            db, space, expected_head=0, entries=entries, allow_protected_seed=True
        )
    path = "/api/v1/kb/curation-runs"
    result = client.post(path, headers=headers)
    assert result.status_code == 200, result.text[:500]
    result = result.json()
    assert result["by_kind"] == {"MERGE_DUPLICATES": 528, "SPLIT_CONFLICT_SCOPE": 33}
    assert result["auto_published_count"] == 0
    expected = list(combinations(entries[:-1], 2)) + [
        (a, entries[-1]) for a in entries[:-1]
    ]
    for suggestion, (left, right) in zip(result["items"], expected, strict=True):
        assert suggestion["status"] == "ready_review"
        assert suggestion["target_entry_ids"] == [
            str(left.entry_id),
            str(right.entry_id),
        ]
        assert bool(suggestion["draft_payload"].get("auto_publish_blocked")) == (
            auto_publish == "1"
        )
    assert client.post(path, headers=headers).json()["items"] == []
    assert client.post(path, headers=other).json()["items"] == []
    assert client.get("/api/v1/kb/entries", headers=headers).json()["release_seq"] == 1
