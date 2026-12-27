"""Probe overview must share work only within a single authorized request."""

from uuid import UUID

from sqlalchemy import event
from test_probe_joint import decision
from test_probe_protocol import URL, cmd, permit, plan
from test_probe_protocol import env as env

from app.main import app

OVERVIEW = "/api/v1/command-center/probe-overview"


def _reviewed_plan(post, problem, observations=1):
    doc = plan("historical_import")
    doc["brief"]["scope"]["problem_id"] = problem
    post(doc)
    _confirm_rank(post, doc, observations)
    return doc


def _confirm_rank(post, doc, observations=1):
    refs = [f"obs{i}" for i in range(observations)]
    for ref in refs:
        post(
            cmd(
                doc,
                "observation",
                observation_id=ref,
                question_ids=["rank"],
                source=f"archive-{ref}",
                measured_at="2023-01-01T00:00:00Z",
                value=3,
                unit="axes",
                window="warm",
                version="A",
                hit="yes",
            )
        )
    post(
        cmd(
            doc,
            "claim_record",
            question_id="rank",
            claim_id="rank",
            claim_revision=1,
            conditions="small",
            value="3",
            observation_ids=refs,
        )
    )
    post(decision(doc, "rank"))


def test_overview_batches_claims_and_rechecks_withdrawals(env):
    client, post, headers, *_ = env
    docs = [_reviewed_plan(post, problem) for problem in ("p1", "p1", "p2", "p1")]
    queries = []

    def capture(conn, cursor, statement, *args):
        queries.append(" ".join(statement.lower().split()))

    engine = app.state.database_engine
    event.listen(engine, "before_cursor_execute", capture)
    try:
        tasks = client.get(OVERVIEW, headers=headers()).json()["tasks"]
    finally:
        event.remove(engine, "before_cursor_execute", capture)

    assert len(tasks) == len(docs)
    assert sum("from research_entries" in s for s in queries) == 2
    assert sum("from probe_events" in s for s in queries) <= 5
    assert sum("from probe_attempts" in s for s in queries) == 1
    for task in tasks:
        history = client.get(URL + "/" + task["task_id"], headers=headers()).json()
        assert task["review"] == history["review"]
        assert task["review"]["confirmed"] == ["rank"]
        assert task["claims"][0]["acceptance"] == "accepted"

    doc = docs[0]
    post(decision(doc, "rank", acceptance="withdrawn", reason="source invalidated"))
    for task in client.get(OVERVIEW, headers=headers()).json()["tasks"]:
        withdrawn = UUID(task["task_id"]) == UUID(doc["task_id"])
        assert task["review"]["confirmed"] == ([] if withdrawn else ["rank"])
        assert task["claims"][0]["acceptance"] == (
            "pending" if withdrawn else "accepted"
        )


def test_overview_respects_current_permit_and_plan_revision(env):
    client, post, headers, _, _, actor, _ = env
    doc = _reviewed_plan(post, "p1")
    other = plan("review_only")
    post(other)

    def overview(i):
        return client.get(OVERVIEW, headers=headers(i)).json()["tasks"]

    assert not overview(1)
    post(permit(doc, actor))
    (task,) = overview(1)
    assert UUID(task["task_id"]) == UUID(doc["task_id"])
    assert task["review"]["confirmed"] == ["rank"]
    assert not overview(2)

    post(cmd(doc, "stop", reason="revoked"))
    assert not overview(1)
    doc["revision"] = 2
    doc["plan"].update(revision=2, parent_revision=1)
    post(doc)
    assert not overview(1)
    latest = next(t for t in overview(0) if UUID(t["task_id"]) == UUID(doc["task_id"]))
    assert latest["revision"] == 2 and not latest["stop_requested"]
    assert not latest["claims"] and not latest["permits"]
    assert latest["review"]["status"] == "pending"


def test_overview_checks_successors_across_plan_revisions(env):
    client, post, headers, *_ = env
    first = plan("historical_import")
    post(first)
    current = dict(
        first, revision=2, plan=dict(first["plan"], revision=2, parent_revision=1)
    )
    post(current)
    _confirm_rank(post, current)
    # A later correction filed against the original plan supersedes the same
    # claim on the current plan, but its document belongs only to history.
    post(
        cmd(
            first,
            "claim_record",
            claim_id="rank",
            claim_revision=2,
            question_id="rank",
            observation_ids=[],
            conditions="small",
            unknown="needs review",
        )
    )
    (task,) = client.get(OVERVIEW, headers=headers()).json()["tasks"]
    history = client.get(URL + "/" + task["task_id"], headers=headers()).json()
    assert task["review"] == history["review"]
    assert not task["review"]["confirmed"]
    assert task["revision"] == 2
    (claim,) = task["claims"]
    assert claim["claim_revision"] == 1 and claim["acceptance"] == "pending"
