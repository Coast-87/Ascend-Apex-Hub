"""Exercise the 3.0 -> 3.1 migration on a populated, disposable PostgreSQL DB."""

import io
import json
import os
import zipfile
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import MetaData, create_engine, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.admin import create_private_space
from app.auth import SCOPES, Principal, set_team_context
from app.models import UserMembership
from app.platform import batches, facts, ledger
from app.platform.models import User

OP = "synthetic-05"


@pytest.fixture
def isolated_upgrade_db():
    source = os.getenv("APEX_TEST_DB_URL")
    if not source or make_url(source).host not in {"localhost", "127.0.0.1", "::1"}:
        pytest.skip(
            "Run tests/integration.sh on a disposable local PostgreSQL instance"
        )
    name = "test_batch_upgrade_" + uuid4().hex
    target = make_url(source).set(database=name)
    server = create_engine(source, isolation_level="AUTOCOMMIT")
    db = create_engine(target)
    try:
        with server.connect() as conn:
            conn.exec_driver_sql(f"CREATE DATABASE {name} TEMPLATE template0")
            try:
                yield db
            finally:
                db.dispose()
                conn.exec_driver_sql(f"DROP DATABASE {name}")
    finally:
        server.dispose()


def seed_v30(db, old):
    # Use the original column set, never a model that depends on the new schema.
    space, team = create_private_space(db, "migration", "team")
    user = User(username="tester", display_name="Tester", password_hash="synthetic")
    db.add(user)
    db.flush()
    scope = dict(space_id=space, team_id=team)
    db.add(UserMembership(**scope, user_id=user.id, role="maintainer"))
    db.flush()
    actor = Principal(uuid4(), space, team, SCOPES, user_id=user.id)
    expiry = datetime.now(UTC) + timedelta(minutes=20)

    def add(table, **fields):
        model = old.tables["v3_" + table]
        return db.scalar(model.insert().values(**scope, **fields).returning(model.c.id))

    add(
        "workspaces",
        announcement="第一批",
        ops=[{"op_slug": OP, "display_name": "示例", "weight": 3}],
        notes={OP: "已核验"},
        standings={"score": 23.4},
        cookie_expiry={"main": expiry.isoformat()},
    )
    add(
        "devices",
        name="card",
        occupant="Tester",
        reporter_id=actor.agent_id,
        seen_at=datetime.now(UTC),
    )
    add("ledger_policies", daily_main=88, daily_probe=6, recovery_reserve=8)
    add(
        "knowledge_candidates",
        author="Tester",
        data={
            "op_slug": OP,
            "title": "待审经验",
            "content": "建议复核",
            "conditions": "A",
            "counterexample": "B",
            "evidence": "C",
            "category": "operator",
        },
    )
    add(
        "probes",
        op_slug=OP,
        key="1" * 64,
        hypothesis="检验带宽",
        author="Tester",
        owner_id=user.id,
        expires_at=expiry,
        result={
            "delta_est_hid": 2,
            "delta_wall": 3,
            "buckets": {"small": 2},
            "vis_times": [2],
            "conclusion": "已测",
        },
    )
    add("submission_references", op_slug=OP, profile={"problem_id": "original-05"})
    add("source_grants", op_slug=OP, user_id=user.id)
    entries = []
    parent = None
    for rev in (1, 2, 3):
        files = {"src/kernel.cpp": f"// version {rev}\r\n"}
        digest = ledger._digest(files)
        sid = f"first-{rev}"
        entries.append(
            add(
                "submissions",
                request_id=uuid4(),
                submission_id=sid,
                op_slug=OP,
                track="main",
                kind="first" if rev == 1 else "retest",
                actor="Tester",
                actor_id=actor.agent_id,
                rev=rev,
                parent_rev=rev - 1,
                git_parent="a" * 40,
                golden_sha256=parent,
                sha256=digest,
                files=files,
                tests={"sets": 4},
                receipt={"submissionId": sid},
                status="final",
                result="AC",
                score=50 + rev,
                finalized_at=datetime.now(UTC),
            )
        )
        parent = digest
    add(
        "operators",
        op_slug=OP,
        latest_id=entries[2],
        golden_id=entries[1],
        previous_golden_id=entries[0],
        lock_id=uuid4(),
        holder_id=actor.agent_id,
        holder_name="Tester",
        expires_at=expiry,
    )
    add(
        "ledger_audits",
        op_slug=OP,
        action="source_read",
        actor="Tester",
        actor_id=actor.agent_id,
        entry_id=entries[2],
        submission_id="first-3",
        detail="原始记录",
    )
    return actor, entries[2]


