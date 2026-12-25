"""SQLAlchemy 2.0 ORM models for Ascend Apex Platform tables (migrations 0018~0025)."""

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models import Base, created_timestamp, uuid_primary_key


def _updated_timestamp():
    return mapped_column(DateTime(timezone=True), server_default=text("now()"))


class User(Base):
    """Mirror of the 0012 `users` table so foreign keys to `users.id` resolve cleanly."""

    __tablename__ = "users"

    id: Mapped[UUID] = uuid_primary_key()
    username: Mapped[str] = mapped_column(String(80), unique=True)
    display_name: Mapped[str] = mapped_column(String(80))
    password_hash: Mapped[str] = mapped_column(String(256))
    is_global_admin: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    disabled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = created_timestamp()


class TeamInvite(Base):
    __tablename__ = "team_invites"
    __table_args__ = (
        CheckConstraint(
            "role IN ('reader','contributor','maintainer')",
            name="ck_team_invites_role",
        ),
        CheckConstraint("max_uses > 0", name="ck_team_invites_max_uses"),
        CheckConstraint("used_count >= 0", name="ck_team_invites_used_count"),
        Index("ix_team_invites_space", "space_id", "created_at"),
    )

    id: Mapped[UUID] = uuid_primary_key()
    space_id: Mapped[UUID] = mapped_column(ForeignKey("spaces.id", ondelete="CASCADE"))
    team_id: Mapped[UUID] = mapped_column(ForeignKey("teams.id", ondelete="CASCADE"))
    code_hash: Mapped[str] = mapped_column(String(64), unique=True)
    role: Mapped[str] = mapped_column(String(24), server_default=text("'contributor'"))
    max_uses: Mapped[int] = mapped_column(Integer, server_default=text("10"))
    used_count: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_by: Mapped[UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = created_timestamp()


class OpConfig(Base):
    __tablename__ = "op_configs"
    __table_args__ = (
        UniqueConstraint("space_id", "op_slug", name="uq_op_configs_space_op"),
    )

    id: Mapped[UUID] = uuid_primary_key()
    space_id: Mapped[UUID] = mapped_column(ForeignKey("spaces.id", ondelete="CASCADE"))
    op_slug: Mapped[str] = mapped_column(String(80))
    problem_id: Mapped[str | None] = mapped_column(String(64))
    display_name: Mapped[str] = mapped_column(String(120))
    difficulty_weight: Mapped[int] = mapped_column(Integer, server_default=text("1"))
    cann_version: Mapped[str] = mapped_column(
        String(32), server_default=text("'9.1.0'")
    )
    bench_profile_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb")
    )
    auto_promote_main: Mapped[bool] = mapped_column(
        Boolean, server_default=text("true")
    )
    min_gain: Mapped[float] = mapped_column(Float, server_default=text("0.8"))
    large_shape_threshold_ratio: Mapped[float] = mapped_column(
        Float, server_default=text("0.95")
    )
    daily_reserve_count: Mapped[int] = mapped_column(Integer, server_default=text("3"))
    rollback_locked: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    probe_shell_snapshot_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("op_snapshots.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = created_timestamp()
    updated_at: Mapped[datetime] = _updated_timestamp()


class OpSnapshot(Base):
    __tablename__ = "op_snapshots"
    __table_args__ = (
        CheckConstraint("rev >= 0", name="ck_op_snapshots_rev"),
        CheckConstraint(
            "track IN ('main','probe_shell')", name="ck_op_snapshots_track"
        ),
        UniqueConstraint(
            "space_id", "op_slug", "rev", name="uq_op_snapshots_space_op_rev"
        ),
        Index(
            "ix_op_snapshots_space_op_track_rev", "space_id", "op_slug", "track", "rev"
        ),
    )

    id: Mapped[UUID] = uuid_primary_key()
    space_id: Mapped[UUID] = mapped_column(ForeignKey("spaces.id", ondelete="CASCADE"))
    op_slug: Mapped[str] = mapped_column(String(80))
    rev: Mapped[int] = mapped_column(Integer)
    parent_rev: Mapped[int | None] = mapped_column(Integer)
    patch_text: Mapped[str] = mapped_column(Text, server_default=text("''"))
    archive_path: Mapped[str] = mapped_column(String(512), server_default=text("''"))
    archive_sha256: Mapped[str] = mapped_column(String(64))
    author_user_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )
    is_golden: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    track: Mapped[str] = mapped_column(String(16), server_default=text("'main'"))
    materialized_sha256: Mapped[str | None] = mapped_column(String(64))
    summary: Mapped[str] = mapped_column(String(500), server_default=text("''"))
    created_at: Mapped[datetime] = created_timestamp()


class OpState(Base):
    __tablename__ = "op_states"
    __table_args__ = (
        CheckConstraint(
            "bench_mode IN ('NORMAL','CALIBRATE_BENCH','HALT_FOR_HUMAN')",
            name="ck_op_states_bench_mode",
        ),
        UniqueConstraint("space_id", "op_slug", name="uq_op_states_space_op"),
    )

    id: Mapped[UUID] = uuid_primary_key()
    space_id: Mapped[UUID] = mapped_column(ForeignKey("spaces.id", ondelete="CASCADE"))
    op_slug: Mapped[str] = mapped_column(String(80))
    base_rev: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    best_snapshot_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("op_snapshots.id", ondelete="SET NULL")
    )
    main_best_score: Mapped[float] = mapped_column(Float, server_default=text("0.0"))
    main_best_hv: Mapped[float] = mapped_column(Float, server_default=text("0.0"))
    vis_mean: Mapped[float | None] = mapped_column(Float)
    est_hid: Mapped[float | None] = mapped_column(Float)
    online_rank: Mapped[int | None] = mapped_column(Integer)
    leader_score: Mapped[float | None] = mapped_column(Float)
    leader_score_clean: Mapped[float | None] = mapped_column(Float)
    target_cutoff: Mapped[float | None] = mapped_column(Float)
    estimated_roi: Mapped[float] = mapped_column(Float, server_default=text("0.0"))
    route_track: Mapped[str] = mapped_column(
        String(32), server_default=text("'BASIC_ARCH'")
    )
    corr_rho: Mapped[float | None] = mapped_column(Float)
    corr_tau: Mapped[float | None] = mapped_column(Float)
    bench_mode: Mapped[str] = mapped_column(String(32), server_default=text("'NORMAL'"))
    no_gain_streak: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    counterexample_streak: Mapped[int] = mapped_column(
        Integer, server_default=text("0")
    )
    last_new_signal_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    calibration_task_json: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB(none_as_null=True)
    )
    halt_report_json: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB(none_as_null=True)
    )
    last_board_sync_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    archetype: Mapped[str] = mapped_column(
        String(40), server_default=text("'MEMORY_BOUND'")
    )
    dossier_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb")
    )
    updated_at: Mapped[datetime] = _updated_timestamp()


