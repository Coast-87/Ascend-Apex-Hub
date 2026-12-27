"""Guard the cost of evidence lookups without relying on wall-clock timings."""

from collections import UserDict
from types import SimpleNamespace

from app.platform.research import index
from app.platform.research.schema import Entry, Lookup

SCOPE = dict(platform="synthetic", competition_id="demo", problem_id="1", op_slug="op")


def entry(key, kind="evidence", **fields):
    return Entry(id=key, kind=kind, available_at="2025-01-01T00:00:00Z", **fields)


def test_missing_parents_are_checked_without_scanning_the_ledger_per_entry():
    class Records(UserDict):
        scans = 0

        def __iter__(self):
            self.scans += 1
            return super().__iter__()

    records = Records({str(i): entry(str(i)) for i in range(100)})
    records["cutoff"] = entry("cutoff", supports=["1", "not-yet-visible"])
    records["derived"] = entry(
        "derived", "calculation", operation="score_point", inputs={"rule": "cutoff"}
    )
    records["isolated"] = entry("isolated", "quarantine")
    records["withdrawn"] = entry(
        "withdrawn", supports=["missing"], acceptance="withdrawn"
    )
    states, conflicts = index.graph(records, {})
    assert states == {
        "cutoff": "review",
        "derived": "review",
        "isolated": "review",
        "withdrawn": "withdrawn",
    }
    assert not conflicts
    assert records.scans < 10


def test_trace_and_multiple_revisions_share_one_index_per_query(monkeypatch):
    records = [
        entry("source"),
        entry("left", depends_on=["source"]),
        entry("right", depends_on=["source"]),
        entry("choice", "decision", depends_on=["left"]),
        entry("counter", "decision", refutes=["left"]),
        entry("other", "decision", depends_on=["right"]),
        entry(
            "r1",
            "revision",
            supersedes="left",
            reason="test",
            data={"action": "review"},
        ),
        entry(
            "r2",
            "revision",
            supersedes="choice",
            reason="test",
            data={"action": "review"},
        ),
    ]
    rows = {
        e.id: SimpleNamespace(record_json=e.model_dump(mode="json"), result_json={})
        for e in records
    }
    builds = 0
    build = index._link_index

    def counted(entries):
        nonlocal builds
        builds += 1
        return build(entries)

    monkeypatch.setattr(index, "_link_index", counted)
    page = index.render(rows, Lookup(scope=SCOPE, offset=2, limit=3))
    assert [x["id"] for x in page["items"]] == ["other", "counter", "choice"]
    assert builds == 0

    page = index.render(rows, Lookup(scope=SCOPE, limit=2))
    assert page["total"] == len(records)
    assert [x["affected"]["decision"] for x in page["items"]] == [
        ["choice"],
        ["choice"],
    ]
    assert builds == 1

    trace = index.render(
        rows, Lookup(scope=SCOPE, view="evidence_trace", entry_id="left")
    )
    assert builds == 2
    items = {x["id"]: x for x in trace["items"]}
    assert list(items) == ["r2", "r1", "counter", "choice", "left", "source"]
    assert items["counter"]["applicability"] == "current"
    assert items["r1"]["affected"]["decision"] == ["choice"]
