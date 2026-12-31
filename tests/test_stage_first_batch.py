"""Exercise the offline H11 import on disposable local databases only."""

import os
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from app.admin import create_private_space, issue_token
from app.auth import SCOPES
from app.models import AgentCredential
from app.publisher.schemas import ReleaseEntry
from app.publisher.service import load_snapshot, publish_snapshot
from scripts import stage_first_batch as restore


def test_rejects_unsafe_targets_before_connecting(monkeypatch):
    monkeypatch.setattr(
        restore, "create_engine", lambda *a, **kw: pytest.fail("connected")
    )
    local = "postgresql+psycopg://admin@127.0.0.1:5432/"
    for target, confirm in [
        (local + "apex", "apex"),
        (local + "h11_stage_a", "h11_stage_b"),
        (local + "h11_stage_a?host=other", "h11_stage_a"),
        (local.replace("127.0.0.1", "other") + "h11_stage_a", "h11_stage_a"),
        ("postgresql+psycopg:///h11_stage_a", "h11_stage_a"),
    ]:
        with pytest.raises(ValueError, match="h11_stage_"):
            restore.stage(target, confirm=confirm)


def _synthetic_control_plane(conn):
    # CI can run without the historic Git tree. To test the full 0039 schema
    # set APEX_TEST_LEGACY_MIGRATIONS to the original versions directory.
    fields = {
        "op_configs": "display_name text, difficulty_weight int, created_at timestamptz DEFAULT now()",
        "op_states": "base_rev int, main_best_score float, updated_at timestamptz DEFAULT now()",
        "op_snapshots": "rev int, archive_sha256 text, patch_text text",
        "judge_submissions": """action text, target_kind text, snapshot_id uuid,
            submission_id text, status text, score float, error_message text,
            queue_status text, created_at timestamptz DEFAULT now()""",
        "probe_facts": """fact_text text, category text DEFAULT 'general', status text,
            confidence text DEFAULT 'high', created_at timestamptz DEFAULT now()""",
    }
    for table in restore.LEGACY_TABLES:
        conn.exec_driver_sql(f"""CREATE TABLE {table} (
            id uuid DEFAULT gen_random_uuid(), space_id uuid REFERENCES spaces ON DELETE CASCADE,
            op_slug text, {fields.get(table, "other text")})""")
    conn.exec_driver_sql("""CREATE FUNCTION council_can_run(uuid,uuid,uuid)
        RETURNS boolean LANGUAGE sql AS 'SELECT false'""")
    conn.exec_driver_sql("GRANT SELECT ON op_snapshots TO apex_hub_api,apex_hub_worker")


@pytest.fixture
def isolated_restore():
    source = os.getenv("APEX_TEST_DB_URL")
    if not source or make_url(source).host not in {"127.0.0.1", "::1"}:
        pytest.skip(
            "Run tests/integration.sh on a disposable local PostgreSQL instance"
        )
    name = "h11_stage_" + uuid4().hex
    target = make_url(source).set(database=name)
    server = create_engine(source, isolation_level="AUTOCOMMIT")
    db = create_engine(target, poolclass=NullPool)
    try:
        with server.connect() as admin:
            admin.exec_driver_sql(f"CREATE DATABASE {name} TEMPLATE template0")
            try:
                with db.begin() as conn:
                    cfg = Config(str(restore.ALEMBIC_INI))
                    cfg.attributes["connection"] = conn
                    legacy = os.getenv("APEX_TEST_LEGACY_MIGRATIONS")
                    if legacy:
                        cfg.set_main_option("version_locations", legacy)
                    command.upgrade(cfg, "0039_mcp_oauth")
                    if not legacy:
                        _synthetic_control_plane(conn)
                yield db
            finally:
                db.dispose()
                admin.exec_driver_sql(f"DROP DATABASE {name}")
    finally:
        server.dispose()


def _seed(db):
    space, team = create_private_space(db, "old-space", "old-team")
    create_private_space(db, "other", "other-team")
    agent_id, _ = issue_token(db, space, team, list(SCOPES))
    entry = ReleaseEntry(
        entry_id=uuid4(),
        revision=1,
        grade="L1",
        payload={
            "claim": {"subject": "demo", "statement": "合成样本"},
            "scope": {"soc": "demo"},
        },
    )
    publish_snapshot(db, space, expected_head=0, entries=[entry])
    params = {"space": space}
    db.execute(
        text("""INSERT INTO op_configs(space_id,op_slug,display_name,difficulty_weight)
        VALUES (:space,'op','旧题',2)"""),
        params,
    )
    db.execute(
        text("""INSERT INTO op_states(space_id,op_slug,base_rev,main_best_score)
        VALUES (:space,'op',7,71.5)"""),
        params,
    )
    params["snapshot"] = db.scalar(
        text("""
        INSERT INTO op_snapshots(space_id,op_slug,rev,archive_sha256,patch_text)
        VALUES (:space,'op',7,repeat('a',64),'synthetic-patch') RETURNING id"""),
        params,
    )
    db.execute(
        text("""INSERT INTO judge_submissions(space_id,op_slug,action,target_kind,
            snapshot_id,submission_id,status,score,error_message)
        VALUES (:space,'op','promote_main','main',:snapshot,'receipt','AC',71.5,'private'),
               (:space,'op','probe','probe',NULL,NULL,NULL,NULL,'queued')"""),
        params,
    )
    db.execute(
        text("""INSERT INTO probe_facts(space_id,op_slug,fact_text,status)
        VALUES (:space,'op','已确认','verified'), (:space,'op','已固定','pinned'),
               (:space,'op','已废弃','deprecated')"""),
        params,
    )
    return space, team, agent_id, entry, params["snapshot"]