class OpBucket(Base):
    __tablename__ = "op_buckets"
    __table_args__ = (
        CheckConstraint(
            "size_band IN ('TINY','MED','LARGE')",
            name="ck_op_buckets_size_band",
        ),
        CheckConstraint(
            "status IN ('OPEN','FLOOR_LOCKED','SUFFICIENT','SATURATED')",
            name="ck_op_buckets_status",
        ),
        CheckConstraint(
            "current_level IN ('L1','L2','L3','L4')",
            name="ck_op_buckets_current_level",
        ),
        UniqueConstraint(
            "space_id",
            "op_slug",
            "bucket_key",
            name="uq_op_buckets_space_op_key",
        ),
    )

    id: Mapped[UUID] = uuid_primary_key()
    space_id: Mapped[UUID] = mapped_column(ForeignKey("spaces.id", ondelete="CASCADE"))
    op_slug: Mapped[str] = mapped_column(String(80))
    bucket_key: Mapped[str] = mapped_column(String(80))
    size_band: Mapped[str] = mapped_column(String(16), server_default=text("'TINY'"))
    label: Mapped[str] = mapped_column(String(160))
    status: Mapped[str] = mapped_column(String(24), server_default=text("'OPEN'"))
    current_level: Mapped[str] = mapped_column(String(8), server_default=text("'L1'"))
    fail_streak: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    tried_strategies_json: Mapped[list[Any]] = mapped_column(
        JSONB, server_default=text("'[]'::jsonb")
    )
    last_w_bi_ratio: Mapped[float | None] = mapped_column(Float)
    floor_us: Mapped[float | None] = mapped_column(Float)
    pmu_summary_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb")
    )
    priority_weight: Mapped[float] = mapped_column(Float, server_default=text("1.0"))
    updated_at: Mapped[datetime] = _updated_timestamp()


class BucketLease(Base):
    __tablename__ = "bucket_leases"
    __table_args__ = (Index("ix_bucket_leases_expires", "space_id", "expires_at"),)

    bucket_id: Mapped[UUID] = mapped_column(
        ForeignKey("op_buckets.id", ondelete="CASCADE"), primary_key=True
    )
    space_id: Mapped[UUID] = mapped_column(ForeignKey("spaces.id", ondelete="CASCADE"))
    op_slug: Mapped[str] = mapped_column(String(80))
    holder_user_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )
    holder_name: Mapped[str] = mapped_column(String(80), server_default=text("''"))
    holder_agent_id: Mapped[str] = mapped_column(String(120))
    base_rev: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    progress_note: Mapped[str] = mapped_column(String(500), server_default=text("''"))
    leased_at: Mapped[datetime] = created_timestamp()
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class NpuNode(Base):
    __tablename__ = "npu_nodes"
    __table_args__ = (
        CheckConstraint(
            "mode IN ('local','ssh','auto','runner')",
            name="ck_npu_nodes_mode",
        ),
        CheckConstraint(
            "visibility IN ('team_shared','personal_only')",
            name="ck_npu_nodes_visibility",
        ),
        CheckConstraint(
            "status IN ('online','busy','offline')",
            name="ck_npu_nodes_status",
        ),
        UniqueConstraint("space_id", "name", name="uq_npu_nodes_space_name"),
    )

    id: Mapped[UUID] = uuid_primary_key()
    space_id: Mapped[UUID] = mapped_column(ForeignKey("spaces.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(String(80))
    mode: Mapped[str] = mapped_column(String(16), server_default=text("'local'"))
    device_id: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    soc_info_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb")
    )
    owner_user_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )
    visibility: Mapped[str] = mapped_column(
        String(24), server_default=text("'team_shared'")
    )
    status: Mapped[str] = mapped_column(String(16), server_default=text("'online'"))
    current_job_id: Mapped[UUID | None] = mapped_column()
    last_heartbeat: Mapped[datetime] = created_timestamp()
    created_at: Mapped[datetime] = created_timestamp()


class ExperimentRun(Base):
    __tablename__ = "experiment_runs"
    __table_args__ = (
        Index("ix_experiment_runs_op_time", "space_id", "op_slug", "created_at"),
        Index("ix_experiment_runs_command_task_id", "command_task_id"),
    )

    id: Mapped[UUID] = uuid_primary_key()
    space_id: Mapped[UUID] = mapped_column(ForeignKey("spaces.id", ondelete="CASCADE"))
    op_slug: Mapped[str] = mapped_column(String(80))
    bucket_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("op_buckets.id", ondelete="SET NULL")
    )
    level: Mapped[str] = mapped_column(String(8), server_default=text("'L1'"))
    base_rev: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    snapshot_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("op_snapshots.id", ondelete="SET NULL")
    )
    author_user_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )
    author_name: Mapped[str] = mapped_column(String(80), server_default=text("''"))
    agent_id: Mapped[str] = mapped_column(String(120), server_default=text("''"))
    hypothesis: Mapped[str] = mapped_column(Text, server_default=text("''"))
    strategy_tag: Mapped[str] = mapped_column(String(80), server_default=text("''"))
    diff_patch: Mapped[str] = mapped_column(Text, server_default=text("''"))
    applied_rule_ids_json: Mapped[list[Any]] = mapped_column(
        JSONB, server_default=text("'[]'::jsonb")
    )
    command_task_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("command_center_tasks.id", ondelete="SET NULL")
    )
    mechanism_tags_json: Mapped[list[Any]] = mapped_column(
        JSONB, server_default=text("'[]'::jsonb")
    )
    local_proxy: Mapped[float | None] = mapped_column(Float)
    guard_passed: Mapped[bool | None] = mapped_column(Boolean)
    accuracy_passed: Mapped[bool | None] = mapped_column(Boolean)
    sanitizer_passed: Mapped[bool | None] = mapped_column(Boolean)
    pmu_summary_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb")
    )
    probe_scores_json: Mapped[list[Any]] = mapped_column(
        JSONB, server_default=text("'[]'::jsonb")
    )
    probe_median_score: Mapped[float | None] = mapped_column(Float)
    est_hid: Mapped[float | None] = mapped_column(Float)
    hv: Mapped[float | None] = mapped_column(Float)
    decision: Mapped[str] = mapped_column(String(32), server_default=text("'pending'"))
    next_action: Mapped[str] = mapped_column(
        String(32), server_default=text("'continue'")
    )
    fail_reason: Mapped[str] = mapped_column(String(500), server_default=text("''"))
    is_counterexample: Mapped[bool] = mapped_column(
        Boolean, server_default=text("false")
    )
    created_at: Mapped[datetime] = created_timestamp()
    updated_at: Mapped[datetime] = _updated_timestamp()


