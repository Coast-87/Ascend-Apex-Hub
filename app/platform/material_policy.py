"""Server-side material routing. Only private deployment policy can enable Judge channels."""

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

from app.errors import ApiError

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


class Binding(Closed):
    approval_id: UUID
    role: Literal["internal", "information", "main_review", "submitter"]
    expires_at: AwareDatetime
    reviews: list[ReviewGrant] = Field(default_factory=list, max_length=64)
    submitter: SubmitterIdentity | None = None

    @model_validator(mode="after")
    def check_submitter(self):
        if (self.role == "submitter") != (self.submitter is not None) or (
            self.submitter and self.reviews
        ):
            raise ValueError("A submitter requires a dedicated credential")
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
            node = grant.submitter
            if not node:
                continue
            if node.label in labels or node.account_fingerprint in accounts:
                raise ValueError("Duplicate Judge label or account")
            labels.add(node.label)
            accounts.add(node.account_fingerprint)
        return self


def enabled(rules, kind):
    return bool(
        rules
        and kind in {"main", "probe"}
        and getattr(rules.judge_channels, kind)
        and any(
            g.submitter
            and g.submitter.kind == kind
            and g.expires_at > datetime.now(UTC)
            for g in rules.subjects.values()
        )
    )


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


_UNSET = object()


def authorize(principal, endpoint, *, channel="rest", rules=_UNSET):
    """Called after Hub authentication, before business handlers and each MCP operation."""
    space = principal.space_id
    grant = binding(principal, policy(space) if rules is _UNSET else rules)
    if grant is None:
        # No deployment policy: keep unrelated Hub services, close private contexts.
        if channel in {"mcp", "private"}:
            deny(
                space, "identity", "MATERIAL_POLICY_REQUIRED", actor=principal.agent_id
            )
        return principal
    if grant.role == "internal":
        return principal
    if endpoint == "material_public_summary" and channel == "private":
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
            return True
        except ApiError:
            return False

    return allowed
