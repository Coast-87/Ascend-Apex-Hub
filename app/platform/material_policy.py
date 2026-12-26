"""Server-side material routing. No submit capability or client-controlled role flag."""

import hashlib
import json
import logging
import os
import stat
from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StrictInt
from sqlalchemy import select

from app.errors import ApiError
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


class Binding(Closed):
    approval_id: UUID
    role: Literal["internal", "information", "main_review"]
    expires_at: AwareDatetime
    reviews: list[ReviewGrant] = Field(default_factory=list, max_length=64)


class Policy(Closed):
    revision: UUID
    subjects: dict[UUID, Binding]
    summary: Summary | None = None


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
    if rules is None:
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
    """Closed release interlock. There is deliberately no enabling flag in this release."""
    category = classify(
        protected=protected,
        unresolved=unresolved,
        independent_source=independent_source,
    )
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


def manifest(db, snap):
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