class EvalJob(Base):
    __tablename__ = "eval_jobs"
    __table_args__ = (
        CheckConstraint(
            "job_kind IN ('eval','ab_verify')",
            name="ck_eval_jobs_job_kind",
        ),
        CheckConstraint(
            "status IN ('queued','running','passed','failed','canceled')",
            name="ck_eval_jobs_status",
        ),
        Index("ix_eval_jobs_queue", "space_id", "status", "created_at"),
    )

    id: Mapped[UUID] = uuid_primary_key()
    space_id: Mapped[UUID] = mapped_column(ForeignKey("spaces.id", ondelete="CASCADE"))
    run_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("experiment_runs.id", ondelete="CASCADE")
    )
    node_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("npu_nodes.id", ondelete="SET NULL")
    )
    job_kind: Mapped[str] = mapped_column(String(24), server_default=text("'eval'"))
    status: Mapped[str] = mapped_column(String(24), server_default=text("'queued'"))
    step: Mapped[str] = mapped_column(String(64), server_default=text("'queued'"))
    log_excerpt: Mapped[str] = mapped_column(Text, server_default=text("''"))
    metrics_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb")
    )
    payload_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb")
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    dispatch_token: Mapped[str | None] = mapped_column(String(64))
    dispatch_attempt: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    created_at: Mapped[datetime] = created_timestamp()


class JudgeSubmitter(Base):
    """Judge submitter metadata only — zero CANNJudge cookies stored in DB."""

    __tablename__ = "judge_submitters"
    __table_args__ = (
        CheckConstraint(
            "kind IN ('main','probe')",
            name="ck_judge_submitters_kind",
        ),
        CheckConstraint(
            "status IN ('online','offline','cooldown')",
            name="ck_judge_submitters_status",
        ),
        UniqueConstraint("space_id", "label", name="uq_judge_submitters_space_label"),
    )

    id: Mapped[UUID] = uuid_primary_key()
    space_id: Mapped[UUID] = mapped_column(ForeignKey("spaces.id", ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(String(16))
    label: Mapped[str] = mapped_column(String(80))
    owner_user_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )
    cookie_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    daily_used: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    daily_limit: Mapped[int] = mapped_column(Integer, server_default=text("50"))
    last_submit_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_heartbeat: Mapped[datetime] = created_timestamp()
    status: Mapped[str] = mapped_column(String(24), server_default=text("'online'"))
    created_at: Mapped[datetime] = created_timestamp()


class JudgeSubmission(Base):
    __tablename__ = "judge_submissions"
    __table_args__ = (
        CheckConstraint(
            "action IN ('probe','promote_main','rollback_main')",
            name="ck_judge_submissions_action",
        ),
        CheckConstraint(
            "target_kind IN ('main','probe')",
            name="ck_judge_submissions_target_kind",
        ),
        CheckConstraint(
            "queue_status IN ('queued','dispatched','completed','failed','canceled')",
            name="ck_judge_submissions_queue_status",
        ),
        Index(
            "ix_judge_submissions_queue",
            "space_id",
            "target_kind",
            "queue_status",
            "created_at",
        ),
        Index(
            "uq_judge_submissions_space_submission_id",
            "space_id",
            "submission_id",
            unique=True,
            postgresql_where=text("submission_id IS NOT NULL AND submission_id <> ''"),
        ),
    )

    id: Mapped[UUID] = uuid_primary_key()
    space_id: Mapped[UUID] = mapped_column(ForeignKey("spaces.id", ondelete="CASCADE"))
    op_slug: Mapped[str] = mapped_column(String(80))
    run_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("experiment_runs.id", ondelete="SET NULL")
    )
    submitter_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("judge_submitters.id", ondelete="SET NULL")
    )
    action: Mapped[str] = mapped_column(String(24))
    target_kind: Mapped[str] = mapped_column(String(16))
    snapshot_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("op_snapshots.id", ondelete="SET NULL")
    )
    queue_status: Mapped[str] = mapped_column(
        String(24), server_default=text("'queued'")
    )
    submission_id: Mapped[str | None] = mapped_column(String(80))
    status: Mapped[str | None] = mapped_column(String(32))
    score: Mapped[float | None] = mapped_column(Float)
    vis_times_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb")
    )
    best_times_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb")
    )
    est_hid: Mapped[float | None] = mapped_column(Float)
    hv: Mapped[float | None] = mapped_column(Float)
    attempt_no: Mapped[int] = mapped_column(Integer, server_default=text("1"))
    total_attempts: Mapped[int] = mapped_column(Integer, server_default=text("1"))
    error_message: Mapped[str] = mapped_column(String(500), server_default=text("''"))
    created_at: Mapped[datetime] = created_timestamp()
    dispatched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reported_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ActivityEvent(Base):
    __tablename__ = "activity_events"
    __table_args__ = (
        CheckConstraint(
            "severity IN ('info','success','warn','error')",
            name="ck_activity_events_severity",
        ),
        Index("ix_activity_events_feed", "space_id", "created_at"),
    )

    id: Mapped[UUID] = uuid_primary_key()
    space_id: Mapped[UUID] = mapped_column(ForeignKey("spaces.id", ondelete="CASCADE"))
    op_slug: Mapped[str | None] = mapped_column(String(80))
    actor_name: Mapped[str] = mapped_column(String(80), server_default=text("'system'"))
    kind: Mapped[str] = mapped_column(String(48))
    severity: Mapped[str] = mapped_column(String(16), server_default=text("'info'"))
    summary: Mapped[str] = mapped_column(String(500))
    payload_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb")
    )
    created_at: Mapped[datetime] = created_timestamp()


class CommandCenterReport(Base):
    """Short, scoped report emitted by a supervisor or probe analyst."""

    __tablename__ = "command_center_reports"
    __table_args__ = (
        CheckConstraint(
            "scope_type IN ('global','op')",
            name="ck_command_center_reports_scope",
        ),
        CheckConstraint(
            "confidence IN ('low','medium','high')",
            name="ck_command_center_reports_confidence",
        ),
        Index(
            "ix_command_center_reports_space_op_time",
            "space_id",
            "op_slug",
            "created_at",
        ),
    )

    id: Mapped[UUID] = uuid_primary_key()
    space_id: Mapped[UUID] = mapped_column(ForeignKey("spaces.id", ondelete="CASCADE"))
    scope_type: Mapped[str] = mapped_column(String(16), server_default=text("'op'"))
    op_slug: Mapped[str | None] = mapped_column(String(80))
    source_role: Mapped[str] = mapped_column(String(32))
    source_agent_id: Mapped[str] = mapped_column(String(120), server_default=text("''"))
    report_kind: Mapped[str] = mapped_column(
        String(40), server_default=text("'status'")
    )
    summary: Mapped[str] = mapped_column(String(1000))
    facts_json: Mapped[list[Any]] = mapped_column(
        JSONB, server_default=text("'[]'::jsonb")
    )
    evidence_refs_json: Mapped[list[Any]] = mapped_column(
        JSONB, server_default=text("'[]'::jsonb")
    )
    confidence: Mapped[str] = mapped_column(String(16), server_default=text("'medium'"))
    priority: Mapped[int] = mapped_column(Integer, server_default=text("50"))
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = created_timestamp()


