"""The admin command operates on the whole roster, so isolate its database."""

import json
import os
import sys
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, insert, select, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.exc import OperationalError, ProgrammingError
from sqlalchemy.orm import Session
from sqlalchemy.schema import CreateSchema, DropSchema

from app.admin import create_private_space
from app.auth import set_team_context
from app.models import AuditEvent, Base
from app.platform import batches, facts
from app.platform.fact_models import Workspace
from app.platform.ledger_models import Operator, Submission
from app.prepare_second_batch import PreparationError, main, prepare_second_batch


@pytest.fixture
def roster(monkeypatch):
    source = os.getenv("APEX_TEST_DB_URL")
    if not source or make_url(source).host not in {"localhost", "127.0.0.1", "::1"}:
        pytest.skip("Run tests/integration.sh with disposable local PostgreSQL")
    schema = "prepare_b2_" + uuid4().hex
    url = make_url(source).update_query_dict({"options": f"-csearch_path={schema}"})
    monkeypatch.setenv("APEX_DATABASE_URL", url.render_as_string(hide_password=False))
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(CreateSchema(schema))
    try:
        Base.metadata.create_all(engine)
        with Session(engine) as db, db.begin():
            for label in ("one", "two"):
                space, team = create_private_space(db, label, label)
                db.add(
                    Workspace(
                        space_id=space,
                        team_id=team,
                        team_name=label,
                        revision=3,
                        announcement="第一批公告",
                        ops=[{"op_slug": label, "board_id": 1}],
                        notes={label: "已验证"},
                        problem_versions={label: 3},
                        standings={"rank": 5},
                        trend=[{"score": 5}],
                        cookie_expiry={"main": datetime.now(UTC).isoformat()},
                        last_warning=datetime.now(UTC),
                    )
                )
        yield engine
    finally:
        with engine.begin() as conn:
            conn.execute(DropSchema(schema, cascade=True))
        engine.dispose()


def workspaces(db, batch_id):
    return db.scalars(
        select(Workspace).filter_by(batch_id=batch_id).order_by(Workspace.space_id)
    ).all()


def test_dry_run_and_switch_preserve_history_and_empty_new_batch(
    roster, monkeypatch, capsys
):
    def run(*args):
        monkeypatch.setattr(
            sys, "argv", ["prepare_second_batch", "--expected-teams", "2", *args]
        )
        assert main() == 0
        return json.loads(capsys.readouterr().out)

    plan = dict(teams=2, create_b2=2, archive_b1=2)
    assert run() == dict(plan, dry_run=True)
    with Session(roster) as db, db.begin():
        assert not workspaces(db, "b2") and not db.scalar(select(AuditEvent.id))
        before = (
            db.execute(select(Workspace.__table__).order_by(Workspace.space_id))
            .mappings()
            .all()
        )
        assert len(before) == 2 and not any(row.read_only for row in before)
        db.add(
            Operator(
                **facts.scope(before[0]),
                op_slug="one",
                lock_id=uuid4(),
                expires_at=datetime.now(UTC) - timedelta(seconds=1),
            )
        )

    assert run("--apply") == dict(plan, dry_run=False)
    with Session(roster) as db:
        for old, first, second in zip(
            before, workspaces(db, "b1"), workspaces(db, "b2"), strict=True
        ):
            assert {key: getattr(first, key) for key in old} == dict(
                old, read_only=True
            )
            assert facts.scope(first) == facts.scope(second)
            assert second.cookie_expiry == first.cookie_expiry
            assert second.last_warning == first.last_warning
            assert not second.team_name and not second.announcement
            assert (
                not second.ops
                and not second.notes
                and not second.standings
                and not second.trend
            )
            assert not second.read_only and not second.problem_versions
            assert (second.name, second.mode, second.total_points) == (
                "第二批",
                "public",
                50,
            )
            assert second.revision == 1 and len(second.rounds) == 1
            assert second.rounds[0]["evaluation_round_id"] == 1
            assert second.rounds[0]["public_points"] == 10
        assert not db.scalar(select(Operator.id).filter_by(batch_id="b2"))
        logs = db.scalars(select(AuditEvent)).all()
        assert len(logs) == 2
        assert all(
            log.actor_id is None
            and log.details == dict(archive_b1=True, create_b2=True)
            for log in logs
        )


def second_for(first):
    return Workspace(
        **facts.scope(first),
        batch_id="b2",
        name="第二批",
        mode="public",
        total_points=50,
        rounds=[batches._round(1, "初始阶段", 10)],
    )