def test_stage_keeps_history_and_identity(isolated_restore):
    engine = isolated_restore
    with Session(engine) as db, db.begin():
        space, team, agent_id, entry, snapshot = _seed(db)

    assert restore.stage(engine.url, confirm=engine.url.database) == {
        "operator": 1,
        "submission": 1,
        "probe": 2,
    }
    with Session(engine) as db, db.begin():
        assert db.get(AgentCredential, agent_id).team_id == team
        assert load_snapshot(db, space, release_seq=1) == [entry]
        assert (
            db.scalar(text("SELECT version_num FROM alembic_version"))
            == "0042_workspace_read_only"
        )
        assert db.scalar(text("SELECT to_regclass('public.op_states')")) is None
        assert (
            db.scalar(text("SELECT patch_text FROM h11_archive.op_snapshots"))
            == "synthetic-patch"
        )
        assert (
            db.scalar(text("SELECT count(*) FROM h11_archive.judge_submissions")) == 2
        )
        for table in ("v3_operators", "v3_submissions", "v3_probes"):
            assert db.scalar(text(f"SELECT count(*) FROM {table}")) == 0
        for role in ("apex_hub_api", "apex_hub_worker"):
            assert not db.scalar(
                text("""SELECT has_schema_privilege(:role,'h11_archive','USAGE')
                OR has_table_privilege(:role,'h11_archive.op_snapshots','SELECT')"""),
                {"role": role},
            )
        op = {"op_slug": "op", "display_name": "旧题", "weight": 2}
        assert db.scalar(
            text("SELECT ops FROM v3_workspaces WHERE space_id=:s AND batch_id='b1'"),
            {"s": space},
        ) == [op]
        assert (
            db.scalar(
                text("SELECT ops FROM v3_workspaces WHERE space_id<>:s"), {"s": space}
            )
            == []
        )
        db.execute(text("SET LOCAL ROLE apex_hub_api"))
        assert not db.scalar(text("SELECT count(*) FROM v3_first_batch_history"))
        db.execute(
            text(
                "SELECT set_config('apex.space_id',:s,true),set_config('apex.team_id',:t,true)"
            ),
            {"s": str(space), "t": str(team)},
        )
        rows = db.execute(text("SELECT kind, data FROM v3_first_batch_history")).all()
        assert len(rows) == 4
        assert dict(rows)["operator"] == {
            "display_name": "旧题",
            "weight": 2,
            "base_rev": 7,
            "main_best_score": 71.5,
        }
        assert dict(rows)["submission"] == {
            "submission_id": "receipt",
            "score": 71.5,
            "track": "main",
            "status": "AC",
            "snapshot_id": str(snapshot),
        }
        assert {r.data["conclusion"] for r in rows if r.kind == "probe"} == {
            "已确认",
            "已固定",
        }
    with pytest.raises(ValueError, match="0039"):
        restore.stage(engine.url, confirm=engine.url.database)


def test_normal_upgrade_blocked_and_failure_is_atomic(isolated_restore, monkeypatch):
    engine = isolated_restore
    with engine.begin() as conn:
        cfg = Config(str(restore.ALEMBIC_INI))
        cfg.attributes["connection"] = conn
        with pytest.raises(RuntimeError, match="H11 database detected"):
            command.upgrade(cfg, "head")
        with pytest.raises(ValueError, match="other clients"):
            restore.stage(engine.url, confirm=engine.url.database)

    def fail_after_upgrade(conn):
        assert (
            conn.scalar(text("SELECT version_num FROM alembic_version"))
            == "0042_workspace_read_only"
        )
        raise RuntimeError("projection failed")

    monkeypatch.setattr(restore, "_project", fail_after_upgrade)
    with pytest.raises(RuntimeError, match="projection failed"):
        restore.stage(engine.url, confirm=engine.url.database)
    with engine.connect() as conn:
        assert (
            conn.scalar(text("SELECT version_num FROM alembic_version"))
            == "0039_mcp_oauth"
        )
        assert (
            conn.scalar(text("SELECT to_regclass('public.op_states')")) == "op_states"
        )
        assert conn.scalar(text("SELECT to_regnamespace('h11_archive')")) is None
        assert conn.scalar(text("SELECT to_regclass('public.v3_workspaces')")) is None