class CommandCenterTask(Base):
    """Executable work order with an explicit per-op scope and verification lifecycle."""

    __tablename__ = "command_center_tasks"
    __table_args__ = (
        CheckConstraint(
            "status IN ('proposed','queued','acknowledged','running','waiting_evidence','verified','failed','blocked','superseded','expired','cancelled')",
            name="ck_command_center_tasks_status",
        ),
        CheckConstraint(
            "approval_status IN ('not_required','pending','approved','rejected')",
            name="ck_command_center_tasks_approval",
        ),
        Index(
            "ix_command_center_tasks_space_op_status",
            "space_id",
            "op_slug",
            "status",
            "priority",
        ),
    )

    id: Mapped[UUID] = uuid_primary_key()
    space_id: Mapped[UUID] = mapped_column(ForeignKey("spaces.id", ondelete="CASCADE"))
    op_slug: Mapped[str] = mapped_column(String(80))
    bucket_key: Mapped[str | None] = mapped_column(String(80))
    parent_task_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("command_center_tasks.id", ondelete="SET NULL")
    )
    source_report_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("command_center_reports.id", ondelete="SET NULL")
    )
    source_council_round_id: Mapped[UUID | None] = mapped_column()
    task_kind: Mapped[str] = mapped_column(String(40))
    title: Mapped[str] = mapped_column(String(200))
    goal: Mapped[str] = mapped_column(Text, server_default=text("''"))
    hypothesis: Mapped[str] = mapped_column(String(600), server_default=text("''"))
    target_path: Mapped[str] = mapped_column(String(200), server_default=text("''"))
    mechanism_tags_json: Mapped[list[Any]] = mapped_column(
        JSONB, server_default=text("'[]'::jsonb")
    )
    expected_signal: Mapped[str] = mapped_column(String(500), server_default=text("''"))
    abort_rule: Mapped[str] = mapped_column(String(500), server_default=text("''"))
    evidence_required_json: Mapped[list[Any]] = mapped_column(
        JSONB, server_default=text("'[]'::jsonb")
    )
    target_agent_id: Mapped[str] = mapped_column(String(120), server_default=text("''"))
    priority: Mapped[int] = mapped_column(Integer, server_default=text("50"))
    approval_status: Mapped[str] = mapped_column(
        String(24), server_default=text("'not_required'")
    )
    status: Mapped[str] = mapped_column(String(24), server_default=text("'proposed'"))
    result_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb")
    )
    verification_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb")
    )
    created_by: Mapped[str] = mapped_column(String(120), server_default=text("''"))
    created_at: Mapped[datetime] = created_timestamp()
    acknowledged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = _updated_timestamp()


class CommandCenterTaskEvent(Base):
    __tablename__ = "command_center_task_events"
    __table_args__ = (
        Index("ix_command_center_task_events_task_time", "task_id", "created_at"),
    )

    id: Mapped[UUID] = uuid_primary_key()
    space_id: Mapped[UUID] = mapped_column(ForeignKey("spaces.id", ondelete="CASCADE"))
    task_id: Mapped[UUID] = mapped_column(
        ForeignKey("command_center_tasks.id", ondelete="CASCADE")
    )
    from_status: Mapped[str | None] = mapped_column(String(24))
    to_status: Mapped[str] = mapped_column(String(24))
    actor_id: Mapped[str] = mapped_column(String(120), server_default=text("''"))
    reason: Mapped[str] = mapped_column(String(600), server_default=text("''"))
    payload_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb")
    )
    created_at: Mapped[datetime] = created_timestamp()


class CommandCenterAgentPresence(Base):
    __tablename__ = "command_center_agent_presence"
    __table_args__ = (
        CheckConstraint(
            "status IN ('idle','observing','summarizing','planning','waiting_probe','waiting_eval','reporting','blocked','offline','stale')",
            name="ck_command_center_agent_presence_status",
        ),
        UniqueConstraint(
            "space_id", "agent_id", name="uq_command_center_agent_presence_space_agent"
        ),
        Index(
            "ix_command_center_agent_presence_space_op", "space_id", "op_slug", "status"
        ),
    )

    id: Mapped[UUID] = uuid_primary_key()
    space_id: Mapped[UUID] = mapped_column(ForeignKey("spaces.id", ondelete="CASCADE"))
    agent_id: Mapped[str] = mapped_column(String(120))
    role: Mapped[str] = mapped_column(String(32))
    op_slug: Mapped[str | None] = mapped_column(String(80))
    status: Mapped[str] = mapped_column(String(24), server_default=text("'idle'"))
    current_task_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("command_center_tasks.id", ondelete="SET NULL")
    )
    last_heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_report: Mapped[str] = mapped_column(String(1000), server_default=text("''"))
    blocked_reason: Mapped[str] = mapped_column(String(500), server_default=text("''"))
    metadata_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb")
    )
    created_at: Mapped[datetime] = created_timestamp()
    updated_at: Mapped[datetime] = _updated_timestamp()


class CommandCenterThread(Base):
    __tablename__ = "command_center_threads"
    __table_args__ = (
        CheckConstraint(
            "mode IN ('global','focused_op','command_review')",
            name="ck_command_center_threads_mode",
        ),
        Index("ix_command_center_threads_space_updated", "space_id", "updated_at"),
    )

    id: Mapped[UUID] = uuid_primary_key()
    space_id: Mapped[UUID] = mapped_column(ForeignKey("spaces.id", ondelete="CASCADE"))
    mode: Mapped[str] = mapped_column(String(24), server_default=text("'global'"))
    focus_op_slug: Mapped[str | None] = mapped_column(String(80))
    title: Mapped[str] = mapped_column(String(160), server_default=text("'总指挥对话'"))
    status: Mapped[str] = mapped_column(String(24), server_default=text("'active'"))
    summary_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb")
    )
    created_by: Mapped[str] = mapped_column(String(120), server_default=text("''"))
    created_at: Mapped[datetime] = created_timestamp()
    updated_at: Mapped[datetime] = _updated_timestamp()