def snapshot(db, old):
    # Selecting the reflected 0040 columns checks every original value, including
    # timestamps, IDs, source, receipt, owner, grants and the entire test summary.
    return {
        name: db.execute(select(table).order_by(table.c.id)).all()
        for name, table in old.tables.items()
        if name.startswith("v3_")
    }


def test_upgrade_preserves_first_batch_and_enforces_pointer_lineage(
    isolated_upgrade_db,
):
    engine = isolated_upgrade_db

    def upgrade(revision):
        with engine.begin() as connection:
            config = Config("alembic.ini")
            config.attributes["connection"] = connection
            command.upgrade(config, revision)

    upgrade("0040_team_ledger")
    old = MetaData()
    old.reflect(engine, only=lambda name, _: name.startswith("v3_"))
    with Session(engine) as db, db.begin():
        actor, latest = seed_v30(db, old)
        before = snapshot(db, old)
        assert len(before) == 10 and all(before.values())

    upgrade("0041_competition_batches")
    with Session(engine) as db, db.begin():
        assert snapshot(db, old) == before
        db.execute(text("SET LOCAL ROLE apex_hub_api"))
        set_team_context(db, actor)
        first = batches.select_batch(db, actor)
        assert first.batch_id == "b1" and first.evaluation_round_id == 1
        view = ledger.overview(db, first, OP)
        assert view["lock"]["mine"]
        assert [view[k]["rev"] for k in ("latest", "golden", "previous_golden")] == [
            3,
            2,
            1,
        ]
        assert ledger.list_grants(db, first)[0]["user_id"] == str(actor.user_id)
        assert facts.probes(db, first)["items"][0]["conclusion"] == "已测"
        assert (
            facts.knowledge(db, first, status="pending")["items"][0]["batch_id"] == "b1"
        )
        assert ledger.recent_audits(db, first)[0]["detail"] == "原始记录"
        assert ledger.quota(db, first)["main"]["limit"] == 88
        with zipfile.ZipFile(
            io.BytesIO(ledger.export_evidence(db, first, "first-3"))
        ) as evidence:
            assert evidence.read("source/src/kernel.cpp") == b"// version 3\r\n"
            assert (
                json.loads(evidence.read("manifest.json"))["parent"]["submission_id"]
                == "first-2"
            )

        batches.create(
            db,
            actor,
            batches.Create(
                batch_id="b2",
                name="第二批",
                mode="public",
                public_points=10,
                total_points=50,
            ),
        )
        second = batches.select_batch(db, actor, "b2")
        assert not ledger.list_grants(db, second)
        assert not facts.probes(db, second)["items"]
        assert not facts.knowledge(db, second, status="pending")["items"]
        claim = ledger.claim(db, second, OP, 0, None)
        assert claim["latest"] is None and claim["lock"]["id"] != view["lock"]["id"]
        pending = ledger.reserve(
            db,
            second,
            op_slug=OP,
            track="main",
            kind="first",
            lock_id=claim["lock"]["id"],
            expected_parent_rev=0,
            request_id=uuid4(),
            files={"src/kernel.cpp": "// second"},
            git_parent="b" * 40,
            tests={"sets": 4},
        )
        assert pending["rev"] == 1 and pending["batch_id"] == "b2"
        assert ledger.quota(db, first) == ledger.quota(db, second)
        for pointer in ("latest_id", "golden_id", "previous_golden_id", "pending_id"):
            with pytest.raises(IntegrityError) as error, db.begin_nested():
                db.execute(
                    text(
                        f"UPDATE v3_operators SET {pointer}=:old WHERE batch_id='b2' AND op_slug=:op"
                    ),
                    {"old": latest, "op": OP},
                )
            assert error.value.orig.sqlstate == "23503"
            assert error.value.orig.diag.constraint_name == f"fk_v31_{pointer}"
        assert ledger.overview(db, first, OP)["latest"] == view["latest"]
        assert ledger.overview(db, second, OP)["pending"] == pending
