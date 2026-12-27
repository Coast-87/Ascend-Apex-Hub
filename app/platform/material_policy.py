"""Server-side material routing. Only private deployment policy can enable Judge channels."""

import hashlib
import json
import logging
import os
import stat
from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    model_validator,
)
from sqlalchemy import select

from app.errors import ApiError
from app.platform import probe_sessions
from app.platform.models import OpSnapshot
from app.platform.snapshots import SnapshotStore

log = logging.getLogger("apex.material")
log.setLevel(logging.INFO)
SHA = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]


class Closed(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class Summary(Closed):
    """A publisher-approved projection. Never serialize a DB row or arbitrary text."""

    approval_id: UUID
    expires_at: AwareDatetime
    public_score: Annotated[float, Field(ge=0, le=100)]
    public_count: Annotated[StrictInt, Field(ge=0, le=100000)]


class ReviewGrant(Closed):
    approval_id: UUID
    expires_at: AwareDatetime
    snapshot_id: UUID
    material_sha256: SHA
    purpose: Literal["main_review"]
    channel: Literal["internal_snapshot"]
    impact: Literal["no_overwrite"]
    external_budget: Literal[0]


class JudgeChannels(Closed):
    probe: StrictBool = False
    main: StrictBool = False


class SubmitterIdentity(Closed):
    kind: Literal["probe", "main"]
    label: Annotated[str, Field(min_length=1, max_length=80, pattern=r"^[\w.-]+$")]
    account_fingerprint: Annotated[str, Field(pattern=r"^[a-f0-9]{16}$")]


class ProbeEnrollment(SubmitterIdentity):
    kind: Literal["probe"] = "probe"
    approval_id: UUID
    expires_at: AwareDatetime


class Binding(Closed):
    approval_id: UUID
    role: Literal["internal", "information", "main_review", "submitter"]
    expires_at: AwareDatetime
    reviews: list[ReviewGrant] = Field(default_factory=list, max_length=64)
    submitter: SubmitterIdentity | None = None
    probe_enrollment: ProbeEnrollment | None = None

    @model_validator(mode="after")
    def check_submitter(self):
        if (self.role == "submitter") != (self.submitter is not None) or (
            self.submitter and self.reviews
        ):
            raise ValueError("A submitter requires a dedicated credential")
        if self.probe_enrollment and (self.role != "internal" or self.reviews):
            raise ValueError(
                "Local probe enrollment requires an internal Agent without review grants"
            )
        return self


class Policy(Closed):
    revision: UUID
    subjects: dict[UUID, Binding]
    summary: Summary | None = None
    judge_channels: JudgeChannels = Field(default_factory=JudgeChannels)

    @model_validator(mode="after")
    def check_accounts(self):
        labels, accounts = set(), set()
        for grant in self.subjects.values():
            node = grant.submitter or grant.probe_enrollment
            if not node:
                continue
            if node.label in labels or node.account_fingerprint in accounts:
                raise ValueError("Duplicate Judge label or account")
            labels.add(node.label)
            accounts.add(node.account_fingerprint)
        return self


def active_node(grant):
    now = datetime.now(UTC)
    if grant.expires_at <= now:
        return None
    local = grant.probe_enrollment
    if local and local.expires_at > now and probe_sessions.configured():
        return local
    return grant.submitter


def enabled(rules, kind):
    return bool(
        rules
        and kind in {"main", "probe"}
        and getattr(rules.judge_channels, kind)
        and any(
            (node := active_node(g)) is not None and node.kind == kind
            for g in rules.subjects.values()
        )
    )


SUBMITTER_ENDPOINTS = {
    "judge_channels_status",
    "judge_register_submitter",
    "judge_heartbeat_submitter",
    "judge_poll_submission",
    "judge_dispatch_artifact",
    "judge_confirm_dispatch",
    "judge_report_submission",
}


def audit(
    space, stage, code, *, actor=None, approval=None, category="UNKNOWN", channel=None
):
    # Use a separate sink so a rolled-back transaction cannot erase a rejection.
    log.info(
        "material_route %s",
        json.dumps(
            dict(
                space=str(space),
                stage=stage,
                actor=str(actor) if actor else None,
                authorization=str(approval) if approval else None,
                classification=category,
                decision=code,
                channel=channel,
            ),
            sort_keys=True,
        ),
    )


def deny(space, stage, code, **context):
    audit(space, stage, code, **context)
    raise ApiError(403, code, "材料未获本次操作授权")


def _unique(items):
    out = {}
    for k, v in items:
        if k in out:
            raise ValueError("ambiguous policy")
        out[k] = v
    return out


def policy(space):
    # Secret mount outside the repository. Re-read on every authorization and final read.
    path = os.getenv("APEX_MATERIAL_POLICY_FILE")
    if path is None:
        return None
    try:
        # Inspect and read the same descriptor. Never follow a symlink or block
        # on a FIFO supplied in place of the private policy.
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        fd = os.open(path, flags)
        try:
            mode = os.fstat(fd).st_mode
            if not stat.S_ISREG(mode) or mode & 0o022:
                raise ValueError
            with os.fdopen(fd, "rb", closefd=False) as stream:
                raw = stream.read((1 << 20) + 1)
        finally:
            os.close(fd)
        if len(raw) > 2**20:
            raise ValueError
        data = json.loads(raw, object_pairs_hook=_unique)
        item = data[str(space)]
        if any(str(UUID(k)) != k for k in item["subjects"]):
            raise ValueError
        return Policy.model_validate(item)
    except (OSError, ValueError, TypeError, KeyError, RecursionError, AttributeError):
        pass
    deny(space, "policy", "POLICY_UNAVAILABLE")


def binding(principal, rules):
    session = getattr(principal, "auth_method", None) == "probe_session"
    if rules is None:
        if session:
            deny(principal.space_id, "identity", "PROBE_ENROLLMENT_REVOKED")
        return None
    # Web sessions use the user id as their agent id. Tokens need their own grant.
    match = rules.subjects.get(principal.agent_id)
    if match is None or match.expires_at <= datetime.now(UTC):
        deny(
            principal.space_id,
            "identity",
            "UNBOUND_OR_EXPIRED",
            actor=principal.agent_id,
        )
    if session:
        # Never fall back to the parent's internal role, even after a policy edit.
        enrollment = match.probe_enrollment
        if (
            not enrollment
            or not active_node(match)
            or principal.probe_until <= datetime.now(UTC).timestamp()
            or principal.probe_binding != probe_sessions.binding_id(principal, match)
        ):
            deny(
                principal.space_id,
                "identity",
                "PROBE_ENROLLMENT_REVOKED",
                actor=principal.agent_id,
            )
        return Binding(
            role="submitter",
            approval_id=enrollment.approval_id,
            expires_at=min(
                enrollment.expires_at,
                match.expires_at,
                datetime.fromtimestamp(principal.probe_until, UTC),
            ),
            submitter=SubmitterIdentity(
                kind="probe",
                label=enrollment.label,
                account_fingerprint=enrollment.account_fingerprint,
            ),
        )
    return match


DOWNLOADS = {"workflow_download_snapshot", "platform_download_snapshot_by_id"}


_UNSET = object()


def authorize(principal, endpoint, *, channel="rest", rules=_UNSET):
    """Called after Hub authentication, before business handlers and each MCP operation."""
    space = principal.space_id
    grant = binding(principal, policy(space) if rules is _UNSET else rules)
    if grant is None:
        # No deployment policy: keep unrelated Hub services, close private contexts.
        if channel in {"mcp", "private"} or endpoint in DOWNLOADS | {
            "material_public_summary",
            "workflow_claim_task",
            "compute_poll_job",
            "compute_list_runs",
            "protocol_pickup",
            "protocol_offers",
            "command_center_claim_probe",
            "command_center_probe_work",
        }:
            deny(
                space, "identity", "MATERIAL_POLICY_REQUIRED", actor=principal.agent_id
            )
        return principal
    if grant.role == "internal":
        return principal
    if (
        grant.submitter
        and channel == "private"
        and principal.auth_method in {"token", "probe_session"}
        and endpoint in SUBMITTER_ENDPOINTS
    ):
        return principal
    if channel in {"rest", "private"} and (
        endpoint == "material_public_summary"
        or (grant.role == "main_review" and endpoint in DOWNLOADS)
    ):
        return principal
    deny(
        space,
        "identity",
        "READ_ONLY_MATERIAL_SCOPE",
        actor=principal.agent_id,
        approval=grant.approval_id,
        channel=channel,
    )


def published(principal):
    rules = policy(principal.space_id)
    grant = binding(principal, rules)
    if not grant or not rules.summary or rules.summary.expires_at <= datetime.now(UTC):
        deny(
            principal.space_id, "summary", "NO_PUBLIC_SUMMARY", actor=principal.agent_id
        )
    s = rules.summary
    audit(
        principal.space_id,
        "summary",
        "ALLOW",
        category="B",
        actor=principal.agent_id,
        approval=s.approval_id,
    )
    return {"public_score": s.public_score, "public_count": s.public_count}


def response_guard(principal, endpoint, channel, state=None):
    """Keep long-lived HTTP and streaming responses within the original grant."""
    rules = policy(principal.space_id)
    authorize(principal, endpoint, channel=channel, rules=rules)

    def allowed():
        try:
            live = policy(principal.space_id)
            if live != rules:
                audit(
                    principal.space_id,
                    "response",
                    "POLICY_CHANGED",
                    actor=principal.agent_id,
                    channel=channel,
                )
                return False
            authorize(principal, endpoint, channel=channel, rules=live)
            grant = binding(principal, live)
            now = datetime.now(UTC)
            if endpoint == "material_public_summary" and (
                not live.summary or live.summary.expires_at <= now
            ):
                deny(
                    principal.space_id,
                    "response",
                    "SUMMARY_EXPIRED",
                    actor=principal.agent_id,
                )
            if (
                endpoint in DOWNLOADS
                and grant.role == "main_review"
                and not any(
                    state
                    and (r.approval_id, r.snapshot_id) == state.get("snapshot_grant")
                    and r.expires_at > now
                    for r in grant.reviews
                )
            ):
                deny(
                    principal.space_id,
                    "response",
                    "REVIEW_EXPIRED",
                    actor=principal.agent_id,
                )
            return True
        except ApiError:
            return False

    return allowed


def classify(
    *, protected=(), unresolved=(), approved_summary=False, independent_source=False
):
    # Server observations only. UNKNOWN dependencies cannot downgrade a protected parent.
    if protected:
        return "A"
    if unresolved or not (approved_summary or independent_source):
        return "UNKNOWN"
    return "B"


# Permit only the existing Judge state transitions. No switch for model traffic,
# external runner plans, diagnostic submissions or unknown future operations.
JUDGE_STAGES = {
    "probe": {"probe_only", "probe_pair", "pickup"},
    "promote_main": {"fast_lane", "direct_main_promote", "promotion", "pickup"},
    "rollback_main": {"manual_rollback", "auto_rollback", "pickup"},
}


def external(
    space,
    stage,
    action,
    *,
    protected=(),
    unresolved=(),
    independent_source=False,
    actor=None,
):
    """This check permits queueing only. Pickup must also validate the material and agent."""
    category = classify(
        protected=protected,
        unresolved=unresolved,
        independent_source=independent_source,
    )
    if (
        not unresolved
        and protected
        and stage in JUDGE_STAGES.get(action, ())
        and enabled(policy(space), "probe" if action == "probe" else "main")
    ):
        audit(
            space, stage, "CHANNEL_OPEN", category=category, actor=actor, channel=action
        )
        return True
    reason = (
        "DEPENDENCY_UNRESOLVED"
        if unresolved or category == "UNKNOWN"
        else "INFORMATION_ONLY"
        if action == "probe"
        else "EXTERNAL_GATE_DISABLED"
    )
    audit(space, stage, reason, category=category, actor=actor, channel=action)
    return False


def require_external(space, stage, action, **context):
    if not external(space, stage, action, **context):
        raise ApiError(403, "EXTERNAL_GATE_DISABLED", "外发关闭，材料未进入提测队列")


def _snapshot_binding(row):
    return (
        row.rev,
        row.parent_rev,
        row.archive_path,
        row.archive_sha256,
        row.track,
        row.is_golden,
        row.patch_text,
    )


def lock_verified_snapshots(db, space, op_slug, verified):
    """Pin the exact database rows verified before locking, without reopening files."""
    rows = db.scalars(
        select(OpSnapshot)
        .where(
            OpSnapshot.space_id == space,
            OpSnapshot.op_slug == op_slug,
            OpSnapshot.id.in_(verified),
        )
        .order_by(OpSnapshot.id)
        .with_for_update(read=True)
        .execution_options(populate_existing=True)
    )
    if not verified or {row.id: _snapshot_binding(row) for row in rows} != verified:
        deny(space, "dispatch", "DISPATCH_CHANGED")


def manifest(db, snap, *, required_track=None, verified=None):
    """Fingerprint the reconstruction closure, not just the final patch."""
    space = snap.space_id
    rows = []
    seen = set()
    current = snap
    while current is not None and len(rows) < 32 and current.rev not in seen:
        seen.add(current.rev)
        tar = current.archive_path.endswith(".tar.gz")
        ext = "tar.gz" if tar else "patch"
        expected = f"{space}/{snap.op_slug}/rev_{current.rev}.{ext}"
        if (
            current.archive_path != expected
            or (required_track is not None and current.track != required_track)
            or (required_track == "probe_shell" and current.is_golden)
            or not current.archive_sha256
            or current.space_id != space
            or current.op_slug != snap.op_slug
        ):
            break
        try:
            data = SnapshotStore().read_snapshot(
                current.archive_path, expected_sha256=current.archive_sha256
            )
        except (ValueError, OSError):
            break
        if not tar and current.patch_text.encode() != data:
            break
        if verified is not None:
            # Private in-memory binding only; never add archive paths or patch data
            # to the manifest returned to callers.
            verified[current.id] = _snapshot_binding(current)
        rows.append(
            [str(current.id), current.rev, current.parent_rev, current.archive_sha256]
        )
        if tar:
            fingerprint = hashlib.sha256(
                json.dumps(
                    [str(space), snap.op_slug, rows], separators=(",", ":")
                ).encode()
            ).hexdigest()
            return {
                "classification": "A",
                "snapshot_id": str(snap.id),
                "material_sha256": fingerprint,
                "dependencies": len(rows) - 1,
                "external_allowed": False,
            }
        if current.parent_rev is None:
            break
        current = db.scalar(
            select(OpSnapshot).where(
                OpSnapshot.space_id == space,
                OpSnapshot.op_slug == snap.op_slug,
                OpSnapshot.rev == current.parent_rev,
            )
        )
    deny(space, "dependencies", "INCOMPLETE_MATERIAL", category="A")


def download_grant(principal, snap, material):
    space = principal.space_id
    rules = policy(space)
    grant = binding(principal, rules)
    if not grant or snap.space_id != space:
        deny(space, "download", "MATERIAL_POLICY_REQUIRED", actor=principal.agent_id)
    if grant.role == "internal":
        return rules.revision, grant.approval_id
    if grant.role == "main_review" and "maintainer:write" in principal.scopes:
        for r in grant.reviews:
            if (
                r.snapshot_id == snap.id
                and r.material_sha256 == material["material_sha256"]
                and r.expires_at > datetime.now(UTC)
            ):
                return rules.revision, r.approval_id
    deny(
        space,
        "download",
        "REVIEW_NOT_APPROVED",
        actor=principal.agent_id,
        approval=grant.approval_id,
        category="A",
    )