class CommandCenterMessage(Base):
    __tablename__ = "command_center_messages"
    __table_args__ = (
        Index("ix_command_center_messages_thread_time", "thread_id", "created_at"),
        Index(
            "ix_command_center_messages_queue",
            "processing_status",
            "available_at",
            "created_at",
        ),
        CheckConstraint(
            "processing_status IN ('queued','running','completed','failed','cancelled')",
            name="ck_command_center_messages_processing_status",
        ),
    )

    id: Mapped[UUID] = uuid_primary_key()
    space_id: Mapped[UUID] = mapped_column(ForeignKey("spaces.id", ondelete="CASCADE"))
    thread_id: Mapped[UUID] = mapped_column(
        ForeignKey("command_center_threads.id", ondelete="CASCADE")
    )
    role: Mapped[str] = mapped_column(String(24))
    content: Mapped[str] = mapped_column(Text)
    intent: Mapped[str] = mapped_column(String(40), server_default=text("'ask_status'"))
    focus_op_slug: Mapped[str | None] = mapped_column(String(80))
    context_hash: Mapped[str] = mapped_column(String(64), server_default=text("''"))
    response_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb")
    )
    processing_status: Mapped[str] = mapped_column(
        String(24), server_default=text("'queued'")
    )
    attempt_count: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    available_at: Mapped[datetime] = created_timestamp()
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error_message: Mapped[str] = mapped_column(String(1000), server_default=text("''"))
    created_at: Mapped[datetime] = created_timestamp()


class SkillRelease(Base):
    __tablename__ = "skill_releases"
    __table_args__ = (
        CheckConstraint(
            "status IN ('CANARY','STABLE','REVOKED')",
            name="ck_skill_releases_status",
        ),
        UniqueConstraint("space_id", "release_seq", name="uq_skill_releases_space_seq"),
    )

    id: Mapped[UUID] = uuid_primary_key()
    space_id: Mapped[UUID] = mapped_column(ForeignKey("spaces.id", ondelete="CASCADE"))
    release_seq: Mapped[int] = mapped_column(Integer)
    min_supported_core_ver: Mapped[str] = mapped_column(
        String(24), server_default=text("'1.0.0'")
    )
    status: Mapped[str] = mapped_column(String(24), server_default=text("'CANARY'"))
    overlay_rules_json: Mapped[list[Any]] = mapped_column(
        JSONB, server_default=text("'[]'::jsonb")
    )
    revoked_rule_ids_json: Mapped[list[Any]] = mapped_column(
        JSONB, server_default=text("'[]'::jsonb")
    )
    rendered_md: Mapped[str] = mapped_column(Text, server_default=text("''"))
    signature_ed25519: Mapped[str | None] = mapped_column(String(256))
    signing_key_id: Mapped[str | None] = mapped_column(String(80))
    canary_runs_done: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    canary_target_runs: Mapped[int] = mapped_column(Integer, server_default=text("3"))
    created_at: Mapped[datetime] = created_timestamp()