def test_existing_batch_and_replay_preserve_live_state(roster):
    with Session(roster) as db, db.begin():
        first = workspaces(db, "b1")[0]
        second = second_for(first)
        second.revision = 3
        second.rounds.append(batches._round(2, "放点", 20))
        second.problem_versions = {"current": 2}
        db.add(second)
        assert prepare_second_batch(db, apply=True)["create_b2"] == 1
        assert second.cookie_expiry == first.cookie_expiry
        second.cookie_expiry = {"probe": datetime.now(UTC).isoformat()}
        second.last_warning = None
        db.add(
            Operator(
                **facts.scope(first),
                batch_id="b2",
                op_slug="current",
                lock_id=uuid4(),
                expires_at=datetime.now(UTC) + timedelta(minutes=1),
            )
        )
    with Session(roster) as db, db.begin():
        assert prepare_second_batch(db, apply=True) == dict(
            dry_run=False, teams=2, create_b2=0, archive_b1=0
        )
        second = workspaces(db, "b2")[0]
        assert "probe" in second.cookie_expiry and second.last_warning is None
        assert second.revision == 3 and second.rounds[-1]["public_points"] == 20
        assert second.problem_versions == {"current": 2}
        assert len(db.scalars(select(AuditEvent)).all()) == 2


@pytest.mark.parametrize(
    "case,reason",
    [
        ("count", "空间数量"),
        ("missing", "缺少第一批"),
        ("config", "配置冲突"),
        ("cookie", "共享告警"),
        ("warning", "共享告警"),
        ("pending", "未结算"),
        ("unscored", "缺分回执"),
        ("lock", "有效写锁"),
    ],
)
def test_one_blocker_prevents_every_change(roster, case, reason):
    with Session(roster) as db, db.begin():
        first = workspaces(db, "b1")[-1]
        if case == "missing":
            db.delete(first)
        if case in {"config", "cookie", "warning"}:
            second = second_for(first)
            if case == "config":
                second.rounds[0]["public_points"] = 15
            if case == "cookie":
                second.cookie_expiry = {"probe": datetime.now(UTC).isoformat()}
            if case == "warning":
                second.last_warning = first.last_warning - timedelta(days=1)
            db.add(second)
        if case in {"pending", "unscored"}:
            db.add(
                Submission(
                    **facts.scope(first),
                    op_slug="demo",
                    request_id=uuid4(),
                    track="probe",
                    kind="first",
                    actor_id=uuid4(),
                    actor="tester",
                    status="final" if case == "unscored" else "pending",
                    result="UNSCORED" if case == "unscored" else None,
                    rev=1,
                    git_parent="a" * 40,
                    sha256="a" * 64,
                    files={},
                    tests={},
                )
            )
        if case == "lock":
            db.add(
                Operator(
                    **facts.scope(first),
                    op_slug="demo",
                    lock_id=uuid4(),
                    expires_at=datetime.now(UTC) + timedelta(minutes=5),
                )
            )
        db.flush()
        before = db.execute(select(Workspace.__table__).order_by(Workspace.id)).all()
        for apply in (False, True):
            with pytest.raises(PreparationError, match=reason):
                prepare_second_batch(
                    db, apply=apply, expected_teams=3 if case == "count" else 2
                )
            assert (
                db.execute(select(Workspace.__table__).order_by(Workspace.id)).all()
                == before
            )
            assert not db.scalar(select(AuditEvent.id))


def test_preparation_waits_for_active_batch_transactions(roster):
    with Session(roster) as reader, reader.begin():
        first = workspaces(reader, "b1")[0]
        batches._lock(reader, first, "b1")
        with Session(roster) as writer, pytest.raises(OperationalError) as error:
            writer.execute(text("SET LOCAL lock_timeout='100ms'"))
            prepare_second_batch(writer, apply=True)
        assert error.value.orig.sqlstate == "55P03"


def test_runtime_roles_can_only_read_an_archived_workspace(platform_hub):
    # Exercise the actual Alembic policies on the migrated integration DB.
    _, admin, ((space, team, *_), _) = platform_hub
    with Session(admin) as db:
        first = Workspace(space_id=space, team_id=team, read_only=True)
        second = second_for(first)
        db.add_all([first, second])
        db.flush()
        set_team_context(db, first)
        db.execute(text("SET LOCAL ROLE apex_hub_api"))
        table = Workspace.__table__
        history = select(table.c.read_only).where(table.c.id == first.id)
        archived = update(table).where(table.c.id == first.id)
        live = update(table).where(table.c.id == second.id)
        assert db.scalar(history) is True
        assert db.execute(archived.values(announcement="blocked")).rowcount == 0
        assert db.execute(archived.values(read_only=False)).rowcount == 0
        assert db.execute(live.values(announcement="ok")).rowcount == 1
        create = insert(table).values(**facts.scope(first), batch_id="b3")
        for statement in (live.values(read_only=True), create.values(read_only=True)):
            with pytest.raises(ProgrammingError) as error, db.begin_nested():
                db.execute(statement)
            assert error.value.orig.sqlstate == "42501"
        assert db.scalar(create.returning(table.c.read_only)) is False

        db.execute(text("SET LOCAL ROLE apex_hub_worker"))
        assert db.scalar(history) is True
        assert db.execute(archived.values(last_warning=datetime.now(UTC))).rowcount == 0
        assert db.execute(live.values(last_warning=datetime.now(UTC))).rowcount == 1
