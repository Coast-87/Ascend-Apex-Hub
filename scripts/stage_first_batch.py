"""Upgrade an offline, isolated H11 restore. Never use the application's DSN."""

import argparse
import os
import re
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL, Connection, make_url

ALEMBIC_INI = Path(__file__).resolve().parents[1] / "alembic.ini"
LEGACY_TABLES = """
op_configs op_snapshots op_states op_buckets bucket_leases npu_nodes
experiment_runs eval_jobs judge_submitters judge_submissions activity_events
command_center_reports command_center_tasks command_center_task_events
command_center_agent_presence command_center_threads command_center_messages
skill_releases rule_effectiveness llm_providers commander_profiles prompt_templates
supervisor_tickets commander_directives probe_records probe_facts kb_curation_items
council_notebooks council_threads council_rounds research_entries probe_events
probe_attempts
""".split()


def _archive(conn: Connection, confirm: str) -> None:
    conn.exec_driver_sql("SET LOCAL search_path TO public")
    conn.exec_driver_sql("SET LOCAL lock_timeout TO '5s'")
    if conn.scalar(text("SELECT current_database()")) != confirm:
        raise ValueError("Connected database differs from the confirmed restore.")
    conn.exec_driver_sql(
        "LOCK TABLE public.alembic_version IN ACCESS EXCLUSIVE MODE NOWAIT"
    )
    if conn.scalar(
        text("""
        SELECT EXISTS (SELECT FROM pg_stat_activity WHERE datname=current_database()
            AND pid<>pg_backend_pid() AND backend_type='client backend')
    """)
    ):
        raise ValueError("The staging database must have no other clients.")
    if conn.scalars(text("SELECT version_num FROM public.alembic_version")).all() != [
        "0039_mcp_oauth"
    ]:
        raise ValueError("Only an H11 restore at 0039_mcp_oauth is accepted.")

    # No IF EXISTS. Incomplete restores and pre-existing archives must fail closed.
    conn.exec_driver_sql("CREATE SCHEMA h11_archive")
    for table in LEGACY_TABLES:
        conn.exec_driver_sql(f"ALTER TABLE public.{table} SET SCHEMA h11_archive")
    conn.exec_driver_sql(
        "ALTER FUNCTION public.council_can_run(uuid,uuid,uuid) SET SCHEMA h11_archive"
    )
    for target in (
        "SCHEMA h11_archive",
        "ALL TABLES IN SCHEMA h11_archive",
        "ALL FUNCTIONS IN SCHEMA h11_archive",
    ):
        conn.exec_driver_sql(
            f"REVOKE ALL ON {target} FROM PUBLIC, apex_hub_api, apex_hub_worker"
        )

    # A future edit to a live account must never cascade into the frozen archive.
    conn.execute(
        text("""
        DO $$ DECLARE fk record;
        BEGIN
          FOR fk IN SELECT conrelid::regclass AS rel, conname FROM pg_constraint
            WHERE contype='f' AND connamespace='h11_archive'::regnamespace
              AND confrelid IN (SELECT oid FROM pg_class WHERE relnamespace='public'::regnamespace)
          LOOP
            EXECUTE format('ALTER TABLE %s DROP CONSTRAINT %I', fk.rel, fk.conname);
          END LOOP;
        END $$;
    """)
    )


def _project(conn: Connection) -> dict[str, int]:
    # One team per private space. A missing owner must abort the transaction
    # through the NOT NULL team_id, never silently lose or reassign a record.
    conn.exec_driver_sql("""
        INSERT INTO v3_first_batch_history
            (space_id, team_id, op_slug, kind, legacy_id, data, created_at)
        SELECT space_id, team_id, op_slug, 'operator', coalesce(c.id, s.id),
               jsonb_build_object('display_name', coalesce(c.display_name, op_slug),
                   'weight', c.difficulty_weight, 'main_best_score', s.main_best_score,
                   'base_rev', s.base_rev), coalesce(c.created_at, s.updated_at)
        FROM h11_archive.op_configs c FULL JOIN h11_archive.op_states s USING(space_id, op_slug)
        LEFT JOIN memberships USING(space_id)
        UNION ALL
        SELECT space_id, team_id, op_slug, 'submission', j.id,
               jsonb_build_object('submission_id', j.submission_id, 'track', j.target_kind,
                   'status', coalesce(j.status, j.queue_status), 'score', j.score,
                   'snapshot_id', j.snapshot_id), j.created_at
        FROM h11_archive.judge_submissions j LEFT JOIN memberships USING(space_id)
        WHERE btrim(j.submission_id) <> ''
        UNION ALL
        SELECT space_id, team_id, op_slug, 'probe', f.id,
               jsonb_build_object('conclusion', f.fact_text, 'category', f.category,
                   'confidence', f.confidence), f.created_at
        FROM h11_archive.probe_facts f LEFT JOIN memberships USING(space_id)
        WHERE f.status IN ('verified', 'pinned')
    """)
    conn.exec_driver_sql("""
        UPDATE v3_workspaces w SET ops = c.ops FROM (
            SELECT space_id, jsonb_agg(jsonb_build_object('op_slug', op_slug,
                'display_name', display_name, 'weight', difficulty_weight)
                ORDER BY op_slug) AS ops
            FROM h11_archive.op_configs GROUP BY space_id
        ) c WHERE w.space_id = c.space_id AND w.batch_id = 'b1'
    """)
    return dict(
        conn.exec_driver_sql(
            "SELECT kind, count(*) FROM v3_first_batch_history GROUP BY kind"
        ).all()
    )


def stage(target: str | URL, *, confirm: str) -> dict[str, int]:
    url = make_url(target)
    if (
        url.drivername != "postgresql+psycopg"
        or url.host not in {"127.0.0.1", "::1"}
        or not url.port
        or not url.username
        or url.query
        or url.database != confirm
        or not re.fullmatch(r"h11_stage_[a-z0-9_]{1,53}", confirm)
    ):
        raise ValueError(
            "Explicitly confirm a local h11_stage_* restore with port and user."
        )
    engine = create_engine(
        url,
        hide_parameters=True,
        connect_args={"hostaddr": url.host, "connect_timeout": 3},
    )
    try:
        with engine.begin() as conn:
            _archive(conn, confirm)
            cfg = Config(str(ALEMBIC_INI))
            cfg.attributes["connection"] = conn
            command.upgrade(cfg, "0042_workspace_read_only")
            return _project(conn)
    finally:
        engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--confirm", required=True, metavar="h11_stage_NAME")
    args = parser.parse_args()
    if not os.getenv("APEX_STAGE_DB_URL"):
        parser.error("Set APEX_STAGE_DB_URL for the isolated restore.")
    print(stage(os.environ["APEX_STAGE_DB_URL"], confirm=args.confirm))