class RuleEffectiveness(Base):
    __tablename__ = "rule_effectiveness"
    __table_args__ = (
        CheckConstraint(
            "source_kind IN ('cross_op_win','gate_fail_cluster','counterexample_cluster','friction_stat')",
            name="ck_rule_effectiveness_source_kind",
        ),
        CheckConstraint(
            "action IN ('DO','AVOID')",
            name="ck_rule_effectiveness_action",
        ),
        CheckConstraint(
            "state IN ('CANDIDATE','CANARY','ACTIVE','DEMOTED','AUTO_REJECTED','NEEDS_REVIEW')",
            name="ck_rule_effectiveness_state",
        ),
        Index(
            "ix_rule_effectiveness_space_state",
            "space_id",
            "state",
            "utility_score",
        ),
    )

    space_id: Mapped[UUID] = mapped_column(
        ForeignKey("spaces.id", ondelete="CASCADE"), primary_key=True
    )
    rule_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    source_kind: Mapped[str] = mapped_column(String(32))
    scope_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb")
    )
    action: Mapped[str] = mapped_column(String(16))
    trigger_text: Mapped[str] = mapped_column(String(300))
    rule_text: Mapped[str] = mapped_column(String(500))
    evidence_ids_json: Mapped[list[Any]] = mapped_column(
        JSONB, server_default=text("'[]'::jsonb")
    )
    evidence_count: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    distinct_ops_count: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    applied_count: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    win_count: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    fail_count: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    counterexample_count: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    utility_score: Mapped[float] = mapped_column(Float, server_default=text("0.0"))
    state: Mapped[str] = mapped_column(String(24), server_default=text("'CANDIDATE'"))
    canary_runs: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    canary_fails: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    conflict_verify_job_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("eval_jobs.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = created_timestamp()
    updated_at: Mapped[datetime] = _updated_timestamp()


class LlmProvider(Base):
    __tablename__ = "llm_providers"
    __table_args__ = (
        UniqueConstraint("space_id", "name", name="uq_llm_providers_space_name"),
    )

    id: Mapped[UUID] = uuid_primary_key()
    space_id: Mapped[UUID] = mapped_column(ForeignKey("spaces.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(String(80))
    base_url: Mapped[str] = mapped_column(String(300))
    api_key_enc: Mapped[str] = mapped_column(Text, server_default=text("''"))
    api_key_masked: Mapped[str] = mapped_column(String(64), server_default=text("''"))
    models_cache_json: Mapped[list[Any]] = mapped_column(
        JSONB, server_default=text("'[]'::jsonb")
    )
    default_model: Mapped[str] = mapped_column(String(120), server_default=text("''"))
    is_active: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    created_by: Mapped[str] = mapped_column(String(80), server_default=text("''"))
    created_at: Mapped[datetime] = created_timestamp()
    updated_at: Mapped[datetime] = _updated_timestamp()


class CommanderProfile(Base):
    __tablename__ = "commander_profiles"
    __table_args__ = (
        CheckConstraint(
            "role_kind IN ('commander','supervisor','probe_analyst')",
            name="ck_commander_profiles_role_kind",
        ),
        CheckConstraint(
            "scope_type IN ('global','archetype','op')",
            name="ck_commander_profiles_scope_type",
        ),
        CheckConstraint(
            "auto_mode IN ('tiered_auto','full_auto','manual_approval')",
            name="ck_commander_profiles_auto_mode",
        ),
        UniqueConstraint("space_id", "name", name="uq_commander_profiles_space_name"),
    )

    id: Mapped[UUID] = uuid_primary_key()
    space_id: Mapped[UUID] = mapped_column(ForeignKey("spaces.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(String(80))
    role_kind: Mapped[str] = mapped_column(
        String(32), server_default=text("'commander'")
    )
    provider_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("llm_providers.id", ondelete="SET NULL")
    )
    model_name: Mapped[str] = mapped_column(String(120), server_default=text("''"))
    system_prompt: Mapped[str] = mapped_column(Text, server_default=text("''"))
    context_config_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb")
    )
    trigger_config_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb")
    )
    scope_type: Mapped[str] = mapped_column(String(24), server_default=text("'global'"))
    scope_target: Mapped[str] = mapped_column(String(80), server_default=text("''"))
    auto_mode: Mapped[str] = mapped_column(
        String(24), server_default=text("'tiered_auto'")
    )
    daily_call_limit: Mapped[int] = mapped_column(Integer, server_default=text("40"))
    daily_calls_used: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    daily_calls_date: Mapped[str] = mapped_column(String(16), server_default=text("''"))
    is_enabled: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    created_at: Mapped[datetime] = created_timestamp()
    updated_at: Mapped[datetime] = _updated_timestamp()


class PromptTemplate(Base):
    __tablename__ = "prompt_templates"
    __table_args__ = (
        CheckConstraint(
            "category IN ('prompt','archetype','dossier')",
            name="ck_prompt_templates_category",
        ),
        UniqueConstraint(
            "space_id",
            "category",
            "template_key",
            name="uq_prompt_templates_space_cat_key",
        ),
    )

    id: Mapped[UUID] = uuid_primary_key()
    space_id: Mapped[UUID] = mapped_column(ForeignKey("spaces.id", ondelete="CASCADE"))
    category: Mapped[str] = mapped_column(String(24))
    template_key: Mapped[str] = mapped_column(String(80))
    title: Mapped[str] = mapped_column(String(140))
    description: Mapped[str] = mapped_column(String(400), server_default=text("''"))
    content_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb")
    )
    is_builtin: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    created_at: Mapped[datetime] = created_timestamp()
    updated_at: Mapped[datetime] = _updated_timestamp()


class SupervisorTicket(Base):
    __tablename__ = "supervisor_tickets"
    __table_args__ = (
        CheckConstraint(
            "trigger_kind IN ('STUCK_NO_GAIN','CONTEXT_BLOAT','CORR_MISMATCH','SKILL_PLATEAU','PRE_MAIN_REVIEW','MANUAL_CALL')",
            name="ck_supervisor_tickets_trigger_kind",
        ),
        CheckConstraint(
            "severity IN ('info','warn','critical')",
            name="ck_supervisor_tickets_severity",
        ),
        CheckConstraint(
            "status IN ('open','running','resolved','pending_approval','dismissed','failed')",
            name="ck_supervisor_tickets_status",
        ),
        Index(
            "ix_supervisor_tickets_space_status",
            "space_id",
            "status",
            "created_at",
        ),
    )

    id: Mapped[UUID] = uuid_primary_key()
    space_id: Mapped[UUID] = mapped_column(ForeignKey("spaces.id", ondelete="CASCADE"))
    op_slug: Mapped[str] = mapped_column(String(80))
    bucket_key: Mapped[str | None] = mapped_column(String(80))
    trigger_kind: Mapped[str] = mapped_column(String(32))
    severity: Mapped[str] = mapped_column(String(16), server_default=text("'warn'"))
    status: Mapped[str] = mapped_column(String(24), server_default=text("'open'"))
    summary: Mapped[str] = mapped_column(String(400), server_default=text("''"))
    brief_snapshot_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb")
    )
    llm_response_json: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB(none_as_null=True)
    )
    resolution_summary: Mapped[str] = mapped_column(
        String(600), server_default=text("''")
    )
    created_at: Mapped[datetime] = created_timestamp()
    updated_at: Mapped[datetime] = _updated_timestamp()


class CommanderDirective(Base):
    __tablename__ = "commander_directives"
    __table_args__ = (
        CheckConstraint(
            "source IN ('ai_commander','human_captain','system_guard')",
            name="ck_commander_directives_source",
        ),
        CheckConstraint(
            "directive_kind IN ('REDIRECT','BAN_HYPOTHESIS','FORCE_HANDOFF','REQUEST_PROBE','ESCALATE_HUMAN')",
            name="ck_commander_directives_kind",
        ),
        CheckConstraint(
            "risk_level IN ('low','high')",
            name="ck_commander_directives_risk",
        ),
        CheckConstraint(
            "status IN ('pending_approval','active','fulfilled','revoked','rejected')",
            name="ck_commander_directives_status",
        ),
        Index(
            "ix_commander_directives_space_op_status",
            "space_id",
            "op_slug",
            "status",
            "priority",
        ),
    )

    id: Mapped[UUID] = uuid_primary_key()
    space_id: Mapped[UUID] = mapped_column(ForeignKey("spaces.id", ondelete="CASCADE"))
    op_slug: Mapped[str] = mapped_column(String(80))
    bucket_key: Mapped[str | None] = mapped_column(String(80))
    ticket_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("supervisor_tickets.id", ondelete="SET NULL")
    )
    source: Mapped[str] = mapped_column(
        String(24), server_default=text("'human_captain'")
    )
    directive_kind: Mapped[str] = mapped_column(String(24))
    risk_level: Mapped[str] = mapped_column(String(16), server_default=text("'low'"))
    title: Mapped[str] = mapped_column(String(160))
    body: Mapped[str] = mapped_column(Text, server_default=text("''"))
    criteria_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb")
    )
    priority: Mapped[int] = mapped_column(Integer, server_default=text("50"))
    status: Mapped[str] = mapped_column(String(24), server_default=text("'active'"))
    created_by: Mapped[str] = mapped_column(String(80), server_default=text("''"))
    approved_by: Mapped[str | None] = mapped_column(String(80))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = created_timestamp()
    updated_at: Mapped[datetime] = _updated_timestamp()


class ProbeRecord(Base):
    __tablename__ = "probe_records"
    __table_args__ = (
        CheckConstraint(
            "probe_kind IN ('shape_bisect','cold_scalar','hidden_score','node_noise','ab_verify','custom')",
            name="ck_probe_records_kind",
        ),
        CheckConstraint(
            "status IN ('reserved','running','completed','failed','cancelled')",
            name="ck_probe_records_status",
        ),
        Index(
            "ix_probe_records_space_op_sig",
            "space_id",
            "op_slug",
            "target_signature",
            "status",
        ),
        Index("ix_probe_records_space_run_time", "space_id", "run_id", "created_at"),
        Index("ix_probe_records_space_judge", "space_id", "judge_submission_id"),
    )

    id: Mapped[UUID] = uuid_primary_key()
    space_id: Mapped[UUID] = mapped_column(ForeignKey("spaces.id", ondelete="CASCADE"))
    run_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("experiment_runs.id", ondelete="SET NULL")
    )
    judge_submission_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("judge_submissions.id", ondelete="SET NULL")
    )
    op_slug: Mapped[str] = mapped_column(String(80))
    probe_kind: Mapped[str] = mapped_column(
        String(32), server_default=text("'hidden_score'")
    )
    target_signature: Mapped[str] = mapped_column(String(160))
    hypothesis: Mapped[str] = mapped_column(String(400), server_default=text("''"))
    author_name: Mapped[str] = mapped_column(String(80), server_default=text("''"))
    status: Mapped[str] = mapped_column(String(24), server_default=text("'reserved'"))
    submission_id: Mapped[str | None] = mapped_column(String(80))
    score: Mapped[float | None] = mapped_column(Float)
    vis_times_json: Mapped[list[Any] | None] = mapped_column(JSONB(none_as_null=True))
    est_hid: Mapped[float | None] = mapped_column(Float)
    node_noise_tag: Mapped[str | None] = mapped_column(String(32))
    is_noise_only: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    raw_metrics_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb")
    )
    attempt_no: Mapped[int] = mapped_column(Integer, server_default=text("1"))
    total_attempts: Mapped[int] = mapped_column(Integer, server_default=text("1"))
    reported_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    conclusion: Mapped[str] = mapped_column(String(600), server_default=text("''"))
    created_at: Mapped[datetime] = created_timestamp()
    updated_at: Mapped[datetime] = _updated_timestamp()


class ProbeFact(Base):
    __tablename__ = "probe_facts"
    __table_args__ = (
        CheckConstraint(
            "confidence IN ('low','medium','high')",
            name="ck_probe_facts_confidence",
        ),
        CheckConstraint(
            "status IN ('verified','pinned','deprecated')",
            name="ck_probe_facts_status",
        ),
        Index(
            "ix_probe_facts_space_op_status",
            "space_id",
            "op_slug",
            "status",
        ),
    )

    id: Mapped[UUID] = uuid_primary_key()
    space_id: Mapped[UUID] = mapped_column(ForeignKey("spaces.id", ondelete="CASCADE"))
    op_slug: Mapped[str] = mapped_column(String(80))
    probe_record_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("probe_records.id", ondelete="SET NULL")
    )
    target_signature: Mapped[str] = mapped_column(
        String(160), server_default=text("''")
    )
    category: Mapped[str] = mapped_column(String(32), server_default=text("'general'"))
    fact_text: Mapped[str] = mapped_column(String(600))
    confidence: Mapped[str] = mapped_column(String(16), server_default=text("'high'"))
    status: Mapped[str] = mapped_column(String(24), server_default=text("'verified'"))
    created_by: Mapped[str] = mapped_column(String(80), server_default=text("''"))
    created_at: Mapped[datetime] = created_timestamp()
    updated_at: Mapped[datetime] = _updated_timestamp()


class KbCurationItem(Base):
    """Structured KB curation proposal generated from runs, MCP feedback, or periodic scans."""

    __tablename__ = "kb_curation_items"
    __table_args__ = (
        ForeignKeyConstraint(
            ["space_id", "team_id", "proposal_id"],
            ["proposals.space_id", "proposals.team_id", "proposals.id"],
            name="fk_kb_curation_items_proposal_scoped",
        ),
        CheckConstraint(
            "curation_kind IN ("
            "'STRUCTURIZE_DRAFT',"
            "'GENERALIZE_CROSS_OP',"
            "'MERGE_DUPLICATES',"
            "'SPLIT_CONFLICT_SCOPE',"
            "'DEPRECATE_STALE'"
            ")",
            name="ck_kb_curation_items_kind",
        ),
        CheckConstraint(
            "source_kind IN ("
            "'judge_promoted',"
            "'judge_rejection',"
            "'mcp_propose',"
            "'periodic_scan'"
            ")",
            name="ck_kb_curation_items_source",
        ),
        CheckConstraint(
            "confidence IN ('low','medium','high')",
            name="ck_kb_curation_items_confidence",
        ),
        CheckConstraint(
            "status IN ('pending_curate','ready_review','auto_submitted','approved','dismissed')",
            name="ck_kb_curation_items_status",
        ),
        Index(
            "ix_kb_curation_items_space_status_time",
            "space_id",
            "status",
            "created_at",
        ),
        Index(
            "ix_kb_curation_items_space_op_run",
            "space_id",
            "op_slug",
            "source_run_id",
        ),
        Index("ix_kb_curation_items_space_dedupe", "space_id", "dedupe_key"),
    )

    id: Mapped[UUID] = uuid_primary_key()
    space_id: Mapped[UUID] = mapped_column(ForeignKey("spaces.id", ondelete="CASCADE"))
    team_id: Mapped[UUID | None] = mapped_column()
    op_slug: Mapped[str] = mapped_column(String(80), server_default=text("''"))
    curation_kind: Mapped[str] = mapped_column(String(40))
    source_kind: Mapped[str] = mapped_column(String(40))
    source_run_id: Mapped[UUID | None] = mapped_column()
    source_probe_id: Mapped[UUID | None] = mapped_column()
    title: Mapped[str] = mapped_column(String(200))
    draft_payload_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb")
    )
    evidence_payload_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb")
    )
    target_entry_ids_json: Mapped[list[Any]] = mapped_column(
        JSONB, server_default=text("'[]'::jsonb")
    )
    confidence: Mapped[str] = mapped_column(String(16), server_default=text("'medium'"))
    status: Mapped[str] = mapped_column(
        String(24), server_default=text("'pending_curate'")
    )
    proposal_id: Mapped[UUID | None] = mapped_column()
    dedupe_key: Mapped[str] = mapped_column(String(64), server_default=text("''"))
    review_note: Mapped[str] = mapped_column(String(500), server_default=text("''"))
    created_by: Mapped[str] = mapped_column(String(120), server_default=text("''"))
    reviewed_by: Mapped[str] = mapped_column(String(120), server_default=text("''"))
    created_at: Mapped[datetime] = created_timestamp()
    updated_at: Mapped[datetime] = _updated_timestamp()


__all__ = [
    "ActivityEvent",
    "Base",
    "BucketLease",
    "CommandCenterAgentPresence",
    "CommandCenterMessage",
    "CommandCenterReport",
    "CommandCenterTask",
    "CommandCenterTaskEvent",
    "CommandCenterThread",
    "CommanderDirective",
    "CommanderProfile",
    "EvalJob",
    "ExperimentRun",
    "JudgeSubmission",
    "JudgeSubmitter",
    "KbCurationItem",
    "LlmProvider",
    "NpuNode",
    "OpBucket",
    "OpConfig",
    "OpSnapshot",
    "OpState",
    "ProbeFact",
    "ProbeRecord",
    "PromptTemplate",
    "RuleEffectiveness",
    "SkillRelease",
    "SupervisorTicket",
    "TeamInvite",
    "User",
]


class CouncilOwner:
    """Explicit tenant key, repeated so every relation can enforce RLS locally."""

    id: Mapped[UUID] = uuid_primary_key()
    space_id: Mapped[UUID]
    team_id: Mapped[UUID]
    user_id: Mapped[UUID]


def _council_parent(parent, key=None):
    fields = ["user_id", "space_id", "team_id"]
    return ForeignKeyConstraint(
        fields + ([key] if key else []),
        [f"{parent}.{k}" for k in fields + (["id"] if key else [])],
        ondelete="CASCADE",
    )


class CouncilNotebook(CouncilOwner, Base):
    __tablename__ = "council_notebooks"
    __table_args__ = (
        _council_parent("user_memberships"),
        UniqueConstraint("user_id", "space_id", "team_id", "id"),
        UniqueConstraint("user_id", "space_id", "team_id", "op_slug", "bucket_key"),
    )
    op_slug: Mapped[str] = mapped_column(String(80))
    bucket_key: Mapped[str] = mapped_column(String(80))
    note: Mapped[str] = mapped_column(String(500), default="")
    revision: Mapped[int] = mapped_column(default=0)
    evidence: Mapped[str] = mapped_column(String(64), default="")


class CouncilThread(CouncilOwner, Base):
    __tablename__ = "council_threads"
    __table_args__ = (
        _council_parent("council_notebooks", "notebook_id"),
        UniqueConstraint("user_id", "space_id", "team_id", "id"),
        Index("ix_council_notebook_time", "notebook_id", "created_at"),
    )
    notebook_id: Mapped[UUID]
    created_at: Mapped[datetime] = created_timestamp()


class CouncilRound(CouncilOwner, Base):
    __tablename__ = "council_rounds"
    __table_args__ = (
        _council_parent("council_threads", "thread_id"),
        UniqueConstraint("thread_id", "request_id"),
        CheckConstraint(
            "status IN ('queued','running','completed','partial','failed','cancelled','stale')",
            name="ck_council_round_status",
        ),
        Index("ix_council_round_time", "thread_id", "created_at"),
        Index("ix_council_queue", "status", "created_at"),
        Index(
            "uq_council_open",
            "thread_id",
            unique=True,
            postgresql_where=text("status IN ('queued','running')"),
        ),
    )
    thread_id: Mapped[UUID]
    request_id: Mapped[UUID]
    question: Mapped[str] = mapped_column(Text)
    participants: Mapped[list[str]] = mapped_column(JSONB)
    status: Mapped[str] = mapped_column(String(16), default="queued")
    revision: Mapped[int]
    evidence: Mapped[str] = mapped_column(String(64))
    result: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    created_at: Mapped[datetime] = created_timestamp()
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ResearchEntry(Base):
    """Append-only, scoped research history. Never a published knowledge item."""

    __tablename__ = "research_entries"
    __table_args__ = (
        UniqueConstraint(
            "space_id", "scope_hash", "entry_id", name="uq_research_entry"
        ),
        Index("ix_research_history", "space_id", "scope_hash", "available_at"),
    )

    id: Mapped[UUID] = uuid_primary_key()
    space_id: Mapped[UUID] = mapped_column(ForeignKey("spaces.id", ondelete="CASCADE"))
    scope_hash: Mapped[str] = mapped_column(String(64))
    scope_json: Mapped[dict[str, Any]] = mapped_column(JSONB)
    entry_id: Mapped[str] = mapped_column(String(200))
    kind: Mapped[str] = mapped_column(String(24))
    fingerprint: Mapped[str] = mapped_column(String(64))
    actor_id: Mapped[UUID]
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = created_timestamp()
    record_json: Mapped[dict[str, Any]] = mapped_column(JSONB)
    result_json: Mapped[dict[str, Any]] = mapped_column(JSONB)


class ProbeEvent(Base):
    """Immutable protocol records and transitions, addressed within one space."""

    __tablename__ = "probe_events"
    __table_args__ = (
        UniqueConstraint("space_id", "kind", "event_key", name="uq_probe_event"),
        Index("ix_probe_events_task", "space_id", "task_id", "kind", "revision"),
        Index("ix_probe_events_question", "space_id", "kind", "question_key"),
    )
    id: Mapped[UUID] = uuid_primary_key()
    space_id: Mapped[UUID] = mapped_column(ForeignKey("spaces.id", ondelete="CASCADE"))
    task_id: Mapped[UUID] = mapped_column()
    actor_id: Mapped[UUID] = mapped_column()
    revision: Mapped[int] = mapped_column(Integer)
    kind: Mapped[str] = mapped_column(String(32))
    event_key: Mapped[str] = mapped_column(String(64))
    question_key: Mapped[str | None] = mapped_column(String(64))
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB)
    created_at: Mapped[datetime] = created_timestamp()


class ProbeAttempt(Base):
    """One physical attempt. Counters aggregate each row once in every applicable scope."""

    __tablename__ = "probe_attempts"
    __table_args__ = (
        CheckConstraint(
            "state IN ('reserved','claimed','uncertain','consumed','released')",
            name="ck_probe_attempt_state",
        ),
        Index("ix_probe_attempt_budget", "space_id", "period", "state"),
        Index(
            "uq_probe_open",
            "space_id",
            "execution_key",
            unique=True,
            postgresql_where=text("state IN ('reserved','claimed','uncertain')"),
        ),
        UniqueConstraint("space_id", "receipt_key", name="uq_probe_receipt"),
    )
    id: Mapped[UUID] = uuid_primary_key()
    space_id: Mapped[UUID] = mapped_column(ForeignKey("spaces.id", ondelete="CASCADE"))
    task_id: Mapped[UUID] = mapped_column()
    revision: Mapped[int] = mapped_column(Integer)
    origin: Mapped[str] = mapped_column(String(12))
    execution_key: Mapped[str] = mapped_column(String(64))
    actor_id: Mapped[UUID] = mapped_column()
    request_id: Mapped[str] = mapped_column(String(200))
    account_ref: Mapped[str] = mapped_column(String(200))
    op_slug: Mapped[str] = mapped_column(String(80))
    period: Mapped[str] = mapped_column(String(10))
    state: Mapped[str] = mapped_column(String(16))
    lease_until: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    receipt_key: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = created_timestamp()
